"""The chunked upload: start, chunks, finish. JSON in and out.

The browser sends the file in VIDEO_PIPELINE_CHUNK_BYTES pieces, one request
each, because a single multi-GB request would hit nginx's body limit and
gunicorn's timeout, and a dropped connection would start it over from zero.
Each chunk names its offset. The server accepts a chunk at or before the bytes
it already has (a resend overwrites the same range) and refuses a gap, replying
with the offset it wants next, so the browser can always pick up from there.
"""
import errno
import json
import logging

from django.conf import settings
from django.db import transaction
from django.http import JsonResponse
from django.shortcuts import get_object_or_404
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_GET, require_http_methods, require_POST

from . import extract, jobs, probe, staging, uploads
from .access import staff_api
from .models import VideoJob

logger = logging.getLogger(__name__)


def upload_info(job, resumed=False):
    """What the browser needs to send (or keep sending) a job's file."""
    return {
        "id": str(job.id),
        "filename": job.original_filename,
        "size": job.size,
        "offset": job.bytes_received,
        "state": job.state,
        "chunk_bytes": settings.VIDEO_PIPELINE_CHUNK_BYTES,
        "chunk_url": reverse("video_pipeline:chunk", args=[job.id]),
        "finish_url": reverse("video_pipeline:finish", args=[job.id]),
        "cancel_url": reverse("video_pipeline:cancel", args=[job.id]),
        "resumed": resumed,
    }


def _error(message, status, **extra):
    return JsonResponse({"error": message, **extra}, status=status)


@staff_api
@require_GET
def check_view(request):
    """?filename=&size=: earlier uploads with the same name and size, asked
    when a file is picked, before anything is sent. A warning, never a block."""
    try:
        filename = uploads.clean_filename(request.GET.get("filename"))
        size = int(request.GET.get("size", ""))
    except (TypeError, ValueError):
        return _error("Send the file's name and size.", 400)
    return JsonResponse({"earlier": jobs.earlier_uploads(filename, size)})


@staff_api
@require_POST
def start_view(request):
    """Create a job after checking the file's name and size, and staging's room.
    The optional title is kept for page 2's Name and base filename.

    Picking a file that matches an interrupted upload of yours (same name and
    size) resumes that upload instead of starting a second copy. A title typed
    this time replaces the earlier one; none leaves it as it was.
    """
    try:
        data = json.loads(request.body)
        filename = uploads.clean_filename(data.get("filename"))
        size = data.get("size")
        title, problem = uploads.clean_title(data.get("title"))
    except (ValueError, AttributeError):
        return _error("The request wasn't valid JSON.", 400)

    problem = problem or uploads.check_new_upload(filename, size)
    if problem:
        return _error(problem, 400)
    try:
        staging.check_root()
    except staging.StagingUnavailable as exc:
        logger.error("Upload refused: %s", exc)
        return _error(str(exc), 503)

    existing = (VideoJob.objects
                .filter(created_by=request.user, state=VideoJob.State.UPLOADING,
                        original_filename=filename, size=size)
                .order_by("-last_activity_at").first())
    if existing is not None and staging.job_dir(existing.id).is_dir():
        if title and title != existing.title:
            existing.title = title
            existing.save(update_fields=["title"])
        logger.info("Upload of %s resumed at %s of %s bytes by %s (job %s)",
                    filename, existing.bytes_received, size, request.user.username, existing.id)
        return JsonResponse(upload_info(existing, resumed=True))

    problem = uploads.check_space(size, staging.free_bytes())
    if problem:
        return _error(problem, 507)

    # By id: request.user is a lazy wrapper, which AiLabRouter.allow_relation can't inspect.
    job = VideoJob.objects.create(created_by_id=request.user.pk, original_filename=filename, size=size,
                                  title=title)
    try:
        staging.create_job_dir(job)
    except (OSError, staging.StagingUnavailable) as exc:
        logger.exception("Couldn't create the staging folder for job %s", job.id)
        job.delete()
        return _error(f"Couldn't create the upload's staging folder: {exc}", 503)

    logger.info("Upload of %s (%s bytes) started by %s (job %s)", filename, size, request.user.username, job.id)
    return JsonResponse(upload_info(job), status=201)


