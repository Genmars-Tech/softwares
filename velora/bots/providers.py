"""Notification providers for the bots, plugged into ``notifications.providers``.

Notifications (reminders, confirmations, "book again" nudges, new-booking
alerts) are written by ``notifications.services`` like every other channel.
These providers deliver them as chat messages with buttons that continue the
conversation: "My bookings", "Book again", or Confirm / Decline for the owner.
"""

import re

from django.conf import settings

from notifications.providers import ProviderError

from . import http, telegram, whatsapp
from .engine import Option, Reply

CUSTOMER_MANAGE_EVENTS = {'booking_created', 'booking_confirmed', 'booking_rescheduled', 'reminder',
                          'payment_receipt'}
CUSTOMER_REBOOK_EVENTS = {'follow_up', 'booking_cancelled', 'booking_no_show', 'hold_expired'}

DEFAULT_TEMPLATES = {
    'reminder': 'velora_appointment_reminder',
    'booking_confirmed': 'velora_booking_confirmed',
    'follow_up': 'velora_book_again',
    'staff_new_booking': 'velora_new_booking',
    'mpesa_check': 'velora_booking_check',
    'default': 'velora_booking_update',
}


def _pending_claim(booking):
    if booking is None:
        return None
    from bookings.models import CommitmentPayment
    return booking.commitments.filter(status=CommitmentPayment.Status.SUBMITTED).first()


def mpesa_buttons(claim):
    return [Option(f'mp:{claim.id}', 'Paid'), Option(f'mn:{claim.id}', 'Not received')]


def buttons_for(notification):
    """Buttons that go under a notification in chat."""
    booking = notification.booking
    business = notification.business
    if notification.recipient_type == 'staff':
        return []  # staff alerts link to their own bookings page; only the owner confirms
    if notification.recipient_type != 'customer':
        if notification.event == 'mpesa_check':
            claim = _pending_claim(booking)
            return mpesa_buttons(claim) if claim else []
        if (booking is not None and notification.event == 'staff_new_booking'
                and booking.status in ('pending', 'held')):
            return [Option(f'oc:{booking.id}', 'Confirm'), Option(f'od:{booking.id}', 'Decline')]
        return []
    ref = business.slug or business.id
    if notification.event in CUSTOMER_MANAGE_EVENTS:
        return [Option(f'mine:{ref}', 'My bookings')]
    if notification.event in CUSTOMER_REBOOK_EVENTS:
        return [Option(f'again:{ref}', 'Book again')]
    if notification.event == 'waitlist_opening':
        return [Option(f'new:{ref}', 'Book now')]
    return []


def as_reply(notification):
    return Reply(notification.body, options=buttons_for(notification))


class TelegramProvider:
    name = 'telegram'

    def __init__(self):
        if not telegram.configured():
            raise ProviderError('Telegram needs TELEGRAM_BOT_TOKEN.')

    def send(self, notification):
        try:
            result = telegram.call('sendMessage', telegram.message_payload(notification.to_address,
                                                                           as_reply(notification)))
        except http.ChatAPIError as exc:
            raise ProviderError(str(exc)) from exc
        return str((result or {}).get('message_id', ''))


# ---------------------------------------------------------------------------
# WhatsApp
# ---------------------------------------------------------------------------

def _param(value, size=200):
    """Template parameters cannot hold new lines, tabs or runs of spaces."""
    text = re.sub(r'\s+', ' ', str(value or '')).strip()
    return (text[:size - 1] + '…') if len(text) > size else (text or '-')


def _when(booking):
    from notifications.services import _when as when
    return when(booking)


def _service(booking):
    staff = f' with {booking.staff.staff_name}' if booking.staff else ''
    return f'{booking.service.service_name}{staff}'


def _message_only(notification):
    """The body without "Hi Jane, ", its links and sign-off, as one line."""
    first = notification.body.split('\n')[0]
    first = re.sub(r'^Hi [^,]*,\s*', '', first)
    return first[:1].upper() + first[1:]


def _staff_message(notification):
    """A staff alert's message and link as one line (the sign-off is the template's)."""
    lines = [line for line in notification.body.split('\n') if line and not line.startswith('— ')]
    if lines:
        lines[0] = _message_only(notification)
    return ' '.join(lines)


# Meta error 132001: "Template name does not exist in the translation", i.e. the template was
# approved under another language code (en_US, en_GB ...) than the one we sent.
MISSING_TRANSLATION = '132001'

# Language codes that worked for a template after a 132001, so later sends start with them.
_learned_languages = {}


def template_languages(name):
    """Language codes to try for a template, best first.

    ``WHATSAPP_TEMPLATE_LANGUAGES`` sets one template's code (e.g. velora_booking_update=en_US),
    ``WHATSAPP_TEMPLATE_LANGUAGE`` the code for the rest, and
    ``WHATSAPP_TEMPLATE_FALLBACK_LANGUAGES`` the codes tried when Meta says a translation is missing.
    """
    codes = [
        _learned_languages.get(name),
        (getattr(settings, 'WHATSAPP_TEMPLATE_LANGUAGES', None) or {}).get(name),
        getattr(settings, 'WHATSAPP_TEMPLATE_LANGUAGE', 'en'),
        *(getattr(settings, 'WHATSAPP_TEMPLATE_FALLBACK_LANGUAGES', None) or ['en', 'en_US', 'en_GB']),
    ]
    return list(dict.fromkeys(code for code in codes if code))


