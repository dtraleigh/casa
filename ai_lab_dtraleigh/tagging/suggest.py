"""Suggests tags for one post. Writes only to casa's database, never to WordPress.

1. Code finds: aliases, tag pages the post links to, and tag names it mentions.
2. The model picks from a list: the commonly used tags plus anything code found,
   the members of each tag group, and the post's current tags (for flags).
3. Code checks the answer: a name that isn't on the list is dropped, Implies
   rules are applied again, blocked tags and tags the post already has are
   removed, and group limits are enforced.

Each suggested tag keeps its source and reason. Which sources start selected is
PRESELECT, so it can change once the acceptance figures say which to trust.
"""
import json
import logging
import time
from dataclasses import dataclass, field

from django.conf import settings
from django.db import transaction

from ai_lab_dtraleigh.models import SuggestedTag, Suggestion
from ai_lab_dtraleigh.tagging.candidates import MentionIndex, PostText, candidate_tags
from ai_lab_dtraleigh.tagging.duplicates import normalize
from ai_lab_dtraleigh.tagging.prompts import PROMPT_VERSION, PROMPTS, SCHEMA
from ai_lab_dtraleigh.tagging.rules import RuleSet, TagRef

logger = logging.getLogger(__name__)

S = SuggestedTag
PRESELECT = {S.RULE: True, S.ALIAS: True, S.LINK: True, S.MODEL: True,
             S.MENTION: False, S.INFERRED: False, S.NEW: False}
PRECEDENCE = [S.RULE, S.ALIAS, S.LINK, S.MODEL, S.MENTION, S.INFERRED, S.NEW]   # when two sources agree
MAX_NEW_TAG_LENGTH = 60
EMPTY = {'tags': [], 'new_tags': [], 'groups': [], 'flags': []}

# The longest answer in the first full run on live was 11,794 characters, about 3,400 tokens. Without a cap, a model stuck
# repeating itself runs until the client's timeout (15 minutes); with it, it stops within two minutes or so.
MAX_ANSWER_TOKENS = 4096
# The first try is deterministic. If its answer isn't valid JSON (almost always a cut-off loop), try once more
# with a little randomness and a repeat penalty, which usually breaks the loop.
# What the model's "groups" and "flags" answers become. The first answer-key evaluation (2026-11-27) found the
# model's own district picks 6% right and its flags 1 in 12, so both are hidden: districts come only from the
# confirmed Implies rules, and current tags are never questioned. The prompt still asks for both, so turning
# either back on needs only `dtr_suggest --reapply`, not new model calls.
SHOW_INFERRED = False
SHOW_FLAGS = False

# An Implies rule fired only by a tag the model picked turns one model mistake into two wrong tags (a wrong
# "Fayetteville Street" pick also brings "Fayetteville Street District"). With this on, such a tag is still
# suggested but starts unselected ("held"); one fired by a tag the post has, or one found by a rule, alias or
# link, still starts selected. Score both ways with `dtr_eval --model-implies both`; changing it needs only
# `dtr_suggest --reapply`.
HOLD_MODEL_IMPLIED = True    # on since 2026-11-27: the eval gave 79% vs 77% precision, 55% vs 56% recall

ANSWER_OPTIONS = (
    {'temperature': 0, 'num_predict': MAX_ANSWER_TOKENS},
    {'temperature': 0.3, 'repeat_penalty': 1.15, 'num_predict': MAX_ANSWER_TOKENS},
)


class Engine:
    """The rules and the tag index, shared by every post in a run. Build one per run or request."""

    def __init__(self, site, *, use_rules=True, prompt_version=PROMPT_VERSION, hold_model_implied=None):
        self.site = site
        self.hold_model_implied = HOLD_MODEL_IMPLIED if hold_model_implied is None else hold_model_implied
        self.rules = RuleSet(site, use_rules=use_rules)
        self.prompt_version = prompt_version
        self.rules_hash = self.rules.rules_hash()
        self.prompt_hash = self.rules.prompt_hash(prompt_version)
        self._mentions = self._normalized = None

    @property
    def mentions(self):
        if self._mentions is None:
            self._mentions = MentionIndex(self.rules.tags.values())
        return self._mentions

    @property
    def normalized(self):
        """{normalized name: tag}, to recognize a "new" tag the model proposed that already exists."""
        if self._normalized is None:
            self._normalized = {}
            for tag in sorted(self.rules.tags.values(), key=lambda t: (-t.count, t.wp_id)):
                self._normalized.setdefault(normalize(tag.name), tag)
        return self._normalized


@dataclass
class Item:
    kind: str
    ref: TagRef
    source: str
    reasons: list = field(default_factory=list)
    group: object = None        # TagGroup
    held: bool = False          # implied only through a model pick, so it starts unselected

    @property
    def selected(self):
        return self.kind == S.ADD and PRESELECT[self.source] and not self.held


