"""Missed bookings: assign reminder, late-start alert, cancel + full refund when nobody came."""
from datetime import timedelta

from django.core.management import call_command
from django.test import TestCase, override_settings
from django.utils import timezone

from apps.bookings.models import Booking
from apps.catalogue.models import Service
from apps.core.models import AppSetting
from apps.notifications.models import Notification
from apps.partners.models import AreaPartner, Coworker

from .helpers import login

NOTE = "Kitchen tap is leaking, please check and fix it."


@override_settings(OTP_DEBUG=True, PAYMENT_GATEWAY="mock")
class MissedBookingTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        call_command("seed_demo", verbosity=0)
        AppSetting.objects.create(key="early_start_hours", value=72)
        cls.qf = AreaPartner.objects.get(display_name="QuickFix Home Services")
        cls.plumber = Service.objects.get(name="Plumber")

    def setUp(self):
        self.cust = login("9000000005")
        self.partner = login("9000000002")
        addr = self.cust.get("/api/v1/addresses/").data[0]["id"]
        item = self.qf.rate_card.filter(service_item__service=self.plumber).first().service_item_id
        t = (timezone.localtime() + timedelta(days=1)).replace(hour=11, minute=0, second=0, microsecond=0)
        r = self.cust.post("/api/v1/bookings/", {"notes": NOTE, "service_id": self.plumber.id, "partner_id": self.qf.id,
                                                 "address_id": addr, "items": [{"service_item": item}],
                                                 "scheduled_start": t.isoformat(), "payment_mode": "cash"}, format="json")
        self.b = Booking.objects.get(pk=r.data["id"])
        self.partner.post(f"/api/v1/bookings/{self.b.id}/accept/")
        self.b.refresh_from_db()
        self.assertEqual(self.b.status, "confirmed")

    def move_start(self, minutes_from_now):
        Booking.objects.filter(pk=self.b.id).update(scheduled_start=timezone.now() + timedelta(minutes=minutes_from_now))

    def events(self, event):
        return Notification.objects.filter(event=event, data__booking_id=self.b.id).count()

    def test_partner_reminded_once_to_assign(self):
        self.move_start(30)
        call_command("process_sla", verbosity=0)
        call_command("process_sla", verbosity=0)
        self.assertEqual(self.events("assign_reminder"), 1)

    def test_late_start_alert_then_cancel_with_full_refund(self):
        cw = Coworker.objects.filter(partner=self.qf, skills=self.plumber).first()
        self.partner.post(f"/api/v1/bookings/{self.b.id}/assign/", {"coworker_ids": [cw.id]}, format="json")
        self.move_start(-40)  # past the 30 min grace, before the 60 min cancel
        call_command("process_sla", verbosity=0)
        call_command("process_sla", verbosity=0)
        self.assertEqual(Booking.objects.get(pk=self.b.id).status, "assigned")
        self.assertEqual(self.events("pro_not_started"), 2)  # partner + professional, once each
        self.move_start(-61)
        call_command("process_sla", verbosity=0)
        b = Booking.objects.get(pk=self.b.id)
        self.assertEqual(b.status, "cancelled")
        self.assertEqual(b.cancellation_fee, 0)
        data = self.cust.get(f"/api/v1/bookings/{b.id}/").data
        self.assertTrue(data["no_pro_available"])

    def test_started_jobs_are_left_alone(self):
        cw = Coworker.objects.filter(partner=self.qf, skills=self.plumber).first()
        self.partner.post(f"/api/v1/bookings/{self.b.id}/assign/", {"coworker_ids": [cw.id]}, format="json")
        login(cw.phone).post(f"/api/v1/bookings/{self.b.id}/on-the-way/")
        self.move_start(-120)
        call_command("process_sla", verbosity=0)
        self.assertEqual(Booking.objects.get(pk=self.b.id).status, "on_the_way")
