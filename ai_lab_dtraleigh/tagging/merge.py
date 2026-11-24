"""Plans merges, renames and category conversions as lists of changes. Writes nothing to WordPress.

The plan is made from casa's copy of the site just before a batch runs, and
`apply.py` re-reads WordPress before every write, so a change made in
WordPress meanwhile is kept.

A merge of tags L1..Ln into W becomes, in order:
  1. for each post with any L tag: tags = (current - L) + W
  2. delete each L tag (moving any post that still has it first)
  3. rename W, if its name changed
Renaming last frees up an L tag's slug first, so "capital blvd" can become
"Capital Boulevard" with the slug "capital-boulevard".

A category C turned into tag T, falling back to category M, becomes:
  1. create T, unless a tag with that name exists
  2. for each post in C: tags + T; categories - C, or M if that would leave none
  3. delete C
"""
import html
import re
import unicodedata
from collections import Counter
from dataclasses import dataclass, field

from django.db.models import Count, Q
from django.utils import timezone

from ai_lab_dtraleigh.models import (
    CategoryConversion, Change, ChangeBatch, TagMerge, WPCategory, WPPost, WPTag,
)
from ai_lab_dtraleigh.tagging import duplicates

# The categories decision (option B): keep these seven...
KEEP_CATEGORIES = (
    'New Construction', 'Featured', 'Pic of the Week', 'Planning DT Raleigh',
    'Transit/Transportation', 'Downtown Culture', 'News',
)
# ...and turn these into tags, each with the category a post moves to if it has none left.
CONVERT_CATEGORIES = {
    'Restaurants': 'Downtown Culture', 'Retail': 'Downtown Culture', 'Events': 'Downtown Culture',
    'Things To Do': 'Downtown Culture', 'Just For Fun': 'Downtown Culture', 'Photography': 'Downtown Culture',
    'History': 'Downtown Culture', 'Vicissitudes of the Oak City': 'Downtown Culture',
    'New Projects': 'New Construction', 'Data': 'Planning DT Raleigh',
}
# District renames from the plan (Phase 3, "Districts").
PLANNED_RENAMES = (
    ('Government District', 'Capital District'),
    ('Glenwood South', 'Glenwood South District'),
)
OPEN_STATUSES = (TagMerge.PROPOSED, TagMerge.LATER, TagMerge.APPROVED)
SAMPLE_POSTS = 3


class PlanError(Exception):
    """The item can't be planned as it stands, for example because a tag is gone."""


def wp_slugify(name):
    """WordPress's sanitize_title() for a term name, closely enough to preview the new slug."""
    text = unicodedata.normalize('NFKD', html.unescape(name or '')).encode('ascii', 'ignore').decode()
    text = re.sub(r'<[^>]*>', '', text).lower().replace('/', '-').replace('.', '-')
    text = re.sub(r'&\S+?;', '', text)
    text = re.sub(r'[^a-z0-9 _-]', '', text)
    text = re.sub(r'\s+', '-', text)
    return re.sub(r'-+', '-', text).strip('-')


def merge_signature(wp_ids):
    ids = sorted(set(int(i) for i in wp_ids))
    return f'rename:{ids[0]}' if len(ids) == 1 else ','.join(map(str, ids))


# -- finding candidates ----------------------------------------------------------

def _propose(site, found_by, group, *, final_name=None, reason=''):
    """Record a group unless the same tags were proposed before (whatever was decided)."""
    keeper = duplicates.best_keeper(group)
    _, created = TagMerge.objects.get_or_create(
        site=site, signature=merge_signature(t.wp_id for t in group),
        defaults={
            'found_by': found_by,
            'tag_wp_ids': sorted(t.wp_id for t in group),
            'keeper_wp_id': keeper.wp_id,
            'final_name': final_name or duplicates.suggested_name(keeper),
            'reason': reason,
        },
    )
    return created


def propose_conversions(site):
    categories = {c.name.lower(): c for c in WPCategory.objects.filter(site=site)}
    created = 0
    for name, fallback_name in CONVERT_CATEGORIES.items():
        category = categories.get(name.lower())
        if category is None:
            continue
        fallback = categories.get(fallback_name.lower())
        _, made = CategoryConversion.objects.get_or_create(
            site=site, category_wp_id=category.wp_id,
            defaults={'category_name': category.name, 'tag_name': category.name,
                      'fallback_wp_id': fallback.wp_id if fallback else None},
        )
        created += made
    return created


