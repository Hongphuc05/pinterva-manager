from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import patch

from fastapi.testclient import TestClient

from app.adapters.db.models import (
    Assignment,
    ExternalObservation,
    Order,
    Platform,
    SupportCompareJob,
    TelegramActionLog,
    User,
)
from app.application.auth import create_session_token, hash_password
from app.application.support_compare import (
    count_support_unchecked_orders,
)
from app.application.telegram_service import (
    notify_admin_new_fix,
    notify_designer_new_order,
    notify_designer_payment,
    notify_designer_urgent_fix,
)
from app.domain.models import OrderState


def test_telegram_status_and_link_code(client: TestClient, db_session):
    user = User(
        username="des_tg_test",
        full_name="Designer Telegram Test",
        role="designer",
        password_hash=hash_password("pass"),
        active=True,
    )
    db_session.add(user)
    db_session.commit()

    token = create_session_token(str(user.id), user.role)

    # 1. Get status initially
    resp = client.get(
        "/api/telegram/status",
        headers={"Authorization": f"Bearer {token}"},
    )
    assert resp.status_code == 200
    data = resp.json()
    assert data["is_linked"] is False
    assert data["telegram_chat_id"] is None

    # 2. Generate link code
    resp_code = client.post(
        "/api/telegram/link-code",
        headers={"Authorization": f"Bearer {token}"},
    )
    assert resp_code.status_code == 200
    code_data = resp_code.json()
    assert code_data["ok"] is True
    assert len(code_data["code"]) > 10

    # 3. Simulate Telegram webhook /start <code>
    with patch("app.application.telegram_service.send_telegram_request") as mock_send:
        mock_send.return_value = {"ok": True}
        resp_hook = client.post(
            "/api/telegram/webhook",
            json={
                "message": {
                    "chat": {"id": 987654321},
                    "text": f"/start {code_data['code']}",
                    "from": {"username": "des_telegram_nick"},
                }
            },
        )
        assert resp_hook.status_code == 200
        assert mock_send.called

    # 4. Check user is now linked
    db_session.refresh(user)
    assert user.telegram_chat_id == "987654321"
    assert user.telegram_username == "des_telegram_nick"

    # 5. Get status again
    resp2 = client.get(
        "/api/telegram/status",
        headers={"Authorization": f"Bearer {token}"},
    )
    assert resp2.json()["is_linked"] is True
    assert resp2.json()["telegram_chat_id"] == "987654321"

    # 6. Unlink
    resp_unlink = client.post(
        "/api/telegram/unlink",
        headers={"Authorization": f"Bearer {token}"},
    )
    assert resp_unlink.status_code == 200
    db_session.refresh(user)
    assert user.telegram_chat_id is None


