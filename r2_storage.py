"""Cloudflare R2 object storage via the S3 API, stdlib only.

No boto3: SigV4 signing (presigned GET URLs and signed PUT/HEAD/
DELETE requests) is implemented here with hmac/hashlib/urllib.

Safety posture: R2 is OFF unless R2_ENABLED is truthy AND all of
R2_ACCOUNT_ID / R2_ACCESS_KEY_ID / R2_SECRET_ACCESS_KEY / R2_BUCKET
are set. With R2 off (or misconfigured) the app behaves exactly as
before — packages live in DB blobs and downloads serve the blob.
See R2-MIGRATION.md for the rollout/rollback plan.
"""
import hashlib
import hmac
import os
import re
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone

REGION = "auto"  # R2's SigV4 region is always "auto".
SERVICE = "s3"
DEFAULT_PRESIGN_TTL = 300
MIN_PRESIGN_TTL = 30
MAX_PRESIGN_TTL = 3600
EMPTY_SHA256 = hashlib.sha256(b"").hexdigest()
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_TRUTHY = {"1", "true", "yes", "on"}


class R2Error(Exception):
    """An R2 request failed. Messages never contain credentials or
    signatures — only the operation, key and HTTP status."""


def env_flag(value):
    """Parse an env/config flag: True for 1/true/yes/on (or True)."""
    if isinstance(value, bool):
        return value
    return str(value or "").strip().lower() in _TRUTHY


def parse_ttl(value):
    """Presign TTL seconds, clamped; garbage falls back to default."""
    try:
        ttl = int(str(value).strip())
    except (TypeError, ValueError):
        return DEFAULT_PRESIGN_TTL
    return max(MIN_PRESIGN_TTL, min(MAX_PRESIGN_TTL, ttl))


def package_key(sha256_hex):
    """Content-addressed object key for a package.

    Identical packages map to the same key, so re-uploads and
    migration re-runs overwrite/verify the same object instead of
    piling up copies (idempotent by construction).
    """
    digest = str(sha256_hex or "").strip().lower()
    if not _SHA256_RE.match(digest):
        raise ValueError(f"not a sha256 hex digest: {sha256_hex!r}")
    return f"packages/{digest}.biasbeatset"


class R2Config:
    """R2 settings from env (or explicit values, for tests)."""

    def __init__(self, account_id="", access_key_id="",
                 secret_access_key="", bucket="", enabled=False,
                 presign_ttl=DEFAULT_PRESIGN_TTL,
                 drop_blob_after_upload=False):
        self.account_id = (account_id or "").strip()
        self.access_key_id = (access_key_id or "").strip()
        self.secret_access_key = (secret_access_key or "").strip()
        self.bucket = (bucket or "").strip()
        self.enabled_flag = env_flag(enabled)
        self.presign_ttl = parse_ttl(presign_ttl)
        self.drop_blob_after_upload = env_flag(drop_blob_after_upload)

    @classmethod
    def from_env(cls, env=None):
        env = os.environ if env is None else env
        return cls(
            account_id=env.get("R2_ACCOUNT_ID", ""),
            access_key_id=env.get("R2_ACCESS_KEY_ID", ""),
            secret_access_key=env.get("R2_SECRET_ACCESS_KEY", ""),
            bucket=env.get("R2_BUCKET", ""),
            enabled=env.get("R2_ENABLED", ""),
            presign_ttl=env.get("R2_PRESIGN_TTL", DEFAULT_PRESIGN_TTL),
            drop_blob_after_upload=env.get(
                "R2_DROP_BLOB_AFTER_UPLOAD", ""),
        )

    @property
    def configured(self):
        """All credentials present (regardless of the enable flag)."""
        return bool(self.account_id and self.access_key_id
                    and self.secret_access_key and self.bucket)

    @property
    def enabled(self):
        """R2 is used only when explicitly enabled AND configured.

        Adding credentials alone changes nothing; flipping
        R2_ENABLED=0 is the instant rollback to DB blobs.
        """
        return self.enabled_flag and self.configured

    def missing(self):
        """Names of unset credential env vars (for error messages)."""
        out = []
        for name, value in (
                ("R2_ACCOUNT_ID", self.account_id),
                ("R2_ACCESS_KEY_ID", self.access_key_id),
                ("R2_SECRET_ACCESS_KEY", self.secret_access_key),
                ("R2_BUCKET", self.bucket)):
            if not value:
                out.append(name)
        return out


