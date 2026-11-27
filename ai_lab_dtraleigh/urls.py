from django.urls import path

from ai_lab_dtraleigh.views import index_view, posts_view, switch_site_view, sync_view
from ai_lab_dtraleigh.views_cleanup import (
    apply_view, batch_run_view, batch_undo_view, batch_view, changes_view, cleanup_view,
)
from ai_lab_dtraleigh.views_guide import guide_view, reapply_view
from ai_lab_dtraleigh.views_suggest import (
    districts_guess_view, districts_view, post_suggest_view, post_view, rules_view,
)

app_name = 'ai_lab_dtraleigh'

urlpatterns = [
    path('', index_view, name='index'),
    path('site/', switch_site_view, name='switch_site'),
    path('tags/', posts_view, name='posts'),
    path('tags/guide/', guide_view, name='guide'),
    path('tags/sync/', sync_view, name='sync'),
    path('tags/reapply/', reapply_view, name='reapply'),
    path('tags/posts/<int:post_id>/', post_view, name='post'),
    path('tags/posts/<int:post_id>/suggest/', post_suggest_view, name='post_suggest'),
    path('tags/rules/', rules_view, name='rules'),
    path('tags/districts/', districts_view, name='districts'),
    path('tags/districts/guess/', districts_guess_view, name='districts_guess'),
    path('tags/cleanup/', cleanup_view, name='cleanup'),
    path('tags/apply/', apply_view, name='apply'),
    path('tags/changes/', changes_view, name='changes'),
    path('tags/changes/<int:batch_id>/', batch_view, name='batch'),
    path('tags/changes/<int:batch_id>/run/', batch_run_view, name='batch_run'),
    path('tags/changes/<int:batch_id>/undo/', batch_undo_view, name='batch_undo'),
]