def test_telegram_admin_fix_callbacks(client: TestClient, db_session):
    platform = Platform(name="Plat TG", account_username="admin_tg@print.com", is_active=True)
    db_session.add(platform)
    db_session.flush()

    admin = User(
        username="admin_tg",
        full_name="Admin Telegram",
        role="admin",
        password_hash=hash_password("pass"),
        telegram_chat_id="111222333",
        active=True,
    )
    db_session.add(admin)
    db_session.flush()

    order = Order(
        external_order_id="DJ-TG-991",
        state=OrderState.REVISION.value,
        product_name="Mug Ceramic",
        platform_id=platform.id,
        fix_approved_by_admin=False,
    )
    db_session.add(order)
    db_session.flush()

    action_log = TelegramActionLog(
        order_id=order.id,
        action_type="APPROVE_FIX",
        callback_token="app_test_token_123",
        payload={"order_id": str(order.id)},
    )
    db_session.add(action_log)
    db_session.commit()

    # 1. Admin clicks Accept Fix button on Telegram
    with patch("app.application.telegram_service.send_telegram_request") as mock_send:
        mock_send.return_value = {"ok": True}
        resp = client.post(
            "/api/telegram/webhook",
            json={
                "callback_query": {
                    "id": "cb1",
                    "data": "appfix:app_test_token_123",
                    "from": {"id": 111222333},
                }
            },
        )
        assert resp.status_code == 200

    db_session.refresh(order)
    # The first click now asks Admin which note should be released; it must not
    # dispatch the Fix before that explicit choice.
    assert order.fix_approved_by_admin is False
    assert order.state == OrderState.REVISION.value
    db_session.refresh(action_log)
    assert action_log.status == "executed"

    source_action = (
        db_session.query(TelegramActionLog)
        .filter(TelegramActionLog.action_type == "APPROVE_FIX_USE_OUTSOURCE")
        .one()
    )
    # QC's Fix lives in the chat snapshot; note_outsource only holds the link Tacahu pushed.
    order.note_outsource = "https://drive.google.com/file/d/ours"
    db_session.add(ExternalObservation(
        order_id=order.id, source="printerval.chat", external_id="991", observed_state="fix",
        evidence={"last_message_id": 2, "messages": [
            {"id": 1, "fix_round": 1, "mine": False, "fix_reason_label": "Sai màu", "content": "Sửa lại màu áo theo QC",
             "image_urls": ["https://img.test/qc.png"]},
            {"id": 2, "fix_round": 1, "mine": True, "fix_reason_label": "", "content": "Đã nhận", "image_urls": []},
        ]},
    ))
    db_session.commit()

    with patch("app.application.telegram_service.send_telegram_request") as mock_send:
        mock_send.return_value = {"ok": True}
        resp = client.post(
            "/api/telegram/webhook",
            json={
                "callback_query": {
                    "id": "cb2",
                    "data": f"appfixsource:{source_action.callback_token}",
                    "from": {"id": 111222333},
                }
            },
        )
        assert resp.status_code == 200

    db_session.refresh(order)
    assert order.fix_approved_by_admin is True
    assert order.designer_note == "Sai màu — Sửa lại màu áo theo QC\nẢnh: https://img.test/qc.png"  # verbatim chat
    assert order.designer_note_released_for_fix is True
    sibling_write_choice = db_session.query(TelegramActionLog).filter(
        TelegramActionLog.action_type == "APPROVE_FIX_WRITE_NOTE"
    ).one()
    assert sibling_write_choice.status == "superseded"


def test_support_check_command_counts_scope_and_enqueues_full_scan(client: TestClient, db_session):
    platform = Platform(name="Plat support check", account_username="support-check@print.com", is_active=True)
    db_session.add(platform)
    db_session.flush()
    support = User(
        username="support-check",
        full_name="Support Check",
        role="support",
        password_hash=hash_password("pass"),
        telegram_chat_id="998877",
        active=True,
        platform_id=platform.id,
    )
    waiting_order = Order(
        external_order_id="DJ-CHECK-WAITING",
        platform_id=platform.id,
        state=OrderState.WAITING.value,
        duplicate_check_status="uncheck",
        work_domain="standard",
    )
    doing_order = Order(
        external_order_id="DJ-CHECK-DOING",
        platform_id=platform.id,
        state=OrderState.IN_PROGRESS.value,
        duplicate_check_status="uncheck",
        work_domain="standard",
    )
    completed_order = Order(
        external_order_id="DJ-CHECK-DONE",
        platform_id=platform.id,
        state=OrderState.DONE.value,
        duplicate_check_status="uncheck",
        work_domain="standard",
    )
    duplicate_domain_order = Order(
        external_order_id="DJ-CHECK-DUPLICATE-DOMAIN",
        platform_id=platform.id,
        state=OrderState.WAITING.value,
        duplicate_check_status="uncheck",
        work_domain="duplicate",
    )
    db_session.add_all([support, waiting_order, doing_order, completed_order, duplicate_domain_order])
    db_session.commit()

    with (
        patch(
            "app.api.routes.telegram_api.get_settings",
            return_value=SimpleNamespace(
                support_compare_enabled=True,
                telegram_webhook_secret=None,
            ),
        ),
        patch("app.api.routes.telegram_api.send_message", return_value={"message_id": 700}) as send_message,
        patch("app.api.routes.telegram_api.clear_message_keyboard") as clear_keyboard,
    ):
        response = client.post(
            "/api/telegram/webhook",
            json={"message": {"chat": {"id": 998877}, "from": {"id": 998877}, "text": "/check"}},
        )
        assert response.status_code == 200

        prompt = next(call for call in send_message.call_args_list if "reply_markup" in call.kwargs)
        keyboard = prompt.kwargs["reply_markup"]["inline_keyboard"][0]
        yes_callback = keyboard[0]["callback_data"]
        assert "<b>1</b>" in prompt.args[1]  # only the Waiting order: a Doing order counts as non-duplicate

        response = client.post(
            "/api/telegram/webhook",
            json={
                "callback_query": {
                    "id": "support-check-callback",
                    "data": yes_callback,
                    "from": {"id": 998877},
                }
            },
        )
        assert response.status_code == 200
        clear_keyboard.assert_called_once_with("998877", 700)

    actions = db_session.query(TelegramActionLog).filter(
        TelegramActionLog.action_type.in_(("SUPPORT_COMPARE_CHECK_YES", "SUPPORT_COMPARE_CHECK_NO"))
    ).all()
    assert {action.status for action in actions} == {"executed", "superseded"}
    executed = next(action for action in actions if action.status == "executed")
    job = db_session.query(SupportCompareJob).one()
    assert job.status == "queued"
    assert job.platform_id == platform.id
    assert job.chat_id == "998877"
    assert job.requested_count == 1
    assert executed.payload["job_id"] == str(job.id)