def find_candidates(site, *, model_hints=False, complete=None):
    """Propose duplicate groups, renames and category conversions. Returns {kind: number new}."""
    tags = list(WPTag.objects.filter(site=site))
    found = Counter()
    for group in duplicates.find_exact_groups(tags):
        found[TagMerge.EXACT] += _propose(
            site, TagMerge.EXACT, group,
            reason='The same name once case, punctuation, "The", plurals and abbreviations are ignored.')
    for group in duplicates.find_typo_groups(tags):
        found[TagMerge.TYPO] += _propose(site, TagMerge.TYPO, group, reason='Names one or two letters apart.')
    if model_hints:
        for group, reason in duplicates.find_model_hints(tags, complete=complete):
            found[TagMerge.MODEL] += _propose(site, TagMerge.MODEL, group, reason=reason)

    # A tag in an open duplicate group gets its final name from that group.
    grouped = {i for m in TagMerge.objects.filter(site=site, status__in=OPEN_STATUSES)
               for i in m.tag_wp_ids if len(m.tag_wp_ids) > 1}
    for tag in tags:
        if duplicates.is_lowercase(tag.name) and tag.wp_id not in grouped:
            found[TagMerge.CASE] += _propose(site, TagMerge.CASE, [tag], final_name=duplicates.title_case(tag.name),
                                             reason='The name is all lowercase.')
    names = {t.name.lower(): t for t in tags}
    for old, new in PLANNED_RENAMES:
        tag = names.get(old.lower())
        if tag and new.lower() not in names and tag.wp_id not in grouped:
            found[TagMerge.RENAME] += _propose(site, TagMerge.RENAME, [tag], final_name=new,
                                               reason='District naming from the plan: district tags end in "District".')
    found['category'] = propose_conversions(site)
    return dict(found)


# -- previews ---------------------------------------------------------------------

@dataclass
class MergePreview:
    merge: TagMerge
    keeper: WPTag | None = None
    folded: list = field(default_factory=list)
    missing: list = field(default_factory=list)
    final_name: str = ''
    new_slug: str | None = None
    post_count: int = 0
    sample_posts: list = field(default_factory=list)
    problems: list = field(default_factory=list)

    @property
    def ok(self):
        return not self.problems

    @property
    def label(self):
        if not self.folded and self.keeper:
            return f'Rename "{self.keeper.name}" to "{self.final_name}"'
        names = ', '.join(t.name for t in [self.keeper, *self.folded] if t)
        return f'Merge {names} into "{self.final_name}"'


def preview_merge(merge):
    """What applying a merge or rename would do, worked out from casa's copy of the site."""
    site = merge.site
    tags = {t.wp_id: t for t in WPTag.objects.filter(site=site, wp_id__in=merge.tag_wp_ids)}
    p = MergePreview(merge=merge, keeper=tags.get(merge.keeper_wp_id))
    p.folded = [tags[i] for i in merge.tag_wp_ids if i != merge.keeper_wp_id and i in tags]
    p.missing = [i for i in merge.tag_wp_ids if i not in tags]
    if p.keeper is None:
        p.problems.append("The tag to keep isn't in casa's copy of the site any more. Sync, then find candidates again.")
        return p
    p.final_name = (merge.final_name or p.keeper.name).strip()
    if not p.final_name:
        p.problems.append('The final name is empty.')
        return p
    slug = wp_slugify(p.final_name)
    if slug != p.keeper.slug:
        p.new_slug = slug
    if not p.folded and p.final_name == p.keeper.name:
        p.problems.append('Nothing to do: the name is unchanged.')
    clash = (WPTag.objects.filter(site=site).exclude(wp_id__in=merge.tag_wp_ids)
             .filter(Q(name__iexact=p.final_name) | Q(slug=slug)).first())
    if clash:
        p.problems.append(f'Another tag, "{clash.name}", already has this name or address. '
                          'Merge it into this group instead.')
    posts = WPPost.objects.filter(site=site, tags__in=p.folded).distinct().order_by('-date_gmt')
    p.post_count = posts.count() if p.folded else 0
    p.sample_posts = list(posts[:SAMPLE_POSTS]) if p.folded else []
    return p


@dataclass
class ConversionPreview:
    conversion: CategoryConversion
    category: WPCategory | None = None
    fallback: WPCategory | None = None
    tag: WPTag | None = None
    post_count: int = 0
    fallback_count: int = 0
    problems: list = field(default_factory=list)

    @property
    def ok(self):
        return not self.problems

    @property
    def kept_count(self):
        """Posts that have another category too, so they don't need the fallback."""
        return self.post_count - self.fallback_count

    @property
    def label(self):
        return f'Turn category "{self.conversion.category_name}" into a tag'


