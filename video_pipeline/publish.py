"""Publishing a job: the steps after Publish, run by the worker.

Each step's outcome is kept in `job.delivered`, so Retry skips the steps that
already worked:

    {"steps": {"<step>": {"state": "running"|"done"|"failed", "detail": "..."}},
     "poster": {"time": 7.4, "width": 1920, "height": 1080},
     "same_disk": True,
     "archive": {"state": "moving"|"done", "path": "/mnt/...", "display": "\\\\...", "already": False},
     "plex": {"state": "moving"|"done", "path": "...", "display": "..."},
     "leoandjen": {"attempted": True, "id": 12, "url": "https://..."}}

**Never overwrite, never lose a file.** Before a file is moved, the target is
recorded as "moving"; after, as "done". A worker that dies in between finds
the file at its target on the next attempt. A name is checked to be free,
ignoring case as Windows does, right before each rename. When staging and
the archive aren't on the same disk, a file is copied to a hidden
`.<name>.partial`, checked, and only then renamed, so the cloud sync and Plex
only ever see finished files.
"""
import hashlib
import logging
import os
import shutil
import subprocess
import time
from pathlib import Path

from django.conf import settings
from django.utils import timezone

from . import folders, frames, leoandjen, progress, staging
from .interrupts import Abandon, Stop
from .models import VideoJob

logger = logging.getLogger(__name__)

STEPS = (
    ("encodes", "Finishing encodes"),
    ("poster", "Rendering poster"),
    ("check", "Checking destinations"),
    ("archive", "Archiving the original"),
    ("plex", "Moving the Plex copy into place"),
    ("leoandjen", "Publishing to leoandjen.com"),
    ("cleanup", "Cleaning up"),
)
TITLES = dict(STEPS)
FREE_MARGIN = 1024 ** 3  # room left over on the disk, beyond the files themselves
BLOCK = 8 * 1024 * 1024
PROGRESS_SECONDS = 2
THUMB_WIDTH = 480
POSTER_NAME = "poster.jpg"


class StepFailed(Exception):
    def __init__(self, message, field_errors=None):
        super().__init__(message)
        self.field_errors = field_errors or {}


def step_rows(job):
    """Every step with its state, for the status page."""
    steps = (job.delivered or {}).get("steps", {})
    return [{"key": key, "title": title, "state": steps.get(key, {}).get("state", "pending"),
             "detail": steps.get(key, {}).get("detail", "")} for key, title in STEPS]


def display_steps(job):
    """step_rows, with the first step filled in while a queued job waits for its copies."""
    rows = step_rows(job)
    first = rows[0]
    if job.state == VideoJob.State.QUEUED and first["state"] != "done":
        failed = progress.failed_keys(job)
        if failed:
            first["state"] = "failed"
            first["detail"] = (f"The {progress.join_phrases([progress.SHORT_NAMES[k] for k in failed])} failed. "
                               "Retry it below.")
        else:
            first["state"] = "running"
            first["detail"] = progress.summary(job).capitalize()
    return rows


def same_disk():
    """Whether staging and the archive root are on one filesystem, so files
    can be moved by renaming them."""
    return os.stat(staging.root()).st_dev == os.stat(folders.root()).st_dev


def poster_path(job_id):
    return staging.job_dir(job_id) / POSTER_NAME


def thumb_path(job_id):
    return Path(settings.VIDEO_PIPELINE_THUMB_DIR) / f"{job_id}.jpg"


def matching_name(folder, name):
    """The entry in `folder` whose name matches `name` ignoring case, or None."""
    wanted = name.casefold()
    for entry in os.scandir(folder):
        if entry.name.casefold() == wanted:
            return Path(entry.path)
    return None


def free_name(folder, name):
    """`name`, or "name (2).ext", "name (3).ext"..., whichever is free, ignoring case."""
    taken = {entry.name.casefold() for entry in os.scandir(folder)}
    if name.casefold() not in taken:
        return name
    stem, dot, extension = name.rpartition(".")
    if not dot or not stem:
        stem, extension = name, ""
    for n in range(2, 1000):
        candidate = f"{stem} ({n}){'.' + extension if extension else ''}"
        if candidate.casefold() not in taken:
            return candidate
    raise StepFailed(f"Too many files named like {name} in that folder.")