def test_support_check_again_replaces_pending_prompt(client: TestClient, db_session):
    platform = Platform(name="Plat check again", account_username="check-again@print.com", is_active=True)
    db_session.add(platform)
    db_session.flush()
    db_session.add_all([
        User(
            username="support-check-again", full_name="Support", role="support",
            password_hash=hash_password("pass"), telegram_chat_id="998899",
            active=True, platform_id=platform.id,
        ),
        Order(
            external_order_id="DJ-CHECK-AGAIN", platform_id=platform.id,
            state=OrderState.WAITING.value, duplicate_check_status="uncheck", work_domain="standard",
        ),
    ])
    db_session.commit()

    message_ids = iter([701, 702])
    with (
        patch(
            "app.api.routes.telegram_api.get_settings",
            return_value=SimpleNamespace(support_compare_enabled=True, telegram_webhook_secret=None),
        ),
        patch(
            "app.api.routes.telegram_api.send_message",
            side_effect=lambda *a, **k: {"message_id": next(message_ids)},
        ),
        patch("app.api.routes.telegram_api.delete_messages") as delete,
    ):
        for _ in range(2):
            response = client.post(
                "/api/telegram/webhook",
                json={"message": {"chat": {"id": 998899}, "from": {"id": 998899}, "text": "/check"}},
            )
            assert response.status_code == 200

    delete.assert_called_with("998899", [701])
    actions = db_session.query(TelegramActionLog).filter(
        TelegramActionLog.action_type.in_(("SUPPORT_COMPARE_CHECK_YES", "SUPPORT_COMPARE_CHECK_NO"))
    ).all()
    assert sorted(a.status for a in actions) == ["pending", "pending", "superseded", "superseded"]


def test_support_unchecked_count_ignores_stale_doing_mirror(db_session):
    platform = Platform(name="Plat stale mirror", account_username="stale@print.com", is_active=True)
    db_session.add(platform)
    db_session.flush()
    for code, state in (("DJ-STALE-QC", OrderState.QC_PENDING.value), ("DJ-STALE-WAIT", OrderState.WAITING.value)):
        db_session.add(Order(
            external_order_id=code, platform_id=platform.id, state=state,
            printerval_status="doing", duplicate_check_status="uncheck", work_domain="standard",
        ))
    db_session.commit()

    assert count_support_unchecked_orders(db_session, platform_id=platform.id) == 1


