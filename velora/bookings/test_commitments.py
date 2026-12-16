"""Commitment fees paid by M-Pesa and checked by the business."""

from datetime import timedelta
from decimal import Decimal

from django.test import override_settings
from django.utils import timezone

from business.models import Service
from notifications.models import Notification

from . import commitments, services
from .models import Booking, BookingEvent, CommitmentPayment, Payment
from .tests import VeloraTestCase, at

SMS = ('SLK4H7R2TQ Confirmed. Ksh500.00 paid to GLOW SALON. on 16/12/26 at 10:15 AM. '
       'New M-PESA balance is Ksh1,250.00.')


class CommitmentTestCase(VeloraTestCase):
    def setUp(self):
        super().setUp()
        self.policy.deposit_required = True
        self.policy.deposit_percentage = Decimal('50')
        self.policy.mpesa_method = 'till'
        self.policy.mpesa_number = '5123456'
        self.policy.mpesa_name = 'GLOW SALON'
        self.policy.save()

    def held(self, hour=10, **kwargs):
        return self.book(at(self.monday, hour), actor_type=BookingEvent.Actor.CUSTOMER, **kwargs)

    def submit(self, booking, text='SLK4H7R2TQ'):
        with self.captureOnCommitCallbacks(execute=True):
            return commitments.submit_code(booking, text)


class CodeParsingTests(CommitmentTestCase):
    def test_codes_are_found_in_typed_codes_and_pasted_messages(self):
        self.assertEqual(commitments.extract_code('slk4h7r2tq'), 'SLK4H7R2TQ')
        self.assertEqual(commitments.extract_code(' SLK4H7R2TQ '), 'SLK4H7R2TQ')
        self.assertEqual(commitments.extract_code(SMS), 'SLK4H7R2TQ')
        self.assertEqual(commitments.extract_amount(SMS), Decimal('500.00'))
        for bad in ('', 'hello', '1234567890', 'SLK4H7', 'CONFIRMEDX', 'SLK4H7R2TQ9'):
            self.assertEqual(commitments.extract_code(bad), '', bad)

    def test_settings_need_somewhere_to_pay(self):
        self.login()
        url = f'/bk/policy/?business={self.business.id}'
        r = self.client.patch(url, {'deposit_required': True, 'mpesa_number': ''}, format='json')
        self.assertEqual(r.status_code, 400)
        self.assertIn('mpesa_number', r.json())
        r = self.client.patch(url, {'mpesa_method': 'paybill', 'mpesa_number': '247247', 'mpesa_account': ''},
                              format='json')
        self.assertIn('mpesa_account', r.json())
        r = self.client.patch(url, {'mpesa_method': 'phone', 'mpesa_number': '0712 345 678'}, format='json')
        self.assertEqual(r.status_code, 200, r.json())
        r = self.client.patch(url, {'deposit_required': False, 'mpesa_number': ''}, format='json')
        self.assertEqual(r.status_code, 200)


class FeeRulesTests(CommitmentTestCase):
    def test_every_service_or_only_chosen_ones(self):
        self.assertEqual(services.deposit_for(self.service, self.policy), Decimal('500.00'))
        self.service.deposit_amount = Decimal('300')
        self.assertEqual(services.deposit_for(self.service, self.policy), Decimal('300.00'))
        self.policy.deposit_scope = 'selected'
        self.assertEqual(services.deposit_for(self.service, self.policy), Decimal('300.00'))
        other = Service(business=self.business, service_name='Wash', price=Decimal('400'), duration_minutes=30)
        self.assertEqual(services.deposit_for(other, self.policy), Decimal('0'))

    def test_customer_bookings_are_held_owner_bookings_are_not(self):
        held = self.held()
        self.assertEqual(held.status, 'held')
        self.assertEqual(held.deposit_amount, Decimal('500.00'))
        self.assertIsNotNone(held.hold_expires_at)
        owner = self.book(at(self.monday, 13), actor_type=BookingEvent.Actor.OWNER, channel='phone')
        self.assertEqual(owner.status, 'confirmed')
        chat = self.held(hour=15, channel='whatsapp')
        self.assertEqual(chat.status, 'held')

    def test_held_booking_message_says_how_to_pay(self):
        booking = self.held()
        n = Notification.objects.filter(booking=booking, event='booking_created', recipient_type='customer').first()
        self.assertIn('Buy Goods. Till number 5123456 (GLOW SALON), amount KES 500', n.body)
        self.assertIn('M-Pesa code', n.body)


