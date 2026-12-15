"""HTTP API. Run with ``uvicorn --factory invoiceflow.api:create_app``."""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from typing import Annotated, Any

from fastapi import APIRouter, Depends, FastAPI, Header, Query, Request, Security
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.security import APIKeyHeader
from sqlalchemy import Engine, select
from sqlalchemy.orm import Session
from starlette.exceptions import HTTPException as StarletteHTTPException

from invoiceflow import __version__, services
from invoiceflow.db import make_engine, make_sessionmaker
from invoiceflow.errors import AppError, ErrorResponse, error_payload
from invoiceflow.idempotency import fingerprint, run_idempotent
from invoiceflow.models import Customer, ImmutableRecordError, Invoice, LedgerEntry
from invoiceflow.money import CurrencyMismatchError, Money
from invoiceflow.pricing import PricingError
from invoiceflow.schemas import (
    CreditNoteCreate,
    CreditNoteOut,
    CustomerCreate,
    CustomerOut,
    CustomerPage,
    DiscrepancyOut,
    InvoiceCreate,
    InvoiceDetail,
    InvoiceOut,
    InvoicePage,
    InvoiceUpdate,
    LedgerEntryOut,
    LineOut,
    PaymentCreate,
    PaymentEventIn,
    PaymentEventOut,
    PaymentResult,
    ReconciliationOut,
)
from invoiceflow.states import IllegalTransitionError, InvoiceStatus
from invoiceflow.tenancy import Repository, resolve_tenant

ERRORS: dict[int | str, dict[str, Any]] = {
    code: {"model": ErrorResponse} for code in (400, 401, 404, 409, 422)
}

api_key_header = APIKeyHeader(name="X-API-Key", auto_error=False)


def get_session(request: Request) -> Iterator[Session]:
    with request.app.state.sessionmaker() as session:
        yield session


def get_repo(
    session: Annotated[Session, Depends(get_session)],
    api_key: Annotated[str | None, Security(api_key_header)],
) -> Repository:
    if not api_key:
        raise AppError(401, "unauthenticated", "missing X-API-Key header")
    tenant_id = resolve_tenant(session, api_key)
    if tenant_id is None:
        raise AppError(401, "unauthenticated", "invalid API key")
    return Repository(session, tenant_id)


Repo = Annotated[Repository, Depends(get_repo)]
Limit = Annotated[int, Query(ge=1, le=100)]


def invoice_out(repo: Repository, invoice: Invoice) -> InvoiceOut:
    return _invoices_out(repo, [invoice])[0]


def _invoices_out(repo: Repository, invoices: list[Invoice]) -> list[InvoiceOut]:
    totals = services.ledger_totals(repo, [i.id for i in invoices])
    out = []
    for inv in invoices:
        settled = totals[inv.id]
        out.append(
            InvoiceOut(
                id=inv.id,
                number=inv.number,
                status=inv.status,
                customer_id=inv.customer_id,
                currency=inv.currency,
                lines=[LineOut.model_validate(line) for line in inv.lines],
                invoice_discount_minor=inv.invoice_discount_minor,
                subtotal_minor=inv.subtotal_minor,
                discount_minor=inv.discount_minor,
                tax_minor=inv.tax_minor,
                total_minor=inv.total_minor,
                amount_paid_minor=settled.paid,
                amount_credited_minor=settled.credited,
                balance_due_minor=inv.total_minor - settled.paid - settled.credited,
                memo=inv.memo,
                due_date=inv.due_date,
                created_at=inv.created_at,
                issued_at=inv.issued_at,
                voided_at=inv.voided_at,
            )
        )
    return out


router = APIRouter(prefix="/v1", responses=ERRORS)


@router.post("/customers", status_code=201, tags=["customers"])
def create_customer(body: CustomerCreate, repo: Repo) -> CustomerOut:
    customer = services.create_customer(repo, body.name, body.email)
    repo.session.commit()
    return CustomerOut.model_validate(customer)


