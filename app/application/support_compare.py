"""Support duplicate-image comparison orchestration and Telegram review actions."""

from __future__ import annotations

import logging
import secrets
import uuid
from datetime import UTC, datetime, timedelta
from html import escape

from sqlalchemy import and_, exists, or_
from sqlalchemy import text as sql_text
from sqlalchemy.orm import Session

from app.adapters.db.models import (
    Order,
    Platform,
    SupportCompareCandidate,
    SupportCompareItem,
    SupportCompareJob,
    SupportCompareRun,
    SupportHistoricalJob,
    TelegramActionLog,
    User,
)
from app.application.duplicate_board import set_orders_duplicate_status
from app.application.telegram_service import (
    clear_message_keyboard,
    delete_messages,
    render_telegram_template,
    send_media_group,
    send_message,
    send_photo,
)
from app.config import get_settings
from app.domain.access import (
    DUPLICATE_CHECK_DUPLICATE,
    DUPLICATE_CHECK_NON_DUPLICATE,
    DUPLICATE_CHECK_UNCHECK,
    ROLE_ADMIN,
    ROLE_SUPPORT,
    SUPPORT_CLASSIFICATION_STATES,
    WORK_DOMAIN_DUPLICATE,
)

logger = logging.getLogger(__name__)

ACTION_CONFIRM = "SUPPORT_COMPARE_CONFIRM_DUPLICATE"
ACTION_REJECT = "SUPPORT_COMPARE_REJECT_DUPLICATE"
CALLBACK_CONFIRM_PREFIX = "scdup_yes"
CALLBACK_REJECT_PREFIX = "scdup_no"
ACTION_CHECK_YES = "SUPPORT_COMPARE_CHECK_YES"
ACTION_CHECK_NO = "SUPPORT_COMPARE_CHECK_NO"
CALLBACK_CHECK_YES_PREFIX = "sccheck_yes"
CALLBACK_CHECK_NO_PREFIX = "sccheck_no"
ACTION_HANDLE_YES = "SUPPORT_COMPARE_HANDLE_YES"
ACTION_HANDLE_NO = "SUPPORT_COMPARE_HANDLE_NO"
CALLBACK_HANDLE_YES_PREFIX = "schandle_yes"
CALLBACK_HANDLE_NO_PREFIX = "schandle_no"
ACTION_CLAIM = "SUPPORT_NEW_ORDERS_CLAIM"
CALLBACK_CLAIM_PREFIX = "scclaim"
ACTION_EXPIRY = timedelta(hours=24)


def _unchecked_scope(platform_id: uuid.UUID) -> list:
    """Orders shown in Support's "Chưa kiểm tra" tab: untagged and still Waiting."""
    return [
        Order.platform_id == platform_id,
        # An untagged order Admin has already assigned sits in "Đang làm" and is out of the check.
        Order.state.in_(SUPPORT_CLASSIFICATION_STATES),
        or_(
            Order.duplicate_check_status.is_(None),
            Order.duplicate_check_status == DUPLICATE_CHECK_UNCHECK,
        ),
        or_(
            Order.work_domain.is_(None),
            Order.work_domain != WORK_DOMAIN_DUPLICATE,
        ),
    ]


def _has_item(*review_statuses: str):
    """EXISTS: the order has a completed comparison item in one of the statuses."""
    return exists().where(
        SupportCompareItem.order_id == Order.id,
        SupportCompareItem.processing_status == "completed",
        SupportCompareItem.review_status.in_(review_statuses),
    )


def _queued_order_ids(session: Session, platform_id: uuid.UUID) -> set[uuid.UUID]:
    """Orders already frozen into a queued/running job (they must not be queued twice)."""
    rows = (
        session.query(SupportCompareJob.order_ids)
        .filter(
            SupportCompareJob.platform_id == platform_id,
            SupportCompareJob.status.in_(("queued", "running")),
            SupportCompareJob.order_ids.is_not(None),
        )
        .all()
    )
    return {uuid.UUID(str(order_id)) for (ids,) in rows for order_id in ids}


def _checkable_filters(session: Session, platform_id: uuid.UUID) -> list:
    """The orders a /check would queue now.

    The Chưa kiểm tra tab scope, minus orders that already have a completed comparison (those wait
    for the review, Telegram or /handle) and orders already waiting in another job. State only:
    Support's web view has no ``printerval_status`` (it is stripped), so a stale "doing" mirror on a
    QC_PENDING/DONE order must not be counted.
    """
    never_compared = ~exists().where(
        SupportCompareItem.order_id == Order.id,
        SupportCompareItem.processing_status == "completed",
    )
    filters = [*_unchecked_scope(platform_id), never_compared]
    queued = _queued_order_ids(session, platform_id)
    if queued:
        filters.append(Order.id.not_in(queued))
    return filters


