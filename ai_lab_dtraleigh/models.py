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
    # CASE (a lowercase name to capitalize) is no longer proposed, since case doesn't matter to WordPress;
    # it stays for the decisions already made.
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
    """One run of changes against WordPress: a merge, a rename, a category conversion, applied review
    decisions (Phase 5), a restore from a snapshot, or an undo of one of these."""
    MERGE, RENAME, CATEGORY, UNDO, WRITE_TEST = 'merge', 'rename', 'category', 'undo', 'write_test'
    ENRICH, RESTORE = 'enrich', 'restore'
    KIND_CHOICES = [
        (MERGE, 'Merge'), (RENAME, 'Rename'), (CATEGORY, 'Category to tag'), (UNDO, 'Undo'),
        (WRITE_TEST, 'Write test'), (ENRICH, 'Apply tags'), (RESTORE, 'Restore from a snapshot'),
    ]
    PER_POST = (ENRICH, RESTORE)        # batches of post updates, each of which can be undone on its own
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


# -- Phase 3: rules, tag groups and suggestions -----------------------------------

class TagGroup(models.Model):
    """A set of tags the model picks from as a group, such as the Districts."""
    site = models.ForeignKey(Site, on_delete=models.CASCADE, related_name='tag_groups')
    name = models.CharField(max_length=100)
    description = models.TextField(blank=True, help_text='Goes into the prompt: what the group is and how to choose.')
    max_per_post = models.PositiveSmallIntegerField(null=True, blank=True, help_text='Empty for no limit.')
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['name']
        constraints = [models.UniqueConstraint(fields=['site', 'name'], name='dtr_group_site_name')]

    def __str__(self):
        return self.name


class TagGroupMember(models.Model):
    """A tag in a group. tag_wp_id is empty until the tag exists in WordPress; until then `name` is
    the name it will be created with. Once it exists, WordPress's current name is the one shown."""
    group = models.ForeignKey(TagGroup, on_delete=models.CASCADE, related_name='members')
    tag_wp_id = models.PositiveBigIntegerField('WordPress tag ID', null=True, blank=True)
    name = models.CharField(max_length=200)
    description = models.TextField(blank=True, help_text='Boundaries and landmarks. Goes into the prompt.')
    order = models.PositiveSmallIntegerField(default=0)

    class Meta:
        ordering = ['group', 'order', 'name']

    def __str__(self):
        return self.name


class GroupGuess(models.Model):
    """The model's guess of the group member (district) a place tag belongs to, for mapping tags in bulk.
    Confirming one creates an Implies rule."""
    GUESSED, CONFIRMED, DISMISSED = 'guessed', 'confirmed', 'dismissed'
    STATUS_CHOICES = [(GUESSED, 'To confirm'), (CONFIRMED, 'Rule made'), (DISMISSED, 'No district')]

    group = models.ForeignKey(TagGroup, on_delete=models.CASCADE, related_name='guesses')
    tag_wp_id = models.PositiveBigIntegerField('WordPress tag ID')
    tag_name = models.CharField(max_length=200)
    member = models.ForeignKey(TagGroupMember, on_delete=models.SET_NULL, null=True, blank=True,
                               related_name='guesses', help_text="The model's guess. Empty: not in any.")
    reason = models.TextField(blank=True)
    model = models.CharField(max_length=100, blank=True)
    status = models.CharField(max_length=10, choices=STATUS_CHOICES, default=GUESSED)
    rule = models.ForeignKey('TagRule', on_delete=models.SET_NULL, null=True, blank=True, related_name='guesses')
    decided_by_user_id = models.IntegerField(null=True, blank=True)
    decided_by_username = models.CharField(max_length=150, blank=True)
    decided_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name_plural = 'group guesses'
        ordering = ['tag_name']
        constraints = [models.UniqueConstraint(fields=['group', 'tag_wp_id'], name='dtr_guess_group_tag')]

    def __str__(self):
        return f'{self.tag_name} -> {self.member or "none"}'


