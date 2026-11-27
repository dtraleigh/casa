"""Set up the Districts tag group, and have the model guess place tags' districts. Writes nothing to WordPress.

    python manage.py dtr_districts --site live --setup
    python manage.py dtr_districts --site live --guess              # every tag not looked at yet
    python manage.py dtr_districts --site live --guess --limit 50
    python manage.py dtr_districts --site live --guess --redo       # guess the unconfirmed ones again

--redo deletes the guesses still "To confirm", so those tags are guessed again, for example after the
district descriptions change. Confirmed guesses (now rules) and ones marked "No district" are kept.

Guesses are only proposals: confirm them on the Districts page, which turns each into an Implies rule.
"""
from django.core.management.base import BaseCommand, CommandError

from ai_lab_dtraleigh.management.commands._site import add_site_argument, get_site
from ai_lab_dtraleigh.models import GroupGuess, WPTag
from ai_lab_dtraleigh.tagging import districts


class Command(BaseCommand):
    help = 'Set up the Districts group and guess districts for place tags. Writes nothing to WordPress.'

    def add_arguments(self, parser):
        add_site_argument(parser)
        parser.add_argument('--setup', action='store_true', help='Create the six districts and the starter rules.')
        parser.add_argument('--guess', action='store_true', help='Ask the model for district guesses.')
        parser.add_argument('--limit', type=int, help='With --guess: at most this many tags.')
        parser.add_argument('--redo', action='store_true',
                            help='With --guess: first delete the guesses still "To confirm", so they are made again. '
                                 'Confirmed and "No district" ones are kept.')
        parser.add_argument('--model', help='An Ollama model other than DTR_TAGGER_MODEL.')

    def handle(self, *args, **options):
        site = get_site(options['site'])
        if not (options['setup'] or options['guess']):
            raise CommandError('Give --setup, --guess or both.')
        if options['redo'] and not options['guess']:
            raise CommandError('--redo goes with --guess.')
        if not WPTag.objects.filter(site=site).exists():
            raise CommandError(f'No tags for {site.name} in casa yet. Run dtr_sync --site {site.key} first.')
        if options['setup']:
            _, made = districts.setup_districts(site)
            self.stdout.write(f'Created {made["districts"]} district(s), {made["implies"]} Implies rule(s) and '
                              f'{made["never"]} Never rule(s).')
        if options['guess']:
            group = districts.districts_group(site)
            if group is None:
                raise CommandError('Set up the districts first: --setup.')
            if options['redo']:
                deleted, _ = group.guesses.filter(status=GroupGuess.GUESSED).delete()
                self.stdout.write(f'Deleted {deleted} unconfirmed guess(es) to make them again.')

            def progress(made, left, seconds):
                self.stdout.write(f'  {made} guessed, {left} left ({seconds:.0f}s for the last call)')

            try:
                made, left = districts.guess_districts(group, limit=options['limit'], model=options['model'],
                                                       progress=progress)
            except Exception as exc:   # Ollama errors come in several types
                raise CommandError(f'The model call failed: {exc}. Guesses so far are saved.')
            self.stdout.write(self.style.SUCCESS(f'{made} guess(es) made, {left} tag(s) left. '
                                                 'Confirm them on the Districts page.'))
