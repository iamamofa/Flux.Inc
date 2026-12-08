"""Organization address policy; DNS checks do not prove mailbox ownership."""

from functools import lru_cache
from pathlib import Path

import dns.exception
import dns.resolver
from django.core.cache import cache
from django.core.exceptions import ValidationError
from django.core.validators import validate_email


DATA_DIR = Path(__file__).resolve().parent / 'data' / 'email_domains'
# Explicit examples remain blocked even if a future upstream snapshot omits them.
EXTRA_PUBLIC = frozenset({
    'gmail.com', 'googlemail.com', 'yahoo.com', 'ymail.com', 'rocketmail.com',
    'outlook.com', 'hotmail.com', 'live.com', 'msn.com', 'icloud.com', 'me.com',
    'mac.com', 'aol.com', 'proton.me', 'protonmail.com', 'pm.me', 'tuta.com',
    'tutanota.com', 'mail.com', 'gmx.com', 'gmx.net', 'yandex.com', 'yandex.ru',
})
EXTRA_DISPOSABLE = frozenset({
    'temp-mail.org', 'tempmail.com', 'temp-mail.io', '10minutemail.com',
    'guerrillamail.com', 'mailinator.com', 'yopmail.com',
})


@lru_cache(maxsize=2)
def _domains(kind):
    with (DATA_DIR / (kind + '.txt')).open() as source:
        return frozenset(line.strip() for line in source if line.strip())


def _matches_domain(domain, blocked):
    labels = domain.split('.')
    return any('.'.join(labels[index:]) in blocked for index in range(len(labels) - 1))


def check_mail_domain(domain):
    """Require a non-null MX response. Fail closed on DNS outages; allow retry."""
    cache_key = 'flux-mail-mx:' + domain
    valid = cache.get(cache_key)
    if valid is None:
        try:
            answers = dns.resolver.resolve(domain, 'MX', lifetime=4, search=False)
            # RFC 7505: a dot exchange explicitly announces that no mail is accepted.
            exchanges = [str(record.exchange).rstrip('.') for record in answers]
            valid = bool(exchanges) and all(exchanges)
        except (dns.resolver.NXDOMAIN, dns.resolver.NoAnswer):
            valid = False
        except (dns.exception.DNSException, OSError):
            raise ValidationError(
                'We could not check your organization’s mail server right now. Please try again shortly.',
                code='email_dns_unavailable',
            )
        cache.set(cache_key, valid, timeout=300)
    if not valid:
        raise ValidationError(
            'This domain does not have a receiving mail server. Check your organization’s email address.',
            code='email_no_mail_server',
        )


def validate_organization_email(value):
    email = value.strip().lower()
    validate_email(email)
    local, domain = email.rsplit('@', 1)
    try:
        domain = domain.encode('idna').decode('ascii').rstrip('.')
    except UnicodeError:
        raise ValidationError('Enter a valid organization email address.')
    if domain.startswith('[') or '.' not in domain:
        raise ValidationError('Use your organization’s email domain.')
    if _matches_domain(domain, _domains('disposable') | EXTRA_DISPOSABLE):
        raise ValidationError(
            'Temporary and disposable email addresses are not accepted. Use your organization’s email.',
            code='email_disposable',
        )
    if _matches_domain(domain, _domains('public') | EXTRA_PUBLIC):
        raise ValidationError(
            'Use an organization email address. Public email services such as Gmail, Yahoo, and Outlook are not accepted.',
            code='email_public_provider',
        )
    check_mail_domain(domain)
    return local + '@' + domain