def count_support_unchecked_orders(session: Session, *, platform_id: uuid.UUID) -> int:
    """Count the orders a /check would put in a new job."""
    return session.query(Order).filter(*_checkable_filters(session, platform_id)).count()


def _pair_answered_not_duplicate():
    """EXISTS: the chosen pair of the item was answered "not a duplicate" (Telegram Từ chối)."""
    return exists().where(
        SupportCompareCandidate.id == SupportCompareItem.selected_candidate_id,
        SupportCompareCandidate.decision_status == "non_duplicate",
    )


def _has_rejected_pair():
    """EXISTS: a completed item Support chose a pair for, that the verifier then rejected."""
    return exists().where(
        SupportCompareItem.order_id == Order.id,
        SupportCompareItem.processing_status == "completed",
        SupportCompareItem.review_status == "selected_duplicate",
        _pair_answered_not_duplicate(),
    )


def _has_open_item():
    """EXISTS: an item still waiting for a person: not reviewed, or its pair is not rejected."""
    return exists().where(
        SupportCompareItem.order_id == Order.id,
        SupportCompareItem.processing_status == "completed",
        or_(
            SupportCompareItem.review_status == "pending_review",
            and_(
                SupportCompareItem.review_status == "selected_duplicate",
                ~_pair_answered_not_duplicate(),
            ),
        ),
    )


def _handleable_filters(platform_id: uuid.UUID) -> list:
    """No-match / model-wrong orders, plus orders whose chosen pair was rejected on Telegram."""
    return [
        *_unchecked_scope(platform_id),
        or_(_has_item("no_match", "ai_wrong"), _has_rejected_pair()),
        ~_has_open_item(),
    ]


def count_handleable_orders(session: Session, *, platform_id: uuid.UUID) -> int:
    """Compared orders found not to be duplicates (no match, model wrong, or rejected pair) still in the tab."""
    return session.query(Order).filter(*_handleable_filters(platform_id)).count()


def handle_unchecked_orders(session: Session, *, actor: User, platform_id: uuid.UUID) -> int:
    """/handle: move compared-and-not-duplicate orders to Không trùng lặp."""
    order_ids = [
        row[0]
        for row in session.query(Order.id).filter(*_handleable_filters(platform_id)).all()
    ]
    if not order_ids:
        return 0
    return set_orders_duplicate_status(
        session,
        actor=actor,
        platform_id=platform_id,
        order_ids=order_ids,
        duplicate_status=DUPLICATE_CHECK_NON_DUPLICATE,
    )


def create_support_compare_job(
    session: Session,
    *,
    platform_id: uuid.UUID,
    requested_by_id: uuid.UUID,
    chat_id: str,
) -> SupportCompareJob | None:
    """Queue one job (one "Có" press) with the orders that are checkable right now.

    Several jobs can wait at once: the order list is frozen here and excludes orders already in
    another queued job. Returns None when there is nothing left to check.
    """
    # Serialise concurrent presses of the same platform so two jobs never share an order.
    session.execute(
        sql_text("SELECT pg_advisory_xact_lock(hashtext(:key))"), {"key": f"support-check:{platform_id}"}
    )
    order_ids = [
        row[0]
        for row in session.query(Order.id)
        .filter(*_checkable_filters(session, platform_id))
        .order_by(Order.created_at.asc(), Order.id.asc())
        .all()
    ]
    if not order_ids:
        return None
    job = SupportCompareJob(
        platform_id=platform_id,
        requested_by_id=requested_by_id,
        chat_id=chat_id,
        requested_count=len(order_ids),
        order_ids=[str(order_id) for order_id in order_ids],
    )
    session.add(job)
    session.flush()
    return job


def notify_completed_support_compare_jobs(session: Session, *, limit: int = 20) -> int:
    """Send local-worker completion/failure reports through the server-side bot."""
    jobs = (
        session.query(SupportCompareJob)
        .filter(
            SupportCompareJob.status.in_(("completed", "failed")),
            SupportCompareJob.notification_sent_at.is_(None),
        )
        .order_by(SupportCompareJob.finished_at.asc(), SupportCompareJob.created_at.asc())
        .with_for_update(skip_locked=True)
        .limit(max(1, limit))
        .all()
    )
    notified = 0
    for job in jobs:
        if job.status == "completed":
            summary = job.summary or {}
            processed = int(summary.get("processed_count", job.processed_count) or 0)
            duplicates = int(summary.get("duplicate_count", job.duplicate_count) or 0)
            errors = int(summary.get("error_count", job.error_count) or 0)
            text = (
                f"✅ Đã so sánh xong <b>{processed}</b> đơn.\n"
                f"• Nghi trùng (cần duyệt ở trang Duyệt trùng): <b>{duplicates}</b>\n"
                f"• Không thấy trùng: <b>{max(processed - duplicates, 0)}</b>\n"
                f"• Lỗi: <b>{errors}</b>\n\n"
                "Mở trang Duyệt trùng trên web để duyệt các đơn nghi trùng, rồi gửi cặp ảnh "
                "xác nhận cho Support hoặc Admin ở tab Chờ xử lý của lô."
            )
        else:
            error = escape((job.last_error or "Không rõ lỗi")[:1000])
            text = (
                "❌ Không hoàn tất được luồng kiểm tra trùng.\n"
                f"• Số đơn yêu cầu: <b>{job.requested_count}</b>\n"
                f"• Lỗi: <code>{error}</code>"
            )
        if send_message(job.chat_id, text) is not None:
            job.notification_sent_at = datetime.now(UTC)
            notified += 1
    session.commit()
    return notified


