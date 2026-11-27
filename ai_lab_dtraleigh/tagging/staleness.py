"""Which suggestions are out of date, what a change costs to fix, and the warnings the pages show.

A suggestion goes stale in one of two ways (see suggest.stale_reasons):

- it needs the model again ("post edited", "prompt changed"): `dtr_suggest --status stale`, about
  seven seconds or more a post, so hours for the whole site;
- only its rules or the post's tags changed ("rules changed", "tags changed"): "Re-apply rules", seconds.
"""
from collections import defaultdict
from dataclasses import dataclass

from django.contrib import messages
from django.db.models import Avg

from ai_lab_dtraleigh.models import Suggestion, WPPost
from ai_lab_dtraleigh.tagging.suggest import NEEDS_REGENERATING, Engine, stale_reasons

DEFAULT_SECONDS_PER_POST = 8.0
PROMPT, RULES = 'prompt', 'rules'


@dataclass
class StaleSummary:
    suggestions: int = 0           # current suggestions on the site
    regenerate: int = 0            # published posts whose suggestion needs the model again
    reapply: int = 0               # suggestions that only need "Re-apply rules"
    seconds_per_post: float = DEFAULT_SECONDS_PER_POST

    @property
    def total(self):
        return self.regenerate + self.reapply

    def hours(self, posts=None):
        """Roughly how long regenerating `posts` (default: the stale ones) takes, in hours."""
        n = self.regenerate if posts is None else posts
        return n * self.seconds_per_post / 3600


def seconds_per_post(site):
    """The average model time of the site's current suggestions, or a default before there are any."""
    ms = (Suggestion.objects.filter(post__site=site, is_current=True).exclude(model='')
          .aggregate(avg=Avg('duration_ms'))['avg'])
    return ms / 1000 if ms else DEFAULT_SECONDS_PER_POST


def stale_summary(site, engine=None):
    """Count the site's out-of-date suggestions, the same way the commands decide what to do.

    `regenerate` counts published posts only, as `dtr_suggest --status stale` does."""
    engine = engine or Engine(site)
    tag_ids = defaultdict(list)
    for post_id, wp_id in (WPPost.tags.through.objects.filter(wppost__site=site)
                           .values_list('wppost_id', 'wptag__wp_id')):
        tag_ids[post_id].append(wp_id)
    summary = StaleSummary(seconds_per_post=seconds_per_post(site))
    suggestions = (Suggestion.objects.filter(post__site=site, is_current=True).select_related('post')
                   .only('post_id', 'status', 'content_hash', 'prompt_hash', 'prompt_version', 'rules_hash',
                         'post_tag_ids', 'post__content_hash', 'post__status'))
    for suggestion in suggestions:
        summary.suggestions += 1
        reasons = set(stale_reasons(suggestion, engine, tag_ids=tag_ids[suggestion.post_id]))
        if reasons & NEEDS_REGENERATING:
            if suggestion.post.status == 'publish':
                summary.regenerate += 1
        elif reasons:
            summary.reapply += 1
    return summary


def describe_hours(hours):
    if hours < 1:
        return f'about {max(1, round(hours * 60))} minutes'
    return f'about {hours:.1f} hours'


def effect_message(kind, site, *, suggestions=None):
    """What a change just did to the suggestions, and what to run. Shown after the change."""
    if kind == PROMPT:
        n = Suggestion.objects.filter(post__site=site, is_current=True, post__status='publish').count() \
            if suggestions is None else suggestions
        hours = describe_hours(n * seconds_per_post(site) / 3600)
        return (f'This changed the prompt, so every suggestion ({n}) is now stale and needs the model again. '
                f'Make any other prompt changes first, then run '
                f'"python manage.py dtr_suggest --site {site.key} --status stale" once ({hours}, best overnight). '
                f'dtr_eval scores may change too.')
    return ('This changed the rules, so the suggestions it affects are out of date. "Re-apply rules" brings them '
            'up to date in seconds, without the model: use the button in the "out of date" banner under the tabs, '
            f'or "python manage.py dtr_suggest --site {site.key} --reapply".')


class ChangeWatch:
    """Compare the rules and prompt before and after a change, and say what the change made stale.

        watch = ChangeWatch(site)
        ...make the change...
        watch.report(request)
    """

    def __init__(self, site):
        self.site = site
        engine = Engine(site)
        self.before = (engine.rules_hash, engine.prompt_hash)

    def changed(self):
        """PROMPT, RULES or None, by what the change touched (a prompt change wins)."""
        engine = Engine(self.site)
        rules_hash, prompt_hash = self.before
        if engine.prompt_hash != prompt_hash:
            return PROMPT
        if engine.rules_hash != rules_hash:
            return RULES
        return None

    def report(self, request):
        kind = self.changed()
        if kind and Suggestion.objects.filter(post__site=self.site, is_current=True).exists():
            messages.warning(request, effect_message(kind, self.site))
        return kind
