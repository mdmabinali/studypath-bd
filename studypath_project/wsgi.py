"""
WSGI config for studypath_project project.

It exposes the WSGI callable as a module-level variable named ``application``.

For more information on this file, see
https://docs.djangoproject.com/en/5.2/howto/deployment/wsgi/
"""

import os

from django.core.wsgi import get_wsgi_application

os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'studypath_project.settings')

application = get_wsgi_application()
app = application


def _ensure_vercel_sqlite_migrated():
    """Initialize ephemeral SQLite tables and demo catalog only when Postgres is unset."""
    if os.environ.get('VERCEL') != '1' and not os.environ.get('VERCEL_ENV'):
        return
    from django.conf import settings
    from django.core.management import call_command

    db_conf = settings.DATABASES['default']
    if db_conf.get('ENGINE') != 'django.db.backends.sqlite3':
        return
    db_path = db_conf.get('NAME')
    marker_path = '/tmp/.studypath_migrated'
    if db_path and not (os.path.exists(db_path) and os.path.exists(marker_path)):
        call_command('migrate', interactive=False, verbosity=0)
        with open(marker_path, 'w', encoding='utf-8') as marker:
            marker.write('ok')


_ensure_vercel_sqlite_migrated()
