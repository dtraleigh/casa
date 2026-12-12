"""Phase 4: what you decide about the suggestions, post by post, for a group at once, and for new tags.
Writes only to casa's database. Apply tags (tagging/enrich.py) writes approved posts to WordPress.

A post's decisions live in its Review, keyed like TagRef.key: an existing tag by its WordPress ID, a tag
that doesn't exist yet by its name. Regenerating or re-applying replaces a suggestion's tag rows but not
the review, so decisions survive both.

Whether a suggested tag ends up on the post, by the first of these that applies:

1. a new tag rejected in the New tags inbox: never;
2. the post is skipped: no;
3. you added it to this post (on the Review page, or for its group): yes;
4. you turned it down for this post: no;
5. a new tag approved or merged in the inbox: yes, on every post it was proposed for that isn't
   applied yet (applying records what it added as your own choice, so a later decision can't change it);
6. the post is approved (or applied): no, so only what you checked gets written. A suggestion that
   arrives after you approved waits for you ("new since you approved");
7. otherwise, as it started: selected or not, by its source (suggest.PRESELECT).

A new tag's name stops being new once a tag with that name exists (Apply tags created it, or it was made
in WordPress): it is then that tag, and needs no decision.
"""
from collections import Counter, defaultdict
from dataclasses import dataclass, field

from django.db import transaction
from django.db.models import Exists, OuterRef, Prefetch, Q
from django.utils import timezone

from ai_lab_dtraleigh.models import NewTag, Review, SuggestedTag, Suggestion, WPCategory, WPPost, WPTag
from ai_lab_dtraleigh.tagging.duplicates import normalize
from ai_lab_dtraleigh.tagging.rules import RuleSet, TagRef
from ai_lab_dtraleigh.tagging.suggest import MAX_NEW_TAG_LENGTH, PRECEDENCE, PRESELECT, Engine, stale_reasons

S = SuggestedTag
YOU = 'you'                     # the source of a tag you added yourself
SOURCE_LABELS = {**dict(S.SOURCE_CHOICES), YOU: 'You added it'}
CLOSED = (Review.SKIPPED, Review.APPLIED)       # posts a new-tag decision can no longer reach

# A group's choice for one suggestion
ALL, WHERE_SUGGESTED, REJECT = 'all', 'suggested', 'reject'
GROUP_CHOICES = [('', 'Leave as is'), (ALL, 'Add to every post'), (WHERE_SUGGESTED, 'Add where suggested'),
                 (REJECT, 'Reject for all')]


# -- tag entries ----------------------------------------------------------------------

def entry(ref):
    return {'id': ref.wp_id, 'name': ref.name}


def entry_ref(data):
    return TagRef(data.get('id'), data.get('name') or '')


def key_string(ref):
    """How a page names a tag: "id:12" for an existing tag, "new:Food Hall" for one that doesn't exist yet."""
    return f'id:{ref.wp_id}' if ref.wp_id is not None else f'new:{ref.name}'


def clean_name(name):
    return ' '.join((name or '').split()).strip(' .,;:"\'')


def review_of(post):
    try:
        return post.review
    except Review.DoesNotExist:
        return None


def current_suggestion(post):
    cached = getattr(post, 'current_suggestions', None)
    if cached is not None:
        return cached[0] if cached else None
    return post.suggestions.filter(is_current=True).prefetch_related('tags').first()


# -- the new-tag inbox ------------------------------------------------------------------

