"""One command path for internal assignment and Printerval assignment sync."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

from sqlalchemy.orm import Session

from app.adapters.db.models import (
    Assignment,
    Order,
    PrintervalAssignmentRequest,
    User,
    WorkflowEvent,
)
from app.application.concurrency import require_expected_order_version
from app.application.printerval_assignment_requests import (
    DEFAULT_DESIGNER,
    PrintervalAssignmentValidationError,
    create_request,
    is_default_designer,
    normalize_printerval_status,
)
from app.domain.models import OrderState


class AssignmentCommandError(ValueError):
    pass


def queue_assignment_command(
    session: Session,
    *,
    platform_id: uuid.UUID,
    actor: User,
    order_ids: list[uuid.UUID],
    designer_id: uuid.UUID | None,
    printerval_designer: str | None,
    printerval_status: str,
    expected_versions: dict[uuid.UUID, int] | None = None,
) -> tuple[list[PrintervalAssignmentRequest], int]:
    """Persist one assignment intent for each selected order and enqueue its sync.

    `order_ids` is a command snapshot, so every selected row is validated against
    the active platform before any worker is sent to Printerval.
    """
    if not order_ids:
        raise AssignmentCommandError("Danh sách đơn hàng không được để trống")
    if len(set(order_ids)) != len(order_ids):
        raise AssignmentCommandError("Danh sách đơn hàng bị trùng")
    try:
        printerval_status = normalize_printerval_status(printerval_status)
    except PrintervalAssignmentValidationError as exc:
        raise AssignmentCommandError(str(exc)) from exc

    designer: User | None = None
    if designer_id is not None:
        designer = session.get(User, designer_id)
        if designer is None or not designer.active:
            raise AssignmentCommandError("Designer not found")

    status_state_map = {
        "Doing": OrderState.IN_PROGRESS,
        "Review": OrderState.QC_PENDING,
        "Fix": OrderState.REVISION,
        "Done": OrderState.DONE,
        "Waiting": OrderState.WAITING,
        "Skipped": OrderState.DONE,
    }
    target_state = status_state_map.get(printerval_status, OrderState.IN_PROGRESS)

    designer_option = (printerval_designer or "").strip()
    # "Mặc định" (any spelling): the Designer's own Printerval option when set, else the default of the
    # order's mother account, resolved when the request runs (printerval_assignment_requests).
    if designer is not None and is_default_designer(designer_option):
        designer_option = (designer.printerval_designer_option or "").strip() or DEFAULT_DESIGNER

    # The "Đổi trạng thái Print" action deliberately sends no internal or
    # Printerval Designer.  It is an external reconciliation command, not a
    # Tacahu workflow transition: preserve the card's tab and the time it
    # entered that tab (status_changed_at/review_submitted_at).
    is_external_status_only = designer is None and not designer_option

    orders = (
        session.query(Order)
        .filter(Order.id.in_(order_ids), Order.platform_id == platform_id)
        .order_by(Order.id)
        .with_for_update()
        .all()
    )
    if len(orders) != len(order_ids):
        raise AssignmentCommandError("Một số đơn hàng không tồn tại hoặc không thuộc nền tảng này")
    for order in orders:
        require_expected_order_version(order, (expected_versions or {}).get(order.id))

    requests: list[PrintervalAssignmentRequest] = []
    now_utc = datetime.now(UTC)
    if designer_option:
        for order in orders:
            if designer is not None:
                _upsert_internal_assignment(session, order, designer)
            order.state = target_state.value
            order.status_changed_at = now_utc
            try:
                requests.append(
                    create_request(
                        session,
                        order=order,
                        internal_designer=designer or actor,
                        platform_id=platform_id,
                        designer_option=designer_option,
                        target_status=printerval_status,
                    )
                )
            except PrintervalAssignmentValidationError as exc:
                raise AssignmentCommandError(str(exc)) from exc

        session.commit()

        # Telegram notification for designer
        if designer is not None:
            try:
                from app.workers.telegram_tasks import (
                    async_notify_designer_new_order,
                    safe_dispatch_telegram_task,
                )

                for order in orders:
                    safe_dispatch_telegram_task(async_notify_designer_new_order, str(order.id), str(designer.id))
            except Exception:
                pass

        from app.workers.assignment_sync_tasks import sync_printerval_assignment_request

        for request in requests:
            sync_printerval_assignment_request.delay(str(request.id))
        return requests, len(requests)

    for order in orders:
        if designer is not None:
            _upsert_internal_assignment(session, order, designer)
        if not is_external_status_only:
            order.state = target_state.value
            order.status_changed_at = now_utc
    session.commit()

    # Telegram notification for designer
    if designer is not None:
        try:
            from app.workers.telegram_tasks import (
                async_notify_designer_new_order,
                safe_dispatch_telegram_task,
            )

            for order in orders:
                safe_dispatch_telegram_task(async_notify_designer_new_order, str(order.id), str(designer.id))
        except Exception:
            pass

    # Status-only commands use the same durable request as Designer+Status commands.
    # This makes queued/running/failure visible in Order.printerval_assignment_lifecycle.
    for order in orders:
        try:
            requests.append(
                create_request(
                    session,
                    order=order,
                    internal_designer=designer or actor,
                    platform_id=platform_id,
                    designer_option=None,
                    target_status=printerval_status,
                )
            )
        except PrintervalAssignmentValidationError as exc:
            raise AssignmentCommandError(str(exc)) from exc

    from app.workers.assignment_sync_tasks import sync_printerval_assignment_request

    for request in requests:
        sync_printerval_assignment_request.delay(str(request.id))
    return requests, len(orders)


def _upsert_internal_assignment(session: Session, order: Order, designer: User) -> None:
    # Cancelled assignments are immutable history.  Re-assigning an order must
    # update only its current active assignment, or create a fresh row after a
    # revoke.  Querying the whole history with one_or_none() crashes as soon as
    # an order has been revoked more than once.
    assignment = (
        session.query(Assignment)
        .filter(
            Assignment.order_id == order.id,
            Assignment.status.in_(("draft", "approved")),
        )
        .order_by(Assignment.created_at.desc())
        .first()
    )
    if assignment is None:
        session.add(Assignment(order_id=order.id, designer_id=designer.id, status="approved"))
    else:
        assignment.designer_id = designer.id
        assignment.status = "approved"


def revoke_assignment_command(
    session: Session,
    *,
    platform_id: uuid.UUID,
    actor: User,
    order_ids: list[uuid.UUID],
    expected_versions: dict[uuid.UUID, int] | None = None,
) -> int:
    """Revoke active assignments for orders before designer submits work.
    Reverts order state to WAITING, clears assigned designer, and cancels active assignments.
    """
    if not order_ids:
        raise AssignmentCommandError("Danh sách đơn hàng không được để trống")
    if len(set(order_ids)) != len(order_ids):
        raise AssignmentCommandError("Danh sách đơn hàng bị trùng")

    orders = (
        session.query(Order)
        .filter(Order.id.in_(order_ids), Order.platform_id == platform_id)
        .order_by(Order.id)
        .with_for_update()
        .all()
    )
    if len(orders) != len(order_ids):
        raise AssignmentCommandError("Một số đơn hàng không tồn tại hoặc không thuộc nền tảng này")
    for order in orders:
        require_expected_order_version(order, (expected_versions or {}).get(order.id))

    # Only allowed before designer submits review (state not in QC_PENDING, RESULT_SUBMITTED, REVIEW, DONE, etc.)
    non_revocable = [
        order.external_order_id
        for order in orders
        if order.review_submitted_at is not None
        or (order.state or "").upper() in ("QC_PENDING", "RESULT_SUBMITTED", "REVIEW", "DONE", "COMPLETED", "CLAIMED_IMPORTED")
    ]
    if non_revocable:
        raise AssignmentCommandError(
            f"Chỉ có thể hủy chia đơn trước khi Designer nộp bài. Các đơn sau đã nộp hoặc hoàn thành: {', '.join(non_revocable)}"
        )

    for order in orders:
        prev_state = order.state
        active_assignments = (
            session.query(Assignment)
            .filter(Assignment.order_id == order.id, Assignment.status.in_(("draft", "approved")))
            .all()
        )
        for assignment in active_assignments:
            assignment.status = "cancelled"
            assignment.cancel_reason = f"Revoked by admin {actor.username}"

        order.printerval_designer = None
        if order.duplicate_check_status == "duplicate":
            # Tagged duplicate: back to the Duplicate Board's "Đơn hàng" column (in Doing, as when it
            # was first flagged), not to the ordinary Waiting queue.
            order.work_domain = "duplicate"
            order.state = OrderState.IN_PROGRESS.value
        else:
            order.state = OrderState.WAITING.value
        order.status_changed_at = datetime.now(UTC)
        session.add(
            WorkflowEvent(
                order_id=order.id,
                from_state=prev_state,
                to_state=order.state,
                actor_id=actor.id,
                evidence={
                    "source": "assignment_revocation",
                    "action": "assignment_revoked",
                    "revoked_by": actor.username,
                },
            )
        )

    session.commit()
    return len(orders)
