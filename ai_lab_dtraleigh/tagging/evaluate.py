"""Scores the pipeline against the answer key: posts you tagged by hand.

Each answer-key post is run as it was when you marked it (its tags then), and
nothing is saved. A suggestion counts as right if your answer added that tag.

- Pre-selected precision: of the tags that would start selected, how many you kept.
  This is the number that decides how fast review goes.
- Pre-selected recall: of the tags you added, how many were pre-selected.
- All suggestions: the same, counting suggestions that start unselected too.
- By source: how often each source was right, which is what PRESELECT should follow.
"""
import time
from collections import defaultdict
from dataclasses import dataclass, field

from ai_lab_dtraleigh.models import GoldenPost, SuggestedTag
from ai_lab_dtraleigh.tagging.duplicates import normalize
from ai_lab_dtraleigh.tagging.prompts import PROMPT_VERSION
from ai_lab_dtraleigh.tagging.suggest import EMPTY, PRECEDENCE, Engine, build_context, combine, parse_output, suggest

S = SuggestedTag


@dataclass
class Score:
    right: int = 0
    wrong: int = 0
    missed: int = 0

    @property
    def precision(self):
        n = self.right + self.wrong
        return self.right / n if n else None

    @property
    def recall(self):
        n = self.right + self.missed
        return self.right / n if n else None


@dataclass
class Report:
    label: str
    posts: int = 0
    errors: int = 0
    seconds: float = 0.0
    preselected: Score = field(default_factory=Score)
    everything: Score = field(default_factory=Score)
    flags: Score = field(default_factory=Score)
    sources: dict = field(default_factory=lambda: defaultdict(Score))
    new_proposed: int = 0
    rows: list = field(default_factory=list)
    # Each Implies rule that fired, as "A implies B", scored like a source: which rules to keep or turn off.
    implies: dict = field(default_factory=lambda: defaultdict(Score))

    def as_dict(self):
        def score(s):
            return {'right': s.right, 'wrong': s.wrong, 'missed': s.missed,
                    'precision': s.precision, 'recall': s.recall}
        return {'label': self.label, 'posts': self.posts, 'errors': self.errors,
                'seconds_per_post': self.seconds / self.posts if self.posts else None,
                'preselected': score(self.preselected), 'all_suggestions': score(self.everything),
                'flags': score(self.flags), 'new_tags_proposed': self.new_proposed,
                'by_source': {k: score(v) for k, v in sorted(self.sources.items(), key=lambda kv: PRECEDENCE.index(kv[0]))},
                'implies': {k: score(v) for k, v in sorted(self.implies.items())},
                'posts_detail': self.rows}


def evaluate(site, *, model=None, prompt_version=PROMPT_VERSION, use_rules=True, complete=None, limit=None,
             progress=None, hold_model_implied=None):
    """A Report for one combination of model, prompt and rules."""
    return evaluate_holds(site, model=model, prompt_version=prompt_version, use_rules=use_rules, complete=complete,
                          limit=limit, progress=progress, holds=[hold_model_implied])[0]


def evaluate_holds(site, *, model=None, prompt_version=PROMPT_VERSION, use_rules=True, complete=None, limit=None,
                   progress=None, holds=(False, True)):
    """One Report per HOLD_MODEL_IMPLIED setting in `holds`, all scored on the same model answers.

    The model is asked once per post and its answer combined once per setting, so the comparison isn't
    blurred by the model answering a little differently from run to run."""
    engines = [Engine(site, use_rules=use_rules, prompt_version=prompt_version, hold_model_implied=h) for h in holds]
    label = f'{model or "default model"}, prompt {prompt_version}, rules {"on" if use_rules else "off"}'
    reports = [Report(label + (f', model-implied {"held" if e.hold_model_implied else "selected"}'
                               if len(holds) > 1 else '')) for e in engines]
    golden = GoldenPost.objects.filter(post__site=site).select_related('post', 'post__site').order_by('post__wp_id')
    if limit:
        golden = golden[:limit]
    for g in golden:
        started = time.monotonic()
        result = suggest(g.post, engines[0], model=model, complete=complete, tag_ids=g.base_tag_ids)
        seconds = time.monotonic() - started
        parsed = None
        for n, (engine, report) in enumerate(zip(engines, reports)):
            if n == 0:
                items = result.items
            else:
                if parsed is None:
                    parsed = EMPTY if result.error else parse_output(result.raw_output)
                ctx = build_context(g.post, engine, tag_ids=g.base_tag_ids)
                items, _ = combine(ctx, parsed, engine)
            _score_post(report, g, items, result.error, seconds)
            if progress:
                progress(report)
    return reports


def _score_post(report, g, items, error, seconds):
    report.seconds += seconds
    report.posts += 1
    report.errors += bool(error)
    want_ids = set(g.tag_wp_ids) - set(g.base_tag_ids)
    want_new = {normalize(n) for n in g.new_tag_names}
    remove = set(g.base_tag_ids) - set(g.tag_wp_ids)

    def wanted(item):
        if item.ref.wp_id is not None:
            return item.ref.wp_id in want_ids
        return normalize(item.ref.name) in want_new

    adds = [it for it in items if it.kind == S.ADD]
    _score(report.preselected, [it for it in adds if it.selected], wanted, len(want_ids) + len(want_new))
    _score(report.everything, adds, wanted, len(want_ids) + len(want_new))
    for item in adds:
        ok = wanted(item)
        source = report.sources[item.source]
        if ok:
            source.right += 1
        else:
            source.wrong += 1
        for rule in _implied_by(item):
            if ok:
                report.implies[rule].right += 1
            else:
                report.implies[rule].wrong += 1
    report.new_proposed += sum(1 for it in adds if it.source == S.NEW)
    flags = [it for it in items if it.kind == S.FLAG]
    _score(report.flags, flags, lambda it: it.ref.wp_id in remove, len(remove))
    report.rows.append({
        'post': g.post.wp_id, 'title': g.post.title,
        'wanted': sorted([*(str(i) for i in want_ids), *g.new_tag_names]),
        'preselected': [_label(it, wanted) for it in adds if it.selected],
        'unselected': [_label(it, wanted) for it in adds if not it.selected],
        'error': error,
    })


def _implied_by(item):
    """The Implies rules behind a rule suggestion, as "A implies B" (the reason combine() wrote)."""
    if item.source != S.RULE:
        return []
    return [r.rstrip('.') for r in item.reasons if ' implies ' in r]


def _label(item, wanted):
    via = ', '.join(r.split(' implies ')[0] for r in _implied_by(item))
    source = f'{item.source}: {via}' if via else item.source
    if item.held:
        source += ', held'
    return f'{item.ref.name} ({source}){"" if wanted(item) else " x"}'


def _score(score, items, wanted, total_wanted):
    right = sum(1 for it in items if wanted(it))
    score.right += right
    score.wrong += len(items) - right
    score.missed += max(0, total_wanted - right)
