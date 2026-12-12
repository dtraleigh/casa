import logging
from functools import wraps

import requests
from django.conf import settings
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.core.paginator import Paginator
from django.db.models import Count, Exists, OuterRef, Prefetch, Q
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils.http import url_has_allowed_host_and_scheme
from django.views.decorators.http import require_POST

from ai_lab_dtraleigh.models import (
    GoldenPost, MissingCredentials, Site, SuggestedTag, Suggestion, WPCategory, WPPost, WPTag,
)
from ai_lab_dtraleigh.tagging.review import review_of
from ai_lab_dtraleigh.tagging.suggest import Engine, stale_reasons
from ai_lab_dtraleigh.tools import TOOLS
from ai_lab_dtraleigh.wordpress.client import WordPressError
from ai_lab_dtraleigh.wordpress.sync import RECENT_DAYS, sync_site

logger = logging.getLogger(__name__)

SESSION_SITE_KEY = 'dtraleigh_site'
POSTS_PER_PAGE = 50
SUGGESTION_FILTERS = [
    ('none', 'Not started'), ('suggested', 'Suggested'), ('stale', 'Stale'), ('error', 'Error'),
]


def staff_required(view):
    """Signed in and staff. casa is reachable from the internet, so every page needs both."""
    @wraps(view)
    @login_required
    def wrapper(request, *args, **kwargs):
        if not request.user.is_staff:
            raise PermissionDenied
        return view(request, *args, **kwargs)
    return wrapper


def current_site(request):
    """(the site chosen in this session, all sites). Dev until another is chosen."""
    sites = list(Site.objects.all())
    chosen = request.session.get(SESSION_SITE_KEY)
    site = next((s for s in sites if s.key == chosen), None)
    site = site or next((s for s in sites if s.key == Site.DEV), None) or (sites[0] if sites else None)
    return site, sites


def _render(request, template, context=None):
    site, sites = current_site(request)
    return render(request, template, {
        'site': site,
        'sites': sites,
        'writes_enabled': settings.DTR_WP_WRITES_ENABLED,
        **(context or {}),
    })


def _safe_next(request, default):
    target = request.POST.get('next') or ''
    if url_has_allowed_host_and_scheme(target, allowed_hosts={request.get_host()},
                                       require_https=request.is_secure()):
        return target
    return default


@staff_required
def index_view(request):
    tools = [{'tool': tool, 'url': reverse(tool.url_name)} for tool in TOOLS]
    return _render(request, 'ai_lab_dtraleigh/index.html', {'tools': tools})


@staff_required
@require_POST
def switch_site_view(request):
    key = request.POST.get('site', '')
    if Site.objects.filter(key=key).exists():
        request.session[SESSION_SITE_KEY] = key
    return redirect(_safe_next(request, reverse('ai_lab_dtraleigh:index')))


def _int_param(request, name):
    try:
        return int(request.GET.get(name, ''))
    except ValueError:
        return None


def stale_q(engine):
    """The same checks as stale_reasons, as a filter on current suggestions, except "tags changed", which
    "Re-apply rules" handles."""
    return (~Q(rules_hash=engine.rules_hash) | ~Q(content_hash=OuterRef('content_hash'))
            | (Q(status=Suggestion.SUGGESTED) & (~Q(prompt_hash=engine.prompt_hash)
                                                  | ~Q(prompt_version=engine.prompt_version))))


def filter_posts(request, site):
    """The filters the Posts and Review pages share: (posts, filters, the tag filtered on or None)."""
    posts = WPPost.objects.filter(site=site)
    filters = {
        'status': request.GET.get('status', ''),
        'category': _int_param(request, 'category'),
        'year': _int_param(request, 'year'),
        'tag': request.GET.get('tag', '').strip(),
        'untagged': request.GET.get('untagged') == '1',
        'q': request.GET.get('q', '').strip(),
        'golden': request.GET.get('golden') == '1',
    }
    if filters['status'] in dict(WPPost.STATUS_CHOICES):
        posts = posts.filter(status=filters['status'])
    else:
        filters['status'] = ''
    if filters['category'] is not None:
        posts = posts.filter(categories__wp_id=filters['category'])
    if filters['year'] is not None:
        posts = posts.filter(date_gmt__year=filters['year'])
    tag = None
    if filters['tag']:
        site_tags = WPTag.objects.filter(site=site)
        tag = site_tags.filter(slug=filters['tag']).first() or site_tags.filter(name__iexact=filters['tag']).first()
        posts = posts.filter(tags=tag) if tag else posts.none()
    if filters['untagged']:
        posts = posts.filter(tags__isnull=True)
    if filters['q']:
        posts = posts.filter(title__icontains=filters['q'])
    if filters['golden']:
        posts = posts.filter(golden__isnull=False)
    return posts, filters, tag


