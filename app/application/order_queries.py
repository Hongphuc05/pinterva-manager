from __future__ import annotations

import uuid

from sqlalchemy import or_
from sqlalchemy.orm import Session

from app.adapters.db.models import Assignment, Order, User, WorkflowEvent
from app.domain.access import (
    ROLE_DESIGNER,
    ROLE_DESIGNER_TRELLO,
    ROLE_SUPPORT,
    SUPPORT_CLASSIFICATION_STATES,
    SUPPORT_READ_ONLY_DOING_STATES,
    WORK_DOMAIN_DUPLICATE,
    WORK_DOMAIN_STANDARD,
)

FIX_STATES = frozenset({"REVISION", "REVISION_REQUESTED", "FIX"})


SUPPORT_VISIBLE_STATES = SUPPORT_CLASSIFICATION_STATES | SUPPORT_READ_ONLY_DOING_STATES
# Neither worked on nor handed in: left out of Support's workspace and of its "Đã nộp" count.
_SUPPORT_UNCOUNTED_STATES = frozenset({"CANCELLED", "EXCEPTION"})


def is_support_visible_order(order: Order) -> bool:
    """Support sees an order only while it is Waiting or Doing.

    Once the designer has handed in a result the order leaves Support's workspace, whatever
    its tag; ``count_support_submitted_orders`` reports how many did.
    """
    return (order.state or "").upper() in SUPPORT_VISIBLE_STATES


def count_support_submitted_orders(session: Session, platform_id: uuid.UUID) -> int:
    """Orders past Doing (handed in, in Fix or done): hidden from Support, shown as one number."""
    return (
        session.query(Order)
        .filter(
            Order.platform_id == platform_id,
            Order.state.not_in(SUPPORT_VISIBLE_STATES | _SUPPORT_UNCOUNTED_STATES),
        )
        .count()
    )


def is_unreleased_fix(order: Order) -> bool:
    """True when a Fix exists on Printerval but Admin has not released it to a designer."""
    return (order.state or "").upper() in FIX_STATES and not bool(order.fix_approved_by_admin)


def list_orders_for_user(
    session: Session,
    user: User,
    status: str | None = None,
    batch_id: str | None = None,
    designer_id: str | None = None,
    platform_id: uuid.UUID | None = None,
    work_domain: str | None = None,
    duplicate_check_status: str | None = None,
) -> list[Order]:
    """Return the orders visible to the current role.

    Support sees every Waiting and Doing order of its platform and nothing past Doing:
    an order whose designer has handed in a result leaves the workspace.
    """
    query = visible_orders_query(
        session,
        user,
        status=status,
        batch_id=batch_id,
        designer_id=designer_id,
        platform_id=platform_id,
        work_domain=work_domain,
        duplicate_check_status=duplicate_check_status,
    )
    if query is None:
        return []
    return query.order_by(Order.created_at.desc()).all()


