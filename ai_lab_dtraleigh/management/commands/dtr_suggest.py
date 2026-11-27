"""Generate tag suggestions in bulk. Writes only to casa's database, never to WordPress.

    python manage.py dtr_suggest --site dev --limit 20            # a first measured run
    python manage.py dtr_suggest --site live                      # overnight, in tmux: every post without one
    python manage.py dtr_suggest --site live --status stale       # regenerate the out-of-date ones
    python manage.py dtr_suggest --site live --post 12791 --post 12700
    python manage.py dtr_suggest --site live --reapply            # re-apply rules only; no model calls

Untagged posts go first, then newest first. Each suggestion is saved as soon as
it's made, so an interrupted run (Ctrl-C) picks up where it stopped when run again.
"""
import time

from django.core.management.base import BaseCommand, CommandError
from django.db.models import Count

from ai_lab_dtraleigh.management.commands._site import add_site_argument, get_site
from ai_lab_dtraleigh.models import Suggestion, WPPost
from ai_lab_dtraleigh.tagging.suggest import NEEDS_REGENERATING, Engine, reapply_site, save, stale_reasons, suggest

STATUSES = ('untouched', 'stale', 'error', 'all')


class Command(BaseCommand):
    help = 'Generate tag suggestions with the local model. Writes only to casa, never to WordPress.'

    def add_arguments(self, parser):
        add_site_argument(parser)
        parser.add_argument('--status', choices=STATUSES, default='untouched',
                            help='untouched: no suggestion yet (the default). stale: made before the post, prompt or '
                                 'rules changed. error: the last try failed. all: every post.')
        parser.add_argument('--limit', type=int, help='Stop after this many posts.')
        parser.add_argument('--post', type=int, action='append', dest='posts', metavar='WP_ID',
                            help='Only this WordPress post ID. Repeat for more.')
        parser.add_argument('--untagged', action='store_true', help='Only posts with no tags.')
        parser.add_argument('--any-status', action='store_true',
                            help='Include drafts, scheduled and private posts too. Otherwise published only.')
        parser.add_argument('--model', help='An Ollama model other than DTR_TAGGER_MODEL.')
        parser.add_argument('--reapply', action='store_true',
                            help='Re-apply the current rules to every suggestion instead. No model calls.')

    def handle(self, *args, **options):
        site = get_site(options['site'])
        engine = Engine(site)
        if options['reapply']:
            n = reapply_site(site, engine=engine, everything=True)
            self.stdout.write(self.style.SUCCESS(f'Re-applied the rules to {n} suggestion(s).'))
            return

        posts = self._posts(site, engine, options)
        total = len(posts)
        if not total:
            self.stdout.write('Nothing to do.')
            return
        self.stdout.write(f'{total} post(s) on {site.name} to suggest for, with {options["model"] or "the default model"}.'
                          ' Ctrl-C stops it; run it again to carry on.')
        done = errors = 0
        started = time.monotonic()
        try:
            for post in posts:
                result = suggest(post, engine, model=options['model'])
                save(result, post)
                done += 1
                errors += bool(result.error)
                elapsed = time.monotonic() - started
                left = (elapsed / done) * (total - done)
                summary = (f'error: {result.error}' if result.error else
                           f'{len(result.added)} suggested, {len(result.preselected)} pre-selected')
                self.stdout.write(f'[{done}/{total}] {post.wp_id} {post.title[:50]!r}: {summary} '
                                  f'({result.duration_ms / 1000:.1f}s; about {left / 60:.0f} min left)')
        except KeyboardInterrupt:
            self.stdout.write(self.style.WARNING('\nStopped. Everything done so far is saved.'))
        elapsed = time.monotonic() - started
        if done:
            self.stdout.write(f'{done} post(s) in {elapsed / 60:.1f} min, {elapsed / done:.1f}s each on average; '
                              f'{errors} error(s).')
        if errors:
            raise CommandError(f'{errors} post(s) failed. Run again with --status error to retry them.')

    def _posts(self, site, engine, options):
        posts = WPPost.objects.filter(site=site).select_related('site').prefetch_related('tags', 'categories')
        if not options['any_status']:
            posts = posts.filter(status='publish')
        if options['posts']:
            posts = posts.filter(wp_id__in=options['posts'])
        if options['untagged']:
            posts = posts.filter(tags__isnull=True)
        current = {s.post_id: s for s in Suggestion.objects.filter(post__site=site, is_current=True)}
        status = options['status'] if not options['posts'] else 'all'
        chosen = []
        for post in posts.annotate(n_tags=Count('tags')).order_by('n_tags', '-date_gmt', '-wp_id'):
            suggestion = current.get(post.pk)
            if status == 'untouched' and suggestion is not None:
                continue
            if status == 'error' and (suggestion is None or suggestion.status != Suggestion.ERROR):
                continue
            if status == 'stale':
                if suggestion is None:
                    continue
                suggestion.post = post
                if not set(stale_reasons(suggestion, engine)) & NEEDS_REGENERATING:
                    continue
            chosen.append(post)
        return chosen[:options['limit']] if options['limit'] else chosen