def new_support_prompt(
    kind: str, *, chat_id: str, counts: list[tuple[uuid.UUID, str, int]]
) -> tuple[list[TelegramActionLog], dict]:
    """/check or /handle over several mother accounts: one "Có" per account that has orders, one
    "Không", all one request (pressing any closes the others). ``counts``: (platform id, name, orders)."""
    yes_type, no_type, yes_prefix, no_prefix = (
        (ACTION_CHECK_YES, ACTION_CHECK_NO, CALLBACK_CHECK_YES_PREFIX, CALLBACK_CHECK_NO_PREFIX)
        if kind == "check"
        else (ACTION_HANDLE_YES, ACTION_HANDLE_NO, CALLBACK_HANDLE_YES_PREFIX, CALLBACK_HANDLE_NO_PREFIX)
    )
    request_id = str(uuid.uuid4())
    expires_at = datetime.now(UTC) + ACTION_EXPIRY

    def action(action_type: str, platform_id: uuid.UUID | None, order_count: int) -> TelegramActionLog:
        return TelegramActionLog(
            order_id=None,
            action_type=action_type,
            callback_token=secrets.token_urlsafe(16),
            payload={"chat_id": chat_id, "platform_id": str(platform_id) if platform_id else None,
                     "order_count": order_count, "request_id": request_id},
            expires_at=expires_at,
        )

    yes = [(action(yes_type, pid, n), name, n) for pid, name, n in counts]
    no = action(no_type, None, sum(n for _, _, n in counts))
    verb = "Kiểm tra" if kind == "check" else "Chuyển"
    if len(yes) == 1:
        labels = ["✅ Có, bắt đầu" if kind == "check" else "✅ Có, chuyển hết"]
    else:
        labels = [f"✅ {verb} {name} ({n})" for _, name, n in yes]
    rows = [[{"text": label, "callback_data": f"{yes_prefix}:{a.callback_token}"}] for (a, _, _), label in zip(yes, labels)]
    rows.append([{"text": "❌ Không", "callback_data": f"{no_prefix}:{no.callback_token}"}])
    return [a for a, _, _ in yes] + [no], {"inline_keyboard": rows}


def supersede_support_check_siblings(session: Session, action_log: TelegramActionLog) -> None:
    """Close the other button from the same /check or /handle prompt."""
    request_id = str((action_log.payload or {}).get("request_id") or "")
    if not request_id:
        return
    siblings = (
        session.query(TelegramActionLog)
        .filter(
            TelegramActionLog.status == "pending",
            TelegramActionLog.action_type.in_(
                (ACTION_CHECK_YES, ACTION_CHECK_NO, ACTION_HANDLE_YES, ACTION_HANDLE_NO)
            ),
        )
        .all()
    )
    for sibling in siblings:
        if sibling.id != action_log.id and str((sibling.payload or {}).get("request_id") or "") == request_id:
            sibling.status = "superseded"


def _support_recipients(session: Session, platform_id: uuid.UUID) -> list[User]:
    """Return active Support Telegram accounts. Support checks duplicates for every mother account
    (it switches account on the web), so ``platform_id`` does not narrow the list; messages name it."""
    users = (
        session.query(User)
        .filter(
            User.role == ROLE_SUPPORT,
            User.active.is_(True),
            User.telegram_chat_id.isnot(None),
            User.telegram_notifications_enabled.is_(True),
        )
        .order_by(User.id)
        .all()
    )
    # One chat linked to several Support accounts gets the notice once.
    return list({str(u.telegram_chat_id): u for u in reversed(users)}.values())[::-1]


def platform_name(session: Session, platform_id: uuid.UUID | None) -> str:
    platform = session.get(Platform, platform_id) if platform_id else None
    return (platform.name if platform and platform.name else None) or "Acc mẹ chưa đặt tên"


def active_platforms(session: Session) -> list[Platform]:
    return session.query(Platform).filter(Platform.is_active.is_(True)).order_by(Platform.created_at.asc()).all()


