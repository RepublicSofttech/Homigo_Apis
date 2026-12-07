import logging
from datetime import timedelta

from django.conf import settings
from django.utils import timezone

from apps.core.exceptions import BusinessError
from apps.core.utils import random_otp, sha256

from .models import OTPRequest
from .sms import send_otp_sms, send_sms  # noqa: F401  (send_sms kept for other apps)

log = logging.getLogger(__name__)


def issue_otp(phone):
    code = random_otp(4)
    OTPRequest.objects.filter(phone=phone, used=False).update(used=True)
    OTPRequest.objects.create(
        phone=phone, code_hash=sha256(code),
        expires_at=timezone.now() + timedelta(seconds=settings.OTP_TTL_SECONDS),
    )
    send_otp_sms(phone, code)
    return code


def check_otp(phone, code):
    otp = OTPRequest.objects.filter(phone=phone, used=False).order_by("-created_at").first()
    if not otp or not otp.is_valid:
        raise BusinessError("OTP_EXPIRED", "OTP expired. Please request a new one.")
    if otp.attempts >= settings.OTP_MAX_ATTEMPTS:
        raise BusinessError("OTP_LOCKED", "Too many wrong attempts. Request a new OTP.")
    if otp.code_hash != sha256(code):
        otp.attempts += 1
        otp.save(update_fields=["attempts"])
        raise BusinessError("INVALID_OTP", "Invalid OTP.")
    otp.used = True
    otp.save(update_fields=["used"])
