"""Notification settings reflect real stock and delivery state, with private previews."""

from datetime import time, timedelta
from unittest.mock import patch

from django.contrib.auth.models import User
from django.core import mail
from django.core.cache import cache
from django.core.mail.backends.locmem import EmailBackend
from django.test import Client, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from .models import Consumable, LowStockEmailDelivery, Project
from .management.commands.send_scheduled_low_stock_alerts import Command


@override_settings(
    EMAIL_BACKEND='django.core.mail.backends.smtp.EmailBackend',
    EMAIL_HOST_USER='sender@example.org', EMAIL_HOST_PASSWORD='test-only',
    DEFAULT_FROM_EMAIL='Flux <sender@example.org>', SITE_URL='https://flux.example.org',
)
class NotificationPreferenceTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.manager = User.objects.create_user('notification-owner', 'owner@example.org')
        cls.member = User.objects.create_user('notification-member', 'member@example.org')
        cls.project = Project.objects.create(name='Notification Lab', project_manager=cls.manager)
        cls.project.project_members.add(cls.member)
        cls.manager.profile.managed_projects.add(cls.project)
        cls.member.profile.managed_projects.add(cls.project)
        cls.url = reverse('project_settings', kwargs={'project_name': cls.project.name})

    def setUp(self):
        cache.clear()
        self.client.force_login(self.manager)

    def delivery(self, **overrides):
        values = {
            'project': self.project, 'recipient': self.manager,
            'scheduled_date': timezone.localdate(), 'scheduled_time': time(6),
        }
        values.update(overrides)
        return LowStockEmailDelivery.objects.create(**values)

    def test_dashboard_has_real_stock_state_and_security_alerts(self):
        Consumable.objects.create(project=self.project, name='Filter tips', pack_count=1,
            items_per_pack=10, items_left_in_pack=10,
            threshold_value=3, expiry_date=timezone.localdate() + timedelta(days=30))
        response = self.client.get(self.url)
        self.assertEqual(response.context['notification_stock_count'], 1)
        self.assertContains(response, '1 item below threshold')
        self.assertContains(response, 'Sign-in security alerts')
        self.assertContains(response, 'Always on')

    def test_two_identical_briefing_times_are_rejected_without_saving(self):
        response = self.client.post(self.url, {
            'notification_action': 'schedule', 'morning_time': '08:00', 'evening_time': '08:00',
        })
        self.assertContains(response, 'Choose two different briefing times')
        self.assertNotContains(response, '__all__')
        self.assertTrue(response.context['notification_errors'])
        self.assertContains(response, 'data-settings-default="notifications"')
        self.assertContains(response, 'value="08:00"')
        self.project.refresh_from_db()
        self.assertEqual(self.project.low_stock_morning_time, time(6))
        self.assertEqual(self.project.low_stock_evening_time, time(19))

    def test_midnight_is_a_valid_briefing_time(self):
        response = self.client.post(self.url, {
            'notification_action': 'schedule', 'morning_time': '00:00', 'evening_time': '18:30',
        })
        self.assertRedirects(response, self.url + '#notifications', fetch_redirect_response=False)
        self.project.refresh_from_db()
        self.assertEqual(self.project.low_stock_morning_time, time(0))

    def test_member_has_personal_time_zone_and_read_only_project_schedule(self):
        self.client.force_login(self.member)
        response = self.client.get(self.url)
        self.assertContains(response, 'View only')
        self.assertNotContains(response, 'data-schedule-presets')
        response = self.client.post(self.url, {'notification_action': 'timezone', 'time_zone': 'Africa/Johannesburg'})
        self.assertRedirects(response, self.url + '#notifications', fetch_redirect_response=False)
        self.member.profile.refresh_from_db()
        self.assertEqual(self.member.profile.time_zone, 'Africa/Johannesburg')
        response = self.client.post(self.url, {'notification_action': 'schedule', 'morning_time': '05:00', 'evening_time': '16:00'})
        self.assertEqual(response.status_code, 403)

    def test_history_is_personal_and_distinguishes_sent_skipped_and_retrying(self):
        self.delivery(outcome='sent', sent_at=timezone.now())
        self.delivery(scheduled_time=time(7), outcome='skipped', sent_at=timezone.now())
        self.delivery(scheduled_time=time(8), attempt_count=1, last_error='SECRET SMTP DETAIL')
        self.delivery(recipient=self.member, scheduled_time=time(9), outcome='sent', sent_at=timezone.now())
        response = self.client.get(self.url)
        self.assertCountEqual([item['state'] for item in response.context['notification_history']], ['sent', 'skipped', 'retrying'])
        self.assertContains(response, 'Stock recovered')
        self.assertNotContains(response, 'SECRET SMTP DETAIL')
        self.assertNotContains(response, '09:00 briefing')

    @patch('inventory.notification_preferences.get_connection')
    def test_preview_is_branded_and_sent_only_to_the_current_user_with_saved_times(self, connection):
        connection.return_value = EmailBackend()
        response = self.client.post(self.url, {
            'notification_action': 'send_notification_preview', 'email': 'someone-else@example.org',
            'morning_time': '09:00', 'evening_time': '20:00',
        })
        self.assertRedirects(response, self.url + '#notifications', fetch_redirect_response=False)
        self.assertEqual(len(mail.outbox), 1)
        message = mail.outbox[0]
        self.assertEqual(message.to, [self.manager.email])
        self.assertIn('Morning briefing: 06:00', message.body)
        self.assertIn('Evening briefing: 19:00', message.body)
        self.assertIn('https://flux.example.org/settings/Notification%20Lab/#notifications', message.body)
        self.assertIn('THIS IS YOUR NOTIFICATION PREVIEW', message.alternatives[0][0])
        self.assertIn('BUILT FOR BETTER RESEARCH', message.alternatives[0][0])
        self.assertFalse(LowStockEmailDelivery.objects.exists())
        connection.assert_called_once_with(timeout=15)

    @patch('inventory.notification_preferences.get_connection')
    def test_preview_is_rate_limited(self, connection):
        connection.return_value = EmailBackend()
        for _ in range(2):
            response = self.client.post(self.url, {'notification_action': 'send_notification_preview'}, follow=True)
        self.assertEqual(len(mail.outbox), 1)
        self.assertContains(response, 'wait a minute')

    @patch('inventory.notification_preferences.get_connection', side_effect=RuntimeError('SENSITIVE SMTP ERROR'))
    def test_mail_failure_is_reported_without_exposing_smtp_details(self, connection):
        response = self.client.post(self.url, {'notification_action': 'send_notification_preview'}, follow=True)
        self.assertContains(response, 'preview could not be sent')
        self.assertNotContains(response, 'SENSITIVE SMTP ERROR')
        self.assertNotIn('SENSITIVE SMTP ERROR', response.content.decode())

    @override_settings(EMAIL_BACKEND='django.core.mail.backends.console.EmailBackend')
    @patch('inventory.notification_preferences.get_connection')
    def test_local_preview_mode_does_not_claim_inbox_delivery(self, connection):
        response = self.client.get(self.url)
        self.assertContains(response, 'Inbox delivery is off')
        self.client.post(self.url, {'notification_action': 'send_notification_preview'})
        connection.assert_not_called()

    def test_preview_requires_csrf_and_project_access(self):
        client = Client(enforce_csrf_checks=True)
        client.force_login(self.manager)
        response = client.post(self.url, {'notification_action': 'send_notification_preview'})
        self.assertEqual(response.status_code, 403)
        outsider = User.objects.create_user('notification-outsider')
        self.client.force_login(outsider)
        response = self.client.post(self.url, {'notification_action': 'send_notification_preview'})
        self.assertEqual(response.status_code, 403)

    def test_recovered_stock_is_marked_skipped_without_sending_mail(self):
        delivery = self.delivery()
        sent, failed = Command().process_due_deliveries(timezone.now())
        delivery.refresh_from_db()
        self.assertEqual((sent, failed), (0, 0))
        self.assertEqual(delivery.outcome, 'skipped')
        self.assertEqual(len(mail.outbox), 0)
