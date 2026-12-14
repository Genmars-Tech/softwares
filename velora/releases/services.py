"""What's new for an owner, and the email that announces a major release."""

import logging

from django.conf import settings
from django.core import signing
from django.template.loader import render_to_string

from . import catalog
from .models import OwnerReleaseState, ReleaseEmail

logger = logging.getLogger('velora.releases')

UNSUBSCRIBE_SALT = 'velora.releases.unsubscribe'


def state_for(owner):
    """The owner's state, created on first use.

    Someone who signed up after a release came out never needs to be told it is new, so a new
    state starts at the newest release from before they joined.
    """
    state = OwnerReleaseState.objects.filter(owner=owner).first()
    if state:
        return state
    joined = (getattr(owner, 'date_joined', None) or getattr(owner, 'created_at', None))
    baseline = ''
    if joined:
        joined_on = joined.date()
        already_out = [r for r in catalog.RELEASES if r.date < joined_on]
        baseline = already_out[0].version if already_out else ''
    state, _ = OwnerReleaseState.objects.get_or_create(owner=owner, defaults={'seen_version': baseline})
    return state


def whats_new(owner):
    """Announced releases this owner has not seen yet, newest first."""
    state = state_for(owner)
    return [r for r in catalog.newer_than(state.seen_version) if r.announce]


def needs_welcome(owner):
    """A new owner gets the welcome tour once, in place of release notes."""
    return not state_for(owner).welcomed


def mark_welcomed(owner):
    """The tour covers everything Velora does today, so the release notes up to now count as read."""
    state = state_for(owner)
    state.welcomed = True
    state.save(update_fields=['welcomed', 'updated_at'])
    return mark_seen(owner, catalog.VERSION)


def mark_seen(owner, version):
    """Record that the owner has read the notes up to ``version``. Never moves backwards."""
    release = catalog.get_release(version)
    if release is None:
        return None
    state = state_for(owner)
    try:
        current = catalog.parse(state.seen_version) if state.seen_version else (-1, -1, -1)
    except ValueError:
        current = (-1, -1, -1)
    if release.parts > current:
        state.seen_version = release.version
        state.save(update_fields=['seen_version', 'updated_at'])
    return state


# ---------------------------------------------------------------------------
# Email
# ---------------------------------------------------------------------------

def unsubscribe_token(owner):
    return signing.dumps({'u': owner.pk}, salt=UNSUBSCRIBE_SALT, compress=True)


def owner_from_token(token):
    from django.contrib.auth import get_user_model

    try:
        data = signing.loads(token, salt=UNSUBSCRIBE_SALT)
    except signing.BadSignature:
        return None
    return get_user_model().objects.filter(pk=data.get('u')).first()


def unsubscribe_url(owner):
    """The page an owner opens from the email to stop (or restart) update emails."""
    return f'{settings.FRONTEND_URL}/email-preferences?token={unsubscribe_token(owner)}'


def one_click_unsubscribe_url(owner):
    """For the List-Unsubscribe header: Gmail and others POST here from their own Unsubscribe button."""
    base = (getattr(settings, 'VELORA_API_URL', '') or '').rstrip('/')
    return f'{base}/releases/email-preferences/{unsubscribe_token(owner)}/' if base else ''


def recipients(release):
    """Active owners of at least one business who want update emails and have not had this one."""
    from django.contrib.auth import get_user_model

    return (
        get_user_model().objects.filter(is_active=True, business__isnull=False)
        .exclude(email='')
        .exclude(release_state__product_emails=False)
        .exclude(release_emails__version=release.version)
        .distinct()
        .order_by('pk')
    )


def email_subject(release):
    return f'What’s new in Velora {release.version}: {release.title}'


def render_announcement(release, owner):
    """(subject, text, html) for one owner."""
    from notifications.emails import logo_url, parent_company, social_links, social_text_line

    site = settings.FRONTEND_URL
    first_name = (getattr(owner, 'full_name', '') or '').split(' ')[0]
    workspace = f'{site}/businesses'
    unsubscribe = unsubscribe_url(owner)
    changelog = f'{site}/whats-new'
    subject = email_subject(release)

    lines = [f'Hi {first_name},' if first_name else 'Hi,', '', release.summary, '']
    for h in release.highlights:
        lines += [f'* {h.title}', f'  {h.body}', '']
    lines += [
        f'Open your workspace: {workspace}',
        f'Every update so far: {changelog}',
        '',
        '-- The Velora team',
        '',
        '--',
        f'Velora · Bookings & appointments. Velora is a product of {parent_company()}.',
        *([social_text_line()] if social_text_line() else []),
        'You are getting this because you run a business on Velora.',
        f'Stop these update emails: {unsubscribe}',
    ]
    text = '\n'.join(lines)
    html = render_to_string('releases/announcement.html', {
        'subject': subject,
        'release': release,
        'first_name': first_name,
        'workspace_url': workspace,
        'changelog_url': changelog,
        'unsubscribe_url': unsubscribe,
        'logo_url': logo_url(),
        'site_url': site,
        'parent_company': parent_company(),
        'parent_company_url': getattr(settings, 'VELORA_PARENT_COMPANY_URL', ''),
        'social_links': social_links(),
    })
    return subject, text, html


def send_announcement(release, owner, *, to=None, record=True):
    """Email one owner. Returns the provider's message id. Raises ProviderError on failure."""
    from notifications.providers import get_provider

    subject, text, html = render_announcement(release, owner)
    address = to or owner.email
    one_click = one_click_unsubscribe_url(owner)
    headers = {'List-Unsubscribe': f'<{one_click}>', 'List-Unsubscribe-Post': 'List-Unsubscribe=One-Click'} \
        if one_click else {'List-Unsubscribe': f'<{unsubscribe_url(owner)}>'}
    message_id = get_provider('email').send_email(
        to=address, subject=subject, text=text, html=html,
        from_name=getattr(settings, 'VELORA_EMAIL_FROM_NAME', 'Velora') or 'Velora',
        idempotency_key=f'velora-release-{release.version}-{owner.pk}' + ('' if record else f'-test-{address}'),
        headers=headers,
    )
    if record:
        ReleaseEmail.objects.get_or_create(
            owner=owner, version=release.version,
            defaults={'to_address': address, 'provider_id': message_id or ''},
        )
    return message_id


def set_product_emails(owner, enabled):
    state = state_for(owner)
    state.product_emails = enabled
    state.save(update_fields=['product_emails', 'updated_at'])
    return state
