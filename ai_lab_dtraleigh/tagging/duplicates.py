"""Finds tags that are probably duplicates, and tags whose names need fixing.

Three ways to find duplicates, from most to least reliable:
- exact: names that match once case, punctuation, a leading "The", plurals and
  street abbreviations are ignored;
- typo: names one or two letters apart. Names that differ in a digit are never
  matched, so "301 Hillsborough" and "320 Hillsborough" stay apart;
- model: the local model reads the whole tag list and proposes groups.

Every group is only a proposal. Nothing here changes WordPress.
"""
import json
import logging
import re
import unicodedata
from collections import defaultdict

from django.conf import settings

logger = logging.getLogger(__name__)

ABBREVIATIONS = {
    'ave': 'avenue', 'av': 'avenue', 'blvd': 'boulevard', 'bldg': 'building', 'bros': 'brothers',
    'co': 'company', 'ct': 'court', 'dr': 'drive', 'hwy': 'highway', 'ln': 'lane', 'mt': 'mount',
    'pkwy': 'parkway', 'pl': 'place', 'rd': 'road', 'sq': 'square', 'st': 'street',
}
SMALL_WORDS = frozenset({'a', 'an', 'and', 'as', 'at', 'but', 'by', 'for', 'in', 'nor', 'of', 'on',
                         'or', 'the', 'to', 'via', 'vs'})
MIN_TYPO_LENGTH = 5   # shorter names are too easily one letter apart ("bus", "bar")


def _fold(name):
    """Lowercase ASCII words, with '&' as 'and' and apostrophes dropped."""
    text = unicodedata.normalize('NFKD', name or '').encode('ascii', 'ignore').decode()
    text = text.lower().replace('&', ' and ').replace("'", '')
    return re.sub(r'[^a-z0-9]+', ' ', text).split()


def _singular(word):
    if len(word) <= 3 or word.isdigit():
        return word
    if word.endswith('ies') and len(word) > 4:
        return word[:-3] + 'y'
    if re.search(r'(ch|sh|ss|x|z)es$', word):
        return word[:-2]
    if word.endswith('s') and not word.endswith('ss'):
        return word[:-1]
    return word


def normalize(name):
    """The key two tags must share to count as an exact match."""
    words = _fold(name)
    if len(words) > 1 and words[0] == 'the':
        words = words[1:]
    return ' '.join(_singular(ABBREVIATIONS.get(w, w)) for w in words)


def find_exact_groups(tags):
    """Groups (lists of tags) whose names share a normalized key."""
    by_key = defaultdict(list)
    for tag in tags:
        key = normalize(tag.name)
        if key:
            by_key[key].append(tag)
    return [sorted(group, key=lambda t: t.wp_id) for group in by_key.values() if len(group) > 1]


def _within(a, b, limit):
    """Whether a and b are at most `limit` edits apart (insert, delete, change, swap neighbours)."""
    if abs(len(a) - len(b)) > limit:
        return False
    previous2, previous = None, list(range(len(b) + 1))
    for i in range(1, len(a) + 1):
        current = [i] + [0] * len(b)
        for j in range(1, len(b) + 1):
            cost = a[i - 1] != b[j - 1]
            current[j] = min(previous[j] + 1, current[j - 1] + 1, previous[j - 1] + cost)
            if i > 1 and j > 1 and a[i - 1] == b[j - 2] and a[i - 2] == b[j - 1]:
                current[j] = min(current[j], previous2[j - 2] + 1)
        if min(current) > limit:
            return False
        previous2, previous = previous, current
    return previous[-1] <= limit


def _digits_differ(a, b):
    return re.findall(r'\d+', a) != re.findall(r'\d+', b)


