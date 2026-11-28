from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    LargeBinary,
    String,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.adapters.db.base import Base


class Platform(Base):
    __tablename__ = "platforms"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    name: Mapped[str] = mapped_column(String(128), nullable=False)
    account_username: Mapped[str] = mapped_column(String(128), nullable=False)
    account_password: Mapped[str | None] = mapped_column(String(255), nullable=True)
    # Printerval's design-job/find endpoint rejects an unscoped query (see
    # docs/superpowers/specs/2026-09-07-printerval-api-crawl-design.md) — each mother
    # account has its own team scope. Previously this lived only in the process-wide
    # Settings/.env, so switching the active platform silently broke crawling for every
    # OTHER platform (last login's team_outsource clobbered the global value). Per
    # platform is the root-cause fix.
    team_outsource: Mapped[str | None] = mapped_column(String(128), nullable=True)
    session_cookie: Mapped[str | None] = mapped_column(Text, nullable=True)
    printerval_designer_options: Mapped[list | None] = mapped_column(JSONB, nullable=True)
    # The Printerval Designer orders of this mother account get when the web asks for "Mặc định"
    # (Chia đơn nhanh, a Designer with no own option). NULL: the first of printerval_designer_options.
    default_printerval_designer: Mapped[str | None] = mapped_column(String(255), nullable=True)
    printerval_status_options: Mapped[list | None] = mapped_column(JSONB, nullable=True)
    printerval_options_synced_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    # When enabled, every designer-trello may rebalance duplicate cards between
    # every Trello column. Admins may always do so.
    duplicate_board_cross_designer_drag_enabled: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True, server_default=text("true")
    )
    standard_order_rate: Mapped[int] = mapped_column(
        nullable=False, default=40000, server_default=text("40000")
    )
    duplicate_order_rate: Mapped[int] = mapped_column(
        nullable=False, default=40000, server_default=text("40000")
    )
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False, server_default=text("true"))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


class User(Base):
    __tablename__ = "users"
    __table_args__ = (
        CheckConstraint(
            "role IN ('admin', 'designer', 'designer-trello', 'support', 'accountant')", name="ck_users_role"
        ),
        CheckConstraint(
            "telegram_delivery_mode IN ('private', 'group')",
            name="ck_users_telegram_delivery_mode",
        ),
        # Not unique: the same person's accounts (one per mother account) may share a group; the
        # Telegram admin API allows that only for accounts linked to the same private chat.
        Index(
            "ix_users_telegram_group_chat_id",
            "telegram_group_chat_id",
            postgresql_where=text("telegram_group_chat_id IS NOT NULL"),
        ),
        # Two different platforms (Acc Mẹ) may each have their own "admin"/"des1"/etc — the
        # username only has to be unique within its own platform. Login still takes username
        # alone (no platform picker), so it tries every candidate with that username and
        # matches by password; see app/api/routes/auth.py.
        UniqueConstraint("platform_id", "username", name="uq_users_platform_id_username"),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    username: Mapped[str] = mapped_column(String(64), nullable=False)
    full_name: Mapped[str] = mapped_column(String(255), nullable=False)
    role: Mapped[str] = mapped_column(String(16), nullable=False)
    password_hash: Mapped[str] = mapped_column(String(255), nullable=False)
    password_ciphertext: Mapped[str | None] = mapped_column(Text, nullable=True)
    active: Mapped[bool] = mapped_column(default=True, nullable=False)
    capacity: Mapped[int | None] = mapped_column(nullable=True)
    platform_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("platforms.id"), nullable=True)
    # The exact visible label this designer is registered under in Printerval's own
    # per-team Designer <select> (e.g. "Nguyễn Thị Thuý Hường - 2D Prin") — live-
    # confirmed the site supports real per-designer sub-users (ng-options bound to
    # item.attributes.designer_email, admin-editable), not just the single shared
    # claim account NTTH_DESIGNER_OPTION was hardcoded to. NULL means this designer
    # has no Printerval registration yet (or none needed) — assignment sync is
    # skipped, not guessed, for that case. Set by admin, must match an option that
    # genuinely exists on the site or the write dead-letters (EXTERNAL_CHANGED).
    printerval_designer_option: Mapped[str | None] = mapped_column(String(128), nullable=True)
    # Telegram integration
    telegram_chat_id: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    telegram_username: Mapped[str | None] = mapped_column(String(128), nullable=True)
    telegram_link_code: Mapped[str | None] = mapped_column(String(64), nullable=True, unique=True)
    telegram_link_code_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    telegram_notifications_enabled: Mapped[bool] = mapped_column(
        Boolean, default=True, server_default=text("true"), nullable=False
    )
    # A designer can keep the existing private chat connection and optionally
    # bind one verified group chat.  `telegram_delivery_mode` controls which
    # destination the designer notification service uses.
    telegram_group_chat_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    telegram_group_title: Mapped[str | None] = mapped_column(String(255), nullable=True)
    telegram_group_type: Mapped[str | None] = mapped_column(String(32), nullable=True)
    telegram_group_verified: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default=text("false"), nullable=False
    )
    telegram_group_verified_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    telegram_group_last_error: Mapped[str | None] = mapped_column(String(1024), nullable=True)
    telegram_delivery_mode: Mapped[str] = mapped_column(
        String(16), default="private", server_default=text("'private'"), nullable=False
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )

    @property
    def platform_designer_option(self) -> str | None:
        return self.printerval_designer_option


