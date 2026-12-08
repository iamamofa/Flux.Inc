"""Password resets must work locally without an SMTP connection."""

from contextlib import redirect_stdout
from io import StringIO
import re
from unittest.mock import patch

from django.contrib.auth.models import User
from django.core import mail
from django.test import TestCase, override_settings
from django.urls import reverse


@override_settings(EMAIL_BACKEND='django.core.mail.backends.console.EmailBackend')
class LocalPasswordResetTests(TestCase):
    def test_recovery_page_uses_own_template_and_accessible_email_field(self):
        response = self.client.get(reverse('password_reset'))
        self.assertTemplateUsed(response, 'inventory/account/password_reset_form.html')
        self.assertContains(response, 'flux_recovery.css')
        self.assertContains(response, 'autocomplete="email"')
        self.assertContains(response, 'aria-describedby="email-help"')
        self.assertContains(response, 'name="csrfmiddlewaretoken"')
        self.assertNotContains(response, 'Flux administration')

    def test_invalid_email_preserves_input_and_shows_field_error(self):
        response = self.client.post(reverse('password_reset'), {'email': 'invalid-email'})
        self.assertContains(response, 'id="recovery-errors"')
        self.assertContains(response, 'value="invalid-email"')
        self.assertContains(response, 'aria-invalid="true"')

    def test_invalid_token_offers_fresh_link(self):
        response = self.client.get(reverse('password_reset_confirm', kwargs={
            'uidb64': 'invalid', 'token': 'invalid-token',
        }))
        self.assertTemplateUsed(response, 'inventory/account/password_reset_confirm.html')
        self.assertContains(response, 'Request a fresh link')
        self.assertNotContains(response, 'name="new_password1"')

    @override_settings(EMAIL_BACKEND='django.core.mail.backends.locmem.EmailBackend')
    def test_branded_multipart_email_uses_same_reset_link_in_both_parts(self):
        user = User.objects.create_user(
            username='flux-researcher', first_name='<Researcher>',
            email='researcher@example.com', password='old-password',
        )
        response = self.client.post(reverse('password_reset'), {'email': user.email})
        self.assertRedirects(response, reverse('password_reset_done'))
        self.assertEqual(len(mail.outbox), 1)
        message = mail.outbox[0]
        self.assertEqual(message.subject, 'Your fresh start with Flux')
        self.assertEqual(message.to, [user.email])
        self.assertIn('Your username: flux-researcher', message.body)
        self.assertEqual(len(message.alternatives), 1)
        html, content_type = message.alternatives[0]
        self.assertEqual(content_type, 'text/html')
        self.assertIn('Reset my password', html)
        self.assertIn('Hi &lt;Researcher&gt;', html)
        link = re.search(r'http://testserver/reset-password/[^\s]+', message.body).group(0)
        self.assertEqual(html.count('href="' + link + '"'), 2)
        self.assertNotIn('The testserver team', html)
        self.assertIn('Your password stays the same', html)

    def test_console_email_link_can_reset_password(self):
        user = User.objects.create_user(
            username='reset-user', email='reset@example.com', password='old-password',
        )
        output = StringIO()
        with patch('smtplib.SMTP') as smtp, patch('smtplib.SMTP_SSL') as smtp_ssl:
            with redirect_stdout(output):
                response = self.client.post(
                    reverse('password_reset'), {'email': user.email},
                )
            smtp.assert_not_called()
            smtp_ssl.assert_not_called()
        self.assertRedirects(response, reverse('password_reset_done'))
        reset_path = re.search(r'http://testserver(/reset-password/[^\s<>]+)', output.getvalue())
        self.assertIsNotNone(reset_path, 'The console email must contain a reset link')
        response = self.client.get(reset_path.group(1))
        self.assertEqual(response.status_code, 302)
        page = self.client.get(response.url)
        self.assertTemplateUsed(page, 'inventory/account/password_reset_confirm.html')
        self.assertContains(page, 'data-password-toggle="id_new_password1"')
        invalid = self.client.post(response.url, {
            'new_password1': 'New-secret-password-428!',
            'new_password2': 'A-different-password-429!',
        })
        self.assertContains(invalid, 'id="recovery-errors"')
        self.assertFalse(invalid.context['form'].is_valid())
        response = self.client.post(response.url, {
            'new_password1': 'New-secret-password-428!',
            'new_password2': 'New-secret-password-428!',
        })
        self.assertRedirects(response, reverse('password_reset_complete'))
        self.assertTemplateUsed(
            self.client.get(response.url), 'inventory/account/password_reset_complete.html',
        )
        user.refresh_from_db()
        self.assertTrue(user.check_password('New-secret-password-428!'))

    def test_unknown_email_has_same_confirmation_without_sending(self):
        output = StringIO()
        with redirect_stdout(output):
            response = self.client.post(
                reverse('password_reset'), {'email': 'unknown@example.com'},
            )
        self.assertRedirects(response, reverse('password_reset_done'))
        self.assertTemplateUsed(
            self.client.get(response.url), 'inventory/account/password_reset_done.html',
        )
        self.assertEqual(output.getvalue(), '')
