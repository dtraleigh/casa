"""Copies a site's tags, categories and posts from WordPress into casa's cache. Read-only.

A full sync fetches every post. Later syncs first list every post's ID and
modified date (17 small requests for about 1,700 posts), then fetch only the
posts that are new or changed. Listing every ID also shows which posts were
deleted or trashed in WordPress.

Tags and categories are fetched whole every time: about 8 small requests.

A recent sync (the Posts page's Recent Sync button, or dtr_sync --recent) lists
only the posts WordPress says were modified in the last RECENT_DAYS days, then
fetches the ones that differ from casa's copy: usually one or two requests in
all. It skips the tag and category lists, fetching only the ones those posts use
that casa hasn't seen, and it can't notice deleted posts. A full sync does both.
(The Posts page's Full Sync button is the sync described in the first paragraph;
dtr_sync --full refetches every post.)
"""
import hashlib
import html
import logging
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone as dt_timezone
from pathlib import Path

from django.conf import settings
from django.db import router, transaction
from django.utils import timezone

from ai_lab_dtraleigh.models import WPCategory, WPPost, WPTag
from ai_lab_dtraleigh.tagging.text import html_to_text
from ai_lab_dtraleigh.wordpress.client import PER_PAGE, POST_STATUSES, WordPressClient

logger = logging.getLogger(__name__)

POST_FIELDS = 'id,title.raw,status,date_gmt,modified_gmt,link,categories,tags,content.raw'
SWEEP_FIELDS = 'id,modified_gmt'
SNAPSHOT_POST_FIELDS = 'id,title.raw,status,modified_gmt,categories,tags'
SNAPSHOT_FORMAT = 'casa-dtraleigh-snapshot/1'
RECENT_DAYS = 30            # how far back a recent sync looks
SNAPSHOT_DIR = Path(settings.BASE_DIR) / 'dtraleigh_snapshots'      # where dtr_snapshot saves, by default
POST_UPDATE_FIELDS = [
    'title', 'status', 'date_gmt', 'modified_gmt', 'link',
    'content_raw', 'content_text', 'content_hash', 'synced_at',
]


@dataclass
class TermStats:
    created: int = 0
    updated: int = 0
    deleted: int = 0
    total: int = 0


@dataclass
class SyncStats:
    full: bool
    recent_days: int | None = None
    tags: TermStats = field(default_factory=TermStats)
    categories: TermStats = field(default_factory=TermStats)
    posts_checked: int = 0      # a recent sync: posts WordPress listed as recently modified
    posts_fetched: int = 0
    posts_created: int = 0
    posts_updated: int = 0
    posts_deleted: int = 0
    posts_total: int = 0
    requests: int = 0
    seconds: float = 0.0

    def summary(self):
        if self.recent_days:
            return (
                f'Recent sync (posts modified in the last {self.recent_days} days): {self.posts_checked} found, '
                f'{self.posts_created} new, {self.posts_updated} changed. '
                f'{self.requests} requests in {self.seconds:.0f}s.'
            )
        kind = 'Full sync' if self.full else 'Sync'
        return (
            f'{kind}: {self.posts_total} posts ({self.posts_created} new, {self.posts_updated} changed, '
            f'{self.posts_deleted} removed), {self.tags.total} tags, {self.categories.total} categories. '
            f'{self.requests} requests in {self.seconds:.0f}s.'
        )


def parse_gmt(value):
    """WordPress's *_gmt fields are UTC without an offset, or null."""
    if not value:
        return None
    return datetime.fromisoformat(value).replace(tzinfo=dt_timezone.utc)


def content_hash(raw):
    return hashlib.sha256((raw or '').encode('utf-8')).hexdigest()


def _chunks(items, size=PER_PAGE):
    items = list(items)
    for start in range(0, len(items), size):
        yield items[start:start + size]


def _term_values(model, item):
    values = {
        'name': item.get('name') or '',
        'slug': item.get('slug') or '',
        'description': item.get('description') or '',
        'count': item.get('count') or 0,
    }
    if model is WPCategory:
        values['parent_wp_id'] = item.get('parent') or 0
    return values


def _save_terms(site, model, items, *, delete_missing):
    """Upsert terms from WordPress. Returns their stats and a {wp_id: pk} map."""
    stats = TermStats()
    existing = {t.wp_id: t for t in model.objects.filter(site=site)}
    to_create, to_update = [], []
    seen = set()
    for item in items:
        seen.add(item['id'])
        values = _term_values(model, item)
        obj = existing.get(item['id'])
        if obj is None:
            to_create.append(model(site=site, wp_id=item['id'], **values))
        elif any(getattr(obj, k) != v for k, v in values.items()):
            for k, v in values.items():
                setattr(obj, k, v)
            obj.synced_at = timezone.now()
            to_update.append(obj)

    gone = [term.pk for wp_id, term in existing.items() if wp_id not in seen]
    with transaction.atomic(using=router.db_for_write(model)):
        model.objects.bulk_create(to_create)
        if to_update:
            model.objects.bulk_update(to_update, [*_term_values(model, {}).keys(), 'synced_at'])
        if delete_missing and gone:
            model.objects.filter(pk__in=gone).delete()
            stats.deleted = len(gone)
    stats.created, stats.updated = len(to_create), len(to_update)
    stats.total = model.objects.filter(site=site).count()
    return stats, dict(model.objects.filter(site=site).values_list('wp_id', 'pk'))


