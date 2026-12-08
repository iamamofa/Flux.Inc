"""Account-owned device/session metadata and real Django session revocation."""

from datetime import timedelta
from importlib import import_module

from django.conf import settings
from django.contrib.auth import BACKEND_SESSION_KEY, HASH_SESSION_KEY, SESSION_KEY
from django.contrib.sessions.models import Session
from django.core.exceptions import ValidationError
from django.utils import timezone
from django.utils.crypto import constant_time_compare

from .login_notifications import client_address, describe_device
from .models import AccountSession


def track_account_session(request):
    key = request.session.session_key
    if not key or not request.user.is_authenticated:
        return
    if not Session.objects.filter(session_key=key, expire_date__gt=timezone.now()).exists():
        return
    now = timezone.now()
    device, kind = describe_device(request.META.get('HTTP_USER_AGENT', ''))
    address = client_address(request)
    record, created = AccountSession.objects.get_or_create(session_id=key, defaults={
        'user': request.user, 'first_seen_at': now, 'last_seen_at': now,
        'ip_address': address, 'device_label': device, 'device_type': kind,
    })
    if not created and (
        record.user_id != request.user.pk or record.last_seen_at is None
        or record.last_seen_at < now - timedelta(seconds=60)
        or record.ip_address != address or record.device_label != device
    ):
        record.user = request.user
        record.first_seen_at = record.first_seen_at or now
        record.last_seen_at = now
        record.ip_address, record.device_label, record.device_type = address, device, kind
        record.save(update_fields=[
            'user', 'first_seen_at', 'last_seen_at', 'ip_address', 'device_label', 'device_type',
        ])


def active_account_sessions(request):
    now = timezone.now()
    user = request.user
    hashes = [user.get_session_auth_hash()]
    fallback_hashes = getattr(user, 'get_session_auth_fallback_hash', None)
    if fallback_hashes:
        hashes.extend(fallback_hashes())
    records = AccountSession.objects.filter(
        user=user, session__expire_date__gt=now,
    ).select_related('session').order_by('-last_seen_at', 'id')
    result = []
    for record in records:
        data = record.session.get_decoded()
        if (
            str(data.get(SESSION_KEY)) != str(user.pk)
            or data.get(BACKEND_SESSION_KEY) not in settings.AUTHENTICATION_BACKENDS
            or not any(constant_time_compare(data.get(HASH_SESSION_KEY, ''), value) for value in hashes)
        ):
            continue
        current = record.session_id == request.session.session_key
        result.append({
            'id': record.pk, 'is_current': current, 'device_label': record.device_label,
            'device_type': record.device_type, 'ip_address': record.ip_address,
            'first_seen_at': record.first_seen_at, 'last_seen_at': record.last_seen_at,
            'recent': bool(record.last_seen_at and record.last_seen_at >= now - timedelta(minutes=5)),
            'expires_at': record.session.expire_date,
        })
    return sorted(result, key=lambda row: not row['is_current'])


def revoke_account_session(request, record_id):
    try:
        record = AccountSession.objects.filter(pk=record_id, user=request.user).first()
    except (ValidationError, ValueError):
        return None
    if record is None:
        return None
    current = record.session_id == request.session.session_key
    store = import_module(settings.SESSION_ENGINE).SessionStore(session_key=record.session_id)
    store.delete()
    return current


def revoke_other_account_sessions(request):
    records = list(AccountSession.objects.filter(user=request.user).exclude(
        session_id=request.session.session_key,
    ).values_list('session_id', flat=True))
    store_class = import_module(settings.SESSION_ENGINE).SessionStore
    for key in records:
        store_class(session_key=key).delete()
    return len(records)
