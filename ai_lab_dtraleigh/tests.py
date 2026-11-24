"""Tests for DTRaleigh AI Tools. No network: WordPress is replaced by a fake transport.

Run one class at a time, for example:
    python manage.py test ai_lab_dtraleigh.tests.WordPressClientTests --keepdb
"""
import base64
import copy
import json
import math
import os
import re
from datetime import datetime, timezone as dt_timezone
from unittest import mock
from urllib.parse import parse_qs, urlsplit

import requests
from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.template.loader import render_to_string
from django.test import RequestFactory, SimpleTestCase, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from ai_lab_dtraleigh.models import MissingCredentials, Site, WPCategory, WPPost, WPTag
from ai_lab_dtraleigh.tagging.text import html_to_text
from ai_lab_dtraleigh.wordpress import checks
from ai_lab_dtraleigh.wordpress.client import (
    MAX_RETRIES, PROBE_ID, WordPressClient, WordPressError,
)
from ai_lab_dtraleigh.wordpress.sync import (
    POST_FIELDS, SNAPSHOT_FORMAT, content_hash, fetch_snapshot, sync_site, verify_cache,
)

DBS = {'default', 'ai_lab'}
USER = 'casa-tagger'
PASSWORD = 'abcd EFGH ijkl MNOP qrst UVWX'


# -- fake transport ---------------------------------------------------------

def make_response(request, status=200, body=None, headers=None, text=None):
    response = requests.Response()
    response.status_code = status
    if body is not None:
        response._content = json.dumps(body).encode('utf-8')
        response.headers['Content-Type'] = 'application/json'
    else:
        response._content = (text or '').encode('utf-8')
    for key, value in (headers or {}).items():
        response.headers[key] = value
    response.encoding = 'utf-8'
    response.request = request
    response.url = request.url
    return response


class Transport(requests.adapters.BaseAdapter):
    """Answers every request from `responder(request)`, which returns
    (status, body[, headers]), a requests.Response, or an exception to raise."""

    def __init__(self, responder):
        super().__init__()
        self.responder = responder
        self.sent = []

    def send(self, request, **kwargs):
        self.sent.append(request)
        result = self.responder(request)
        if isinstance(result, BaseException):
            raise result
        if isinstance(result, requests.Response):
            return result
        status, body, *rest = result
        return make_response(request, status, body, rest[0] if rest else None)

    def close(self):
        pass


def parse(request):
    """(method, path without /wp-json, {param: value}, JSON body or None)."""
    parts = urlsplit(request.url)
    params = {k: v[0] for k, v in parse_qs(parts.query, keep_blank_values=True).items()}
    body = None
    if request.body and request.headers.get('Content-Type', '').startswith('application/json'):
        body = json.loads(request.body)
    return request.method, parts.path.removeprefix('/wp-json'), params, body


def make_client(responder, *, base_url='https://wp.example', sleep=None, min_interval=0):
    transport = Transport(responder)
    session = requests.Session()
    session.trust_env = False
    session.mount('https://', transport)
    client = WordPressClient(base_url, USER, PASSWORD, session=session, min_interval=min_interval,
                             sleep=sleep or (lambda seconds: None))
    return client, transport


