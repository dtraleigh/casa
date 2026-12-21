from django.contrib import admin

from .models import VideoJob, WorkerStatus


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


@admin.register(WorkerStatus)
class WorkerStatusAdmin(admin.ModelAdmin):
    """The worker's heartbeat. Written by the worker; read-only here."""
    list_display = ("__str__", "beat_at", "activity", "pid", "started_at", "last_cleanup_at")

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False