class Inbox:
    """A site's new-tag decisions, and the new names its rules and districts already plan.

    A planned name (an Implies target or a district whose tag doesn't exist yet) needs no inbox decision:
    you made it when you wrote the rule. Change the rule or the district to change it.
    """

    def __init__(self, site, rules=None):
        self.site = site
        self.rules = rules or RuleSet(site)
        self.decisions = {n.key: n for n in NewTag.objects.filter(site=site)}
        self.planned = {}           # normalized name -> name
        for targets in self.rules.implies.values():
            for ref, _ in targets:
                self._plan(ref)
        for _, _, ref, _ in self.rules.aliases:
            self._plan(ref)
        for group in self.rules.groups:
            for member in group.members:
                self._plan(member.ref)
        self._normalized = None
        self._sources = None

    def _plan(self, ref):
        if ref.is_new:
            self.planned.setdefault(normalize(ref.name), ref.name)

    def existing(self, name):
        """The existing tag a name means (matched the way duplicates are), or None."""
        tag = self.rules.by_name.get(name.casefold())
        if tag is None:
            if self._normalized is None:
                self._normalized = {}
                for t in sorted(self.rules.tags.values(), key=lambda t: (-t.count, t.wp_id)):
                    self._normalized.setdefault(normalize(t.name), t)
            tag = self._normalized.get(normalize(name))
        return tag

    def ref_for_name(self, name):
        """A typed name as a TagRef: an existing tag if one matches, else a new one. None if it can't be a tag."""
        name = clean_name(name)
        if not name or len(name) > MAX_NEW_TAG_LENGTH:
            return None
        tag = self.existing(name)
        if tag is not None:
            return TagRef(tag.wp_id, tag.name)
        return TagRef(None, self.planned.get(normalize(name), name))

    def is_planned(self, ref):
        return ref.is_new and normalize(ref.name) in self.planned

    def made_since(self, ref):
        """The tag a new name has become since it was suggested (created by Apply tags or in WordPress), or None."""
        return self.rules.by_name.get(ref.name.casefold()) if ref.is_new else None

    def decision(self, ref):
        """The NewTag deciding a new tag, or None: an existing tag, a planned one, or not decided yet."""
        if not ref.is_new or self.is_planned(ref):
            return None
        return self.decisions.get(normalize(ref.name))

    def says_yes(self, ref):
        d = self.decision(ref)
        return d is not None and d.status in (NewTag.APPROVED, NewTag.MERGED)

    def resolve(self, ref):
        """What `ref` becomes: itself, the inbox's new name or the tag it was merged into, or None if rejected.
        A new name that a tag now has becomes that tag."""
        d = self.decision(ref)
        if d is not None and d.status == NewTag.REJECTED:
            return None
        if d is not None and d.status == NewTag.MERGED:
            return self.rules.ref(d.merge_wp_id, d.merge_name)
        if not ref.is_new:
            return ref
        name = (d.final_name or ref.name) if d is not None else ref.name
        tag = self.rules.by_name.get(name.casefold())       # created since
        return TagRef(tag.wp_id, tag.name) if tag else TagRef(None, name)

    def state(self, ref):
        """'' for an existing tag; otherwise planned, proposed (not decided), approved, renamed, merged or rejected."""
        if not ref.is_new:
            return ''
        if self.is_planned(ref):
            return 'planned'
        d = self.decision(ref)
        if d is None:
            return '' if self.made_since(ref) else 'proposed'
        if d.status == NewTag.APPROVED and (d.final_name or d.name).casefold() != ref.name.casefold():
            return 'renamed'
        return d.status

    def implied_by(self, tag):
        """The Implies rules behind a rule suggestion (a SuggestedTag), as "A implies B", from its reason."""
        if tag.source != S.RULE:
            return []
        if self._sources is None:
            self._sources = defaultdict(list)       # target key -> source names
            for source_id, targets in self.rules.implies.items():
                for target, _ in targets:
                    self._sources[target.key].append(self.rules.tags[source_id].name)
        ref = TagRef(tag.tag_wp_id, tag.name)
        return sorted(f'{source} implies {tag.name}' for source in self._sources.get(ref.key, ())
                      if f'{source} implies {tag.name}.' in tag.reason)


# -- one post's row ---------------------------------------------------------------------

def _state(key, shown, status, add, reject, inbox_yes, starts_selected):
    """(on, decided) for one tag, by the rules in the module docstring."""
    if shown is None:
        return False, True
    if status == Review.SKIPPED:
        return False, True
    if key in add:
        return True, True
    if key in reject:
        return False, True
    if inbox_yes and status != Review.APPLIED:
        return True, True
    if status in (Review.APPROVED, Review.APPLIED):
        return False, False
    return starts_selected, False


