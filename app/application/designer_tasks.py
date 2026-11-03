from __future__ import annotations

import uuid
from datetime import UTC, datetime

from sqlalchemy import and_, func, or_
from sqlalchemy.orm import Session

from app.adapters.db.models import (
    ApprovalDecision,
    ApprovalRequest,
    Assignment,
    Order,
    ResultVersion,
    User,
    WorkflowEvent,
)
from app.adapters.google.drive_interface import DriveAdapter
from app.application.concurrency import require_expected_order_version
from app.application.fix_done_note import require_note
from app.application.operations import run_idempotent
from app.application.order_transitions import apply_transition
from app.application.processing_leases import (
    acquire_processing_lease,
    ensure_processing_lease,
    heartbeat_processing_lease,
    release_processing_lease,
)
from app.application.result_images import attach_images
from app.application.sanitization import sanitize_order_detail_for_designer
from app.domain.models import OrderState

ACTIVE_TASK_STATES = {
    OrderState.WAITING.value,
    OrderState.IN_PROGRESS.value,
}
FIX_TASK_STATE = OrderState.REVISION.value
SUB_STATUSES = {"todo", "doing", "fixing", "done", "waiting_template"}


class TaskNotFoundError(Exception):
    """The assignment is not an active task owned by this designer."""


class DriveValidationError(Exception):
    """A result cannot be submitted because Drive did not verify the file."""


class DriveUnavailableError(Exception):
    """Drive could not be reached or authenticated, so no submission was recorded."""


def _is_active_task_for_designer(order: Order) -> bool:
    """A Printerval Fix must be explicitly released by Admin before work resumes."""
    return order.state in ACTIVE_TASK_STATES or (
        order.state == FIX_TASK_STATE and bool(order.fix_approved_by_admin)
    )


# A submitted order stays editable for its Designer until Printerval confirms it:
# Printerval now raises change requests in its own chat, not in the result link.
RESUBMIT_STATES = {OrderState.QC_PENDING.value, OrderState.DONE.value}
PRINTERVAL_CLOSED_STATUSES = {"confirm", "done"}


def _can_resubmit(order: Order) -> bool:
    return (
        order.state in RESUBMIT_STATES
        and (order.printerval_status or "").lower() not in PRINTERVAL_CLOSED_STATUSES
    )


def _owned_task(
    session: Session,
    assignment_id: uuid.UUID,
    designer_id: uuid.UUID,
    *,
    lock: bool,
    allow_resubmit: bool = False,
) -> tuple[Assignment, Order]:
    assignment_query = session.query(Assignment).filter(
        Assignment.id == assignment_id,
        Assignment.designer_id == designer_id,
        Assignment.status == "approved",
    )
    if lock:
        assignment_query = assignment_query.with_for_update()
    assignment = assignment_query.one_or_none()
    if assignment is None:
        raise TaskNotFoundError()

    order_query = session.query(Order).filter(Order.id == assignment.order_id)
    if lock:
        order_query = order_query.with_for_update()
    order = order_query.one_or_none()
    if order is None or not (
        _is_active_task_for_designer(order) or (allow_resubmit and _can_resubmit(order))
    ):
        raise TaskNotFoundError()
    return assignment, order


