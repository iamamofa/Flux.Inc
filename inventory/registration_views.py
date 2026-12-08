"""Email-first public registration: prove inbox access before creating records."""

from datetime import timedelta

from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.shortcuts import redirect, render
from django.utils import timezone
from django.utils.crypto import constant_time_compare
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_http_methods

from .forms import RegistrationEmailForm
from .models import RegistrationEmailVerification
from .registration_verification import (
    REGISTRATION_ROUTES, SESSION_KEY, get_verified_registration,
    send_registration_verification, token_digest,
)


def registration_email_gate(request, purpose):
    """Return a verification screen until this session has verified this flow."""
    if request.method == 'GET' and request.GET.get('change_email'):
        request.session.pop(SESSION_KEY, None)
    if get_verified_registration(request, purpose):
        return None
    form = RegistrationEmailForm(
        request.POST if request.method == 'POST' else None,
        initial={'email': request.GET.get('email', '')},
    )
    if request.method == 'POST' and form.is_valid():
        try:
            send_registration_verification(request, form.cleaned_data['email'], purpose)
        except ValidationError as exc:
            form.add_error('email', exc)
        except IntegrityError:
            form.add_error('email', 'A verification request is already being processed. Please try again shortly.')
        else:
            request.session['flux_registration_requested'] = purpose
            return redirect('registration_email_sent')
    return render(request, 'inventory/account/registration_email.html', {
        'form': form, 'purpose': purpose,
    })


@never_cache
@require_http_methods(['GET'])
def registration_email_sent(request):
    purpose = request.session.get('flux_registration_requested', 'researcher')
    return render(request, 'inventory/account/registration_email_sent.html', {
        'registration_route': REGISTRATION_ROUTES.get(purpose, 'register_user'),
    })


@never_cache
@require_http_methods(['GET', 'POST'])
def verify_registration_email(request, verification_id, token):
    valid = False
    record = None
    with transaction.atomic():
        record = RegistrationEmailVerification.objects.select_for_update().filter(pk=verification_id).first()
        if record and constant_time_compare(record.token_digest, token_digest(token)):
            if record.expires_at > timezone.now() and record.consumed_at is None:
                if record.verified_at is not None:
                    proof = get_verified_registration(request, record.purpose)
                    if proof is not None and proof.pk == record.pk:
                        return redirect(REGISTRATION_ROUTES[record.purpose])
                else:
                    valid = True
                    if request.method == 'POST':
                        record.verified_at = timezone.now()
                        record.expires_at = record.verified_at + timedelta(minutes=30)
                        record.save(update_fields=['verified_at', 'expires_at'])
                        request.session.cycle_key()
                        request.session[SESSION_KEY] = {
                            'id': str(record.pk), 'generation': record.token_digest,
                        }
                        return redirect(REGISTRATION_ROUTES[record.purpose])
    response = render(request, 'inventory/account/registration_email_verify.html', {
        'validlink': valid, 'email': record.email if valid else '',
    }, status=200 if valid else 400)
    response['Referrer-Policy'] = 'no-referrer'
    return response
