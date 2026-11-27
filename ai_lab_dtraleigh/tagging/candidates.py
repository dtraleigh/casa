"""Tags found in a post by code, and the list of tags the model may choose from.

Mentions are existing tag names that appear in the post as whole words:
- names of two or more words match in any case ("moore square" finds Moore Square);
- one-word names must be at least four letters, capitalized in the text and not
  the first word of a sentence, so "Parking is..." doesn't find the Parking tag;
- image file names are compared with spaces removed, since they are often
  written "chartersquare3.jpg".
A mention is a hint, not pre-selected: the model decides whether the post is about it.
"""
import re
import unicodedata

from ai_lab_dtraleigh.tagging.text import image_text, linked_tag_slugs

MIN_CANDIDATE_COUNT = 3     # tags on at least this many posts are always on the model's list
MIN_SINGLE_WORD = 4
MIN_SQUASHED = 8            # a multi-word name found inside a file name ("chartersquare") needs this many letters
MAX_TAG_WORDS = 8
WORD_RE = re.compile(r"[^\W_]+(?:['’][^\W_]+)*")
# Between two words, any of these means the second one may be capitalized only because it starts a sentence.
SENTENCE_BREAK_RE = re.compile(r'[.!?:;"“(\[\n]')


def _fold(word):
    word = unicodedata.normalize('NFKD', word).encode('ascii', 'ignore').decode().lower()
    return word.replace("'", '').replace('’', '')


def tag_words(name):
    return [_fold(w) for w in WORD_RE.findall(name.replace('&', ' and '))]


def _text_words(text):
    """[(folded word, capitalized, starts a sentence)]"""
    text = text.replace('&', ' and ')
    words = []
    last_end = 0
    for match in WORD_RE.finditer(text):
        starts = not words or bool(SENTENCE_BREAK_RE.search(text[last_end:match.start()]))
        raw = match.group(0)
        words.append((_fold(raw), raw[:1].isupper(), starts))
        last_end = match.end()
    return words


class MentionIndex:
    """Every tag name, indexed by its first word. Built once per RuleSet."""

    def __init__(self, tags):
        self.by_first = {}
        self.squashed = []      # (letters only, tag) for multi-word names, matched inside file names
        self.singles = {}       # folded word -> tag, for one-word file-name tokens
        for tag in tags:
            variants = [tag_words(tag.name)]
            if len(variants[0]) > 1 and variants[0][0] == 'the':
                variants.append(variants[0][1:])           # "The Dillon" is also found as "Dillon"
            for words in variants:
                if not words or len(words) > MAX_TAG_WORDS:
                    continue
                if len(words) == 1 and len(words[0]) < MIN_SINGLE_WORD:
                    continue
                self.by_first.setdefault(words[0], []).append((tuple(words), tag))
                if len(words) == 1:
                    self.singles.setdefault(words[0], tag)
            joined = ''.join(variants[0])
            if len(variants[0]) > 1 and len(joined) >= MIN_SQUASHED:
                self.squashed.append((joined, tag))
        for entries in self.by_first.values():
            entries.sort(key=lambda e: -len(e[0]))         # longest name first

    def in_text(self, text):
        """{wp_id: tag} for tag names in running text."""
        words = _text_words(text)
        found = {}
        i = 0
        while i < len(words):
            matched = 0
            for name_words, tag in self.by_first.get(words[i][0], ()):     # longest first
                n = len(name_words)
                if matched and n < matched:
                    break                                   # "Warehouse District" doesn't also find "Warehouse"
                if tuple(w for w, _, _ in words[i:i + n]) != name_words:
                    continue
                if n == 1 and (not words[i][1] or words[i][2]):
                    continue                                # one word: capitalized, mid-sentence only
                found.setdefault(tag.wp_id, tag)
                matched = n
            i += matched or 1
        return found

    def in_file_names(self, file_names):
        """{wp_id: tag} for tag names in cleaned image file names."""
        found = {}
        for file_name in file_names:
            tokens = file_name.split()
            for token in tokens:
                if token in self.singles and len(token) >= 5:
                    found.setdefault(self.singles[token].wp_id, self.singles[token])
            squashed = ''.join(tokens)
            for joined, tag in self.squashed:
                if joined in squashed:
                    found.setdefault(tag.wp_id, tag)
        return found


class PostText:
    """Everything the pipeline reads from one post."""

    def __init__(self, post):
        self.title = post.title or ''
        self.body = post.content_text or ''
        self.alts, self.files = image_text(post.content_raw)
        self.linked_slugs = linked_tag_slugs(post.content_raw)

    @property
    def searchable(self):
        """Title, body, and alt text: where aliases and mentions are looked for."""
        return '\n\n'.join(part for part in (self.title, self.body, '\n'.join(self.alts)) if part)


def candidate_tags(rules, *, include_ids=(), exclude_ids=()):
    """Tags the model may choose from: the commonly used ones plus any found in the post.
    Group members are listed separately in the prompt, so they're left out here."""
    exclude = set(exclude_ids)
    include = set(include_ids)
    out = []
    for tag in rules.tags.values():
        if tag.wp_id in exclude or not (tag.count >= MIN_CANDIDATE_COUNT or tag.wp_id in include):
            continue
        ref = rules.tag_ref(tag)
        if rules.is_never(ref) or rules.group_of(ref):
            continue
        out.append(tag)
    return sorted(out, key=lambda t: t.name.casefold())