class FakeWordPress:
    """A tiny WordPress: list, read and write endpoints for tags, categories and posts."""

    def __init__(self):
        self.tags = {}
        self.categories = {}
        self.posts = {}
        self.requests = []
        self.writes = []
        self.hidden_from_listing = set()   # post IDs left out of listings without include=
        self.hidden_tags = set()           # tag IDs left out of listings without include=
        self.mangle_content = False        # simulate kses stripping iframes on a tag update
        self.next_id = 5000

    def add_tag(self, wp_id, name, *, slug=None, count=0, description=''):
        self.tags[wp_id] = {'id': wp_id, 'name': name, 'slug': slug or re.sub(r'\W+', '-', name.lower()),
                            'description': description, 'count': count}

    def add_category(self, wp_id, name, *, parent=0):
        self.categories[wp_id] = {'id': wp_id, 'name': name, 'slug': name.lower(), 'description': '',
                                  'parent': parent, 'count': 0}

    def add_post(self, wp_id, *, title='Post', status='publish', tags=(), categories=(1,),
                 content='<p>Hello</p>', modified='2026-01-01T00:00:00', date='2025-06-01T12:00:00'):
        self.posts[wp_id] = {
            'id': wp_id, 'title': {'raw': title}, 'status': status,
            'date_gmt': date, 'modified_gmt': modified, 'link': f'https://wp.example/?p={wp_id}',
            'categories': list(categories), 'tags': list(tags), 'content': {'raw': content},
        }

    def _page(self, items, params):
        items = sorted(items, key=lambda i: i['id'])
        per_page, page = int(params.get('per_page', 10)), int(params.get('page', 1))
        total = len(items)
        pages = max(1, math.ceil(total / per_page))
        chunk = items[(page - 1) * per_page: page * per_page]
        return 200, copy.deepcopy(chunk), {'X-WP-Total': str(total), 'X-WP-TotalPages': str(pages)}

    def _list(self, items, params, hidden):
        if 'include' in params:
            wanted = {int(i) for i in params['include'].split(',')}
            items = [i for i in items if i['id'] in wanted]
        else:
            items = [i for i in items if i['id'] not in hidden]
        if 'status' in params:
            items = [i for i in items if i['status'] in params['status'].split(',')]
        if params.get('tags_exclude'):
            excluded = {int(i) for i in params['tags_exclude'].split(',')}
            items = [i for i in items if not excluded & set(i['tags'])]
        if 'search' in params:
            items = [i for i in items if params['search'] in i['content']['raw']]
        return self._page(items, params)

    def __call__(self, request):
        method, path, params, body = parse(request)
        self.requests.append((method, path, params))
        if method != 'GET':
            self.writes.append((method, path, params, body))

        if method == 'GET' and path == '/wp/v2/tags':
            return self._list(list(self.tags.values()), params, self.hidden_tags)
        if method == 'GET' and path == '/wp/v2/categories':
            return self._list(list(self.categories.values()), params, set())
        if method == 'GET' and path == '/wp/v2/posts':
            return self._list(list(self.posts.values()), params, self.hidden_from_listing)

        match = re.fullmatch(r'/wp/v2/(posts|tags)/(\d+)', path)
        store = (self.posts if match.group(1) == 'posts' else self.tags) if match else None
        item = store.get(int(match.group(2))) if match else None
        if match and item is None:
            return 404, {'code': f'rest_{"post_invalid_id" if store is self.posts else "term_invalid"}',
                         'message': 'Invalid ID.', 'data': {'status': 404}}
        if method == 'GET' and match:
            return 200, copy.deepcopy(item)
        if method == 'POST' and path == '/wp/v2/tags':
            for tag in self.tags.values():
                if tag['name'] == body['name']:
                    return 400, {'code': 'term_exists', 'message': 'A term with the name provided already exists.',
                                 'data': {'status': 400, 'term_id': tag['id']}}
            self.next_id += 1
            self.add_tag(self.next_id, body['name'])
            return 201, copy.deepcopy(self.tags[self.next_id])
        if method == 'POST' and match and store is self.posts:
            item['tags'] = sorted(set(body.get('tags', item['tags'])))
            if self.mangle_content:
                item['content']['raw'] = re.sub(r'<iframe.*?</iframe>', '', item['content']['raw'])
            return 200, {'id': item['id'], 'tags': item['tags'], 'modified_gmt': '2026-11-24T00:00:00'}
        if method == 'DELETE' and match and store is self.tags:
            del self.tags[item['id']]
            return 200, {'deleted': True, 'previous': item}
        return 404, {'code': 'rest_no_route', 'message': 'No route.', 'data': {'status': 404}}


# -- client ------------------------------------------------------------------

