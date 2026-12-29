from django.urls import path

from . import views

app_name = 'core'

urlpatterns = [
    path('', views.home, name='home'),
    path('catalog/', views.catalog_api, name='catalog'),
    path('recommendations/', views.recommendations_api, name='recommendations'),
    path('api/recommendations/summary/', views.recommendations_summary_api, name='recommendations_summary_api'),
    path('api/profile/', views.api_profile, name='api_profile'),
    path('api/subjects/suggest/', views.api_subjects_suggest, name='api_subjects_suggest'),
    path('api/countries/', views.api_countries, name='api_countries'),
    path('api/countries/<slug:country_slug>/coverage/', views.api_country_coverage, name='api_country_coverage'),
    path('api/countries/<slug:country_slug>/universities/', views.universities_api, name='api_country_universities'),
    path('api/universities/', views.universities_api, name='universities_api'),
    path('api/universities/<slug:slug>/', views.university_detail_api, name='university_detail_api'),
    path('api/universities/<slug:slug>/courses/', views.university_courses_api, name='university_courses_api'),
    path('api/courses/<int:course_id>/', views.course_detail_api, name='course_detail_api'),
    path('api/admin/discovery/coverage/', views.api_admin_discovery_coverage, name='api_admin_discovery_coverage'),
    path('api/admin/sync/status/', views.api_admin_sync_status, name='api_admin_sync_status'),
    path('api/admin/sync/history/', views.api_admin_sync_history, name='api_admin_sync_history'),
    path('api/admin/discovery/run/', views.api_admin_discovery_run, name='api_admin_discovery_run'),
    path('api/admin/sync/run/', views.api_admin_sync_run, name='api_admin_sync_run'),
    path('api/admin/universities/<slug:slug>/resync/', views.api_admin_university_resync, name='api_admin_university_resync'),
    path('profile/current/', views.current_profile, name='current_profile'),
    path('profile/save/', views.save_profile, name='save_profile'),
]