def claim_keyboard(token: str) -> dict:
    return {"inline_keyboard": [[{"text": "🙋 Claim lô này", "callback_data": f"{CALLBACK_CLAIM_PREFIX}:{token}"}]]}


def notify_support_new_waiting_orders(session: Session, *, platform_id: uuid.UUID, added: int) -> int:
    """Tell the platform's linked Support accounts that a crawl brought new Waiting orders.

    One message per crawl (not per order), each with a Claim button: the first Support to press it
    takes the lot and the button disappears for everyone (see ``claim_new_orders``). Returns how many
    chats got it. Never raises: Telegram is a side channel and must not fail the crawl that committed.
    """
    if added <= 0:
        return 0
    try:
        recipients = _support_recipients(session, platform_id)
        if not recipients:
            return 0
        name = escape(platform_name(session, platform_id))
        text = f"🏢 <b>{name}</b>\n📥 Có <b>{added}</b> đơn mới ở Waiting vừa được quét về."
        if get_settings().support_compare_enabled:
            unchecked = count_support_unchecked_orders(session, platform_id=platform_id)
            text += (
                f"\nHiện có <b>{unchecked}</b> đơn của acc này chưa kiểm tra trùng."
                "\nGõ /check để kiểm tra trùng."
            )
        claim_id = str(uuid.uuid4())
        expires_at = datetime.now(UTC) + ACTION_EXPIRY
        actions = [
            TelegramActionLog(
                order_id=None,
                action_type=ACTION_CLAIM,
                callback_token=secrets.token_urlsafe(16),
                payload={
                    "chat_id": str(recipient.telegram_chat_id),
                    "platform_id": str(platform_id),
                    "claim_id": claim_id,
                    "order_count": added,
                },
                expires_at=expires_at,
            )
            for recipient in recipients
        ]
        session.add_all(actions)
        session.commit()
        sent = 0
        for action in actions:
            chat_id = action.payload["chat_id"]
            message = send_message(chat_id, text, reply_markup=claim_keyboard(action.callback_token))
            if message is not None:
                action.payload = {**action.payload, "message_id": message.get("message_id")}
                sent += 1
            else:
                action.status = "superseded"  # nobody can press a button that was never delivered
        session.commit()
        return sent
    except Exception:
        session.rollback()
        logger.warning("new-orders notification to Support failed", exc_info=True)
        return 0


def claim_new_orders(session: Session, *, action_log: TelegramActionLog, actor: User) -> dict:
    """First Support to press Claim takes the lot; every copy of the message loses its button.

    Returns ``{"claimed": True, ...}`` for the winner, or ``{"claimed": False, "by": name}`` when
    somebody was first.
    """
    payload = action_log.payload or {}
    claim_id = str(payload.get("claim_id") or "")
    # One claim per lot, even when two Supports press at the same moment.
    session.execute(sql_text("SELECT pg_advisory_xact_lock(hashtext(:key))"), {"key": f"support-claim:{claim_id}"})
    session.refresh(action_log)
    siblings = [
        a
        for a in session.query(TelegramActionLog).filter(TelegramActionLog.action_type == ACTION_CLAIM).all()
        if str((a.payload or {}).get("claim_id") or "") == claim_id
    ]
    winner = next((a for a in siblings if a.status == "executed"), None)
    if winner is not None or action_log.status != "pending":
        by = session.get(User, winner.actor_id) if winner is not None and winner.actor_id else None
        session.rollback()
        return {"claimed": False, "by": (by.full_name or by.username) if by else None}

    now = datetime.now(UTC)
    action_log.status = "executed"
    action_log.actor_id = actor.id
    action_log.executed_at = now
    for sibling in siblings:
        if sibling.id != action_log.id and sibling.status == "pending":
            sibling.status = "superseded"
    session.commit()

    name = actor.full_name or actor.username
    count = int(payload.get("order_count") or 0)
    account = platform_name(session, uuid.UUID(str(payload["platform_id"]))) if payload.get("platform_id") else None
    notice = f"✅ <b>{escape(name)}</b> đã nhận lô <b>{count}</b> đơn mới" + (
        f" của <b>{escape(account)}</b>." if account else "."
    )
    for sibling in siblings:
        chat = str((sibling.payload or {}).get("chat_id") or "")
        message_id = (sibling.payload or {}).get("message_id")
        if not chat:
            continue
        try:
            if message_id is not None:
                clear_message_keyboard(chat, int(message_id))
            send_message(chat, notice)
        except Exception:
            logger.warning("failed to tell chat %s about the claim", chat, exc_info=True)
    return {"claimed": True, "by": name, "order_count": count}


def _caption_for_new(session: Session, item: SupportCompareItem) -> str:
    return render_telegram_template(
        session,
        "support_duplicate_new_candidate",
        {
            "order_code": item.external_order_id,
            "product_name": item.product_name or "Không có tên",
        },
    )