def list_my_tasks(session: Session, designer_id: uuid.UUID) -> list[dict]:
    rows = (
        session.query(Assignment, Order)
        .join(Order, Order.id == Assignment.order_id)
        .filter(
            Assignment.designer_id == designer_id,
            Assignment.status == "approved",
            or_(
                Order.state.in_(ACTIVE_TASK_STATES),
                and_(
                    Order.state == FIX_TASK_STATE,
                    Order.fix_approved_by_admin.is_(True),
                ),
            ),
        )
        .order_by(Order.deadline_tacahu.nullslast(), Order.created_at.desc())
        .all()
    )
    tasks = []
    for assignment, order in rows:
        versions = (
            session.query(ResultVersion)
            .filter(ResultVersion.assignment_id == assignment.id)
            .order_by(ResultVersion.version_marker.desc())
            .all()
        )
        history = []
        for version in versions:
            approval = (
                session.query(ApprovalRequest)
                .filter(
                    ApprovalRequest.kind == "qc", ApprovalRequest.target_version_id == version.id
                )
                .one_or_none()
            )
            decision = (
                session.query(ApprovalDecision)
                .filter(ApprovalDecision.approval_request_id == approval.id)
                .one_or_none()
                if approval
                else None
            )
            history.append(
                {
                    "id": str(version.id),
                    "drive_url": version.drive_url,
                    "version_marker": version.version_marker,
                    "submitted_at": (
                        version.submitted_at.isoformat() if version.submitted_at else None
                    ),
                    "qc_feedback": decision.comment if decision else None,
                }
            )
        from app.adapters.printerval.row_mapper import normalize_order_custom_config_and_sources
        norm_config, norm_sources = normalize_order_custom_config_and_sources(
            order.custom_config, order.source_files, order.product_skus
        )
        order_dict = {
            "id": str(order.id),
            "version": order.version,
            "external_order_id": order.external_order_id,
            "state": order.state,
            "product_name": order.product_name,
            "thumbnail_url": order.thumbnail_url,
            "sku": order.sku,
            "product_category": order.product_category,
            "product_variants": order.product_variants,
            "product_skus": order.product_skus,
            "deadline_tacahu": (
                order.deadline_tacahu.isoformat() if order.deadline_tacahu else None
            ),
            "created_at": order.created_at.isoformat() if order.created_at else None,
            "updated_at": order.updated_at.isoformat() if order.updated_at else None,
            "processing_lock_owned_by_me": order.processing_lock_owner_id == designer_id,
            "processing_lock_expires_at": (
                order.processing_lock_expires_at.isoformat()
                if order.processing_lock_expires_at else None
            ),
            "note_outsource": order.note_outsource,
            "fix_return_count": order.fix_return_count,
            "designer_note": order.designer_note,
            "designer_note_released_for_fix": order.designer_note_released_for_fix,
            "template_missing": order.template_missing,
            "suppress_note_outsource_for_designer": order.suppress_note_outsource_for_designer,
            "custom_config": norm_config if norm_config is not None else order.custom_config,
            "sku_image_url": order.sku_image_url,
            "external_order_url": order.external_order_url,
            "source_files": norm_sources if norm_sources is not None else order.source_files,
            "source_download_all_url": order.source_download_all_url,
            "design_tool_url": order.design_tool_url,
            "product_image_urls": order.product_image_urls or ([order.thumbnail_url] if order.thumbnail_url else []),
        }
        order_dict = sanitize_order_detail_for_designer(order_dict).model_dump()
        tasks.append(
            {
                "assignment_id": str(assignment.id),
                "sub_status": assignment.sub_status,
                "order": order_dict,
                # Submission URLs are an Admin-only audit trail. A Designer
                # cannot reopen previously submitted links from this endpoint.
                "result_versions": [],
            }
        )
    return tasks


def start_task(
    session: Session,
    assignment_id: uuid.UUID,
    designer_id: uuid.UUID,
    idempotency_key: str,
    request_fingerprint: str,
    expected_version: int | None = None,
    enforce_processing_lease: bool = True,
) -> dict:
    def _do() -> dict:
        assignment, order = _owned_task(session, assignment_id, designer_id, lock=True)
        require_expected_order_version(order, expected_version)
        lease_expires_at = (
            acquire_processing_lease(session, order, actor_id=designer_id)
            if enforce_processing_lease
            else None
        )
        if order.state == OrderState.REVISION.value:
            sub_status = "fixing"
        else:
            sub_status = "doing"
        apply_transition(
            session, order, OrderState.IN_PROGRESS, actor_id=designer_id,
            evidence={"source": "designer_task_start"}, commit=False,
        )
        assignment.sub_status = sub_status
        session.add(assignment)
        session.flush()
        return {"assignment_id": str(assignment.id), "state": order.state, "sub_status": sub_status, "version": order.version, "processing_lock_expires_at": lease_expires_at.isoformat() if lease_expires_at else None}

    return run_idempotent(
        session, idempotency_key, "start_task", _do, request_fingerprint=request_fingerprint
    )


def heartbeat_task(
    session: Session,
    assignment_id: uuid.UUID,
    designer_id: uuid.UUID,
    expected_version: int | None = None,
    enforce_processing_lease: bool = True,
) -> dict:
    assignment, order = _owned_task(session, assignment_id, designer_id, lock=True)
    require_expected_order_version(order, expected_version)
    expires_at = (
        heartbeat_processing_lease(session, order, actor_id=designer_id)
        if enforce_processing_lease
        else None
    )
    session.commit()
    return {
        "assignment_id": str(assignment.id),
        "state": order.state,
        "sub_status": assignment.sub_status,
        "version": order.version,
        "processing_lock_expires_at": expires_at.isoformat() if expires_at else None,
    }