@dataclass
class PostContext:
    post: object
    text: PostText
    tag_ids: list
    current_names: list
    links: list         # [(ref, slug)]
    mentions: list      # [(ref, where)]
    aliases: list       # [(ref, rule, phrase)]
    candidates: list    # [WPTag]


def build_context(post, engine, *, tag_ids=None):
    rules = engine.rules
    if tag_ids is None:
        tag_ids = sorted(t.wp_id for t in post.tags.all())
    tag_ids = sorted(tag_ids)
    text = PostText(post)
    links = [(rules.tag_ref(rules.by_slug[slug]), slug) for slug in text.linked_slugs if slug in rules.by_slug]
    in_text = engine.mentions.in_text(text.searchable)
    in_files = engine.mentions.in_file_names(text.files)
    mentions = ([(rules.tag_ref(t), 'text') for t in in_text.values()]
                + [(rules.tag_ref(t), 'image file names') for i, t in in_files.items() if i not in in_text])
    aliases = rules.find_aliases(text.searchable)
    found = ({r.wp_id for r, _ in links} | {r.wp_id for r, _ in mentions}
             | {r.wp_id for r, _, _ in aliases if r.wp_id is not None})
    return PostContext(
        post=post, text=text, tag_ids=tag_ids,
        current_names=[rules.tags[i].name for i in tag_ids if i in rules.tags],
        links=links, mentions=mentions, aliases=aliases,
        candidates=candidate_tags(rules, include_ids=found, exclude_ids=tag_ids),
    )


def parse_output(raw):
    """The model's JSON, with each list cleaned up. Raises ValueError if it isn't a JSON object."""
    data = json.loads(raw)
    if not isinstance(data, dict):
        raise ValueError('not a JSON object')
    out = {}
    for key in EMPTY:
        entries = []
        for entry in data.get(key) or []:
            if isinstance(entry, str):
                entry = {'name': entry}
            if not isinstance(entry, dict) or not isinstance(entry.get('name'), str):
                continue
            entries.append({'name': ' '.join(entry['name'].split()), 'reason': str(entry.get('reason') or '')[:500],
                            'group': str(entry.get('group') or '')})
        out[key] = [e for e in entries if e['name']]
    return out


