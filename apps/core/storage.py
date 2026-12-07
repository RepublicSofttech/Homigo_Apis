"""Storage for private files (KYC, licences, police verification...).

- USE_S3=true : files go to the S3 bucket under private/ and url() returns a presigned
                link that expires after PRIVATE_URL_EXPIRE_SECONDS. Keep the bucket private
                (only media/* may be public).
- USE_S3=false: files stay on local disk; url() returns /api/v1/private-files/<signed token>/
                which also expires. /media/private/ is never served directly.
"""
from django.conf import settings
from django.core import signing
from django.core.files.storage import FileSystemStorage
from django.urls import reverse

SALT = "homigo.private-file"


class PrivateFileSystemStorage(FileSystemStorage):
    def url(self, name):
        token = signing.dumps({"n": name}, salt=SALT)
        return reverse("private-file", args=[token])


def read_token(token):
    """Return the file name inside a valid, unexpired token (raises signing.BadSignature)."""
    data = signing.loads(token, salt=SALT, max_age=settings.PRIVATE_URL_EXPIRE_SECONDS)
    return data["n"]


def private_storage():
    if settings.USE_S3:
        from storages.backends.s3 import S3Storage

        return S3Storage(
            location="",
            default_acl="private",
            querystring_auth=True,
            querystring_expire=settings.PRIVATE_URL_EXPIRE_SECONDS,
            file_overwrite=False,
        )
    return PrivateFileSystemStorage()  # follows settings.MEDIA_ROOT


ALLOWED_DOC_EXTENSIONS = {"pdf", "jpg", "jpeg", "png", "webp"}
MAX_DOC_BYTES = 5 * 1024 * 1024


def validate_document_file(f):
    """Return an error message, or None if the upload is acceptable."""
    ext = f.name.rsplit(".", 1)[-1].lower() if "." in f.name else ""
    if ext not in ALLOWED_DOC_EXTENSIONS:
        return "Only PDF, JPG, PNG or WEBP files are allowed."
    if f.size > MAX_DOC_BYTES:
        return "Max file size is 5 MB."
    return None