@staff_api
@require_http_methods(["GET", "PUT"])
def chunk_view(request, job_id):
    """GET: where the upload stands, for Resume. PUT ?offset=N: one chunk, as
    the raw request body. The body is streamed to disk with request.read(),
    never through request.body, which Django caps at 2.5 MB."""
    if request.method == "GET":
        return JsonResponse(upload_info(get_object_or_404(VideoJob, pk=job_id)))

    chunk_bytes = settings.VIDEO_PIPELINE_CHUNK_BYTES
    try:
        offset = int(request.GET.get("offset", ""))
        length = int(request.META.get("CONTENT_LENGTH") or 0)
    except ValueError:
        return _error("The chunk needs a numeric offset and length.", 400)
    if offset < 0:
        return _error("The offset can't be negative.", 400)
    if not 0 < length <= chunk_bytes:
        return _error(f"A chunk must be between 1 and {chunk_bytes} bytes.", 400)

    with transaction.atomic():
        # The row lock makes chunks for one job land one at a time, and keeps
        # Cancel from deleting the folder mid-write.
        job = get_object_or_404(VideoJob.objects.select_for_update(), pk=job_id)
        if job.state != VideoJob.State.UPLOADING:
            return _error(f"This upload is {job.get_state_display().lower()}, so it takes no more data.",
                          409, state=job.state)
        if offset > job.bytes_received:
            return _error("That chunk would leave a gap.", 409, offset=job.bytes_received)
        if offset + length > job.size:
            return _error("That chunk runs past the end of the file.", 400)

        try:
            written = uploads.write_chunk(staging.part_path(job), offset, request, length)
        except FileNotFoundError:
            return _error("This upload's files are gone from staging. Cancel it and upload again.",
                          409, state=job.state)
        except OSError as exc:
            logger.exception("Writing a chunk of job %s failed", job.id)
            if exc.errno == errno.ENOSPC:
                return _error("The staging disk is full.", 507)
            return _error(f"The server couldn't save the chunk: {exc.strerror or exc}", 500)
        if written != length:
            return _error("The chunk arrived incomplete.", 400, offset=job.bytes_received)

        job.bytes_received = max(job.bytes_received, offset + length)
        job.last_activity_at = timezone.now()
        job.save(update_fields=["bytes_received", "last_activity_at"])
    return JsonResponse({"offset": job.bytes_received, "size": job.size})


@staff_api
@require_POST
def finish_view(request, job_id):
    """After the last chunk: check the size, rename the file, run ffprobe, and
    find the date and GPS (extract.py).

    Not a video: the job ends and its files are deleted. ffprobe unable to
    run: the upload is kept, and Finish can be tried again from page 1.
    Calling Finish again after it worked just answers with the next page.
    """
    with transaction.atomic():
        job = get_object_or_404(VideoJob.objects.select_for_update(), pk=job_id)
        if job.state == VideoJob.State.EDITING:
            return JsonResponse({"next": job.continue_url})
        if job.state != VideoJob.State.UPLOADING:
            return _error(job.error or f"This upload is {job.get_state_display().lower()}.", 409, state=job.state)
        if not job.upload_complete:
            return _error("The upload isn't complete yet.", 409, offset=job.bytes_received)

        part, original = staging.part_path(job), staging.original_path(job)
        if part.exists():
            on_disk = part.stat().st_size
            if on_disk < job.size:
                # Only possible if something outside Casa truncated the file.
                job.bytes_received = on_disk
                job.save(update_fields=["bytes_received"])
                return _error("Part of the upload is missing on the server.", 409, offset=on_disk)
            if on_disk > job.size:
                with open(part, "r+b") as f:
                    f.truncate(job.size)
            part.rename(original)
        elif not original.exists():
            jobs.end_job(job, "The upload's files were missing from staging.")
            return _error("This upload's files are gone from staging. Upload it again.", 409, state=job.state)

        try:
            data = probe.run_ffprobe(original)
        except probe.NotAVideo as exc:
            jobs.end_job(job, f"Not a video Casa can read: {exc}")
            logger.info("Upload %s (%s) isn't a video: %s", job.id, job.original_filename, exc)
            return _error(f"{job.original_filename} isn't a video Casa can read: {exc} "
                          "Its upload has been deleted.", 422, state=job.state)
        except probe.ProbeUnavailable as exc:
            logger.error("Couldn't check upload %s: %s", job.id, exc)
            return _error(f"Couldn't check the video: {exc} The upload is kept. "
                          "Use Finish upload on the Videos page to try again.", 503)

        job.probe = data
        job.detected = extract.detect(data, job.original_filename, job.created_at)
        job.state = VideoJob.State.EDITING
        job.error = ""
        job.last_activity_at = timezone.now()
        job.save(update_fields=["probe", "detected", "state", "error", "last_activity_at"])

    logger.info("Upload %s (%s) finished and checked by %s", job.id, job.original_filename, request.user.username)
    return JsonResponse({"next": job.continue_url})
