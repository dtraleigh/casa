"""Tests for DTRaleigh AI Tools. No network: WordPress is replaced by a fake transport.

Run one class at a time, for example:
    python manage.py test ai_lab_dtraleigh.tests.WordPressClientTests --keepdb
"""
import base64
import copy
import io
import json
import math
import os
import re
from datetime import datetime, timedelta, timezone as dt_timezone
from unittest import mock
from urllib.parse import parse_qs, urlsplit

import requests
from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.template.loader import render_to_string
from django.test import RequestFactory, SimpleTestCase, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from types import SimpleNamespace

from ai_lab_dtraleigh.models import (
    CategoryConversion, Change, ChangeBatch, MissingCredentials, Site, TagMerge, TagRule, WPCategory, WPPost,
    WPTag,
)
from ai_lab_dtraleigh.tagging import duplicates
from ai_lab_dtraleigh.tagging.apply import BatchError, plan_undo, run_batch, run_to_end
from ai_lab_dtraleigh.tagging.merge import (
    PlanError, find_candidates, merge_signature, preview_conversion, preview_merge, queue_batches, wp_slugify,
)
from ai_lab_dtraleigh.tagging.text import html_to_text
from ai_lab_dtraleigh.wordpress import checks
from ai_lab_dtraleigh.wordpress.client import (
    MAX_RETRIES, PROBE_ID, WordPressClient, WordPressError,
)
from ai_lab_dtraleigh.wordpress.sync import (
    POST_FIELDS, RECENT_DAYS, SNAPSHOT_FORMAT, SWEEP_FIELDS, content_hash, fetch_snapshot, sync_site,
    verify_cache,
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
    """A tiny WordPress: list, read and write endpoints for posts, tags and categories."""

    def __init__(self):
        self.tags = {}
        self.categories = {}
        self.posts = {}
        self.requests = []
        self.writes = []
        self.hidden_from_listing = set()   # post IDs left out of listings without include=
        self.hidden_tags = set()           # tag IDs left out of listings without include=
        self.mangle_content = False        # simulate kses stripping iframes on a tag update
        self.fail_writes = 0               # answer this many writes with a 500
        self.next_id = 5000
        self.ticks = 0

    def add_tag(self, wp_id, name, *, slug=None, count=0, description=''):
        self.tags[wp_id] = {'id': wp_id, 'name': name, 'slug': slug or re.sub(r'\W+', '-', name.lower()),
                            'description': description, 'count': count}

    def add_category(self, wp_id, name, *, parent=0, description=''):
        self.categories[wp_id] = {'id': wp_id, 'name': name, 'slug': re.sub(r'\W+', '-', name.lower()),
                                  'description': description, 'parent': parent, 'count': 0}

    def add_post(self, wp_id, *, title='Post', status='publish', tags=(), categories=(1,),
                 content='<p>Hello</p>', modified='2026-01-01T00:00:00', date='2025-06-01T12:00:00'):
        self.posts[wp_id] = {
            'id': wp_id, 'title': {'raw': title}, 'status': status,
            'date_gmt': date, 'modified_gmt': modified, 'link': f'https://wp.example/?p={wp_id}',
            'categories': list(categories), 'tags': list(tags), 'content': {'raw': content},
        }

    def names(self, post_id, taxonomy='tags'):
        store = self.tags if taxonomy == 'tags' else self.categories
        return sorted(store[i]['name'] for i in self.posts[post_id][taxonomy])

    def _page(self, items, params):
        items = sorted(items, key=lambda i: i['id'])
        per_page, page = int(params.get('per_page', 10)), int(params.get('page', 1))
        total = len(items)
        pages = max(1, math.ceil(total / per_page))
        chunk = items[(page - 1) * per_page: page * per_page]
        return 200, copy.deepcopy(chunk), {'X-WP-Total': str(total), 'X-WP-TotalPages': str(pages)}

    def _list(self, kind, params):
        items = list({'posts': self.posts, 'tags': self.tags, 'categories': self.categories}[kind].values())
        hidden = {'posts': self.hidden_from_listing, 'tags': self.hidden_tags}.get(kind, set())
        if 'include' in params:
            wanted = {int(i) for i in params['include'].split(',')}
            items = [i for i in items if i['id'] in wanted]
        else:
            items = [i for i in items if i['id'] not in hidden]
        if kind == 'posts':
            if 'status' in params:
                items = [i for i in items if i['status'] in params['status'].split(',')]
            if params.get('tags_exclude'):
                excluded = {int(i) for i in params['tags_exclude'].split(',')}
                items = [i for i in items if not excluded & set(i['tags'])]
            for taxonomy in ('tags', 'categories'):
                if params.get(taxonomy):
                    items = [i for i in items if int(params[taxonomy]) in i[taxonomy]]
            if 'search' in params:
                items = [i for i in items if params['search'] in i['content']['raw']]
            if params.get('modified_after'):
                items = [i for i in items if (i['modified_gmt'] or '') > params['modified_after']]
        return self._page(items, params)

    def _create(self, kind, body):
        store = self.tags if kind == 'tags' else self.categories
        for term in store.values():
            if term['name'].lower() == body['name'].lower():
                return 400, {'code': 'term_exists', 'message': 'A term with the name provided already exists.',
                             'data': {'status': 400, 'term_id': term['id']}}
        self.next_id += 1
        if kind == 'tags':
            self.add_tag(self.next_id, body['name'], slug=body.get('slug'), description=body.get('description', ''))
        else:
            self.add_category(self.next_id, body['name'], parent=body.get('parent', 0),
                              description=body.get('description', ''))
            if body.get('slug'):
                self.categories[self.next_id]['slug'] = body['slug']
        return 201, copy.deepcopy(store[self.next_id])

    def __call__(self, request):
        method, path, params, body = parse(request)
        self.requests.append((method, path, params))
        if method != 'GET':
            self.writes.append((method, path, params, body))
            if self.fail_writes:
                self.fail_writes -= 1
                return 500, {'code': 'internal_server_error', 'message': 'Boom.', 'data': {'status': 500}}

        match = re.fullmatch(r'/wp/v2/(posts|tags|categories)(?:/(\d+))?', path)
        if not match:
            return 404, {'code': 'rest_no_route', 'message': 'No route.', 'data': {'status': 404}}
        kind, item_id = match.group(1), match.group(2)
        store = {'posts': self.posts, 'tags': self.tags, 'categories': self.categories}[kind]
        if item_id is None:
            if method == 'GET':
                return self._list(kind, params)
            if method == 'POST' and kind != 'posts':
                return self._create(kind, body)
            return 404, {'code': 'rest_no_route', 'message': 'No route.', 'data': {'status': 404}}

        item = store.get(int(item_id))
        if item is None:
            return 404, {'code': 'rest_post_invalid_id' if kind == 'posts' else 'rest_term_invalid',
                         'message': 'Invalid ID.', 'data': {'status': 404}}
        if method == 'GET':
            return 200, copy.deepcopy(item)
        if method == 'POST' and kind == 'posts':
            for field in ('tags', 'categories'):
                if field in body:
                    item[field] = sorted(set(body[field]))
            if self.mangle_content:
                item['content']['raw'] = re.sub(r'<iframe.*?</iframe>', '', item['content']['raw'])
            self.ticks += 1
            item['modified_gmt'] = f'2026-11-24T{self.ticks // 3600:02d}:{self.ticks // 60 % 60:02d}:{self.ticks % 60:02d}'
            return 200, {'id': item['id'], 'tags': item['tags'], 'categories': item['categories'],
                         'modified_gmt': item['modified_gmt']}
        if method == 'POST':
            for field in ('name', 'slug', 'description'):
                if field in body:
                    item[field] = body[field]
            return 200, copy.deepcopy(item)
        if method == 'DELETE':
            del store[item['id']]
            for post in self.posts.values():
                if item['id'] in post.get(kind, []):
                    post[kind].remove(item['id'])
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

    @staticmethod
    def days_ago(days):
        return (timezone.now() - timedelta(days=days)).strftime('%Y-%m-%dT%H:%M:%S')

    def test_recent_sync_reads_only_recently_modified_posts(self):
        self.sync()
        self.wp.requests.clear()
        self.wp.add_post(5, title='Post 5 edited', tags=[1, 2], modified=self.days_ago(2))
        self.wp.add_post(300, title='Brand new', tags=[3], modified=self.days_ago(1))
        self.wp.add_post(6, title='Post 6 edited long ago', modified=self.days_ago(60))
        self.wp.add_tag(121, 'Not used by a recent post')
        del self.wp.posts[10]

        stats = self.sync(recent_days=30)
        self.assertFalse(stats.full)
        self.assertEqual(stats.recent_days, 30)
        self.assertEqual((stats.posts_checked, stats.posts_created, stats.posts_updated), (2, 1, 1))
        self.assertEqual(stats.requests, 2)
        self.assertIn('Recent sync (posts modified in the last 30 days): 2 found, 1 new, 1 changed.',
                      stats.summary())
        paths = [(path, p.get('_fields')) for m, path, p in self.wp.requests]
        self.assertEqual(paths, [('/wp/v2/posts', SWEEP_FIELDS), ('/wp/v2/posts', POST_FIELDS)])
        self.assertIn('modified_after', self.wp.requests[0][2])
        self.assertEqual(self.wp.requests[1][2]['include'], '5,300')

        self.assertEqual(WPPost.objects.get(site=self.site, wp_id=5).title, 'Post 5 edited')
        self.assertEqual(WPPost.objects.get(site=self.site, wp_id=300).title, 'Brand new')
        self.assertEqual(WPPost.objects.get(site=self.site, wp_id=6).title, 'Post 6')    # outside the window
        self.assertTrue(WPPost.objects.filter(site=self.site, wp_id=10).exists())        # only a full sync removes
        self.assertFalse(WPTag.objects.filter(site=self.site, wp_id=121).exists())       # nor the tag list

        stats = self.sync()
        self.assertEqual((stats.posts_deleted, stats.posts_updated), (1, 1))
        self.assertTrue(WPTag.objects.filter(site=self.site, wp_id=121).exists())

    def test_recent_sync_fetches_new_tags_its_posts_use(self):
        self.sync()
        self.wp.add_tag(202, 'Brand new tag')
        self.wp.add_post(301, tags=[202, 1], modified=self.days_ago(1))
        self.sync(recent_days=30)
        post = WPPost.objects.get(site=self.site, wp_id=301)
        self.assertEqual(sorted(post.tags.values_list('name', flat=True)), ['Brand new tag', 'Tag 1'])

    def test_recent_sync_with_nothing_recent(self):
        self.sync()
        self.site.refresh_from_db()
        before = self.site.last_synced_at
        stats = self.sync(recent_days=30)
        self.assertEqual((stats.posts_checked, stats.posts_fetched, stats.requests), (0, 0, 1))
        self.assertEqual(stats.posts_total, 251)
        self.site.refresh_from_db()
        self.assertGreater(self.site.last_synced_at, before)

    def test_first_sync_reads_everything_even_when_asked_for_recent(self):
        stats = self.sync(recent_days=30)
        self.assertTrue(stats.full)
        self.assertIsNone(stats.recent_days)
        self.assertEqual(stats.posts_total, 251)
        self.assertEqual(WPTag.objects.filter(site=self.site).count(), 121)

    def test_full_and_recent_together_is_refused(self):
        with self.assertRaises(ValueError):
            self.sync(full=True, recent_days=30)

    def test_command_recent_option(self):
        from django.core.management import call_command
        from django.core.management.base import CommandError
        self.sync()

        def run(*args):
            out = io.StringIO()
            with mock.patch('ai_lab_dtraleigh.management.commands.dtr_sync.get_client', return_value=self.client_):
                call_command('dtr_sync', '--site', 'dev', *args, stdout=out)
            return out.getvalue()

        self.wp.add_post(302, title='Last week', modified=self.days_ago(7))
        self.wp.add_post(303, title='Last month', modified=self.days_ago(20))
        self.assertIn(f'posts modified in the last {RECENT_DAYS} days): 2 found, 2 new', run('--recent'))
        self.wp.add_post(304, title='Yesterday', modified=self.days_ago(1))
        self.assertIn('posts modified in the last 3 days): 1 found, 1 new', run('--recent', '3'))
        with self.assertRaisesMessage(CommandError, 'at least 1 day'):
            run('--recent', '0')
        with self.assertRaises(CommandError):
            run('--recent', '--full')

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

    @override_settings(DTR_WP_WRITES_ENABLED=False)
    def test_index_lists_tools_and_badges(self):
        response = self.client.get(reverse('ai_lab_dtraleigh:index'))
        self.assertContains(response, 'Tag Enrichment')
        self.assertContains(response, reverse('ai_lab_dtraleigh:posts'))
        self.assertContains(response, '>DEV<')
        self.assertContains(response, 'DRY RUN')

    def test_page_title_and_styles_reach_the_head(self):
        # Blocks inside an {% include %} can't be overridden; they must live in base.html.
        html = self.client.get(reverse('ai_lab_dtraleigh:posts')).content.decode()
        head = html.split('</head>')[0]
        self.assertIn('<title>Tag Enrichment - Casa</title>', head)
        self.assertIn('.dtr-chip-on', head)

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

    def test_full_and_recent_sync_buttons(self):
        page = self.client.get(reverse('ai_lab_dtraleigh:posts')).content.decode()
        self.assertIn('name="mode" value="recent"', page)
        self.assertIn('Recent Sync', page)
        self.assertIn('name="mode" value="full"', page)
        self.assertIn('Full Sync', page)
        self.assertNotIn('Sync now', page)

        stats = mock.Mock(summary=mock.Mock(return_value='Recent sync: 2 found.'))
        with mock.patch('ai_lab_dtraleigh.views.sync_site', return_value=stats) as sync:
            response = self.client.post(reverse('ai_lab_dtraleigh:sync'), {'mode': 'recent'}, follow=True)
        sync.assert_called_once_with(self.dev, recent_days=RECENT_DAYS)
        self.assertContains(response, 'Recent sync: 2 found.')
        with mock.patch('ai_lab_dtraleigh.views.sync_site', return_value=stats) as sync:
            self.client.post(reverse('ai_lab_dtraleigh:sync'), {'mode': 'full'})
        sync.assert_called_once_with(self.dev)

    def test_sync_errors_are_shown(self):
        error = WordPressError('You are not currently logged in.', status=401, code='rest_not_logged_in',
                               method='GET', path='/wp/v2/tags')
        with mock.patch('ai_lab_dtraleigh.views.sync_site', side_effect=error):
            response = self.client.post(reverse('ai_lab_dtraleigh:sync'), follow=True)
        self.assertContains(response, 'rest_not_logged_in')
        with mock.patch('ai_lab_dtraleigh.views.sync_site', side_effect=MissingCredentials('Set DTR_DEV_WP_USER')):
            response = self.client.post(reverse('ai_lab_dtraleigh:sync'), follow=True)
        self.assertContains(response, 'Set DTR_DEV_WP_USER')


# -- Phase 2: finding duplicates ----------------------------------------------------

def fake_tag(wp_id, name, count=1):
    return SimpleNamespace(wp_id=wp_id, name=name, count=count)


class DuplicateFinderTests(SimpleTestCase):
    def test_normalization_matches_the_plans_examples(self):
        for a, b in [('capital blvd', 'capital boulevard'), ('Acorn', 'The Acorn'), ('Char Grill', 'Char-Grill'),
                     ('Greenway', 'greenways'), ('link apartment', 'Link Apartments'), ('Meetup', 'Meetups'),
                     ('rockford', 'The Rockford'), ("King's", 'Kings'), ('Oldham & Worth', 'Oldham and Worth'),
                     ("St. Mary's Street", "St Mary's St")]:
            with self.subTest(a=a, b=b):
                self.assertEqual(duplicates.normalize(a), duplicates.normalize(b))
        for a, b in [('301 Hillsborough', '320 Hillsborough'), ('Canes', 'Cranes'), ('The', 'Theater')]:
            with self.subTest(a=a, b=b):
                self.assertNotEqual(duplicates.normalize(a), duplicates.normalize(b))

    def test_exact_groups(self):
        tags = [fake_tag(1, 'Mural'), fake_tag(2, 'Murals'), fake_tag(3, 'Transit'), fake_tag(4, 'The Diner'),
                fake_tag(5, 'Diner')]
        groups = [[t.wp_id for t in g] for g in duplicates.find_exact_groups(tags)]
        self.assertCountEqual(groups, [[1, 2], [4, 5]])

    def test_typo_groups_skip_street_numbers_and_short_names(self):
        tags = [fake_tag(1, 'Citrix'), fake_tag(2, 'ctrix'), fake_tag(3, 'Smokey Hollow'), fake_tag(4, 'Smoky Hollow'),
                fake_tag(5, 'Bike Raleigh'), fake_tag(6, 'BikeRaleigh'), fake_tag(7, '301 Hillsborough'),
                fake_tag(8, '320 Hillsborough'), fake_tag(9, 'Bus'), fake_tag(10, 'Bar'), fake_tag(11, 'Union Station')]
        groups = [[t.wp_id for t in g] for g in duplicates.find_typo_groups(tags)]
        self.assertCountEqual(groups, [[1, 2], [3, 4], [5, 6]])

    def test_keeper_is_the_tag_with_most_posts(self):
        tags = [fake_tag(1, 'a', 2), fake_tag(2, 'b', 9), fake_tag(3, 'c', 9)]
        self.assertEqual(duplicates.best_keeper(tags).wp_id, 2)

    def test_slugs_match_wordpress(self):
        self.assertEqual(wp_slugify('Capital Boulevard'), 'capital-boulevard')
        self.assertEqual(wp_slugify('Transit/Transportation'), 'transit-transportation')
        self.assertEqual(wp_slugify("St. Mary's Street"), 'st-marys-street')
        self.assertEqual(wp_slugify('Seaboard + Person Street District'), 'seaboard-person-street-district')
        self.assertEqual(wp_slugify('Café Luna'), 'cafe-luna')

    def test_model_hints(self):
        calls = []

        def complete(messages, model=None, options=None, format=None):
            calls.append({'model': model, 'format': format, 'options': options, 'prompt': messages[0]['content']})
            return json.dumps({'groups': [
                {'tags': ['RUS Bus', 'Raleigh Union Station Bus Facility'], 'reason': 'Same facility.'},
                {'tags': ['Dix Park', 'Not a tag'], 'reason': 'Only one of these exists.'},
            ]})

        tags = [fake_tag(1, 'RUS Bus'), fake_tag(2, 'Raleigh Union Station Bus Facility'), fake_tag(3, 'Dix Park')]
        with override_settings(DTR_TAGGER_MODEL='test-model'):
            hints = duplicates.find_model_hints(tags, complete=complete)
        self.assertEqual([([t.wp_id for t in g], reason) for g, reason in hints], [([1, 2], 'Same facility.')])
        self.assertEqual((calls[0]['model'], calls[0]['format'], calls[0]['options']),
                         ('test-model', duplicates.HINT_SCHEMA, {'temperature': 0}))
        self.assertIn('RUS Bus (1)', calls[0]['prompt'])

    def test_a_reply_that_is_not_json_gives_no_hints(self):
        self.assertEqual(duplicates.find_model_hints([fake_tag(1, 'A')], complete=lambda *a, **k: 'Sorry.'), [])


class CompleteChatFormatTests(SimpleTestCase):
    def test_format_is_sent_only_when_given(self):
        from ai_lab_chatbot.mycroft import client as mycroft
        ollama = mock.Mock()
        ollama.chat.return_value = SimpleNamespace(message=SimpleNamespace(content=' {"groups": []} '))
        with mock.patch.object(mycroft, '_client', return_value=ollama), mock.patch.object(mycroft, 'log_ps'):
            reply = mycroft.complete_chat([{'role': 'user', 'content': 'x'}], format={'type': 'object'})
            self.assertEqual(reply, '{"groups": []}')
            self.assertEqual(ollama.chat.call_args.kwargs['format'], {'type': 'object'})
            mycroft.complete_chat([{'role': 'user', 'content': 'x'}])
            self.assertNotIn('format', ollama.chat.call_args.kwargs)


class FindCandidatesTests(TestCase):
    databases = DBS

    def setUp(self):
        self.site = Site.objects.get(key='dev')
        for wp_id, name, count in [(1, 'capital blvd', 1), (2, 'capital boulevard', 22), (3, 'Citrix', 3),
                                   (4, 'ctrix', 1), (5, 'survey', 1), (6, 'Government District', 8),
                                   (7, 'Glenwood South', 23), (8, 'Transit', 5)]:
            WPTag.objects.create(site=self.site, wp_id=wp_id, name=name, slug=wp_slugify(name), count=count)
        for wp_id, name in [(13, 'Restaurants'), (307, 'Downtown Culture'), (6, 'News'), (453, 'Data'),
                            (11, 'Planning DT Raleigh')]:
            WPCategory.objects.create(site=self.site, wp_id=wp_id, name=name, slug=wp_slugify(name))

    def test_finds_each_kind(self):
        self.assertEqual(find_candidates(self.site),
                         {'exact': 1, 'typo': 1, 'rename': 2, 'category': 2})
        merge = TagMerge.objects.get(site=self.site, found_by=TagMerge.EXACT)
        # The kept tag keeps its own name: case alone isn't a reason to rename.
        self.assertEqual((merge.tag_wp_ids, merge.keeper_wp_id, merge.final_name), ([1, 2], 2, 'capital boulevard'))
        self.assertFalse(TagMerge.objects.filter(site=self.site, found_by=TagMerge.CASE).exists())   # "survey"
        self.assertEqual(sorted(TagMerge.objects.filter(site=self.site, found_by=TagMerge.RENAME)
                                .values_list('final_name', flat=True)),
                         ['Capital District', 'Glenwood South District'])
        restaurants = CategoryConversion.objects.get(site=self.site, category_name='Restaurants')
        self.assertEqual((restaurants.tag_name, restaurants.fallback_wp_id), ('Restaurants', 307))

    def test_finding_again_adds_nothing_and_decisions_stick(self):
        find_candidates(self.site)
        self.assertEqual(sum(find_candidates(self.site).values()), 0)
        TagMerge.objects.filter(site=self.site, found_by=TagMerge.TYPO).update(status=TagMerge.DISMISSED)
        found = find_candidates(self.site)
        self.assertEqual(found['typo'], 0)
        self.assertEqual(TagMerge.objects.get(site=self.site, found_by=TagMerge.TYPO).status, TagMerge.DISMISSED)
        # Once Citrix/ctrix are "not duplicates", the lowercase "ctrix" isn't proposed for renaming either.
        self.assertNotIn('case', found)
        self.assertFalse(TagMerge.objects.filter(site=self.site, found_by=TagMerge.CASE).exists())

    def test_migration_0007_drops_only_undecided_capitalization_proposals(self):
        from importlib import import_module

        from django.apps import apps
        from django.db import connections
        drop = import_module('ai_lab_dtraleigh.migrations.0007_drop_capitalization_proposals').drop_undecided
        for wp_id, status in [(5, TagMerge.PROPOSED), (4, TagMerge.LATER), (1, TagMerge.APPROVED),
                              (2, TagMerge.APPLIED), (3, TagMerge.DISMISSED)]:
            TagMerge.objects.create(site=self.site, found_by=TagMerge.CASE, status=status, tag_wp_ids=[wp_id],
                                    signature=f'rename:{wp_id}', keeper_wp_id=wp_id, final_name='X')
        TagMerge.objects.create(site=self.site, found_by=TagMerge.RENAME, tag_wp_ids=[6], signature='rename:6',
                                keeper_wp_id=6, final_name='Capital District')
        drop(apps, SimpleNamespace(connection=connections['ai_lab']))
        self.assertCountEqual(TagMerge.objects.filter(site=self.site).values_list('found_by', 'status'),
                              [('case', 'approved'), ('case', 'applied'), ('case', 'dismissed'), ('rename', 'proposed')])

    def test_model_hints_are_added(self):
        def complete(messages, **kwargs):
            return json.dumps({'groups': [{'tags': ['Government District', 'Capital District'], 'reason': 'x'},
                                          {'tags': ['Transit', 'survey'], 'reason': 'Same?'}]})
        found = find_candidates(self.site, model_hints=True, complete=complete)
        self.assertEqual(found['model'], 1)
        self.assertEqual(TagMerge.objects.get(site=self.site, found_by=TagMerge.MODEL).tag_wp_ids, [5, 8])


# -- Phase 2: merges, renames, categories and undo, against the fake WordPress ----------

@override_settings(DTR_WP_WRITES_ENABLED=True)
class CleanupTestCase(TestCase):
    databases = DBS

    def setUp(self):
        self.site = Site.objects.get(key='dev')
        wp = self.wp = FakeWordPress()
        wp.add_tag(10, 'capital boulevard', description='The road')
        wp.add_tag(11, 'capital blvd')
        wp.add_tag(12, 'Transit')
        wp.add_tag(13, 'Union Station')
        wp.add_category(1, 'News')
        wp.add_category(2, 'Restaurants', description='Places to eat')
        wp.add_category(3, 'Downtown Culture')
        wp.add_post(101, title='Widening', tags=[10, 12], categories=[1])
        wp.add_post(102, title='Lunch', tags=[10], categories=[2], content='<p>Map</p><iframe src="m"></iframe>')
        wp.add_post(103, title='Traffic', tags=[11], categories=[2, 1])
        wp.add_post(104, title='Both', tags=[10, 11], categories=[1])
        wp.add_post(105, title='Station', tags=[13], categories=[3])
        self.wpc, _ = make_client(wp)
        sync_site(self.site, client=self.wpc)
        wp.requests.clear()
        wp.writes.clear()

    def snapshot(self):
        return {pid: (self.wp.names(pid), self.wp.names(pid, 'categories'), post['content']['raw'])
                for pid, post in self.wp.posts.items()}

    def approve_merge(self, ids, keeper, final):
        return TagMerge.objects.create(site=self.site, found_by=TagMerge.EXACT, status=TagMerge.APPROVED,
                                       tag_wp_ids=sorted(ids), signature=merge_signature(ids),
                                       keeper_wp_id=keeper, final_name=final)

    def approve_conversion(self, tag_name='Restaurants', fallback=3):
        return CategoryConversion.objects.create(site=self.site, category_wp_id=2, category_name='Restaurants',
                                                 tag_name=tag_name, fallback_wp_id=fallback,
                                                 status=CategoryConversion.APPROVED)

    def run_items(self, *, merges=(), conversions=(), dry_run=False):
        batches = queue_batches(self.site, merges=merges, conversions=conversions, dry_run=dry_run)
        for batch in batches:
            run_to_end(batch, self.wpc)
        return batches

    def undo(self, batch):
        return run_to_end(plan_undo(batch, dry_run=False), self.wpc)


class MergeTests(CleanupTestCase):
    def test_plan_moves_posts_then_deletes_then_renames(self):
        from ai_lab_dtraleigh.tagging.merge import plan_batch
        batch, = queue_batches(self.site, merges=[self.approve_merge([10, 11], 11, 'Capital Boulevard')])
        plan_batch(batch)
        self.assertEqual([(c.change_type, c.wp_id) for c in batch.changes.order_by('seq')],
                         [('post_terms', 101), ('post_terms', 102), ('post_terms', 104),
                          ('tag_delete', 10), ('tag_rename', 11)])
        self.assertEqual(batch.changes.get(change_type=Change.TAG_RENAME).intent,
                         {'name': 'Capital Boulevard', 'slug': 'capital-boulevard'})

    def test_merge(self):
        merge = self.approve_merge([10, 11], 11, 'Capital Boulevard')
        batch, = self.run_items(merges=[merge])
        self.assertEqual(batch.status, ChangeBatch.DONE, batch.error)
        self.assertEqual({pid: self.wp.names(pid) for pid in (101, 102, 103, 104)},
                         {101: ['Capital Boulevard', 'Transit'], 102: ['Capital Boulevard'],
                          103: ['Capital Boulevard'], 104: ['Capital Boulevard']})
        self.assertNotIn(10, self.wp.tags)
        self.assertEqual(self.wp.tags[11]['slug'], 'capital-boulevard')
        # casa's copy follows along without a sync.
        self.assertFalse(WPTag.objects.filter(site=self.site, wp_id=10).exists())
        self.assertEqual(WPTag.objects.get(site=self.site, wp_id=11).name, 'Capital Boulevard')
        self.assertEqual(sorted(WPPost.objects.get(site=self.site, wp_id=101).tags.values_list('wp_id', flat=True)),
                         [11, 12])
        merge.refresh_from_db()
        self.assertEqual(merge.status, TagMerge.APPLIED)
        # "capital boulevard" differs from the final name only in case, so only the old keeper name gets an alias.
        self.assertEqual([(r.phrase, r.target_wp_id) for r in TagRule.objects.filter(site=self.site)],
                         [('capital blvd', 11)])

    def test_changes_made_in_wordpress_meanwhile_are_kept(self):
        from ai_lab_dtraleigh.tagging.merge import plan_batch
        batch, = queue_batches(self.site, merges=[self.approve_merge([10, 11], 11, 'capital blvd')], dry_run=False)
        plan_batch(batch)
        self.wp.posts[101]['tags'].append(13)   # someone adds a tag in WordPress...
        self.wp.posts[105]['tags'].append(10)   # ...and puts the old tag on another post
        run_to_end(batch, self.wpc)
        self.assertEqual(batch.status, ChangeBatch.DONE, batch.error)
        self.assertEqual(self.wp.names(101), ['Transit', 'Union Station', 'capital blvd'])
        self.assertEqual(self.wp.names(105), ['Union Station', 'capital blvd'])
        self.assertIn('still had', batch.changes.get(wp_id=105).label)

    def test_undo_restores_tags_slugs_and_posts(self):
        before = self.snapshot()
        terms = {t['name']: (t['slug'], t['description']) for t in self.wp.tags.values()}
        merge = self.approve_merge([10, 11], 11, 'Capital Boulevard')
        batch, = self.run_items(merges=[merge])
        undo = self.undo(batch)
        self.assertEqual(undo.status, ChangeBatch.DONE, undo.error)
        self.assertEqual(self.snapshot(), before)
        self.assertEqual({t['name']: (t['slug'], t['description']) for t in self.wp.tags.values()}, terms)
        recreated = undo.remap['tags:10']
        self.assertNotEqual(recreated, 10)
        self.assertTrue(WPTag.objects.filter(site=self.site, wp_id=recreated, name='capital boulevard').exists())
        self.assertFalse(TagRule.objects.filter(site=self.site).exists())
        batch.refresh_from_db()
        merge.refresh_from_db()
        self.assertIsNotNone(batch.undone_at)
        self.assertEqual(merge.status, TagMerge.UNDONE)
        with self.assertRaises(BatchError):
            plan_undo(batch, dry_run=False)

    def test_dry_run_sends_nothing_and_changes_nothing_in_casa(self):
        merge = self.approve_merge([10, 11], 11, 'Capital Boulevard')
        before = self.snapshot()
        batch, = self.run_items(merges=[merge], dry_run=True)
        self.assertEqual(batch.status, ChangeBatch.DONE, batch.error)
        self.assertEqual(self.wp.writes, [])
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(batch.changes.filter(status=Change.DONE).count(), 5)
        self.assertTrue(WPTag.objects.filter(site=self.site, wp_id=10).exists())
        merge.refresh_from_db()
        self.assertEqual(merge.status, TagMerge.APPROVED)
        self.assertFalse(TagRule.objects.exists())
        with self.assertRaises(BatchError):
            plan_undo(batch)

    @override_settings(DTR_WP_WRITES_ENABLED=False)
    def test_kill_switch_blocks_a_real_batch(self):
        batch, = queue_batches(self.site, merges=[self.approve_merge([10, 11], 11, 'capital blvd')], dry_run=False)
        with self.assertRaises(BatchError):
            run_batch(batch, self.wpc)
        self.assertEqual(self.wp.requests, [])

    def test_posts_already_as_planned_are_skipped(self):
        from ai_lab_dtraleigh.tagging.merge import plan_batch
        batch, = queue_batches(self.site, merges=[self.approve_merge([10, 11], 11, 'capital blvd')], dry_run=False)
        plan_batch(batch)
        self.wp.posts[102]['tags'] = [11]   # fixed by hand in the meantime
        run_to_end(batch, self.wpc)
        self.assertEqual(batch.changes.get(wp_id=102).status, Change.SKIPPED)
        self.assertFalse(any(path == '/wp/v2/posts/102' for _, path, _, _ in self.wp.writes))

    def test_a_failed_write_stops_the_batch_and_it_resumes(self):
        batch, = queue_batches(self.site, merges=[self.approve_merge([10, 11], 11, 'capital blvd')], dry_run=False)
        self.wp.fail_writes = 1
        run_to_end(batch, self.wpc)
        self.assertEqual(batch.status, ChangeBatch.FAILED)
        self.assertIn('Boom', batch.error)
        self.assertEqual(batch.changes.filter(status=Change.PENDING).count(), 4)
        run_to_end(batch, self.wpc)
        self.assertEqual(batch.status, ChangeBatch.DONE, batch.error)
        self.assertNotIn(10, self.wp.tags)

    def test_a_running_batch_cannot_be_run_twice(self):
        batch, = queue_batches(self.site, merges=[self.approve_merge([10, 11], 11, 'capital blvd')], dry_run=True)
        ChangeBatch.objects.filter(pk=batch.pk).update(locked_until=timezone.now() + timedelta(seconds=60))
        with self.assertRaisesMessage(BatchError, 'already running'):
            run_batch(batch, self.wpc)

    def test_rename(self):
        merge = TagMerge.objects.create(site=self.site, found_by=TagMerge.RENAME, status=TagMerge.APPROVED,
                                        tag_wp_ids=[13], signature='rename:13', keeper_wp_id=13,
                                        final_name='Union Station District')
        batch, = self.run_items(merges=[merge])
        self.assertEqual(batch.kind, ChangeBatch.RENAME)
        self.assertEqual((self.wp.tags[13]['name'], self.wp.tags[13]['slug']),
                         ('Union Station District', 'union-station-district'))
        self.assertEqual(TagRule.objects.get(site=self.site).phrase, 'Union Station')

    def test_case_only_rename_keeps_the_slug(self):
        # No longer proposed, but "Rename another tag" can still make one, and earlier approvals can still run.
        merge = TagMerge.objects.create(site=self.site, found_by=TagMerge.RENAME, status=TagMerge.APPROVED,
                                        tag_wp_ids=[11], signature='rename:11', keeper_wp_id=11,
                                        final_name='Capital Blvd')
        self.run_items(merges=[merge])
        self.assertEqual((self.wp.tags[11]['name'], self.wp.tags[11]['slug']), ('Capital Blvd', 'capital-blvd'))
        self.assertEqual([w[3] for w in self.wp.writes if w[1] == '/wp/v2/tags/11'], [{'name': 'Capital Blvd'}])
        self.assertFalse(TagRule.objects.exists())

    def test_problems_stop_planning(self):
        merge = self.approve_merge([10, 11], 11, 'Transit')   # another tag's name
        self.assertIn('already has this name', ' '.join(preview_merge(merge).problems))
        batch, = queue_batches(self.site, merges=[merge], dry_run=True)
        run_to_end(batch, self.wpc)
        self.assertEqual(batch.status, ChangeBatch.FAILED)
        self.assertEqual(self.wp.requests, [])


class CategoryConversionTests(CleanupTestCase):
    def test_preview(self):
        p = preview_conversion(self.approve_conversion())
        self.assertEqual((p.post_count, p.fallback_count, p.tag, p.ok), (2, 1, None, True))
        no_fallback = CategoryConversion(site=self.site, category_wp_id=2, category_name='Restaurants',
                                         tag_name='Restaurants')
        self.assertIn('Choose', ' '.join(preview_conversion(no_fallback).problems))

    def test_convert_to_a_new_tag(self):
        batch, = self.run_items(conversions=[self.approve_conversion()])
        self.assertEqual(batch.status, ChangeBatch.DONE, batch.error)
        self.assertNotIn(2, self.wp.categories)
        self.assertEqual(self.wp.names(102), ['Restaurants', 'capital boulevard'])
        self.assertEqual(self.wp.names(102, 'categories'), ['Downtown Culture'])   # its only category was converted
        self.assertEqual(self.wp.names(103, 'categories'), ['News'])
        self.assertIn('Restaurants', self.wp.names(103))
        self.assertTrue(all(post['categories'] for post in self.wp.posts.values()))
        self.assertFalse(WPCategory.objects.filter(site=self.site, wp_id=2).exists())
        self.assertTrue(WPTag.objects.filter(site=self.site, name='Restaurants').exists())

    def test_undo_restores_the_category_and_removes_the_new_tag(self):
        before = self.snapshot()
        batch, = self.run_items(conversions=[self.approve_conversion()])
        new_tag = batch.remap['tags:-1']
        undo = self.undo(batch)
        self.assertEqual(undo.status, ChangeBatch.DONE, undo.error)
        self.assertEqual(self.snapshot(), before)
        restored = self.wp.categories[undo.remap['categories:2']]
        self.assertEqual((restored['name'], restored['slug'], restored['description']),
                         ('Restaurants', 'restaurants', 'Places to eat'))
        self.assertNotIn(new_tag, self.wp.tags)

    def test_joining_an_existing_tag_and_undo_keeps_that_tag(self):
        self.wp.add_tag(14, 'Restaurants')
        self.wp.posts[105]['tags'].append(14)
        sync_site(self.site, client=self.wpc, full=True)
        before = self.snapshot()
        batch, = self.run_items(conversions=[self.approve_conversion()])
        self.assertFalse(batch.changes.filter(change_type=Change.TAG_CREATE).exists())
        self.assertEqual(self.wp.names(102), ['Restaurants', 'capital boulevard'])
        undo = self.undo(batch)
        self.assertEqual(undo.status, ChangeBatch.DONE, undo.error)
        self.assertIn(14, self.wp.tags)
        self.assertEqual(self.snapshot(), before)


class WriteTestLogTests(TestCase):
    databases = DBS

    @override_settings(DTR_WP_WRITES_ENABLED=True)
    def test_write_test_goes_through_the_change_log(self):
        wp = FakeWordPress()
        wp.add_tag(1, 'Transit')
        wp.add_post(11184, title='Embeds', tags=[1], content='<p>Map</p><iframe src="m"></iframe>')
        client, _ = make_client(wp)
        site = Site.objects.get(key='dev')
        sync_site(site, client=client)
        results = checks.run_write_test(client, site)
        self.assertEqual([c.name for c in results if c.ok is False], [])
        merge_batch = ChangeBatch.objects.get(site=site, kind=ChangeBatch.WRITE_TEST)
        self.assertEqual(merge_batch.status, ChangeBatch.DONE)
        self.assertIsNotNone(merge_batch.undone_at)
        self.assertEqual(ChangeBatch.objects.get(undo_of=merge_batch).status, ChangeBatch.DONE)
        self.assertEqual(wp.posts[11184]['tags'], [1])
        self.assertEqual([t['name'] for t in wp.tags.values()], ['Transit'])
        self.assertEqual(sorted(WPTag.objects.filter(site=site).values_list('name', flat=True)), ['Transit'])
        self.assertFalse(TagRule.objects.exists())

    def test_migrations_are_applied_in_tests(self):
        self.assertEqual(checks.pending_migrations(), [])

    @override_settings(DTR_WP_WRITES_ENABLED=True)
    def test_unapplied_migrations_stop_it_before_any_request(self):
        client, transport = make_client(FakeWordPress())
        with mock.patch.object(checks, 'pending_migrations', return_value=['0003_cleanup_and_change_log']):
            results = checks.run_write_test(client, Site.objects.get(key='dev'))
        self.assertEqual([(c.name, c.ok) for c in results], [('casa database up to date', False)])
        self.assertIn('migrate ai_lab_dtraleigh --database=ai_lab', results[0].detail)
        self.assertEqual(transport.sent, [])

    @override_settings(DTR_WP_WRITES_ENABLED=True)
    def test_a_database_error_still_cleans_up_and_reports(self):
        # What happened on the server when migration 0003 hadn't been applied.
        from django.db import ProgrammingError
        wp = FakeWordPress()
        wp.add_tag(1, 'Transit')
        wp.add_post(11184, title='Embeds', tags=[1], content='<p>Map</p><iframe src="m"></iframe>')
        client, _ = make_client(wp)
        site = Site.objects.get(key='dev')
        sync_site(site, client=client)
        error = ProgrammingError('relation "ai_lab_dtraleigh_tagmerge" does not exist')
        with mock.patch.object(checks.TagMerge.objects, 'create', side_effect=error), \
                self.assertLogs('ai_lab_dtraleigh.wordpress.checks', 'ERROR'):
            results = checks.run_write_test(client, site)
        failed = {c.name: c.detail for c in results if c.ok is False}
        self.assertEqual(list(failed), ['Round trip'])
        self.assertIn('ProgrammingError', failed['Round trip'])
        self.assertIn('Clean-up: original tags restored', [c.name for c in results if c.ok])
        self.assertEqual(wp.posts[11184]['tags'], [1])
        self.assertEqual([t['name'] for t in wp.tags.values()], ['Transit'])


class SetPostTermsTests(SimpleTestCase):
    def test_tags_and_categories_go_in_one_request(self):
        client, transport = make_client(lambda request: (200, {'id': 9, 'tags': [1], 'categories': [3]}))
        with override_settings(DTR_WP_WRITES_ENABLED=True):
            client.set_post_terms(9, tags=[1], categories=[3], dry_run=False)
        _, _, params, body = parse(transport.sent[0])
        self.assertEqual((len(transport.sent), body, params['_fields']),
                         (1, {'tags': [1], 'categories': [3]}, 'id,tags,categories,modified_gmt'))


# -- Phase 2: pages and commands ---------------------------------------------------

@override_settings(DTR_WP_WRITES_ENABLED=False)
class CleanupViewTests(CleanupTestCase):
    def setUp(self):
        super().setUp()
        self.client.force_login(get_user_model().objects.create_user('staff', is_staff=True))
        patcher = mock.patch('ai_lab_dtraleigh.views_cleanup.WordPressClient.for_site', return_value=self.wpc)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_pages_need_staff(self):
        self.client.force_login(get_user_model().objects.create_user('someone'))
        for name in ('cleanup', 'apply', 'changes'):
            self.assertEqual(self.client.get(reverse(f'ai_lab_dtraleigh:{name}')).status_code, 403)

    def test_find_and_decide(self):
        url = reverse('ai_lab_dtraleigh:cleanup')
        self.client.post(url, {'action': 'find'})
        merge = TagMerge.objects.get(site=self.site, found_by=TagMerge.EXACT)
        self.assertContains(self.client.get(url), 'capital boulevard')
        self.client.post(url, {'action': 'decide', 'merge': merge.pk, 'decision': 'merge', 'keeper': 11,
                               'final_name': 'Capital Boulevard'})
        merge.refresh_from_db()
        self.assertEqual((merge.status, merge.keeper_wp_id, merge.final_name, merge.decided_by_username),
                         (TagMerge.APPROVED, 11, 'Capital Boulevard', 'staff'))

        other = TagMerge.objects.create(site=self.site, found_by=TagMerge.MANUAL, tag_wp_ids=[10, 12],
                                        signature='10,12', keeper_wp_id=12, final_name='Transit')
        response = self.client.post(url, {'action': 'decide', 'merge': other.pk, 'decision': 'merge',
                                          'keeper': 12, 'final_name': 'Transit'}, follow=True)
        self.assertContains(response, 'already in another approved group')
        other.refresh_from_db()
        self.assertEqual(other.status, TagMerge.PROPOSED)

    def test_manual_merge_rename_and_categories(self):
        url = reverse('ai_lab_dtraleigh:cleanup')
        self.client.post(url, {'action': 'manual_merge', 'names': 'Transit, union station'})
        self.assertEqual(TagMerge.objects.get(site=self.site, found_by=TagMerge.MANUAL).tag_wp_ids, [12, 13])
        self.client.post(url, {'action': 'rename', 'tag': 'union station', 'new_name': 'Union Station District'})
        rename = TagMerge.objects.get(site=self.site, signature='rename:13')
        self.assertEqual((rename.status, rename.final_name), (TagMerge.APPROVED, 'Union Station District'))
        conversion = CategoryConversion.objects.create(site=self.site, category_wp_id=2, category_name='Restaurants',
                                                       tag_name='Restaurants')
        self.client.post(url, {'action': 'categories', 'decision': 'approve', 'selected': [conversion.pk],
                               f'fallback_{conversion.pk}': 3, f'tag_name_{conversion.pk}': 'Food'})
        conversion.refresh_from_db()
        self.assertEqual((conversion.status, conversion.fallback_wp_id, conversion.tag_name),
                         (CategoryConversion.APPROVED, 3, 'Food'))

    def test_dry_run_from_the_apply_page(self):
        merge = self.approve_merge([10, 11], 11, 'Capital Boulevard')
        page = self.client.get(reverse('ai_lab_dtraleigh:apply'))
        self.assertContains(page, 'Merge capital blvd, capital boulevard into')
        self.assertContains(page, 'Dry run only')
        response = self.client.post(reverse('ai_lab_dtraleigh:apply'), {'mode': 'dry_run', 'merge': [merge.pk]})
        batch = ChangeBatch.objects.get(site=self.site)
        self.assertTrue(batch.dry_run)
        self.assertRedirects(response, reverse('ai_lab_dtraleigh:changes') + f'?run={batch.pk}',
                             fetch_redirect_response=False)
        self.assertContains(self.client.get(reverse('ai_lab_dtraleigh:changes') + f'?run={batch.pk}'),
                            f'dtrRunBatches([{batch.pk}]')
        progress = self.client.post(reverse('ai_lab_dtraleigh:batch_run', args=[batch.pk]),
                                    HTTP_ACCEPT='application/json').json()
        self.assertEqual((progress['status'], progress['finished'], progress['done'], progress['total']),
                         ('done', True, 5, 5))
        self.assertEqual(self.wp.writes, [])
        detail = self.client.get(reverse('ai_lab_dtraleigh:batch', args=[batch.pk]))
        self.assertContains(detail, 'Would send')
        self.assertContains(detail, 'delete capital boulevard')

    def test_apply_refuses_writes_when_they_are_off(self):
        merge = self.approve_merge([10, 11], 11, 'Capital Boulevard')
        response = self.client.post(reverse('ai_lab_dtraleigh:apply'), {'mode': 'apply', 'merge': [merge.pk]},
                                    follow=True)
        self.assertContains(response, 'Writes are off')
        self.assertFalse(ChangeBatch.objects.exists())

    @override_settings(DTR_WP_WRITES_ENABLED=True)
    def test_apply_and_undo_through_the_pages(self):
        merge = self.approve_merge([10, 11], 11, 'Capital Boulevard')
        before = self.snapshot()
        self.client.post(reverse('ai_lab_dtraleigh:apply'), {'mode': 'apply', 'merge': [merge.pk]})
        batch = ChangeBatch.objects.get(site=self.site)
        self.assertFalse(batch.dry_run)
        self.client.post(reverse('ai_lab_dtraleigh:batch_run', args=[batch.pk]))
        batch.refresh_from_db()
        self.assertEqual(batch.status, ChangeBatch.DONE, batch.error)
        self.assertNotIn(10, self.wp.tags)

        response = self.client.post(reverse('ai_lab_dtraleigh:batch_undo', args=[batch.pk]), {'mode': 'apply'})
        undo = ChangeBatch.objects.get(undo_of=batch)
        self.assertRedirects(response, reverse('ai_lab_dtraleigh:batch', args=[undo.pk]), fetch_redirect_response=False)
        self.assertFalse(undo.dry_run)
        self.assertEqual(self.snapshot()[101][0], ['Capital Boulevard', 'Transit'])   # nothing sent until it runs
        self.client.post(reverse('ai_lab_dtraleigh:batch_run', args=[undo.pk]))
        self.assertEqual(self.snapshot(), before)
        self.assertContains(self.client.get(reverse('ai_lab_dtraleigh:changes')), 'undone')


class ApplyCommandTests(CleanupTestCase):
    def call(self, *args):
        from django.core.management import call_command
        out = io.StringIO()
        with mock.patch('ai_lab_dtraleigh.management.commands.dtr_apply.get_client', return_value=self.wpc):
            call_command('dtr_apply', '--site', 'dev', *args, stdout=out)
        return out.getvalue()

    def test_dry_run_by_default(self):
        self.approve_merge([10, 11], 11, 'Capital Boulevard')
        self.assertIn('Dry run: nothing was sent', self.call())
        self.assertEqual(self.wp.writes, [])

    def test_commit_and_undo(self):
        self.approve_merge([10, 11], 11, 'Capital Boulevard')
        before = self.snapshot()
        self.call('--commit')
        batch = ChangeBatch.objects.get(site=self.site, dry_run=False)
        self.assertNotIn(10, self.wp.tags)
        self.call('--undo', str(batch.pk), '--commit')
        self.assertEqual(self.snapshot(), before)

    @override_settings(DTR_WP_WRITES_ENABLED=False)
    def test_commit_needs_writes_on(self):
        from django.core.management.base import CommandError
        self.approve_merge([10, 11], 11, 'Capital Boulevard')
        with self.assertRaisesMessage(CommandError, 'DTR_WP_WRITES_ENABLED'):
            self.call('--commit')


class MergeKeepsRulesPointingAtTags(CleanupTestCase):
    def test_merge_moves_rules_and_districts_and_undo_follows_the_recreated_tag(self):
        group = TagGroup.objects.create(site=self.site, name='Districts')
        member = group.members.create(name='Capital Boulevard District', tag_wp_id=10)
        rule = TagRule.objects.create(site=self.site, rule_type=TagRule.IMPLIES, source_wp_id=10, target_wp_id=13,
                                      target_name='Union Station')
        golden = GoldenPost.objects.create(post=WPPost.objects.get(site=self.site, wp_id=104), base_tag_ids=[10, 11],
                                           tag_wp_ids=[10, 11, 12])
        batch, = self.run_items(merges=[self.approve_merge([10, 11], 11, 'Capital Boulevard')])
        for obj in (rule, member, golden):
            obj.refresh_from_db()
        self.assertEqual((rule.source_wp_id, member.tag_wp_id), (11, 11))
        self.assertEqual((golden.base_tag_ids, golden.tag_wp_ids), ([11], [11, 12]))
        undo = self.undo(batch)
        for obj in (rule, member, golden):
            obj.refresh_from_db()
        recreated = undo.remap['tags:10']
        self.assertEqual((rule.source_wp_id, member.tag_wp_id), (recreated, recreated))
        self.assertEqual((golden.base_tag_ids, golden.tag_wp_ids), (sorted([recreated, 11]), sorted([recreated, 11, 12])))


# -- Phase 3: rules, districts and suggestions -------------------------------------

from ai_lab_dtraleigh.models import (  # noqa: E402
    GoldenPost, GroupGuess, SuggestedTag, Suggestion, TagGroup, TagGroupMember,
)
from ai_lab_dtraleigh.tagging import districts as district_tools  # noqa: E402
from ai_lab_dtraleigh.tagging.candidates import MentionIndex  # noqa: E402
from ai_lab_dtraleigh.tagging.evaluate import evaluate, evaluate_holds  # noqa: E402
from ai_lab_dtraleigh.tagging.prompts import SCHEMA  # noqa: E402
from ai_lab_dtraleigh.tagging.rules import RuleSet, TagRef  # noqa: E402
from ai_lab_dtraleigh.tagging.suggest import Engine, generate, reapply, stale_reasons, suggest  # noqa: E402
from ai_lab_dtraleigh.tagging.text import image_text, linked_tag_slugs  # noqa: E402


class ImageAndLinkTextTests(SimpleTestCase):
    def test_alt_text_and_file_names(self):
        raw = ('<img src="https://s3.example/2026/10/ralcon_Oct_26_nc_education_campus-1024x683.jpg" alt="">'
               '<img alt="Photo of Oldham &amp; Worth" src="/up/chartersquare3.jpg">'
               '<img src="/up/b14865fb51e5936bc8c4f16d040a22ec5f10a13d.png">')
        self.assertEqual(image_text(raw), (['Photo of Oldham & Worth'], ['nc education campus', 'chartersquare']))

    def test_links_to_tag_pages(self):
        raw = ('<a href="https://dtraleigh.com/tag/union-station/">x</a> <a href="https://dev.dtraleigh.com/tag/moore-square">y</a>'
               ' <a href="/tag/union-station/">again</a> <a href="https://dtraleigh.com/category/news/">news</a>'
               ' <a href="https://example.com/tag/other/">elsewhere</a>')
        self.assertEqual(linked_tag_slugs(raw), ['union-station', 'moore-square'])


class Phase3TestCase(TestCase):
    databases = DBS
    TAGS = [
        (1, 'Moore Square', 30), (2, 'Union Station', 38), (3, 'Transit', 20), (4, 'Charter Square', 19),
        (5, 'The Dillon', 12), (6, 'Warehouse District', 16), (7, 'Government District', 8), (8, 'Parking', 9),
        (9, 'video', 5), (10, 'Restaurants', 23), (11, 'Citrix', 4), (12, 'Tiny Spot', 1),
        (13, 'Fayetteville Street', 23), (14, 'Warehouse', 1),
    ]

    def setUp(self):
        self.site = Site.objects.get(key='dev')
        self.tags = {name: WPTag.objects.create(site=self.site, wp_id=wp_id, name=name, slug=wp_slugify(name),
                                                count=count)
                     for wp_id, name, count in self.TAGS}
        WPCategory.objects.create(site=self.site, wp_id=1, name='News', slug='news')
        WPCategory.objects.create(site=self.site, wp_id=2, name='Restaurants', slug='restaurants')
        self.post = self.make_post(500, 'The Dillon is open',
                                   '<p>Parking is free. The Dillon opened near Union Station.</p>', tags=['Transit'])

    def make_post(self, wp_id, title, raw, tags=(), categories=('News',)):
        post = WPPost.objects.create(site=self.site, wp_id=wp_id, title=title, status='publish', date_gmt=timezone.now(),
                                     content_raw=raw, content_text=html_to_text(raw), content_hash=content_hash(raw),
                                     synced_at=timezone.now())
        post.tags.set([self.tags[n] for n in tags])
        post.categories.set(WPCategory.objects.filter(site=self.site, name__in=categories))
        return post

    def fresh(self, post):
        return WPPost.objects.select_related('site').prefetch_related('tags', 'categories').get(pk=post.pk)

    @staticmethod
    def fake(reply):
        """Stands in for complete_chat: records each call and answers `reply` (a dict, a string, or a function)."""
        def complete(messages, model=None, options=None, format=None):
            complete.calls.append({'messages': messages, 'model': model, 'options': options, 'format': format})
            data = reply(messages) if callable(reply) else reply
            if isinstance(data, Exception):
                raise data
            return data if isinstance(data, str) else json.dumps(data)
        complete.calls = []
        return complete

    @staticmethod
    def answer(tags=(), new_tags=(), groups=(), flags=()):
        entry = lambda name: {'name': name, 'reason': f'about {name}'}  # noqa: E731
        return {'tags': [entry(n) for n in tags], 'new_tags': [entry(n) for n in new_tags],
                'groups': [{'group': 'Districts', **entry(n)} for n in groups], 'flags': [entry(n) for n in flags]}

    def items(self, result):
        return {(it.kind, it.ref.name): (it.source, it.selected) for it in result.items}


class MentionTests(Phase3TestCase):
    def found(self, text, files=()):
        index = MentionIndex(WPTag.objects.filter(site=self.site))
        return sorted({t.name for t in index.in_text(text).values()} | {t.name for t in index.in_file_names(files).values()})

    def test_names_of_several_words_match_in_any_case(self):
        self.assertEqual(self.found('A walk around moore square.'), ['Moore Square'])

    def test_one_word_names_need_a_capital_mid_sentence(self):
        self.assertEqual(self.found('Parking is free.'), [])          # first word of a sentence
        self.assertEqual(self.found('There is free parking.'), [])     # lowercase
        self.assertEqual(self.found('The new Parking deck opened.'), ['Parking'])

    def test_leading_the_is_optional_and_the_longest_name_wins(self):
        self.assertEqual(self.found('We toured Dillon today.'), ['The Dillon'])
        self.assertEqual(self.found('It is in the Warehouse District now.'), ['Warehouse District'])

    def test_file_names(self):
        self.assertEqual(self.found('', files=['chartersquare', 'citrix lobby']), ['Charter Square', 'Citrix'])


class RuleEngineTests(Phase3TestCase):
    def rule(self, rule_type, **fields):
        return TagRule.objects.create(site=self.site, rule_type=rule_type, **fields)

    def test_alias_matches_whole_words(self):
        self.rule(TagRule.ALIAS, phrase='RUS', target_wp_id=2, target_name='Union Station')
        rules = RuleSet(self.site)
        self.assertEqual([r.name for r, _, _ in rules.find_aliases('The RUS bus hall')], ['Union Station'])
        self.assertEqual(rules.find_aliases('RUSH hour'), [])

    def test_implies_follows_chains_to_new_tags(self):
        self.rule(TagRule.IMPLIES, source_wp_id=4, target_wp_id=13, target_name='Fayetteville Street')
        self.rule(TagRule.IMPLIES, source_wp_id=13, target_name='Fayetteville Street District')
        rules = RuleSet(self.site)
        implied = rules.implied([TagRef(4, 'Charter Square')])
        self.assertEqual([(r.wp_id, r.name, because.name) for r, because, _ in implied],
                         [(13, 'Fayetteville Street', 'Charter Square'),
                          (None, 'Fayetteville Street District', 'Fayetteville Street')])

    def test_never_and_category_names(self):
        self.rule(TagRule.NEVER, target_wp_id=9, target_name='video')
        rules = RuleSet(self.site)
        self.assertTrue(rules.is_never(TagRef(9, 'video')))
        self.assertTrue(rules.is_never(TagRef(10, 'Restaurants')))   # same name as a category
        self.assertFalse(rules.is_never(TagRef(2, 'Union Station')))
        off = RuleSet(self.site, use_rules=False)
        self.assertFalse(off.is_never(TagRef(9, 'video')))
        self.assertTrue(off.is_never(TagRef(10, 'Restaurants')))

    def test_hashes(self):
        before = RuleSet(self.site)
        self.rule(TagRule.ALIAS, phrase='RUS', target_wp_id=2, target_name='Union Station')
        alias = RuleSet(self.site)
        self.assertNotEqual(alias.rules_hash(), before.rules_hash())
        self.assertEqual(alias.prompt_hash('v1'), before.prompt_hash('v1'))
        self.rule(TagRule.GUIDANCE, text='Prefer Transit over Bus.')
        self.assertNotEqual(RuleSet(self.site).prompt_hash('v1'), before.prompt_hash('v1'))


class SuggestionPipelineTests(Phase3TestCase):
    def setUp(self):
        super().setUp()
        district_tools.setup_districts(self.site)

    def test_the_prompt(self):
        complete = self.fake(self.answer())
        suggest(self.fresh(self.post), Engine(self.site), complete=complete)
        call, = complete.calls
        prompt = call['messages'][0]['content']
        self.assertEqual((call['format'], call['options']), (SCHEMA, {'temperature': 0, 'num_predict': 4096}))
        listed = prompt.split('Existing tags you may choose from')[1].split('The post:')[0]
        self.assertIn('- Union Station (38)', listed)
        self.assertNotIn('Tiny Spot', listed)             # used once and not in the post
        self.assertNotIn('video', listed)                 # a Never rule
        self.assertNotIn('Restaurants', listed)           # named like a category
        self.assertNotIn('- Transit', listed)             # the post already has it...
        self.assertIn('Current tags: Transit', prompt)    # ...so it's listed there instead
        self.assertNotIn('Warehouse District (16)', listed)
        self.assertIn('- Warehouse District: West of downtown', prompt)   # districts are a group, with descriptions
        self.assertIn('- Government District: State Capitol', prompt)     # Capital District uses this tag for now

    @mock.patch('ai_lab_dtraleigh.tagging.suggest.SHOW_INFERRED', True)
    @mock.patch('ai_lab_dtraleigh.tagging.suggest.SHOW_FLAGS', True)
    def test_the_answer_is_checked(self):
        reply = self.answer(tags=['Union Station', 'Made Up Place', 'Transit', 'Tiny Spot'],
                            new_tags=['Dillon Plaza', 'citrix'], groups=['Warehouse District'], flags=['Transit'])
        result = suggest(self.fresh(self.post), Engine(self.site), complete=self.fake(reply))
        self.assertEqual(self.items(result), {
            ('add', 'Union Station'): ('model', True),
            ('add', 'Citrix'): ('model', True),           # "new", but it exists
            ('add', 'The Dillon'): ('mention', False),
            ('add', 'Warehouse District'): ('inferred', False),
            ('add', 'Dillon Plaza'): ('new', False),
            ('flag', 'Transit'): ('model', False),
        })
        self.assertEqual(sorted(d['name'] for d in result.dropped), ['Made Up Place', 'Tiny Spot'])

    def test_district_picks_and_flags_are_hidden_by_default(self):
        # A district named in "groups" or in the plain tag list is hidden either way.
        reply = self.answer(tags=['Union Station', 'Government District'], groups=['Warehouse District'],
                            flags=['Transit'])
        result = suggest(self.fresh(self.post), Engine(self.site), complete=self.fake(reply))
        self.assertEqual(self.items(result), {('add', 'Union Station'): ('model', True),
                                              ('add', 'The Dillon'): ('mention', False)})
        self.assertEqual(result.dropped, [])

    def test_implies_rules_apply_to_the_model_s_picks(self):
        TagRule.objects.create(site=self.site, rule_type=TagRule.IMPLIES, source_wp_id=2, target_wp_id=6,
                               target_name='Warehouse District')
        engine = Engine(self.site, hold_model_implied=False)
        result = suggest(self.fresh(self.post), engine, complete=self.fake(self.answer(tags=['Union Station'])))
        self.assertEqual(self.items(result)[('add', 'Warehouse District')], ('rule', True))

    def test_a_tag_implied_only_through_a_model_pick_can_be_held(self):
        TagRule.objects.create(site=self.site, rule_type=TagRule.IMPLIES, source_wp_id=2, target_wp_id=6,
                               target_name='Warehouse District')      # from the model's pick
        TagRule.objects.create(site=self.site, rule_type=TagRule.IMPLIES, source_wp_id=3, target_wp_id=7,
                               target_name='Government District')     # from a tag the post has
        reply = self.answer(tags=['Union Station'])
        held = suggest(self.fresh(self.post), Engine(self.site, hold_model_implied=True), complete=self.fake(reply))
        self.assertEqual(self.items(held)[('add', 'Warehouse District')], ('rule', False))
        self.assertEqual(self.items(held)[('add', 'Government District')], ('rule', True))
        self.assertIn('starts unselected', ' '.join(
            next(it for it in held.items if it.ref.name == 'Warehouse District').reasons))
        default = suggest(self.fresh(self.post), Engine(self.site), complete=self.fake(reply))
        self.assertEqual(self.items(default)[('add', 'Warehouse District')], ('rule', False))  # on by default
        selected = suggest(self.fresh(self.post), Engine(self.site, hold_model_implied=False), complete=self.fake(reply))
        self.assertEqual(self.items(selected)[('add', 'Warehouse District')], ('rule', True))

    def test_starter_rule_suggests_a_new_district_tag(self):
        post = self.make_post(501, 'Square', '<p>Hello.</p>', tags=['Moore Square'])
        result = suggest(self.fresh(post), Engine(self.site), complete=self.fake(self.answer()))
        self.assertEqual(self.items(result), {('add', 'Moore Square District'): ('rule', True)})
        self.assertIsNone(result.items[0].ref.wp_id)

    def test_links_start_selected(self):
        post = self.make_post(502, 'Plaza', '<p>Near <a href="https://dtraleigh.com/tag/charter-square/">it</a>.</p>')
        result = suggest(self.fresh(post), Engine(self.site), complete=self.fake(self.answer()))
        self.assertEqual(self.items(result)[('add', 'Charter Square')], ('link', True))

    @mock.patch('ai_lab_dtraleigh.tagging.suggest.SHOW_INFERRED', True)
    @mock.patch('ai_lab_dtraleigh.tagging.suggest.SHOW_FLAGS', True)
    def test_group_limit(self):
        TagGroup.objects.filter(site=self.site).update(max_per_post=1)
        reply = self.answer(groups=['Warehouse District', 'Moore Square District'])
        result = suggest(self.fresh(self.post), Engine(self.site), complete=self.fake(reply))
        districts = [it.ref.name for it in result.items if it.group]
        self.assertEqual(len(districts), 1)
        self.assertIn('over the limit of 1', ' '.join(d['why'] for d in result.dropped))

    def test_a_failed_model_call_keeps_what_code_found(self):
        post = self.make_post(503, 'Plaza', '<p><a href="/tag/charter-square/">Charter Square</a></p>')
        suggestion = generate(self.fresh(post), complete=self.fake(ConnectionError('Ollama is not running')))
        self.assertEqual(suggestion.status, Suggestion.ERROR)
        self.assertIn('Ollama is not running', suggestion.error)
        self.assertEqual([t.name for t in suggestion.tags.all()], ['Charter Square'])

    def test_a_reply_that_is_not_json(self):
        complete = self.fake('Sure! Here are some tags')
        result = suggest(self.fresh(self.post), Engine(self.site), complete=complete)
        self.assertIn("wasn't the JSON", result.error)
        self.assertIn('after 2 attempt(s)', result.error)
        self.assertEqual(len(complete.calls), 2)
        self.assertEqual(result.raw_output, 'Sure! Here are some tags')    # kept, to see what went wrong

    def test_a_cut_off_loop_is_retried_with_some_randomness(self):
        replies = iter(['{"tags": [{"name": "Union Station", "reason": "x"}, {"name": "Union Station", "rea',
                        json.dumps(self.answer(tags=['Union Station']))])
        complete = self.fake(lambda messages: next(replies))
        result = suggest(self.fresh(self.post), Engine(self.site), complete=complete)
        self.assertEqual(result.error, '')
        self.assertIn('Union Station', [it.ref.name for it in result.items])
        first, second = (c['options'] for c in complete.calls)
        self.assertEqual((first['temperature'], second['temperature']), (0, 0.3))
        self.assertEqual(second['num_predict'], 4096)

    def test_a_timeout_is_not_retried(self):
        complete = self.fake(TimeoutError('timed out'))
        result = suggest(self.fresh(self.post), Engine(self.site), complete=complete)
        self.assertIn('timed out', result.error)
        self.assertEqual(len(complete.calls), 1)

    def test_regenerate_reapply_and_stale(self):
        complete = self.fake(self.answer(tags=['Union Station']))
        first = generate(self.fresh(self.post), complete=complete)
        second = generate(self.fresh(self.post), complete=complete)
        first.refresh_from_db()
        self.assertEqual((first.is_current, second.is_current), (False, True))
        self.assertEqual(stale_reasons(second, Engine(self.site)), [])

        TagRule.objects.create(site=self.site, rule_type=TagRule.IMPLIES, source_wp_id=2, target_wp_id=6,
                               target_name='Warehouse District')
        engine = Engine(self.site)
        self.assertEqual(stale_reasons(second, engine), ['rules changed'])
        reapply(second, engine)
        self.assertEqual(len(complete.calls), 2)          # no new model call
        self.assertEqual(stale_reasons(second, engine), [])
        self.assertIn(('Warehouse District', 'rule'), [(t.name, t.source) for t in second.tags.all()])

        WPPost.objects.filter(pk=self.post.pk).update(content_hash='edited')
        second.refresh_from_db()
        self.assertEqual(stale_reasons(Suggestion.objects.get(pk=second.pk), engine), ['post edited'])


class DistrictTests(Phase3TestCase):
    def test_setup(self):
        group, made = district_tools.setup_districts(self.site)
        self.assertEqual(made, {'group': 1, 'districts': 6, 'implies': 2, 'never': 1})
        members = {m.name: m.tag_wp_id for m in group.members.all()}
        self.assertEqual(members['Capital District'], 7)          # the Government District tag, until it's renamed
        self.assertEqual(members['Warehouse District'], 6)
        self.assertIsNone(members['Fayetteville Street District'])
        self.assertEqual(sorted(TagRule.objects.filter(site=self.site, rule_type=TagRule.IMPLIES)
                                .values_list('source_wp_id', 'target_name')),
                         [(1, 'Moore Square District'), (13, 'Fayetteville Street District')])
        _, again = district_tools.setup_districts(self.site)
        self.assertEqual(again, {'group': 0, 'districts': 0, 'implies': 0, 'never': 0})

    def test_guess_confirm_dismiss_reopen(self):
        group, _ = district_tools.setup_districts(self.site)
        self.make_post(510, 'The Dillon tops out', '<p>x</p>', tags=['The Dillon'])

        def reply(messages):
            prompt = messages[0]['content']
            self.assertIn('"The Dillon tops out"', prompt)
            self.assertIn('- Warehouse District: West of', prompt)
            return {'tags': [{'tag': 'The Dillon', 'district': 'Warehouse District', 'reason': 'West Street'},
                             {'tag': 'Parking', 'district': 'none', 'reason': 'a topic'}]}
        before = len(district_tools.mappable_tags(group))
        made, left = district_tools.guess_districts(group, complete=self.fake(reply))
        self.assertEqual((made, left), (before, 0))
        dillon = group.guesses.get(tag_name='The Dillon')
        self.assertEqual(dillon.member.name, 'Warehouse District')
        self.assertIsNone(group.guesses.get(tag_name='Parking').member)
        self.assertEqual(group.guesses.get(tag_name='Union Station').reason, 'The model gave no answer for this tag.')
        self.assertFalse(group.guesses.filter(tag_name='Restaurants').exists())   # named like a category

        rule = district_tools.confirm_guess(dillon, dillon.member)
        self.assertEqual((rule.rule_type, rule.source_wp_id, rule.target_wp_id), (TagRule.IMPLIES, 5, 6))
        self.assertEqual(GroupGuess.objects.get(pk=dillon.pk).status, GroupGuess.CONFIRMED)
        district_tools.reopen_guess(GroupGuess.objects.get(pk=dillon.pk))
        self.assertFalse(TagRule.objects.filter(pk=rule.pk).exists())
        parking = group.guesses.get(tag_name='Parking')
        district_tools.confirm_guess(parking, None)
        self.assertEqual(GroupGuess.objects.get(pk=parking.pk).status, GroupGuess.DISMISSED)

    def test_mappable_tags_leave_out_districts_mapped_and_blocked_tags(self):
        group, _ = district_tools.setup_districts(self.site)
        names = {t.name for t in district_tools.mappable_tags(group)}
        self.assertFalse(names & {'Warehouse District', 'Government District', 'Moore Square', 'Fayetteville Street',
                                  'video'})
        self.assertIn('The Dillon', names)


class EvaluateTests(Phase3TestCase):
    def test_scores(self):
        GoldenPost.objects.create(post=self.post, base_tag_ids=[3], tag_wp_ids=[2, 3], new_tag_names=['Dillon Plaza'])
        reply = self.answer(tags=['Union Station', 'Charter Square'], new_tags=['Dillon Plaza'])
        report = evaluate(self.site, complete=self.fake(reply))
        pre = report.preselected
        self.assertEqual((pre.right, pre.wrong, pre.missed), (1, 1, 1))     # Dillon Plaza is new, so not pre-selected
        self.assertEqual((report.everything.right, report.everything.missed), (2, 0))
        self.assertEqual(report.sources['model'].precision, 0.5)
        self.assertEqual(report.new_proposed, 1)
        self.assertEqual(report.as_dict()['preselected']['precision'], 0.5)

    def test_scores_each_implies_rule(self):
        TagRule.objects.create(site=self.site, rule_type=TagRule.IMPLIES, source_wp_id=2, target_wp_id=6,
                               target_name='Warehouse District')
        TagRule.objects.create(site=self.site, rule_type=TagRule.IMPLIES, source_wp_id=3, target_wp_id=7,
                               target_name='Government District')
        GoldenPost.objects.create(post=self.post, base_tag_ids=[3], tag_wp_ids=[2, 3, 6])
        report = evaluate(self.site, complete=self.fake(self.answer(tags=['Union Station'])))
        scores = {rule: (s.right, s.wrong) for rule, s in report.implies.items()}
        self.assertEqual(scores, {'Union Station implies Warehouse District': (1, 0),
                                  'Transit implies Government District': (0, 1)})
        self.assertIn('Government District (rule: Transit) x', report.rows[0]['preselected'])

    def test_both_hold_settings_are_scored_on_one_model_answer(self):
        TagRule.objects.create(site=self.site, rule_type=TagRule.IMPLIES, source_wp_id=4, target_wp_id=6,
                               target_name='Warehouse District')
        GoldenPost.objects.create(post=self.post, base_tag_ids=[3], tag_wp_ids=[2, 3])
        complete = self.fake(self.answer(tags=['Union Station', 'Charter Square']))   # Charter Square is wrong
        selected, held = evaluate_holds(self.site, complete=complete)
        self.assertEqual(len(complete.calls), 1)
        self.assertEqual((selected.preselected.right, selected.preselected.wrong), (1, 2))
        self.assertEqual((held.preselected.right, held.preselected.wrong), (1, 1))
        self.assertIn('Warehouse District (rule: Charter Square, held) x', held.rows[0]['unselected'])
        self.assertTrue(held.label.endswith('model-implied held'))


class Phase3ViewTests(Phase3TestCase):
    def setUp(self):
        super().setUp()
        self.staff = get_user_model().objects.create_user('staff', is_staff=True)
        self.client.force_login(self.staff)

    def test_pages_need_staff_and_writes_need_post(self):
        urls = [reverse('ai_lab_dtraleigh:rules'), reverse('ai_lab_dtraleigh:districts'),
                reverse('ai_lab_dtraleigh:post', args=[self.post.pk])]
        for url in urls:
            self.assertEqual(self.client.get(url).status_code, 200, url)
        self.assertEqual(self.client.get(reverse('ai_lab_dtraleigh:post_suggest', args=[self.post.pk])).status_code, 405)
        self.assertEqual(self.client.get(reverse('ai_lab_dtraleigh:districts_guess')).status_code, 405)
        self.client.force_login(get_user_model().objects.create_user('someone'))
        for url in urls:
            self.assertEqual(self.client.get(url).status_code, 403, url)

    def test_generate_from_the_posts_page_then_view_it(self):
        complete = self.fake(self.answer(tags=['Union Station']))
        with mock.patch('ai_lab_chatbot.mycroft.client.complete_chat', complete):
            response = self.client.post(reverse('ai_lab_dtraleigh:post_suggest', args=[self.post.pk]),
                                        HTTP_ACCEPT='application/json')
        data = response.json()
        self.assertEqual((data['status'], [t['name'] for t in data['tags'] if t['selected']]),
                         ('suggested', ['Union Station']))
        self.assertEqual(Suggestion.objects.get(post=self.post).username, 'staff')
        page = self.client.get(reverse('ai_lab_dtraleigh:posts'))
        self.assertContains(page, 'dtr-chip-on')
        self.assertContains(page, '1 with suggestions')
        detail = self.client.get(reverse('ai_lab_dtraleigh:post', args=[self.post.pk]))
        self.assertContains(detail, 'raw answer')
        self.assertContains(detail, 'Union Station')
        self.assertContains(self.client.get(reverse('ai_lab_dtraleigh:posts') + '?suggestion=none'), 'No posts match')

    def test_golden_answer(self):
        url = reverse('ai_lab_dtraleigh:post', args=[self.post.pk])
        self.client.post(url, {'action': 'golden_save', 'keep': ['3'], 'extra': 'union station, Dillon Plaza',
                               'notes': 'checked'})
        golden = GoldenPost.objects.get(post=self.post)
        self.assertEqual((golden.base_tag_ids, golden.tag_wp_ids, golden.new_tag_names, golden.username),
                         ([3], [2, 3], ['Dillon Plaza'], 'staff'))
        self.assertContains(self.client.get(url), 'value="Union Station, Dillon Plaza"')
        self.assertContains(self.client.get(reverse('ai_lab_dtraleigh:posts') + '?golden=1'), 'The Dillon is open')
        self.client.post(url, {'action': 'golden_remove'})
        self.assertFalse(GoldenPost.objects.exists())

    def test_rules_page(self):
        url = reverse('ai_lab_dtraleigh:rules')
        self.client.post(url, {'action': 'add', 'rule_type': 'implies', 'source': 'charter square',
                               'target': 'Fayetteville Street District'})
        rule = TagRule.objects.get(site=self.site)
        self.assertEqual((rule.source_wp_id, rule.target_wp_id, rule.target_name),
                         (4, None, 'Fayetteville Street District'))
        response = self.client.post(url, {'action': 'add', 'rule_type': 'implies', 'source': 'Nowhere',
                                          'target': 'Transit'}, follow=True)
        self.assertContains(response, 'has no tag named')
        self.assertContains(response, 'new tag')
        self.client.post(url, {'action': 'toggle', 'rule': rule.pk})
        self.assertFalse(TagRule.objects.get(pk=rule.pk).is_active)
        self.client.post(url, {'action': 'delete', 'rule': rule.pk})
        self.assertFalse(TagRule.objects.exists())

    def test_districts_page(self):
        url = reverse('ai_lab_dtraleigh:districts')
        self.assertContains(self.client.get(url), 'Set up the districts')
        self.client.post(url, {'action': 'setup'})
        self.assertContains(self.client.get(url), 'Uses the tag <strong>Government District</strong>')
        reply = {'tags': [{'tag': 'The Dillon', 'district': 'Warehouse District', 'reason': 'West Street'}]}
        with mock.patch('ai_lab_chatbot.mycroft.client.complete_chat', self.fake(reply)):
            data = self.client.post(reverse('ai_lab_dtraleigh:districts_guess')).json()
        self.assertGreater(data['made'], 0)
        guess = GroupGuess.objects.get(tag_name='The Dillon')
        warehouse = TagGroupMember.objects.get(name='Warehouse District')
        self.client.post(url, {'action': 'decide', 'selected': [guess.pk], f'district_{guess.pk}': warehouse.pk})
        self.assertTrue(TagRule.objects.filter(rule_type=TagRule.IMPLIES, source_wp_id=5, target_wp_id=6).exists())
        self.assertContains(self.client.get(url + '?show=confirmed'), 'The Dillon')

    def test_guess_view_reports_a_model_failure(self):
        district_tools.setup_districts(self.site)
        with mock.patch('ai_lab_chatbot.mycroft.client.complete_chat', self.fake(ConnectionError('down'))):
            response = self.client.post(reverse('ai_lab_dtraleigh:districts_guess'))
        self.assertEqual(response.status_code, 502)
        self.assertIn('down', response.json()['error'])


class Phase3CommandTests(Phase3TestCase):
    def call(self, *args):
        from django.core.management import call_command
        out = io.StringIO()
        call_command(*args, stdout=out)
        return out.getvalue()

    def test_dtr_suggest_resumes_where_it_stopped(self):
        self.make_post(520, 'Second', '<p>Union Station</p>', tags=['Transit'])
        complete = self.fake(self.answer(tags=['Union Station']))
        with mock.patch('ai_lab_chatbot.mycroft.client.complete_chat', complete):
            out = self.call('dtr_suggest', '--site', 'dev', '--limit', '1')
            self.assertIn('[1/1]', out)
            self.assertEqual(Suggestion.objects.count(), 1)
            self.call('dtr_suggest', '--site', 'dev')
            self.assertEqual(Suggestion.objects.filter(is_current=True).count(), 2)
            self.assertIn('Nothing to do', self.call('dtr_suggest', '--site', 'dev'))
        self.assertIn('Re-applied the rules to 2', self.call('dtr_suggest', '--site', 'dev', '--reapply'))

    def test_dtr_eval_and_dtr_districts(self):
        GoldenPost.objects.create(post=self.post, base_tag_ids=[3], tag_wp_ids=[2, 3])
        with mock.patch('ai_lab_chatbot.mycroft.client.complete_chat', self.fake(self.answer(tags=['Union Station']))):
            out = self.call('dtr_eval', '--site', 'dev', '--rules', 'both')
        self.assertIn('rules on', out)
        self.assertIn('rules off', out)
        self.assertIn('Pre-selected     precision 100%', out)
        reply = {'tags': [{'tag': 'The Dillon', 'district': 'Warehouse District', 'reason': 'x'}]}
        with mock.patch('ai_lab_chatbot.mycroft.client.complete_chat', self.fake(reply)):
            out = self.call('dtr_districts', '--site', 'dev', '--setup', '--guess', '--limit', '2')
        self.assertIn('2 guess(es) made', out)

    def test_dtr_districts_redo_keeps_decided_guesses(self):
        reply = {'tags': [{'tag': 'The Dillon', 'district': 'Warehouse District', 'reason': 'x'}]}
        with mock.patch('ai_lab_chatbot.mycroft.client.complete_chat', self.fake(reply)):
            self.call('dtr_districts', '--site', 'dev', '--setup', '--guess')
            guesses = list(GroupGuess.objects.order_by('pk'))
            GroupGuess.objects.filter(pk=guesses[0].pk).update(status=GroupGuess.DISMISSED)
            kept = guesses[0].tag_wp_id
            self.assertIn('0 guess(es) made', self.call('dtr_districts', '--site', 'dev', '--guess'))
            out = self.call('dtr_districts', '--site', 'dev', '--guess', '--redo')
        self.assertIn(f'Deleted {len(guesses) - 1} unconfirmed', out)
        self.assertEqual(GroupGuess.objects.get(tag_wp_id=kept).status, GroupGuess.DISMISSED)


# -- The Guide tab, the tab order and the "out of date" warnings ---------------------

from ai_lab_dtraleigh.tagging.staleness import PROMPT, RULES, ChangeWatch, stale_summary  # noqa: E402
from ai_lab_dtraleigh.views_cleanup import _mark_prompt_changes  # noqa: E402


class GuideAndStaleWarningTests(Phase3TestCase):
    def setUp(self):
        super().setUp()
        self.client.force_login(get_user_model().objects.create_user('staff', is_staff=True))

    def suggest_once(self):
        return generate(self.fresh(self.post), complete=self.fake(self.answer(tags=['Union Station'])))

    def test_guide_renders_with_progress_diagrams_and_commands(self):
        response = self.client.get(reverse('ai_lab_dtraleigh:guide'))
        self.assertContains(response, 'class="mermaid"')
        self.assertContains(response, 'id="happy-path"')
        self.assertContains(response, 'python manage.py dtr_suggest --site dev --status stale')
        for command in ('dtr_wp_check', 'dtr_sync', 'dtr_snapshot', 'dtr_find_duplicates', 'dtr_apply',
                        'dtr_districts', 'dtr_suggest', 'dtr_eval'):
            self.assertContains(response, f'id="cmd-{command}"')
        self.assertEqual([s['number'] for s in response.context['progress']],
                         ['1', '2', '3', '4', '5', '6a', '6b', '6c', '7', '8', '9', '10'])
        self.client.force_login(get_user_model().objects.create_user('someone'))
        self.assertEqual(self.client.get(reverse('ai_lab_dtraleigh:guide')).status_code, 403)

    def test_tabs_follow_the_workflow(self):
        html = self.client.get(reverse('ai_lab_dtraleigh:cleanup')).content.decode()
        html = html[html.index('dtr-tabs'):]       # the site's top menu links to Posts too
        order = ['guide', 'posts', 'cleanup', 'apply', 'changes', 'districts', 'rules']
        positions = [html.index(f'href="{reverse(f"ai_lab_dtraleigh:{name}")}"') for name in order]
        self.assertEqual(positions, sorted(positions))
        self.assertIn('Step 2:', html)
        self.assertIn('Next: Apply', html)

    def test_stale_summary_tells_reapply_from_regenerate(self):
        self.suggest_once()
        self.assertEqual((stale_summary(self.site).reapply, stale_summary(self.site).regenerate), (0, 0))
        TagRule.objects.create(site=self.site, rule_type=TagRule.IMPLIES, source_wp_id=2, target_wp_id=6,
                               target_name='Warehouse District')
        summary = stale_summary(self.site)
        self.assertEqual((summary.suggestions, summary.reapply, summary.regenerate), (1, 1, 0))
        self.assertContains(self.client.get(reverse('ai_lab_dtraleigh:posts')), 'only needs the rules re-applied')
        TagRule.objects.create(site=self.site, rule_type=TagRule.GUIDANCE, text='Prefer Transit over Bus.')
        summary = stale_summary(self.site)
        self.assertEqual((summary.reapply, summary.regenerate), (0, 1))
        self.assertContains(self.client.get(reverse('ai_lab_dtraleigh:rules')), '--status stale')

    def test_the_banner_button_reapplies_and_goes_back(self):
        suggestion = self.suggest_once()
        TagRule.objects.create(site=self.site, rule_type=TagRule.IMPLIES, source_wp_id=2, target_wp_id=6,
                               target_name='Warehouse District')
        back = reverse('ai_lab_dtraleigh:rules')
        response = self.client.post(reverse('ai_lab_dtraleigh:reapply'), {'next': back})
        self.assertRedirects(response, back)
        suggestion.refresh_from_db()
        self.assertEqual(suggestion.rules_hash, Engine(self.site).rules_hash)
        self.assertEqual(stale_summary(self.site).total, 0)

    def test_changes_say_what_they_made_stale(self):
        url = reverse('ai_lab_dtraleigh:rules')
        add = {'action': 'add', 'rule_type': 'implies', 'source': 'Union Station', 'target': 'Warehouse District'}
        self.assertNotContains(self.client.post(url, add, follow=True), 'This changed')   # no suggestions yet
        self.suggest_once()
        add['target'] = 'Moore Square'
        self.assertContains(self.client.post(url, add, follow=True), 'brings them up to date in seconds')
        guidance = {'action': 'add', 'rule_type': 'guidance', 'text': 'Prefer Transit over Bus.'}
        self.assertContains(self.client.post(url, guidance, follow=True), 'This changed the prompt')

    def test_change_watch_kinds(self):
        district_tools.setup_districts(self.site)
        watch = ChangeWatch(self.site)
        self.assertIsNone(watch.changed())
        TagRule.objects.create(site=self.site, rule_type=TagRule.NEVER, target_wp_id=12, target_name='Tiny Spot')
        self.assertEqual(watch.changed(), RULES)
        member = district_tools.districts_group(self.site).members.first()
        member.description = member.description + ' More detail.'
        member.save()
        self.assertEqual(watch.changed(), PROMPT)

    def test_prompt_changing_forms_ask_first(self):
        district_tools.setup_districts(self.site)
        self.suggest_once()
        html = self.client.get(reverse('ai_lab_dtraleigh:districts')).content.decode()
        self.assertIn('data-dtr-confirm="prompt"', html)
        self.assertIn('data-dtr-watch', html)
        self.assertIn('All 1 suggestions will be stale', html)
        rules_html = self.client.get(reverse('ai_lab_dtraleigh:rules')).content.decode()
        self.assertIn('data-dtr-confirm-value="guidance"', rules_html)

    def test_apply_flags_merges_that_rename_a_district_tag(self):
        district_tools.setup_districts(self.site)       # Warehouse District is tag 6
        renaming = SimpleNamespace(merge=SimpleNamespace(tag_wp_ids=[6, 14], final_name='Warehouse District (new)'))
        keeping = SimpleNamespace(merge=SimpleNamespace(tag_wp_ids=[6, 14], final_name='Warehouse District'))
        other = SimpleNamespace(merge=SimpleNamespace(tag_wp_ids=[11, 12], final_name='Citrix'))
        _mark_prompt_changes(self.site, [renaming, keeping, other])
        self.assertEqual([renaming.changes_prompt, keeping.changes_prompt, other.changes_prompt], [True, False, False])


# -- Phase 4: review -----------------------------------------------------------------

from ai_lab_dtraleigh.models import NewTag, Review  # noqa: E402
from ai_lab_dtraleigh.tagging import review as review_tools  # noqa: E402
from ai_lab_dtraleigh.tagging.duplicates import normalize  # noqa: E402


class ReviewTestCase(Phase3TestCase):
    """Post 500 has Transit (3). Its suggestion: Union Station (model, selected), The Dillon (mention, unselected)
    and the new tag Food Hall (unselected)."""

    def setUp(self):
        super().setUp()
        self.staff = get_user_model().objects.create_user('staff', is_staff=True)
        self.client.force_login(self.staff)
        self.suggest(self.post, tags=['Union Station'], new_tags=['Food Hall'])

    def suggest(self, post, **answer):
        return generate(self.fresh(post), complete=self.fake(self.answer(**answer)))

    def row(self, post=None):
        engine = Engine(self.site)
        return review_tools.row_for(post or self.post, engine, review_tools.Inbox(self.site, engine.rules))

    @staticmethod
    def chips(row):
        return {c.name: (c.source, c.on) for c in row.chips}

    def decide(self, status, post=None, **choices):
        post = review_tools.with_row_data(WPPost.objects.filter(pk=(post or self.post).pk)).get()
        return review_tools.decide(post, status, user=self.staff, **choices)

    def inbox(self, name, action, typed=''):
        return review_tools.decide_new_tag(self.site, normalize(name), name, action, typed=typed, user=self.staff)


class ReviewDecisionTests(ReviewTestCase):
    def test_a_row_starts_as_suggested(self):
        row = self.row()
        self.assertEqual(row.status, Review.OPEN)
        self.assertEqual(self.chips(row), {'Union Station': ('model', True), 'The Dillon': ('mention', False),
                                           'Food Hall': ('new', False)})
        self.assertEqual([c.key for c in row.chips], ['id:2', 'id:5', 'new:Food Hall'])
        self.assertEqual(next(c for c in row.chips if c.is_new).new_state, 'proposed')
        self.assertEqual([t.name for t in row.adds], ['Union Station'])

    def test_approve_records_what_was_added_turned_down_and_removed(self):
        review = self.decide(Review.APPROVED, on=['id:5', 'new:Food Hall', 'id:999', 'junk'], off=['id:2'],
                             names=['moore square', 'Brand New', ''], remove=[3, 4])
        self.assertEqual(review.add, [{'id': 5, 'name': 'The Dillon'}, {'id': None, 'name': 'Food Hall'},
                                      {'id': 1, 'name': 'Moore Square'}, {'id': None, 'name': 'Brand New'}])
        self.assertEqual(review.reject, [{'id': 2, 'name': 'Union Station'}])     # it started selected
        self.assertEqual(review.remove, [{'id': 3, 'name': 'Transit'}])          # 4 isn't the post's
        self.assertEqual(review.base_tag_ids, [3])
        self.assertEqual(review.decided_by_username, 'staff')
        self.assertEqual([(o['name'], o['source'], o['selected']) for o in review.offered],
                         [('Union Station', 'model', True), ('The Dillon', 'mention', False),
                          ('Food Hall', 'new', False)])
        row = self.row()
        self.assertEqual(row.status, Review.APPROVED)
        self.assertEqual(sorted(t.name for t in row.adds), ['Brand New', 'Food Hall', 'Moore Square', 'The Dillon'])
        self.assertEqual([t.name for t in row.removes], ['Transit'])
        self.assertEqual(sorted(c.name for c in row.pending_new), ['Brand New', 'Food Hall'])

    def test_left_unselected_is_not_turned_down(self):
        review = self.decide(Review.APPROVED, on=['id:2'], off=['id:5', 'new:Food Hall'])
        self.assertEqual(review.reject, [])
        # ...so approving Food Hall in New tags later still reaches this approved post
        self.inbox('Food Hall', 'approve')
        self.assertEqual(self.chips(self.row())['Food Hall'], ('new', True))

    def test_decisions_survive_regenerating_and_reapplying(self):
        self.decide(Review.APPROVED, on=['id:5'], off=['id:2', 'new:Food Hall'])
        self.suggest(self.post, tags=['Union Station'], new_tags=['Food Hall'])
        self.assertEqual(self.chips(self.row()), {'Union Station': ('model', False), 'The Dillon': ('mention', True),
                                                  'Food Hall': ('new', False)})
        reapply(Suggestion.objects.get(post=self.post, is_current=True), Engine(self.site))
        self.assertEqual(self.row().status, Review.APPROVED)
        self.assertEqual([t.name for t in self.row().adds], ['The Dillon'])

    def test_a_suggestion_after_approval_waits(self):
        self.decide(Review.APPROVED, on=['id:2'], off=['id:5', 'new:Food Hall'])
        self.suggest(self.post, tags=['Union Station', 'Moore Square'])
        row = self.row()
        self.assertEqual([c.name for c in row.new_since], ['Moore Square'])
        self.assertEqual(self.chips(row)['Moore Square'], ('model', False))
        self.assertEqual([t.name for t in row.adds], ['Union Station'])

    def test_skip_adds_nothing_and_reopen_keeps_choices(self):
        self.decide(Review.SKIPPED, on=['id:2', 'id:5'], remove=[3])
        row = self.row()
        self.assertEqual((row.status, row.adds, row.removes), (Review.SKIPPED, [], []))
        self.decide(Review.OPEN)
        row = self.row()
        self.assertEqual(row.status, Review.OPEN)
        self.assertEqual(self.chips(row)['The Dillon'], ('mention', True))
        self.assertEqual([t.name for t in row.removes], ['Transit'])

    def test_new_tag_decisions_cover_every_post(self):
        other = self.make_post(501, 'Another', '<p>Hello.</p>', tags=['Moore Square'])
        self.suggest(other, new_tags=['food halls'])
        self.decide(Review.APPROVED, on=['id:2'], off=['id:5', 'new:Food Hall'])
        self.assertIn('renamed', self.inbox('Food Hall', 'approve', typed='Food Halls'))
        for post, state in ((self.post, 'renamed'), (other, 'approved')):      # other proposed it as "food halls"
            chip = next(c for c in self.row(post).chips if c.is_new)
            self.assertEqual((chip.name, chip.on, chip.new_state), ('Food Halls', True, state))
        # A post can still turn it down
        self.decide(Review.APPROVED, post=other, off=['new:food halls'])
        self.assertEqual(Review.objects.get(post=other).reject, [{'id': None, 'name': 'food halls'}])
        self.assertFalse(next(c for c in self.row(other).chips if c.is_new).on)
        # Merging makes it the existing tag; rejecting keeps it off everywhere, even where it was chosen
        self.assertIn('existing tag "Charter Square"', self.inbox('Food Hall', 'approve', typed='charter square'))
        chip = next(c for c in self.row().chips if c.ref.name == 'Food Hall')
        self.assertEqual((chip.name, chip.is_new, chip.new_state, chip.on), ('Charter Square', False, 'merged', True))
        self.decide(Review.APPROVED, on=['id:2', 'new:Food Hall'])
        self.inbox('Food Hall', 'reject')
        chip = next(c for c in self.row().chips if c.ref.name == 'Food Hall')
        self.assertEqual((chip.disabled, chip.on), (True, False))
        self.assertEqual([t.name for t in self.row().adds], ['Union Station'])
        self.inbox('Food Hall', 'undo')
        self.assertFalse(NewTag.objects.exists())
        with self.assertRaises(ValueError):
            self.inbox('Food Hall', 'approve', typed='x' * 80)

    def test_a_merge_into_a_tag_also_suggested_shows_once_and_can_be_turned_off(self):
        self.inbox('Food Hall', 'approve', typed='Union Station')
        row = self.row()
        self.assertEqual([c.name for c in row.chips], ['Union Station', 'The Dillon'])
        self.decide(Review.APPROVED, on=['id:5'], off=['id:2'])
        self.assertEqual([t.name for t in self.row().adds], ['The Dillon'])

    def test_a_merge_into_a_tag_the_post_has_disappears(self):
        self.inbox('Food Hall', 'approve', typed='Transit')
        self.assertNotIn('Transit', self.chips(self.row()))

    def test_proposals_are_merged_by_name(self):
        district_tools.setup_districts(self.site)
        other = self.make_post(501, 'Another', '<p>Hello.</p>', tags=['Moore Square'])
        self.suggest(other, new_tags=['Food Halls'])
        skipped = self.make_post(502, 'Skipped', '<p>Hello.</p>')
        self.suggest(skipped, new_tags=['Rooftop Bar'])
        self.decide(Review.SKIPPED, post=skipped)
        self.decide(Review.OPEN, post=other, names=['Brand New'])
        self.decide(Review.APPROVED, post=other, on=['new:Food Halls'], names=['Brand New'])
        to_decide, planned = review_tools.proposals(self.site, review_tools.Inbox(self.site))
        found = {p.name: (len(p.posts), len(p.by_model), len(p.by_you)) for p in to_decide}
        self.assertEqual(found, {'Food Hall': (2, 2, 1), 'Brand New': (1, 0, 1)})
        self.assertEqual(next(p for p in to_decide if p.name == 'Food Hall').variants, ['Food Halls'])
        self.assertIn('Moore Square District', [p.name for p in planned])   # a district with no tag yet
        self.assertEqual(review_tools.posts_proposing(self.site, 'food hall'), {self.post.pk, other.pk})


class GroupReviewTests(ReviewTestCase):
    def setUp(self):
        super().setUp()
        self.a = self.make_post(601, 'Plaza A', '<p>Hello.</p>', tags=['Charter Square'])
        self.b = self.make_post(602, 'Plaza B', '<p>Hello.</p>', tags=['Charter Square'])
        self.c = self.make_post(603, 'Plaza C', '<p>Hello.</p>', tags=['Charter Square'])
        self.suggest(self.a, tags=['Union Station'])
        self.suggest(self.b, tags=['Union Station'])
        self.suggest(self.c, tags=['Moore Square'])

    def rows(self):
        engine = Engine(self.site)
        posts = review_tools.with_row_data(review_tools.to_review(WPPost.objects.filter(site=self.site,
                                                                                         tags__wp_id=4)))
        return review_tools.build_rows(posts.order_by('wp_id'), engine, review_tools.Inbox(self.site, engine.rules))

    def test_lines_count_each_suggestion_across_the_group(self):
        lines = {line.chip.name: (line.suggested, line.start_on, line.on) for line in review_tools.group_lines(self.rows())}
        self.assertEqual(lines, {'Union Station': (2, 2, 2), 'Moore Square': (1, 1, 1)})

    def test_choices_reach_every_post_and_the_latest_wins(self):
        inbox = review_tools.Inbox(self.site)
        review_tools.decide_group(self.rows(), {'id:2': review_tools.WHERE_SUGGESTED, 'id:1': review_tools.ALL},
                                  user=self.staff, inbox=inbox)
        adds = {r.post.wp_id: sorted(t.name for t in r.adds) for r in self.rows()}
        self.assertEqual(adds, {601: ['Moore Square', 'Union Station'], 602: ['Moore Square', 'Union Station'],
                                603: ['Moore Square']})
        self.assertTrue(all(r.status == Review.OPEN and r.yours for r in self.rows()))
        review_tools.decide_group(self.rows(), {'id:1': review_tools.REJECT}, user=self.staff, inbox=inbox)
        adds = {r.post.wp_id: sorted(t.name for t in r.adds) for r in self.rows()}
        self.assertEqual(adds, {601: ['Union Station'], 602: ['Union Station'], 603: []})

    def test_approving_a_group(self):
        n = review_tools.decide_group(self.rows(), {}, approve=True, user=self.staff, inbox=review_tools.Inbox(self.site))
        self.assertEqual(n, 3)
        self.assertEqual(self.rows(), [])          # nothing left to review
        self.assertEqual(Review.objects.get(post=self.c).add, [{'id': 1, 'name': 'Moore Square'}])

    def test_groups_and_group_pages(self):
        page = self.client.get(reverse('ai_lab_dtraleigh:groups'))
        self.assertContains(page, 'same=4')
        self.assertContains(page, 'tag=charter-square')
        url = reverse('ai_lab_dtraleigh:group') + '?same=4'
        page = self.client.get(url)
        self.assertContains(page, '2 of 3')
        lines = page.context['common'] + page.context['rare']
        form = {'same': '4', 'lines': len(lines), 'action': 'save'}
        for line in lines:
            form[f'k{line.index}'] = line.key
            form[f'c{line.index}'] = review_tools.REJECT if line.chip.name == 'Moore Square' else ''
        self.assertRedirects(self.client.post(reverse('ai_lab_dtraleigh:group'), form), url)
        self.assertEqual(Review.objects.get(post=self.c).reject, [{'id': 1, 'name': 'Moore Square'}])
        form['action'] = 'approve'
        self.client.post(reverse('ai_lab_dtraleigh:group'), form)
        self.assertEqual(Review.objects.filter(status=Review.APPROVED).count(), 3)
        self.assertContains(self.client.get(url), 'Nothing left to review in this group')
        self.assertContains(self.client.get(reverse('ai_lab_dtraleigh:group') + '?tag=charter-square'),
                            'Nothing left to review')
        self.assertRedirects(self.client.get(reverse('ai_lab_dtraleigh:group')), reverse('ai_lab_dtraleigh:groups'))


class ReviewPageTests(ReviewTestCase):
    def decide_json(self, post, **body):
        return self.client.post(reverse('ai_lab_dtraleigh:review_decide', args=[post.pk]), json.dumps(body),
                                content_type='application/json')

    def test_pages_need_staff_and_writes_need_post(self):
        urls = [reverse(f'ai_lab_dtraleigh:{name}') for name in ('review', 'newtags', 'groups', 'stats')]
        urls.append(reverse('ai_lab_dtraleigh:group') + '?same=none')
        for url in urls:
            self.assertEqual(self.client.get(url).status_code, 200, url)
        self.assertEqual(self.client.get(reverse('ai_lab_dtraleigh:review_decide', args=[self.post.pk])).status_code, 405)
        self.assertEqual(self.client.post(reverse('ai_lab_dtraleigh:review_row', args=[self.post.pk])).status_code, 405)
        self.client.force_login(get_user_model().objects.create_user('someone'))
        for url in urls:
            self.assertEqual(self.client.get(url).status_code, 403, url)

    def test_the_review_table(self):
        untagged = self.make_post(510, 'Untagged one', '<p>Hello.</p>')
        self.suggest(untagged, tags=['Moore Square'])
        self.make_post(511, 'Not suggested yet', '<p>Hello.</p>')
        page = self.client.get(reverse('ai_lab_dtraleigh:review'))
        self.assertEqual([r.post.wp_id for r in page.context['rows']], [510, 500])     # fewest tags first
        self.assertContains(page, 'data-key="id:2"')
        self.assertContains(page, 'dtr-chip-on')
        self.assertContains(page, '<kbd>j</kbd>')
        self.assertContains(page, 'Step 9:')
        self.assertEqual([r.post.wp_id for r in self.client.get(reverse('ai_lab_dtraleigh:review') + '?review=none')
                         .context['rows']], [511])

    def test_deciding_from_the_table(self):
        response = self.decide_json(self.post, action='approve', on=['id:2'], off=['id:5'], names=['Brand New'],
                                    remove=[3])
        data = response.json()
        self.assertEqual(data['status'], Review.APPROVED)
        self.assertIn('Approved', data['html'])
        self.assertIn('dtr-removed', data['html'])
        self.assertEqual(Review.objects.get(post=self.post).decided_by_username, 'staff')
        self.assertEqual(self.client.get(reverse('ai_lab_dtraleigh:review')).context['rows'], [])
        self.assertEqual(len(self.client.get(reverse('ai_lab_dtraleigh:review') + '?review=approved')
                             .context['rows']), 1)
        self.assertEqual(self.decide_json(self.post, action='reopen').json()['status'], Review.OPEN)
        bad = self.client.post(reverse('ai_lab_dtraleigh:review_decide', args=[self.post.pk]), 'not json',
                               content_type='application/json')
        self.assertEqual(bad.status_code, 400)
        self.assertEqual(self.decide_json(self.post, action='delete').status_code, 400)
        row = self.client.get(reverse('ai_lab_dtraleigh:review_row', args=[self.post.pk])).json()
        self.assertIn(f'id="row-{self.post.pk}"', row['html'])

    def test_nothing_is_sent_to_wordpress(self):
        with mock.patch.object(WordPressClient, '__init__', side_effect=AssertionError('no WordPress calls')):
            self.decide_json(self.post, action='approve', on=['id:2'], names=['Brand New'])
            self.client.post(reverse('ai_lab_dtraleigh:newtags'), {'act': 'approve:brand new'})
            self.client.get(reverse('ai_lab_dtraleigh:stats'))
        self.assertEqual(NewTag.objects.get().status, NewTag.APPROVED)

    def test_new_since_filter_and_bulk_reapply(self):
        self.decide_json(self.post, action='approve', on=['id:2'])
        self.suggest(self.post, tags=['Union Station', 'Moore Square'])
        rows = self.client.get(reverse('ai_lab_dtraleigh:review') + '?review=new_since').context['rows']
        self.assertEqual([c.name for c in rows[0].new_since], ['Moore Square'])
        self.assertContains(self.client.get(reverse('ai_lab_dtraleigh:review') + '?review=approved'),
                            '1 new since you approved')
        TagRule.objects.create(site=self.site, rule_type=TagRule.IMPLIES, source_wp_id=3, target_wp_id=7,
                               target_name='Government District')
        back = reverse('ai_lab_dtraleigh:review') + '?review=approved'
        response = self.client.post(reverse('ai_lab_dtraleigh:review_reapply'), {'post': [self.post.pk], 'next': back})
        self.assertRedirects(response, back)
        self.assertEqual(Suggestion.objects.get(post=self.post, is_current=True).rules_hash, Engine(self.site).rules_hash)
        self.assertEqual(Review.objects.get(post=self.post).status, Review.APPROVED)     # kept

    def test_new_tags_page(self):
        url = reverse('ai_lab_dtraleigh:newtags')
        page = self.client.get(url)
        self.assertContains(page, 'Food Hall')
        self.assertContains(page, 'newtag=food+hall')
        self.client.post(url, {'act': 'approve:food hall', 'name:food hall': 'Food Halls'})
        self.assertEqual(NewTag.objects.get().final_name, 'Food Halls')
        self.assertContains(self.client.get(url + '?show=approved'), 'Food Halls')
        self.client.post(url, {'bulk': 'reject', 'pick': ['food hall', 'not proposed']})
        self.assertEqual(NewTag.objects.get().status, NewTag.REJECTED)
        response = self.client.post(url, {'act': 'approve:food hall', 'name:food hall': 'y' * 70}, follow=True)
        self.assertContains(response, 'too long')
        self.assertRedirects(self.client.post(url, {'act': 'undo:food hall', 'next': url + '?show=rejected'}),
                             url + '?show=rejected')
        self.assertFalse(NewTag.objects.exists())

    def test_stats(self):
        TagRule.objects.create(site=self.site, rule_type=TagRule.IMPLIES, source_wp_id=3, target_wp_id=7,
                               target_name='Government District')
        self.suggest(self.post, tags=['Union Station'], new_tags=['Food Hall'])
        self.decide_json(self.post, action='approve', on=['id:2', 'id:7'], off=['id:5', 'new:Food Hall'],
                         names=['Citrix'])
        stats = review_tools.acceptance(self.site)
        by_source = {s.source: (s.started_on.offered, s.started_on.kept, s.started_off.offered, s.started_off.kept)
                     for s in stats.by_source()}
        self.assertEqual(by_source, {'rule': (1, 1, 0, 0), 'model': (1, 1, 0, 0), 'mention': (0, 0, 1, 0),
                                     'new': (0, 0, 1, 0)})
        self.assertEqual(dict((rule, (t.offered, t.kept)) for rule, t in stats.by_rule()),
                         {'Transit implies Government District': (1, 1)})
        self.assertEqual((stats.preselected.pct, stats.typed, stats.recall_pct), (100, 1, 67))
        self.inbox('Food Hall', 'approve')
        self.assertEqual(review_tools.acceptance(self.site).sources['new'].started_off.kept, 1)
        page = self.client.get(reverse('ai_lab_dtraleigh:stats'))
        self.assertContains(page, 'Transit implies Government District')
        self.assertContains(page, '1 of 1 (100%)')

    def test_post_and_posts_pages_show_the_review(self):
        self.decide_json(self.post, action='approve', on=['id:2'], remove=[3])
        page = self.client.get(reverse('ai_lab_dtraleigh:post', args=[self.post.pk]))
        self.assertContains(page, 'Would add:</strong>')
        self.assertContains(page, 'Would remove:</strong> Transit')
        self.assertContains(self.client.get(reverse('ai_lab_dtraleigh:posts')), f'?post={self.post.pk}&amp;review=all')

    def test_tabs_include_the_review_steps(self):
        html = self.client.get(reverse('ai_lab_dtraleigh:newtags')).content.decode()
        html = html[html.index('dtr-tabs'):]
        order = ['rules', 'newtags', 'groups', 'review', 'stats']
        positions = [html.index(f'href="{reverse(f"ai_lab_dtraleigh:{name}")}"') for name in order]
        self.assertEqual(positions, sorted(positions))
        self.assertIn('Step 7:', html)
        self.assertIn('Next: Groups', html)
        stats_tab = html[html.index(f'href="{reverse("ai_lab_dtraleigh:stats")}"'):][:400]
        self.assertNotIn('dtr-step', stats_tab.split('</a>')[0])


class MergeKeepsReviewDecisions(CleanupTestCase):
    def test_review_choices_and_inbox_merges_follow_a_merge_and_its_undo(self):
        post = WPPost.objects.get(site=self.site, wp_id=101)
        review = Review.objects.create(post=post, status=Review.APPROVED, base_tag_ids=[10, 12],
                                       add=[{'id': 11, 'name': 'capital blvd'}, {'id': None, 'name': 'Food Hall'}],
                                       reject=[{'id': 13, 'name': 'Union Station'}],
                                       remove=[{'id': 10, 'name': 'capital boulevard'}],
                                       offered=[{'id': 11, 'name': 'capital blvd', 'source': 'model', 'selected': True}])
        decision = NewTag.objects.create(site=self.site, key='cap', name='Cap', status=NewTag.MERGED, merge_wp_id=10,
                                         merge_name='capital boulevard')
        batch, = self.run_items(merges=[self.approve_merge([10, 11], 11, 'Capital Boulevard')])
        review.refresh_from_db()
        decision.refresh_from_db()
        self.assertEqual(review.remove, [{'id': 11, 'name': 'Capital Boulevard'}])
        self.assertEqual(review.base_tag_ids, [11, 12])
        self.assertEqual(review.add[0], {'id': 11, 'name': 'capital blvd'})        # the keeper keeps its ID
        self.assertEqual((decision.merge_wp_id, decision.merge_name), (11, 'Capital Boulevard'))
        undo = self.undo(batch)
        recreated = undo.remap['tags:10']
        review.refresh_from_db()
        decision.refresh_from_db()
        self.assertEqual(review.remove, [{'id': recreated, 'name': 'capital boulevard'}])
        self.assertEqual(review.base_tag_ids, sorted([recreated, 12]))
        self.assertEqual((decision.merge_wp_id, decision.merge_name), (recreated, 'capital boulevard'))


# -- Phase 5: Apply tags -----------------------------------------------------------------------

import tempfile  # noqa: E402

from django.core.management import call_command  # noqa: E402

from ai_lab_dtraleigh.tagging import enrich  # noqa: E402
from ai_lab_dtraleigh.tagging import apply as apply_tools  # noqa: E402


class WriteSpacingTests(SimpleTestCase):
    def test_writes_go_out_about_one_a_second(self):
        sleeps = []
        client, _ = make_client(lambda request: (200, {'id': 9, 'tags': [1]}), sleep=sleeps.append)
        with override_settings(DTR_WP_WRITES_ENABLED=True):
            client.set_post_tags(9, [1], dry_run=False)
            client.set_post_tags(9, [1], dry_run=False)
            client.set_post_tags(9, [1], dry_run=True)          # a dry run waits for nothing
        self.assertEqual(len(sleeps), 1)
        self.assertTrue(0.9 < sleeps[0] <= 1.0)


@override_settings(DTR_WP_WRITES_ENABLED=True)
class ApplyTagsTestCase(ReviewTestCase):
    """ReviewTestCase's tags and posts, mirrored in a fake WordPress, with writes on."""

    def setUp(self):
        super().setUp()
        self.wp = FakeWordPress()
        for tag in WPTag.objects.filter(site=self.site):
            self.wp.add_tag(tag.wp_id, tag.name, slug=tag.slug)
        for category in WPCategory.objects.filter(site=self.site):
            self.wp.add_category(category.wp_id, category.name)
        self.wpc, _ = make_client(self.wp)
        self.mirror()

    def mirror(self):
        """Copy casa's posts that the fake WordPress doesn't have yet into it."""
        for post in WPPost.objects.filter(site=self.site).prefetch_related('tags', 'categories'):
            if post.wp_id not in self.wp.posts:
                self.wp.add_post(post.wp_id, title=post.title, tags=[t.wp_id for t in post.tags.all()],
                                 categories=[c.wp_id for c in post.categories.all()])

    def post_with(self, wp_id, has=(), **answer):
        """A new post with the tags `has`, in casa and the fake WordPress, suggested with `answer`."""
        post = self.make_post(wp_id, f'Post {wp_id}', '<p>Hello.</p>', tags=has)
        self.mirror()
        self.suggest(post, **answer)
        return post

    def names(self, post=None):
        return self.wp.names((post or self.post).wp_id)

    def status(self, post=None):
        return Review.objects.get(post=post or self.post).status

    def apply(self, posts=None, *, dry_run=False):
        view = enrich.overview(self.site, posts=[p.pk for p in posts] if posts else None)
        return run_to_end(enrich.queue(self.site, view.ready, user=self.staff, dry_run=dry_run), self.wpc)

    def undo(self, batch, *posts, keep_created=False):
        only = [batch.changes.get(change_type=Change.POST_TERMS, wp_id=p.wp_id) for p in posts] or None
        return run_to_end(plan_undo(batch, dry_run=False, only=only, keep_created=keep_created), self.wpc)


class ApplyTagsTests(ApplyTagsTestCase):
    def test_overview_sorts_the_approved_posts(self):
        untagged = self.post_with(501)
        waiting = self.post_with(502, ['Moore Square'])
        empty = self.post_with(503, ['Parking'])
        for post in (untagged, waiting, empty):
            self.suggest(post, tags=['Union Station'], new_tags=['Food Hall'])
        self.decide(Review.APPROVED, on=['id:2'], remove=[3])               # + Union Station, - Transit
        self.decide(Review.APPROVED, post=untagged, on=['id:2'])
        self.decide(Review.APPROVED, post=waiting, on=['id:2', 'new:Food Hall'])
        self.decide(Review.APPROVED, post=empty, off=['id:2'])
        view = enrich.overview(self.site)
        self.assertEqual([p.post.wp_id for p in view.ready], [501, 500])     # fewest tags first
        self.assertEqual([p.post.wp_id for p in view.waiting], [502])
        self.assertEqual(view.waiting_names, [('Food Hall', 1)])
        self.assertEqual([p.post.wp_id for p in view.nothing], [503])
        self.assertEqual((view.adds, view.removes, view.new_tags), (2, 1, []))
        # Approving the name in New tags lets the waiting post through, and reaches every approved post
        # where it was left undecided
        self.inbox('Food Hall', 'approve')
        view = enrich.overview(self.site)
        self.assertEqual(sorted(p.post.wp_id for p in view.ready), [500, 501, 502, 503])
        self.assertEqual(view.new_tags, [('Food Hall', 4)])
        self.assertEqual(enrich.overview(self.site, posts=[self.post.pk]).ready[0].post, self.post)

    def test_apply_writes_the_post_and_marks_it_applied(self):
        self.decide(Review.APPROVED, on=['id:2', 'id:5'], remove=[3])
        batch = self.apply()
        self.assertEqual(batch.status, ChangeBatch.DONE)
        self.assertEqual(self.names(), ['The Dillon', 'Union Station'])
        self.assertEqual([(m, p, b) for m, p, _, b in self.wp.writes], [('POST', '/wp/v2/posts/500', {'tags': [2, 5]})])
        review = Review.objects.get(post=self.post)
        self.assertEqual(review.status, Review.APPLIED)
        self.assertIsNotNone(review.applied_at)
        self.assertEqual(sorted(t.name for t in self.fresh(self.post).tags.all()), ['The Dillon', 'Union Station'])
        # Its suggestion was re-applied to the new tags, so it isn't left stale
        self.assertEqual(stale_reasons(Suggestion.objects.get(post=self.post, is_current=True), Engine(self.site)), [])
        row = self.row()
        self.assertEqual((row.status, row.adds, row.removes), (Review.APPLIED, [], []))
        self.assertEqual(enrich.overview(self.site).ready, [])
        self.assertEqual(enrich.applied_change(self.post).batch, batch)

    def test_tags_added_in_wordpress_meanwhile_are_kept(self):
        self.decide(Review.APPROVED, on=['id:2'])
        self.wp.posts[500]['tags'].append(8)         # Parking, added in WordPress since the last sync
        self.apply()
        self.assertEqual(self.names(), ['Parking', 'Transit', 'Union Station'])

    def test_new_tags_are_created_once_and_then_are_just_tags(self):
        other = self.post_with(501, ['Moore Square'], new_tags=['Food Hall'])
        later = self.post_with(502, new_tags=['food hall'])
        self.inbox('Food Hall', 'approve', typed='Food Halls')
        self.decide(Review.APPROVED, on=['id:2'])
        self.decide(Review.APPROVED, post=other)
        batch = self.apply()
        create = batch.changes.get(change_type=Change.TAG_CREATE)
        self.assertEqual(create.label, 'Food Halls')
        new_id = create.after['id']
        self.assertEqual(self.wp.tags[new_id]['name'], 'Food Halls')
        self.assertIn('Food Halls', self.names())
        self.assertIn('Food Halls', self.names(other))
        self.assertTrue(WPTag.objects.filter(site=self.site, wp_id=new_id, name='Food Halls').exists())
        # A post still to review now sees the tag itself
        chip = next(c for c in self.row(later).chips if c.ref.name == 'food hall')
        self.assertEqual((chip.shown.wp_id, chip.is_new), (new_id, False))

    def test_a_tag_a_rule_plans_is_created_then_needs_no_decision(self):
        TagRule.objects.create(site=self.site, rule_type=TagRule.IMPLIES, source_wp_id=3, target_name='Capital District')
        self.suggest(self.post, tags=['Union Station'])
        other = self.post_with(501, ['Transit'])             # suggested before the tag exists
        chip = next(c for c in self.row().chips if c.name == 'Capital District')
        self.assertEqual((chip.new_state, chip.on), ('planned', True))
        self.decide(Review.APPROVED, on=['id:2', 'new:Capital District'])
        self.apply()
        self.assertIn('Capital District', self.names())
        chip = next(c for c in self.row(other).chips if c.name == 'Capital District')
        self.assertEqual((chip.is_new, chip.new_state, chip.on), (False, '', True))
        self.assertEqual(self.row(other).pending_new, [])
        to_decide, planned = review_tools.proposals(self.site, review_tools.Inbox(self.site))
        self.assertNotIn('Capital District', [p.name for p in to_decide + planned])

    def test_a_dry_run_sends_nothing_and_changes_nothing(self):
        self.inbox('Food Hall', 'approve')
        self.decide(Review.APPROVED, on=['id:2'])
        batch = self.apply(dry_run=True)
        self.assertEqual(batch.status, ChangeBatch.DONE)
        self.assertEqual(self.wp.writes, [])
        self.assertEqual(self.status(), Review.APPROVED)
        self.assertFalse(WPTag.objects.filter(site=self.site, name='Food Hall').exists())
        self.assertEqual(batch.changes.get(change_type=Change.POST_TERMS).status, Change.DONE)   # "would send"
        self.assertEqual(len(enrich.overview(self.site).ready), 1)

    @override_settings(DTR_WP_WRITES_ENABLED=False)
    def test_with_writes_off_only_a_dry_run_runs(self):
        self.decide(Review.APPROVED, on=['id:2'])
        batch = enrich.queue(self.site, enrich.overview(self.site).ready, dry_run=False)
        with self.assertRaisesMessage(BatchError, 'Writes are off'):
            run_batch(batch, self.wpc)

    def test_a_decision_changed_after_planning_is_left_alone(self):
        self.decide(Review.APPROVED, on=['id:2'])
        batch = enrich.queue(self.site, enrich.overview(self.site).ready, dry_run=False)
        self.decide(Review.APPROVED, on=['id:5'])                       # approved again, differently
        run_to_end(batch, self.wpc)
        change = batch.changes.get()
        self.assertEqual(change.status, Change.SKIPPED)
        self.assertIn('your decision on this post changed', change.note)
        self.assertEqual(self.wp.writes, [])
        self.assertEqual(self.status(), Review.APPROVED)
        self.assertEqual([t.name for t in enrich.overview(self.site).ready[0].add], ['The Dillon'])

    def test_undo_one_post_then_the_rest(self):
        other = self.post_with(501, ['Moore Square'], tags=['Union Station'], new_tags=['Food Hall'])
        self.inbox('Food Hall', 'approve')
        self.decide(Review.APPROVED, on=['id:2'], off=['new:Food Hall'])
        self.decide(Review.APPROVED, post=other, on=['id:2', 'new:Food Hall'])
        before = {self.post: self.names(), other: self.names(other)}
        batch = self.apply()
        food = WPTag.objects.get(site=self.site, name='Food Hall').wp_id
        self.assertEqual(self.names(other), ['Food Hall', 'Moore Square', 'Union Station'])

        undo = self.undo(batch, self.post)
        self.assertEqual(undo.label, f'Undo #{batch.pk} for "{batch.changes.get(wp_id=500).label}"')
        self.assertEqual(self.names(), before[self.post])
        self.assertEqual((self.status(), self.status(other)), (Review.APPROVED, Review.APPLIED))
        batch.refresh_from_db()
        self.assertIsNone(batch.undone_at)
        self.assertIsNotNone(batch.changes.get(wp_id=500).undone_at)
        with self.assertRaisesMessage(BatchError, 'already been undone'):
            plan_undo(batch, only=[batch.changes.get(wp_id=500)])

        self.apply()                                                    # it can be applied again
        self.assertEqual(self.names(), ['Transit', 'Union Station'])
        self.assertEqual(self.status(), Review.APPLIED)

        self.undo(batch)                                                # the rest: the other post, and its new tag
        batch.refresh_from_db()
        self.assertIsNotNone(batch.undone_at)
        self.assertEqual(self.names(other), before[other])
        self.assertEqual(self.status(other), Review.APPROVED)
        self.assertNotIn(food, self.wp.tags)
        self.assertEqual(self.names(), ['Transit', 'Union Station'])    # the second batch's write stays
        with self.assertRaises(BatchError):
            plan_undo(batch)

    def test_undo_can_keep_the_new_tags(self):
        self.inbox('Food Hall', 'approve')
        self.decide(Review.APPROVED, on=['id:2', 'new:Food Hall'])
        batch = self.apply()
        food = WPTag.objects.get(site=self.site, name='Food Hall').wp_id
        self.undo(batch, keep_created=True)
        self.assertEqual(self.names(), ['Transit'])
        self.assertIn(food, self.wp.tags)
        batch.refresh_from_db()
        self.assertIsNotNone(batch.undone_at)

    def test_after_undoing_every_post_only_the_new_tags_are_left(self):
        self.inbox('Food Hall', 'approve')
        self.decide(Review.APPROVED, on=['id:2', 'new:Food Hall'])
        batch = self.apply()
        food = WPTag.objects.get(site=self.site, name='Food Hall').wp_id
        self.undo(batch, self.post)
        with self.assertRaisesMessage(BatchError, 'Only the tags this batch created are left'):
            plan_undo(batch, keep_created=True)
        self.undo(batch)
        self.assertNotIn(food, self.wp.tags)

    def test_stopping_a_batch_part_way_leaves_the_rest_approved(self):
        other = self.post_with(501, tags=['Union Station'])            # no tags, so it goes first
        self.decide(Review.APPROVED, on=['id:2'])
        self.decide(Review.APPROVED, post=other, on=['id:2'])
        batch = enrich.queue(self.site, enrich.overview(self.site).ready, dry_run=False)
        run_batch(batch, self.wpc, time_budget=10, clock=lambda: 100 if self.wp.writes else 0)   # time's up after one
        self.assertEqual((self.status(other), self.status()), (Review.APPLIED, Review.APPROVED))
        view = enrich.overview(self.site)
        self.assertEqual(([b.pk for b in view.stopped], [p.post for p in view.busy], view.ready), ([batch.pk], [self.post], []))
        self.assertContains(self.client.get(reverse('ai_lab_dtraleigh:batch', args=[batch.pk])), "Stop: don't send the rest")
        self.client.post(reverse('ai_lab_dtraleigh:batch_stop', args=[batch.pk]))
        batch.refresh_from_db()
        self.assertEqual(batch.status, ChangeBatch.DONE)
        self.assertIn('stopped', batch.changes.get(wp_id=500).note)
        self.assertEqual(self.names(), ['Transit'])
        self.assertEqual([p.post for p in enrich.overview(self.site).ready], [self.post])
        with self.assertRaisesMessage(BatchError, 'already finished'):
            apply_tools.cancel_rest(batch)

    def test_a_new_tag_decision_after_applying_waits(self):
        self.decide(Review.APPROVED, on=['id:2'])          # Food Hall stays unselected and undecided
        self.apply()
        self.inbox('Food Hall', 'approve')
        row = self.row()
        self.assertEqual([c.name for c in row.new_since], ['Food Hall'])
        self.assertEqual(row.adds, [])

    def test_what_a_new_tag_decision_added_stays_counted_after_applying(self):
        self.decide(Review.APPROVED, on=['id:2'])
        self.inbox('Food Hall', 'approve')                  # reaches the approved post...
        self.apply()                                        # ...is written, and recorded as chosen
        self.assertIn({'id': None, 'name': 'Food Hall'}, Review.objects.get(post=self.post).add)
        self.assertIn('Food Hall', self.names())
        self.assertEqual(review_tools.acceptance(self.site).sources['new'].started_off.kept, 1)


class ApplyTagsPageTests(ApplyTagsTestCase):
    def run_view(self, batch):
        with mock.patch.object(WordPressClient, 'for_site', return_value=self.wpc):
            return self.client.post(reverse('ai_lab_dtraleigh:batch_run', args=[batch.pk]),
                                    HTTP_ACCEPT='application/json').json()

    def test_needs_staff(self):
        self.client.force_login(get_user_model().objects.create_user('someone'))
        self.assertEqual(self.client.get(reverse('ai_lab_dtraleigh:apply_tags')).status_code, 403)

    def test_dry_run_apply_and_undo_one_post_from_the_pages(self):
        url = reverse('ai_lab_dtraleigh:apply_tags')
        self.assertContains(self.client.get(url), 'Nothing is ready to write')
        self.decide(Review.APPROVED, on=['id:2'])
        page = self.client.get(url)
        self.assertContains(page, 'ready to write')
        self.assertContains(page, '+ Union Station')
        self.assertContains(page, 'Apply to ')

        response = self.client.post(url, {'mode': 'dry_run'})
        batch = ChangeBatch.objects.get(kind=ChangeBatch.ENRICH)
        self.assertRedirects(response, reverse('ai_lab_dtraleigh:changes') + f'?run={batch.pk}',
                             fetch_redirect_response=False)
        self.assertTrue(batch.dry_run)
        with override_settings(DTR_WP_WRITES_ENABLED=False):
            self.client.post(url, {'mode': 'apply'})
        self.client.post(url, {'mode': 'apply', 'limit': 'some'})
        self.assertEqual(ChangeBatch.objects.filter(kind=ChangeBatch.ENRICH).count(), 1)

        self.client.post(url, {'mode': 'apply', 'limit': '1'})
        real = ChangeBatch.objects.get(kind=ChangeBatch.ENRICH, dry_run=False)
        self.assertTrue(self.run_view(real)['finished'])
        self.assertEqual((self.status(), self.names()), (Review.APPLIED, ['Transit', 'Union Station']))

        post_url = reverse('ai_lab_dtraleigh:post', args=[self.post.pk])
        self.assertContains(self.client.get(post_url), 'Undo this post')
        self.assertContains(self.client.get(reverse('ai_lab_dtraleigh:batch', args=[real.pk])), 'Undo this post')
        change = real.changes.get(change_type=Change.POST_TERMS)
        response = self.client.post(reverse('ai_lab_dtraleigh:batch_undo', args=[real.pk]),
                                    {'change': change.pk, 'mode': 'apply'})
        undo = ChangeBatch.objects.get(kind=ChangeBatch.UNDO)
        self.assertRedirects(response, reverse('ai_lab_dtraleigh:batch', args=[undo.pk]), fetch_redirect_response=False)
        self.assertEqual(undo.changes.get().intent['undoes'], change.pk)
        self.run_view(undo)
        self.assertEqual((self.status(), self.names()), (Review.APPROVED, ['Transit']))
        self.assertContains(self.client.get(post_url), 'Apply this post')
        self.assertContains(self.client.get(url + f'?post={self.post.pk}'), 'Showing one post only')

    def test_an_applied_post_cannot_be_skipped(self):
        self.decide(Review.APPROVED, on=['id:2'])
        self.apply()
        response = self.client.post(reverse('ai_lab_dtraleigh:review_decide', args=[self.post.pk]),
                                    json.dumps({'action': 'skip'}), content_type='application/json')
        self.assertEqual(response.status_code, 400)
        self.assertIn('already in WordPress', response.json()['error'])
        self.assertEqual(self.status(), Review.APPLIED)

    def test_the_tab_comes_after_review(self):
        html = self.client.get(reverse('ai_lab_dtraleigh:review')).content.decode()
        html = html[html.index('dtr-tabs'):]
        order = ['review', 'apply_tags', 'stats']
        positions = [html.index(f'href="{reverse(f"ai_lab_dtraleigh:{name}")}"') for name in order]
        self.assertEqual(positions, sorted(positions))
        self.assertIn('Next: Apply tags', html)
        page = self.client.get(reverse('ai_lab_dtraleigh:apply_tags')).content.decode()
        self.assertIn('Step 10:', page)


class ApplyTagsCommandTests(ApplyTagsTestCase):
    def call(self, *args):
        out = io.StringIO()
        with mock.patch('ai_lab_dtraleigh.management.commands.dtr_apply.get_client', return_value=self.wpc):
            call_command('dtr_apply', '--site', 'dev', *args, stdout=out)
        return out.getvalue()

    def test_enrich_undo_one_post_and_restore(self):
        other = self.post_with(501, tags=['Union Station'])         # no tags yet, so it goes first
        self.decide(Review.APPROVED, on=['id:2'])
        self.decide(Review.APPROVED, post=other, on=['id:2'])
        snapshot = fetch_snapshot(self.site, self.wpc)
        self.assertIn('Dry run: nothing was sent', self.call('--enrich'))
        self.assertEqual(self.wp.writes, [])

        self.call('--enrich', '--limit', '1', '--commit')
        batch = ChangeBatch.objects.get(kind=ChangeBatch.ENRICH, dry_run=False)
        self.assertEqual((self.status(other), self.status()), (Review.APPLIED, Review.APPROVED))
        self.call('--undo', str(batch.pk), '--post', str(other.wp_id), '--commit')
        self.assertEqual((self.status(other), self.names(other)), (Review.APPROVED, []))

        self.call('--enrich', '--commit')
        self.assertEqual((self.names(), self.names(other)), (['Transit', 'Union Station'], ['Union Station']))
        with tempfile.TemporaryDirectory() as folder:
            path = os.path.join(folder, 'live.json')
            with open(path, 'w', encoding='utf-8') as f:
                json.dump(snapshot, f)
            self.assertIn('Dry run', self.call('--restore', path))
            self.assertEqual(self.names(), ['Transit', 'Union Station'])
            self.call('--restore', path, '--commit')
        self.assertEqual((self.names(), self.names(other)), (['Transit'], []))
        self.assertEqual(ChangeBatch.objects.filter(kind=ChangeBatch.RESTORE, dry_run=False).count(), 1)

    def test_restore_finds_recreated_tags_by_slug_and_lists_missing_ones(self):
        snapshot = fetch_snapshot(self.site, self.wpc)                  # post 500 has Transit (3)
        transit = self.wp.tags.pop(3)                                   # deleted, then recreated with a new ID
        self.wp.add_tag(900, 'Transit', slug=transit['slug'])
        self.wp.posts[500]['tags'] = []
        WPTag.objects.filter(site=self.site, wp_id=3).update(wp_id=900)
        plan = enrich.plan_restore(self.site, snapshot, dry_run=False)
        run_to_end(plan.batch, self.wpc)
        self.assertEqual(self.wp.posts[500]['tags'], [900])
        mine = next(p for p in snapshot['posts'] if p['id'] == 500)
        mine['tags'].append(777)
        snapshot['tags'].append({'id': 777, 'name': 'Gone', 'slug': 'gone'})
        self.assertEqual(enrich.plan_restore(self.site, snapshot, post_wp_id=500).missing, [('Gone', 1)])
        with self.assertRaisesMessage(enrich.EnrichError, 'not'):
            enrich.plan_restore(self.site, {**snapshot, 'site': 'live'})
        with self.assertRaisesMessage(enrich.EnrichError, 'not in the snapshot'):
            enrich.plan_restore(self.site, snapshot, post_wp_id=12345)


# -- Approving every waiting post at once (dtr_approve) ----------------------------------------

class ApproveAllTests(ApplyTagsTestCase):
    """Post 500's suggestion: Union Station (model, selected), The Dillon (mention) and Food Hall (new, undecided)."""

    def approve_all(self, **kwargs):
        return review_tools.approve_all(self.site, user=self.staff, **kwargs)

    def test_a_dry_run_counts_both_ways_and_saves_nothing(self):
        result = self.approve_all(where_suggested=True)
        self.assertEqual((result.posts, result.errors, result.nothing), (1, 0, 0))
        self.assertEqual((dict(result.as_shown), dict(result.extra)), ({'model': 1}, {'mention': 1, 'new': 1}))
        self.assertEqual((dict(result.waiting), result.waiting_posts), ({'Food Hall': 1}, 1))
        self.assertFalse(Review.objects.exists())

    def test_as_shown_adds_what_starts_selected(self):
        self.approve_all(commit=True)
        row = self.row()
        self.assertEqual((row.status, [t.name for t in row.adds]), (Review.APPROVED, ['Union Station']))
        self.assertEqual(Review.objects.get(post=self.post).reject, [])     # left undecided, so New tags still reaches it
        self.assertEqual([p.post.wp_id for p in enrich.overview(self.site).ready], [500])

    def test_where_suggested_adds_every_suggestion_and_waits_for_new_tags(self):
        self.approve_all(where_suggested=True, commit=True)
        row = self.row()
        self.assertEqual(sorted(t.name for t in row.adds), ['Food Hall', 'The Dillon', 'Union Station'])
        self.assertEqual([p.post.wp_id for p in enrich.overview(self.site).waiting], [500])
        self.inbox('Food Hall', 'approve')
        self.assertEqual([p.post.wp_id for p in enrich.overview(self.site).ready], [500])
        self.apply()
        self.assertEqual(self.names(), ['Food Hall', 'The Dillon', 'Transit', 'Union Station'])

    def test_your_decisions_and_new_tags_rejections_stay(self):
        self.decide(Review.APPROVED, off=['id:2'])          # you turned Union Station down, then reopened the post
        self.decide(Review.OPEN)
        self.inbox('Food Hall', 'reject')
        result = self.approve_all(where_suggested=True, commit=True)
        self.assertEqual(result.waiting_posts, 0)
        self.assertEqual([t.name for t in self.row().adds], ['The Dillon'])

    def test_failed_and_finished_posts_are_left_alone(self):
        done = self.post_with(501, tags=['Union Station'])
        self.decide(Review.SKIPPED, post=done)
        failed = self.post_with(502, tags=['Union Station'])
        Suggestion.objects.filter(post=failed, is_current=True).update(status=Suggestion.ERROR)
        result = self.approve_all(commit=True)
        self.assertEqual((result.posts, result.errors), (1, 1))
        self.assertEqual((self.status(), self.status(done)), (Review.APPROVED, Review.SKIPPED))
        self.assertFalse(Review.objects.filter(post=failed).exists())

    def test_command(self):
        def call(*args):
            out = io.StringIO()
            call_command('dtr_approve', '--site', self.site.key, *args, stdout=out)
            return out.getvalue()
        text = call('--where-suggested')
        self.assertIn('1 post(s) waiting for review', text)
        self.assertIn('Food Hall (1)', text)
        self.assertIn('Dry run: nothing was saved', text)
        self.assertFalse(Review.objects.exists())
        self.assertIn('Approved 1 post(s) as shown', call('--commit'))
        self.assertEqual(self.status(), Review.APPROVED)
        self.assertIn('0 post(s) waiting for review', call())
