"""Single sign-on with any OpenID Connect provider (authorization code flow with PKCE).

A successful sign-in issues a short-lived API key named ``SSO: <email>`` and sends the
browser back to the console with the key in the URL fragment, which never reaches servers.

The ID token arrives directly from the provider's token endpoint over TLS, authenticated
with the client secret, so its claims are validated (issuer, audience, expiry, nonce)
without verifying its signature, as OpenID Connect Core 1.0 section 3.1.3.7 permits.
"""

from __future__ import annotations

import base64
import hashlib
import json
import secrets
import time
from typing import Any
from urllib.parse import urlencode, urlsplit

import httpx2

from si.config import settings

STATE_TTL = 600
DISCOVERY_TTL = 3600
CLOCK_SKEW = 120
COOKIE = "si_sso"
# Tests replace this with an httpx2.MockTransport.
transport: Any = None
_discovery: dict[str, Any] = {}


class SSOError(ValueError):
    pass


def _client() -> httpx2.AsyncClient:
    return httpx2.AsyncClient(timeout=10, transport=transport, follow_redirects=False)


async def discover() -> dict[str, Any]:
    cached = _discovery.get(settings.oidc_issuer)
    if cached and cached["expires"] > time.monotonic():
        return cached["document"]
    async with _client() as client:
        response = await client.get(settings.oidc_issuer + "/.well-known/openid-configuration")
    if response.status_code != 200:
        raise SSOError("Identity provider discovery failed")
    document = response.json()
    if document.get("issuer", "").rstrip("/") != settings.oidc_issuer:
        raise SSOError("Identity provider issuer mismatch")
    for name in ("authorization_endpoint", "token_endpoint"):
        url = urlsplit(str(document.get(name, "")))
        if url.scheme not in {"https", "http"} or (settings.production and url.scheme != "https"):
            raise SSOError(f"Identity provider {name} is invalid")
    _discovery[settings.oidc_issuer] = {"document": document,
                                       "expires": time.monotonic() + DISCOVERY_TTL}
    return document


def _challenge(verifier: str) -> str:
    digest = hashlib.sha256(verifier.encode()).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode()


def _binding(state: str) -> str:
    return hashlib.sha256(f"si-sso:{state}".encode()).hexdigest()


async def login_url(redis: Any, project: str | None = None) -> tuple[str, str]:
    """The provider's sign-in URL, and the cookie value that binds it to this browser."""
    document = await discover()
    state, nonce, verifier = (secrets.token_urlsafe(32) for _ in range(3))
    await redis.set(f"si:sso:{state}", json.dumps(
        {"nonce": nonce, "verifier": verifier, "project": project}),
                    ex=STATE_TTL)
    query = urlencode({
        "response_type": "code", "client_id": settings.oidc_client_id,
        "redirect_uri": settings.oidc_redirect_uri, "scope": "openid email profile",
        "state": state, "nonce": nonce,
        "code_challenge": _challenge(verifier), "code_challenge_method": "S256",
    })
    separator = "&" if "?" in document["authorization_endpoint"] else "?"
    return f"{document['authorization_endpoint']}{separator}{query}", _binding(state)


def decode_claims(token: str) -> dict[str, Any]:
    parts = token.split(".")
    if len(parts) != 3:
        raise SSOError("Malformed ID token")
    try:
        payload = base64.urlsafe_b64decode(parts[1] + "=" * (-len(parts[1]) % 4))
        claims = json.loads(payload)
    except ValueError as exc:
        raise SSOError("Malformed ID token") from exc
    if not isinstance(claims, dict):
        raise SSOError("Malformed ID token")
    return claims


def check_claims(claims: dict[str, Any], nonce: str) -> str:
    """Validate the ID token claims and return the user's normalised email."""
    if str(claims.get("iss", "")).rstrip("/") != settings.oidc_issuer:
        raise SSOError("ID token issuer mismatch")
    audience = claims.get("aud")
    audiences = audience if isinstance(audience, list) else [audience]
    if settings.oidc_client_id not in audiences:
        raise SSOError("ID token audience mismatch")
    if len(audiences) > 1 and claims.get("azp") != settings.oidc_client_id:
        raise SSOError("ID token authorized party mismatch")
    expires = claims.get("exp")
    if not isinstance(expires, int | float) or expires + CLOCK_SKEW < time.time():
        raise SSOError("ID token expired")
    if not secrets.compare_digest(str(claims.get("nonce", "")), nonce):
        raise SSOError("ID token nonce mismatch")
    email = str(claims.get("email") or "").strip().lower()
    if not email or "@" not in email:
        raise SSOError("Identity provider returned no email address")
    if claims.get("email_verified") is not True:
        raise SSOError("Email address is not verified")
    return email


def is_admin(email: str) -> bool:
    return email in settings.oidc_admin_emails


def role_for(email: str) -> str:
    """The SI role for an email, or raise when the account may not sign in."""
    if is_admin(email):
        return "admin"
    if email.rpartition("@")[2] in settings.oidc_allowed_domains:
        return settings.oidc_role
    raise SSOError("This account is not allowed to sign in")


async def complete(redis: Any, code: str, state: str, binding: str | None,
                   ) -> tuple[str, str | None]:
    """Exchange the authorization code; return the verified email and the requested project."""
    if not binding or not secrets.compare_digest(binding, _binding(state)):
        raise SSOError("Sign-in must finish in the browser that started it; start again")
    raw = await redis.getdel(f"si:sso:{state}")
    if raw is None:
        raise SSOError("Sign-in expired or was already used; start again")
    pending = json.loads(raw)
    document = await discover()
    async with _client() as client:
        response = await client.post(document["token_endpoint"], data={
            "grant_type": "authorization_code", "code": code,
            "redirect_uri": settings.oidc_redirect_uri, "client_id": settings.oidc_client_id,
            "client_secret": settings.oidc_client_secret, "code_verifier": pending["verifier"],
        }, headers={"Accept": "application/json"})
    if response.status_code != 200:
        raise SSOError("Identity provider rejected the sign-in")
    token = response.json().get("id_token")
    if not isinstance(token, str):
        raise SSOError("Identity provider returned no ID token")
    email = check_claims(decode_claims(token), pending["nonce"])
    return email, pending.get("project")
