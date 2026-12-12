"""Phase 3 pages: rules, the district mapping, and suggestions for one post (with the answer key).

Nothing here writes to WordPress. Generating suggestions calls the local model
and writes only to casa's database.
"""
import logging

from django.contrib import messages
from django.core.paginator import Paginator
from django.db import IntegrityError
from django.db.models import Count
from django.http import Http404, JsonResponse
from django.shortcuts import get_object_or_404, redirect
from django.urls import reverse
from django.views.decorators.http import require_POST

from ai_lab_dtraleigh.models import (
    GoldenPost, GroupGuess, Review, Suggestion, SuggestedTag, TagGroupMember, TagRule, WPPost, WPTag,
)
from ai_lab_dtraleigh.tagging import districts as district_tools
from ai_lab_dtraleigh.tagging import enrich
from ai_lab_dtraleigh.tagging import review as review_tools
from ai_lab_dtraleigh.tagging.candidates import PostText
from ai_lab_dtraleigh.tagging.rules import RuleSet
from ai_lab_dtraleigh.tagging.staleness import ChangeWatch
from ai_lab_dtraleigh.tagging.suggest import (
    NEEDS_REGENERATING, PRESELECT, Engine, generate, reapply, reapply_site, stale_reasons,
)
from ai_lab_dtraleigh.views import _render, current_site, staff_required

logger = logging.getLogger(__name__)

GUESSES_PER_PAGE = 100
GUESS_TABS = [
    ('guessed', 'To confirm', GroupGuess.GUESSED),
    ('confirmed', 'Rules made', GroupGuess.CONFIRMED),
    ('dismissed', 'No district', GroupGuess.DISMISSED),
]


def _site_or_404(request):
    site, _ = current_site(request)
    if site is None:
        raise Http404('No sites')
    return site


def _tag_named(site, name):
    name = ' '.join((name or '').split())
    return WPTag.objects.filter(site=site, name__iexact=name).order_by('-count', 'wp_id').first() if name else None


# -- rules ------------------------------------------------------------------------

RULE_HELP = {
    TagRule.IMPLIES: 'A post with the first tag should also get the second. Chains are followed.',
    TagRule.ALIAS: 'If the phrase appears in a post, the tag is suggested.',
    TagRule.NEVER: 'The tag is never suggested. Tags named like a category are never suggested either.',
    TagRule.GUIDANCE: "A sentence for the model's instructions, such as \"Prefer Transit over Bus\".",
}


def _add_rule(request, site):
    rule_type = request.POST.get('rule_type')
    if rule_type not in RULE_HELP:
        raise ValueError('Choose a kind of rule.')
    rule = TagRule(site=site, rule_type=rule_type, notes=request.POST.get('notes', '').strip()[:300])
    target_name = ' '.join(request.POST.get('target', '').split())
    if rule_type == TagRule.GUIDANCE:
        rule.text = request.POST.get('text', '').strip()
        if not rule.text:
            raise ValueError('Write the guidance.')
    else:
        if not target_name:
            raise ValueError('Name the tag.')
        target = _tag_named(site, target_name)
        if rule_type == TagRule.NEVER and target is None:
            raise ValueError(f'{site.name} has no tag named "{target_name}".')
        rule.target_wp_id = target.wp_id if target else None
        rule.target_name = target.name if target else target_name
    if rule_type == TagRule.IMPLIES:
        source = _tag_named(site, request.POST.get('source', ''))
        if source is None:
            raise ValueError(f'{site.name} has no tag named "{request.POST.get("source", "").strip()}".')
        if source.wp_id == rule.target_wp_id:
            raise ValueError('A tag can\'t imply itself.')
        rule.source_wp_id = source.wp_id
    if rule_type == TagRule.ALIAS:
        rule.phrase = ' '.join(request.POST.get('phrase', '').split())[:200]
        if not rule.phrase:
            raise ValueError('Write the phrase.')
    rule.save()
    return rule


