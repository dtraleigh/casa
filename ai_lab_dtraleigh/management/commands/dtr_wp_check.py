"""Check the WordPress connection, the casa Tagger plugin and its REST allowlist.

    python manage.py dtr_wp_check --site dev
    python manage.py dtr_wp_check --site live --sign-in-probes
    python manage.py dtr_wp_check --site dev --write-test   # needs DTR_WP_WRITES_ENABLED=True

Changes nothing unless --write-test is given. Never prints the password.
"""
from django.core.management.base import BaseCommand, CommandError

from ai_lab_dtraleigh.management.commands._site import add_site_argument, get_client, get_site
from ai_lab_dtraleigh.wordpress.checks import run_checks, run_write_test
from ai_lab_dtraleigh.wordpress.client import WordPressError

MARKS = {True: 'PASS', False: 'FAIL', None: ' -- '}


class Command(BaseCommand):
    help = 'Check the WordPress connection and the casa Tagger plugin. Read-only unless --write-test.'

    def add_arguments(self, parser):
        add_site_argument(parser)
        parser.add_argument('--sign-in-probes', action='store_true',
                            help='Also check that wp-login.php and XML-RPC refuse the account. '
                                 'Wordfence may count each as a failed sign-in.')
        parser.add_argument('--write-test', action='store_true',
                            help='Dev only: the tag-update round trip. Makes real changes, then undoes them.')

    def handle(self, *args, **options):
        site = get_site(options['site'])
        client = get_client(site)
        if options['write_test'] and site.is_live:
            raise CommandError('--write-test runs on dev only.')

        self.stdout.write(f'Checking {site.name} ({site.base_url}) as {site.user_var} from .env')
        try:
            results = run_checks(client, sign_in_probes=options['sign_in_probes'])
        except WordPressError as exc:
            raise CommandError(str(exc))

        failed = [c for c in results if c.ok is False]
        if options['write_test']:
            if failed:
                self.stdout.write(self.style.WARNING('Skipping the write test because a check failed.'))
            else:
                self.stdout.write(f'Running the write test on {site.name}...')
                results += run_write_test(client, site)

        group = None
        for check in results:
            if check.group != group:
                group = check.group
                self.stdout.write(f'\n== {group}')
            style = {True: self.style.SUCCESS, False: self.style.ERROR}.get(check.ok, lambda s: s)
            self.stdout.write(f'  {style(MARKS[check.ok])}  {check.name}')
            if check.detail:
                self.stdout.write(f'        {check.detail}')

        failed = [c for c in results if c.ok is False]
        passed = sum(1 for c in results if c.ok)
        self.stdout.write(f'\n{passed} passed, {len(failed)} failed, '
                          f'{len(results) - passed - len(failed)} not applicable. {client.request_count} requests.')
        if failed:
            raise CommandError(f'{len(failed)} check(s) failed.')