class WordPressClientTests(SimpleTestCase):
    def ok(self, request):
        return 200, {'ok': True}

    def test_refuses_http(self):
        with self.assertRaises(ValueError):
            WordPressClient('http://dtraleigh.com', USER, PASSWORD)

    def test_sends_basic_auth_and_user_agent(self):
        client, transport = make_client(self.ok)
        client.get('/wp/v2/users/me')
        sent = transport.sent[0]
        expected = base64.b64encode(f'{USER}:{PASSWORD}'.encode()).decode()
        self.assertEqual(sent.headers['Authorization'], f'Basic {expected}')
        self.assertTrue(sent.headers['User-Agent'].startswith('casa-dtraleigh-tagger'))
        self.assertEqual(sent.url, 'https://wp.example/wp-json/wp/v2/users/me')

    def test_anonymous_request_sends_no_credentials(self):
        client, transport = make_client(self.ok)
        client.get('/', anonymous=True)
        self.assertNotIn('Authorization', transport.sent[0].headers)

    def test_password_never_logged_or_in_errors(self):
        responses = iter([
            (503, {'code': 'busy', 'message': 'Busy'}),
            (200, [{'id': 1, 'name': 'A'}], {'X-WP-TotalPages': '1'}),
            (401, {'code': 'rest_not_logged_in', 'message': 'You are not currently logged in.'}),
            (200, {'id': 3, 'tags': [7]}),
        ])
        client, transport = make_client(lambda request: next(responses))
        with self.assertLogs('ai_lab_dtraleigh', level='DEBUG') as logs, \
                override_settings(DTR_WP_WRITES_ENABLED=True):
            client.list_terms('tags')
            with self.assertRaises(WordPressError) as caught:
                client.me()
            client.set_post_tags(3, [7], dry_run=True)
            client.set_post_tags(3, [7], dry_run=False)
        text = '\n'.join(logs.output) + str(caught.exception) + repr(client)
        for secret in (PASSWORD, PASSWORD.replace(' ', ''), base64.b64encode(f'{USER}:{PASSWORD}'.encode()).decode()):
            self.assertNotIn(secret, text)

    def test_writes_blocked_when_kill_switch_off(self):
        client, transport = make_client(self.ok)
        with override_settings(DTR_WP_WRITES_ENABLED=False):
            results = [
                client.create_tag('New', dry_run=False),
                client.rename_tag(5, 'Renamed', dry_run=False),
                client.delete_tag(5, dry_run=False),
                client.set_post_tags(9, [1, 2], dry_run=False),
                client.set_post_categories(9, [3], dry_run=False),
                client.delete_category(3, dry_run=False),
            ]
        self.assertEqual(transport.sent, [])
        self.assertTrue(all(r.dry_run for r in results))

    def test_writes_default_to_dry_run_even_when_enabled(self):
        client, transport = make_client(self.ok)
        with override_settings(DTR_WP_WRITES_ENABLED=True):
            result = client.set_post_tags(9, [2, 1, 2])
        self.assertEqual(transport.sent, [])
        self.assertEqual(result.payload, {'tags': [1, 2]})
        self.assertEqual(result.data, {'id': 9, 'tags': [1, 2]})

    def test_write_sent_when_enabled_and_not_dry_run(self):
        client, transport = make_client(lambda request: (200, {'id': 9, 'tags': [1, 2]}))
        with override_settings(DTR_WP_WRITES_ENABLED=True):
            result = client.set_post_tags(9, [2, 1], dry_run=False)
        self.assertTrue(result.sent)
        method, path, params, body = parse(transport.sent[0])
        self.assertEqual((method, path, body), ('POST', '/wp/v2/posts/9', {'tags': [1, 2]}))
        self.assertEqual(params['_fields'], 'id,tags,modified_gmt')

    def test_set_post_tags_checks_what_was_saved(self):
        client, _ = make_client(lambda request: (200, {'id': 9, 'tags': [1]}))
        with override_settings(DTR_WP_WRITES_ENABLED=True), self.assertRaises(WordPressError):
            client.set_post_tags(9, [1, 2], dry_run=False)

    def test_delete_tag_sends_force(self):
        client, transport = make_client(lambda request: (200, {'deleted': True}))
        with override_settings(DTR_WP_WRITES_ENABLED=True):
            client.delete_tag(12, dry_run=False)
        method, path, params, _ = parse(transport.sent[0])
        self.assertEqual((method, path, params['force']), ('DELETE', '/wp/v2/tags/12', 'true'))

    def test_read_retries_with_backoff_and_retry_after(self):
        responses = iter([
            (503, {'code': 'busy'}),
            (429, {'code': 'slow_down'}, {'Retry-After': '7'}),
            (200, {'ok': True}),
        ])
        sleeps = []
        client, transport = make_client(lambda request: next(responses), sleep=sleeps.append)
        self.assertEqual(client.get('/wp/v2/tags'), {'ok': True})
        self.assertEqual(len(transport.sent), 3)
        self.assertEqual(sleeps, [2.0, 7.0])

    def test_read_gives_up_after_max_retries(self):
        client, transport = make_client(lambda request: (502, None))
        with self.assertRaises(WordPressError) as caught:
            client.get('/wp/v2/tags')
        self.assertEqual(caught.exception.status, 502)
        self.assertEqual(len(transport.sent), MAX_RETRIES + 1)

    def test_write_not_retried_on_500(self):
        client, transport = make_client(lambda request: (500, {'code': 'oops', 'message': 'Oops'}))
        with override_settings(DTR_WP_WRITES_ENABLED=True), self.assertRaises(WordPressError):
            client.set_post_tags(9, [1], dry_run=False)
        self.assertEqual(len(transport.sent), 1)

    def test_tls_error_is_not_retried(self):
        client, transport = make_client(lambda request: requests.exceptions.SSLError('bad cert'))
        with self.assertRaisesMessage(WordPressError, 'TLS certificate check failed'):
            client.get('/wp/v2/tags')
        self.assertEqual(len(transport.sent), 1)

    def test_redirect_is_an_error(self):
        client, _ = make_client(lambda request: (301, None, {'Location': 'http://wp.example/'}))
        with self.assertRaisesMessage(WordPressError, 'unexpected redirect'):
            client.get('/wp/v2/tags')

    def test_error_carries_wordpress_code(self):
        client, _ = make_client(lambda request: (403, {'code': 'casa_tagger_forbidden', 'message': 'No.'}))
        with self.assertRaises(WordPressError) as caught:
            client.get('/oembed/1.0')
        self.assertEqual((caught.exception.status, caught.exception.code), (403, 'casa_tagger_forbidden'))

    def test_term_exists_returns_the_existing_tag(self):
        def responder(request):
            method, path, _, _ = parse(request)
            if method == 'POST':
                return 400, {'code': 'term_exists', 'message': 'Exists.', 'data': {'status': 400, 'term_id': 44}}
            return 200, {'id': 44, 'name': 'Food &amp; Drink', 'slug': 'food-drink'}
        client, _ = make_client(responder)
        with override_settings(DTR_WP_WRITES_ENABLED=True):
            result = client.create_tag('Food & Drink', dry_run=False)
        self.assertTrue(result.existed)
        self.assertEqual(result.data['id'], 44)
        self.assertEqual(result.data['name'], 'Food & Drink')

    def test_term_names_are_decoded(self):
        client, _ = make_client(lambda request: (200, [{'id': 1, 'name': 'Bars &amp; Clubs'}], {'X-WP-TotalPages': '1'}))
        self.assertEqual(client.list_terms('tags')[0]['name'], 'Bars & Clubs')

    def test_pages_through_lists(self):
        def responder(request):
            page = int(parse(request)[2]['page'])
            return 200, [{'id': page}], {'X-WP-TotalPages': '3'}
        client, transport = make_client(responder)
        self.assertEqual([t['id'] for t in client.list_terms('tags')], [1, 2, 3])
        self.assertEqual(parse(transport.sent[0])[2]['per_page'], '100')

    def test_requests_are_spaced_out(self):
        sleeps = []
        client, _ = make_client(self.ok, sleep=sleeps.append, min_interval=0.25)
        client.get('/a')
        client.get('/b')
        self.assertEqual(len(sleeps), 1)
        self.assertTrue(0 < sleeps[0] <= 0.25)

    def test_probe_refuses_anything_that_could_change_something(self):
        client, transport = make_client(self.ok)
        for method, path, body in [
            ('POST', '/wp/v2/posts/12', {'tags': []}),
            ('POST', '/wp/v2/tags', {'name': 'real tag'}),
            ('DELETE', f'/wp/v2/tags/{PROBE_ID}0', None),
            ('POST', '/wp/v2/users/me', {'first_name': 'x'}),
        ]:
            with self.subTest(path=path), self.assertRaises(ValueError):
                client.probe(method, path, json=body)
        self.assertEqual(transport.sent, [])
        client.probe('DELETE', f'/wp/v2/tags/{PROBE_ID}', params={'force': 'true'})
        client.probe('POST', '/wp/v2/tags', json={'name': ''})
        self.assertEqual(len(transport.sent), 2)


