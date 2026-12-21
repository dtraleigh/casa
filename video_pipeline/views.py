"""Pages: page 1 (upload box and Unfinished list), the details page, Cancel."""
import logging

from django.conf import settings
from django.contrib import messages
from django.http import Http404, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.http import require_POST

from . import jobs, staging, uploads
from .access import staff_page
from .models import VideoJob

logger = logging.getLogger(__name__)


@staff_page
def index_view(request):
    unfinished = list(VideoJob.objects
                      .exclude(state__in=[VideoJob.State.PUBLISHED, VideoJob.State.CANCELED])
                      .select_related("created_by"))
    for job in unfinished:
        job.disk_bytes = staging.dir_size(job.id)
    return render(request, "video_pipeline/index.html", {
        "unfinished": unfinished,
        "staging_ok": staging.root_ok(),
        "staging_dir": settings.VIDEO_PIPELINE_STAGING_DIR,
        "extensions": uploads.ACCEPTED_EXTENSIONS,
        "max_bytes": settings.VIDEO_PIPELINE_MAX_UPLOAD_BYTES,
    })


@staff_page
def details_view(request, job_id):
    """Page 2. For now, the facts panel: the details form comes in step 4."""
    job = get_object_or_404(VideoJob, pk=job_id)
    if job.state != VideoJob.State.EDITING:
        if job.state == VideoJob.State.UPLOADING:
            messages.info(request, f"{job.display_name} hasn't finished uploading.")
        elif job.state == VideoJob.State.CANCELED:
            messages.info(request, f"{job.display_name} was canceled.")
        return redirect("video_pipeline:index")
    return render(request, "video_pipeline/details.html", {"job": job, "facts": job.facts})


@staff_page
@require_POST
def cancel_view(request, job_id):
    """Cancel a job and delete its staging files. Answers JSON to the upload
    script (Accept: application/json), and redirects to page 1 otherwise."""
    wants_json = "application/json" in request.headers.get("Accept", "")
    try:
        job = jobs.cancel(job_id, by=request.user.username)
    except VideoJob.DoesNotExist:
        raise Http404("No such upload.")
    except jobs.StateError as exc:
        if wants_json:
            return JsonResponse({"error": str(exc)}, status=409)
        messages.error(request, str(exc))
        return redirect("video_pipeline:index")

    if wants_json:
        return JsonResponse({"canceled": str(job.id)})
    messages.success(request, f"Canceled {job.display_name}. Its files are deleted.")
    return redirect("video_pipeline:index")