class UserBankQr(Base):
    """Private bank-account QR images owned by a designer or support user."""

    __tablename__ = "user_bank_qr_images"
    __table_args__ = (
        UniqueConstraint("user_id", "sort_order", name="uq_user_bank_qr_sort_order"),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    storage_key: Mapped[str] = mapped_column(String(512), unique=True, nullable=False)
    original_filename: Mapped[str] = mapped_column(String(255), nullable=False)
    content_type: Mapped[str] = mapped_column(String(64), nullable=False)
    byte_size: Mapped[int] = mapped_column(Integer, nullable=False)
    sort_order: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default=text("0"))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


class PaymentBatch(Base):
    """One payment to one Designer: who paid, how many orders, how much, when.

    ``items`` snapshots each order and the amount paid for it, so the record stays true
    even if a rate is edited later. ``source`` is ``payment`` for a real payment and
    ``backfill`` for rows rebuilt from orders paid before this table existed.
    """

    __tablename__ = "payment_batches"
    __table_args__ = (
        CheckConstraint("source IN ('payment', 'backfill')", name="ck_payment_batches_source"),
        Index("ix_payment_batches_platform_paid_at", "platform_id", "paid_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    platform_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("platforms.id"), nullable=True)
    paid_by_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    paid_by_name: Mapped[str] = mapped_column(String(255), nullable=False)
    paid_by_role: Mapped[str | None] = mapped_column(String(32), nullable=True)
    designer_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), nullable=True, index=True
    )
    designer_name: Mapped[str] = mapped_column(String(255), nullable=False)
    order_count: Mapped[int] = mapped_column(Integer, nullable=False)
    total_amount: Mapped[int] = mapped_column(BigInteger, nullable=False)
    items: Mapped[list] = mapped_column(JSONB, nullable=False)
    source: Mapped[str] = mapped_column(String(16), nullable=False, default="payment")
    paid_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


class Batch(Base):
    __tablename__ = "batches"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    source: Mapped[str] = mapped_column(String(64), nullable=False)
    owner: Mapped[str] = mapped_column(String(64), nullable=False, default="ntth")
    count: Mapped[int] = mapped_column(nullable=False, default=0)
    lifecycle_state: Mapped[str] = mapped_column(String(32), nullable=False, default="open")
    platform_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("platforms.id"), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


