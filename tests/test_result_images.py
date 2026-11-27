"""Mockup images: required on every Designer submission, pushed to Printerval's Design column once,
before the Review status (Printerval refuses Review without one since 19/10)."""

from __future__ import annotations

import struct
import uuid
import zlib
from datetime import UTC, datetime, timedelta

import pytest

from app.adapters.db.models import (
    Assignment,
    DeadLetter,
    Order,
    Platform,
    ResultImage,
    User,
    WorkflowEvent,
)
from app.application import fix_template_confirm as tpl
from app.application import result_images
from app.application.auth import create_session_token
from app.domain.models import OrderState
from app.workers import assignment_sync_tasks as tasks


def _png(width: int, height: int) -> bytes:
    def chunk(kind: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))

    header = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", header) + chunk(b"IDAT", zlib.compress(b"\x00")) + chunk(b"IEND", b"")


def _jpeg(width: int, height: int) -> bytes:
    app0 = b"\xff\xe0" + struct.pack(">H", 16) + b"JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00"
    sof0 = b"\xff\xc0" + struct.pack(">HBHHB", 11, 8, height, width, 1) + b"\x01\x11\x00"
    return b"\xff\xd8" + app0 + sof0 + b"\xff\xd9"


def test_image_size_reads_png_and_jpeg_headers():
    assert result_images.image_size(_png(1200, 900)) == (1200, 900)
    assert result_images.image_size(_jpeg(640, 480)) == (640, 480)
    assert result_images.image_kind(b"GIF89a....") is None


@pytest.fixture()
def world(db_session, monkeypatch, tmp_path):
    monkeypatch.setattr(result_images, "PRIVATE_WORK_NOTE_ASSETS_DIR", tmp_path)
    monkeypatch.setattr(result_images, "RESULT_IMAGES_DIR", tmp_path / "result_images")
    platform = Platform(name="P mock", account_username="m@print.com", session_cookie="x", team_outsource="team",
                        is_active=True)
    db_session.add(platform)
    db_session.flush()

    def user(role):
        u = User(username=f"{role}-{uuid.uuid4().hex[:5]}", full_name=role, role=role, password_hash="x",
                 active=True, platform_id=platform.id)
        db_session.add(u)
        db_session.flush()
        return u

    designer, other, admin = user("designer"), user("designer"), user("admin")
    order = Order(external_order_id="DJ4170001", platform_id=platform.id, state=OrderState.IN_PROGRESS.value,
                  printerval_status="doing", duplicate_check_status="non_duplicate", work_domain="standard")
    db_session.add(order)
    db_session.flush()
    db_session.add(Assignment(order_id=order.id, designer_id=designer.id, status="approved"))
    db_session.add(Assignment(order_id=order.id, designer_id=other.id, status="cancelled"))
    db_session.commit()
    return type("W", (), {"platform": platform, "designer": designer, "other": other, "admin": admin,
                          "order": order, "session": db_session})


def _h(user):
    return {"Authorization": f"Bearer {create_session_token(str(user.id), user.role)}"}


def _upload(client, world, user, *files):
    return client.post(f"/api/orders/{world.order.id}/result-images", headers=_h(user),
                       files=[("images", (name, content, "image/png")) for name, content in files])


def test_a_designer_stages_up_to_three_png_or_jpeg_mockups(client, world):
    first = _upload(client, world, world.designer, ("a.png", _png(1200, 1200)), ("b.jpg", _jpeg(800, 600)))
    assert first.status_code == 201
    staged = first.json()["staged"]
    assert [(i["filename"], i["width"], i["height"]) for i in staged] == [("a.png", 1200, 1200), ("b.jpg", 800, 600)]

    too_many = _upload(client, world, world.designer, ("c.png", _png(10, 10)), ("d.png", _png(10, 10)))
    assert too_many.status_code == 422 and "Tối đa 3" in too_many.json()["detail"]
    not_an_image = _upload(client, world, world.designer, ("x.gif", b"GIF89a-not-allowed"))
    assert not_an_image.status_code == 422

    removed = client.delete(f"/api/orders/{world.order.id}/result-images/{staged[0]['id']}", headers=_h(world.designer))
    assert [i["filename"] for i in removed.json()["staged"]] == ["b.jpg"]


