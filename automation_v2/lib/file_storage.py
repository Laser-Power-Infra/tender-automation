"""No DB code."""
import boto3
from pathlib import Path
from urllib.parse import quote
from django.conf import settings


def _client():
    # ponytail: global client, per-call client if credential rotation needed
    return boto3.client(
        "s3",
        endpoint_url=settings.S3_ENDPOINT_URL or None,
        aws_access_key_id=settings.S3_ACCESS_KEY or None,
        aws_secret_access_key=settings.S3_SECRET_KEY or None,
        region_name=getattr(settings, "S3_REGION", "us-east-1"),
    )


class FileStorageService:
    # ponytail: flat folder per tender, replace / with _ to avoid nested prefix
    def upload(self, file_path, reference_no=None, key=None, extra_args=None):
        p = Path(file_path)
        fname = key or p.name
        safe_ref = reference_no.replace("/", "_").replace("\\", "_").strip() if reference_no else ""
        k = f"{safe_ref}/{fname}" if safe_ref else fname
        bucket = settings.S3_BUCKET
        _client().upload_file(str(p), bucket, k, ExtraArgs=extra_args or {})
        # ponytail: S3_ENDPOINT_URL for upload, PUBLIC_URL_ENV for public DB URL, stdlib quote encodes / to %2F
        public_base = getattr(settings, "S3_PUBLIC_URL", "") or settings.S3_ENDPOINT_URL
        encoded_key = quote(k, safe="")
        url = f"{public_base.rstrip('/')}/{bucket}/{encoded_key}"
        return {"bucket": bucket, "key": k, "url": url}

    def find(self, name, reference_no=None):
        """{"url", "size"} of a file an earlier run uploaded, or None. The address is built as in upload()."""
        safe_ref = reference_no.replace("/", "_").replace("\\", "_").strip() if reference_no else ""
        k = f"{safe_ref}/{name}" if safe_ref else name
        try:
            head = _client().head_object(Bucket=settings.S3_BUCKET, Key=k)
        except Exception:  # not there, or the store cannot say: the caller downloads the file
            return None
        public_base = getattr(settings, "S3_PUBLIC_URL", "") or settings.S3_ENDPOINT_URL
        return {"url": f"{public_base.rstrip('/')}/{settings.S3_BUCKET}/{quote(k, safe='')}", "size": head["ContentLength"]}


file_storage = FileStorageService()
