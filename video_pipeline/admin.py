from django.contrib import admin

from .models import VideoJob


@admin.register(VideoJob)
class VideoJobAdmin(admin.ModelAdmin):
    """For looking into a job. Changing state here skips the file cleanup that
    Cancel does, so use the Videos page for that."""
    list_display = ("display_name", "state", "original_filename", "size", "bytes_received",
                    "created_by", "created_at", "last_activity_at")
    list_filter = ("state",)
    search_fields = ("name", "original_filename", "sha256", "id")
    readonly_fields = ("id", "created_at")
    date_hierarchy = "created_at"
