from django.urls import path

from ai_lab_dtraleigh.views import index_view, posts_view, switch_site_view, sync_view

app_name = 'ai_lab_dtraleigh'

urlpatterns = [
    path('', index_view, name='index'),
    path('site/', switch_site_view, name='switch_site'),
    path('tags/', posts_view, name='posts'),
    path('tags/sync/', sync_view, name='sync'),
]
