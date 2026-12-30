import uuid

from sqlalchemy import ForeignKey, String
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base, TimestampMixin


class MerchantRule(Base, TimestampMixin):
    """Always suggest this category and subcategory for one merchant.

    A rule makes a waiting transaction sure, so Sage shows it in Ready. It never
    files one: a person confirms it. See services/merchant_rules.py.
    """

    __tablename__ = "merchant_rules"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    # The merchant name trimmed, spaces collapsed and lowercased.
    merchant_key: Mapped[str] = mapped_column(String(200), nullable=False, unique=True)
    # The name as shown when the rule was made.
    merchant_name: Mapped[str] = mapped_column(String(200), nullable=False)
    category_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("categories.id", ondelete="CASCADE"), nullable=False
    )
    subcategory_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("subcategories.id", ondelete="CASCADE"), nullable=False
    )
