"""Personal notification overview and a self-addressed setup preview."""

import logging

from django.conf import settings
from django.core.cache import cache
from django.core.exceptions import ValidationError
from django.core.mail import EmailMultiAlternatives, get_connection
from django.core.validators import validate_email
from django.template.loader import render_to_string
from django.urls import reverse

from .low_stock import get_low_stock_alerts
from .models import LowStockEmailDelivery
from .management.commands.send_scheduled_low_stock_alerts import MAX_ATTEMPTS


logger = logging.getLogger(__name__)


def email_delivery_mode():
    backend = settings.EMAIL_BACKEND
    if backend in {
        'django.core.mail.backends.console.EmailBackend',
        'django.core.mail.backends.filebased.EmailBackend',
        'django.core.mail.backends.locmem.EmailBackend',
        'django.core.mail.backends.dummy.EmailBackend',
    }:
        return 'local'
    if backend == 'django.core.mail.backends.smtp.EmailBackend' and not (
        settings.EMAIL_HOST_USER and settings.EMAIL_HOST_PASSWORD
    ):
        return 'unconfigured'
    return 'configured'


def notification_overview(user, project):
    alerts = get_low_stock_alerts(project)
    history = []
    records = LowStockEmailDelivery.objects.filter(project=project, recipient=user).order_by(
        '-scheduled_date', '-scheduled_time',
    )[:3]
    for record in records:
        if record.outcome == 'sent':
            state, label, note = 'sent', 'Sent', 'Your summary was accepted by the mail service.'
        elif record.outcome == 'skipped':
            state, label, note = 'skipped', 'Stock recovered', 'No email was needed when this briefing was checked.'
        elif record.sent_at:
            state, label, note = 'processed', 'Processed', 'Delivery status isn’t available for this earlier briefing.'
        elif record.attempt_count >= MAX_ATTEMPTS:
            state, label, note = 'failed', 'Needs attention', 'Ask your administrator to check email delivery.'
        elif record.attempt_count:
            state, label, note = 'retrying', 'Retrying', 'The next retry is handled automatically.'
        else:
            state, label, note = 'queued', 'Queued', 'Your summary is waiting to be sent.'
        history.append({
            'date': record.scheduled_date, 'time': record.scheduled_time,
            'sent_at': record.sent_at, 'state': state, 'label': label, 'note': note,
        })
    return {
        'notification_stock_count': len(alerts),
        'notification_inventory_url': alerts[0]['url'] if alerts else reverse('consumables', kwargs={'project_name': project.name}),
        'notification_delivery_mode': email_delivery_mode(),
        'notification_history': history,
    }


def send_notification_preview(user, project, profile):
    if email_delivery_mode() != 'configured':
        raise ValidationError('Email delivery is not ready for inbox previews. Contact your system administrator.')
    try:
        validate_email(user.email)
    except ValidationError:
        raise ValidationError('Add a valid email address in Your Profile before sending a preview.')
    if not cache.add(f'flux-notification-preview:{user.pk}', True, timeout=60):
        raise ValidationError('Please wait a minute before requesting another preview.')
    context = {
        'name': user.first_name or user.get_username(), 'project': project,
        'time_zone': profile.time_zone, 'morning_time': project.low_stock_morning_time,
        'evening_time': project.low_stock_evening_time,
        'stock_count': len(get_low_stock_alerts(project)),
        'settings_url': settings.SITE_URL + reverse('project_settings', kwargs={'project_name': project.name}) + '#notifications',
    }
    try:
        message = EmailMultiAlternatives(
            'A preview of your Flux briefings',
            render_to_string('inventory/emails/notification_preview.txt', context),
            settings.DEFAULT_FROM_EMAIL, [user.email], connection=get_connection(timeout=15),
        )
        message.attach_alternative(
            render_to_string('inventory/emails/notification_preview.html', context), 'text/html',
        )
        if message.send(fail_silently=False) != 1:
            raise RuntimeError('Mail service did not confirm the preview')
    except Exception as exc:
        logger.warning('Notification preview failed for user %s (%s)', user.pk, type(exc).__name__)
        raise ValidationError('The preview could not be sent. Ask your administrator to check email delivery, then try again.')
