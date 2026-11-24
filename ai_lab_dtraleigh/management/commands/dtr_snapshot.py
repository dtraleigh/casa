"""Save every post's tags and categories, and the tag and category lists, to a JSON file.

    python manage.py dtr_snapshot --site live
    python manage.py dtr_snapshot --site live --output /some/where.json

Read-only. Reads WordPress directly rather than casa's cache, so the file shows
the site as it is right now. Take one before each batch of writes to live.
"""
import json
from pathlib import Path

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.utils import timezone

from ai_lab_dtraleigh.management.commands._site import add_site_argument, get_client, get_site
from ai_lab_dtraleigh.wordpress.client import WordPressError
from ai_lab_dtraleigh.wordpress.sync import fetch_snapshot

DEFAULT_DIR = Path(settings.BASE_DIR) / 'dtraleigh_snapshots'


class Command(BaseCommand):
    help = "Save every post's tags and categories from WordPress to a JSON file. Read-only."

    def add_arguments(self, parser):
        add_site_argument(parser)
        parser.add_argument('--output', help=f'File to write. Default: {DEFAULT_DIR}/<site>-<time>.json')

    def handle(self, *args, **options):
        site = get_site(options['site'])
        client = get_client(site)
        stamp = timezone.localtime().strftime('%Y%m%d-%H%M%S')
        path = Path(options['output']) if options['output'] else DEFAULT_DIR / f'{site.key}-{stamp}.json'
        if path.exists():
            raise CommandError(f'{path} already exists.')

        self.stdout.write(f'Reading {site.name}...')
        try:
            snapshot = fetch_snapshot(site, client)
        except WordPressError as exc:
            raise CommandError(str(exc))

        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(snapshot, indent=1, ensure_ascii=False), encoding='utf-8')
        counts = snapshot['counts']
        self.stdout.write(self.style.SUCCESS(
            f"Saved {counts['posts']} posts, {counts['tags']} tags and {counts['categories']} categories "
            f'to {path}'))
