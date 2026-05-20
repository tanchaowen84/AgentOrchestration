import subprocess
import sys

from src.cli import main


class AcceptedClient:
    def deploy_agent(self, manifest):
        return {"deployment_id": "dep-123", "manifest": manifest}


class FailingClient:
    def deploy_agent(self, manifest):
        raise OSError("connection refused")


class RejectedClient:
    def deploy_agent(self, manifest):
        return {"error": 503, "message": "service unavailable"}


def write_manifest(tmp_path, content='{"name": "worker"}'):
    manifest = tmp_path / "manifest.json"
    manifest.write_text(content)
    return manifest


def test_deploy_success_returns_zero(tmp_path, monkeypatch):
    manifest = write_manifest(tmp_path)
    monkeypatch.setattr(main, "OrchestratorClient", AcceptedClient)

    assert main.cli(["deploy", str(manifest)]) == 0


def test_deploy_contact_failure_returns_nonzero(tmp_path, monkeypatch):
    manifest = write_manifest(tmp_path)
    monkeypatch.setattr(main, "OrchestratorClient", FailingClient)

    assert main.cli(["deploy", str(manifest)]) == 1


def test_deploy_rejected_response_returns_nonzero(tmp_path, monkeypatch):
    manifest = write_manifest(tmp_path)
    monkeypatch.setattr(main, "OrchestratorClient", RejectedClient)

    assert main.cli(["deploy", str(manifest)]) == 1


def test_deploy_missing_manifest_returns_usage_code(tmp_path):
    missing = tmp_path / "missing.json"

    assert main.cli(["deploy", str(missing)]) == 2


def test_deploy_invalid_manifest_returns_usage_code(tmp_path):
    manifest = write_manifest(tmp_path, "name: [unterminated")

    assert main.cli(["deploy", str(manifest)]) == 2


def test_deploy_non_mapping_manifest_returns_usage_code(tmp_path):
    manifest = write_manifest(tmp_path, '["worker"]')

    assert main.cli(["deploy", str(manifest)]) == 2


def test_module_entry_uses_cli_return_code(tmp_path):
    missing = tmp_path / "missing.json"

    result = subprocess.run(
        [sys.executable, "-m", "src.cli.main", "deploy", str(missing)],
        capture_output=True,
        text=True,
        timeout=10,
    )

    assert result.returncode == 2
