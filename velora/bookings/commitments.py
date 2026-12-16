"""Commitment fees paid by M-Pesa, checked by the business.

A business can ask customers to pay a commitment fee (a deposit) before a booking is set. The
customer pays the business's own till, paybill or phone number in M-Pesa, outside Velora, and
types the M-Pesa code (or pastes the whole M-Pesa message). The booking waits as held while the
owner checks their own M-Pesa messages: they tap **Paid** (the fee is recorded and the booking is
confirmed) or **Not received** (the booking is not set and the customer is told).

Owners answer from the dashboard, from the alert in WhatsApp or Telegram, or from the email link.
"""

import re
from datetime import timedelta
from decimal import Decimal, InvalidOperation

from django.db import IntegrityError, transaction
from django.utils import timezone

from .models import Booking, BookingEvent, BookingPolicy, CommitmentPayment, Payment
from .services import BookingError, get_policy, log_event, money, record_payment

# M-Pesa transaction codes are 10 letters and digits, starting with a letter (e.g. SLK4H7R2TQ).
CODE_RE = re.compile(r'(?<![A-Z0-9])([A-Z][A-Z0-9]{9})(?![A-Z0-9])')
AMOUNT_RE = re.compile(r'(?:KSH|KES)\s?([\d,]+(?:\.\d{1,2})?)', re.IGNORECASE)

# Ask the owner again when a code has waited this long without an answer.
REMIND_AFTER = timedelta(minutes=20)
# The admin console flags owners slower than this.
SLOW_AFTER = timedelta(hours=2)


CODE_USED = ('This M-Pesa code has already been used. Check the code in your M-Pesa message, '
             'or contact the business.')


def _looks_like_code(token):
    return any(c.isdigit() for c in token) and sum(c.isalpha() for c in token) >= 2


def extract_code(text):
    """The M-Pesa code in what the customer typed or pasted, or ''.

    Accepts the bare code in any case ("slk4h7r2tq") or the whole M-Pesa message
    ("SLK4H7R2TQ Confirmed. Ksh500.00 sent to ..."), where the code comes first.
    """
    upper = re.sub(r'\s+', ' ', str(text or '')).upper().strip()
    for match in CODE_RE.finditer(upper):
        if _looks_like_code(match.group(1)):
            return match.group(1)
    return ''


def extract_amount(text):
    """The amount in a pasted M-Pesa message ("Ksh500.00 sent to ..."), or None."""
    match = AMOUNT_RE.search(str(text or ''))
    if not match:
        return None
    try:
        return money(Decimal(match.group(1).replace(',', '')))
    except (InvalidOperation, ValueError):
        return None


def payment_details(policy):
    """How customers pay this business, for the booking page, emails and chats."""
    return {
        'method': policy.mpesa_method,
        'method_label': policy.get_mpesa_method_display(),
        'number': policy.mpesa_number,
        'account': policy.mpesa_account,
        'name': policy.mpesa_name,
    }


def pay_instructions(policy, amount, reference=''):
    """Step by step M-Pesa instructions as plain text (chats and emails)."""
    number = policy.mpesa_number or '(ask the business)'
    name = f' ({policy.mpesa_name})' if policy.mpesa_name else ''
    if policy.mpesa_method == BookingPolicy.MpesaMethod.PAYBILL:
        account = policy.mpesa_account or reference or 'your name'
        steps = f'M-Pesa > Lipa na M-Pesa > Pay Bill. Business number {number}{name}, account {account}'
    elif policy.mpesa_method == BookingPolicy.MpesaMethod.PHONE:
        steps = f'M-Pesa > Send Money to {number}{name}'
    else:
        steps = f'M-Pesa > Lipa na M-Pesa > Buy Goods. Till number {number}{name}'
    return f'{steps}, amount KES {money(amount):,.0f}.'


def is_configured(policy):
    return bool(policy.mpesa_number.strip())


def latest(booking):
    return booking.commitments.order_by('-submitted_at', '-id').first()


def waiting_for_code(booking):
    """A held booking whose commitment fee has no code yet (or only a rejected one)."""
    if booking.status != Booking.Status.HELD or not booking.is_active or booking.deposit_amount <= 0:
        return False
    return not booking.commitments.filter(status=CommitmentPayment.Status.SUBMITTED).exists()


def awaiting_check(business=None):
    qs = CommitmentPayment.objects.filter(status=CommitmentPayment.Status.SUBMITTED,
                                          booking__status=Booking.Status.HELD)
    if business is not None:
        qs = qs.filter(business=business)
    return qs