@dataclass
class Chip:
    ref: TagRef             # the tag as suggested: decisions are keyed by it
    shown: TagRef | None    # what it becomes after the inbox; None if rejected there
    source: str
    reason: str
    start_on: bool          # how it starts on this post before your decisions: by its source, or the inbox
    on: bool
    decided: bool           # decided by you or the inbox, not just how it started
    yours: bool             # decided by you, on this post or for its group
    new_state: str          # Inbox.state
    suggested: bool = True  # False for a tag you added yourself
    also: list = field(default_factory=list)    # other suggestions that end up as this same tag

    @property
    def key(self):
        return key_string(self.ref)

    @property
    def disabled(self):
        return self.shown is None

    @property
    def name(self):
        return (self.shown or self.ref).name

    @property
    def is_new(self):
        return (self.shown or self.ref).wp_id is None

    @property
    def title(self):
        parts = [SOURCE_LABELS.get(self.source, self.source) + (f': {self.reason}' if self.reason else '.')]
        notes = {
            'proposed': 'A new tag: it waits for a decision in New tags.',
            'planned': 'A new tag that a rule or a district plans.',
            'approved': 'A new tag, approved in New tags.',
            'renamed': f'Proposed as "{self.ref.name}"; renamed in New tags.',
            'merged': f'Proposed as "{self.ref.name}"; merged into this tag in New tags.',
            'rejected': 'Rejected in New tags, so it is never added.',
        }
        if self.new_state in notes:
            parts.append(notes[self.new_state])
        return ' '.join(parts)


@dataclass
class ExistingTag:
    tag: object             # WPTag
    removed: bool
    flag: object = None     # SuggestedTag(kind=FLAG), when the model questions it


@dataclass
class Row:
    post: object
    suggestion: object
    review: object
    chips: list
    existing: list
    stale: list = field(default_factory=list)

    @property
    def status(self):
        """open, approved, skipped, applied, none (no suggestion yet) or error."""
        if self.review is not None and self.review.status != Review.OPEN:
            return self.review.status
        if self.suggestion is None:
            return 'none'
        if self.suggestion.status == Suggestion.ERROR:
            return 'error'
        return Review.OPEN

    @property
    def is_finished(self):
        return self.status in Review.FINISHED

    @property
    def adds(self):
        """The tags this post would get, after the inbox."""
        seen, out = set(), []
        for chip in self.chips:
            if chip.on and chip.shown.key not in seen:
                seen.add(chip.shown.key)
                out.append(chip.shown)
        return out

    @property
    def removes(self):
        if self.status == Review.SKIPPED:
            return []
        return [e.tag for e in self.existing if e.removed]

    @property
    def pending_new(self):
        """Selected new tags still waiting for a decision in New tags."""
        return [c for c in self.chips if c.on and c.new_state == 'proposed']

    @property
    def new_since(self):
        """Suggestions that would start selected but came after you approved, so they aren't added."""
        if self.status not in (Review.APPROVED, Review.APPLIED):
            return []
        return [c for c in self.chips if c.start_on and not c.decided]

    @property
    def yours(self):
        return sum(1 for c in self.chips if c.yours)

    @property
    def needs_regenerating(self):
        return bool({'post edited', 'prompt changed'} & set(self.stale))


def build_row(post, suggestion, review, inbox, *, stale=()):
    """A post's suggestion and your decisions on it, as the Review page shows them."""
    have = {t.wp_id for t in post.tags.all()}
    status = review.status if review is not None else Review.OPEN
    add = {entry_ref(e).key: entry_ref(e) for e in review.add} if review is not None else {}
    reject = {entry_ref(e).key for e in review.reject} if review is not None else set()
    remove = {e.get('id') for e in review.remove} if review is not None else set()
    items = list(suggestion.tags.all()) if suggestion is not None else []
    chips, seen, by_shown = [], set(), {}

    def chip(ref, source, reason, starts_selected, suggested=True):
        if not ref.name or ref.key in seen:
            return
        seen.add(ref.key)
        shown = inbox.resolve(ref)
        if shown is not None and shown.wp_id is not None and shown.wp_id in have:
            return                                  # the post has it already
        inbox_yes = inbox.says_yes(ref)
        on, decided = _state(ref.key, shown, status, add, reject, inbox_yes, starts_selected)
        same = by_shown.get(shown.key) if shown is not None else None
        if same is not None:
            # Two suggestions that end up as one tag (a new tag merged into one also suggested): show it once.
            same.on, same.decided = same.on or on, same.decided or decided
            same.also.append(ref)
            return
        made = Chip(ref=ref, shown=shown, source=source, reason=reason,
                    start_on=shown is not None and (inbox_yes or starts_selected), on=on, decided=decided,
                    yours=ref.key in add or ref.key in reject, new_state=inbox.state(ref), suggested=suggested)
        chips.append(made)
        if shown is not None:
            by_shown[shown.key] = made

    for t in items:
        if t.kind == S.ADD:
            chip(TagRef(t.tag_wp_id, t.name), t.source, t.reason, t.selected)
    for ref in add.values():
        chip(ref, YOU, '', False, suggested=False)
    flags = {t.tag_wp_id: t for t in items if t.kind == S.FLAG}
    existing = [ExistingTag(t, t.wp_id in remove, flags.get(t.wp_id))
                for t in sorted(post.tags.all(), key=lambda t: t.name.casefold())]
    return Row(post=post, suggestion=suggestion, review=review, chips=chips, existing=existing, stale=list(stale))


