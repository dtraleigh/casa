"""Phase 4 pages: New tags (the inbox), Groups, the Review table and Stats.

Nothing here writes to WordPress. Decisions are saved in casa, where Apply tags (views_apply.py) picks up the
approved ones.
"""
import json
from collections import Counter, defaultdict

from django.contrib import messages
from django.core.paginator import Paginator
from django.db.models import Count, Exists, F, IntegerField, OuterRef, Subquery, Value
from django.db.models.functions import Coalesce
from django.http import JsonResponse
from django.shortcuts import get_object_or_404, redirect
from django.template.loader import render_to_string
from django.urls import reverse
from django.utils.http import urlencode
from django.views.decorators.http import require_GET, require_POST

from ai_lab_dtraleigh.models import NewTag, Review, Suggestion, WPPost, WPTag
from ai_lab_dtraleigh.tagging import review as review_tools
from ai_lab_dtraleigh.tagging.suggest import PRESELECT, Engine, reapply
from ai_lab_dtraleigh.views import _render, _safe_next, filter_choices, filter_posts, stale_q, staff_required
from ai_lab_dtraleigh.views_suggest import _site_or_404

ROWS_PER_PAGE = 50
PROPOSALS_PER_PAGE = 100
REVIEW_FILTERS = [
    ('todo', 'To review'), ('approved', 'Approved'), ('new_since', 'Approved, with new suggestions since'),
    ('skipped', 'Skipped'), ('applied', 'Applied'), ('none', 'Not started'), ('error', 'Error'),
    ('stale', 'Stale'), ('all', 'Any'),
]
SORTS = [('untagged', 'Fewest tags first'), ('newest', 'Newest first'), ('oldest', 'Oldest first')]
ACTIONS = {'approve': Review.APPROVED, 'skip': Review.SKIPPED, 'reopen': Review.OPEN}
INBOX_TABS = [('decide', 'To decide'), (NewTag.APPROVED, 'Approved'), (NewTag.MERGED, 'Merged'),
              (NewTag.REJECTED, 'Rejected'), ('planned', 'Planned by rules')]


def _tools(site):
    engine = Engine(site)
    return engine, review_tools.Inbox(site, engine.rules)


# -- the Review table -----------------------------------------------------------------------

def _tag_count():
    return Coalesce(Subquery(WPPost.tags.through.objects.filter(wppost_id=OuterRef('pk')).order_by()
                             .values('wppost_id').annotate(n=Count('*')).values('n'), output_field=IntegerField()),
                    Value(0))


