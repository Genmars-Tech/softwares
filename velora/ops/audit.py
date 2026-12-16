"""The activity log: who did what in Velora, when, and from where.

Model changes are recorded from signals, so a new screen or API is traced without
remembering to add a call. Sign-ins, sign-outs and failed sign-ins come from Django's
auth signals. ``log()`` records anything else.
"""

import datetime
import decimal
import logging
import uuid

from django.apps import apps
from django.contrib.auth.signals import user_logged_in, user_logged_out, user_login_failed
from django.db.models.fields.files import FieldFile
from django.db.models.signals import post_delete, post_save, pre_save

from . import context

logger = logging.getLogger('velora.ops')

ALWAYS_SKIP = {'password', 'last_login', 'updated_at', 'created_at'}


def _actor(request, explicit=None):
    if explicit is not None:
        return explicit, getattr(explicit, 'email', str(explicit))
    user = context.request_user(request)
    if user is not None:
        return user, user.email
    if request is None:
        return None, 'System'
    if request.path.startswith('/bots/'):
        return None, 'Chat bot'
    if request.path.startswith('/billing/stk/'):
        return None, 'M-Pesa'
    if request.path.startswith(('/bk/public/', '/cu/')):
        return None, 'Customer'
    return None, 'Visitor'


def log(action, summary, *, category=None, level='info', business=None, target=None, target_type='',
        target_id='', changes=None, request=None, actor=None, actor_label=''):
    from .models import ActivityLog

    request = request if request is not None else context.current_request()
    who, label = _actor(request, actor)
    if target is not None:
        target_type = target_type or target._meta.label_lower
        target_id = target_id or str(target.pk)
    try:
        return ActivityLog.objects.create(
            actor=who,
            actor_label=(actor_label or label or '')[:255],
            category=category or action.split('.', 1)[0],
            action=action[:60],
            summary=summary[:500],
            level=level,
            business=business,
            business_label=(getattr(business, 'business_name', '') or '')[:255],
            target_type=target_type[:60],
            target_id=str(target_id)[:64],
            changes=changes or {},
            ip=context.client_ip(request),
            user_agent=context.user_agent(request),
            path=(request.path[:300] if request is not None else ''),
        )
    except Exception:  # noqa: BLE001 - tracing must never break the action it traces
        logger.warning('Could not write activity log entry %s', action, exc_info=True)
        return None


# ------------------------------------------------------------------
# Model changes
# ------------------------------------------------------------------

def _plain(value):
    if isinstance(value, FieldFile):
        return value.name or ''
    if isinstance(value, (datetime.datetime, datetime.date, datetime.time)):
        return value.isoformat()
    if isinstance(value, (decimal.Decimal, uuid.UUID)):
        return str(value)
    if isinstance(value, (list, dict, str, int, float, bool)) or value is None:
        return value
    return str(value)


class Tracked:
    def __init__(self, label, category, noun, *, skip=(), business=None, name=None, only=None, filter=None,
                 level=None):
        self.label = label
        self.category = category
        self.noun = noun
        self.skip = set(skip) | ALWAYS_SKIP
        self.business = business or (lambda obj: getattr(obj, 'business', None))
        self.name = name or (lambda obj: str(obj))
        self.only = only  # fields to watch; None = all
        self.filter = filter  # (instance, created, changes) -> bool
        self.level = level  # (instance, created, changes) -> level

    def fields(self, model):
        out = []
        for f in model._meta.concrete_fields:
            if f.name in self.skip or 'token' in f.name or f.primary_key:
                continue
            if self.only is not None and f.name not in self.only:
                continue
            out.append(f)
        return out


def _booking_name(b):
    from django.utils import timezone

    when = timezone.localtime(b.start).strftime('%d %b %H:%M') if b.start else ''
    service = getattr(getattr(b, 'service', None), 'service_name', '')
    return f'#{b.pk} {getattr(b.customer, "full_name", "")} · {service} · {when}'


def _notification_failed(obj, created, changes):
    return 'status' in changes and changes['status'][1] == 'failed'


def _payment_level(obj, created, changes):
    return 'warning' if obj.status in ('failed', 'cancelled') else 'info'


TRACKED = [
    Tracked('identity.FirstUser', 'account', 'account', business=lambda o: None,
            name=lambda o: f'{o.full_name} ({o.email})'),
    Tracked('business.Business', 'business', 'business', business=lambda o: o,
            skip={'creation_request_id'}, name=lambda o: o.business_name),
    Tracked('business.Service', 'business', 'service', name=lambda o: o.service_name),
    Tracked('business.BusinessStaff', 'team', 'team member', name=lambda o: o.staff_name),
    Tracked('business.WorkPhoto', 'business', 'work photo', only={'caption', 'is_visible'},
            name=lambda o: o.caption or f'photo {o.pk}'),
    Tracked('bookings.BookingPolicy', 'settings', 'booking settings', name=lambda o: o.business.business_name),
    Tracked('bookings.WorkingHours', 'settings', 'opening hours'),
    Tracked('bookings.TimeOff', 'settings', 'time off'),
    Tracked('bookings.Location', 'settings', 'location'),
    Tracked('bookings.Resource', 'settings', 'resource'),
    Tracked('bookings.Customer', 'customers', 'customer', name=lambda o: o.full_name),
    Tracked('bookings.CommitmentPayment', 'booking', 'commitment fee', only={'status'},
            name=lambda o: f'M-Pesa {o.code} KES {o.amount} for {o.business.business_name}'),
    Tracked('bookings.Booking', 'booking', 'booking', skip={'block_start', 'block_end'}, name=_booking_name),
    Tracked('billing.Subscription', 'billing', 'plan', business=lambda o: None,
            name=lambda o: f'{o.owner.email} ({o.plan})'),
    Tracked('billing.MpesaPayment', 'billing', 'M-Pesa payment', business=lambda o: None,
            skip={'last_checked_at', 'merchant_request_id'}, level=_payment_level,
            name=lambda o: f'KES {o.amount} {o.plan} from {o.phone} for {getattr(o.owner, "email", "a deleted account")}'),
    Tracked('billing.EarlyAccessInvite', 'billing', 'early access link', business=lambda o: None,
            name=lambda o: o.label),
    Tracked('bots.BotSettings', 'settings', 'channel settings'),
    Tracked('notifications.Notification', 'notifications', 'message', only={'status'},
            filter=_notification_failed, level=lambda *a: 'warning',
            name=lambda o: f'{o.get_channel_display()} to {o.to_address} ({o.get_event_display()})'),
    Tracked('ops.SupportTicket', 'support', 'support ticket', only={'status', 'priority', 'assigned_to', 'category'},
            name=lambda o: f'{o.reference} {o.subject}'),
]
_BY_MODEL = {}