def _caption_for_old(session: Session, candidate: SupportCompareCandidate) -> str:
    return render_telegram_template(
        session,
        "support_duplicate_match_candidate",
        {
            "matched_order_code": candidate.matched_external_order_id or "Không rõ",
            "matched_product_name": candidate.matched_product_name or "Không có tên",
            "similarity": f"{candidate.visual_similarity:.4f}",
            "classifier": candidate.classification,
        },
    )


_CONFIG_VALUE_LIMIT = 300
_CONFIG_BLOCK_LIMIT = 1700


def format_custom_config(config: dict | None, limit: int = _CONFIG_BLOCK_LIMIT) -> str:
    """Telegram-HTML lines for an order's custom configuration (Vietnamese if present).

    ``limit`` caps the text (markup included, so it is conservative); longer configurations end with "…".
    """
    if not isinstance(config, dict):
        return "<i>Không có cấu hình</i>"
    entries = config.get("translated_vn") or config.get("original") or []
    lines: list[str] = []
    total = 0
    for entry in entries:
        if not isinstance(entry, dict) or not entry.get("key"):
            continue
        if str(entry["key"]).lower().startswith(("extra_discount", "url_")):  # internal flags, not design options
            continue
        value = str(entry.get("value") or "").strip()
        if len(value) > _CONFIG_VALUE_LIMIT:
            value = value[:_CONFIG_VALUE_LIMIT] + "…"
        line = f"• <b>{escape(str(entry['key']))}</b>: {escape(value)}"
        if total + len(line) > limit:
            lines.append("…")
            break
        lines.append(line)
        total += len(line) + 1
    return "\n".join(lines) or "<i>Không có cấu hình</i>"


def _config_for_new(session: Session, item: SupportCompareItem) -> dict | None:
    order = session.get(Order, item.order_id)
    return order.custom_config if order is not None else None


def _config_for_old(session: Session, candidate: SupportCompareCandidate, platform_id: uuid.UUID) -> dict | None:
    """Prefer the tracked order (fresher), then the pool entry's stored configuration."""
    if candidate.matched_external_order_id:
        order = (
            session.query(Order)
            .filter(
                Order.platform_id == platform_id,
                Order.external_order_id == candidate.matched_external_order_id,
            )
            .first()
        )
        if order is not None and order.custom_config:
            return order.custom_config
    if candidate.historical_job_id is not None:
        job = session.get(SupportHistoricalJob, candidate.historical_job_id)
        if job is not None:
            return job.custom_config
    return None


CAPTION_LIMIT = 1000  # Telegram allows 1024 characters in a media caption


def _combined_caption(session: Session, item: SupportCompareItem, candidate: SupportCompareCandidate) -> str:
    """One caption for the album: new order, matched order and both custom configurations.

    Telegram shows only one caption per album and cuts it at 1024 characters, so the
    configurations share whatever room the two order captions leave (full data is on the web).
    """
    head = f"{_caption_for_new(session, item)}\n\n{_caption_for_old(session, candidate)}"
    titles = (
        f"🧩 <b>Cấu hình đơn mới {escape(item.external_order_id)}</b>",
        f"🧩 <b>Cấu hình đơn cũ {escape(candidate.matched_external_order_id or 'không rõ')}</b>",
    )
    configs = (_config_for_new(session, item), _config_for_old(session, candidate, item.platform_id))
    room = CAPTION_LIMIT - len(head) - sum(len(t) for t in titles) - 6
    per_block = room // 2
    if per_block < 60:  # order captions alone are nearly full: skip the details
        return head
    blocks = [f"{title}\n{format_custom_config(config, per_block)}" for title, config in zip(titles, configs)]
    return f"{head}\n\n" + "\n\n".join(blocks)


def _keyboard(confirm_token: str, reject_token: str) -> dict:
    return {
        "inline_keyboard": [
            [
                {"text": "✅ Xác nhận trùng", "callback_data": f"{CALLBACK_CONFIRM_PREFIX}:{confirm_token}"},
                {"text": "❌ Từ chối", "callback_data": f"{CALLBACK_REJECT_PREFIX}:{reject_token}"},
            ]
        ]
    }


def _new_action(
    *,
    order_id: uuid.UUID,
    action_type: str,
    candidate_id: uuid.UUID,
    chat_id: str,
    expected_version: int | None,
) -> TelegramActionLog:
    return TelegramActionLog(
        order_id=order_id,
        action_type=action_type,
        callback_token=secrets.token_urlsafe(16),
        payload={
            "candidate_id": str(candidate_id),
            "chat_id": chat_id,
            "expected_order_version": expected_version,
        },
        expires_at=datetime.now(UTC) + ACTION_EXPIRY,
    )