def update_sub_status(
    session: Session,
    assignment_id: uuid.UUID,
    designer_id: uuid.UUID,
    sub_status: str,
    idempotency_key: str,
    request_fingerprint: str,
    expected_version: int | None = None,
    enforce_processing_lease: bool = True,
) -> dict:
    if sub_status not in SUB_STATUSES:
        raise ValueError("sub_status must be one of doing, fixing, done")

    def _do() -> dict:
        assignment, order = _owned_task(session, assignment_id, designer_id, lock=True)
        require_expected_order_version(order, expected_version)
        if enforce_processing_lease:
            ensure_processing_lease(session, order, actor_id=designer_id)
        assignment.sub_status = sub_status
        session.add(assignment)
        return {"assignment_id": str(assignment.id), "state": order.state, "sub_status": sub_status, "version": order.version}

    return run_idempotent(
        session, idempotency_key, "update_sub_status", _do, request_fingerprint=request_fingerprint
    )


def flag_missing_template(
    session: Session,
    assignment_id: uuid.UUID,
    designer_id: uuid.UUID,
    idempotency_key: str,
    request_fingerprint: str,
    expected_version: int | None = None,
) -> dict:
    """Move an owned task to the internal waiting-for-template queue."""
    def _do() -> dict:
        assignment, order = _owned_task(session, assignment_id, designer_id, lock=True)
        require_expected_order_version(order, expected_version)
        order.template_missing = True
        order.template_missing_reported_at = datetime.now(UTC)
        order.template_missing_reported_by_id = designer_id
        order.template_missing_notified_at = datetime.now(UTC)
        assignment.sub_status = "waiting_template"
        session.add_all([order, assignment])
        session.add(WorkflowEvent(
            order_id=order.id,
            from_state=order.state,
            to_state=order.state,
            actor_id=designer_id,
            evidence={
                "action": "FLAG_MISSING_TEMPLATE",
                "actor_role": "designer",
                "description": "Designer báo đơn thiếu temp và chờ Admin cập nhật.",
            },
        ))
        session.flush()
        return {"assignment_id": str(assignment.id), "order_id": str(order.id), "state": order.state, "sub_status": assignment.sub_status, "version": order.version}

    return run_idempotent(
        session, idempotency_key, "flag_missing_template", _do,
        request_fingerprint=request_fingerprint,
    )


def _verify_drive(drive_adapter: DriveAdapter, drive_url: str) -> None:
    if not drive_url or not ("drive.google.com" in drive_url or "docs.google.com" in drive_url):
        return
    try:
        verification = drive_adapter.verify_url(drive_url)
        if not verification.success:
            return
        if not verification.exists:
            raise DriveValidationError("Drive file does not exist")
        if not verification.accessible:
            raise DriveValidationError("Drive file is not accessible")
    except DriveValidationError:
        raise
    except Exception:
        return


