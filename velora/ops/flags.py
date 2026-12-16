"""Red flags: things on the platform that need someone from the Velora team to look.

Each check returns zero or one flag. Flags are worked out from live data, so a flag goes
away by itself once the problem behind it is fixed.
"""

from datetime import timedelta

from django.contrib.auth import get_user_model
from django.db.models import Count, Q
from django.utils import timezone

SEVERITY_ORDER = {'critical': 0, 'warning': 1, 'info': 2}


def _n(count, one, many):
    """'1 message', '4 messages'."""
    return f'{count} {one if count == 1 else many}'



def _flag(key, severity, title, detail, count, link, items=()):
    return {
        'key': key, 'severity': severity, 'title': title, 'detail': detail, 'count': count,
        'link': link, 'items': list(items)[:6],
    }


def _payments(now):
    from billing.models import MpesaPayment

    out = []
    paid_not_applied = MpesaPayment.objects.filter(
        status=MpesaPayment.Status.PAID, applied=False, updated_at__lt=now - timedelta(minutes=10))
    n = paid_not_applied.count()
    if n:
        out.append(_flag(
            'payments.paid_not_applied', 'critical', 'Paid, but the plan was not updated',
            'M-Pesa says these owners paid, but their plan did not move forward. Check and extend them by hand.',
            n, '/admin/payments?status=paid',
            [f'KES {p.amount} {p.plan} · {p.phone} · {p.receipt_number or "no receipt"}' for p in paid_not_applied[:6]]))
    failed = MpesaPayment.objects.filter(
        status__in=[MpesaPayment.Status.FAILED, MpesaPayment.Status.CANCELLED, MpesaPayment.Status.EXPIRED],
        created_at__gte=now - timedelta(days=7))
    n = failed.count()
    if n:
        out.append(_flag(
            'payments.failed', 'warning' if n < 10 else 'critical', f'{_n(n, "M-Pesa payment", "M-Pesa payments")} did not go through this week',
            'Owners tried to pay and it failed, was cancelled or timed out. A call can save the sale.',
            n, '/admin/payments?status=failed',
            [f'{p.get_status_display()} · KES {p.amount} · {p.phone} · {p.result_desc[:60]}' for p in failed[:6]]))
    stuck = MpesaPayment.objects.filter(status=MpesaPayment.Status.PENDING, created_at__lt=now - timedelta(minutes=30))
    n = stuck.count()
    if n:
        out.append(_flag(
            'payments.stuck', 'warning', f'{_n(n, "M-Pesa payment", "M-Pesa payments")} stuck waiting',
            'No answer from M-Pesa after 30 minutes. Is the reconcile job running?',
            n, '/admin/payments?status=pending',
            [f'KES {p.amount} · {p.phone} · since {timezone.localtime(p.created_at):%d %b %H:%M}' for p in stuck[:6]]))
    return out


def _notifications(now):
    from notifications.models import Notification

    out = []
    failed = Notification.objects.filter(status=Notification.Status.FAILED, created_at__gte=now - timedelta(days=7))
    n = failed.count()
    if n:
        by_channel = failed.values('channel').annotate(n=Count('id')).order_by('-n')
        out.append(_flag(
            'notifications.failed', 'critical' if n >= 20 else 'warning', f'{_n(n, "message", "messages")} failed to send this week',
            'Customers or owners did not get these. Most often a wrong number, a WhatsApp template problem or an email bounce.',
            n, '/admin/notifications?status=failed',
            [f'{Notification.Channel(row["channel"]).label}: {row["n"]}' for row in by_channel]))
    overdue = Notification.objects.filter(
        status=Notification.Status.QUEUED, scheduled_for__lt=now - timedelta(minutes=30))
    n = overdue.count()
    if n:
        out.append(_flag(
            'notifications.overdue', 'critical', (f'{n} message is late' if n == 1 else f'{n} messages are late'),
            'Queued messages are past their send time. The process_notifications job may have stopped.',
            n, '/admin/notifications?status=queued',
            [f'{x.get_channel_display()} to {x.to_address} · due {timezone.localtime(x.scheduled_for):%d %b %H:%M}'
             for x in overdue[:6]]))
    return out


def _errors(now):
    from .models import ErrorEvent

    out = []
    open_errors = ErrorEvent.objects.filter(status=ErrorEvent.Status.OPEN, level=ErrorEvent.Level.ERROR,
                                            last_seen__gte=now - timedelta(hours=24))
    server = open_errors.filter(source__in=['backend', 'job'])
    n = server.count()
    if n:
        out.append(_flag(
            'errors.server', 'critical', f'{_n(n, "server error", "server errors")} in the last 24 hours',
            'Something crashed on the server while someone used Velora.',
            n, '/admin/errors?source=backend', [f'{e.title[:90]} ×{e.count}' for e in server[:6]]))
    browser = open_errors.filter(source='frontend')
    n = browser.count()
    if n:
        out.append(_flag(
            'errors.browser', 'warning', f'{_n(n, "error", "errors")} in people’s browsers in the last 24 hours',
            'Pages broke or failed to load for someone.',
            n, '/admin/errors?source=frontend', [f'{e.title[:90]} ×{e.count}' for e in browser[:6]]))
    regressed = ErrorEvent.objects.filter(status=ErrorEvent.Status.OPEN, regressed=True)
    n = regressed.count()
    if n:
        out.append(_flag(
            'errors.regressed', 'warning', (f'A fixed error came back' if n == 1 else f'{n} fixed errors came back'),
            'These were marked resolved and happened again.', n, '/admin/errors?regressed=1',
            [e.title[:90] for e in regressed[:6]]))
    return out