class Publisher:
    def __init__(self, worker, job):
        self.worker = worker
        self.job = job
        self.delivered = dict(job.delivered or {})
        self.delivered.setdefault("steps", {})
        self.last_progress = 0.0
        self.current = None

    # ---- Bookkeeping

    def save(self):
        if not VideoJob.objects.filter(pk=self.job.pk).update(delivered=self.delivered):
            raise Abandon("the job was deleted")
        self.job.delivered = self.delivered

    def set_step(self, key, state, detail=""):
        self.delivered["steps"][key] = {"state": state, "detail": detail}
        self.save()

    def tick(self, detail=None):
        """Called often during long steps: the heartbeat, shutdown, and progress."""
        self.worker.beat()
        if self.worker.stopping:
            raise Stop()
        now = time.monotonic()
        if detail is not None and self.current and now - self.last_progress >= PROGRESS_SECONDS:
            self.last_progress = now
            self.set_step(self.current, "running", detail)

    # ---- Running

    def run(self):
        """Run every step that isn't done. True if the job is now published."""
        for key, title in STEPS:
            if self.delivered["steps"].get(key, {}).get("state") == "done" and key != "check":
                continue
            self.current = key
            self.set_step(key, "running")
            started = time.monotonic()
            try:
                detail = getattr(self, f"step_{key}")() or ""
            except StepFailed as exc:
                self.set_step(key, "failed", str(exc))
                self.fail(f"{title}: {exc}", exc.field_errors)
                logger.warning("Publishing job %s failed at %s: %s", self.job.id, key, exc)
                return False
            self.set_step(key, "done", detail)
            logger.info("Job %s: %s done in %.1f s. %s", self.job.id, title.lower(), time.monotonic() - started, detail)
        self.finish()
        return True

    def interrupted(self):
        """Shutdown: the step in progress goes back to waiting, and so does the job."""
        if self.current:
            self.delivered["steps"].pop(self.current, None)
        VideoJob.objects.filter(pk=self.job.pk).update(delivered=self.delivered, state=VideoJob.State.QUEUED)

    def crashed(self, exc):
        message = f"Unexpected error: {exc}"
        if self.current:
            self.delivered["steps"][self.current] = {"state": "failed", "detail": message}
        VideoJob.objects.filter(pk=self.job.pk).update(
            delivered=self.delivered, state=VideoJob.State.FAILED,
            error=f"{TITLES.get(self.current, 'Publishing')}: {message}")

    def fail(self, message, field_errors):
        VideoJob.objects.filter(pk=self.job.pk).update(
            state=VideoJob.State.FAILED, error=message, field_errors=field_errors)

    def finish(self):
        found = self.delivered.get("leoandjen", {})
        VideoJob.objects.filter(pk=self.job.pk).update(
            state=VideoJob.State.PUBLISHED, published_at=timezone.now(), error="", field_errors={},
            leoandjen_video_id=found.get("id"), leoandjen_url=found.get("url", ""))
        logger.info("Published job %s (%s): %s", self.job.id, self.job.display_name, found.get("url", ""))

    # ---- The steps

    def step_encodes(self):
        for key in progress.KEYS:
            if progress.entry(self.job, key)["state"] != progress.DONE:
                raise StepFailed(f"The {progress.SHORT_NAMES[key]} isn't done.")
        return "The fingerprint and both copies are ready."

    def step_poster(self):
        job = self.job
        if job.poster_time is None:
            raise StepFailed("No poster frame was picked.")
        output = progress.entry(job, progress.WEB).get("output") or {}
        size = (output.get("width"), output.get("height"))
        if not all(size):
            raise StepFailed("The web copy's size isn't known.")
        source = staging.original_path(job)
        target = poster_path(job.id)
        part = target.with_name(f".{POSTER_NAME}.part")
        cmd = frames.frame_command(job.probe, source, job.poster_time, None, part, size=size)
        try:
            result = subprocess.run(cmd, capture_output=True, timeout=frames.FRAME_TIMEOUT, check=False)
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise StepFailed(f"ffmpeg couldn't render the poster: {exc}")
        if result.returncode != 0 or not part.exists() or part.stat().st_size == 0:
            lines = [line for line in result.stderr.decode("utf-8", "replace").splitlines() if line.strip()]
            part.unlink(missing_ok=True)
            raise StepFailed(f"ffmpeg couldn't render the poster: {lines[0] if lines else 'no frame'}")
        os.replace(part, target)
        self.delivered["poster"] = {"time": job.poster_time, "width": size[0], "height": size[1]}
        return f"{size[0]} × {size[1]}, from {job.poster_time:.3f} s."

    def _destination(self, rel, label):
        try:
            folder, _ = folders.resolve(rel)
        except folders.FolderError as exc:
            raise StepFailed(f"The {label} folder: {exc}")
        if not os.access(folder, os.W_OK):
            raise StepFailed(f"Casa isn't allowed to write to the {label} folder, {folders.display(rel)}.")
        return folder

    def step_check(self):
        job = self.job
        try:
            folders.check_root()
        except folders.FolderError as exc:
            raise StepFailed(str(exc))
        same = same_disk()
        self.delivered["same_disk"] = same
        moves = []
        if self.delivered.get("archive", {}).get("state") != "done":
            moves.append((self._destination(job.archive_dir, "archive"), job.size))
        if self.delivered.get("plex", {}).get("state") != "done":
            plex_size = (progress.entry(job, progress.PLEX).get("output") or {}).get("size") or 0
            moves.append((self._destination(job.plex_dir, "Plex"), plex_size))
        for folder, size in moves:
            needed = FREE_MARGIN + (0 if same else size)
            free = shutil.disk_usage(folder).free
            if free < needed:
                raise StepFailed(f"Not enough room on the disk: {free // 1024 ** 2:,} MB free, "
                                 f"{needed // 1024 ** 2:,} MB needed.")
        if not self.delivered.get("leoandjen", {}).get("id"):
            try:
                leoandjen.check()
            except leoandjen.LeoandjenError as exc:
                raise StepFailed(str(exc))
        return "Both folders are there, there's room, and leoandjen is answering." + (
            "" if same else " Staging is on another disk, so files are copied, not moved.")

    def _move(self, key, source, target, size, sha256=None):
        """Move (or copy, check and rename) `source` to `target`, recording it."""
        # Right before the move: Python's rename would replace a file without asking.
        if target.exists() or matching_name(target.parent, target.name):
            raise StepFailed(f"{target.name} appeared in the folder while publishing. Retry picks another name.")
        record = self.delivered.setdefault(key, {})
        record.update({"state": "moving", "path": str(target)})
        self.save()
        if self.delivered.get("same_disk", True):
            os.rename(source, target)
        else:
            partial = target.with_name(f".{target.name}.partial")
            digest, done = hashlib.sha256(), 0
            try:
                with open(source, "rb") as reader, open(partial, "wb") as writer:
                    while block := reader.read(BLOCK):
                        writer.write(block)
                        digest.update(block)
                        done += len(block)
                        self.tick(f"Copying · {done * 100 // max(size, 1)}%")
                    writer.flush()
                    os.fsync(writer.fileno())
                if done != size or (sha256 and digest.hexdigest() != sha256):
                    raise StepFailed("The copy didn't match the original, so it was deleted. Retry copies it again.")
                if target.exists():
                    raise StepFailed(f"{target.name} appeared in the folder while publishing. Retry picks another name.")
                os.rename(partial, target)
            finally:
                partial.unlink(missing_ok=True)
            source.unlink()
        if target.stat().st_size != size:
            raise StepFailed(f"{target.name} isn't the size it should be.")

    def _resume(self, key, source):
        """True if an earlier attempt already moved the file ("moving" recorded,
        and the file is at its target, not in staging)."""
        record = self.delivered.get(key, {})
        if record.get("state") == "moving" and record.get("path"):
            target = Path(record["path"])
            if target.exists() and not source.exists():
                record["state"] = "done"
                return True
        return False

    def _sha256(self, path, size):
        digest, done = hashlib.sha256(), 0
        with open(path, "rb") as reader:
            while block := reader.read(BLOCK):
                digest.update(block)
                done += len(block)
                self.tick(f"Comparing with the file already there · {done * 100 // max(size, 1)}%")
        return digest.hexdigest()

    def _rel(self, folder_rel, name):
        return f"{folder_rel}/{name}" if folder_rel else name

    def step_archive(self):
        job = self.job
        source = staging.original_path(job)
        if self._resume("archive", source):
            self._finish_record("archive", job.archive_dir)
            return f"Archived as {self.delivered['archive']['display']}."
        folder = folders.resolve(job.archive_dir)[0]
        wanted = folders.archive_filename(job.base_name, job.original_filename)
        if not source.exists():
            raise StepFailed("The uploaded file is missing from staging.")

        same = matching_name(folder, wanted)
        if same is not None and same.is_file() and same.stat().st_size == job.size \
                and job.sha256 and self._sha256(same, job.size) == job.sha256:
            self.delivered["archive"] = {"state": "done", "path": str(same), "already": True,
                                         "display": folders.display(self._rel(job.archive_dir, same.name))}
            return f"Already archived: {self.delivered['archive']['display']} is the same file."

        target = folder / free_name(folder, wanted)
        self._move("archive", source, target, job.size, job.sha256)
        self._finish_record("archive", job.archive_dir)
        return f"Archived as {self.delivered['archive']['display']}."

    def _finish_record(self, key, folder_rel):
        record = self.delivered[key]
        record["state"] = "done"
        record.setdefault("already", False)
        record["display"] = folders.display(self._rel(folder_rel, Path(record["path"]).name))
        self.save()

    def step_plex(self):
        job = self.job
        source = staging.copy_path(job.id, progress.PLEX)
        if self._resume("plex", source):
            self._finish_record("plex", job.plex_dir)
            return f"Moved to {self.delivered['plex']['display']}."
        if not source.exists():
            raise StepFailed("The Plex copy is missing from staging.")
        folder = folders.resolve(job.plex_dir)[0]
        target = folder / free_name(folder, f"{job.base_name}_n.mp4")
        self._move("plex", source, target, source.stat().st_size)
        self._finish_record("plex", job.plex_dir)
        return f"Moved to {self.delivered['plex']['display']}."

    def step_leoandjen(self):
        job = self.job
        record = self.delivered.setdefault("leoandjen", {})
        try:
            if record.get("attempted"):
                # An earlier attempt may have worked with its answer lost.
                existing = leoandjen.find(job.id)
                if existing:
                    record.update(existing)
                    return f"It was already on leoandjen: {existing['url']}"
            record["attempted"] = True
            self.save()
            created = leoandjen.create(job, staging.copy_path(job.id, progress.WEB), poster_path(job.id),
                                       reader=self._upload_reader)
        except leoandjen.Rejected as exc:
            raise StepFailed("leoandjen rejected the details. Edit them and publish again.", exc.errors)
        except leoandjen.LeoandjenError as exc:
            raise StepFailed(f"{exc} Retry when leoandjen is reachable.")
        record.update(created)
        return created["url"]

    def _upload_reader(self, file):
        return ProgressReader(file, self)

    def step_cleanup(self):
        job = self.job
        thumb = thumb_path(job.id)
        poster = poster_path(job.id)
        if not thumb.exists() and poster.exists():
            make_thumbnail(poster, thumb)
        staging.delete_job_dir(job.id)
        return "Staging is empty."


