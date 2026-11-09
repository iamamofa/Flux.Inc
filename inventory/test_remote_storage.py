import io
from unittest.mock import Mock, patch

from django.contrib.auth.models import User
from django.core.files.base import ContentFile
from django.core.files.storage import Storage
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import SimpleTestCase, TestCase, override_settings
from django.utils import timezone
from PIL import Image

from .models import MSDSFile, UserApplication, UserProfile
from .tasks import scan_file_for_viruses


class RemoteStorage(Storage):
    """A storage double with no filesystem path, like S3/R2."""

    def __init__(self):
        self.files = {}

    def _open(self, name, mode='rb'):
        return ContentFile(self.files[name], name=name)

    def _save(self, name, content):
        self.files[name] = b''.join(content.chunks())
        return name

    def exists(self, name):
        return name in self.files

    def delete(self, name):
        self.files.pop(name, None)


class RemoteApplicationImageTests(TestCase):
    def test_new_upload_is_optimized_without_a_local_path(self):
        image = io.BytesIO()
        Image.new('RGBA', (1600, 800), (255, 0, 0, 128)).save(image, format='PNG')
        storage = RemoteStorage()
        field = UserApplication._meta.get_field('id_image')

        with patch.object(field, 'storage', storage):
            application = UserApplication.objects.create(
                first_name='Research', last_name='User',
                email='research@example.invalid', workplace='Lab',
                department='Research',
                id_image=SimpleUploadedFile(
                    'id.png', image.getvalue(), content_type='image/png'
                ),
            )

            with application.id_image.open('rb') as saved_file:
                with Image.open(saved_file) as optimized:
                    self.assertEqual(optimized.size, (800, 400))
                    self.assertEqual(optimized.mode, 'RGB')

            # Editing application details must not download and rewrite the image.
            stored_name = application.id_image.name
            stored_content = storage.files[stored_name]
            with patch.object(storage, 'open', side_effect=AssertionError('unexpected read')):
                application.workplace = 'Updated lab'
                application.save(update_fields=['workplace'])
            self.assertEqual(application.id_image.name, stored_name)
            self.assertEqual(storage.files[stored_name], stored_content)

    def test_fixture_import_has_no_registration_side_effects(self):
        # Moving the database to PostgreSQL must restore profiles from fixtures
        # rather than create duplicate rows or send approval emails again.
        user = User(username='restored-user')
        user.save_base(raw=True)
        self.assertFalse(UserProfile.objects.filter(user=user).exists())
        UserProfile.objects.create(user=user)

        application = UserApplication(
            first_name='Restored', last_name='User', email='restored@example.invalid',
            workplace='Lab', department='Research', id_image='user_applications/id.png',
            is_approved=True, created_at=timezone.now(), updated_at=timezone.now(),
        )
        with patch('inventory.models.EmailMultiAlternatives') as email:
            application.save_base(raw=True)
        email.assert_not_called()


@override_settings(CLAMAV_ENABLED=True, CLAMAV_SOCKET='/tmp/clamd.sock')
class RemoteVirusScanTests(SimpleTestCase):
    def test_scanner_reads_remote_storage_as_a_stream(self):
        storage = RemoteStorage()
        storage.files['msds_files/safety.pdf'] = b'PDF content'
        field = MSDSFile._meta.get_field('file')

        with patch.object(field, 'storage', storage):
            for result, expected in (
                (None, 'clean'),
                ({'stream': ('FOUND', 'Test virus')}, 'infected'),
            ):
                with self.subTest(result=expected):
                    msds = MSDSFile(file='msds_files/safety.pdf')
                    msds.save = Mock()
                    scanner = Mock()

                    def scan_stream(uploaded_file):
                        self.assertEqual(uploaded_file.read(), b'PDF content')
                        return result

                    scanner.scan_stream.side_effect = scan_stream
                    with patch('inventory.tasks.MSDSFile.objects.get', return_value=msds), \
                            patch('inventory.tasks.pyclamd.ClamdUnixSocket', return_value=scanner):
                        scan_file_for_viruses.run(1)

                    self.assertEqual(msds.scan_result, expected)
                    msds.save.assert_called_once_with()
