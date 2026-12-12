"""Write to WordPress: the approved cleanup, the approved review decisions, an undo or a restore. A dry run
unless --commit.

    python manage.py dtr_apply --site dev                    # dry run of the approved cleanup
    python manage.py dtr_apply --site dev --commit           # write it (needs DTR_WP_WRITES_ENABLED=True)
    python manage.py dtr_apply --site dev --enrich           # dry run of the approved posts' tags (Apply tags)
    python manage.py dtr_apply --site dev --enrich --limit 10 --commit
    python manage.py dtr_apply --site dev --batch 12         # run or resume batch 12, as it was created
    python manage.py dtr_apply --site dev --undo 12          # dry run of undoing batch 12
    python manage.py dtr_apply --site dev --undo 12 --post 3832 --commit     # undo one post of batch 12
    python manage.py dtr_apply --site live --restore dtraleigh_snapshots/live-20261206-090000.json
    python manage.py dtr_apply --site live --restore <file> --post 3832 --commit

Each cleanup item runs as its own batch; --enrich and --restore make one batch each. All are recorded in
the change log like the web pages' batches.
"""
import json
from pathlib import Path

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.db.models import Count

from ai_lab_dtraleigh.management.commands._site import add_site_argument, get_client, get_site
from ai_lab_dtraleigh.models import CategoryConversion, Change, ChangeBatch, TagMerge
from ai_lab_dtraleigh.tagging import enrich
from ai_lab_dtraleigh.tagging.apply import BatchError, plan_undo, run_to_end
from ai_lab_dtraleigh.tagging.merge import preview_conversion, preview_merge, queue_batches


