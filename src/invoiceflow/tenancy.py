"""API keys, tenant resolution and the tenant-scoped repository."""

from __future__ import annotations

import base64
import binascii
import hashlib
import secrets
import uuid
from collections.abc import Sequence
from datetime import datetime
from typing import Any, TypeVar

from sqlalchemy import ColumnElement, select, tuple_
from sqlalchemy.orm import Session

from invoiceflow.db import SKIP_TENANT_SCOPE, Entity, bind_tenant
from invoiceflow.errors import AppError, NotFoundError
from invoiceflow.models import ApiKey, Tenant

E = TypeVar("E", bound=Entity)

API_KEY_PREFIX = "ifk_"


def hash_api_key(api_key: str) -> str:
    # Keys are 256-bit random tokens, so a fast hash is enough: there is nothing to brute-force.
    return hashlib.sha256(api_key.encode()).hexdigest()


def issue_api_key(session: Session, tenant_id: uuid.UUID) -> str:
    """Create a key for ``tenant_id``. The plaintext is returned once and never stored."""
    api_key = API_KEY_PREFIX + secrets.token_urlsafe(32)
    session.add(ApiKey(tenant_id=tenant_id, prefix=api_key[:12], key_hash=hash_api_key(api_key)))
    return api_key


def create_tenant(session: Session, name: str) -> tuple[Tenant, str]:
    tenant = Tenant(id=uuid.uuid4(), name=name)
    session.add(tenant)
    session.flush()
    return tenant, issue_api_key(session, tenant.id)


def resolve_tenant(session: Session, api_key: str) -> uuid.UUID | None:
    stmt = (
        select(ApiKey.tenant_id)
        .where(ApiKey.key_hash == hash_api_key(api_key), ApiKey.revoked_at.is_(None))
        .execution_options(**{SKIP_TENANT_SCOPE: True})
    )
    return session.scalars(stmt).one_or_none()


def encode_cursor(created_at: datetime, obj_id: uuid.UUID) -> str:
    return base64.urlsafe_b64encode(f"{created_at.isoformat()}|{obj_id}".encode()).decode()


def decode_cursor(cursor: str) -> tuple[datetime, uuid.UUID]:
    try:
        created, obj_id = base64.urlsafe_b64decode(cursor.encode()).decode().split("|")
        return datetime.fromisoformat(created), uuid.UUID(obj_id)
    except (ValueError, binascii.Error):
        raise AppError(400, "invalid_cursor", "cursor is malformed") from None


class Repository:
    """The only way the service layer reaches tenant data.

    Constructing one binds the session to a tenant; the session-level guard in ``db.py``
    then adds the tenant filter to every query and rejects writes to other tenants.
    """

    def __init__(self, session: Session, tenant_id: uuid.UUID) -> None:
        self.session = session
        self.tenant_id = tenant_id
        bind_tenant(session, tenant_id)

    def add(self, obj: Any) -> None:
        self.session.add(obj)

    def find(self, model: type[E], obj_id: uuid.UUID, *, lock: bool = False) -> E | None:
        stmt = select(model).where(model.id == obj_id)
        if lock:
            stmt = stmt.with_for_update()
        return self.session.scalars(stmt).one_or_none()

    def get(self, model: type[E], obj_id: uuid.UUID, *, lock: bool = False) -> E:
        obj = self.find(model, obj_id, lock=lock)
        if obj is None:
            raise NotFoundError(model.__name__.lower())
        return obj

    def page(
        self,
        model: type[E],
        *,
        limit: int,
        cursor: str | None,
        filters: Sequence[ColumnElement[bool]] = (),
    ) -> tuple[list[E], str | None]:
        """Newest-first keyset pagination on ``(created_at, id)``."""
        stmt = select(model).where(*filters)
        if cursor:
            created_at, obj_id = decode_cursor(cursor)
            stmt = stmt.where(tuple_(model.created_at, model.id) < tuple_(created_at, obj_id))
        stmt = stmt.order_by(model.created_at.desc(), model.id.desc()).limit(limit + 1)
        rows = list(self.session.scalars(stmt))
        if len(rows) <= limit:
            return rows, None
        last = rows[limit - 1]
        return rows[:limit], encode_cursor(last.created_at, last.id)