class Suggestion(models.Model):
    """Suggested tags for one post. Regenerating makes a new one; only the latest is current."""
    SUGGESTED, ERROR = 'suggested', 'error'
    STATUS_CHOICES = [(SUGGESTED, 'Suggested'), (ERROR, 'Error')]

    post = models.ForeignKey(WPPost, on_delete=models.CASCADE, related_name='suggestions')
    is_current = models.BooleanField(default=True)
    status = models.CharField(max_length=10, choices=STATUS_CHOICES, default=SUGGESTED)
    model = models.CharField(max_length=100, blank=True)
    prompt_version = models.CharField(max_length=20, blank=True)
    # Stale checks: the post's content and tags, the rules applied in code, and what else went into the prompt.
    content_hash = models.CharField(max_length=64, blank=True)
    post_tag_ids = models.JSONField(default=list, blank=True)
    rules_hash = models.CharField(max_length=64, blank=True)
    prompt_hash = models.CharField(max_length=64, blank=True)
    prompt = models.TextField(blank=True)
    raw_output = models.TextField(blank=True)
    dropped = models.JSONField(default=list, blank=True,
                               help_text='Names the model returned that were not on its list, so were left out.')
    error = models.TextField(blank=True)
    duration_ms = models.PositiveIntegerField(null=True, blank=True)
    user_id = models.IntegerField(null=True, blank=True)
    username = models.CharField(max_length=150, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-created_at', '-id']
        constraints = [
            models.UniqueConstraint(fields=['post'], condition=models.Q(is_current=True),
                                    name='dtr_suggestion_one_current'),
        ]
        indexes = [models.Index(fields=['post', 'is_current'], name='dtr_suggestion_current')]

    def __str__(self):
        return f'Suggestion for {self.post}'


class SuggestedTag(models.Model):
    ADD, FLAG = 'add', 'flag'
    KIND_CHOICES = [(ADD, 'Add'), (FLAG, 'Flag an existing tag')]
    RULE, ALIAS, LINK, MENTION, MODEL, INFERRED, NEW = 'rule', 'alias', 'link', 'mention', 'model', 'inferred', 'new'
    SOURCE_CHOICES = [
        (RULE, 'Rule'), (ALIAS, 'Alias'), (LINK, 'Linked in the post'), (MENTION, 'Mentioned'),
        (MODEL, 'Model'), (INFERRED, 'Inferred'), (NEW, 'New tag'),
    ]

    suggestion = models.ForeignKey(Suggestion, on_delete=models.CASCADE, related_name='tags')
    kind = models.CharField(max_length=5, choices=KIND_CHOICES, default=ADD)
    tag_wp_id = models.PositiveBigIntegerField('WordPress tag ID', null=True, blank=True,
                                               help_text='Empty for a tag that does not exist yet.')
    name = models.CharField(max_length=200)
    source = models.CharField(max_length=10, choices=SOURCE_CHOICES)
    reason = models.TextField(blank=True)
    group = models.ForeignKey(TagGroup, on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    selected = models.BooleanField(default=False)
    order = models.PositiveSmallIntegerField(default=0)

    class Meta:
        ordering = ['suggestion', 'kind', 'order', 'id']

    def __str__(self):
        return f'{self.get_kind_display()} {self.name} ({self.source})'

    @property
    def is_new(self):
        return self.tag_wp_id is None


class GoldenPost(models.Model):
    """A post tagged by hand: the answer dtr_eval scores suggestions against.

    base_tag_ids are the post's tags when it was marked. The answer is the full
    set of tags it should have, so additions are tag_wp_ids - base_tag_ids and
    removals are base_tag_ids - tag_wp_ids.
    """
    post = models.OneToOneField(WPPost, on_delete=models.CASCADE, related_name='golden')
    base_tag_ids = models.JSONField(default=list)
    tag_wp_ids = models.JSONField(default=list)
    new_tag_names = models.JSONField(default=list, blank=True)
    notes = models.TextField(blank=True)
    user_id = models.IntegerField(null=True, blank=True)
    username = models.CharField(max_length=150, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-updated_at']

    def __str__(self):
        return f'Answer key: {self.post}'


# -- Phase 4: review ------------------------------------------------------------------

class Review(models.Model):
    """What you decided for one post's tags. Apply tags (Phase 5) writes the approved ones to WordPress.

    Kept apart from the Suggestion, because regenerating or re-applying the rules replaces a suggestion's
    tag rows. Each entry is {"id": WordPress tag ID, "name": ...}, with "id" null for a tag that doesn't
    exist yet; the New tags inbox decides those. tagging/review.py explains how they combine.
    """
    OPEN, APPROVED, SKIPPED, APPLIED = 'open', 'approved', 'skipped', 'applied'
    STATUS_CHOICES = [(OPEN, 'To review'), (APPROVED, 'Approved'), (SKIPPED, 'Skipped'), (APPLIED, 'Applied')]
    FINISHED = (APPROVED, SKIPPED, APPLIED)

    post = models.OneToOneField(WPPost, on_delete=models.CASCADE, related_name='review')
    status = models.CharField(max_length=10, choices=STATUS_CHOICES, default=OPEN)
    add = models.JSONField(default=list, blank=True, help_text='Tags to add.')
    reject = models.JSONField(default=list, blank=True, help_text='Suggestions you turned down.')
    remove = models.JSONField(default=list, blank=True, help_text='Tags the post has that should come off.')
    base_tag_ids = models.JSONField(default=list, blank=True, help_text="The post's tags when you decided.")
    suggestion = models.ForeignKey(Suggestion, on_delete=models.SET_NULL, null=True, blank=True, related_name='+',
                                   help_text='The suggestion you reviewed.')
    offered = models.JSONField(default=list, blank=True,
                               help_text='What was suggested when you approved or skipped, for the Stats page.')
    decided_by_user_id = models.IntegerField(null=True, blank=True)
    decided_by_username = models.CharField(max_length=150, blank=True)
    decided_at = models.DateTimeField(null=True, blank=True)
    applied_at = models.DateTimeField(null=True, blank=True, help_text='When its tags were written to WordPress.')
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-decided_at', '-id']
        indexes = [models.Index(fields=['status'], name='dtr_review_status')]

    def __str__(self):
        return f'{self.get_status_display()}: {self.post}'

    @property
    def is_finished(self):
        return self.status in self.FINISHED


class NewTag(models.Model):
    """A tag name that doesn't exist yet, proposed by the model or typed in review: the New tags inbox.

    One decision covers every post the name was proposed for. `key` is the name normalized the way
    duplicates are found, so "Food Hall" and "food halls" share a decision. A row exists only once
    you decide; undoing the decision deletes it.
    """
    APPROVED, MERGED, REJECTED = 'approved', 'merged', 'rejected'
    STATUS_CHOICES = [(APPROVED, 'Approved'), (MERGED, 'Merged into a tag'), (REJECTED, 'Rejected')]

    site = models.ForeignKey(Site, on_delete=models.CASCADE, related_name='new_tags')
    key = models.CharField(max_length=200)
    name = models.CharField(max_length=200, help_text='The name as proposed.')
    status = models.CharField(max_length=10, choices=STATUS_CHOICES)
    final_name = models.CharField(max_length=200, blank=True,
                                  help_text='Approved: the name to create it with. A rename if it differs.')
    merge_wp_id = models.PositiveBigIntegerField('merged into tag', null=True, blank=True)
    merge_name = models.CharField(max_length=200, blank=True)
    decided_by_user_id = models.IntegerField(null=True, blank=True)
    decided_by_username = models.CharField(max_length=150, blank=True)
    decided_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['name']
        constraints = [models.UniqueConstraint(fields=['site', 'key'], name='dtr_newtag_site_key')]

    def __str__(self):
        return f'{self.name}: {self.get_status_display()}'
