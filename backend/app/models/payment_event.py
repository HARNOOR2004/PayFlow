"""Append-only payment status audit event model."""

from datetime import datetime
from uuid import UUID, uuid4

from sqlalchemy import DateTime, Enum as SqlEnum, ForeignKey, Text, func
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base
from app.models.payment import PaymentStatus


_status_type = SqlEnum(
    PaymentStatus,
    name="payment_status",
    native_enum=False,
    length=32,
    values_callable=lambda enum_cls: [status.value for status in enum_cls],
)


class PaymentEvent(Base):
    """A status change record; application code should only insert events."""

    __tablename__ = "payment_events"

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    payment_id: Mapped[UUID] = mapped_column(
        ForeignKey("payments.id"), index=True, nullable=False
    )
    previous_status: Mapped[PaymentStatus | None] = mapped_column(_status_type, nullable=True)
    new_status: Mapped[PaymentStatus] = mapped_column(_status_type, nullable=False)
    reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