# -- text --------------------------------------------------------------------

class TextTests(SimpleTestCase):
    def test_block_editor_content(self):
        raw = ('<!-- wp:paragraph -->\n<p>Union Station &amp; the <strong>Dillon</strong>.</p>\n'
               '<!-- /wp:paragraph -->\n\n<!-- wp:paragraph -->\n<p>Second&nbsp;paragraph.</p>\n<!-- /wp:paragraph -->')
        self.assertEqual(html_to_text(raw), 'Union Station & the Dillon.\n\nSecond paragraph.')

    def test_classic_editor_paragraphs_kept(self):
        self.assertEqual(html_to_text('First line\n\n\n\nSecond   line'), 'First line\n\nSecond line')

    def test_drops_scripts_iframes_and_embeds(self):
        raw = ('<p>Map:</p><iframe src="https://maps.example"><p>fallback</p></iframe>'
               '<script>var x = 1;</script><style>p{}</style>[embed]https://youtu.be/x[/embed]<p>End</p>')
        self.assertEqual(html_to_text(raw), 'Map:\n\nEnd')

    def test_caption_text_kept(self):
        raw = '[caption id="a1" width="300"]<img src="a.jpg" alt="Crane" /> Cranes over Fayetteville St[/caption]'
        self.assertEqual(html_to_text(raw), 'Cranes over Fayetteville St')

    def test_other_brackets_kept(self):
        self.assertEqual(html_to_text('They said [sic] it.'), 'They said [sic] it.')

    def test_empty(self):
        self.assertEqual(html_to_text(''), '')
        self.assertEqual(html_to_text(None), '')


# -- models ------------------------------------------------------------------

class SiteTests(TestCase):
    databases = DBS

    def test_both_sites_are_seeded(self):
        live, dev = Site.objects.get(key='live'), Site.objects.get(key='dev')
        self.assertEqual((live.base_url, live.env_prefix), ('https://dtraleigh.com', 'DTR_LIVE'))
        self.assertEqual((dev.base_url, dev.env_prefix), ('https://dev.dtraleigh.com', 'DTR_DEV'))
        self.assertTrue(live.is_live)
        self.assertFalse(dev.is_live)

    def test_credentials_come_from_the_environment(self):
        site = Site(key='dev', name='Dev', base_url='https://dev.example', env_prefix='DTR_TEST')
        with mock.patch.dict(os.environ, {'DTR_TEST_WP_USER': 'casa-tagger', 'DTR_TEST_WP_APP_PASSWORD': PASSWORD}):
            self.assertEqual(site.credentials(), ('casa-tagger', PASSWORD))
        with mock.patch.dict(os.environ, {'DTR_TEST_WP_USER': 'casa-tagger'}, clear=False):
            os.environ.pop('DTR_TEST_WP_APP_PASSWORD', None)
            with self.assertRaisesMessage(MissingCredentials, 'DTR_TEST_WP_APP_PASSWORD'):
                site.credentials()

    def test_clean_requires_https_and_a_valid_prefix(self):
        with self.assertRaises(ValidationError):
            Site(key='dev', name='Dev', base_url='http://dev.example', env_prefix='DTR_DEV').clean()
        with self.assertRaises(ValidationError):
            Site(key='dev', name='Dev', base_url='https://dev.example', env_prefix='dtr-dev').clean()
        site = Site(key='dev', name='Dev', base_url='https://dev.example/', env_prefix='DTR_DEV')
        site.clean()
        self.assertEqual(site.base_url, 'https://dev.example')