@staff_required
def review_view(request):
    site = _site_or_404(request)
    engine, inbox = _tools(site)
    request.dtr_engine = engine         # the tabs' "out of date" banner reuses it
    posts, filters, tag = filter_posts(request, site)

    show = request.GET.get('review', 'todo')
    show = show if show in dict(REVIEW_FILTERS) else 'todo'
    current = Suggestion.objects.filter(post=OuterRef('pk'), is_current=True)
    if show == 'todo':
        posts = review_tools.to_review(posts)
    elif show in (Review.APPROVED, Review.SKIPPED, Review.APPLIED):
        posts = posts.filter(review__status=show)
    elif show == 'new_since':
        posts = posts.filter(review__status__in=(Review.APPROVED, Review.APPLIED))
    elif show == 'none':
        posts = posts.filter(~Exists(current))
    elif show == 'error':
        posts = posts.filter(Exists(current.filter(status=Suggestion.ERROR)))
    elif show == 'stale':
        posts = posts.filter(Exists(current.filter(stale_q(engine))))

    extra = {'same': request.GET.get('same', ''), 'newtag': request.GET.get('newtag', '').strip(),
             'post': request.GET.get('post', '')}
    same = review_tools.parse_same(extra['same'])
    if same is not None:
        posts = posts.filter(pk__in=[pk for pk, ids in review_tools.tag_sets(site).items() if ids == same])
    else:
        extra['same'] = ''
    if extra['newtag']:
        posts = posts.filter(pk__in=review_tools.posts_proposing(site, extra['newtag']))
    if extra['post'].isdigit():
        posts = posts.filter(pk=int(extra['post']))
    else:
        extra['post'] = ''

    sort = request.GET.get('sort', 'untagged')
    sort = sort if sort in dict(SORTS) else 'untagged'
    if sort == 'untagged':
        posts = posts.annotate(n_tags=_tag_count()).order_by('n_tags', F('date_gmt').desc(nulls_last=True), '-wp_id')
    elif sort == 'oldest':
        posts = posts.order_by(F('date_gmt').asc(nulls_last=True), 'wp_id')

    if show == 'new_since':
        rows = review_tools.build_rows(review_tools.with_row_data(posts), engine, inbox)
        posts = posts.filter(pk__in=[r.post.pk for r in rows if r.new_since])

    page = Paginator(review_tools.with_row_data(posts), ROWS_PER_PAGE).get_page(request.GET.get('page'))
    rows = review_tools.build_rows(page.object_list, engine, inbox)

    site_posts = WPPost.objects.filter(site=site)
    decided = dict(Review.objects.filter(post__site=site).values_list('status').annotate(n=Count('id')).order_by())
    counts = {
        'todo': review_tools.to_review(site_posts).count(),
        Review.APPROVED: decided.get(Review.APPROVED, 0),
        Review.SKIPPED: decided.get(Review.SKIPPED, 0),
        Review.APPLIED: decided.get(Review.APPLIED, 0),
        'none': site_posts.filter(~Exists(current)).count(),
        'error': site_posts.filter(Exists(current.filter(status=Suggestion.ERROR))).count(),
    }
    return _render(request, 'ai_lab_dtraleigh/tags/review.html', {
        'page': page,
        'rows': rows,
        'filters': filters,
        'tag': tag,
        'show': show,
        'sort': sort,
        'extra': extra,
        'review_filters': [(value, label, counts.get(value)) for value, label in REVIEW_FILTERS],
        'sorts': SORTS,
        'counts': counts,
        'filtered': any(filters.values()) or any(extra.values()),
        'preselect': [label for source, label in review_tools.S.SOURCE_CHOICES if PRESELECT.get(source)],
        'tag_index': list(WPTag.objects.filter(site=site).order_by('name').values_list('name', flat=True)),
        **filter_choices(site),
    })


def _strings(value):
    return [str(v) for v in value] if isinstance(value, list) else []


def _ints(value):
    return [int(v) for v in value if str(v).isdigit()] if isinstance(value, list) else []


def _row_json(request, post, engine, inbox):
    row = review_tools.row_for(post, engine, inbox)
    html = render_to_string('ai_lab_dtraleigh/tags/_review_row.html', {'row': row}, request=request)
    return JsonResponse({'post': post.pk, 'status': row.status, 'html': html})


@staff_required
@require_POST
def review_decide_view(request, post_id):
    """Approve, skip or reopen one post, from the row as it shows in the browser. JSON in and out."""
    post = get_object_or_404(WPPost.objects.select_related('site'), pk=post_id)
    try:
        data = json.loads(request.body or b'{}')
    except ValueError:
        return JsonResponse({'error': 'Send the decision as JSON.'}, status=400)
    status = ACTIONS.get(data.get('action') if isinstance(data, dict) else None)
    if status is None:
        return JsonResponse({'error': 'The action must be approve, skip or reopen.'}, status=400)
    current = review_tools.review_of(post)
    if status == Review.SKIPPED and current is not None and current.status == Review.APPLIED:
        return JsonResponse({'error': "Its tags are already in WordPress, so it can't be skipped. To take them back, "
                                      "undo it from the post's page or the change log."}, status=400)
    engine, inbox = _tools(post.site)
    post = review_tools.with_row_data(WPPost.objects.filter(pk=post.pk)).get()
    review_tools.decide(post, status, on=_strings(data.get('on')), off=_strings(data.get('off')),
                        names=_strings(data.get('names')), remove=_ints(data.get('remove')),
                        user=request.user, inbox=inbox)
    return _row_json(request, post, engine, inbox)


@staff_required
@require_GET
def review_row_view(request, post_id):
    """One row of the Review table, after its suggestion was regenerated."""
    post = get_object_or_404(WPPost.objects.select_related('site'), pk=post_id)
    engine, inbox = _tools(post.site)
    return _row_json(request, post, engine, inbox)


