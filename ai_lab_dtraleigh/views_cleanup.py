"""Phase 2 pages: tag cleanup, the apply step (dry run, then confirm) and the change log with undo."""
import logging
from collections import defaultdict

from django.conf import settings
from django.contrib import messages
from django.core.paginator import Paginator
from django.db.models import Count, Q
from django.http import Http404, JsonResponse
from django.shortcuts import get_object_or_404, redirect
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_POST

from ai_lab_dtraleigh.models import (
    CategoryConversion, Change, ChangeBatch, MissingCredentials, TagMerge, TagRule, WPCategory, WPPost, WPTag,
)
from ai_lab_dtraleigh.tagging import districts as district_tools
from ai_lab_dtraleigh.tagging import duplicates
from ai_lab_dtraleigh.tagging.apply import WEB_TIME_BUDGET, BatchError, cancel_rest, plan_undo, run_batch, undoable
from ai_lab_dtraleigh.tagging.merge import (
    KEEP_CATEGORIES, find_candidates, merge_signature, preview_conversion, preview_merge, queue_batches,
)
from ai_lab_dtraleigh.views import _render, current_site, staff_required
from ai_lab_dtraleigh.wordpress.client import WordPressClient, WordPressError

logger = logging.getLogger(__name__)

GROUP_TABS = [
    ('review', 'To review', [TagMerge.PROPOSED]),
    ('later', 'Later', [TagMerge.LATER]),
    ('approved', 'Approved', [TagMerge.APPROVED]),
    ('dismissed', 'Not duplicates', [TagMerge.DISMISSED]),
    ('done', 'Applied or undone', [TagMerge.APPLIED, TagMerge.UNDONE]),
]
SAMPLE_TITLES = 3


def _decided(obj, user, status):
    obj.status = status
    obj.decided_by_user_id, obj.decided_by_username, obj.decided_at = user.pk, user.username, timezone.now()


def _active_real_batch(**item):
    """A real batch for this item that hasn't finished: it must be resumed or undone, not started again."""
    return (ChangeBatch.objects.filter(dry_run=False, undone_at__isnull=True, **item)
            .exclude(status=ChangeBatch.DONE).first())


def _conflicts(merge):
    """Other approved groups that share a tag with this one."""
    return [m for m in TagMerge.objects.filter(site=merge.site, status=TagMerge.APPROVED).exclude(pk=merge.pk)
            if set(m.tag_wp_ids) & set(merge.tag_wp_ids)]


def _tags_by_name(site, names):
    found = []
    for name in names:
        matches = list(WPTag.objects.filter(site=site, name__iexact=name.strip()))
        if not matches:
            raise ValueError(f'{site.name} has no tag named "{name.strip()}".')
        found.extend(matches)
    return list({t.wp_id: t for t in found}.values())


# -- cleanup ----------------------------------------------------------------------