class Order(Base):
    __tablename__ = "orders"
    __table_args__ = (
        UniqueConstraint("platform_id", "external_order_id", name="uq_orders_platform_external_id"),
        CheckConstraint(
            "duplicate_check_status IN ('uncheck', 'duplicate', 'non_duplicate')",
            name="ck_orders_duplicate_check_status",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    external_order_id: Mapped[str] = mapped_column(String(64), nullable=False)
    batch_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("batches.id"), nullable=True)
    platform_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("platforms.id"), nullable=True)
    # `duplicate` is the shared Trello workspace. It is separate from the internal
    # workflow state so moving a card between people never mutates production state.
    work_domain: Mapped[str] = mapped_column(
        String(32), nullable=False, default="standard", server_default=text("'standard'")
    )
    duplicate_check_status: Mapped[str] = mapped_column(
        String(32), nullable=False, default="uncheck", server_default=text("'uncheck'")
    )
    # Attribution for Support's positive duplicate classification work. This is
    # intentionally separate from workflow_events so Finance can count the
    # current classification owner after the order moves to Doing/Review/Done.
    support_classified_by_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), nullable=True, index=True
    )
    support_classified_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    state: Mapped[str] = mapped_column(String(32), nullable=False, default="OPEN")
    version: Mapped[int] = mapped_column(nullable=False, default=1)
    # Short-lived exclusive lease for active manual processing.  This supplements
    # optimistic versioning; it is never acquired merely by viewing or editing notes.
    processing_lock_owner_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    processing_lock_acquired_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    processing_lock_heartbeat_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    processing_lock_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    external_observation: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    product_name: Mapped[str | None] = mapped_column(String(512), nullable=True)
    thumbnail_url: Mapped[str | None] = mapped_column(String(1024), nullable=True)
    sku: Mapped[str | None] = mapped_column(String(128), nullable=True)
    product_category: Mapped[str | None] = mapped_column(String(128), nullable=True)
    product_variants: Mapped[list | None] = mapped_column(JSONB, nullable=True)
    # Normalized list of every sellable SKU included in this design job.  One order
    # may contain multiple sizes/variants; each item keeps its own image,
    # category, variants and custom configuration.
    product_skus: Mapped[list | None] = mapped_column(JSONB, nullable=True)
    # "Đã sửa gì" for the pending Fix resubmission, sent with the Review push (app/application/fix_done_note.py)
    # and cleared once Printerval took it.
    fix_done_note: Mapped[str | None] = mapped_column(Text, nullable=True)
    # Templates of the job's "Xem template của job" dialog on Printerval: [{url, note, image_url}].
    # NULL = never read; [] = read and the job has none.
    job_templates: Mapped[list | None] = mapped_column(JSONB, nullable=True)
    # Loại design job (2D/3D/ART/...) — chưa xác nhận được vị trí hiển thị per-order
    # trong DOM (chỉ là tiêu chí filter, không phải field hiển thị). Cột giữ chỗ, không
    # ai ghi vào cột này ở V1 — xem 2026-09-07-order-detail-mirror-design.md §3.
    job_type: Mapped[str | None] = mapped_column(String(32), nullable=True)
    multiple_design: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=text("false")
    )
    double_sided: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=text("false")
    )
    priority_label: Mapped[str | None] = mapped_column(String(128), nullable=True)
    # Naive datetime — site's display timezone chưa xác nhận (claude.md §17 #8), không
    # đoán UTC/local. Không dùng DateTime(timezone=True) như các cột audit khác.
    created_at_ext: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=False), nullable=True
    )
    order_created_at_ext: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=False), nullable=True
    )
    deadline_at_ext: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=False), nullable=True
    )
    # Internal deadline chosen by Tacahu Admin for the crawl batch that first
    # imported this order. It is deliberately independent from the source site's
    # deadline_at_ext and is never refreshed from Printerval.
    deadline_tacahu: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    # A Fix approved by Admin has a short, explicit designer deadline.  The
    # notification timestamp is persisted so the periodic overdue scanner is
    # idempotent rather than spamming Admin on every run.
    fix_deadline_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    deadline_overdue_notified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    note_outsource: Mapped[str] = mapped_column(
        Text, nullable=False, default="", server_default=text("''")
    )
    previous_note_outsource: Mapped[str | None] = mapped_column(
        Text, nullable=True
    )
    fix_approved_by_admin: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default=text("false"), nullable=False
    )
    # "Báo fix không đúng": the Admin's dispute of the current Fix, sent to Printerval, and Printerval's
    # arbitration mirrored back. See app/application/fix_dispute.py for the keys.
    fix_dispute: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    fix_rejected_by_admin: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default=text("false"), nullable=False
    )
    # Number of distinct transitions to Fix observed from Printerval. This is
    # intentionally separate from internal admin/designer actions.
    fix_return_count: Mapped[int] = mapped_column(
        Integer, default=0, server_default=text("0"), nullable=False
    )
    # Internal instruction from Admin to the assigned Designer.  This is kept
    # separate from `note_outsource`, which mirrors Printerval QC feedback.
    designer_note: Mapped[str] = mapped_column(
        Text, nullable=False, default="", server_default=text("''")
    )
    # A Designer-reported missing template is an internal exception queue.  It
    # deliberately does not re-introduce template crawling.
    template_missing: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=text("false")
    )
    template_missing_reported_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    template_missing_reported_by_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    template_missing_notified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # Timestamp of the Admin's explicit release after a Designer reported a
    # missing template. It powers a short-lived acknowledgement in the
    # Designer queue without changing the durable workflow state.
    template_resolved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # Set to True when Admin resolves a missing-template report so the Designer
    # does not see the Printerval note_outsource during that resolution cycle.
    # Cleared back to False when the order is next synced from the platform or
    # when note_outsource is updated via normal admin flows.
    suppress_note_outsource_for_designer: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=text("false")
    )
    # Explicit provenance for the only note a Designer may see: an Admin-written
    # instruction released with an approved Fix. Existing notes intentionally
    # default to hidden until an Admin releases a new Fix instruction.
    designer_note_released_for_fix: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=text("false")
    )
    # Printerval's "was this Fix about the template?" question for the current Fix (``round``, ``url``,
    # ``note``) and the Admin's answer (``decision`` agree|disagree, ``decision_note``), sent with the
    # Review push (``sent_at``). See app/application/fix_template_confirm.py.
    fix_template_confirm: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    order_note: Mapped[str] = mapped_column(
        Text, nullable=False, default="", server_default=text("''")
    )
    custom_config: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    design_tool_url: Mapped[str | None] = mapped_column(String(1024), nullable=True)
    sku_image_url: Mapped[str | None] = mapped_column(String(1024), nullable=True)
    external_order_url: Mapped[str | None] = mapped_column(String(1024), nullable=True)
    source_files: Mapped[list | None] = mapped_column(JSONB, nullable=True)
    source_download_all_url: Mapped[str | None] = mapped_column(String(1024), nullable=True)
    # none_as_null: Python None is stored as SQL NULL, never as JSON null (see order_pages._has_synced_gallery).
    product_image_urls: Mapped[list | None] = mapped_column(JSONB(none_as_null=True), nullable=True)
    printerval_designer: Mapped[str | None] = mapped_column(String(255), nullable=True)
    printerval_designer_synced_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    # Printerval's own live site status (waiting/doing/review/fix/confirm/done — the 6
    # literal values live-confirmed 2026-09-08, see PrintervalApiClient.ORDER_STATUSES)
    # — a READ-ONLY mirror kept in sync by a scheduled job + manual refresh, distinct
    # from `state` (our own internal workflow state machine, claude.md §5). Nothing in
    # this app ever writes this value back to Printerval; see claude.md §2 invariant #5
    printerval_status: Mapped[str | None] = mapped_column(String(16), nullable=True)
    printerval_status_synced_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    status_changed_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    is_paid: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default=text("false"), nullable=False
    )
    paid_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    paid_by_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    custom_rate: Mapped[int | None] = mapped_column(nullable=True)
    duplicate_board_position: Mapped[int | None] = mapped_column(Integer, nullable=True)
    review_submitted_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )

    __mapper_args__ = {"version_id_col": version}

    @property
    def platform_status(self) -> str | None:
        return self.printerval_status

    @property
    def platform_status_synced_at(self) -> datetime | None:
        return self.printerval_status_synced_at

    @property
    def platform_designer(self) -> str | None:
        return self.printerval_designer

    @property
    def platform_assignment_lifecycle(self) -> str | None:
        return self.printerval_assignment_lifecycle

    @property
    def platform_assignment_error(self) -> str | None:
        return self.printerval_assignment_error