class SubmitAndCheckTests(CommitmentTestCase):
    def test_paid_confirms_the_booking(self):
        booking = self.held()
        claim = self.submit(booking, SMS)
        booking.refresh_from_db()
        self.assertEqual(claim.code, 'SLK4H7R2TQ')
        self.assertEqual(claim.amount_in_message, Decimal('500.00'))
        self.assertEqual(booking.status, 'held')
        self.assertIsNone(booking.hold_expires_at)  # waits for the owner, not the clock
        owner_alert = Notification.objects.get(booking=booking, event='mpesa_check', channel='email')
        self.assertEqual(owner_alert.to_address, 'glow@example.com')
        self.assertIn('SLK4H7R2TQ', owner_alert.body)
        self.assertTrue(Notification.objects.filter(booking=booking, event='mpesa_submitted').exists())
        # The hold expiry job leaves it alone.
        self.assertEqual(services.expire_holds(timezone.now() + timedelta(days=1)), 0)

        with self.captureOnCommitCallbacks(execute=True):
            commitments.mark_paid(claim, actor=self.owner)
        booking.refresh_from_db()
        claim.refresh_from_db()
        self.assertEqual(booking.status, 'confirmed')
        self.assertEqual(claim.status, 'confirmed')
        self.assertEqual(claim.reviewed_by, self.owner)
        payment = Payment.objects.get(booking=booking)
        self.assertEqual((payment.kind, payment.amount, payment.reference), ('deposit', Decimal('500.00'),
                                                                           'M-Pesa SLK4H7R2TQ'))
        confirmed = Notification.objects.get(booking=booking, event='booking_confirmed', recipient_type='customer',
                                             channel='email')
        self.assertIn('received your KES 500 commitment fee (M-Pesa SLK4H7R2TQ)', confirmed.body)

    def test_not_received_frees_the_slot(self):
        booking = self.held()
        claim = self.submit(booking)
        with self.captureOnCommitCallbacks(execute=True):
            commitments.mark_not_received(claim, actor=self.owner)
        booking.refresh_from_db()
        self.assertEqual(booking.status, 'cancelled')
        self.assertEqual(booking.cancellation_reason, 'Commitment fee not received')
        n = Notification.objects.get(booking=booking, event='mpesa_rejected', recipient_type='customer',
                                     channel='email')
        self.assertIn('could not find a payment of KES 500', n.body)
        # The slot is free again.
        again = self.held()
        self.assertEqual(again.status, 'held')

    def test_codes_are_checked(self):
        booking = self.held()
        with self.assertRaises(services.BookingError) as ctx:
            self.submit(booking, 'not a code')
        self.assertEqual(ctx.exception.code, 'invalid_code')
        self.submit(booking)
        # Same code twice on the same booking is fine (double tap); another code is not.
        self.submit(booking)
        with self.assertRaises(services.BookingError) as ctx:
            self.submit(booking, 'TLK4H7R2TQ')
        self.assertEqual(ctx.exception.code, 'already_sent')
        # Another booking cannot reuse the code, and the attempt is noted for the Velora team.
        other = self.held(hour=14)
        with self.assertRaises(services.BookingError) as ctx:
            self.submit(other)
        self.assertEqual(ctx.exception.code, 'code_used')
        self.assertTrue(BookingEvent.objects.filter(booking=other, action='mpesa_code_reused').exists())

    def test_expired_hold_refuses_a_code(self):
        booking = self.held()
        Booking.objects.filter(pk=booking.pk).update(hold_expires_at=timezone.now() - timedelta(minutes=1))
        booking.refresh_from_db()
        with self.assertRaises(services.BookingError) as ctx:
            self.submit(booking)
        self.assertEqual(ctx.exception.code, 'expired')

    def test_short_payment_is_noted_for_the_owner(self):
        booking = self.held()
        claim = self.submit(booking, SMS.replace('Ksh500.00', 'Ksh50.00'))
        self.assertIn('shows KES 50', claim.note)

    def test_owner_is_reminded_once(self):
        booking = self.held()
        claim = self.submit(booking)
        CommitmentPayment.objects.filter(pk=claim.pk).update(submitted_at=timezone.now() - timedelta(minutes=25))
        self.assertEqual(commitments.remind_owners(), 1)
        self.assertEqual(commitments.remind_owners(), 0)
        self.assertEqual(Notification.objects.filter(booking=booking, event='mpesa_check',
                                                     channel='email').count(), 2)


