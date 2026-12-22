from django.urls import path

from .views import (cancel_view, details_view, folder_new_view, folders_view, frame_view, index_view, poster_view,
                    retry_encode_view, status_json_view)
from .views_publish import discard_view, edit_view, retry_view, review_view, status_view, thumb_view
from .views_upload import check_view, chunk_view, finish_view, start_view

app_name = "video_pipeline"

urlpatterns = [
    path("", index_view, name="index"),
    # GET ?filename=&size=: earlier uploads of what looks like the same file.
    path("upload/check/", check_view, name="upload_check"),
    path("upload/start/", start_view, name="upload_start"),
    # The folder pickers: GET ?path= lists subfolders; POST {parent, name} makes one.
    path("folders/", folders_view, name="folders"),
    path("folders/new/", folder_new_view, name="folder_new"),
    # GET: where the upload stands (for Resume). PUT ?offset=N: one chunk.
    path("<uuid:job_id>/chunk/", chunk_view, name="chunk"),
    path("<uuid:job_id>/finish/", finish_view, name="finish"),
    path("<uuid:job_id>/details/", details_view, name="details"),
    path("<uuid:job_id>/poster/", poster_view, name="poster"),
    # A JPEG of one frame: ?t=<seconds>&size=thumb|preview.
    path("<uuid:job_id>/frame/", frame_view, name="frame"),
    path("<uuid:job_id>/review/", review_view, name="review"),
    path("<uuid:job_id>/status/", status_view, name="status"),
    path("<uuid:job_id>/thumb.jpg", thumb_view, name="thumb"),
    path("<uuid:job_id>/cancel/", cancel_view, name="cancel"),
    # A failed publish: carry on, reopen the details leoandjen turned down, or give up.
    path("<uuid:job_id>/retry/", retry_view, name="retry"),
    path("<uuid:job_id>/edit/", edit_view, name="edit"),
    path("<uuid:job_id>/discard/", discard_view, name="discard"),
    # A failed fingerprint or copy goes back in the worker's queue.
    path("<uuid:job_id>/retry-encode/", retry_encode_view, name="retry_encode"),
    path("<uuid:job_id>/status.json", status_json_view, name="status_json"),
]