# -- sync --------------------------------------------------------------------

class SyncTests(TestCase):
    databases = DBS

    def setUp(self):
        self.site = Site.objects.get(key='dev')
        self.wp = FakeWordPress()
        self.wp.add_category(1, 'News')
        self.wp.add_category(2, 'Featured')
        for i in range(1, 121):
            self.wp.add_tag(i, f'Tag {i}')
        self.wp.add_tag(200, 'Bars &amp; Clubs', slug='bars-clubs')
        for i in range(1, 251):
            self.wp.add_post(i, title=f'Post {i}', tags=[(i % 120) + 1] if i % 5 else [])
        self.wp.add_post(251, title='A draft &amp; more', status='draft', tags=[200], categories=[1, 2],
                         content='<p>Union Station</p><iframe src="x"></iframe>', date=None)
        self.client_, _ = make_client(self.wp)

    def sync(self, **kwargs):
        return sync_site(self.site, client=self.client_, **kwargs)

    def test_full_sync_copies_everything(self):
        stats = self.sync()
        self.assertTrue(stats.full)
        self.assertEqual(stats.posts_total, 251)
        self.assertEqual(stats.posts_created, 251)
        self.assertEqual(WPTag.objects.filter(site=self.site).count(), 121)
        self.assertEqual(WPTag.objects.get(site=self.site, wp_id=200).name, 'Bars & Clubs')
        self.assertEqual(WPCategory.objects.filter(site=self.site).count(), 2)

        draft = WPPost.objects.get(site=self.site, wp_id=251)
        self.assertEqual(draft.title, 'A draft & more')
        self.assertEqual(draft.status, 'draft')
        self.assertIsNone(draft.date_gmt)
        self.assertEqual(draft.content_text, 'Union Station')
        self.assertEqual(draft.content_hash, content_hash('<p>Union Station</p><iframe src="x"></iframe>'))
        self.assertEqual(sorted(draft.tags.values_list('wp_id', flat=True)), [200])
        self.assertEqual(sorted(draft.categories.values_list('wp_id', flat=True)), [1, 2])

        post = WPPost.objects.get(site=self.site, wp_id=7)
        self.assertEqual(post.date_gmt, datetime(2025, 6, 1, 12, 0, tzinfo=dt_timezone.utc))
        self.assertEqual(list(post.tags.values_list('wp_id', flat=True)), [8])
        self.assertEqual(WPPost.objects.filter(site=self.site, status='publish', tags__isnull=True).count(), 50)

        self.site.refresh_from_db()
        self.assertIsNotNone(self.site.last_synced_at)
        self.assertIsNotNone(self.site.last_full_sync_at)

    def test_later_sync_fetches_only_new_and_changed_posts(self):
        self.sync()
        self.wp.requests.clear()
        self.wp.add_post(5, title='Post 5 edited', tags=[1, 2], modified='2026-02-01T00:00:00')
        self.wp.add_post(300, title='Brand new', tags=[3])

        stats = self.sync()
        self.assertFalse(stats.full)
        self.assertEqual((stats.posts_created, stats.posts_updated, stats.posts_fetched), (1, 1, 2))
        full_fetches = [p for m, path, p in self.wp.requests if path == '/wp/v2/posts' and p['_fields'] == POST_FIELDS]
        self.assertEqual([p['include'] for p in full_fetches], ['5,300'])
        edited = WPPost.objects.get(site=self.site, wp_id=5)
        self.assertEqual(edited.title, 'Post 5 edited')
        self.assertEqual(sorted(edited.tags.values_list('wp_id', flat=True)), [1, 2])

    def test_deleted_posts_are_removed(self):
        self.sync()
        del self.wp.posts[10]
        stats = self.sync()
        self.assertEqual(stats.posts_deleted, 1)
        self.assertFalse(WPPost.objects.filter(site=self.site, wp_id=10).exists())

    def test_post_missing_from_the_listing_is_checked_before_removal(self):
        self.sync()
        self.wp.hidden_from_listing = {20}
        stats = self.sync()
        self.assertEqual(stats.posts_deleted, 0)
        self.assertTrue(WPPost.objects.filter(site=self.site, wp_id=20).exists())

    def test_full_flag_refetches_everything(self):
        self.sync()
        stats = self.sync(full=True)
        self.assertTrue(stats.full)
        self.assertEqual((stats.posts_fetched, stats.posts_created, stats.posts_updated), (251, 0, 0))

    def test_tag_created_during_sync_is_fetched(self):
        self.wp.add_tag(201, 'Late tag')
        self.wp.hidden_tags = {201}
        self.wp.add_post(1, tags=[201])
        self.sync()
        post = WPPost.objects.get(site=self.site, wp_id=1)
        self.assertEqual(list(post.tags.values_list('name', flat=True)), ['Late tag'])

    def test_tags_deleted_in_wordpress_are_removed(self):
        self.sync()
        del self.wp.tags[200]
        self.wp.posts[251]['tags'] = []
        self.wp.posts[251]['modified_gmt'] = '2026-03-01T00:00:00'
        stats = self.sync()
        self.assertEqual(stats.tags.deleted, 1)
        self.assertFalse(WPTag.objects.filter(site=self.site, wp_id=200).exists())
        self.assertEqual(WPPost.objects.get(site=self.site, wp_id=251).tags.count(), 0)

    def test_sites_are_kept_apart(self):
        self.sync()
        live = Site.objects.get(key='live')
        live_client, _ = make_client(FakeWordPress())
        sync_site(live, client=live_client)
        self.assertEqual(WPPost.objects.filter(site=live).count(), 0)
        self.assertEqual(WPPost.objects.filter(site=self.site).count(), 251)

    def test_verify_cache_compares_counts(self):
        self.sync()
        rows = {label: (wp, cache) for label, wp, cache in verify_cache(self.site, self.client_)}
        self.assertEqual(rows['Published posts'], (250, 250))
        self.assertEqual(rows['Draft posts'], (1, 1))
        self.assertEqual(rows['Tags'], (121, 121))
        self.assertEqual(rows['Published posts with no tags'], (50, 50))

    def test_snapshot(self):
        snapshot = fetch_snapshot(self.site, self.client_)
        self.assertEqual(snapshot['format'], SNAPSHOT_FORMAT)
        self.assertEqual(snapshot['counts'], {'posts': 251, 'tags': 121, 'categories': 2})
        draft = next(p for p in snapshot['posts'] if p['id'] == 251)
        self.assertEqual((draft['tags'], draft['categories'], draft['title']), ([200], [1, 2], 'A draft & more'))
        self.assertEqual(self.wp.writes, [])


