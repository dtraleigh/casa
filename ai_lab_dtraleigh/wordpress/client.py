"""REST client for the dtraleigh.com WordPress sites.

This is the only code in casa that writes to WordPress. Every write method goes
through `_write()`, which sends nothing unless settings.DTR_WP_WRITES_ENABLED is
True *and* the caller passed dry_run=False. Otherwise it logs what it would have
sent and returns a simulated result. dry_run defaults to True on every method.

The one exception is `probe()`, which dtr_wp_check uses to send requests the
casa Tagger plugin must refuse. It only sends a request that changes nothing even
if the plugin were missing (see `probe()`).

The application password travels only in the Authorization header. It is never
logged, and no exception message contains it.
"""
import html
import logging
import re
import secrets
import time
import xmlrpc.client
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit

import requests
from django.conf import settings

logger = logging.getLogger(__name__)

USER_AGENT = 'casa-dtraleigh-tagger/1.0'
PER_PAGE = 100
MIN_INTERVAL = 0.25          # seconds between requests
MIN_WRITE_INTERVAL = 1.0     # seconds between writes: about one a second, gently on the live site
MAX_RETRIES = 3
BACKOFF_SECONDS = 2.0        # 2, 4, 8
MAX_RETRY_AFTER = 60.0
# Reads are retried on any of these. Writes are retried only on statuses that
# mean the request was turned away before WordPress acted on it.
READ_RETRY_STATUSES = frozenset({429, 500, 502, 503, 504})
WRITE_RETRY_STATUSES = frozenset({429, 503})

POST_STATUSES = ('publish', 'future', 'draft', 'pending', 'private')
TAG_FIELDS = 'id,name,slug,description,count'
CATEGORY_FIELDS = 'id,name,slug,description,parent,count'

# An ID no post, tag or user has. Probes aim at it so that, if a request got
# past the plugin, WordPress would answer 404 and change nothing.
PROBE_ID = 999999999


class WordPressError(Exception):
    """WordPress answered with an error, or couldn't be reached."""

    def __init__(self, message, *, status=None, code=None, method=None, path=None, data=None):
        super().__init__(message)
        self.message = message
        self.status = status
        self.code = code
        self.method = method
        self.path = path
        self.data = data or {}

    def __str__(self):
        where = f'{self.method} {self.path}: ' if self.method else ''
        status = f'{self.status} ' if self.status else ''
        code = f'{self.code}: ' if self.code else ''
        return f'{where}{status}{code}{self.message}'


@dataclass
class WriteResult:
    method: str
    path: str
    payload: dict
    sent: bool
    data: Any = None
    # create_tag only: WordPress already had a tag with that name, and data is that tag.
    existed: bool = False

    @property
    def dry_run(self):
        return not self.sent


@dataclass
class ProbeResult:
    status: int
    code: str | None
    message: str


def decode_term(term):
    """WordPress stores '&' in term names as '&amp;' and returns it that way."""
    term = dict(term)
    if 'name' in term:
        term['name'] = html.unescape(term['name'] or '')
    return term


def _no_auth(request):
    """Overrides the session's Basic Auth for one request."""
    return request


# Probes that don't aim at PROBE_ID, with the exact body each may send. Each is
# harmless without the plugin: an empty profile update changes nothing, a tag
# with an empty name is rejected, the role can't publish, and the batch only
# touches PROBE_ID. dtr_wp_check sends them only after confirming the role.
HARMLESS_PROBES = (
    ('POST', '/wp/v2/users/me', {}),
    ('POST', '/wp/v2/tags', {'name': ''}),
    ('POST', '/wp/v2/posts', {'title': 'casa plugin probe', 'status': 'publish'}),
    ('POST', '/batch/v1', {'requests': [
        {'method': 'POST', 'path': f'/wp/v2/posts/{PROBE_ID}', 'body': {'content': 'x'}},
    ]}),
)


