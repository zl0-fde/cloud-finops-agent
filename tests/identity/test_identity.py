import base64
import json
import time

import jwt
import pytest

from finops_agent.identity.directory import CallerAuthenticator, NotAuthorized, PermissionDirectory
from finops_agent.identity.seed import (
    ADMIN,
    CLOUD_ENGINEER,
    FINANCE_ANALYST,
    NO_ACCESS,
    PROJECT_OWNER,
    seed_access,
)
from finops_agent.identity.tokens import InvalidToken, LocalIssuer, VerifiedIdentity
from finops_agent.persistence.store import Store


@pytest.fixture(scope="module")
def issuer() -> LocalIssuer:
    return LocalIssuer()


def test_valid_token_yields_user_and_groups(issuer):
    identity = issuer.verifier().verify(issuer.issue("fiona.tan", ("grp-finance-nch",)))
    assert identity.user_id == "fiona.tan"
    assert identity.groups == ("grp-finance-nch",)
    assert identity.expires_at > time.time()


def test_expired_token_is_rejected(issuer):
    token = issuer.issue("fiona.tan", now=time.time() - 7200, ttl_seconds=3600)
    with pytest.raises(InvalidToken, match="expired"):
        issuer.verifier().verify(token)


def test_wrong_audience_and_issuer_are_rejected(issuer):
    with pytest.raises(InvalidToken, match="audience"):
        issuer.verifier().verify(issuer.issue("fiona.tan", audience="another-app"))
    with pytest.raises(InvalidToken, match="issuer"):
        issuer.verifier().verify(issuer.issue("fiona.tan", issuer="https://evil.test"))


def test_token_signed_by_another_key_is_rejected(issuer):
    stranger = LocalIssuer()
    with pytest.raises(InvalidToken, match="unknown key"):
        issuer.verifier().verify(stranger.issue("fiona.tan"))
    # Same key id, different key: the signature check fails.
    stranger.key_id = issuer.key_id
    with pytest.raises(InvalidToken, match="signature"):
        issuer.verifier().verify(stranger.issue("fiona.tan"))


def test_tampered_payload_is_rejected(issuer):
    header, payload, signature = issuer.issue("nora.new").split(".")
    claims = json.loads(base64.urlsafe_b64decode(payload + "=="))
    claims["sub"] = "ada.admin"
    forged = base64.urlsafe_b64encode(json.dumps(claims).encode()).rstrip(b"=").decode()
    with pytest.raises(InvalidToken):
        issuer.verifier().verify(f"{header}.{forged}.{signature}")


def test_unsigned_and_symmetric_tokens_are_rejected(issuer):
    claims = {
        "sub": "ada.admin",
        "iss": issuer.issuer,
        "aud": issuer.audience,
        "iat": int(time.time()),
        "exp": int(time.time()) + 600,
    }
    unsigned = jwt.encode(claims, key=None, algorithm="none", headers={"kid": issuer.key_id})
    with pytest.raises(InvalidToken, match="algorithm"):
        issuer.verifier().verify(unsigned)
    # Signing with a shared secret must not pass as an RS256 token.
    symmetric = jwt.encode(claims, "a" * 40, algorithm="HS256", headers={"kid": issuer.key_id})
    with pytest.raises(InvalidToken, match="algorithm"):
        issuer.verifier().verify(symmetric)
    with pytest.raises(InvalidToken, match="well-formed"):
        issuer.verifier().verify("not-a-token")


@pytest.fixture
def directory() -> PermissionDirectory:
    store = Store()
    seed_access(store)
    return PermissionDirectory(store)


def identity(user) -> VerifiedIdentity:
    return VerifiedIdentity(user.user_id, user.groups, "jti", 0)


def test_scope_comes_from_the_grant_table(directory):
    finance = directory.principal_for(identity(FINANCE_ANALYST))
    assert (finance.role, finance.scope.department_codes) == ("finance_analyst", ("NCH-DIGI",))
    owner = directory.principal_for(identity(PROJECT_OWNER))
    assert (owner.role, owner.scope.project_ids) == ("manager", ("PRJ-0102",))
    assert directory.principal_for(identity(ADMIN)).scope.all_data is True
    engineer = directory.principal_for(identity(CLOUD_ENGINEER))
    assert engineer.scope.department_codes == ("EBH-CLIN", "GRI-RSCH", "RGH-CLIN")


def test_grants_from_user_and_groups_are_combined(directory):
    both = VerifiedIdentity("omar.lim", ("grp-finance-nch", "grp-finops-admin"), "jti", 0)
    principal = directory.principal_for(both)
    assert principal.role == "admin"  # the most privileged role among the grants
    assert principal.scope.all_data is True
    assert principal.scope.project_ids == ("PRJ-0102",)


def test_user_without_grants_is_not_authorized(directory):
    with pytest.raises(NotAuthorized):
        directory.principal_for(identity(NO_ACCESS))
    # A group claim that the table does not know grants nothing.
    with pytest.raises(NotAuthorized):
        directory.principal_for(VerifiedIdentity("nora.new", ("grp-made-up-admins",), "jti", 0))


def test_role_without_any_scope_is_not_authorized():
    store = Store()
    store.grant("user", "role.only", role="manager")
    with pytest.raises(NotAuthorized, match="department or project"):
        PermissionDirectory(store).principal_for(VerifiedIdentity("role.only", (), "jti", 0))


def test_authenticator_needs_a_token(issuer, directory):
    authenticator = CallerAuthenticator(issuer.verifier(), directory)
    with pytest.raises(InvalidToken):
        authenticator.principal(None)
    token = issuer.issue(ADMIN.user_id, ADMIN.groups)
    assert authenticator.principal(token).role == "admin"
