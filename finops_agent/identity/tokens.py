"""Verifies the user's access token.

In production the portal signs users in through the enterprise IdP, and the
runtime's JWT authorizer checks the token before agent code runs. Locally the
same checks run here: signature, issuer, audience and expiry. ``LocalIssuer``
plays the IdP for demos and tests; it never leaves the machine.

Two ways to run the API:

- **Identity provider** (``JwksVerifier``): tokens come from an OpenID Connect
  provider (Entra ID, Okta, Keycloak, Auth0, Cognito...). Its public keys are
  fetched from its JWKS URL and cached; a key the provider rotates in is fetched
  on first sight. Nothing here can issue a token.
- **Demo** (``LocalIssuer``): the API signs tokens itself for the preset demo
  users. With ``key_path`` the private key is kept in a file (created once, mode
  0600), so a restart or a second worker accepts the tokens already handed out.
"""

from __future__ import annotations

import hashlib
import os
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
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


# Only asymmetric algorithms: a verifier never holds a secret that could also sign.
ALLOWED_ALGORITHMS = frozenset({"RS256", "RS384", "RS512", "PS256", "ES256", "ES384"})


class JwtVerifier:
    def __init__(
        self,
        public_keys: dict[str, Any],
        *,
        issuer: str = DEFAULT_ISSUER,
        audience: str = DEFAULT_AUDIENCE,
        leeway_seconds: int = 30,
        algorithms: tuple[str, ...] = (ALGORITHM,),
        user_claim: str = "sub",
        groups_claim: str = "groups",
    ) -> None:
        unknown = set(algorithms) - ALLOWED_ALGORITHMS
        if unknown or not algorithms:
            raise ValueError(f"Algorithms not allowed: {sorted(unknown) or 'none given'}")
        self._public_keys = dict(public_keys)
        self._issuer = issuer
        self._audience = audience
        self._leeway = leeway_seconds
        self._algorithms = tuple(algorithms)
        self._user_claim = user_claim
        self._groups_claim = groups_claim

    def _key(self, key_id: str) -> Any:
        return self._public_keys.get(key_id)

    def verify(self, token: str) -> VerifiedIdentity:
        try:
            header = jwt.get_unverified_header(token)
        except jwt.PyJWTError as exc:
            raise InvalidToken("Token is not a well-formed JWT") from exc
        # The algorithms are fixed here. A token that names another one ("none",
        # or HS256 signed with the public key as the secret) is rejected.
        if header.get("alg") not in self._algorithms:
            raise InvalidToken("Token uses an algorithm that is not allowed")
        key = self._key(str(header.get("kid", "")))
        if key is None:
            raise InvalidToken("Token was signed by an unknown key")
        try:
            claims = jwt.decode(
                token,
                key,
                algorithms=list(self._algorithms),
                issuer=self._issuer,
                audience=self._audience,
                leeway=self._leeway,
                options={"require": ["exp", "iat", "iss", "aud", self._user_claim]},
            )
        except jwt.ExpiredSignatureError as exc:
            raise InvalidToken("Token has expired") from exc
        except jwt.InvalidAudienceError as exc:
            raise InvalidToken("Token is for a different audience") from exc
        except jwt.InvalidIssuerError as exc:
            raise InvalidToken("Token comes from an unknown issuer") from exc
        except jwt.PyJWTError as exc:
            raise InvalidToken("Token signature or claims are invalid") from exc
        groups = claims.get(self._groups_claim, [])
        if not isinstance(groups, list) or not all(isinstance(group, str) for group in groups):
            raise InvalidToken("Token groups claim is malformed")
        user_id = claims.get(self._user_claim)
        if not isinstance(user_id, str) or not user_id.strip():
            raise InvalidToken("Token has no user id")
        return VerifiedIdentity(
            user_id=user_id,
            groups=tuple(groups),
            token_id=str(claims.get("jti", "")),
            expires_at=int(claims["exp"]),
        )


class JwksVerifier(JwtVerifier):
    """Verifies tokens from an OpenID Connect provider, with keys from its JWKS URL.

    Keys are cached for ``cache_seconds``; a token signed by a key id not in the
    cache triggers one refetch (the provider rotated its keys), at most once per
    ``refetch_cooldown_seconds``, so tokens with made-up key ids cannot make the
    API hammer the provider. Fetch failures are reported as an invalid token,
    never as a crash, and never let a token through.
    """

    def __init__(
        self,
        jwks_url: str,
        *,
        cache_seconds: int = 600,
        refetch_cooldown_seconds: float = 30,
        **options: Any,
    ) -> None:
        super().__init__({}, **options)
        if not jwks_url.startswith("https://") and not jwks_url.startswith("http://127.0.0.1"):
            raise ValueError("The JWKS URL must use https")
        self._client = jwt.PyJWKClient(
            jwks_url,
            cache_jwk_set=True,
            lifespan=cache_seconds,
            timeout=10,
            cooldown_duration=refetch_cooldown_seconds,
        )

    def _key(self, key_id: str) -> Any:
        if not key_id:
            return None
        try:
            return self._client.get_signing_key(key_id).key
        except jwt.PyJWKClientError:
            return None


def _key_id(private_key: Any) -> str:
    """A key id derived from the public key: the same key always has the same id."""
    der = private_key.public_key().public_bytes(
        serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo
    )
    return f"local-{hashlib.sha256(der).hexdigest()[:12]}"


def load_or_create_key(path: Path) -> Any:
    """The demo signing key at ``path``; created (mode 0600) if the file does not exist."""
    if path.exists():
        return serialization.load_pem_private_key(path.read_bytes(), password=None)
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    )
    path.parent.mkdir(parents=True, exist_ok=True)
    # Written to a temporary name and renamed: two workers starting together end
    # up with one key, never with a half-written file.
    temporary = path.with_name(f".{path.name}.{uuid.uuid4().hex}")
    descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(descriptor, "wb") as handle:
        handle.write(pem)
    try:
        os.link(temporary, path)  # fails if another worker created it first
    except FileExistsError:
        pass
    finally:
        temporary.unlink()
    return serialization.load_pem_private_key(path.read_bytes(), password=None)


class LocalIssuer:
    """A stand-in identity provider. The key is in memory, or in ``key_path`` if given."""

    def __init__(
        self,
        *,
        issuer: str = DEFAULT_ISSUER,
        audience: str = DEFAULT_AUDIENCE,
        key_path: Path | str | None = None,
    ) -> None:
        self.issuer = issuer
        self.audience = audience
        if key_path is None:
            self._private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        else:
            self._private_key = load_or_create_key(Path(key_path))
        self.key_id = _key_id(self._private_key)

    @property
    def public_keys(self) -> dict[str, Any]:
        return {self.key_id: self._private_key.public_key()}

    def public_key_pem(self) -> bytes:
        return self._private_key.public_key().public_bytes(
            serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
        )

    def verifier(self) -> JwtVerifier:
        return JwtVerifier(self.public_keys, issuer=self.issuer, audience=self.audience)

    def jwks(self) -> dict[str, Any]:
        """The public key as a JSON Web Key Set, as an identity provider publishes it."""
        jwk = jwt.algorithms.RSAAlgorithm.to_jwk(self._private_key.public_key(), as_dict=True)
        return {"keys": [{**jwk, "kid": self.key_id, "use": "sig", "alg": ALGORITHM}]}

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
