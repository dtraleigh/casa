"""Apply approved merges, renames and category conversions, or undo a batch. A dry run unless --commit.

    python manage.py dtr_apply --site dev                    # dry run of everything approved
    python manage.py dtr_apply --site dev --commit           # write it (needs DTR_WP_WRITES_ENABLED=True)
    python manage.py dtr_apply --site dev --batch 12         # run or resume batch 12, as it was created
    python manage.py dtr_apply --site dev --undo 12          # dry run of undoing batch 12
    python manage.py dtr_apply --site dev --undo 12 --commit

Each item runs as its own batch, recorded in the change log like the web page's.
"""
from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.db.models import Count

from ai_lab_dtraleigh.management.commands._site import add_site_argument, get_client, get_site
from ai_lab_dtraleigh.models import CategoryConversion, ChangeBatch, TagMerge
from ai_lab_dtraleigh.tagging.apply import BatchError, plan_undo, run_to_end
from ai_lab_dtraleigh.tagging.merge import preview_conversion, preview_merge, queue_batches


class Command(BaseCommand):
    help = 'Apply approved tag cleanup, or undo a batch. A dry run unless --commit.'

    def add_arguments(self, parser):
        add_site_argument(parser)
        parser.add_argument('--commit', action='store_true', help='Write to WordPress. Without it, a dry run.')
        target = parser.add_mutually_exclusive_group()
        target.add_argument('--batch', type=int, help='Run or resume this batch.')
        target.add_argument('--undo', type=int, help='Undo this batch.')

    def handle(self, *args, **options):
        site = get_site(options['site'])
        commit = options['commit']
        if commit and not settings.DTR_WP_WRITES_ENABLED:
            raise CommandError('--commit needs DTR_WP_WRITES_ENABLED=True in .env.')
        client = get_client(site)

        if options['batch']:
            batches = [self._batch(site, options['batch'])]
        elif options['undo']:
            try:
                batches = [plan_undo(self._batch(site, options['undo']), dry_run=not commit)]
            except BatchError as exc:
                raise CommandError(str(exc))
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
            raise CommandError('Nothing to apply. Approve items on the Cleanup page first.')
        return queue_batches(site, merges=merges, conversions=conversions, dry_run=dry_run)
