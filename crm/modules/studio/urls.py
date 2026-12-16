from django.urls import path

from . import views

urlpatterns = [
    path('studio/', views.home, name='studio_home'),
    path('studio/list/', views.WorkList.as_view(), name='studio_list'),
    path('studio/mine/', views.mine, name='studio_mine'),
    path('studio/mine/live/', views.mine_live, name='studio_mine_live'),
    path('studio/new/', views.new_request, name='studio_new'),
    path('studio/<int:pk>/add-file/', views.task_file, name='studio_task_file'),
    path('studio/new/<slug:category>/', views.new_request_form, name='studio_new_form'),
    path('studio/settings/questions/', views.brief_settings, name='studio_brief_settings'),
    path('studio/notes/<int:pk>/ack/', views.note_ack, name='studio_note_ack'),
    path('studio/<int:pk>/note/', views.note_post, name='studio_note'),
    path('studio/packages/', views.package_list, name='studio_packages'),
    path('studio/escalations/', views.escalation_list, name='studio_escalations'),
    path('studio/ads/', views.ad_list, name='studio_ads'),
    path('studio/settings/checks/', views.qa_settings, name='studio_qa_settings'),
    path('studio/evidence/<int:pk>/', views.evidence_file, name='studio_evidence'),
    path('studio/<int:pk>/files/begin/', views.upload_begin, name='studio_upload_begin'),
    path('studio/<int:pk>/files/finish/', views.upload_finish, name='studio_upload_finish'),
    path('studio/upload/', views.upload, name='studio_upload'),
    path('studio/upload/file/', views.upload_file, name='studio_upload_file'),
    path('studio/upload/send/', views.upload_send, name='studio_upload_send'),
    path('studio/upload/voice/', views.upload_voice, name='studio_upload_voice'),
    path('studio/voice/<int:pk>/', views.voice_file, name='studio_voice'),
    path('studio/<int:pk>/voice/', views.voice_post, name='studio_voice_post'),
    path('studio/requirements/', views.requirement_list, name='studio_requirements'),
    path('studio/requirements/<int:pk>/', views.requirement_detail, name='studio_requirement'),
    path('studio/requirements/<int:pk>/add/', views.requirement_add, name='studio_requirement_add'),
    path('studio/requirements/<int:pk>/bulk/', views.requirement_bulk, name='studio_requirement_bulk'),
    path('studio/team/', views.team, name='studio_team'),
    path('studio/files/<int:pk>/', views.file, name='studio_file'),
    path('studio/files/<int:pk>/thumb/', views.thumb, name='studio_thumb'),
    path('studio/clients/<int:pk>/logins/', views.client_logins, name='studio_client_logins'),
    path('studio/<int:pk>/', views.detail, name='studio_detail'),
    path('studio/<int:pk>/do/<slug:verb>/', views.action, name='studio_action'),
    # The module used to live at /crm/images/. Shared links, saved notifications and installed apps still point there, so every old
    # address keeps working and moves to its new home (same numbers, because nothing was renumbered).
    path('images/', views.legacy_redirect, name='studio_legacy_home'),
    path('images/<path:rest>', views.legacy_redirect, name='studio_legacy'),
]