def test_a_staged_mockup_is_private_to_its_uploader_until_submitted(client, world):
    [image] = _upload(client, world, world.designer, ("a.png", _png(10, 10))).json()["staged"]
    url = image["url"]
    assert client.get(url, headers=_h(world.designer)).status_code == 200
    assert client.get(url, headers=_h(world.admin)).status_code == 404  # not submitted yet
    stranger = User(username=f"d-{uuid.uuid4().hex[:5]}", full_name="S", role="designer", password_hash="x",
                    active=True, platform_id=world.platform.id)
    world.session.add(stranger)
    world.session.commit()
    assert client.get(url, headers=_h(stranger)).status_code == 404  # not their order at all


def test_submitting_without_a_mockup_is_refused_and_with_one_it_is_attached(client, world, monkeypatch):
    monkeypatch.setattr(tasks.sync_order_review_to_printerval_task, "delay", lambda *_a, **_k: None)
    url = f"/api/orders/{world.order.id}/state"
    refused = client.patch(url, headers=_h(world.designer), json={"state": "Review", "drive_url": "https://x.test/d"})
    assert refused.status_code == 422 and "ảnh mockup" in refused.json()["detail"]
    world.session.refresh(world.order)
    assert world.order.state == OrderState.IN_PROGRESS.value

    [image] = _upload(client, world, world.designer, ("a.png", _png(10, 10))).json()["staged"]
    ok = client.patch(url, headers=_h(world.designer),
                      json={"state": "Review", "drive_url": "https://x.test/d", "image_ids": [image["id"]]})
    assert ok.status_code == 200
    listed = client.get(f"/api/orders/{world.order.id}/result-images", headers=_h(world.admin)).json()
    assert [i["id"] for i in listed["submitted"]] == [image["id"]] and listed["staged"] == []
    assert client.get(image["url"], headers=_h(world.admin)).status_code == 200  # submitted: Admin sees it
    assert listed["submitted"][0]["pushed"] is False
    mine = client.get(f"/api/orders/{world.order.id}/result-images", headers=_h(world.designer)).json()
    assert mine["submitted"][0]["pushed"] is None  # Designers are never told about the web mẹ
    assert "printerval" not in str(mine).lower()
    assert "printerval" not in refused.json()["detail"].lower()


def test_an_admin_submitting_for_the_designer_must_attach_mockups_too(client, world, monkeypatch):
    monkeypatch.setattr(tasks.sync_order_review_to_printerval_task, "delay", lambda *_a, **_k: None)
    url = f"/api/orders/{world.order.id}/state"
    refused = client.patch(url, headers=_h(world.admin), json={"state": "Review", "drive_url": "https://x.test/d"})
    assert refused.status_code == 422 and "ảnh mockup" in refused.json()["detail"]
    world.session.refresh(world.order)
    assert world.order.state == OrderState.IN_PROGRESS.value

    [image] = _upload(client, world, world.admin, ("admin.png", _png(10, 10))).json()["staged"]
    ok = client.patch(url, headers=_h(world.admin),
                      json={"state": "Review", "drive_url": "https://x.test/d", "image_ids": [image["id"]]})
    assert ok.status_code == 200
    listed = client.get(f"/api/orders/{world.order.id}/result-images", headers=_h(world.admin)).json()
    assert [i["id"] for i in listed["submitted"]] == [image["id"]]  # pushed with the Review like a Designer's


def test_another_users_staged_image_cannot_be_submitted(client, world, monkeypatch):
    monkeypatch.setattr(tasks.sync_order_review_to_printerval_task, "delay", lambda *_a, **_k: None)
    foreign = ResultImage(order_id=world.order.id, uploaded_by_id=world.admin.id, storage_key="result_images/f.png",
                          original_filename="f.png", content_type="image/png", byte_size=1, sha256="0" * 64)
    world.session.add(foreign)
    world.session.commit()
    response = client.patch(f"/api/orders/{world.order.id}/state", headers=_h(world.designer),
                            json={"state": "Review", "image_ids": [str(foreign.id)]})
    assert response.status_code == 422


# ----------------------------------------------------------------------------- pushing to Printerval


class _KeepOpen:
    def __init__(self, session):
        self._session = session

    def __getattr__(self, name):
        return getattr(self._session, name)

    def close(self):
        pass


