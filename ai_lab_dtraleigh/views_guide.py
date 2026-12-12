"""The Guide tab (how the tool works, with this site's progress) and the banner's "Re-apply rules" button."""
from django.contrib import messages
from django.db.models import Count, Exists, OuterRef
from django.shortcuts import redirect
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_POST

from ai_lab_dtraleigh.models import (
    CategoryConversion, ChangeBatch, GoldenPost, GroupGuess, Review, Suggestion, TagMerge, TagRule, WPPost,
)
from ai_lab_dtraleigh.tagging import districts as district_tools
from ai_lab_dtraleigh.tagging import review as review_tools
from ai_lab_dtraleigh.tagging.staleness import describe_hours, seconds_per_post, stale_summary
from ai_lab_dtraleigh.tagging.suggest import reapply_site
from ai_lab_dtraleigh.views import _render, _safe_next, current_site, staff_required

DONE, TODO, ATTENTION, LATER = 'done', 'todo', 'attention', 'later'


def _step(number, title, url_name, state, detail):
    return {'number': str(number), 'title': title, 'url': reverse(f'ai_lab_dtraleigh:{url_name}'), 'state': state,
            'detail': detail}


def _progress(site):
    """Where this site is on the happy path, one row per step, from what's in casa."""
    steps = []
    posts = WPPost.objects.filter(site=site)
    published = posts.filter(status='publish')
    n_posts = posts.count()
    if site.last_synced_at:
        ago = timezone.now() - site.last_synced_at
        old = ago.days >= 7
        steps.append(_step(1, 'Sync', 'posts', ATTENTION if old else DONE,
                           f'{n_posts} posts in casa, last synced {ago.days} day(s) ago.'
                           + (' Sync again before cleaning up or suggesting.' if old else '')))
    else:
        steps.append(_step(1, 'Sync', 'posts', TODO, 'Never synced. Click "Full Sync" on Posts, or run dtr_sync.'))

    merges = dict(TagMerge.objects.filter(site=site).values_list('status').annotate(n=Count('id')).order_by())
    conversions = dict(CategoryConversion.objects.filter(site=site).values_list('status')
                       .annotate(n=Count('id')).order_by())
    to_review = merges.get(TagMerge.PROPOSED, 0) + conversions.get(CategoryConversion.PROPOSED, 0)
    approved = merges.get(TagMerge.APPROVED, 0) + conversions.get(CategoryConversion.APPROVED, 0)
    applied = merges.get(TagMerge.APPLIED, 0) + conversions.get(CategoryConversion.APPLIED, 0)
    if not merges and not conversions:
        steps.append(_step(2, 'Decide the cleanup', 'cleanup', TODO if n_posts else LATER,
                           'Nothing found yet. Click "Find candidates" on Cleanup.'))
    else:
        steps.append(_step(2, 'Decide the cleanup', 'cleanup', ATTENTION if to_review else DONE,
                           f'{to_review} to review, {merges.get(TagMerge.LATER, 0)} put off for later.'))
    steps.append(_step(3, 'Apply it', 'apply', ATTENTION if approved else (DONE if applied else LATER),
                       f'{approved} approved and waiting to be applied, {applied} applied.'))
    stopped = ChangeBatch.objects.filter(site=site, dry_run=False, undone_at__isnull=True).exclude(
        status=ChangeBatch.DONE).count()
    real = ChangeBatch.objects.filter(site=site, dry_run=False).count()
    steps.append(_step(4, 'Check it', 'changes', ATTENTION if stopped else (DONE if real else LATER),
                       f'{stopped} batch(es) stopped part-way: finish or undo them.' if stopped
                       else f'{real} batch(es) written to WordPress so far.'))

    group = district_tools.districts_group(site)
    if group is None:
        steps.append(_step(5, 'Districts', 'districts', TODO if n_posts else LATER, 'Not set up yet.'))
    else:
        guesses = dict(group.guesses.values_list('status').annotate(n=Count('id')).order_by())
        to_confirm = guesses.get(GroupGuess.GUESSED, 0)
        unguessed = len(district_tools.mappable_tags(group))
        steps.append(_step(5, 'Districts', 'districts', ATTENTION if to_confirm else DONE,
                           f'{group.members.count()} districts, {guesses.get(GroupGuess.CONFIRMED, 0)} place tags '
                           f'mapped, {to_confirm} guess(es) to confirm, {unguessed} tag(s) not looked at yet.'))
    rules = dict(TagRule.objects.filter(site=site, is_active=True).values_list('rule_type')
                 .annotate(n=Count('id')).order_by())
    labels = dict(TagRule.TYPE_CHOICES)
    steps.append(_step('6a', 'Rules', 'rules', DONE if rules else LATER,
                       ', '.join(f'{labels[t]}: {n}' for t, n in sorted(rules.items())) or 'No rules yet.'))

    current = Suggestion.objects.filter(post=OuterRef('pk'), is_current=True)
    n_published = published.count()
    have = published.filter(Exists(current)).count()
    errors = published.filter(Exists(current.filter(status=Suggestion.ERROR))).count()
    missing = n_published - have
    hours = describe_hours(missing * seconds_per_post(site) / 3600)
    detail = f'{have} of {n_published} published posts have a suggestion'
    detail += f', {errors} with errors.' if errors else '.'
    if missing:
        detail += f' The rest take {hours}: run dtr_suggest overnight.'
    steps.append(_step('6b', 'Generate suggestions', 'posts', DONE if have and not missing and not errors
                       else (ATTENTION if have else TODO), detail))
    golden = GoldenPost.objects.filter(post__site=site).count()
    steps.append(_step('6c', 'Build the answer key', 'posts', DONE if golden >= 30 else (ATTENTION if golden else TODO),
                       f'{golden} post(s) tagged by hand. Aim for about 30, then score them with dtr_eval (6d).'))
    steps.extend(_review_steps(site, have))
    return steps


