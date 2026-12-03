from django.urls import path

from . import views

app_name = 'core'

urlpatterns = [
    path('', views.home, name='home'),
    path('catalog/', views.catalog_api, name='catalog'),
    path('profile/current/', views.current_profile, name='current_profile'),
    path('profile/save/', views.save_profile, name='save_profile'),
]
