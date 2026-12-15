"""Idempotency-Key handling for client-initiated writes.

The key, a fingerprint of the request and the response are stored in the same transaction
as the side effect. A retry with the same key and fingerprint replays the stored response;
a different fingerprint is a client bug and gets 422. Two concurrent first attempts both run
the action, but only one can insert the key (unique constraint), the loser rolls back its
side effect and replays the winner's response.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from invoiceflow.errors import AppError
from invoiceflow.models import IdempotencyRecord
from invoiceflow.tenancy import Repository


def fingerprint(payload: Any) -> str:
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode()).hexdigest()


@dataclass(frozen=True, slots=True)
class IdempotentResult:
    status_code: int
    body: dict[str, Any]
    replayed: bool


def find_record(repo: Repository, key: str) -> IdempotencyRecord | None:
    return repo.session.scalars(
        select(IdempotencyRecord).where(IdempotencyRecord.key == key)
    ).one_or_none()


def _replay(record: IdempotencyRecord, request_hash: str) -> IdempotentResult:
    if record.request_hash != request_hash:
        raise AppError(
            422,
            "idempotency_key_reused",
            "this Idempotency-Key was already used with a different request",
        )
    return IdempotentResult(record.response_status, json.loads(record.response_body), True)


def run_idempotent(
    repo: Repository,
    key: str,
    request_hash: str,
    action: Callable[[], tuple[int, dict[str, Any]]],
) -> IdempotentResult:
    """Run ``action`` at most once per key and commit. Only successful results are stored,
    so a request that failed validation or a business rule can be retried with the same key.
    """
    record = find_record(repo, key)
    if record is not None:
        return _replay(record, request_hash)

    status_code, body = action()
    repo.add(
        IdempotencyRecord(
            key=key,
            request_hash=request_hash,
            response_status=status_code,
            response_body=json.dumps(body),
        )
    )
    try:
        repo.session.commit()
    except IntegrityError:
        repo.session.rollback()
        record = find_record(repo, key)
        if record is None:
            raise
        return _replay(record, request_hash)
    return IdempotentResult(status_code, body, False)
