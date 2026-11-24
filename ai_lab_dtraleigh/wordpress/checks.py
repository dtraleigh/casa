"""The checks behind dtr_wp_check: sign-in, the casa Tagger plugin, and its REST allowlist.

The normal checks change nothing. Each request the plugin should refuse is built
to change nothing even if it got through: it aims at an ID that doesn't exist,
or asks for something the role can't do anyway. Requests the plugin should let
through also aim at missing IDs, so WordPress answers them with a 404.

The write test (dev only, and only with DTR_WP_WRITES_ENABLED=True) makes real
changes through the merge and undo code, and cleans up before it finishes.
"""
import logging
import re
from dataclasses import dataclass
from pathlib import Path

from django.conf import settings
from django.db import connections, router
from django.db.migrations.executor import MigrationExecutor
from django.utils import timezone

from ai_lab_dtraleigh.models import ChangeBatch, TagMerge, WPPost, WPTag
from ai_lab_dtraleigh.tagging.apply import BatchError, plan_undo, run_to_end
from ai_lab_dtraleigh.wordpress.client import PROBE_ID, WordPressError
from ai_lab_dtraleigh.wordpress.sync import _save_terms

logger = logging.getLogger(__name__)

PLUGIN_PATH = Path(__file__).resolve().parent / 'mu-plugin' / 'casa-tagger.php'
LOGIN_REFUSED_TEXT = 'This account is used by casa'
TEST_TAG_NAMES = ('casa-test-a', 'casa-test-b')


@dataclass
class Check:
    group: str
    name: str
    ok: bool | None   # None: not applicable or skipped
    detail: str = ''


def plugin_expectations(path=PLUGIN_PATH):
    """(version, sorted capabilities) from the plugin file in this repo."""
    text = Path(path).read_text(encoding='utf-8')
    version = re.search(r"define\(\s*'CASA_TAGGER_VERSION',\s*'([^']+)'\s*\)", text).group(1)
    body = re.search(r'function casa_tagger_caps\(\)\s*\{(.*?)\n\}', text, re.DOTALL).group(1)
    caps = sorted(set(re.findall(r"^\s*'([a-z_]+)'", body, re.MULTILINE)))
    return version, caps


def _describe(result):
    return f'{result.status} {result.code}: {result.message}'.strip()


def _reads(client, results, expected_caps, version):
    """Sign-in and read checks. Returns True if the account is exactly the casa_tagger role."""
    me = client.me()
    caps = sorted(k for k, v in (me.get('capabilities') or {}).items() if v and k != 'casa_tagger')
    roles = me.get('roles')
    results.append(Check('Reads', 'Signs in with the application password', True,
                         f"username={me.get('username')} roles={roles}"))
    role_ok = roles == ['casa_tagger']
    results.append(Check('Reads', 'Only role is casa_tagger', role_ok,
                         f"roles={roles} extra={me.get('extra_capabilities')}"))
    caps_ok = caps == expected_caps
    results.append(Check('Reads', "Account's capabilities match the plugin", caps_ok, f'{caps}'))

    try:
        status = client.plugin_status()
    except WordPressError as exc:
        results.append(Check('Reads', 'Plugin status', False, str(exc)))
    else:
        site_version = status.get('plugin_version')
        detail = f"site has {site_version}, synced for {status.get('role_synced_for')}; repo has {version}"
        if site_version != version:
            detail += '. Upload ai_lab_dtraleigh/wordpress/mu-plugin/casa-tagger.php to the site.'
        results.append(Check('Reads', 'Plugin version matches the repo',
                             site_version == version and status.get('role_synced_for') == version, detail))
        results.append(Check('Reads', "Role's capabilities match the plugin",
                             status.get('role_capabilities') == expected_caps,
                             f"{status.get('role_capabilities')}"))
        ips = status.get('allowed_ips') or []
        results.append(Check('Reads', 'IP lock', None, f'on for {", ".join(ips)}' if ips else 'off'))

    for status_name in ('publish', 'draft', 'private'):
        try:
            response = client.get_response('/wp/v2/posts', {
                'status': status_name, 'context': 'edit', 'per_page': 1, '_fields': 'id,status,content.raw'})
        except WordPressError as exc:
            results.append(Check('Reads', f'Read {status_name} posts with context=edit', False, str(exc)))
            continue
        body = response.json()
        detail = f"total={response.headers.get('X-WP-Total')}"
        ok = True
        if body:
            ok = 'raw' in (body[0].get('content') or {})
            detail += f", post {body[0]['id']} has raw content: {ok}"
        results.append(Check('Reads', f'Read {status_name} posts with context=edit', ok, detail))

    for taxonomy in ('tags', 'categories'):
        try:
            total = client.count(f'/wp/v2/{taxonomy}')
        except WordPressError as exc:
            results.append(Check('Reads', f'Read {taxonomy}', False, str(exc)))
        else:
            results.append(Check('Reads', f'Read {taxonomy}', True, f'total={total}'))
    return role_ok and caps_ok


