"""APIs for the Velora admin console (staff only), owner support tickets and browser error reports."""

from datetime import timedelta

from django.contrib.auth import get_user_model
from django.contrib.sessions.models import Session
from django.db import transaction
from django.db.models import Count, Max, Q
from django.shortcuts import get_object_or_404
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from rest_framework import status
from rest_framework.authentication import SessionAuthentication
from rest_framework.exceptions import PermissionDenied, ValidationError
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response
from rest_framework.throttling import ScopedRateThrottle
from rest_framework.views import APIView

from . import audit, errors, support
from business.types import type_label

from .flags import red_flags
from .models import ActivityLog, ErrorEvent, ErrorOccurrence, SupportTicket, TicketMessage
from .permissions import IsVeloraStaff
from .stats import platform_stats

User = get_user_model()


def _page(request, qs, serialize, default=50, maximum=200):
    try:
        limit = max(1, min(int(request.query_params.get('limit', default)), maximum))
        offset = max(0, int(request.query_params.get('offset', 0)))
    except ValueError:
        raise ValidationError({'limit': ['Must be a number.']})
    total = qs.count()
    rows = [serialize(x) for x in qs[offset:offset + limit]]
    return {'count': total, 'results': rows, 'next_offset': offset + limit if offset + limit < total else None}


def _who(user):
    if user is None:
        return None
    return {'id': user.pk, 'name': user.full_name or user.email, 'email': user.email}


def _biz(b):
    return {'id': b.pk, 'name': b.business_name, 'slug': b.slug} if b else None


class StaffView(APIView):
    permission_classes = [IsVeloraStaff]


# ------------------------------------------------------------------
# Browser error reports (anyone: guests hit errors too)
# ------------------------------------------------------------------

class _NoCsrfSession(SessionAuthentication):
    """Know who sent the report, without asking for a CSRF token (the report changes nothing of theirs)."""

    def enforce_csrf(self, request):
        return None


class ErrorReportView(APIView):
    authentication_classes = [_NoCsrfSession]
    permission_classes = [AllowAny]
    throttle_classes = [ScopedRateThrottle]
    throttle_scope = 'error_report'

    def post(self, request):
        data = request.data if isinstance(request.data, dict) else {}
        message = str(data.get('message') or '')[:2000]
        kind = str(data.get('kind') or 'error')[:40]
        if not message:
            return Response(status=status.HTTP_204_NO_CONTENT)
        name = str(data.get('name') or 'Error')[:80]
        stack = str(data.get('stack') or '')[:20000]
        page = str(data.get('url') or '')[:500]
        route = str(data.get('route') or '')[:200]
        # Group by the first line of the stack that is ours (or the page), not by ids in the message.
        top = next((line.strip() for line in stack.splitlines()[1:4] if line.strip()), '')
        level = 'warning' if kind in ('api', 'network') else 'error'
        title = f'{name}: {message}' if kind not in ('api', 'network') else message
        biz = data.get('business')
        business = None
        if str(biz or '').isdigit():
            from business.models import Business

            business = Business.objects.filter(pk=int(biz)).first()
        errors.record(
            source='frontend', level=level, title=title[:255], message=message, culprit=route or page[:255],
            stack=stack, request=request, url=page, method='', release=str(data.get('release') or ''),
            status_code=data.get('status') if isinstance(data.get('status'), int) else None,
            extra={k: data.get(k) for k in ('kind', 'component', 'api', 'viewport') if data.get(k)},
            business=business, key=('frontend', kind, name, errors.normalise(message)[:200], top or route),
        )
        return Response(status=status.HTTP_204_NO_CONTENT)


# ------------------------------------------------------------------
# Overview, red flags, analytics
# ------------------------------------------------------------------

def _error_row(e):
    return {
        'id': e.pk, 'source': e.source, 'source_label': e.get_source_display(), 'level': e.level,
        'title': e.title, 'culprit': e.culprit, 'count': e.count, 'status': e.status, 'regressed': e.regressed,
        'first_seen': e.first_seen, 'last_seen': e.last_seen,
        'users': getattr(e, 'users', None),
    }


def _activity_row(a):
    return {
        'id': a.pk, 'created_at': a.created_at, 'actor': _who(a.actor), 'actor_label': a.actor_label,
        'category': a.category, 'action': a.action, 'summary': a.summary, 'level': a.level,
        'business': {'id': a.business_id, 'name': a.business_label} if a.business_id or a.business_label else None,
        'target_type': a.target_type, 'target_id': a.target_id, 'changes': a.changes,
        'ip': a.ip, 'user_agent': a.user_agent, 'path': a.path,
    }


def _ticket_row(t):
    return {
        'id': t.pk, 'reference': t.reference, 'subject': t.subject, 'category': t.category,
        'category_label': t.get_category_display(), 'status': t.status, 'status_label': t.get_status_display(),
        'priority': t.priority, 'owner': _who(t.owner), 'business': _biz(t.business),
        'assigned_to': _who(t.assigned_to), 'created_at': t.created_at, 'updated_at': t.updated_at,
        'last_owner_message_at': t.last_owner_message_at, 'last_staff_message_at': t.last_staff_message_at,
        'unread': bool(t.last_owner_message_at and (not t.staff_read_at or t.staff_read_at < t.last_owner_message_at)),
        'messages': getattr(t, 'n_messages', None),
    }


