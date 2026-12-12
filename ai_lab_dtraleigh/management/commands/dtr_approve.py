"""Approve every post waiting for review at once, like "Save and approve" on every Groups page. Writes only to
casa's database: nothing reaches WordPress until Apply tags writes the approved posts. A dry run unless --commit.

    python manage.py dtr_approve --site live                              # count: approve each as it shows
    python manage.py dtr_approve --site live --where-suggested            # count: add every suggestion too
    python manage.py dtr_approve --site live --where-suggested --commit   # approve them

As shown: each post gets the tags it shows selected on the Review page (the sources that start selected, New
tags decisions, and your own choices). --where-suggested also adds every suggestion nobody has decided, as
"Add where suggested" on every line of every group would: mentions in the text, model picks held back, and
new tags. Either way, decisions you already made on a post stay, posts whose suggestion failed are left
alone, and any post can be reopened on the Review page.
"""
from django.core.management.base import BaseCommand

from ai_lab_dtraleigh.management.commands._site import add_site_argument, get_site
from ai_lab_dtraleigh.tagging import review as review_tools


class Command(BaseCommand):
    help = 'Approve every post waiting for review at once. Writes only to casa. A dry run unless --commit.'

    def add_arguments(self, parser):
        add_site_argument(parser)
        parser.add_argument('--where-suggested', action='store_true',
                            help='Also add every suggestion nobody has decided ("Add where suggested" everywhere). '
                                 'Without it, each post is approved as it shows.')
        parser.add_argument('--commit', action='store_true', help='Approve them. Without it, only count.')

    def handle(self, *args, **options):
        site = get_site(options['site'])
        where = options['where_suggested']
        r = review_tools.approve_all(site, where_suggested=where, commit=options['commit'])
        out = self.stdout.write
        out(f'{site.name}: {r.posts} post(s) waiting for review'
            + (f', and {r.errors} left alone because their suggestion failed' if r.errors else '') + '.')
        if not r.posts:
            return

        out('')
        out('Tags each way adds, by where the suggestion came from:')
        out(f'  {"Source":<22}{"As shown":>10}{"Where suggested":>17}')
        for source in sorted(set(r.as_shown) | set(r.extra), key=lambda s: -(r.as_shown[s] + r.extra[s])):
            label = review_tools.SOURCE_LABELS.get(source, source)
            out(f'  {label:<22}{r.as_shown[source]:>10}{r.as_shown[source] + r.extra[source]:>17}')
        shown, extra = sum(r.as_shown.values()), sum(r.extra.values())
        out(f'  {"Total":<22}{shown:>10}{shown + extra:>17}')
        out('')

        mode = 'where suggested' if where else 'as shown'
        if r.nothing:
            out(f'{r.nothing} post(s) get no tag {mode}. They are approved with nothing to write, and a tag you '
                'approve later in New tags still reaches them.')
        if r.waiting:
            names = ', '.join(f'{name} ({n})' for name, n in r.waiting.most_common(15))
            more = f', and {len(r.waiting) - 15} more' if len(r.waiting) > 15 else ''
            out(self.style.WARNING(
                f'{r.waiting_posts} post(s) would wait on Apply tags until New tags decides {len(r.waiting)} '
                f'name(s): {names}{more}. Decide them on New tags first, or they are held back.'))
        if r.stale:
            reasons = ', '.join(f'{reason} {n}' for reason, n in r.stale.most_common())
            out(self.style.WARNING(
                f'Some suggestions are out of date ({reasons}). Re-applying the rules first fixes "rules changed" '
                f'and "tags changed" in seconds: python manage.py dtr_suggest --site {site.key} --reapply. '
                '"Post edited" and "prompt changed" need the model again (dtr_suggest --status stale, about '
                '10 seconds a post); approving them as they are is fine if the suggestions still look right.'))

        if options['commit']:
            out(self.style.SUCCESS(f'Approved {r.posts} post(s) {mode}. Nothing was written to WordPress: '
                                   'dry-run and apply them on Apply tags.'))
        else:
            flag = ' --where-suggested' if where else ''
            out(f'Dry run: nothing was saved. To approve them {mode}: '
                f'python manage.py dtr_approve --site {site.key}{flag} --commit')