REFUSED = (
    ('Read outside /wp/v2 (oEmbed)', 'GET', '/oembed/1.0', None, None),
    ('Post update with content', 'POST', f'/wp/v2/posts/{PROBE_ID}', None, {'content': 'x'}),
    ('Post update with tags and status', 'POST', f'/wp/v2/posts/{PROBE_ID}', None,
     {'tags': [], 'status': 'publish'}),
    ('Create a post', 'POST', '/wp/v2/posts', None, {'title': 'casa plugin probe', 'status': 'publish'}),
    ('Delete a post', 'DELETE', f'/wp/v2/posts/{PROBE_ID}', None, None),
    ('Edit a page', 'POST', f'/wp/v2/pages/{PROBE_ID}', None, {'title': 'x'}),
    ('Edit own profile', 'POST', '/wp/v2/users/me', None, {}),
    ('Edit a user', 'POST', f'/wp/v2/users/{PROBE_ID}', None, {'first_name': 'x'}),
    ('Create an application password', 'POST', f'/wp/v2/users/{PROBE_ID}/application-passwords', None,
     {'name': 'probe'}),
    ('Edit a comment', 'POST', f'/wp/v2/comments/{PROBE_ID}', None, {'content': 'x'}),
    ('Tag update with meta', 'POST', f'/wp/v2/tags/{PROBE_ID}', None, {'name': 'x', 'meta': {}}),
    ('Tag delete with an unknown field', 'DELETE', f'/wp/v2/tags/{PROBE_ID}',
     {'force': 'true', 'casa_probe': '1'}, None),
    ('Batch request', 'POST', '/batch/v1', None, {'requests': [
        {'method': 'POST', 'path': f'/wp/v2/posts/{PROBE_ID}', 'body': {'content': 'x'}}]}),
)

# Let through by the plugin, so WordPress answers, with the error code given.
ALLOWED = (
    ('Set post tags', 'POST', f'/wp/v2/posts/{PROBE_ID}', None, {'tags': []}, 'rest_post_invalid_id'),
    ('Set post categories (PATCH, context=edit)', 'PATCH', f'/wp/v2/posts/{PROBE_ID}',
     {'context': 'edit'}, {'categories': []}, 'rest_post_invalid_id'),
    ('Rename a tag', 'POST', f'/wp/v2/tags/{PROBE_ID}', None, {'name': 'x', 'slug': 'x'}, 'rest_term_invalid'),
    ('Delete a tag', 'DELETE', f'/wp/v2/tags/{PROBE_ID}', {'force': 'true'}, None, 'rest_term_invalid'),
    ('Delete a category', 'DELETE', f'/wp/v2/categories/{PROBE_ID}', {'force': 'true'}, None,
     'rest_term_invalid'),
    ('Create a tag (empty name, so nothing is created)', 'POST', '/wp/v2/tags', None, {'name': ''},
     'empty_term_name'),
)


