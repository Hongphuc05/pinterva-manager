from __future__ import annotations

import html
import logging
import secrets
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

from fastapi import APIRouter, Depends, Header, HTTPException, Request, status
from pydantic import BaseModel
from sqlalchemy.orm import Session

from app.adapters.db.models import (
    Assignment,
    Order,
    Platform,
    TelegramActionLog,
    TelegramFixConversation,
    User,
    WorkflowEvent,
)
from app.api.deps import get_current_user, get_db
from app.application import fix_dispute
from app.application.fix_template_confirm import (
    TemplateConfirmError,
    record_template_answer,
    refresh_fix_template,
)
from app.application.printerval_chat import read_fix_chat_text
from app.application.support_compare import (
    ACTION_CHECK_NO as SUPPORT_COMPARE_ACTION_CHECK_NO,
)
from app.application.support_compare import (
    ACTION_CHECK_YES as SUPPORT_COMPARE_ACTION_CHECK_YES,
)
from app.application.support_compare import (
    ACTION_CLAIM as SUPPORT_COMPARE_ACTION_CLAIM,
)
from app.application.support_compare import (
    ACTION_CONFIRM as SUPPORT_COMPARE_ACTION_CONFIRM,
)
from app.application.support_compare import (
    ACTION_HANDLE_NO as SUPPORT_COMPARE_ACTION_HANDLE_NO,
)
from app.application.support_compare import (
    ACTION_HANDLE_YES as SUPPORT_COMPARE_ACTION_HANDLE_YES,
)
from app.application.support_compare import (
    ACTION_REJECT as SUPPORT_COMPARE_ACTION_REJECT,
)
from app.application.support_compare import (
    CALLBACK_CHECK_NO_PREFIX as SUPPORT_COMPARE_CALLBACK_CHECK_NO,
)
from app.application.support_compare import (
    CALLBACK_CHECK_YES_PREFIX as SUPPORT_COMPARE_CALLBACK_CHECK_YES,
)
from app.application.support_compare import (
    CALLBACK_CLAIM_PREFIX as SUPPORT_COMPARE_CALLBACK_CLAIM,
)
from app.application.support_compare import (
    CALLBACK_CONFIRM_PREFIX as SUPPORT_COMPARE_CALLBACK_CONFIRM,
)
from app.application.support_compare import (
    CALLBACK_HANDLE_NO_PREFIX as SUPPORT_COMPARE_CALLBACK_HANDLE_NO,
)
from app.application.support_compare import (
    CALLBACK_HANDLE_YES_PREFIX as SUPPORT_COMPARE_CALLBACK_HANDLE_YES,
)
from app.application.support_compare import (
    CALLBACK_REJECT_PREFIX as SUPPORT_COMPARE_CALLBACK_REJECT,
)
from app.application.support_compare import (
    active_platforms as support_active_platforms,
)
from app.application.support_compare import (
    claim_new_orders,
    count_handleable_orders,
    count_support_unchecked_orders,
    create_support_compare_job,
    execute_support_duplicate_decision,
    handle_unchecked_orders,
    new_support_prompt,
    supersede_support_check_siblings,
    withdraw_decided_pair_from_other_supports,
)
from app.application.telegram_service import (
    answer_callback_query,
    clear_message_keyboard,
    delete_messages,
    generate_telegram_link_code,
    get_bot_username,
    is_telegram_configured,
    link_telegram_account,
    send_message,
    unlink_telegram_account,
)
from app.config import get_settings
from app.domain.access import ROLE_SUPPORT
from app.domain.models import OrderState

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/telegram", tags=["telegram"])


def _track_fix_transient_message(db: Session, order_id, chat_id: str, message_id: int | None) -> None:
    if message_id is None:
        return
    conversation = (
        db.query(TelegramFixConversation)
        .filter_by(order_id=order_id, chat_id=chat_id, status="active")
        .order_by(TelegramFixConversation.created_at.desc())
        .first()
    )
    if conversation is None:
        return
    ids = list(conversation.transient_message_ids or [])
    if message_id not in ids:
        conversation.transient_message_ids = [*ids, message_id]
        db.commit()


def _clean_completed_fix_conversations(db: Session, order_id, extra_message: tuple[str, int] | None = None) -> None:
    """Delete the whole Fix card (root + buttons) and all flow chatter once Admin has decided."""
    conversations = db.query(TelegramFixConversation).filter_by(order_id=order_id, status="active").all()
    for conversation in conversations:
        doomed = [conversation.root_message_id, *(int(m) for m in (conversation.transient_message_ids or []))]
        if extra_message and extra_message[0] == conversation.chat_id:
            doomed.append(extra_message[1])
        if delete_messages(conversation.chat_id, doomed):
            conversation.status = "cleaned"
            conversation.cleaned_at = datetime.now(UTC)
        else:
            logger.warning("Telegram Fix chat cleanup remains pending for order %s chat %s", order_id, conversation.chat_id)
    if conversations:
        db.commit()


FIX_DISPUTE_TEMPLATE = (
    "LÝ DO: <vì sao FIX không đúng, ít nhất 10 ký tự>\n"
    "ẢNH:\n"
    "https://link-anh-1\n"
    "https://link-anh-2"
)


def _ask_fix_dispute(db: Session, order: Order, reject_log: TelegramActionLog, chat_id: str) -> None:
    """"Báo fix không đúng" from the Fix card: ask for the reason and image links in one reply."""
    blocked = fix_dispute.blocked_reason(order)
    if blocked:
        send_message(chat_id, f"⚠️ Không báo fix không đúng được cho đơn <code>{html.escape(order.external_order_id)}</code>: {html.escape(blocked)}")
        return
    expires_at = min(
        reject_log.expires_at or (datetime.now(UTC) + timedelta(minutes=30)),
        datetime.now(UTC) + timedelta(minutes=30),
    )
    ask_log = TelegramActionLog(
        order_id=order.id,
        action_type="AWAIT_FIX_DISPUTE",
        callback_token=secrets.token_urlsafe(16),
        payload={"order_id": str(order.id), "chat_id": chat_id, "parent_action_id": str(reject_log.id)},
        expires_at=expires_at,
    )
    db.add(ask_log)
    db.commit()
    prompt = send_message(
        chat_id,
        f"🚩 <b>Báo FIX không đúng</b> cho đơn <code>{html.escape(order.external_order_id)}</code>\n"
        "Người review khác của Printerval sẽ phân xử. Đúng là fix sai thì lần fix này không tính vào tỉ lệ fix/phạt; "
        "khiếu nại sai thì đơn quay lại FIX và vẫn tính như cũ.\n\n"
        "<b>Trả lời tin này</b> theo mẫu:\n"
        f"<pre>{html.escape(FIX_DISPUTE_TEMPLATE)}</pre>\n"
        "• <b>LÝ DO</b>: bắt buộc, 10–1000 ký tự, viết được nhiều dòng.\n"
        "• <b>ẢNH</b>: không bắt buộc, mỗi link một dòng, bắt đầu bằng https://, tối đa 5. Không có ảnh thì bỏ cả phần ẢNH.\n"
        "Bot sẽ cho xem lại trước khi gửi.",
        reply_markup={"force_reply": True, "input_field_placeholder": "LÝ DO: ..."},
    )
    if isinstance(prompt, dict) and prompt.get("message_id") is not None:
        ask_log.payload = {**(ask_log.payload or {}), "prompt_message_id": prompt["message_id"]}
        db.commit()
        _track_fix_transient_message(db, order.id, chat_id, int(prompt["message_id"]))


