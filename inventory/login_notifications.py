"""Durable sign-in email receipts, dispatched without holding up authentication."""

from datetime import timedelta
import ipaddress
import logging
import re
import threading
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from django.conf import settings
from django.contrib.auth.signals import user_logged_in
from django.core.mail import EmailMultiAlternatives, get_connection
from django.core.validators import validate_email
from django.core.exceptions import ObjectDoesNotExist, ValidationError
from django.db import close_old_connections, transaction
from django.db.models import F
from django.dispatch import receiver
from django.template.loader import render_to_string
from django.urls import reverse
from django.utils import timezone
from django.utils.crypto import salted_hmac

from .models import LoginEmailNotification


logger = logging.getLogger(__name__)
MAX_ATTEMPTS = 5
_wake_worker = threading.Event()
_worker_lock = threading.Lock()
_worker_thread = None


def describe_device(user_agent):
    """Use coarse, bounded labels; user-agent strings are self-reported."""
    agent = user_agent[:512]
    browser = 'Unknown browser'
    for name, pattern in (
        ('Edge', r'(?:Edg|EdgiOS|EdgA)/([\d.]+)'),
        ('Opera', r'(?:OPR|OPiOS)/([\d.]+)'),
        ('Chrome', r'(?:Chrome|CriOS)/([\d.]+)'),
        ('Firefox', r'(?:Firefox|FxiOS)/([\d.]+)'),
        ('Safari', r'Version/([\d.]+).*Safari/'),
    ):
        match = re.search(pattern, agent)
        if match:
            browser = name + ' ' + match.group(1).split('.')[0][:3]
            break
    system, device_type = 'unknown system', 'Unknown'
    if 'iPad' in agent:
        system, device_type = 'iPadOS', 'Tablet'
    elif 'iPhone' in agent or 'iPod' in agent:
        system, device_type = 'iOS', 'Mobile'
    elif 'Android' in agent:
        system, device_type = 'Android', 'Mobile' if 'Mobile' in agent else 'Tablet'
    elif 'Windows' in agent:
        system, device_type = 'Windows', 'Desktop'
    elif 'CrOS' in agent:
        system, device_type = 'ChromeOS', 'Desktop'
    elif 'Macintosh' in agent or 'Mac OS X' in agent:
        system, device_type = 'macOS', 'Desktop'
    elif 'Linux' in agent:
        system, device_type = 'Linux', 'Desktop'
    return browser + ' on ' + system, device_type


def client_address(request):
    if request is None:
        return None
    value = request.META.get('REMOTE_ADDR', '')
    # CF-Connecting-IP is accepted only when the deployment explicitly trusts
    # its Cloudflare reverse proxy. Never trust arbitrary X-Forwarded-For input.
    if getattr(settings, 'FLUX_TRUST_PROXY', False):
        value = request.META.get('HTTP_CF_CONNECTING_IP', value)
    try:
        return str(ipaddress.ip_address(value))
    except ValueError:
        return None


def _worker():
    while True:
        _wake_worker.clear()
        close_old_connections()
        try:
            send_pending_login_notifications(limit=25)
        except Exception:
            logger.warning('Login email worker could not drain the queue; pending receipts retained')
        finally:
            close_old_connections()
        # Retry due failures without requiring another sign-in. A management
        # command can also drain records across restarts and idle containers.
        _wake_worker.wait(timeout=30)


def dispatch_login_notifications():
    global _worker_thread
    try:
        with _worker_lock:
            if _worker_thread is None or not _worker_thread.is_alive():
                _worker_thread = threading.Thread(target=_worker, name='flux-login-mail', daemon=True)
                _worker_thread.start()
        _wake_worker.set()
    except Exception:
        logger.warning('Login email worker could not start; pending receipts retained')