def test_telegram_admin_fix_notification_uses_tacahu_designer_name(db_session):
    platform = Platform(name="Plat designer name", account_username="admin@print.com", is_active=True)
    admin = User(
        username="admin-for-fix-notice", full_name="Admin", role="admin",
        password_hash=hash_password("pass"), telegram_chat_id="111", active=True,
    )
    designer = User(
        username="tacahu-designer", full_name="Tên Designer Tacahu", role="designer",
        password_hash=hash_password("pass"), active=True,
    )
    order = Order(
        external_order_id="DJ-TG-DES-NAME", platform_id=platform.id,
        state=OrderState.REVISION.value, product_name="Poster", printerval_designer="Tên Trên Print",
    )
    db_session.add_all([platform, admin, designer, order])
    db_session.flush()
    db_session.add(Assignment(order_id=order.id, designer_id=designer.id, status="approved"))
    db_session.commit()

    with patch("app.application.telegram_service.send_telegram_request") as send:
        send.return_value = {"ok": True}
        assert notify_admin_new_fix(db_session, order.id) is True

    payload = send.call_args.args[1]
    message = payload.get("caption") or payload["text"]
    assert "Tên Designer Tacahu" in message
    assert "Tên Trên Print" not in message


def test_telegram_admin_can_write_note_before_fix_is_released(client: TestClient, db_session):
    platform = Platform(name="Plat custom note", account_username="admin@print.com", is_active=True)
    admin = User(
        username="admin-custom-note", full_name="Admin Custom", role="admin",
        password_hash=hash_password("pass"), telegram_chat_id="222", active=True,
    )
    order = Order(
        external_order_id="DJ-TG-CUSTOM-NOTE", platform_id=platform.id,
        state=OrderState.REVISION.value, product_name="Canvas", note_outsource="Raw QC note",
    )
    db_session.add_all([platform, admin, order])
    db_session.flush()
    original_action = TelegramActionLog(
        order_id=order.id, action_type="APPROVE_FIX", callback_token="approve-custom-note",
        payload={"order_id": str(order.id)},
    )
    db_session.add(original_action)
    db_session.commit()

    with patch("app.application.telegram_service.send_telegram_request") as send:
        send.return_value = {"ok": True}
        response = client.post(
            "/api/telegram/webhook",
            json={"callback_query": {"id": "custom-1", "data": "appfix:approve-custom-note", "from": {"id": 222}}},
        )
        assert response.status_code == 200
        write_note_token = db_session.query(TelegramActionLog.callback_token).filter(
            TelegramActionLog.action_type == "APPROVE_FIX_WRITE_NOTE"
        ).scalar()
        response = client.post(
            "/api/telegram/webhook",
            json={"callback_query": {"id": "custom-2", "data": f"appfixnote:{write_note_token}", "from": {"id": 222}}},
        )
        assert response.status_code == 200

        response = client.post(
            "/api/telegram/webhook",
            json={"message": {"chat": {"id": 222}, "text": "Đổi font và căn giữa logo.", "from": {"id": 222}}},
        )
        assert response.status_code == 200

    db_session.refresh(order)
    assert order.fix_approved_by_admin is True
    assert order.designer_note == "Đổi font và căn giữa logo."
    assert order.designer_note_released_for_fix is True


def test_telegram_notification_formatters(db_session):
    user = User(
        username="des_fmt",
        full_name="Nguyen Van Fmt",
        role="designer",
        password_hash=hash_password("pass"),
        telegram_chat_id="555666777",
        telegram_notifications_enabled=True,
        active=True,
    )
    db_session.add(user)
    db_session.flush()

    order = Order(
        external_order_id="DJ-FMT-111",
        state=OrderState.IN_PROGRESS.value,
        product_name="Custom Hoodie",
        thumbnail_url="https://example.com/thumb.jpg",
        designer_note="Front print only",
    )
    db_session.add(order)
    db_session.commit()

    with patch("app.application.telegram_service.send_telegram_request") as mock_send:
        mock_send.return_value = {"ok": True}

        # New order
        res1 = notify_designer_new_order(db_session, order.id, user.id)
        assert res1 is True
        assert mock_send.called

        # Urgent fix
        res2 = notify_designer_urgent_fix(db_session, order.id, user.id, "Please fix font size")
        assert res2 is True
        urgent_payload = mock_send.call_args.args[1]
        urgent_message = urgent_payload.get("caption") or urgent_payload["text"]
        assert "Mã đơn" not in urgent_message
        assert "DJ-FMT-111" not in urgent_message

        # Payment
        res3 = notify_designer_payment(db_session, user.id, 10, 400000)
        assert res3 is True


