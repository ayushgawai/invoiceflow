from __future__ import annotations

import uuid
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine
from sqlalchemy.orm import Session, sessionmaker

from invoiceflow.api import create_app
from invoiceflow.db import Base, make_engine, make_sessionmaker
from invoiceflow.tenancy import create_tenant


@dataclass
class TenantCtx:
    id: uuid.UUID
    api_key: str
    client: TestClient

    @property
    def headers(self) -> dict[str, str]:
        return {"X-API-Key": self.api_key}

    def post(self, url: str, json: Any = None, **headers: str) -> Any:
        return self.client.post(url, json=json, headers={**self.headers, **headers})

    def get(self, url: str, **params: Any) -> Any:
        return self.client.get(url, params=params, headers=self.headers)

    def patch(self, url: str, json: Any) -> Any:
        return self.client.patch(url, json=json, headers=self.headers)

    def customer(self, name: str = "Acme Corp") -> str:
        response = self.post("/v1/customers", {"name": name})
        assert response.status_code == 201, response.text
        return str(response.json()["id"])

    def invoice(self, *, issue: bool = False, currency: str = "USD", **overrides: Any) -> Any:
        body = {
            "customer_id": self.customer(),
            "currency": currency,
            "lines": [{"description": "Consulting", "quantity": "2", "unit_price_minor": 5000}],
            **overrides,
        }
        response = self.post("/v1/invoices", body)
        assert response.status_code == 201, response.text
        invoice = response.json()
        if issue:
            response = self.post(f"/v1/invoices/{invoice['id']}/issue")
            assert response.status_code == 200, response.text
            invoice = response.json()
        return invoice

    def pay(
        self, invoice_id: str, amount: int, key: str | None = None, currency: str = "USD"
    ) -> Any:
        return self.post(
            f"/v1/invoices/{invoice_id}/payments",
            {"amount_minor": amount, "currency": currency},
            **{"Idempotency-Key": key or str(uuid.uuid4())},
        )


@pytest.fixture
def engine(tmp_path: Path) -> Iterator[Engine]:
    engine = make_engine(f"sqlite:///{tmp_path / 'test.db'}")
    Base.metadata.create_all(engine)
    yield engine
    engine.dispose()


@pytest.fixture
def session_factory(engine: Engine) -> sessionmaker[Session]:
    return make_sessionmaker(engine)


@pytest.fixture
def client(engine: Engine) -> TestClient:
    return TestClient(create_app(engine=engine))


@pytest.fixture
def make_tenant(
    session_factory: sessionmaker[Session], client: TestClient
) -> Callable[[str], TenantCtx]:
    def factory(name: str = "Tenant") -> TenantCtx:
        with session_factory() as session:
            tenant, api_key = create_tenant(session, name)
            session.commit()
        return TenantCtx(tenant.id, api_key, client)

    return factory


@pytest.fixture
def tenant(make_tenant: Callable[[str], TenantCtx]) -> TenantCtx:
    return make_tenant("Tenant A")


@pytest.fixture
def other_tenant(make_tenant: Callable[[str], TenantCtx]) -> TenantCtx:
    return make_tenant("Tenant B")
