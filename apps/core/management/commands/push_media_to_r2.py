"""Upload local media files to Cloudflare R2, under the keys the DB expects.

    python manage.py push_media_to_r2 [--dry-run] [--overwrite]

Counterpart to a database migration. When the database moves to a hosted
Postgres (e.g. Neon), the file *bytes* do not come with it: a FileField stores
only the key (``candidates/<id>/documents/<id>.pdf``), and in a deployed
environment those bytes live in R2, not on local disk. This command walks
``MEDIA_ROOT`` and PUTs every file into the R2 bucket at exactly that key, so a
deploy reading ``STORAGES["default"]`` (R2) finds the object the row points at.

It builds its own R2 client from the ``R2_*`` environment variables and does
NOT require ``USE_R2=True`` - you can push the files while the app still reads
from local disk, then flip the switch. Credentials are read from the
environment only; none are ever printed.

Idempotent: an object already present is skipped unless ``--overwrite`` is
given. Run ``check_storage`` first if you want to confirm the credentials work
before moving real documents.
"""

from __future__ import annotations

import mimetypes
import os
from pathlib import Path
from typing import NoReturn

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError


class Command(BaseCommand):
    help = "Upload every file under MEDIA_ROOT to the R2 bucket at its storage key."

    def add_arguments(self, parser):
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="List what would be uploaded, contacting R2 only to check existence.",
        )
        parser.add_argument(
            "--overwrite",
            action="store_true",
            help="Replace objects that already exist (default: skip them).",
        )

    def handle(self, *args, **options):
        try:
            import boto3  # noqa: PLC0415 - optional until R2 is actually used
            from botocore.exceptions import ClientError  # noqa: PLC0415
        except ImportError as exc:  # pragma: no cover - boto3 ships with django-storages
            raise CommandError("boto3 is not installed; it is required to talk to R2.") from exc

        media_root = Path(settings.MEDIA_ROOT)
        if not media_root.is_dir():
            raise CommandError(f"MEDIA_ROOT does not exist: {media_root}")

        files = sorted(p for p in media_root.rglob("*") if p.is_file())
        self.stdout.write(self.style.MIGRATE_HEADING("Push media to R2"))
        self.stdout.write(f"  source    {media_root}")
        self.stdout.write(f"  files     {len(files)} found")
        if not files:
            self.stdout.write(self.style.WARNING("  Nothing to upload."))
            return

        # Mirror the endpoint derivation in settings.py: account endpoint only,
        # never the dashboard URL that already includes the bucket.
        account_id = os.environ.get("R2_ACCOUNT_ID", "")
        bucket = os.environ.get("R2_BUCKET_NAME", "")
        endpoint = (os.environ.get("R2_ENDPOINT_URL") or "").rstrip("/") or (
            f"https://{account_id}.r2.cloudflarestorage.com" if account_id else ""
        )
        access_key = os.environ.get("R2_ACCESS_KEY_ID", "")
        secret_key = os.environ.get("R2_SECRET_ACCESS_KEY", "")

        if not bucket:
            raise CommandError("R2_BUCKET_NAME is not set.")
        if not endpoint:
            raise CommandError("R2_ENDPOINT_URL or R2_ACCOUNT_ID must be set to reach R2.")
        if endpoint.endswith(f"/{bucket}"):
            raise CommandError(
                f"R2 endpoint ends with /{bucket}. It must be the account endpoint only - "
                "the bucket is addressed separately."
            )
        if not access_key or not secret_key:
            raise CommandError("R2_ACCESS_KEY_ID / R2_SECRET_ACCESS_KEY are not set.")

        self.stdout.write(f"  bucket    {bucket}")
        self.stdout.write(f"  endpoint  {endpoint}")

        client = boto3.client(
            "s3",
            endpoint_url=endpoint,
            aws_access_key_id=access_key,
            aws_secret_access_key=secret_key,
            region_name="auto",
        )

        uploaded = skipped = 0
        for path in files:
            # The key is the path relative to MEDIA_ROOT, POSIX-style - exactly
            # what a FileField stored and what the deployed app will request.
            key = path.relative_to(media_root).as_posix()

            exists = True
            try:
                client.head_object(Bucket=bucket, Key=key)
            except ClientError as exc:
                if exc.response.get("Error", {}).get("Code") in ("404", "NoSuchKey", "NotFound"):
                    exists = False
                else:
                    self._fail(key, exc)

            if exists and not options["overwrite"]:
                skipped += 1
                self.stdout.write(f"  skip      {key} (already in bucket)")
                continue

            verb = "would upload" if options["dry_run"] else ("overwrite" if exists else "upload")
            self.stdout.write(f"  {verb:<13} {key}")
            if options["dry_run"]:
                uploaded += 1
                continue

            content_type = mimetypes.guess_type(key)[0] or "application/octet-stream"
            try:
                with path.open("rb") as handle:
                    # R2 rejects ACL and SSE headers; send neither (see settings.py).
                    client.put_object(Bucket=bucket, Key=key, Body=handle, ContentType=content_type)
            except ClientError as exc:
                self._fail(key, exc)
            uploaded += 1

        self.stdout.write("")
        if options["dry_run"]:
            self.stdout.write(
                self.style.SUCCESS(f"Dry run: {uploaded} would upload, {skipped} already present.")
            )
        else:
            self.stdout.write(self.style.SUCCESS(f"Done: {uploaded} uploaded, {skipped} skipped."))

    def _fail(self, key: str, exc: Exception) -> NoReturn:
        self.stdout.write(self.style.ERROR(f"  FAILED on {key}: {type(exc).__name__}: {exc}"))
        self.stdout.write(
            "\n  Check the token has Object Read & Write on this bucket, the bucket "
            "name is exact, and the account id in the endpoint matches the token."
        )
        raise CommandError(f"Upload failed on {key}.") from exc