@staff_required
def rules_view(request):
    site = _site_or_404(request)
    if request.method == 'POST':
        action = request.POST.get('action')
        rule = None
        if request.POST.get('rule'):
            rule = get_object_or_404(TagRule, pk=request.POST['rule'], site=site)
        watch = ChangeWatch(site)
        try:
            if action == 'add':
                rule = _add_rule(request, site)
                messages.success(request, f'Added: {rule.get_rule_type_display()} rule.')
            elif action == 'toggle' and rule:
                rule.is_active = not rule.is_active
                rule.save(update_fields=['is_active'])
            elif action == 'delete' and rule:
                GroupGuess.objects.filter(rule=rule).update(status=GroupGuess.GUESSED, decided_at=None)
                rule.delete()
                messages.success(request, 'Rule deleted.')
            elif action == 'reapply':
                n = reapply_site(site)
                messages.success(request, f'Re-applied the rules to {n} suggestion(s). No model calls were needed.')
        except ValueError as exc:
            messages.error(request, str(exc))
        watch.report(request)
        return redirect('ai_lab_dtraleigh:rules')

    rules = RuleSet(site)
    names = {t.wp_id: t.name for t in rules.tags.values()}
    sections = []
    for rule_type, label in TagRule.TYPE_CHOICES:
        rows = []
        for rule in TagRule.objects.filter(site=site, rule_type=rule_type).select_related('batch').order_by('-is_active', 'id'):
            target = rules.ref(rule.target_wp_id, rule.target_name)
            rows.append({'rule': rule, 'source': names.get(rule.source_wp_id, f'(tag {rule.source_wp_id} is gone)')
                         if rule.source_wp_id else '', 'target': target})
        sections.append({'type': rule_type, 'label': label, 'help': RULE_HELP[rule_type], 'rows': rows})
    engine = Engine(site)
    current = Suggestion.objects.filter(post__site=site, is_current=True)
    return _render(request, 'ai_lab_dtraleigh/tags/rules.html', {
        'sections': sections,
        'groups': rules.groups,
        'tag_names': sorted(names.values(), key=str.casefold),
        'suggestions': current.count(),
        'outdated': current.exclude(rules_hash=engine.rules_hash).count(),
    })


# -- districts --------------------------------------------------------------------

def _member_label(rules, member):
    ref = rules.ref(member.tag_wp_id, member.name)
    return ref.name if ref else member.name


@staff_required
def districts_view(request):
    site = _site_or_404(request)
    group = district_tools.districts_group(site)
    if request.method == 'POST':
        watch = ChangeWatch(site)
        response = _districts_post(request, site, group)
        watch.report(request)
        return response

    tab = request.GET.get('show', 'guessed')
    tab_status = dict((key, status) for key, _, status in GUESS_TABS).get(tab, GroupGuess.GUESSED)
    context = {'group': group, 'tab': tab, 'tabs': []}
    if group:
        rules = RuleSet(site)
        members = []
        for m in group.members.all():
            ref = rules.ref(m.tag_wp_id, m.name)
            members.append({'member': m, 'ref': ref,
                            'renamed_from': ref.name if ref and ref.name.casefold() != m.name.casefold() else ''})
        counts = dict(group.guesses.values_list('status').annotate(n=Count('id')).order_by())
        guesses = (group.guesses.filter(status=tab_status).select_related('member', 'rule')
                   .order_by('member__order', 'tag_name'))
        page = Paginator(guesses, GUESSES_PER_PAGE).get_page(request.GET.get('page'))
        counts_by_tag = {t.wp_id: t.count for t in rules.tags.values()}
        rows = [{'guess': g, 'count': counts_by_tag.get(g.tag_wp_id, 0)} for g in page]
        implied = TagRule.objects.filter(site=site, rule_type=TagRule.IMPLIES, is_active=True)
        member_names = {m.name.casefold() for m in group.members.all()}
        context.update({
            'members': members,
            'page': page,
            'rows': rows,
            'tabs': [(key, label, counts.get(status, 0)) for key, label, status in GUESS_TABS],
            'unguessed': len(district_tools.mappable_tags(group)),
            'district_rules': sum(1 for r in implied if r.target_name.casefold() in member_names),
        })
    return _render(request, 'ai_lab_dtraleigh/tags/districts.html', context)