class OrderAsset(Base):
    __tablename__ = "order_assets"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    order_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("orders.id"), nullable=False)
    source_image_ref: Mapped[str] = mapped_column(String(512), nullable=False)
    checksum: Mapped[str | None] = mapped_column(String(128), nullable=True)
    storage_location: Mapped[str] = mapped_column(String(512), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


class OrderWorkNote(Base):
    """An append-only, Tacahu-owned collaboration note for one order."""

    __tablename__ = "order_work_notes"
    __table_args__ = (
        UniqueConstraint("order_id", "author_id", "idempotency_key", name="uq_order_work_note_request"),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    order_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("orders.id", ondelete="CASCADE"), nullable=False, index=True)
    author_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    body: Mapped[str] = mapped_column(Text, nullable=False, default="", server_default=text("''"))
    idempotency_key: Mapped[str] = mapped_column(String(128), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


class OrderWorkNoteAttachment(Base):
    """Private image attached to an immutable work-note entry."""

    __tablename__ = "order_work_note_attachments"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    note_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("order_work_notes.id", ondelete="CASCADE"), nullable=False, index=True
    )
    storage_key: Mapped[str] = mapped_column(String(512), nullable=False, unique=True)
    original_filename: Mapped[str] = mapped_column(String(255), nullable=False)
    content_type: Mapped[str] = mapped_column(String(64), nullable=False)
    byte_size: Mapped[int] = mapped_column(nullable=False)
    sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


class OrderWorkNoteRead(Base):
    """The most recent work-note entry an operator has opened for an order."""

    __tablename__ = "order_work_note_reads"
    __table_args__ = (
        UniqueConstraint("order_id", "user_id", name="uq_order_work_note_read_user"),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    order_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("orders.id", ondelete="CASCADE"), nullable=False, index=True
    )
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    last_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class Assignment(Base):
    __tablename__ = "assignments"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    order_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("orders.id"), nullable=False)
    designer_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="draft")
    sub_status: Mapped[str | None] = mapped_column(String(32), nullable=True)
    cancel_reason: Mapped[str | None] = mapped_column(String(512), nullable=True)
    replacement_of_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("assignments.id"), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )


class PrintervalAssignmentRequest(Base):
    """Auditable per-order intent and outcome for an external Designer/Status update."""

    __tablename__ = "printerval_assignment_requests"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    order_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("orders.id"), nullable=False)
    platform_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("platforms.id"), nullable=False)
    internal_designer_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    designer_option: Mapped[str] = mapped_column(String(255), nullable=False)
    target_status: Mapped[str] = mapped_column(String(32), nullable=False)
    lifecycle: Mapped[str] = mapped_column(String(32), nullable=False, default="pending")
    observed_designer: Mapped[str | None] = mapped_column(String(255), nullable=True)
    observed_status: Mapped[str | None] = mapped_column(String(32), nullable=True)
    error_class: Mapped[str | None] = mapped_column(String(64), nullable=True)
    error_message: Mapped[str | None] = mapped_column(String(1024), nullable=True)
    evidence: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )


