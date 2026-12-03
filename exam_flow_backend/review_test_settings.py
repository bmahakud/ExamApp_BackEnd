"""Isolated SQLite settings for the review API regression tests."""

import os
from tempfile import TemporaryDirectory

from django.db import connections

# Keep the base settings' startup tenant lookup off the configured database.
original_database_url = os.environ.get('DATABASE_URL')
os.environ['DATABASE_URL'] = 'postgresql://unused:unused@127.0.0.1:1/unused'
try:
    from .settings import *  # noqa: F403
finally:
    if original_database_url is None:
        os.environ.pop('DATABASE_URL', None)
    else:
        os.environ['DATABASE_URL'] = original_database_url

DATABASES = {
    'default': {
        'ENGINE': 'django.db.backends.sqlite3',
        'NAME': ':memory:',
        'TEST': {'MIGRATE': False},
    },
}
CACHES = {'default': {'BACKEND': 'django.core.cache.backends.locmem.LocMemCache'}}
_test_media = TemporaryDirectory(prefix='examapp-review-')
MEDIA_ROOT = _test_media.name

# The startup lookup can initialize the default connection before these
# settings finish loading. Clear that cached connection and configuration.
if hasattr(connections._connections, 'default'):
    del connections['default']
connections.__dict__.pop('settings', None)
connections._settings = None
