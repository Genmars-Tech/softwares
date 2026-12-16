from django.core.management.base import BaseCommand

from bookings.commitments import remind_owners
from bookings.services import expire_holds
from notifications.services import dispatch_due


class Command(BaseCommand):
    help = 'Expire unpaid booking holds, remind owners about M-Pesa codes to check, send every notification that is due. Run it every minute.'

    def handle(self, *args, **options):
        expired = expire_holds()
        reminded = remind_owners()
        sent = dispatch_due(limit=1000)
        self.stdout.write(f'Expired holds: {expired}. M-Pesa check reminders: {reminded}. '
                          f'Notifications attempted: {sent}.')
