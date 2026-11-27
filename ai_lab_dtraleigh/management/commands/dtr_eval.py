"""Score suggestions against the answer key (posts you tagged by hand). Saves nothing.

    python manage.py dtr_eval --site dev
    python manage.py dtr_eval --site dev --model llama3.1:8b --model qwen2.5:7b
    python manage.py dtr_eval --site dev --rules both --json /tmp/eval.json

Every combination of --model, --prompt and --rules is run on every answer-key post.
"""
import json

from django.core.management.base import BaseCommand, CommandError

from ai_lab_dtraleigh.management.commands._site import add_site_argument, get_site
from ai_lab_dtraleigh.models import GoldenPost
from ai_lab_dtraleigh.tagging import suggest
from ai_lab_dtraleigh.tagging.evaluate import evaluate_holds
from ai_lab_dtraleigh.tagging.prompts import PROMPT_VERSION, PROMPTS


def pct(value):
    return f'{value:.0%}' if value is not None else '  -'


class Command(BaseCommand):
    help = 'Score tag suggestions against the answer key. Saves nothing.'

    def add_arguments(self, parser):
        add_site_argument(parser)
        parser.add_argument('--model', action='append', dest='models', metavar='MODEL',
                            help='An installed Ollama model. Repeat to compare several. Default: DTR_TAGGER_MODEL.')
        parser.add_argument('--prompt', action='append', dest='prompts', choices=sorted(PROMPTS),
                            help=f'Prompt version. Default: {PROMPT_VERSION}.')
        parser.add_argument('--rules', choices=('on', 'off', 'both'), default='on',
                            help='Run with the rules, without them, or both. Default: on.')
        parser.add_argument('--model-implies', choices=('selected', 'held', 'both'),
                            help='Whether a tag implied only through a model pick starts selected or held '
                                 '(unselected). "both" scores each on the same model answers. '
                                 'Default: the current HOLD_MODEL_IMPLIED setting.')
        parser.add_argument('--limit', type=int, help='Only the first N answer-key posts.')
        parser.add_argument('--json', metavar='PATH', help='Also write the full results, post by post, to this file.')
        parser.add_argument('--posts', action='store_true', help='Print each post\'s result too.')

    def handle(self, *args, **options):
        site = get_site(options['site'])
        n = GoldenPost.objects.filter(post__site=site).count()
        if not n:
            raise CommandError(f'{site.name} has no answer-key posts yet. Tag some by hand on their post pages first.')
        rules = {'on': [True], 'off': [False], 'both': [True, False]}[options['rules']]
        holds = {None: [None], 'selected': [False], 'held': [True], 'both': [False, True]}[options['model_implies']]
        reports = []
        for model in options['models'] or [None]:
            for prompt in options['prompts'] or [PROMPT_VERSION]:
                for use_rules in rules:
                    self.stdout.write(f'Running {model or "the default model"}, prompt {prompt}, '
                                      f'rules {"on" if use_rules else "off"} on {min(n, options["limit"] or n)} post(s)...')
                    reports.extend(evaluate_holds(site, model=model, prompt_version=prompt, use_rules=use_rules,
                                                  limit=options['limit'], holds=holds))

        for report in reports:
            self.stdout.write('')
            self.stdout.write(self.style.MIGRATE_HEADING(report.label))
            per_post = report.seconds / report.posts if report.posts else 0
            self.stdout.write(f'  {report.posts} posts, {report.errors} error(s), {per_post:.1f}s per post')
            rows = [('Pre-selected', report.preselected), ('All suggestions', report.everything)]
            if suggest.SHOW_FLAGS:
                rows.append(('Flags', report.flags))
            for name, score in rows:
                self.stdout.write(f'  {name:16} precision {pct(score.precision):>4}  recall {pct(score.recall):>4}  '
                                  f'({score.right} right, {score.wrong} wrong, {score.missed} missed)')
            self.stdout.write(f'  New tags proposed: {report.new_proposed}')
            self.stdout.write('  By source:')
            for source, score in sorted(report.sources.items()):
                self.stdout.write(f'    {source:9} {score.right + score.wrong:4} suggested, '
                                  f'{pct(score.precision):>4} right')
            if report.implies:
                self.stdout.write('  Implies rules that fired (worst first):')
                for rule, score in sorted(report.implies.items(), key=lambda kv: (-kv[1].wrong, kv[1].right, kv[0])):
                    self.stdout.write(f'    {score.right:3} right {score.wrong:3} wrong  {rule}')
            if options['posts']:
                for row in report.rows:
                    self.stdout.write(f'  - {row["post"]} {row["title"][:50]!r}: pre-selected {row["preselected"]}; '
                                      f'unselected {row["unselected"]}' + (f'; ERROR {row["error"]}' if row['error'] else ''))
        if options['json']:
            with open(options['json'], 'w', encoding='utf-8') as fh:
                json.dump([r.as_dict() for r in reports], fh, indent=2)
            self.stdout.write(f'\nWrote {options["json"]}.')
        self.stdout.write('\n"x" in --posts marks a suggestion your answer did not add.')
