"""Event-driven notifications for bookings.

Booking code calls the event functions below (``booking_created`` and so on).
Each one writes ``Notification`` rows, one per recipient and channel, and sends
the ones that are due straight away. Scheduled rows (reminders, follow-ups,
anything deferred by quiet hours, retries) are sent by the
``process_notifications`` management command, which should run every minute
from cron or a systemd timer.
"""

import logging
import threading
from datetime import datetime, timedelta

from django.conf import settings
from django.db import transaction
from django.utils import timezone

from .models import Notification
from .providers import ProviderError, get_provider

logger = logging.getLogger('velora.notifications')

RETRY_DELAYS_MINUTES = [5, 15, 45]
CUSTOMER_CHANNELS = ('email', 'sms', 'whatsapp', 'push')


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _policy(business):
    from bookings.services import get_policy
    return get_policy(business)


def _tz(business):
    from bookings.services import business_tz
    return business_tz(_policy(business))


def manage_link(booking):
    return f'{settings.FRONTEND_URL}/manage/{booking.manage_token}'


def booking_page_link(business):
    return f'{settings.FRONTEND_URL}/book/{business.slug or business.id}'


def _when(booking, start=None):
    """'Wed 3 Dec 2026 at 2:30 PM (afternoon)', in the business's time zone and clock format."""
    from bookings.services import format_when
    return format_when(start or booking.start, _policy(booking.business))


def _address_for(customer, channel):
    if channel == 'email':
        return customer.email
    if channel in ('sms', 'whatsapp'):
        return customer.phone_number
    return ''  # push needs a device token, which arrives with the mobile app


def customer_channels(business, customer):
    """Channels this customer can be reached on, honouring opt-outs."""
    configured = [c for c in _policy(business).notification_channels if c in CUSTOMER_CHANNELS]
    if customer.preferred_channel and customer.preferred_channel not in configured:
        configured.append(customer.preferred_channel)
    result = []
    for channel in configured:
        if customer.opted_out(channel):
            continue
        if not _address_for(customer, channel):
            continue
        result.append(channel)
    return result


def _provider_name(channel):
    return getattr(settings, 'VELORA_NOTIFICATION_PROVIDERS', {}).get(channel, 'console')


def customer_targets(business, customer, always_email=False):
    """``[(channel, address)]`` for this customer: their channels plus any bot chats.

    ``always_email`` adds email for key booking events (booked, confirmed,
    declined, cancelled, moved, missed, paid) even when the business turned the
    email channel off, so the customer always has a written record. A customer
    who opted out of email still gets none.

    With a real WhatsApp provider, WhatsApp only goes to customers who have
    messaged the Velora WhatsApp bot (that is their opt-in). Telegram goes to
    customers who linked their number in the Telegram bot. Both need the bot
    turned on for the business, and stop when the customer sends STOP.
    """
    from bots.booking import chat_addresses

    chats = chat_addresses(business, customer)
    if customer.opted_out('whatsapp'):
        chats.pop('whatsapp', None)
    real_whatsapp = _provider_name('whatsapp') != 'console'
    targets = []
    for channel in customer_channels(business, customer):
        if channel == 'whatsapp' and (real_whatsapp or 'whatsapp' in chats):
            continue
        targets.append((channel, _address_for(customer, channel)))
    if (always_email and customer.email and not customer.opted_out('email')
            and 'email' not in [channel for channel, _ in targets]):
        targets.insert(0, ('email', customer.email))
    targets += list(chats.items())
    return targets


def apply_quiet_hours(business, when):
    """Move ``when`` to the end of quiet hours if it falls inside them."""
    policy = _policy(business)
    if not policy.quiet_hours_start or not policy.quiet_hours_end:
        return when
    tz = _tz(business)
    local = when.astimezone(tz)
    start, end = policy.quiet_hours_start, policy.quiet_hours_end
    t = local.time()
    if start <= end:
        inside = start <= t < end
        resume_day = local.date()
    else:  # overnight, e.g. 21:00 to 07:00
        inside = t >= start or t < end
        resume_day = local.date() + timedelta(days=1) if t >= start else local.date()
    if not inside:
        return when
    return datetime.combine(resume_day, end, tzinfo=tz)