def _review_steps(site, suggested):
    """Steps 7-10: new tags, groups, the Review table and Apply tags."""
    inbox = review_tools.Inbox(site)
    proposals, _ = review_tools.proposals(site, inbox)
    undecided = [p for p in proposals if p.decision is None]
    decided = len(proposals) - len(undecided)
    later = LATER if not suggested else None
    steps = [_step(7, 'Decide new tags', 'newtags',
                   later or (ATTENTION if undecided else DONE),
                   f'{len(undecided)} new tag name(s) to decide '
                   f'({sum(1 for p in undecided if len(p.posts) > 1)} proposed for two or more posts), {decided} decided.')]

    waiting = list(review_tools.to_review(WPPost.objects.filter(site=site)).values_list('pk', flat=True))
    sizes = {}
    for ids in review_tools.tag_sets(site, waiting).values():
        sizes[ids] = sizes.get(ids, 0) + 1
    groups = sorted((n for n in sizes.values() if n > 1), reverse=True)
    steps.append(_step(8, 'Review groups', 'groups', later or (ATTENTION if groups else DONE),
                       f'{len(groups)} group(s) of posts with the same tags still to review'
                       + (f', the largest with {groups[0]} posts.' if groups else '.')))

    decisions = dict(Review.objects.filter(post__site=site).values_list('status').annotate(n=Count('id')).order_by())
    finished = sum(decisions.get(s, 0) for s in Review.FINISHED)
    steps.append(_step(9, 'Review the rest', 'review',
                       later or (ATTENTION if waiting else (DONE if finished else TODO)),
                       f'{len(waiting)} post(s) to review, {decisions.get(Review.APPROVED, 0)} approved, '
                       f'{decisions.get(Review.SKIPPED, 0)} skipped.'))

    approved, applied = decisions.get(Review.APPROVED, 0), decisions.get(Review.APPLIED, 0)
    steps.append(_step(10, 'Apply tags', 'apply_tags',
                       ATTENTION if approved else (DONE if applied else LATER),
                       f'{approved} approved post(s) not written yet (some may have nothing to write, or wait for '
                       f'New tags), {applied} written to WordPress.'))
    return steps


@staff_required
def guide_view(request):
    site, _ = current_site(request)
    if site is None:
        return _render(request, 'ai_lab_dtraleigh/tags/guide.html', {'progress': [], 'seconds_per_post': 8})
    stale = request.dtr_stale = stale_summary(site)     # the tabs' banner reuses it
    published = WPPost.objects.filter(site=site, status='publish').count()
    return _render(request, 'ai_lab_dtraleigh/tags/guide.html', {
        'progress': _progress(site),
        'stale': stale,
        'seconds_per_post': round(stale.seconds_per_post),
        'published': published,
        'all_hours': describe_hours(stale.hours(published)),
    })


@staff_required
@require_POST
def reapply_view(request):
    """The banner's button: re-apply the rules to every suggestion whose rules or tags changed."""
    site, _ = current_site(request)
    if site is not None:
        n = reapply_site(site)
        messages.success(request, f'Re-applied the rules to {n} suggestion(s). No model calls were needed.')
    return redirect(_safe_next(request, reverse('ai_lab_dtraleigh:posts')))
