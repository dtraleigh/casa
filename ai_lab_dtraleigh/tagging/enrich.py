"""Phase 5: writes approved review decisions to WordPress, through the change log. Also restores from a snapshot.

A post is ready to apply when its review is approved and it has something to write: tags to add (as the New
tags inbox resolves them) or tags to remove, and no selected new tag still waiting for a decision there.
apply.py writes it as

    tags = (current tags - remove) + add

from the post's tags read again from WordPress just before the write, so a tag added there since the last
sync is kept. New tags are created first, once for the whole batch; if WordPress already has the name, that
tag is used.

As each post lands, its review becomes "applied". A post whose decision changed after the batch was planned
is left alone. Undoing a post (or the batch) puts its review back to "approved", so it can be applied again
or reopened.
"""
from collections import Counter
from dataclasses import dataclass, field

from django.db import transaction
from django.utils import timezone

from ai_lab_dtraleigh.models import Change, ChangeBatch, Review, WPPost, WPTag
from ai_lab_dtraleigh.tagging import review as review_tools
from ai_lab_dtraleigh.tagging.apply import decided_stamp
from ai_lab_dtraleigh.wordpress.sync import SNAPSHOT_FORMAT


class EnrichError(Exception):
    """Nothing can be queued as asked."""


@dataclass
class PostPlan:
    """One approved post: what applying it would write."""
    row: object                 # review.Row
    add: list                   # TagRefs: existing tags, or new ones (wp_id None) to create
    remove: list                # WPTags
    waiting: list               # selected new tags still undecided in New tags

    @property
    def post(self):
        return self.row.post

    @property
    def review(self):
        return self.row.review

    @property
    def new(self):
        return [r for r in self.add if r.is_new]

    @property
    def has_changes(self):
        return bool(self.add or self.remove)

    @property
    def ready(self):
        return self.has_changes and not self.waiting

    def intent(self, placeholders):
        """The change's intent. New tags are named by their placeholder IDs until the batch creates them."""
        add = [placeholders[r.name.casefold()] if r.is_new else r.wp_id for r in self.add]
        refs = [ref for chip in self.row.chips if chip.on for ref in (chip.ref, *chip.also)]
        return {
            'tags': {'add': add, 'remove': [t.wp_id for t in self.remove]},
            'review': self.review.pk,
            'decided_at': decided_stamp(self.review),
            'adds': [review_tools.entry(r) for r in refs],      # recorded as yours once it lands
        }


def plan_for(row):
    return PostPlan(row=row, add=list(row.adds), remove=list(row.removes), waiting=[c.name for c in row.pending_new])


@dataclass
class Overview:
    """A site's approved posts, sorted into what applying would do with each."""
    ready: list = field(default_factory=list)       # PostPlans to write, in order
    waiting: list = field(default_factory=list)     # held back until New tags decides a name
    nothing: list = field(default_factory=list)     # approved, nothing to write (yet)
    busy: list = field(default_factory=list)        # already in a batch that hasn't finished
    stopped: list = field(default_factory=list)     # those batches

    @property
    def adds(self):
        return sum(len(p.add) for p in self.ready)

    @property
    def removes(self):
        return sum(len(p.remove) for p in self.ready)

    @property
    def new_tags(self):
        """{name: posts} for the new tags the ready posts would create, most used first."""
        counts = Counter()
        names = {}
        for plan in self.ready:
            for ref in plan.new:
                counts[ref.name.casefold()] += 1
                names.setdefault(ref.name.casefold(), ref.name)
        return [(names[k], n) for k, n in counts.most_common()]

    @property
    def waiting_names(self):
        counts = Counter(name for plan in self.waiting for name in plan.waiting)
        return counts.most_common()


def unfinished_batches(site):
    """Real Apply tags batches that stopped part-way (or are still running): finish or undo them first."""
    return list(ChangeBatch.objects.filter(site=site, kind=ChangeBatch.ENRICH, dry_run=False, undone_at__isnull=True)
                .exclude(status=ChangeBatch.DONE).order_by('pk'))


def _order(plan):
    review = plan.review
    return (len(plan.post.tags.all()), review.decided_at or timezone.now(), plan.post.wp_id)


def overview(site, *, inbox=None, posts=None):
    """Every approved post of the site (or just `posts`, by pk), sorted into an Overview.
    Ready posts come fewest tags first, then in the order you approved them."""
    inbox = inbox or review_tools.Inbox(site)
    stopped = unfinished_batches(site)
    busy_ids = set(Change.objects.filter(batch__in=stopped, change_type=Change.POST_TERMS, status=Change.PENDING)
                   .values_list('wp_id', flat=True))
    qs = WPPost.objects.filter(site=site, review__status=Review.APPROVED)
    if posts is not None:
        qs = qs.filter(pk__in=posts)
    view = Overview(stopped=stopped)
    for post in review_tools.with_row_data(qs):
        plan = plan_for(review_tools.build_row(post, review_tools.current_suggestion(post),
                                               review_tools.review_of(post), inbox))
        if post.wp_id in busy_ids:
            view.busy.append(plan)
        elif not plan.has_changes:
            view.nothing.append(plan)
        elif plan.waiting:
            view.waiting.append(plan)
        else:
            view.ready.append(plan)
    for plans in (view.ready, view.waiting, view.nothing, view.busy):
        plans.sort(key=_order)
    return view