class OverviewView(StaffView):
    def get(self, request):
        stats = platform_stats(days=30)
        flags = red_flags()
        return Response({
            'stats': stats,
            'flags': flags,
            'errors': [_error_row(e) for e in ErrorEvent.objects.filter(status='open')[:6]],
            'tickets': [_ticket_row(t) for t in SupportTicket.objects.filter(status__in=SupportTicket.OPEN_STATUSES)
                        .select_related('owner', 'business', 'assigned_to')[:6]],
            'activity': [_activity_row(a) for a in ActivityLog.objects.select_related('actor')[:10]],
            'me': _who(request.user) | {'superuser': request.user.is_superuser},
        })


class FlagsView(StaffView):
    def get(self, request):
        return Response({'flags': red_flags()})


class StatsView(StaffView):
    def get(self, request):
        try:
            days = max(7, min(int(request.query_params.get('days', 30)), 365))
        except ValueError:
            days = 30
        return Response(platform_stats(days=days))


# ------------------------------------------------------------------
# Errors
# ------------------------------------------------------------------

class ErrorListView(StaffView):
    def get(self, request):
        p = request.query_params
        qs = ErrorEvent.objects.annotate(users=Count('occurrences__user', distinct=True))
        state = p.get('status', 'open')
        if state != 'all':
            qs = qs.filter(status=state)
        if p.get('source'):
            sources = ['backend', 'job'] if p['source'] == 'backend' else [p['source']]
            qs = qs.filter(source__in=sources)
        if p.get('level'):
            qs = qs.filter(level=p['level'])
        if p.get('regressed'):
            qs = qs.filter(regressed=True)
        if p.get('q'):
            qs = qs.filter(Q(title__icontains=p['q']) | Q(culprit__icontains=p['q']) | Q(message__icontains=p['q']))
        data = _page(request, qs, _error_row)
        data['counts'] = dict(ErrorEvent.objects.values_list('status').annotate(n=Count('id')).values_list('status', 'n'))
        return Response(data)


class ErrorDetailView(StaffView):
    def get(self, request, pk):
        e = get_object_or_404(ErrorEvent.objects.annotate(users=Count('occurrences__user', distinct=True)), pk=pk)
        row = _error_row(e) | {'message': e.message, 'stack': e.stack, 'note': e.note,
                               'resolved_by': _who(e.resolved_by), 'resolved_at': e.resolved_at}
        row['occurrences'] = [{
            'id': o.pk, 'created_at': o.created_at, 'user': _who(o.user), 'business': _biz(o.business),
            'url': o.url, 'method': o.method, 'status_code': o.status_code, 'message': o.message, 'ip': o.ip,
            'user_agent': o.user_agent, 'release': o.release, 'context': o.context,
        } for o in e.occurrences.select_related('user', 'business')[:50]]
        return Response(row)

    def patch(self, request, pk):
        e = get_object_or_404(ErrorEvent, pk=pk)
        new = request.data.get('status')
        if new is not None:
            if new not in ErrorEvent.Status.values:
                raise ValidationError({'status': ['Unknown status.']})
            e.status = new
            e.regressed = False if new != 'open' else e.regressed
            e.resolved_at = timezone.now() if new == 'resolved' else None
            e.resolved_by = request.user if new in ('resolved', 'ignored') else None
        if 'note' in request.data:
            e.note = str(request.data.get('note') or '')[:4000]
        e.save()
        audit.log('admin.error_updated', f'Marked error #{e.pk} {e.status}: {e.title[:120]}', category='admin',
                  target=e)
        return self.get(request, pk)


class ErrorBulkView(StaffView):
    def post(self, request):
        ids = [int(i) for i in request.data.get('ids', []) if str(i).isdigit()]
        new = request.data.get('status')
        if new not in ErrorEvent.Status.values or not ids:
            raise ValidationError({'detail': 'Pick errors and a status.'})
        n = ErrorEvent.objects.filter(pk__in=ids).update(
            status=new, regressed=False, resolved_at=timezone.now() if new == 'resolved' else None,
            resolved_by=request.user if new != 'open' else None)
        audit.log('admin.errors_bulk', f'Marked {n} errors {new}', category='admin')
        return Response({'updated': n})


# ------------------------------------------------------------------
# Activity log
# ------------------------------------------------------------------

