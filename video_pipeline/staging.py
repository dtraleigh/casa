"""The staging folder: one subfolder per job, named by the job's UUID.

    VIDEO_PIPELINE_STAGING_DIR/<job uuid>/
      original.part -> original.<ext>
      plex.mp4.part -> plex.mp4
      web.mp4.part  -> web.mp4
      frames/<ms>_<thumb|preview>.jpg   (the poster page's frames, see frames.py)

The original filename lives only in the database. It's never used as a path.
The staging root itself is made once during server setup and never created
here, so an unmounted data disk makes uploads fail instead of filling the OS
disk.
"""
import os
import shutil
import uuid
from pathlib import Path

from django.conf import settings

PART_NAME = "original.part"
# The worker's two copies, by their key in VideoJob.encodes. Each is written as
# <name>.part and renamed when it's finished and checked.
COPY_NAMES = {"plex": "plex.mp4", "web": "web.mp4"}


class StagingUnavailable(Exception):
    """The staging root doesn't exist: the data disk probably isn't mounted."""


def root():
    return Path(settings.VIDEO_PIPELINE_STAGING_DIR)


def root_ok():
    return root().is_dir()


def check_root():
    if not root_ok():
        raise StagingUnavailable(
            f"The staging folder {root()} doesn't exist. Is the data disk mounted?"
        )


def job_dir(job_id):
    # Going through UUID() guarantees a plain folder name, never a path.
    return root() / str(uuid.UUID(str(job_id)))


def part_path(job):
    return job_dir(job.id) / PART_NAME


def original_path(job):
    return job_dir(job.id) / f"original{job.extension}"


def copy_path(job_id, key):
    return job_dir(job_id) / COPY_NAMES[key]


def copy_part_path(job_id, key):
    return job_dir(job_id) / f"{COPY_NAMES[key]}.part"


def frames_dir(job_id):
    return job_dir(job_id) / "frames"


def free_bytes():
    return shutil.disk_usage(root()).free


def create_job_dir(job):
    """The job's folder, with an empty original.part to write chunks into."""
    check_root()
    folder = job_dir(job.id)
    folder.mkdir()
    (folder / PART_NAME).touch(exist_ok=False)
    return folder


def delete_job_dir(job_id):
    """Delete a job's staging folder. Deleting twice is harmless."""
    folder = job_dir(job_id)
    if folder.parent != root():
        raise ValueError(f"Refusing to delete {folder}: it isn't directly inside the staging folder.")
    try:
        shutil.rmtree(folder)
    except FileNotFoundError:
        pass


def dir_size(job_id):
    """Bytes held by a job's staging folder, 0 if it's gone."""
    total = 0
    stack = [job_dir(job_id)]
    while stack:
        try:
            entries = list(os.scandir(stack.pop()))
        except OSError:
            continue
        for entry in entries:
            try:
                if entry.is_dir(follow_symlinks=False):
                    stack.append(entry.path)
                else:
                    total += entry.stat(follow_symlinks=False).st_size
            except OSError:
                continue
    return total
