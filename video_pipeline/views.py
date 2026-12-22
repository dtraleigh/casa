"""Pages: page 1 (upload box and Unfinished list), the details page and its
folder pickers, the poster page and its frames, Cancel, Retry for a failed
fingerprint or copy, and the status JSON the details page polls."""
import json
import logging
import math
from pathlib import PurePath

from django.conf import settings
from django.contrib import messages
from django.db import transaction
from django.http import FileResponse, Http404, HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_GET, require_http_methods, require_POST

from . import details, folders, frames, jobs, leoandjen, progress, publish, staging, uploads
from .access import staff_api, staff_page
from .forms import DetailsForm
from .models import VideoJob, WorkerStatus

logger = logging.getLogger(__name__)

# Page 1's Recent uploads grid.
RECENT_COUNT = 6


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
    recent = list(VideoJob.objects.filter(state=VideoJob.State.PUBLISHED, published_at__isnull=False)
                  .order_by("-published_at")[:RECENT_COUNT])
    for job in recent:
        job.has_thumb = publish.thumb_path(job.id).exists()
    worker = WorkerStatus.get()
    return render(request, "video_pipeline/index.html", {
        "unfinished": unfinished,
        "recent": recent,
        "worker": worker,
        "worker_ok": bool(worker and worker.running),
        "staging_ok": staging.root_ok(),
        "staging_dir": settings.VIDEO_PIPELINE_STAGING_DIR,
        "extensions": uploads.ACCEPTED_EXTENSIONS,
        "max_bytes": settings.VIDEO_PIPELINE_MAX_UPLOAD_BYTES,
        "max_title": uploads.MAX_TITLE,
    })


def _pick_options(existing, selected):
    """<option>s for an album or tag list: leoandjen's, plus any new names
    picked, with the picked ones selected."""
    selected = list(dict.fromkeys(selected))
    options = [{"value": f"id:{item['id']}", "label": item["name"], "new": False} for item in existing]
    known = {option["value"] for option in options}
    for value in selected:
        if value in known:
            continue
        kind, _, rest = value.partition(":")
        if kind == "new" and rest.strip():
            options.append({"value": value, "label": rest.strip(), "new": True})
        elif kind == "id":
            options.append({"value": value, "label": f"(not in leoandjen: #{rest})", "new": False})
    for option in options:
        option["selected"] = option["value"] in selected
    return options


def _not_editing(request, job):
    """A redirect elsewhere if the job isn't waiting for details or a poster:
    to the status page after Publish, otherwise to page 1."""
    if job.state == VideoJob.State.EDITING:
        return None
    if job.state in VideoJob.AFTER_PUBLISH_STATES:
        return redirect("video_pipeline:status", job_id=job.id)
    if job.state == VideoJob.State.UPLOADING:
        messages.info(request, f"{job.display_name} hasn't finished uploading.")
    elif job.state == VideoJob.State.CANCELED:
        messages.info(request, f"{job.display_name} was canceled.")
    return redirect("video_pipeline:index")


@staff_page
@require_http_methods(["GET", "POST"])
def details_view(request, job_id):
    """Page 2: the facts and copies, then the details form. Next saves and
    goes on to the poster page."""
    job = get_object_or_404(VideoJob, pk=job_id)
    if (elsewhere := _not_editing(request, job)) is not None:
        return elsewhere
    details.ensure_detected(job)
    options = leoandjen.options()

    locked = job.details_locked
    if request.method == "POST":
        data = request.POST.copy()
        if locked:
            # The files are already in these folders, under this name.
            data["archive_dir"], data["plex_dir"], data["base_name"] = job.archive_dir, job.plex_dir, job.base_name
        form = DetailsForm(data, options=options)
        if form.is_valid():
            saved = details.save(job.id, form.cleaned_data)
            if saved is None:
                messages.error(request, f"{job.display_name} changed in another tab or window, so nothing was saved.")
                return redirect("video_pipeline:index")
            logger.info("Details saved for job %s (%s) by %s", job.id, job.original_filename, request.user.username)
            messages.success(request, "Details saved.")
            return redirect("video_pipeline:poster", job_id=job.id)
        values, notes = {key: data.get(key, "") for key in form.fields}, {}
        values["albums"], values["tags"] = request.POST.getlist("albums"), request.POST.getlist("tags")
    else:
        values, notes = details.initial(job)
        form = DetailsForm(initial=values, options=options)

    shot = values.get("date_shot")
    values["date_shot"] = shot.isoformat() if hasattr(shot, "isoformat") else (shot or "")
    try:
        folders.check_root()
        root_problem = ""
    except folders.FolderError as exc:
        root_problem = str(exc)
    pickers = [
        {"field": name, "label": label, "help": help_text, "rel": values.get(name) or "",
         "display": folders.display(values.get(name) or ""), "errors": form[name].errors}
        for name, label, help_text in (
            ("archive_dir", "Archive folder", "The original goes here, under the base filename."),
            ("plex_dir", "Plex folder", "The Plex copy goes here."),
        )
    ]
    worker = WorkerStatus.get()
    archive_name = folders.archive_filename(values.get("base_name"), job.original_filename)
    return render(request, "video_pipeline/details.html", {
        "job": job,
        "facts": job.facts,
        "variable_rate": "its frame rate varies" in (progress.entry(job, progress.PLEX).get("reasons") or []),
        "rows": progress.rows(job),
        "busy": progress.busy(job),
        "failed": bool(progress.failed_keys(job)),
        "worker": worker,
        "worker_ok": bool(worker and worker.running),
        "duplicates": jobs.duplicates(job),
        "form": form,
        "values": values,
        "notes": notes,
        "options": options,
        "album_options": _pick_options(options["albums"], values.get("albums") or []),
        "tag_options": _pick_options(options["tags"], values.get("tags") or []),
        "date_candidates": (job.detected or {}).get("dates", []),
        "gps": (job.detected or {}).get("gps"),
        "pickers": pickers,
        "root_problem": root_problem,
        "locked": locked,
        "archive_filename": archive_name,
        "archive_extension": PurePath(archive_name).suffix,
        # With a title from page 1, the base filename follows Date taken
        # while it still reads "<title> - <date>" (details.js).
        "title_base": details.title_parts(job.title) if job.title and not locked else None,
    })