def _cleanup_post(request, site):
    action = request.POST.get('action', '')
    user = request.user
    if action in ('find', 'find_model'):
        try:
            found = find_candidates(site, model_hints=action == 'find_model')
        except Exception as exc:   # Ollama down or a bad reply: say so, keep what was found before
            logger.warning('%s: finding candidates failed: %s', site.key, exc)
            messages.error(request, f'Finding candidates failed: {exc}')
            return '#groups'
        total = sum(found.values())
        detail = ', '.join(f'{n} {k}' for k, n in found.items() if n)
        messages.success(request, f'Found {total} new candidate(s){": " + detail if detail else ""}.'
                         if total else 'Nothing new found.')
        return '#groups'

    if action == 'decide':
        merge = get_object_or_404(TagMerge, pk=request.POST.get('merge'), site=site)
        decision = request.POST.get('decision')
        if merge.status in (TagMerge.APPLIED, TagMerge.UNDONE):
            messages.error(request, 'This group has already been applied.')
        elif decision == 'merge':
            try:
                keeper = int(request.POST.get('keeper', ''))
            except ValueError:
                keeper = None
            final = request.POST.get('final_name', '').strip()
            if keeper not in merge.tag_wp_ids or not final:
                messages.error(request, 'Choose the tag to keep and give it a name.')
            elif conflicts := _conflicts(merge):
                messages.error(request, 'Some of these tags are already in another approved group '
                               f'(#{", #".join(str(m.pk) for m in conflicts)}). Change that one first.')
            else:
                merge.keeper_wp_id, merge.final_name = keeper, final
                _decided(merge, user, TagMerge.APPROVED)
                merge.save()
                messages.success(request, f'Approved: merge into "{final}". Apply it from the Apply page.')
        elif decision in ('dismiss', 'later', 'reopen'):
            status = {'dismiss': TagMerge.DISMISSED, 'later': TagMerge.LATER, 'reopen': TagMerge.PROPOSED}[decision]
            _decided(merge, user, status)
            merge.save()
        return f'#group-{merge.pk}'

    if action == 'manual_merge':
        try:
            tags = _tags_by_name(site, [n for n in request.POST.get('names', '').split(',') if n.strip()])
        except ValueError as exc:
            messages.error(request, str(exc))
            return '#manual'
        if len(tags) < 2:
            messages.error(request, 'Name at least two tags, separated by commas.')
            return '#manual'
        keeper = duplicates.best_keeper(tags)
        merge, created = TagMerge.objects.get_or_create(
            site=site, signature=merge_signature(t.wp_id for t in tags),
            defaults={'found_by': TagMerge.MANUAL, 'tag_wp_ids': sorted(t.wp_id for t in tags),
                      'keeper_wp_id': keeper.wp_id, 'final_name': keeper.name})
        if not created and merge.status in (TagMerge.DISMISSED, TagMerge.LATER):
            merge.status = TagMerge.PROPOSED
            merge.save()
        messages.success(request, 'Group added to the list below.' if created else 'That group was already listed.')
        return f'#group-{merge.pk}'

    if action == 'rename':
        try:
            tags = _tags_by_name(site, [request.POST.get('tag', '')])
        except ValueError as exc:
            messages.error(request, str(exc))
            return '#renames'
        new = request.POST.get('new_name', '').strip()
        if len(tags) != 1 or not new or new == tags[0].name:
            messages.error(request, 'Name exactly one tag and a different new name.')
            return '#renames'
        tag = tags[0]
        merge, _ = TagMerge.objects.update_or_create(
            site=site, signature=merge_signature([tag.wp_id]),
            defaults={'found_by': TagMerge.RENAME, 'tag_wp_ids': [tag.wp_id], 'keeper_wp_id': tag.wp_id,
                      'final_name': new, 'status': TagMerge.APPROVED, 'decided_by_user_id': user.pk,
                      'decided_by_username': user.username, 'decided_at': timezone.now()})
        messages.success(request, f'Approved: rename "{tag.name}" to "{new}".')
        return '#renames'

    if action == 'renames':
        decision = request.POST.get('decision')
        status = {'approve': TagMerge.APPROVED, 'dismiss': TagMerge.DISMISSED, 'later': TagMerge.LATER,
                  'reopen': TagMerge.PROPOSED}.get(decision)
        ids = request.POST.getlist('selected')
        changed = 0
        for merge in TagMerge.objects.filter(site=site, pk__in=ids).exclude(
                status__in=[TagMerge.APPLIED, TagMerge.UNDONE]):
            if not merge.is_rename or status is None:
                continue
            name = request.POST.get(f'name_{merge.pk}', merge.final_name).strip()
            if status == TagMerge.APPROVED and not name:
                continue
            merge.final_name = name or merge.final_name
            _decided(merge, user, status)
            merge.save()
            changed += 1
        messages.success(request, f'{changed} rename(s) updated.' if changed else 'Tick at least one rename.')
        return '#renames'

    if action == 'categories':
        decision = request.POST.get('decision')
        status = {'approve': CategoryConversion.APPROVED, 'dismiss': CategoryConversion.DISMISSED,
                  'reopen': CategoryConversion.PROPOSED}.get(decision)
        changed = 0
        for conversion in CategoryConversion.objects.filter(site=site, pk__in=request.POST.getlist('selected')).exclude(
                status__in=[CategoryConversion.APPLIED, CategoryConversion.UNDONE]):
            if status is None:
                continue
            conversion.tag_name = request.POST.get(f'tag_name_{conversion.pk}', conversion.tag_name).strip() \
                or conversion.tag_name
            try:
                conversion.fallback_wp_id = int(request.POST.get(f'fallback_{conversion.pk}', ''))
            except ValueError:
                pass
            _decided(conversion, user, status)
            conversion.save()
            changed += 1
        messages.success(request, f'{changed} categor{"y" if changed == 1 else "ies"} updated.'
                         if changed else 'Tick at least one category.')
        return '#categories'

    messages.error(request, 'Unknown action.')
    return ''