class ActivityView(StaffView):
    def get(self, request):
        p = request.query_params
        qs = ActivityLog.objects.select_related('actor')
        for key in ('category', 'level'):
            if p.get(key):
                qs = qs.filter(**{key: p[key]})
        if p.get('action'):
            qs = qs.filter(action__startswith=p['action'])
        if p.get('business'):
            qs = qs.filter(business_id=p['business'])
        if p.get('user'):
            qs = qs.filter(Q(actor_id=p['user']) | Q(target_type='identity.firstuser', target_id=p['user']))
        if p.get('ip'):
            qs = qs.filter(ip=p['ip'])
        if p.get('target_type') and p.get('target_id'):
            qs = qs.filter(target_type=p['target_type'], target_id=p['target_id'])
        if p.get('since'):
            since = parse_datetime(p['since'])
            if since:
                qs = qs.filter(created_at__gte=since)
        if p.get('q'):
            q = p['q']
            qs = qs.filter(Q(summary__icontains=q) | Q(actor_label__icontains=q) | Q(business_label__icontains=q)
                           | Q(ip__icontains=q) | Q(action__icontains=q))
        data = _page(request, qs, _activity_row)
        data['categories'] = sorted(set(ActivityLog.objects.values_list('category', flat=True).distinct()))
        return Response(data)


# ------------------------------------------------------------------
# Businesses
# ------------------------------------------------------------------

def _business_row(b, now):
    return {
        'id': b.pk, 'name': b.business_name, 'slug': b.slug, 'category': b.business_category,
        'category_label': b.get_business_category_display(),
        'business_type': b.business_type, 'type_label': type_label(b), 'owner': _who(b.business_owner),
        'email': b.business_email, 'whatsapp': b.whatsapp_number, 'created_at': b.created_at,
        'suspended_at': b.suspended_at, 'suspended_reason': b.suspended_reason,
        'bookings': getattr(b, 'n_bookings', None), 'bookings_30d': getattr(b, 'n_recent', None),
        'last_booking_at': getattr(b, 'last_booking', None),
        'hours_confirmed': bool(getattr(getattr(b, 'booking_policy', None), 'hours_confirmed', False)),
        'logo': b.business_logo.url if b.business_logo else '',
    }


class BusinessListView(StaffView):
    def get(self, request):
        from bookings.models import BookingPolicy
        from business.models import Business

        now = timezone.now()
        p = request.query_params
        qs = Business.objects.select_related('business_owner', 'booking_policy').annotate(
            n_bookings=Count('bookings', distinct=True),
            n_recent=Count('bookings', filter=Q(bookings__created_at__gte=now - timedelta(days=30)), distinct=True),
            last_booking=Max('bookings__created_at'),
        ).order_by('-created_at')
        if p.get('q'):
            q = p['q']
            qs = qs.filter(Q(business_name__icontains=q) | Q(slug__icontains=q) | Q(business_email__icontains=q)
                           | Q(business_owner__email__icontains=q) | Q(whatsapp_number__icontains=q))
        f = p.get('filter')
        if f == 'suspended':
            qs = qs.exclude(suspended_at=None)
        elif f == 'no_hours':
            qs = qs.exclude(pk__in=BookingPolicy.objects.filter(hours_confirmed=True).values('business_id'))
        elif f == 'no_bookings':
            qs = qs.filter(n_bookings=0)
        if p.get('category'):
            qs = qs.filter(business_category=p['category'])
        return Response(_page(request, qs, lambda b: _business_row(b, now)))


class BusinessDetailView(StaffView):
    def get(self, request, pk):
        from billing.services import billing_summary
        from bookings.models import Booking
        from business.models import Business
        from notifications.models import Notification

        now = timezone.now()
        b = get_object_or_404(Business.objects.select_related('business_owner', 'booking_policy'), pk=pk)
        bookings = Booking.objects.filter(business=b)
        row = _business_row(b, now) | {
            'description': b.business_description,
            'services': b.services.count(),
            'staff': b.business_staff.count(),
            'customers': b.customers.count(),
            'bookings': bookings.count(),
            'bookings_by_status': dict(bookings.values_list('status').annotate(n=Count('id')).values_list('status', 'n')),
            'upcoming': bookings.filter(start__gte=now, status__in=Booking.ACTIVE_STATUSES).count(),
            'messages': dict(Notification.objects.filter(business=b).values_list('status').annotate(n=Count('id'))
                             .values_list('status', 'n')),
            'plan': billing_summary(b.business_owner),
            'recent_bookings': [{
                'id': x.pk, 'customer': x.customer.full_name, 'service': x.service.service_name, 'start': x.start,
                'status': x.status, 'channel': x.channel, 'created_at': x.created_at,
            } for x in bookings.select_related('customer', 'service').order_by('-created_at')[:10]],
            'activity': [_activity_row(a) for a in ActivityLog.objects.filter(business=b).select_related('actor')[:25]],
            'tickets': [_ticket_row(t) for t in b.support_tickets.select_related('owner', 'assigned_to')[:10]],
            'errors': [_error_row(e) for e in ErrorEvent.objects.filter(occurrences__business=b).distinct()[:10]],
        }
        return Response(row)


class BusinessSuspendView(StaffView):
    def post(self, request, pk):
        from business.models import Business

        b = get_object_or_404(Business, pk=pk)
        if request.data.get('suspend', True) in (False, 'false', 0, '0'):
            b.suspended_at, b.suspended_reason = None, ''
            b.save(update_fields=['suspended_at', 'suspended_reason'])
            audit.log('admin.business_resumed', f'Turned the booking page of {b.business_name} back on',
                      category='admin', business=b, target=b, level='warning')
        else:
            reason = str(request.data.get('reason') or '').strip()[:255]
            if not reason:
                raise ValidationError({'reason': ['Say why, so the team knows later.']})
            b.suspended_at, b.suspended_reason = timezone.now(), reason
            b.save(update_fields=['suspended_at', 'suspended_reason'])
            audit.log('admin.business_paused', f'Paused the booking page of {b.business_name}: {reason}',
                      category='admin', business=b, target=b, level='critical')
        return Response({'suspended_at': b.suspended_at, 'suspended_reason': b.suspended_reason})


