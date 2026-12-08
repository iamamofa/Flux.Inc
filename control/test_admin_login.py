"""The custom entry page retains Django admin authentication and redirects."""

from django.contrib.auth.models import User
from django.test import Client, TestCase
from django.urls import reverse


class AdminLoginTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.staff = User.objects.create_user('flux-staff', password='Staff-secret-429!', is_staff=True)
        cls.researcher = User.objects.create_user('flux-researcher', password='Research-secret-429!')

    def test_entry_page_has_recovery_and_researcher_routes(self):
        response = self.client.get(reverse('admin:login'), {'next': '/admin/auth/user/'})
        self.assertContains(response, 'flux_admin_login.css')
        self.assertContains(response, 'flux_admin_login.js')
        self.assertContains(response, 'Good research.')
        self.assertContains(response, 'name="next" value="/admin/auth/user/"')
        self.assertContains(response, 'href="' + reverse('password_reset') + '"')
        self.assertContains(response, 'href="' + reverse('login') + '"')
        self.assertContains(response, 'name="csrfmiddlewaretoken"')
        self.assertNotContains(response, 'flux_admin_pages.css')

    def test_staff_can_sign_in_and_follow_next(self):
        response = self.client.post(reverse('admin:login'), {
            'username': self.staff.username, 'password': 'Staff-secret-429!',
            'next': '/admin/auth/user/',
        })
        self.assertRedirects(response, '/admin/auth/user/', fetch_redirect_response=False)
        self.assertEqual(int(self.client.session['_auth_user_id']), self.staff.pk)

    def test_incorrect_password_and_non_staff_show_errors(self):
        for username, password in [
            (self.staff.username, 'incorrect'),
            (self.researcher.username, 'Research-secret-429!'),
        ]:
            with self.subTest(username=username):
                response = self.client.post(reverse('admin:login'), {
                    'username': username, 'password': password, 'next': '/admin/',
                })
                self.assertContains(response, 'id="login-errors"')
                self.assertContains(response, 'value="' + username + '"')
                self.assertNotContains(response, 'value="' + password + '"')
                self.assertNotIn('_auth_user_id', self.client.session)

    def test_csrf_still_required(self):
        response = Client(enforce_csrf_checks=True).post(reverse('admin:login'), {
            'username': self.staff.username, 'password': 'Staff-secret-429!',
        })
        self.assertEqual(response.status_code, 403)