def _security(now):
    from .models import ActivityLog

    out = []
    day = now - timedelta(hours=24)
    failed = ActivityLog.objects.filter(action='auth.login_failed', created_at__gte=day)
    by_email = list(failed.values('actor_label').annotate(n=Count('id')).filter(n__gte=5).order_by('-n')[:6])
    by_ip = list(failed.exclude(ip=None).values('ip').annotate(n=Count('id')).filter(n__gte=10).order_by('-n')[:6])
    if by_email or by_ip:
        worst = max([r['n'] for r in by_email + by_ip] or [0])
        out.append(_flag(
            'security.failed_logins', 'critical' if worst >= 20 else 'warning', 'Repeated failed log ins',
            'Someone keeps getting the password wrong. It may be an owner who forgot it, or someone guessing.',
            len(by_email) + len(by_ip), '/admin/activity?action=auth.login_failed',
            [f'{r["actor_label"]}: {r["n"]} tries' for r in by_email] + [f'IP {r["ip"]}: {r["n"]} tries' for r in by_ip]))
    throttled = ActivityLog.objects.filter(action='security.throttled', created_at__gte=day)
    n = throttled.count()
    if n:
        by_ip = throttled.values('ip').annotate(n=Count('id')).order_by('-n')[:6]
        out.append(_flag(
            'security.throttled', 'warning', f'{_n(n, "request", "requests")} blocked for going too fast',
            'Rate limits stopped a client. Usually a script or someone hammering a form.',
            n, '/admin/activity?action=security.throttled', [f'IP {r["ip"]}: {r["n"]}' for r in by_ip]))
    spam = list(ActivityLog.objects.filter(action='booking.booking.created', created_at__gte=day, actor=None)
                .exclude(ip=None).values('ip').annotate(n=Count('id')).filter(n__gte=10).order_by('-n')[:6])
    if spam:
        out.append(_flag(
            'security.booking_spam', 'warning', 'Many online bookings from one address',
            'One IP address made 10 or more bookings today. Could be fake bookings.',
            len(spam), '/admin/activity?action=booking.booking.created',
            [f'IP {r["ip"]}: {r["n"]} bookings' for r in spam]))
    from bookings.models import Booking

    busy_phones = list(
        Booking.objects.filter(created_at__gte=day).exclude(customer__phone_number='')
        .values('customer__phone_number').annotate(n=Count('id'), places=Count('business', distinct=True))
        .filter(n__gte=6).order_by('-n')[:6])
    if busy_phones:
        out.append(_flag(
            'security.busy_phone', 'info', 'One phone number booking a lot',
            'Six or more bookings from the same number today.', len(busy_phones), '/admin/businesses',
            [f'{r["customer__phone_number"]}: {r["n"]} bookings at {r["places"]} businesses' for r in busy_phones]))
    return out


def _onboarding(now):
    from bookings.models import BookingPolicy
    from business.models import Business
    from identity.models import OnboardingProgress

    out = []
    stuck = OnboardingProgress.objects.filter(completed_at=None, updated_at__lt=now - timedelta(hours=48)) \
        .select_related('user', 'business')
    stuck = [p for p in stuck if p.active]
    if stuck:
        out.append(_flag(
            'onboarding.stuck', 'warning', f'{_n(len(stuck), "owner", "owners")} stuck in set up',
            'They started "Set up your business" more than two days ago and have not finished. A friendly call helps.',
            len(stuck), '/admin/users?filter=stuck',
            [f'{p.user.full_name or p.user.email} · step {p.step} of {p.STEPS}'
             f'{" · " + p.business.business_name if p.business else ""}' for p in stuck[:6]]))
    no_hours = Business.objects.filter(created_at__lt=now - timedelta(hours=24), suspended_at=None).exclude(
        pk__in=BookingPolicy.objects.filter(hours_confirmed=True).values('business_id'))
    n = no_hours.count()
    if n:
        out.append(_flag(
            'onboarding.no_hours', 'warning', f'{_n(n, "business", "businesses")} cannot take bookings yet',
            'No opening hours set, so their booking page is closed.', n, '/admin/businesses?filter=no_hours',
            [b.business_name for b in no_hours[:6]]))
    User = get_user_model()
    no_business = User.objects.filter(is_staff=False, is_active=True, date_joined__lt=now - timedelta(days=3)) \
        .annotate(n=Count('business')).filter(n=0)
    n = no_business.count()
    if n:
        out.append(_flag(
            'onboarding.no_business', 'info', f'{_n(n, "sign-up", "sign-ups")} with no business',
            'They made an account more than three days ago and never added a business.',
            n, '/admin/users?filter=no_business', [u.email for u in no_business[:6]]))
    return out