class FakePrinterval:
    def __init__(self, *, row=None, status_ok=True, refusal_body=None):
        self.row = row if row is not None else {"id": 4170001, "local_code": "us", "product": {"name": "Jersey"},
                                                 "product_id": 77, "designs": [], "is_custom_design": 0,
                                                 "is_on_demand": 0}
        self.status_ok = status_ok
        self.last_status_error = ""
        self.last_status_refusal = refusal_body or {}
        self.calls: list[tuple] = []

    def __call__(self, **_kwargs):
        return self

    def __enter__(self):
        return self

    def __exit__(self, *_):
        return None

    def login(self):
        pass

    def find_order(self, code, statuses=()):
        self.calls.append(("find", statuses))
        return self.row

    def update_order_note_outsource(self, row_id, note):
        self.calls.append(("note", note))
        return True

    def upload_design_file(self, filename, content, content_type):
        self.calls.append(("upload", filename, len(content), content_type))
        return f"https://asset.prtvstatic.com/{filename}"

    def store_design_images(self, job, urls, *, resolution, is_primary):
        self.calls.append(("store", urls, resolution, is_primary))
        return [{"id": 900 + len(self.calls)}]

    def fetch_chat_messages(self, job_id, after_id=0):
        self.calls.append(("chat", job_id))
        return {"messages": [], "chat": {}}

    def update_order_status(self, row_id, status, locale, extra=None):
        self.calls.append(("status", status, locale, extra))
        return self.status_ok or status == "doing"  # refusals under test are about leaving for Review


def _staged_and_attached(world, *sizes):
    files = [(f"m{i}.png", _png(w, h)) for i, (w, h) in enumerate(sizes)]
    images = result_images.stage_images(world.session, world.order, world.designer, files)
    result_images.attach_images(world.session, world.order, world.designer, [str(i.id) for i in images])
    world.order.state = OrderState.QC_PENDING.value
    world.session.commit()
    return images


def _run(world, monkeypatch, fake, retries=0, **kwargs):
    monkeypatch.setattr(tasks, "SessionLocal", lambda: _KeepOpen(world.session))
    monkeypatch.setattr(tasks, "PrintervalApiClient", fake)
    task = tasks.sync_order_review_to_printerval_task
    task.push_request(retries=retries, kwargs=kwargs)
    try:
        return task.run(str(world.order.id), "https://drive.test/x", "Review",
                        expected_state=OrderState.QC_PENDING.value, **kwargs)
    finally:
        task.pop_request()


def test_the_review_push_puts_the_mockups_in_the_design_column_first_and_only_once(world, monkeypatch):
    _staged_and_attached(world, (1200, 1200), (800, 600))
    fake = FakePrinterval()

    _run(world, monkeypatch, fake)

    kinds = [c[0] for c in fake.calls]
    assert kinds == ["find", "note", "upload", "store", "upload", "store", "status"]
    stores = [c for c in fake.calls if c[0] == "store"]
    assert stores[0][2:] == ("1200x1200", True) and stores[1][2:] == ("800x600", False)  # first is primary
    assert all(i.pushed_at and i.printerval_image_url for i in world.session.query(ResultImage).all())

    again = FakePrinterval()
    _run(world, monkeypatch, again)
    assert "upload" not in [c[0] for c in again.calls]  # already on Printerval


def test_an_image_already_uploaded_survives_a_failure_on_the_next_one(world, monkeypatch):
    _staged_and_attached(world, (10, 10), (20, 20))
    fake = FakePrinterval()
    real_store = fake.store_design_images
    count = {"n": 0}

    def store_then_fail(job, urls, **kw):
        count["n"] += 1
        if count["n"] == 2:
            raise tasks.ReviewSyncFailed("Printerval chậm", error_class="TRANSIENT_NETWORK")
        return real_store(job, urls, **kw)

    fake.store_design_images = store_then_fail
    monkeypatch.setattr(tasks.sync_order_review_to_printerval_task, "retry",
                        lambda **_k: RuntimeError("retry scheduled"))
    with pytest.raises(RuntimeError):
        _run(world, monkeypatch, fake)
    pushed = [i.pushed_at is not None for i in result_images.submitted_images(world.session, world.order)]
    assert sorted(pushed) == [False, True]
    assert "status" not in [c[0] for c in fake.calls]  # Review never sent without every mockup


def test_a_template_confirmation_request_is_not_retried_and_asks_admin(world, monkeypatch):
    template = {"round": 1, "url": "https://drive.test/temp", "note": "Đổi sang temp Vneck", "status": "pending"}
    fake = FakePrinterval(status_ok=False, refusal_body={"code": "template_confirm",
                                                          "outsource_fix_template": template})
    monkeypatch.setattr(tasks.sync_order_review_to_printerval_task, "retry",
                        lambda **_k: pytest.fail("a template question must not be retried"))
    world.order.state = OrderState.QC_PENDING.value
    world.session.commit()

    _run(world, monkeypatch, fake)

    [alert] = world.session.query(DeadLetter).all()
    assert alert.payload["kind"] == "template_confirm" and alert.payload["fix_template"] == template
    assert alert.error_class == "TEMPLATE_CONFIRM" and alert.resolved_at is None


