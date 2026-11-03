""""Đã sửa gì": the note Printerval requires to take a job out of Fix (PM rule of 29/10/2026).

Printerval refuses to move a job from FIX to review/out-review/confirm/done unless the status change
carries ``fix_done_note``: a short account of what was fixed, posted into the job's chat for its reviewer.
Its rule (``fixDoneNoteError`` on Printerval's page): trimmed, CRLF as LF; at most 1000 characters; and
either a http(s) link or at least 10 characters once runs of whitespace count as one.

Tacahu asks the person resubmitting a Fix for it, stores it on the order (``Order.fix_done_note``) and the
Review push sends it; when Printerval still refuses (``code: fix_done_note``), the Admin writes it on the
order page and the push is sent again (``answer_fix_done_note``).
"""

from __future__ import annotations

import re
import uuid
from datetime import UTC, datetime

from sqlalchemy.orm import Session

from app.adapters.db.models import Order, User, WorkflowEvent
from app.application.concurrency import lock_order_for_command
from app.application.operations import run_idempotent
from app.domain.models import OrderState

MIN_TEXT = 10
MAX_TEXT = 1000
_LINK = re.compile(r"https?://\S", re.IGNORECASE)


class FixDoneNoteError(ValueError):
    """The note is missing or does not meet the rule; the message is shown to the user."""


def clean(note: str | None) -> str:
    return (note or "").replace("\r\n", "\n").replace("\r", "\n").strip()


def note_error(note: str | None) -> str | None:
    """Why the note cannot be sent, or None. Counted in code points like Printerval (mb_strlen)."""
    note = clean(note)
    if not note:
        return f'Hãy ghi "Đã sửa gì" (từ {MIN_TEXT} ký tự, hoặc dán link ảnh/file đã sửa)'
    if len(note) > MAX_TEXT:
        return f'"Đã sửa gì" tối đa {MAX_TEXT} ký tự (đang {len(note)})'
    if _LINK.search(note) or len(re.sub(r"\s+", " ", note)) >= MIN_TEXT:
        return None
    return f'"Đã sửa gì" quá ngắn: ghi từ {MIN_TEXT} ký tự trở lên, hoặc dán link ảnh/file đã sửa'


def needs_note(order: Order) -> bool:
    """A resubmission answering a Fix: the job is still in Fix on the platform (Tacahu never pushes Doing)."""
    return (order.printerval_status or "").lower() == "fix" or order.state == OrderState.REVISION.value


def require_note(order: Order, note: str | None) -> str | None:
    """Validate and store the note when this submission needs one; returns what was stored."""
    if not needs_note(order):
        return None
    error = note_error(note)
    if error:
        raise FixDoneNoteError(error)
    order.fix_done_note = clean(note)
    return order.fix_done_note


def answer_fix_done_note(
    session: Session,
    *,
    order_id: uuid.UUID,
    platform_id: uuid.UUID,
    admin: User,
    note: str,
    request_id: str,
) -> dict:
    """Admin writes the note Printerval asked for after refusing a Review push; the caller queues the push."""
    from app.application.printerval_alerts import pending_push_question

    error = note_error(note)
    if error:
        raise FixDoneNoteError(error)
    note = clean(note)

    def _do() -> dict:
        order = lock_order_for_command(session, order_id=order_id, platform_id=platform_id)
        if order is None:
            raise LookupError("Không tìm thấy đơn hàng")
        alert = pending_push_question(session, order, "fix_done_note")
        if alert is None:
            raise FixDoneNoteError('Đơn này không chờ ghi "Đã sửa gì"')
        if order.state not in (OrderState.QC_PENDING.value, OrderState.REVISION.value):
            raise FixDoneNoteError("Đơn không còn ở Review/Fix")
        old_state = order.state
        order.fix_done_note = note
        order.state = OrderState.QC_PENDING.value
        order.status_changed_at = datetime.now(UTC)  # a fresh grace window before a "fix" counts as new
        who = admin.full_name or admin.username
        session.add(WorkflowEvent(
            order_id=order.id, from_state=old_state, to_state=OrderState.QC_PENDING.value, actor_id=admin.id,
            evidence={
                "action": "WRITE_FIX_DONE_NOTE",
                "actor_name": who,
                "actor_role": admin.role,
                "fix_done_note": note,
                "description": f'Admin {who} ghi "Đã sửa gì" và gửi lại Review',
            },
        ))
        session.flush()
        return {
            "order_id": str(order.id),
            "order_code": order.external_order_id,
            "alert_id": str(alert.id),
            "target_status": (alert.payload or {}).get("target_status") or "Review",
        }

    return run_idempotent(
        session, f"fix-done-note:{order_id}:{request_id}", "answer_fix_done_note", _do, request_fingerprint=note[:200]
    )