def _preview_fix_dispute(db: Session, order: Order, ask_log: TelegramActionLog, chat_id: str, text: str) -> None:
    """Check the reply; on a mistake say what is wrong and keep waiting, else show it with Gửi / Huỷ."""
    try:
        note, images = fix_dispute.parse_reply(text)
    except fix_dispute.FixDisputeError as exc:
        send_message(chat_id, f"⚠️ {html.escape(str(exc))}\nHãy trả lời lại tin hướng dẫn, đúng mẫu:\n<pre>{html.escape(FIX_DISPUTE_TEMPLATE)}</pre>")
        return
    ask_log.status = "executed"
    ask_log.executed_at = datetime.now(UTC)
    confirm_log = TelegramActionLog(
        order_id=order.id,
        action_type="FIX_DISPUTE_CONFIRM",
        callback_token=secrets.token_urlsafe(16),
        payload={
            "order_id": str(order.id),
            "chat_id": chat_id,
            "note": note,
            "images": images,
            "parent_action_id": (ask_log.payload or {}).get("parent_action_id"),
        },
        expires_at=ask_log.expires_at,
    )
    db.add(confirm_log)
    db.commit()
    image_lines = "\n".join(f"{i}. {html.escape(url)}" for i, url in enumerate(images, 1)) or "(không có)"
    sent = send_message(
        chat_id,
        f"🔎 <b>Xem lại khiếu nại đơn <code>{html.escape(order.external_order_id)}</code></b>\n\n"
        f"<b>Lý do:</b>\n{html.escape(note)}\n\n<b>Link ảnh:</b>\n{image_lines}",
        reply_markup={"inline_keyboard": [[
            {"text": "📨 Gửi khiếu nại", "callback_data": f"dispsend:{confirm_log.callback_token}"},
            {"text": "✖️ Huỷ", "callback_data": f"dispcancel:{confirm_log.callback_token}"},
        ]]},
    )
    if isinstance(sent, dict) and sent.get("message_id") is not None:
        _track_fix_transient_message(db, order.id, chat_id, int(sent["message_id"]))


def _action_is_pending_and_valid(action_log: TelegramActionLog, action_type: str) -> bool:
    return (
        action_log.status == "pending"
        and action_log.action_type == action_type
        and (action_log.expires_at is None or action_log.expires_at >= datetime.now(UTC))
    )


SUPPORT_HELP_TEXT = (
    "📖 <b>Lệnh dành cho Support</b>\n\n"
    "/check — Đếm các đơn mới trong tab <b>Chưa kiểm tra</b> chưa được so sánh; bấm <b>Có</b> "
    "để xếp vào hàng đợi; máy Support đang được cho phép trên web sẽ embedding và kiểm tra trùng.\n"
    "/handle — Chuyển các đơn đã kiểm tra mà không thấy trùng (hoặc bạn đã chọn "
    "<i>Model sai</i>) sang <b>Không trùng lặp</b>.\n"
    "/help — Hiện danh sách lệnh này.\n\n"
    "Sau khi so sánh xong, mở trang <b>Duyệt trùng</b> trên web để duyệt các đơn nghi trùng. "
    "Cặp ảnh bạn chọn sẽ được gửi lại ở đây: <b>Xác nhận trùng</b> gắn tag Trùng lặp, "
    "<b>Từ chối</b> đưa đơn vào Không trùng lặp."
)

_SUPPORT_PROMPT_ACTION_TYPES = (
    SUPPORT_COMPARE_ACTION_CHECK_YES,
    SUPPORT_COMPARE_ACTION_CHECK_NO,
    SUPPORT_COMPARE_ACTION_HANDLE_YES,
    SUPPORT_COMPARE_ACTION_HANDLE_NO,
)


def _support_user_for_chat(db: Session, chat_id: str) -> User | None:
    return (
        db.query(User)
        .filter(
            User.telegram_chat_id == chat_id,
            User.role == ROLE_SUPPORT,
            User.active.is_(True),
        )
        .first()
    )


def _send_support_help(db: Session, chat_id: str) -> None:
    if _support_user_for_chat(db, chat_id) is None:
        send_message(chat_id, "⚠️ Lệnh này chỉ dành cho tài khoản Support đã liên kết với Telegram.")
        return
    send_message(chat_id, SUPPORT_HELP_TEXT)


