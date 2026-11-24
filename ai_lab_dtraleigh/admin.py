from django.contrib import admin

from ai_lab_dtraleigh.models import (
    CategoryConversion, Change, ChangeBatch, Site, TagMerge, TagRule, WPCategory, WPPost, WPTag,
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