class ApiTests(CommitmentTestCase):
    def test_public_page_shows_the_fee_and_takes_the_code(self):
        r = self.client.get(f'/bk/public/{self.business.slug}/')
        body = r.json()
        self.assertEqual(body['policy']['mpesa']['number'], '5123456')
        self.assertEqual(body['services'][0]['commitment_fee'], '500.00')

        booking = self.held()
        url = f'/bk/public/manage/{booking.manage_token}/'
        r = self.client.get(url)
        self.assertEqual(r.json()['mpesa']['method'], 'till')
        self.assertIsNone(r.json()['commitment'])
        r = self.client.post(url + 'mpesa/', {'code': 'bad'}, format='json')
        self.assertEqual(r.status_code, 400)
        self.assertEqual(r.json()['code'], 'invalid_code')
        r = self.client.post(url + 'mpesa/', {'code': SMS}, format='json')
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()['commitment']['code'], 'SLK4H7R2TQ')
        self.assertEqual(r.json()['commitment']['status'], 'submitted')
        self.assertNotIn('message', r.json()['commitment'])

    def test_owner_lists_and_decides(self):
        booking = self.held()
        claim = self.submit(booking)
        self.login()
        r = self.client.get('/bk/commitments/', {'business': self.business.id, 'status': 'submitted'})
        self.assertEqual(r.json()['waiting'], 1)
        self.assertEqual(r.json()['results'][0]['booking']['customer_name'], 'Jane Doe')
        r = self.client.get(f'/bk/bookings/{booking.id}/', {'business': self.business.id})
        self.assertEqual(r.json()['commitment']['code'], 'SLK4H7R2TQ')

        # Another owner cannot answer it.
        self.login(self.other)
        r = self.client.post(f'/bk/commitments/{claim.id}/decide/', {'paid': True}, format='json')
        self.assertEqual(r.status_code, 404)

        self.login()
        r = self.client.post(f'/bk/commitments/{claim.id}/decide/', {'paid': 'yes'}, format='json')
        self.assertEqual(r.status_code, 400)
        r = self.client.post(f'/bk/commitments/{claim.id}/decide/', {'paid': True}, format='json')
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()['status'], 'confirmed')
        booking.refresh_from_db()
        self.assertEqual(booking.status, 'confirmed')
        r = self.client.post(f'/bk/commitments/{claim.id}/decide/', {'paid': False}, format='json')
        self.assertEqual(r.json()['code'], 'already_decided')

    @override_settings()
    def test_admin_sees_fees_and_flags(self):
        from ops.flags import red_flags

        booking = self.held()
        claim = self.submit(booking)
        CommitmentPayment.objects.filter(pk=claim.pk).update(submitted_at=timezone.now() - timedelta(hours=3))
        other = self.held(hour=14)
        with self.assertRaises(services.BookingError):
            self.submit(other)
        keys = {f['key'] for f in red_flags()}
        self.assertIn('commitments.slow', keys)
        self.assertIn('commitments.reused', keys)

        self.owner.is_staff = True
        self.owner.save()
        self.login()
        r = self.client.get('/ops/admin/commitment-fees/')
        self.assertEqual(r.status_code, 200)
        body = r.json()
        self.assertEqual(body['summary']['waiting'], 1)
        self.assertEqual(body['summary']['slow'], 1)
        self.assertEqual(body['summary']['reused_codes_30d'], 1)
        self.assertEqual(body['results'][0]['code'], 'SLK4H7R2TQ')
        self.assertEqual(body['reused'][0]['code'], 'SLK4H7R2TQ')
        r = self.client.get('/ops/admin/commitment-fees/', {'status': 'slow'})
        self.assertEqual(r.json()['count'], 1)
