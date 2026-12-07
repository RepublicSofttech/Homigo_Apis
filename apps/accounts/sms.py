"""SMS providers for OTP and alerts.

Pick one with SMS_BACKEND in .env:
  console  - prints to the server log (local development only)
  msg91    - MSG91 SendOTP v5 (needs MSG91_AUTH_KEY + MSG91_OTP_TEMPLATE_ID, DLT approved)
  fast2sms - Fast2SMS (route "otp" needs no DLT; route "dlt" needs FAST2SMS_SENDER_ID + FAST2SMS_DLT_MESSAGE_ID)
  twilio   - Twilio Programmable SMS (needs TWILIO_ACCOUNT_SID, TWILIO_AUTH_TOKEN, TWILIO_FROM)

Homigo generates and checks the OTP itself; the provider only delivers it.
Uses only the standard library, so no extra package is needed.
"""
import base64
import json
import logging
import urllib.error
import urllib.parse
import urllib.request

from django.conf import settings

from apps.core.exceptions import BusinessError

log = logging.getLogger(__name__)
TIMEOUT = 10


def _indian_number(phone):
    """Return the 10-digit number and the 91-prefixed form."""
    digits = "".join(ch for ch in str(phone) if ch.isdigit())
    if len(digits) == 12 and digits.startswith("91"):
        digits = digits[2:]
    return digits, f"91{digits}"


def _http(method, url, *, data=None, headers=None):
    body = None
    headers = dict(headers or {})
    if data is not None:
        if headers.get("Content-Type") == "application/x-www-form-urlencoded":
            body = urllib.parse.urlencode(data).encode()
        else:
            headers.setdefault("Content-Type", "application/json")
            body = json.dumps(data).encode()
    req = urllib.request.Request(url, data=body, method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
            text = resp.read().decode() or "{}"
            return resp.status, text
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode(errors="replace")
    except (urllib.error.URLError, TimeoutError) as exc:
        log.error("SMS provider unreachable: %s", exc)
        raise BusinessError("SMS_FAILED", "Could not send SMS right now. Please try again.", 502)


def _fail(provider, status, text):
    log.error("SMS via %s failed (%s): %s", provider, status, text[:500])
    raise BusinessError("SMS_FAILED", "Could not send SMS right now. Please try again.", 502)


def _require(*names):
    missing = [n for n in names if not getattr(settings, n, "")]
    if missing:
        raise BusinessError("SMS_NOT_CONFIGURED", f"SMS settings missing: {', '.join(missing)}", 500)


# ---------------------------------------------------------------- providers
def _msg91_otp(phone, code):
    _require("MSG91_AUTH_KEY", "MSG91_OTP_TEMPLATE_ID")
    _, intl = _indian_number(phone)
    query = urllib.parse.urlencode({
        "template_id": settings.MSG91_OTP_TEMPLATE_ID,
        "mobile": intl,
        "otp": code,
        "otp_expiry": max(1, settings.OTP_TTL_SECONDS // 60),
    })
    status, text = _http("POST", f"https://control.msg91.com/api/v5/otp?{query}",
                         data={}, headers={"authkey": settings.MSG91_AUTH_KEY})
    try:
        ok = status == 200 and json.loads(text).get("type") == "success"
    except ValueError:
        ok = False
    if not ok:
        _fail("msg91", status, text)


def _fast2sms(phone, code=None, text=None):
    _require("FAST2SMS_API_KEY")
    local, _ = _indian_number(phone)
    route = settings.FAST2SMS_ROUTE
    if route == "dlt":
        _require("FAST2SMS_SENDER_ID", "FAST2SMS_DLT_MESSAGE_ID")
        payload = {"route": "dlt", "sender_id": settings.FAST2SMS_SENDER_ID,
                   "message": settings.FAST2SMS_DLT_MESSAGE_ID,
                   "variables_values": code or "", "numbers": local}
    elif code is not None:
        payload = {"route": "otp", "variables_values": code, "numbers": local}
    else:
        payload = {"route": "q", "message": text, "language": "english", "numbers": local}
    status, body = _http("POST", "https://www.fast2sms.com/dev/bulkV2", data=payload,
                         headers={"authorization": settings.FAST2SMS_API_KEY})
    try:
        ok = status == 200 and json.loads(body).get("return") is True
    except ValueError:
        ok = False
    if not ok:
        _fail("fast2sms", status, body)


def _twilio(phone, text):
    _require("TWILIO_ACCOUNT_SID", "TWILIO_AUTH_TOKEN", "TWILIO_FROM")
    _, intl = _indian_number(phone)
    sid = settings.TWILIO_ACCOUNT_SID
    token = base64.b64encode(f"{sid}:{settings.TWILIO_AUTH_TOKEN}".encode()).decode()
    status, body = _http(
        "POST", f"https://api.twilio.com/2010-04-01/Accounts/{sid}/Messages.json",
        data={"To": f"+{intl}", "From": settings.TWILIO_FROM, "Body": text},
        headers={"Authorization": f"Basic {token}", "Content-Type": "application/x-www-form-urlencoded"},
    )
    if status not in (200, 201):
        _fail("twilio", status, body)


# ---------------------------------------------------------------- public API
def send_otp_sms(phone, code):
    backend = settings.SMS_BACKEND
    text = f"Your Homigo login OTP is {code}. Valid for {max(1, settings.OTP_TTL_SECONDS // 60)} minutes."
    if backend == "console":
        log.info("SMS to %s: %s", phone, text)
    elif backend == "msg91":
        _msg91_otp(phone, code)
    elif backend == "fast2sms":
        _fast2sms(phone, code=code)
    elif backend == "twilio":
        _twilio(phone, text)
    else:
        raise BusinessError("SMS_NOT_CONFIGURED", f"Unknown SMS_BACKEND '{backend}'", 500)


def send_sms(phone, text):
    """Plain text SMS (alerts). MSG91 and Fast2SMS-DLT need approved templates, so they only log here."""
    backend = settings.SMS_BACKEND
    if backend == "twilio":
        _twilio(phone, text)
    elif backend == "fast2sms" and settings.FAST2SMS_ROUTE != "dlt":
        _fast2sms(phone, text=text)
    else:
        log.info("SMS to %s: %s", phone, text)