def _group_cards(site, merges):
    """Everything a duplicate-group card shows, in few queries."""
    ids = {i for m in merges for i in m.tag_wp_ids}
    tags = {t.wp_id: t for t in WPTag.objects.filter(site=site, wp_id__in=ids).annotate(cached=Count('posts'))}
    titles = defaultdict(list)
    for wp_id, title in (WPPost.objects.filter(site=site, tags__wp_id__in=ids)
                         .order_by('-date_gmt').values_list('tags__wp_id', 'title')):
        if wp_id in ids and len(titles[wp_id]) < SAMPLE_TITLES:
            titles[wp_id].append(title)
    cards = []
    for merge in merges:
        present = [i for i in merge.tag_wp_ids if i in tags]
        together = (WPPost.objects.filter(site=site, tags__wp_id__in=present).annotate(n=Count('tags'))
                    .filter(n__gte=2).count()) if len(present) > 1 else 0
        cards.append({
            'merge': merge,
            'rows': [{'wp_id': i, 'tag': tags.get(i), 'titles': titles.get(i, [])} for i in merge.tag_wp_ids],
            'missing': len(present) < len(merge.tag_wp_ids),
            'together': together,
        })
    return cards


@staff_required
def cleanup_view(request):
    site, _ = current_site(request)
    if site is None:
        raise Http404('No sites')
    if request.method == 'POST':
        anchor = _cleanup_post(request, site)
        return redirect(reverse('ai_lab_dtraleigh:cleanup') + f'?show={request.GET.get("show", "review")}{anchor}')

    groups = [m for m in TagMerge.objects.filter(site=site) if not m.is_rename]
    tab = request.GET.get('show', 'review')
    tab_statuses = dict((key, statuses) for key, _, statuses in GROUP_TABS).get(tab) or [TagMerge.PROPOSED]
    tabs = [{'key': key, 'label': label, 'count': sum(1 for g in groups if g.status in statuses)}
            for key, label, statuses in GROUP_TABS]

    renames = [m for m in TagMerge.objects.filter(site=site, status__in=[
        TagMerge.PROPOSED, TagMerge.LATER, TagMerge.APPROVED]) if m.is_rename]
    rename_tags = {t.wp_id: t for t in WPTag.objects.filter(site=site, wp_id__in=[m.keeper_wp_id for m in renames])}
    categories = WPCategory.objects.filter(site=site).order_by('name')
    conversions = [preview_conversion(c) for c in CategoryConversion.objects.filter(site=site)]
    kept = [c for c in categories if c.name in KEEP_CATEGORIES]

    return _render(request, 'ai_lab_dtraleigh/tags/cleanup.html', {
        'tab': tab,
        'tabs': tabs,
        'cards': _group_cards(site, [g for g in groups if g.status in tab_statuses]),
        'renames': [{'merge': m, 'tag': rename_tags.get(m.keeper_wp_id)} for m in renames],
        'conversions': conversions,
        'fallback_choices': kept or list(categories),
        'all_tags': WPTag.objects.filter(site=site).order_by('name').values_list('name', flat=True),
        'has_tags': WPTag.objects.filter(site=site).exists(),
        'model_name': settings.DTR_TAGGER_MODEL,
    })


# -- apply --------------------------------------------------------------------------