def _reply_keywords(channel):
    # Reply keywords only make sense once an SMS/WhatsApp provider forwards
    # replies to Velora, so they stay off until one is connected.
    if getattr(settings, 'VELORA_REPLY_KEYWORDS_ENABLED', False) and channel in ('sms', 'whatsapp'):
        return '\nReply C to confirm, R to reschedule or X to cancel.'
    return ''


def queue(*, business, event, channel, to_address, body, subject='', booking=None, recipient_type='customer',
          recipient_name='', scheduled_for=None, respect_quiet_hours=False):
    if not to_address:
        return None
    scheduled_for = scheduled_for or timezone.now()
    if respect_quiet_hours:
        scheduled_for = apply_quiet_hours(business, scheduled_for)
    status = Notification.Status.QUEUED
    error = ''
    if channel == 'push':
        status, error = Notification.Status.SKIPPED, 'Push notifications need the mobile app.'
    return Notification.objects.create(
        business=business, booking=booking, event=event, channel=channel, to_address=to_address,
        subject=subject, body=body, recipient_type=recipient_type, recipient_name=recipient_name,
        scheduled_for=scheduled_for, respect_quiet_hours=respect_quiet_hours, status=status, error=error,
    )


def notify_customer(booking, event, subject, message, *, scheduled_for=None, respect_quiet_hours=False,
                    with_actions=True, always_email=True):
    from bots.engine import quiet_chat

    business, customer = booking.business, booking.customer
    created = []
    # The chat the customer is using right now already got the bot's answer.
    skip = quiet_chat.get() if scheduled_for is None else None
    for channel, address in customer_targets(business, customer, always_email=always_email):
        if skip and skip == (channel, str(address)):
            continue
        body = f'Hi {customer.full_name.split(" ")[0]}, {message}'
        if with_actions:
            body += f'\nManage your booking: {manage_link(booking)}'
            body += _reply_keywords(channel)
        body += f'\n— {business.business_name}'
        n = queue(
            business=business, booking=booking, event=event, channel=channel,
            to_address=address, subject=f'{subject} · {business.business_name}',
            body=body, recipient_name=customer.full_name, scheduled_for=scheduled_for,
            respect_quiet_hours=respect_quiet_hours,
        )
        if n:
            created.append(n)
    return created


def business_inbox(business):
    """The email address the business gets booking emails on."""
    if business.business_email:
        return business.business_email
    owner = getattr(business, 'business_owner', None)
    return getattr(owner, 'email', '') or ''


def notify_team(booking, event, message, *, chats=True):
    """Email the business about a booking, and alert the assigned staff member.

    The business inbox always gets an email for key booking events. The staff
    member's email and the owner's Telegram / WhatsApp alerts follow the
    "Team alerts" setting. ``chats=False`` keeps an event to email only (used
    for updates the owner usually made themselves, such as confirming).
    """
    business = booking.business
    team_alerts = _policy(business).notify_staff
    created = []
    recipients = []
    inbox = business_inbox(business)
    if inbox:
        recipients.append(('business', business.business_name, inbox))
    if team_alerts and booking.staff and booking.staff.staff_email \
            and booking.staff.staff_email.lower() != inbox.lower():
        recipients.append(('staff', booking.staff.staff_name, booking.staff.staff_email))
    subject = f'{Notification.Event(event).label}: {booking.customer.full_name}'
    for recipient_type, name, email in recipients:
        created.append(queue(
            business=business, booking=booking, event=event, channel='email', to_address=email,
            subject=subject, body=message, recipient_type=recipient_type, recipient_name=name,
        ))
    if not (team_alerts and chats):
        return created
    # The owner's own Telegram and WhatsApp, linked on the dashboard's Channels page.
    from bots.booking import owner_chat_targets
    for channel, address, name in owner_chat_targets(business):
        created.append(queue(
            business=business, booking=booking, event=event, channel=channel, to_address=address,
            subject=subject, body=message, recipient_type='business', recipient_name=name,
        ))
    return created


# ---------------------------------------------------------------------------
# Staff WhatsApp alerts
# ---------------------------------------------------------------------------

def staff_schedule_link(staff):
    return f'{settings.FRONTEND_URL}/team/{staff.schedule_token}'


