"""Runs change batches, and undoes them. Every write goes through the WordPress client's guard.

For each change, the engine reads the current state from WordPress just
before writing, works out the final state from the change's intent, and
records before and after. That is what undo works from, and why a tag someone
added in WordPress meanwhile survives: a post update is (current - remove) + add,
never a replacement worked out in advance.

A batch runs in steps, so the web page can drive it in short requests (nginx
cuts a request off at 60 seconds) and a stopped batch can be resumed. A dry run
reads WordPress as usual but sends no writes and changes nothing in casa.
"""
import logging
import time
from datetime import timedelta

from django.conf import settings
from django.db.models import Max, Q
from django.utils import timezone

from ai_lab_dtraleigh.models import (
    CategoryConversion, Change, ChangeBatch, GoldenPost, NewTag, Review, TagGroupMember, TagMerge, TagRule,
    WPCategory, WPPost,
    WPTag,
)
from ai_lab_dtraleigh.tagging.merge import PlanError, plan_batch
from ai_lab_dtraleigh.wordpress.client import WordPressError

logger = logging.getLogger(__name__)

POST_CHUNK = 15          # posts read from WordPress in one request, then written one by one
LOCK_SECONDS = 120
WEB_TIME_BUDGET = 20     # seconds of work per web request
TAXONOMY = {
    Change.TAG_CREATE: 'tags', Change.TAG_RENAME: 'tags', Change.TAG_DELETE: 'tags',
    Change.CATEGORY_CREATE: 'categories', Change.CATEGORY_DELETE: 'categories',
}
MODELS = {'tags': WPTag, 'categories': WPCategory}


class BatchError(Exception):
    pass


def _save(obj, *fields):
    obj.save(update_fields=list(fields))


def _claim(batch):
    now = timezone.now()
    return ChangeBatch.objects.filter(pk=batch.pk).filter(
        Q(locked_until__isnull=True) | Q(locked_until__lt=now)
    ).update(locked_until=now + timedelta(seconds=LOCK_SECONDS)) == 1


def _release(batch):
    ChangeBatch.objects.filter(pk=batch.pk).update(locked_until=None)


def check_can_run(batch):
    """Raise BatchError if the batch can't run now."""
    if batch.status == ChangeBatch.DONE:
        raise BatchError('This batch has already finished.')
    if batch.undone_at:
        raise BatchError("This batch has been undone, so it can't run again.")
    if not batch.dry_run and not settings.DTR_WP_WRITES_ENABLED:
        raise BatchError('Writes are off (DTR_WP_WRITES_ENABLED=False), so this batch can only run as a dry run.')


def run_batch(batch, client, *, time_budget=None, clock=time.monotonic):
    """Run pending changes until the batch is done or `time_budget` seconds have passed.

    Returns the batch. A WordPress error stops it with status "Stopped" and the
    error recorded; running it again resumes from the change that failed.
    """
    check_can_run(batch)
    if not _claim(batch):
        raise BatchError('This batch is already running, perhaps in another window.')
    start = clock()
    deadline = start + time_budget if time_budget is not None else None
    try:
        if batch.prepared_at is None:
            plan_batch(batch)
        if batch.status != ChangeBatch.RUNNING:
            batch.status, batch.error = ChangeBatch.RUNNING, ''
            batch.started_at = batch.started_at or timezone.now()
            _save(batch, 'status', 'error', 'started_at')
        runner = _Runner(batch, client)
        while deadline is None or clock() < deadline:
            pending = list(batch.changes.filter(status=Change.PENDING).order_by('seq', 'id')[:POST_CHUNK])
            if not pending:
                _finish(batch)
                break
            runner.run(pending, deadline, clock)
    except (WordPressError, BatchError, PlanError) as exc:
        batch.status, batch.error, batch.finished_at = ChangeBatch.FAILED, str(exc), timezone.now()
        _save(batch, 'status', 'error', 'finished_at')
        logger.warning('%s batch %s stopped: %s', batch.site.key, batch.pk, exc)
    finally:
        _release(batch)
    return batch


def run_to_end(batch, client):
    return run_batch(batch, client, time_budget=None)