def _apply_items(site):
    merges, stopped = [], []
    for merge in TagMerge.objects.filter(site=site, status=TagMerge.APPROVED):
        batch = _active_real_batch(merge=merge)
        (stopped.append(batch) if batch else merges.append(preview_merge(merge)))
    conversions = []
    for conversion in CategoryConversion.objects.filter(site=site, status=CategoryConversion.APPROVED):
        batch = _active_real_batch(conversion=conversion)
        (stopped.append(batch) if batch else conversions.append(preview_conversion(conversion)))
    merges.sort(key=lambda p: (p.merge.is_rename, p.merge.pk))
    _mark_prompt_changes(site, merges)
    return merges, conversions, stopped


def _mark_prompt_changes(site, merges):
    """Flag merges that change a district tag's name. District names are in every suggestion's prompt,
    so applying one of these makes every suggestion need the model again."""
    group = district_tools.districts_group(site)
    member_ids = set(group.members.exclude(tag_wp_id=None).values_list('tag_wp_id', flat=True)) if group else set()
    names = dict(WPTag.objects.filter(site=site, wp_id__in=member_ids).values_list('wp_id', 'name'))
    for p in merges:
        p.changes_prompt = any(names.get(i) not in (None, p.merge.final_name) for i in p.merge.tag_wp_ids)


@staff_required
def apply_view(request):
    site, _ = current_site(request)
    if site is None:
        raise Http404('No sites')
    merges, conversions, stopped = _apply_items(site)

    if request.method == 'POST':
        mode = request.POST.get('mode')
        if mode == 'apply' and not settings.DTR_WP_WRITES_ENABLED:
            messages.error(request, 'Writes are off, so only a dry run is possible.')
            return redirect('ai_lab_dtraleigh:apply')
        chosen_merges = set(request.POST.getlist('merge'))
        chosen_conversions = set(request.POST.getlist('conversion'))
        picked_merges = [p.merge for p in merges if str(p.merge.pk) in chosen_merges and p.ok]
        picked_conversions = [p.conversion for p in conversions if str(p.conversion.pk) in chosen_conversions and p.ok]
        if not picked_merges and not picked_conversions:
            messages.error(request, 'Tick at least one item that has no problems.')
            return redirect('ai_lab_dtraleigh:apply')
        batches = queue_batches(site, merges=picked_merges, conversions=picked_conversions,
                                user=request.user, dry_run=mode != 'apply')
        return redirect(reverse('ai_lab_dtraleigh:changes') + '?run=' + ','.join(str(b.pk) for b in batches))

    return _render(request, 'ai_lab_dtraleigh/tags/apply.html', {
        'merges': merges,
        'conversions': conversions,
        'stopped': stopped,
        'post_total': sum(p.post_count for p in merges) + sum(p.post_count for p in conversions),
    })


# -- change log -----------------------------------------------------------------------

def _progress(batch):
    counts = dict(batch.changes.values_list('status').annotate(n=Count('id')).order_by())
    total = sum(counts.values())
    return {
        'id': batch.pk,
        'status': batch.status,
        'status_label': batch.get_status_display(),
        'done': counts.get(Change.DONE, 0) + counts.get(Change.SKIPPED, 0),
        'total': total,
        'prepared': batch.prepared_at is not None,
        'finished': batch.status in (ChangeBatch.DONE, ChangeBatch.FAILED),
        'error': batch.error,
    }


@staff_required
def changes_view(request):
    site, _ = current_site(request)
    if site is None:
        raise Http404('No sites')
    batches = (ChangeBatch.objects.filter(site=site)
               .annotate(n_done=Count('changes', filter=Q(changes__status=Change.DONE)),
                         n_skipped=Count('changes', filter=Q(changes__status=Change.SKIPPED)),
                         n_pending=Count('changes', filter=Q(changes__status=Change.PENDING)))
               .order_by('-created_at', '-id'))
    page = Paginator(batches, 50).get_page(request.GET.get('page'))
    run_ids = [int(i) for i in request.GET.get('run', '').split(',') if i.isdigit()]
    return _render(request, 'ai_lab_dtraleigh/tags/changes.html', {
        'page': page,
        'run_ids': [b.pk for b in ChangeBatch.objects.filter(site=site, pk__in=run_ids).order_by('pk')
                    if b.status != ChangeBatch.DONE],
    })


