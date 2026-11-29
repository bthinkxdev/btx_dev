from django.urls import path

from . import chat, views

urlpatterns = [
    path('business-staff/', views.desk_home, name='desk_home'),
    # the chat
    path('business-staff/chats/', chat.chat_list, name='bee_chats'),
    path('business-staff/chats/<int:pk>/', chat.chat_open, name='bee_chat'),
    path('business-staff/chats/<int:pk>/<slug:verb>/', chat.chat_edit, name='bee_chat_edit'),
    path('business-staff/send/', chat.send, name='bee_send'),
    path('business-staff/messages/<int:pk>/step/', chat.step, name='bee_step'),
    path('business-staff/messages/<int:pk>/stop/', chat.stop, name='bee_stop'),
    path('business-staff/messages/<int:pk>/retry/', chat.retry, name='bee_retry'),
    path('business-staff/changes/<int:pk>/<slug:verb>/', chat.change_decide, name='bee_change'),
    path('business-staff/files/', chat.file_upload, name='bee_file_upload'),
    path('business-staff/files/<int:pk>/', chat.file_download, name='bee_file'),
    path('business-staff/briefing/', views.desk_briefing_generate, name='desk_briefing_generate'),
    path('business-staff/suggestions/refresh/', views.desk_actions_refresh, name='desk_actions_refresh'),
    path('business-staff/actions/<int:pk>/<slug:verb>/', views.desk_action, name='desk_action'),
    path('business-staff/goals/', views.desk_goals, name='desk_goals'),
    path('business-staff/goals/<int:pk>/delete/', views.desk_goal_delete, name='desk_goal_delete'),
    path('business-staff/plan/', views.desk_plan, name='desk_plan'),
    path('business-staff/plan/<int:pk>/review/', views.desk_plan_review, name='desk_plan_review'),
    path('business-staff/plan/<int:pk>/reread/', views.desk_plan_reread, name='desk_plan_reread'),
    path('business-staff/plan/<int:pk>/delete/', views.desk_plan_delete, name='desk_plan_delete'),
]
