"""Turns a verified identity into business permissions.

The token says who the user is. The access-grant table says which departments
and projects that user may see. Both the agent and every tool server resolve
permissions through this one class, so a tool never trusts a scope that came
from the model or from the request text.
"""

from __future__ import annotations

from finops_agent.contracts.principal import DataScope, Principal, Role
from finops_agent.identity.tokens import InvalidToken, JwtVerifier, VerifiedIdentity
from finops_agent.persistence.store import Store

# When several grants name a role, the most privileged one applies.
_ROLE_PRECEDENCE: tuple[Role, ...] = ("admin", "manager", "finance_analyst", "cloud_engineer")


class NotAuthorized(Exception):
    """The user is known but has no access to this application."""


class PermissionDirectory:
    def __init__(self, store: Store) -> None:
        self._store = store

    def principal_for(self, identity: VerifiedIdentity) -> Principal:
        grants = self._store.grants_for(identity.user_id, identity.groups)
        roles = {grant["role"] for grant in grants if grant["role"]}
        role = next((candidate for candidate in _ROLE_PRECEDENCE if candidate in roles), None)
        if role is None:
            raise NotAuthorized("No role is assigned to this user")
        departments: list[str] = []
        projects: list[str] = []
        for grant in grants:
            departments.extend(grant["department_codes"])
            projects.extend(grant["project_ids"])
        scope = DataScope(
            all_data=any(grant["all_data"] for grant in grants),
            department_codes=tuple(sorted(set(departments))),
            project_ids=tuple(sorted(set(projects))),
        )
        if scope.is_empty:
            raise NotAuthorized("No department or project is assigned to this user")
        return Principal(user_id=identity.user_id, role=role, scope=scope, groups=identity.groups)


class CallerAuthenticator:
    """Token in, principal out. Used at the API edge and inside each tool server."""

    def __init__(self, verifier: JwtVerifier, directory: PermissionDirectory) -> None:
        self._verifier = verifier
        self._directory = directory

    def identity(self, token: str) -> VerifiedIdentity:
        return self._verifier.verify(token)

    def principal(self, token: str | None) -> Principal:
        if not token:
            raise InvalidToken("No access token was provided")
        return self._directory.principal_for(self._verifier.verify(token))