def test_urgent_fix_telegram_never_includes_printerval_outsource_note(db_session):
    designer = User(
        username="fix-private-note-designer",
        full_name="Fix Private Note Designer",
        role="designer",
        password_hash=hash_password("pass"),
        telegram_chat_id="101010",
        telegram_notifications_enabled=True,
        active=True,
    )
    order = Order(
        external_order_id="DJ-FIX-PRIVATE",
        state=OrderState.REVISION.value,
        product_name="Hoodie",
        note_outsource="PRIVATE PRINT QC NOTE",
        designer_note="Chỉnh lại logo theo ảnh mẫu",
    )
    db_session.add_all([designer, order])
    db_session.commit()

    with patch("app.application.telegram_service.send_telegram_request") as mock_send:
        mock_send.return_value = {"ok": True}
        assert notify_designer_urgent_fix(db_session, order.id, designer.id) is True

    payload = mock_send.call_args.args[1]
    assert "Chỉnh lại logo theo ảnh mẫu" in payload["text"]
    assert "PRIVATE PRINT QC NOTE" not in payload["text"]


def test_resolve_tacahu_designer_name_and_excessive_fix_notification(db_session):
    from app.application.telegram_service import (
        notify_admin_excessive_fix,
        resolve_tacahu_designer_name,
    )

    admin = User(
        username="admin_excessive_fix",
        full_name="Admin Excessive Fix",
        role="admin",
        password_hash=hash_password("pass"),
        telegram_chat_id="999888777",
        telegram_notifications_enabled=True,
        active=True,
    )
    designer = User(
        username="huong_2d",
        full_name="Nguyễn Thị Thuý Hường",
        role="designer",
        password_hash=hash_password("pass"),
        active=True,
    )
    db_session.add_all([admin, designer])
    db_session.commit()

    # Case 1: Order with active assignment on Tacahu
    order_assigned = Order(
        external_order_id="DJ4026454",
        printerval_designer="Nguyễn Thị Thuý Hường - 2D Prin",
    )
    db_session.add(order_assigned)
    db_session.flush()
    db_session.add(Assignment(order_id=order_assigned.id, designer_id=designer.id, status="approved"))
    db_session.commit()

    name1 = resolve_tacahu_designer_name(db_session, order_assigned)
    assert name1 == "Nguyễn Thị Thuý Hường"

    # Case 2: Order unassigned on Tacahu, but printerval_designer string matches Tacahu user
    order_unassigned = Order(
        external_order_id="DJ4026455",
        printerval_designer="Nguyễn Thị Thuý Hường - 2D Prin",
    )
    db_session.add(order_unassigned)
    db_session.commit()

    name2 = resolve_tacahu_designer_name(db_session, order_unassigned)
    assert name2 == "Nguyễn Thị Thuý Hường"

    # Check Telegram notification for excessive fix uses Tacahu designer name
    with patch("app.application.telegram_service.send_telegram_request") as mock_send:
        mock_send.return_value = {"ok": True}
        assert notify_admin_excessive_fix(db_session, order_unassigned.id, designer_name="Nguyễn Thị Thuý Hường - 2D Prin", fix_count=4) is True

    assert mock_send.called
    payload = mock_send.call_args.args[1]
    assert "Nguyễn Thị Thuý Hường" in payload["text"]
    assert "- 2D Prin" not in payload["text"]