def staff_whatsapp_address(staff):
    """The number a staff member gets their booking alerts on, or ''."""
    from customers.phones import normalize_phone

    if staff is None or not staff.whatsapp_alerts:
        return ''
    phone = normalize_phone(staff.staff_phone)
    if not phone or not _policy(staff.business).notify_staff:
        return ''
    # The owner who also works as staff already gets the business alert on this number.
    from bots.booking import owner_chat_targets
    owner_numbers = {address for channel, address, _ in owner_chat_targets(staff.business) if channel == 'whatsapp'}
    if phone.lstrip('+') in owner_numbers:
        return ''
    return phone.lstrip('+')


def notify_staff_whatsapp(booking, staff, event, message):
    """WhatsApp the staff member a booking is for (``message`` is one line).

    Needs their phone on the Team page, their WhatsApp alerts on, and the
    business's "Team alerts" on. The message ends with their private link,
    which lists only their own bookings.
    """
    address = staff_whatsapp_address(staff)
    if not address:
        return None
    body = (f'Hi {staff.staff_name.split(" ")[0]}, {message}\n'
            f'Your bookings: {staff_schedule_link(staff)}\n— {booking.business.business_name}')
    return queue(
        business=booking.business, booking=booking, event=event, channel='whatsapp', to_address=address,
        subject=f'{Notification.Event(event).label}: {booking.customer.full_name}', body=body,
        recipient_type='staff', recipient_name=staff.staff_name,
    )


def _staff_line(booking):
    """``Jane Doe, Gel nails on Mon 01 Dec 2026 at 10:00`` for a staff message."""
    return f'{booking.customer.full_name}, {booking.service.service_name} on {_when(booking)}'


def _summary(booking):
    staff = f' with {booking.staff.staff_name}' if booking.staff else ''
    return f'{booking.service.service_name}{staff} on {_when(booking)}'


def _customer_card(booking):
    """Who booked and how to reach them, for messages to the business."""
    c = booking.customer
    lines = [
        f'Customer: {c.full_name}',
        f'Phone: {c.phone_number or "not given"}',
        f'Email: {c.email or "not given"}',
        f'Service: {booking.service.service_name}' + (f' with {booking.staff.staff_name}' if booking.staff else ''),
        f'When: {_when(booking)}',
        f'Status: {booking.get_status_display()}',
    ]
    if c.first_channel:
        lines.append(f'First booked via: {c.first_channel}')
    lines.append(f'Notes: {booking.intake_notes or "none"}')
    lines.append(f'Open in Velora: {settings.FRONTEND_URL}/dashboard/{booking.business.slug}/bookings?booking={booking.id}')
    return '\n'.join(lines)


def cancel_scheduled(booking, events=(Notification.Event.REMINDER, Notification.Event.FOLLOW_UP)):
    Notification.objects.filter(
        booking=booking, event__in=events, status=Notification.Status.QUEUED,
    ).update(status=Notification.Status.CANCELLED, error='Booking changed')


def schedule_reminders(booking):
    cancel_scheduled(booking, events=(Notification.Event.REMINDER,))
    now = timezone.now()
    for hours in sorted(set(_policy(booking.business).reminder_hours), reverse=True):
        try:
            hours = float(hours)
        except (TypeError, ValueError):
            continue
        send_at = booking.start - timedelta(hours=hours)
        if send_at <= now:
            continue
        label = f'{hours:g} hour' + ('' if hours == 1 else 's')
        notify_customer(
            booking, Notification.Event.REMINDER, 'Appointment reminder',
            f'a reminder of your appointment in {label}: {_summary(booking)}.',
            scheduled_for=send_at, respect_quiet_hours=False, always_email=False,
        )


def dispatch_due(booking=None, limit=200):
    """Send queued notifications that are due. Returns how many were attempted."""
    now = timezone.now()
    qs = Notification.objects.filter(status=Notification.Status.QUEUED, scheduled_for__lte=now)
    if booking is not None:
        qs = qs.filter(booking=booking)
    qs = qs.exclude(next_attempt_at__gt=now)
    count = 0
    for notification in qs.order_by('scheduled_for')[:limit]:
        send(notification)
        count += 1
    return count


