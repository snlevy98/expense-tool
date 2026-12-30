import uuid
from datetime import datetime

from pydantic import BaseModel, Field

from app.schemas.transaction import ReviewIds


class RulePair(BaseModel):
    category_id: uuid.UUID
    subcategory_id: uuid.UUID


class RuleFile(BaseModel):
    """The one transaction to file as the rule is made, if it still holds `expected`."""

    transaction_id: uuid.UUID
    expected: ReviewIds


class RuleCreate(RulePair):
    merchant_name: str = Field(min_length=1, max_length=200)
    file: RuleFile | None = None


class RuleOut(BaseModel):
    id: uuid.UUID
    merchant_key: str
    merchant_name: str
    category_id: uuid.UUID
    subcategory_id: uuid.UUID
    created_at: datetime
    updated_at: datetime


class RuleListed(RuleOut):
    # False while its category or subcategory is switched off: it does nothing.
    active: bool


class RuleFileResult(BaseModel):
    transaction_id: uuid.UUID
    # As POST /transactions/review: filed, already, changed or missing.
    status: str
    current: ReviewIds | None = None


class RuleCreateResponse(BaseModel):
    rule: RuleOut
    # The rule this one replaced, which undo gives back; null for a new rule.
    replaced: RulePair | None = None
    # Waiting transactions that now carry the rule (the filed one not counted).
    applied: int
    file: RuleFileResult | None = None


class RuleDeleteResponse(BaseModel):
    deleted: RuleOut
    # Waiting transactions given back what they had before the rule.
    reverted: int
    # Of those, the ones that had nothing before, which enrichment asks about again.
    requeued: int


class RuleUndoRequest(BaseModel):
    """Undo a create. `expected` is what the create set; `restore` the rule it
    replaced (null: delete it); `unfile` the transaction it filed."""

    expected: RulePair
    restore: RulePair | None = None
    unfile: RuleFile | None = None


class RuleUndoResponse(BaseModel):
    # deleted, restored, changed (someone picked again since: left alone) or missing.
    rule: str
    reverted: int
    requeued: int
    unfile: RuleFileResult | None = None