def _start_support_confirmation(db: Session, chat_id: str, kind: str) -> None:
    """Handle /check and /handle: report the count first, then ask Có / Không.

    A new command replaces any prompt of this chat that is still waiting for an
    answer: its buttons are closed and its Telegram message is deleted.
    """
    support_user = _support_user_for_chat(db, chat_id)
    if support_user is None:
        send_message(chat_id, "⚠️ Lệnh này chỉ dành cho tài khoản Support đã liên kết với Telegram.")
        return
    if not get_settings().support_compare_enabled:
        send_message(chat_id, "⚠️ Chức năng kiểm tra trùng đang tắt trên hệ thống.")
        return

    # Support works for every mother account: count each, ask per account.
    count = count_support_unchecked_orders if kind == "check" else count_handleable_orders
    counts = [
        (platform.id, platform.name or "Acc mẹ", n)
        for platform in support_active_platforms(db)
        if (n := count(db, platform_id=platform.id)) > 0
    ]
    if not counts:
        send_message(chat_id, (
            "📋 Hiện tại có <b>0</b> đơn mới cần kiểm tra trong tab <b>Chưa kiểm tra</b> ở mọi acc mẹ. "
            "Không có gì để kiểm tra."
        ) if kind == "check" else (
            "📋 Hiện tại có <b>0</b> đơn đã kiểm tra mà không thấy trùng ở mọi acc mẹ. Không có gì để chuyển."
        ))
        return
    lines = "\n".join(f"🏢 <b>{html.escape(name)}</b>: <b>{n}</b> đơn" for _, name, n in counts)
    if kind == "check":
        prompt_text = (
            f"📋 Đơn mới trong tab <b>Chưa kiểm tra</b> chưa được so sánh:\n{lines}\n"
            + ("Bạn có muốn xếp các đơn này vào hàng đợi kiểm tra trùng không?" if len(counts) == 1
               else "Chọn acc mẹ muốn xếp vào hàng đợi kiểm tra trùng (mỗi lần một acc).")
        )
    else:
        prompt_text = (
            "📋 Đơn đã kiểm tra nhưng không thấy trùng (hoặc bạn đã chọn <i>Model sai</i>) đang ở tab "
            f"<b>Chưa kiểm tra</b>:\n{lines}\n"
            + ("Chuyển toàn bộ sang <b>Không trùng lặp</b>?" if len(counts) == 1
               else "Chọn acc mẹ muốn chuyển toàn bộ sang <b>Không trùng lặp</b> (mỗi lần một acc).")
        )

    stale_message_ids: dict[int, None] = {}
    for action in (
        db.query(TelegramActionLog)
        .filter(
            TelegramActionLog.status == "pending",
            TelegramActionLog.action_type.in_(_SUPPORT_PROMPT_ACTION_TYPES),
        )
        .all()
    ):
        payload = action.payload or {}
        if str(payload.get("chat_id") or "") != chat_id:
            continue
        action.status = "superseded"
        if payload.get("message_id") is not None:
            stale_message_ids[int(payload["message_id"])] = None

    actions, keyboard = new_support_prompt(kind, chat_id=chat_id, counts=counts)
    db.add_all(actions)
    db.commit()
    if stale_message_ids:
        delete_messages(chat_id, list(stale_message_ids))
    try:
        prompt = send_message(chat_id, prompt_text, reply_markup=keyboard)
    except Exception:
        logger.exception("failed to send Support /%s confirmation to %s", kind, chat_id)
        prompt = None
    if prompt is None:
        for action in actions:
            action.status = "failed"
        db.commit()
        return
    message_id = prompt.get("message_id") if isinstance(prompt, dict) else None
    for action in actions:
        action.payload = {**(action.payload or {}), "message_id": message_id}
    db.commit()


def _reply_to_stale_button(callback_query: dict, chat_id: str) -> None:
    """A button that was already used or expired: a toast, so nothing is left in the chat."""
    text = "Nút này đã được xử lý hoặc đã hết hạn."
    if callback_query.get("id") and answer_callback_query(str(callback_query["id"]), text):
        return
    send_message(chat_id, f"⚠️ {text}")


def _legacy_pair_message_ids(db: Session, chat_id: str, prompt_id: int | None) -> list[int]:
    """Message ids of a pair sent before ids were stored (album x2, configuration, then this prompt).

    Those four messages were sent back to back, so the three before the prompt belong to it, except
    ids that are the prompt of another pair.
    """
    if prompt_id is None:
        return []
    others = {
        (a.payload or {}).get("message_id")
        for a in db.query(TelegramActionLog)
        .filter(TelegramActionLog.action_type.in_((SUPPORT_COMPARE_ACTION_CONFIRM, SUPPORT_COMPARE_ACTION_REJECT)))
        .all()
        if str((a.payload or {}).get("chat_id") or "") == chat_id
    }
    prompt_id = int(prompt_id)
    return [i for i in range(prompt_id - 3, prompt_id) if i > 0 and i not in others] + [prompt_id]


FIX_CHOICE_TYPES = (
    "APPROVE_FIX_WRITE_NOTE",
    "APPROVE_FIX_USE_OUTSOURCE",
    "APPROVE_FIX_TEMPLATE_AGREE",
    "APPROVE_FIX_TEMPLATE_DISAGREE",
)


def _supersede_sibling_fix_choices(db: Session, action_log: TelegramActionLog) -> None:
    """Ensure only one of the sibling choices (note, or template answer) can move a Fix forward."""
    parent_action_id = str((action_log.payload or {}).get("parent_action_id") or "")
    if not parent_action_id:
        return
    candidates = (
        db.query(TelegramActionLog)
        .filter(
            TelegramActionLog.status == "pending",
            TelegramActionLog.action_type.in_(FIX_CHOICE_TYPES),
        )
        .all()
    )
    for candidate in candidates:
        if candidate.id != action_log.id and str((candidate.payload or {}).get("parent_action_id") or "") == parent_action_id:
            candidate.status = "superseded"


def _send_fix_note_choice(db: Session, order: Order, parent: TelegramActionLog, user_chat_id: str, expires_at) -> None:
    """Ask Admin whether to write a Designer note or release the chat's Fix text (the Fix is not released yet)."""
    write_note_token = secrets.token_urlsafe(16)
    use_source_token = secrets.token_urlsafe(16)
    common_payload = {
        "order_id": str(order.id),
        "external_order_id": order.external_order_id,
        "parent_action_id": str(parent.id),
    }
    db.add_all([
        TelegramActionLog(
            order_id=order.id,
            action_type="APPROVE_FIX_WRITE_NOTE",
            callback_token=write_note_token,
            payload=common_payload,
            expires_at=expires_at,
        ),
        TelegramActionLog(
            order_id=order.id,
            action_type="APPROVE_FIX_USE_OUTSOURCE",
            callback_token=use_source_token,
            payload=common_payload,
            expires_at=expires_at,
        ),
    ])
    db.commit()
    choice_message = send_message(
        user_chat_id,
        "📝 <b>Bạn có muốn soạn Ghi chú Admin riêng cho Designer không?</b>\n\n"
        "Nếu chọn <b>Có</b>, bot sẽ yêu cầu bạn soạn Ghi chú Admin. Nếu chọn <b>Không</b>, "
        "bot sẽ copy nguyên văn nội dung khung chat của lượt Fix này (không kèm link ảnh) "
        "vào Ghi chú Admin để gửi Des.",
        reply_markup={
            "inline_keyboard": [
                [{"text": "✍️ Có, soạn Ghi chú Admin", "callback_data": f"appfixnote:{write_note_token}"}],
                [{"text": "➡️ Không, dùng nguyên văn nội dung chat", "callback_data": f"appfixsource:{use_source_token}"}],
            ]
        },
    )
    _track_fix_transient_message(
        db, order.id, user_chat_id,
        int(choice_message["message_id"]) if isinstance(choice_message, dict) and choice_message.get("message_id") is not None else None,
    )


