"""The background worker: `manage.py video_worker`, run by systemd as
casa-video-worker. The spec's "Background worker" section describes it.

A polling loop with one task at a time, oldest job first. For each job, the
tasks run in order: the fingerprint (SHA-256 of the original), then the Plex
copy, then the web copy. Each task's progress is kept in `VideoJob.encodes`
(see progress.py).

- **Cancel.** While a task runs, its progress is written every 2 s, and that
  write re-reads the job's state under a row lock. If the job was canceled
  (or deleted), the task is abandoned: ffmpeg gets SIGTERM, then SIGKILL after
  5 s, and the job's staging folder is deleted.
- **Shutdown.** SIGTERM (`systemctl stop`, or a restart on deploy) stops
  ffmpeg the same way and puts the task back to pending. It starts over when
  the worker is back.
- **Recovery.** At startup, a task left running by a worker that died
  without shutting down is put back to pending and its partial file deleted.
- **Heartbeat.** WorkerStatus is updated every 10 s, so the pages can warn
  when the worker isn't running.
- **Cleanup.** jobs.cleanup() runs at startup and then hourly.
- **One worker.** A Postgres advisory lock stops a second copy (someone
  running the command by hand) from starting alongside the service.
"""
import hashlib
import logging
import os
import queue
import socket
import subprocess
import threading
import time
from collections import deque
from datetime import timedelta

from django.db import connection, transaction
from django.utils import timezone

from . import encode, jobs, probe, progress, publish, staging
from .interrupts import Abandon, Stop
from .models import VideoJob, WorkerStatus

logger = logging.getLogger(__name__)

POLL_SECONDS = 2        # how often an idle worker looks for work
WRITE_SECONDS = 2       # how often a running task saves its progress, and so notices a Cancel
BEAT_SECONDS = 10       # the heartbeat; the pages warn after WorkerStatus.STALE_AFTER (30 s)
CLEANUP_EVERY = timedelta(hours=1)
STOP_GRACE = 5          # seconds between SIGTERM and SIGKILL when stopping ffmpeg
HASH_BLOCK = 8 * 1024 * 1024
# A process that prints nothing for this long is stuck. ffmpeg's -progress
# prints every half second, and ffprobe's packet scan prints a line per frame.
STALL_SECONDS = 600
# Overall limits: ample for a slow 4K encode, but not forever.
SCAN_TIMEOUT = 2 * 3600
ENCODE_TIMEOUT_MIN = 2 * 3600
ENCODE_TIMEOUT_PER_VIDEO_SECOND = 40
# Postgres advisory lock key: one worker at a time.
LOCK_KEY = 0x76696465_6f776b  # "videowk"

_EOF = object()
PUBLISH = "publish"


class TaskFailed(Exception):
    """A task failed for a reason to show on the page (ffmpeg's error, a missing file)."""


def acquire_lock():
    """True if no other worker is running. The lock belongs to this process's
    database session, so it's released when the process ends, however it ends.
    Only Postgres has one; elsewhere (the tests' SQLite) it's always True."""
    if connection.vendor != "postgresql":
        return True
    with connection.cursor() as cursor:
        cursor.execute("SELECT pg_try_advisory_lock(%s)", [LOCK_KEY])
        return bool(cursor.fetchone()[0])


def release_lock():
    if connection.vendor == "postgresql":
        with connection.cursor() as cursor:
            cursor.execute("SELECT pg_advisory_unlock(%s)", [LOCK_KEY])


def recover():
    """Put back any task a previous worker was in the middle of. Returns the
    number of tasks put back and of publishes requeued."""
    reset = 0
    for job_id in VideoJob.objects.filter(state__in=VideoJob.WORK_STATES).values_list("id", flat=True):
        with transaction.atomic():
            job = VideoJob.objects.select_for_update().filter(pk=job_id).first()
            if job is None:
                continue
            stuck = [key for key in progress.KEYS if progress.entry(job, key)["state"] == progress.RUNNING]
            for key in stuck:
                job.encodes[key] = {"state": progress.PENDING, "progress": 0}
            if stuck:
                job.save(update_fields=["encodes"])
        for key in stuck:
            _delete_part(job_id, key)
            logger.info("Recovery: %s of job %s was interrupted; it starts over", progress.TITLES[key], job_id)
        reset += len(stuck)
    # Publishing (step 6) resumes from the step it reached: each one is recorded in `delivered`.
    requeued = VideoJob.objects.filter(state=VideoJob.State.PUBLISHING).update(state=VideoJob.State.QUEUED)
    if requeued:
        logger.info("Recovery: requeued %s interrupted publish(es)", requeued)
    return reset, requeued