@router.get("/customers", tags=["customers"])
def list_customers(repo: Repo, limit: Limit = 20, cursor: str | None = None) -> CustomerPage:
    rows, next_cursor = repo.page(Customer, limit=limit, cursor=cursor)
    return CustomerPage(data=[CustomerOut.model_validate(c) for c in rows], next_cursor=next_cursor)


@router.get("/customers/{customer_id}", tags=["customers"])
def get_customer(customer_id: uuid.UUID, repo: Repo) -> CustomerOut:
    return CustomerOut.model_validate(repo.get(Customer, customer_id))


@router.post("/invoices", status_code=201, tags=["invoices"])
def create_invoice(body: InvoiceCreate, repo: Repo) -> InvoiceOut:
    invoice = services.create_invoice(repo, body)
    repo.session.commit()
    return invoice_out(repo, invoice)


@router.get("/invoices", tags=["invoices"])
def list_invoices(
    repo: Repo,
    limit: Limit = 20,
    cursor: str | None = None,
    status: InvoiceStatus | None = None,
) -> InvoicePage:
    filters = [Invoice.status == status] if status else []
    rows, next_cursor = repo.page(Invoice, limit=limit, cursor=cursor, filters=filters)
    return InvoicePage(data=_invoices_out(repo, rows), next_cursor=next_cursor)


@router.get("/invoices/{invoice_id}", tags=["invoices"])
def get_invoice(invoice_id: uuid.UUID, repo: Repo) -> InvoiceDetail:
    invoice = repo.get(Invoice, invoice_id)
    ledger = repo.session.scalars(
        select(LedgerEntry)
        .where(LedgerEntry.invoice_id == invoice.id)
        .order_by(LedgerEntry.created_at, LedgerEntry.id)
    )
    return InvoiceDetail(
        **invoice_out(repo, invoice).model_dump(),
        ledger=[LedgerEntryOut.model_validate(e) for e in ledger],
    )


@router.patch("/invoices/{invoice_id}", tags=["invoices"])
def update_invoice(invoice_id: uuid.UUID, body: InvoiceUpdate, repo: Repo) -> InvoiceOut:
    invoice = services.update_draft(repo, invoice_id, body)
    repo.session.commit()
    return invoice_out(repo, invoice)


@router.post("/invoices/{invoice_id}/issue", tags=["invoices"])
def issue_invoice(invoice_id: uuid.UUID, repo: Repo) -> InvoiceOut:
    invoice = services.issue_invoice(repo, invoice_id)
    repo.session.commit()
    return invoice_out(repo, invoice)


@router.post("/invoices/{invoice_id}/void", tags=["invoices"])
def void_invoice(invoice_id: uuid.UUID, repo: Repo) -> InvoiceOut:
    invoice = services.void_invoice(repo, invoice_id)
    repo.session.commit()
    return invoice_out(repo, invoice)


@router.post(
    "/invoices/{invoice_id}/payments",
    status_code=201,
    response_model=PaymentResult,
    tags=["payments"],
)
def create_payment(
    invoice_id: uuid.UUID,
    body: PaymentCreate,
    repo: Repo,
    idempotency_key: Annotated[str, Header(alias="Idempotency-Key", min_length=1, max_length=255)],
) -> JSONResponse:
    def action() -> tuple[int, dict[str, Any]]:
        entry = services.record_payment(
            repo, invoice_id, Money(body.amount_minor, body.currency), body.reference
        )
        invoice = repo.get(Invoice, invoice_id)
        result = PaymentResult(
            payment=LedgerEntryOut.model_validate(entry), invoice=invoice_out(repo, invoice)
        )
        return 201, result.model_dump(mode="json")

    request_hash = fingerprint(
        {"path": f"/v1/invoices/{invoice_id}/payments", "body": body.model_dump(mode="json")}
    )
    result = run_idempotent(repo, idempotency_key, request_hash, action)
    return JSONResponse(
        result.body,
        status_code=result.status_code,
        headers={"Idempotent-Replayed": str(result.replayed).lower()},
    )