def test_a_job_that_gives_up_because_the_order_moved_on_after_a_failure_says_so(world, monkeypatch):
    world.order.state = OrderState.REVISION.value  # moved on meanwhile
    world.session.commit()

    _run(world, monkeypatch, FakePrinterval())  # first attempt: nothing failed before, stay quiet
    assert world.session.query(DeadLetter).count() == 0

    _run(world, monkeypatch, FakePrinterval(), retries=1, last_error="HTTP 422: thiếu ảnh")
    [alert] = world.session.query(DeadLetter).all()
    assert "HTTP 422: thiếu ảnh" in alert.payload["error"]


# ----------------------------------------------------------------------------- Admin answers the template question


def _template_alert(world):
    from app.application.printerval_alerts import record_write_failure

    record_write_failure(world.session, world.order, action="đổi trạng thái sang Review", error="cần xác nhận",
                         manual="xác nhận", error_class="TEMPLATE_CONFIRM",
                         extra={"kind": "template_confirm", "target_status": "Review",
                                "fix_template": {"round": 1, "url": "https://drive.test/t", "note": "Vneck"}})
    return world.session.query(DeadLetter).one()


def test_admin_answers_the_template_question_and_the_order_goes_to_review_again(client, world, monkeypatch):
    queued = []
    monkeypatch.setattr(tasks.sync_order_review_to_printerval_task, "delay",
                        lambda *a, **k: queued.append((a, k)))
    world.order.state = OrderState.REVISION.value
    world.session.commit()
    alert = _template_alert(world)

    detail = client.get(f"/api/orders/{world.order.id}", headers=_h(world.admin)).json()["order"]
    assert detail["fix_template_confirm"]["note"] == "Vneck"

    url = f"/api/orders/{world.order.id}/printerval-template-confirm"
    no_reason = client.post(url, headers=_h(world.admin), json={"decision": "disagree", "request_id": "r0"})
    assert no_reason.status_code == 409
    assert client.post(url, headers=_h(world.designer), json={"decision": "agree", "request_id": "r1"}).status_code == 403

    ok = client.post(url, headers=_h(world.admin), json={"decision": "disagree", "note": "Không đổi temp", "request_id": "r2"})
    assert ok.status_code == 200
    world.session.refresh(world.order)
    assert world.order.state == OrderState.QC_PENDING.value
    [(args, kwargs)] = queued
    assert kwargs["template_confirm"] == {"template_confirm": "disagree", "template_confirm_note": "Không đổi temp"}
    assert kwargs["alert_id"] == str(alert.id)
    event = world.session.query(WorkflowEvent).filter_by(order_id=world.order.id).one()
    assert event.evidence["action"] == "CONFIRM_FIX_TEMPLATE" and event.actor_id == world.admin.id


def test_the_answered_push_carries_the_confirmation_and_closes_the_request(world, monkeypatch):
    alert = _template_alert(world)
    world.order.state = OrderState.QC_PENDING.value
    world.session.commit()
    fake = FakePrinterval()

    _run(world, monkeypatch, fake, template_confirm={"template_confirm": "agree"}, alert_id=str(alert.id))

    assert [c for c in fake.calls if c[0] == "status"] == [("status", "review", "us", {"template_confirm": "agree", "fix_done_ui": 1})]
    world.session.refresh(alert)
    assert alert.resolved_at is not None


def test_leaving_fix_reads_the_chat_first_so_printerval_counts_it_read(world, monkeypatch):
    _staged_and_attached(world, (10, 10))
    world.order.printerval_status = "fix"
    world.session.commit()
    fake = FakePrinterval()

    _run(world, monkeypatch, fake)

    # Read the chat (so Printerval lets it leave Fix), move it to Doing (uploads are taken only there:
    # DJ4363063, 27/11), then the mockups, then Review.
    steps = [c[0] if c[0] != "status" else f"status:{c[1]}" for c in fake.calls]
    assert steps[steps.index("chat"):] == ["chat", "status:doing", "upload", "store", "status:review"]


# ----------------------------------------------------------------------------- up-front template question

