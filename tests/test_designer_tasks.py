from __future__ import annotations

import uuid

import pytest

from app.adapters.db.models import (
    ApprovalRequest,
    Assignment,
    Batch,
    Order,
    ResultVersion,
    User,
    WorkflowEvent,
)
from app.adapters.google.fake_drive_adapter import FakeDriveAdapter
from app.api.routes.orders_api import format_event_description
from app.application.auth import hash_password
from app.application.designer_tasks import (
    DriveValidationError,
    TaskNotFoundError,
    list_my_tasks,
    start_task,
    submit_result,
    update_sub_status,
)
from app.domain.models import OrderState


def _seed_task(db_session, *, state=OrderState.IN_PROGRESS.value):
    batch = Batch(source="printerval_crawl", owner="ntth", count=1)
    designer = User(
        username=f"designer-{uuid.uuid4()}", full_name="Designer", role="designer",
        password_hash=hash_password("s3cret!"),
    )
    db_session.add_all([batch, designer])
    db_session.flush()
    order = Order(
        external_order_id=f"TASK-{uuid.uuid4()}", batch_id=batch.id, state=state,
        product_name="A product",
    )
    db_session.add(order)
    db_session.flush()
    assignment = Assignment(order_id=order.id, designer_id=designer.id, status="approved")
    db_session.add(assignment)
    db_session.commit()
    return designer, assignment, order


def test_list_my_tasks_only_returns_active_tasks_owned_by_designer(db_session):
    designer, assignment, order = _seed_task(db_session)
    other, _, _ = _seed_task(db_session)
    cancelled = Assignment(order_id=order.id, designer_id=other.id, status="cancelled")
    db_session.add(cancelled)
    db_session.commit()

    tasks = list_my_tasks(db_session, designer.id)

    assert [task["assignment_id"] for task in tasks] == [str(assignment.id)]
    assert tasks[0]["order"]["external_order_id"] == order.external_order_id


def test_fix_requires_admin_approval_before_designer_can_see_or_mutate_it(db_session):
    designer, assignment, order = _seed_task(db_session, state=OrderState.REVISION.value)
    order.fix_approved_by_admin = False
    db_session.commit()

    assert list_my_tasks(db_session, designer.id) == []
    with pytest.raises(TaskNotFoundError):
        start_task(db_session, assignment.id, designer.id, "start:unapproved-fix", str(assignment.id))
    with pytest.raises(TaskNotFoundError):
        update_sub_status(
            db_session,
            assignment.id,
            designer.id,
            "fixing",
            "sub-status:unapproved-fix",
            f"{assignment.id}:fixing",
        )

    order.fix_approved_by_admin = True
    db_session.commit()

    assert [task["assignment_id"] for task in list_my_tasks(db_session, designer.id)] == [str(assignment.id)]
    result = start_task(db_session, assignment.id, designer.id, "start:approved-fix", str(assignment.id))
    assert result["state"] == OrderState.IN_PROGRESS.value
    assert result["sub_status"] == "fixing"


def test_start_task_transitions_state_and_keeps_sub_status_display_separate(db_session):
    designer, assignment, order = _seed_task(db_session)

    result = start_task(db_session, assignment.id, designer.id, "start:1", str(assignment.id))

    assert result["state"] == OrderState.IN_PROGRESS.value
    db_session.refresh(order)
    db_session.refresh(assignment)
    assert order.state == OrderState.IN_PROGRESS.value
    assert assignment.sub_status == "doing"

    update_sub_status(
        db_session, assignment.id, designer.id, "fixing", "sub-status:1", f"{assignment.id}:fixing"
    )
    db_session.refresh(order)
    db_session.refresh(assignment)
    assert order.state == OrderState.IN_PROGRESS.value
    assert assignment.sub_status == "fixing"


def test_submit_result_verifies_drive_creates_version_and_qc_request_idempotently(db_session, stage_mockup):
    designer, assignment, order = _seed_task(db_session, state=OrderState.IN_PROGRESS.value)
    drive = FakeDriveAdapter({"known-file"})
    url = "https://drive.google.com/file/d/known-file/view"
    images = stage_mockup(order.id, designer.id)

    first = submit_result(
        db_session, drive, assignment.id, designer.id, url, "submit:1", f"{assignment.id}:{url}", image_ids=images
    )
    replay = submit_result(
        db_session, drive, assignment.id, designer.id, url, "submit:1", f"{assignment.id}:{url}", image_ids=images
    )

    assert replay == first
    assert first["version_marker"] == 1
    db_session.refresh(order)
    db_session.refresh(assignment)
    assert order.state == OrderState.QC_PENDING.value
    assert assignment.sub_status == "done"
    version = db_session.query(ResultVersion).filter_by(assignment_id=assignment.id).one()
    assert version.validated is True
    qc_request = db_session.query(ApprovalRequest).filter_by(target_version_id=version.id).one()
    assert qc_request.kind == "qc"
    assert qc_request.target_id == order.id