def with_row_data(posts):
    """Prefetch what build_row reads, for a queryset of posts."""
    return posts.select_related('site', 'review', 'golden').prefetch_related(
        Prefetch('tags', queryset=WPTag.objects.order_by('name')),
        Prefetch('categories', queryset=WPCategory.objects.order_by('name')),
        Prefetch('suggestions', queryset=Suggestion.objects.filter(is_current=True).prefetch_related('tags'),
                 to_attr='current_suggestions'),
    )


def build_rows(posts, engine, inbox):
    """Rows for posts loaded through with_row_data."""
    rows = []
    for post in posts:
        suggestion = current_suggestion(post)
        stale = (stale_reasons(suggestion, engine, tag_ids=[t.wp_id for t in post.tags.all()])
                 if suggestion is not None else [])
        rows.append(build_row(post, suggestion, review_of(post), inbox, stale=stale))
    return rows


def row_for(post, engine, inbox):
    post = with_row_data(WPPost.objects.filter(pk=post.pk)).get()
    return build_rows([post], engine, inbox)[0]


# -- deciding -----------------------------------------------------------------------------

def _stamp(review, user):
    review.decided_by_user_id = getattr(user, 'pk', None)
    review.decided_by_username = getattr(user, 'username', '') or ''
    review.decided_at = timezone.now()


def offered(suggestion, inbox):
    """What a suggestion offered, as the Stats page counts it: each tag, its source, whether it started
    selected, and the Implies rules behind it. Saved with the decision, because re-applying replaces the rows."""
    if suggestion is None:
        return []
    return [{'id': t.tag_wp_id, 'name': t.name, 'source': t.source, 'selected': t.selected,
             'implies': inbox.implied_by(t)}
            for t in suggestion.tags.all() if t.kind == S.ADD]


def _finish(review, status, post, suggestion, inbox, user):
    review.status = status
    review.suggestion = suggestion
    review.base_tag_ids = sorted(t.wp_id for t in post.tags.all())
    review.offered = offered(suggestion, inbox)
    _stamp(review, user)


def parse_key(value, inbox):
    """A chip's key string back to a TagRef, or None if it isn't one of this site's tags or a usable name."""
    kind, _, rest = str(value).partition(':')
    if kind == 'id' and rest.isdigit():
        tag = inbox.rules.tags.get(int(rest))
        return TagRef(tag.wp_id, tag.name) if tag else None
    if kind == 'new':
        name = clean_name(rest)
        return TagRef(None, name) if name and len(name) <= MAX_NEW_TAG_LENGTH else None
    return None


def _merge_decisions(row, on_refs, off_refs, previous_reject):
    """(add, reject) dicts keyed by TagRef.key. A tag left off is recorded as turned down only if it would have
    started selected, or you'd turned it down before; one that simply stayed unselected stays undecided, so a
    later "approve" in New tags can still reach it."""
    have = {e.tag.wp_id for e in row.existing}
    start_on = {c.ref.key for c in row.chips if c.start_on}
    chips = {c.ref.key: c for c in row.chips}
    add, reject = {}, {}
    for ref in on_refs:
        if ref is not None and (ref.wp_id is None or ref.wp_id not in have):
            add.setdefault(ref.key, ref)
    for ref in off_refs:
        if ref is None or ref.key in add:
            continue
        if ref.key in start_on or ref.key in previous_reject:
            reject.setdefault(ref.key, ref)
        for other in chips[ref.key].also if ref.key in chips else ():
            reject.setdefault(other.key, other)     # or the inbox would bring the chip back on
    return add, reject