PENDING = {"round": 1, "url": "https://drive.test/tpl", "note": "Vneck", "at": "2026-10-20 14:09:52", "status": "pending"}


def _fix_row(**asked):
    return {"id": 4170001, "local_code": "us", "product": {"name": "Jersey"}, "product_id": 77, "designs": [],
            "is_custom_design": 0, "is_on_demand": 0, "outsource_fix_template": {**PENDING, **asked} if asked is not None else None}


def _fix_order(world):
    world.order.state = OrderState.REVISION.value
    world.order.printerval_status = "fix"
    world.session.commit()


def test_the_template_question_is_stored_kept_per_round_and_cleared_when_printerval_stops_asking(world):
    _fix_order(world)
    ask = lambda row: tpl.refresh_fix_template(world.session, world.order, client_factory=lambda _p: FakePrinterval(row=row), force=True)  # noqa: E731

    stored = ask(_fix_row())
    assert (stored["round"], stored["url"], stored["note"], stored["decision"]) == (1, "https://drive.test/tpl", "Vneck", None)

    tpl.record_template_answer(world.session, world.order, world.admin, "agree", None, source="web")
    assert ask(_fix_row())["decision"] == "agree"  # same round: the answer stands
    assert ask(_fix_row(round=2))["decision"] is None  # a new round is a new question

    assert ask(_fix_row(status="agreed")) is None  # someone answered on Printerval itself
    assert world.order.fix_template_confirm is None
    assert ask({**_fix_row(), "outsource_fix_template": None}) is None  # an ordinary Fix asks nothing


def test_an_unreadable_printerval_keeps_what_was_stored(world):
    _fix_order(world)
    tpl.refresh_fix_template(world.session, world.order, client_factory=lambda _p: FakePrinterval(row=_fix_row()), force=True)

    class Down:
        def __call__(self, _p):
            raise RuntimeError("Printerval is slow")

    assert tpl.refresh_fix_template(world.session, world.order, client_factory=Down(), force=True)["round"] == 1


def test_the_answer_needs_an_open_question_and_a_reason_when_not_a_template_fix(world):
    _fix_order(world)
    with pytest.raises(tpl.TemplateConfirmError):
        tpl.record_template_answer(world.session, world.order, world.admin, "agree", None, source="web")  # nothing asked
    tpl.refresh_fix_template(world.session, world.order, client_factory=lambda _p: FakePrinterval(row=_fix_row()), force=True)
    with pytest.raises(tpl.TemplateConfirmError):
        tpl.record_template_answer(world.session, world.order, world.admin, "disagree", "  ", source="web")
    answered = tpl.record_template_answer(world.session, world.order, world.admin, "disagree", "Chỉ sửa màu", source="web")
    assert answered["decision_note"] == "Chỉ sửa màu" and answered["decided_by"] == "admin"
    event = world.session.query(WorkflowEvent).filter_by(order_id=world.order.id).one()
    assert event.evidence["action"] == "ANSWER_FIX_TEMPLATE" and event.evidence["decision"] == "disagree"


def _ask_and_answer(world, decision="agree", note=None):
    _fix_order(world)
    tpl.refresh_fix_template(world.session, world.order, client_factory=lambda _p: FakePrinterval(row=_fix_row()), force=True)
    tpl.record_template_answer(world.session, world.order, world.admin, decision, note, source="web")
    world.session.commit()


def test_accepting_a_template_fix_needs_the_answer_and_stores_it(client, world, monkeypatch):
    _fix_order(world)
    tpl.refresh_fix_template(world.session, world.order, client_factory=lambda _p: FakePrinterval(row=_fix_row()), force=True)
    world.session.commit()
    headers = _h(world.admin)
    url = f"/api/orders/{world.order.id}/approve-fix"

    assert client.get(f"/api/orders/{world.order.id}/fix-template", headers=headers).json()["request"]["note"] == "Vneck"
    refused = client.post(url, json={"designer_note": "Sửa lại"}, headers=headers)
    assert refused.status_code == 422 and "đổi template" in refused.json()["detail"]
    no_reason = client.post(url, json={"designer_note": "Sửa lại", "template_confirm": "disagree"}, headers=headers)
    assert no_reason.status_code == 422

    ok = client.post(url, json={"designer_note": "Sửa lại", "template_confirm": "disagree",
                                "template_confirm_note": "Chỉ đổi màu"}, headers=headers)

    assert ok.status_code == 200
    world.session.refresh(world.order)
    stored = world.order.fix_template_confirm
    assert (stored["decision"], stored["decision_note"]) == ("disagree", "Chỉ đổi màu")
    assert world.order.designer_note == "Sửa lại"