def run_checks(client, *, sign_in_probes=False, plugin_path=PLUGIN_PATH):
    """Every read-only check. Returns a list of Check."""
    version, expected_caps = plugin_expectations(plugin_path)
    results = []

    try:
        index = client.get('/', {'_fields': 'authentication'}, anonymous=True)
    except WordPressError as exc:
        results.append(Check('Site', 'Reachable over HTTPS with a valid certificate', False, str(exc)))
        return results
    results.append(Check('Site', 'Reachable over HTTPS with a valid certificate', True, client.base_url))
    methods = sorted((index.get('authentication') or {}) if isinstance(index, dict) else [])
    results.append(Check('Site', 'Application passwords offered', 'application-passwords' in methods,
                         f'authentication: {methods}'))
    status = client.probe('GET', '/casa-tagger/v1/status', anonymous=True)
    results.append(Check('Site', 'Status endpoint exists and needs sign-in', status.status == 401,
                         _describe(status)))

    try:
        account_ok = _reads(client, results, expected_caps, version)
    except WordPressError as exc:
        hint = ''
        if exc.code == 'rest_not_logged_in':
            hint = (' WordPress saw no valid credentials: check the username and application '
                    'password in .env (see 0.8 Troubleshooting in the plan).')
        results.append(Check('Reads', 'Signs in with the application password', False, f'{exc}.{hint}'))
        return results

    if not account_ok:
        results.append(Check('Refused', 'Refused and allowed requests', None,
                             'Skipped: the account is not exactly the casa_tagger role, so a probe '
                             'could do more than intended.'))
        return results

    for name, method, path, params, body in REFUSED:
        result = client.probe(method, path, params=params, json=body)
        results.append(Check('Refused', name, result.status == 403 and result.code == 'casa_tagger_forbidden',
                             _describe(result)))
    for name, method, path, params, body, want in ALLOWED:
        result = client.probe(method, path, params=params, json=body)
        results.append(Check('Allowed', name, result.code == want, _describe(result)))

    if sign_in_probes:
        status_code, text = client.probe_password_login()
        shown = LOGIN_REFUSED_TEXT in text
        results.append(Check('Sign-in', 'wp-login.php refuses the account', shown,
                             f'{status_code}, plugin message shown: {shown}'))
        fault_code, fault = client.probe_xmlrpc()
        results.append(Check('Sign-in', 'XML-RPC refuses the application password',
                             fault_code == 403 if fault_code is not None else None,
                             f'fault {fault_code}: {fault}' if fault_code is not None else fault))
    else:
        results.append(Check('Sign-in', 'wp-login.php and XML-RPC', None,
                             'Skipped. Add --sign-in-probes to test them; Wordfence may count each '
                             'as a failed sign-in.'))
    return results


def _pick_test_post(client):
    """A published post with an iframe if there is one, since kses would strip it."""
    candidates = client.get('/wp/v2/posts', {
        'search': 'iframe', 'status': 'publish', 'context': 'edit', 'per_page': 20,
        '_fields': 'id,title.raw,tags,content.raw'})
    for post in candidates:
        if '<iframe' in (post.get('content') or {}).get('raw', ''):
            return post
    return client.get('/wp/v2/posts', {
        'status': 'publish', 'context': 'edit', 'per_page': 1, '_fields': 'id,title.raw,tags,content.raw'})[0]


def pending_migrations():
    """Names of this app's migrations not yet applied to its database (ai_lab on the server)."""
    app_label = TagMerge._meta.app_label
    executor = MigrationExecutor(connections[router.db_for_write(TagMerge)])
    targets = [node for node in executor.loader.graph.leaf_nodes() if node[0] == app_label]
    return [migration.name for migration, _ in executor.migration_plan(targets) if migration.app_label == app_label]


def _cache_post_tags(site, post_id, tag_ids):
    post = WPPost.objects.filter(site=site, wp_id=post_id).first()
    if post:
        post.tags.set(WPTag.objects.filter(site=site, wp_id__in=tag_ids))


