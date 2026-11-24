"""Propose duplicate tags, renames and category conversions, from casa's copy of the site.

    python manage.py dtr_find_duplicates --site live
    python manage.py dtr_find_duplicates --site live --model    # also ask the local model

The same as "Find candidates" on the Cleanup page. Writes nothing to WordPress.
The model pass can take a minute, which is why it is also offered here.
"""
from django.core.management.base import BaseCommand, CommandError

from ai_lab_dtraleigh.management.commands._site import add_site_argument, get_site
from ai_lab_dtraleigh.models import WPTag
from ai_lab_dtraleigh.tagging.merge import find_candidates


class Command(BaseCommand):
    help = 'Propose duplicate tags, renames and category conversions. Writes nothing to WordPress.'

    def add_arguments(self, parser):
        add_site_argument(parser)
        parser.add_argument('--model', action='store_true', help='Also ask the local model for duplicate groups.')

    def handle(self, *args, **options):
        site = get_site(options['site'])
        if not WPTag.objects.filter(site=site).exists():
            raise CommandError(f'No tags for {site.name} in casa yet. Run dtr_sync --site {site.key} first.')
        try:
            found = find_candidates(site, model_hints=options['model'])
        except Exception as exc:   # Ollama errors come in several types
            raise CommandError(f'Finding candidates failed: {exc}')
        for kind, n in found.items():
            self.stdout.write(f'{kind:10} {n} new')
        self.stdout.write(self.style.SUCCESS('Review them on the Cleanup page.'))