class Command(BaseCommand):
    help = 'Write the approved cleanup or review decisions, undo a batch, or restore a snapshot. A dry run unless --commit.'

    def add_arguments(self, parser):
        add_site_argument(parser)
        parser.add_argument('--commit', action='store_true', help='Write to WordPress. Without it, a dry run.')
        target = parser.add_mutually_exclusive_group()
        target.add_argument('--enrich', action='store_true',
                            help='Apply tags: write the approved posts, as the Apply tags page would.')
        target.add_argument('--batch', type=int, help='Run or resume this batch.')
        target.add_argument('--undo', type=int, help='Undo this batch (or, with --post, one post of it).')
        target.add_argument('--restore', metavar='FILE',
                            help="Put every post's tags back as this dtr_snapshot file has them (tags only).")
        parser.add_argument('--limit', type=int, help='With --enrich: only the first N ready posts.')
        parser.add_argument('--post', type=int, metavar='WP_ID',
                            help='With --undo or --restore: only this post (its WordPress ID).')

    def handle(self, *args, **options):
        site = get_site(options['site'])
        commit = options['commit']
        if commit and not settings.DTR_WP_WRITES_ENABLED:
            raise CommandError('--commit needs DTR_WP_WRITES_ENABLED=True in .env.')
        if options['limit'] is not None and not options['enrich']:
            raise CommandError('--limit goes with --enrich.')
        if options['post'] is not None and not (options['undo'] or options['restore']):
            raise CommandError('--post goes with --undo or --restore.')
        client = get_client(site)

        if options['batch']:
            batches = [self._batch(site, options['batch'])]
        elif options['undo']:
            batches = [self._undo(site, options['undo'], options['post'], dry_run=not commit)]
        elif options['enrich']:
            batches = [self._enrich(site, options['limit'], dry_run=not commit)]
        elif options['restore']:
            batches = [self._restore(site, options['restore'], options['post'], dry_run=not commit)]
        else:
            batches = self._queue(site, dry_run=not commit)

        for batch in batches:
            self.stdout.write(f'#{batch.pk} {batch.label}{" (dry run)" if batch.dry_run else ""}')
            try:
                run_to_end(batch, client)
            except BatchError as exc:
                raise CommandError(str(exc))
            counts = dict(batch.changes.values_list('status').annotate(n=Count('id')).order_by())
            summary = ', '.join(f'{n} {s}' for s, n in counts.items()) or 'no changes'
            if batch.status == ChangeBatch.DONE:
                self.stdout.write(self.style.SUCCESS(f'    done: {summary}'))
            else:
                self.stdout.write(self.style.ERROR(f'    stopped: {batch.error} ({summary})'))
                raise CommandError(f'Batch #{batch.pk} stopped. Fix the problem, then run --batch {batch.pk}.')
        if not commit:
            self.stdout.write('Dry run: nothing was sent to WordPress. See the change log for what would be.')

    def _batch(self, site, pk):
        try:
            return ChangeBatch.objects.get(site=site, pk=pk)
        except ChangeBatch.DoesNotExist:
            raise CommandError(f'No batch #{pk} for {site.name}.')

    def _undo(self, site, pk, post_wp_id, *, dry_run):
        original = self._batch(site, pk)
        only = None
        if post_wp_id is not None:
            change = original.changes.filter(change_type=Change.POST_TERMS, wp_id=post_wp_id).first()
            if change is None or original.kind not in ChangeBatch.PER_POST:
                raise CommandError(f'Batch #{pk} has no post {post_wp_id} that can be undone on its own.')
            only = [change]
        try:
            return plan_undo(original, dry_run=dry_run, only=only)
        except BatchError as exc:
            raise CommandError(str(exc))

    def _enrich(self, site, limit, *, dry_run):
        if limit is not None and limit < 1:
            raise CommandError('--limit must be 1 or more.')
        view = enrich.overview(site)
        if view.stopped:
            names = ', '.join(f'#{b.pk}' for b in view.stopped)
            self.stdout.write(self.style.WARNING(
                f'Unfinished Apply tags batch(es) {names}: their posts are left out. Finish them with --batch, '
                'or undo them.'))
        if view.waiting:
            self.stdout.write(f'{len(view.waiting)} approved post(s) wait for a decision in New tags.')
        plans = view.ready[:limit] if limit else view.ready
        try:
            return enrich.queue(site, plans, dry_run=dry_run)
        except enrich.EnrichError as exc:
            raise CommandError(f'{exc} Approve posts on Review or Groups first.')

    def _restore(self, site, path, post_wp_id, *, dry_run):
        try:
            snapshot = json.loads(Path(path).read_text(encoding='utf-8'))
        except (OSError, ValueError) as exc:
            raise CommandError(f"Can't read {path}: {exc}")
        try:
            plan = enrich.plan_restore(site, snapshot, post_wp_id=post_wp_id, dry_run=dry_run)
        except enrich.EnrichError as exc:
            raise CommandError(str(exc))
        self.stdout.write(f'{plan.posts} post(s) in the snapshot. Posts whose tags already match are skipped.')
        if plan.missing:
            gone = ', '.join(f'{name} ({n})' for name, n in plan.missing[:10])
            self.stdout.write(self.style.WARNING(
                f'{len(plan.missing)} tag(s) in the snapshot no longer exist and are left out: {gone}'
                + (', ...' if len(plan.missing) > 10 else '')))
        if plan.created_since:
            self.stdout.write(f'{plan.created_since} tag(s) exist now that the snapshot doesn\'t have. '
                              'Restore leaves them, and leaves reviews as they are.')
        return plan.batch

    def _usable(self, preview, item, dry_run):
        if not preview.ok:
            self.stdout.write(self.style.WARNING(f'Skipping "{preview.label}": {" ".join(preview.problems)}'))
            return False
        unfinished = (ChangeBatch.objects.filter(dry_run=False, undone_at__isnull=True, **item)
                      .exclude(status=ChangeBatch.DONE).first())
        if unfinished and not dry_run:
            self.stdout.write(self.style.WARNING(
                f'Skipping "{preview.label}": batch #{unfinished.pk} for it is unfinished. '
                f'Run --batch {unfinished.pk} to finish it, or --undo {unfinished.pk}.'))
            return False
        return True

    def _queue(self, site, *, dry_run):
        merges = [m for m in TagMerge.objects.filter(site=site, status=TagMerge.APPROVED)
                  if self._usable(preview_merge(m), {'merge': m}, dry_run)]
        conversions = [c for c in CategoryConversion.objects.filter(site=site, status=CategoryConversion.APPROVED)
                       if self._usable(preview_conversion(c), {'conversion': c}, dry_run)]
        if not merges and not conversions:
            raise CommandError('Nothing to apply. Approve items on the Cleanup page first, '
                               'or use --enrich for the approved review decisions.')
        return queue_batches(site, merges=merges, conversions=conversions, dry_run=dry_run)