def notify_duplicate_candidate(
    session: Session, candidate_id: uuid.UUID, recipients: list[User] | None = None, *, resend: bool = False
) -> bool:
    """Send the candidate Support picked on the web review to Telegram.

    ``recipients`` are the chosen Telegram accounts (Support sending to themselves or to one
    Admin); None means every linked Support account of the platform. ``resend`` sends a pair that
    already went out once (to another person, or again): the first answer settles it for everyone.

    The candidate itself remains pending until a Support callback invokes the
    existing duplicate application service.
    """
    candidate = session.get(SupportCompareCandidate, candidate_id)
    if candidate is None:
        return False
    if candidate.decision_status != "pending" or (candidate.telegram_notified_at is not None and not resend):
        return False

    item = session.get(SupportCompareItem, candidate.comparison_item_id)
    if (
        item is None
        or item.processing_status != "completed"
        or item.review_status != "selected_duplicate"
        or item.selected_candidate_id != candidate.id
    ):
        return False
    order = session.get(Order, item.order_id)
    if order is None or order.platform_id != item.platform_id:
        logger.warning("comparison candidate %s has no matching production order", candidate_id)
        return False

    if recipients is None:
        recipients = _support_recipients(session, item.platform_id)
    if not recipients:
        logger.info("no linked Telegram account to send candidate %s to", candidate_id)
        return False

    action_rows: list[tuple[TelegramActionLog, TelegramActionLog, str]] = []
    for recipient in recipients:
        chat_id = str(recipient.telegram_chat_id)
        confirm = _new_action(
            order_id=order.id,
            action_type=ACTION_CONFIRM,
            candidate_id=candidate.id,
            chat_id=chat_id,
            expected_version=order.version,
        )
        reject = _new_action(
            order_id=order.id,
            action_type=ACTION_REJECT,
            candidate_id=candidate.id,
            chat_id=chat_id,
            expected_version=order.version,
        )
        session.add_all([confirm, reject])
        action_rows.append((confirm, reject, chat_id))
    session.commit()

    delivered = False
    try:
        for confirm, reject, chat_id in action_rows:
            caption = _combined_caption(session, item, candidate)
            album = None
            sent_ids: list[int] = []
            if (
                item.image_url.startswith(("http://", "https://"))
                and candidate.matched_image_url.startswith(("http://", "https://"))
            ):
                # One album = one message: both previews plus the combined caption (Telegram
                # shows only the first caption of an album).
                album = send_media_group(
                    chat_id,
                    [
                        {"media": item.image_url, "caption": caption},
                        {"media": candidate.matched_image_url},
                    ],
                )

            if album is None:
                # Keep a graceful fallback for private/invalid URLs.  Buttons
                # are attached to the separate prompt below in both paths.
                new_message = send_photo(chat_id, item.image_url, caption=caption)
                old_message = send_photo(
                    chat_id, candidate.matched_image_url, caption=_caption_for_old(session, candidate)
                )
                if new_message is None or old_message is None:
                    logger.warning("failed to deliver duplicate candidate %s to %s", candidate.id, chat_id)
                    continue
                album = [new_message, old_message]
            sent_ids = [m["message_id"] for m in album if isinstance(m, dict) and m.get("message_id") is not None]

            prompt = send_message(
                chat_id,
                (
                    f"👉 Đơn <b>{escape(item.external_order_id)}</b> trùng với đơn "
                    f"<b>{escape(candidate.matched_external_order_id or 'không rõ')}</b>? "
                    "Xác nhận = đã verify trùng, Từ chối = không trùng. Việc chuyển trạng thái đơn làm trên web."
                ),
                reply_markup=_keyboard(confirm.callback_token, reject.callback_token),
            )
            if prompt is None:
                logger.warning("failed to deliver duplicate candidate %s to %s", candidate.id, chat_id)
                continue
            message_id = prompt.get("message_id") if isinstance(prompt, dict) else None
            for action in (confirm, reject):
                action.payload = {
                    **(action.payload or {}),
                    "message_id": message_id,
                    # everything sent for this order, deleted once Support decides
                    "message_ids": [*sent_ids, *([message_id] if message_id is not None else [])],
                }
            delivered = True
        if delivered:
            candidate.telegram_notified_at = datetime.now(UTC)
            session.commit()
        return delivered
    except Exception:
        session.rollback()
        logger.exception("failed to deliver duplicate candidate %s", candidate.id)
        return False


STAGE_TODO = "todo"  # model suspects a duplicate, Support has not chosen yet
STAGE_UNSENT = "unsent"  # Support chose a pair, not sent to Telegram yet
STAGE_WAITING = "waiting"  # sent, nobody answered yet
STAGE_VERIFIED = "verified"  # Telegram "Có": verified duplicate, order not tagged yet
STAGE_LINKED = "linked"  # order tagged Trùng lặp, waiting for the link in the work note
STAGE_NOT_DUPLICATE = "not_duplicate"  # no match / model wrong / rejected on Telegram
STAGES = (STAGE_TODO, STAGE_UNSENT, STAGE_WAITING, STAGE_VERIFIED, STAGE_LINKED, STAGE_NOT_DUPLICATE)