def post_values(item, now):
    raw = (item.get('content') or {}).get('raw') or ''
    return {
        'title': html.unescape((item.get('title') or {}).get('raw') or ''),
        'status': item.get('status') or '',
        'date_gmt': parse_gmt(item.get('date_gmt')),
        'modified_gmt': parse_gmt(item.get('modified_gmt')),
        'link': (item.get('link') or '')[:500],
        'content_raw': raw,
        'content_text': html_to_text(raw),
        'content_hash': content_hash(raw),
        'synced_at': now,
    }


class _PostWriter:
    """Saves pages of posts and their tag and category links."""

    def __init__(self, site, client, tag_map, category_map, stats):
        self.site = site
        self.client = client
        self.maps = {'tags': tag_map, 'categories': category_map}
        self.stats = stats
        self.db = router.db_for_write(WPPost)

    def _resolve_unknown_terms(self, items):
        """Fetch terms that posts use but the term sync didn't return (created in between)."""
        for taxonomy, model in (('tags', WPTag), ('categories', WPCategory)):
            known = self.maps[taxonomy]
            unknown = {i for item in items for i in (item.get(taxonomy) or [])} - known.keys()
            if not unknown:
                continue
            fetched = self.client.list_terms(taxonomy, include=unknown)
            _, self.maps[taxonomy] = _save_terms(self.site, model, fetched, delete_missing=False)
            for wp_id in unknown - self.maps[taxonomy].keys():
                logger.warning('%s: a post uses %s %s, which WordPress did not return; skipped',
                               self.site.key, taxonomy, wp_id)

    def save(self, items):
        if not items:
            return
        self._resolve_unknown_terms(items)
        now = timezone.now()
        existing = {p.wp_id: p for p in WPPost.objects.filter(site=self.site, wp_id__in=[i['id'] for i in items])}
        to_create, to_update = [], []
        for item in items:
            values = post_values(item, now)
            obj = existing.get(item['id'])
            if obj is None:
                to_create.append(WPPost(site=self.site, wp_id=item['id'], **values))
                continue
            changed = obj.modified_gmt != values['modified_gmt'] or obj.content_hash != values['content_hash']
            for k, v in values.items():
                setattr(obj, k, v)
            to_update.append(obj)
            self.stats.posts_updated += changed

        with transaction.atomic(using=self.db):
            WPPost.objects.bulk_create(to_create)
            if to_update:
                WPPost.objects.bulk_update(to_update, POST_UPDATE_FIELDS)
            pk_by_wp_id = {p.wp_id: p.pk for p in [*to_create, *to_update]}
            for taxonomy, relation in (('tags', WPPost.tags), ('categories', WPPost.categories)):
                through = relation.through
                target = 'wptag_id' if taxonomy == 'tags' else 'wpcategory_id'
                term_map = self.maps[taxonomy]
                through.objects.filter(wppost_id__in=pk_by_wp_id.values()).delete()
                through.objects.bulk_create([
                    through(wppost_id=pk_by_wp_id[item['id']], **{target: term_map[term_id]})
                    for item in items
                    for term_id in sorted(set(item.get(taxonomy) or []))
                    if term_id in term_map
                ])
        self.stats.posts_fetched += len(items)
        self.stats.posts_created += len(to_create)