def _old_values(sender, instance, **kwargs):
    spec = _BY_MODEL.get(sender)
    if spec is None or kwargs.get('raw') or not instance.pk:
        instance._ops_old = None
        return
    fields = [f.attname for f in spec.fields(sender)]
    try:
        instance._ops_old = sender._base_manager.filter(pk=instance.pk).values(*fields).first()
    except Exception:  # noqa: BLE001
        instance._ops_old = None


def _saved(sender, instance, created, **kwargs):
    spec = _BY_MODEL.get(sender)
    if spec is None or kwargs.get('raw'):
        return
    try:
        changes = {}
        old = getattr(instance, '_ops_old', None)
        if not created and old is not None:
            for f in spec.fields(sender):
                before, after = old.get(f.attname), getattr(instance, f.attname)
                if _plain(before) != _plain(after):
                    changes[f.name] = [_plain(before), _plain(after)]
            if not changes:
                return
        if spec.filter is not None and not spec.filter(instance, created, changes):
            return
        name = spec.name(instance)
        if created:
            action, summary = 'created', f'Created {spec.noun} {name}'
        elif sender._meta.label == 'bookings.Booking' and 'status' in changes:
            action = 'status_changed'
            summary = f'Booking {name}: {changes["status"][0]} → {changes["status"][1]}'
        elif sender._meta.label == 'notifications.Notification':
            action = 'failed'
            summary = f'Message failed: {name}. {instance.error[:200]}'
        else:
            action = 'updated'
            summary = f'Changed {spec.noun} {name}: {", ".join(changes)}'
        level = spec.level(instance, created, changes) if spec.level else 'info'
        business = spec.business(instance)
        log(f'{spec.category}.{spec.noun.replace(" ", "_")}.{action}'.replace('-', '_')[:60], summary,
            category=spec.category, level=level, business=business, target=instance, changes=changes)
    except Exception:  # noqa: BLE001
        logger.warning('Activity log failed for %s', sender, exc_info=True)


def _deleted(sender, instance, **kwargs):
    spec = _BY_MODEL.get(sender)
    if spec is None or spec.filter is not None:
        return
    try:
        name = spec.name(instance)
    except Exception:  # noqa: BLE001 - related rows may already be gone
        name = f'#{instance.pk}'
    try:
        business = spec.business(instance)
    except Exception:  # noqa: BLE001
        business = None
    if business is not None and getattr(business, '_state', None) and business is not instance:
        # The business itself may be going away in the same delete.
        business = business if type(business).objects.filter(pk=business.pk).exists() else None
    if business is instance:
        business = None
    log(f'{spec.category}.{spec.noun.replace(" ", "_")}.deleted'[:60], f'Deleted {spec.noun} {name}',
        category=spec.category, level='warning', business=business, target=instance)


# ------------------------------------------------------------------
# Sign-ins
# ------------------------------------------------------------------

def _logged_in(sender, request, user, **kwargs):
    log('auth.login', f'{user.email} logged in', category='auth', request=request, actor=user, target=user)


def _logged_out(sender, request, user, **kwargs):
    if user is not None:
        log('auth.logout', f'{user.email} logged out', category='auth', request=request, actor=user, target=user)


def _login_failed(sender, credentials, request=None, **kwargs):
    email = str(credentials.get('username') or credentials.get('email') or '')[:200]
    log('auth.login_failed', f'Failed log in for {email or "unknown email"}', category='auth', level='warning',
        request=request, actor_label=email or 'Unknown', target_type='identity.firstuser', target_id=email)


def connect():
    for spec in TRACKED:
        try:
            model = apps.get_model(spec.label)
        except LookupError:
            continue
        _BY_MODEL[model] = spec
        uid = f'ops-audit-{spec.label}'
        pre_save.connect(_old_values, sender=model, dispatch_uid=uid + '-pre')
        post_save.connect(_saved, sender=model, dispatch_uid=uid + '-post')
        post_delete.connect(_deleted, sender=model, dispatch_uid=uid + '-del')
    user_logged_in.connect(_logged_in, dispatch_uid='ops-login')
    user_logged_out.connect(_logged_out, dispatch_uid='ops-logout')
    user_login_failed.connect(_login_failed, dispatch_uid='ops-login-failed')
