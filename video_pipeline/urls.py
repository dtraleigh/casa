from django.urls import path

from .views import cancel_view, details_view, index_view, retry_encode_view, status_json_view
from .views_upload import chunk_view, finish_view, start_view

app_name = "video_pipeline"

urlpatterns = [
    path("", index_view, name="index"),
    path("upload/start/", start_view, name="upload_start"),
    # GET: where the upload stands (for Resume). PUT ?offset=N: one chunk.
    path("<uuid:job_id>/chunk/", chunk_view, name="chunk"),
    path("<uuid:job_id>/finish/", finish_view, name="finish"),
    path("<uuid:job_id>/details/", details_view, name="details"),
    path("<uuid:job_id>/cancel/", cancel_view, name="cancel"),
    # A failed fingerprint or copy goes back in the worker's queue.
    path("<uuid:job_id>/retry-encode/", retry_encode_view, name="retry_encode"),
    path("<uuid:job_id>/status.json", status_json_view, name="status_json"),
]