def decide(post, status, *, on=(), off=(), names=(), remove=(), user=None, inbox=None):
    """Record a decision made on the Review page, and return the Review.

    on / off: the key strings of the chips shown selected and not; names: what was typed in the add-tag box;
    remove: WordPress IDs of current tags to take off. Reopening keeps the decisions, so nothing is lost.
    """
    inbox = inbox or Inbox(post.site)
    review = review_of(post) or Review(post=post)
    if status == Review.OPEN:
        review.status = Review.OPEN
        _stamp(review, user)
        review.save()
        return review
    suggestion = current_suggestion(post)
    row = build_row(post, suggestion, review if review.pk else None, inbox)
    on_refs = [parse_key(k, inbox) for k in on] + [inbox.ref_for_name(n) for n in names]
    add, reject = _merge_decisions(row, on_refs, [parse_key(k, inbox) for k in off],
                                   {entry_ref(e).key for e in review.reject})
    tags = {t.wp_id: t for t in post.tags.all()}
    review.add = [entry(r) for r in add.values()]
    review.reject = [entry(r) for r in reject.values()]
    review.remove = [{'id': i, 'name': tags[i].name} for i in sorted(set(remove)) if i in tags]
    _finish(review, status, post, suggestion, inbox, user)
    review.save()
    return review


def approve_as_shown(row, inbox, *, user=None, status=Review.APPROVED, also=()):
    """Approve (or skip) a post exactly as its row shows now: what's selected is added, and so are the chips in
    `also` (approve_all's "where suggested")."""
    review = row.review or Review(post=row.post)
    on = [c for c in row.chips if c.on] + [c for c in also if not c.on]
    keys = {c.key for c in on}
    add, reject = _merge_decisions(row, [c.ref for c in on],
                                   [c.ref for c in row.chips if c.key not in keys and not c.disabled],
                                   {entry_ref(e).key for e in review.reject})
    review.add = [entry(r) for r in add.values()]
    review.reject = [entry(r) for r in reject.values()]
    review.remove = [{'id': e.tag.wp_id, 'name': e.tag.name} for e in row.existing if e.removed]
    _finish(review, status, row.post, row.suggestion, inbox, user)
    review.save()
    return review


# -- posts waiting for review, and groups of them -----------------------------------------

def to_review(posts):
    """The posts waiting for review: with a current suggestion, and no decision yet or one still open."""
    current = Suggestion.objects.filter(post=OuterRef('pk'), is_current=True)
    return posts.filter(Exists(current)).filter(Q(review__isnull=True) | Q(review__status=Review.OPEN))


def same_key(tag_ids):
    return '-'.join(str(i) for i in sorted(tag_ids)) or 'none'


def parse_same(value):
    """A same_key back to sorted tag IDs, or None if it isn't one."""
    if value == 'none':
        return ()
    parts = (value or '').split('-')
    if not value or not all(p.isdigit() for p in parts):
        return None
    return tuple(sorted(int(p) for p in parts))


def tag_sets(site, post_ids=None):
    """{post pk: sorted tuple of its tag IDs} for the site's posts (or just post_ids)."""
    sets = defaultdict(list)
    for post_id, wp_id in (WPPost.tags.through.objects.filter(wppost__site=site)
                           .values_list('wppost_id', 'wptag__wp_id')):
        sets[post_id].append(wp_id)
    ids = post_ids if post_ids is not None else WPPost.objects.filter(site=site).values_list('pk', flat=True)
    return {pk: tuple(sorted(sets.get(pk, ()))) for pk in ids}


@dataclass
class Line:
    """One suggestion across a group of posts."""
    key: str
    chip: Chip
    suggested: int = 0          # posts it was suggested for
    start_on: int = 0           # ... where it starts selected
    on: int = 0                 # posts it would be added to now
    added: int = 0              # your decisions
    rejected: int = 0
    sources: Counter = field(default_factory=Counter)
    reasons: list = field(default_factory=list)

    @property
    def source_summary(self):
        return ', '.join(f'{SOURCE_LABELS.get(s, s).lower()} {n}' for s, n in self.sources.most_common())


def group_lines(rows):
    """Every suggestion made for a group's posts, most common first. Tags rejected in New tags are left out."""
    lines = {}
    for row in rows:
        for chip in row.chips:
            if chip.disabled:
                continue
            line = lines.get(chip.key)
            if line is None:
                line = lines[chip.key] = Line(chip.key, chip)
            if chip.suggested:
                line.suggested += 1
                line.start_on += chip.start_on
                line.sources[chip.source] += 1
                if chip.reason and chip.reason not in line.reasons and len(line.reasons) < 3:
                    line.reasons.append(chip.reason)
            line.on += chip.on
            if chip.yours:
                line.added += chip.on
                line.rejected += not chip.on
    return sorted(lines.values(), key=lambda line: (-line.suggested, -line.on, line.chip.name.casefold()))