class WordPressClient:
    def __init__(self, base_url, user, password, *, timeout=None, session=None,
                 min_interval=MIN_INTERVAL, min_write_interval=MIN_WRITE_INTERVAL, sleep=time.sleep):
        parts = urlsplit(base_url or '')
        if parts.scheme != 'https' or not parts.netloc:
            raise ValueError(f'WordPress address must use https: {base_url!r}')
        self.base_url = base_url.rstrip('/')
        self.host = parts.netloc
        self.api_root = self.base_url + '/wp-json'
        self.timeout = timeout if timeout is not None else settings.DTR_WP_TIMEOUT
        self.session = session or requests.Session()
        self.session.headers['User-Agent'] = USER_AGENT
        self.session.auth = (user, password)
        self._user = user
        self._min_interval = min_interval
        self._min_write_interval = min_write_interval
        self._sleep = sleep
        self._last_request = None
        self._last_write = None
        self.request_count = 0

    @classmethod
    def for_site(cls, site, **kwargs):
        user, password = site.credentials()
        return cls(site.base_url, user, password, **kwargs)

    def __repr__(self):
        return f'<WordPressClient {self.base_url}>'

    # -- transport -------------------------------------------------------

    def _wait(self):
        if self._last_request is not None:
            gap = self._min_interval - (time.monotonic() - self._last_request)
            if gap > 0:
                self._sleep(gap)

    @staticmethod
    def _retry_delay(attempt, response=None):
        delay = BACKOFF_SECONDS * (2 ** attempt)
        if response is not None:
            try:
                delay = max(delay, float(response.headers.get('Retry-After', '')))
            except ValueError:
                pass
        return min(delay, MAX_RETRY_AFTER)

    def _request(self, method, path, *, params=None, json=None, data=None, headers=None,
                 url=None, anonymous=False, retry_statuses=READ_RETRY_STATUSES,
                 retry_connection_errors=True):
        url = url or self.api_root + path
        attempt = 0
        while True:
            self._wait()
            started = time.monotonic()
            try:
                response = self.session.request(
                    method, url, params=params, json=json, data=data, headers=headers,
                    timeout=self.timeout, allow_redirects=False,
                    auth=_no_auth if anonymous else None,
                )
            except requests.exceptions.SSLError as exc:
                self._last_request = time.monotonic()
                raise WordPressError(
                    f'TLS certificate check failed for {self.host}', method=method, path=path,
                ) from exc
            except (requests.ConnectionError, requests.Timeout) as exc:
                self._last_request = time.monotonic()
                if retry_connection_errors and attempt < MAX_RETRIES:
                    delay = self._retry_delay(attempt)
                    logger.warning('%s %s %s: %s; retrying in %.0fs', self.host, method, path,
                                   type(exc).__name__, delay)
                    self._sleep(delay)
                    attempt += 1
                    continue
                raise WordPressError(
                    f'could not reach {self.host} ({type(exc).__name__})', method=method, path=path,
                ) from exc

            self._last_request = time.monotonic()
            self.request_count += 1
            logger.debug('%s %s %s -> %s in %.1fs', self.host, method, path,
                         response.status_code, self._last_request - started)
            if response.status_code in retry_statuses and attempt < MAX_RETRIES:
                delay = self._retry_delay(attempt, response)
                logger.warning('%s %s %s -> %s; retrying in %.0fs', self.host, method, path,
                               response.status_code, delay)
                self._sleep(delay)
                attempt += 1
                continue
            return response

    @staticmethod
    def _body(response):
        try:
            return response.json()
        except ValueError:
            return None

    def _check(self, response, method, path):
        """Raise WordPressError unless the response is a 2xx."""
        status = response.status_code
        if 300 <= status < 400:
            raise WordPressError(
                f'unexpected redirect to {response.headers.get("Location", "?")}',
                status=status, method=method, path=path,
            )
        if status >= 400:
            body = self._body(response)
            if isinstance(body, dict):
                raise WordPressError(
                    body.get('message') or 'error', status=status, code=body.get('code'),
                    method=method, path=path, data=body.get('data') if isinstance(body.get('data'), dict) else None,
                )
            raise WordPressError('error (not a WordPress API reply)', status=status, method=method, path=path)

    def _json(self, response, method, path):
        body = self._body(response)
        if body is None:
            raise WordPressError('reply was not JSON', status=response.status_code, method=method, path=path)
        return body

    # -- reads -----------------------------------------------------------

    def get_response(self, path, params=None, *, anonymous=False):
        response = self._request('GET', path, params=params, anonymous=anonymous)
        self._check(response, 'GET', path)
        return response

    def get(self, path, params=None, *, anonymous=False):
        return self._json(self.get_response(path, params, anonymous=anonymous), 'GET', path)

    def iter_pages(self, path, params=None):
        """Yield each page of a list endpoint, 100 items at a time."""
        params = dict(params or {}, per_page=PER_PAGE)
        page = 1
        while True:
            params['page'] = page
            response = self.get_response(path, params)
            items = self._json(response, 'GET', path)
            yield items
            try:
                total_pages = int(response.headers.get('X-WP-TotalPages') or 1)
            except ValueError:
                total_pages = 1
            if page >= total_pages or not items:
                return
            page += 1

    def count(self, path, params=None):
        """X-WP-Total for a list endpoint, fetching a single item."""
        response = self.get_response(path, dict(params or {}, per_page=1, _fields='id'))
        return int(response.headers.get('X-WP-Total') or 0)

    def me(self):
        return self.get('/wp/v2/users/me', {'context': 'edit'})

    def plugin_status(self):
        return self.get('/casa-tagger/v1/status')

    def list_terms(self, taxonomy, *, include=None):
        """Every tag or category, names decoded. `include` limits it to those IDs."""
        if taxonomy not in ('tags', 'categories'):
            raise ValueError(taxonomy)
        params = {
            '_fields': TAG_FIELDS if taxonomy == 'tags' else CATEGORY_FIELDS,
            'orderby': 'id', 'order': 'asc',
        }
        if include:
            params['include'] = ','.join(str(i) for i in sorted(include))
        return [decode_term(t) for page in self.iter_pages(f'/wp/v2/{taxonomy}', params) for t in page]

    def iter_post_pages(self, fields, *, statuses=POST_STATUSES, include=None, filters=None):
        """Pages of posts in the given statuses, with context=edit so raw fields are included."""
        params = {
            'status': ','.join(statuses), 'context': 'edit', '_fields': fields,
            'orderby': 'id', 'order': 'asc', **(filters or {}),
        }
        if include:
            params['include'] = ','.join(str(i) for i in sorted(include))
        yield from self.iter_pages('/wp/v2/posts', params)

    def get_post(self, post_id, *, fields=None):
        params = {'context': 'edit'}
        if fields:
            params['_fields'] = fields
        return self.get(f'/wp/v2/posts/{int(post_id)}', params)

    def post_terms(self, post_ids):
        """{post ID: {'tags': [...], 'categories': [...]}} read fresh from WordPress.
        Posts that no longer exist (or are in the trash) are left out."""
        terms = {}
        for page in self.iter_post_pages('id,tags,categories', include=post_ids):
            for post in page:
                terms[post['id']] = {'tags': sorted(post.get('tags') or []),
                                     'categories': sorted(post.get('categories') or [])}
        return terms

    def posts_with_term(self, taxonomy, term_id):
        """Every post, in any status sync reads, that has this tag or category, with its current terms."""
        posts = []
        for page in self.iter_post_pages('id,tags,categories', filters={taxonomy: int(term_id)}):
            posts.extend({'id': p['id'], 'tags': sorted(p.get('tags') or []),
                          'categories': sorted(p.get('categories') or [])} for p in page)
        return posts

    def get_term(self, taxonomy, term_id):
        """One tag or category, name decoded. Raises WordPressError (code rest_term_invalid) if it's gone."""
        fields = TAG_FIELDS if taxonomy == 'tags' else CATEGORY_FIELDS
        return decode_term(self.get(f'/wp/v2/{taxonomy}/{int(term_id)}', {'_fields': fields}))

    # -- writes: every one goes through _write ---------------------------

    def _write(self, method, path, payload, *, dry_run, simulated, params=None):
        if dry_run or not settings.DTR_WP_WRITES_ENABLED:
            reason = 'dry run' if dry_run else 'DTR_WP_WRITES_ENABLED is off'
            logger.info('Not sent (%s): %s %s %s %s', reason, self.host, method, path, payload)
            return WriteResult(method, path, payload, sent=False, data=simulated)

        if self._last_write is not None:
            gap = self._min_write_interval - (time.monotonic() - self._last_write)
            if gap > 0:
                self._sleep(gap)
        logger.info('Sending %s %s %s %s', self.host, method, path, payload)
        self._last_write = time.monotonic()
        response = self._request(
            method, path, params=params, json=payload,
            retry_statuses=WRITE_RETRY_STATUSES, retry_connection_errors=False,
        )
        self._check(response, method, path)
        return WriteResult(method, path, payload, sent=True, data=self._json(response, method, path))

    def create_tag(self, name, *, slug=None, description=None, dry_run=True):
        """Create a tag. If WordPress already has one with that name, returns it with existed=True."""
        return self._create_term('tags', name, slug=slug, description=description, dry_run=dry_run)

    def create_category(self, name, *, slug=None, description=None, parent=None, dry_run=True):
        """Create a category (undo uses this to restore a deleted one)."""
        return self._create_term('categories', name, slug=slug, description=description, parent=parent,
                                 dry_run=dry_run)

    def _create_term(self, taxonomy, name, *, slug=None, description=None, parent=None, dry_run):
        path = f'/wp/v2/{taxonomy}'
        fields = TAG_FIELDS if taxonomy == 'tags' else CATEGORY_FIELDS
        payload = {'name': name}
        if slug:
            payload['slug'] = slug
        if description:
            payload['description'] = description
        if parent:
            payload['parent'] = int(parent)
        try:
            result = self._write('POST', path, payload, dry_run=dry_run, params={'_fields': fields},
                                 simulated={'id': None, 'name': name, 'slug': slug or ''})
        except WordPressError as exc:
            term_id = exc.data.get('term_id')
            if exc.code != 'term_exists' or not term_id:
                raise
            existing = self.get(f'{path}/{int(term_id)}', {'_fields': fields})
            logger.info('%s already has %s %r (id %s); using it', self.host, taxonomy, name, term_id)
            return WriteResult('POST', path, payload, sent=True, data=decode_term(existing), existed=True)
        if result.sent:
            result.data = decode_term(result.data)
        return result

    def rename_tag(self, tag_id, name, *, slug=None, dry_run=True):
        payload = {'name': name}
        if slug:
            payload['slug'] = slug
        result = self._write('POST', f'/wp/v2/tags/{int(tag_id)}', payload, dry_run=dry_run,
                             params={'_fields': TAG_FIELDS},
                             simulated={'id': tag_id, 'name': name, 'slug': slug or ''})
        if result.sent:
            result.data = decode_term(result.data)
        return result

    def delete_tag(self, tag_id, *, dry_run=True):
        # Terms have no trash, so WordPress requires force=true.
        return self._write('DELETE', f'/wp/v2/tags/{int(tag_id)}', None, dry_run=dry_run,
                           params={'force': 'true'}, simulated={'deleted': True, 'previous': {'id': tag_id}})

    def delete_category(self, category_id, *, dry_run=True):
        return self._write('DELETE', f'/wp/v2/categories/{int(category_id)}', None, dry_run=dry_run,
                           params={'force': 'true'},
                           simulated={'deleted': True, 'previous': {'id': category_id}})

    def set_post_tags(self, post_id, tag_ids, *, dry_run=True):
        """Replace a post's whole tag list. WordPress has no "add one tag" request."""
        return self.set_post_terms(post_id, tags=tag_ids, dry_run=dry_run)

    def set_post_categories(self, post_id, category_ids, *, dry_run=True):
        return self.set_post_terms(post_id, categories=category_ids, dry_run=dry_run)

    def set_post_terms(self, post_id, *, tags=None, categories=None, dry_run=True):
        """Replace a post's tags, categories or both, in one request, and check what WordPress saved."""
        payload = {}
        if tags is not None:
            payload['tags'] = sorted({int(i) for i in tags})
        if categories is not None:
            payload['categories'] = sorted({int(i) for i in categories})
        if not payload:
            raise ValueError('set_post_terms needs tags or categories')
        path = f'/wp/v2/posts/{int(post_id)}'
        result = self._write('POST', path, payload, dry_run=dry_run,
                             params={'_fields': ','.join(['id', *payload, 'modified_gmt'])},
                             simulated={'id': post_id, **payload})
        if result.sent:
            for field, wanted in payload.items():
                saved = sorted(result.data.get(field) or [])
                if saved != wanted:
                    raise WordPressError(f'WordPress saved {field} {saved}, not {wanted}',
                                         method='POST', path=path)
        return result

    # -- probes for dtr_wp_check -----------------------------------------

    def probe(self, method, path, *, params=None, json=None, anonymous=False):
        """Send a request that is expected to fail, and return what WordPress said.

        A probe other than GET must aim at PROBE_ID or be one of HARMLESS_PROBES
        exactly, so it changes nothing even if it got through.
        """
        method = method.upper()
        if method not in ('GET', 'HEAD'):
            aimed = re.search(rf'/{PROBE_ID}(?:/|$)', path) is not None
            listed = any(method == m and path == p and json == b for m, p, b in HARMLESS_PROBES)
            if not (aimed or listed):
                raise ValueError(f'Not a harmless probe: {method} {path}')
        response = self._request(method, path, params=params, json=json, anonymous=anonymous,
                                 retry_statuses=frozenset({429}), retry_connection_errors=False)
        body = self._body(response)
        if isinstance(body, dict):
            return ProbeResult(response.status_code, body.get('code'), body.get('message') or '')
        return ProbeResult(response.status_code, None, '')

    def probe_password_login(self):
        """Try wp-login.php with a random password. Returns the page text.

        The plugin refuses the account before WordPress checks the password, so
        this can never sign in. Wordfence may still count it as a failed login.
        """
        response = self._request(
            'POST', '/wp-login.php', url=self.base_url + '/wp-login.php', anonymous=True,
            data={'log': self._user, 'pwd': secrets.token_urlsafe(24), 'wp-submit': 'Log In'},
            retry_statuses=frozenset(), retry_connection_errors=False,
        )
        return response.status_code, response.text

    def probe_xmlrpc(self):
        """Call wp.getProfile over XML-RPC with the application password, which the plugin refuses.

        Returns (fault code, fault string), or (None, reason) if the reply wasn't an XML-RPC fault.
        """
        user, password = self.session.auth
        payload = xmlrpc.client.dumps((1, user, password), 'wp.getProfile')
        response = self._request(
            'POST', '/xmlrpc.php', url=self.base_url + '/xmlrpc.php', anonymous=True,
            data=payload.encode('utf-8'), headers={'Content-Type': 'text/xml'},
            retry_statuses=frozenset(), retry_connection_errors=False,
        )
        try:
            xmlrpc.client.loads(response.content)
        except xmlrpc.client.Fault as fault:
            return fault.faultCode, fault.faultString
        except Exception as exc:  # blocked outright, an HTML error page, etc.
            return None, f'HTTP {response.status_code}, not an XML-RPC reply ({type(exc).__name__})'
        return None, 'XML-RPC accepted the application password'
