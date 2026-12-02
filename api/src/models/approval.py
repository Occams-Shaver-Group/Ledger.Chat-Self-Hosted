"""SQLAlchemy models for Approval Workflows — Phase 2.

Supports multi-level approval for transactions, invoices, and VAT returns.

The number of levels is **not** decided by the amount alone: it is the
tier the amount falls in (0-£500 / £500-£2,000 / >£2,000), gated by the
approval settings and capped by the number of *independent* approvers that
actually exist. A requirement nobody can satisfy is not a control, it is a
dead end — see `approval_service.resolve_plan`.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Optional

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    text,
)
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from src.config.database import Base
from src.tenancy.scope_enforcement import EntityScoped

VALID_STATUSES = ("pending", "approved", "rejected", "cancelled")
VALID_STEP_STATUSES = ("pending", "approved", "rejected")

#: How the requirement on a request was arrived at. ``auto`` is retained for
#: rows written before the narrative was made explicit; new requests use
#: ``not_required`` or ``self_authorised`` rather than implying zero signers.
VALID_MODES = (
    "not_required",
    "self_authorised",
    "auto",
    "single",
    "dual",
    "triple",
)

#: The settings row is a singleton; one id keeps it that way.
SETTINGS_ID = 1



class ApprovalRequest(EntityScoped, Base):
    """Multi-level approval request for transactions, invoices, or VAT returns.

    Auto-calculates approval levels based on threshold_amount.
    Tracks which level is currently pending (current_level).
    """

    __tablename__ = "approval_requests"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        primary_key=True,
        server_default=text("gen_random_uuid()"),
    )
    transaction_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("transactions.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
        comment="FK to transactions — nullable, can approve other entities",
    )
    invoice_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("invoices.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
        comment="FK to invoices — nullable",
    )
    vat_return_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("vat_returns.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
        comment="FK to vat_returns — nullable",
    )
    status: Mapped[str] = mapped_column(
        String(20),
        nullable=False,
        default="pending",
        server_default=text("'pending'"),
        comment="Approval status: pending|approved|rejected|cancelled",
    )
    requested_by: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
        comment="User who requested this approval",
    )
    current_level: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=1,
        server_default=text("1"),
        comment="Current approval level being processed (1-based)",
    )
    total_levels: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=1,
        server_default=text("1"),
        comment="Total number of approval levels required",
    )
    reason: Mapped[Optional[str]] = mapped_column(
        Text,
        nullable=True,
        comment="Optional reason / description for this approval request",
    )
    threshold_amount: Mapped[Optional[int]] = mapped_column(
        Integer,
        nullable=True,
        comment="Monetary threshold that triggered this approval, in pence",
    )
    approval_mode: Mapped[str] = mapped_column(
        String(16),
        nullable=False,
        default="single",
        server_default=text("'single'"),
        comment="auto|single|dual|triple — how the level requirement was set",
    )
    solo_approver: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=False,
        server_default=text("false"),
        comment=(
            "True when the request was decided with fewer independent "
            "approvers than the tier asked for, because none existed — "
            "including the sole-user case, where the requester's own decision "
            "is the only one available"
        ),
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=text("now()"),
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=text("now()"),
        onupdate=datetime.utcnow,
    )

    # Relationships
    steps: Mapped[list["ApprovalStep"]] = relationship(
        "ApprovalStep",
        back_populates="approval_request",
        cascade="all, delete-orphan",
        order_by="ApprovalStep.level",
        lazy="selectin",
    )

    __table_args__ = (
        CheckConstraint(
            f"status = ANY(ARRAY[{', '.join(repr(s) for s in VALID_STATUSES)}])",
            name="ck_approval_requests_status",
        ),
        CheckConstraint(
            f"approval_mode = ANY(ARRAY[{', '.join(repr(m) for m in VALID_MODES)}])",
            name="ck_approval_requests_mode",
        ),
        CheckConstraint(
            "current_level >= 1",
            name="ck_approval_requests_current_level_positive",
        ),
        CheckConstraint(
            "total_levels >= 1",
            name="ck_approval_requests_total_levels_positive",
        ),
        CheckConstraint(
            "current_level <= total_levels",
            name="ck_approval_requests_current_level_valid",
        ),
        Index("ix_approval_requests_status", "status"),
        Index("ix_approval_requests_requested_by", "requested_by"),
        Index("ix_approval_requests_transaction_id", "transaction_id"),
        Index("ix_approval_requests_invoice_id", "invoice_id"),
        Index("ix_approval_requests_vat_return_id", "vat_return_id"),
    )

    def __repr__(self) -> str:
        return (
            f"<ApprovalRequest(id={self.id}, status={self.status!r}, "
            f"level={self.current_level}/{self.total_levels})>"
        )


class ApprovalStep(EntityScoped, Base):
    """A single approval step within a multi-level approval request.

    Each step is assigned to a specific level and optionally a specific
    approver (user).  Status tracks whether this step has been decided.
    """

    __tablename__ = "approval_steps"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        primary_key=True,
        server_default=text("gen_random_uuid()"),
    )
    approval_request_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("approval_requests.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    approver_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
        comment="User who approved/rejected this step, NULL if pending",
    )
    level: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        comment="Approval level this step belongs to (1-based)",
    )
    status: Mapped[str] = mapped_column(
        String(20),
        nullable=False,
        default="pending",
        server_default=text("'pending'"),
        comment="Step status: pending|approved|rejected",
    )
    comment: Mapped[Optional[str]] = mapped_column(
        Text,
        nullable=True,
        comment="Optional comment from approver",
    )
    decided_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
        comment="When this step was decided (approved or rejected)",
    )

    # Relationships
    approval_request: Mapped["ApprovalRequest"] = relationship(
        "ApprovalRequest",
        back_populates="steps",
    )

    __table_args__ = (
        CheckConstraint(
            f"status = ANY(ARRAY[{', '.join(repr(s) for s in VALID_STEP_STATUSES)}])",
            name="ck_approval_steps_status",
        ),
        CheckConstraint(
            "level >= 1",
            name="ck_approval_steps_level_positive",
        ),
        Index("ix_approval_steps_approval_request_id", "approval_request_id"),
        Index("ix_approval_steps_approver_id", "approver_id"),
        Index("ix_approval_steps_level", "level"),
    )

    def __repr__(self) -> str:
        return (
            f"<ApprovalStep(id={self.id}, level={self.level}, "
            f"status={self.status!r}, approver_id={self.approver_id})>"
        )


class ApprovalSettings(Base):
    """The account's approval policy — a single row, changed by an owner/admin.

    Two knobs, because those are the two the business actually decides:

    * ``dual_approval_enabled`` — off means every request needs one decision
      (single-user auth); on means an amount at or above the threshold needs
      the tiered number of levels, still capped by how many independent
      approvers exist.
    * ``dual_approval_threshold_pence`` — the amount at which the tiering
      starts applying once dual approval is on.

    The row is created by migration 025 and read through
    ``approval_service.load_settings``, which falls back to these defaults if
    the row is missing rather than failing the request.
    """

    __tablename__ = "approval_settings"

    id: Mapped[int] = mapped_column(
        Integer,
        primary_key=True,
        default=SETTINGS_ID,
        comment="Singleton: always 1",
    )
    dual_approval_enabled: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=False,
        server_default=text("false"),
        comment="Opt-in: when false every request needs one decision",
    )
    dual_approval_threshold_pence: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=50000,
        server_default=text("50000"),
        comment="Amount at which tiering applies once dual approval is on",
    )
    updated_by: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
        comment="Who last changed the policy",
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=text("now()"),
        onupdate=datetime.utcnow,
    )

    __table_args__ = (
        CheckConstraint("id = 1", name="ck_approval_settings_singleton"),
        CheckConstraint(
            "dual_approval_threshold_pence > 0",
            name="ck_approval_settings_threshold_positive",
        ),
    )

    def __repr__(self) -> str:
        return (
            f"<ApprovalSettings(dual={self.dual_approval_enabled}, "
            f"threshold={self.dual_approval_threshold_pence}p)>"
        )