def decide_group(rows, choices, *, approve=False, user=None, inbox):
    """Apply a group's choices, {key string: ALL | WHERE_SUGGESTED | REJECT}, to each of its posts.

    With approve, each post is then approved as it shows: anything you didn't choose for keeps how it
    started. Returns the number of posts saved."""
    refs = {}
    for row in rows:
        for chip in row.chips:
            refs.setdefault(chip.key, chip.ref)
    saved = 0
    with transaction.atomic(using='ai_lab'):
        for row in rows:
            review = row.review or Review(post=row.post)
            add = {entry_ref(e).key: entry_ref(e) for e in review.add}
            reject = {entry_ref(e).key: entry_ref(e) for e in review.reject}
            chips = {c.key: c for c in row.chips}
            have = {e.tag.wp_id for e in row.existing}
            for key, choice in choices.items():
                ref = refs.get(key)
                if ref is None:
                    continue
                chip = chips.get(key)
                if choice == ALL or (choice == WHERE_SUGGESTED and chip is not None and chip.suggested):
                    shown = inbox.resolve(ref)
                    if shown is None or (shown.wp_id is not None and shown.wp_id in have):
                        continue
                    add[ref.key] = ref
                    reject.pop(ref.key, None)
                elif choice == REJECT and chip is not None:
                    reject[ref.key] = ref
                    add.pop(ref.key, None)
            review.add = [entry(r) for r in add.values()]
            review.reject = [entry(r) for r in reject.values()]
            if approve:
                approve_as_shown(build_row(row.post, row.suggestion, review, inbox), inbox, user=user)
            else:
                if review.pk is None:
                    review.status = Review.OPEN
                _stamp(review, user)
                review.save()
            saved += 1
    return saved


# -- every waiting post at once (dtr_approve) ------------------------------------------------

def undecided(row):
    """A waiting post's suggestions that don't start selected and that neither you nor New tags decided:
    what "Add where suggested" adds on top of what the post shows."""
    return [c for c in row.chips if c.suggested and not c.on and not c.decided and not c.disabled]


@dataclass
class BulkApproval:
    """What approving every post waiting for review adds, or would add."""
    where_suggested: bool
    posts: int = 0                                          # approved, or would be
    errors: int = 0                                         # left alone: their suggestion failed
    as_shown: Counter = field(default_factory=Counter)      # {source: tags} selected as each post shows now
    extra: Counter = field(default_factory=Counter)         # {source: tags} "where suggested" adds on top
    nothing: int = 0                                        # posts that get no tag and lose none
    waiting: Counter = field(default_factory=Counter)       # {new tag name: posts}, undecided in New tags
    waiting_posts: int = 0                                  # posts Apply tags holds back for those
    stale: Counter = field(default_factory=Counter)         # {reason: posts}, approved all the same


def approve_all(site, *, where_suggested=False, user=None, commit=False, engine=None, inbox=None):
    """Approve every post waiting for review, each as it shows now, like "Save and approve" on a group page.

    With where_suggested, every suggestion nobody has decided is added too, as "Add where suggested" for every
    line would. Decisions you made on a post stay. Posts whose suggestion failed are left alone. Without
    commit, nothing is saved: it only counts. All or nothing: one transaction."""
    engine = engine or Engine(site)
    inbox = inbox or Inbox(site, engine.rules)
    result = BulkApproval(where_suggested=where_suggested)
    posts = with_row_data(to_review(WPPost.objects.filter(site=site)).order_by('pk'))
    with transaction.atomic(using='ai_lab'):
        for row in build_rows(posts, engine, inbox):
            if row.status == 'error':
                result.errors += 1
                continue
            extra = undecided(row)
            picked = [c for c in row.chips if c.on] + (extra if where_suggested else [])
            pending = {c.name for c in picked if c.new_state == 'proposed'}
            result.posts += 1
            result.as_shown.update(c.source for c in row.chips if c.on)
            result.extra.update(c.source for c in extra)
            result.nothing += not picked and not row.removes
            result.waiting.update(pending)
            result.waiting_posts += bool(pending)
            result.stale.update(row.stale)
            if commit:
                approve_as_shown(row, inbox, user=user, also=extra if where_suggested else ())
    return result