def queue(site, plans, *, user=None, dry_run=True):
    """One Apply tags batch for these posts, planned now: new tags first, then each post. Returns the batch."""
    plans = [p for p in plans if p.ready]
    if not plans:
        raise EnrichError('No post is ready to apply.')
    if len(plans) == 1:
        label = f'Apply tags to "{plans[0].post.title or plans[0].post.wp_id}"'
    else:
        label = f'Apply tags to {len(plans)} posts'
    with transaction.atomic(using='ai_lab'):
        batch = ChangeBatch.objects.create(
            site=site, kind=ChangeBatch.ENRICH, label=label[:300], dry_run=dry_run, prepared_at=timezone.now(),
            user_id=getattr(user, 'pk', None), username=getattr(user, 'username', '') or '')
        seq, placeholders = 0, {}
        for plan in plans:
            for ref in plan.new:
                key = ref.name.casefold()
                if key in placeholders:
                    continue
                placeholders[key] = -(len(placeholders) + 1)      # resolved to the new tag's ID once it exists
                seq += 1
                Change.objects.create(batch=batch, seq=seq, change_type=Change.TAG_CREATE, label=ref.name[:300],
                                      intent={'name': ref.name, 'placeholder': placeholders[key]})
        for plan in plans:
            seq += 1
            Change.objects.create(batch=batch, seq=seq, change_type=Change.POST_TERMS, wp_id=plan.post.wp_id,
                                  label=str(plan.post)[:300], intent=plan.intent(placeholders))
    return batch


def applied_change(post):
    """The Apply tags change that last wrote this post and hasn't been undone, or None."""
    return (Change.objects.filter(batch__site=post.site, batch__kind=ChangeBatch.ENRICH, batch__dry_run=False,
                                  batch__undone_at__isnull=True, change_type=Change.POST_TERMS, wp_id=post.wp_id,
                                  status=Change.DONE, undone_at__isnull=True)
            .select_related('batch').order_by('-applied_at', '-pk').first())


# -- restoring from a snapshot -----------------------------------------------------------

@dataclass
class RestorePlan:
    batch: object
    posts: int
    missing: list           # [(tag name, posts)] snapshot tags that no longer exist, so can't be put back
    created_since: int      # tags that exist now but weren't in the snapshot (restore leaves them)


def plan_restore(site, snapshot, *, post_wp_id=None, user=None, dry_run=True):
    """A Restore batch that puts every post's tags (or just one post's) back as the snapshot has them.

    Each post's tags are set to exactly the snapshot's, read again from WordPress just before the write, so a
    post that already matches is skipped. A tag deleted since is looked up by its slug (an undo recreates a
    tag with a new ID); one that can't be found is left out and listed. Categories and the tag list itself
    are left as they are, and reviews keep their status."""
    if snapshot.get('format') != SNAPSHOT_FORMAT:
        raise EnrichError('This file is not a dtr_snapshot file.')
    if snapshot.get('site') != site.key:
        raise EnrichError(f'This snapshot is of {snapshot.get("site")!r}, not {site.key!r}.')
    tags_now = {t.wp_id: t for t in WPTag.objects.filter(site=site)}
    by_slug = {t.slug: t.wp_id for t in tags_now.values()}
    then = {t['id']: t for t in snapshot.get('tags', [])}

    def now_id(old):
        if old in tags_now:
            return old
        slug = (then.get(old) or {}).get('slug')
        return by_slug.get(slug) if slug else None

    posts = [p for p in snapshot.get('posts', []) if post_wp_id is None or p['id'] == post_wp_id]
    if not posts:
        raise EnrichError(f'Post {post_wp_id} is not in the snapshot.' if post_wp_id else 'The snapshot has no posts.')
    missing = Counter()
    taken = (snapshot.get('taken_at') or '')[:16].replace('T', ' ')
    label = (f'Restore "{posts[0].get("title") or posts[0]["id"]}" from the snapshot of {taken}' if post_wp_id
             else f'Restore every post\'s tags from the snapshot of {taken}')
    with transaction.atomic(using='ai_lab'):
        batch = ChangeBatch.objects.create(
            site=site, kind=ChangeBatch.RESTORE, label=label[:300], dry_run=dry_run, prepared_at=timezone.now(),
            user_id=getattr(user, 'pk', None), username=getattr(user, 'username', '') or '')
        for seq, item in enumerate(posts, 1):
            ids = set()
            for old in item.get('tags', []):
                new = now_id(old)
                if new is None:
                    missing[(then.get(old) or {}).get('name') or f'tag #{old}'] += 1
                else:
                    ids.add(new)
            Change.objects.create(batch=batch, seq=seq, change_type=Change.POST_TERMS, wp_id=item['id'],
                                  label=(item.get('title') or f'Post {item["id"]}')[:300],
                                  intent={'tags': {'set': sorted(ids)}})
    created_since = len(set(tags_now) - {now_id(i) for i in then})
    return RestorePlan(batch=batch, posts=len(posts), missing=missing.most_common(), created_since=created_since)
