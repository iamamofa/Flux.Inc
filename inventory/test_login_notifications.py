"""One branded email for every successful account sign-in; delivery cannot block it."""

from datetime import timedelta
from io import StringIO
from unittest.mock import patch

from django.contrib.auth.models import User
from django.contrib.auth.signals import user_logged_in
from django.core import mail
from django.core.management import call_command
from django.db import transaction
from django.test import RequestFactory, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from .login_notifications import (
    MAX_ATTEMPTS, _worker, client_address, describe_device, dispatch_login_notifications,
    send_login_notification, send_pending_login_notifications,
)
from .models import LoginEmailNotification, Project, ProjectLoginEvent


@override_settings(
    EMAIL_BACKEND='django.core.mail.backends.locmem.EmailBackend',
    DEFAULT_FROM_EMAIL='Flux <notifications@example.com>',
    SITE_URL='https://flux.example.org', FLUX_TRUST_PROXY=False,
)
class LoginNotificationTests(TestCase):
    agent = 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/131.0.0.0 Safari/537.36'

    @classmethod
    def setUpTestData(cls):
        cls.user = User.objects.create_user('signin-user', 'person@example.org', 'Sign-in-password-429!')
        cls.user.first_name = '<Justice>'
        cls.user.save(update_fields=['first_name'])
        cls.user.profile.time_zone = 'Africa/Johannesburg'
        cls.user.profile.save(update_fields=['time_zone'])
        cls.project = Project.objects.create(name='Sign-in project', project_manager=cls.user)
        cls.user.profile.managed_projects.add(cls.project)
        Project.objects.create(name='Second project', project_manager=cls.user)

    def signal(self, user=None, path='/login/', address='203.0.113.42', agent=None):
        request = RequestFactory().post(path, REMOTE_ADDR=address, HTTP_USER_AGENT=agent or self.agent)
        user_logged_in.send(sender=User, request=request, user=user or self.user)
        return LoginEmailNotification.objects.latest('occurred_at')

    def test_login_queues_once_for_all_projects_then_sends_multipart_receipt(self):
        response = self.client.post(reverse('login'), {
            'email': self.user.email, 'password': 'Sign-in-password-429!',
        }, REMOTE_ADDR='203.0.113.42', HTTP_USER_AGENT=self.agent)
        self.assertEqual(response.status_code, 302)
        self.assertEqual(LoginEmailNotification.objects.count(), 1)
        self.assertEqual(ProjectLoginEvent.objects.filter(user=self.user).count(), 2)
        receipt = LoginEmailNotification.objects.get()
        self.assertTrue(receipt.first_sign_in)
        self.assertFalse(receipt.new_context)
        self.assertEqual(receipt.time_zone, 'Africa/Johannesburg')
        self.assertEqual(receipt.device_label, 'Chrome 131 on Windows')
        self.assertTrue(send_login_notification(receipt.pk))
        self.assertEqual(len(mail.outbox), 1)
        message = mail.outbox[0]
        self.assertEqual(message.to, [self.user.email])
        self.assertEqual(message.subject, 'You signed in to Flux')
        self.assertEqual(message.from_email, 'Flux <notifications@example.com>')
        self.assertIn('203.0.113.42', message.body)
        self.assertIn('Africa/Johannesburg', message.body)
        self.assertIn('UTC+0200', message.body)
        self.assertIn('https://flux.example.org/forgot-password/', message.body)
        html, content_type = message.alternatives[0]
        self.assertEqual(content_type, 'text/html')
        self.assertIn('SUCCESSFUL SIGN-IN', html)
        self.assertIn('&lt;Justice&gt;', html)
        self.assertIn('Secure my account', html)
        self.assertNotIn('Sign-in-password', message.body + html)
        receipt.refresh_from_db()
        self.assertIsNotNone(receipt.sent_at)
        self.assertFalse(send_login_notification(receipt.pk))
        self.assertEqual(len(mail.outbox), 1)

    def test_repeat_logins_each_get_receipt_and_only_changed_context_is_flagged(self):
        first = self.signal()
        second = self.signal()
        third = self.signal(address='203.0.113.43')
        self.assertFalse(second.new_context)
        self.assertTrue(third.new_context)
        self.assertEqual(send_pending_login_notifications(), 3)
        self.assertEqual(len(mail.outbox), 3)
        self.assertIn('Some sign-in details look new', mail.outbox[2].body)
        self.assertIn('VPN', mail.outbox[2].body)
        self.assertNotIn('Some sign-in details look new', mail.outbox[0].body)
        self.assertTrue(first.first_sign_in)

    def test_administrator_login_also_gets_receipt(self):
        admin = User.objects.create_superuser('alert-admin', 'admin@example.org', 'Admin-password-429!')
        response = self.client.post(reverse('admin:login'), {
            'username': admin.username, 'password': 'Admin-password-429!', 'next': '/admin/',
        })
        self.assertEqual(response.status_code, 302)
        receipt = LoginEmailNotification.objects.get()
        self.assertEqual(receipt.user, admin)
        self.assertEqual(receipt.account_area, 'Flux administration')
        self.assertTrue(send_login_notification(receipt.pk))
        self.assertEqual(mail.outbox[0].to, ['admin@example.org'])

    def test_failed_logins_and_page_refreshes_do_not_queue_receipts(self):
        self.client.post(reverse('login'), {'email': self.user.email, 'password': 'wrong'})
        self.client.get(reverse('login'))
        self.assertFalse(LoginEmailNotification.objects.exists())

    @patch('inventory.login_notifications.dispatch_login_notifications')
    def test_dispatch_waits_for_commit_and_rolled_back_login_does_not_dispatch(self, dispatch):
        with self.captureOnCommitCallbacks(execute=True):
            self.signal()
            dispatch.assert_not_called()
        dispatch.assert_called_once()
        dispatch.reset_mock()
        with self.captureOnCommitCallbacks(execute=True):
            with transaction.atomic():
                self.signal()
                transaction.set_rollback(True)
        dispatch.assert_not_called()
        self.assertEqual(LoginEmailNotification.objects.count(), 1)

    @patch('inventory.login_notifications.EmailMultiAlternatives.send', side_effect=RuntimeError('SMTP unavailable'))
    def test_delivery_failure_is_retained_and_successful_retry_does_not_duplicate(self, sender):
        receipt = self.signal()
        self.assertFalse(send_login_notification(receipt.pk))
        receipt.refresh_from_db()
        self.assertIsNone(receipt.sent_at)
        self.assertEqual(receipt.last_error, 'RuntimeError')
        self.assertEqual(receipt.attempt_count, 1)
        self.assertFalse(send_login_notification(receipt.pk))
        sender.assert_called_once()
        sender.side_effect = None
        sender.return_value = 1
        LoginEmailNotification.objects.filter(pk=receipt.pk).update(next_attempt_at=timezone.now() - timedelta(seconds=1))
        self.assertTrue(send_login_notification(receipt.pk))
        self.assertFalse(send_login_notification(receipt.pk))
        self.assertEqual(sender.call_count, 2)

    @patch('inventory.login_notifications.LoginEmailNotification.objects.create', side_effect=RuntimeError('Queue unavailable'))
    def test_queue_failure_does_not_block_authentication(self, create):
        response = self.client.post(reverse('login'), {
            'email': self.user.email, 'password': 'Sign-in-password-429!',
        })
        self.assertEqual(response.status_code, 302)
        self.assertEqual(int(self.client.session['_auth_user_id']), self.user.pk)

    def test_retry_command_handles_pending_and_explicitly_requeues_exhausted_receipts(self):
        receipt = self.signal()
        LoginEmailNotification.objects.filter(pk=receipt.pk).update(attempt_count=MAX_ATTEMPTS)
        output = StringIO()
        call_command('send_login_notifications', stdout=output)
        self.assertIn('Sent 0', output.getvalue())
        call_command('send_login_notifications', retry_failed=True, stdout=output)
        self.assertEqual(len(mail.outbox), 1)
        receipt.refresh_from_db()
        self.assertIsNotNone(receipt.sent_at)

    def test_unknown_metadata_and_invalid_time_zone_are_safe(self):
        self.user.profile.time_zone = 'invalid-zone'
        self.user.profile.save(update_fields=['time_zone'])
        self.user.refresh_from_db()
        user_logged_in.send(sender=User, request=None, user=self.user)
        receipt = LoginEmailNotification.objects.get()
        self.assertEqual(receipt.time_zone, 'UTC')
        self.assertIsNone(receipt.ip_address)
        self.assertEqual(receipt.device_type, 'Unknown')
        self.assertTrue(send_login_notification(receipt.pk))
        self.assertIn('Connection IP: Unavailable', mail.outbox[0].body)

    def test_accounts_without_deliverable_addresses_are_skipped(self):
        for address in ('', 'not-an-email'):
            self.user.email = address
            user_logged_in.send(sender=User, request=None, user=self.user)
        self.assertFalse(LoginEmailNotification.objects.exists())

    def test_untrusted_proxy_headers_cannot_spoof_the_receipt_ip(self):
        request = RequestFactory().post('/', REMOTE_ADDR='203.0.113.42',
            HTTP_X_FORWARDED_FOR='198.51.100.5', HTTP_CF_CONNECTING_IP='198.51.100.6')
        self.assertEqual(client_address(request), '203.0.113.42')
        with override_settings(FLUX_TRUST_PROXY=True):
            self.assertEqual(client_address(request), '198.51.100.6')

    def test_common_mobile_browsers_are_described_without_storing_raw_agent(self):
        self.assertEqual(describe_device('Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) Version/17.0 Mobile/15E148 Safari/604.1'), ('Safari 17 on iOS', 'Mobile'))
        self.assertEqual(describe_device('Mozilla/5.0 (Linux; Android 13) Chrome/131.0 Mobile Safari/537.36'), ('Chrome 131 on Android', 'Mobile'))
        self.assertEqual(describe_device('Mozilla/5.0 (Windows NT 10.0) Chrome/131.0 Safari/537.36 Edg/131.0'), ('Edge 131 on Windows', 'Desktop'))

    @patch('inventory.login_notifications._worker_thread', None)
    @patch('inventory.login_notifications.threading.Thread')
    def test_dispatch_starts_only_one_background_worker(self, worker_class):
        worker_class.return_value.is_alive.return_value = True
        dispatch_login_notifications()
        dispatch_login_notifications()
        worker_class.assert_called_once_with(target=_worker, name='flux-login-mail', daemon=True)
        worker_class.return_value.start.assert_called_once()

    @patch('inventory.login_notifications.close_old_connections')
    @patch('inventory.login_notifications.send_pending_login_notifications')
    @patch('inventory.login_notifications._wake_worker.wait', side_effect=[False, StopIteration])
    def test_worker_periodically_retries_without_another_sign_in(self, wait, send_pending, close):
        with self.assertRaises(StopIteration):
            _worker()
        self.assertEqual(send_pending.call_count, 2)
        self.assertEqual(wait.call_count, 2)