# ------------------------------------------------------------------
# Users (owners and the team)
# ------------------------------------------------------------------

def _user_row(u, now):
    try:
        sub = u.subscription
    except Exception:  # noqa: BLE001
        sub = None
    try:
        progress = u.onboarding_progress
    except Exception:  # noqa: BLE001
        progress = None
    return {
        'id': u.pk, 'name': u.full_name, 'email': u.email, 'phone': u.phone_number,
        'is_active': u.is_active, 'is_staff': u.is_staff, 'is_superuser': u.is_superuser,
        'date_joined': u.date_joined, 'last_login': u.last_login,
        'businesses': getattr(u, 'n_businesses', None),
        'plan': sub.plan if sub else None, 'plan_state': sub.state(now) if sub else 'none',
        'early_access': bool(sub and sub.on_early_access(now)),
        'early_access_until': sub.early_access_until if sub and sub.on_early_access(now) else None,
        'onboarding_step': progress.step if progress and progress.active else None,
    }


def _users_qs():
    return User.objects.select_related('subscription', 'onboarding_progress').annotate(
        n_businesses=Count('business', distinct=True))


class UserListView(StaffView):
    def get(self, request):
        now = timezone.now()
        p = request.query_params
        qs = _users_qs().order_by('-date_joined')
        if p.get('q'):
            q = p['q']
            qs = qs.filter(Q(email__icontains=q) | Q(full_name__icontains=q) | Q(phone_number__icontains=q))
        f = p.get('filter')
        if f == 'staff':
            qs = qs.filter(is_staff=True)
        elif f == 'owners':
            qs = qs.filter(is_staff=False)
        elif f == 'inactive':
            qs = qs.filter(is_active=False)
        elif f == 'no_business':
            qs = qs.filter(n_businesses=0, is_staff=False)
        elif f == 'stuck':
            qs = qs.filter(onboarding_progress__completed_at=None, onboarding_progress__isnull=False)
        elif f == 'early_access':
            qs = qs.filter(subscription__early_access=True)
        elif f == 'grace':
            qs = qs.filter(subscription__paid_until__lt=now)
        rows = _page(request, qs, lambda u: _user_row(u, now))
        if f == 'grace':
            rows['results'] = [r for r in rows['results'] if r['plan_state'] == 'grace']
        return Response(rows)


class UserDetailView(StaffView):
    def get(self, request, pk):
        from billing.models import MpesaPayment
        from billing.services import billing_summary
        from business.models import Business

        now = timezone.now()
        u = get_object_or_404(_users_qs(), pk=pk)
        return Response(_user_row(u, now) | {
            'plan_summary': billing_summary(u),
            'business_list': [_biz(b) | {'suspended_at': b.suspended_at, 'created_at': b.created_at}
                              for b in Business.objects.filter(business_owner=u)],
            'payments': [{
                'id': x.pk, 'amount': x.amount, 'plan': x.plan, 'status': x.status, 'phone': x.phone,
                'receipt': x.receipt_number, 'result': x.result_desc, 'created_at': x.created_at,
            } for x in MpesaPayment.objects.filter(owner=u)[:15]],
            'activity': [_activity_row(a) for a in ActivityLog.objects.filter(
                Q(actor=u) | Q(target_type='identity.firstuser', target_id=str(u.pk))).select_related('actor')[:30]],
            'tickets': [_ticket_row(t) for t in u.support_tickets.select_related('owner', 'business', 'assigned_to')[:10]],
            'errors': [_error_row(e) for e in ErrorEvent.objects.filter(occurrences__user=u).distinct()[:10]],
        })


def _end_sessions(user):
    for s in Session.objects.filter(expire_date__gt=timezone.now()).iterator():
        try:
            if str(s.get_decoded().get('_auth_user_id')) == str(user.pk):
                s.delete()
        except Exception:  # noqa: BLE001
            continue