def _names(batch):
    """{('tags' | 'categories', id): name} for showing a batch's changes."""
    names = {('tags', t.wp_id): t.name for t in WPTag.objects.filter(site=batch.site)}
    names.update({('categories', c.wp_id): c.name for c in WPCategory.objects.filter(site=batch.site)})
    related = [batch, *([batch.undo_of] if batch.undo_of else []), *batch.undos.all()]
    for b in related:
        for change in b.changes.exclude(change_type=Change.POST_TERMS):
            taxonomy = 'categories' if change.change_type.startswith('category') else 'tags'
            for data in (change.before, change.after):
                if data and data.get('name'):
                    names.setdefault((taxonomy, data.get('id') or change.wp_id), data['name'])
            if change.intent.get('placeholder') is not None:
                names.setdefault((taxonomy, change.intent['placeholder']), change.intent.get('name', ''))
        for key, new_id in b.remap.items():
            taxonomy, old = key.split(':')
            if (taxonomy, int(old)) in names:
                names.setdefault((taxonomy, new_id), names[(taxonomy, int(old))])
    return names


def _describe(change, names, remap):
    """Chips for one change: [(css class, text)]."""
    def name(taxonomy, ref):
        ref = remap.get(f'{taxonomy}:{ref}', ref)
        return names.get((taxonomy, ref), f'#{ref}')

    chips = []
    if change.change_type == Change.POST_TERMS:
        for taxonomy, noun in (('tags', 'tag'), ('categories', 'category')):
            if change.status == Change.DONE:
                had, has = set(change.before.get(taxonomy, [])), set(change.after.get(taxonomy, []))
                added, removed = has - had, had - has
            else:
                spec = change.intent.get(taxonomy) or {}
                if 'set' in spec:           # a restore, not run yet
                    chips.append(('rename', f'{noun}s set to: '
                                  + (', '.join(name(taxonomy, i) for i in spec['set']) or 'none')))
                    continue
                added, removed = set(spec.get('add', [])), set(spec.get('remove', []))
            chips += [('remove', f'− {noun} {name(taxonomy, i)}') for i in sorted(removed)]
            chips += [('add', f'+ {noun} {name(taxonomy, i)}') for i in sorted(added)]
    elif change.change_type == Change.TAG_RENAME:
        before = change.before or {}
        old = f'{before.get("name")} ({before.get("slug")})' if before else name('tags', change.wp_id)
        new = change.after or change.intent
        chips.append(('rename', f'{old} → {new.get("name")}' + (f' ({new.get("slug")})' if new.get('slug') else '')))
    elif change.change_type in (Change.TAG_DELETE, Change.CATEGORY_DELETE):
        taxonomy = 'tags' if change.change_type == Change.TAG_DELETE else 'categories'
        posts = len((change.before or {}).get('posts', []))
        chips.append(('remove', f'delete {name(taxonomy, change.wp_id)}'
                      + (f' (moved {posts} more post(s) first)' if posts else '')))
    else:
        data = change.after or change.intent
        new_id = data.get('id')
        chips.append(('add', f'create {data.get("name")}' + (f' (id {new_id})' if new_id and new_id > 0 else '')))
    return chips


