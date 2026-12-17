"""Signing in through an identity provider (JWKS), and a demo key that survives restarts."""

import json
import os
import stat
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest
from fastapi.testclient import TestClient

from finops_agent.api.serve import OidcSettings, ServeSettings, create_served_app
from finops_agent.identity.seed import PROJECT_OWNER
from finops_agent.identity.tokens import InvalidToken, JwksVerifier, LocalIssuer

JULY = "How much did PRJ-0102 spend in July 2025?"


class Provider:
    """A stand-in OpenID Connect provider: it publishes its keys and can rotate them."""

    def __init__(self) -> None:
        self.issuer = "http://127.0.0.1"  # replaced once the port is known
        self.keys = [LocalIssuer(audience="finops-agent")]
        self.fetches = 0
        provider = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):  # noqa: N802
                provider.fetches += 1
                body = json.dumps(
                    {"keys": [k for issuer in provider.keys for k in issuer.jwks()["keys"]]}
                ).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        self.server = HTTPServer(("127.0.0.1", 0), Handler)
        self.issuer = f"http://127.0.0.1:{self.server.server_port}"
        self.jwks_url = f"{self.issuer}/.well-known/jwks.json"
        for key in self.keys:
            key.issuer = self.issuer
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def rotate(self) -> LocalIssuer:
        new = LocalIssuer(issuer=self.issuer, audience="finops-agent")
        self.keys.append(new)
        return new

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()


@pytest.fixture
def provider():
    server = Provider()
    yield server
    server.close()


def test_tokens_are_checked_against_the_providers_published_keys(provider):
    verifier = JwksVerifier(
        provider.jwks_url,
        issuer=provider.issuer,
        audience="finops-agent",
        refetch_cooldown_seconds=0,
    )
    token = provider.keys[0].issue("fiona.tan", ("grp-finance-nch",))
    identity = verifier.verify(token)
    assert (identity.user_id, identity.groups) == ("fiona.tan", ("grp-finance-nch",))

    # A key rotated in after the cache was filled is fetched on first sight.
    rotated = provider.rotate().issue("fiona.tan")
    assert verifier.verify(rotated).user_id == "fiona.tan"

    # A key the provider never published, another issuer or audience: refused.
    with pytest.raises(InvalidToken, match="unknown key"):
        verifier.verify(LocalIssuer(issuer=provider.issuer).issue("fiona.tan"))
    fetched = provider.fetches
    cautious = JwksVerifier(provider.jwks_url, issuer=provider.issuer, audience="finops-agent")
    cautious.verify(token)
    for _ in range(5):  # made-up key ids do not make it refetch each time
        with pytest.raises(InvalidToken):
            cautious.verify(LocalIssuer(issuer=provider.issuer).issue("fiona.tan"))
    assert provider.fetches - fetched <= 2
    with pytest.raises(InvalidToken, match="issuer"):
        verifier.verify(provider.keys[0].issue("fiona.tan", issuer="https://evil.example"))
    with pytest.raises(InvalidToken, match="audience"):
        verifier.verify(provider.keys[0].issue("fiona.tan", audience="another-app"))


def test_a_provider_that_cannot_be_reached_lets_nothing_through(provider):
    verifier = JwksVerifier(provider.jwks_url, issuer=provider.issuer, audience="finops-agent")
    token = provider.keys[0].issue("fiona.tan")
    provider.close()
    with pytest.raises(InvalidToken):
        verifier.verify(token)


def test_claim_names_can_follow_the_provider():
    issuer = LocalIssuer()
    import jwt

    claims = {
        "sub": "0b7e-guid",
        "preferred_username": "fiona.tan",
        "roles": ["grp-x"],
        "iss": issuer.issuer,
        "aud": issuer.audience,
        "iat": 1,
        "exp": 4102444800,
    }
    token = jwt.encode(claims, issuer._private_key, algorithm="RS256",
                       headers={"kid": issuer.key_id})  # fmt: skip
    from finops_agent.identity.tokens import JwtVerifier

    verifier = JwtVerifier(issuer.public_keys, user_claim="preferred_username",
                           groups_claim="roles")  # fmt: skip
    identity = verifier.verify(token)
    assert (identity.user_id, identity.groups) == ("fiona.tan", ("grp-x",))
    with pytest.raises(ValueError):
        JwtVerifier({}, algorithms=("HS256",))
    with pytest.raises(ValueError):
        JwksVerifier("http://idp.example/jwks")  # plain http to a remote host