@staff_required
@require_POST
def review_reapply_view(request):
    """Re-apply the rules to the ticked posts' suggestions. No model calls."""
    site = _site_or_404(request)
    engine = Engine(site)
    ids = [int(i) for i in request.POST.getlist('post') if i.isdigit()]
    suggestions = (Suggestion.objects.filter(post__site=site, post__pk__in=ids, is_current=True)
                   .select_related('post', 'post__site').prefetch_related('post__tags', 'post__categories'))
    n = 0
    for suggestion in suggestions:
        reapply(suggestion, engine)
        n += 1
    messages.success(request, f'Re-applied the rules to {n} suggestion(s). No model calls were needed. '
                              'Your decisions on these posts are kept.')
    return redirect(_safe_next(request, reverse('ai_lab_dtraleigh:review')))


# -- New tags ---------------------------------------------------------------------------------

@staff_required
def newtags_view(request):
    site = _site_or_404(request)
    inbox = review_tools.Inbox(site)
    to_decide, planned = review_tools.proposals(site, inbox)
    if request.method == 'POST':
        by_key = {p.key: p for p in to_decide}
        bulk = request.POST.get('bulk')
        act, _, key = request.POST.get('act', '').partition(':')
        try:
            if bulk in ('approve', 'reject'):
                picked = [by_key[k] for k in request.POST.getlist('pick') if k in by_key]
                for p in picked:
                    review_tools.decide_new_tag(site, p.key, p.name, bulk, user=request.user, inbox=inbox)
                messages.success(request, f'{"Approved" if bulk == "approve" else "Rejected"} {len(picked)} '
                                          f'new tag(s), each for every post it was proposed for.')
            elif act in ('approve', 'reject', 'undo') and key in by_key:
                p = by_key[key]
                messages.success(request, review_tools.decide_new_tag(
                    site, p.key, p.name, act, typed=request.POST.get(f'name:{key}', ''), user=request.user,
                    inbox=inbox))
            else:
                messages.error(request, 'That new tag is no longer proposed for any post.')
        except ValueError as exc:
            messages.error(request, str(exc))
        return redirect(_safe_next(request, reverse('ai_lab_dtraleigh:newtags')))

    show = request.GET.get('show', 'decide')
    show = show if show in dict(INBOX_TABS) else 'decide'
    size = request.GET.get('size', '')

    def status_of(p):
        return p.decision.status if p.decision else 'decide'
    tabs = Counter(status_of(p) for p in to_decide)
    tabs['planned'] = len(planned)
    shown = planned if show == 'planned' else [p for p in to_decide if status_of(p) == show]
    if size == 'many':
        shown = [p for p in shown if len(p.posts) > 1]
    elif size == 'one':
        shown = [p for p in shown if len(p.posts) == 1]
    else:
        size = ''
    page = Paginator(shown, PROPOSALS_PER_PAGE).get_page(request.GET.get('page'))
    post_ids = {pk for p in page.object_list for pk in sorted(p.posts)[:3]}
    titles = dict(WPPost.objects.filter(pk__in=post_ids).values_list('pk', 'title'))
    for p in page.object_list:
        p.sample = [(pk, titles.get(pk, '')) for pk in sorted(p.posts)[:3]]
        p.review_url = reverse('ai_lab_dtraleigh:review') + '?' + urlencode({'newtag': p.key, 'review': 'all'})
    return _render(request, 'ai_lab_dtraleigh/tags/newtags.html', {
        'page': page,
        'show': show,
        'size': size,
        'tabs': [(key, label, tabs.get(key, 0)) for key, label in INBOX_TABS],
        'once': sum(1 for p in to_decide if not p.decision and len(p.posts) == 1),
        'tag_index': list(WPTag.objects.filter(site=site).order_by('name').values_list('name', flat=True)),
    })


# -- Groups ----------------------------------------------------------------------------------

def _same_label(ids, names):
    return ' + '.join(sorted((names.get(i, f'tag {i}') for i in ids), key=str.casefold)) or 'No tags'


