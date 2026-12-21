"""Talking to leoandjen's video API (spec R3, leoandjen's videos/api.py).

- `options()`: albums, tags and quick locations for the details form. Never
  raises; when leoandjen can't be reached, the form says so and new names
  can still be typed.
- `check()`, `find()`, `create()`: for the publish steps. These raise
  LeoandjenError, or Rejected when leoandjen turns the details down.

The bearer token is only ever sent over HTTPS, or plain HTTP to this machine
(a local leoandjen, for testing). Tests swap `transport` for an
httpx.MockTransport.
"""
import logging
import time
from urllib.parse import urlsplit

import httpx
from django.conf import settings

logger = logging.getLogger(__name__)

TIMEOUT = httpx.Timeout(15.0, read=30.0)
# Sending the web copy: a few hundred MB to Opalstack, which then sends it on
# to S3 before answering.
UPLOAD_TIMEOUT = httpx.Timeout(30.0, read=900.0, write=120.0)
OPTIONS_CACHE_SECONDS = 60
LOCAL_HOSTS = {"localhost", "127.0.0.1", "::1"}

transport = None  # tests: an httpx.MockTransport
_options_cache = {}


class LeoandjenError(Exception):
    """leoandjen couldn't be reached, or answered with an error. Worth retrying."""


class Rejected(LeoandjenError):
    """leoandjen turned the details down (400). `errors` is {field: [messages]}."""

    def __init__(self, errors):
        super().__init__("leoandjen rejected the details.")
        self.errors = errors


def configured():
    return bool(settings.LEOANDJEN_VIDEOS_API_TOKEN)


def _client(timeout=TIMEOUT):
    if not configured():
        raise LeoandjenError("LEOANDJEN_VIDEOS_API_TOKEN isn't set in Casa's .env, so leoandjen can't be reached.")
    url = settings.LEOANDJEN_VIDEOS_API_URL
    parts = urlsplit(url)
    if parts.scheme != "https" and not (parts.scheme == "http" and parts.hostname in LOCAL_HOSTS):
        raise LeoandjenError(f"LEOANDJEN_VIDEOS_API_URL must be https:// ({url}), so the token isn't sent in the clear.")
    return httpx.Client(base_url=url if url.endswith("/") else url + "/", transport=transport, timeout=timeout,
                        headers={"Authorization": f"Bearer {settings.LEOANDJEN_VIDEOS_API_TOKEN}",
                                 "Accept": "application/json"})


def _message(response):
    try:
        detail = response.json().get("error", "")
    except ValueError:
        detail = ""
    return f"leoandjen answered {response.status_code}{': ' + detail if detail else ''}."


def _request(method, path, timeout=TIMEOUT, **kwargs):
    try:
        with _client(timeout) as client:
            return client.request(method, path, **kwargs)
    except httpx.TimeoutException:
        raise LeoandjenError("leoandjen didn't answer in time.")
    except httpx.HTTPError as exc:
        raise LeoandjenError(f"Couldn't reach leoandjen: {exc}")


def clear_cache():
    _options_cache.clear()


def options():
    """{"connected", "error", "albums", "tags", "locations"}, cached for a minute."""
    empty = {"albums": [], "tags": [], "locations": []}
    if not configured():
        return {"connected": False, "error": "", **empty}
    cached = _options_cache.get("options")
    if cached and cached[0] > time.monotonic():
        return cached[1]
    try:
        response = _request("GET", "options/")
        if response.status_code != 200:
            raise LeoandjenError(_message(response))
        data = response.json()
        result = {"connected": True, "error": "", "albums": data["albums"], "tags": data["tags"],
                  "locations": data["locations"]}
    except (LeoandjenError, ValueError, KeyError) as exc:
        logger.warning("Couldn't load leoandjen's albums and tags: %s", exc)
        return {"connected": False, "error": str(exc), **empty}
    _options_cache["options"] = (time.monotonic() + OPTIONS_CACHE_SECONDS, result)
    return result


def check():
    """LeoandjenError unless leoandjen answers and accepts the token."""
    response = _request("GET", "options/")
    if response.status_code != 200:
        raise LeoandjenError(_message(response))


def find(job_id):
    """{"id", "url"} of the video this job published, or None."""
    response = _request("GET", "videos/", params={"pipeline_job": str(job_id)})
    if response.status_code == 404:
        return None
    if response.status_code != 200:
        raise LeoandjenError(_message(response))
    return _record(response)


def _record(response):
    try:
        data = response.json()
        return {"id": int(data["id"]), "url": str(data["url"])}
    except (ValueError, KeyError, TypeError):
        raise LeoandjenError("leoandjen's answer wasn't readable.")


def create(job, video_path, poster_path, reader=None):
    """POST the job's details, web copy and poster. Returns {"id", "url"}.
    A 409 (this job already published) counts as success. `reader` wraps each
    open file, so the worker can follow the upload and keep its heartbeat."""
    data = {
        "pipeline_job": str(job.id),
        "name": job.name,
        "date_shot": job.date_shot.isoformat() if job.date_shot else "",
        "description": job.description,
        "coordinates": f"{job.lat}, {job.lon}" if job.lat is not None and job.lon is not None else "",
        "album": [str(pk) for pk in job.album_ids],
        "tags": [str(pk) for pk in job.tag_ids],
        "new_albums": list(job.new_album_names),
        "new_tags": list(job.new_tag_names),
    }
    with open(video_path, "rb") as video, open(poster_path, "rb") as poster:
        files = {
            "video_file": (f"{job.base_name}_web.mp4", reader(video) if reader else video, "video/mp4"),
            "poster": (f"{job.base_name}_web.jpg", reader(poster) if reader else poster, "image/jpeg"),
        }
        response = _request("POST", "videos/", timeout=UPLOAD_TIMEOUT, data=data, files=files)
    if response.status_code in (200, 201, 409):
        return _record(response)
    if response.status_code == 400:
        try:
            errors = response.json().get("errors") or {}
        except ValueError:
            errors = {}
        raise Rejected(errors or {"__all__": [_message(response)]})
    raise LeoandjenError(_message(response))