class _Runner:
    def __init__(self, batch, client):
        self.batch = batch
        self.client = client
        self.site = batch.site
        self.dry_run = batch.dry_run
        self.order = batch.changes.aggregate(n=Max('applied_order'))['n'] or 0

    # -- bookkeeping ------------------------------------------------------

    def resolve(self, taxonomy, ref):
        return self.batch.remap.get(f'{taxonomy}:{ref}', ref)

    def check_sent(self, result):
        if not self.dry_run and not result.sent:
            raise BatchError('Writes were turned off while the batch ran, so the rest was not sent.')

    def done(self, change, before, after, note=''):
        self.order += 1
        change.status, change.before, change.after, change.note = Change.DONE, before, after, note
        change.applied_order, change.applied_at = self.order, timezone.now()
        _save(change, 'status', 'before', 'after', 'note', 'applied_order', 'applied_at', 'wp_id')

    def skip(self, change, note, before=None):
        change.status, change.note, change.before, change.applied_at = Change.SKIPPED, note, before, timezone.now()
        _save(change, 'status', 'note', 'before', 'applied_at')

    # -- running ----------------------------------------------------------

    def run(self, pending, deadline, clock):
        first = pending[0]
        if first.change_type != Change.POST_TERMS:
            getattr(self, f'_{first.change_type}')(first)
            return
        group = []
        for change in pending:
            if change.change_type != Change.POST_TERMS:
                break
            group.append(change)
        current = self.client.post_terms([c.wp_id for c in group])
        for change in group:
            if deadline is not None and clock() >= deadline:
                return
            self.post_change(change, current.get(change.wp_id))

    def post_change(self, change, current):
        if current is None:
            self.skip(change, 'The post is no longer in WordPress (deleted or in the trash).')
            return
        before = {'tags': sorted(current['tags']), 'categories': sorted(current['categories'])}
        final = {}
        for taxonomy in ('tags', 'categories'):
            spec = change.intent.get(taxonomy)
            if not spec:
                continue
            have = set(before[taxonomy])
            add = {self.resolve(taxonomy, r) for r in spec.get('add', [])}
            remove = {self.resolve(taxonomy, r) for r in spec.get('remove', [])}
            new = (have - remove) | add
            if not new and spec.get('fallback'):
                new = {self.resolve(taxonomy, spec['fallback'])}
            if taxonomy == 'categories' and not new:
                raise BatchError(f'Post {change.wp_id} would be left with no category.')
            if new != have:
                final[taxonomy] = sorted(new)
        if not final:
            self.skip(change, 'Already as planned; nothing sent.', before)
            return
        result = self.client.set_post_terms(change.wp_id, dry_run=self.dry_run, **final)
        self.check_sent(result)
        after = {**before, **final}
        self.done(change, before, after)
        if not self.dry_run:
            post = WPPost.objects.filter(site=self.site, wp_id=change.wp_id).first()
            if post:
                post.tags.set(WPTag.objects.filter(site=self.site, wp_id__in=after['tags']))
                post.categories.set(WPCategory.objects.filter(site=self.site, wp_id__in=after['categories']))

    def _create(self, change):
        taxonomy = TAXONOMY[change.change_type]
        intent = change.intent
        kwargs = {'slug': intent.get('slug') or None, 'description': intent.get('description') or None,
                  'dry_run': self.dry_run}
        if taxonomy == 'tags':
            result = self.client.create_tag(intent['name'], **kwargs)
        else:
            parent = intent.get('parent')
            result = self.client.create_category(intent['name'], parent=self.resolve('categories', parent)
                                                 if parent else None, **kwargs)
        self.check_sent(result)
        data = result.data or {}
        new_id = data.get('id') if result.sent else intent['placeholder']
        self.batch.remap[f'{taxonomy}:{intent["placeholder"]}'] = new_id
        _save(self.batch, 'remap')
        change.wp_id = new_id
        after = {'id': new_id, 'name': data.get('name') or intent['name'], 'slug': data.get('slug') or '',
                 'description': data.get('description') or '', 'existed': result.existed}
        if taxonomy == 'categories':
            after['parent'] = data.get('parent') or 0
        self.done(change, None, after, 'WordPress already had it, so it was used.' if result.existed else '')
        if result.sent:
            extra = {'parent_wp_id': after['parent']} if taxonomy == 'categories' else {}
            MODELS[taxonomy].objects.update_or_create(
                site=self.site, wp_id=new_id,
                defaults={'name': after['name'], 'slug': after['slug'], 'description': after['description'], **extra})

    _tag_create = _create
    _category_create = _create

    def _tag_rename(self, change):
        try:
            current = self.client.get_term('tags', change.wp_id)
        except WordPressError as exc:
            if exc.status == 404:
                self.skip(change, 'The tag is no longer in WordPress.')
                return
            raise
        before = {'name': current['name'], 'slug': current['slug']}
        name, slug = change.intent['name'], change.intent.get('slug')
        if current['name'] == name and (not slug or current['slug'] == slug):
            self.skip(change, 'It already has this name.', before)
            return
        result = self.client.rename_tag(change.wp_id, name, slug=slug, dry_run=self.dry_run)
        self.check_sent(result)
        data = result.data or {}
        after = {'name': data.get('name') or name, 'slug': data.get('slug') or slug or current['slug']}
        self.done(change, before, after)
        if not self.dry_run:
            WPTag.objects.filter(site=self.site, wp_id=change.wp_id).update(name=after['name'], slug=after['slug'])

    def _delete(self, change):
        taxonomy = TAXONOMY[change.change_type]
        try:
            term = self.client.get_term(taxonomy, change.wp_id)
        except WordPressError as exc:
            if exc.status == 404:
                self.skip(change, 'Already gone from WordPress.')
                return
            raise
        users = self.client.posts_with_term(taxonomy, change.wp_id)
        if self.dry_run:
            # Nothing was really sent, so posts this batch already "moved" still show the term.
            handled = set(self.batch.changes.filter(change_type=Change.POST_TERMS, status=Change.DONE)
                          .values_list('wp_id', flat=True))
            users = [u for u in users if u['id'] not in handled]
        if users and change.intent.get('only_if_unused'):
            self.skip(change, f'Kept, because {len(users)} post(s) use it.', term)
            return
        straggler = change.intent.get('straggler') or {taxonomy: {'remove': [change.wp_id]}}
        titles = dict(WPPost.objects.filter(site=self.site, wp_id__in=[u['id'] for u in users])
                      .values_list('wp_id', 'title'))
        for user in users:
            extra = Change.objects.create(
                batch=self.batch, seq=change.seq, change_type=Change.POST_TERMS, wp_id=user['id'],
                label=f'{titles.get(user["id"]) or "Post " + str(user["id"])} (still had {term["name"]})'[:300],
                intent=straggler)
            self.post_change(extra, user)
        before = {**term, 'posts': [u['id'] for u in users]}
        if taxonomy == 'tags':
            result = self.client.delete_tag(change.wp_id, dry_run=self.dry_run)
        else:
            result = self.client.delete_category(change.wp_id, dry_run=self.dry_run)
        self.check_sent(result)
        self.done(change, before, None)
        if not self.dry_run:
            MODELS[taxonomy].objects.filter(site=self.site, wp_id=change.wp_id).delete()

    _tag_delete = _delete
    _category_delete = _delete