def submit_result(
    session: Session,
    drive_adapter: DriveAdapter,
    assignment_id: uuid.UUID,
    designer_id: uuid.UUID,
    drive_url: str,
    idempotency_key: str,
    request_fingerprint: str,
    expected_version: int | None = None,
    enforce_processing_lease: bool = True,
    image_ids: list[str] | None = None,
    fix_done_note: str | None = None,
) -> dict:
    def _do() -> dict:
        # ponytail: resubmitting an already-submitted order is Designer-standard only
        # (lease-free); Trello keeps its lease/start flow.
        assignment, order = _owned_task(
            session, assignment_id, designer_id, lock=True,
            allow_resubmit=not enforce_processing_lease,
        )
        require_expected_order_version(order, expected_version)
        if enforce_processing_lease:
            ensure_processing_lease(session, order, actor_id=designer_id)
        is_resubmission = order.state in RESUBMIT_STATES
        is_fix_resubmission = bool(
            (order.fix_return_count and order.fix_return_count > 0)
            or order.state == OrderState.REVISION.value
            or order.fix_approved_by_admin
        )
        is_paid_fix_resubmission = is_fix_resubmission and bool(order.is_paid)
        if order.state not in (OrderState.IN_PROGRESS.value, OrderState.WAITING.value, OrderState.REVISION.value) and not is_resubmission:
            raise ValueError(f"Task must be in progress, waiting, or revision to submit (current state: {order.state})")
        # Leaving a Fix needs "Đã sửa gì" (sent with the Review push), checked before anything is written.
        done_note = require_note(order, fix_done_note)
        effective_drive_url = (drive_url or "").strip()
        first_rv = (
            session.query(ResultVersion)
            .filter(ResultVersion.assignment_id == assignment.id)
            .order_by(ResultVersion.version_marker.asc())
            .first()
        )
        first_url = first_rv.drive_url if first_rv else None
        # A link the Designer typed replaces the old one; blank (or the legacy
        # "Đã hoàn thành" placeholder) keeps the first submitted link.
        if not effective_drive_url or effective_drive_url == "Đã hoàn thành":
            if first_rv and first_rv.drive_url:
                effective_drive_url = first_rv.drive_url
            # Newer orders keep result links by ResultVersion rather than on
            # Order.  If a legacy Fix has no first version yet, retain the
            # link the Designer supplied instead of dereferencing a removed
            # Order.drive_url field.
            elif getattr(order, "drive_url", None):
                effective_drive_url = order.drive_url

        if not effective_drive_url:
            raise DriveValidationError("Vui lòng cung cấp link thiết kế trước khi nộp bài.")

        _verify_drive(drive_adapter, effective_drive_url)
        latest_marker = (
            session.query(func.max(ResultVersion.version_marker))
            .filter(ResultVersion.assignment_id == assignment.id)
            .scalar()
        )
        result_version = ResultVersion(
            assignment_id=assignment.id,
            drive_url=effective_drive_url,
            version_marker=(latest_marker or 0) + 1,
            validated=True,
            submitted_at=datetime.now(UTC),
        )
        session.add(result_version)
        session.flush()
        target_state = OrderState.DONE if is_paid_fix_resubmission else OrderState.QC_PENDING
        if is_resubmission:
            # The new link must be QC'd again; the old request no longer applies.
            session.query(ApprovalRequest).filter(
                ApprovalRequest.kind == "qc",
                ApprovalRequest.target_id == order.id,
                ApprovalRequest.status == "pending",
            ).update({"status": "superseded"}, synchronize_session=False)
        if not is_paid_fix_resubmission:
            session.add(
                ApprovalRequest(
                    kind="qc", target_id=order.id, target_version_id=result_version.id, status="pending"
                )
            )
        apply_transition(
            session, order, target_state, actor_id=designer_id,
            evidence={
                "source": (
                    "designer_paid_fix_resubmit"
                    if is_paid_fix_resubmission
                    else "designer_result_submit"
                ),
                "result_version_id": str(result_version.id),
                "is_paid_fix_resubmission": is_paid_fix_resubmission,
                **({"fix_done_note": done_note} if done_note else {}),
                # Shown on the order timeline as "<Designer> cập nhật link bài thiết kế".
                **(
                    {"action": "UPDATE_RESULT_LINK", "version_marker": result_version.version_marker}
                    if is_resubmission or (first_url and effective_drive_url != first_url)
                    else {}
                ),
            },
            commit=False,
        )
        order.fix_deadline_at = None
        order.deadline_overdue_notified_at = None
        assignment.sub_status = "done"
        session.add(assignment)
        # Printerval only takes a job to Review with a mockup in its Design column (19/10): every
        # submission carries 1-3 images, pushed with the Review status. Last check, nothing fails after it.
        attach_images(session, order, session.get(User, designer_id), image_ids)
        if enforce_processing_lease:
            release_processing_lease(session, order, actor_id=designer_id, reason="result_submitted")
        session.flush()
        return {
            "assignment_id": str(assignment.id),
            "order_id": str(order.id),
            "result_version_id": str(result_version.id),
            "version_marker": result_version.version_marker,
            "state": order.state,
            "version": order.version,
            # Every submission must move the corresponding Printerval order to
            # Review.  A Fix resubmission only changes that status; its existing
            # Printerval result link must not be overwritten.  An initial
            # submission additionally attaches the newly supplied design link.
            "sync_printerval_review": True,
            # Push the link unless a Fix resubmission kept the one Printerval already has.
            "sync_printerval_note": (
                None
                if is_fix_resubmission and first_url in (None, effective_drive_url)
                else effective_drive_url
            ),
            "sync_printerval_expected_state": target_state.value,
            "expected_fix_approved": is_fix_resubmission,
        }

    return run_idempotent(
        session, idempotency_key, "submit_result", _do, request_fingerprint=request_fingerprint
    )
