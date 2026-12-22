"""The folder pickers: browsing and creating folders under VIDEO_PIPELINE_ROOT,
and the Windows rules for folder and file names.

Paths from the browser are relative to the root, with "/" between folders,
and "" for the root itself. Every one is resolved, and must be an existing
folder inside the root, which also rules out "..", and symlinks that point
outside it. The pickers list folders only, never files: `Archive` holds
unrelated files at its top level (recovery codes among them), and none of
them ever reach the browser.

The share is browsed from Windows, so names follow Windows' rules even
though the data disk would accept more, and names that differ only in case
count as the same name.
"""
import logging
import os
import re
from pathlib import Path, PureWindowsPath

from django.conf import settings

logger = logging.getLogger(__name__)

MAX_NAME = 255
# Windows can't use these in a name.
ILLEGAL_CHARACTERS = '<>:"/\\|?*'
CONTROL_CHARACTERS = re.compile(r"[\x00-\x1f]")
# Reserved by Windows, alone or before an extension ("CON.txt" too).
RESERVED_NAMES = {"CON", "PRN", "AUX", "NUL",
                  *(f"COM{n}" for n in "123456789¹²³"), *(f"LPT{n}" for n in "123456789¹²³")}
# Never shown in the pickers.
HIDDEN_NAMES = {"$recycle.bin", "system volume information"}


class FolderError(Exception):
    """Something to show next to the picker: a bad path, a bad name, a missing root."""


# ---- The root

def root():
    return Path(settings.VIDEO_PIPELINE_ROOT)


def check_root():
    """FolderError unless the root can be used: its disk is mounted, and it exists."""
    mount = settings.VIDEO_PIPELINE_REQUIRE_MOUNT
    if mount and not os.path.ismount(mount):
        raise FolderError(f"The archive disk isn't mounted ({mount}), so its folders can't be reached.")
    if not root().is_dir():
        raise FolderError(f"The archive folder {settings.VIDEO_PIPELINE_ROOT_DISPLAY} can't be reached.")


def display(rel):
    """ "2026/Christmas" -> \\\\192.168.1.2\\...\\Archive\\2026\\Christmas, the way Windows shows it."""
    base = settings.VIDEO_PIPELINE_ROOT_DISPLAY.rstrip("\\")
    return base + ("\\" + rel.replace("/", "\\") if rel else "")


def root_name():
    return PureWindowsPath(settings.VIDEO_PIPELINE_ROOT_DISPLAY.rstrip("\\")).name or "Root"


def is_hidden(name):
    return name.startswith(".") or name.casefold() in HIDDEN_NAMES


def _parts(rel):
    rel = (rel or "").strip().strip("/")
    if not rel:
        return []
    parts = rel.split("/")
    for part in parts:
        if part in ("", ".", "..") or "\\" in part or "\x00" in part or is_hidden(part):
            raise FolderError("That isn't a folder under the archive root.")
    return parts


def resolve(rel):
    """(absolute path, normalized relative path) for a folder under the root.
    FolderError if it doesn't exist, isn't a folder, or leads outside the root."""
    check_root()
    parts = _parts(rel)
    base = root().resolve()
    try:
        folder = base.joinpath(*parts).resolve(strict=True)
    except (OSError, RuntimeError):
        raise FolderError(f"The folder {display('/'.join(parts))} doesn't exist any more.")
    if not folder.is_relative_to(base):
        raise FolderError("That isn't a folder under the archive root.")
    if not folder.is_dir():
        raise FolderError(f"{display('/'.join(parts))} isn't a folder.")
    return folder, "/".join(parts)


def exists(rel):
    try:
        resolve(rel)
        return True
    except FolderError:
        return False


# ---- Listing