def send(notification):
    max_attempts = getattr(settings, 'VELORA_NOTIFICATION_MAX_ATTEMPTS', 3)
    with transaction.atomic():
        n = Notification.objects.select_for_update().get(pk=notification.pk)
        if n.status != Notification.Status.QUEUED:
            return n
        # Quiet hours are checked again at send time, in case the policy changed.
        if n.respect_quiet_hours:
            resume = apply_quiet_hours(n.business, timezone.now())
            if resume > timezone.now():
                n.scheduled_for = resume
                n.save(update_fields=['scheduled_for'])
                return n
        n.attempts += 1
        try:
            provider = get_provider(n.channel)
            n.provider = provider.name
            n.provider_message_id = provider.send(n) or ''
            n.status = Notification.Status.SENT
            n.sent_at = timezone.now()
            n.error = ''
            n.next_attempt_at = None
        except (ProviderError, Exception) as exc:  # noqa: BLE001 - any provider failure is retried
            n.error = str(exc)[:2000]
            if n.attempts >= max_attempts:
                n.status = Notification.Status.FAILED
                n.next_attempt_at = None
            else:
                delay = RETRY_DELAYS_MINUTES[min(n.attempts - 1, len(RETRY_DELAYS_MINUTES) - 1)]
                n.next_attempt_at = timezone.now() + timedelta(minutes=delay)
        n.save()
        return n


def _send_now(booking):
    """Send this booking's due messages without holding up the request.

    Email, SMS, WhatsApp and Telegram calls can take seconds each, and the API runs
    a handful of workers, so sending inline made every booking request (and any
    request queued behind it) wait on outside services. The send now happens on a
    background thread once the booking is saved. Anything that does not get out
    (a worker restart, a provider outage) stays queued and the scheduler sends it
    within a minute; ``send`` locks each row, so nothing goes out twice.
    """
    if not getattr(settings, 'VELORA_NOTIFICATIONS_ASYNC', False):
        dispatch_due(booking=booking)
        return

    def deliver():
        from django.db import connection
        try:
            dispatch_due(booking=booking)
        except Exception:  # noqa: BLE001 - the scheduler retries
            logger.exception('Sending notifications for booking %s failed', booking.pk)
        finally:
            connection.close()

    transaction.on_commit(
        lambda: threading.Thread(target=deliver, name='velora-notify', daemon=True).start()
    )


# ---------------------------------------------------------------------------
# Booking lifecycle events
# ---------------------------------------------------------------------------

def booking_created(booking):
    status = booking.status
    if status == 'held':
        notify_customer(
            booking, Notification.Event.BOOKING_CREATED, 'Pay the commitment fee to confirm',
            f'we are holding {_summary(booking)} for you. To confirm it, pay the commitment fee: '
            f'{_pay_line(booking)} Then send us the M-Pesa code from your message (like SLK4H7R2TQ) '
            f'on your booking page{_hold_until(booking)}.',
        )
    elif status == 'pending':
        notify_customer(
            booking, Notification.Event.BOOKING_CREATED, 'Booking received',
            f'we received your request for {_summary(booking)}. We will confirm it shortly.',
        )
    else:
        notify_customer(
            booking, Notification.Event.BOOKING_CONFIRMED, 'Booking confirmed',
            f'your booking is confirmed: {_summary(booking)}.',
        )
        schedule_reminders(booking)

    if booking.channel == 'walk_in':
        notify_team(booking, Notification.Event.STAFF_WALK_IN,
                    f'Walk-in added: {booking.customer.full_name} for {_summary(booking)}.')
        notify_staff_whatsapp(booking, booking.staff, Notification.Event.STAFF_WALK_IN,
                              f'a walk-in is waiting for you: {_staff_line(booking)}.')
    else:
        fee = (f' It is on hold until they pay the KES {_amount(booking.deposit_amount)} commitment fee; '
               'you will get their M-Pesa code to check.' if status == 'held' else '')
        notify_team(booking, Notification.Event.STAFF_NEW_BOOKING,
                    f'New booking: {booking.customer.full_name} for {_summary(booking)}.{fee}\n\n'
                    f'{_customer_card(booking)}')
        _staff_new_booking(booking, booking.staff)
    _send_now(booking)


