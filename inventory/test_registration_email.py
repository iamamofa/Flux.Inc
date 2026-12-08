"""Organization policy plus proof of inbox access before public registration."""

from datetime import timedelta
from io import BytesIO
import re
import tempfile
from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import urlsplit

import dns.exception
import dns.resolver
from PIL import Image
from django.contrib.auth.models import User
from django.core import mail
from django.core.cache import cache
from django.core.exceptions import ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import Client, SimpleTestCase, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from .email_policy import validate_organization_email
from .models import Project, RegistrationEmailVerification, UserApplication
from .registration_verification import SESSION_KEY


class OrganizationEmailPolicyTests(SimpleTestCase):
    def setUp(self):
        cache.clear()

    @patch('inventory.email_policy.dns.resolver.resolve')
    def test_public_and_disposable_domains_and_subdomains_are_blocked_without_dns(self, resolver):
        for domain in (
            'gmail.com', 'GOOGLEMAIL.COM', 'yahoo.com', 'yahoo.co.uk', 'outlook.com',
            'hotmail.com', 'proton.me', 'mail.com', 'temp-mail.org', 'tempmail.com',
            'mailinator.com', 'guerrillamail.com', 'yopmail.com', 'sub.mailinator.com',
            'gmail.com.', 'sub.gmail.com',
        ):
            with self.subTest(domain=domain), self.assertRaises(ValidationError):
                validate_organization_email('person@' + domain)
        resolver.assert_not_called()

    @patch('inventory.email_policy.dns.resolver.resolve')
    def test_custom_organization_domain_on_google_mail_is_allowed_and_cached(self, resolver):
        resolver.return_value = [SimpleNamespace(exchange='aspmx.l.google.com.')]
        self.assertEqual(validate_organization_email(' Person@Research-Company.org '), 'person@research-company.org')
        validate_organization_email('another@research-company.org')
        resolver.assert_called_once_with('research-company.org', 'MX', lifetime=4, search=False)

    @patch('inventory.email_policy.dns.resolver.resolve')
    def test_university_company_and_government_domains_are_allowed(self, resolver):
        resolver.return_value = [SimpleNamespace(exchange='mx.organization.org.')]
        for domain in ('noguchi.ug.edu.gh', 'university.edu', 'company.org', 'department.gov.gh'):
            with self.subTest(domain=domain):
                self.assertEqual(validate_organization_email('person@' + domain), 'person@' + domain)

    @patch('inventory.email_policy.dns.resolver.resolve')
    def test_missing_null_and_unavailable_mail_servers_are_rejected(self, resolver):
        for result in ([], [SimpleNamespace(exchange='.')], dns.resolver.NXDOMAIN(),
                       dns.resolver.NoAnswer(), dns.resolver.NoNameservers(), dns.exception.Timeout()):
            cache.clear()
            resolver.side_effect = result if isinstance(result, Exception) else None
            resolver.return_value = result
            with self.subTest(result=result), self.assertRaises(ValidationError):
                validate_organization_email('person@research-company.org')


