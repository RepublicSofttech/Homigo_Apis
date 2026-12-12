"""Late cancel / no-show policy: fee by status and job value, compensation for the professional,
cash fees carried to the next booking, and backfill of the freed slot."""
from datetime import timedelta
from decimal import Decimal

from django.core.management import call_command
from django.test import TestCase, override_settings
from django.utils import timezone

from apps.accounts.models import Address, User
from apps.bookings.models import Booking, BookingOffer, CustomerDue
from apps.catalogue.models import Service
from apps.core.models import AppSetting
from apps.partners.models import AreaPartner, Coworker
from apps.payments.models import WalletTransaction

from .helpers import login, make_live_partner


def wallet_sum(partner, kind):
    return sum((t.amount for t in WalletTransaction.objects.filter(wallet__partner=partner, kind=kind)), Decimal("0"))


@override_settings(OTP_DEBUG=True, PAYMENT_GATEWAY="mock")
class CancelPolicyTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        call_command("seed_demo", verbosity=0)
        AppSetting.objects.create(key="early_start_hours", value=72)  # tests book for tomorrow and travel now
        cls.quickfix = AreaPartner.objects.get(display_name="QuickFix Home Services")

    def setUp(self):
        self.cust = login("9000000005")
        self.addr = self.cust.get("/api/v1/addresses/").data[0]["id"]

    def slot(self, hour=11):
        t = timezone.localtime() + timedelta(days=1)
        return t.replace(hour=hour, minute=0, second=0, microsecond=0).isoformat()

    def book_direct(self, partner, service_name="Plumber", mode="cash", qty=1, client=None, addr=None):
        client, addr = client or self.cust, addr or self.addr
        svc = Service.objects.get(name=service_name)
        item = partner.rate_card.filter(service_item__service=svc).order_by("price").first().service_item_id
        r = client.post("/api/v1/bookings/", {"service_id": svc.id, "partner_id": partner.id, "address_id": addr,
                                              "items": [{"service_item": item, "quantity": qty}],
                                              "scheduled_start": self.slot(), "payment_mode": mode}, format="json")
        self.assertEqual(r.status_code, 201, r.data)
        if mode == "online":
            pay = client.post("/api/v1/payments/initiate/", {"purpose": "booking", "booking_id": r.data["id"]}, format="json").data
            client.post("/api/v1/payments/verify/", {"payment_id": pay["payment_id"]}, format="json")
        return r.data["id"]

    def dispatch(self, bid, partner_phone, upto="on-the-way"):
        """Partner accepts and assigns; the professional travels (and arrives)."""
        partner = login(partner_phone)
        self.assertEqual(partner.post(f"/api/v1/bookings/{bid}/accept/").status_code, 200)
        b = Booking.objects.get(pk=bid)
        cw = Coworker.objects.filter(partner=b.partner, skills=b.service, status="active").first()
        r = partner.post(f"/api/v1/bookings/{bid}/assign/", {"coworker_ids": [cw.id]}, format="json")
        self.assertEqual(r.data["status"], "assigned", r.data)
        pro = login(cw.phone)
        if upto in ("on-the-way", "arrived"):
            self.assertEqual(pro.post(f"/api/v1/bookings/{bid}/on-the-way/").status_code, 200)
        if upto == "arrived":
            self.assertEqual(pro.post(f"/api/v1/bookings/{bid}/arrived/").status_code, 200)
        return pro

    def expected_fee(self, bid, pct):
        b = Booking.objects.get(pk=bid)
        value = b.subtotal + b.visit_charge + b.addons_total + b.supplies_charge - b.discount
        base = b.visit_charge or Decimal("99")
        return min(max(base, (value * pct / 100).quantize(Decimal("0.01"))), Decimal("500"))

    # ------------------------------------------------------------------
    def test_on_the_way_cash_cancel_becomes_due_and_is_paid_to_partner_on_next_booking(self):
        bid = self.book_direct(self.quickfix, qty=3)
        self.dispatch(bid, "9000000002")
        fee = self.expected_fee(bid, 20)
        self.assertEqual(Decimal(str(self.cust.get(f"/api/v1/bookings/{bid}/cancel-preview/").data["fee"])), fee)
        r = self.cust.post(f"/api/v1/bookings/{bid}/cancel/", {"reason": "Not home"}, format="json")
        self.assertEqual(r.data["status"], "cancelled")
        self.assertEqual(Decimal(r.data["cancellation_fee"]), fee)
        due = CustomerDue.objects.get(source_booking_id=bid)
        self.assertEqual((due.amount, due.status), (fee, "open"))
        self.assertEqual(wallet_sum(self.quickfix, "cancel_compensation"), 0)  # nothing collected yet

        # next booking carries the due and pays it on completion
        nid = self.book_direct(self.quickfix, service_name="Electrician")
        nb = Booking.objects.get(pk=nid)
        self.assertEqual(nb.previous_dues, fee)
        pro = self.dispatch(nid, "9000000002", upto="arrived")
        pro.post(f"/api/v1/bookings/{nid}/start/", {"otp": nb.start_otp}, format="json")
        r = pro.post(f"/api/v1/bookings/{nid}/complete/", {"otp": nb.end_otp}, format="json")
        self.assertEqual(r.data["status"], "completed", r.data)
        due.refresh_from_db()
        self.assertEqual(due.status, "recovered")
        comp = (fee * 80 / 100).quantize(Decimal("0.01"))
        self.assertEqual(wallet_sum(self.quickfix, "cancel_compensation"), comp)
        self.assertEqual(wallet_sum(self.quickfix, "dues_collected"), -fee)  # partner holds that cash
        self.assertEqual(Booking.objects.get(pk=bid).compensation_amount, comp)

    def test_arrived_online_cancel_keeps_fee_refunds_rest_and_credits_partner(self):
        bid = self.book_direct(self.quickfix, mode="online", qty=2)
        paid = Booking.objects.get(pk=bid).amount_paid
        self.dispatch(bid, "9000000002", upto="arrived")
        fee = self.expected_fee(bid, 40)
        r = self.cust.post(f"/api/v1/bookings/{bid}/cancel/", {"reason": "Changed mind"}, format="json")
        self.assertEqual(Decimal(r.data["cancellation_fee"]), fee)
        b = Booking.objects.get(pk=bid)
        self.assertEqual(b.payments.get().refunds.get().amount, paid - fee)
        self.assertFalse(CustomerDue.objects.filter(source_booking=b).exists())
        self.assertEqual(wallet_sum(self.quickfix, "cancel_compensation"), (fee * 80 / 100).quantize(Decimal("0.01")))

    def test_professional_late_means_free_cancel(self):
        bid = self.book_direct(self.quickfix)
        self.dispatch(bid, "9000000002")
        Booking.objects.filter(pk=bid).update(scheduled_start=timezone.now() - timedelta(minutes=31),
                                              scheduled_end=timezone.now() + timedelta(minutes=29))
        r = self.cust.post(f"/api/v1/bookings/{bid}/cancel/", {"reason": "Pro is late"}, format="json")
        self.assertEqual(Decimal(r.data["cancellation_fee"]), 0)
        self.assertFalse(CustomerDue.objects.exists())

    def test_fee_is_capped(self):
        AppSetting.objects.create(key="late_cancel_fee_cap", value=50)
        bid = self.book_direct(self.quickfix, qty=5)
        self.dispatch(bid, "9000000002", upto="arrived")
        r = self.cust.post(f"/api/v1/bookings/{bid}/cancel/", {"reason": "x"}, format="json")
        self.assertEqual(Decimal(r.data["cancellation_fee"]), Decimal("50.00"))

    def test_no_show_charges_arrived_fee(self):
        bid = self.book_direct(self.quickfix, qty=2)
        pro = self.dispatch(bid, "9000000002", upto="arrived")
        fee = self.expected_fee(bid, 40)
        r = pro.post(f"/api/v1/bookings/{bid}/no-show/")
        self.assertEqual(r.data["status"], "no_show", r.data)
        self.assertEqual(Decimal(r.data["cancellation_fee"]), fee)
        self.assertEqual(CustomerDue.objects.get(source_booking_id=bid).amount, fee)

    def test_partner_cancel_charges_customer_nothing(self):
        bid = self.book_direct(self.quickfix, mode="online")
        paid = Booking.objects.get(pk=bid).amount_paid
        self.dispatch(bid, "9000000002")
        b = Booking.objects.get(pk=bid)
        from apps.bookings import services as svc
        svc.cancel(b, self.quickfix.owner, "partner", "Emergency")
        b.refresh_from_db()
        self.assertEqual(b.cancellation_fee, 0)
        self.assertEqual(b.payments.get().refunds.get().amount, paid)

    def test_freed_slot_is_backfilled_and_customer_gets_half_fee_back(self):
        # P has one carpenter, Q is a second carpenter partner a little further away
        p = make_live_partner("9222200001", "Solo Carpentry", 28.6260, 77.2190, service_names=("Carpenter",))
        make_live_partner("9222200002", "Other Carpentry", 28.6400, 77.2250, service_names=("Carpenter",))
        bid = self.book_direct(p, service_name="Carpenter")
        self.dispatch(bid, "9222200001")

        # another customer's broadcast job at the same time: P is busy, so only Q gets it
        other = User.objects.create_user(phone="9333300001", user_type="customer", first_name="Other")
        Address.objects.create(user=other, label="Home", line1="5 Janpath", city="New Delhi", state="Delhi",
                               pincode="110001", latitude=Decimal("28.6255"), longitude=Decimal("77.2185"), is_default=True)
        oc = login("9333300001")
        oaddr = oc.get("/api/v1/addresses/").data[0]["id"]
        carp = Service.objects.get(name="Carpenter")
        item = carp.items.order_by("default_price").first()
        r = oc.post("/api/v1/bookings/", {"service_id": carp.id, "address_id": oaddr, "items": [{"service_item": item.id}],
                                          "scheduled_start": self.slot(), "payment_mode": "cash"}, format="json")
        self.assertEqual(r.data["status"], "searching", r.data)
        job = r.data["id"]
        self.assertFalse(BookingOffer.objects.filter(booking_id=job, partner=p).exists())

        # customer cancels late -> P's professional is free -> P gets the open job
        r = self.cust.post(f"/api/v1/bookings/{bid}/cancel/", {"reason": "Not needed"}, format="json")
        fee = Decimal(r.data["cancellation_fee"])
        self.assertGreater(fee, 0)
        offer = BookingOffer.objects.get(booking_id=job, partner=p)
        self.assertEqual(offer.backfill_for_id, bid)

        r = login("9222200001").post(f"/api/v1/partner/job-requests/{offer.id}/accept/")
        self.assertEqual(r.data["status"], "confirmed", r.data)
        cancelled = Booking.objects.get(pk=bid)
        half = (fee / 2).quantize(Decimal("0.01"))
        self.assertEqual(cancelled.fee_refunded, half)
        self.assertEqual(CustomerDue.objects.get(source_booking_id=bid).amount, fee - half)

    def test_cancelling_a_booking_that_carries_dues_reopens_them(self):
        bid = self.book_direct(self.quickfix)
        self.dispatch(bid, "9000000002")
        self.cust.post(f"/api/v1/bookings/{bid}/cancel/", {"reason": "x"}, format="json")
        nid = self.book_direct(self.quickfix, service_name="Electrician")
        self.assertEqual(CustomerDue.objects.get(source_booking_id=bid).status, "added")
        self.cust.post(f"/api/v1/bookings/{nid}/cancel/", {"reason": "y"}, format="json")
        due = CustomerDue.objects.get(source_booking_id=bid)
        self.assertEqual((due.status, due.recovered_in_id), ("open", None))