def send_template(payload):
    """Send a template message, trying the next language code while Meta says it is missing."""
    name = payload['template']['name']
    last = None
    for code in template_languages(name):
        attempt = {**payload, 'template': {**payload['template'], 'language': {'code': code}}}
        try:
            message_id = whatsapp.send(attempt)
        except http.ChatAPIError as exc:
            if MISSING_TRANSLATION in str(exc):
                last = exc
                continue
            raise
        _learned_languages[name] = code
        return message_id
    raise http.ChatAPIError(
        f'{last} Template "{name}" is not approved in any of these languages: '
        f'{", ".join(template_languages(name))}. Check WhatsApp Manager > Message templates.'
    ) from last


def mpesa_fallback_payload(notification):
    """The M-Pesa check on the already-approved new-booking template, until velora_booking_check is approved.

    "New booking request at Glow Salon: Jane booked <M-Pesa code ...> on <when>. Confirm or decline below."
    Its Confirm / Decline buttons carry the Paid / Not received answers.
    """
    templates = {**DEFAULT_TEMPLATES, **getattr(settings, 'WHATSAPP_TEMPLATES', {})}
    booking, business = notification.booking, notification.business
    claim = _pending_claim(booking)
    name = templates['staff_new_booking']
    params = [business.business_name, booking.customer.full_name,
              f'{_service(booking)}. Check M-Pesa code {claim.code} for KES {claim.amount:,.0f}: '
              f'Confirm = Paid, Decline = Not received',
              _when(booking)]
    components = [{'type': 'body', 'parameters': [{'type': 'text', 'text': _param(p)} for p in params]}]
    for index, payload in enumerate([f'mp:{claim.id}', f'mn:{claim.id}']):
        components.append({'type': 'button', 'sub_type': 'quick_reply', 'index': str(index),
                           'parameters': [{'type': 'payload', 'payload': payload}]})
    return {'to': whatsapp.wa_id(notification.to_address), 'type': 'template',
            'template': {'name': name, 'language': {'code': template_languages(name)[0]},
                         'components': components}}


def template_payload(notification):
    templates = {**DEFAULT_TEMPLATES, **getattr(settings, 'WHATSAPP_TEMPLATES', {})}
    booking, business = notification.booking, notification.business
    first = (notification.recipient_name or 'there').split(' ')[0]
    event = notification.event
    buttons = []
    if notification.recipient_type == 'staff':
        # Staff alerts use the general update template, so no new template needs approval:
        # "Hi Amina, an update from Glow Salon: You have a new booking: ... Your bookings: <link>"
        name = templates.get('staff_update', templates['default'])
        params = [first, business.business_name, _staff_message(notification)]
    elif event == 'reminder' and booking is not None:
        name = templates['reminder']
        params = [first, business.business_name, _service(booking), _when(booking)]
        buttons = [f'mine:{business.slug}']
    elif event == 'booking_confirmed' and booking is not None:
        name = templates['booking_confirmed']
        params = [first, _service(booking), business.business_name, _when(booking)]
    elif event == 'follow_up' and booking is not None:
        name = templates['follow_up']
        params = [first, business.business_name, booking.service.service_name]
        buttons = [f'again:{business.slug}']
    elif event == 'mpesa_check' and booking is not None and _pending_claim(booking) is not None:
        # "Booking update for {{1}}: {{2}} has a booking for {{3}} and has shared an M-Pesa reference
        #  for KES {{4}}. Reference: {{5}} ..." (velora_booking_check)
        claim = _pending_claim(booking)
        name = templates['mpesa_check']
        params = [business.business_name, booking.customer.full_name,
                  f'{_service(booking)} on {_when(booking)}', f'{claim.amount:,.0f}', claim.code]
        buttons = [f'mp:{claim.id}', f'mn:{claim.id}']
    elif event == 'staff_new_booking' and booking is not None:
        name = templates['staff_new_booking']
        params = [business.business_name, booking.customer.full_name, _service(booking), _when(booking)]
        buttons = [f'oc:{booking.id}', f'od:{booking.id}']
    else:
        name = templates['default']
        params = [first, business.business_name, _message_only(notification)]
    components = [{'type': 'body', 'parameters': [
        {'type': 'text', 'text': _param(p, 900 if notification.recipient_type == 'staff' else 200)} for p in params
    ]}]
    for index, payload in enumerate(buttons):
        components.append({'type': 'button', 'sub_type': 'quick_reply', 'index': str(index),
                           'parameters': [{'type': 'payload', 'payload': payload}]})
    return {'to': whatsapp.wa_id(notification.to_address), 'type': 'template',
            'template': {'name': name, 'language': {'code': template_languages(name)[0]},
                         'components': components}}


class WhatsAppCloudProvider:
    name = 'whatsapp_cloud'

    def __init__(self):
        if not whatsapp.configured():
            raise ProviderError('WhatsApp needs WHATSAPP_TOKEN and WHATSAPP_PHONE_NUMBER_ID.')

    def send(self, notification):
        to = whatsapp.wa_id(notification.to_address)
        try:
            if whatsapp.in_session(to):
                return whatsapp.send(whatsapp.message_payload(to, as_reply(notification)))
            payload = template_payload(notification)
            try:
                return send_template(payload)
            except http.ChatAPIError:
                # velora_booking_check not approved yet (or rejected): use the approved new-booking template instead.
                if notification.event != 'mpesa_check' or _pending_claim(notification.booking) is None:
                    raise
                return send_template(mpesa_fallback_payload(notification))
        except http.ChatAPIError as exc:
            raise ProviderError(f'WhatsApp: {exc}') from exc


PROVIDERS = {
    'telegram': TelegramProvider,
    'whatsapp_cloud': WhatsAppCloudProvider,
}