def test_an_ordinary_fix_is_accepted_without_any_template_answer(client, world):
    _fix_order(world)
    response = client.post(f"/api/orders/{world.order.id}/approve-fix", json={"designer_note": "Sửa lại"},
                           headers=_h(world.admin))
    assert response.status_code == 200


def test_the_review_push_carries_the_stored_answer_and_closes_the_question(world, monkeypatch):
    _ask_and_answer(world, "disagree", "Chỉ đổi màu")
    _staged_and_attached(world, (10, 10))
    fake = FakePrinterval(row=_fix_row())

    _run(world, monkeypatch, fake)

    assert [c[3] for c in fake.calls if c[:2] == ("status", "review")] == [
        {"template_confirm": "disagree", "template_confirm_note": "Chỉ đổi màu", "fix_done_ui": 1}
    ]
    assert world.order.fix_template_confirm["sent_at"]
    assert tpl.open_request(world.order) is None


def test_an_answer_for_an_older_round_is_not_sent_for_a_newer_question(world, monkeypatch):
    _ask_and_answer(world, "agree")
    _staged_and_attached(world, (10, 10))
    fake = FakePrinterval(row=_fix_row(round=2))  # QC opened a second template question meanwhile

    _run(world, monkeypatch, fake)

    assert [c[3] for c in fake.calls if c[:2] == ("status", "review")] == [{"fix_done_ui": 1}]  # no stale answer
    assert tpl.open_request(world.order)["decision"] == "agree"  # still open, not marked sent


def test_a_fix_resubmitted_through_the_state_route_sends_a_new_link_and_keeps_the_old_one_when_blank(
    client, world, monkeypatch
):
    pushed = []
    monkeypatch.setattr(tasks.sync_order_review_to_printerval_task, "delay", lambda *a, **_k: pushed.append(a[1]))
    world.order.fix_return_count = 1
    world.order.note_outsource = "https://drive.test/old"
    world.session.commit()
    url = f"/api/orders/{world.order.id}/state"

    def submit(link):
        [image] = _upload(client, world, world.designer, ("a.png", _png(10, 10))).json()["staged"]
        body = {"state": "Review", "image_ids": [image["id"]], **({"drive_url": link} if link else {})}
        assert client.patch(url, headers=_h(world.designer), json=body).status_code == 200
        world.order.state = OrderState.IN_PROGRESS.value
        world.session.commit()

    submit(None)
    assert pushed[-1] is None and world.order.note_outsource == "https://drive.test/old"
    submit("https://drive.test/new")
    world.session.refresh(world.order)
    assert pushed[-1] == "https://drive.test/new" and world.order.note_outsource == "https://drive.test/new"


def test_the_jobs_templates_reach_admin_and_the_assigned_designer_with_images_through_the_proxy(client, world):
    world.order.job_templates = [{"url": "https://drive.google.com/drive/folders/aaa", "note": "TEMP + MOCKUP",
                                  "image_url": "https://assets.printerval.com/2026/09/t1.jpg"}]
    world.session.commit()
    stranger = User(username=f"d-{uuid.uuid4().hex[:5]}", full_name="S", role="designer", password_hash="x",
                    active=True, platform_id=world.platform.id)
    world.session.add(stranger)
    world.session.commit()

    for user in (world.admin, world.designer):
        body = client.get(f"/api/orders/{world.order.id}", headers=_h(user)).json()
        [template] = body["order"]["job_templates"]
        assert template["url"] == "https://drive.google.com/drive/folders/aaa" and template["note"] == "TEMP + MOCKUP"
        assert template["image_url"].startswith("/api/assets/proxy?u=")  # never a Printerval host
    assert client.get(f"/api/orders/{world.order.id}", headers=_h(stranger)).status_code in (403, 404)


# ----------------------------------------------------------------------------- "Đã sửa gì" (Printerval, 29/10)

def test_the_fix_done_note_follows_printervals_rule():
    from app.application.fix_done_note import note_error

    assert note_error("") and note_error("   ") and note_error("sửa màu")  # empty, blank, under 10 characters
    assert note_error("a    b    c") is not None  # whitespace runs count as one: "a b c" is 5
    assert note_error("Sửa lại font tên ở mặt trước") is None
    assert note_error("https://prnt.sc/abc") is None  # a link is enough
    assert note_error("x" * 1001) and note_error("x" * 1000) is None
    assert "printerval" not in (note_error("") or "").lower()  # Designers read these messages