def find_typo_groups(tags):
    """Groups of tags whose normalized names are one edit apart (two for long names).

    Tags that already share a key (an exact match) are kept together in a group.
    """
    by_key = defaultdict(list)
    for tag in tags:
        key = normalize(tag.name)
        if key:
            by_key[key].append(tag)
    keys = sorted(by_key)
    parent = {k: k for k in keys}

    def root(k):
        while parent[k] != k:
            parent[k] = parent[parent[k]]
            k = parent[k]
        return k

    for i, a in enumerate(keys):
        if len(a) < MIN_TYPO_LENGTH:
            continue
        for b in keys[i + 1:]:
            if len(b) < MIN_TYPO_LENGTH or _digits_differ(a, b):
                continue
            limit = 2 if min(len(a), len(b)) >= 12 else 1
            # Compare with spaces removed too, so "Bike Raleigh" matches "BikeRaleigh".
            if _within(a, b, limit) or a.replace(' ', '') == b.replace(' ', ''):
                parent[root(a)] = root(b)

    components = defaultdict(list)
    for key in keys:
        components[root(key)].append(key)
    groups = []
    for members in components.values():
        if len(members) > 1:
            groups.append(sorted((t for k in members for t in by_key[k]), key=lambda t: t.wp_id))
    return groups


def is_lowercase(name):
    return name == name.lower() and any(c.isalpha() for c in name)


def title_case(name):
    """A starting point for renaming a lowercase tag. You edit it before approving."""
    words = name.split(' ')
    out = []
    for i, word in enumerate(words):
        if i and word.lower() in SMALL_WORDS:
            out.append(word.lower())
        else:
            out.append('-'.join(part[:1].upper() + part[1:] for part in word.split('-')))
    return ' '.join(out)


def best_keeper(tags):
    """The tag with the most posts; on a tie, the oldest."""
    return max(tags, key=lambda t: (t.count, -t.wp_id))


def suggested_name(keeper):
    return title_case(keeper.name) if is_lowercase(keeper.name) else keeper.name


# -- model hints --------------------------------------------------------------

HINT_SCHEMA = {
    'type': 'object',
    'properties': {
        'groups': {
            'type': 'array',
            'items': {
                'type': 'object',
                'properties': {
                    'tags': {'type': 'array', 'items': {'type': 'string'}},
                    'reason': {'type': 'string'},
                },
                'required': ['tags', 'reason'],
            },
        },
    },
    'required': ['groups'],
}
HINT_PROMPT = """You are helping clean up the tags on dtraleigh.com, a blog about downtown Raleigh, North Carolina: new buildings, restaurants, transit, parks and events.

Below is every tag, one per line, with the number of posts that use it.

Find groups of tags that name the SAME thing, so they should be merged: the same building, business, place, project or topic under different names. For example an abbreviation and its full name, an old and a new name for the same place, or a nickname.

Do not group tags that are merely related, such as a street and a building on it, a park and the district around it, or two different restaurants.
Copy tag names exactly as written. Leave out any tag you are unsure about. Reply with JSON only.

Tags:
{tags}"""
# Characters of tag list per model call. About 3,500 tokens, which leaves room
# in Mycroft's 8K context for the instructions and the answer.
HINT_CHUNK_CHARS = 12000


def find_model_hints(tags, *, complete=None, model=None):
    """[(tags, reason)] proposed by the local model. Raises if Ollama fails."""
    if complete is None:
        from ai_lab_chatbot.mycroft.client import complete_chat as complete
    by_name = {t.name.lower(): t for t in tags}
    lines = [f'{t.name} ({t.count})' for t in sorted(tags, key=lambda t: t.name.lower())]
    chunks, current = [], []
    for line in lines:
        if current and sum(len(x) + 1 for x in current) + len(line) > HINT_CHUNK_CHARS:
            chunks.append(current)
            current = []
        current.append(line)
    if current:
        chunks.append(current)

    hints = []
    for chunk in chunks:
        raw = complete(
            [{'role': 'user', 'content': HINT_PROMPT.format(tags='\n'.join(chunk))}],
            model=model or settings.DTR_TAGGER_MODEL,
            options={'temperature': 0},
            format=HINT_SCHEMA,
        )
        try:
            groups = json.loads(raw).get('groups') or []
        except (ValueError, AttributeError):
            logger.warning('Model hint reply was not JSON: %.200s', raw)
            continue
        for group in groups:
            names = group.get('tags') if isinstance(group, dict) else None
            found = {}
            for name in names or []:
                tag = by_name.get(name.strip().lower()) if isinstance(name, str) else None
                if tag is not None:
                    found[tag.wp_id] = tag
            if len(found) > 1:
                hints.append((sorted(found.values(), key=lambda t: t.wp_id), str(group.get('reason') or '')[:500]))
    return hints
