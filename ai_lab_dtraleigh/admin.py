from django.contrib import admin

from ai_lab_dtraleigh.models import Site, WPCategory, WPPost, WPTag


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