def _send_template_question(
    db: Session, order: Order, request: dict, parent: TelegramActionLog, user_chat_id: str, expires_at
) -> None:
    """Ask Admin Printerval's question "was this Fix about the template?" before the note choice."""
    agree_token = secrets.token_urlsafe(16)
    disagree_token = secrets.token_urlsafe(16)
    common_payload = {
        "order_id": str(order.id),
        "external_order_id": order.external_order_id,
        "parent_action_id": str(parent.id),
    }
    db.add_all([
        TelegramActionLog(
            order_id=order.id, action_type="APPROVE_FIX_TEMPLATE_AGREE", callback_token=agree_token,
            payload=common_payload, expires_at=expires_at,
        ),
        TelegramActionLog(
            order_id=order.id, action_type="APPROVE_FIX_TEMPLATE_DISAGREE", callback_token=disagree_token,
            payload=common_payload, expires_at=expires_at,
        ),
    ])
    db.commit()
    lines = [f"🔶 <b>Printerval hỏi: Fix lần {html.escape(str(request.get('round') or '?'))} của đơn "
             f"<code>{html.escape(order.external_order_id)}</code> có phải do đổi template không?</b>"]
    if request.get("url"):
        lines.append(f"Link template: {html.escape(str(request['url']))}")
    if request.get("note"):
        lines.append(f"Ghi chú: {html.escape(str(request['note']))}")
    message = send_message(
        user_chat_id,
        "\n".join(lines),
        reply_markup={
            "inline_keyboard": [
                [{"text": "✅ Xác nhận Fix do đổi template", "callback_data": f"tplagree:{agree_token}"}],
                [{"text": "❌ Không đúng, không phải đổi template", "callback_data": f"tpldisagree:{disagree_token}"}],
            ]
        },
    )
    _track_fix_transient_message(
        db, order.id, user_chat_id,
        int(message["message_id"]) if isinstance(message, dict) and message.get("message_id") is not None else None,
    )


def _complete_telegram_fix_approval(
    db: Session,
    *,
    order: Order,
    action_log: TelegramActionLog,
    admin_user: User,
    designer_note: str,
    note_mode: str,
) -> str | None:
    """Release a Fix only after its Designer-facing note is decided by Admin."""
    note = designer_note.strip()
    if not note:
        raise ValueError("Ghi chú gửi Designer không được để trống.")

    old_state = order.state
    order.state = OrderState.REVISION.value
    order.fix_approved_by_admin = True
    order.fix_rejected_by_admin = False
    order.designer_note = note
    # Even when Admin chooses the verbatim chat text, it is copied into this Admin-release field.
    order.designer_note_released_for_fix = True
    order.suppress_note_outsource_for_designer = True
    order.fix_deadline_at = datetime.now(UTC) + timedelta(hours=1)
    order.deadline_overdue_notified_at = None
    order.status_changed_at = datetime.now(UTC)

    action_log.status = "executed"
    action_log.executed_at = datetime.now(UTC)
    action_log.actor_id = admin_user.id
    _supersede_sibling_fix_choices(db, action_log)

    db.add(
        WorkflowEvent(
            order_id=order.id,
            from_state=old_state,
            to_state=OrderState.REVISION.value,
            actor_id=admin_user.id,
            evidence={
                "action": "APPROVE_FIX_FOR_DESIGNER",
                "actor_name": admin_user.full_name or admin_user.username,
                "actor_role": "admin",
                "source": "telegram_callback",
                "note_mode": note_mode,
                "description": f"Admin {admin_user.full_name or admin_user.username} đã chấp nhận Fix qua Telegram",
            },
        )
    )

    assignment = (
        db.query(Assignment)
        .filter(Assignment.order_id == order.id, Assignment.status != "cancelled")
        .order_by(Assignment.created_at.desc())
        .first()
    )
    designer_id = str(assignment.designer_id) if assignment and assignment.designer_id else None
    db.commit()
    return designer_id


def _notify_telegram_fix_designer(order: Order, designer_id: str | None) -> None:
    if not designer_id:
        return
    from app.workers.telegram_tasks import async_notify_designer_urgent_fix

    async_notify_designer_urgent_fix.delay(str(order.id), designer_id, order.designer_note)


class TelegramStatusResponse(BaseModel):
    is_configured: bool
    bot_username: str | None
    is_linked: bool
    telegram_chat_id: str | None
    telegram_username: str | None
    notifications_enabled: bool


class TelegramLinkCodeResponse(BaseModel):
    ok: bool
    code: str
    link_url: str | None
    bot_username: str | None
    expires_in_seconds: int
    is_linked: bool


@router.get("/status", response_model=TelegramStatusResponse)
def api_telegram_status(user: User = Depends(get_current_user)):
    """Check if Telegram is configured and if the current user is linked."""
    return TelegramStatusResponse(
        is_configured=is_telegram_configured(),
        bot_username=get_bot_username() or None,
        is_linked=bool(user.telegram_chat_id),
        telegram_chat_id=user.telegram_chat_id,
        telegram_username=user.telegram_username,
        notifications_enabled=user.telegram_notifications_enabled,
    )