# -- dtr_wp_check -------------------------------------------------------------

def plugin_site(*, roles=('casa_tagger',), signed_in=True):
    """A responder that answers like a site with the casa Tagger plugin installed."""
    version, caps = checks.plugin_expectations()

    def key(method, path, params, body):
        return method, path, json.dumps(params or {}, sort_keys=True), json.dumps(body, sort_keys=True)

    canned = {}
    for name, method, path, params, body in checks.REFUSED:
        canned[key(method, path, params, body)] = (
            403, {'code': 'casa_tagger_forbidden', 'message': f'casa_tagger cannot {method} {path}.'})
    for name, method, path, params, body, code in checks.ALLOWED:
        canned[key(method, path, params, body)] = (404 if 'invalid' in code else 400, {'code': code, 'message': 'x'})

    def responder(request):
        method, path, params, body = parse(request)
        anonymous = 'Authorization' not in request.headers
        if method == 'GET' and path == '/':
            return 200, {'authentication': {'application-passwords': {}}}
        if path == '/casa-tagger/v1/status':
            if anonymous:
                return 401, {'code': 'rest_forbidden', 'message': 'Sorry.'}
            return 200, {'plugin_version': version, 'role_synced_for': version,
                         'role_capabilities': caps, 'allowed_ips': []}
        if method == 'GET' and path == '/wp/v2/users/me':
            if not signed_in:
                return 401, {'code': 'rest_not_logged_in', 'message': 'You are not currently logged in.'}
            return 200, {'username': USER, 'roles': list(roles),
                         'capabilities': {c: True for c in caps} | {'casa_tagger': True}}
        if method == 'GET' and path == '/wp/v2/posts':
            return 200, [{'id': 1, 'status': params['status'], 'content': {'raw': 'x'}}], {'X-WP-Total': '1'}
        if method == 'GET' and path in ('/wp/v2/tags', '/wp/v2/categories'):
            return 200, [{'id': 1}], {'X-WP-Total': '5'}
        return canned.get(key(method, path, params, body), (500, {'code': 'unexpected', 'message': f'{method} {path}'}))
    return responder


