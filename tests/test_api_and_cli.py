from __future__ import annotations

import re
from pathlib import Path

import pytest
from alembic import command
from alembic.autogenerate import compare_metadata
from alembic.config import Config
from alembic.runtime.migration import MigrationContext
from fastapi.testclient import TestClient
from sqlalchemy import create_engine

from invoiceflow import cli
from invoiceflow.api import create_app
from invoiceflow.db import Base
from tests.conftest import TenantCtx

ROOT = Path(__file__).resolve().parents[1]


def test_openapi_documents_errors_and_auth(client: TestClient) -> None:
    spec = client.get("/openapi.json").json()
    assert "ErrorResponse" in spec["components"]["schemas"]
    assert spec["components"]["securitySchemes"]["APIKeyHeader"]["name"] == "X-API-Key"
    for path in (
        "/v1/customers",
        "/v1/invoices",
        "/v1/invoices/{invoice_id}",
        "/v1/invoices/{invoice_id}/issue",
        "/v1/invoices/{invoice_id}/void",
        "/v1/invoices/{invoice_id}/payments",
        "/v1/invoices/{invoice_id}/credit-notes",
        "/v1/payment-events",
        "/v1/reconciliation",
    ):
        assert path in spec["paths"], path
    payment = spec["paths"]["/v1/invoices/{invoice_id}/payments"]["post"]
    assert payment["responses"]["422"]["content"]["application/json"]["schema"]["$ref"].endswith(
        "ErrorResponse"
    )
    assert any(p["name"] == "Idempotency-Key" for p in payment["parameters"])


def test_health_and_framework_errors_use_error_schema(client: TestClient) -> None:
    assert client.get("/healthz").json() == {"status": "ok"}
    missing = client.get("/nope")
    assert missing.status_code == 404
    assert missing.json()["error"]["code"] == "not_found"
    wrong_method = client.delete("/healthz")
    assert wrong_method.status_code == 405
    assert wrong_method.json()["error"]["code"] == "method_not_allowed"


def test_malformed_ids_are_validation_errors(tenant: TenantCtx) -> None:
    response = tenant.get("/v1/invoices/not-a-uuid")
    assert response.status_code == 422
    assert set(response.json()["error"]) == {"code", "message", "details"}


def alembic_config() -> Config:
    config = Config(str(ROOT / "alembic.ini"))
    config.attributes["configure_logger"] = False
    return config


def test_migrations_match_models_and_round_trip(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    url = f"sqlite:///{tmp_path / 'migrated.db'}"
    monkeypatch.setenv("DATABASE_URL", url)
    command.upgrade(alembic_config(), "head")
    engine = create_engine(url)
    with engine.connect() as conn:
        diff = compare_metadata(
            MigrationContext.configure(conn, opts={"compare_type": True}), Base.metadata
        )
    engine.dispose()
    assert diff == []
    command.downgrade(alembic_config(), "base")


def test_cli_bootstrap_and_seed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    url = f"sqlite:///{tmp_path / 'cli.db'}"
    monkeypatch.setenv("DATABASE_URL", url)
    command.upgrade(alembic_config(), "head")
    with TestClient(create_app(database_url=url)) as client:
        _exercise_cli(client, capsys)


def _exercise_cli(client: TestClient, capsys: pytest.CaptureFixture[str]) -> None:
    cli.main(["create-tenant", "Bootstrap Ltd"])
    key = re.search(r"api_key:\s+(\S+)", capsys.readouterr().out)
    assert key
    assert client.get("/v1/invoices", headers={"X-API-Key": key.group(1)}).json()["data"] == []

    cli.main(["seed-demo"])
    out = capsys.readouterr().out
    demo_key = re.search(r"api_key:\s+(\S+)", out)
    assert demo_key
    headers = {"X-API-Key": demo_key.group(1)}
    invoices = client.get("/v1/invoices", headers=headers).json()["data"]
    assert sorted(i["status"] for i in invoices) == ["draft", "partially_paid"]
    assert client.get("/v1/reconciliation", headers=headers).json()["ok"] is True
