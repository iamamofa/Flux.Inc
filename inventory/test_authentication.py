"""Email login must handle legacy duplicate addresses without selecting a staff account."""

import re

from django.contrib.auth import authenticate
from django.contrib.auth.models import User
from django.core import mail
from django.test import TestCase, override_settings
from django.urls import reverse

from inventory_system.backends import EmailBackend
from .forms import EditorMemberSignUpForm, ProjectManagerSignUpForm
from .models import Project


class EmailAuthenticationTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.researcher = User.objects.create_user(
            'research-account', email='Researcher@noguchi.ug.edu.gh', password='Research-secret-429!',
        )
        cls.admin = User.objects.create_superuser(
            'admin-account', email=cls.researcher.email, password='Admin-secret-429!',
        )
        cls.project = Project.objects.create(name='Research project', project_manager=cls.researcher)
        cls.researcher.profile.managed_projects.add(cls.project)

    def test_staff_and_researcher_can_share_address_without_crashing(self):
        user = authenticate(username='researcher@noguchi.ug.edu.gh', password='Research-secret-429!')
        self.assertEqual(user, self.researcher)
        response = self.client.post(reverse('login'), {
            'email': self.researcher.email, 'password': 'Research-secret-429!',
        })
        self.assertEqual(response.status_code, 302)
        self.assertEqual(int(self.client.session['_auth_user_id']), self.researcher.pk)

    def test_email_backend_does_not_authenticate_staff_or_wrong_passwords(self):
        backend = EmailBackend()
        for password in ('Admin-secret-429!', 'wrong-password', None):
            with self.subTest(password=password):
                self.assertIsNone(backend.authenticate(None, username=self.researcher.email, password=password))
        self.assertIsNone(backend.authenticate(None, username=None, password='secret'))
        self.assertIsNone(backend.authenticate(None, username='unknown@example.com', password='secret'))
        self.assertEqual(authenticate(username=self.admin.username, password='Admin-secret-429!'), self.admin)

    def test_duplicate_researchers_use_unique_password_match_and_reject_ambiguity(self):
        duplicate = User.objects.create_user(
            'second-researcher', email=self.researcher.email, password='Other-secret-429!',
        )
        self.assertEqual(authenticate(username=self.researcher.email, password='Other-secret-429!'), duplicate)
        duplicate.set_password('Research-secret-429!')
        duplicate.save(update_fields=['password'])
        self.assertIsNone(authenticate(username=self.researcher.email, password='Research-secret-429!'))
        response = self.client.post(reverse('login'), {
            'email': self.researcher.email, 'password': 'Research-secret-429!',
        })
        self.assertContains(response, 'Invalid credentials.')
        self.assertNotIn('_auth_user_id', self.client.session)

    def test_inactive_researcher_is_rejected(self):
        self.researcher.is_active = False
        self.researcher.save(update_fields=['is_active'])
        self.assertIsNone(authenticate(username=self.researcher.email, password='Research-secret-429!'))

    def test_registration_rejects_duplicate_email_regardless_of_case(self):
        for form_class in (EditorMemberSignUpForm, ProjectManagerSignUpForm):
            with self.subTest(form=form_class.__name__):
                form = form_class(data={
                    'email': 'RESEARCHER@NOGUCHI.UG.EDU.GH', 'first_name': 'Test',
                    'last_name': 'User', 'project_name': 'New project',
                    'password1': 'New-user-password-429!', 'password2': 'New-user-password-429!',
                })
                self.assertFalse(form.is_valid())
                self.assertIn('already in use', form.errors['email'][0])

    @override_settings(EMAIL_BACKEND='django.core.mail.backends.locmem.EmailBackend')
    def test_reset_then_login_with_shared_staff_email(self):
        response = self.client.post(reverse('password_reset'), {'email': self.researcher.email})
        self.assertEqual(response.status_code, 302)
        # Django sends one reset link per eligible account with this address.
        self.assertEqual(len(mail.outbox), 2)
        from django.utils.http import urlsafe_base64_decode
        reset_path = None
        for message in mail.outbox:
            link = re.search(r'http://testserver(/reset-password/([^/]+)/[^\s]+)', message.body)
            if int(urlsafe_base64_decode(link.group(2))) == self.researcher.pk:
                reset_path = link.group(1)
        self.assertIsNotNone(reset_path)
        response = self.client.get(reset_path)
        response = self.client.post(response.url, {
            'new_password1': 'Updated-research-password-429!',
            'new_password2': 'Updated-research-password-429!',
        })
        self.assertRedirects(response, reverse('password_reset_complete'))
        response = self.client.post(reverse('login'), {
            'email': self.researcher.email, 'password': 'Updated-research-password-429!',
        })
        self.assertEqual(response.status_code, 302)
        self.assertEqual(int(self.client.session['_auth_user_id']), self.researcher.pk)
