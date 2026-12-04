"""Clerk auth guard for the o3c console.

Reuses the org's existing Clerk instance (clerk.ori3com.cloud — same as chat/platform),
so the admin account (kurushi9000@gmail.com) works out of the box. Session JWTs are
verified against Clerk's JWKS (RS256). A service token bypass lets trusted automation
(agents, autoscaler, MCP) keep calling the API without a browser session.
"""
import os
import jwt
from jwt import PyJWKClient
from fastapi import Request, HTTPException

CLERK_ISSUER = os.getenv("CLERK_ISSUER", "https://clerk.ori3com.cloud").rstrip("/")
CLERK_PUBLISHABLE_KEY = os.getenv("CLERK_PUBLISHABLE_KEY", "") or os.getenv("NEXT_PUBLIC_CLERK_PUBLISHABLE_KEY", "")
AUTH_ENABLED = os.getenv("CLERK_AUTH_ENABLED", "1") == "1"
SERVICE_TOKEN = os.getenv("O3C_SERVICE_TOKEN", "")  # shared secret for trusted automation

# Unauthenticated paths: SPA shell + health + the public config the SPA needs to boot Clerk.
PUBLIC_PATHS = ("/api/health", "/api/public-config", "/healthz")

_jwk_client = None
def _jwks():
    global _jwk_client
    if _jwk_client is None:
        _jwk_client = PyJWKClient(f"{CLERK_ISSUER}/.well-known/jwks.json")
    return _jwk_client

def _token_from(request: Request):
    h = request.headers.get("Authorization", "")
    if h.startswith("Bearer "):
        return h[7:]
    return request.cookies.get("__session")

def verify_request(request: Request) -> dict:
    """Return the Clerk claims for the request, or raise 401."""
    if SERVICE_TOKEN and request.headers.get("X-O3C-Service-Token") == SERVICE_TOKEN:
        return {"sub": "service", "service": True}
    tok = _token_from(request)
    if not tok:
        raise HTTPException(401, "authentication required")
    try:
        signing_key = _jwks().get_signing_key_from_jwt(tok).key
        claims = jwt.decode(
            tok, signing_key, algorithms=["RS256"],
            issuer=CLERK_ISSUER, options={"verify_aud": False, "verify_exp": True},
        )
        return claims
    except Exception as e:
        raise HTTPException(401, f"invalid session: {e}")

def is_public(path: str) -> bool:
    return path.rstrip("/") in [p.rstrip("/") for p in PUBLIC_PATHS] or path.startswith(("/assets", "/static"))
