"""The prompt for suggesting tags, and the JSON shape the model must answer in.

Bump PROMPT_VERSION whenever the wording changes. Suggestions made with an
older version then show as stale, and dtr_eval can compare versions.
"""
PROMPT_VERSION = 'v1'
MAX_TEXT_CHARS = 12000      # about 3,000 tokens, which keeps the whole prompt well inside an 8K context

SCHEMA = {
    'type': 'object',
    'properties': {
        'tags': {'type': 'array', 'items': {
            'type': 'object',
            'properties': {'name': {'type': 'string'}, 'reason': {'type': 'string'}},
            'required': ['name', 'reason']}},
        'new_tags': {'type': 'array', 'items': {
            'type': 'object',
            'properties': {'name': {'type': 'string'}, 'reason': {'type': 'string'}},
            'required': ['name', 'reason']}},
        'groups': {'type': 'array', 'items': {
            'type': 'object',
            'properties': {'group': {'type': 'string'}, 'name': {'type': 'string'}, 'reason': {'type': 'string'}},
            'required': ['group', 'name', 'reason']}},
        'flags': {'type': 'array', 'items': {
            'type': 'object',
            'properties': {'name': {'type': 'string'}, 'reason': {'type': 'string'}},
            'required': ['name', 'reason']}},
    },
    'required': ['tags', 'new_tags', 'groups', 'flags'],
}

INSTRUCTIONS = """You tag posts on dtraleigh.com, a blog about downtown Raleigh, North Carolina: new buildings and development projects, restaurants and shops, transit, parks, planning and events.

Choose tags for the post below.

- "tags": tags from the list of existing tags that the post is about: the buildings, businesses, places, projects, organizations and topics it discusses. Skip things it only mentions in passing. Copy each name exactly as listed.
- "new_tags": only for an important subject of the post that has no tag in the list, such as a new building or business. Use its proper name in Title Case. Don't propose general words or anything already in the list under another spelling.
- "groups": for each tag group, the members that fit the post, using the descriptions. Leave it empty if none clearly fit.
- "flags": any of the post's current tags that look wrong for this post.
Give a short reason for each. An empty list is fine. Reply with JSON only."""


def _shorten(text, limit):
    if len(text) <= limit:
        return text
    cut = text[:limit].rsplit(' ', 1)[0]
    return cut + ' [...]'


def build_messages(ctx, rules):
    """[{'role', 'content'}] for one post. ctx is a suggest.PostContext."""
    post = ctx.post
    parts = [INSTRUCTIONS]
    if rules.guidance:
        parts.append('Guidance from the editor:\n' + '\n'.join(f'- {g}' for g in rules.guidance))
    for group in rules.groups:
        if not group.members:
            continue
        limit = (f'choose at most {group.group.max_per_post}' if group.group.max_per_post
                 else 'choose any number, including none')
        lines = [f'Tag group "{group.group.name}" ({limit}):']
        if group.group.description.strip():
            lines.append(group.group.description.strip())
        for m in group.members:
            lines.append(f'- {m.ref.name}' + (f': {m.description}' if m.description else ''))
        parts.append('\n'.join(lines))
    parts.append('Existing tags you may choose from (posts using each):\n'
                 + '\n'.join(f'- {t.name} ({t.count})' for t in ctx.candidates))

    current = ', '.join(ctx.current_names) or 'none'
    categories = ', '.join(c.name for c in post.categories.all()) or 'none'
    date = post.date_gmt.strftime('%Y-%m-%d') if post.date_gmt else 'not set'
    lines = [f'Title: {ctx.text.title}', f'Date: {date}', f'Categories: {categories}', f'Current tags: {current}']
    if ctx.text.alts:
        lines.append('Image descriptions: ' + '; '.join(ctx.text.alts))
    if ctx.text.files:
        lines.append('Image file names: ' + '; '.join(ctx.text.files))
    lines.append('Text:\n' + (_shorten(ctx.text.body, MAX_TEXT_CHARS) or '(no text)'))
    parts.append('The post:\n' + '\n'.join(lines))
    return [{'role': 'user', 'content': '\n\n'.join(parts)}]


PROMPTS = {PROMPT_VERSION: build_messages}
