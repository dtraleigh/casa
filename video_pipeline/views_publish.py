"""Page 4 (review and Publish), the status page, and what's done from it:
Retry, Edit details and Discard. Plus page 1's card thumbnails."""
import logging

from django.contrib import messages
from django.http import FileResponse, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.views.decorators.http import require_GET, require_http_methods, require_POST

from . import folders, frames, jobs, leoandjen, progress, publish
from .access import staff_api, staff_page
from .models import VideoJob, WorkerStatus

logger = logging.getLogger(__name__)


def _named(ids, names, existing):
    """[(name, is_new)] for an album or tag list, with leoandjen's names for the ids."""
    known = {item["id"]: item["name"] for item in existing}
    return [(known.get(pk, f"#{pk}"), False) for pk in ids] + [(name, True) for name in names]


def _worker():
    worker = WorkerStatus.get()
    return {"worker": worker, "worker_ok": bool(worker and worker.running)}


@staff_page
@require_http_methods(["GET", "POST"])
def review_view(request, job_id):
    """Page 4: everything about to happen, and Publish. Publish & upload
    another sends the same POST with then=upload, and goes back to page 1."""
    job = get_object_or_404(VideoJob, pk=job_id)
    if job.state != VideoJob.State.EDITING:
        return redirect(job.continue_url or "video_pipeline:index")
    if request.method == "POST":
        try:
            jobs.publish(job.id)
        except jobs.StateError as exc:
            messages.error(request, str(exc))
            return redirect(job.continue_url or "video_pipeline:index")
        logger.info("Publish clicked for job %s (%s) by %s", job.id, job.original_filename, request.user.username)
        if request.POST.get("then") == "upload":
            # Publish & upload another: this one carries on in the background.
            messages.success(request, f"Publishing {job.display_name}. It's under Unfinished until it's done, "
                                      "so you can upload the next video now.")
            return redirect("video_pipeline:index")
        return redirect("video_pipeline:status", job_id=job.id)

    problems = jobs.publish_problems(job)
    if problems:
        page, message = problems[0]
        messages.info(request, message)
        return redirect(f"video_pipeline:{page}", job_id=job.id)

    options = leoandjen.options()
    archive_name = folders.archive_filename(job.base_name, job.original_filename)
    return render(request, "video_pipeline/review.html", {
        "job": job,
        "albums": _named(job.album_ids, job.new_album_names, options["albums"]),
        "tags": _named(job.tag_ids, job.new_tag_names, options["tags"]),
        "poster_url": f"{reverse('video_pipeline:frame', args=[job.id])}?t={job.poster_time:.3f}&size=preview",
        "poster_size": frames.frame_size(job.probe, frames.SIZES["preview"]),
        "archive_path": (job.delivered_paths.get("archive")
                         or f"{folders.display(job.archive_dir)}\\{archive_name}"),
        "plex_path": job.delivered_paths.get("plex") or f"{folders.display(job.plex_dir)}\\{job.base_name}_n.mp4",
        "rows": progress.rows(job),
        "busy": progress.busy(job),
        "failed": bool(progress.failed_keys(job)),
        "leoandjen_ready": leoandjen.configured(),
        "duplicates": jobs.duplicates(job),
        **_worker(),
    })


@staff_page
@require_GET
def status_view(request, job_id):
    job = get_object_or_404(VideoJob, pk=job_id)
    if job.state not in VideoJob.AFTER_PUBLISH_STATES:
        return redirect(job.continue_url or "video_pipeline:index")
    archive = (job.delivered or {}).get("archive") or {}
    return render(request, "video_pipeline/status.html", {
        "job": job,
        "steps": publish.display_steps(job),
        "paths": job.delivered_paths,
        "archived_at": archive.get("display", "") if archive.get("state") == "done" else "",
        "rows": progress.rows(job),
        "copies_failed": bool(progress.failed_keys(job)),
        "watching": job.state in (VideoJob.State.QUEUED, VideoJob.State.PUBLISHING),
        **_worker(),
    })


def _state_change(request, job_id, change, done_message, then=None):
    try:
        job = change(job_id)
    except VideoJob.DoesNotExist:
        return HttpResponse("No such upload.", status=404)
    except jobs.StateError as exc:
        messages.error(request, str(exc))
        return redirect("video_pipeline:status", job_id=job_id)
    logger.info("%s for job %s by %s", done_message, job_id, request.user.username)
    messages.success(request, done_message)
    if then:
        return redirect(then, job_id=job.id)
    return redirect(job.continue_url or "video_pipeline:index")


@staff_page
@require_POST
def retry_view(request, job_id):
    return _state_change(request, job_id, jobs.retry_publish,
                         "Trying again. The steps that worked aren't repeated.")


@staff_page
@require_POST
def edit_view(request, job_id):
    return _state_change(request, job_id, jobs.edit_details,
                         "Fix the details leoandjen turned down, then publish again.", then="video_pipeline:details")


@staff_page
@require_POST
def discard_view(request, job_id):
    try:
        job, outcome = jobs.discard(job_id, by=request.user.username)
    except VideoJob.DoesNotExist:
        return HttpResponse("No such upload.", status=404)
    except jobs.StateError as exc:
        messages.error(request, str(exc))
        return redirect("video_pipeline:status", job_id=job_id)
    except leoandjen.LeoandjenError as exc:
        messages.error(request, f"Nothing was discarded: Casa couldn't ask leoandjen whether the video got there. {exc}")
        return redirect("video_pipeline:status", job_id=job_id)
    if outcome == "published":
        messages.success(request, f"{job.display_name} was on leoandjen after all, so it's marked published.")
        return redirect("video_pipeline:status", job_id=job.id)
    kept = ((job.delivered or {}).get("archive") or {})
    messages.success(request, f"Discarded {job.display_name}."
                     + (f" The archived original is kept: {kept['display']}" if kept.get("state") == "done" else ""))
    return redirect("video_pipeline:index")


@staff_api
@require_GET
def thumb_view(request, job_id):
    """A published job's card image, for page 1's Recent uploads."""
    path = publish.thumb_path(job_id)
    if not path.exists():
        return HttpResponse("No thumbnail.", status=404, content_type="text/plain")
    response = FileResponse(open(path, "rb"), content_type="image/jpeg")
    response["Cache-Control"] = "private, max-age=86400"
    return response