def _staff_new_booking(booking, staff):
    waiting = {'pending': ' It is waiting for confirmation.',
               'held': ' It is on hold until the commitment fee is paid.'}.get(booking.status, '')
    notify_staff_whatsapp(booking, staff, Notification.Event.STAFF_NEW_BOOKING,
                          f'you have a new booking: {_staff_line(booking)}.{waiting}')


def booking_confirmed(booking, note=''):
    notify_customer(booking, Notification.Event.BOOKING_CONFIRMED, 'Booking confirmed',
                    f'{note}your booking is confirmed: {_summary(booking)}.')
    notify_team(booking, Notification.Event.BOOKING_CONFIRMED,
                f'Booking confirmed: {booking.customer.full_name} for {_summary(booking)}.\n\n'
                f'{_customer_card(booking)}', chats=False)
    notify_staff_whatsapp(booking, booking.staff, Notification.Event.STAFF_BOOKING_CHANGED,
                          f'your booking is confirmed: {_staff_line(booking)}.')
    schedule_reminders(booking)
    _send_now(booking)


def booking_rescheduled(booking, previous_start, previous_staff=None):
    notify_customer(booking, Notification.Event.BOOKING_RESCHEDULED, 'Booking moved',
                    f'your booking has moved from {_when(booking, previous_start)} to {_when(booking)}: '
                    f'{_summary(booking)}.')
    notify_team(booking, Notification.Event.STAFF_BOOKING_CHANGED,
                f'{booking.customer.full_name} moved {booking.service.service_name} from '
                f'{_when(booking, previous_start)} to {_when(booking)}.\n\n{_customer_card(booking)}')
    if previous_staff is not None and booking.staff_id != previous_staff.pk:
        notify_staff_whatsapp(booking, previous_staff, Notification.Event.STAFF_BOOKING_CHANGED,
                              f'{booking.customer.full_name}\'s {booking.service.service_name} on '
                              f'{_when(booking, previous_start)} has moved to someone else, so it is off your list.')
        _staff_new_booking(booking, booking.staff)
    else:
        notify_staff_whatsapp(booking, booking.staff, Notification.Event.STAFF_BOOKING_CHANGED,
                              f'{booking.customer.full_name}\'s {booking.service.service_name} has moved from '
                              f'{_when(booking, previous_start)} to {_when(booking)}.')
    if booking.status != 'held':
        schedule_reminders(booking)
    _send_now(booking)


def _was_declined(booking):
    """A pending or held booking that the business turned down."""
    if booking.cancelled_by != 'owner':
        return False
    event = booking.events.filter(action='cancelled').order_by('-created_at', '-id').first()
    return bool(event and event.from_status in ('pending', 'held'))


def booking_cancelled(booking):
    cancel_scheduled(booking)
    if _was_declined(booking):
        notify_customer(booking, Notification.Event.BOOKING_CANCELLED, 'Booking request declined',
                        f'we are sorry, we cannot take your booking for {_summary(booking)}. '
                        f'Please pick another time here: {booking_page_link(booking.business)}',
                        with_actions=False)
        notify_team(booking, Notification.Event.STAFF_BOOKING_CHANGED,
                    f'Declined: {booking.customer.full_name}, {_summary(booking)}. '
                    f'Reason: {booking.cancellation_reason or "none given"}.\n\n{_customer_card(booking)}',
                    chats=False)
        notify_staff_whatsapp(booking, booking.staff, Notification.Event.STAFF_BOOKING_CHANGED,
                              f'the booking request was declined, so it is off your list: {_staff_line(booking)}.')
        _send_now(booking)
        return
    fee = f' A late cancellation fee of {booking.cancellation_fee} applies.' if booking.cancellation_fee else ''
    notify_customer(booking, Notification.Event.BOOKING_CANCELLED, 'Booking cancelled',
                    f'your booking for {_summary(booking)} has been cancelled.{fee} '
                    f'Book again any time: {booking_page_link(booking.business)}', with_actions=False)
    notify_team(booking, Notification.Event.STAFF_BOOKING_CHANGED,
                f'Cancelled by {booking.cancelled_by or "unknown"}: {booking.customer.full_name}, '
                f'{_summary(booking)}. Reason: {booking.cancellation_reason or "none given"}.\n\n'
                f'{_customer_card(booking)}')
    notify_staff_whatsapp(booking, booking.staff, Notification.Event.STAFF_BOOKING_CHANGED,
                          f'this booking was cancelled, so it is off your list: {_staff_line(booking)}.')
    _send_now(booking)


