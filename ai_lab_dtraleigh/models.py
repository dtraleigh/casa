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


# -- Phase 2: tag cleanup, the change log and undo ------------------------------

class TagMerge(models.Model):
    """A group of tags to merge into one, or (with a single tag) a rename.

    Holds WordPress IDs rather than links to WPTag, because merged tags are
    deleted and the record has to outlive them.
    """
    EXACT, TYPO, MODEL, MANUAL, CASE, RENAME = 'exact', 'typo', 'model', 'manual', 'case', 'rename'
    FOUND_BY_CHOICES = [
        (EXACT, 'Exact match'), (TYPO, 'Typo'), (MODEL, 'Model hint'), (MANUAL, 'Manual'),
        (CASE, 'Capitalization'), (RENAME, 'Rename'),
    ]
    PROPOSED, LATER, APPROVED, DISMISSED, APPLIED, UNDONE = (
        'proposed', 'later', 'approved', 'dismissed', 'applied', 'undone')
    STATUS_CHOICES = [
        (PROPOSED, 'To review'), (LATER, 'Later'), (APPROVED, 'Approved'),
        (DISMISSED, 'Not duplicates'), (APPLIED, 'Applied'), (UNDONE, 'Undone'),
    ]

    site = models.ForeignKey(Site, on_delete=models.CASCADE, related_name='merges')
    found_by = models.CharField(max_length=10, choices=FOUND_BY_CHOICES)
    status = models.CharField(max_length=10, choices=STATUS_CHOICES, default=PROPOSED)
    tag_wp_ids = models.JSONField(help_text='WordPress IDs of every tag in the group, sorted.')
    # Remembers a decision: a group with the same tags is never proposed twice.
    signature = models.CharField(max_length=500)
    keeper_wp_id = models.PositiveBigIntegerField('tag to keep', null=True, blank=True)
    final_name = models.CharField(max_length=200, blank=True)
    reason = models.TextField(blank=True)
    decided_by_user_id = models.IntegerField(null=True, blank=True)
    decided_by_username = models.CharField(max_length=150, blank=True)
    decided_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['created_at', 'id']
        constraints = [
            models.UniqueConstraint(fields=['site', 'signature'], name='dtr_merge_site_signature'),
        ]

    def __str__(self):
        return f'{self.get_found_by_display()}: {self.signature}'

    @property
    def is_rename(self):
        return len(self.tag_wp_ids) == 1


class CategoryConversion(models.Model):
    """Turning a category into a tag with the same name (the categories decision, option B)."""
    PROPOSED, APPROVED, DISMISSED, APPLIED, UNDONE = 'proposed', 'approved', 'dismissed', 'applied', 'undone'
    STATUS_CHOICES = [
        (PROPOSED, 'To review'), (APPROVED, 'Approved'), (DISMISSED, 'Keep as a category'),
        (APPLIED, 'Applied'), (UNDONE, 'Undone'),
    ]

    site = models.ForeignKey(Site, on_delete=models.CASCADE, related_name='category_conversions')
    category_wp_id = models.PositiveBigIntegerField()
    category_name = models.CharField(max_length=200)
    tag_name = models.CharField(max_length=200)
    # Where a post goes if this was its only category. WordPress requires one.
    fallback_wp_id = models.PositiveBigIntegerField(null=True, blank=True)
    status = models.CharField(max_length=10, choices=STATUS_CHOICES, default=PROPOSED)
    decided_by_user_id = models.IntegerField(null=True, blank=True)
    decided_by_username = models.CharField(max_length=150, blank=True)
    decided_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['category_name']
        constraints = [
            models.UniqueConstraint(fields=['site', 'category_wp_id'], name='dtr_conversion_site_category'),
        ]

    def __str__(self):
        return f'{self.category_name} -> tag {self.tag_name}'


