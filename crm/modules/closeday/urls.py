from django.urls import path

from . import views

urlpatterns = [
    path('close-day/', views.close_day, name='close_day'),
    path('close-day/submit/', views.close_day_submit, name='close_day_submit'),
    path('close-day/evidence/', views.evidence_upload, name='closeday_evidence_upload'),
    path('close-day/evidence/<int:pk>/file/', views.evidence_file, name='closeday_evidence_file'),
    path('close-day/evidence/<int:pk>/<str:action>/', views.evidence_review, name='closeday_evidence_review'),
    path('close-day/override/<int:pk>/', views.override, name='closeday_override'),
    path('live/', views.live_board, name='live_board'),
    path('contacts/intent/', views.contact_intent, name='contact_intent'),
]
