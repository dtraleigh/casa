"""Shared --site handling for the dtr_* commands. (Django skips modules starting with "_".)"""
from django.core.management.base import CommandError

from ai_lab_dtraleigh.models import MissingCredentials, Site
from ai_lab_dtraleigh.wordpress.client import WordPressClient


def add_site_argument(parser):
    parser.add_argument('--site', required=True, help='Which site: live or dev.')


def get_site(key):
    try:
        return Site.objects.get(key=key)
    except Site.DoesNotExist:
        keys = ', '.join(Site.objects.values_list('key', flat=True)) or 'none (run migrate)'
        raise CommandError(f'No site {key!r}. Sites: {keys}.')


def get_client(site):
    try:
        return WordPressClient.for_site(site)
    except MissingCredentials as exc:
        raise CommandError(str(exc))