def preview_conversion(conversion):
    site = conversion.site
    categories = WPCategory.objects.filter(site=site)
    p = ConversionPreview(conversion=conversion,
                          category=categories.filter(wp_id=conversion.category_wp_id).first(),
                          fallback=categories.filter(wp_id=conversion.fallback_wp_id).first()
                          if conversion.fallback_wp_id else None)
    p.tag = WPTag.objects.filter(site=site, name__iexact=conversion.tag_name).first()
    if p.category is None:
        p.problems.append("The category isn't in casa's copy of the site any more.")
        return p
    if not conversion.tag_name.strip():
        p.problems.append('The tag name is empty.')
    if p.fallback is None:
        p.problems.append('Choose the category a post moves to if it has no other.')
    elif p.fallback.wp_id == p.category.wp_id or CategoryConversion.objects.filter(
            site=site, category_wp_id=p.fallback.wp_id,
            status__in=[CategoryConversion.APPROVED, CategoryConversion.APPLIED]).exists():
        p.problems.append(f'"{p.fallback.name}" is being turned into a tag too, so it can\'t be the fallback.')
    posts = WPPost.objects.filter(site=site, categories=p.category)
    p.post_count = posts.count()
    p.fallback_count = (WPPost.objects.filter(pk__in=posts.values('pk'))
                        .annotate(n=Count('categories')).filter(n=1).count())
    return p


# -- planning ---------------------------------------------------------------------

def _add(batch, seq, change_type, **fields):
    Change.objects.create(batch=batch, seq=seq, change_type=change_type, **fields)
    return seq + 1


def plan_batch(batch):
    """Create the batch's changes from casa's copy of the site. Raises PlanError."""
    if batch.merge_id:
        _plan_merge(batch)
    elif batch.conversion_id:
        _plan_conversion(batch)
    batch.prepared_at = timezone.now()
    batch.save(update_fields=['prepared_at'])


def _plan_merge(batch):
    p = preview_merge(batch.merge)
    if p.problems:
        raise PlanError(' '.join(p.problems))
    keeper, seq = p.keeper, 1
    folded_ids = [t.wp_id for t in p.folded]
    move = {'tags': {'remove': folded_ids, 'add': [keeper.wp_id]}}
    for post in WPPost.objects.filter(site=batch.site, tags__in=p.folded).distinct().order_by('wp_id'):
        seq = _add(batch, seq, Change.POST_TERMS, wp_id=post.wp_id, label=str(post)[:300], intent=move)
    for tag in p.folded:
        seq = _add(batch, seq, Change.TAG_DELETE, wp_id=tag.wp_id, label=tag.name,
                   intent={'straggler': {'tags': {'remove': [tag.wp_id], 'add': [keeper.wp_id]}}})
    if p.final_name != keeper.name:
        _add(batch, seq, Change.TAG_RENAME, wp_id=keeper.wp_id, label=f'{keeper.name} -> {p.final_name}',
             intent={'name': p.final_name, 'slug': p.new_slug})


def _plan_conversion(batch):
    conversion = batch.conversion
    p = preview_conversion(conversion)
    if p.problems:
        raise PlanError(' '.join(p.problems))
    seq = 1
    if p.tag is not None:
        tag_ref = p.tag.wp_id
    else:
        tag_ref = -1   # resolved to the new tag's ID once it exists
        seq = _add(batch, seq, Change.TAG_CREATE, label=conversion.tag_name.strip(),
                   intent={'name': conversion.tag_name.strip(), 'placeholder': tag_ref})
    move = {'tags': {'add': [tag_ref]},
            'categories': {'remove': [p.category.wp_id], 'fallback': p.fallback.wp_id}}
    for post in WPPost.objects.filter(site=batch.site, categories=p.category).order_by('wp_id'):
        seq = _add(batch, seq, Change.POST_TERMS, wp_id=post.wp_id, label=str(post)[:300], intent=move)
    _add(batch, seq, Change.CATEGORY_DELETE, wp_id=p.category.wp_id, label=p.category.name,
         intent={'straggler': move})


def queue_batches(site, *, merges=(), conversions=(), user=None, dry_run=True):
    """One batch per item, in a safe order: merges, then renames, then category conversions."""
    batches = []
    user_fields = {'user_id': getattr(user, 'pk', None), 'username': getattr(user, 'username', '')}
    ordered = sorted(merges, key=lambda m: (m.is_rename, m.pk))
    for merge in ordered:
        preview = preview_merge(merge)
        batches.append(ChangeBatch.objects.create(
            site=site, kind=ChangeBatch.RENAME if merge.is_rename else ChangeBatch.MERGE,
            label=preview.label[:300], dry_run=dry_run, merge=merge, **user_fields))
    for conversion in conversions:
        batches.append(ChangeBatch.objects.create(
            site=site, kind=ChangeBatch.CATEGORY, label=preview_conversion(conversion).label[:300],
            dry_run=dry_run, conversion=conversion, **user_fields))
    return batches
