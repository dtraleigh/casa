"""Plain text from a post's raw WordPress content.

Raw content is a mix of block-editor comments, HTML and shortcodes, and posts
from the classic editor separate paragraphs with blank lines instead of <p>.
This keeps the words and paragraph breaks, and drops markup, embeds and scripts.
Image captions are kept, since they are text in the post.
"""
import re
from html.parser import HTMLParser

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