# -- the inbox's list ---------------------------------------------------------------------

@dataclass
class Proposal:
    key: str                    # the normalized name
    names: dict = field(default_factory=lambda: defaultdict(set))      # each spelling -> the posts proposing it
    posts: set = field(default_factory=set)
    by_model: set = field(default_factory=set)
    by_you: set = field(default_factory=set)
    reasons: list = field(default_factory=list)
    decision: object = None     # NewTag
    planned: str = ''           # the planned name, for a tag a rule or district plans

    def _spellings(self):
        return sorted(self.names, key=lambda n: (-len(self.names[n]), n.casefold(), n))

    @property
    def name(self):
        """The planned name, or the spelling proposed for the most posts."""
        return self.planned or self._spellings()[0]

    @property
    def variants(self):
        return [n for n in self._spellings() if n != self.name]


def proposals(site, inbox):
    """Every new tag name proposed for a post that isn't skipped or applied, merged by normalized name.
    Returns (to decide or decided, planned by rules), each most-proposed first."""
    closed = Review.objects.filter(post__site=site, status__in=CLOSED).values('post_id')
    found = {}

    def note(name, post_id, reason, by_model):
        name = clean_name(name)
        if not name:
            return
        key = normalize(name)
        if key not in inbox.decisions and inbox.made_since(TagRef(None, name)):
            return                                  # a tag with this name exists now: nothing to decide
        proposal = found.get(key)
        if proposal is None:
            proposal = found[key] = Proposal(key, decision=inbox.decisions.get(key),
                                             planned=inbox.planned.get(key, ''))
        proposal.names[name].add(post_id)
        proposal.posts.add(post_id)
        (proposal.by_model if by_model else proposal.by_you).add(post_id)
        if reason and len(proposal.reasons) < 3 and reason not in proposal.reasons:
            proposal.reasons.append(reason)

    for name, reason, post_id in (SuggestedTag.objects
                                  .filter(suggestion__post__site=site, suggestion__is_current=True, kind=S.ADD,
                                          tag_wp_id__isnull=True)
                                  .exclude(suggestion__post_id__in=closed)
                                  .values_list('name', 'reason', 'suggestion__post_id')):
        note(name, post_id, reason, True)
    for post_id, adds in (Review.objects.filter(post__site=site).exclude(status__in=CLOSED)
                          .values_list('post_id', 'add')):
        for e in adds:
            if e.get('id') is None:
                note(e.get('name'), post_id, '', False)

    def order(p):
        return -len(p.posts), p.name.casefold()
    decide_list = sorted((p for p in found.values() if not p.planned), key=order)
    planned = sorted((p for p in found.values() if p.planned), key=order)
    return decide_list, planned


def posts_proposing(site, key):
    """The pks of posts a new tag name (by its normalized key) was proposed for, by the model or by you."""
    found = {post_id for name, post_id in (SuggestedTag.objects
                                           .filter(suggestion__post__site=site, suggestion__is_current=True,
                                                   kind=S.ADD, tag_wp_id__isnull=True)
                                           .values_list('name', 'suggestion__post_id'))
             if normalize(clean_name(name)) == key}
    for post_id, adds in Review.objects.filter(post__site=site).values_list('post_id', 'add'):
        if any(e.get('id') is None and normalize(clean_name(e.get('name'))) == key for e in adds):
            found.add(post_id)
    return found


def decide_new_tag(site, key, proposed_name, action, *, typed='', user=None, inbox=None):
    """approve, reject or undo a proposed new tag; returns a message. Approving with a different name renames it;
    with an existing tag's name, it merges into that tag. Raises ValueError for a name that can't be a tag."""
    inbox = inbox or Inbox(site)
    existing = NewTag.objects.filter(site=site, key=key).first()
    if action == 'undo':
        if existing:
            existing.delete()
        return f'"{proposed_name}" is back in "To decide".'
    decision = existing or NewTag(site=site, key=key, name=proposed_name)
    decision.final_name, decision.merge_wp_id, decision.merge_name = '', None, ''
    if action == 'reject':
        decision.status = NewTag.REJECTED
        message = f'Rejected "{proposed_name}". It won\'t be added to any post.'
    elif action == 'approve':
        name = clean_name(typed) or proposed_name
        if len(name) > MAX_NEW_TAG_LENGTH:
            raise ValueError(f'"{name[:40]}..." is too long for a tag name ({MAX_NEW_TAG_LENGTH} characters at most).')
        tag = inbox.existing(name)
        if tag is not None:
            decision.status, decision.merge_wp_id, decision.merge_name = NewTag.MERGED, tag.wp_id, tag.name
            message = f'"{proposed_name}" will be the existing tag "{tag.name}" on every post it was proposed for.'
        else:
            decision.status, decision.final_name = NewTag.APPROVED, name
            message = (f'Approved "{name}"' + (f' (renamed from "{proposed_name}")'
                                              if name.casefold() != proposed_name.casefold() else '')
                       + '. It will be created when the first post using it is applied.')
    else:
        raise ValueError('Choose approve, reject or undo.')
    decision.decided_by_user_id = getattr(user, 'pk', None)
    decision.decided_by_username = getattr(user, 'username', '') or ''
    decision.decided_at = timezone.now()
    decision.save()
    return message


