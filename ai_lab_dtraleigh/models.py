"""DTRaleigh AI Tools: the sites casa talks to, and a local copy of their posts and tags.

Every model here lives in the ai_lab database (AiLabRouter sends every ai_lab_*
app there). WPTag, WPCategory and WPPost are a cache that sync rebuilds from
WordPress; nothing edits them by hand.
"""
import os
import re

from django.core.exceptions import ValidationError
from django.db import models

ENV_PREFIX_RE = re.compile(r'^[A-Z][A-Z0-9_]*$')


class MissingCredentials(Exception):
    """A site's application-password variables aren't set in .env."""


class Site(models.Model):
    """A WordPress site. Credentials are read from .env at runtime, never stored here."""

    LIVE = 'live'
    DEV = 'dev'
    KEY_CHOICES = [(LIVE, 'Live'), (DEV, 'Dev')]

    key = models.CharField(max_length=10, unique=True, choices=KEY_CHOICES)
    name = models.CharField(max_length=100)
    base_url = models.URLField(help_text='The site root, such as https://dtraleigh.com. Must use https.')
    env_prefix = models.CharField(
        max_length=40,
        help_text=(
            "For example DTR_LIVE: casa then reads this site's credentials from "
            'DTR_LIVE_WP_USER and DTR_LIVE_WP_APP_PASSWORD in .env.'
        ),
    )
    last_synced_at = models.DateTimeField(null=True, blank=True)
    last_full_sync_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ['key']

    def __str__(self):
        return self.name

    @property
    def is_live(self):
        return self.key == self.LIVE

    @property
    def user_var(self):
        return f'{self.env_prefix}_WP_USER'

    @property
    def password_var(self):
        return f'{self.env_prefix}_WP_APP_PASSWORD'

    def credentials(self):
        """(username, application password) from the environment."""
        user = os.environ.get(self.user_var, '').strip()
        password = os.environ.get(self.password_var, '').strip()
        missing = [var for var, value in ((self.user_var, user), (self.password_var, password)) if not value]
        if missing:
            raise MissingCredentials(f"Set {' and '.join(missing)} in .env for {self.name}.")
        return user, password

    def has_credentials(self):
        try:
            self.credentials()
        except MissingCredentials:
            return False
        return True

    def edit_url(self, wp_id):
        return f'{self.base_url}/wp-admin/post.php?post={wp_id}&action=edit'

    def clean(self):
        self.base_url = (self.base_url or '').rstrip('/')
        if not self.base_url.startswith('https://'):
            raise ValidationError({'base_url': 'The address must start with https://.'})
        if not ENV_PREFIX_RE.match(self.env_prefix or ''):
            raise ValidationError({'env_prefix': 'Use capital letters, digits and underscores, such as DTR_LIVE.'})


class WPTag(models.Model):
    site = models.ForeignKey(Site, on_delete=models.CASCADE, related_name='tags')
    wp_id = models.PositiveBigIntegerField('WordPress ID')
    name = models.CharField(max_length=200)
    slug = models.CharField(max_length=200)
    description = models.TextField(blank=True)
    count = models.PositiveIntegerField(default=0, help_text="WordPress's count, which includes published posts only.")
    synced_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = 'WordPress tag'
        ordering = ['name']
        constraints = [
            models.UniqueConstraint(fields=['site', 'wp_id'], name='dtr_tag_site_wp_id'),
        ]

    def __str__(self):
        return self.name


class WPCategory(models.Model):
    site = models.ForeignKey(Site, on_delete=models.CASCADE, related_name='categories')
    wp_id = models.PositiveBigIntegerField('WordPress ID')
    name = models.CharField(max_length=200)
    slug = models.CharField(max_length=200)
    description = models.TextField(blank=True)
    parent_wp_id = models.PositiveBigIntegerField('parent WordPress ID', default=0)
    count = models.PositiveIntegerField(default=0, help_text="WordPress's count, which includes published posts only.")
    synced_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = 'WordPress category'
        verbose_name_plural = 'WordPress categories'
        ordering = ['name']
        constraints = [
            models.UniqueConstraint(fields=['site', 'wp_id'], name='dtr_category_site_wp_id'),
        ]

    def __str__(self):
        return self.name


class WPPost(models.Model):
    # The statuses sync fetches. Trashed posts are left out, so they drop out of the cache.
    STATUS_CHOICES = [
        ('publish', 'Published'),
        ('future', 'Scheduled'),
        ('draft', 'Draft'),
        ('pending', 'Pending review'),
        ('private', 'Private'),
    ]

    site = models.ForeignKey(Site, on_delete=models.CASCADE, related_name='posts')
    wp_id = models.PositiveBigIntegerField('WordPress ID')
    title = models.TextField(blank=True)
    status = models.CharField(max_length=20, choices=STATUS_CHOICES)
    # Null for a draft that has never had a date set.
    date_gmt = models.DateTimeField('published', null=True, blank=True)
    modified_gmt = models.DateTimeField('modified', null=True, blank=True)
    link = models.URLField(max_length=500, blank=True)
    categories = models.ManyToManyField(WPCategory, related_name='posts', blank=True)
    tags = models.ManyToManyField(WPTag, related_name='posts', blank=True)
    # The content exactly as stored in WordPress. Kept so the plain text can be
    # rebuilt without another sync, and to check that tag edits never change it.
    content_raw = models.TextField(blank=True)
    content_text = models.TextField(blank=True)
    content_hash = models.CharField(max_length=64, blank=True, help_text='SHA-256 of the raw content.')
    synced_at = models.DateTimeField()

    class Meta:
        verbose_name = 'WordPress post'
        ordering = [models.F('date_gmt').desc(nulls_first=True), '-wp_id']
        constraints = [
            models.UniqueConstraint(fields=['site', 'wp_id'], name='dtr_post_site_wp_id'),
        ]
        indexes = [
            models.Index(fields=['site', 'status'], name='dtr_post_site_status'),
            models.Index(fields=['site', 'date_gmt'], name='dtr_post_site_date'),
        ]

    def __str__(self):
        return self.title or f'Post {self.wp_id}'

    @property
    def edit_url(self):
        return self.site.edit_url(self.wp_id)