def run_write_test(client, site, *, user=None):
    """The tag-update round trip on dev, through the same merge and undo code as real cleanup.

    1. Create two temporary tags, casa-test-a and casa-test-b, and add casa-test-a
       to a post, preferably one with an iframe.
    2. Merge casa-test-a into casa-test-b: the post moves to casa-test-b and
       casa-test-a is deleted.
    3. Undo the merge: casa-test-a is recreated (with a new ID) and the post
       moves back to it.
    4. After every step, check the post's raw content is unchanged, byte for byte.
    5. Restore the post's original tags and delete the test tags, even if a step failed.
    Both batches stay in the change log.
    """
    group = 'Write test'
    if site.is_live:
        return [Check(group, 'Runs on dev only', False, f'{site.name} is the live site.')]
    if not settings.DTR_WP_WRITES_ENABLED:
        return [Check(group, 'Writes enabled', False,
                      'Set DTR_WP_WRITES_ENABLED=True in .env to run the write test, and back to False after.')]
    pending = pending_migrations()
    if pending:
        # Checked before anything is written: the merge and undo need the change-log tables.
        return [Check(group, 'casa database up to date', False,
                      f"Not applied yet: {', '.join(pending)}. "
                      f'Run python manage.py migrate ai_lab_dtraleigh --database=ai_lab first.')]

    results = []
    post = _pick_test_post(client)
    post_id = post['id']
    original_tags = sorted(post.get('tags') or [])
    original_raw = post['content']['raw']
    results.append(Check(group, 'Test post', None,
                         f"{post_id} \"{post['title']['raw'][:60]}\": {original_raw.count('<iframe')} "
                         f"iframes, tags {original_tags}"))
    created = set()

    def content_unchanged(step):
        now = client.get_post(post_id, fields='id,tags,content.raw')
        same = now['content']['raw'] == original_raw
        results.append(Check(group, f'Raw content unchanged after {step}', same,
                             f'{len(original_raw)} characters' if same else 'raw content differs'))
        return sorted(now.get('tags') or [])

    def batch_ok(name, batch):
        ok = batch.status == ChangeBatch.DONE
        results.append(Check(group, name, ok, f'batch #{batch.pk}: {batch.get_status_display()}'
                             + (f': {batch.error}' if batch.error else '')))
        return ok

    try:
        made = []
        for name in TEST_TAG_NAMES:
            result = client.create_tag(name, dry_run=False)
            made.append(result.data)
            created.add(result.data['id'])
            results.append(Check(group, f'Create tag {name}', True,
                                 f"id {result.data['id']}" + (' (already existed)' if result.existed else '')))
        tag_a, tag_b = made[0]['id'], made[1]['id']
        _save_terms(site, WPTag, made, delete_missing=False)   # so the merge can be planned from the cache

        client.set_post_tags(post_id, [*original_tags, tag_a], dry_run=False)
        _cache_post_tags(site, post_id, [*original_tags, tag_a])
        results.append(Check(group, 'Add casa-test-a to the post', True, ''))
        content_unchanged('adding a tag')

        merge = TagMerge.objects.create(
            site=site, found_by=TagMerge.MANUAL, status=TagMerge.APPROVED, tag_wp_ids=sorted([tag_a, tag_b]),
            signature=f'write-test:{timezone.now().isoformat()}', keeper_wp_id=tag_b,
            final_name=TEST_TAG_NAMES[1], reason='dtr_wp_check --write-test')
        batch = ChangeBatch.objects.create(
            site=site, kind=ChangeBatch.WRITE_TEST, label='Write test: merge casa-test-a into casa-test-b',
            dry_run=False, merge=merge, user_id=getattr(user, 'pk', None), username=getattr(user, 'username', ''))
        if batch_ok('Merge casa-test-a into casa-test-b', run_to_end(batch, client)):
            tags = content_unchanged('the merge')
            results.append(Check(group, 'Post moved to casa-test-b', tags == sorted([*original_tags, tag_b]),
                                 f'tags {tags}'))

            undo = run_to_end(plan_undo(batch, user=user, dry_run=False), client)
            if batch_ok('Undo the merge', undo):
                recreated = undo.remap.get(f'tags:{tag_a}')
                if recreated:
                    created.add(recreated)
                tags = content_unchanged('the undo')
                results.append(Check(group, 'Post back on casa-test-a (recreated)',
                                     bool(recreated) and tags == sorted([*original_tags, recreated]),
                                     f'casa-test-a is now id {recreated}; tags {tags}'))
    except (WordPressError, BatchError) as exc:
        results.append(Check(group, 'Round trip', False, str(exc)))
    except Exception as exc:
        # Anything else (a database error, a bug) is reported too, so the clean-up results still print.
        logger.exception('Write test on %s stopped', site.name)
        results.append(Check(group, 'Round trip', False,
                             f'{type(exc).__name__}: {exc}. The traceback is in dtraleigh.log.'))
    finally:
        try:
            if sorted(client.post_terms([post_id]).get(post_id, {}).get('tags', [])) != original_tags:
                client.set_post_tags(post_id, original_tags, dry_run=False)
            _cache_post_tags(site, post_id, original_tags)
            results.append(Check(group, 'Clean-up: original tags restored', True, ''))
        except WordPressError as exc:
            results.append(Check(group, 'Clean-up: original tags restored', False,
                                 f'{exc}. Restore tags {original_tags} on post {post_id} by hand.'))
        for tag_id in sorted(created):
            try:
                client.delete_tag(tag_id, dry_run=False)
                results.append(Check(group, f'Clean-up: delete test tag {tag_id}', True, ''))
            except WordPressError as exc:
                if exc.status == 404:
                    continue   # the merge already deleted it
                results.append(Check(group, f'Clean-up: delete test tag {tag_id}', False,
                                     f'{exc}. Delete it by hand.'))
        WPTag.objects.filter(site=site, wp_id__in=created).delete()
    return results