class UserActionView(StaffView):
    """Deactivate or reactivate an account, give or end early access, make someone Velora staff."""

    def post(self, request, pk):
        from billing.services import end_early_access, grant_early_access

        u = get_object_or_404(User, pk=pk)
        action = request.data.get('action')
        if u.pk == request.user.pk and action in ('deactivate', 'remove_staff'):
            raise ValidationError({'detail': 'You cannot do that to your own account.'})
        if u.is_superuser and not request.user.is_superuser and action in ('deactivate', 'remove_staff'):
            raise PermissionDenied('Only a superuser can change another superuser.')
        if action == 'deactivate':
            reason = str(request.data.get('reason') or '').strip()[:255]
            if not reason:
                raise ValidationError({'reason': ['Say why, so the team knows later.']})
            u.is_active = False
            u.save(update_fields=['is_active'])
            _end_sessions(u)
            audit.log('admin.user_deactivated', f'Deactivated {u.email}: {reason}', category='admin', target=u,
                      level='critical')
        elif action == 'activate':
            u.is_active = True
            u.save(update_fields=['is_active'])
            audit.log('admin.user_activated', f'Reactivated {u.email}', category='admin', target=u, level='warning')
        elif action == 'grant_early_access':
            until = request.data.get('until')
            until_dt = None
            if until:
                until_dt = parse_datetime(str(until)) or parse_datetime(f'{until}T23:59:59')
                if until_dt is None:
                    raise ValidationError({'until': ['Use a date like 2027-03-31.']})
                if timezone.is_naive(until_dt):
                    until_dt = timezone.make_aware(until_dt)
            grant_early_access(u, until=until_dt)
            audit.log('admin.early_access_granted',
                      f'Gave {u.email} early access {"until " + until_dt.date().isoformat() if until_dt else "with no end date"}',
                      category='admin', target=u)
        elif action == 'end_early_access':
            end_early_access(u)
            audit.log('admin.early_access_ended', f'Ended early access for {u.email}', category='admin', target=u,
                      level='warning')
        elif action in ('make_staff', 'remove_staff'):
            if not request.user.is_superuser:
                raise PermissionDenied('Only a superuser can add or remove Velora team members.')
            u.is_staff = action == 'make_staff'
            u.save(update_fields=['is_staff'])
            audit.log(f'admin.{action}', f'{"Added" if u.is_staff else "Removed"} {u.email} '
                      f'{"to" if u.is_staff else "from"} the Velora team', category='admin', target=u, level='critical')
        elif action == 'end_sessions':
            _end_sessions(u)
            audit.log('admin.sessions_ended', f'Logged {u.email} out everywhere', category='admin', target=u,
                      level='warning')
        else:
            raise ValidationError({'action': ['Unknown action.']})
        return UserDetailView().get(request, pk)


# ------------------------------------------------------------------
# Payments and messages
# ------------------------------------------------------------------

class PaymentListView(StaffView):
    def get(self, request):
        from billing.models import MpesaPayment

        p = request.query_params
        qs = MpesaPayment.objects.select_related('owner').order_by('-created_at')
        st = p.get('status')
        if st == 'failed':
            qs = qs.filter(status__in=['failed', 'cancelled', 'expired'])
        elif st:
            qs = qs.filter(status=st)
        if p.get('q'):
            q = p['q']
            qs = qs.filter(Q(phone__icontains=q) | Q(receipt_number__icontains=q) | Q(owner__email__icontains=q))
        data = _page(request, qs, lambda x: {
            'id': x.pk, 'owner': _who(x.owner), 'amount': x.amount, 'plan': x.plan, 'status': x.status,
            'status_label': x.get_status_display(), 'phone': x.phone, 'receipt': x.receipt_number,
            'result_code': x.result_code, 'result': x.result_desc, 'applied': x.applied,
            'first_month_offer': x.is_first_month_offer, 'paid_at': x.paid_at, 'created_at': x.created_at,
        })
        data['counts'] = dict(MpesaPayment.objects.values_list('status').annotate(n=Count('id')).values_list('status', 'n'))
        return Response(data)