def _quote(value):
    return urllib.parse.quote(str(value), safe="-_.~")


def _canonical_uri(bucket, key):
    # Path-style addressing: /<bucket>/<key>, each segment quoted.
    parts = [bucket] + [p for p in str(key).split("/") if p]
    return "/" + "/".join(_quote(p) for p in parts)


class R2Client:
    """Minimal signed S3 client for one R2 bucket.

    ``urlopen`` and ``now_fn`` are injectable for tests; production
    uses urllib with a bounded timeout so a hung R2 request cannot
    pin a web worker forever.
    """

    def __init__(self, config, urlopen=None, now_fn=None, timeout=30):
        if not config.configured:
            raise R2Error("R2 is not configured (missing "
                          + ", ".join(config.missing()) + ")")
        self.config = config
        self.host = f"{config.account_id}.r2.cloudflarestorage.com"
        self._urlopen = urlopen or urllib.request.urlopen
        self._now_fn = now_fn or (lambda: datetime.now(timezone.utc))
        self.timeout = timeout

    # ----- SigV4 core -----
    def _scope(self, datestamp):
        return f"{datestamp}/{REGION}/{SERVICE}/aws4_request"

    def _signing_key(self, datestamp):
        def sign(key, msg):
            return hmac.new(key, msg.encode(), hashlib.sha256).digest()
        k = sign(("AWS4" + self.config.secret_access_key).encode(),
                 datestamp)
        k = sign(k, REGION)
        k = sign(k, SERVICE)
        return sign(k, "aws4_request")

    def _signature(self, method, canonical_uri, query, headers,
                   payload_hash, amz_date, datestamp):
        """headers: dict of lowercase name -> value (must include host).
        query: dict of name -> value (unsigned params excluded)."""
        signed_names = sorted(headers)
        canonical_headers = "".join(
            f"{name}:{str(headers[name]).strip()}\n"
            for name in signed_names)
        canonical_query = "&".join(
            f"{_quote(k)}={_quote(query[k])}" for k in sorted(query))
        canonical_request = "\n".join([
            method, canonical_uri, canonical_query, canonical_headers,
            ";".join(signed_names), payload_hash])
        string_to_sign = "\n".join([
            "AWS4-HMAC-SHA256", amz_date, self._scope(datestamp),
            hashlib.sha256(canonical_request.encode()).hexdigest()])
        return hmac.new(self._signing_key(datestamp),
                        string_to_sign.encode(),
                        hashlib.sha256).hexdigest(), signed_names

    def _timestamps(self):
        now = self._now_fn()
        if now.tzinfo is None:
            now = now.replace(tzinfo=timezone.utc)
        now = now.astimezone(timezone.utc)
        return (now.strftime("%Y%m%dT%H%M%SZ"),
                now.strftime("%Y%m%d"))

    # ----- presigned GET -----
    def presigned_get_url(self, key, ttl=None, download_name=None,
                          content_type=None):
        """Short-lived signed GET URL for one object.

        Anyone holding the URL can fetch the object until it expires,
        so callers must do visibility checks BEFORE minting it and
        keep the TTL short (default 5 minutes).
        """
        ttl = parse_ttl(self.config.presign_ttl if ttl is None else ttl)
        amz_date, datestamp = self._timestamps()
        query = {
            "X-Amz-Algorithm": "AWS4-HMAC-SHA256",
            "X-Amz-Credential":
                f"{self.config.access_key_id}/{self._scope(datestamp)}",
            "X-Amz-Date": amz_date,
            "X-Amz-Expires": str(ttl),
            "X-Amz-SignedHeaders": "host",
            "X-Amz-Content-Sha256": "UNSIGNED-PAYLOAD",
        }
        if download_name:
            safe = os.path.basename(str(download_name)).replace('"', "")
            query["response-content-disposition"] = (
                f'attachment; filename="{safe}"')
        if content_type:
            query["response-content-type"] = str(content_type)
        uri = _canonical_uri(self.config.bucket, key)
        signature, _ = self._signature(
            "GET", uri, query, {"host": self.host},
            "UNSIGNED-PAYLOAD", amz_date, datestamp)
        query["X-Amz-Signature"] = signature
        qs = "&".join(f"{_quote(k)}={_quote(query[k])}"
                      for k in sorted(query))
        return f"https://{self.host}{uri}?{qs}"

    # ----- signed requests -----
    def _request(self, method, key, data=None, headers=None):
        """Signed request; returns (status, headers-dict, body).

        404 is returned, not raised, so HEAD can report 'missing'.
        Other HTTP errors raise R2Error without credential material.
        """
        amz_date, datestamp = self._timestamps()
        payload_hash = (hashlib.sha256(data).hexdigest()
                        if data else EMPTY_SHA256)
        hdrs = {"host": self.host, "x-amz-content-sha256": payload_hash,
                "x-amz-date": amz_date}
        for name, value in (headers or {}).items():
            hdrs[name.lower()] = str(value)
        uri = _canonical_uri(self.config.bucket, key)
        signature, signed_names = self._signature(
            method, uri, {}, hdrs, payload_hash, amz_date, datestamp)
        hdrs["authorization"] = (
            "AWS4-HMAC-SHA256 "
            f"Credential={self.config.access_key_id}/"
            f"{self._scope(datestamp)}, "
            f"SignedHeaders={';'.join(signed_names)}, "
            f"Signature={signature}")
        # urllib sets Host itself from the URL; sending our own copy
        # would duplicate it. The signed host value is identical.
        send_headers = {k: v for k, v in hdrs.items() if k != "host"}
        req = urllib.request.Request(
            f"https://{self.host}{uri}", data=data, method=method,
            headers=send_headers)
        try:
            with self._urlopen(req, timeout=self.timeout) as resp:
                body = resp.read() if method != "HEAD" else b""
                return (resp.status,
                        {k.lower(): v for k, v in resp.headers.items()},
                        body)
        except urllib.error.HTTPError as exc:
            if exc.code == 404:
                return 404, {}, b""
            raise R2Error(
                f"R2 {method} {key} failed: HTTP {exc.code}") from None
        except (urllib.error.URLError, OSError) as exc:
            raise R2Error(
                f"R2 {method} {key} failed: {exc.__class__.__name__}"
            ) from None

    def put_object(self, key, data, content_type="application/octet-stream",
                   sha256_hex=None):
        """Upload bytes, tagging the object with its SHA-256 as user
        metadata so a later HEAD can verify content identity."""
        digest = sha256_hex or hashlib.sha256(data).hexdigest()
        status, _, _ = self._request(
            "PUT", key, data=bytes(data), headers={
                "content-type": content_type,
                "content-length": str(len(data)),
                "x-amz-meta-sha256": digest,
            })
        if status not in (200, 201):
            raise R2Error(f"R2 PUT {key} failed: HTTP {status}")
        return key

    def head_object(self, key):
        """Object headers dict, or None when the object is absent."""
        status, headers, _ = self._request("HEAD", key)
        if status == 404:
            return None
        if status != 200:
            raise R2Error(f"R2 HEAD {key} failed: HTTP {status}")
        return headers

    def delete_object(self, key):
        """Delete one object. The app does not call this on listing
        deletion (content-addressed keys may be shared and blobs are
        the rollback path); it exists for manual orphan cleanup."""
        status, _, _ = self._request("DELETE", key)
        if status not in (200, 204, 404):
            raise R2Error(f"R2 DELETE {key} failed: HTTP {status}")
        return True

    def verify_object(self, key, size, sha256_hex):
        """True only when HEAD confirms size AND sha256 metadata.

        An object without our sha256 metadata (e.g. uploaded by hand)
        does not verify — callers re-PUT it (same content-addressed
        key, so the overwrite is the identical bytes) and re-check.
        """
        headers = self.head_object(key)
        if headers is None:
            return False
        try:
            length = int(headers.get("content-length", ""))
        except ValueError:
            return False
        meta = (headers.get("x-amz-meta-sha256") or "").strip().lower()
        return length == int(size) and meta == str(sha256_hex).lower()