def listing(rel):
    """A folder and its subfolders, for the picker. Folders only."""
    folder, rel = resolve(rel)
    base = root().resolve()
    names = []
    try:
        entries = list(os.scandir(folder))
    except OSError as exc:
        raise FolderError(f"Couldn't open {display(rel)}: {exc.strerror or exc}")
    for entry in entries:
        if is_hidden(entry.name):
            continue
        try:
            if not entry.is_dir():
                continue
            # A symlink (or, on Windows, a junction) that leads out of the root.
            if not Path(entry.path).resolve().is_relative_to(base):
                continue
        except OSError:
            continue
        names.append(entry.name)
    names.sort(key=str.casefold)

    crumbs = [{"name": root_name(), "path": ""}]
    parts = rel.split("/") if rel else []
    for i, part in enumerate(parts):
        crumbs.append({"name": part, "path": "/".join(parts[:i + 1])})
    return {
        "path": rel,
        "display": display(rel),
        "crumbs": crumbs,
        "folders": [{"name": name, "path": f"{rel}/{name}" if rel else name} for name in names],
    }


# ---- Names

def name_problem(name, what="Folder names"):
    """Why `name` can't be a Windows file or folder name, or None if it can."""
    if not name:
        return "Type a name."
    if len(name) > MAX_NAME:
        return f"{what} can be at most {MAX_NAME} characters."
    bad = sorted({char for char in name if char in ILLEGAL_CHARACTERS})
    if bad:
        return f"{what} can't contain {' '.join(bad)}."
    if CONTROL_CHARACTERS.search(name):
        return f"{what} can't contain control characters."
    if name[-1] in ". ":
        return f"{what} can't end with a dot or a space."
    if name.split(".")[0].rstrip(" ").upper() in RESERVED_NAMES:
        return f'"{name.split(".")[0]}" is reserved by Windows.'
    return None


def safe_filename(name, max_length=MAX_NAME, fallback="video"):
    """A Windows-safe version of a filename: characters Windows can't use become
    "_", trailing dots and spaces go, and reserved names get a "_". The
    extension is kept when the name has to be shortened."""
    stem, dot, extension = name.rpartition(".")
    if not dot or not stem:
        stem, extension = name, ""
    extension = f".{_clean(extension)}" if extension else ""
    stem = _clean(stem).rstrip(". ") or fallback
    if stem.split(".")[0].rstrip(" ").upper() in RESERVED_NAMES:
        stem += "_"
    room = max_length - len(extension)
    return stem[:room].rstrip(". ") + extension


def safe_base(name, max_length=200, fallback="video"):
    """The base filename the archived original, the Plex copy and the web
    files are named from (no extension), made Windows-safe the same way."""
    base = _clean(name or "").rstrip(". ")[:max_length].rstrip(". ") or fallback
    if base.split(".")[0].rstrip(" ").upper() in RESERVED_NAMES:
        base = base[:max_length - 1] + "_"
    return base


def archive_filename(base, original_filename):
    """The archived original's name: the base filename, with the extension the
    original was uploaded with ("IMG_6169.MOV" archives as "<base>.MOV")."""
    base = base or PureWindowsPath(original_filename).stem
    return safe_filename(base + PureWindowsPath(original_filename).suffix)


def _clean(text):
    text = CONTROL_CHARACTERS.sub("_", text)
    return "".join("_" if char in ILLEGAL_CHARACTERS else char for char in text).strip()


# ---- Creating

def create(parent_rel, name):
    """Make `name` inside a folder. Returns the new folder's relative path."""
    name = (name or "").strip()
    problem = name_problem(name)
    if problem:
        raise FolderError(problem)
    if is_hidden(name):
        raise FolderError("Folder names can't start with a dot here: the pickers hide those.")
    folder, rel = resolve(parent_rel)
    try:
        taken = {entry.name.casefold(): entry.name for entry in os.scandir(folder)}
    except OSError as exc:
        raise FolderError(f"Couldn't open {display(rel)}: {exc.strerror or exc}")
    if name.casefold() in taken:
        raise FolderError(f'"{taken[name.casefold()]}" already exists here. Windows treats names that differ '
                          "only in case as the same.")
    try:
        (folder / name).mkdir()
    except FileExistsError:
        raise FolderError(f'"{name}" already exists here.')
    except OSError as exc:
        raise FolderError(f"Couldn't create the folder: {exc.strerror or exc}")
    new_rel = f"{rel}/{name}" if rel else name
    logger.info("Created folder %s", display(new_rel))
    return new_rel