def sync_site(site, *, full=False, recent_days=None, client=None):
    """Bring the cache for one site up to date. Returns SyncStats.

    recent_days: only look at posts modified in that many days (see the module
    docstring). Ignored on a site's first sync, which reads everything.
    """
    if full and recent_days:
        raise ValueError('A sync is either full or recent, not both.')
    client = client or WordPressClient.for_site(site)
    started, requests_before = time.monotonic(), client.request_count
    first = not WPPost.objects.filter(site=site).exists()
    full = full or first
    recent_days = None if first else recent_days
    stats = SyncStats(full=full, recent_days=recent_days)

    if recent_days:
        tag_map = dict(WPTag.objects.filter(site=site).values_list('wp_id', 'pk'))
        category_map = dict(WPCategory.objects.filter(site=site).values_list('wp_id', 'pk'))
        stats.tags.total, stats.categories.total = len(tag_map), len(category_map)
    else:
        stats.tags, tag_map = _save_terms(site, WPTag, client.list_terms('tags'), delete_missing=True)
        stats.categories, category_map = _save_terms(
            site, WPCategory, client.list_terms('categories'), delete_missing=True)
    writer = _PostWriter(site, client, tag_map, category_map, stats)

    if full:
        seen = set()
        for page in client.iter_post_pages(POST_FIELDS):
            writer.save(page)
            seen.update(item['id'] for item in page)
    else:
        filters = {}
        if recent_days:
            # WordPress compares this with each post's modified time in the site's own
            # time zone, so the window can be a few hours off. That doesn't matter here.
            since = timezone.now() - timedelta(days=recent_days)
            filters['modified_after'] = since.strftime('%Y-%m-%dT%H:%M:%S')
        remote = {}
        for page in client.iter_post_pages(SWEEP_FIELDS, filters=filters):
            for item in page:
                remote[item['id']] = parse_gmt(item.get('modified_gmt'))
        stats.posts_checked = len(remote)
        local = dict(WPPost.objects.filter(site=site).values_list('wp_id', 'modified_gmt'))
        changed = [wp_id for wp_id, modified in remote.items() if local.get(wp_id) != modified]
        for batch in _chunks(sorted(changed)):
            for page in client.iter_post_pages(POST_FIELDS, include=batch):
                writer.save(page)
        seen = set(remote)

    # A post missing from the listing is usually deleted or trashed. Ask for it by
    # ID before removing it, because a post deleted while the listing was being
    # paged shifts the pages and can hide a different post. A recent sync lists
    # only some posts, so it can't tell.
    missing = set() if recent_days else (
        set(WPPost.objects.filter(site=site).values_list('wp_id', flat=True)) - seen)
    for batch in _chunks(sorted(missing)):
        for page in client.iter_post_pages(POST_FIELDS, include=batch):
            writer.save(page)
            missing -= {item['id'] for item in page}
    if missing:
        stats.posts_deleted = len(missing)
        WPPost.objects.filter(site=site, wp_id__in=missing).delete()

    now = timezone.now()
    site.last_synced_at = now
    update_fields = ['last_synced_at']
    if full:
        site.last_full_sync_at = now
        update_fields.append('last_full_sync_at')
    site.save(update_fields=update_fields)

    stats.posts_total = WPPost.objects.filter(site=site).count()
    stats.requests = client.request_count - requests_before
    stats.seconds = time.monotonic() - started
    logger.info('%s: %s', site.key, stats.summary())
    return stats


def verify_cache(site, client=None):
    """Compare the cache's counts with WordPress's own. Returns [(label, wordpress, cache)]."""
    client = client or WordPressClient.for_site(site)
    posts = WPPost.objects.filter(site=site)
    rows = []
    for status, label in WPPost.STATUS_CHOICES:
        rows.append((f'{label} posts', client.count('/wp/v2/posts', {'status': status, 'context': 'edit'}),
                     posts.filter(status=status).count()))
    rows.append(('Tags', client.count('/wp/v2/tags'), WPTag.objects.filter(site=site).count()))
    rows.append(('Categories', client.count('/wp/v2/categories'), WPCategory.objects.filter(site=site).count()))
    # WordPress can't filter for "no tags", but excluding every tag it has amounts to the same.
    tag_ids = sorted(WPTag.objects.filter(site=site).values_list('wp_id', flat=True))
    untagged_params = {'status': 'publish'}
    if tag_ids:
        untagged_params['tags_exclude'] = ','.join(map(str, tag_ids))
    rows.append(('Published posts with no tags', client.count('/wp/v2/posts', untagged_params),
                 posts.filter(status='publish', tags__isnull=True).count()))
    return rows


def latest_snapshot(site):
    """(path, modified datetime) of the newest snapshot of the site in SNAPSHOT_DIR, or None."""
    try:
        files = [p for p in SNAPSHOT_DIR.glob(f'{site.key}-*.json') if p.is_file()]
        if not files:
            return None
        newest = max(files, key=lambda p: p.stat().st_mtime)
        return newest, datetime.fromtimestamp(newest.stat().st_mtime, tz=dt_timezone.utc)
    except OSError:
        return None


def fetch_snapshot(site, client=None):
    """Every post's tags and categories, and every tag and category, straight from WordPress."""
    client = client or WordPressClient.for_site(site)
    tags = client.list_terms('tags')
    categories = client.list_terms('categories')
    posts = []
    for page in client.iter_post_pages(SNAPSHOT_POST_FIELDS):
        for item in page:
            posts.append({
                'id': item['id'],
                'status': item.get('status'),
                'title': html.unescape((item.get('title') or {}).get('raw') or ''),
                'modified_gmt': item.get('modified_gmt'),
                'tags': sorted(item.get('tags') or []),
                'categories': sorted(item.get('categories') or []),
            })
    return {
        'format': SNAPSHOT_FORMAT,
        'site': site.key,
        'base_url': site.base_url,
        'taken_at': timezone.now().isoformat(),
        'counts': {'posts': len(posts), 'tags': len(tags), 'categories': len(categories)},
        'tags': tags,
        'categories': categories,
        'posts': posts,
    }
