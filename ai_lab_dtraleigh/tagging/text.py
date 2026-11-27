"""Plain text from a post's raw WordPress content.

Raw content is a mix of block-editor comments, HTML and shortcodes, and posts
from the classic editor separate paragraphs with blank lines instead of <p>.
This keeps the words and paragraph breaks, and drops markup, embeds and scripts.
Image captions are kept, since they are text in the post.
"""
import html
import re
from html.parser import HTMLParser
from urllib.parse import unquote

# Elements whose contents are not prose.
SKIP_TAGS = frozenset({'script', 'style', 'noscript', 'iframe', 'object', 'svg', 'template', 'video', 'audio'})
# Elements that break a line, so words on either side don't run together.
BLOCK_TAGS = frozenset({
    'address', 'article', 'aside', 'blockquote', 'br', 'dd', 'div', 'dl', 'dt', 'figcaption',
    'figure', 'footer', 'h1', 'h2', 'h3', 'h4', 'h5', 'h6', 'header', 'hr', 'li', 'ol', 'p',
    'pre', 'section', 'table', 'td', 'th', 'tr', 'ul',
})
# [embed]https://...[/embed] holds only a URL.
EMBED_RE = re.compile(r'\[embed\b[^\]]*\].*?\[/embed\]', re.IGNORECASE | re.DOTALL)
# WordPress's built-in shortcodes. Only the brackets go; a caption's text stays.
SHORTCODE_RE = re.compile(
    r'\[/?(?:caption|wp_caption|gallery|embed|video|audio|playlist)\b[^\]]*\]', re.IGNORECASE,
)
SPACES_RE = re.compile(r'[ \t\r\f\v ]+')
BLANK_LINES_RE = re.compile(r'\n{3,}')


class _TextParser(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts = []
        self.skipping = 0

    def handle_starttag(self, tag, attrs):
        if tag in SKIP_TAGS:
            self.skipping += 1
        elif tag in BLOCK_TAGS:
            self.parts.append('\n')

    def handle_startendtag(self, tag, attrs):
        # <br/>, <hr/>, or a self-closed <iframe/> that has no contents to skip.
        if tag in BLOCK_TAGS:
            self.parts.append('\n')

    def handle_endtag(self, tag):
        if tag in SKIP_TAGS:
            self.skipping = max(0, self.skipping - 1)
        elif tag in BLOCK_TAGS:
            self.parts.append('\n')

    def handle_data(self, data):
        if not self.skipping:
            self.parts.append(data)


def html_to_text(raw):
    if not raw:
        return ''
    text = SHORTCODE_RE.sub(' ', EMBED_RE.sub(' ', raw))
    parser = _TextParser()
    parser.feed(text)
    parser.close()
    lines = [SPACES_RE.sub(' ', line).strip() for line in ''.join(parser.parts).split('\n')]
    return BLANK_LINES_RE.sub('\n\n', '\n'.join(lines)).strip()


# -- images and links (Phase 3) ------------------------------------------------------

IMG_RE = re.compile(r'<img\b[^>]*>', re.IGNORECASE)
ATTR_RE = re.compile(r'''\b(alt|src)\s*=\s*(?:"([^"]*)"|'([^']*)')''', re.IGNORECASE)
TAG_LINK_RE = re.compile(
    r'''href\s*=\s*["'](?:https?://(?:[a-z0-9-]+\.)*dtraleigh\.com)?/tag/([^/"'?#]+)''', re.IGNORECASE)
# Words in image file names that say nothing about the subject.
FILE_NOISE = frozenset({
    'img', 'image', 'images', 'dsc', 'dscn', 'dscf', 'pic', 'photo', 'screen', 'screenshot', 'shot',
    'web', 'tn', 'thumb', 'scaled', 'edited', 'copy', 'final', 'placeholder', 'ralcon', 'logo', 'untitled',
    'jan', 'feb', 'mar', 'apr', 'may', 'jun', 'jul', 'aug', 'sep', 'sept', 'oct', 'nov', 'dec',
    'january', 'february', 'march', 'april', 'june', 'july', 'august', 'september', 'october',
    'november', 'december', 'fwlink',
})
HEX_RE = re.compile(r'^[0-9a-f]{16,}$')


def _clean_file_name(src):
    """'.../ralcon_Oct_26_nc_education_campus-1024x683.jpg' -> 'nc education campus'."""
    name = html.unescape(src).split('?', 1)[0].rstrip('/').rsplit('/', 1)[-1]
    name = unquote(name).rsplit('.', 1)[0]
    name = re.sub(r'-\d+x\d+$|-scaled$|-e\d{10,}$', '', name)
    words = []
    for word in re.split(r'[^A-Za-z0-9]+', name):
        word = re.sub(r'\d+$', '', word.lower()) if not word.isdigit() else word
        if not word or HEX_RE.match(word) or word in FILE_NOISE or (word.isdigit() and len(word) <= 2):
            continue
        words.append(word)
    return ' '.join(words)


def image_text(raw):
    """(alt texts, cleaned file names) of the post's images, each without repeats."""
    alts, files = [], []
    for img in IMG_RE.findall(raw or ''):
        attrs = {m.group(1).lower(): html.unescape(m.group(2) if m.group(2) is not None else m.group(3))
                 for m in ATTR_RE.finditer(img)}
        alt = SPACES_RE.sub(' ', attrs.get('alt', '')).strip()
        if alt and alt not in alts:
            alts.append(alt)
        file_name = _clean_file_name(attrs.get('src', ''))
        if len(file_name) >= 4 and file_name not in files:
            files.append(file_name)
    return alts, files


def linked_tag_slugs(raw):
    """Slugs of the tag pages the post links to, in order, without repeats."""
    seen = []
    for slug in TAG_LINK_RE.findall(raw or ''):
        slug = unquote(slug).lower()
        if slug not in seen:
            seen.append(slug)
    return seen