def _seconds(text):
    """A time from the browser, in seconds, or None if it isn't one."""
    try:
        value = float(text)
    except (TypeError, ValueError):
        return None
    return value if math.isfinite(value) else None


def _clock(seconds):
    """83.4 -> "1:23.400"."""
    minutes, rest = divmod(seconds, 60)
    return f"{int(minutes)}:{rest:06.3f}"


@staff_page
@require_http_methods(["GET", "POST"])
def poster_view(request, job_id):
    """Page 3: pick the poster frame. Use this frame saves its time; the poster
    itself is rendered at Publish, at the web copy's size."""
    job = get_object_or_404(VideoJob, pk=job_id)
    if (elsewhere := _not_editing(request, job)) is not None:
        return elsewhere
    if not job.probe:
        raise Http404("This upload hasn't been checked yet.")
    data = job.probe
    error = ""
    if request.method == "POST":
        seconds = _seconds(request.POST.get("poster_time"))
        length = frames.duration(data)
        if seconds is None or seconds < 0 or (length and seconds > length):
            error = "Pick a frame inside the video."
        else:
            seconds = frames.clamp(seconds, data)
            with transaction.atomic():
                saved = VideoJob.objects.select_for_update().filter(pk=job.pk, state=VideoJob.State.EDITING).first()
                if saved is None:
                    messages.error(request, f"{job.display_name} changed in another tab or window, so nothing was saved.")
                    return redirect("video_pipeline:index")
                saved.poster_time = seconds
                saved.last_activity_at = timezone.now()
                saved.save(update_fields=["poster_time", "last_activity_at"])
            logger.info("Poster frame for job %s set to %.3f s by %s", job.id, seconds, request.user.username)
            messages.success(request, f"Poster frame saved: {_clock(seconds)}.")
            return redirect("video_pipeline:review", job_id=job.id)

    current = job.poster_time if job.poster_time is not None else frames.default_time(data)
    frame_url = reverse("video_pipeline:frame", args=[job.id])
    preview_w, preview_h = frames.frame_size(data, frames.SIZES["preview"])
    thumb_w, thumb_h = frames.frame_size(data, frames.SIZES["thumb"])
    return render(request, "video_pipeline/poster.html", {
        "job": job,
        "error": error,
        "frame_url": frame_url,
        "current": current,
        "current_clock": _clock(current),
        "duration": frames.duration(data),
        "last_time": frames.last_frame_time(data),
        "fps": frames.fps(data),
        "frame_step": 1 / frames.fps(data),
        "saved": job.poster_time is not None,
        "preview_size": (preview_w, preview_h),
        "thumb_size": (thumb_w, thumb_h),
        "filmstrip": [{"t": t, "clock": _clock(t)} for t in frames.filmstrip_times(data)],
    })


@staff_api
@require_GET
def frame_view(request, job_id):
    """A JPEG of the frame nearest ?t= (seconds), ?size=thumb or preview. Cached in staging."""
    job = VideoJob.objects.filter(pk=job_id, state__in=VideoJob.STAGED_STATES).first()
    if job is None:
        return HttpResponse("No such upload.", status=404, content_type="text/plain")
    seconds = _seconds(request.GET.get("t", "0"))
    if seconds is None:
        return HttpResponse("t must be a number of seconds.", status=400, content_type="text/plain")
    try:
        path = frames.render(job, seconds, request.GET.get("size", "thumb"))
    except frames.FrameError as exc:
        if exc.status >= 500:
            logger.warning("Frame at %s s of job %s failed: %s", seconds, job.id, exc)
        return HttpResponse(str(exc), status=exc.status, content_type="text/plain")
    response = FileResponse(open(path, "rb"), content_type="image/jpeg")
    # The frame at a given time never changes while the job exists.
    response["Cache-Control"] = "private, max-age=86400"
    return response


@staff_api
@require_GET
def folders_view(request):
    """A folder's subfolders, for the pickers. Folders only, never files."""
    try:
        return JsonResponse(folders.listing(request.GET.get("path", "")))
    except folders.FolderError as exc:
        return JsonResponse({"error": str(exc)}, status=400)


@staff_api
@require_POST
def folder_new_view(request):
    """{"parent": "2026", "name": "Christmas"}: make the folder, answer with its listing."""
    try:
        payload = json.loads(request.body or b"{}")
        parent, name = str(payload.get("parent", "")), str(payload.get("name", ""))
    except (ValueError, AttributeError):
        return JsonResponse({"error": "Send JSON: {parent, name}."}, status=400)
    try:
        created = folders.create(parent, name)
        listing = folders.listing(created)
    except folders.FolderError as exc:
        return JsonResponse({"error": str(exc)}, status=400)
    logger.info("Folder %s created by %s", folders.display(created), request.user.username)
    return JsonResponse(listing, status=201)


@staff_api
@require_GET
def status_json_view(request, job_id):
    """What the details, review and status pages poll every 2 s while the
    worker has work to do. `duplicates` appears once the fingerprint is done."""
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
        "publish": {"steps": publish.display_steps(job), "error": job.error, "field_errors": job.field_errors},
        "duplicates": jobs.duplicates(job),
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