# -- finishing -------------------------------------------------------------------

def _finish(batch):
    batch.status, batch.finished_at = ChangeBatch.DONE, timezone.now()
    _save(batch, 'status', 'finished_at')
    logger.info('%s batch %s finished%s: %s', batch.site.key, batch.pk, ' (dry run)' if batch.dry_run else '',
                batch.label)
    if batch.dry_run:
        return
    if batch.undo_of_id:
        _after_undo(batch)
    elif batch.merge_id:
        _after_merge(batch)
    elif batch.conversion_id:
        batch.conversion.status = CategoryConversion.APPLIED
        _save(batch.conversion, 'status')


def _after_merge(batch):
    """Mark the merge applied, and add an alias from each old name to the tag that was kept."""
    merge = batch.merge
    merge.status = TagMerge.APPLIED
    _save(merge, 'status')
    keeper = merge.keeper_wp_id
    changes = batch.changes.filter(status=Change.DONE)
    rename = changes.filter(change_type=Change.TAG_RENAME).first()
    final = (rename.after['name'] if rename else
             WPTag.objects.filter(site=batch.site, wp_id=keeper).values_list('name', flat=True).first()
             or merge.final_name)
    deleted = list(changes.filter(change_type=Change.TAG_DELETE))
    old_names = [c.before['name'] for c in deleted] + ([rename.before['name']] if rename else [])
    for name in dict.fromkeys(old_names):
        exists = TagRule.objects.filter(site=batch.site, rule_type=TagRule.ALIAS, is_active=True,
                                        phrase__iexact=name, target_wp_id=keeper).exists()
        if name.lower() != final.lower() and not exists:
            TagRule.objects.create(site=batch.site, rule_type=TagRule.ALIAS, phrase=name, target_wp_id=keeper,
                                   target_name=final, batch=batch, notes=f'Added by merge batch #{batch.pk}.')
    # Rules and tag-group members that pointed at a deleted tag now point at the one that was kept.
    deleted_ids = [c.wp_id for c in deleted]
    local = []
    for rule in TagRule.objects.filter(site=batch.site, target_wp_id__in=deleted_ids):
        local.append({'retarget': rule.pk, 'target_wp_id': rule.target_wp_id, 'target_name': rule.target_name})
        rule.target_wp_id, rule.target_name = keeper, final
        _save(rule, 'target_wp_id', 'target_name')
    for rule in TagRule.objects.filter(site=batch.site, source_wp_id__in=deleted_ids):
        local.append({'resource': rule.pk, 'source_wp_id': rule.source_wp_id})
        rule.source_wp_id = keeper
        _save(rule, 'source_wp_id')
    for member in TagGroupMember.objects.filter(group__site=batch.site, tag_wp_id__in=deleted_ids):
        local.append({'remember': member.pk, 'tag_wp_id': member.tag_wp_id})
        member.tag_wp_id = keeper
        _save(member, 'tag_wp_id')
    # Hand-tagged answers too, so an answer-key post marked before the merge still scores correctly.
    gone = set(deleted_ids)
    for golden in GoldenPost.objects.filter(post__site=batch.site):
        if gone & (set(golden.tag_wp_ids) | set(golden.base_tag_ids)):
            local.append({'regold': golden.pk, 'tag_wp_ids': golden.tag_wp_ids, 'base_tag_ids': golden.base_tag_ids})
            golden.tag_wp_ids = sorted({keeper if i in gone else i for i in golden.tag_wp_ids})
            golden.base_tag_ids = sorted({keeper if i in gone else i for i in golden.base_tag_ids})
            _save(golden, 'tag_wp_ids', 'base_tag_ids')
    # Review decisions and the New tags inbox's merges, so what you decided follows the tag that was kept.
    for review in Review.objects.filter(post__site=batch.site):
        lists = {name: getattr(review, name) for name in REVIEW_LISTS}
        if gone & ({e.get('id') for entries in lists.values() for e in entries} | set(review.base_tag_ids)):
            local.append({'rereview': review.pk, **lists, 'base_tag_ids': review.base_tag_ids})
            for name, entries in lists.items():
                setattr(review, name, _retag(entries, gone, keeper, final, dedupe=name != 'offered'))
            review.base_tag_ids = sorted({keeper if i in gone else i for i in review.base_tag_ids})
            _save(review, *REVIEW_LISTS, 'base_tag_ids')
    for decision in NewTag.objects.filter(site=batch.site, merge_wp_id__in=deleted_ids):
        local.append({'renewtag': decision.pk, 'merge_wp_id': decision.merge_wp_id, 'merge_name': decision.merge_name})
        decision.merge_wp_id, decision.merge_name = keeper, final
        _save(decision, 'merge_wp_id', 'merge_name')
    if local:
        batch.local_changes = [*batch.local_changes, *local]
        _save(batch, 'local_changes')