@receiver(user_logged_in, dispatch_uid='flux-account-login-email')
def queue_login_notification(sender, request, user, **kwargs):
    if not user or not user.is_active or not user.email:
        return
    try:
        validate_email(user.email)
        device_label, device_type = describe_device(
            request.META.get('HTTP_USER_AGENT', '') if request else '',
        )
        address = client_address(request)
        fingerprint = salted_hmac('login-context', f'{device_label}|{address or "unknown"}').hexdigest()
        previous = LoginEmailNotification.objects.filter(user=user)
        first_sign_in = not previous.exists()
        new_context = not first_sign_in and not previous.filter(context_fingerprint=fingerprint).exists()
        zone_name = 'UTC'
        try:
            zone_name = user.profile.time_zone
            ZoneInfo(zone_name)
        except (ObjectDoesNotExist, ZoneInfoNotFoundError, ValueError):
            zone_name = 'UTC'
        LoginEmailNotification.objects.create(
            user=user, recipient_email=user.email, username=user.get_username(),
            display_name=(user.get_full_name() or user.get_username())[:300],
            time_zone=zone_name, ip_address=address, device_label=device_label,
            device_type=device_type, context_fingerprint=fingerprint,
            account_area='Flux administration' if request and request.path.startswith('/admin/') else 'Flux workspace',
            first_sign_in=first_sign_in, new_context=new_context,
        )
        # No alert for a transaction that rolls back, and no SMTP work on the
        # request thread. A stopped process leaves durable records for retry.
        transaction.on_commit(dispatch_login_notifications)
    except ValidationError:
        logger.warning('Login email skipped because the account address is invalid')
    except Exception:
        logger.warning('Login email could not be queued; authentication was preserved')


def notification_context(receipt):
    local_time = timezone.localtime(receipt.occurred_at, ZoneInfo(receipt.time_zone))
    return {
        'receipt': receipt,
        'time_display': local_time.strftime('%d %b %Y at %H:%M:%S %Z (UTC%z)'),
        'reference': str(receipt.pk).split('-')[0].upper(),
        'security_url': settings.SITE_URL + reverse('password_reset'),
    }


def send_login_notification(receipt_id):
    now = timezone.now()
    # Conditional update claims a lease atomically across worker processes.
    claimed = LoginEmailNotification.objects.filter(
        pk=receipt_id, sent_at__isnull=True, attempt_count__lt=MAX_ATTEMPTS,
        next_attempt_at__lte=now,
    ).update(attempt_count=F('attempt_count') + 1, next_attempt_at=now + timedelta(minutes=5))
    if not claimed:
        return False
    receipt = LoginEmailNotification.objects.filter(pk=receipt_id).first()
    if receipt is None:
        return False
    try:
        context = notification_context(receipt)
        subject = 'New sign-in details for your Flux account' if receipt.new_context else 'You signed in to Flux'
        message = EmailMultiAlternatives(
            subject, render_to_string('inventory/emails/login_notification.txt', context),
            settings.DEFAULT_FROM_EMAIL, [receipt.recipient_email],
            connection=get_connection(timeout=15),
        )
        message.attach_alternative(
            render_to_string('inventory/emails/login_notification.html', context), 'text/html',
        )
        if message.send(fail_silently=False) != 1:
            raise RuntimeError('Mail delivery unconfirmed')
    except Exception as exc:
        LoginEmailNotification.objects.filter(pk=receipt.pk).update(
            last_error=type(exc).__name__,
            next_attempt_at=timezone.now() + timedelta(minutes=min(60, 2 ** receipt.attempt_count)),
        )
        logger.warning('Login email delivery failed for receipt %s (%s)', receipt.pk, type(exc).__name__)
        return False
    LoginEmailNotification.objects.filter(pk=receipt.pk).update(sent_at=timezone.now(), last_error='')
    return True


def send_pending_login_notifications(limit=100):
    ids = list(LoginEmailNotification.objects.filter(
        sent_at__isnull=True, attempt_count__lt=MAX_ATTEMPTS,
        next_attempt_at__lte=timezone.now(),
    ).order_by('occurred_at').values_list('pk', flat=True)[:limit])
    return sum(send_login_notification(receipt_id) for receipt_id in ids)
