"""Send inbox challenges and bind verified addresses to a registration session."""

from datetime import timedelta
import hashlib
import logging
import secrets

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.core.mail import EmailMultiAlternatives
from django.db import transaction
from django.template.loader import render_to_string
from django.urls import reverse
from django.utils import timezone
from django.utils.crypto import constant_time_compare, salted_hmac

from .models import RegistrationEmailVerification


logger = logging.getLogger(__name__)
SESSION_KEY = 'flux_verified_registration'
REGISTRATION_ROUTES = {
    'researcher': 'register_user', 'manager': 'register_project_manager',
    'application': 'user_application',
}


def token_digest(token):
    return hashlib.sha256(token.encode()).hexdigest()


def get_verified_registration(request, purpose):
    if request is None:
        return None
    proof = request.session.get(SESSION_KEY)
    if not isinstance(proof, dict) or not proof.get('id') or not proof.get('generation'):
        return None
    records = RegistrationEmailVerification.objects
    try:
        return records.filter(
            pk=proof['id'], token_digest=proof['generation'], purpose=purpose, verified_at__isnull=False,
            consumed_at__isnull=True, expires_at__gt=timezone.now(),
        ).first()
    except (ValidationError, ValueError):
        return None


def require_verified_registration_email(request, purpose, email):
    record = get_verified_registration(request, purpose)
    if record is None or not constant_time_compare(record.email, email):
        raise ValidationError('Verify this email address before completing registration.', code='email_unverified')


def consume_registration_verification(request, purpose):
    """Call inside the same transaction as account/application creation."""
    record = get_verified_registration(request, purpose)
    if record is None:
        raise ValidationError('Your email verification has expired. Please verify your email again.')
    # Serialize account creation across purposes sharing an address, too.
    list(RegistrationEmailVerification.objects.select_for_update().filter(
        email=record.email,
    ).order_by('pk'))
    record = get_verified_registration(request, purpose)
    if record is None:
        raise ValidationError('Your email verification has expired. Please verify your email again.')
    if get_user_model().objects.filter(email__iexact=record.email).exists():
        raise ValidationError('This email is already registered. Sign in or reset your password.')
    record.consumed_at = timezone.now()
    record.save(update_fields=['consumed_at'])


def send_registration_verification(request, email, purpose):
    now = timezone.now()
    fingerprint = salted_hmac('registration-ip', request.META.get('REMOTE_ADDR', '')).hexdigest()
    token = secrets.token_urlsafe(32)
    digest = token_digest(token)
    with transaction.atomic():
        recent = RegistrationEmailVerification.objects.filter(
            email=email, purpose=purpose, sent_at__gt=now - timedelta(seconds=60),
        )
        if recent.exists():
            raise ValidationError('Please wait a minute before requesting another verification email.')
        if RegistrationEmailVerification.objects.filter(
            request_fingerprint=fingerprint, sent_at__gt=now - timedelta(minutes=15),
        ).count() >= 5:
            raise ValidationError('Too many verification requests. Please try again in 15 minutes.')
        record, _ = RegistrationEmailVerification.objects.update_or_create(
            email=email, purpose=purpose,
            defaults={
                'token_digest': digest, 'sent_at': now, 'expires_at': now + timedelta(minutes=30),
                'verified_at': None, 'consumed_at': None, 'request_fingerprint': fingerprint,
            },
        )
    verify_url = settings.SITE_URL + reverse('verify_registration_email', kwargs={
        'verification_id': record.pk, 'token': token,
    })
    context = {'verify_url': verify_url, 'email': email}
    message = EmailMultiAlternatives(
        'Your Flux workspace starts with one click',
        render_to_string('inventory/emails/verify_registration.txt', context),
        settings.DEFAULT_FROM_EMAIL, [email],
    )
    message.attach_alternative(
        render_to_string('inventory/emails/verify_registration.html', context), 'text/html',
    )
    try:
        if message.send(fail_silently=False) != 1:
            raise RuntimeError('Mail backend did not confirm delivery')
    except Exception:
        RegistrationEmailVerification.objects.filter(pk=record.pk, token_digest=digest).delete()
        # Do not log SMTP exceptions, recipient addresses, or verification tokens.
        logger.warning('Registration verification email delivery failed')
        raise ValidationError('We couldn’t send the verification email. Please try again shortly.')