# -- acceptance statistics ------------------------------------------------------------------

@dataclass
class Tally:
    offered: int = 0
    kept: int = 0

    @property
    def rate(self):
        return self.kept / self.offered if self.offered else None

    @property
    def pct(self):
        return _pct(self.kept, self.offered)


def _pct(part, whole):
    return round(100 * part / whole) if whole else None


@dataclass
class SourceTally:
    source: str
    started_on: Tally = field(default_factory=Tally)
    started_off: Tally = field(default_factory=Tally)

    @property
    def label(self):
        return SOURCE_LABELS.get(self.source, self.source)

    @property
    def starts_selected(self):
        return PRESELECT.get(self.source)

    @property
    def offered(self):
        return self.started_on.offered + self.started_off.offered

    @property
    def kept(self):
        return self.started_on.kept + self.started_off.kept

    @property
    def pct(self):
        return _pct(self.kept, self.offered)


@dataclass
class Acceptance:
    reviews: int = 0
    approved: int = 0
    skipped: int = 0
    sources: dict = field(default_factory=dict)
    rules: dict = field(default_factory=lambda: defaultdict(Tally))
    preselected: Tally = field(default_factory=Tally)       # of what started selected, how much you kept
    kept_total: int = 0                                     # suggestions you kept
    typed: int = 0                                          # tags you added that weren't suggested
    removed: int = 0

    @property
    def recall_pct(self):
        """Of the tags you kept or typed, how many started selected."""
        return _pct(self.preselected.kept, self.kept_total + self.typed)

    def by_source(self):
        return sorted(self.sources.values(),
                      key=lambda s: PRECEDENCE.index(s.source) if s.source in PRECEDENCE else len(PRECEDENCE))

    def by_rule(self):
        return sorted(self.rules.items(), key=lambda kv: (-kv[1].offered, kv[0].casefold()))


def acceptance(site, inbox=None):
    """How often you kept each source's suggestions and each Implies rule's, over approved, skipped and applied
    posts. A skipped post counts as keeping none of its suggestions."""
    inbox = inbox or Inbox(site)
    stats = Acceptance()
    reviews = Review.objects.filter(post__site=site, status__in=Review.FINISHED).only(
        'status', 'add', 'reject', 'remove', 'offered')
    for review in reviews:
        stats.reviews += 1
        stats.approved += review.status != Review.SKIPPED
        stats.skipped += review.status == Review.SKIPPED
        add = {entry_ref(e).key for e in review.add}
        reject = {entry_ref(e).key for e in review.reject}
        offered_keys = set()
        for item in review.offered:
            ref = TagRef(item.get('id'), item.get('name') or '')
            offered_keys.add(ref.key)
            kept, _ = _state(ref.key, inbox.resolve(ref), review.status, add, reject, inbox.says_yes(ref),
                             bool(item.get('selected')))
            source = stats.sources.setdefault(item.get('source', ''), SourceTally(item.get('source', '')))
            tally = source.started_on if item.get('selected') else source.started_off
            tally.offered += 1
            tally.kept += kept
            if item.get('selected'):
                stats.preselected.offered += 1
                stats.preselected.kept += kept
            stats.kept_total += kept
            for rule in item.get('implies') or ():
                stats.rules[rule].offered += 1
                stats.rules[rule].kept += kept
        if review.status != Review.SKIPPED:
            stats.typed += sum(1 for key in add if key not in offered_keys)
            stats.removed += len(review.remove)
    return stats
