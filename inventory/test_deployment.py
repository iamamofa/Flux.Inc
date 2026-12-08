"""Production configuration must not silently use disposable local storage."""

import os
from pathlib import Path
import subprocess
import sys

from django.test import SimpleTestCase


class CloudflareConfigurationTests(SimpleTestCase):
    production_env = {
        'FLUX_SECRET_KEY': 'a-test-key-that-is-at-least-fifty-characters-long-123456789',
        'DATABASE_URL': 'postgresql://flux:unused@localhost/flux?sslmode=require',
        'R2_ACCOUNT_ID': 'test-account',
        'R2_BUCKET_NAME': 'flux-media',
        'R2_ACCESS_KEY_ID': 'test-access-key',
        'R2_SECRET_ACCESS_KEY': 'test-secret-key',
        'FLUX_ALLOWED_HOSTS': 'flux.justiceoheneamofa.workers.dev',
        'FLUX_CSRF_TRUSTED_ORIGINS': 'https://flux.justiceoheneamofa.workers.dev',
    }

    def load_settings(self, overrides=None, module='inventory_system.settings_cloudflare', code=''):
        environment = {
            name: value for name, value in os.environ.items()
            if not name.startswith(('FLUX_', 'R2_')) and name != 'DATABASE_URL'
        }
        environment.update(self.production_env)
        for name, value in (overrides or {}).items():
            if value is None:
                environment.pop(name, None)
            else:
                environment[name] = value
        environment['DJANGO_SETTINGS_MODULE'] = module
        return subprocess.run(
            [sys.executable, '-c', (
                'import dotenv\ndotenv.load_dotenv = lambda *args, **kwargs: None\n'
                f'import {module} as settings\n{code}'
            )],
            env=environment, cwd=Path(__file__).resolve().parent.parent,
            capture_output=True, text=True, check=False,
        )

    def test_postgres_and_private_signed_r2_urls_without_network(self):
        result = self.load_settings(code='''
from storages.backends.s3 import S3Storage
assert settings.DATABASES['default']['ENGINE'] == 'django.db.backends.postgresql'
assert settings.DATABASES['default']['OPTIONS']['sslmode'] == 'require'
assert not settings.DEBUG
storage = S3Storage(
    access_key=settings.AWS_ACCESS_KEY_ID,
    secret_key=settings.AWS_SECRET_ACCESS_KEY,
    bucket_name=settings.AWS_STORAGE_BUCKET_NAME,
    endpoint_url=settings.AWS_S3_ENDPOINT_URL,
    region_name=settings.AWS_S3_REGION_NAME,
    signature_version=settings.AWS_S3_SIGNATURE_VERSION,
    addressing_style=settings.AWS_S3_ADDRESSING_STYLE,
)
url = storage.url('user_applications/private-id.png')
assert 'r2.cloudflarestorage.com' in url
assert 'X-Amz-Signature=' in url
''')
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_rejects_missing_database_and_disposable_storage(self):
        cases = [
            ({'DATABASE_URL': None}, 'DATABASE_URL'),
            ({'DATABASE_URL': 'sqlite:///:memory:'}, 'requires PostgreSQL'),
            ({'FLUX_MEDIA_STORAGE': 'filesystem'}, 'requires FLUX_MEDIA_STORAGE=r2'),
            ({'R2_SECRET_ACCESS_KEY': None}, 'R2_SECRET_ACCESS_KEY'),
            ({'FLUX_DEBUG': 'true'}, 'requires FLUX_DEBUG=false'),
            ({'FLUX_SECRET_KEY': 'short'}, 'at least 50 characters'),
        ]
        for overrides, expected in cases:
            with self.subTest(overrides=list(overrides)):
                result = self.load_settings(overrides)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(expected, result.stderr)

    def test_local_development_still_uses_sqlite_and_filesystem(self):
        result = self.load_settings(
            {'DATABASE_URL': None, 'FLUX_DEBUG': 'true'},
            module='inventory_system.settings', code='''
assert settings.DATABASES['default']['ENGINE'] == 'django.db.backends.sqlite3'
assert settings.FLUX_MEDIA_STORAGE == 'filesystem'
''',
        )
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_email_backend_selection_and_sender(self):
        cases = [
            ({'FLUX_DEBUG': 'true'},
             'django.core.mail.backends.console.EmailBackend', 'noreply@example.invalid'),
            ({'FLUX_DEBUG': 'false'},
             'django.core.mail.backends.smtp.EmailBackend', 'noreply@example.invalid'),
            ({'FLUX_DEBUG': 'true', 'FLUX_EMAIL_USER': 'sender@example.com',
              'FLUX_EMAIL_PASSWORD': 'test-password', 'FLUX_FROM_EMAIL': ''},
             'django.core.mail.backends.smtp.EmailBackend', 'sender@example.com'),
            ({'FLUX_DEBUG': 'true', 'FLUX_EMAIL_USER': 'sender@example.com'},
             'django.core.mail.backends.smtp.EmailBackend', 'sender@example.com'),
            ({'FLUX_DEBUG': 'true', 'FLUX_EMAIL_BACKEND': '', 'FLUX_FROM_EMAIL': ''},
             'django.core.mail.backends.console.EmailBackend', 'noreply@example.invalid'),
            ({'FLUX_DEBUG': 'true',
              'FLUX_EMAIL_BACKEND': 'django.core.mail.backends.locmem.EmailBackend',
              'FLUX_FROM_EMAIL': 'custom@example.com'},
             'django.core.mail.backends.locmem.EmailBackend', 'custom@example.com'),
        ]
        for overrides, backend, sender in cases:
            with self.subTest(overrides=overrides):
                result = self.load_settings(
                    overrides, module='inventory_system.settings',
                    code=(f'assert settings.EMAIL_BACKEND == {backend!r}\n'
                          f'assert settings.DEFAULT_FROM_EMAIL == {sender!r}\n'),
                )
                self.assertEqual(result.returncode, 0, result.stderr)