@staff_required
def groups_view(request):
    site = _site_or_404(request)
    waiting = list(review_tools.to_review(WPPost.objects.filter(site=site)).values_list('pk', flat=True))
    sets = review_tools.tag_sets(site, waiting)
    by_set, by_tag = defaultdict(int), Counter()
    for ids in sets.values():
        by_set[ids] += 1
        by_tag.update(ids)
    tags = {t.wp_id: t for t in WPTag.objects.filter(site=site)}
    names = {i: t.name for i, t in tags.items()}
    same = sorted(((review_tools.same_key(ids), _same_label(ids, names), n) for ids, n in by_set.items() if n > 1),
                  key=lambda g: (-g[2], g[1].casefold()))
    q = request.GET.get('q', '').strip()
    by_tag_list = [(tags[i], n) for i, n in by_tag.most_common() if n > 1 and i in tags
                   and (not q or q.casefold() in tags[i].name.casefold())]
    return _render(request, 'ai_lab_dtraleigh/tags/groups.html', {
        'waiting': len(waiting),
        'same': same,
        'in_same': sum(g[2] for g in same),
        'by_tag': by_tag_list[:100],
        'by_tag_total': len(by_tag_list),
        'q': q,
    })


@staff_required
def group_view(request):
    site = _site_or_404(request)
    params = request.POST if request.method == 'POST' else request.GET
    posts = review_tools.to_review(WPPost.objects.filter(site=site))
    same = review_tools.parse_same(params.get('same', ''))
    tag = None
    if same is not None:
        names = {t.wp_id: t.name for t in WPTag.objects.filter(site=site, wp_id__in=same)}
        label, kind = _same_label(same, names), 'same'
        query = {'same': review_tools.same_key(same)}
        posts = posts.filter(pk__in=[pk for pk, ids in review_tools.tag_sets(site).items() if ids == same])
    else:
        tag = WPTag.objects.filter(site=site, slug=params.get('tag', '')).first()
        if tag is None:
            messages.error(request, 'Choose a group.')
            return redirect('ai_lab_dtraleigh:groups')
        label, kind, query = tag.name, 'tag', {'tag': tag.slug}
        posts = posts.filter(tags=tag)
    here = reverse('ai_lab_dtraleigh:group') + '?' + urlencode(query)

    engine, inbox = _tools(site)
    request.dtr_engine = engine
    rows = review_tools.build_rows(review_tools.with_row_data(posts), engine, inbox)

    if request.method == 'POST':
        choices = {}
        lines = params.get('lines', '')
        for i in range(min(int(lines) if lines.isdigit() else 0, 5000)):
            key, choice = params.get(f'k{i}', ''), params.get(f'c{i}', '')
            if key and choice in (review_tools.ALL, review_tools.WHERE_SUGGESTED, review_tools.REJECT):
                choices[key] = choice
        approve = params.get('action') == 'approve'
        n = review_tools.decide_group(rows, choices, approve=approve, user=request.user, inbox=inbox)
        if approve:
            messages.success(request, f'Approved {n} post(s) as they now show. Nothing was written to WordPress: '
                                      'they wait on Apply tags.')
        else:
            messages.success(request, f'Saved {len(choices)} decision(s) on {n} post(s). Review the rest one by one, '
                                      'or approve the group.')
        return redirect(here)

    lines = review_tools.group_lines(rows)

    def common(line):
        return line.suggested > 1 or line.added or line.rejected
    lines = [line for line in lines if common(line)] + [line for line in lines if not common(line)]
    for i, line in enumerate(lines):
        line.index = i
    return _render(request, 'ai_lab_dtraleigh/tags/group.html', {
        'label': label,
        'kind': kind,
        'tag': tag,
        'query': query,
        'rows': rows,
        'common': [line for line in lines if common(line)],
        'rare': [line for line in lines if not common(line)],
        'lines_total': len(lines),
        'choices': review_tools.GROUP_CHOICES,
        'review_url': reverse('ai_lab_dtraleigh:review') + '?' + urlencode({**query, 'review': 'todo'}),
        'decided_posts': sum(1 for r in rows if r.yours),
        'preselected': sum(len([c for c in r.chips if c.on]) for r in rows),
    })


# -- Stats ------------------------------------------------------------------------------------

@staff_required
def stats_view(request):
    site = _site_or_404(request)
    stats = review_tools.acceptance(site)
    return _render(request, 'ai_lab_dtraleigh/tags/stats.html', {
        'stats': stats,
        'preselect': PRESELECT,
        'min_sample': 20,
    })