def hold_expired(booking):
    cancel_scheduled(booking)
    notify_customer(booking, Notification.Event.HOLD_EXPIRED, 'Booking released',
                    f'we did not receive the commitment fee or M-Pesa code for {_summary(booking)}, so the slot has been released. '
                    f'You can book again here: {booking_page_link(booking.business)}', with_actions=False)
    notify_team(booking, Notification.Event.HOLD_EXPIRED,
                f'Hold released: {booking.customer.full_name} did not pay the commitment fee for {_summary(booking)}, '
                f'so the slot is free again.\n\n{_customer_card(booking)}', chats=False)
    notify_staff_whatsapp(booking, booking.staff, Notification.Event.STAFF_BOOKING_CHANGED,
                          f'the commitment fee was not paid, so this booking is off your list: {_staff_line(booking)}.')
    _send_now(booking)


def booking_completed(booking):
    cancel_scheduled(booking, events=(Notification.Event.REMINDER,))
    hours = _policy(booking.business).follow_up_hours
    notify_customer(
        booking, Notification.Event.FOLLOW_UP, 'Thank you for visiting',
        f'thank you for visiting us for {booking.service.service_name}. We would love your feedback. '
        f'Ready for the next one? {booking_page_link(booking.business)}',
        scheduled_for=timezone.now() + timedelta(hours=hours), respect_quiet_hours=True, with_actions=False,
        always_email=False,
    )
    _send_now(booking)


def booking_no_show(booking):
    cancel_scheduled(booking)
    fee = f' A missed-appointment fee of {booking.cancellation_fee} applies.' if booking.cancellation_fee else ''
    notify_customer(booking, Notification.Event.BOOKING_NO_SHOW, 'We missed you',
                    f'we missed you for {_summary(booking)}.{fee} Rebook here: {booking_page_link(booking.business)}',
                    with_actions=False)
    notify_team(booking, Notification.Event.BOOKING_NO_SHOW,
                f'Marked as a no-show: {booking.customer.full_name}, {_summary(booking)}.{fee}\n\n'
                f'{_customer_card(booking)}', chats=False)
    _send_now(booking)


def payment_receipt(payment):
    booking = payment.booking
    notify_customer(booking, Notification.Event.PAYMENT_RECEIPT, 'Payment receipt',
                    f'we received {payment.amount} ({payment.get_kind_display().lower()}, '
                    f'{payment.get_method_display().lower()}) for {_summary(booking)}. '
                    f'Balance due: {booking.balance_due}.')
    notify_team(booking, Notification.Event.PAYMENT_RECEIPT,
                f'Payment recorded: {payment.amount} ({payment.get_kind_display().lower()}, '
                f'{payment.get_method_display().lower()}) from {booking.customer.full_name} for {_summary(booking)}. '
                f'Balance due: {booking.balance_due}.\n\n{_customer_card(booking)}', chats=False)
    _send_now(booking)


# ---------------------------------------------------------------------------
# Commitment fees (M-Pesa codes checked by the business)
# ---------------------------------------------------------------------------

def _amount(value):
    return f'{value:,.0f}'


def _pay_line(booking):
    from bookings.commitments import pay_instructions
    return pay_instructions(_policy(booking.business), booking.deposit_amount, reference=booking.customer.full_name)


def _hold_until(booking):
    if not booking.hold_expires_at:
        return ''
    from bookings.services import format_clock
    local = booking.hold_expires_at.astimezone(_tz(booking.business))
    return f' by {format_clock(local, _policy(booking.business))}, or the slot is released'


def dashboard_link(booking, page='bookings'):
    return f'{settings.FRONTEND_URL}/dashboard/{booking.business.slug}/{page}?booking={booking.id}'