def _reused(code, booking, channel):
    """Note a code that was already used, so the Velora team sees repeat attempts."""
    original = CommitmentPayment.objects.filter(code=code).select_related('booking').first()
    log_event(booking, 'mpesa_code_reused', actor_type=BookingEvent.Actor.CUSTOMER,
              note=f'M-Pesa code {code} was already used', code=code, channel=channel,
              original_booking=original.booking_id if original else None,
              original_business=original.business_id if original else None)


def submit_code(booking, text, channel='web'):
    """The customer sends the M-Pesa code for a held booking. Returns the CommitmentPayment."""
    from notifications import services as notify

    code = extract_code(text)
    if not code:
        raise BookingError('That does not look like an M-Pesa code. It has 10 letters and numbers, '
                           'like SLK4H7R2TQ, and is at the start of your M-Pesa message.', 'code',
                           code='invalid_code')
    used = CommitmentPayment.objects.filter(code=code).exclude(booking=booking).exists() or \
        CommitmentPayment.objects.filter(code=code, booking=booking).exclude(
            status=CommitmentPayment.Status.SUBMITTED).exists()
    if used:
        _reused(code, booking, channel)
        raise BookingError(CODE_USED, 'code', code='code_used')
    with transaction.atomic():
        booking = Booking.objects.select_for_update().select_related('business').get(pk=booking.pk)
        if booking.deposit_amount <= 0:
            raise BookingError('This booking has no commitment fee to pay.', code='no_fee')
        pending = booking.commitments.filter(status=CommitmentPayment.Status.SUBMITTED).first()
        if pending is not None:
            if pending.code == code:
                return pending  # sent twice (double tap, or again in chat)
            raise BookingError(f'We already sent your code {pending.code} to {booking.business.business_name}. '
                               'They will confirm your booking once they see the payment.', 'code',
                               code='already_sent')
        if booking.status != Booking.Status.HELD:
            raise BookingError('This booking is not waiting for a commitment fee.', code='invalid_status')
        if not booking.is_active:
            raise BookingError('The time to pay for this booking has passed, so the slot was released. '
                               'Please book again.', code='expired')
        expected = booking.deposit_amount
        found = extract_amount(text)
        notes = []
        if found is not None and found < expected:
            notes.append(f'The M-Pesa message shows KES {found:,.0f}, less than the KES {expected:,.0f} fee.')
        try:
            with transaction.atomic():
                claim = CommitmentPayment.objects.create(
                    booking=booking, business=booking.business, code=code, amount=expected,
                    channel=channel[:20], message=str(text or '')[:1000] if len(str(text or '')) > 14 else '',
                    amount_in_message=found, note=' '.join(notes)[:255],
                )
        except IntegrityError:
            claim = None
        if claim is None:
            raise BookingError(CODE_USED, 'code', code='code_used')
        # The slot stays held while the owner checks: the customer has done their part.
        booking.hold_expires_at = None
        booking.save(update_fields=['hold_expires_at', 'updated_at'])
        log_event(booking, 'mpesa_code_sent', actor_type=BookingEvent.Actor.CUSTOMER, from_status=booking.status,
                  to_status=booking.status, note=f'M-Pesa code {code}', code=code, channel=channel,
                  amount=str(expected))
        transaction.on_commit(lambda: notify.mpesa_submitted(claim))
    return claim


def _lock(claim):
    return CommitmentPayment.objects.select_for_update().select_related('booking', 'business').get(pk=claim.pk)


def mark_paid(claim, *, actor=None, via='dashboard'):
    """The owner saw the money in M-Pesa: record the fee, which confirms the booking."""
    with transaction.atomic():
        claim = _lock(claim)
        if claim.status == CommitmentPayment.Status.CONFIRMED:
            return claim
        if claim.status == CommitmentPayment.Status.REJECTED:
            raise BookingError('This code was already marked as not received.', code='already_decided')
        booking = claim.booking
        if booking.status == Booking.Status.CANCELLED:
            raise BookingError('This booking was cancelled before the payment was checked.', code='invalid_status')
        claim.status = CommitmentPayment.Status.CONFIRMED
        claim.reviewed_at = timezone.now()
        claim.reviewed_by = actor if getattr(actor, 'pk', None) else None
        claim.reviewed_via = via[:20]
        claim.save()
        record_payment(booking, amount=claim.amount, kind=Payment.Kind.DEPOSIT, method=Payment.Method.MOBILE_MONEY,
                       reference=f'M-Pesa {claim.code}', actor=claim.reviewed_by, receipt=False,
                       confirm_note=(f'{booking.business.business_name} received your KES {claim.amount:,.0f} '
                                     f'commitment fee (M-Pesa {claim.code}), so '))
        log_event(booking, 'mpesa_paid', actor_type=BookingEvent.Actor.OWNER, actor=claim.reviewed_by,
                  note=f'M-Pesa code {claim.code} checked: paid', code=claim.code, via=via)
    return claim


