"""Pages: page 1 (upload box and Unfinished list), the details page and its
folder pickers, Cancel, Retry for a failed fingerprint or copy, and the
status JSON the details page polls."""
import json
import logging

from django.conf import settings
from django.contrib import messages
from django.db import transaction
from django.http import Http404, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.http import require_GET, require_http_methods, require_POST

from . import details, folders, jobs, leoandjen, progress, staging, uploads
from .access import staff_api, staff_page
from .forms import DetailsForm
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


@staff_page
@require_http_methods(["GET", "POST"])
def details_view(request, job_id):
    """Page 2: the facts and copies, then the details form. Saving keeps the
    job waiting under Unfinished, now as "needs a poster"."""
    job = get_object_or_404(VideoJob, pk=job_id)
    if job.state != VideoJob.State.EDITING:
        if job.state == VideoJob.State.UPLOADING:
            messages.info(request, f"{job.display_name} hasn't finished uploading.")
        elif job.state == VideoJob.State.CANCELED:
            messages.info(request, f"{job.display_name} was canceled.")
        return redirect("video_pipeline:index")
    details.ensure_detected(job)
    options = leoandjen.options()

    if request.method == "POST":
        form = DetailsForm(request.POST, options=options)
        if form.is_valid():
            saved = details.save(job.id, form.cleaned_data)
            if saved is None:
                messages.error(request, f"{job.display_name} changed in another tab or window, so nothing was saved.")
                return redirect("video_pipeline:index")
            logger.info("Details saved for job %s (%s) by %s", job.id, job.original_filename, request.user.username)
            messages.success(request, "Details saved. The poster picker is the next part to be built.")
            return redirect("video_pipeline:details", job_id=job.id)
        values, notes = {key: form.data.get(key, "") for key in form.fields}, {}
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
            ("archive_dir", "Archive folder", "The original goes here, untouched."),
            ("plex_dir", "Plex folder", "The Plex copy goes here."),
        )
    ]
    worker = WorkerStatus.get()
    return render(request, "video_pipeline/details.html", {
        "job": job,
        "facts": job.facts,
        "variable_rate": "its frame rate varies" in (progress.entry(job, progress.PLEX).get("reasons") or []),
        "rows": progress.rows(job),
        "busy": progress.busy(job),
        "failed": bool(progress.failed_keys(job)),
        "worker": worker,
        "worker_ok": bool(worker and worker.running),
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
        "archive_filename": folders.safe_filename(job.original_filename),
    })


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
