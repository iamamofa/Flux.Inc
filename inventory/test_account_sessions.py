"""Session controls must revoke real access and remain strictly account-owned."""

from datetime import timedelta
from importlib import import_module
from types import SimpleNamespace
from unittest.mock import patch

from django.apps import apps
from django.contrib.auth import BACKEND_SESSION_KEY, HASH_SESSION_KEY, SESSION_KEY
from django.contrib.auth.models import User
from django.contrib.sessions.backends.db import SessionStore
from django.contrib.sessions.models import Session
from django.db import connections
from django.test import Client, TestCase
from django.urls import reverse
from django.utils import timezone

from .models import AccountSession, Project


class AccountSessionTests(TestCase):
    desktop = 'Mozilla/5.0 (Windows NT 10.0) Chrome/131.0 Safari/537.36'
    phone = 'Mozilla/5.0 (Linux; Android 13) Chrome/131.0 Mobile Safari/537.36'

    @classmethod
    def setUpTestData(cls):
        cls.user = User.objects.create_user('session-owner', 'owner@example.org', 'Session-password-729!')
        cls.other = User.objects.create_user('session-member', 'member@example.org', 'Member-password-729!')
        cls.project = Project.objects.create(name='Session project', project_manager=cls.user)
        cls.project.project_members.add(cls.other)
        cls.user.profile.managed_projects.add(cls.project)
        cls.other.profile.managed_projects.add(cls.project)
        cls.url = reverse('project_settings', kwargs={'project_name': cls.project.name})

    def browser(self, user=None, agent=None, ip='203.0.113.42', csrf=False):
        client = Client(enforce_csrf_checks=csrf)
        client.force_login(user or self.user)
        client.get(reverse('login'), HTTP_USER_AGENT=agent or self.desktop, REMOTE_ADDR=ip)
        return client

    def session_record(self, client):
        return AccountSession.objects.get(session_id=client.session.session_key)

    def test_user_sees_own_sessions_only_without_exposing_session_keys(self):
        current = self.browser()
        phone = self.browser(agent=self.phone, ip='203.0.113.43')
        outsider = self.browser(user=self.other, ip='198.51.100.99')
        response = current.get(self.url, HTTP_USER_AGENT=self.desktop, REMOTE_ADDR='203.0.113.42')
        self.assertEqual(response.status_code, 200)
        self.assertIn('no-store', response['Cache-Control'])
        self.assertEqual(len(response.context['account_sessions']), 2)
        self.assertEqual(response.context['other_session_count'], 1)
        self.assertTrue(response.context['account_sessions'][0]['is_current'])
        self.assertContains(response, 'Chrome 131 on Android')
        self.assertContains(response, 'This device', count=1)
        self.assertContains(response, '203.0.113.43')
        self.assertNotContains(response, '198.51.100.99')
        self.assertNotContains(response, 'active-session management are not currently available')
        for client in (current, phone, outsider):
            self.assertNotContains(response, client.session.session_key)

    def test_signing_out_one_session_revokes_its_actual_access(self):
        current = self.browser()
        phone = self.browser(agent=self.phone)
        phone_key = phone.session.session_key
        response = current.post(self.url, {
            'notification_action': 'revoke_session', 'session_id': self.session_record(phone).pk,
        })
        self.assertRedirects(response, self.url + '#password-security', fetch_redirect_response=False)
        self.assertFalse(Session.objects.filter(pk=phone_key).exists())
        self.assertFalse(AccountSession.objects.filter(session_id=phone_key).exists())
        self.assertEqual(phone.get(self.url).status_code, 302)
        self.assertEqual(current.get(self.url).status_code, 200)

    def test_sign_out_others_keeps_current_and_other_users_sessions(self):
        current = self.browser()
        second, third = self.browser(agent=self.phone), self.browser(ip='203.0.113.44')
        outsider = self.browser(user=self.other)
        other_keys = [second.session.session_key, third.session.session_key]
        response = current.post(self.url, {'notification_action': 'revoke_other_sessions'})
        self.assertEqual(response.status_code, 302)
        self.assertFalse(Session.objects.filter(pk__in=other_keys).exists())
        self.assertTrue(Session.objects.filter(pk=current.session.session_key).exists())
        self.assertTrue(Session.objects.filter(pk=outsider.session.session_key).exists())
        self.assertEqual(current.get(self.url).status_code, 200)
        self.assertEqual(outsider.get(self.url).status_code, 200)

    def test_current_session_can_be_signed_out(self):
        current = self.browser()
        key = current.session.session_key
        response = current.post(self.url, {
            'notification_action': 'revoke_session', 'session_id': self.session_record(current).pk,
        })
        self.assertRedirects(response, reverse('login'))
        self.assertFalse(Session.objects.filter(pk=key).exists())
        self.assertNotIn(SESSION_KEY, current.session)

    def test_even_project_manager_cannot_revoke_another_members_session(self):
        current = self.browser()
        member = self.browser(user=self.other)
        key = member.session.session_key
        response = current.post(self.url, {
            'notification_action': 'revoke_session', 'session_id': self.session_record(member).pk,
        })
        self.assertEqual(response.status_code, 404)
        self.assertTrue(Session.objects.filter(pk=key).exists())
        self.assertEqual(member.get(self.url).status_code, 200)

    def test_session_revocation_requires_csrf_and_post(self):
        current = self.browser(csrf=True)
        phone = self.browser(agent=self.phone)
        record = self.session_record(phone)
        response = current.get(self.url, {'notification_action': 'revoke_session', 'session_id': record.pk})
        self.assertEqual(response.status_code, 200)
        self.assertTrue(Session.objects.filter(pk=record.session_id).exists())
        response = current.post(self.url, {'notification_action': 'revoke_session', 'session_id': record.pk})
        self.assertEqual(response.status_code, 403)
        self.assertTrue(Session.objects.filter(pk=record.session_id).exists())

    def test_expired_sessions_and_stale_password_hashes_are_not_listed(self):
        current = self.browser()
        expired = self.browser(agent=self.phone)
        Session.objects.filter(pk=expired.session.session_key).update(expire_date=timezone.now() - timedelta(seconds=1))
        stale = self.browser(ip='203.0.113.44')
        store = stale.session
        store[HASH_SESSION_KEY] = 'old-password-hash'
        store.save()
        response = current.get(self.url)
        self.assertEqual(len(response.context['account_sessions']), 1)

    def test_activity_is_throttled_but_refreshes_after_a_minute(self):
        current = self.browser()
        record = self.session_record(current)
        initial = record.last_seen_at
        current.get(self.url, HTTP_USER_AGENT=self.desktop, REMOTE_ADDR='203.0.113.42')
        record.refresh_from_db()
        self.assertEqual(record.last_seen_at, initial)
        AccountSession.objects.filter(pk=record.pk).update(last_seen_at=timezone.now() - timedelta(minutes=2))
        current.get(self.url, HTTP_USER_AGENT=self.desktop, REMOTE_ADDR='203.0.113.42')
        record.refresh_from_db()
        self.assertGreater(record.last_seen_at, initial)

    def test_sessions_are_shared_across_projects(self):
        current = self.browser()
        self.browser(agent=self.phone)
        project = Project.objects.create(name='Second session project', project_manager=self.user)
        url = reverse('project_settings', kwargs={'project_name': project.name})
        first = current.get(self.url).context['account_sessions']
        second = current.get(url).context['account_sessions']
        self.assertCountEqual([row['id'] for row in first], [row['id'] for row in second])

    def test_legacy_sessions_are_indexed_without_invented_device_details(self):
        store = SessionStore()
        store[SESSION_KEY] = str(self.user.pk)
        store[BACKEND_SESSION_KEY] = 'django.contrib.auth.backends.ModelBackend'
        store[HASH_SESSION_KEY] = self.user.get_session_auth_hash()
        store.save()
        migration = import_module('inventory.migrations.0013_account_sessions')
        migration.index_existing_sessions(apps, SimpleNamespace(connection=connections['default']))
        record = AccountSession.objects.get(session_id=store.session_key)
        self.assertIsNone(record.last_seen_at)
        self.assertEqual(record.device_label, 'Browser details not recorded')
        current = self.browser()
        response = current.get(self.url)
        self.assertContains(response, 'Before session tracking')
        self.assertEqual(len(response.context['account_sessions']), 2)

    def test_logout_cleans_up_the_session_metadata(self):
        current = self.browser()
        key = current.session.session_key
        current.logout()
        self.assertFalse(AccountSession.objects.filter(session_id=key).exists())

    def test_anonymous_and_non_members_cannot_manage_sessions(self):
        self.assertEqual(Client().get(self.url).status_code, 302)
        outsider = User.objects.create_user('unrelated-person')
        current = self.browser(user=outsider)
        response = current.post(self.url, {'notification_action': 'revoke_other_sessions'})
        self.assertEqual(response.status_code, 403)

    def test_malformed_session_id_fails_cleanly(self):
        current = self.browser()
        response = current.post(self.url, {'notification_action': 'revoke_session', 'session_id': 'not-a-uuid'})
        self.assertEqual(response.status_code, 404)
