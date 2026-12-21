from django.contrib import admin
from django.urls import path, include

urlpatterns = [
    path('admin/', admin.site.urls),
    path('', include('core.urls')),
    path('wemo/', include('wemo.urls', namespace='wemo')),
    path('mycroft/', include('ai_lab_chatbot.urls', namespace='ai_lab_chatbot')),
    path('dtraleigh/', include('ai_lab_dtraleigh.urls', namespace='ai_lab_dtraleigh')),
    path('videos/', include('video_pipeline.urls', namespace='video_pipeline')),
]
