"""The Districts tag group: setting it up, and mapping place tags to districts in bulk.

Setting up creates DRA's six districts with starter descriptions, the four
Implies rules for the place tags that stay, and Never rules for `video` and
`blue`. Running it again changes nothing that already exists.

Mapping: the model guesses each place tag's district from the tag's name and
the titles of a few of its posts. A guess is only a proposal; confirming it
creates an Implies rule, and from then on code applies it without the model.
"""
import json
import logging
import time

from django.conf import settings
from django.db import transaction
from django.utils import timezone

from ai_lab_dtraleigh.models import GroupGuess, TagGroup, TagGroupMember, TagRule, WPCategory, WPPost, WPTag
from ai_lab_dtraleigh.tagging.merge import PLANNED_RENAMES

logger = logging.getLogger(__name__)

GROUP_NAME = 'Districts'
GROUP_DESCRIPTION = ("Downtown Raleigh's districts, as the Downtown Raleigh Alliance defines them. Boundaries are "
                     'loose. A post can be in several districts, for example a round-up of projects.')
# (tag name, starter description). Edit them on the Districts page.
DISTRICTS = [
    ('Capital District', 'State Capitol, Legislative Building, state government buildings and museums, Halifax Mall'),
    ('Fayetteville Street District', 'Fayetteville Street between the Capitol and the Convention Center, '
                                     'City Plaza and the office towers along it'),
    ('Glenwood South District', 'Glenwood Avenue north of Hillsborough Street toward Peace Street; bars, '
                                'restaurants, apartments'),
    ('Moore Square District', 'The blocks around Moore Square park, City Market, GoRaleigh Station, Marbles'),
    ('Warehouse District', "West of downtown's core around Raleigh Union Station, The Dillon, CAM Raleigh, Citrix"),
    ('Seaboard + Person Street District', 'North and east of downtown: Seaboard Station, the Person Street shops, '
                                          'Peace Street east'),
]
STARTER_IMPLIES = [
    ('Moore Square', 'Moore Square District'),
    ('Fayetteville Street', 'Fayetteville Street District'),
    ('Seaboard Station', 'Seaboard + Person Street District'),
    ('Person Street', 'Seaboard + Person Street District'),
]
STARTER_NEVER = ['video', 'blue']
GUESS_CHUNK = 25            # tags per model call
TITLES_PER_TAG = 3
NONE = 'none'


def _tag(site, name):
    return WPTag.objects.filter(site=site, name__iexact=name).order_by('-count', 'wp_id').first()


@transaction.atomic(using='ai_lab')
def setup_districts(site):
    """Create the Districts group and the starter rules if they're missing. Returns what was created."""
    made = {'group': 0, 'districts': 0, 'implies': 0, 'never': 0}
    group, created = TagGroup.objects.get_or_create(site=site, name=GROUP_NAME,
                                                    defaults={'description': GROUP_DESCRIPTION})
    made['group'] = int(created)
    planned_from = {new: old for old, new in PLANNED_RENAMES}
    for order, (name, description) in enumerate(DISTRICTS):
        if group.members.filter(name__iexact=name).exists():
            continue
        # A district whose tag is still under its old name (Government District) uses that tag,
        # so no duplicate gets created. Phase 2 renames it.
        tag = _tag(site, name) or (_tag(site, planned_from[name]) if name in planned_from else None)
        TagGroupMember.objects.create(group=group, name=name, description=description, order=order,
                                      tag_wp_id=tag.wp_id if tag else None)
        made['districts'] += 1
    for source_name, target_name in STARTER_IMPLIES:
        source = _tag(site, source_name)
        member = group.members.filter(name__iexact=target_name).first()
        if source is None or member is None:
            continue
        if not TagRule.objects.filter(site=site, rule_type=TagRule.IMPLIES, source_wp_id=source.wp_id,
                                      target_name__iexact=member.name).exists():
            TagRule.objects.create(site=site, rule_type=TagRule.IMPLIES, source_wp_id=source.wp_id,
                                   target_wp_id=member.tag_wp_id, target_name=member.name,
                                   notes='Starter rule from the plan.')
            made['implies'] += 1
    for name in STARTER_NEVER:
        tag = _tag(site, name)
        if tag and not TagRule.objects.filter(site=site, rule_type=TagRule.NEVER, target_wp_id=tag.wp_id).exists():
            TagRule.objects.create(site=site, rule_type=TagRule.NEVER, target_wp_id=tag.wp_id, target_name=tag.name,
                                   notes='Starter rule from the plan.')
            made['never'] += 1
    return group, made


def districts_group(site):
    return TagGroup.objects.filter(site=site, name=GROUP_NAME).first()


def mappable_tags(group):
    """Tags that could get a district rule: not a district themselves, not blocked, not yet
    mapped by a rule, and not guessed yet. Most-used first."""
    site = group.site
    member_ids = set(group.members.exclude(tag_wp_id=None).values_list('tag_wp_id', flat=True))
    member_names = {n.casefold() for n in group.members.values_list('name', flat=True)}
    mapped = set()
    for rule in TagRule.objects.filter(site=site, rule_type=TagRule.IMPLIES, is_active=True):
        if rule.target_wp_id in member_ids or rule.target_name.casefold() in member_names:
            mapped.add(rule.source_wp_id)
    never = set(TagRule.objects.filter(site=site, rule_type=TagRule.NEVER, is_active=True)
                .values_list('target_wp_id', flat=True))
    guessed = set(group.guesses.values_list('tag_wp_id', flat=True))
    skip = member_ids | mapped | never | guessed
    blocked = member_names | {n.casefold() for n in WPCategory.objects.filter(site=site).values_list('name', flat=True)}
    return [t for t in WPTag.objects.filter(site=site).order_by('-count', 'name')
            if t.wp_id not in skip and t.name.casefold() not in blocked]