class CommitmentFeesView(StaffView):
    """Commitment fees paid by M-Pesa across Velora: codes, owners' answers, red flags."""

    def get(self, request):
        from bookings.commitments import SLOW_AFTER
        from django.db.models import Avg, F, Sum

        from bookings.models import BookingEvent, BookingPolicy, CommitmentPayment

        p = request.query_params
        now = timezone.now()
        qs = CommitmentPayment.objects.select_related('business', 'booking__customer', 'booking__service',
                                                      'reviewed_by').order_by('-submitted_at')
        st = p.get('status')
        if st == 'slow':
            qs = qs.filter(status='submitted', booking__status='held', submitted_at__lt=now - SLOW_AFTER)
        elif st:
            qs = qs.filter(status=st)
        if p.get('business'):
            qs = qs.filter(business_id=p['business'])
        if p.get('q'):
            q = p['q']
            qs = qs.filter(Q(code__icontains=q) | Q(business__business_name__icontains=q)
                           | Q(booking__customer__full_name__icontains=q)
                           | Q(booking__customer__phone_number__icontains=q))

        def row(x):
            b = x.booking
            waited = (x.reviewed_at or now) - x.submitted_at
            return {
                'id': x.pk, 'code': x.code, 'amount': x.amount, 'status': x.status,
                'status_label': x.get_status_display(), 'business': _biz(x.business),
                'customer': b.customer.full_name, 'customer_phone': b.customer.phone_number,
                'service': b.service.service_name, 'start': b.start, 'booking_status': b.status,
                'channel': x.channel, 'reviewed_via': x.reviewed_via, 'reviewed_by': _who(x.reviewed_by),
                'note': x.note, 'submitted_at': x.submitted_at, 'reviewed_at': x.reviewed_at,
                'minutes_waited': round(waited.total_seconds() / 60),
            }

        data = _page(request, qs, row)
        all_claims = CommitmentPayment.objects.all()
        month = all_claims.filter(submitted_at__gte=now - timedelta(days=30))
        decided = month.exclude(reviewed_at=None)
        avg = decided.aggregate(v=Avg(F('reviewed_at') - F('submitted_at')))['v']
        data['summary'] = {
            'waiting': all_claims.filter(status='submitted', booking__status='held').count(),
            'slow': all_claims.filter(status='submitted', booking__status='held',
                                      submitted_at__lt=now - SLOW_AFTER).count(),
            'confirmed_30d': month.filter(status='confirmed').count(),
            'rejected_30d': month.filter(status='rejected').count(),
            'confirmed_amount_30d': month.filter(status='confirmed').aggregate(v=Sum('amount'))['v'] or 0,
            'average_minutes_to_answer': round(avg.total_seconds() / 60) if avg else None,
            'reused_codes_30d': BookingEvent.objects.filter(action='mpesa_code_reused',
                                                            created_at__gte=now - timedelta(days=30)).count(),
            'businesses_using': BookingPolicy.objects.filter(deposit_required=True).count(),
        }
        data['reused'] = [
            {'code': e.data.get('code'), 'business': _biz(e.booking.business), 'customer': e.booking.customer.full_name,
             'customer_phone': e.booking.customer.phone_number, 'at': e.created_at,
             'original_business': e.data.get('original_business')}
            for e in BookingEvent.objects.filter(action='mpesa_code_reused')
            .select_related('booking__business', 'booking__customer').order_by('-created_at')[:20]
        ]
        data['by_business'] = [
            {'business': {'id': r['business_id'], 'name': r['business__business_name'],
                          'slug': r['business__slug']},
             'total': r['total'], 'confirmed': r['confirmed'], 'rejected': r['rejected'], 'waiting': r['waiting']}
            for r in month.values('business_id', 'business__business_name', 'business__slug').annotate(
                total=Count('id'), confirmed=Count('id', filter=Q(status='confirmed')),
                rejected=Count('id', filter=Q(status='rejected')),
                waiting=Count('id', filter=Q(status='submitted'))).order_by('-total')[:20]
        ]
        return Response(data)


class NotificationListView(StaffView):
    def get(self, request):
        from notifications.models import Notification

        p = request.query_params
        qs = Notification.objects.select_related('business').order_by('-created_at')
        for key in ('status', 'channel', 'event'):
            if p.get(key):
                qs = qs.filter(**{key: p[key]})
        if p.get('business'):
            qs = qs.filter(business_id=p['business'])
        if p.get('q'):
            q = p['q']
            qs = qs.filter(Q(to_address__icontains=q) | Q(error__icontains=q) | Q(recipient_name__icontains=q)
                           | Q(business__business_name__icontains=q))
        data = _page(request, qs, lambda n: {
            'id': n.pk, 'business': _biz(n.business), 'event': n.event, 'event_label': n.get_event_display(),
            'channel': n.channel, 'recipient_type': n.recipient_type, 'recipient_name': n.recipient_name,
            'to': n.to_address, 'subject': n.subject, 'body': n.body[:600], 'status': n.status,
            'attempts': n.attempts, 'provider': n.provider, 'error': n.error[:600], 'scheduled_for': n.scheduled_for,
            'sent_at': n.sent_at, 'created_at': n.created_at,
        })
        data['counts'] = dict(Notification.objects.filter(created_at__gte=timezone.now() - timedelta(days=30))
                              .values_list('status').annotate(n=Count('id')).values_list('status', 'n'))
        return Response(data)


class NotificationRetryView(StaffView):
    def post(self, request, pk):
        from notifications import services as notify
        from notifications.models import Notification

        n = get_object_or_404(Notification, pk=pk)
        if n.status not in (Notification.Status.FAILED, Notification.Status.QUEUED):
            raise ValidationError({'detail': 'Only failed or waiting messages can be sent again.'})
        n = notify.retry(n)
        audit.log('admin.message_retried', f'Sent message #{n.pk} again ({n.channel} to {n.to_address}): {n.status}',
                  category='admin', business=n.business, target=n)
        return Response({'id': n.pk, 'status': n.status, 'error': n.error})


# ------------------------------------------------------------------
# Early access links (the same links as ``manage.py early_access``)
# ------------------------------------------------------------------

def _invite_row(i):
    return {
        'id': i.pk, 'code': i.code, 'label': i.label, 'expires_at': i.expires_at, 'max_uses': i.max_uses,
        'uses': i.uses, 'access_days': i.access_days, 'revoked': i.revoked, 'problem': i.problem() or '',
        'created_by': _who(i.created_by), 'created_at': i.created_at,
    }