class ResultVersion(Base):
    __tablename__ = "result_versions"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    assignment_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("assignments.id"), nullable=False)
    drive_url: Mapped[str] = mapped_column(String(1024), nullable=False)
    version_marker: Mapped[int] = mapped_column(nullable=False, default=1)
    validated: Mapped[bool] = mapped_column(nullable=False, default=False)
    submitted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


class ResultImage(Base):
    """Mockup/design image a Designer attaches when submitting (Printerval requires one to leave
    Doing/Fix since 19/10). Bytes live in the private asset volume; the Review push uploads each
    image to the job's Design column once and records what Printerval returned."""

    __tablename__ = "result_images"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    order_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("orders.id", ondelete="CASCADE"), nullable=False, index=True)
    uploaded_by_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    storage_key: Mapped[str] = mapped_column(String(512), nullable=False, unique=True)
    original_filename: Mapped[str] = mapped_column(String(255), nullable=False)
    content_type: Mapped[str] = mapped_column(String(64), nullable=False)
    byte_size: Mapped[int] = mapped_column(nullable=False)
    sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    width: Mapped[int | None] = mapped_column(nullable=True)
    height: Mapped[int | None] = mapped_column(nullable=True)
    # Set when a submission uses the image; staged (unattached) images are not pushed.
    attached_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    printerval_image_url: Mapped[str | None] = mapped_column(String(1024), nullable=True)
    printerval_design_id: Mapped[int | None] = mapped_column(nullable=True)
    pushed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


class ApprovalRequest(Base):
    __tablename__ = "approval_requests"
    __table_args__ = (
        CheckConstraint("kind IN ('assignment', 'qc')", name="ck_approval_requests_kind"),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    kind: Mapped[str] = mapped_column(String(16), nullable=False)
    target_id: Mapped[uuid.UUID] = mapped_column(nullable=False)
    target_version_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("result_versions.id"), nullable=True
    )
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="pending")
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


class ApprovalDecision(Base):
    __tablename__ = "approval_decisions"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    approval_request_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("approval_requests.id"), unique=True, nullable=False
    )
    actor_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    decision: Mapped[str] = mapped_column(String(32), nullable=False)
    comment: Mapped[str | None] = mapped_column(String(2048), nullable=True)
    decided_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


class ExternalObservation(Base):
    __tablename__ = "external_observations"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    order_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("orders.id"), nullable=False)
    source: Mapped[str] = mapped_column(String(32), nullable=False)
    external_id: Mapped[str] = mapped_column(String(255), nullable=False)
    observed_state: Mapped[str | None] = mapped_column(String(32), nullable=True)
    evidence: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    observed_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


class Operation(Base):
    __tablename__ = "operations"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    idempotency_key: Mapped[str] = mapped_column(String(255), unique=True, nullable=False)
    command_name: Mapped[str] = mapped_column(String(128), nullable=False)
    request_fingerprint: Mapped[str | None] = mapped_column(String(255), nullable=True)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="pending")
    result: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    evidence: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    retry_count: Mapped[int] = mapped_column(nullable=False, default=0)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )


class WorkflowEvent(Base):
    __tablename__ = "workflow_events"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    order_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("orders.id"), nullable=False)
    from_state: Mapped[str | None] = mapped_column(String(32), nullable=True)
    to_state: Mapped[str] = mapped_column(String(32), nullable=False)
    actor_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    operation_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("operations.id"), nullable=True
    )
    evidence: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


class Outbox(Base):
    __tablename__ = "outbox"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    topic: Mapped[str] = mapped_column(String(128), nullable=False)
    payload: Mapped[dict] = mapped_column(JSONB, nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="pending")
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class DeadLetter(Base):
    __tablename__ = "dead_letters"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    source: Mapped[str] = mapped_column(String(128), nullable=False)
    payload: Mapped[dict] = mapped_column(JSONB, nullable=False)
    error_class: Mapped[str] = mapped_column(String(64), nullable=False)
    recovery_action: Mapped[str | None] = mapped_column(String(512), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class PlatformSyncState(Base):
    """One row per platform, tracking the background order-status sync job (read-only
    mirror of Printerval's own status, see Order.printerval_status) — lets the web
    dashboard show a live "syncing / idle" indicator without polling Celery directly."""

    __tablename__ = "platform_sync_state"

    platform_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("platforms.id"), primary_key=True)
    is_running: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    last_started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    worker_task_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    run_token: Mapped[uuid.UUID | None] = mapped_column(nullable=True)
    last_heartbeat_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    progress: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    last_result: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    last_error: Mapped[str | None] = mapped_column(String(1024), nullable=True)


