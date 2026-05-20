"""Authentication helpers for integration routes."""

from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Dict, Optional, Set

from fastapi import HTTPException, Request, status


WEBHOOK_MANAGE_SCOPE = "webhooks:manage"
WEBHOOK_MANAGER_ROLES = {"admin", "owner"}


@dataclass
class IntegrationCredential:
    token: str
    user_id: str
    workspace_id: str
    workspace_role: str
    scopes: Set[str] = field(default_factory=set)
    expires_at: Optional[datetime] = None
    revoked: bool = False
    stale: bool = False
    disabled: bool = False
    user_disabled: bool = False
    integration_disabled: bool = False


class IntegrationAuthService:
    def __init__(self):
        self._credentials: Dict[str, IntegrationCredential] = {}

    def register(self, credential: IntegrationCredential) -> None:
        self._credentials[credential.token] = credential

    def reset(self) -> None:
        self._credentials.clear()

    def authorize_webhook_management(
        self, request: Request
    ) -> IntegrationCredential:
        token = self._extract_token(request)
        credential = self._credentials.get(token)
        if credential is None:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Unauthorized",
            )

        if self._is_stale(credential):
            self._credentials.pop(token, None)
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Unauthorized",
            )

        if (
            credential.revoked
            or credential.disabled
            or credential.user_disabled
            or credential.integration_disabled
        ):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Forbidden",
            )

        if WEBHOOK_MANAGE_SCOPE not in credential.scopes:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Forbidden",
            )

        if credential.workspace_role not in WEBHOOK_MANAGER_ROLES:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Forbidden",
            )

        return credential

    def _extract_token(self, request: Request) -> str:
        auth_header = request.headers.get("authorization", "")
        if auth_header:
            scheme, _, value = auth_header.partition(" ")
            if scheme.lower() != "bearer" or not value.strip():
                raise HTTPException(
                    status_code=status.HTTP_401_UNAUTHORIZED,
                    detail="Unauthorized",
                )
            return value.strip()

        session_token = (
            request.headers.get("x-integration-session")
            or request.headers.get("x-integration-session-token")
            or ""
        ).strip()
        if not session_token:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Unauthorized",
            )
        return session_token

    def _is_stale(self, credential: IntegrationCredential) -> bool:
        if credential.stale:
            return True

        if credential.expires_at is None:
            return False

        expires_at = credential.expires_at
        if expires_at.tzinfo is None:
            expires_at = expires_at.replace(tzinfo=timezone.utc)
        return expires_at <= datetime.now(timezone.utc)


integration_auth_service = IntegrationAuthService()


def require_webhook_management(request: Request) -> IntegrationCredential:
    return integration_auth_service.authorize_webhook_management(request)
