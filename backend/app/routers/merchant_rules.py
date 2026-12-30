"""Merchant rules (Sage's review screen, Increment 34c).

A rule makes a merchant's waiting transactions sure, so Sage shows them in
Ready. It never files one by itself. See services/merchant_rules.py.
"""

import asyncio
import uuid

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.session import get_db
from app.middleware.auth import require_auth
from app.schemas.merchant_rule import (
    RuleCreate,
    RuleCreateResponse,
    RuleDeleteResponse,
    RuleListed,
    RuleUndoRequest,
    RuleUndoResponse,
)
from app.services import merchant_rules
from app.services.enrichment_service import run_background_enrichment

router = APIRouter(prefix="/merchant-rules", tags=["merchant-rules"])


def _refused(exc: merchant_rules.RuleRefused) -> HTTPException:
    code = (
        status.HTTP_409_CONFLICT
        if isinstance(exc, merchant_rules.RuleConflict)
        else status.HTTP_422_UNPROCESSABLE_ENTITY
    )
    return HTTPException(status_code=code, detail=str(exc))


def _enrich_after_commit(requeued: int) -> None:
    """Rows a deleted rule left with nothing get asked about again. The run
    opens its own sessions, so it starts after this request has committed:
    a moment's delay, and it goes round again if one is running."""
    if requeued:
        async def later():
            await asyncio.sleep(1)
            await run_background_enrichment()

        asyncio.create_task(later())


@router.get("", response_model=list[RuleListed])
async def list_rules(
    db: AsyncSession = Depends(get_db),
    auth: dict = Depends(require_auth),
) -> list[RuleListed]:
    return [RuleListed(**r) for r in await merchant_rules.list_rules(db)]


@router.post("", response_model=RuleCreateResponse)
async def create_rule(
    body: RuleCreate,
    db: AsyncSession = Depends(get_db),
    auth: dict = Depends(require_auth),
) -> RuleCreateResponse:
    """Make the rule for a merchant, or change the one it has, and optionally
    file the one transaction it was picked on. Everything else of that
    merchant's that is waiting becomes sure; nothing else is filed."""
    try:
        result = await merchant_rules.create_rule(
            db,
            body.merchant_name,
            body.category_id,
            body.subcategory_id,
            file=body.file.model_dump() if body.file else None,
        )
    except merchant_rules.RuleRefused as exc:
        raise _refused(exc) from exc
    return RuleCreateResponse(**result)


@router.delete("/{rule_id}", response_model=RuleDeleteResponse)
async def delete_rule(
    rule_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    auth: dict = Depends(require_auth),
) -> RuleDeleteResponse:
    result = await merchant_rules.delete_rule(db, rule_id)
    if result is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Rule not found")
    _enrich_after_commit(result["requeued"])
    return RuleDeleteResponse(**result)


@router.post("/{rule_id}/undo", response_model=RuleUndoResponse)
async def undo_create(
    rule_id: uuid.UUID,
    body: RuleUndoRequest,
    db: AsyncSession = Depends(get_db),
    auth: dict = Depends(require_auth),
) -> RuleUndoResponse:
    """Undo a create. Each part that can't be undone is reported, not refused."""
    try:
        result = await merchant_rules.undo_create(
            db,
            rule_id,
            body.expected.model_dump(),
            body.restore.model_dump() if body.restore else None,
            body.unfile.model_dump() if body.unfile else None,
        )
    except merchant_rules.RuleRefused as exc:
        raise _refused(exc) from exc
    _enrich_after_commit(result["requeued"])
    return RuleUndoResponse(**result)