def item_stage(
    *,
    review_status: str | None,
    decision_status: str | None,
    notified_at: datetime | None,
    order_tag: str | None,
) -> str | None:
    """Where a compared order stands in its lot, from the review and Telegram decision."""
    if review_status == "pending_review":
        # Tagged elsewhere before review: it can no longer be reviewed, so it must not stay in "todo".
        if order_tag == DUPLICATE_CHECK_NON_DUPLICATE:
            return STAGE_NOT_DUPLICATE
        if order_tag == DUPLICATE_CHECK_DUPLICATE:
            return STAGE_LINKED
        return STAGE_TODO
    if review_status in ("no_match", "ai_wrong"):
        return STAGE_NOT_DUPLICATE
    if review_status != "selected_duplicate":
        return None
    if decision_status == "non_duplicate":
        return STAGE_NOT_DUPLICATE
    if decision_status == "duplicate":
        return STAGE_LINKED if order_tag == DUPLICATE_CHECK_DUPLICATE else STAGE_VERIFIED
    # The pair has no answer yet, but the order may already be settled by another route (a manual
    # tag on the orders page, or /handle after "Model sai"): it must not keep waiting for Telegram.
    if order_tag == DUPLICATE_CHECK_NON_DUPLICATE:
        return STAGE_NOT_DUPLICATE
    if order_tag == DUPLICATE_CHECK_DUPLICATE:
        return STAGE_LINKED
    return STAGE_WAITING if notified_at else STAGE_UNSENT


def lot_stage_rows(session: Session, run_ids: list[uuid.UUID]) -> list[tuple]:
    """(run_id, order_id, external_order_id, stage, order_tag, order_state) per completed item."""
    if not run_ids:
        return []
    rows = (
        session.query(
            SupportCompareItem.run_id,
            SupportCompareItem.order_id,
            SupportCompareItem.external_order_id,
            SupportCompareItem.review_status,
            SupportCompareCandidate.decision_status,
            SupportCompareCandidate.telegram_notified_at,
            Order.duplicate_check_status,
            Order.state,
        )
        .outerjoin(SupportCompareCandidate, SupportCompareCandidate.id == SupportCompareItem.selected_candidate_id)
        .outerjoin(Order, Order.id == SupportCompareItem.order_id)
        .filter(SupportCompareItem.run_id.in_(run_ids), SupportCompareItem.processing_status == "completed")
        .all()
    )
    out = []
    for run_id, order_id, code, review, decision, notified, tag, state in rows:
        stage = item_stage(review_status=review, decision_status=decision, notified_at=notified, order_tag=tag)
        if stage:
            out.append((run_id, order_id, code, stage, tag, state))
    return out


def send_lot_pairs(
    session: Session, *, run_id: uuid.UUID, recipients: list[User] | None, include_waiting: bool = False
) -> int:
    """Send every not-yet-sent chosen pair of a lot to the chosen accounts.

    ``include_waiting`` also re-sends the pairs already sent but not answered yet.
    """
    unsent_only = [] if include_waiting else [SupportCompareCandidate.telegram_notified_at.is_(None)]
    candidate_ids = [
        row[0]
        for row in session.query(SupportCompareCandidate.id)
        .join(SupportCompareItem, SupportCompareItem.selected_candidate_id == SupportCompareCandidate.id)
        .join(Order, Order.id == SupportCompareItem.order_id)
        .filter(
            # an order already tagged (manually or by /handle) has nothing left to verify
            or_(Order.duplicate_check_status.is_(None), Order.duplicate_check_status == DUPLICATE_CHECK_UNCHECK),
            SupportCompareItem.run_id == run_id,
            SupportCompareItem.review_status == "selected_duplicate",
            SupportCompareItem.processing_status == "completed",
            SupportCompareCandidate.decision_status == "pending",
            *unsent_only,
        )
        .order_by(SupportCompareItem.external_order_id)
        .all()
    ]
    return sum(
        1 for cid in candidate_ids if notify_duplicate_candidate(session, cid, recipients, resend=include_waiting)
    )


