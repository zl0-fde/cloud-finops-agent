"""Verifies the user's access token.

In production the portal signs users in through the enterprise IdP, and the
runtime's JWT authorizer checks the token before agent code runs. Locally the
same checks run here: signature, issuer, audience and expiry. ``LocalIssuer``
plays the IdP for demos and tests; it never leaves the machine.
"""

from __future__ import annotations

import time
import uuid
from dataclasses import dataclass
from typing import Any

import jwt
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

ALGORITHM = "RS256"
DEFAULT_ISSUER = "https://idp.local.test/finops"
DEFAULT_AUDIENCE = "finops-agent"


class InvalidToken(Exception):
    """The token failed verification. The message is safe to log."""


@dataclass(frozen=True)
class VerifiedIdentity:
    """Claims taken from a token whose signature and audience were checked."""

    user_id: str
    groups: tuple[str, ...]
    token_id: str
    expires_at: int


class JwtVerifier:
    def __init__(
        self,
        public_keys: dict[str, Any],
        *,
        issuer: str = DEFAULT_ISSUER,
        audience: str = DEFAULT_AUDIENCE,
        leeway_seconds: int = 30,
    ) -> None:
        self._public_keys = dict(public_keys)
        self._issuer = issuer
        self._audience = audience
        self._leeway = leeway_seconds

    def verify(self, token: str) -> VerifiedIdentity:
        try:
            header = jwt.get_unverified_header(token)
        except jwt.PyJWTError as exc:
            raise InvalidToken("Token is not a well-formed JWT") from exc
        # The algorithm is fixed here. A token that names another one ("none",
        # or HS256 signed with the public key as the secret) is rejected.
        if header.get("alg") != ALGORITHM:
            raise InvalidToken("Token uses an algorithm that is not allowed")
        key = self._public_keys.get(header.get("kid", ""))
        if key is None:
            raise InvalidToken("Token was signed by an unknown key")
        try:
            claims = jwt.decode(
                token,
                key,
                algorithms=[ALGORITHM],
                issuer=self._issuer,
                audience=self._audience,
                leeway=self._leeway,
                options={"require": ["exp", "iat", "iss", "aud", "sub"]},
            )
        except jwt.ExpiredSignatureError as exc:
            raise InvalidToken("Token has expired") from exc
        except jwt.InvalidAudienceError as exc:
            raise InvalidToken("Token is for a different audience") from exc
        except jwt.InvalidIssuerError as exc:
            raise InvalidToken("Token comes from an unknown issuer") from exc
        except jwt.PyJWTError as exc:
            raise InvalidToken("Token signature or claims are invalid") from exc
        groups = claims.get("groups", [])
        if not isinstance(groups, list) or not all(isinstance(group, str) for group in groups):
            raise InvalidToken("Token groups claim is malformed")
        return VerifiedIdentity(
            user_id=str(claims["sub"]),
            groups=tuple(groups),
            token_id=str(claims.get("jti", "")),
            expires_at=int(claims["exp"]),
        )


class LocalIssuer:
    """A stand-in identity provider with a key pair generated in memory."""

    def __init__(self, *, issuer: str = DEFAULT_ISSUER, audience: str = DEFAULT_AUDIENCE) -> None:
        self.issuer = issuer
        self.audience = audience
        self.key_id = f"local-{uuid.uuid4().hex[:8]}"
        self._private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)

    @property
    def public_keys(self) -> dict[str, Any]:
        return {self.key_id: self._private_key.public_key()}

    def public_key_pem(self) -> bytes:
        return self._private_key.public_key().public_bytes(
            serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
        )

    def verifier(self) -> JwtVerifier:
        return JwtVerifier(self.public_keys, issuer=self.issuer, audience=self.audience)

    def issue(
        self,
        user_id: str,
        groups: tuple[str, ...] = (),
        *,
        ttl_seconds: int = 3600,
        audience: str | None = None,
        issuer: str | None = None,
        now: float | None = None,
    ) -> str:
        issued_at = int(now if now is not None else time.time())
        claims = {
            "sub": user_id,
            "groups": list(groups),
            "iss": issuer or self.issuer,
            "aud": audience or self.audience,
            "iat": issued_at,
            "exp": issued_at + ttl_seconds,
            "jti": uuid.uuid4().hex,
        }
        return jwt.encode(
            claims, self._private_key, algorithm=ALGORITHM, headers={"kid": self.key_id}
        )