class ChangeBatch(models.Model):
    """One run of changes against WordPress: a merge, a rename, a category conversion or an undo."""
    MERGE, RENAME, CATEGORY, UNDO, WRITE_TEST = 'merge', 'rename', 'category', 'undo', 'write_test'
    KIND_CHOICES = [
        (MERGE, 'Merge'), (RENAME, 'Rename'), (CATEGORY, 'Category to tag'), (UNDO, 'Undo'),
        (WRITE_TEST, 'Write test'),
    ]
    QUEUED, RUNNING, DONE, FAILED = 'queued', 'running', 'done', 'failed'
    STATUS_CHOICES = [(QUEUED, 'Queued'), (RUNNING, 'Running'), (DONE, 'Done'), (FAILED, 'Stopped')]

    site = models.ForeignKey(Site, on_delete=models.CASCADE, related_name='batches')
    kind = models.CharField(max_length=12, choices=KIND_CHOICES)
    label = models.CharField(max_length=300)
    dry_run = models.BooleanField(default=True)
    status = models.CharField(max_length=10, choices=STATUS_CHOICES, default=QUEUED)
    merge = models.ForeignKey(TagMerge, on_delete=models.SET_NULL, null=True, blank=True, related_name='batches')
    conversion = models.ForeignKey(CategoryConversion, on_delete=models.SET_NULL, null=True, blank=True,
                                   related_name='batches')
    undo_of = models.ForeignKey('self', on_delete=models.SET_NULL, null=True, blank=True, related_name='undos')
    user_id = models.IntegerField(null=True, blank=True)
    username = models.CharField(max_length=150, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    prepared_at = models.DateTimeField(null=True, blank=True)
    started_at = models.DateTimeField(null=True, blank=True)
    finished_at = models.DateTimeField(null=True, blank=True)
    undone_at = models.DateTimeField(null=True, blank=True)
    error = models.TextField(blank=True)
    # IDs of terms created while the batch ran, keyed by the ID the plan used:
    # {"tags:-1": 5120} for a new tag, {"tags:57": 5121} for a deleted tag that an undo recreated.
    remap = models.JSONField(default=dict, blank=True)
    # Changes to casa's own data (alias rules) that an undo reverses.
    local_changes = models.JSONField(default=list, blank=True)
    # Keeps two browser tabs from running the same batch at once.
    locked_until = models.DateTimeField(null=True, blank=True)

    class Meta:
        verbose_name_plural = 'change batches'
        ordering = ['-created_at', '-id']

    def __str__(self):
        return f'#{self.pk} {self.label}'


class Change(models.Model):
    POST_TERMS = 'post_terms'
    TAG_CREATE, TAG_RENAME, TAG_DELETE = 'tag_create', 'tag_rename', 'tag_delete'
    CATEGORY_CREATE, CATEGORY_DELETE = 'category_create', 'category_delete'
    TYPE_CHOICES = [
        (POST_TERMS, 'Post tags and categories'), (TAG_CREATE, 'Create tag'), (TAG_RENAME, 'Rename tag'),
        (TAG_DELETE, 'Delete tag'), (CATEGORY_CREATE, 'Create category'), (CATEGORY_DELETE, 'Delete category'),
    ]
    PENDING, DONE, SKIPPED = 'pending', 'done', 'skipped'
    STATUS_CHOICES = [(PENDING, 'Pending'), (DONE, 'Done'), (SKIPPED, 'Skipped')]

    batch = models.ForeignKey(ChangeBatch, on_delete=models.CASCADE, related_name='changes')
    seq = models.PositiveIntegerField(help_text='Order in the plan.')
    applied_order = models.PositiveIntegerField(null=True, blank=True, help_text='Order it actually ran in.')
    change_type = models.CharField(max_length=20, choices=TYPE_CHOICES)
    wp_id = models.BigIntegerField('WordPress ID', null=True, blank=True)
    label = models.CharField(max_length=300, blank=True)
    intent = models.JSONField(default=dict, blank=True)
    before = models.JSONField(null=True, blank=True)
    after = models.JSONField(null=True, blank=True)
    status = models.CharField(max_length=10, choices=STATUS_CHOICES, default=PENDING)
    note = models.TextField(blank=True)
    applied_at = models.DateTimeField(null=True, blank=True)
    undone_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ['batch', 'seq', 'id']

    def __str__(self):
        return f'{self.get_change_type_display()} {self.label}'


class TagRule(models.Model):
    """Rules for suggesting tags. Phase 2 creates aliases when it merges tags; Phase 3 adds the rest."""
    IMPLIES, ALIAS, NEVER, GUIDANCE = 'implies', 'alias', 'never', 'guidance'
    TYPE_CHOICES = [(IMPLIES, 'Implies'), (ALIAS, 'Alias'), (NEVER, 'Never suggest'), (GUIDANCE, 'Guidance')]

    site = models.ForeignKey(Site, on_delete=models.CASCADE, related_name='rules')
    rule_type = models.CharField(max_length=10, choices=TYPE_CHOICES)
    phrase = models.CharField(max_length=200, blank=True, help_text='Alias: the text that means the target tag.')
    source_wp_id = models.PositiveBigIntegerField(null=True, blank=True)
    target_wp_id = models.PositiveBigIntegerField(null=True, blank=True)
    target_name = models.CharField(max_length=200, blank=True)
    text = models.TextField(blank=True)
    is_active = models.BooleanField(default=True)
    notes = models.CharField(max_length=300, blank=True)
    batch = models.ForeignKey(ChangeBatch, on_delete=models.SET_NULL, null=True, blank=True, related_name='rules',
                              help_text='The merge that created this rule. Undoing the merge removes it.')
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['rule_type', 'phrase']

    def __str__(self):
        return f'{self.get_rule_type_display()}: {self.phrase} => {self.target_name}'