@router.post("/link-code", response_model=TelegramLinkCodeResponse)
def api_telegram_link_code(
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Generate a time-limited OTP link code to connect Telegram."""
    data = generate_telegram_link_code(db, user)
    return TelegramLinkCodeResponse(**data)


@router.post("/unlink")
def api_telegram_unlink(
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Unlink Telegram account from current user."""
    return unlink_telegram_account(db, user)


@router.post("/webhook")
async def api_telegram_webhook(
    request: Request,
    db: Session = Depends(get_db),
    x_telegram_bot_api_secret_token: str | None = Header(default=None),
):
    """Webhook for Telegram Bot updates (/start link codes and inline callbacks)."""
    settings = get_settings()
    if settings.telegram_webhook_secret and x_telegram_bot_api_secret_token != settings.telegram_webhook_secret:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Invalid webhook secret")

    body: dict[str, Any] = await request.json()
    logger.debug("Received Telegram webhook update: %s", body)

    # 1. Handle incoming text message (e.g. /start <code>)
    message = body.get("message")
    if message:
        chat = message.get("chat", {})
        chat_id = str(chat.get("id"))
        text = str(message.get("text") or "").strip()
        from_user = message.get("from", {})
        tg_username = from_user.get("username")

        if text.startswith("/start"):
            parts = text.split(maxsplit=1)
            if len(parts) > 1:
                link_code = parts[1].strip()
                ok, msg, linked_user = link_telegram_account(db, link_code, chat_id, tg_username)
                if ok and linked_user:
                    welcome_text = (
                        f"🎉 <b>KẾT NỐI THÀNH CÔNG!</b>\n"
                        f"━━━━━━━━━━━━━━━━━━━━\n"
                        f"Xin chào <b>{linked_user.full_name}</b> (@{linked_user.username})!\n"
                        f"Tài khoản của bạn đã được kết nối với hệ thống.\n\n"
                        f"🔔 Bạn sẽ nhận được các thông báo kịp thời khi có đơn mới, đơn cần sửa gấp hoặc thanh toán tiền công."
                    )
                    send_message(chat_id, welcome_text)
                else:
                    send_message(chat_id, f"❌ {msg}")
            else:
                send_message(
                    chat_id,
                    "👋 Chào bạn! Để liên kết tài khoản, vui lòng đăng nhập vào Web và bấm nút <b>Kết nối Telegram</b> trong trang cá nhân.",
                )
            return {"ok": True}

        command = text.split(maxsplit=1)[0].lower() if text else ""
        base_command = command.split("@", 1)[0]
        if base_command in ("/check", "/handle"):
            _start_support_confirmation(db, chat_id, base_command.lstrip("/"))
            return {"ok": True}
        if base_command == "/help":
            _send_support_help(db, chat_id)
            return {"ok": True}

        # A note typed by an Admin after choosing “soạn ghi chú” is the final
        # confirmation step for a Telegram Fix approval. Prefer a reply to the
        # bot prompt; accepting a non-reply is safe only when that Admin has
        # exactly one outstanding note request.
        admin_user = (
            db.query(User)
            .filter(User.telegram_chat_id == chat_id, User.role == "admin", User.active.is_(True))
            .first()
        )
        if admin_user and text and not text.startswith("/"):
            pending_logs = (
                db.query(TelegramActionLog)
                .filter(
                    TelegramActionLog.action_type.in_(("AWAIT_ADMIN_FIX_NOTE", "AWAIT_TEMPLATE_NOTE", "AWAIT_FIX_DISPUTE")),
                    TelegramActionLog.status == "pending",
                )
                .order_by(TelegramActionLog.created_at.desc())
                .all()
            )
            pending_logs = [
                log for log in pending_logs
                if str((log.payload or {}).get("chat_id")) == chat_id
            ]
            reply_message_id = (message.get("reply_to_message") or {}).get("message_id")
            if reply_message_id is not None:
                pending_logs = [
                    log for log in pending_logs
                    if (log.payload or {}).get("prompt_message_id") == reply_message_id
                ]

            if len(pending_logs) == 1:
                note_log = pending_logs[0]
                if not _action_is_pending_and_valid(note_log, note_log.action_type):
                    note_log.status = "expired"
                    db.commit()
                    send_message(chat_id, "⚠️ Yêu cầu nhập ghi chú Fix đã hết hạn. Vui lòng xử lý lại từ thông báo Fix.")
                    return {"ok": True}
                order = db.get(Order, note_log.order_id)
                if order is None:
                    note_log.status = "failed"
                    db.commit()
                    send_message(chat_id, "❌ Không tìm thấy đơn hàng cho yêu cầu ghi chú này.")
                    return {"ok": True}
                if note_log.action_type == "AWAIT_FIX_DISPUTE":
                    _preview_fix_dispute(db, order, note_log, chat_id, text)
                    return {"ok": True}
                if note_log.action_type == "AWAIT_TEMPLATE_NOTE":
                    # The explanation Printerval requires when the Fix was not about the template.
                    try:
                        record_template_answer(db, order, admin_user, "disagree", text, source="telegram_callback")
                    except TemplateConfirmError as exc:
                        send_message(chat_id, f"⚠️ {exc}")
                        return {"ok": True}
                    note_log.status = "executed"
                    note_log.executed_at = datetime.now(UTC)
                    note_log.actor_id = admin_user.id
                    db.commit()
                    _send_fix_note_choice(
                        db, order, note_log, chat_id,
                        min(note_log.expires_at or (datetime.now(UTC) + timedelta(minutes=30)),
                            datetime.now(UTC) + timedelta(minutes=30)),
                    )
                    return {"ok": True}
                try:
                    designer_id = _complete_telegram_fix_approval(
                        db,
                        order=order,
                        action_log=note_log,
                        admin_user=admin_user,
                        designer_note=text,
                        note_mode="admin_written",
                    )
                except ValueError as exc:
                    send_message(chat_id, f"⚠️ {exc}")
                    return {"ok": True}
                _notify_telegram_fix_designer(order, designer_id)
                inbound_message_id = message.get("message_id")
                _clean_completed_fix_conversations(
                    db,
                    order.id,
                    (chat_id, int(inbound_message_id)) if inbound_message_id is not None else None,
                )
                return {"ok": True}
            if len(pending_logs) > 1:
                send_message(chat_id, "⚠️ Bạn có nhiều yêu cầu ghi chú Fix. Hãy trả lời trực tiếp vào đúng tin nhắn bot đã hỏi.")
                return {"ok": True}

    # 2. Handle Inline Callback Query (Buttons clicked on Telegram)
    callback_query = body.get("callback_query")
    if callback_query:
        cb_data = str(callback_query.get("data") or "")
        from_user = callback_query.get("from", {})
        user_chat_id = str(from_user.get("id"))

        # Support duplicate-image review callbacks are intentionally handled
        # before the legacy Admin-only Fix callback branch.  The callback still
        # delegates the actual order mutation to the scoped comparison service.
        # The normal Support web command remains Waiting-only; this callback
        # additionally permits an unclassified Doing order from this source.
        if ":" in cb_data and cb_data.split(":", 1)[0] == SUPPORT_COMPARE_CALLBACK_CLAIM:
            token = cb_data.split(":", 1)[1]
            claimer = (
                db.query(User)
                .filter(
                    User.telegram_chat_id == user_chat_id,
                    User.role == ROLE_SUPPORT,
                    User.active.is_(True),
                )
                .first()
            )
            callback_id = str(callback_query.get("id") or "")
            if not claimer:
                logger.warning("Unauthorized Support claim callback from chat_id %s", user_chat_id)
                return {"ok": True}
            action_log = (
                db.query(TelegramActionLog)
                .filter(
                    TelegramActionLog.callback_token == token,
                    TelegramActionLog.action_type == SUPPORT_COMPARE_ACTION_CLAIM,
                )
                .first()
            )
            payload = (action_log.payload or {}) if action_log else {}
            if (
                not action_log
                or str(payload.get("chat_id") or "") != user_chat_id
                or (action_log.expires_at is not None and action_log.expires_at < datetime.now(UTC))
            ):
                _reply_to_stale_button(callback_query, user_chat_id)
                return {"ok": True}
            try:
                result = claim_new_orders(db, action_log=action_log, actor=claimer)
            except Exception:  # never answer a callback with an error status: Telegram would retry it
                db.rollback()
                logger.exception("Support claim failed for action %s", action_log.id)
                return {"ok": True}
            if callback_id:
                if result["claimed"]:
                    answer_callback_query(callback_id, "Bạn đã nhận lô này")
                else:
                    who = f"{result['by']} " if result.get("by") else "người khác "
                    answer_callback_query(callback_id, f"Lô này đã được {who}nhận")
            return {"ok": True}

        check_prefixes = {
            SUPPORT_COMPARE_CALLBACK_CHECK_YES,
            SUPPORT_COMPARE_CALLBACK_CHECK_NO,
            SUPPORT_COMPARE_CALLBACK_HANDLE_YES,
            SUPPORT_COMPARE_CALLBACK_HANDLE_NO,
        }
        prompt_action_types = {
            SUPPORT_COMPARE_CALLBACK_CHECK_YES: SUPPORT_COMPARE_ACTION_CHECK_YES,
            SUPPORT_COMPARE_CALLBACK_CHECK_NO: SUPPORT_COMPARE_ACTION_CHECK_NO,
            SUPPORT_COMPARE_CALLBACK_HANDLE_YES: SUPPORT_COMPARE_ACTION_HANDLE_YES,
            SUPPORT_COMPARE_CALLBACK_HANDLE_NO: SUPPORT_COMPARE_ACTION_HANDLE_NO,
        }
        if ":" in cb_data and cb_data.split(":", 1)[0] in check_prefixes:
            prefix, token = cb_data.split(":", 1)
            support_user = (
                db.query(User)
                .filter(
                    User.telegram_chat_id == user_chat_id,
                    User.role == ROLE_SUPPORT,
                    User.active.is_(True),
                )
                .first()
            )
            if not support_user:
                logger.warning("Unauthorized Support /check callback from chat_id %s", user_chat_id)
                return {"ok": True}

            expected_action_type = prompt_action_types[prefix]
            action_log = (
                db.query(TelegramActionLog)
                .filter(TelegramActionLog.callback_token == token)
                .with_for_update()
                .first()
            )
            if not action_log or not _action_is_pending_and_valid(action_log, expected_action_type):
                _reply_to_stale_button(callback_query, user_chat_id)
                return {"ok": True}

            payload = action_log.payload or {}
            if str(payload.get("chat_id") or "") != user_chat_id:
                logger.warning("Support /check callback chat mismatch for action %s", action_log.id)
                return {"ok": True}
            # The account this button is for (Support works for every active mother account).
            prompt_platform = None
            if payload.get("platform_id"):
                prompt_platform = db.get(Platform, uuid.UUID(str(payload["platform_id"])))
                if prompt_platform is None or not prompt_platform.is_active:
                    send_message(user_chat_id, "⚠️ Acc mẹ này không còn hoạt động. Hãy gửi lại lệnh.")
                    return {"ok": True}

            if prefix in (SUPPORT_COMPARE_CALLBACK_CHECK_NO, SUPPORT_COMPARE_CALLBACK_HANDLE_NO):
                action_log.status = "executed"
                action_log.executed_at = datetime.now(UTC)
                action_log.actor_id = support_user.id
                supersede_support_check_siblings(db, action_log)
                db.commit()
                message_id = payload.get("message_id")
                if message_id is not None:
                    clear_message_keyboard(user_chat_id, int(message_id))
                send_message(user_chat_id, "✅ Đã hủy.")
                return {"ok": True}

            if prompt_platform is None:  # a "Có" always names its account
                _reply_to_stale_button(callback_query, user_chat_id)
                return {"ok": True}

            if prefix == SUPPORT_COMPARE_CALLBACK_HANDLE_YES:
                try:
                    handled = handle_unchecked_orders(db, actor=support_user, platform_id=prompt_platform.id)
                except Exception:
                    db.rollback()
                    logger.exception("failed to run Support /handle for %s", user_chat_id)
                    send_message(user_chat_id, "❌ Không thể chuyển đơn lúc này. Vui lòng thử lại.")
                    return {"ok": True}
                action_log.status = "executed"
                action_log.executed_at = datetime.now(UTC)
                action_log.actor_id = support_user.id
                supersede_support_check_siblings(db, action_log)
                db.commit()
                message_id = payload.get("message_id")
                if message_id is not None:
                    clear_message_keyboard(user_chat_id, int(message_id))
                send_message(
                    user_chat_id,
                    f"✅ Đã chuyển <b>{handled}</b> đơn của <b>{html.escape(prompt_platform.name or '')}</b>"
                    " sang <b>Không trùng lặp</b>.",
                )
                return {"ok": True}

            try:
                job = create_support_compare_job(
                    db,
                    platform_id=prompt_platform.id,
                    requested_by_id=support_user.id,
                    chat_id=user_chat_id,
                )
            except Exception:
                db.rollback()
                logger.exception("failed to queue local Support /check comparison for %s", user_chat_id)
                send_message(user_chat_id, "❌ Không thể bắt đầu kiểm tra trùng lúc này. Vui lòng thử lại.")
                return {"ok": True}
            if job is None:  # the orders were queued by another press or compared meanwhile
                supersede_support_check_siblings(db, action_log)
                action_log.status = "executed"
                action_log.executed_at = datetime.now(UTC)
                action_log.actor_id = support_user.id
                db.commit()
                message_id = payload.get("message_id")
                if message_id is not None:
                    clear_message_keyboard(user_chat_id, int(message_id))
                send_message(user_chat_id, "📋 Không còn đơn mới nào để xếp vào hàng đợi.")
                return {"ok": True}

            action_log.status = "executed"
            action_log.executed_at = datetime.now(UTC)
            action_log.actor_id = support_user.id
            action_log.payload = {
                **payload,
                "job_id": str(job.id),
            }
            supersede_support_check_siblings(db, action_log)
            db.commit()
            message_id = payload.get("message_id")
            if message_id is not None:
                clear_message_keyboard(user_chat_id, int(message_id))
            send_message(
                user_chat_id,
                f"✅ Đã xếp <b>{job.requested_count}</b> đơn trong tab <b>Chưa kiểm tra</b> "
                "vào hàng đợi để embedding và kiểm tra trùng.\n"
                "Job chạy trên máy đang chạy agent của nhóm (xem trang <b>Hàng đợi</b> trên web). "
                "Bot sẽ báo cáo khi so sánh xong.",
            )
            return {"ok": True}

        support_prefixes = {
            SUPPORT_COMPARE_CALLBACK_CONFIRM,
            SUPPORT_COMPARE_CALLBACK_REJECT,
        }
        if ":" in cb_data and cb_data.split(":", 1)[0] in support_prefixes:
            prefix, token = cb_data.split(":", 1)
            # The pair goes to Support or to the Admin Support chose to ask: both may answer it.
            support_user = (
                db.query(User)
                .filter(
                    User.telegram_chat_id == user_chat_id,
                    User.role.in_((ROLE_SUPPORT, "admin")),
                    User.active.is_(True),
                )
                .first()
            )
            if not support_user:
                logger.warning("Unauthorized Support comparison callback from chat_id %s", user_chat_id)
                return {"ok": True}

            expected_action_type = (
                SUPPORT_COMPARE_ACTION_CONFIRM
                if prefix == SUPPORT_COMPARE_CALLBACK_CONFIRM
                else SUPPORT_COMPARE_ACTION_REJECT
            )
            action_log = (
                db.query(TelegramActionLog)
                .filter(TelegramActionLog.callback_token == token)
                .with_for_update()
                .first()
            )
            if not action_log or not _action_is_pending_and_valid(action_log, expected_action_type):
                _reply_to_stale_button(callback_query, user_chat_id)
                return {"ok": True}
            if str((action_log.payload or {}).get("chat_id") or "") != user_chat_id:
                logger.warning("Support comparison callback chat mismatch for action %s", action_log.id)
                return {"ok": True}

            decision = "duplicate" if prefix == SUPPORT_COMPARE_CALLBACK_CONFIRM else "non_duplicate"
            try:
                _, decided_order = execute_support_duplicate_decision(
                    db,
                    actor=support_user,
                    action_log=action_log,
                    decision_status=decision,
                )
            except ValueError as exc:
                db.rollback()
                send_message(user_chat_id, f"⚠️ {exc}")
                return {"ok": True}
            except Exception:  # never answer a callback with an error status: Telegram would retry it for hours
                db.rollback()
                logger.exception("Support duplicate decision failed for action %s", action_log.id)
                send_message(user_chat_id, "❌ Không xử lý được lúc này. Vui lòng thử lại.")
                return {"ok": True}

            action_log.status = "executed"
            action_log.executed_at = datetime.now(UTC)
            action_log.actor_id = support_user.id
            db.commit()
            try:
                withdraw_decided_pair_from_other_supports(db, action_log)
            except Exception:  # the decision is already saved; a leftover message is only clutter
                db.rollback()
                logger.exception("failed to withdraw pair of action %s from other Support chats", action_log.id)
            payload = action_log.payload or {}
            message_ids = payload.get("message_ids") or _legacy_pair_message_ids(
                db, user_chat_id, payload.get("message_id")
            )
            # Keep the chat clean: remove the album and the prompt of the order Support just decided.
            if message_ids and delete_messages(user_chat_id, [int(i) for i in message_ids]):
                verdict = "Đã verify trùng" if decision == "duplicate" else "Đã verify không trùng"
                if callback_query.get("id"):
                    answer_callback_query(str(callback_query["id"]), f"{verdict}: {decided_order.external_order_id}")
            else:  # too old to delete (or nothing stored): close the buttons and say what happened
                if payload.get("message_id") is not None:
                    clear_message_keyboard(user_chat_id, int(payload["message_id"]))
                result_text = (
                    f"✅ Đã verify: đơn {decided_order.external_order_id} trùng. Support chuyển trạng thái trên web."
                    if decision == "duplicate"
                    else f"✅ Đã verify: đơn {decided_order.external_order_id} không trùng. Support chuyển trạng thái trên web."
                )
                send_message(user_chat_id, result_text)
            return {"ok": True}

        # Verify admin user
        admin_user = (
            db.query(User)
            .filter(User.telegram_chat_id == user_chat_id, User.role == "admin", User.active.is_(True))
            .first()
        )
        if not admin_user:
            logger.warning("Unauthorized callback from chat_id %s", user_chat_id)
            return {"ok": True}

        # Parse callback: first choose approve/reject, then (for approval)
        # choose whether to write an Admin note or release the QC text verbatim.
        valid_prefixes = {
            "appfix", "rejfix", "appfixnote", "appfixsource", "remdes", "tplagree", "tpldisagree",
            "dispsend", "dispcancel",
        }
        if ":" in cb_data and cb_data.split(":", 1)[0] in valid_prefixes:
            prefix, token = cb_data.split(":", 1)
            action_log = (
                db.query(TelegramActionLog)
                .filter(TelegramActionLog.callback_token == token)
                .first()
            )
            expected_action_types = {
                "appfix": "APPROVE_FIX",
                "rejfix": "REJECT_FIX",
                "appfixnote": "APPROVE_FIX_WRITE_NOTE",
                "appfixsource": "APPROVE_FIX_USE_OUTSOURCE",
                "tplagree": "APPROVE_FIX_TEMPLATE_AGREE",
                "tpldisagree": "APPROVE_FIX_TEMPLATE_DISAGREE",
                "remdes": "REMIND_DESIGNER",
                "dispsend": "FIX_DISPUTE_CONFIRM",
                "dispcancel": "FIX_DISPUTE_CONFIRM",
            }
            if not action_log or not _action_is_pending_and_valid(action_log, expected_action_types[prefix]):
                send_message(user_chat_id, "⚠️ Nút bấm này đã được xử lý trước đó hoặc đã hết hạn.")
                return {"ok": True}

            order = db.get(Order, action_log.order_id)
            if not order:
                send_message(user_chat_id, "❌ Không tìm thấy đơn hàng tương ứng.")
                return {"ok": True}

            if prefix == "remdes":
                payload = action_log.payload or {}
                action_log.status = "executed"
                action_log.executed_at = datetime.now(UTC)
                action_log.actor_id = admin_user.id
                db.commit()
                from app.application.telegram_service import notify_designer_deadline_reminder

                sent = notify_designer_deadline_reminder(
                    db,
                    uuid.UUID(payload["designer_id"]),
                    [uuid.UUID(i) for i in payload.get("order_ids", [])],
                )
                if callback_query.get("id"):
                    answer_callback_query(str(callback_query["id"]), "Đã gửi cho des." if sent else "Không gửi được cho des.")
                for chat_id, message_id in payload.get("messages", []):
                    delete_messages(str(chat_id), [int(message_id)])

            elif prefix == "appfix":
                # Do not release the Fix yet. If Printerval asks whether this Fix is about the template,
                # Admin answers that first; then decides the only Designer-facing note.
                action_log.status = "executed"
                action_log.executed_at = datetime.now(UTC)
                action_log.actor_id = admin_user.id
                expires_at = min(
                    action_log.expires_at or (datetime.now(UTC) + timedelta(minutes=30)),
                    datetime.now(UTC) + timedelta(minutes=30),
                )
                template_request = None
                try:
                    template_request = refresh_fix_template(db, order, force=True)
                except Exception:
                    logger.warning("Template question of %s unreadable", order.external_order_id, exc_info=True)
                db.commit()
                if template_request is not None and not template_request.get("decision"):
                    _send_template_question(db, order, template_request, action_log, user_chat_id, expires_at)
                else:
                    _send_fix_note_choice(db, order, action_log, user_chat_id, expires_at)

            elif prefix in ("tplagree", "tpldisagree"):
                action_log.status = "executed"
                action_log.executed_at = datetime.now(UTC)
                action_log.actor_id = admin_user.id
                _supersede_sibling_fix_choices(db, action_log)
                expires_at = min(
                    action_log.expires_at or (datetime.now(UTC) + timedelta(minutes=30)),
                    datetime.now(UTC) + timedelta(minutes=30),
                )
                if prefix == "tplagree":
                    try:
                        record_template_answer(db, order, admin_user, "agree", None, source="telegram_callback")
                    except TemplateConfirmError as exc:
                        db.commit()
                        send_message(user_chat_id, f"⚠️ {exc}")
                        return {"ok": True}
                    db.commit()
                    _send_fix_note_choice(db, order, action_log, user_chat_id, expires_at)
                else:
                    note_log = TelegramActionLog(
                        order_id=order.id,
                        action_type="AWAIT_TEMPLATE_NOTE",
                        callback_token=secrets.token_urlsafe(16),
                        payload={"order_id": str(order.id), "chat_id": user_chat_id, "parent_action_id": str(action_log.id)},
                        expires_at=expires_at,
                    )
                    db.add(note_log)
                    db.commit()
                    prompt = send_message(
                        user_chat_id,
                        f"✍️ Hãy <b>trả lời tin nhắn này</b> bằng lời giải thích vì sao Fix đơn <code>{order.external_order_id}</code> "
                        "không phải do đổi template (bắt buộc, Printerval sẽ nhận nội dung này).",
                        reply_markup={"force_reply": True, "input_field_placeholder": "Vì sao không phải đổi template"},
                    )
                    if isinstance(prompt, dict) and prompt.get("message_id") is not None:
                        note_log.payload = {**(note_log.payload or {}), "prompt_message_id": prompt["message_id"]}
                        db.commit()
                        _track_fix_transient_message(db, order.id, user_chat_id, int(prompt["message_id"]))

            elif prefix == "appfixsource":
                # QC writes the Fix in Printerval's chat; note_outsource only holds the link Tacahu
                # pushed, so it is never the Fix reason. Read the chat now if no snapshot exists yet.
                upstream_note = read_fix_chat_text(db, order, for_designer=True)
                if not upstream_note:
                    # Left pending: Admin can still pick "Có, soạn Ghi chú Admin" or try again.
                    send_message(
                        user_chat_id,
                        "⚠️ Chưa đọc được nội dung khung chat của đơn này. Hãy bấm lại sau ít phút "
                        "hoặc chọn soạn Ghi chú Admin.",
                    )
                    return {"ok": True}
                designer_id = _complete_telegram_fix_approval(
                    db,
                    order=order,
                    action_log=action_log,
                    admin_user=admin_user,
                    designer_note=upstream_note,
                    note_mode="verbatim_chat_approved_by_admin",
                )
                _notify_telegram_fix_designer(order, designer_id)
                _clean_completed_fix_conversations(db, order.id)

            elif prefix == "appfixnote":
                action_log.status = "executed"
                action_log.executed_at = datetime.now(UTC)
                action_log.actor_id = admin_user.id
                _supersede_sibling_fix_choices(db, action_log)
                note_log = TelegramActionLog(
                    order_id=order.id,
                    action_type="AWAIT_ADMIN_FIX_NOTE",
                    callback_token=secrets.token_urlsafe(16),
                    payload={"order_id": str(order.id), "chat_id": user_chat_id},
                    expires_at=min(
                        action_log.expires_at or (datetime.now(UTC) + timedelta(minutes=30)),
                        datetime.now(UTC) + timedelta(minutes=30),
                    ),
                )
                db.add(note_log)
                db.commit()
                prompt = send_message(
                    user_chat_id,
                    f"✍️ Hãy <b>trả lời tin nhắn này</b> bằng Ghi chú Admin muốn gửi cho Designer của đơn <code>{order.external_order_id}</code>.",
                    reply_markup={"force_reply": True, "input_field_placeholder": "Nhập Ghi chú Admin cho Designer"},
                )
                if isinstance(prompt, dict) and prompt.get("message_id") is not None:
                    note_log.payload = {**(note_log.payload or {}), "prompt_message_id": prompt["message_id"]}
                    db.commit()
                    _track_fix_transient_message(db, order.id, user_chat_id, int(prompt["message_id"]))

            elif prefix == "rejfix":
                # "Báo fix không đúng": ask for the reason + image links. The Fix card's buttons stay
                # usable until the dispute is actually sent.
                _ask_fix_dispute(db, order, action_log, user_chat_id)

            elif prefix == "dispcancel":
                action_log.status = "cancelled"
                action_log.executed_at = datetime.now(UTC)
                action_log.actor_id = admin_user.id
                db.commit()
                send_message(user_chat_id, f"Đã huỷ khiếu nại đơn <code>{html.escape(order.external_order_id)}</code>. Fix vẫn chờ Admin quyết định.")

            elif prefix == "dispsend":
                payload = action_log.payload or {}
                order = db.query(Order).filter(Order.id == order.id).with_for_update().one()
                try:
                    fix_dispute.submit(
                        db, order, admin=admin_user, note=payload.get("note") or "",
                        images=list(payload.get("images") or []), source="telegram",
                    )
                except fix_dispute.FixDisputeError as exc:
                    db.rollback()
                    action_log = db.get(TelegramActionLog, action_log.id)
                    action_log.status = "failed"
                    db.commit()
                    send_message(user_chat_id, f"⚠️ Không gửi được khiếu nại: {html.escape(str(exc))}")
                    return {"ok": True}
                action_log.status = "executed"
                action_log.executed_at = datetime.now(UTC)
                action_log.actor_id = admin_user.id
                parent_id = payload.get("parent_action_id")
                parent = db.get(TelegramActionLog, uuid.UUID(parent_id)) if parent_id else None
                if parent is not None and parent.status == "pending":
                    parent.status = "executed"
                    parent.executed_at = datetime.now(UTC)
                    parent.actor_id = admin_user.id
                db.commit()
                fix_dispute.queue_send(order)
                send_message(
                    user_chat_id,
                    f"📨 Đã gửi khiếu nại đơn <code>{html.escape(order.external_order_id)}</code> lên Printerval. "
                    "Kết quả phân xử sẽ hiện trên web.",
                )
                _clean_completed_fix_conversations(db, order.id)

    return {"ok": True}