def _delete_part(job_id, key):
    if key in staging.COPY_NAMES:
        try:
            staging.copy_part_path(job_id, key).unlink(missing_ok=True)
        except OSError as exc:
            logger.warning("Couldn't delete the partial %s of job %s: %s", progress.TITLES[key], job_id, exc)


def next_task(job):
    """The job's next task, or None: fingerprint, then Plex copy, then web copy.
    A failed fingerprint holds back both copies until it's retried."""
    if not job.sha256:
        return progress.HASH if progress.entry(job, progress.HASH)["state"] == progress.PENDING else None
    for key in (progress.PLEX, progress.WEB):
        if progress.entry(job, key)["state"] == progress.PENDING:
            return key
    return None


def stop_process(proc):
    """SIGTERM, then SIGKILL after STOP_GRACE seconds. Harmless if it has exited."""
    if proc.poll() is not None:
        return
    proc.terminate()
    try:
        proc.wait(timeout=STOP_GRACE)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait()


class _Stderr:
    """The start and the end of a process's error output, which is where
    ffmpeg puts the useful lines."""
    def __init__(self, keep=10):
        self.head, self.tail, self.keep = [], deque(maxlen=keep), keep

    def add(self, line):
        if not line.strip():
            return
        if len(self.head) < self.keep:
            self.head.append(line.strip())
        else:
            self.tail.append(line.strip())

    def message(self, fallback):
        lines = list(dict.fromkeys(self.head[:3] + list(self.tail)[-1:]))
        return " / ".join(lines)[:600] or fallback


def _pump(stream, put, eof=None):
    try:
        for raw in iter(stream.readline, b""):
            put(raw.decode("utf-8", "replace").rstrip("\r\n"))
    except (OSError, ValueError):
        pass
    if eof is not None:
        put(eof)


class Ticker:
    """Called often while a task runs. Raises Stop once the worker is shutting
    down. Every WRITE_SECONDS it saves the latest progress, which raises Abandon
    if the job was canceled. It also keeps the heartbeat going."""

    def __init__(self, worker, job_id, key):
        self.worker, self.job_id, self.key = worker, job_id, key
        self.fields = {}
        self.last_write = time.monotonic()

    def __call__(self, **fields):
        self.fields.update(fields)
        if self.worker.stopping:
            raise Stop()
        if time.monotonic() - self.last_write >= WRITE_SECONDS:
            self.flush()
        self.worker.beat()

    def flush(self, **fields):
        self.fields.update(fields)
        self.worker.update(self.job_id, self.key, **self.fields)
        self.fields = {}
        self.last_write = time.monotonic()


