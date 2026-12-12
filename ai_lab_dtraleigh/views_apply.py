"""Phase 5: the Apply tags page. Dry-run the approved posts, then write their tags to WordPress.

Each run is one batch in the change log, where any post can be undone on its own.
"""
from django.conf import settings
from django.contrib import messages
from django.shortcuts import redirect
from django.urls import reverse

from ai_lab_dtraleigh.tagging import enrich
from ai_lab_dtraleigh.views import _render, staff_required
from ai_lab_dtraleigh.views_suggest import _site_or_404
from ai_lab_dtraleigh.wordpress.sync import latest_snapshot

PREVIEW_ROWS = 200          # posts listed on the page; a batch may hold more
SECONDS_PER_POST = 1.2      # a write a second, plus a read for every 15 posts


def _post_filter(request):
    value = request.POST.get('post') or request.GET.get('post') or ''
    return [int(value)] if value.isdigit() else None


@staff_required
def apply_tags_view(request):
    site = _site_or_404(request)
    only = _post_filter(request)
    view = enrich.overview(site, posts=only)
    url = reverse('ai_lab_dtraleigh:apply_tags') + (f'?post={only[0]}' if only else '')

    if request.method == 'POST':
        mode = request.POST.get('mode')
        if mode == 'apply' and not settings.DTR_WP_WRITES_ENABLED:
            messages.error(request, 'Writes are off (DTR_WP_WRITES_ENABLED=False), so only a dry run is possible.')
            return redirect(url)
        limit = request.POST.get('limit', '').strip()
        if limit and (not limit.isdigit() or int(limit) < 1):
            messages.error(request, 'How many posts: leave it empty for all of them, or give a whole number.')
            return redirect(url)
        plans = view.ready[:int(limit)] if limit else view.ready
        try:
            batch = enrich.queue(site, plans, user=request.user, dry_run=mode != 'apply')
        except enrich.EnrichError as exc:
            messages.error(request, str(exc))
            return redirect(url)
        return redirect(reverse('ai_lab_dtraleigh:changes') + f'?run={batch.pk}')

    snapshot = latest_snapshot(site) if site.is_live else None
    return _render(request, 'ai_lab_dtraleigh/tags/apply_tags.html', {
        'view': view,
        'preview': view.ready[:PREVIEW_ROWS],
        'more': max(0, len(view.ready) - PREVIEW_ROWS),
        'only': only,
        'snapshot': snapshot,
        'minutes': max(1, round(len(view.ready) * SECONDS_PER_POST / 60)),
    })
