from django.contrib import admin

from ai_lab_dtraleigh.models import (
    CategoryConversion, Change, ChangeBatch, GoldenPost, GroupGuess, NewTag, Review, Site, SuggestedTag, Suggestion,
    TagGroup, TagGroupMember, TagMerge, TagRule, WPCategory, WPPost, WPTag,
)


@admin.register(Site)
class SiteAdmin(admin.ModelAdmin):
    list_display = ('name', 'key', 'base_url', 'env_prefix', 'credentials_status', 'last_synced_at')
    fields = ('key', 'name', 'base_url', 'env_prefix', 'credentials_status', 'last_synced_at', 'last_full_sync_at')
    readonly_fields = ('credentials_status', 'last_synced_at', 'last_full_sync_at')

    @admin.display(description='Credentials in .env')
    def credentials_status(self, obj):
        if not obj.env_prefix:
            return '-'
        if obj.has_credentials():
            return f'Set ({obj.user_var}, {obj.password_var})'
        return f'Missing: set {obj.user_var} and {obj.password_var}'


class CacheAdmin(admin.ModelAdmin):
    """The cache is rebuilt by sync, so it is view-only here."""

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(WPTag)
class WPTagAdmin(CacheAdmin):
    list_display = ('name', 'slug', 'count', 'wp_id', 'site')
    list_filter = ('site',)
    search_fields = ('name', 'slug')


@admin.register(WPCategory)
class WPCategoryAdmin(CacheAdmin):
    list_display = ('name', 'slug', 'count', 'wp_id', 'site')
    list_filter = ('site',)
    search_fields = ('name', 'slug')


@admin.register(WPPost)
class WPPostAdmin(CacheAdmin):
    list_display = ('__str__', 'status', 'date_gmt', 'wp_id', 'site')
    list_filter = ('site', 'status')
    search_fields = ('title',)
    date_hierarchy = 'date_gmt'


@admin.register(TagMerge)
class TagMergeAdmin(admin.ModelAdmin):
    list_display = ('signature', 'found_by', 'status', 'final_name', 'decided_by_username', 'site')
    list_filter = ('site', 'found_by', 'status')
    search_fields = ('final_name', 'signature')


@admin.register(CategoryConversion)
class CategoryConversionAdmin(admin.ModelAdmin):
    list_display = ('category_name', 'tag_name', 'fallback_wp_id', 'status', 'site')
    list_filter = ('site', 'status')


class ChangeInline(admin.TabularInline):
    model = Change
    extra = 0
    can_delete = False
    fields = ('seq', 'applied_order', 'change_type', 'wp_id', 'label', 'status', 'before', 'after', 'note')
    readonly_fields = fields

    def has_add_permission(self, request, obj=None):
        return False


@admin.register(ChangeBatch)
class ChangeBatchAdmin(CacheAdmin):
    """The change log is an audit record, so it is view-only here."""
    list_display = ('pk', 'label', 'kind', 'dry_run', 'status', 'username', 'created_at', 'undone_at', 'site')
    list_filter = ('site', 'kind', 'dry_run', 'status')
    search_fields = ('label',)
    inlines = [ChangeInline]


@admin.register(TagRule)
class TagRuleAdmin(admin.ModelAdmin):
    list_display = ('rule_type', 'phrase', 'target_name', 'is_active', 'batch', 'site')
    list_filter = ('site', 'rule_type', 'is_active')
    search_fields = ('phrase', 'target_name', 'text')


class TagGroupMemberInline(admin.TabularInline):
    model = TagGroupMember
    extra = 0
    fields = ('name', 'tag_wp_id', 'description', 'order')


@admin.register(TagGroup)
class TagGroupAdmin(admin.ModelAdmin):
    list_display = ('name', 'max_per_post', 'is_active', 'site')
    list_filter = ('site',)
    inlines = [TagGroupMemberInline]


@admin.register(GroupGuess)
class GroupGuessAdmin(admin.ModelAdmin):
    list_display = ('tag_name', 'member', 'status', 'model', 'decided_by_username', 'group')
    list_filter = ('group__site', 'status')
    search_fields = ('tag_name',)


class SuggestedTagInline(admin.TabularInline):
    model = SuggestedTag
    extra = 0
    can_delete = False
    fields = ('kind', 'name', 'tag_wp_id', 'source', 'selected', 'reason')
    readonly_fields = fields

    def has_add_permission(self, request, obj=None):
        return False


@admin.register(Suggestion)
class SuggestionAdmin(CacheAdmin):
    """Made by the pipeline, so view-only here."""
    list_display = ('post', 'status', 'is_current', 'model', 'prompt_version', 'duration_ms', 'created_at')
    list_filter = ('post__site', 'status', 'is_current', 'model')
    search_fields = ('post__title',)
    raw_id_fields = ('post',)
    inlines = [SuggestedTagInline]


@admin.register(GoldenPost)
class GoldenPostAdmin(admin.ModelAdmin):
    list_display = ('post', 'username', 'updated_at')
    list_filter = ('post__site',)
    raw_id_fields = ('post',)


@admin.register(Review)
class ReviewAdmin(admin.ModelAdmin):
    list_display = ('post', 'status', 'decided_by_username', 'decided_at')
    list_filter = ('post__site', 'status')
    search_fields = ('post__title',)
    raw_id_fields = ('post', 'suggestion')


@admin.register(NewTag)
class NewTagAdmin(admin.ModelAdmin):
    list_display = ('name', 'status', 'final_name', 'merge_name', 'decided_by_username', 'site')
    list_filter = ('site', 'status')
    search_fields = ('name', 'final_name', 'merge_name')