def mark_not_received(claim, *, actor=None, via='dashboard', reason=''):
    """The owner did not find the payment: the booking is not set and the slot is freed."""
    from notifications import services as notify

    from .services import notify_waitlist

    with transaction.atomic():
        claim = _lock(claim)
        if claim.status == CommitmentPayment.Status.REJECTED:
            return claim
        if claim.status == CommitmentPayment.Status.CONFIRMED:
            raise BookingError('This code was already marked as paid.', code='already_decided')
        now = timezone.now()
        claim.status = CommitmentPayment.Status.REJECTED
        claim.reviewed_at = now
        claim.reviewed_by = actor if getattr(actor, 'pk', None) else None
        claim.reviewed_via = via[:20]
        if reason:
            claim.note = (f'{claim.note} {reason}'.strip())[:255]
        claim.save()
        booking = Booking.objects.select_for_update().get(pk=claim.booking_id)
        cancelled = False
        if booking.status == Booking.Status.HELD:
            booking.status = Booking.Status.CANCELLED
            booking.cancelled_at = now
            booking.cancelled_by = BookingEvent.Actor.OWNER
            booking.cancellation_reason = 'Commitment fee not received'
            booking.save()
            cancelled = True
        log_event(booking, 'mpesa_not_received', actor_type=BookingEvent.Actor.OWNER, actor=claim.reviewed_by,
                  from_status=Booking.Status.HELD if cancelled else booking.status, to_status=booking.status,
                  note=f'M-Pesa code {claim.code} checked: not received', code=claim.code, via=via,
                  reason=reason[:200])
        transaction.on_commit(lambda: notify.mpesa_rejected(claim))
        if cancelled:
            transaction.on_commit(lambda b=booking: notify_waitlist(b))
    return claim


def decide(claim, paid, **kwargs):
    if paid:
        kwargs.pop('reason', None)
        return mark_paid(claim, **kwargs)
    return mark_not_received(claim, **kwargs)


def remind_owners(now=None):
    """Alert the owner once more about codes that have waited a while. Returns the count."""
    from notifications import services as notify

    now = now or timezone.now()
    count = 0
    for claim in (awaiting_check().filter(owner_reminded_at__isnull=True, submitted_at__lte=now - REMIND_AFTER)
                  .select_related('booking', 'business')):
        updated = CommitmentPayment.objects.filter(pk=claim.pk, owner_reminded_at__isnull=True).update(
            owner_reminded_at=now)
        if updated:
            notify.mpesa_check(claim, reminder=True)
            count += 1
    return count


def check_settings(policy_data, instance=None):
    """Errors for the booking settings form: a fee needs somewhere to pay it."""
    def value(name):
        if name in policy_data:
            return policy_data[name]
        return getattr(instance, name, None) if instance is not None else None

    errors = {}
    if value('deposit_required'):
        number = re.sub(r'[\s-]', '', str(value('mpesa_number') or ''))
        method = value('mpesa_method') or BookingPolicy.MpesaMethod.TILL
        if not number:
            errors['mpesa_number'] = ['Add the M-Pesa number customers pay the commitment fee to.']
        elif method == BookingPolicy.MpesaMethod.PHONE:
            digits = number.lstrip('+')
            if not digits.isdigit() or not 9 <= len(digits) <= 12:
                errors['mpesa_number'] = ['Enter a valid phone number, e.g. 0712 345 678.']
        elif not number.isdigit() or not 5 <= len(number) <= 7:
            errors['mpesa_number'] = ['Till and Paybill numbers are 5 to 7 digits.']
        if method == BookingPolicy.MpesaMethod.PAYBILL and not str(value('mpesa_account') or '').strip():
            errors['mpesa_account'] = ['Add the account number customers enter for this Paybill.']
    return errors