GUESS_SCHEMA = {
    'type': 'object',
    'properties': {'tags': {'type': 'array', 'items': {
        'type': 'object',
        'properties': {'tag': {'type': 'string'}, 'district': {'type': 'string'}, 'reason': {'type': 'string'}},
        'required': ['tag', 'district', 'reason']}}},
    'required': ['tags'],
}
GUESS_PROMPT = """You are helping map the tags on dtraleigh.com, a blog about downtown Raleigh, North Carolina, to downtown districts.

The districts:
{districts}

For each tag below, decide whether it names one specific place in downtown Raleigh, such as a building, business, park, venue or development project, and if so which district it is in.
Answer "none" for a tag that is not a single place (a topic, a person, an event, an organization, a street that runs through several districts), for a place outside downtown, and whenever you are not sure.
Each tag is followed by the titles of a few of its posts. Copy each tag name exactly. Reply with JSON only.

Tags:
{tags}"""


def _titles(site, tags):
    titles = {}
    for tag in tags:
        titles[tag.wp_id] = list(WPPost.objects.filter(site=site, tags__wp_id=tag.wp_id, status='publish')
                                 .order_by('-date_gmt').values_list('title', flat=True)[:TITLES_PER_TAG])
    return titles


def guess_chunk(group, tags, *, complete=None, model=None):
    """Ask the model about up to GUESS_CHUNK tags and store a guess for each. Raises if Ollama fails."""
    if complete is None:
        from ai_lab_chatbot.mycroft.client import complete_chat as complete
    model = model or settings.DTR_TAGGER_MODEL
    members = list(group.members.all())
    names = {}
    for m in members:
        names[m.name.casefold()] = m
        current = WPTag.objects.filter(site=group.site, wp_id=m.tag_wp_id).first() if m.tag_wp_id else None
        if current:
            names[current.name.casefold()] = m
    titles = _titles(group.site, tags)
    lines = []
    for tag in tags:
        shown = '; '.join(f'"{t}"' for t in titles[tag.wp_id]) or 'no published posts'
        lines.append(f'- {tag.name} ({tag.count} posts): {shown}')
    prompt = GUESS_PROMPT.format(
        districts='\n'.join(f'- {m.name}: {m.description}' for m in members),
        tags='\n'.join(lines))
    raw = complete([{'role': 'user', 'content': prompt}], model=model, options={'temperature': 0},
                   format=GUESS_SCHEMA)
    try:
        answers = json.loads(raw).get('tags') or []
    except (ValueError, AttributeError):
        logger.warning('District guesses were not JSON: %.200s', raw)
        answers = []
    by_name = {}
    for answer in answers:
        if isinstance(answer, dict) and isinstance(answer.get('tag'), str):
            by_name[' '.join(answer['tag'].split()).casefold()] = answer
    made = []
    for tag in tags:
        answer = by_name.get(tag.name.casefold())
        district = str((answer or {}).get('district') or '').strip()
        member = names.get(' '.join(district.split()).casefold()) if district.casefold() != NONE else None
        reason = str((answer or {}).get('reason') or '')[:500] if answer else 'The model gave no answer for this tag.'
        guess, _ = GroupGuess.objects.update_or_create(
            group=group, tag_wp_id=tag.wp_id,
            defaults={'tag_name': tag.name, 'member': member, 'reason': reason, 'model': model,
                      'status': GroupGuess.GUESSED})
        made.append(guess)
    return made


def guess_districts(group, *, limit=None, chunks=None, complete=None, model=None, progress=None):
    """Guess districts for unmapped tags, GUESS_CHUNK at a time. Returns (guesses made, tags left).
    `chunks` caps the number of model calls (the web page runs one per request)."""
    made, calls = 0, 0
    while True:
        tags = mappable_tags(group)
        if limit is not None:
            tags = tags[:max(0, limit - made)]
        if not tags or (chunks is not None and calls >= chunks):
            break
        started = time.monotonic()
        made += len(guess_chunk(group, tags[:GUESS_CHUNK], complete=complete, model=model))
        calls += 1
        if progress:
            progress(made, len(mappable_tags(group)), time.monotonic() - started)
    return made, len(mappable_tags(group))


def confirm_guess(guess, member, *, user=None):
    """Make the Implies rule `tag => district` for a guess, or (member None) mark it as no district."""
    guess.decided_by_user_id = getattr(user, 'pk', None)
    guess.decided_by_username = getattr(user, 'username', '') or ''
    guess.decided_at = timezone.now()
    if member is None:
        if guess.rule_id:
            guess.rule.delete()
        guess.status, guess.rule = GroupGuess.DISMISSED, None
        guess.save()
        return None
    site = guess.group.site
    rule = guess.rule
    if rule is None:
        rule = TagRule(site=site, rule_type=TagRule.IMPLIES, source_wp_id=guess.tag_wp_id)
    rule.target_wp_id, rule.target_name, rule.is_active = member.tag_wp_id, member.name, True
    rule.notes = rule.notes or 'From the district mapping.'
    rule.save()
    guess.status, guess.rule = GroupGuess.CONFIRMED, rule
    guess.save()
    return rule


def reopen_guess(guess):
    """Back to "to confirm", removing the rule it made."""
    if guess.rule_id:
        guess.rule.delete()
    guess.status, guess.rule = GroupGuess.GUESSED, None
    guess.decided_at = None
    guess.save()