def filter_choices(site):
    """What the shared filters offer: statuses with counts, categories, years and every tag name."""
    site_posts = WPPost.objects.filter(site=site)
    status_counts = dict(site_posts.values_list('status').annotate(n=Count('id')).order_by())
    return {
        'statuses': [(value, label, status_counts.get(value, 0)) for value, label in WPPost.STATUS_CHOICES],
        'categories': WPCategory.objects.filter(site=site).order_by('name'),
        'years': [d.year for d in site_posts.datetimes('date_gmt', 'year', order='DESC')],
        'all_tags': WPTag.objects.filter(site=site).order_by('name').values_list('name', flat=True),
    }


@staff_required
def posts_view(request):
    site, _ = current_site(request)
    if site is None:
        return _render(request, 'ai_lab_dtraleigh/tags/posts.html', {'no_site': True})

    site_posts = WPPost.objects.filter(site=site)
    posts, filters, tag = filter_posts(request, site)
    filters['suggestion'] = request.GET.get('suggestion', '')
    engine = Engine(site)
    request.dtr_engine = engine     # the tabs' "out of date" banner reuses it
    current = Suggestion.objects.filter(post=OuterRef('pk'), is_current=True)
    if filters['suggestion'] == 'none':
        posts = posts.filter(~Exists(current))
    elif filters['suggestion'] in (Suggestion.SUGGESTED, Suggestion.ERROR):
        posts = posts.filter(Exists(current.filter(status=filters['suggestion'])))
    elif filters['suggestion'] == 'stale':
        posts = posts.filter(Exists(current.filter(stale_q(engine))))
    else:
        filters['suggestion'] = ''

    posts = posts.select_related('site', 'golden', 'review').prefetch_related(
        Prefetch('tags', queryset=WPTag.objects.order_by('name')),
        Prefetch('categories', queryset=WPCategory.objects.order_by('name')),
        Prefetch('suggestions', queryset=Suggestion.objects.filter(is_current=True).prefetch_related('tags'),
                 to_attr='current_suggestions'),
    )
    page = Paginator(posts, POSTS_PER_PAGE).get_page(request.GET.get('page'))
    rows = list(page.object_list)
    for post in rows:
        post.suggestion = post.current_suggestions[0] if post.current_suggestions else None
        post.stale = (stale_reasons(post.suggestion, engine, tag_ids=[t.wp_id for t in post.tags.all()])
                      if post.suggestion else [])
        post.suggested = ([t for t in post.suggestion.tags.all() if t.kind == SuggestedTag.ADD]
                          if post.suggestion else [])
        post.decision = review_of(post)

    return _render(request, 'ai_lab_dtraleigh/tags/posts.html', {
        'page': page,
        'rows': rows,
        'filters': filters,
        'suggestion_filters': SUGGESTION_FILTERS,
        'suggested_posts': Suggestion.objects.filter(post__site=site, is_current=True).count(),
        'golden_posts': GoldenPost.objects.filter(post__site=site).count(),
        'tag': tag,
        'filtered': any(filters.values()),
        'total_posts': site_posts.count(),
        'untagged_published': site_posts.filter(status='publish', tags__isnull=True).count(),
        'recent_days': RECENT_DAYS,
        **filter_choices(site),
    })


@staff_required
@require_POST
def sync_view(request):
    site, _ = current_site(request)
    back = _safe_next(request, reverse('ai_lab_dtraleigh:posts'))
    if site is None:
        messages.error(request, 'No sites are set up. Run migrate.')
        return redirect(back)
    try:
        if request.POST.get('mode') == 'recent':
            stats = sync_site(site, recent_days=RECENT_DAYS)
        else:
            stats = sync_site(site)
    except MissingCredentials as exc:
        messages.error(request, str(exc))
    except (WordPressError, requests.RequestException) as exc:
        logger.warning('%s: sync failed: %s', site.key, exc)
        messages.error(request, f'Sync of {site.name} failed: {exc}')
    else:
        messages.success(request, f'{site.name}: {stats.summary()}')
    return redirect(back)