class SyncJob(Base):
    """Durable progress for a user-requested or scheduled synchronization job."""

    __tablename__ = "sync_jobs"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    platform_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("platforms.id"), nullable=False)
    created_by_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    job_type: Mapped[str] = mapped_column(String(64), nullable=False)
    scope_fingerprint: Mapped[str] = mapped_column(String(128), nullable=False)
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="queued")
    order_ids: Mapped[list | None] = mapped_column(JSONB, nullable=True)
    filters: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    total: Mapped[int] = mapped_column(nullable=False, default=0)
    processed: Mapped[int] = mapped_column(nullable=False, default=0)
    updated: Mapped[int] = mapped_column(nullable=False, default=0)
    failed: Mapped[int] = mapped_column(nullable=False, default=0)
    worker_task_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    last_heartbeat_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    progress_phase: Mapped[str | None] = mapped_column(String(64), nullable=True)
    current_order_code: Mapped[str | None] = mapped_column(String(64), nullable=True)
    message: Mapped[str | None] = mapped_column(String(1024), nullable=True)
    error_summary: Mapped[str | None] = mapped_column(String(1024), nullable=True)
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


class FinanceNote(Base):
    """Admin notes on orders or designers for tracking, payroll notes, and reviews."""

    __tablename__ = "finance_notes"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    platform_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("platforms.id"), nullable=True)
    target_type: Mapped[str] = mapped_column(String(32), nullable=False)  # 'order' or 'designer'
    order_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("orders.id"), nullable=True)
    order_code: Mapped[str | None] = mapped_column(String(64), nullable=True)
    designer_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), nullable=True)
    designer_name: Mapped[str | None] = mapped_column(String(255), nullable=True)
    author_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), nullable=True)
    author_name: Mapped[str] = mapped_column(String(255), nullable=False, default="Admin")
    content: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )


class TelegramActionLog(Base):
    """Audit log & opaque token store for Telegram inline callbacks (Approve/Reject Fix, etc.)."""

    __tablename__ = "telegram_action_logs"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    order_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("orders.id"), nullable=True)
    actor_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), nullable=True)
    action_type: Mapped[str] = mapped_column(String(64), nullable=False)
    callback_token: Mapped[str] = mapped_column(String(64), unique=True, index=True, nullable=False)
    payload: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="pending")
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    executed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class TelegramFixConversation(Base):
    """Per-admin Telegram delivery state for cleaning a completed Fix flow."""

    __tablename__ = "telegram_fix_conversations"
    __table_args__ = (
        UniqueConstraint("order_id", "chat_id", "root_message_id", name="uq_telegram_fix_conversation_root"),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    order_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("orders.id", ondelete="CASCADE"), nullable=False, index=True)
    chat_id: Mapped[str] = mapped_column(String(64), nullable=False)
    root_message_id: Mapped[int] = mapped_column(nullable=False)
    transient_message_ids: Mapped[list] = mapped_column(JSONB, nullable=False, default=list, server_default=text("'[]'::jsonb"))
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="active", server_default=text("'active'"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    cleaned_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class TelegramMessageTemplate(Base):
    """Admin-editable text template for a Telegram notification event."""

    __tablename__ = "telegram_message_templates"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    template_key: Mapped[str] = mapped_column(String(64), unique=True, nullable=False)
    audience: Mapped[str] = mapped_column(String(16), nullable=False)
    body: Mapped[str] = mapped_column(Text, nullable=False)
    active: Mapped[bool] = mapped_column(
        Boolean, default=True, server_default=text("true"), nullable=False
    )
    version: Mapped[int] = mapped_column(Integer, default=1, server_default=text("1"), nullable=False)
    updated_by_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )


class TelegramConfigurationAudit(Base):
    """Append-only audit for Admin changes to Telegram routing/templates."""

    __tablename__ = "telegram_configuration_audits"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    actor_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    target_user_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), nullable=True)
    template_key: Mapped[str | None] = mapped_column(String(64), nullable=True)
    action_type: Mapped[str] = mapped_column(String(64), nullable=False)
    before: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    after: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


SUPPORT_COMPARE_SCHEMA = "support_compare_image"