class InviteListView(StaffView):
    def get(self, request):
        from billing.models import EarlyAccessInvite

        return Response({'results': [_invite_row(i) for i in EarlyAccessInvite.objects.select_related('created_by')
                                     .order_by('-created_at')[:200]]})

    def post(self, request):
        from billing.models import EarlyAccessInvite

        label = str(request.data.get('label') or '').strip()[:120]
        if not label:
            raise ValidationError({'label': ['Say who the link is for.']})
        try:
            days_valid = int(request.data.get('valid_days') or 14)
            max_uses = request.data.get('max_uses')
            max_uses = int(max_uses) if max_uses not in (None, '') else None
            access_days = request.data.get('access_days')
            access_days = int(access_days) if access_days not in (None, '') else None
        except (TypeError, ValueError):
            raise ValidationError({'detail': 'Use whole numbers for days and uses.'})
        invite = EarlyAccessInvite.objects.create(
            label=label, expires_at=timezone.now() + timedelta(days=max(1, min(days_valid, 365))),
            max_uses=max_uses, access_days=access_days, created_by=request.user)
        return Response(_invite_row(invite), status=status.HTTP_201_CREATED)


class InviteDetailView(StaffView):
    def patch(self, request, pk):
        from billing.models import EarlyAccessInvite

        invite = get_object_or_404(EarlyAccessInvite, pk=pk)
        if 'revoked' in request.data:
            invite.revoked = bool(request.data['revoked'])
        invite.save()
        return Response(_invite_row(invite))


# ------------------------------------------------------------------
# Support tickets: the team's side
# ------------------------------------------------------------------

def _message_row(m, staff_view):
    return {
        'id': m.pk, 'body': m.body, 'from_staff': m.from_staff, 'internal': m.internal, 'created_at': m.created_at,
        'author': (_who(m.author) if staff_view or not m.from_staff
                   else {'name': (m.author.full_name.split(' ')[0] if m.author and m.author.full_name else 'Velora')
                         + ' · Velora team'}),
    }


def _ticket_detail(t, staff_view):
    msgs = t.messages.select_related('author')
    if not staff_view:
        msgs = msgs.filter(internal=False)
    row = _ticket_row(t) | {
        'context': t.context if staff_view else None,
        'thread': [_message_row(m, staff_view) for m in msgs],
        'categories': SupportTicket.Category.choices,
    }
    if staff_view:
        row['staff'] = [_who(u) for u in User.objects.filter(is_staff=True, is_active=True).order_by('full_name')]
        row['owner_details'] = _user_row(t.owner, timezone.now())
        row['owner_errors'] = [_error_row(e) for e in ErrorEvent.objects.filter(
            occurrences__user=t.owner, last_seen__gte=t.created_at - timedelta(days=3)).distinct()[:8]]
    return row


class AdminTicketListView(StaffView):
    def get(self, request):
        p = request.query_params
        qs = SupportTicket.objects.select_related('owner', 'business', 'assigned_to').annotate(
            n_messages=Count('messages', filter=Q(messages__internal=False)))
        st = p.get('status', 'open')
        if st == 'open':
            qs = qs.filter(status__in=SupportTicket.OPEN_STATUSES)
        elif st != 'all':
            qs = qs.filter(status=st)
        for key in ('category', 'priority'):
            if p.get(key):
                qs = qs.filter(**{key: p[key]})
        if p.get('mine'):
            qs = qs.filter(assigned_to=request.user)
        if p.get('q'):
            q = p['q']
            ref = q.upper().removeprefix('VEL-').lstrip('0')
            cond = Q(subject__icontains=q) | Q(owner__email__icontains=q) | Q(business__business_name__icontains=q)
            if ref.isdigit():
                cond |= Q(pk=int(ref))
            qs = qs.filter(cond)
        data = _page(request, qs, _ticket_row)
        data['counts'] = dict(SupportTicket.objects.values_list('status').annotate(n=Count('id')).values_list('status', 'n'))
        data['categories'] = SupportTicket.Category.choices
        return Response(data)


class AdminTicketDetailView(StaffView):
    def get(self, request, pk):
        t = get_object_or_404(SupportTicket.objects.select_related('owner', 'business', 'assigned_to'), pk=pk)
        SupportTicket.objects.filter(pk=t.pk).update(staff_read_at=timezone.now())
        return Response(_ticket_detail(t, True))

    def patch(self, request, pk):
        t = get_object_or_404(SupportTicket, pk=pk)
        d = request.data
        if 'status' in d:
            if d['status'] not in SupportTicket.Status.values:
                raise ValidationError({'status': ['Unknown status.']})
            t.status = d['status']
            t.resolved_at = timezone.now() if t.status in ('resolved', 'closed') else None
        if 'priority' in d:
            if d['priority'] not in SupportTicket.Priority.values:
                raise ValidationError({'priority': ['Unknown priority.']})
            t.priority = d['priority']
        if 'category' in d:
            if d['category'] not in SupportTicket.Category.values:
                raise ValidationError({'category': ['Unknown category.']})
            t.category = d['category']
        if 'assigned_to' in d:
            t.assigned_to = (get_object_or_404(User, pk=d['assigned_to'], is_staff=True) if d['assigned_to'] else None)
        t.save()
        return self.get(request, pk)


