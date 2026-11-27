"""The rules, applied in code. The model is never trusted to remember them.

- Implies: a post with tag X should also have tag Y. Chains are followed.
- Alias: if the phrase appears in the post, suggest the tag.
- Never suggest: the tag is filtered out. Tags named like a category are never suggested either.
- Guidance: text for the prompt.
- Tag groups (such as Districts): the model picks members from their descriptions.

A rule's target may be a tag that doesn't exist in WordPress yet, such as a new
district. It is then suggested as a new tag, and created when a post using it
is first applied.
"""
import hashlib
import json
import re
from collections import defaultdict
from dataclasses import dataclass, field

from ai_lab_dtraleigh.models import TagGroup, TagRule, WPCategory, WPTag


@dataclass(frozen=True)
class TagRef:
    """An existing tag (wp_id set) or one that doesn't exist yet (wp_id None)."""
    wp_id: int | None
    name: str

    @property
    def key(self):
        return ('id', self.wp_id) if self.wp_id is not None else ('new', self.name.casefold())

    @property
    def is_new(self):
        return self.wp_id is None


@dataclass
class Member:
    member: object          # TagGroupMember
    ref: TagRef
    description: str

    @property
    def renamed_to(self):
        """The planned name, when it differs from the tag's current name (Government -> Capital District)."""
        return self.member.name if self.member.name.casefold() != self.ref.name.casefold() else ''


@dataclass
class Group:
    group: object           # TagGroup
    members: list = field(default_factory=list)

    @property
    def keys(self):
        return {m.ref.key for m in self.members}


def phrase_pattern(phrase):
    """Whole words, any case, any run of spaces between them."""
    words = [re.escape(w) for w in phrase.split()]
    return re.compile(r'(?<![\w])' + r'\s+'.join(words) + r'(?![\w])', re.IGNORECASE) if words else None


class RuleSet:
    """A site's active rules and tags, loaded once and applied to many posts.

    use_rules=False leaves out every TagRule and group (for dtr_eval). Tags
    named like a category are blocked either way.
    """

    def __init__(self, site, *, use_rules=True, tags=None):
        self.site = site
        self.use_rules = use_rules
        tags = list(tags if tags is not None else WPTag.objects.filter(site=site))
        self.tags = {t.wp_id: t for t in tags}
        self.by_name = {}
        for tag in sorted(tags, key=lambda t: (-t.count, t.wp_id)):   # on a name clash, the most-used wins
            self.by_name.setdefault(tag.name.casefold(), tag)
        self.by_slug = {t.slug: t for t in tags}
        self.category_names = {n.casefold() for n in WPCategory.objects.filter(site=site).values_list('name', flat=True)}

        self.rules = list(TagRule.objects.filter(site=site, is_active=True).order_by('id')) if use_rules else []
        self.aliases = []                       # (pattern, phrase, ref, rule)
        self.implies = defaultdict(list)        # source wp_id -> [(ref, rule)]
        self.never = set()                      # ref keys
        self.guidance = []
        for rule in self.rules:
            target = self.ref(rule.target_wp_id, rule.target_name)
            if rule.rule_type == TagRule.ALIAS and target and rule.phrase.strip():
                pattern = phrase_pattern(rule.phrase)
                if pattern:
                    self.aliases.append((pattern, rule.phrase.strip(), target, rule))
            elif rule.rule_type == TagRule.IMPLIES and target and rule.source_wp_id in self.tags:
                if target.key != ('id', rule.source_wp_id):
                    self.implies[rule.source_wp_id].append((target, rule))
            elif rule.rule_type == TagRule.NEVER and target:
                self.never.add(target.key)
            elif rule.rule_type == TagRule.GUIDANCE and rule.text.strip():
                self.guidance.append(rule.text.strip())

        self.groups = []
        if use_rules:
            for group in TagGroup.objects.filter(site=site, is_active=True).prefetch_related('members'):
                members = []
                for member in group.members.all():
                    ref = self.ref(member.tag_wp_id, member.name)
                    if ref:
                        members.append(Member(member, ref, member.description.strip()))
                self.groups.append(Group(group, members))
        self.member_of = {m.ref.key: g for g in self.groups for m in g.members}

    # -- tags --------------------------------------------------------------

    def ref(self, wp_id=None, name=''):
        """A TagRef for a tag ID, falling back to the name; a new tag if neither exists. None if empty."""
        if wp_id is not None and wp_id in self.tags:
            tag = self.tags[wp_id]
            return TagRef(tag.wp_id, tag.name)
        name = ' '.join((name or '').split())
        if not name:
            return None
        tag = self.by_name.get(name.casefold())
        return TagRef(tag.wp_id, tag.name) if tag else TagRef(None, name)

    def tag_ref(self, tag):
        return TagRef(tag.wp_id, tag.name)

    def is_never(self, ref):
        return ref.key in self.never or ref.name.casefold() in self.category_names

    def group_of(self, ref):
        return self.member_of.get(ref.key)

    def member_for(self, name):
        """(group, Member) for a member's current or planned name, or (None, None)."""
        wanted = ' '.join((name or '').split()).casefold()
        for group in self.groups:
            for member in group.members:
                if wanted in (member.ref.name.casefold(), member.member.name.casefold()):
                    return group, member
        return None, None

    # -- applying ----------------------------------------------------------

    def find_aliases(self, text):
        """[(ref, rule, phrase)] for every alias whose phrase appears in the text."""
        found = []
        for pattern, phrase, ref, rule in self.aliases:
            if pattern.search(text):
                found.append((ref, rule, phrase))
        return found

    def implied(self, refs):
        """[(ref, because, rule)] for everything the given tags imply, following chains."""
        seen = {r.key for r in refs}
        queue = [r for r in refs if r.wp_id is not None]
        out = []
        while queue:
            source = queue.pop(0)
            for target, rule in self.implies.get(source.wp_id, []):
                if target.key in seen:
                    continue
                seen.add(target.key)
                out.append((target, source, rule))
                if target.wp_id is not None:
                    queue.append(target)
        return out

    # -- stale checks ------------------------------------------------------

    def rules_hash(self):
        """Changes when anything code applies changes. "Re-apply rules" brings a suggestion up to date."""
        data = {
            'aliases': sorted([p.casefold(), list(r.key)] for _, p, r, _ in self.aliases),
            'implies': sorted([s, list(r.key)] for s, targets in self.implies.items() for r, _ in targets),
            'never': sorted(list(k) for k in self.never),
            'categories': sorted(self.category_names),
            'groups': sorted([g.group.name, g.group.max_per_post, sorted(list(m.ref.key) for m in g.members)]
                             for g in self.groups),
        }
        return _hash(data)

    def prompt_hash(self, prompt_version):
        """Changes when the prompt would change for every post: guidance or group descriptions."""
        data = {
            'version': prompt_version,
            'guidance': self.guidance,
            'groups': [[g.group.name, g.group.description, [[m.ref.name, m.description] for m in g.members]]
                       for g in self.groups],
        }
        return _hash(data)


def _hash(data):
    return hashlib.sha256(json.dumps(data, sort_keys=True, default=str).encode()).hexdigest()