def test_remind_designer_button_notifies_designer_and_deletes_warning(client, db_session):
    admin = User(username="rem-admin", full_name="Rem Admin", role="admin", password_hash=hash_password("pass"), telegram_chat_id="888", active=True)
    des = User(username="rem-des", full_name="Rem Des", role="designer", password_hash=hash_password("pass"), telegram_chat_id="999", telegram_notifications_enabled=True, active=True)
    order = Order(external_order_id="DJ-REM", product_name="Áo", state=OrderState.REVISION.value)
    db_session.add_all([admin, des, order])
    db_session.flush()
    db_session.add(TelegramActionLog(
        order_id=order.id, action_type="REMIND_DESIGNER", callback_token="rem-tok", expires_at=None,
        payload={"designer_id": str(des.id), "order_ids": [str(order.id)], "messages": [["888", 55]]},
    ))
    db_session.commit()

    with (
        patch("app.application.telegram_service.send_telegram_request", return_value={"message_id": 1}) as send,
        patch("app.api.routes.telegram_api.delete_messages") as delete,
        patch("app.api.routes.telegram_api.answer_callback_query"),
    ):
        response = client.post("/api/telegram/webhook", json={"callback_query": {"id": "c", "data": "remdes:rem-tok", "from": {"id": 888}}})
    assert response.status_code == 200
    assert send.call_args.args[1]["chat_id"] == "999"
    delete.assert_called_once_with("888", [55])
    db_session.expire_all()
    assert db_session.query(TelegramActionLog).filter_by(callback_token="rem-tok").one().status == "executed"


def _template_fix_world(db_session):
    platform = Platform(name="Plat TPL", account_username="tpl@print.com", is_active=True)
    db_session.add(platform)
    db_session.flush()
    admin = User(username="admin_tpl", full_name="Admin Tpl", role="admin", password_hash=hash_password("pass"),
                 telegram_chat_id="444555", active=True, platform_id=platform.id)
    order = Order(external_order_id="DJ-TPL-1", state=OrderState.REVISION.value, product_name="Jersey",
                  platform_id=platform.id,
                  fix_template_confirm={"round": 1, "url": "https://drive.test/tpl", "note": "Vneck", "decision": None})
    db_session.add_all([admin, order])
    db_session.flush()
    db_session.add(TelegramActionLog(order_id=order.id, action_type="APPROVE_FIX", callback_token="tpl_app_token",
                                     payload={"order_id": str(order.id)}))
    db_session.commit()
    return admin, order


def _sent_texts(mock_send):
    return [call.args[1].get("text", "") for call in mock_send.call_args_list if len(call.args) > 1]


def test_accepting_a_template_fix_on_telegram_asks_the_template_question_before_the_note(client, db_session):
    _admin, order = _template_fix_world(db_session)

    with patch("app.application.telegram_service.send_telegram_request") as send:
        send.return_value = {"ok": True, "message_id": 5}
        client.post("/api/telegram/webhook", json={"callback_query": {
            "id": "c1", "data": "appfix:tpl_app_token", "from": {"id": 444555}}})
    asked = _sent_texts(send)
    assert len(asked) == 1 and "đổi template" in asked[0] and "Vneck" in asked[0]
    assert db_session.query(TelegramActionLog).filter_by(action_type="APPROVE_FIX_WRITE_NOTE").count() == 0

    agree = db_session.query(TelegramActionLog).filter_by(action_type="APPROVE_FIX_TEMPLATE_AGREE").one()
    with patch("app.application.telegram_service.send_telegram_request") as send:
        send.return_value = {"ok": True, "message_id": 6}
        client.post("/api/telegram/webhook", json={"callback_query": {
            "id": "c2", "data": f"tplagree:{agree.callback_token}", "from": {"id": 444555}}})
    assert "Ghi chú Admin" in _sent_texts(send)[0]  # now the usual note choice
    db_session.refresh(order)
    assert order.fix_template_confirm["decision"] == "agree"
    sibling = db_session.query(TelegramActionLog).filter_by(action_type="APPROVE_FIX_TEMPLATE_DISAGREE").one()
    assert sibling.status == "superseded"