class AdminTicketMessageView(StaffView):
    def post(self, request, pk):
        t = get_object_or_404(SupportTicket.objects.select_related('owner'), pk=pk)
        body = str(request.data.get('body') or '').strip()
        if not body:
            raise ValidationError({'body': ['Write a reply first.']})
        internal = bool(request.data.get('internal'))
        now = timezone.now()
        with transaction.atomic():
            TicketMessage.objects.create(ticket=t, author=request.user, from_staff=True, internal=internal, body=body[:10000])
            if not internal:
                t.last_staff_message_at = now
                if t.status in ('open', 'resolved', 'closed') and not request.data.get('status'):
                    t.status = SupportTicket.Status.WAITING
                if t.assigned_to_id is None:
                    t.assigned_to = request.user
            new_status = request.data.get('status')
            if new_status in SupportTicket.Status.values:
                t.status = new_status
                t.resolved_at = now if new_status in ('resolved', 'closed') else None
            t.staff_read_at = now
            t.save()
        audit.log('support.staff_reply' if not internal else 'support.internal_note',
                  f'{"Replied on" if not internal else "Added a team note to"} {t.reference}', category='support',
                  business=t.business, target=t)
        if not internal:
            support.staff_replied(t, body)
        return AdminTicketDetailView().get(request, pk)


# ------------------------------------------------------------------
# Support tickets: the owner's side
# ------------------------------------------------------------------

class OwnerTicketListView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        qs = SupportTicket.objects.filter(owner=request.user).select_related('business', 'owner', 'assigned_to') \
            .annotate(n_messages=Count('messages', filter=Q(messages__internal=False)))
        rows = []
        for t in qs:
            r = _ticket_row(t)
            r['assigned_to'] = None
            r['unread'] = bool(t.last_staff_message_at and (not t.owner_read_at or t.owner_read_at < t.last_staff_message_at))
            rows.append(r)
        return Response({'results': rows, 'categories': SupportTicket.Category.choices})

    def post(self, request):
        from business.models import Business

        d = request.data
        category = d.get('category')
        subject = str(d.get('subject') or '').strip()
        body = str(d.get('body') or '').strip()
        problems = {}
        if category not in SupportTicket.Category.values:
            problems['category'] = ['Pick what the problem is about.']
        if len(subject) < 4:
            problems['subject'] = ['Give it a short title.']
        if len(body) < 10:
            problems['body'] = ['Tell us a little more, so we can help first time.']
        if problems:
            raise ValidationError(problems)
        business = None
        if str(d.get('business') or '').isdigit():
            business = Business.objects.filter(pk=int(d['business']), business_owner=request.user).first()
        open_count = SupportTicket.objects.filter(owner=request.user, status__in=SupportTicket.OPEN_STATUSES,
                                                  created_at__gte=timezone.now() - timedelta(hours=1)).count()
        if open_count >= 5:
            raise ValidationError({'detail': 'You have opened several tickets in the last hour. We will get to them soon.'})
        ctx = d.get('context') if isinstance(d.get('context'), dict) else {}
        ctx = {k: str(v)[:300] for k, v in list(ctx.items())[:10]}
        now = timezone.now()
        priority = SupportTicket.Priority.HIGH if category in ('payments', 'bug', 'account') else SupportTicket.Priority.NORMAL
        with transaction.atomic():
            t = SupportTicket.objects.create(
                owner=request.user, business=business, category=category, subject=subject[:160], priority=priority,
                context=ctx, last_owner_message_at=now, owner_read_at=now)
            TicketMessage.objects.create(ticket=t, author=request.user, body=body[:10000])
        support.ticket_created(t, body)
        return Response(_ticket_detail(t, False), status=status.HTTP_201_CREATED)


class OwnerTicketDetailView(APIView):
    permission_classes = [IsAuthenticated]

    def _ticket(self, request, pk):
        return get_object_or_404(SupportTicket.objects.select_related('owner', 'business'), pk=pk, owner=request.user)

    def get(self, request, pk):
        t = self._ticket(request, pk)
        SupportTicket.objects.filter(pk=t.pk).update(owner_read_at=timezone.now())
        row = _ticket_detail(t, False)
        row['assigned_to'] = None
        return Response(row)

    def post(self, request, pk):
        """Reply, or mark it solved (``{"status": "resolved"}``) or open it again."""
        t = self._ticket(request, pk)
        body = str(request.data.get('body') or '').strip()
        new_status = request.data.get('status')
        now = timezone.now()
        if not body and new_status not in ('resolved', 'open'):
            raise ValidationError({'body': ['Write a message first.']})
        with transaction.atomic():
            if body:
                TicketMessage.objects.create(ticket=t, author=request.user, body=body[:10000])
                t.last_owner_message_at = now
                if t.status != SupportTicket.Status.IN_PROGRESS:
                    t.status = SupportTicket.Status.OPEN
            if new_status == 'resolved':
                t.status, t.resolved_at = SupportTicket.Status.RESOLVED, now
            elif new_status == 'open' and not body:
                t.status, t.resolved_at = SupportTicket.Status.OPEN, None
            t.owner_read_at = now
            t.save()
        if body:
            support.owner_replied(t, body)
        return self.get(request, pk)


class OwnerUnreadView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        from django.db.models import F

        n = SupportTicket.objects.filter(owner=request.user).exclude(last_staff_message_at=None).filter(
            Q(owner_read_at=None) | Q(owner_read_at__lt=F('last_staff_message_at'))).count()
        return Response({'unread': n})
