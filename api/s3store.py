"""Minimal S3 (SigV4, path-style) get/put for durable console state.

Hetzner Object Storage is S3-compatible. Used to persist scheduler.json outside
the microVM rootfs (which is lost on every respawn). Pure stdlib + httpx; degrades
to no-op (returns None / False) when S3 is not configured or on any error, so the
caller keeps its local-file behaviour.
"""
import os, hashlib, hmac, datetime, httpx

def _cfg():
    ep = (os.getenv("S3_ENDPOINT", "") or "").strip().strip("'\"")
    return {
        "endpoint": ep.rstrip("/"),
        "key": (os.getenv("S3_ACCESS_KEY", "") or "").strip().strip("'\""),
        "secret": (os.getenv("S3_SECRET_KEY", "") or "").strip().strip("'\""),
        "region": (os.getenv("S3_REGION", "") or "us-east-1").strip().strip("'\"") or "us-east-1",
        "bucket": (os.getenv("S3_CONSOLE_BUCKET", "ori3com-agent-data") or "").strip().strip("'\""),
        "object": (os.getenv("S3_CONSOLE_KEY", "o3c-console/scheduler.json") or "").strip().strip("'\""),
    }

def enabled() -> bool:
    c = _cfg()
    return bool(c["endpoint"] and c["key"] and c["secret"] and c["bucket"])

def _sign(method: str, payload: bytes):
    c = _cfg()
    host = c["endpoint"].split("://", 1)[-1]
    uri = f"/{c['bucket']}/{c['object']}"
    now = datetime.datetime.utcnow()
    amzdate = now.strftime("%Y%m%dT%H%M%SZ")
    datestamp = now.strftime("%Y%m%d")
    payload_hash = hashlib.sha256(payload).hexdigest()
    canonical_headers = f"host:{host}\nx-amz-content-sha256:{payload_hash}\nx-amz-date:{amzdate}\n"
    signed_headers = "host;x-amz-content-sha256;x-amz-date"
    canonical_request = f"{method}\n{uri}\n\n{canonical_headers}\n{signed_headers}\n{payload_hash}"
    scope = f"{datestamp}/{c['region']}/s3/aws4_request"
    sts = "AWS4-HMAC-SHA256\n" + amzdate + "\n" + scope + "\n" + hashlib.sha256(canonical_request.encode()).hexdigest()
    def _hmac(k, m): return hmac.new(k, m.encode(), hashlib.sha256).digest()
    kdate = _hmac(("AWS4" + c["secret"]).encode(), datestamp)
    kregion = _hmac(kdate, c["region"])
    kservice = _hmac(kregion, "s3")
    ksign = _hmac(kservice, "aws4_request")
    sig = hmac.new(ksign, sts.encode(), hashlib.sha256).hexdigest()
    auth = (f"AWS4-HMAC-SHA256 Credential={c['key']}/{scope}, "
            f"SignedHeaders={signed_headers}, Signature={sig}")
    headers = {"Authorization": auth, "x-amz-date": amzdate,
               "x-amz-content-sha256": payload_hash, "Host": host}
    return f"{c['endpoint']}{uri}", headers

def get_bytes():
    if not enabled():
        return None
    try:
        url, headers = _sign("GET", b"")
        r = httpx.get(url, headers=headers, timeout=10)
        return r.content if r.status_code == 200 else None
    except Exception:
        return None

def put_bytes(data: bytes) -> bool:
    if not enabled():
        return False
    try:
        url, headers = _sign("PUT", data)
        r = httpx.put(url, headers=headers, content=data, timeout=10)
        return r.status_code in (200, 201)
    except Exception:
        return False