class ProgressReader:
    """A file for httpx to read the upload from, reporting progress (and
    keeping the heartbeat going) as it's read. Everything else is the file's,
    so httpx can still work out its length."""

    def __init__(self, file, publisher):
        self._file = file
        self._publisher = publisher
        self._size = os.fstat(file.fileno()).st_size
        self._sent = 0

    def read(self, size=-1):
        block = self._file.read(size)
        self._sent += len(block)
        if self._size > 1024 * 1024:
            self._publisher.tick(f"Uploading {Path(self._file.name).name} · {self._sent * 100 // self._size}%")
        return block

    def __getattr__(self, name):
        return getattr(self._file, name)


def make_thumbnail(poster, thumb):
    """Page 1's card image: a 480 px wide copy of the poster. Best effort."""
    thumb.parent.mkdir(parents=True, exist_ok=True)
    part = thumb.with_name(f".{thumb.name}.part")
    cmd = [settings.VIDEO_PIPELINE_FFMPEG, "-nostdin", "-hide_banner", "-v", "error", "-i", str(poster),
           "-vf", f"scale={THUMB_WIDTH}:-2", "-q:v", "3", "-f", "image2", "-update", "1", "-y", str(part)]
    try:
        result = subprocess.run(cmd, capture_output=True, timeout=frames.FRAME_TIMEOUT, check=False)
        if result.returncode == 0 and part.exists():
            os.replace(part, thumb)
            return True
        logger.warning("Couldn't make the card thumbnail %s: %s", thumb, result.stderr.decode("utf-8", "replace")[:300])
    except (OSError, subprocess.TimeoutExpired) as exc:
        logger.warning("Couldn't make the card thumbnail %s: %s", thumb, exc)
    finally:
        part.unlink(missing_ok=True)
    return False