def _fix_round(world):
    world.order.state = OrderState.IN_PROGRESS.value
    world.order.printerval_status = "fix"
    world.order.fix_return_count = 1
    world.session.commit()


def test_resubmitting_a_fix_needs_what_was_fixed_and_the_push_sends_it(client, world, monkeypatch):
    queued = []
    monkeypatch.setattr(tasks.sync_order_review_to_printerval_task, "delay", lambda *a, **k: queued.append(a))
    _fix_round(world)
    url = f"/api/orders/{world.order.id}/state"
    [image] = _upload(client, world, world.designer, ("a.png", _png(10, 10))).json()["staged"]

    refused = client.patch(url, headers=_h(world.designer), json={"state": "Review", "image_ids": [image["id"]]})
    assert refused.status_code == 422 and "Đã sửa gì" in refused.json()["detail"]
    world.session.refresh(world.order)
    assert world.order.state == OrderState.IN_PROGRESS.value and not queued  # nothing moved, nothing sent

    ok = client.patch(url, headers=_h(world.designer), json={
        "state": "Review", "image_ids": [image["id"]], "fix_done_note": "Sửa lại font tên ở mặt trước"})
    assert ok.status_code == 200
    world.session.refresh(world.order)
    assert world.order.fix_done_note == "Sửa lại font tên ở mặt trước"

    fake = FakePrinterval(row={**_fix_row(), "outsource_fix_template": None})
    _run(world, monkeypatch, fake)
    assert [(c[1], c[3]) for c in fake.calls if c[0] == "status"] == [
        ("doing", {"fix_done_ui": 1}),  # to take the mockup
        ("review", {"fix_done_note": "Sửa lại font tên ở mặt trước", "fix_done_ui": 1}),
    ]
    assert world.order.printerval_status == "review" and world.order.fix_done_note is None  # sent, cleared


def test_a_first_submission_needs_no_fix_note(client, world, monkeypatch):
    monkeypatch.setattr(tasks.sync_order_review_to_printerval_task, "delay", lambda *a, **k: None)
    [image] = _upload(client, world, world.designer, ("a.png", _png(10, 10))).json()["staged"]
    ok = client.patch(f"/api/orders/{world.order.id}/state", headers=_h(world.designer),
                      json={"state": "Review", "image_ids": [image["id"]]})
    assert ok.status_code == 200


def test_printerval_still_refusing_the_note_asks_admin_and_is_not_a_new_fix(client, world, monkeypatch):
    """DJ4222498: the push was refused for want of "Đã sửa gì"; 30 minutes later the sync, still seeing
    Fix, recorded a second (fake) Fix."""
    from app.application.status_sync import _is_new_fix

    _fix_round(world)
    world.order.fix_done_note = "Sửa lại font tên ở mặt trước"
    _staged_and_attached(world, (10, 10))  # -> QC_PENDING
    fake = FakePrinterval(status_ok=False, refusal_body={
        "status": "fail", "code": "fix_done_note", "message": "Mô tả \"Đã sửa gì\" phải kèm link design"})
    fake.row = {**_fix_row(), "outsource_fix_template": None}

    _run(world, monkeypatch, fake)

    assert len([c for c in fake.calls if c[:2] == ("status", "review")]) == 1  # not retried: a person has to write it
    alert = world.session.query(DeadLetter).filter(DeadLetter.payload["order_id"].astext == str(world.order.id)).one()
    assert alert.payload["kind"] == "fix_done_note" and "kèm link design" in alert.payload["error"]
    world.order.status_changed_at = datetime.now(UTC) - timedelta(hours=2)  # well past the 30-minute grace
    world.session.commit()
    assert _is_new_fix(world.order, world.platform) is False  # waiting for the note, not a new Fix

    detail = client.get(f"/api/orders/{world.order.id}", headers=_h(world.admin)).json()["order"]
    assert "kèm link design" in detail["fix_done_note_request"]["message"]
    queued = []
    monkeypatch.setattr(tasks.sync_order_review_to_printerval_task, "delay", lambda *a, **k: queued.append((a, k)))
    answer = client.post(f"/api/orders/{world.order.id}/printerval-fix-done-note", headers=_h(world.admin),
                         json={"note": "Sửa font, link https://drive.google.com/x", "request_id": "r1"})
    assert answer.status_code == 200
    world.session.refresh(world.order)
    assert world.order.fix_done_note == "Sửa font, link https://drive.google.com/x"
    assert queued and queued[0][1]["alert_id"] == str(alert.id)

    too_short = client.post(f"/api/orders/{world.order.id}/printerval-fix-done-note", headers=_h(world.admin),
                            json={"note": "ok", "request_id": "r2"})
    assert too_short.status_code == 422
    assert client.post(f"/api/orders/{world.order.id}/printerval-fix-done-note", headers=_h(world.designer),
                       json={"note": "Sửa font chữ mặt trước", "request_id": "r3"}).status_code == 403