REVIEW_LISTS = ('add', 'reject', 'remove', 'offered')


def _retag(entries, gone, keeper, final, *, dedupe=True):
    """Review entries ({"id", "name", ...}) with deleted tags replaced by the one kept."""
    out, seen = [], set()
    for e in entries:
        if e.get('id') in gone:
            e = {**e, 'id': keeper, 'name': final}
        if dedupe and e.get('id') is not None:
            if e['id'] in seen:
                continue
            seen.add(e['id'])
        out.append(e)
    return out


def _after_undo(undo):
    original = undo.undo_of
    now = timezone.now()
    original.undone_at = now
    _save(original, 'undone_at')
    original.changes.filter(status=Change.DONE).update(undone_at=now)
    TagRule.objects.filter(batch=original).delete()
    # The recreated tags have new IDs, so what pointed at an old tag now points at its replacement.
    new_ids = {int(k.split(':', 1)[1]): v for k, v in undo.remap.items() if k.startswith('tags:')}
    for item in original.local_changes:
        if 'retarget' in item:
            TagRule.objects.filter(pk=item['retarget']).update(
                target_wp_id=new_ids.get(item['target_wp_id'], item['target_wp_id']), target_name=item['target_name'])
        elif 'resource' in item:
            TagRule.objects.filter(pk=item['resource']).update(
                source_wp_id=new_ids.get(item['source_wp_id'], item['source_wp_id']))
        elif 'remember' in item:
            TagGroupMember.objects.filter(pk=item['remember']).update(
                tag_wp_id=new_ids.get(item['tag_wp_id'], item['tag_wp_id']))
        elif 'regold' in item:
            GoldenPost.objects.filter(pk=item['regold']).update(
                tag_wp_ids=sorted(new_ids.get(i, i) for i in item['tag_wp_ids']),
                base_tag_ids=sorted(new_ids.get(i, i) for i in item['base_tag_ids']))
        elif 'rereview' in item:
            Review.objects.filter(pk=item['rereview']).update(
                base_tag_ids=sorted(new_ids.get(i, i) for i in item['base_tag_ids']),
                **{name: [{**e, 'id': new_ids.get(e.get('id'), e.get('id'))} for e in item[name]]
                   for name in REVIEW_LISTS})
        elif 'renewtag' in item:
            NewTag.objects.filter(pk=item['renewtag']).update(
                merge_wp_id=new_ids.get(item['merge_wp_id'], item['merge_wp_id']), merge_name=item['merge_name'])
    if original.merge_id:
        original.merge.status = TagMerge.UNDONE
        _save(original.merge, 'status')
    if original.conversion_id:
        original.conversion.status = CategoryConversion.UNDONE
        _save(original.conversion, 'status')