class Worker:
    def __init__(self):
        self.stopping = False
        self.caps = {}
        self.activity = "starting"
        self.last_beat = None
        self.last_cleanup = None

    def request_stop(self, *args):
        """The SIGTERM and SIGINT handler. Only sets a flag: the loops check it."""
        self.stopping = True

    # ---- Lifecycle

    def start(self):
        self.caps = encode.capabilities()
        if self.caps.get("error"):
            logger.error("Worker: %s. Every copy will fail until ffmpeg is installed.", self.caps["error"])
        elif self.caps["missing"]:
            logger.warning("Worker: this ffmpeg has no %s. HDR or interlaced videos will fail.",
                           ", ".join(self.caps["missing"]))
        reset, requeued = recover()
        WorkerStatus.objects.update_or_create(pk=1, defaults={
            "started_at": timezone.now(), "beat_at": timezone.now(), "pid": os.getpid(),
            "hostname": socket.gethostname(), "activity": "idle", "ffmpeg": self.caps,
        })
        self.activity = "idle"
        self.last_beat = time.monotonic()
        logger.info("Worker started (pid %s, ffmpeg %s)", os.getpid(), self.caps.get("version", "?"))

    def loop(self):
        """Run until request_stop()."""
        try:
            while not self.stopping:
                self.maybe_cleanup()
                if not self.run_one():
                    self.idle(POLL_SECONDS)
        except Stop:
            pass

    def drain(self):
        """Do whatever work is waiting, then return (`--once`, and tests)."""
        try:
            while not self.stopping and self.run_one():
                pass
        except Stop:
            pass

    def shutdown(self):
        WorkerStatus.objects.filter(pk=1).update(beat_at=None, pid=None, activity="stopped")
        logger.info("Worker stopped")

    def idle(self, seconds):
        self.set_activity("idle")
        end = time.monotonic() + seconds
        while not self.stopping and time.monotonic() < end:
            time.sleep(0.25)
        self.beat()

    def beat(self, force=False):
        now = time.monotonic()
        if not force and self.last_beat is not None and now - self.last_beat < BEAT_SECONDS:
            return
        self.last_beat = now
        values = {"beat_at": timezone.now(), "pid": os.getpid(), "activity": self.activity[:300]}
        if not WorkerStatus.objects.filter(pk=1).update(**values):
            WorkerStatus.objects.create(pk=1, hostname=socket.gethostname(), **values)

    def set_activity(self, text):
        if text != self.activity:
            self.activity = text
            self.beat(force=True)

    def maybe_cleanup(self):
        now = time.monotonic()
        if self.last_cleanup is not None and now - self.last_cleanup < CLEANUP_EVERY.total_seconds():
            return
        self.last_cleanup = now
        try:
            counts = jobs.cleanup()
        except OSError:
            logger.exception("The cleanup check failed")
            return
        WorkerStatus.objects.filter(pk=1).update(last_cleanup_at=timezone.now())
        if any(counts.values()):
            logger.info("Cleanup: canceled %(expired)s interrupted upload(s), deleted %(orphans)s folder(s)", counts)

    # ---- Claiming and running tasks

    def claim(self):
        """The next task, marked as started: publishing a queued job whose
        copies are ready comes first, then the oldest job's next fingerprint
        or copy. Returns (job, key) or None; key "publish" for a publish."""
        queued = (VideoJob.objects.filter(state=VideoJob.State.QUEUED)
                  .order_by("created_at").values_list("id", flat=True))
        for job_id in queued:
            with transaction.atomic():
                job = (VideoJob.objects.select_for_update(skip_locked=True)
                       .filter(pk=job_id, state=VideoJob.State.QUEUED).first())
                if job is None or any(progress.entry(job, key)["state"] != progress.DONE for key in progress.KEYS):
                    continue
                job.state = VideoJob.State.PUBLISHING
                job.save(update_fields=["state"])
                return job, PUBLISH

        candidates = (VideoJob.objects.filter(state__in=VideoJob.WORK_STATES)
                      .order_by("created_at").values_list("id", flat=True))
        for job_id in candidates:
            with transaction.atomic():
                job = (VideoJob.objects.select_for_update(skip_locked=True)
                       .filter(pk=job_id, state__in=VideoJob.WORK_STATES).first())
                if job is None:
                    continue
                key = next_task(job)
                if key is None:
                    continue
                job.encodes[key] = {"state": progress.RUNNING, "progress": 0, "started_at": time.time()}
                job.save(update_fields=["encodes"])
                return job, key
        return None

    def run_one(self):
        """Claim and run one task. False if there was nothing to do."""
        claimed = self.claim()
        if claimed is None:
            return False
        job, key = claimed
        if key == PUBLISH:
            self.publish(job)
            return True
        label = f"{progress.TITLES[key]} of {job.display_name} (job {job.id})"
        self.set_activity(f"{progress.TITLES[key]}: {job.display_name}")
        task = {progress.HASH: self.make_hash, progress.PLEX: self.make_plex, progress.WEB: self.make_web}[key]
        logger.info("Starting the %s", label)
        try:
            task(job, Ticker(self, job.id, key))
        except Stop:
            self.reset(job.id, key)
            logger.info("Stopped the %s: the worker is shutting down. It starts over next time.", label)
            raise
        except Abandon as exc:
            self.abandoned(job.id, key)
            logger.info("Abandoned the %s: %s", label, exc)
        except TaskFailed as exc:
            self.fail(job.id, key, str(exc))
            logger.warning("The %s failed: %s", label, exc)
        except Exception as exc:
            logger.exception("The %s failed unexpectedly", label)
            self.fail(job.id, key, f"Unexpected error: {exc}")
        return True

    def publish(self, job):
        """The publish steps (publish.py). A shutdown puts the job back in the
        queue, and the next attempt carries on from the step it reached."""
        self.set_activity(f"Publishing: {job.display_name}")
        logger.info("Publishing job %s (%s)", job.id, job.display_name)
        publisher = publish.Publisher(self, job)
        try:
            publisher.run()
        except Stop:
            publisher.interrupted()
            logger.info("Stopped publishing job %s: the worker is shutting down. It carries on next time.", job.id)
            raise
        except Abandon as exc:
            logger.info("Stopped publishing job %s: %s", job.id, exc)
        except Exception as exc:
            logger.exception("Publishing job %s failed unexpectedly", job.id)
            publisher.crashed(exc)

    def update(self, job_id, key, job_fields=None, **fields):
        """Merge `fields` into the job's entry for `key`, under the row lock.
        Raises Abandon if the job is gone or no longer one the worker serves."""
        with transaction.atomic():
            job = VideoJob.objects.select_for_update().filter(pk=job_id).first()
            if job is None:
                raise Abandon("the job was deleted")
            if job.state not in VideoJob.WORK_STATES:
                raise Abandon(f"the job is now {job.get_state_display().lower()}")
            job.encodes[key] = {**job.encodes.get(key, {}), **fields}
            update_fields = ["encodes"]
            for name, value in (job_fields or {}).items():
                setattr(job, name, value)
                update_fields.append(name)
            job.save(update_fields=update_fields)

    def _set_entry(self, job_id, key, value):
        with transaction.atomic():
            job = VideoJob.objects.select_for_update().filter(pk=job_id).first()
            if job is not None:
                job.encodes[key] = value
                job.save(update_fields=["encodes"])

    def reset(self, job_id, key):
        self._set_entry(job_id, key, {"state": progress.PENDING, "progress": 0})
        _delete_part(job_id, key)

    def fail(self, job_id, key, message):
        self._set_entry(job_id, key, {"state": progress.FAILED, "progress": 0, "error": message})
        _delete_part(job_id, key)

    def abandoned(self, job_id, key):
        job = VideoJob.objects.filter(pk=job_id).only("state").first()
        if job is None or job.state == VideoJob.State.CANCELED:
            # Cancel tried to delete the folder too, but couldn't while ffmpeg
            # held a file open in it.
            try:
                staging.delete_job_dir(job_id)
            except OSError as exc:
                logger.warning("Couldn't delete the staging folder of job %s: %s", job_id, exc)
        else:
            self.reset(job_id, key)

    # ---- Running a process

    def run_process(self, cmd, on_line, tick, timeout, what):
        """Run `cmd`, passing each stdout line to on_line and calling tick() at
        least twice a second. Returns (exit code, stderr summary). Stops the
        process on a timeout, a stall, or any exception (Stop, Abandon)."""
        logger.debug("Running %s", cmd)
        try:
            proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        except OSError as exc:
            raise TaskFailed(f"Couldn't run {what} ({cmd[0]!r}): {exc}")
        lines = queue.Queue()
        stderr = _Stderr()
        readers = [
            threading.Thread(target=_pump, args=(proc.stdout, lines.put, _EOF), daemon=True),
            threading.Thread(target=_pump, args=(proc.stderr, stderr.add), daemon=True),
        ]
        for reader in readers:
            reader.start()
        started = last_output = time.monotonic()
        try:
            while True:
                try:
                    line = lines.get(timeout=0.5)
                except queue.Empty:
                    line = None
                if line is _EOF:
                    break
                now = time.monotonic()
                if line is not None:
                    last_output = now
                    on_line(line)
                tick()
                if now - started > timeout:
                    raise TaskFailed(f"{what} took longer than {progress.format_seconds(timeout)}, so it was stopped.")
                if now - last_output > STALL_SECONDS:
                    raise TaskFailed(f"{what} made no progress for {STALL_SECONDS // 60} minutes, so it was stopped.")
            try:
                proc.wait(timeout=60)
            except subprocess.TimeoutExpired:
                raise TaskFailed(f"{what} didn't exit after finishing its output.")
            for reader in readers:
                reader.join(timeout=5)
            return proc.returncode, stderr.message(f"{what} stopped with exit code {proc.returncode}.")
        finally:
            stop_process(proc)
            proc.stdout.close()
            proc.stderr.close()

    # ---- The tasks

    def make_hash(self, job, tick):
        path = staging.original_path(job)
        started = time.monotonic()
        try:
            size = path.stat().st_size
            if size != job.size:
                raise TaskFailed(f"The uploaded file is {size:,} bytes, but the upload said {job.size:,}.")
            digest, done = hashlib.sha256(), 0
            with open(path, "rb") as source:
                while block := source.read(HASH_BLOCK):
                    digest.update(block)
                    done += len(block)
                    tick(progress=min(99, done * 100 // max(size, 1)))
        except FileNotFoundError:
            raise TaskFailed("The uploaded file is missing from staging.")
        except OSError as exc:
            raise TaskFailed(f"Couldn't read the uploaded file: {exc}")
        seconds = time.monotonic() - started
        self.update(job.id, progress.HASH, job_fields={"sha256": digest.hexdigest()},
                    state=progress.DONE, progress=100, seconds=round(seconds, 1))
        logger.info("Fingerprinted %s (job %s): %s bytes in %.1f s", job.display_name, job.id, size, seconds)

    def _source(self, job):
        if not job.probe:
            raise TaskFailed("The upload hasn't been checked by ffprobe yet.")
        if self.caps.get("error"):
            raise TaskFailed(self.caps["error"])
        source = staging.original_path(job)
        if not source.exists():
            raise TaskFailed("The uploaded file is missing from staging.")
        return source

    def is_constant_rate(self, job, source, rate, tick):
        """The timestamp check: reads every packet's timestamp with ffprobe."""
        video = probe.video_stream(job.probe) or {}
        duration = job.facts.get("duration") or 0
        times, unreadable = [], 0

        def on_line(line):
            nonlocal unreadable
            seconds = encode.parse_pts(line)
            if seconds is None:
                unreadable += 1
                return
            times.append(seconds)
            if duration:
                tick(progress=max(0, min(99, int(seconds * 100 / duration))))

        code, errors = self.run_process(encode.scan_command(source, video.get("index", 0)), on_line, tick,
                                        SCAN_TIMEOUT, "ffprobe")
        if code != 0:
            raise TaskFailed(f"ffprobe couldn't read the video's timestamps: {errors}")
        return not unreadable and encode.is_constant_rate(times, rate)

    def run_ffmpeg(self, job, cmd, tick):
        duration = job.facts.get("duration") or 0
        state = {}

        def on_line(line):
            if encode.parse_progress(line, state) and duration:
                done = max(0, min(99, int(state.get("out_time", 0) * 100 / duration)))
                tick(progress=done)

        timeout = max(ENCODE_TIMEOUT_MIN, duration * ENCODE_TIMEOUT_PER_VIDEO_SECOND)
        code, errors = self.run_process(cmd, on_line, tick, timeout, "ffmpeg")
        if code != 0:
            raise TaskFailed(errors)

    def check_output(self, job, path):
        """The finished copy has a video stream and the original's length."""
        try:
            data = probe.run_ffprobe(path)
        except probe.ProbeError as exc:
            raise TaskFailed(f"The finished copy can't be read: {exc}")
        facts = probe.facts(data)
        expected, got = job.facts.get("duration"), facts.get("duration")
        if expected and (not got or abs(got - expected) > max(1.0, expected * 0.02)):
            raise TaskFailed(f"The finished copy is {got or 0:.1f} s long, but the original is {expected:.1f} s.")
        return {
            "width": facts["width"], "height": facts["height"], "fps": facts["fps"],
            "codec": facts["codec"], "size": facts["size"], "bit_rate": facts["bit_rate"],
            "audio": facts["audio"]["codec"] if facts["audio"] else "",
        }

    def _finish_copy(self, job, key, started):
        part, final = staging.copy_part_path(job.id, key), staging.copy_path(job.id, key)
        output = self.check_output(job, part)
        os.replace(part, final)
        seconds = round(time.monotonic() - started, 1)
        self.update(job.id, key, state=progress.DONE, progress=100, seconds=seconds, output=output)
        duration = job.facts.get("duration") or 0
        logger.info(
            "Made the %s of %s (job %s) in %.1f s: %s × %s, %s bytes, from a %s × %s %s source %.1f s long%s",
            progress.TITLES[key], job.display_name, job.id, seconds, output["width"], output["height"],
            output["size"], job.facts.get("width"), job.facts.get("height"), job.facts.get("codec"), duration,
            f" ({seconds / duration:.1f}× its length)" if duration else "",
        )

    def make_plex(self, job, tick):
        source = self._source(job)
        started = time.monotonic()
        rate = encode.target_rate(job.probe)
        reasons = encode.remux_blockers(job.probe, job.extension, rate)
        if not reasons and not self.is_constant_rate(job, source, rate, tick):
            reasons = ["its frame rate varies"]
        mode = "encode" if reasons else "remux"
        tick.flush(mode=mode, reasons=reasons, rate=str(rate), progress=0, phase_started_at=time.time())
        cmd = encode.plex_command(job.probe, source, staging.copy_part_path(job.id, progress.PLEX),
                                  rate, remux=not reasons, caps=self.caps)
        self.run_ffmpeg(job, cmd, tick)
        self._finish_copy(job, progress.PLEX, started)

    def make_web(self, job, tick):
        source = self._source(job)
        started = time.monotonic()
        rate = encode.target_rate(job.probe)
        shown = encode.display_size(job.probe)
        if shown is None:
            raise TaskFailed("ffprobe didn't report the video's size.")
        width, height = encode.web_size(*shown)
        tick.flush(rate=str(rate), width=width, height=height, phase_started_at=time.time())
        cmd = encode.web_command(job.probe, source, staging.copy_part_path(job.id, progress.WEB),
                                 rate, (width, height), self.caps)
        self.run_ffmpeg(job, cmd, tick)
        self._finish_copy(job, progress.WEB, started)
