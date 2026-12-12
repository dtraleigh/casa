"""The Tag Enrichment tabs, in workflow order, and the "out of date" banner under them.

    {% load dtr_nav %}{% dtr_nav as nav %}

The order here is the happy path in the Guide: sync, clean up, suggest, review, then apply. Each tab's step
text is shown under the tabs so a page always says where it sits and what comes next. A tab without
step text (Guide, Stats) isn't a step and gets no number.
"""
from django import template
from django.urls import reverse

from ai_lab_dtraleigh.tagging.staleness import describe_hours, stale_summary

register = template.Library()

# url name, label, icon, other url names that count as this tab, group, step text
TABS = [
    ('guide', 'Guide', 'bi-book', (), '', ''),
    ('posts', 'Posts', 'bi-card-list', ('post',), '',
     'Sync from WordPress and browse every post. In step 6 you can also generate suggestions here.'),
    ('cleanup', 'Cleanup', 'bi-intersect', (), 'Clean up tags',
     'Decide which tags to merge or rename, and which categories become tags. Nothing changes in WordPress yet.'),
    ('apply', 'Apply', 'bi-send', (), 'Clean up tags',
     'Dry-run the approved cleanup, then write it to WordPress.'),
    ('changes', 'Change log', 'bi-clock-history', ('batch',), 'Clean up tags',
     'Check what each batch changed in WordPress, and undo one if needed. Batches from Apply tags (step 10) are '
     'here too.'),
    ('districts', 'Districts', 'bi-geo-alt', (), 'Suggest tags',
     'Describe the districts, then map place tags to them.'),
    ('rules', 'Rules', 'bi-signpost-split', (), 'Suggest tags',
     'Add the rules code applies to every suggestion, generate suggestions (on Posts, or overnight with '
     'dtr_suggest) and score them against the answer key. Repeat until they are good enough.'),
    ('newtags', 'New tags', 'bi-inbox', (), 'Review tags',
     'Decide each new tag the model proposed, once: approve, rename, merge into an existing tag, or reject. '
     'The decision covers every post it was proposed for.'),
    ('groups', 'Groups', 'bi-collection', ('group',), 'Review tags',
     'Review posts that share tags as one unit: decide each suggestion once for the whole group.'),
    ('review', 'Review', 'bi-check2-square', (), 'Review tags',
     'Go through the rest post by post with the keyboard: j and k to move, 1-9 to toggle a tag, a to approve, '
     's to skip. Nothing is written to WordPress yet.'),
    ('apply_tags', 'Apply tags', 'bi-cloud-upload', (), 'Review tags',
     'Dry-run the approved posts, then write their tags to WordPress. Each run is a batch in the change log, '
     'where any post can be undone.'),
    ('stats', 'Stats', 'bi-bar-chart-line', (), 'Review tags', ''),
]


@register.simple_tag(takes_context=True)
def dtr_nav(context):
    request = context.get('request')
    current = getattr(getattr(request, 'resolver_match', None), 'url_name', '')
    tabs, step, previous_group = [], 0, None
    for name, label, icon, also, group, text in TABS:
        number = None
        if text:
            step += 1
            number = step
        tabs.append({
            'name': name, 'label': label, 'icon': icon, 'url': reverse(f'ai_lab_dtraleigh:{name}'),
            'active': current == name or current in also, 'step': number, 'text': text,
            'group': group if group != previous_group else '',
        })
        previous_group = group
    active = next((i for i, t in enumerate(tabs) if t['active']), None)
    nav = {'tabs': tabs, 'current': tabs[active] if active is not None else None, 'steps': step,
           'previous': None, 'next': None, 'stale': None, 'prompt_warning': ''}
    if active is not None and tabs[active]['step']:
        nav['previous'] = tabs[active - 1] if tabs[active - 1]['step'] else None
        nav['next'] = tabs[active + 1] if active + 1 < len(tabs) else None

    site = context.get('site')
    if site is not None:
        stale = getattr(request, 'dtr_stale', None) or stale_summary(site, engine=getattr(request, 'dtr_engine', None))
        nav['stale'] = stale
        nav['stale_hours'] = describe_hours(stale.hours())
        if stale.suggestions:
            nav['prompt_warning'] = (
                f'This changes the prompt that every suggestion is made with. All {stale.suggestions} '
                f'suggestions will be stale and need the model again: one run of "dtr_suggest --status stale", '
                f'{describe_hours(stale.hours(stale.suggestions))}. Make all your prompt changes together, '
                f'then run it once.\n\nContinue?')
    return nav
