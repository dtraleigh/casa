"""The video pipeline's background worker. On emo-server it runs as the
casa-video-worker systemd service; see worker.py for what it does.

    python manage.py video_worker          # run until stopped (SIGTERM or Ctrl-C)
    python manage.py video_worker --once   # do whatever work is waiting, then exit
"""
import os
import signal

from django.core.management.base import BaseCommand, CommandError

from video_pipeline import worker


class Command(BaseCommand):
    help = "Run the video pipeline's background worker: fingerprints and both copies of each upload."

    def add_arguments(self, parser):
        parser.add_argument("--once", action="store_true",
                            help="Do whatever work is waiting, then exit, instead of running until stopped.")

    def handle(self, *args, **options):
        if not worker.acquire_lock():
            raise CommandError(
                "Another video worker is already running. On emo-server it's the casa-video-worker "
                "service: sudo systemctl status casa-video-worker"
            )
        runner = worker.Worker()
        signal.signal(signal.SIGTERM, runner.request_stop)
        signal.signal(signal.SIGINT, runner.request_stop)

        runner.start()
        caps = runner.caps
        self.stdout.write(f"Video worker started (pid {os.getpid()}). "
                          f"ffmpeg: {caps.get('version') or caps.get('error', 'unknown')}")
        if caps.get("missing"):
            self.stdout.write(self.style.WARNING(f"This ffmpeg has no {', '.join(caps['missing'])}."))
        try:
            if options["once"]:
                runner.maybe_cleanup()
                runner.drain()
            else:
                runner.loop()
        finally:
            runner.shutdown()
            worker.release_lock()
        self.stdout.write("Video worker stopped.")