def _districts_post(request, site, group):
    action = request.POST.get('action')
    back = reverse('ai_lab_dtraleigh:districts') + f'?show={request.POST.get("show", "guessed")}'
    if action == 'setup':
        group, made = district_tools.setup_districts(site)
        messages.success(request, f'Set up: {made["districts"]} district(s), {made["implies"]} Implies rule(s), '
                                  f'{made["never"]} Never rule(s).')
        return redirect(back)
    if group is None:
        raise Http404('Set up the districts first.')
    if action == 'save_group':
        group.description = request.POST.get('description', '').strip()
        limit = request.POST.get('max_per_post', '').strip()
        group.max_per_post = int(limit) if limit.isdigit() and int(limit) > 0 else None
        group.save()
        messages.success(request, 'Saved.')
    elif action == 'save_member':
        member = get_object_or_404(TagGroupMember, pk=request.POST.get('member'), group=group)
        member.description = request.POST.get('description', '').strip()
        member.save(update_fields=['description'])
        messages.success(request, f'Saved {member.name}.')
    elif action == 'add_member':
        name = ' '.join(request.POST.get('name', '').split())
        if not name:
            messages.error(request, 'Name the district.')
        elif group.members.filter(name__iexact=name).exists():
            messages.error(request, f'{name} is already a district.')
        else:
            tag = _tag_named(site, name)
            group.members.create(name=name, description=request.POST.get('description', '').strip(),
                                 tag_wp_id=tag.wp_id if tag else None, order=group.members.count())
            messages.success(request, f'Added {name}.')
    elif action == 'decide':
        confirmed = dismissed = 0
        for guess in group.guesses.filter(pk__in=request.POST.getlist('selected')):
            choice = request.POST.get(f'district_{guess.pk}', '')
            member = group.members.filter(pk=choice).first() if choice.isdigit() else None
            district_tools.confirm_guess(guess, member, user=request.user)
            confirmed += member is not None
            dismissed += member is None
        messages.success(request, f'{confirmed} rule(s) made, {dismissed} marked as no district.')
    elif action == 'reopen':
        guess = get_object_or_404(GroupGuess, pk=request.POST.get('guess'), group=group)
        district_tools.reopen_guess(guess)
        messages.success(request, f'{guess.tag_name} is back in "To confirm".')
    return redirect(back)


@staff_required
@require_POST
def districts_guess_view(request):
    """One model call's worth of guesses. The page calls this until nothing is left."""
    site = _site_or_404(request)
    group = district_tools.districts_group(site)
    if group is None:
        return JsonResponse({'error': 'Set up the districts first.'}, status=400)
    try:
        made, left = district_tools.guess_districts(group, chunks=1)
    except Exception as exc:     # Ollama down or the model missing: tell the page, don't 500
        logger.warning('%s: district guesses failed: %s', site.key, exc)
        return JsonResponse({'error': f'The model call failed: {type(exc).__name__}: {exc}'}, status=502)
    return JsonResponse({'made': made, 'left': left})


# -- one post ---------------------------------------------------------------------

def _current(post):
    return post.suggestions.filter(is_current=True).prefetch_related('tags').first()


def _golden_from_post(request, post):
    site = post.site
    keep = {int(i) for i in request.POST.getlist('keep') if i.isdigit()}
    existing = set(WPTag.objects.filter(site=site, wp_id__in=keep).values_list('wp_id', flat=True))
    new_names = []
    for name in request.POST.get('extra', '').split(','):
        name = ' '.join(name.split())
        if not name:
            continue
        tag = _tag_named(site, name)
        if tag:
            existing.add(tag.wp_id)
        elif name.casefold() not in {n.casefold() for n in new_names}:
            new_names.append(name)
    for name in request.POST.getlist('keep_new'):
        name = ' '.join(name.split())
        if name and name.casefold() not in {n.casefold() for n in new_names}:
            new_names.append(name)
    golden = GoldenPost.objects.filter(post=post).first() or GoldenPost(
        post=post, base_tag_ids=sorted(t.wp_id for t in post.tags.all()))
    golden.tag_wp_ids, golden.new_tag_names = sorted(existing), new_names
    golden.notes = request.POST.get('notes', '').strip()
    golden.user_id, golden.username = request.user.pk, request.user.username
    golden.save()
    return golden