def test_a_job_not_in_the_mirrored_queue_is_looked_up_everywhere_for_its_locale(world, monkeypatch):
    """DJ4342910: looked up only under a stale status, the push went out with locale "en", which
    Printerval refuses ("Cơ sở dữ liệu dành cho thị trường en không tồn tại")."""
    world.order.state = OrderState.QC_PENDING.value
    world.order.printerval_status = "fix"
    world.session.commit()
    fake = FakePrinterval(row={"id": 4170001, "local_code": "uk", "status": "doing", "designs": []})
    real_find = fake.find_order
    fake.find_order = lambda code, statuses=(): real_find(code, statuses) if not statuses else None

    _run(world, monkeypatch, fake)

    assert [c[2] for c in fake.calls if c[0] == "status"] == ["uk"]


def test_printervals_buyer_note_question_waits_for_the_admin_then_goes_with_the_answer(client, world, monkeypatch):
    """Since 18/11 Printerval refuses Review on an order with a buyer's note until someone says whether the
    design follows it (DJ4373192 and six more)."""
    from app.application.status_sync import _is_new_fix

    world.order.state = OrderState.QC_PENDING.value
    world.session.commit()
    fake = FakePrinterval(status_ok=False, refusal_body={
        "status": "fail", "code": "need_customer_request_answer", "job_id": 4170001,
        "delivery_note": "Name: Jude, number 7", "message": "Đơn có ghi chú riêng của khách"})
    monkeypatch.setattr(tasks.sync_order_review_to_printerval_task, "retry",
                        lambda **_k: pytest.fail("a question for a person must not be retried"))

    _run(world, monkeypatch, fake)

    alert = world.session.query(DeadLetter).filter(DeadLetter.payload["order_id"].astext == str(world.order.id)).one()
    assert alert.payload["kind"] == "customer_request" and alert.payload["delivery_note"] == "Name: Jude, number 7"
    world.order.printerval_status = "fix"
    world.order.status_changed_at = datetime.now(UTC) - timedelta(hours=2)
    world.session.commit()
    assert _is_new_fix(world.order, world.platform) is False  # waiting for the answer, not a new Fix

    detail = client.get(f"/api/orders/{world.order.id}", headers=_h(world.admin)).json()["order"]
    assert detail["customer_request_question"]["delivery_note"] == "Name: Jude, number 7"
    designer_view = client.get(f"/api/orders/{world.order.id}", headers=_h(world.designer)).json()["order"]
    assert not designer_view.get("customer_request_question")

    url = f"/api/orders/{world.order.id}/printerval-customer-request"
    assert client.post(url, headers=_h(world.designer), json={"answer": "no", "request_id": "d"}).status_code == 403
    assert client.post(url, headers=_h(world.admin), json={"answer": "yes", "note": " ", "request_id": "r0"}).status_code == 422
    queued = []
    monkeypatch.setattr(tasks.sync_order_review_to_printerval_task, "delay", lambda *a, **k: queued.append((a, k)))
    ok = client.post(url, headers=_h(world.admin), json={"answer": "yes", "note": "In tên Jude + số 7", "request_id": "r1"})
    assert ok.status_code == 200
    answer = {"customer_request_answer": "yes", "customer_request_answer_note": "In tên Jude + số 7"}
    assert queued[0][1]["customer_request"] == answer and queued[0][1]["alert_id"] == str(alert.id)

    world.order.printerval_status = "review"
    world.session.commit()
    again = FakePrinterval()
    _run(world, monkeypatch, again, customer_request=answer, alert_id=str(alert.id))
    assert [c[3] for c in again.calls if c[0] == "status"] == [{**answer, "fix_done_ui": 1}]
    world.session.refresh(alert)
    assert alert.resolved_at is not None