def test_the_demo_key_is_kept_in_a_private_file_and_reused(tmp_path):
    path = tmp_path / "keys" / "signing.pem"
    first = LocalIssuer(key_path=path)
    assert stat.S_IMODE(os.stat(path).st_mode) == 0o600
    token = first.issue("fiona.tan")
    second = LocalIssuer(key_path=path)  # a restart, or a second worker
    assert second.key_id == first.key_id
    assert second.verifier().verify(token).user_id == "fiona.tan"
    assert LocalIssuer().key_id != first.key_id


def test_a_restarted_api_accepts_the_tokens_it_handed_out(gold_path, tmp_path):
    env = {
        "FINOPS_GOLD_PATH": str(gold_path),
        "FINOPS_STORE_URL": str(tmp_path / "finops.db"),
        "FINOPS_DEMO_LOGIN": "1",
        "FINOPS_WEB_DIR": str(tmp_path / "no-ui"),
    }
    with TestClient(create_served_app(env)) as client:
        assert client.get("/v1/auth/config").json() == {"mode": "demo"}
        token = client.post("/demo/login", json={"user_id": "omar.lim"}).json()["access_token"]
    with TestClient(create_served_app(env)) as client:
        answer = client.post(
            "/v1/questions", json={"question": JULY}, headers={"Authorization": f"Bearer {token}"}
        )
        assert answer.status_code == 200 and answer.json()["outcome"] == "answered"


def test_the_api_signs_in_through_the_provider_and_has_no_demo_login(gold_path, tmp_path, provider):
    env = {
        "FINOPS_GOLD_PATH": str(gold_path),
        "FINOPS_STORE_URL": str(tmp_path / "finops.db"),
        "FINOPS_WEB_DIR": str(tmp_path / "no-ui"),
        "FINOPS_OIDC_ISSUER": provider.issuer,
        "FINOPS_OIDC_CLIENT_ID": "finops-agent",
    }
    settings = ServeSettings.from_env(env)
    assert settings.signing_key_path is None
    with TestClient(create_served_app(env)) as client:
        assert client.get("/v1/auth/config").json() == {
            "mode": "oidc",
            "issuer": provider.issuer,
            "client_id": "finops-agent",
            "scope": "openid profile email",
            "audience": "finops-agent",
        }
        assert client.get("/demo/users").status_code in (404, 405)
        token = provider.keys[0].issue(PROJECT_OWNER.user_id, PROJECT_OWNER.groups)
        answer = client.post(
            "/v1/questions", json={"question": JULY}, headers={"Authorization": f"Bearer {token}"}
        )
        assert answer.json()["outcome"] == "answered"
        # A token the API's own demo key signed is worthless here.
        demo = client.app.state.runtime.token_for(PROJECT_OWNER)
        refused = client.post(
            "/v1/questions", json={"question": JULY}, headers={"Authorization": f"Bearer {demo}"}
        )
        assert refused.status_code == 401


def test_provider_settings_are_checked_at_start_up():
    assert OidcSettings.from_env({}) is None
    with pytest.raises(ValueError, match="CLIENT_ID"):
        OidcSettings.from_env({"FINOPS_OIDC_ISSUER": "https://idp.example"})
    with pytest.raises(ValueError, match="DEMO_LOGIN"):
        ServeSettings.from_env(
            {
                "FINOPS_OIDC_ISSUER": "https://idp.example",
                "FINOPS_OIDC_CLIENT_ID": "c",
                "FINOPS_DEMO_LOGIN": "1",
            }
        )
    settings = OidcSettings.from_env(
        {"FINOPS_OIDC_ISSUER": "https://idp.example/", "FINOPS_OIDC_CLIENT_ID": "c"}
    )
    assert settings.jwks_url == "https://idp.example/.well-known/jwks.json"
