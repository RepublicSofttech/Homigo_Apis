"""Partner has 1 minute to accept, the customer hears about every step, and nothing is paid while extra work waits."""
from datetime import timedelta

from django.core.management import call_command
from django.test import TestCase, override_settings
from django.utils import timezone

from apps.bookings.models import Booking
from apps.catalogue.models import Service
from apps.core.models import AppSetting
from apps.partners.models import AreaPartner, Coworker

from .helpers import login, make_live_partner


@override_settings(OTP_DEBUG=True, PAYMENT_GATEWAY="mock")
class FastAcceptTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        call_command("seed_demo", verbosity=0)
        AppSetting.objects.create(key="early_start_hours", value=72)
        cls.quickfix = AreaPartner.objects.get(display_name="QuickFix Home Services")
        cls.near = make_live_partner("9111100001", "Near Plumbing", 28.6260, 77.2190)

    def setUp(self):
        self.cust = login("9000000005")
        self.owner = login(self.quickfix.owner.phone, "partner")
        plumber = Service.objects.get(name="Plumber")
        item = self.quickfix.rate_card.filter(service_item__service=plumber).first().service_item
        start = (timezone.localtime() + timedelta(days=1)).replace(hour=11, minute=0, second=0, microsecond=0)
        r = self.cust.post("/api/v1/bookings/", {
            "notes": "Kitchen tap is leaking, please check and fix it.", "service_id": plumber.id,
            "partner_id": self.quickfix.id, "address_id": self.cust.get("/api/v1/addresses/").data[0]["id"],
            "items": [{"service_item": item.id, "quantity": 1}], "scheduled_start": start.isoformat(),
            "booking_type": "scheduled", "payment_mode": "cash"}, format="json")
        self.assertEqual(r.status_code, 201, r.data)
        self.id = r.data["id"]

    def late(self):
        Booking.objects.filter(pk=self.id).update(sla_due_at=timezone.now() - timedelta(seconds=1))

    def live(self, client):
        return client.get("/api/v1/live/").data

    def events(self, client):
        return [n["event"] for n in client.get("/api/v1/notifications/").data["results"]]

    def test_one_minute_and_both_sides_are_told(self):
        left = self.cust.get(f"/api/v1/bookings/{self.id}/").data["seconds_left"]
        self.assertTrue(50 <= left <= 60, left)
        self.assertIn("booking_requested", self.events(self.cust))
        d = self.live(self.owner)
        self.assertEqual((d["requests"][0]["kind"], d["requests"][0]["booking_id"], d["counts"]["bookings"]), ("booking", self.id, 1))
        self.assertGreaterEqual(d["unread"], 1)

    def test_customer_app_moves_a_late_booking_to_other_partners(self):
        self.late()
        r = self.cust.get(f"/api/v1/bookings/{self.id}/").data
        self.assertEqual(r["status"], "searching")
        self.assertTrue(50 <= r["seconds_left"] <= 60)
        self.assertIn("booking_reassigned", self.events(self.cust))
        self.assertIn("booking_missed", self.events(self.owner))
        other = login("9111100001", "partner")
        req = self.live(other)["requests"][0]
        self.assertEqual(req["kind"], "offer")
        r = other.post(f"/api/v1/partner/job-requests/{req['id']}/accept/")
        self.assertEqual(r.data["status"], "confirmed")
        self.assertIn("booking_confirmed", self.events(self.cust))
        self.assertEqual(self.live(other)["requests"], [])

    def test_late_accept_is_refused(self):
        self.late()
        r = self.owner.post(f"/api/v1/bookings/{self.id}/accept/")
        self.assertEqual((r.status_code, r.data["code"]), (410, "OFFER_EXPIRED"))
        self.assertEqual(Booking.objects.get(pk=self.id).status, "searching")

    def test_nobody_accepts_ends_with_a_clear_message(self):
        for _ in range(6):
            self.late()
            self.live(self.cust)
        b = self.cust.get(f"/api/v1/bookings/{self.id}/").data
        self.assertEqual((b["status"], b["no_pro_available"], b["seconds_left"]), ("cancelled", True, None))
        self.assertEqual(self.events(self.cust)[0], "no_pro_available")

    def test_live_leaves_others_alone(self):
        self.late()
        self.live(login("9111100001", "partner"))
        self.assertEqual(Booking.objects.get(pk=self.id).status, "pending_acceptance")

    def in_progress(self):
        self.assertEqual(self.owner.post(f"/api/v1/bookings/{self.id}/accept/").status_code, 200)
        cw = Coworker.objects.get(phone="9000000003")
        self.owner.post(f"/api/v1/bookings/{self.id}/assign/", {"coworker_ids": [cw.id]}, format="json")
        pro = login(cw.phone)
        self.assertEqual(self.live(pro)["counts"]["jobs"], 1)
        pro.post(f"/api/v1/bookings/{self.id}/on-the-way/")
        pro.post(f"/api/v1/bookings/{self.id}/arrived/")
        b = Booking.objects.get(pk=self.id)
        r = pro.post(f"/api/v1/bookings/{self.id}/start/", {"otp": b.start_otp}, format="json")
        self.assertEqual(r.data["status"], "in_progress")
        return pro, b

    def test_no_payment_while_extra_material_waits(self):
        pro, b = self.in_progress()
        url = f"/api/v1/bookings/{self.id}"
        pro.post(f"{url}/addons/", {"name": "New tap", "price": 500}, format="json")
        for path, body in (("cash-collected", {}), ("request-completion", {}), ("complete", {"otp": b.end_otp, "payment_collected": True})):
            r = pro.post(f"{url}/{path}/", body, format="json")
            self.assertEqual((r.status_code, r.data["code"]), (422, "ADDON_PENDING"), path)
        self.assertFalse(Booking.objects.get(pk=self.id).cash_collected)
        ask = self.live(self.cust)["addons"][0]
        self.assertEqual((ask["booking_id"], ask["items"][0]["name"]), (self.id, "New tap"))
        r = self.cust.post(f"{url}/addons/{ask['items'][0]['id']}/approve/")
        self.assertGreater(float(r.data["total"]), float(b.total))
        self.assertIn("addon_decision", self.events(pro))
        self.assertEqual(self.live(self.cust)["addons"], [])
        r = pro.post(f"{url}/complete/", {"otp": b.end_otp, "payment_collected": True}, format="json")
        self.assertEqual(r.data["status"], "completed")

    def test_material_approved_after_cash_must_be_collected_too(self):
        pro, _ = self.in_progress()
        url = f"/api/v1/bookings/{self.id}"
        self.assertTrue(pro.post(f"{url}/cash-collected/").data["cash_collected"])
        item = pro.post(f"{url}/addons/", {"name": "Pipe", "price": 300}, format="json").data["items"][-1]
        self.assertFalse(self.cust.post(f"{url}/addons/{item['id']}/approve/").data["cash_collected"])

    def test_wrong_completion_otp_does_not_mark_cash_collected(self):
        pro, b = self.in_progress()
        wrong = "0000" if b.end_otp != "0000" else "1111"
        r = pro.post(f"/api/v1/bookings/{self.id}/complete/", {"otp": wrong, "payment_collected": True}, format="json")
        self.assertEqual(r.data["code"], "INVALID_OTP")
        self.assertFalse(Booking.objects.get(pk=self.id).cash_collected)

    def test_cancel_popup_says_why(self):
        url = f"/api/v1/bookings/{self.id}/cancel-preview/"
        self.assertIn("no professional has accepted", self.cust.get(url).data["reason"])
        Booking.objects.filter(pk=self.id).update(status="on_the_way", visit_charge=0, subtotal=699, discount=0)
        r = self.cust.get(url).data
        self.assertEqual((float(r["fee"]), r["reason"]), (139.8, "The professional is on the way: 20% of the job value ₹699.00."))

    def test_from_price_uses_partners_near_the_customer(self):
        plumber = Service.objects.get(name="Plumber")
        card = self.near.rate_card.filter(service_item__service=plumber).first()
        card.price = 7
        card.save()

        def price(q):
            rows = self.cust.get(f"/api/v1/services/?page_size=50{q}").data["results"]
            return next(s["starting_price"] for s in rows if s["id"] == plumber.id)
        self.assertEqual(float(price("")), 7)
        self.assertEqual(float(price("&lat=28.6260&lng=77.2190")), 7)
        self.assertIsNone(price("&lat=19.07&lng=72.87"))
        self.assertEqual(float(price("&lat=abc&lng=1")), 7)
