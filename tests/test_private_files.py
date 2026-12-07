import shutil
import tempfile
from unittest import mock

from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from rest_framework.test import APIClient

from apps.core import storage as storage_mod
from apps.partners.models import PartnerDocument

from .helpers import login

TMP = tempfile.mkdtemp()


@override_settings(MEDIA_ROOT=TMP)
class PrivateDocumentTests(TestCase):
    @classmethod
    def tearDownClass(cls):
        super().tearDownClass()
        shutil.rmtree(TMP, ignore_errors=True)

    def setUp(self):
        self.p = login("9111100001", "partner")
        r = self.p.post("/api/v1/partner/profile/", {"legal_name": "Doc Test", "display_name": "Doc Test",
                                                "address_line": "x", "city": "New Delhi", "pincode": "110001",
                                                "latitude": "28.6", "longitude": "77.2"}, format="json")
        assert r.status_code in (200, 201), r.data

    def upload(self, name="pan.pdf", content=b"%PDF-1.4 test"):
        return self.p.post("/api/v1/partner/documents/", {"doc_type": "pan", "file": SimpleUploadedFile(name, content)})

    def test_link_is_signed_and_works_without_token(self):
        r = self.upload()
        self.assertEqual(r.status_code, 201, r.data)
        url = r.data["file"]
        self.assertIn("/api/v1/private-files/", url)
        resp = APIClient().get(url)  # no auth header: the signed link is the permission
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(b"".join(resp.streaming_content), b"%PDF-1.4 test")
        self.assertEqual(resp["Cache-Control"], "private, no-store")

    def test_tampered_and_expired_links_are_refused(self):
        url = self.upload().data["file"]
        bad = APIClient().get(url.rstrip("/") + "x/")
        self.assertEqual(bad.data["code"], "INVALID_LINK")
        with mock.patch("django.core.signing.time.time", return_value=10**12):
            expired = APIClient().get(url)
        self.assertEqual(expired.data["code"], "LINK_EXPIRED")

    def test_raw_media_path_not_served(self):
        self.upload()
        name = PartnerDocument.objects.get().file.name
        self.assertTrue(name.startswith("private/"))
        self.assertEqual(APIClient().get(f"/media/{name}").status_code, 404)

    def test_bad_extension_rejected(self):
        r = self.upload("script.html", b"<script>")
        self.assertEqual(r.status_code, 400)
        self.assertIn("file", r.data["field_errors"])

    def test_token_cannot_point_outside_private(self):
        from django.core import signing
        tok = signing.dumps({"n": "avatars/x.png"}, salt=storage_mod.SALT)
        self.assertEqual(APIClient().get(f"/api/v1/private-files/{tok}/").status_code, 404)