class SupportHistoricalJob(Base):
    """Read model of a pool entry (one historical/live job) in the Support image pool."""

    __tablename__ = "historical_jobs"
    __table_args__ = {"schema": SUPPORT_COMPARE_SCHEMA}

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True)
    source_system: Mapped[str] = mapped_column(String(32), nullable=False)
    external_order_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    custom_config: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    custom_config_synced_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class SupportCompareRun(Base):
    """Read model for a database-backed duplicate comparison run."""

    __tablename__ = "comparison_runs"
    __table_args__ = (
        Index("ix_support_compare_comparison_runs_status", "run_status", "source_kind"),
        {"schema": SUPPORT_COMPARE_SCHEMA},
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True)
    source_kind: Mapped[str] = mapped_column(String(32), nullable=False)
    platform_id: Mapped[uuid.UUID | None] = mapped_column(nullable=True)
    model_version: Mapped[str] = mapped_column(String(128), nullable=False)
    embedding_dim: Mapped[int] = mapped_column(Integer, nullable=False)
    classifier_version: Mapped[str] = mapped_column(String(64), nullable=False)
    run_status: Mapped[str] = mapped_column(String(16), nullable=False, default="running")
    baseline_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    requested_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    processed_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    duplicate_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    error_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    promote_new_images: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class SupportCompareJob(Base):
    """Queue entry claimed by the Support machine that owns the DINO runtime."""

    __tablename__ = "comparison_jobs"
    __table_args__ = (
        Index("ix_support_compare_jobs_claim", "status", "created_at"),
        Index(
            "ix_support_compare_jobs_notification",
            "status",
            "notification_sent_at",
            "finished_at",
        ),
        CheckConstraint(
            "source_kind IN ('support_unchecked')",
            name="ck_support_compare_job_source_kind",
        ),
        CheckConstraint(
            "status IN ('queued', 'running', 'completed', 'failed')",
            name="ck_support_compare_job_status",
        ),
        {"schema": SUPPORT_COMPARE_SCHEMA},
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    source_kind: Mapped[str] = mapped_column(String(32), nullable=False, default="support_unchecked")
    platform_id: Mapped[uuid.UUID] = mapped_column(nullable=False)
    requested_by_id: Mapped[uuid.UUID | None] = mapped_column(nullable=True)
    chat_id: Mapped[str] = mapped_column(String(64), nullable=False)
    requested_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default=text("0"))
    status: Mapped[str] = mapped_column(
        String(16), nullable=False, default="queued", server_default=text("'queued'")
    )
    worker_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    device_id: Mapped[uuid.UUID | None] = mapped_column(nullable=True)
    # Orders this job compares, frozen when Support pressed "Có" (NULL on jobs created before this).
    order_ids: Mapped[list | None] = mapped_column(JSONB, nullable=True)
    claimed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    heartbeat_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    run_id: Mapped[uuid.UUID | None] = mapped_column(nullable=True)
    model_version: Mapped[str | None] = mapped_column(String(128), nullable=True)
    processed_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default=text("0"))
    duplicate_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default=text("0"))
    error_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default=text("0"))
    summary: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    notification_sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