def combine(ctx, parsed, engine):
    """([Item], [dropped]) from what code found and what the model said."""
    rules = engine.rules
    have = {('id', i) for i in ctx.tag_ids}
    items, dropped = {}, []

    def add(ref, source, reason, kind=S.ADD):
        if ref is None:
            return
        group = rules.group_of(ref)
        if kind == S.ADD:
            if ref.key in have:
                return
            if rules.is_never(ref):
                if source in (S.MODEL, S.NEW, S.INFERRED):
                    dropped.append({'name': ref.name, 'why': 'never suggested'})
                return
            if group and source == S.MODEL:
                if not SHOW_INFERRED:
                    return                  # a district only comes from a confirmed rule
                source = S.INFERRED         # a group member chosen by the model is a guess
        item = items.get((kind, ref.key))
        if item is None:
            items[(kind, ref.key)] = Item(kind, ref, source, [reason] if reason else [],
                                          group.group if group else None)
        else:
            if PRECEDENCE.index(source) < PRECEDENCE.index(item.source):
                item.source = source
            if reason and reason not in item.reasons:
                item.reasons.append(reason)

    for ref, _, phrase in ctx.aliases:
        add(ref, S.ALIAS, f'The post says "{phrase}".')
    for ref, _ in ctx.links:
        add(ref, S.LINK, 'The post links to its tag page.')
    for ref, where in ctx.mentions:
        add(ref, S.MENTION, f'Named in the {where}.')

    offered = {t.name.casefold(): t for t in ctx.candidates}
    offered_normalized = {normalize(t.name): t for t in ctx.candidates}
    alias_targets = {phrase.casefold(): ref for _, phrase, ref, _ in rules.aliases}

    def offered_ref(name):
        """A name from the model's list, or None: anything else is dropped, so it can't invent look-alikes."""
        tag = offered.get(name.casefold()) or offered_normalized.get(normalize(name))
        if tag:
            return rules.tag_ref(tag)
        if name.casefold() in alias_targets:
            return alias_targets[name.casefold()]
        _, member = rules.member_for(name)
        return member.ref if member else None

    current = {rules.tags[i].name.casefold(): rules.tag_ref(rules.tags[i]) for i in ctx.tag_ids if i in rules.tags}
    for entry in parsed['tags']:
        if entry['name'].casefold() in current:
            continue                                    # the post already has it
        ref = offered_ref(entry['name'])
        if ref is None:
            dropped.append({'name': entry['name'], 'why': 'not on the list'})
        else:
            add(ref, S.MODEL, entry['reason'])

    for entry in parsed['new_tags']:
        name = entry['name'].strip(' .,;:"\'')
        existing = offered_ref(name)
        if existing is None:
            tag = rules.by_name.get(name.casefold()) or engine.normalized.get(normalize(name))
            existing = rules.tag_ref(tag) if tag else None
        if existing is not None:
            add(existing, S.MODEL, entry['reason'])     # it already exists, so it isn't new
        elif not name or len(name) > MAX_NEW_TAG_LENGTH:
            dropped.append({'name': entry['name'], 'why': 'not a usable tag name'})
        else:
            add(TagRef(None, name), S.NEW, entry['reason'])

    for entry in parsed['groups'] if SHOW_INFERRED else ():
        _, member = rules.member_for(entry['name'])
        if member is None:
            dropped.append({'name': entry['name'], 'why': 'not a member of any tag group'})
        else:
            add(member.ref, S.INFERRED, entry['reason'])

    for entry in parsed['flags'] if SHOW_FLAGS else ():
        ref = current.get(entry['name'].casefold())
        if ref is None:
            dropped.append({'name': entry['name'], 'why': "flagged, but not one of the post's tags"})
        else:
            add(ref, S.MODEL, entry['reason'], kind=S.FLAG)

    # Implies rules fire on the post's tags and on everything that starts selected.
    triggers = list(current.values()) + [it.ref for it in items.values() if it.selected]
    if engine.hold_model_implied:
        # What the rules reach without the model's picks; anything else they reach is held.
        sure = list(current.values()) + [it.ref for it in items.values() if it.selected and it.source != S.MODEL]
        reached_without_model = {ref.key for ref, _, _ in rules.implied(sure)}
        already_selected = {key for (kind, key), it in items.items() if kind == S.ADD and it.selected}
    for ref, because, _ in rules.implied(triggers):
        add(ref, S.RULE, f'{because.name} implies {ref.name}.')
        item = items.get((S.ADD, ref.key))
        if (engine.hold_model_implied and item is not None and ref.key not in reached_without_model
                and ref.key not in already_selected):
            item.held = True
            item.reasons.append('Only the model picked the tag behind this rule, so it starts unselected.')

    for group in rules.groups:
        limit = group.group.max_per_post
        if not limit:
            continue
        keys = group.keys
        room = max(0, limit - sum(1 for i in ctx.tag_ids if ('id', i) in keys))
        picks = sorted((it for it in items.values() if it.kind == S.ADD and it.ref.key in keys),
                       key=lambda it: PRECEDENCE.index(it.source))
        for it in picks[room:]:
            del items[(it.kind, it.ref.key)]
            dropped.append({'name': it.ref.name, 'why': f'over the limit of {limit} for {group.group.name}'})

    ordered = sorted(items.values(), key=lambda it: (it.kind != S.ADD, not it.selected,
                                                     PRECEDENCE.index(it.source), it.ref.name.casefold()))
    return ordered, dropped


@dataclass
class Result:
    items: list
    dropped: list
    prompt: str
    raw_output: str
    error: str
    duration_ms: int
    model: str
    prompt_version: str
    rules_hash: str
    prompt_hash: str
    content_hash: str
    tag_ids: list

    @property
    def added(self):
        return [it for it in self.items if it.kind == S.ADD]

    @property
    def preselected(self):
        return [it for it in self.items if it.selected]


def suggest(post, engine, *, model=None, complete=None, tag_ids=None, use_model=True):
    """Run the pipeline for one post and return a Result. Saves nothing."""
    ctx = build_context(post, engine, tag_ids=tag_ids)
    messages = PROMPTS[engine.prompt_version](ctx, engine.rules)
    model = model or settings.DTR_TAGGER_MODEL
    raw, error, parsed = '', '', EMPTY
    started = time.monotonic()
    if use_model:
        if complete is None:
            from ai_lab_chatbot.mycroft.client import complete_chat as complete
        for attempt, options in enumerate(ANSWER_OPTIONS, start=1):
            error = ''
            try:
                raw = complete(messages, model=model, options=options, format=SCHEMA)
            except Exception as exc:    # Ollama down, model not installed, timeout: report it, don't crash a run
                error = f'The model call failed: {type(exc).__name__}: {exc}'
                logger.warning('%s post %s: %s', post.site.key, post.wp_id, error)
                break               # retrying won't help a connection problem, and a timeout already cost minutes
            try:
                parsed = parse_output(raw)
                break
            except ValueError as exc:
                # Usually a looping answer cut off at MAX_ANSWER_TOKENS; the next attempt varies it a little.
                error = f"The model's reply wasn't the JSON asked for ({exc}), after {attempt} attempt(s)."
                logger.warning('%s post %s: %s %.200s', post.site.key, post.wp_id, error, raw)
    items, dropped = combine(ctx, parsed, engine)
    return Result(
        items=items, dropped=dropped, prompt=messages[-1]['content'], raw_output=raw, error=error,
        duration_ms=int((time.monotonic() - started) * 1000), model=model if use_model else '',
        prompt_version=engine.prompt_version, rules_hash=engine.rules_hash, prompt_hash=engine.prompt_hash,
        content_hash=post.content_hash, tag_ids=ctx.tag_ids,
    )