def test_saying_it_is_not_a_template_fix_on_telegram_needs_a_typed_reason(client, db_session):
    _admin, order = _template_fix_world(db_session)
    with patch("app.application.telegram_service.send_telegram_request") as send:
        send.return_value = {"ok": True, "message_id": 5}
        client.post("/api/telegram/webhook", json={"callback_query": {
            "id": "c1", "data": "appfix:tpl_app_token", "from": {"id": 444555}}})
    disagree = db_session.query(TelegramActionLog).filter_by(action_type="APPROVE_FIX_TEMPLATE_DISAGREE").one()

    with patch("app.application.telegram_service.send_telegram_request") as send:
        send.return_value = {"ok": True, "message_id": 7}
        client.post("/api/telegram/webhook", json={"callback_query": {
            "id": "c2", "data": f"tpldisagree:{disagree.callback_token}", "from": {"id": 444555}}})
    assert "trả lời tin nhắn này" in _sent_texts(send)[0]
    db_session.refresh(order)
    assert order.fix_template_confirm["decision"] is None

    with patch("app.application.telegram_service.send_telegram_request") as send:
        send.return_value = {"ok": True, "message_id": 8}
        client.post("/api/telegram/webhook", json={"message": {
            "chat": {"id": 444555}, "from": {"id": 444555}, "text": "Chỉ sửa màu, không đổi temp",
            "message_id": 99, "reply_to_message": {"message_id": 7}}})
    db_session.refresh(order)
    assert order.fix_template_confirm["decision"] == "disagree"
    assert order.fix_template_confirm["decision_note"] == "Chỉ sửa màu, không đổi temp"
    assert "Ghi chú Admin" in _sent_texts(send)[0]
    assert order.fix_approved_by_admin is False  # still not released: the note choice comes next


def test_an_ordinary_fix_goes_straight_to_the_note_choice_on_telegram(client, db_session):
    _admin, order = _template_fix_world(db_session)
    order.fix_template_confirm = None
    db_session.commit()
    with patch("app.application.telegram_service.send_telegram_request") as send:
        send.return_value = {"ok": True, "message_id": 5}
        client.post("/api/telegram/webhook", json={"callback_query": {
            "id": "c1", "data": "appfix:tpl_app_token", "from": {"id": 444555}}})
    assert "Ghi chú Admin" in _sent_texts(send)[0]


def test_support_check_asks_per_mother_account_and_queues_the_one_pressed(client: TestClient, db_session):
    """Support works for every account (28/11/2026): /check counts each and has one "Có" per account."""
    first = Platform(name="Acc Mẹ: một", account_username="mot@print.com", is_active=True)
    second = Platform(name="Acc Mẹ: hai", account_username="hai@print.com", is_active=True)
    db_session.add_all([first, second])
    db_session.flush()
    support = User(username="support-multi", full_name="Support Multi", role="support",
                   password_hash=hash_password("pass"), telegram_chat_id="776655", active=True, platform_id=first.id)
    db_session.add(support)
    for platform, codes in ((first, ["DJ-M1"]), (second, ["DJ-M2", "DJ-M3"])):
        for code in codes:
            db_session.add(Order(external_order_id=code, platform_id=platform.id, state=OrderState.WAITING.value,
                                 duplicate_check_status="uncheck", work_domain="standard"))
    db_session.commit()

    with (
        patch("app.api.routes.telegram_api.get_settings",
              return_value=SimpleNamespace(support_compare_enabled=True, telegram_webhook_secret=None)),
        patch("app.api.routes.telegram_api.send_message", return_value={"message_id": 701}) as send_message,
        patch("app.api.routes.telegram_api.clear_message_keyboard"),
    ):
        client.post("/api/telegram/webhook",
                    json={"message": {"chat": {"id": 776655}, "from": {"id": 776655}, "text": "/check"}})
        prompt = next(call for call in send_message.call_args_list if "reply_markup" in call.kwargs)
        assert "Acc Mẹ: một</b>: <b>1</b>" in prompt.args[1] and "Acc Mẹ: hai</b>: <b>2</b>" in prompt.args[1]
        rows = prompt.kwargs["reply_markup"]["inline_keyboard"]
        labels = [row[0]["text"] for row in rows]
        assert "✅ Kiểm tra Acc Mẹ: hai (2)" in labels and labels[-1] == "❌ Không"
        second_yes = next(row[0]["callback_data"] for row in rows if "hai" in row[0]["text"])

        client.post("/api/telegram/webhook",
                    json={"callback_query": {"id": "cb-multi", "data": second_yes, "from": {"id": 776655}}})

    job = db_session.query(SupportCompareJob).one()
    assert job.platform_id == second.id and job.requested_count == 2  # the account pressed, not the Support's own
    statuses = {a.status for a in db_session.query(TelegramActionLog).filter(
        TelegramActionLog.action_type.in_(("SUPPORT_COMPARE_CHECK_YES", "SUPPORT_COMPARE_CHECK_NO")))}
    assert statuses == {"executed", "superseded"}  # one press closes every other button


