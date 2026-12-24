from django.urls import path

from . import views

urlpatterns = [
    path('team/today/', views.team_today, name='team_today'),
    path('team/today/tick/', views.team_tick, name='team_tick'),
    path('team/report/', views.team_report, name='team_report'),
]