def _tag_rows(suggestion, items):
    return [SuggestedTag(suggestion=suggestion, kind=it.kind, tag_wp_id=it.ref.wp_id, name=it.ref.name[:200],
                         source=it.source, reason=' '.join(it.reasons), group=it.group, selected=it.selected,
                         order=n) for n, it in enumerate(items)]


def save(result, post, *, user=None):
    """Store a Result as the post's current suggestion."""
    with transaction.atomic(using='ai_lab'):
        Suggestion.objects.filter(post=post, is_current=True).update(is_current=False)
        suggestion = Suggestion.objects.create(
            post=post, status=Suggestion.ERROR if result.error else Suggestion.SUGGESTED,
            model=result.model, prompt_version=result.prompt_version, content_hash=result.content_hash,
            post_tag_ids=result.tag_ids, rules_hash=result.rules_hash, prompt_hash=result.prompt_hash,
            prompt=result.prompt, raw_output=result.raw_output, dropped=result.dropped, error=result.error,
            duration_ms=result.duration_ms, user_id=getattr(user, 'pk', None),
            username=getattr(user, 'username', '') or '',
        )
        SuggestedTag.objects.bulk_create(_tag_rows(suggestion, result.items))
    return suggestion


def generate(post, *, engine=None, user=None, model=None, complete=None):
    """Suggest tags for a post and store them. Returns the new Suggestion."""
    engine = engine or Engine(post.site)
    return save(suggest(post, engine, model=model, complete=complete), post, user=user)


def reapply(suggestion, engine):
    """Recalculate a suggestion with the current rules and the post's current tags, keeping the model's answer.
    No model call, so it takes milliseconds."""
    post = suggestion.post
    ctx = build_context(post, engine)
    try:
        parsed = parse_output(suggestion.raw_output) if suggestion.raw_output else EMPTY
    except ValueError:
        parsed = EMPTY
    items, dropped = combine(ctx, parsed, engine)
    with transaction.atomic(using='ai_lab'):
        suggestion.tags.all().delete()
        SuggestedTag.objects.bulk_create(_tag_rows(suggestion, items))
        suggestion.rules_hash, suggestion.post_tag_ids, suggestion.dropped = engine.rules_hash, ctx.tag_ids, dropped
        suggestion.save(update_fields=['rules_hash', 'post_tag_ids', 'dropped', 'updated_at'])
    return suggestion


def reapply_site(site, *, engine=None, everything=False):
    """Re-apply the rules to the site's current suggestions whose rules or tags have changed
    (every one, with everything=True). Returns how many were updated."""
    engine = engine or Engine(site)
    suggestions = (Suggestion.objects.filter(post__site=site, is_current=True)
                   .select_related('post', 'post__site').prefetch_related('post__tags', 'post__categories'))
    n = 0
    with transaction.atomic(using='ai_lab'):       # one commit for the lot, which is far quicker than one each
        for suggestion in suggestions:
            reasons = stale_reasons(suggestion, engine)
            if everything or 'rules changed' in reasons or 'tags changed' in reasons:
                reapply(suggestion, engine)
                n += 1
    return n


def stale_reasons(suggestion, engine, *, tag_ids=None):
    """Why a suggestion is out of date, as short phrases. Empty if it's current.
    "post edited" and "prompt changed" need regenerating; the others only "Re-apply rules"."""
    post = suggestion.post
    if tag_ids is None:
        tag_ids = sorted(t.wp_id for t in post.tags.all())
    reasons = []
    if suggestion.content_hash != post.content_hash:
        reasons.append('post edited')
    if suggestion.status == Suggestion.SUGGESTED and (
            suggestion.prompt_hash != engine.prompt_hash or suggestion.prompt_version != engine.prompt_version):
        reasons.append('prompt changed')
    if suggestion.rules_hash != engine.rules_hash:
        reasons.append('rules changed')
    if sorted(tag_ids) != sorted(suggestion.post_tag_ids or []):
        reasons.append('tags changed')
    return reasons


NEEDS_REGENERATING = {'post edited', 'prompt changed'}