@router.post("/invoices/{invoice_id}/credit-notes", status_code=201, tags=["payments"])
def create_credit_note(invoice_id: uuid.UUID, body: CreditNoteCreate, repo: Repo) -> CreditNoteOut:
    note = services.create_credit_note(repo, invoice_id, body.amount_minor, body.reason)
    repo.session.commit()
    return CreditNoteOut.model_validate(note)


@router.post(
    "/payment-events",
    status_code=201,
    response_model=PaymentEventOut,
    tags=["payments"],
    responses={200: {"model": PaymentEventOut, "description": "Duplicate event, not re-applied"}},
)
def receive_payment_event(body: PaymentEventIn, repo: Repo) -> JSONResponse:
    event, created = services.ingest_payment_event(repo, body)
    return JSONResponse(
        PaymentEventOut.model_validate(event).model_dump(mode="json"),
        status_code=201 if created else 200,
    )


@router.get("/reconciliation", tags=["payments"])
def reconciliation(repo: Repo) -> ReconciliationOut:
    found = services.reconcile(repo)
    return ReconciliationOut(
        ok=not found,
        discrepancies=[DiscrepancyOut(subject=d.subject, problem=d.problem) for d in found],
    )


def _error(status_code: int, code: str, message: str, details: Any = None) -> JSONResponse:
    return JSONResponse(error_payload(code, message, details), status_code=status_code)


def _install_error_handlers(app: FastAPI) -> None:
    @app.exception_handler(AppError)
    def _app_error(_: Request, exc: AppError) -> JSONResponse:
        return _error(exc.status_code, exc.code, exc.message, exc.details)

    @app.exception_handler(RequestValidationError)
    def _validation(_: Request, exc: RequestValidationError) -> JSONResponse:
        details = [
            {"loc": list(e["loc"]), "msg": e["msg"], "type": e["type"]} for e in exc.errors()
        ]
        return _error(422, "validation_error", "request validation failed", details)

    @app.exception_handler(StarletteHTTPException)
    def _http(_: Request, exc: StarletteHTTPException) -> JSONResponse:
        code = {404: "not_found", 405: "method_not_allowed"}.get(exc.status_code, "http_error")
        return _error(exc.status_code, code, str(exc.detail))

    @app.exception_handler(IllegalTransitionError)
    def _transition(_: Request, exc: IllegalTransitionError) -> JSONResponse:
        return _error(409, "illegal_transition", str(exc))

    @app.exception_handler(ImmutableRecordError)
    def _immutable(_: Request, exc: ImmutableRecordError) -> JSONResponse:
        return _error(409, "immutable_record", str(exc))

    @app.exception_handler(PricingError)
    def _pricing(_: Request, exc: PricingError) -> JSONResponse:
        return _error(422, "pricing_error", str(exc))

    @app.exception_handler(CurrencyMismatchError)
    def _currency(_: Request, exc: CurrencyMismatchError) -> JSONResponse:
        return _error(422, "currency_mismatch", str(exc))


def create_app(database_url: str | None = None, engine: Engine | None = None) -> FastAPI:
    owns_engine = engine is None
    bound_engine = engine or make_engine(database_url)

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        yield
        if owns_engine:
            bound_engine.dispose()

    app = FastAPI(
        lifespan=lifespan,
        title="InvoiceFlow",
        version=__version__,
        description=(
            "Small-business invoicing with exact money, tenant-scoped data and idempotent "
            "payments. Authenticate with the `X-API-Key` header. Amounts are integers in the "
            "currency's minor unit; quantities are decimal strings."
        ),
    )
    app.state.sessionmaker = make_sessionmaker(bound_engine)
    _install_error_handlers(app)
    app.include_router(router)

    @app.get("/healthz", tags=["meta"])
    def healthz() -> dict[str, str]:
        return {"status": "ok"}

    return app
