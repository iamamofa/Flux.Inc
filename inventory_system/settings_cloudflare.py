"""Production settings for the Cloudflare Container (never use ephemeral data)."""

import os

from django.core.exceptions import ImproperlyConfigured

# Fail before importing base settings so missing configuration is actionable.
if not os.getenv('DATABASE_URL'):
    raise ImproperlyConfigured('Set the DATABASE_URL Cloudflare secret to your PostgreSQL connection URL')
if os.getenv('FLUX_DEBUG', 'false').strip().lower() not in {'false', '0', 'no', 'off'}:
    raise ImproperlyConfigured('Cloudflare deployment requires FLUX_DEBUG=false')
os.environ.setdefault('FLUX_DEBUG', 'false')
os.environ.setdefault('FLUX_MEDIA_STORAGE', 'r2')

from .settings import *  # noqa: E402,F403

if DATABASES['default']['ENGINE'] != 'django.db.backends.postgresql':
    raise ImproperlyConfigured('Cloudflare deployment requires PostgreSQL; SQLite files are not persistent')
if FLUX_MEDIA_STORAGE != 'r2':
    raise ImproperlyConfigured('Cloudflare deployment requires FLUX_MEDIA_STORAGE=r2')
if len(SECRET_KEY) < 50:
    raise ImproperlyConfigured('Set FLUX_SECRET_KEY to a random value of at least 50 characters')
if not ALLOWED_HOSTS or '*' in ALLOWED_HOSTS:
    raise ImproperlyConfigured('Set FLUX_ALLOWED_HOSTS to the Worker hostname or custom domain')
if not CSRF_TRUSTED_ORIGINS:
    raise ImproperlyConfigured('Set FLUX_CSRF_TRUSTED_ORIGINS to the HTTPS origin of the Worker')