def tag_lot_orders(
    session: Session, *, actor: User, platform_id: uuid.UUID, run_id: uuid.UUID, target: str
) -> tuple[int, list[dict]]:
    """Move a lot's verified duplicates (target=duplicate) or its non-duplicates (target=non_duplicate).

    Orders Admin already gave to a designer, or that carry a tag, are skipped and reported: the
    batch must not fail because of one of them.
    """
    stage = STAGE_VERIFIED if target == DUPLICATE_CHECK_DUPLICATE else STAGE_NOT_DUPLICATE
    movable: list[uuid.UUID] = []
    skipped: list[dict] = []
    for _run, order_id, code, row_stage, tag, state in lot_stage_rows(session, [run_id]):
        if row_stage != stage:
            continue
        if (state or "").upper() not in SUPPORT_CLASSIFICATION_STATES:
            skipped.append({"order_code": code, "reason": "Đã chia cho designer"})
        elif (tag or DUPLICATE_CHECK_UNCHECK) != DUPLICATE_CHECK_UNCHECK:
            if tag != target:
                skipped.append({"order_code": code, "reason": "Đơn đã có tag khác"})
        else:
            movable.append(order_id)
    if not movable:
        return 0, skipped
    moved = set_orders_duplicate_status(
        session, actor=actor, platform_id=platform_id, order_ids=movable, duplicate_status=target
    )
    return moved, skipped


def withdraw_decided_pair_from_other_supports(session: Session, action_log: TelegramActionLog) -> int:
    """One Support decided a pair: the same pair sent to the other Support accounts is withdrawn.

    Their buttons are closed (they would only answer "already handled") and the album/prompt is
    deleted from their chats. Returns how many other chats were cleaned.
    """
    payload = action_log.payload or {}
    candidate_id = str(payload.get("candidate_id") or "")
    own_chat = str(payload.get("chat_id") or "")
    if not candidate_id:
        return 0
    others = (
        session.query(TelegramActionLog)
        .filter(
            TelegramActionLog.order_id == action_log.order_id,
            TelegramActionLog.status == "pending",
            TelegramActionLog.action_type.in_((ACTION_CONFIRM, ACTION_REJECT)),
            TelegramActionLog.id != action_log.id,
        )
        .all()
    )
    to_delete: dict[str, set[int]] = {}
    for other in others:
        other_payload = other.payload or {}
        if str(other_payload.get("candidate_id") or "") != candidate_id:
            continue
        other.status = "superseded"
        chat = str(other_payload.get("chat_id") or "")
        if chat and chat != own_chat:
            ids = other_payload.get("message_ids") or [other_payload.get("message_id")]
            to_delete.setdefault(chat, set()).update(int(i) for i in ids if i is not None)
    session.commit()
    for chat, ids in to_delete.items():
        if ids:
            delete_messages(chat, sorted(ids))
    return len(to_delete)


def execute_support_duplicate_decision(
    session: Session,
    *,
    actor: User,
    action_log: TelegramActionLog,
    decision_status: str,
) -> tuple[SupportCompareCandidate, Order]:
    """Record a Telegram verdict on the chosen pair. It only verifies: the order is tagged later, in bulk, on the web."""
    if actor.role not in (ROLE_SUPPORT, ROLE_ADMIN):
        raise ValueError("Chỉ tài khoản Support hoặc Admin được xử lý candidate này")
    if decision_status not in {DUPLICATE_CHECK_DUPLICATE, DUPLICATE_CHECK_NON_DUPLICATE}:
        raise ValueError("Quyết định duplicate không hợp lệ")

    candidate_id = uuid.UUID(str((action_log.payload or {}).get("candidate_id")))
    candidate = (
        session.query(SupportCompareCandidate)
        .filter(SupportCompareCandidate.id == candidate_id)
        .with_for_update()
        .one_or_none()
    )
    if candidate is None or candidate.decision_status != "pending":
        raise ValueError("Candidate đã được xử lý hoặc không còn tồn tại")
    item = session.get(SupportCompareItem, candidate.comparison_item_id)
    order = session.get(Order, item.order_id if item else None)
    if item is None or order is None:
        raise ValueError("Không tìm thấy order mới tương ứng với candidate")
    run = session.get(SupportCompareRun, item.run_id)
    if run is None or run.source_kind not in {"waiting", "support_unchecked"}:
        raise ValueError("Candidate từ source test Review chỉ được xem, chưa được phép thao tác")
    if item.review_status != "selected_duplicate" or item.selected_candidate_id != candidate.id:
        raise ValueError("Candidate này chưa được Support chọn trên trang Duyệt trùng")
    if order.platform_id != item.platform_id:
        raise ValueError("Candidate không cùng platform với order")
    if actor.role not in (ROLE_ADMIN, ROLE_SUPPORT) and actor.platform_id != item.platform_id:
        raise ValueError("Tài khoản không thuộc platform của đơn này")

    candidate.decision_status = decision_status
    candidate.decided_by_id = actor.id
    candidate.decided_at = datetime.now(UTC)
    session.query(SupportCompareCandidate).filter(
        SupportCompareCandidate.comparison_item_id == candidate.comparison_item_id,
        SupportCompareCandidate.id != candidate.id,
        SupportCompareCandidate.decision_status == "pending",
    ).update({"decision_status": "superseded"}, synchronize_session=False)
    session.commit()
    return candidate, order
