"""Checks for a new upload and its title, and writing one chunk of it to disk."""
import os
from pathlib import PureWindowsPath

from django.conf import settings
from django.template.defaultfilters import filesizeformat

# Accepted in any case. The real check is ffprobe, after the upload.
ACCEPTED_EXTENSIONS = (
    ".mp4", ".avi", ".mov", ".mkv", ".wmv", ".mpg", ".m4v",
    ".ts", ".mts", ".m2ts", ".3gp", ".webm",
)

# Staging needs room for the original plus the Plex and web copies.
SPACE_FACTOR = 3

# How much of a chunk is read from the request at a time.
READ_BYTES = 1024 * 1024

# The title becomes the Name, so it has leoandjen's limit for names.
MAX_TITLE = 200


def clean_filename(raw):
    """The bare filename the browser sent, without any folder part."""
    if not isinstance(raw, str):
        return ""
    # PureWindowsPath splits on both / and \.
    return PureWindowsPath(raw.strip()).name.strip()


def clean_title(raw):
    """(title, problem): page 1's optional title, trimmed, or the reason it can't be used."""
    if raw is None:
        return "", None
    if not isinstance(raw, str):
        return "", "The title must be text."
    title = raw.strip()
    if len(title) > MAX_TITLE:
        return "", f"The title can be at most {MAX_TITLE} characters."
    return title, None


def check_new_upload(filename, size):
    """None if an upload of this file can start, otherwise the reason it can't."""
    if not filename:
        return "The file has no name."
    if len(filename) > 255:
        return "The filename is longer than 255 characters."
    if PureWindowsPath(filename).suffix.lower() not in ACCEPTED_EXTENSIONS:
        accepted = " ".join(ext.lstrip(".") for ext in ACCEPTED_EXTENSIONS)
        return f"{filename} isn't a video type Casa accepts ({accepted})."
    if not isinstance(size, int) or isinstance(size, bool) or size <= 0:
        return "The file is empty."
    limit = settings.VIDEO_PIPELINE_MAX_UPLOAD_BYTES
    if size > limit:
        return f"The file is {filesizeformat(size)}, over the {filesizeformat(limit)} limit."
    return None


def check_space(size, free):
    """None if staging has room for this upload and both copies, otherwise why not."""
    needed = size * SPACE_FACTOR
    if free < needed:
        return (f"Not enough room in staging: this upload needs about {filesizeformat(needed)} "
                f"(the original plus two copies), and {filesizeformat(free)} is free.")
    return None


def write_chunk(path, offset, stream, length):
    """Write `length` bytes from `stream` into `path` at `offset`. Returns the
    bytes written, which is less than `length` if the stream ended early.

    The file must already exist: a missing one means the job's staging folder
    was deleted, and FileNotFoundError says so. The write is fsynced, so the
    offset recorded afterwards is never ahead of what's on disk.
    """
    written = 0
    with open(path, "r+b") as f:
        f.seek(offset)
        while written < length:
            data = stream.read(min(READ_BYTES, length - written))
            if not data:
                break
            f.write(data)
            written += len(data)
        f.flush()
        os.fsync(f.fileno())
    return written