class WPCheckTests(TestCase):
    databases = DBS

    def test_plugin_expectations_read_from_the_repo(self):
        version, caps = checks.plugin_expectations()
        self.assertRegex(version, r'^\d+\.\d+\.\d+$')
        self.assertEqual(caps, sorted([
            'read', 'edit_posts', 'edit_others_posts', 'edit_published_posts',
            'edit_private_posts', 'read_private_posts', 'manage_categories',
        ]))

    def test_all_checks_pass_against_a_correct_site(self):
        client, transport = make_client(plugin_site())
        results = checks.run_checks(client)
        failed = [(c.name, c.detail) for c in results if c.ok is False]
        self.assertEqual(failed, [])
        self.assertEqual(sum(1 for c in results if c.group == 'Refused'), len(checks.REFUSED))
        self.assertEqual(sum(1 for c in results if c.group == 'Allowed' and c.ok), len(checks.ALLOWED))
        # No sign-in probes unless asked for.
        self.assertFalse(any('wp-login' in r.url or 'xmlrpc' in r.url for r in transport.sent))

    def test_probes_skipped_if_the_account_has_another_role(self):
        client, transport = make_client(plugin_site(roles=('casa_tagger', 'administrator')))
        results = checks.run_checks(client)
        self.assertTrue(any(c.name == 'Only role is casa_tagger' and c.ok is False for c in results))
        self.assertEqual([r for r in transport.sent if r.method != 'GET'], [])

    def test_sign_in_failure_stops_with_a_hint(self):
        client, transport = make_client(plugin_site(signed_in=False))
        results = checks.run_checks(client)
        self.assertIs(results[-1].ok, False)
        self.assertIn('.env', results[-1].detail)
        self.assertEqual([r for r in transport.sent if r.method != 'GET'], [])

    def test_write_test_refuses_live_and_disabled_writes(self):
        client, transport = make_client(FakeWordPress())
        with override_settings(DTR_WP_WRITES_ENABLED=True):
            self.assertIs(checks.run_write_test(client, Site.objects.get(key='live'))[0].ok, False)
        with override_settings(DTR_WP_WRITES_ENABLED=False):
            self.assertIs(checks.run_write_test(client, Site.objects.get(key='dev'))[0].ok, False)
        self.assertEqual(transport.sent, [])

    def make_wp(self):
        wp = FakeWordPress()
        wp.add_tag(1, 'Transit')
        wp.add_post(11184, title='Embeds', tags=[1], content='<p>Map</p><iframe src="m"></iframe>')
        return wp

    def test_write_test_round_trip(self):
        wp = self.make_wp()
        client, _ = make_client(wp)
        with override_settings(DTR_WP_WRITES_ENABLED=True):
            results = checks.run_write_test(client, Site.objects.get(key='dev'))
        self.assertEqual([c.name for c in results if c.ok is False], [])
        self.assertEqual(wp.posts[11184]['tags'], [1])
        self.assertEqual(sorted(t['name'] for t in wp.tags.values()), ['Transit'])

    def test_write_test_catches_changed_content_and_still_cleans_up(self):
        wp = self.make_wp()
        wp.mangle_content = True
        client, _ = make_client(wp)
        with override_settings(DTR_WP_WRITES_ENABLED=True):
            results = checks.run_write_test(client, Site.objects.get(key='dev'))
        self.assertTrue(any(c.ok is False and 'Raw content unchanged' in c.name for c in results))
        self.assertEqual(wp.posts[11184]['tags'], [1])
        self.assertEqual(sorted(t['name'] for t in wp.tags.values()), ['Transit'])


# -- views ---------------------------------------------------------------------