# -- undo --------------------------------------------------------------------------

def _inverse(change):
    """The change that reverses a done change, or None."""
    kind, before, after = change.change_type, change.before or {}, change.after or {}
    if kind == Change.POST_TERMS:
        intent = {}
        for taxonomy in ('tags', 'categories'):
            had, has = set(before.get(taxonomy, [])), set(after.get(taxonomy, []))
            if had != has:
                intent[taxonomy] = {'add': sorted(had - has), 'remove': sorted(has - had)}
        return {'change_type': Change.POST_TERMS, 'wp_id': change.wp_id, 'label': change.label,
                'intent': intent} if intent else None
    if kind in (Change.TAG_CREATE, Change.CATEGORY_CREATE):
        if after.get('existed'):
            return None   # it was there before the batch, so undo leaves it
        delete = Change.TAG_DELETE if kind == Change.TAG_CREATE else Change.CATEGORY_DELETE
        return {'change_type': delete, 'wp_id': after['id'], 'label': change.label,
                'intent': {'only_if_unused': True}}
    if kind == Change.TAG_RENAME:
        return {'change_type': Change.TAG_RENAME, 'wp_id': change.wp_id,
                'label': f'{after["name"]} -> {before["name"]}',
                'intent': {'name': before['name'], 'slug': before['slug']}}
    if kind in (Change.TAG_DELETE, Change.CATEGORY_DELETE):
        create = Change.TAG_CREATE if kind == Change.TAG_DELETE else Change.CATEGORY_CREATE
        intent = {'name': before['name'], 'slug': before.get('slug') or '',
                  'description': before.get('description') or '', 'placeholder': change.wp_id}
        if kind == Change.CATEGORY_DELETE:
            intent['parent'] = before.get('parent') or 0
        return {'change_type': create, 'wp_id': None, 'label': before['name'], 'intent': intent}
    return None


def plan_undo(original, *, user=None, dry_run=True):
    """A new batch that reverses every change `original` made, newest first. It runs like any batch."""
    if original.dry_run:
        raise BatchError("A dry run changed nothing, so there's nothing to undo.")
    if original.kind == ChangeBatch.UNDO:
        raise BatchError("An undo can't itself be undone. Apply the original item again instead.")
    if original.undone_at:
        raise BatchError('This batch has already been undone.')
    if original.locked_until and original.locked_until > timezone.now():
        raise BatchError('This batch is running. Wait for it to stop first.')
    if not original.changes.filter(status=Change.DONE).exists():
        raise BatchError('This batch changed nothing yet, so there is nothing to undo.')
    if original.undos.filter(dry_run=False).exclude(status=ChangeBatch.DONE).exists():
        raise BatchError('An undo of this batch is already queued or stopped part-way. Run that one instead.')

    undo = ChangeBatch.objects.create(
        site=original.site, kind=ChangeBatch.UNDO, label=f'Undo #{original.pk}: {original.label}'[:300],
        dry_run=dry_run, undo_of=original, user_id=getattr(user, 'pk', None),
        username=getattr(user, 'username', ''), prepared_at=timezone.now())
    seq = 0
    for change in original.changes.filter(status=Change.DONE).order_by('-applied_order'):
        inverse = _inverse(change)
        if inverse:
            seq += 1
            Change.objects.create(batch=undo, seq=seq, **inverse)
    return undo