def notify_owner(booking, event, subject, message, *, chats=True):
    """Email the business and alert the owner's chats, whatever "Team alerts" says.

    For things only the owner can do (checking an M-Pesa payment), so they must always hear.
    """
    business = booking.business
    created = []
    inbox = business_inbox(business)
    if inbox:
        created.append(queue(business=business, booking=booking, event=event, channel='email', to_address=inbox,
                             subject=subject, body=message, recipient_type='business',
                             recipient_name=business.business_name))
    if chats:
        from bots.booking import owner_chat_targets
        for channel, address, name in owner_chat_targets(business):
            created.append(queue(business=business, booking=booking, event=event, channel=channel,
                                 to_address=address, subject=subject, body=message, recipient_type='business',
                                 recipient_name=name))
    return created


def mpesa_check(claim, reminder=False):
    """Ask the owner to check their M-Pesa messages for this code, then tap Paid or Not received."""
    booking = claim.booking
    customer = booking.customer
    again = 'Reminder: ' if reminder else ''
    warn = f'\nNote: {claim.note}' if claim.note else ''
    message = (
        f'{again}Check your M-Pesa: {customer.full_name} says they paid the KES {_amount(claim.amount)} '
        f'commitment fee for {_summary(booking)}.\n'
        f'M-Pesa code: {claim.code}\n'
        f'Phone: {customer.phone_number or "not given"}{warn}\n'
        f'Look for this code in your M-Pesa messages, then tap Paid to confirm the booking or Not received '
        f'to let it go.\nAnswer here: {dashboard_link(booking)}'
    )
    notify_owner(booking, Notification.Event.MPESA_CHECK,
                 f'{again}Check M-Pesa code {claim.code}: {customer.full_name}', message)
    _send_now(booking)


def mpesa_submitted(claim):
    booking = claim.booking
    notify_customer(booking, Notification.Event.MPESA_SUBMITTED, 'M-Pesa code received',
                    f'thank you! We sent your M-Pesa code {claim.code} to {booking.business.business_name}. '
                    f'They will check their M-Pesa and confirm {_summary(booking)} shortly. '
                    'Your slot is held meanwhile.')
    mpesa_check(claim)


def mpesa_rejected(claim):
    booking = claim.booking
    business = booking.business
    contact = business.whatsapp_number or business.business_email or ''
    reach = f' at {contact}' if contact else ''
    notify_customer(booking, Notification.Event.MPESA_REJECTED, 'Commitment fee not received',
                    f'{business.business_name} could not find a payment of KES {_amount(claim.amount)} with the '
                    f'M-Pesa code {claim.code}, so {_summary(booking)} was not set. If you did pay, please contact '
                    f'them{reach} with your M-Pesa message. You can book again here: {booking_page_link(business)}',
                    with_actions=False)
    notify_team(booking, Notification.Event.MPESA_REJECTED,
                f'Not received: M-Pesa code {claim.code} from {booking.customer.full_name} was marked as not '
                f'received, so {_summary(booking)} was not set and the slot is free.\n\n{_customer_card(booking)}',
                chats=False)
    notify_staff_whatsapp(booking, booking.staff, Notification.Event.STAFF_BOOKING_CHANGED,
                          f'the commitment fee was not received, so this booking is off your list: '
                          f'{_staff_line(booking)}.')
    _send_now(booking)


def waitlist_opening(entry, booking):
    customer = entry.customer
    business = entry.business
    for channel, address in customer_targets(business, customer):
        queue(
            business=business, booking=None, event=Notification.Event.WAITLIST_OPENING, channel=channel,
            to_address=address,
            subject=f'A slot opened up · {business.business_name}',
            body=(f'Hi {customer.full_name.split(" ")[0]}, a {entry.service.service_name} slot just opened on '
                  f'{entry.desired_date:%a %d %b}. Book it before it goes: {booking_page_link(business)}'),
            recipient_name=customer.full_name, respect_quiet_hours=True,
        )
    dispatch_due()


def retry(notification):
    if notification.status not in (Notification.Status.FAILED, Notification.Status.QUEUED):
        return notification
    notification.status = Notification.Status.QUEUED
    notification.next_attempt_at = None
    notification.attempts = 0
    notification.scheduled_for = timezone.now()
    notification.save()
    return send(notification)