class SupportCompareItem(Base):
    """One source order/preview image processed by a comparison run."""

    __tablename__ = "comparison_items"
    __table_args__ = (
        Index(
            "ix_support_compare_comparison_items_order",
            "platform_id",
            "order_id",
            "processing_status",
        ),
        Index("ix_support_compare_comparison_items_run_status", "run_id", "processing_status"),
        UniqueConstraint(
            "run_id",
            "order_id",
            "image_url_sha256",
            "model_version",
            name="uq_support_compare_comparison_item_source",
        ),
        {"schema": SUPPORT_COMPARE_SCHEMA},
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True)
    run_id: Mapped[uuid.UUID] = mapped_column(nullable=False)
    platform_id: Mapped[uuid.UUID] = mapped_column(nullable=False)
    order_id: Mapped[uuid.UUID] = mapped_column(nullable=False)
    external_order_id: Mapped[str] = mapped_column(String(128), nullable=False)
    product_name: Mapped[str | None] = mapped_column(String(512), nullable=True)
    source_state: Mapped[str | None] = mapped_column(String(32), nullable=True)
    source_printerval_status: Mapped[str | None] = mapped_column(String(32), nullable=True)
    source_order_version: Mapped[int | None] = mapped_column(Integer, nullable=True)
    image_url: Mapped[str] = mapped_column(Text, nullable=False)
    image_url_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    embedding: Mapped[bytes | None] = mapped_column(LargeBinary, nullable=True)
    embedding_dim: Mapped[int | None] = mapped_column(Integer, nullable=True)
    model_version: Mapped[str] = mapped_column(String(128), nullable=False)
    phash: Mapped[str | None] = mapped_column(String(128), nullable=True)
    color_l: Mapped[float | None] = mapped_column(nullable=True)
    color_a: Mapped[float | None] = mapped_column(nullable=True)
    color_b: Mapped[float | None] = mapped_column(nullable=True)
    classification: Mapped[str | None] = mapped_column(String(32), nullable=True)
    is_duplicate: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    processing_status: Mapped[str] = mapped_column(String(16), nullable=False, default="pending")
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    pool_promoted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    pool_promotion_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    # pending_review: model flagged a duplicate, waiting for the localhost review.
    # selected_duplicate: reviewer picked a candidate (Telegram confirmation next).
    # ai_wrong / no_match: model wrong / nothing found; order stays in Chưa kiểm tra
    # until Support runs /handle.
    review_status: Mapped[str | None] = mapped_column(String(24), nullable=True)
    selected_candidate_id: Mapped[uuid.UUID | None] = mapped_column(nullable=True)
    reviewed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class SupportCompareCandidate(Base):
    """A historical image candidate awaiting optional Support review."""

    __tablename__ = "comparison_candidates"
    __table_args__ = (
        Index(
            "ix_support_compare_candidates_review_queue",
            "classification",
            "decision_status",
            "telegram_notified_at",
        ),
        UniqueConstraint(
            "comparison_item_id",
            "historical_asset_id",
            "classifier_version",
            name="uq_support_compare_candidate_asset_classifier",
        ),
        {"schema": SUPPORT_COMPARE_SCHEMA},
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True)
    comparison_item_id: Mapped[uuid.UUID] = mapped_column(nullable=False)
    historical_job_id: Mapped[uuid.UUID | None] = mapped_column(nullable=True)
    historical_asset_id: Mapped[uuid.UUID] = mapped_column(nullable=False)
    matched_external_order_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    matched_product_name: Mapped[str | None] = mapped_column(String(512), nullable=True)
    matched_image_url: Mapped[str] = mapped_column(Text, nullable=False)
    rank: Mapped[int] = mapped_column(Integer, nullable=False)
    visual_similarity: Mapped[float] = mapped_column(nullable=False)
    phash_distance: Mapped[int | None] = mapped_column(Integer, nullable=True)
    ssim: Mapped[float | None] = mapped_column(nullable=True)
    color_delta_e: Mapped[float | None] = mapped_column(nullable=True)
    classification: Mapped[str] = mapped_column(String(32), nullable=False)
    confidence: Mapped[float] = mapped_column(nullable=False)
    reasons: Mapped[list | None] = mapped_column(JSONB, nullable=True)
    classifier_version: Mapped[str] = mapped_column(String(64), nullable=False)
    decision_status: Mapped[str] = mapped_column(String(24), nullable=False, default="pending")
    decided_by_id: Mapped[uuid.UUID | None] = mapped_column(nullable=True)
    decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    telegram_notified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class SupportWorkerDevice(Base):
    """A Support machine granted by one Support login. It serves the whole platform while its agent
    stays online (``last_seen_at``) until it is revoked, expires or its owner is deactivated.
    ``presence_at`` is no longer used (the web page does not need to stay open)."""

    __tablename__ = "worker_devices"
    __table_args__ = (
        CheckConstraint(
            "status IN ('pending', 'approved', 'revoked')", name="ck_support_worker_device_status"
        ),
        {"schema": SUPPORT_COMPARE_SCHEMA},
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    machine_name: Mapped[str] = mapped_column(String(128), nullable=False)
    user_code: Mapped[str | None] = mapped_column(String(16), nullable=True)
    device_code_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="pending")
    user_id: Mapped[uuid.UUID | None] = mapped_column(nullable=True)
    platform_id: Mapped[uuid.UUID | None] = mapped_column(nullable=True)
    token_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    token_delivery: Mapped[str | None] = mapped_column(Text, nullable=True)
    approved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    presence_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_seen_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    busy_with: Mapped[str | None] = mapped_column(String(64), nullable=True)
    # Self-reported by the agent (device kind, pool/job progress); shown to every Support account.
    agent_info: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


class SupportSearchJob(Base):
    """An image-search request queued for a Support machine (it owns the DINO model)."""

    __tablename__ = "search_jobs"
    __table_args__ = (
        CheckConstraint(
            "status IN ('queued', 'running', 'completed', 'failed')", name="ck_support_search_job_status"
        ),
        {"schema": SUPPORT_COMPARE_SCHEMA},
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    platform_id: Mapped[uuid.UUID] = mapped_column(nullable=False)
    requested_by_id: Mapped[uuid.UUID | None] = mapped_column(nullable=True)
    filename: Mapped[str | None] = mapped_column(String(255), nullable=True)
    image: Mapped[bytes | None] = mapped_column(LargeBinary, nullable=True)
    top_k: Mapped[int] = mapped_column(Integer, nullable=False, default=10)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="queued")
    device_id: Mapped[uuid.UUID | None] = mapped_column(nullable=True)
    claimed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    heartbeat_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    result: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


class SupportReviewAccess(Base):
    """Password of the hidden duplicate-review area (one per platform, shared by its Support users)."""

    __tablename__ = "review_access"
    __table_args__ = {"schema": SUPPORT_COMPARE_SCHEMA}

    platform_id: Mapped[uuid.UUID] = mapped_column(primary_key=True)
    password_hash: Mapped[str] = mapped_column(String(255), nullable=False)
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    failed_attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    locked_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    updated_by_id: Mapped[uuid.UUID | None] = mapped_column(nullable=True)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
