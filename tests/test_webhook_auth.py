from datetime import datetime, timedelta, timezone

from fastapi.testclient import TestClient

from src.api.auth import IntegrationCredential, integration_auth_service
from src.api.server import create_app


def _client():
    integration_auth_service.reset()
    return TestClient(create_app())


def _credential(**overrides):
    now = datetime.now(timezone.utc)
    data = {
        "token": "valid-token",
        "user_id": "user-123",
        "workspace_id": "workspace-123",
        "workspace_role": "admin",
        "scopes": {"webhooks:manage"},
        "expires_at": now + timedelta(minutes=15),
        "revoked": False,
        "user_disabled": False,
    }
    data.update(overrides)
    credential = IntegrationCredential(**data)
    integration_auth_service.register(credential)
    return credential


def _manage_webhook(client, token=None, session_token=None):
    headers = {}
    if token is not None:
        headers["Authorization"] = f"Bearer {token}"
    if session_token is not None:
        headers["X-Integration-Session"] = session_token
    return client.post(
        "/api/v2/integrations/integration-123/webhooks",
        json={"target_url": "https://example.com/webhooks/events"},
        headers=headers,
    )


def test_stale_integration_auth_is_rejected():
    client = _client()
    _credential(stale=True)

    response = _manage_webhook(client, token="valid-token")

    assert response.status_code == 401


def test_expired_integration_auth_is_rejected():
    client = _client()
    _credential(expires_at=datetime.now(timezone.utc) - timedelta(seconds=1))

    response = _manage_webhook(client, token="valid-token")

    assert response.status_code == 401


def test_revoked_integration_auth_is_rejected():
    client = _client()
    _credential(revoked=True)

    response = _manage_webhook(client, token="valid-token")

    assert response.status_code == 403


def test_anonymous_webhook_management_is_rejected():
    client = _client()

    response = _manage_webhook(client)

    assert response.status_code == 401


def test_malformed_webhook_auth_is_rejected():
    client = _client()

    response = client.post(
        "/api/v2/integrations/integration-123/webhooks",
        json={"target_url": "https://example.com/webhooks/events"},
        headers={"Authorization": "Token bad"},
    )

    assert response.status_code == 401


def test_missing_webhook_scope_is_rejected():
    client = _client()
    _credential(scopes={"integrations:read"})

    response = _manage_webhook(client, token="valid-token")

    assert response.status_code == 403


def test_insufficient_workspace_role_is_rejected():
    client = _client()
    _credential(workspace_role="viewer")

    response = _manage_webhook(client, token="valid-token")

    assert response.status_code == 403


def test_disabled_user_is_rejected_for_webhook_management():
    client = _client()
    _credential(user_disabled=True)

    response = _manage_webhook(client, token="valid-token")

    assert response.status_code == 403


def test_disabled_integration_is_rejected_for_webhook_management():
    client = _client()
    _credential(disabled=True)

    response = _manage_webhook(client, token="valid-token")

    assert response.status_code == 403


def test_workspace_manager_can_manage_webhook_with_bearer_token():
    client = _client()
    _credential()

    response = _manage_webhook(client, token="valid-token")

    assert response.status_code == 200
    assert response.json()["status"] == "configured"
    assert response.json()["workspace_id"] == "workspace-123"


def test_workspace_manager_can_manage_webhook_with_session_header():
    client = _client()
    _credential(token="session-token", workspace_role="owner")

    response = _manage_webhook(client, session_token="session-token")

    assert response.status_code == 200
    assert response.json()["status"] == "configured"
