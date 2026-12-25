from django.apps import AppConfig
from django.core.cache import cache
from django.db.models.signals import post_delete, post_save


def _invalidate_public_catalog_cache(**kwargs):
    cache.delete('studypath_public_catalog_v1')


class CoreConfig(AppConfig):
    default_auto_field = 'django.db.models.BigAutoField'
    name = 'core'

    def ready(self):
        from .models import Campus, Country, Course, Scholarship, University

        for model_cls in (Country, University, Course, Campus, Scholarship):
            post_save.connect(
                _invalidate_public_catalog_cache,
                sender=model_cls,
                dispatch_uid=f'studypath_cache_save_{model_cls.__name__}',
            )
            post_delete.connect(
                _invalidate_public_catalog_cache,
                sender=model_cls,
                dispatch_uid=f'studypath_cache_del_{model_cls.__name__}',
            )
