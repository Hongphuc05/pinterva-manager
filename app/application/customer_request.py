"""Printerval's "Đơn có ghi chú riêng của khách" question (its rule of 18/11/2026, reworded 24/11).

When the buyer left a note on the order, Printerval refuses to take the job to Review (``code:
need_customer_request_answer``, with the note as ``delivery_note``) until someone answers whether the
design was changed to follow it: ``customer_request_answer`` ``no`` (design shared by every order of the
product) or ``yes`` plus ``customer_request_answer_note`` (what was changed; the file then serves only
this order). Printerval records who answered and holds them responsible, so Tacahu never answers by
itself: the refusal becomes an open question on the order, the Admin answers on the order page, and
the Review push is sent again with the answer.
"""

from __future__ import annotations

import re
import uuid

from sqlalchemy.orm import Session

from app.adapters.db.models import User, WorkflowEvent
from app.application.concurrency import lock_order_for_command
from app.application.operations import run_idempotent
from app.domain.models import OrderState

ANSWERS = ("yes", "no")
MIN_NOTE = 3  # Printerval's own modal: at least 3 characters once whitespace runs collapse
MAX_NOTE = 500


class CustomerRequestError(ValueError):
    """The answer cannot be taken; the message is shown to the Admin."""


def clean_note(note: str | None) -> str:
    return re.sub(r"\s+", " ", note or "").strip()


def answer_fields(answer: str, note: str | None) -> dict:
    """The fields Printerval's page adds to the status change it sends again."""
    if answer not in ANSWERS:
        raise CustomerRequestError("Chọn Có hoặc Không")
    if answer == "no":
        return {"customer_request_answer": "no"}
    note = clean_note(note)
    if len(note) < MIN_NOTE:
        raise CustomerRequestError(f"Chọn Có thì ghi đã sửa gì theo ghi chú (từ {MIN_NOTE} ký tự)")
    if len(note) > MAX_NOTE:
        raise CustomerRequestError(f"Đã sửa gì tối đa {MAX_NOTE} ký tự")
    return {"customer_request_answer": "yes", "customer_request_answer_note": note}


def answer_customer_request(
    session: Session,
    *,
    order_id: uuid.UUID,
    platform_id: uuid.UUID,
    admin: User,
    answer: str,
    note: str | None,
    request_id: str,
) -> dict:
    """Admin answers the question Printerval asked when refusing a Review push; the caller queues the push."""
    from app.application.printerval_alerts import pending_push_question

    fields = answer_fields(answer, note)

    def _do() -> dict:
        order = lock_order_for_command(session, order_id=order_id, platform_id=platform_id)
        if order is None:
            raise LookupError("Không tìm thấy đơn hàng")
        alert = pending_push_question(session, order, "customer_request")
        if alert is None:
            raise CustomerRequestError("Đơn này không chờ trả lời về ghi chú của khách")
        if order.state not in (OrderState.QC_PENDING.value, OrderState.REVISION.value):
            raise CustomerRequestError("Đơn không còn ở Review/Fix")
        who = admin.full_name or admin.username
        said = "Có, đã sửa theo ghi chú" if answer == "yes" else "Không, design chung"
        session.add(WorkflowEvent(
            order_id=order.id, from_state=order.state, to_state=order.state, actor_id=admin.id,
            evidence={
                "action": "ANSWER_CUSTOMER_REQUEST",
                "actor_name": who,
                "actor_role": admin.role,
                "delivery_note": (alert.payload or {}).get("delivery_note"),
                **fields,
                "description": f"Admin {who} trả lời ghi chú riêng của khách: {said}, gửi lại Review",
            },
        ))
        session.flush()
        return {
            "order_id": str(order.id),
            "order_code": order.external_order_id,
            "state": order.state,
            "alert_id": str(alert.id),
            "target_status": (alert.payload or {}).get("target_status") or "Review",
            "fields": fields,
        }

    return run_idempotent(
        session, f"customer-request:{order_id}:{request_id}", "answer_customer_request", _do,
        request_fingerprint=f"{answer}:{fields.get('customer_request_answer_note', '')}"[:200],
    )