def visible_orders_query(
    session: Session,
    user: User,
    status: str | None = None,
    batch_id: str | None = None,
    designer_id: str | None = None,
    platform_id: uuid.UUID | None = None,
    work_domain: str | None = None,
    duplicate_check_status: str | None = None,
):
    """The role-scoped, filtered Order query (unordered); ``None`` when nothing can match."""
    if user.role in (ROLE_DESIGNER, ROLE_DESIGNER_TRELLO):
        designer_id = str(user.id)

    query = session.query(Order)

    if user.role == ROLE_SUPPORT:
        # Support works on the mother account it picked (resolved by get_current_platform_id).
        support_platform = platform_id or user.platform_id
        if support_platform is None:
            return None
        query = query.filter(Order.platform_id == support_platform)
        query = query.filter(Order.state.in_(SUPPORT_VISIBLE_STATES))
    elif platform_id:
        query = query.filter(Order.platform_id == platform_id)

    if user.role == ROLE_DESIGNER_TRELLO:
        # Trello designers work in a shared, deliberately separate queue.
        query = query.filter(Order.work_domain == WORK_DOMAIN_DUPLICATE)
    elif user.role == ROLE_DESIGNER:
        query = query.filter(Order.work_domain == WORK_DOMAIN_STANDARD)
    elif work_domain:
        query = query.filter(Order.work_domain == work_domain)

    # An existing approved Assignment is retained while an order waits for an
    # Admin decision on a Printerval Fix. It must not grant the designer visibility
    # or access to that unreleased revision.
    if user.role in (ROLE_DESIGNER, ROLE_DESIGNER_TRELLO):
        query = query.filter(
            or_(
                Order.state.not_in(FIX_STATES),
                Order.fix_approved_by_admin.is_(True),
            )
        )

    if duplicate_check_status:
        query = query.filter(Order.duplicate_check_status == duplicate_check_status)

    if designer_id:
        if designer_id == "unassigned":
            subq = session.query(Assignment.order_id).filter(Assignment.status == "approved")
            query = query.filter(Order.id.not_in(subq), Order.printerval_designer.is_(None))
        else:
            try:
                designer_uuid = uuid.UUID(designer_id)
            except ValueError:
                return None
            target_user = session.get(User, designer_uuid)
            printerval_opt = target_user.printerval_designer_option if target_user else None
            full_name = target_user.full_name if target_user else None

            conds = [
                Order.id.in_(
                    session.query(Assignment.order_id).filter(
                        Assignment.designer_id == designer_uuid,
                        Assignment.status == "approved",
                    )
                )
            ]
            if printerval_opt:
                conds.append(Order.printerval_designer == printerval_opt)
            if full_name:
                conds.append(Order.printerval_designer == full_name)
            query = query.filter(or_(*conds))

    if status:
        st = status.strip()
        st_upper = st.upper()
        if st_upper == "TODO":
            query = query.filter(
                or_(
                    Order.state.in_(["WAITING", "ASSIGNED", "OPEN_FOR_ALLOCATION", "DISCOVERED", "PENDING"]),
                    (Order.state.in_(["REVISION", "FIX"]) & (Order.fix_approved_by_admin.is_(True))),
                )
            )
        elif st_upper in ("WAITING", "OPEN_FOR_ALLOCATION", "DISCOVERED", "PENDING"):
            query = query.filter(
                or_(
                    Order.state.in_(["WAITING", "OPEN_FOR_ALLOCATION", "DISCOVERED", "PENDING"]),
                    Order.printerval_status.ilike("waiting"),
                )
            )
        elif st_upper in ("DOING", "IN_PROGRESS", "ASSIGNED"):
            query = query.filter(
                or_(
                    Order.state.in_(["IN_PROGRESS", "ASSIGNED"]),
                    Order.printerval_status.ilike("doing"),
                )
            )
        elif st_upper in ("DONE", "COMPLETED", "CLAIMED_IMPORTED"):
            query = query.filter(
                or_(
                    Order.state.in_(["DONE", "COMPLETED", "CLAIMED_IMPORTED"]),
                    Order.printerval_status.ilike("done"),
                )
            )
        elif st_upper in ("REVIEW", "QC_PENDING", "RESULT_SUBMITTED"):
            query = query.filter(
                or_(
                    Order.state.in_(["QC_PENDING", "RESULT_SUBMITTED", "SUBMITTING_TO_SITE", "REVIEW"]),
                    Order.printerval_status.ilike("review"),
                )
            )
        elif st_upper in ("FIX", "REVISION", "REVISION_REQUESTED"):
            query = query.filter(
                or_(
                    Order.state.in_(["REVISION", "REVISION_REQUESTED", "FIX"]),
                    Order.printerval_status.ilike("fix"),
                )
            )
        else:
            query = query.filter(
                or_(
                    Order.state == st,
                    Order.state == st_upper,
                    Order.printerval_status.ilike(st),
                )
            )

    if batch_id:
        try:
            batch_uuid = uuid.UUID(batch_id)
        except ValueError:
            return None
        query = query.filter(Order.batch_id == batch_uuid)

    return query


def get_order_detail_for_user(
    session: Session,
    user: User,
    order_id: str,
    *,
    allow_shared_trello: bool = False,
    platform_id: uuid.UUID | None = None,
) -> Order | None:
    """Return Order detail for Admin or Designer in platform.

    A standard Designer can only view their own standard-domain orders. A
    Trello Designer can view every duplicate-domain order because the
    Duplicate Board is a shared workspace; the response is still sanitized at
    the API boundary.
    Supports both internal UUID string and external_order_id string (e.g. DJ1475461).
    """
    order = None
    try:
        order_uuid = uuid.UUID(order_id)
        order = session.get(Order, order_uuid)
    except ValueError:
        pass

    if order is None:
        order = session.query(Order).filter(Order.external_order_id == order_id).first()

    if order is None:
        return None

    if user.role == ROLE_SUPPORT and platform_id is not None and order.platform_id != platform_id:
        return None

    if user.role in (ROLE_DESIGNER, ROLE_DESIGNER_TRELLO) and is_unreleased_fix(order):
        return None

    if user.role == ROLE_SUPPORT and not is_support_visible_order(order):
        return None

    if user.role == ROLE_DESIGNER:
        if order.work_domain != WORK_DOMAIN_STANDARD:
            return None
        assignment = (
            session.query(Assignment)
            .filter(
                Assignment.order_id == order.id,
                Assignment.designer_id == user.id,
                Assignment.status != "cancelled",
            )
            .first()
        )
        is_printerval_match = (
            bool(user.printerval_designer_option and order.printerval_designer == user.printerval_designer_option)
            or bool(user.full_name and order.printerval_designer == user.full_name)
        )
        if assignment is None and not is_printerval_match:
            return None

    if user.role == ROLE_DESIGNER_TRELLO:
        if order.work_domain != WORK_DOMAIN_DUPLICATE:
            return None
        if allow_shared_trello:
            if platform_id is None or order.platform_id != platform_id:
                return None
            return order
        assignment = (
            session.query(Assignment)
            .filter(
                Assignment.order_id == order.id,
                Assignment.designer_id == user.id,
                Assignment.status != "cancelled",
            )
            .first()
        )
        if assignment is None:
            return None

    return order


def get_order_history(session: Session, order_id: str) -> list[WorkflowEvent]:
    order_uuid = None
    try:
        order_uuid = uuid.UUID(order_id)
    except ValueError:
        order = session.query(Order).filter(Order.external_order_id == order_id).first()
        if order:
            order_uuid = order.id

    if not order_uuid:
        return []

    return (
        session.query(WorkflowEvent)
        .filter_by(order_id=order_uuid)
        .order_by(WorkflowEvent.created_at)
        .all()
    )