@override_settings(
    EMAIL_BACKEND='django.core.mail.backends.locmem.EmailBackend',
    DEFAULT_FROM_EMAIL='notifications@flux.example.org',
    SITE_URL='https://flux.example.org', ALLOWED_HOSTS=['testserver'],
)
class RegistrationEmailFlowTests(TestCase):
    email = 'person@research-company.org'
    password = 'Research-account-password-729!'

    def setUp(self):
        cache.clear()
        self.resolver = patch('inventory.email_policy.dns.resolver.resolve', return_value=[
            SimpleNamespace(exchange='mx.research-company.org.'),
        ]).start()
        self.addCleanup(patch.stopall)

    def request_link(self, route='register_user', email=None, client=None):
        client = client or self.client
        response = client.post(reverse(route), {'email': email or self.email})
        self.assertRedirects(response, reverse('registration_email_sent'))
        message = mail.outbox[-1]
        self.assertIn('BUILT FOR BETTER RESEARCH', message.alternatives[0][0])
        link = re.search(r'https://[^\s]+/register/verify/[^\s]+', message.body).group(0)
        self.assertEqual(urlsplit(link).netloc, 'flux.example.org')
        return urlsplit(link).path

    def verify(self, path, client=None):
        client = client or self.client
        page = client.get(path)
        self.assertContains(page, 'Verify email &amp; continue')
        record = RegistrationEmailVerification.objects.get()
        self.assertIsNone(record.verified_at)
        response = client.post(path)
        self.assertEqual(response.status_code, 302)
        return response

    def details(self, email=None):
        return {
            'email': email or self.email, 'first_name': 'Test', 'last_name': 'Researcher',
            'password1': self.password, 'password2': self.password, 'project_name': 'Verified research',
        }

    def test_public_providers_cannot_enter_any_registration_flow(self):
        for route in ('register_user', 'register_project_manager', 'user_application'):
            with self.subTest(route=route):
                response = self.client.post(reverse(route), self.details('person@gmail.com'))
                self.assertContains(response, 'Public email services')
        self.assertFalse(User.objects.exists())
        self.assertFalse(UserApplication.objects.exists())
        self.assertFalse(RegistrationEmailVerification.objects.exists())
        self.assertEqual(len(mail.outbox), 0)

    def test_email_is_verified_before_collecting_details_or_creating_user(self):
        response = self.client.get(reverse('register_user'))
        self.assertContains(response, 'Organization email')
        self.assertNotContains(response, 'name="password1"')
        path = self.request_link()
        self.assertFalse(User.objects.exists())
        record = RegistrationEmailVerification.objects.get()
        self.assertNotEqual(record.token_digest, path.rstrip('/').split('/')[-1])
        self.verify(path)
        response = self.client.get(reverse('register_user'))
        self.assertContains(response, 'name="password1"')
        self.assertContains(response, 'readonly')
        response = self.client.post(reverse('register_user'), self.details())
        self.assertEqual(response.status_code, 200)
        user = User.objects.get()
        self.assertEqual(user.email, self.email)
        self.assertTrue(user.check_password(self.password))
        self.assertEqual(int(self.client.session['_auth_user_id']), user.pk)
        record.refresh_from_db()
        self.assertIsNotNone(record.consumed_at)
        self.assertNotIn(SESSION_KEY, self.client.session)
        self.assertEqual(Client().post(path).status_code, 400)

    def test_unverified_details_submission_creates_no_account(self):
        response = self.client.post(reverse('register_user'), self.details())
        self.assertRedirects(response, reverse('registration_email_sent'))
        self.assertFalse(User.objects.exists())
        self.assertNotIn(SESSION_KEY, self.client.session)

    def test_verified_email_cannot_be_swapped_on_details_form(self):
        self.verify(self.request_link())
        response = self.client.post(reverse('register_user'), self.details('someone@other-company.org'))
        self.assertContains(response, 'Verify this email address')
        self.assertFalse(User.objects.exists())

    def test_verified_researcher_proof_cannot_create_a_manager(self):
        self.verify(self.request_link())
        response = self.client.post(reverse('register_project_manager'), self.details())
        self.assertRedirects(response, reverse('registration_email_sent'))
        self.assertFalse(User.objects.exists())
        self.assertFalse(Project.objects.exists())

    def test_manager_verification_then_project_creation(self):
        self.verify(self.request_link('register_project_manager'))
        response = self.client.post(reverse('register_project_manager'), self.details())
        self.assertEqual(response.status_code, 302)
        self.assertEqual(Project.objects.get().project_manager, User.objects.get())
        self.assertIsNotNone(RegistrationEmailVerification.objects.get().consumed_at)

    def test_expired_tampered_and_already_confirmed_links_are_rejected(self):
        path = self.request_link()
        self.assertEqual(self.client.post(path.replace(path.split('/')[-2], 'wrong-token')).status_code, 400)
        self.verify(path)
        self.assertEqual(Client().post(path).status_code, 400)
        RegistrationEmailVerification.objects.update(expires_at=timezone.now() - timedelta(seconds=1))
        response = self.client.get(reverse('register_user'))
        self.assertNotContains(response, 'name="password1"')
        self.assertEqual(self.client.post(path).status_code, 400)

    def test_resending_rotates_token_and_invalidates_older_session_proof(self):
        old_path = self.request_link()
        self.verify(old_path)
        RegistrationEmailVerification.objects.update(sent_at=timezone.now() - timedelta(minutes=2))
        second_browser = Client()
        new_path = self.request_link(client=second_browser)
        self.assertNotEqual(old_path, new_path)
        self.assertEqual(self.client.post(old_path).status_code, 400)
        self.verify(new_path, client=second_browser)
        response = self.client.get(reverse('register_user'))
        self.assertNotContains(response, 'name="password1"')

    def test_resend_is_rate_limited(self):
        self.request_link()
        response = self.client.post(reverse('register_user'), {'email': self.email})
        self.assertContains(response, 'wait a minute')
        self.assertEqual(len(mail.outbox), 1)

    def test_requests_to_many_addresses_are_rate_limited(self):
        for number in range(5):
            self.request_link(email=f'person{number}@research-company.org')
        response = self.client.post(reverse('register_user'), {'email': 'person6@research-company.org'})
        self.assertContains(response, 'Too many verification requests')
        self.assertEqual(len(mail.outbox), 5)

    @patch('inventory.registration_verification.EmailMultiAlternatives.send', return_value=0)
    def test_mail_failure_cannot_produce_verified_account(self, sender):
        response = self.client.post(reverse('register_user'), {'email': self.email})
        self.assertContains(response, 'couldn’t send the verification email')
        self.assertFalse(RegistrationEmailVerification.objects.exists())
        self.assertFalse(User.objects.exists())

    def test_email_confirmation_requires_csrf(self):
        path = self.request_link()
        response = Client(enforce_csrf_checks=True).post(path)
        self.assertEqual(response.status_code, 403)
        self.assertIsNone(RegistrationEmailVerification.objects.get().verified_at)

    def test_application_is_created_only_after_verification_and_id_submission(self):
        with tempfile.TemporaryDirectory() as folder, override_settings(MEDIA_ROOT=folder):
            self.verify(self.request_link('user_application'))
            self.assertFalse(UserApplication.objects.exists())
            image = BytesIO()
            Image.new('RGB', (8, 8), 'white').save(image, format='PNG')
            response = self.client.post(reverse('user_application'), {
                'email': self.email, 'first_name': 'Test', 'last_name': 'Researcher',
                'workplace': 'Institute', 'department': 'Research',
                'id_image': SimpleUploadedFile('id.png', image.getvalue(), content_type='image/png'),
            })
            self.assertContains(response, 'verified application')
            self.assertEqual(UserApplication.objects.get().email, self.email)
            self.assertFalse(User.objects.exists())
            self.assertIsNotNone(RegistrationEmailVerification.objects.get().consumed_at)