def test_admin_alerts_reach_every_admin_and_name_the_mother_account(db_session):
    """Every Admin sat on the first account, so trangca's Fixes reached no one before 28/11/2026."""
    from app.application.telegram_service import _get_admin_chat_ids, _platform_line

    home = Platform(name="Acc Mẹ: home", account_username="home@print.com", is_active=True)
    trangca = Platform(name="Acc Mẹ: trangca", account_username="tc@print.com", is_active=True)
    db_session.add_all([home, trangca])
    db_session.flush()
    db_session.add(User(username="admin-home", full_name="A", role="admin", password_hash=hash_password("p"),
                        telegram_chat_id="445566", telegram_notifications_enabled=True, active=True, platform_id=home.id))
    db_session.commit()

    assert "445566" in _get_admin_chat_ids(db_session, trangca.id)
    assert _platform_line(db_session, trangca.id) == "🏢 <b>Acc Mẹ: trangca</b>\n"


def test_a_chat_linked_to_two_admin_accounts_gets_each_alert_once(db_session):
    """29/11: "admin" and "thuyhuong" share one Telegram chat and every alert arrived twice."""
    from app.application.telegram_service import _get_admin_chat_ids

    platform = Platform(name="Acc Mẹ: chung", account_username="chung@print.com", is_active=True)
    db_session.add(platform)
    db_session.flush()
    for username in ("admin-one", "admin-two"):
        db_session.add(User(username=username, full_name=username, role="admin", password_hash=hash_password("p"),
                            telegram_chat_id="909090", telegram_notifications_enabled=True, active=True,
                            platform_id=platform.id))
    db_session.commit()

    assert _get_admin_chat_ids(db_session, platform.id).count("909090") == 1


def test_a_photo_that_times_out_is_not_sent_again_as_text(monkeypatch):
    """29/11: Telegram took over 10 s to fetch the image; the text fallback made every new order arrive twice."""
    import httpx

    from app.application import telegram_service

    calls = []

    def fake_request(endpoint, payload, **kwargs):
        calls.append(endpoint)
        if endpoint == "sendPhoto":
            if kwargs.get("raise_timeout"):
                raise httpx.ReadTimeout("The read operation timed out")
            return None
        return {"message_id": 1}

    monkeypatch.setattr(telegram_service, "send_telegram_request", fake_request)
    assert telegram_service.send_photo("1", "https://cdn.test/a.png", caption="Đơn mới") is None
    assert calls == ["sendPhoto"]  # no text copy: the photo may still arrive

    calls.clear()
    monkeypatch.setattr(telegram_service, "send_telegram_request",
                        lambda endpoint, payload, **kw: calls.append(endpoint) or (None if endpoint == "sendPhoto" else {"message_id": 2}))
    assert telegram_service.send_photo("1", "https://cdn.test/a.png", caption="Đơn mới") == {"message_id": 2}
    assert calls == ["sendPhoto", "sendMessage"]  # refused for real: the text goes instead
