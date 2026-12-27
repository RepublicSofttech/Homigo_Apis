"""Run every minute via cron / scheduler, or keep it running with --loop 10 (needed for the 1-minute accept limit
to be exact when nobody has the app open):
  - partner acceptance SLA breach -> broadcast to nearest partners (BR-B4 / gap P1)
  - broadcast round timed out -> next batch of partners, or cancel + refund after the last round
  - payment_pending bookings older than 15 min -> cancelled
  - subscriptions past grace -> expired
  - coworker documents expired -> coworker suspended from new jobs (BR-C4)
"""
import time
from datetime import timedelta

from django.core.management.base import BaseCommand
from django.db import close_old_connections
from django.utils import timezone

from apps.bookings.models import Booking
from apps.bookings.services import cancel, expire_due
from apps.core.config_defaults import get_setting
from apps.notifications.services import notify
from apps.partners.models import Coworker
from apps.subscriptions.models import PartnerSubscription


class Command(BaseCommand):
    help = "Process SLA timers, expiries and auto-blocks"

    def add_arguments(self, parser):
        parser.add_argument("--loop", type=int, default=0, metavar="SECONDS", help="keep running, once every SECONDS")

    def handle(self, *args, **opts):
        while opts["loop"] > 0:
            close_old_connections()
            try:
                self.run_once()
            except Exception as e:  # one bad run must not stop the timer
                self.stderr.write(f"process_sla failed: {e}")
            time.sleep(opts["loop"])
        self.run_once()

    def run_once(self):
        now = timezone.now()
        n = expire_due(Booking.objects.all())
        for b in Booking.objects.filter(status="payment_pending", created_at__lt=now - timedelta(minutes=15)):
            cancel(b, None, "system", "Payment not completed", waive_fee=True)
            n += 1
        grace = int(get_setting("subscription_grace_days"))
        expired = PartnerSubscription.objects.filter(status__in=["active", "cancelled"],
                                                     end_date__lt=timezone.localdate() - timedelta(days=grace))
        expired_count = 0
        for sub in expired:
            expired_count += 1
            sub.status = "expired"
            sub.save(update_fields=["status"])
            notify(sub.partner.owner, "subscription_expired", "Subscription expired",
                   "Renew now to keep receiving bookings.")
        today = timezone.localdate()
        for c in Coworker.objects.filter(status="active", documents__expiry_date__lt=today).distinct():
            c.status = "inactive"
            c.save(update_fields=["status"])
            notify(c.partner.owner, "document_expired", f"{c.name}: document expired",
                   "Coworker blocked from new jobs until the document is renewed.")
        self.stdout.write(f"bookings processed: {n}, subscriptions expired: {expired_count}")
