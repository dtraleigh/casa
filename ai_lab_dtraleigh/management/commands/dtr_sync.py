"""Copy a site's posts, tags and categories from WordPress into casa. Read-only.

    python manage.py dtr_sync --site live            # only new and changed posts after the first run
    python manage.py dtr_sync --site live --full     # refetch every post
    python manage.py dtr_sync --site live --verify   # then compare casa's counts with WordPress's
"""
from django.core.management.base import BaseCommand, CommandError

from ai_lab_dtraleigh.management.commands._site import add_site_argument, get_client, get_site
from ai_lab_dtraleigh.wordpress.client import WordPressError
from ai_lab_dtraleigh.wordpress.sync import sync_site, verify_cache


class Command(BaseCommand):
    help = "Copy a site's posts, tags and categories from WordPress into casa. Read-only."

    def add_arguments(self, parser):
        add_site_argument(parser)
        parser.add_argument('--full', action='store_true', help='Refetch every post, not only changed ones.')
        parser.add_argument('--verify', action='store_true',
                            help="Afterwards, compare casa's counts with WordPress's own.")

    def handle(self, *args, **options):
        site = get_site(options['site'])
        client = get_client(site)
        self.stdout.write(f'Syncing {site.name}...')
        try:
            stats = sync_site(site, full=options['full'], client=client)
            self.stdout.write(self.style.SUCCESS(stats.summary()))
            if options['verify']:
                self._verify(site, client)
        except WordPressError as exc:
            raise CommandError(str(exc))

    def _verify(self, site, client):
        rows = verify_cache(site, client)
        width = max(len(label) for label, _, _ in rows)
        self.stdout.write(f'\n{"":{width}}  WordPress   casa')
        mismatched = 0
        for label, wordpress, cache in rows:
            same = wordpress == cache
            mismatched += not same
            mark = self.style.SUCCESS('same') if same else self.style.ERROR('DIFFERENT')
            self.stdout.write(f'{label:{width}}  {wordpress:>9}  {cache:>5}  {mark}')
        if mismatched:
            raise CommandError(f'{mismatched} count(s) differ. A post or tag may have changed during '
                               'the sync; run it again.')
