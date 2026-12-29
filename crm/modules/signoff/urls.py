from django.urls import path

from . import views

urlpatterns = [
    path('sign-off/', views.my_signoff, name='my_signoff'),
    path('sign-off/request/', views.signoff_request, name='signoff_request'),
    path('sign-off/status/', views.my_signoff_status, name='my_signoff_status'),
    path('sign-offs/', views.signoff_queue, name='signoff_queue'),
    path('sign-offs/<int:pk>/', views.signoff_detail, name='signoff_detail'),
    path('sign-offs/<int:pk>/decide/', views.signoff_decide, name='signoff_decide'),
    path('sign-offs/files/<int:pk>/', views.signoff_file, name='signoff_file'),
]