def _billing(now):
    from billing.models import Subscription

    grace = [s for s in Subscription.objects.select_related('owner').filter(paid_until__lt=now) if s.state(now) == 'grace']
    if grace:
        return [_flag(
            'billing.grace', 'info', f'{_n(len(grace), "plan", "plans")} ran out (grace days)',
            'Their plan has ended and they are in the grace days. They lose access soon.',
            len(grace), '/admin/users?filter=grace', [s.owner.email for s in grace[:6]])]
    return []


def _support(now):
    from .models import SupportTicket

    out = []
    open_qs = SupportTicket.objects.filter(status__in=SupportTicket.OPEN_STATUSES)
    waiting = open_qs.filter(last_staff_message_at=None, created_at__lt=now - timedelta(hours=24))
    n = waiting.count()
    if n:
        out.append(_flag(
            'support.unanswered', 'critical', f'{_n(n, "ticket", "tickets")} waiting over a day for a first reply',
            'Owners asked for help and nobody has answered yet.', n, '/admin/tickets?status=open',
            [f'{t.reference} {t.subject}' for t in waiting[:6]]))
    urgent = open_qs.filter(priority=SupportTicket.Priority.URGENT)
    n = urgent.count()
    if n:
        out.append(_flag(
            'support.urgent', 'warning', f'{_n(n, "urgent ticket", "urgent tickets")} open', 'Marked urgent and not resolved yet.',
            n, '/admin/tickets?priority=urgent', [f'{t.reference} {t.subject}' for t in urgent[:6]]))
    return out


def _commitments(now):
    """Commitment fees: owners slow to check M-Pesa codes, reused codes, many "not received"."""
    from bookings.commitments import SLOW_AFTER
    from bookings.models import BookingEvent, CommitmentPayment

    out = []
    slow = (CommitmentPayment.objects.filter(status='submitted', booking__status='held',
                                             submitted_at__lt=now - SLOW_AFTER)
            .select_related('business', 'booking__customer'))
    n = slow.count()
    if n:
        out.append(_flag(
            'commitments.slow', 'warning' if n < 5 else 'critical',
            f'{_n(n, "M-Pesa code", "M-Pesa codes")} waiting over 2 hours for the owner',
            'Customers paid a commitment fee and are waiting. Nudge the owner to tap Paid or Not received.',
            n, '/admin/commitment-fees?status=slow',
            [f'{c.code} · KES {c.amount:,.0f} · {c.business.business_name} · {c.booking.customer.full_name}'
             for c in slow[:6]]))
    reused = BookingEvent.objects.filter(action='mpesa_code_reused', created_at__gte=now - timedelta(days=7))
    n = reused.count()
    if n:
        out.append(_flag(
            'commitments.reused', 'warning' if n < 3 else 'critical',
            f'{_n(n, "attempt", "attempts")} to reuse an M-Pesa code this week',
            'Someone typed a code that was already used. It was refused, but repeat attempts can mean fraud.',
            n, '/admin/commitment-fees',
            [f'{e.data.get("code")} · {e.booking.business.business_name} · {e.booking.customer.full_name}'
             for e in reused.select_related('booking__business', 'booking__customer')[:6]]))
    rows = (CommitmentPayment.objects.filter(submitted_at__gte=now - timedelta(days=30))
            .values('business__business_name')
            .annotate(total=Count('id'), rejected=Count('id', filter=Q(status='rejected')))
            .filter(total__gte=5))
    high = [r for r in rows if r['rejected'] * 2 >= r['total']]
    if high:
        out.append(_flag(
            'commitments.rejections', 'warning', f'{_n(len(high), "business marks", "businesses mark")} most '
            'M-Pesa codes as not received',
            'Half or more of their codes this month were "Not received". Customers may be gaming it, or the '
            'owner may be checking the wrong M-Pesa line.',
            len(high), '/admin/commitment-fees?status=rejected',
            [f'{r["business__business_name"]} · {r["rejected"]} of {r["total"]} not received' for r in high[:6]]))
    return out


CHECKS = [_payments, _commitments, _notifications, _errors, _security, _onboarding, _billing, _support]


def red_flags(now=None):
    now = now or timezone.now()
    flags = []
    for check in CHECKS:
        try:
            flags.extend(check(now))
        except Exception:  # noqa: BLE001 - one broken check must not hide the others
            import logging

            logging.getLogger('velora.ops').exception('Red flag check %s failed', check.__name__)
    flags.sort(key=lambda f: (SEVERITY_ORDER.get(f['severity'], 9), -f['count']))
    return flags