@staff_required
def post_view(request, post_id):
    post = get_object_or_404(WPPost.objects.select_related('site'), pk=post_id)
    if request.method == 'POST':
        action = request.POST.get('action')
        suggestion = _current(post)
        if action == 'reapply' and suggestion:
            reapply(suggestion, Engine(post.site))
            messages.success(request, 'Re-applied the current rules. The model was not called again.')
        elif action == 'golden_save':
            golden = _golden_from_post(request, post)
            messages.success(request, f'Saved in the answer key: {len(golden.tag_wp_ids)} tag(s)'
                                      + (f' and {len(golden.new_tag_names)} new' if golden.new_tag_names else '') + '.')
        elif action == 'golden_remove':
            GoldenPost.objects.filter(post=post).delete()
            messages.success(request, 'Removed from the answer key.')
        return redirect('ai_lab_dtraleigh:post', post_id=post.pk)

    engine = Engine(post.site)
    suggestion = _current(post)
    golden = GoldenPost.objects.filter(post=post).first()
    tags = list(post.tags.order_by('name'))
    names = {t.wp_id: t.name for t in engine.rules.tags.values()}
    adds = [t for t in suggestion.tags.all() if t.kind == SuggestedTag.ADD] if suggestion else []
    flags = {t.tag_wp_id: t for t in suggestion.tags.all() if t.kind == SuggestedTag.FLAG} if suggestion else {}
    reasons = stale_reasons(suggestion, engine) if suggestion else []
    for tag in tags:
        tag.flag = flags.get(tag.wp_id)

    # The answer-key form starts from the saved answer, or else from the post's tags plus what starts selected.
    if golden:
        checked = set(golden.tag_wp_ids)
        checked_new = {n.casefold() for n in golden.new_tag_names}
    else:
        checked = {t.wp_id for t in tags} | {t.tag_wp_id for t in adds if t.selected and t.tag_wp_id}
        checked_new = {t.name.casefold() for t in adds if t.selected and t.tag_wp_id is None}
    # Anything in the saved answer that isn't shown as a checkbox goes back into the "other tags" box.
    offered = {t.wp_id for t in tags} | {t.tag_wp_id for t in adds if t.tag_wp_id}
    suggested_new = {t.name.casefold() for t in adds if t.tag_wp_id is None}
    extra = []
    if golden:
        extra = ([names.get(i, str(i)) for i in sorted(checked - offered)]
                 + [n for n in golden.new_tag_names if n.casefold() not in suggested_new])
    row = review_tools.row_for(post, engine, review_tools.Inbox(post.site, engine.rules))
    return _render(request, 'ai_lab_dtraleigh/tags/post.html', {
        'post': post,
        'row': row,
        'ready_to_apply': row.status == Review.APPROVED and enrich.plan_for(row).ready,
        'applied_change': enrich.applied_change(post) if row.status == Review.APPLIED else None,
        'tags': tags,
        'flags': flags,
        'suggestion': suggestion,
        'preselected': [t for t in adds if t.selected],
        'unselected': [t for t in adds if not t.selected],
        'stale': reasons,
        'needs_regenerating': bool(set(reasons) & NEEDS_REGENERATING),
        'history': post.suggestions.count(),
        'golden': golden,
        'checked': checked,
        'checked_new': checked_new,
        'golden_extra': ', '.join(extra),
        'text': PostText(post),
        'tag_names': sorted(names.values(), key=str.casefold),
        'preselect': PRESELECT,
    })


@staff_required
@require_POST
def post_suggest_view(request, post_id):
    """Generate suggestions for one post (5-15 seconds). JSON for the posts page's runner."""
    post = get_object_or_404(WPPost.objects.select_related('site'), pk=post_id)
    wants_json = 'application/json' in request.headers.get('Accept', '')
    try:
        suggestion = generate(post, user=request.user)
    except IntegrityError:
        # Another tab generated for this post at the same moment.
        suggestion = _current(post)
    if wants_json:
        adds = [t for t in suggestion.tags.all() if t.kind == SuggestedTag.ADD]
        return JsonResponse({
            'post': post.pk, 'status': suggestion.status, 'error': suggestion.error,
            'seconds': round((suggestion.duration_ms or 0) / 1000, 1),
            'tags': [{'name': t.name, 'source': t.source, 'selected': t.selected, 'new': t.tag_wp_id is None}
                     for t in adds],
        })
    if suggestion.status == Suggestion.ERROR:
        messages.error(request, suggestion.error)
    else:
        messages.success(request, f'Suggested in {(suggestion.duration_ms or 0) / 1000:.1f}s.')
    return redirect('ai_lab_dtraleigh:post', post_id=post.pk)