def test_paid_fix_resubmission_returns_to_done_without_a_new_qc_request(db_session, stage_mockup):
    designer, assignment, order = _seed_task(db_session, state=OrderState.REVISION.value)
    order.is_paid = True
    order.fix_approved_by_admin = True
    order.fix_return_count = 1
    db_session.commit()
    url = "https://drive.google.com/file/d/known-file/view"

    result = submit_result(
        db_session, FakeDriveAdapter({"known-file"}), assignment.id, designer.id, url,
        "paid-fix:1", f"{assignment.id}:{url}", image_ids=stage_mockup(order.id, designer.id),
        fix_done_note="Sửa lại màu áo theo yêu cầu",
    )

    db_session.refresh(order)
    assert order.state == OrderState.DONE.value
    assert order.is_paid is True
    assert result["state"] == OrderState.DONE.value
    assert result["sync_printerval_review"] is True
    assert result["sync_printerval_note"] is None
    assert result["sync_printerval_expected_state"] == OrderState.DONE.value
    assert result["expected_fix_approved"] is True
    assert db_session.query(ApprovalRequest).filter_by(target_id=order.id).count() == 0


def _submit(db_session, assignment, designer, file_id, key, stage_mockup):
    url = f"https://drive.google.com/file/d/{file_id}/view"
    result = submit_result(
        db_session, FakeDriveAdapter({"old", "new"}), assignment.id, designer.id, url,
        key, f"{assignment.id}:{url}", enforce_processing_lease=False,
        image_ids=stage_mockup(assignment.order_id, designer.id),
        fix_done_note="Sửa lại màu áo theo yêu cầu",  # ignored unless the order is answering a Fix
    )
    return url, result


@pytest.mark.parametrize("state", [OrderState.QC_PENDING.value, OrderState.DONE.value])
def test_designer_can_replace_submitted_link_until_printerval_confirms(db_session, state, stage_mockup):
    designer, assignment, order = _seed_task(db_session, state=OrderState.IN_PROGRESS.value)
    _submit(db_session, assignment, designer, "old", "first", stage_mockup)
    order.state = state
    order.printerval_status = "review"
    db_session.commit()

    new_url, result = _submit(db_session, assignment, designer, "new", "second", stage_mockup)

    db_session.refresh(order)
    assert order.state == OrderState.QC_PENDING.value
    assert result["version_marker"] == 2
    assert result["sync_printerval_note"] == new_url
    pending = db_session.query(ApprovalRequest).filter_by(target_id=order.id, status="pending").all()
    assert [a.target_version_id for a in pending] == [uuid.UUID(result["result_version_id"])]
    assert db_session.query(ApprovalRequest).filter_by(target_id=order.id, status="superseded").count() == 1
    event = (
        db_session.query(WorkflowEvent)
        .filter_by(order_id=order.id)
        .order_by(WorkflowEvent.created_at.desc())
        .first()
    )
    assert event.actor_id == designer.id
    assert event.evidence["action"] == "UPDATE_RESULT_LINK"
    assert format_event_description(
        event.from_state, event.to_state, "UPDATE_RESULT_LINK", "Designer", "designer", None,
        evidence=event.evidence,
    ) == "Designer Designer cập nhật link bài thiết kế (bản v2)"


@pytest.mark.parametrize("printerval_status", ["confirm", "done"])
def test_designer_cannot_replace_link_once_printerval_confirmed(db_session, printerval_status, stage_mockup):
    designer, assignment, order = _seed_task(db_session, state=OrderState.IN_PROGRESS.value)
    _submit(db_session, assignment, designer, "old", "first", stage_mockup)
    order.printerval_status = printerval_status
    db_session.commit()

    with pytest.raises(TaskNotFoundError):
        _submit(db_session, assignment, designer, "new", "second", stage_mockup)

    assert db_session.query(ResultVersion).filter_by(assignment_id=assignment.id).count() == 1


def test_resubmit_is_not_available_with_processing_lease_flow(db_session):
    designer, assignment, order = _seed_task(db_session, state=OrderState.QC_PENDING.value)

    with pytest.raises(TaskNotFoundError):
        submit_result(
            db_session, FakeDriveAdapter({"new"}), assignment.id, designer.id,
            "https://drive.google.com/file/d/new/view", "trello", "trello",
        )


def test_fix_resubmission_uses_and_pushes_the_new_link(db_session, stage_mockup):
    designer, assignment, order = _seed_task(db_session, state=OrderState.IN_PROGRESS.value)
    _submit(db_session, assignment, designer, "old", "first", stage_mockup)
    order.state = OrderState.REVISION.value
    order.fix_approved_by_admin = True
    order.fix_return_count = 1
    db_session.commit()

    new_url, result = _submit(db_session, assignment, designer, "new", "fix", stage_mockup)

    assert result["sync_printerval_note"] == new_url
    latest = db_session.query(ResultVersion).filter_by(assignment_id=assignment.id).order_by(
        ResultVersion.version_marker.desc()
    ).first()
    assert latest.drive_url == new_url


def test_submit_result_rejects_unverified_drive_without_state_change(db_session):
    designer, assignment, order = _seed_task(db_session, state=OrderState.IN_PROGRESS.value)

    with pytest.raises(DriveValidationError):
        submit_result(
            db_session, FakeDriveAdapter(set()), assignment.id, designer.id,
            "https://drive.google.com/file/d/missing/view", "submit:missing", "missing",
        )

    db_session.refresh(order)
    assert order.state == OrderState.IN_PROGRESS.value
    assert db_session.query(ResultVersion).count() == 0


def test_designer_cannot_mutate_another_designers_task(db_session):
    designer, assignment, _ = _seed_task(db_session)
    other = User(
        username=f"other-{uuid.uuid4()}", full_name="Other", role="designer",
        password_hash=hash_password("s3cret!"),
    )
    db_session.add(other)
    db_session.commit()

    with pytest.raises(TaskNotFoundError):
        start_task(db_session, assignment.id, other.id, "start:other", str(assignment.id))

    assert list_my_tasks(db_session, other.id) == []