@staff_required
def batch_view(request, batch_id):
    batch = get_object_or_404(ChangeBatch.objects.select_related('site', 'undo_of'), pk=batch_id)
    names = _names(batch)
    changes = list(batch.changes.order_by('seq', 'id'))
    post_pks = dict(WPPost.objects.filter(site=batch.site, wp_id__in=[
        c.wp_id for c in changes if c.change_type == Change.POST_TERMS]).values_list('wp_id', 'pk'))
    rows = [{'change': c, 'chips': _describe(c, names, batch.remap), 'post_pk': post_pks.get(c.wp_id)
             if c.change_type == Change.POST_TERMS else None} for c in changes]
    can_undo = (not batch.dry_run and batch.kind != ChangeBatch.UNDO and not batch.undone_at
                and undoable(batch).exists())
    return _render(request, 'ai_lab_dtraleigh/tags/batch.html', {
        'batch': batch,
        'rows': rows,
        'progress': _progress(batch),
        'can_run': batch.status != ChangeBatch.DONE and not batch.undone_at
                   and (batch.dry_run or settings.DTR_WP_WRITES_ENABLED),
        'can_undo': can_undo,
        'per_post_undo': can_undo and batch.kind in ChangeBatch.PER_POST,
        'can_stop': batch.kind in ChangeBatch.PER_POST and batch.status != ChangeBatch.DONE and not batch.undone_at
                    and any(c.status == Change.PENDING for c in changes),
        'created_tags': batch.kind == ChangeBatch.ENRICH and any(
            c.change_type == Change.TAG_CREATE and c.status == Change.DONE and not (c.after or {}).get('existed')
            and not c.undone_at for c in changes),
        'partly_undone': sum(1 for c in changes if c.undone_at) if not batch.undone_at else 0,
        'rules': TagRule.objects.filter(batch=batch),
        'undos': batch.undos.order_by('-pk'),
    })


@staff_required
@require_POST
def batch_run_view(request, batch_id):
    batch = get_object_or_404(ChangeBatch.objects.select_related('site'), pk=batch_id)
    wants_json = 'application/json' in request.headers.get('Accept', '')
    error = ''
    try:
        run_batch(batch, WordPressClient.for_site(batch.site), time_budget=WEB_TIME_BUDGET)
    except (BatchError, MissingCredentials) as exc:
        error = str(exc)
    batch.refresh_from_db()
    if wants_json:
        return JsonResponse({**_progress(batch), 'blocked': error})
    if error:
        messages.error(request, error)
    elif batch.status == ChangeBatch.FAILED:
        messages.error(request, f'Stopped: {batch.error}')
    elif batch.status == ChangeBatch.DONE:
        messages.success(request, 'Done.' + (' This was a dry run: nothing was sent to WordPress.' if batch.dry_run else ''))
    else:
        messages.info(request, 'Part done. Run it again to continue.')
    return redirect('ai_lab_dtraleigh:batch', batch_id=batch.pk)


@staff_required
@require_POST
def batch_stop_view(request, batch_id):
    """Don't send the rest of an Apply tags or restore batch: it's finished as it stands."""
    batch = get_object_or_404(ChangeBatch.objects.select_related('site'), pk=batch_id)
    try:
        n = cancel_rest(batch)
    except BatchError as exc:
        messages.error(request, str(exc))
    else:
        messages.success(request, f'Stopped. {n} post(s) were not sent; ' + (
            'their reviews are still approved, so Apply tags offers them again.' if batch.kind == ChangeBatch.ENRICH
            else 'they were left as they are.'))
    return redirect('ai_lab_dtraleigh:batch', batch_id=batch.pk)


@staff_required
@require_POST
def batch_undo_view(request, batch_id):
    original = get_object_or_404(ChangeBatch, pk=batch_id)
    dry_run = request.POST.get('mode') != 'apply' or not settings.DTR_WP_WRITES_ENABLED
    only = None
    change_id = request.POST.get('change', '')
    if change_id:
        change = original.changes.filter(pk=int(change_id) if change_id.isdigit() else 0,
                                          change_type=Change.POST_TERMS).first()
        if change is None or original.kind not in ChangeBatch.PER_POST:
            messages.error(request, "That post isn't in this batch, or can't be undone on its own.")
            return redirect('ai_lab_dtraleigh:batch', batch_id=original.pk)
        only = [change]
    # Apply tags: the form asks whether to delete the new tags the batch created (when no post uses them).
    keep_created = original.kind == ChangeBatch.ENRICH and request.POST.get('delete_created') != '1'
    try:
        undo = plan_undo(original, user=request.user, dry_run=dry_run, only=only, keep_created=keep_created)
    except BatchError as exc:
        messages.error(request, str(exc))
        return redirect('ai_lab_dtraleigh:batch', batch_id=original.pk)
    messages.info(request, 'This is what the undo will do. Nothing has been sent yet: check it, then run it.')
    return redirect('ai_lab_dtraleigh:batch', batch_id=undo.pk)
