"""Pages: page 1 (upload box and Unfinished list), the details page, Cancel,
Retry for a failed fingerprint or copy, and the status JSON the details page polls."""
import logging

from django.conf import settings
from django.contrib import messages
from django.db import transaction
from django.http import Http404, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.http import require_GET, require_POST

from . import jobs, progress, staging, uploads
from .access import staff_api, staff_page
from .models import VideoJob, WorkerStatus

logger = logging.getLogger(__name__)


@staff_page
def index_view(request):
    unfinished = list(VideoJob.objects
                      .exclude(state__in=[VideoJob.State.PUBLISHED, VideoJob.State.CANCELED])
                      .select_related("created_by"))
    for job in unfinished:
        job.disk_bytes = staging.dir_size(job.id)
        if job.state in VideoJob.WORK_STATES and job.probe:
            job.copies = progress.summary(job)
            job.copies_failed = bool(progress.failed_keys(job))
    worker = WorkerStatus.get()
    return render(request, "video_pipeline/index.html", {
        "unfinished": unfinished,
        "worker": worker,
        "worker_ok": bool(worker and worker.running),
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
    worker = WorkerStatus.get()
    return render(request, "video_pipeline/details.html", {
        "job": job,
        "facts": job.facts,
        "rows": progress.rows(job),
        "busy": progress.busy(job),
        "failed": bool(progress.failed_keys(job)),
        "worker": worker,
        "worker_ok": bool(worker and worker.running),
    })


@staff_api
@require_GET
def status_json_view(request, job_id):
    """What the details page polls every 2 s while the worker has work to do."""
    job = VideoJob.objects.filter(pk=job_id).first()
    if job is None:
        return JsonResponse({"error": "No such upload."}, status=404)
    worker = WorkerStatus.get()
    return JsonResponse({
        "state": job.state,
        "stage": job.stage,
        "encodes": progress.rows(job),
        "busy": progress.busy(job),
        "failed": bool(progress.failed_keys(job)),
        "worker": {"running": bool(worker and worker.running), "activity": worker.activity if worker else ""},
    })


@staff_page
@require_POST
def retry_encode_view(request, job_id):
    """Put a failed fingerprint or copy back in the worker's queue."""
    with transaction.atomic():
        job = get_object_or_404(VideoJob.objects.select_for_update(), pk=job_id)
        failed = progress.failed_keys(job)
        if job.state in VideoJob.WORK_STATES and failed:
            for key in failed:
                job.encodes[key] = {"state": progress.PENDING, "progress": 0}
            job.last_activity_at = timezone.now()
            job.save(update_fields=["encodes", "last_activity_at"])
    if job.state not in VideoJob.WORK_STATES or not failed:
        messages.info(request, f"{job.display_name} has nothing to retry.")
        return redirect(job.continue_url or "video_pipeline:index")
    names = [progress.SHORT_NAMES[key] for key in failed]
    logger.info("Retry of %s for job %s (%s) by %s", ", ".join(names), job.id, job.original_filename,
                request.user.username)
    messages.success(request, f"Trying the {progress.join_phrases(names)} again.")
    return redirect(job.continue_url or "video_pipeline:index")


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
