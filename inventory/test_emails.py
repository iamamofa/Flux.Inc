"""Exercise the branded emails through their application senders."""

from datetime import timedelta
import re
from urllib.parse import unquote

from django.contrib.auth.models import User
from django.core import mail
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from django.utils.html import escape

from .borrowing import publish_offer, request_loan
from .borrowing_notifications import send_loan_notification
from .models import Consumable, Equipment, Project, UserApplication
from .views import send_email_notification


@override_settings(
    EMAIL_BACKEND='django.core.mail.backends.locmem.EmailBackend',
    DEFAULT_FROM_EMAIL='Flux <notifications@example.com>',
    SITE_URL='https://flux.example.com',
)
class BrandedEmailTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.manager = User.objects.create_user('email-manager', 'manager@example.com')
        cls.project = Project.objects.create(name='Research & Discovery', project_manager=cls.manager)

    def assert_branded_message(self):
        self.assertEqual(len(mail.outbox), 1)
        message = mail.outbox[0]
        self.assertEqual(message.from_email, 'Flux <notifications@example.com>')
        self.assertEqual(len(message.alternatives), 1)
        html, content_type = message.alternatives[0]
        self.assertEqual(content_type, 'text/html')
        self.assertIn('BUILT FOR BETTER RESEARCH', html)
        self.assertIn('A little more order. A lot more discovery.', html)
        self.assertNotIn('cid:', html)
        self.assertNotIn('<html', message.body)
        self.assertNotIn('<script', html)
        return message, html

    def test_approval_has_registration_link_in_both_formats(self):
        UserApplication.objects.create(
            first_name='<Justice>', last_name='Researcher', email='new@example.com',
            workplace='Lab', department='Research', is_approved=True,
        )
        message, html = self.assert_branded_message()
        self.assertIn('Hi &lt;Justice&gt;', html)
        self.assertIn('Complete my registration', html)
        link = re.search(r'https://[^\s]+', message.body).group(0)
        self.assertIn(link.replace('&', '&amp;'), html)
        self.assertIn('first_name=<Justice>', unquote(link))
        self.assertFalse(message.attachments)

    def test_invitation_includes_accept_link_role_and_expiry(self):
        self.client.force_login(self.manager)
        response = self.client.post(reverse('invite_project_user', kwargs={
            'project_name': self.project.name,
        }), {'email': 'invitee@example.com', 'role': 'researcher'})
        self.assertEqual(response.status_code, 302)
        message, html = self.assert_branded_message()
        self.assertEqual(message.to, ['invitee@example.com'])
        self.assertIn('Research &amp; Discovery', html)
        self.assertIn('seven days', html)
        self.assertIn('Join the workspace', html)
        link = re.search(r'http://testserver/[^\s]+', message.body).group(0)
        self.assertIn('href="' + link + '"', html)

    def test_equipment_uses_encoded_inventory_url(self):
        equipment = Equipment.objects.create(project=self.project, name='Centrifuge <A>')
        send_email_notification('Equipment needs attention',
            'inventory/non_functional_equipment_email_template.html',
            {'equipment': equipment}, ['manager@example.com'])
        message, html = self.assert_branded_message()
        expected_url = 'https://flux.example.com' + reverse('equipment_', kwargs={
            'project_name': self.project.name,
        })
        self.assertIn(expected_url, message.body)
        self.assertIn(escape(expected_url), html)
        self.assertIn('Centrifuge &lt;A&gt;', html)
        self.assertIn('Non-functional', html)

    def test_loan_events_keep_recipients_receipts_and_escape_notes(self):
        borrower = User.objects.create_user('email-borrower', 'borrower@example.com')
        destination = Project.objects.create(name='Receiving project', project_manager=borrower)
        stock = Consumable.objects.create(
            project=self.project, name='Filter packs', pack_count=6,
            items_per_pack=10, items_left_in_pack=10,
            expiry_date=timezone.localdate() + timedelta(days=60),
        )
        offer = publish_offer(project=self.project, user=self.manager,
            item_kind='consumable', item_id=stock.pk, quantity=5)
        loan = request_loan(project=destination, user=borrower, offer_id=offer.pk,
            quantity=2, due_date=timezone.localdate() + timedelta(days=7), purpose='Research')
        for event in ('Requested', 'Approved & issued', 'Return confirmed', 'Declined'):
            with self.subTest(event=event):
                mail.outbox.clear()
                send_loan_notification(loan.pk, event, note='<script>bad</script>\nPlease review')
                message, html = self.assert_branded_message()
                self.assertCountEqual(message.to, ['manager@example.com', 'borrower@example.com'])
                self.assertIn('&lt;script&gt;', html)
                self.assertIn('Receiving%20project', html)
                self.assertIn(loan.reference, html)
                self.assertEqual(len(message.attachments), int(event in ('Approved & issued', 'Return confirmed')))
                if message.attachments:
                    self.assertEqual(message.attachments[0][2], 'application/pdf')
                    self.assertTrue(message.attachments[0][1].startswith(b'%PDF-'))
