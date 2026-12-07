import json
from unittest import mock

from django.test import TestCase, override_settings

from apps.accounts import sms
from apps.core.exceptions import BusinessError


class SmsBackendTests(TestCase):
    @override_settings(SMS_BACKEND="msg91", MSG91_AUTH_KEY="k", MSG91_OTP_TEMPLATE_ID="t", OTP_TTL_SECONDS=300)
    def test_msg91_sends_our_otp(self):
        with mock.patch.object(sms, "_http", return_value=(200, json.dumps({"type": "success"}))) as h:
            sms.send_otp_sms("9876543210", "4821")
        url = h.call_args.args[1]
        self.assertIn("mobile=919876543210", url)
        self.assertIn("otp=4821", url)
        self.assertEqual(h.call_args.kwargs["headers"]["authkey"], "k")

    @override_settings(SMS_BACKEND="msg91", MSG91_AUTH_KEY="k", MSG91_OTP_TEMPLATE_ID="t")
    def test_msg91_error_raises_sms_failed(self):
        with mock.patch.object(sms, "_http", return_value=(200, json.dumps({"type": "error"}))):
            with self.assertRaises(BusinessError) as ctx:
                sms.send_otp_sms("9876543210", "4821")
        self.assertEqual(ctx.exception.code, "SMS_FAILED")

    @override_settings(SMS_BACKEND="fast2sms", FAST2SMS_API_KEY="k", FAST2SMS_ROUTE="otp")
    def test_fast2sms_otp_route(self):
        with mock.patch.object(sms, "_http", return_value=(200, json.dumps({"return": True}))) as h:
            sms.send_otp_sms("+91 98765 43210", "1234")
        self.assertEqual(h.call_args.kwargs["data"], {"route": "otp", "variables_values": "1234", "numbers": "9876543210"})

    @override_settings(SMS_BACKEND="twilio", TWILIO_ACCOUNT_SID="AC1", TWILIO_AUTH_TOKEN="x", TWILIO_FROM="+1555")
    def test_twilio(self):
        with mock.patch.object(sms, "_http", return_value=(201, "{}")) as h:
            sms.send_otp_sms("9876543210", "1234")
        self.assertEqual(h.call_args.kwargs["data"]["To"], "+919876543210")

    @override_settings(SMS_BACKEND="msg91", MSG91_AUTH_KEY="", MSG91_OTP_TEMPLATE_ID="")
    def test_missing_settings(self):
        with self.assertRaises(BusinessError) as ctx:
            sms.send_otp_sms("9876543210", "1234")
        self.assertEqual(ctx.exception.code, "SMS_NOT_CONFIGURED")