class ViewTests(TestCase):
    databases = DBS

    def setUp(self):
        User = get_user_model()
        # No passwords: force_login doesn't need one, and hashing them is slow.
        self.staff = User.objects.create_user('staff', is_staff=True)
        self.user = User.objects.create_user('someone')
        self.dev = Site.objects.get(key='dev')
        self.client.force_login(self.staff)

    def make_posts(self, n, **kwargs):
        now = timezone.now()
        return [WPPost.objects.create(site=self.dev, wp_id=i, title=f'Post {i}', status='publish',
                                      date_gmt=datetime(2010 + i % 3, 5, 1, tzinfo=dt_timezone.utc),
                                      synced_at=now, **kwargs) for i in range(1, n + 1)]

    def test_login_required(self):
        self.client.logout()
        for name in ('index', 'posts'):
            response = self.client.get(reverse(f'ai_lab_dtraleigh:{name}'))
            self.assertEqual(response.status_code, 302)
            self.assertIn('/login/', response['Location'])

    def test_staff_required(self):
        self.client.force_login(self.user)
        for name in ('index', 'posts'):
            self.assertEqual(self.client.get(reverse(f'ai_lab_dtraleigh:{name}')).status_code, 403)
        self.assertEqual(self.client.post(reverse('ai_lab_dtraleigh:sync')).status_code, 403)

    def test_changes_need_post(self):
        self.assertEqual(self.client.get(reverse('ai_lab_dtraleigh:sync')).status_code, 405)
        self.assertEqual(self.client.get(reverse('ai_lab_dtraleigh:switch_site')).status_code, 405)

    def test_index_lists_tools_and_badges(self):
        response = self.client.get(reverse('ai_lab_dtraleigh:index'))
        self.assertContains(response, 'Tag Enrichment')
        self.assertContains(response, reverse('ai_lab_dtraleigh:posts'))
        self.assertContains(response, '>DEV<')
        self.assertContains(response, 'DRY RUN')

    @override_settings(DTR_WP_WRITES_ENABLED=True)
    def test_writes_on_badge(self):
        self.assertContains(self.client.get(reverse('ai_lab_dtraleigh:index')), 'WRITES ON')

    def test_navbar_menu_for_staff_only(self):
        self.assertContains(self.client.get(reverse('ai_lab_dtraleigh:index')), 'All tools')
        request = RequestFactory().get('/')
        request.user = self.user
        nav = render_to_string('includes/navigation.html', {'user': self.user}, request=request)
        self.assertNotIn('DTRaleigh', nav)
        self.assertIn('Mycroft', nav)

    def test_switch_site(self):
        response = self.client.post(reverse('ai_lab_dtraleigh:switch_site'),
                                    {'site': 'live', 'next': reverse('ai_lab_dtraleigh:posts')})
        self.assertRedirects(response, reverse('ai_lab_dtraleigh:posts'), fetch_redirect_response=False)
        page = self.client.get(reverse('ai_lab_dtraleigh:posts'))
        self.assertContains(page, '>LIVE<')
        self.assertContains(page, 'https://dtraleigh.com')

    def test_switch_site_ignores_unsafe_next_and_unknown_site(self):
        response = self.client.post(reverse('ai_lab_dtraleigh:switch_site'),
                                    {'site': 'nope', 'next': 'https://evil.example/'})
        self.assertRedirects(response, reverse('ai_lab_dtraleigh:index'), fetch_redirect_response=False)
        self.assertContains(self.client.get(reverse('ai_lab_dtraleigh:index')), '>DEV<')

    def test_empty_cache_explains_first_sync(self):
        self.assertContains(self.client.get(reverse('ai_lab_dtraleigh:posts')), 'dtr_sync --site dev')

    def test_posts_table_paginates_by_50(self):
        self.make_posts(60)
        response = self.client.get(reverse('ai_lab_dtraleigh:posts'))
        self.assertEqual(len(response.context['page'].object_list), 50)
        self.assertContains(response, 'Page 1 of 2')
        self.assertEqual(len(self.client.get(reverse('ai_lab_dtraleigh:posts') + '?page=2').context['page']), 10)

    def test_filters(self):
        posts = self.make_posts(6)
        now = timezone.now()
        union = WPTag.objects.create(site=self.dev, wp_id=1, name='Union Station', slug='union-station', synced_at=now)
        news = WPCategory.objects.create(site=self.dev, wp_id=3, name='News', slug='news', synced_at=now)
        posts[0].tags.add(union)
        posts[1].tags.add(union)
        posts[1].categories.add(news)
        posts[2].status = 'draft'
        posts[2].save()
        posts[3].title = 'Moore Square opens'
        posts[3].save()
        # Another site's posts never show.
        WPPost.objects.create(site=Site.objects.get(key='live'), wp_id=1, title='Live post', status='publish',
                              synced_at=now)

        def ids(query):
            response = self.client.get(reverse('ai_lab_dtraleigh:posts') + query)
            return sorted(p.wp_id for p in response.context['page'].object_list)

        self.assertEqual(ids(''), [1, 2, 3, 4, 5, 6])
        self.assertEqual(ids('?untagged=1'), [3, 4, 5, 6])
        self.assertEqual(ids('?untagged=1&status=publish'), [4, 5, 6])
        self.assertEqual(ids('?tag=union-station'), [1, 2])
        self.assertEqual(ids('?tag=union+station'), [1, 2])
        self.assertEqual(ids('?tag=nope'), [])
        self.assertEqual(ids('?category=3'), [2])
        self.assertEqual(ids('?status=draft'), [3])
        self.assertEqual(ids('?year=2011'), [1, 4])
        self.assertEqual(ids('?q=moore'), [4])
        self.assertEqual(ids('?status=bogus&year=x'), [1, 2, 3, 4, 5, 6])

        response = self.client.get(reverse('ai_lab_dtraleigh:posts'))
        self.assertEqual(response.context['untagged_published'], 3)
        self.assertContains(response, 'href="?tag=union-station"')
        self.assertContains(response, 'https://dev.dtraleigh.com/wp-admin/post.php?post=1&amp;action=edit')

    def test_sync_button_runs_sync(self):
        stats = mock.Mock(summary=mock.Mock(return_value='Sync: 3 posts.'))
        with mock.patch('ai_lab_dtraleigh.views.sync_site', return_value=stats) as sync:
            response = self.client.post(reverse('ai_lab_dtraleigh:sync'), {'next': '/dtraleigh/tags/?q=x'}, follow=True)
        sync.assert_called_once_with(self.dev)
        self.assertRedirects(response, '/dtraleigh/tags/?q=x')
        self.assertContains(response, 'Sync: 3 posts.')

    def test_sync_errors_are_shown(self):
        error = WordPressError('You are not currently logged in.', status=401, code='rest_not_logged_in',
                               method='GET', path='/wp/v2/tags')
        with mock.patch('ai_lab_dtraleigh.views.sync_site', side_effect=error):
            response = self.client.post(reverse('ai_lab_dtraleigh:sync'), follow=True)
        self.assertContains(response, 'rest_not_logged_in')
        with mock.patch('ai_lab_dtraleigh.views.sync_site', side_effect=MissingCredentials('Set DTR_DEV_WP_USER')):
            response = self.client.post(reverse('ai_lab_dtraleigh:sync'), follow=True)
        self.assertContains(response, 'Set DTR_DEV_WP_USER')
