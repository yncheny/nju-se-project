import asyncio
import os
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path
from threading import Barrier, Event
from uuid import uuid4

import pytest
from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
from sqlalchemy import func, make_url, select, text, update
from sqlalchemy.orm import sessionmaker
from sqlalchemy.schema import CreateSchema, DropSchema

from shared_ledger.api.app import create_app
from shared_ledger.application import access, budgets
from shared_ledger.storage.database import make_engine
from shared_ledger.storage.models import (
    AgreementAcceptance,
    CreationReceipt,
    IdentityEvent,
    Ledger,
    LedgerEvent,
    Membership,
    MembershipEpisode,
    User,
    UserSession,
)

ROOT = Path(__file__).resolve().parents[1]
PASS = "coursetest: zebra counts paperclips"


@pytest.fixture
def database():
    url = os.environ.get("TEST_DATABASE_URL") or os.environ.get("DATABASE_URL")
    if not url:
        pytest.skip("Set TEST_DATABASE_URL or DATABASE_URL to test PostgreSQL.")
    schema = "ledger_test_" + uuid4().hex
    server = make_engine(url)
    scoped = None
    try:
        with server.begin() as conn:
            conn.execute(CreateSchema(schema))
        scoped = make_engine(
            make_url(url).update_query_dict({"options": f"-csearch_path={schema}"})
        )
        with scoped.connect() as conn:
            config = Config(ROOT / "alembic.ini")
            config.attributes["connection"] = conn
            command.upgrade(config, "head")
        yield scoped
    finally:
        if scoped is not None:
            scoped.dispose()
            with server.begin() as conn:
                conn.execute(DropSchema(schema, cascade=True))
        server.dispose()


@pytest.fixture
def api(database):
    app = create_app(engine=database, receipt_key=b"x" * 32)
    with TestClient(app, base_url="http://test.local/api/v1/") as client:
        yield client


def agreements(api):
    response = api.get("auth/policies")
    assert response.status_code == 200
    policies = response.json()["data"]
    return {
        "accepted": True,
        "user_agreement_version": policies["user_agreement"]["version"],
        "privacy_policy_version": policies["privacy_policy"]["version"],
    }


def registration(api, username="Chen"):
    return {
        "username": username,
        "password": PASS,
        "password_confirmation": PASS,
        "agreements": agreements(api),
    }


def register(api, username):
    response = api.post(
        "auth/register",
        json=registration(api, username),
        headers={"Idempotency-Key": str(uuid4())},
    )
    assert response.status_code == 201, response.json()
    return response.json()["data"]


def login(api, username):
    response = api.post(
        "auth/login",
        json={"username": username, "password": PASS, "agreements": agreements(api)},
    )
    assert response.status_code == 201, response.json()
    payload = response.json()
    assert response.headers["X-Request-ID"] == payload["meta"]["request_id"]
    assert response.headers["Cache-Control"] == "no-store"
    return (
        {"Authorization": "Bearer " + payload["data"]["session_token"]},
        payload["meta"]["business_epoch"],
        response.headers["Location"],
    )


def test_nicegui_login_create_book_and_approve_expense(api, database, monkeypatch):
    import httpx
    from nicegui import run
    from nicegui.testing import user_simulation

    from shared_ledger.gui import app as gui
    from shared_ledger.gui import browser_session
    from shared_ledger.gui.client import LedgerApi

    register(api, "alice")
    # The sandbox does not expose multiprocessing semaphores, and the UI
    # does not use NiceGUI's optional CPU-bound worker pool.
    monkeypatch.setattr(run, "setup", lambda: None)
    backend = create_app(engine=database, receipt_key=b"x" * 32)
    monkeypatch.setattr(
        gui, "LedgerApi", lambda: LedgerApi(transport=httpx.ASGITransport(backend))
    )
    browser_sessions = browser_session.Sessions()
    monkeypatch.setattr(gui, "sessions", browser_sessions)
    monkeypatch.setattr(browser_session, "sessions", browser_sessions)

    async def root():
        await gui.index(gui.ui.context.client.request)

    async def interact():
        import json

        from nicegui import app

        async with user_simulation(root) as user:
            app.add_api_route(
                "/_ledger/session", browser_session.bind_browser, methods=["POST"]
            )
            app.add_api_route(
                "/_ledger/session/clear",
                browser_session.clear_browser,
                methods=["POST"],
            )
            real_js = gui.ui.run_javascript

            def browser_fetch(code, **kwargs):
                if 'fetch("/_ledger/session",' in code:

                    async def bind():
                        headers, _ = json.JSONDecoder().raw_decode(
                            code.split("headers: ", 1)[1]
                        )
                        response = await user.http_client.post(
                            "/_ledger/session", headers=headers
                        )
                        cookie = response.headers["Set-Cookie"]
                        assert "HttpOnly" in cookie and "SameSite=strict" in cookie
                        assert "Max-Age=" in cookie
                        assert (
                            await user.http_client.post(
                                "/_ledger/session", headers=headers
                            )
                        ).status_code == 403
                        return response.status_code == 204

                    return bind()
                if 'fetch("/_ledger/session/clear",' in code:
                    asyncio.create_task(
                        user.http_client.post(
                            "/_ledger/session/clear",
                            headers={"X-Ledger-Session-Clear": "1"},
                        )
                    )
                    return None
                return real_js(code, **kwargs)

            monkeypatch.setattr(gui.ui, "run_javascript", browser_fetch)
            await user.open("/")
            await user.should_see("《用户协议》")
            await user.should_see("《隐私政策》")
            user.find("《隐私政策》", kind=gui.ui.button).click()
            await user.should_see("此入口仅用于课程演示，暂无正式文本。")
            user.find("关闭", kind=gui.ui.button).click()
            user.find("用户名").type("alice")
            user.find("密码").type(PASS)
            user.find("我已阅读并同意").click()
            user.find("登录").click()
            await user.should_see("你好")
            await user.open("/")
            await user.should_see("你好")
            await user.should_see("我的账本")
            user.find(marker="create-book").click()
            await user.should_see("账本名称")
            user.find("账本名称").type("界面验收账本")
            user.find(marker="submit-book").click()
            await user.should_see("本月概览")
            user.find(marker="new-record").click()
            await user.should_see("金额（元）")
            user.find("金额（元）").type("18.00")
            user.find("预览分摊").click()
            await user.should_see("¥ 18.00")
            user.find("提交审核").click()
            await user.should_see("待审核")
            user.find("首页", kind=gui.ui.button).click()
            await user.should_see("审核收支")
            user.find("查看", kind=gui.ui.button).click()
            await user.should_see("通过审核")
            user.find("通过审核").click()
            await user.should_see("没有待处理事项。")
            user.find("我的", kind=gui.ui.button).click()
            await user.should_see("退出登录")
            user.find("退出登录", kind=gui.ui.button).click()
            await user.should_see("用户名")
            await user.open("/")
            await user.should_see("用户名")

    asyncio.run(interact())
    auth, _, _ = login(api, "alice")
    [book] = api.get("ledgers", headers=auth).json()["data"]["items"]
    [record] = api.get(f"ledgers/{book['id']}/records", headers=auth).json()["data"][
        "items"
    ]
    assert record["status"] == "APPROVED"
    assert record["amount"] == "18.00"


def write_headers(auth, epoch, key=None):
    return {**auth, "X-Business-Epoch": epoch, "Idempotency-Key": str(key or uuid4())}


def expect_error(response, status, code):
    assert response.status_code == status, response.json()
    assert response.json()["error"]["code"] == code
    assert response.headers["X-Request-ID"] == response.json()["meta"]["request_id"]
    assert response.headers["Cache-Control"] == "no-store"


def get_location(api, location, *, headers=None):
    return api.get(f"http://test.local{location}", headers=headers)


def test_register_is_idempotent_and_does_not_sign_in(api, database):
    body = registration(api)
    key = {"Idempotency-Key": str(uuid4())}
    first = api.post("auth/register", json=body, headers=key)
    assert first.status_code == 201
    assert first.headers["Location"] == "/api/v1/me"
    assert first.headers["Idempotency-Replayed"] == "false"
    result = first.json()["data"]
    assert result["username"] == "chen"
    assert result["login_required"] is True
    assert "session_token" not in first.text

    replay = api.post("auth/register", json={**body, "username": "CHEN"}, headers=key)
    assert replay.status_code == 201
    assert replay.headers["Idempotency-Replayed"] == "true"
    assert replay.json()["data"] == result
    assert replay.headers["X-Request-ID"] != first.headers["X-Request-ID"]
    changed = {**body, "password": "Another invented password for tests"}
    changed["password_confirmation"] = changed["password"]
    expect_error(
        api.post("auth/register", json=changed, headers=key),
        409,
        "IDEMPOTENCY_KEY_REUSED",
    )
    expect_error(
        api.post("auth/register", json=body, headers={"Idempotency-Key": str(uuid4())}),
        409,
        "USERNAME_UNAVAILABLE",
    )

    with database.connect() as conn:
        password_hash = conn.scalar(select(User.password_hash))
        assert password_hash.startswith("$argon2id$")
        assert PASS not in password_hash
        assert conn.scalar(select(func.count()).select_from(UserSession)) == 0
        assert conn.scalar(select(func.count()).select_from(AgreementAcceptance)) == 1
        assert conn.scalar(select(func.count()).select_from(IdentityEvent)) == 1


def test_login_issues_independent_sessions_and_logout_revokes_only_one(api, database):
    account = register(api, "alice")
    auth, _, location = login(api, "ALICE")
    other, _, other_location = login(api, "alice")
    assert location != other_location
    assert get_location(api, location, headers=auth).json()["data"]["is_current"]
    assert (
        get_location(api, location, headers=other).json()["data"]["is_current"] is False
    )
    assert api.get("me", headers=auth).json()["data"]["id"] == account["user_id"]
    assert api.get("me", headers=auth).json()["data"]["platform_role"] == "USER"

    with database.connect() as conn:
        digests = conn.scalars(select(UserSession.token_digest)).all()
        assert len(digests) == 2
        assert all(len(item) == 64 for item in digests)
        assert auth["Authorization"].removeprefix("Bearer ") not in digests

    assert api.post("auth/logout", headers=auth).json()["data"] is None
    assert api.post("auth/logout", headers=auth).status_code == 200
    expect_error(api.get("me", headers=auth), 401, "AUTH_REQUIRED")
    assert api.get("me", headers=other).status_code == 200
    assert (
        get_location(api, location, headers=other).json()["data"]["status"] == "REVOKED"
    )


def test_invalid_login_is_uniform_and_throttled(api):
    register(api, "alice")
    policies = agreements(api)
    for name in ("alice", "unregistered"):
        body = {"username": name, "password": "wrong", "agreements": policies}
        for _ in range(5):
            expect_error(api.post("auth/login", json=body), 401, "INVALID_CREDENTIALS")
        blocked = api.post("auth/login", json=body)
        expect_error(blocked, 429, "RATE_LIMITED")
        assert int(blocked.headers["Retry-After"]) >= 1


def test_idle_expiry_cannot_be_renewed_by_a_request(api, database):
    register(api, "alice")
    auth, _, expired_location = login(api, "alice")
    valid, _, _ = login(api, "alice")
    past = datetime.now(UTC) - timedelta(hours=1)
    with database.begin() as conn:
        conn.execute(
            update(UserSession)
            .where(UserSession.id == expired_location.rsplit("/", 1)[1])
            .values(created_at=past, last_active_at=past, idle_expires_at=past)
        )
    expect_error(api.get("me", headers=auth), 401, "AUTH_REQUIRED")
    expired = get_location(api, expired_location, headers=valid).json()["data"]
    assert expired["status"] == "EXPIRED"
    assert expired["last_active_at"] == past.isoformat().replace("+00:00", "Z")


def test_create_read_and_filter_ledger(api, database):
    owner = register(api, "alice")
    register(api, "bob")
    auth, epoch, _ = login(api, "alice")
    other, _, _ = login(api, "bob")
    headers = write_headers(auth, epoch)
    body = {"name": "课程%经费"}
    first = api.post("ledgers", json=body, headers=headers)
    assert first.status_code == 201, first.json()
    data = first.json()["data"]
    assert data["my_membership"]["role"] == "ADMIN"
    assert data["active_member_count"] == 1
    assert data["created_by_user_id"] == owner["user_id"]
    assert data["version"] == 1
    assert data["status"] == "OPEN"

    replay = api.post("ledgers", json={**body, "description": None}, headers=headers)
    assert replay.status_code == 201
    assert replay.headers["Idempotency-Replayed"] == "true"
    assert replay.json()["data"] == data
    expect_error(
        api.post("ledgers", json={"name": "changed"}, headers=headers),
        409,
        "IDEMPOTENCY_KEY_REUSED",
    )
    location = first.headers["Location"]
    assert get_location(api, location, headers=auth).json()["data"] == data
    expect_error(get_location(api, location, headers=other), 404, "RESOURCE_NOT_FOUND")
    expect_error(get_location(api, location), 401, "AUTH_REQUIRED")
    assert api.get("ledgers", headers=other).json()["data"]["total"] == 0

    with database.connect() as conn:
        for table in (Ledger, Membership, MembershipEpisode):
            assert conn.scalar(select(func.count()).select_from(table)) == 1
        assert sorted(conn.scalars(select(LedgerEvent.kind))) == [
            "LEDGER_CREATED",
            "MEMBER_JOINED",
        ]

    assert (
        api.post("ledgers", json=body, headers=write_headers(auth, epoch)).status_code
        == 201
    )
    assert (
        api.post(
            "ledgers", json={"name": "课程经费"}, headers=write_headers(auth, epoch)
        ).status_code
        == 201
    )
    filtered = api.get(
        "ledgers", headers=auth, params={"q": "%", "page_size": 1}
    ).json()["data"]
    assert filtered["total"] == 2
    assert len(filtered["items"]) == 1
    assert filtered["has_next"]
    after = api.get("ledgers", headers=auth, params={"page": 20}).json()["data"]
    assert after["total"] == 3
    assert after["items"] == []
    assert not after["has_next"]
    expect_error(api.get("ledgers?sort=bogus", headers=auth), 422, "VALIDATION_ERROR")


def test_ledger_creation_is_atomic_even_when_event_insert_fails(api, database):
    register(api, "alice")
    auth, epoch, _ = login(api, "alice")
    request_headers = write_headers(auth, epoch)
    body = {"name": "回滚验证"}
    with database.begin() as conn:
        conn.execute(
            text("""
            CREATE FUNCTION reject_test_event() RETURNS trigger LANGUAGE plpgsql AS $$
            BEGIN RAISE EXCEPTION 'test event unavailable'; END
            $$
        """)
        )
        conn.execute(
            text("""
            CREATE TRIGGER reject_test_event BEFORE INSERT ON ledger_events
            FOR EACH ROW EXECUTE FUNCTION reject_test_event()
        """)
        )
    failed = api.post("ledgers", json=body, headers=request_headers)
    expect_error(failed, 500, "INTERNAL_ERROR")
    assert "test event unavailable" not in failed.text

    with database.begin() as conn:
        for table in (Ledger, Membership, MembershipEpisode, LedgerEvent):
            assert conn.scalar(select(func.count()).select_from(table)) == 0
        assert (
            conn.scalar(
                select(func.count())
                .select_from(CreationReceipt)
                .where(CreationReceipt.operation == "create_ledger")
            )
            == 0
        )
        conn.execute(text("DROP TRIGGER reject_test_event ON ledger_events"))
    retried = api.post("ledgers", json=body, headers=request_headers)
    assert retried.status_code == 201
    assert retried.headers["Idempotency-Replayed"] == "false"


def test_concurrent_submissions_with_same_key_create_only_one_ledger(api, database):
    register(api, "alice")
    first, epoch, _ = login(api, "alice")
    second, _, _ = login(api, "alice")
    key = uuid4()
    body = {"name": "并发提交"}

    def submit(auth):
        return api.post("ledgers", json=body, headers=write_headers(auth, epoch, key))

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(submit, (first, second)))
    new = [
        response
        for response in results
        if response.headers.get("Idempotency-Replayed") == "false"
    ]
    assert len(new) == 1
    for response in results:
        if response.status_code == 409:
            expect_error(response, 409, "REQUEST_IN_PROGRESS")
        else:
            assert response.status_code == 201
            assert response.json()["data"] == new[0].json()["data"]
    assert submit(second).headers["Idempotency-Replayed"] == "true"
    with database.connect() as conn:
        assert conn.scalar(select(func.count()).select_from(Ledger)) == 1


def test_rejects_stale_epoch_and_malformed_body_without_leaking_inputs(api):
    register(api, "alice")
    auth, epoch, _ = login(api, "alice")
    headers = write_headers(auth, str(int(epoch) + 1))
    expect_error(
        api.post("ledgers", json={"name": "旧页面"}, headers=headers),
        409,
        "BUSINESS_EPOCH_MISMATCH",
    )
    assert api.get("ledgers", headers=auth).json()["data"]["total"] == 0
    key = {"Idempotency-Key": str(uuid4())}
    body = {**registration(api, "bob"), "some_secret": PASS}
    bad = api.post("auth/register", json=body, headers=key)
    expect_error(bad, 422, "VALIDATION_ERROR")
    assert PASS not in bad.text
    invalid_headers = {**write_headers(auth, epoch), "Content-Type": "application/json"}
    expect_error(
        api.post("ledgers", content='{"name":"a","name":"b"}', headers=invalid_headers),
        400,
        "MALFORMED_REQUEST",
    )
    expect_error(
        api.post("ledgers", content=b" " * (256 * 1024 + 1), headers=invalid_headers),
        413,
        "PAYLOAD_TOO_LARGE",
    )


def new_ledger(api, auth, epoch, name="课程账本"):
    response = api.post(
        "ledgers", json={"name": name}, headers=write_headers(auth, epoch)
    )
    assert response.status_code == 201, response.json()
    return response.json()["data"]


def invite(api, auth, epoch, ledger_id, invitee_user_id, key=None):
    return api.post(
        f"ledgers/{ledger_id}/invitations",
        json={"invitee_user_id": invitee_user_id},
        headers=write_headers(auth, epoch, key),
    )


def test_invitation_acceptance_and_confirmation(api, database):
    alice = register(api, "alice")
    bob = register(api, "bob")
    register(api, "carol")
    admin, epoch, _ = login(api, "alice")
    bob_auth, _, _ = login(api, "bob")
    ledger = new_ledger(api, admin, epoch)

    created = invite(api, admin, epoch, ledger["id"], bob["user_id"])
    assert created.status_code == 201, created.json()
    assert created.headers["Idempotency-Replayed"] == "false"
    invitation = created.json()["data"]["invitation"]
    assert created.json()["data"]["existing"] is False
    assert invitation["status"] == "PENDING_ACCEPTANCE"
    assert invitation["version"] == 1
    assert created.headers["Location"].endswith(invitation["id"])

    # Acceptance alone grants nothing until an administrator confirms.
    pending = api.get("me/invitations", headers=bob_auth).json()["data"]
    assert pending["total"] == 1
    assert pending["items"][0]["ledger_name_snapshot"] == "课程账本"
    assert pending["items"][0]["ledger_id"] == ledger["id"]
    assert "description" not in pending["items"][0]
    expect_error(
        get_location(api, created.headers["Location"], headers=bob_auth),
        404,
        "RESOURCE_NOT_FOUND",
    )
    accepted = api.post(
        f"me/invitations/{invitation['id']}/acceptances",
        json={"expected_version": 1},
        headers=write_headers(bob_auth, epoch),
    )
    assert accepted.status_code == 200, accepted.json()
    assert accepted.json()["data"]["status"] == "PENDING_CONFIRMATION"
    assert accepted.json()["data"]["join_receipt"] is None
    expect_error(
        get_location(api, created.headers["Location"], headers=bob_auth),
        404,
        "RESOURCE_NOT_FOUND",
    )

    register(api, "dave")
    carol_auth, _, _ = login(api, "carol")
    expect_error(
        api.post(
            f"me/invitations/{invitation['id']}/acceptances",
            json={"expected_version": 2},
            headers=write_headers(carol_auth, epoch),
        ),
        404,
        "RESOURCE_NOT_FOUND",
    )

    # Confirm requires the acceptance to be current.
    stale = api.post(
        f"ledgers/{ledger['id']}/invitations/{invitation['id']}/confirmations",
        json={"expected_version": 1},
        headers=write_headers(admin, epoch),
    )
    expect_error(stale, 409, "VERSION_CONFLICT")

    confirmed = api.post(
        f"ledgers/{ledger['id']}/invitations/{invitation['id']}/confirmations",
        json={"expected_version": 2},
        headers=write_headers(admin, epoch),
    )
    assert confirmed.status_code == 200, confirmed.json()
    body = confirmed.json()["data"]
    assert body["already_completed"] is False
    assert body["invitation"]["status"] == "COMPLETED"
    assert body["join_receipt"]["initial_role"] == "MEMBER"
    assert body["invitation"]["confirmed_by_user_id"] == alice["user_id"]

    # Bob is now a member, so he can read the ledger and members.
    assert api.get(f"ledgers/{ledger['id']}", headers=bob_auth).status_code == 200
    assert (
        api.get(f"ledgers/{ledger['id']}", headers=bob_auth).json()["data"][
            "active_member_count"
        ]
        == 2
    )
    members = api.get(f"ledgers/{ledger['id']}/members", headers=bob_auth).json()[
        "data"
    ]
    assert members["total"] == 2
    by_user = {item["user_id"]: item for item in members["items"]}
    assert by_user[bob["user_id"]]["role"] == "MEMBER"
    assert by_user[bob["user_id"]]["is_effective_admin"] is False
    assert by_user[alice["user_id"]]["is_effective_admin"] is True
    mine = api.get(f"ledgers/{ledger['id']}/me/membership", headers=bob_auth).json()[
        "data"
    ]
    assert mine["episode_id"] == body["join_receipt"]["episode_id"]

    # A retry of the same confirmation is a result, not a new membership.
    replay = api.post(
        f"ledgers/{ledger['id']}/invitations/{invitation['id']}/confirmations",
        json={"expected_version": 2},
        headers=write_headers(admin, epoch),
    )
    assert replay.status_code == 200
    assert replay.json()["data"]["already_completed"] is True
    assert replay.json()["data"]["join_receipt"] == body["join_receipt"]
    duplicate_accept = api.post(
        f"me/invitations/{invitation['id']}/acceptances",
        json={"expected_version": 1},
        headers=write_headers(bob_auth, epoch),
    )
    assert duplicate_accept.status_code == 200
    assert duplicate_accept.json()["data"]["status"] == "COMPLETED"

    with database.connect() as conn:
        assert conn.scalar(select(func.count()).select_from(Membership)) == 2
        assert conn.scalar(select(func.count()).select_from(MembershipEpisode)) == 2


def test_invitation_validation_and_conflicts(api):
    alice = register(api, "alice")
    bob = register(api, "bob")
    carol = register(api, "carol")
    admin, epoch, _ = login(api, "alice")
    bob_auth, _, _ = login(api, "bob")
    member_auth, _, _ = login(api, "carol")
    ledger = new_ledger(api, admin, epoch)

    expect_error(
        invite(api, admin, epoch, ledger["id"], alice["user_id"]), 409, "ALREADY_MEMBER"
    )
    expect_error(
        invite(api, admin, epoch, ledger["id"], str(uuid4())),
        422,
        "VALIDATION_ERROR",
    )
    expect_error(
        invite(api, bob_auth, epoch, ledger["id"], carol["user_id"]),
        404,
        "RESOURCE_NOT_FOUND",
    )

    first = invite(api, admin, epoch, ledger["id"], bob["user_id"], key=uuid4())
    assert first.status_code == 201
    invitation = first.json()["data"]["invitation"]
    key = uuid4()
    created = invite(api, admin, epoch, ledger["id"], bob["user_id"], key=key)
    same_key = invite(api, admin, epoch, ledger["id"], bob["user_id"], key=key)
    assert same_key.status_code == 200
    assert same_key.headers["Idempotency-Replayed"] == "true"
    assert same_key.json()["data"] == created.json()["data"]
    reused = invite(api, admin, epoch, ledger["id"], carol["user_id"], key=key)
    expect_error(reused, 409, "IDEMPOTENCY_KEY_REUSED")
    assert created.json()["data"]["existing"] is True
    assert created.json()["data"]["invitation"]["id"] == invitation["id"]

    # Admin cannot confirm before the invitee accepts.
    expect_error(
        api.post(
            f"ledgers/{ledger['id']}/invitations/{invitation['id']}/confirmations",
            json={"expected_version": 1},
            headers=write_headers(admin, epoch),
        ),
        409,
        "INVITATION_STATE_CONFLICT",
    )
    # Members and outsiders cannot read the invitation administration view.
    expect_error(
        api.get(f"ledgers/{ledger['id']}/invitations", headers=bob_auth),
        404,
        "RESOURCE_NOT_FOUND",
    )
    expect_error(
        api.get(f"ledgers/{ledger['id']}/invitations", headers=member_auth),
        404,
        "RESOURCE_NOT_FOUND",
    )
    assert (
        api.get(f"ledgers/{ledger['id']}/invitations", headers=admin).json()["data"][
            "total"
        ]
        == 1
    )
    expect_error(
        api.get(f"me/invitations/{invitation['id']}", headers=member_auth),
        404,
        "RESOURCE_NOT_FOUND",
    )

    declined = api.post(
        f"me/invitations/{invitation['id']}/declines",
        json={"expected_version": 1, "reason": "暂时不需要"},
        headers=write_headers(bob_auth, epoch),
    )
    assert declined.status_code == 200, declined.json()
    assert declined.json()["data"]["invalidated_reason"] == "INVITEE_DECLINED"
    assert declined.json()["data"]["reason"] == "暂时不需要"
    expect_error(
        api.post(
            f"me/invitations/{invitation['id']}/acceptances",
            json={"expected_version": 2},
            headers=write_headers(bob_auth, epoch),
        ),
        409,
        "INVITATION_STATE_CONFLICT",
    )
    # A new invitation is required after invalidation.
    again = invite(api, admin, epoch, ledger["id"], bob["user_id"])
    assert again.status_code == 201
    assert again.json()["data"]["invitation"]["id"] != invitation["id"]


def test_administrator_cancellation_and_rejection(api):
    register(api, "alice")
    bob = register(api, "bob")
    carol = register(api, "carol")
    admin, epoch, _ = login(api, "alice")
    bob_auth, _, _ = login(api, "bob")
    carol_auth, _, _ = login(api, "carol")
    ledger = new_ledger(api, admin, epoch)

    invitation = invite(api, admin, epoch, ledger["id"], bob["user_id"]).json()["data"][
        "invitation"
    ]
    no_reason = api.post(
        f"ledgers/{ledger['id']}/invitations/{invitation['id']}/cancellations",
        json={"expected_version": 1, "reason": "   "},
        headers=write_headers(admin, epoch),
    )
    expect_error(no_reason, 422, "VALIDATION_ERROR")
    cancelled = api.post(
        f"ledgers/{ledger['id']}/invitations/{invitation['id']}/cancellations",
        json={"expected_version": 1, "reason": "成员信息有误"},
        headers=write_headers(admin, epoch),
    )
    assert cancelled.status_code == 200, cancelled.json()
    assert cancelled.json()["data"]["invalidated_reason"] == "ADMIN_CANCELLED"
    expect_error(
        api.post(
            f"me/invitations/{invitation['id']}/acceptances",
            json={"expected_version": 2},
            headers=write_headers(bob_auth, epoch),
        ),
        409,
        "INVITATION_STATE_CONFLICT",
    )

    second = invite(api, admin, epoch, ledger["id"], carol["user_id"]).json()["data"][
        "invitation"
    ]
    api.post(
        f"me/invitations/{second['id']}/acceptances",
        json={"expected_version": 1},
        headers=write_headers(carol_auth, epoch),
    )
    rejected = api.post(
        f"ledgers/{ledger['id']}/invitations/{second['id']}/rejections",
        json={"expected_version": 2, "reason": "名单不符"},
        headers=write_headers(admin, epoch),
    )
    assert rejected.status_code == 200, rejected.json()
    assert rejected.json()["data"]["invalidated_reason"] == "ADMIN_REJECTED"
    assert (
        api.get(f"ledgers/{ledger['id']}/members", headers=admin).json()["data"][
            "total"
        ]
        == 1
    )


def test_invitee_can_withdraw_a_pending_application(api):
    register(api, "alice")
    bob = register(api, "bob")
    admin, epoch, _ = login(api, "alice")
    bob_auth, _, _ = login(api, "bob")
    ledger = new_ledger(api, admin, epoch)
    invitation = invite(api, admin, epoch, ledger["id"], bob["user_id"]).json()["data"][
        "invitation"
    ]
    api.post(
        f"me/invitations/{invitation['id']}/acceptances",
        json={"expected_version": 1},
        headers=write_headers(bob_auth, epoch),
    )
    withdrawn = api.post(
        f"me/invitations/{invitation['id']}/withdrawals",
        json={"expected_version": 2},
        headers=write_headers(bob_auth, epoch),
    )
    assert withdrawn.status_code == 200, withdrawn.json()
    assert withdrawn.json()["data"]["invalidated_reason"] == "INVITEE_WITHDREW"
    expect_error(
        api.post(
            f"ledgers/{ledger['id']}/invitations/{invitation['id']}/confirmations",
            json={"expected_version": 3},
            headers=write_headers(admin, epoch),
        ),
        409,
        "INVITATION_STATE_CONFLICT",
    )


def join_member(api, admin, epoch, ledger_id, username, user_id):
    invitation = invite(api, admin, epoch, ledger_id, user_id).json()["data"][
        "invitation"
    ]
    member, _, _ = login(api, username)
    accepted = api.post(
        f"me/invitations/{invitation['id']}/acceptances",
        json={"expected_version": 1},
        headers=write_headers(member, epoch),
    )
    assert accepted.status_code == 200, accepted.json()
    confirmed = api.post(
        f"ledgers/{ledger_id}/invitations/{invitation['id']}/confirmations",
        json={"expected_version": 2},
        headers=write_headers(admin, epoch),
    )
    assert confirmed.status_code == 200, confirmed.json()
    return member


def my_membership(api, auth, ledger_id):
    response = api.get(f"ledgers/{ledger_id}/me/membership", headers=auth)
    assert response.status_code == 200, response.json()
    return response.json()["data"]


def pending(api, auth, **filters):
    response = api.get("me/pending-actions", headers=auth, params=filters)
    assert response.status_code == 200, response.json()
    return response.json()["data"]


def test_pending_invitations_use_current_scope_and_minimal_snapshot(api):
    register(api, "alice")
    bob = register(api, "bob")
    admin, epoch, _ = login(api, "alice")
    bob_auth, _, _ = login(api, "bob")
    ledger_id = new_ledger(api, admin, epoch, "邀请时的名称")["id"]
    another_id = new_ledger(api, admin, epoch, "另一本账本")["id"]
    invitation = invite(api, admin, epoch, ledger_id, bob["user_id"]).json()["data"][
        "invitation"
    ]
    invite(api, admin, epoch, another_id, bob["user_id"])
    renamed = api.patch(
        f"ledgers/{ledger_id}",
        json={"expected_version": 1, "name": "不公开的当前名称"},
        headers=write_headers(admin, epoch),
    )
    assert renamed.status_code == 200
    first_page = pending(api, bob_auth, page_size=1, sort="created_at,key")
    assert first_page["total"] == 2 and first_page["has_next"]
    [item] = first_page["items"]
    assert item["type"] == "INVITATION_ACCEPT"
    assert item["summary"] == {"label": "邀请时的名称"}
    assert item["target_uri"] == f"/api/v1/me/invitations/{invitation['id']}"
    assert pending(api, bob_auth, page=3, page_size=1)["total"] == 2
    assert pending(api, bob_auth, ledger_id=str(uuid4()))["items"] == []
    summary = api.get(
        "me/pending-actions/summary",
        headers=bob_auth,
        params={"ledger_id": ledger_id, "type": "INVITATION_ACCEPT"},
    ).json()["data"]
    assert len(summary["counts"]) == 7
    assert summary["total"] == summary["counts"]["INVITATION_ACCEPT"] == 1
    assert sum(summary["counts"].values()) == 1
    assert api.get(f"ledgers/{ledger_id}", headers=bob_auth).status_code == 404
    assert (
        api.post(
            f"me/invitations/{invitation['id']}/acceptances",
            json={"expected_version": 1},
            headers=write_headers(bob_auth, epoch),
        ).status_code
        == 200
    )
    assert pending(api, bob_auth, ledger_id=ledger_id)["total"] == 0
    [review] = pending(api, admin, ledger_id=ledger_id)["items"]
    assert review["type"] == "INVITATION_REVIEW" and review["version"] == 2
    assert (
        api.post(
            f"ledgers/{ledger_id}/closures",
            json={"expected_version": 2},
            headers=write_headers(admin, epoch),
        ).status_code
        == 200
    )
    assert pending(api, admin, ledger_id=ledger_id)["total"] == 0
    expect_error(
        api.get("me/pending-actions?sort=ledger_id", headers=admin),
        422,
        "VALIDATION_ERROR",
    )
    expect_error(
        api.get("me/pending-actions/summary?page=1", headers=admin),
        422,
        "VALIDATION_ERROR",
    )


def set_member_role(api, auth, epoch, ledger_id, member, role):
    return api.patch(
        f"ledgers/{ledger_id}/members/{member['id']}/role",
        json={"expected_version": member["version"], "role": role},
        headers=write_headers(auth, epoch),
    )


def leave_ledger(api, auth, epoch, ledger_id, member):
    return api.post(
        f"ledgers/{ledger_id}/me/membership/exits",
        json={
            "expected_version": member["version"],
            "expected_episode_id": member["episode_id"],
        },
        headers=write_headers(auth, epoch),
    )


def run_concurrently(first, second):
    start = Barrier(2, timeout=5)

    def run(action):
        start.wait()
        return action()

    with ThreadPoolExecutor(max_workers=2) as pool:
        left = pool.submit(run, first)
        right = pool.submit(run, second)
        return left.result(timeout=10), right.result(timeout=10)


def test_concurrent_admin_exits_leave_one_effective_admin(api):
    register(api, "alice")
    bob = register(api, "bob")
    admin, epoch, _ = login(api, "alice")
    ledger_id = new_ledger(api, admin, epoch)["id"]
    bob_auth = join_member(api, admin, epoch, ledger_id, "bob", bob["user_id"])
    bob_regular = my_membership(api, bob_auth, ledger_id)
    promoted = set_member_role(api, admin, epoch, ledger_id, bob_regular, "ADMIN")
    assert promoted.status_code == 200, promoted.json()
    bob_member = promoted.json()["data"]
    admin_member = my_membership(api, admin, ledger_id)
    replies = run_concurrently(
        lambda: leave_ledger(api, admin, epoch, ledger_id, admin_member),
        lambda: leave_ledger(api, bob_auth, epoch, ledger_id, bob_member),
    )
    assert sorted(reply.status_code for reply in replies) == [200, 409]
    remaining = admin if replies[0].status_code == 409 else bob_auth
    expect_error(
        next(reply for reply in replies if reply.status_code == 409),
        409,
        "LAST_EFFECTIVE_ADMIN",
    )
    members = api.get(f"ledgers/{ledger_id}/members", headers=remaining).json()["data"]
    assert members["total"] == 1
    assert members["items"][0]["is_effective_admin"]


def test_concurrent_exit_and_new_obligation_cannot_both_succeed(api):
    alice = register(api, "alice")
    bob = register(api, "bob")
    admin, epoch, _ = login(api, "alice")
    ledger_id = new_ledger(api, admin, epoch)["id"]
    bob_auth = join_member(api, admin, epoch, ledger_id, "bob", bob["user_id"])
    bob_member = my_membership(api, bob_auth, ledger_id)
    exit_response, record_response = run_concurrently(
        lambda: leave_ledger(api, bob_auth, epoch, ledger_id, bob_member),
        lambda: submit_expense(
            api,
            admin,
            epoch,
            ledger_id,
            split=equal_split(alice["user_id"], bob["user_id"]),
        ),
    )
    if exit_response.status_code == 200:
        assert record_response.status_code == 422, record_response.json()
    else:
        expect_error(exit_response, 409, "MEMBER_EXIT_BLOCKED")
        assert record_response.status_code == 201, record_response.json()


def test_concurrent_closure_and_generation_cannot_hide_source_debt(api):
    alice = register(api, "alice")
    bob = register(api, "bob")
    admin, epoch, _ = login(api, "alice")
    other_session, _, _ = login(api, "alice")
    ledger_id = new_ledger(api, admin, epoch)["id"]
    bob_auth = join_member(api, admin, epoch, ledger_id, "bob", bob["user_id"])
    root = approved_expense(
        api,
        admin,
        epoch,
        ledger_id,
        amount="100.00",
        occurred="2026-11-20T12:00:00+08:00",
        split=equal_split(alice["user_id"], bob["user_id"]),
    )
    base = f"ledgers/{ledger_id}"
    precheck = api.get(f"{base}/closure-check", headers=admin).json()["data"]
    assert precheck["blockers"] == [{"code": "UNSETTLED_SOURCE_BALANCE", "count": 1}]
    bob_member = my_membership(api, bob_auth, ledger_id)
    expect_error(
        leave_ledger(api, bob_auth, epoch, ledger_id, bob_member),
        409,
        "MEMBER_EXIT_BLOCKED",
    )
    close, generate = run_concurrently(
        lambda: api.post(
            f"{base}/closures",
            json={"expected_version": 1},
            headers=write_headers(admin, epoch),
        ),
        lambda: generate_settlements(
            api,
            other_session,
            epoch,
            ledger_id,
            root["id"],
            root_version=root["version"],
            adjustment_version=1,
            settlement_version=0,
        ),
    )
    expect_error(close, 409, "LEDGER_CLOSE_BLOCKED")
    assert generate.status_code == 201, generate.json()
    [settlement] = generate.json()["data"]["settlements"]
    path = f"{base}/settlements/{settlement['id']}"
    paid = api.post(
        f"{path}/payment-marks",
        json={"expected_version": settlement["version"]},
        headers=write_headers(bob_auth, epoch),
    )
    assert paid.status_code == 200, paid.json()
    confirmed = api.post(
        f"{path}/receipt-confirmations",
        json={
            "expected_version": paid.json()["data"]["version"],
            "expected_payment_round": 1,
        },
        headers=write_headers(admin, epoch),
    )
    assert confirmed.status_code == 200, confirmed.json()
    departed = leave_ledger(api, bob_auth, epoch, ledger_id, bob_member)
    assert departed.status_code == 200, departed.json()
    expect_error(
        correct(
            api,
            admin,
            epoch,
            ledger_id,
            root["id"],
            target="120.00",
            root_version=root["version"],
            adjustment_version=1,
        ),
        409,
        "CORRECTION_PARTICIPANT_UNAVAILABLE",
    )
    assert (
        api.post(
            f"{base}/closures",
            json={"expected_version": 1},
            headers=write_headers(admin, epoch),
        ).status_code
        == 200
    )


def test_close_rechecks_pending_work_and_invalidates_unfinished_invitations(
    api, database
):
    alice = register(api, "alice")
    bob = register(api, "bob")
    carol = register(api, "carol")
    dave = register(api, "dave")
    admin, epoch, _ = login(api, "alice")
    ledger_id = new_ledger(api, admin, epoch)["id"]
    base = f"ledgers/{ledger_id}"
    bob_auth = join_member(api, admin, epoch, ledger_id, "bob", bob["user_id"])
    carol_auth, _, _ = login(api, "carol")
    invite_ids = [
        invite(api, admin, epoch, ledger_id, user["user_id"]).json()["data"][
            "invitation"
        ]["id"]
        for user in (carol, dave)
    ]
    accepted = api.post(
        f"me/invitations/{invite_ids[0]}/acceptances",
        json={"expected_version": 1},
        headers=write_headers(carol_auth, epoch),
    )
    assert accepted.status_code == 200, accepted.json()
    expect_error(api.get(f"{base}/closure-check", headers=bob_auth), 403, "FORBIDDEN")
    renamed = api.patch(
        base,
        json={"name": "已归档账本", "expected_version": 1, "description": None},
        headers=write_headers(admin, epoch),
    )
    assert renamed.status_code == 200, renamed.json()
    assert renamed.json()["data"]["version"] == 2
    unchanged = api.patch(
        base,
        json={"name": "已归档账本", "expected_version": 2},
        headers=write_headers(admin, epoch),
    )
    assert unchanged.json()["data"]["version"] == 2
    precheck = api.get(f"{base}/closure-check", headers=admin).json()["data"]
    assert precheck["can_close"] and precheck["ledger_version"] == 2
    record = submit_expense(
        api,
        admin,
        epoch,
        ledger_id,
        split=equal_split(alice["user_id"]),
    ).json()["data"]

    def close():
        return api.post(
            f"{base}/closures",
            json={"expected_version": 2},
            headers=write_headers(admin, epoch),
        )

    blocked = close()
    expect_error(blocked, 409, "LEDGER_CLOSE_BLOCKED")
    assert {
        "field": "blockers",
        "reason": "PENDING_REVIEW",
        "count": 1,
    } in blocked.json()["error"]["details"]
    assert (
        approve(
            api, admin, epoch, ledger_id, record["id"], version=1, content_version=1
        ).status_code
        == 200
    )
    closed = close()
    assert closed.status_code == 200, closed.json()
    assert closed.json()["data"]["status"] == "CLOSED"
    assert api.get(base, headers=bob_auth).json()["data"]["name"] == "已归档账本"
    assert (
        api.get(f"{base}/records/{record['id']}", headers=bob_auth).status_code == 200
    )
    expect_error(close(), 409, "LEDGER_CLOSED")
    expect_error(
        submit_expense(
            api, bob_auth, epoch, ledger_id, split=equal_split(bob["user_id"])
        ),
        409,
        "LEDGER_CLOSED",
    )
    for invitation_id, version in zip(invite_ids, (3, 2), strict=True):
        item = api.get(f"{base}/invitations/{invitation_id}", headers=admin).json()[
            "data"
        ]
        assert item["status"] == "INVALIDATED"
        assert item["invalidated_reason"] == "LEDGER_CLOSED"
        assert item["version"] == version
    with database.connect() as conn:
        kinds = (
            conn.execute(
                select(LedgerEvent.kind).where(LedgerEvent.ledger_id == ledger_id)
            )
            .scalars()
            .all()
        )
        assert sorted(kinds) == [
            "LEDGER_CLOSED",
            "LEDGER_CREATED",
            "LEDGER_UPDATED",
            "MEMBER_JOINED",
            "MEMBER_JOINED",
        ]


def test_exit_preserves_history_and_old_receipt_cannot_affect_rejoin(api, database):
    register(api, "alice")
    bob = register(api, "bob")
    admin, epoch, _ = login(api, "alice")
    ledger_id = new_ledger(api, admin, epoch)["id"]
    base = f"ledgers/{ledger_id}"
    bob_auth = join_member(api, admin, epoch, ledger_id, "bob", bob["user_id"])
    bob_member = my_membership(api, bob_auth, ledger_id)
    admin_member = my_membership(api, admin, ledger_id)
    expect_error(
        set_member_role(api, admin, epoch, ledger_id, admin_member, "MEMBER"),
        403,
        "SELF_ROLE_CHANGE_FORBIDDEN",
    )
    expect_error(
        leave_ledger(api, admin, epoch, ledger_id, admin_member),
        409,
        "LAST_EFFECTIVE_ADMIN",
    )
    promoted = set_member_role(api, admin, epoch, ledger_id, bob_member, "ADMIN")
    assert promoted.status_code == 200, promoted.json()
    bob_member = promoted.json()["data"]
    assert bob_member["is_effective_admin"]
    assert api.get(f"{base}/me/membership/exit-check", headers=bob_auth).json()["data"][
        "can_exit"
    ]
    left = leave_ledger(api, bob_auth, epoch, ledger_id, bob_member)
    assert left.status_code == 200, left.json()
    receipt = left.json()["data"]
    assert receipt["state"] == "EXITED"
    assert set(receipt) == {
        "ledger_id",
        "membership_id",
        "episode_id",
        "state",
        "exited_at",
    }
    expect_error(api.get(base, headers=bob_auth), 404, "RESOURCE_NOT_FOUND")
    assert (
        leave_ledger(api, bob_auth, epoch, ledger_id, bob_member).json()["data"]
        == receipt
    )
    historical = api.get(
        f"{base}/members", headers=admin, params={"state": "EXITED"}
    ).json()["data"]
    assert historical["items"][0]["episode_id"] == bob_member["episode_id"]
    rejoined = join_member(api, admin, epoch, ledger_id, "bob", bob["user_id"])
    current = my_membership(api, rejoined, ledger_id)
    assert current["id"] == bob_member["id"] and current["role"] == "MEMBER"
    assert current["episode_id"] != bob_member["episode_id"]
    expect_error(
        leave_ledger(api, bob_auth, epoch, ledger_id, bob_member),
        409,
        "VERSION_CONFLICT",
    )
    with database.connect() as conn:
        exits = (
            conn.execute(
                select(LedgerEvent.payload).where(
                    LedgerEvent.ledger_id == ledger_id,
                    LedgerEvent.kind == "MEMBER_EXITED",
                )
            )
            .scalars()
            .all()
        )
    assert len(exits) == 1 and exits[0]["episode_id"] == receipt["episode_id"]


def test_ledger_history_filters_permissions_and_immutable_differences(api):
    alice = register(api, "alice")
    bob = register(api, "bob")
    carol = register(api, "carol")
    register(api, "dave")
    admin, epoch, _ = login(api, "alice")
    ledger_id = new_ledger(api, admin, epoch)["id"]
    bob_auth = join_member(api, admin, epoch, ledger_id, "bob", bob["user_id"])
    carol_auth = join_member(api, admin, epoch, ledger_id, "carol", carol["user_id"])
    outsider, _, _ = login(api, "dave")
    other_id = new_ledger(api, outsider, epoch)["id"]
    base = f"ledgers/{ledger_id}"
    path = f"{base}/events"
    record = submit_expense(
        api,
        admin,
        epoch,
        ledger_id,
        note="原备注",
        split=equal_split(alice["user_id"]),
    ).json()["data"]
    for version, note in ((1, "第一次编辑"), (2, "第二次编辑")):
        changed = api.patch(
            f"{base}/records/{record['id']}",
            json={"expected_version": version, "note": note},
            headers=write_headers(admin, epoch),
        )
        assert changed.status_code == 200, changed.json()
        if version == 1:
            change_request = changed.headers["X-Request-ID"]
    assert (
        approve(
            api, admin, epoch, ledger_id, record["id"], version=3, content_version=3
        ).status_code
        == 200
    )
    assert (
        api.post(
            f"{base}/records/{record['id']}/voidings",
            json={"expected_version": 4, "reason": "保留历史"},
            headers=write_headers(admin, epoch),
        ).status_code
        == 200
    )
    bob_member = my_membership(api, bob_auth, ledger_id)
    assert leave_ledger(api, bob_auth, epoch, ledger_id, bob_member).status_code == 200
    assert (
        api.post(
            f"{base}/closures",
            json={"expected_version": 1},
            headers=write_headers(admin, epoch),
        ).status_code
        == 200
    )

    filters = {
        "object_type": "RECORD",
        "object_id": record["id"],
        "event_type": "CONTENT_EDITED",
        "actor_user_id": alice["user_id"],
        "sort": "created_at,id",
        "page_size": 1,
    }
    page = api.get(path, headers=carol_auth, params=filters)
    assert page.status_code == 200, page.json()
    body = page.json()["data"]
    assert body["total"] == 2 and body["has_next"]
    [event] = body["items"]
    assert event["request_id"] == change_request
    assert event["version_before"] == 1 and event["version_after"] == 2
    assert "changes" not in event and "note" not in event
    details = api.get(f"{path}/{event['id']}", headers=carol_auth).json()["data"]
    assert details["content_version"] == 2
    assert details["changes"] == {"note": {"before": "原备注", "after": "第一次编辑"}}
    empty = api.get(path, headers=admin, params={**filters, "page": 3}).json()["data"]
    assert empty["total"] == 2 and empty["items"] == []
    second = api.get(path, headers=admin, params={**filters, "page": 2}).json()["data"][
        "items"
    ][0]
    window = api.get(
        path,
        headers=admin,
        params={
            **filters,
            "created_from": event["created_at"],
            "created_before": second["created_at"],
        },
    ).json()["data"]
    assert [item["id"] for item in window["items"]] == [event["id"]]
    expect_error(
        api.get(
            path,
            headers=admin,
            params={"object_type": "INVITATION", "event_type": "APPROVED"},
        ),
        422,
        "VALIDATION_ERROR",
    )
    expect_error(
        api.get(path, headers=admin, params={"sort": "name"}), 422, "VALIDATION_ERROR"
    )
    expect_error(api.get(path, headers=bob_auth), 404, "RESOURCE_NOT_FOUND")
    expect_error(
        api.get(f"{path}/{event['id']}", headers=outsider), 404, "RESOURCE_NOT_FOUND"
    )
    expect_error(
        api.get(f"ledgers/{other_id}/events/{event['id']}", headers=outsider),
        404,
        "RESOURCE_NOT_FOUND",
    )
    all_events = api.get(path, headers=carol_auth, params={"page_size": 100}).json()[
        "data"
    ]["items"]
    keys = {(item["object_type"], item["event_type"]) for item in all_events}
    assert {
        ("INVITATION", "COMPLETED"),
        ("MEMBERSHIP", "JOINED"),
        ("MEMBERSHIP", "EXITED"),
        ("RECORD", "VOIDED"),
        ("LEDGER", "CLOSED"),
    } <= keys


def submit_expense(
    api,
    auth,
    epoch,
    ledger_id,
    *,
    amount="100.00",
    occurred="2026-11-20T12:00:00+08:00",
    note=None,
    split=None,
    key=None,
):
    body = {
        "entry_type": "EXPENSE",
        "amount": amount,
        "category_code": "EXPENSE_FOOD",
        "occurred_at": occurred,
        "note": note,
        "split": split,
    }
    return api.post(
        f"ledgers/{ledger_id}/records",
        json=body,
        headers=write_headers(auth, epoch, key),
    )


def equal_split(*user_ids):
    return {"mode": "EQUAL", "members": [{"user_id": str(uid)} for uid in user_ids]}


def test_submit_edit_confirm_and_approve_records(api):
    alice = register(api, "alice")
    bob = register(api, "bob")
    admin, epoch, _ = login(api, "alice")
    ledger = new_ledger(api, admin, epoch, "记账测试")
    bob_auth = join_member(api, admin, epoch, ledger["id"], "bob", bob["user_id"])

    created = submit_expense(
        api,
        bob_auth,
        epoch,
        ledger["id"],
        note="共同晚餐",
        split=equal_split(alice["user_id"], bob["user_id"]),
    )
    assert created.status_code == 201, created.json()
    record = created.json()["data"]
    assert record["kind"] == "ORDINARY"
    assert record["root_record_id"] == record["id"]
    assert record["status"] == "PENDING_REVIEW"
    assert record["payer_user_id"] == bob["user_id"]
    assert record["amount"] == "100.00"
    assert record["confirmation_status"] == "NOT_REQUIRED"
    assert record["occurred_at"] == "2026-11-20T04:00:00Z"
    split = record["split"]
    assert split["mode"] == "EQUAL"
    assert split["frozen"] is False
    assert split["total"] == "100.00"
    assert [row["amount"] for row in split["members"]] == ["50.00", "50.00"]

    # Bob cannot approve; Alice can edit and that requires Bob's confirmation.
    expect_error(
        api.post(
            f"ledgers/{ledger['id']}/records/{record['id']}/reviews",
            json={
                "expected_version": 1,
                "expected_content_version": 1,
                "decision": "APPROVE",
            },
            headers=write_headers(bob_auth, epoch),
        ),
        403,
        "FORBIDDEN",
    )
    edited = api.patch(
        f"ledgers/{ledger['id']}/records/{record['id']}",
        json={"expected_version": 1, "amount": "120.00"},
        headers=write_headers(admin, epoch),
    )
    assert edited.status_code == 200, edited.json()
    edited_body = edited.json()["data"]
    assert edited_body["confirmation_status"] == "REQUIRED"
    assert edited_body["version"] == 2
    assert edited_body["content_version"] == 2
    [confirmation] = pending(api, bob_auth)["items"]
    [review] = pending(api, admin)["items"]
    assert (
        confirmation["type"] == "RECORD_CONFIRM"
        and confirmation["content_version"] == 2
    )
    assert review["type"] == "RECORD_REVIEW" and review["action_codes"] == ["REJECT"]
    assert review["waiting_reason"] == "CONTENT_CONFIRMATION_REQUIRED"
    bob_member = my_membership(api, bob_auth, ledger["id"])
    promoted = set_member_role(api, admin, epoch, ledger["id"], bob_member, "ADMIN")
    assert promoted.status_code == 200, promoted.json()
    both = pending(api, bob_auth)
    assert both["total"] == 2
    assert {item["type"] for item in both["items"]} == {
        "RECORD_CONFIRM",
        "RECORD_REVIEW",
    }
    assert len({item["key"] for item in both["items"]}) == 2
    assert (
        set_member_role(
            api, admin, epoch, ledger["id"], promoted.json()["data"], "MEMBER"
        ).status_code
        == 200
    )
    assert pending(api, bob_auth, type="RECORD_REVIEW")["total"] == 0
    assert [row["amount"] for row in edited_body["split"]["members"]] == [
        "60.00",
        "60.00",
    ]
    expect_error(
        api.post(
            f"ledgers/{ledger['id']}/records/{record['id']}/reviews",
            json={
                "expected_version": 2,
                "expected_content_version": 2,
                "decision": "APPROVE",
            },
            headers=write_headers(admin, epoch),
        ),
        409,
        "RECORD_CONFIRMATION_REQUIRED",
    )
    expect_error(
        api.post(
            f"ledgers/{ledger['id']}/records/{record['id']}/confirmations",
            json={"expected_version": 2, "expected_content_version": 1},
            headers=write_headers(bob_auth, epoch),
        ),
        409,
        "VERSION_CONFLICT",
    )
    confirmed = api.post(
        f"ledgers/{ledger['id']}/records/{record['id']}/confirmations",
        json={"expected_version": 2, "expected_content_version": 2},
        headers=write_headers(bob_auth, epoch),
    )
    assert confirmed.status_code == 200, confirmed.json()
    assert confirmed.json()["data"]["confirmation_status"] == "CONFIRMED"
    assert pending(api, bob_auth)["total"] == 0
    [review] = pending(api, admin)["items"]
    assert review["action_codes"] == ["APPROVE", "REJECT"] and review["version"] == 3
    approved = api.post(
        f"ledgers/{ledger['id']}/records/{record['id']}/reviews",
        json={
            "expected_version": 3,
            "expected_content_version": 2,
            "decision": "APPROVE",
        },
        headers=write_headers(admin, epoch),
    )
    assert approved.status_code == 200, approved.json()
    final = approved.json()["data"]
    assert final["status"] == "APPROVED"
    assert final["split"]["frozen"] is True
    assert final["reviewed_by_user_id"] == alice["user_id"]
    assert final["confirmed_by_user_id"] == bob["user_id"]
    assert pending(api, admin)["total"] == 0

    # Frozen records cannot be edited or withdrawn.
    expect_error(
        api.patch(
            f"ledgers/{ledger['id']}/records/{record['id']}",
            json={"expected_version": 4, "note": "x"},
            headers=write_headers(admin, epoch),
        ),
        409,
        "RECORD_STATE_CONFLICT",
    )
    events = api.get(
        f"ledgers/{ledger['id']}/records/{record['id']}/events", headers=admin
    ).json()["data"]
    assert [item["event_type"] for item in events["items"]] == [
        "APPROVED",
        "CONTENT_CONFIRMED",
        "CONTENT_EDITED",
        "SUBMITTED",
    ]
    assert events["items"][0]["is_self_review"] is False

    source = api.get(
        f"ledgers/{ledger['id']}/records/{record['id']}/source", headers=bob_auth
    ).json()["data"]
    assert source["original_amount"] == "120.00"
    assert source["effective_amount"] == "120.00"
    assert source["adjustment_version"] == 1
    assert source["participants"] == sorted([alice["user_id"], bob["user_id"]])

    review = api.get(
        f"ledgers/{ledger['id']}/records/{record['id']}/change-review",
        headers=bob_auth,
    ).json()["data"]
    assert review["can_confirm"] is False
    assert review["differences"]["amount_cents"]["before"] == 10000
    assert review["differences"]["amount_cents"]["after"] == 12000


def test_self_review_and_income(api):
    alice = register(api, "alice")
    admin, epoch, _ = login(api, "alice")
    ledger = new_ledger(api, admin, epoch)
    created = submit_expense(
        api, admin, epoch, ledger["id"], split=equal_split(alice["user_id"])
    )
    assert created.status_code == 201, created.json()
    record = created.json()["data"]
    assert record["confirmation_status"] == "NOT_REQUIRED"
    approved = api.post(
        f"ledgers/{ledger['id']}/records/{record['id']}/reviews",
        json={
            "expected_version": 1,
            "expected_content_version": 1,
            "decision": "APPROVE",
        },
        headers=write_headers(admin, epoch),
    )
    assert approved.status_code == 200, approved.json()
    events = api.get(
        f"ledgers/{ledger['id']}/records/{record['id']}/events", headers=admin
    ).json()["data"]
    assert events["items"][0]["is_self_review"] is True

    income = api.post(
        f"ledgers/{ledger['id']}/records",
        json={
            "entry_type": "INCOME",
            "amount": "30",
            "category_code": "INCOME_BONUS",
            "occurred_at": "2026-11-20T12:00:00+08:00",
        },
        headers=write_headers(admin, epoch),
    )
    assert income.status_code == 201, income.json()
    assert income.json()["data"]["split"] is None
    assert income.json()["data"]["payer_user_id"] is None
    bad_income = api.post(
        f"ledgers/{ledger['id']}/records",
        json={
            "entry_type": "INCOME",
            "amount": "30",
            "category_code": "INCOME_BONUS",
            "occurred_at": "2026-11-20T12:00:00+08:00",
            "split": equal_split(alice["user_id"]),
        },
        headers=write_headers(admin, epoch),
    )
    expect_error(bad_income, 422, "VALIDATION_ERROR")


def test_idempotency_withdraw_resubmit_and_void(api):
    alice = register(api, "alice")
    bob = register(api, "bob")
    admin, epoch, _ = login(api, "alice")
    ledger = new_ledger(api, admin, epoch)
    bob_auth = join_member(api, admin, epoch, ledger["id"], "bob", bob["user_id"])
    key = uuid4()
    split = equal_split(alice["user_id"], bob["user_id"])
    first = submit_expense(api, bob_auth, epoch, ledger["id"], split=split, key=key)
    replay = submit_expense(api, bob_auth, epoch, ledger["id"], split=split, key=key)
    assert replay.status_code == 201
    assert replay.headers["Idempotency-Replayed"] == "true"
    assert replay.json()["data"] == first.json()["data"]
    changed = submit_expense(
        api, bob_auth, epoch, ledger["id"], amount="101.00", split=split, key=key
    )
    expect_error(changed, 409, "IDEMPOTENCY_KEY_REUSED")
    receipt = api.get(
        f"ledgers/{ledger['id']}/record-submissions/{key}", headers=bob_auth
    )
    assert receipt.status_code == 200, receipt.json()
    assert receipt.json()["data"]["record_id"] == first.json()["data"]["id"]
    expect_error(
        api.get(
            f"ledgers/{ledger['id']}/record-submissions/{uuid4()}", headers=bob_auth
        ),
        404,
        "SUBMISSION_RESULT_NOT_FOUND",
    )
    record = first.json()["data"]
    withdrawn = api.post(
        f"ledgers/{ledger['id']}/records/{record['id']}/withdrawals",
        json={"expected_version": 1},
        headers=write_headers(bob_auth, epoch),
    )
    assert withdrawn.status_code == 200, withdrawn.json()
    assert withdrawn.json()["data"]["status"] == "WITHDRAWN"
    resubmitted = api.post(
        f"ledgers/{ledger['id']}/records/{record['id']}/resubmissions",
        json={
            "expected_version": 2,
            "entry_type": "EXPENSE",
            "amount": "100.00",
            "category_code": "EXPENSE_FOOD",
            "occurred_at": "2026-11-20T12:00:00+08:00",
            "split": split,
        },
        headers=write_headers(bob_auth, epoch),
    )
    assert resubmitted.status_code == 200, resubmitted.json()
    assert resubmitted.json()["data"]["status"] == "PENDING_REVIEW"
    assert resubmitted.json()["data"]["content_version"] == 2
    assert (
        api.get(f"ledgers/{ledger['id']}/records", headers=admin).json()["data"][
            "total"
        ]
        == 1
    )

    approved = api.post(
        f"ledgers/{ledger['id']}/records/{record['id']}/reviews",
        json={
            "expected_version": 3,
            "expected_content_version": 2,
            "decision": "APPROVE",
        },
        headers=write_headers(admin, epoch),
    )
    assert approved.status_code == 200, approved.json()
    voided = api.post(
        f"ledgers/{ledger['id']}/records/{record['id']}/voidings",
        json={"expected_version": 4, "reason": "录错了账本"},
        headers=write_headers(admin, epoch),
    )
    assert voided.status_code == 200, voided.json()
    assert voided.json()["data"]["status"] == "VOIDED"
    assert voided.json()["data"]["void_reason"] == "录错了账本"
    source = api.get(
        f"ledgers/{ledger['id']}/records/{record['id']}/source", headers=admin
    ).json()["data"]
    assert source["effective_amount"] == "0.00"
    assert source["adjustment_version"] == 2
    expect_error(
        api.post(
            f"ledgers/{ledger['id']}/records/{record['id']}/voidings",
            json={"expected_version": 5, "reason": "再次作废"},
            headers=write_headers(admin, epoch),
        ),
        409,
        "RECORD_STATE_CONFLICT",
    )


def test_split_modes_and_edit_conflicts(api):
    alice = register(api, "alice")
    bob = register(api, "bob")
    admin, epoch, _ = login(api, "alice")
    ledger = new_ledger(api, admin, epoch)
    bob_auth = join_member(api, admin, epoch, ledger["id"], "bob", bob["user_id"])

    amount_split = {
        "mode": "AMOUNT",
        "members": [
            {"user_id": alice["user_id"], "amount": "30.00"},
            {"user_id": bob["user_id"], "amount": "70.00"},
        ],
    }
    created = submit_expense(api, bob_auth, epoch, ledger["id"], split=amount_split)
    assert created.status_code == 201, created.json()
    record = created.json()["data"]
    assert {row["user_id"]: row["amount"] for row in record["split"]["members"]} == {
        alice["user_id"]: "30.00",
        bob["user_id"]: "70.00",
    }
    expect_error(
        api.patch(
            f"ledgers/{ledger['id']}/records/{record['id']}",
            json={"expected_version": 1, "amount": "110.00"},
            headers=write_headers(bob_auth, epoch),
        ),
        409,
        "SPLIT_REVISION_REQUIRED",
    )
    expect_error(
        api.patch(
            f"ledgers/{ledger['id']}/records/{record['id']}",
            json={"expected_version": 1, "entry_type": "INCOME"},
            headers=write_headers(bob_auth, epoch),
        ),
        409,
        "SPLIT_REVISION_REQUIRED",
    )
    preview = api.post(
        f"ledgers/{ledger['id']}/split-previews",
        json={
            "amount": "100.00",
            "split": {
                "mode": "WEIGHTED",
                "members": [
                    {"user_id": alice["user_id"], "weight": "1"},
                    {"user_id": bob["user_id"], "weight": "2"},
                ],
            },
        },
        headers=write_headers(admin, epoch),
    )
    assert preview.status_code == 200, preview.json()
    assert {
        row["user_id"]: row["amount"] for row in preview.json()["data"]["members"]
    } == {alice["user_id"]: "33.33", bob["user_id"]: "66.67"}
    assert preview.json()["data"]["total"] == "100.00"
    expect_error(
        api.post(
            f"ledgers/{ledger['id']}/split-previews",
            json={
                "amount": "100.00",
                "split": {
                    "mode": "PERCENTAGE",
                    "members": [
                        {"user_id": alice["user_id"], "percent": "60"},
                        {"user_id": bob["user_id"], "percent": "39"},
                    ],
                },
            },
            headers=write_headers(admin, epoch),
        ),
        422,
        "VALIDATION_ERROR",
    )
    expect_error(
        api.post(
            f"ledgers/{ledger['id']}/records",
            json={
                "entry_type": "EXPENSE",
                "amount": "100.00",
                "category_code": "EXPENSE_FOOD",
                "occurred_at": "2026-11-20T12:00:00+08:00",
                "split": {
                    "mode": "EQUAL",
                    "members": [{"user_id": str(uuid4())}],
                },
            },
            headers=write_headers(admin, epoch),
        ),
        422,
        "VALIDATION_ERROR",
    )


def test_record_query_filters_and_access(api):
    alice = register(api, "alice")
    bob = register(api, "bob")
    register(api, "carol")
    admin, epoch, _ = login(api, "alice")
    ledger = new_ledger(api, admin, epoch)
    bob_auth = join_member(api, admin, epoch, ledger["id"], "bob", bob["user_id"])
    carol_auth, _, _ = login(api, "carol")
    first = submit_expense(
        api,
        admin,
        epoch,
        ledger["id"],
        note="午餐",
        split=equal_split(alice["user_id"], bob["user_id"]),
    ).json()["data"]
    second = submit_expense(
        api,
        bob_auth,
        epoch,
        ledger["id"],
        note="交通",
        amount="20.00",
        split=equal_split(bob["user_id"]),
    ).json()["data"]
    assert (
        api.get(
            f"ledgers/{ledger['id']}/records/{first['id']}", headers=carol_auth
        ).status_code
        == 404
    )
    by_bob = api.get(
        f"ledgers/{ledger['id']}/records",
        headers=admin,
        params={"member_user_id": bob["user_id"], "member_relation": "PARTICIPANT"},
    ).json()["data"]
    assert by_bob["total"] == 2
    by_payer = api.get(
        f"ledgers/{ledger['id']}/records",
        headers=admin,
        params={"member_user_id": bob["user_id"], "member_relation": "PAYER"},
    ).json()["data"]
    assert by_payer["total"] == 1
    assert by_payer["items"][0]["id"] == second["id"]
    by_amount = api.get(
        f"ledgers/{ledger['id']}/records",
        headers=admin,
        params={"amount_min": "50", "amount_max": "200"},
    ).json()["data"]
    assert by_amount["total"] == 1
    search = api.get(
        f"ledgers/{ledger['id']}/records", headers=admin, params={"q": "交通"}
    ).json()["data"]
    assert search["total"] == 1
    ranged = api.get(
        f"ledgers/{ledger['id']}/records",
        headers=admin,
        params={
            "occurred_from": "2026-11-20T00:00:00+08:00",
            "occurred_before": "2026-11-21T00:00:00+08:00",
        },
    ).json()["data"]
    assert ranged["total"] == 2
    expect_error(
        api.get(
            f"ledgers/{ledger['id']}/records",
            headers=admin,
            params={"member_relation": "PAYER"},
        ),
        422,
        "VALIDATION_ERROR",
    )
    categories = api.get(
        f"ledgers/{ledger['id']}/record-categories", headers=bob_auth
    ).json()["data"]
    assert categories["total"] == 10


def correct(
    api,
    auth,
    epoch,
    ledger_id,
    root_id,
    *,
    target,
    reason="核对原账单",
    root_version,
    adjustment_version,
    key=None,
):
    return api.post(
        f"ledgers/{ledger_id}/records/{root_id}/corrections",
        json={
            "expected_root_version": root_version,
            "expected_adjustment_version": adjustment_version,
            "target_amount": target,
            "correction_reason": reason,
        },
        headers=write_headers(auth, epoch, key),
    )


def approve(api, auth, epoch, ledger_id, record_id, *, version, content_version):
    return api.post(
        f"ledgers/{ledger_id}/records/{record_id}/reviews",
        json={
            "expected_version": version,
            "expected_content_version": content_version,
            "decision": "APPROVE",
        },
        headers=write_headers(auth, epoch),
    )


def test_correction_adjusts_split_and_keeps_original(api):
    alice = register(api, "alice")
    bob = register(api, "bob")
    carol = register(api, "carol")
    admin, epoch, _ = login(api, "alice")
    ledger = new_ledger(api, admin, epoch)
    join_member(api, admin, epoch, ledger["id"], "bob", bob["user_id"])
    join_member(api, admin, epoch, ledger["id"], "carol", carol["user_id"])
    root = submit_expense(
        api,
        admin,
        epoch,
        ledger["id"],
        amount="180.00",
        split=equal_split(alice["user_id"], bob["user_id"], carol["user_id"]),
    ).json()["data"]
    assert [row["amount"] for row in root["split"]["members"]] == ["60.00"] * 3
    approved = approve(
        api, admin, epoch, ledger["id"], root["id"], version=1, content_version=1
    )
    assert approved.status_code == 200, approved.json()
    assert approved.json()["data"]["version"] == 2

    preview = api.post(
        f"ledgers/{ledger['id']}/records/{root['id']}/correction-previews",
        json={
            "expected_root_version": 2,
            "expected_adjustment_version": 1,
            "target_amount": "189.00",
            "correction_reason": "补齐饮料",
        },
        headers=write_headers(admin, epoch),
    )
    assert preview.status_code == 200, preview.json()
    assert preview.json()["data"]["base_effective_amount"] == "180.00"
    assert preview.json()["data"]["delta_amount"] == "9.00"
    assert {
        row["user_id"]: row["delta_amount"] for row in preview.json()["data"]["members"]
    } == {
        alice["user_id"]: "3.00",
        bob["user_id"]: "3.00",
        carol["user_id"]: "3.00",
    }

    first = correct(
        api,
        admin,
        epoch,
        ledger["id"],
        root["id"],
        target="189.00",
        reason="补齐饮料",
        root_version=2,
        adjustment_version=1,
    )
    assert first.status_code == 201, first.json()
    correction = first.json()["data"]
    assert correction["kind"] == "CORRECTION"
    assert correction["root_record_id"] == root["id"]
    assert correction["amount"] == "9.00"
    assert correction["content"]["target_amount"] == "189.00"
    assert correction["content"]["base_effective_amount"] == "180.00"
    assert correction["content"]["delta_amount"] == "9.00"
    assert correction["basis_root_version"] == 2
    assert correction["basis_adjustment_version"] == 1
    assert {
        row["user_id"]: row["delta_amount"] for row in correction["split"]["members"]
    } == {
        alice["user_id"]: "3.00",
        bob["user_id"]: "3.00",
        carol["user_id"]: "3.00",
    }
    # Only one correction may await review at a time.
    expect_error(
        correct(
            api,
            admin,
            epoch,
            ledger["id"],
            root["id"],
            target="190.00",
            root_version=2,
            adjustment_version=1,
        ),
        409,
        "PENDING_CORRECTION_EXISTS",
    )
    # A pending correction blocks voiding its source.
    expect_error(
        api.post(
            f"ledgers/{ledger['id']}/records/{root['id']}/voidings",
            json={"expected_version": 2, "reason": "尝试作废"},
            headers=write_headers(admin, epoch),
        ),
        409,
        "RECORD_VOID_BLOCKED",
    )
    # The original record is unchanged until the correction is approved.
    source = api.get(
        f"ledgers/{ledger['id']}/records/{root['id']}/source", headers=admin
    ).json()["data"]
    assert source["effective_amount"] == "180.00"
    assert source["adjustment_version"] == 1
    assert source["pending_correction_ids"] == [correction["id"]]

    approved_correction = approve(
        api,
        admin,
        epoch,
        ledger["id"],
        correction["id"],
        version=1,
        content_version=1,
    )
    assert approved_correction.status_code == 200, approved_correction.json()
    assert approved_correction.json()["data"]["status"] == "APPROVED"
    source = api.get(
        f"ledgers/{ledger['id']}/records/{root['id']}/source", headers=admin
    ).json()["data"]
    assert source["effective_amount"] == "189.00"
    assert source["adjustment_version"] == 2
    assert source["approved_correction_ids"] == [correction["id"]]
    assert source["pending_correction_ids"] == []

    # A second correction is based on the new effective amount.
    second = correct(
        api,
        admin,
        epoch,
        ledger["id"],
        root["id"],
        target="171.00",
        reason="重新核对",
        root_version=2,
        adjustment_version=2,
    )
    assert second.status_code == 201, second.json()
    second_body = second.json()["data"]
    assert second_body["amount"] == "-18.00"
    assert {
        row["user_id"]: row["delta_amount"] for row in second_body["split"]["members"]
    } == {
        alice["user_id"]: "-6.00",
        bob["user_id"]: "-6.00",
        carol["user_id"]: "-6.00",
    }
    approve(
        api,
        admin,
        epoch,
        ledger["id"],
        second_body["id"],
        version=1,
        content_version=1,
    )
    source = api.get(
        f"ledgers/{ledger['id']}/records/{root['id']}/source", headers=admin
    ).json()["data"]
    assert source["effective_amount"] == "171.00"
    assert source["adjustment_version"] == 3
    period = {
        "start_at": "2026-11-20T00:00:00+08:00",
        "end_at": "2026-11-21T00:00:00+08:00",
    }
    summary = api.get(
        f"ledgers/{ledger['id']}/statistics/summary", headers=admin, params=period
    ).json()["data"]
    assert summary["expense_amount"] == "171.00"
    assert summary["approved_source_count"] == 1
    assert summary["approved_correction_count"] == 2
    members = api.get(
        f"ledgers/{ledger['id']}/statistics/members", headers=admin, params=period
    ).json()["data"]["items"]
    assert len(members) == 3
    assert all(
        row["source_count"] == 1 and row["shared_expense_amount"] == "57.00"
        for row in members
    )
    # Stale basis is rejected after the adjustment version advances.
    expect_error(
        correct(
            api,
            admin,
            epoch,
            ledger["id"],
            root["id"],
            target="170.00",
            root_version=2,
            adjustment_version=2,
        ),
        409,
        "CORRECTION_BASIS_CONFLICT",
    )
    root_detail = api.get(
        f"ledgers/{ledger['id']}/records/{root['id']}", headers=admin
    ).json()["data"]
    assert root_detail["amount"] == "180.00"
    assert root_detail["status"] == "APPROVED"


def test_correction_requires_confirmation_and_supports_rejection(api):
    alice = register(api, "alice")
    bob = register(api, "bob")
    admin, epoch, _ = login(api, "alice")
    ledger = new_ledger(api, admin, epoch)
    bob_auth = join_member(api, admin, epoch, ledger["id"], "bob", bob["user_id"])
    root = submit_expense(
        api,
        bob_auth,
        epoch,
        ledger["id"],
        split=equal_split(alice["user_id"], bob["user_id"]),
    ).json()["data"]
    approve(api, admin, epoch, ledger["id"], root["id"], version=1, content_version=1)

    created = correct(
        api,
        bob_auth,
        epoch,
        ledger["id"],
        root["id"],
        target="120.00",
        root_version=2,
        adjustment_version=1,
    )
    assert created.status_code == 201, created.json()
    correction = created.json()["data"]

    edited = api.patch(
        f"ledgers/{ledger['id']}/records/{correction['id']}",
        json={
            "expected_version": 1,
            "expected_root_version": 2,
            "expected_adjustment_version": 1,
            "target_amount": "130.00",
        },
        headers=write_headers(admin, epoch),
    )
    assert edited.status_code == 200, edited.json()
    assert edited.json()["data"]["confirmation_status"] == "REQUIRED"
    assert edited.json()["data"]["content"]["target_amount"] == "130.00"
    expect_error(
        approve(
            api,
            admin,
            epoch,
            ledger["id"],
            correction["id"],
            version=2,
            content_version=2,
        ),
        409,
        "RECORD_CONFIRMATION_REQUIRED",
    )
    confirmed = api.post(
        f"ledgers/{ledger['id']}/records/{correction['id']}/confirmations",
        json={"expected_version": 2, "expected_content_version": 2},
        headers=write_headers(bob_auth, epoch),
    )
    assert confirmed.status_code == 200, confirmed.json()
    approved = approve(
        api,
        admin,
        epoch,
        ledger["id"],
        correction["id"],
        version=3,
        content_version=2,
    )
    assert approved.status_code == 200, approved.json()
    source = api.get(
        f"ledgers/{ledger['id']}/records/{root['id']}/source", headers=admin
    ).json()["data"]
    assert source["effective_amount"] == "130.00"

    rejected_target = correct(
        api,
        bob_auth,
        epoch,
        ledger["id"],
        root["id"],
        target="140.00",
        root_version=2,
        adjustment_version=2,
    ).json()["data"]
    rejected = api.post(
        f"ledgers/{ledger['id']}/records/{rejected_target['id']}/reviews",
        json={
            "expected_version": 1,
            "expected_content_version": 1,
            "decision": "REJECT",
            "reason": "凭证不足",
        },
        headers=write_headers(admin, epoch),
    )
    assert rejected.status_code == 200, rejected.json()
    assert rejected.json()["data"]["status"] == "REJECTED"
    source = api.get(
        f"ledgers/{ledger['id']}/records/{root['id']}/source", headers=admin
    ).json()["data"]
    assert source["effective_amount"] == "130.00"
    assert source["adjustment_version"] == 2

    resubmitted = api.post(
        f"ledgers/{ledger['id']}/records/{rejected_target['id']}/resubmissions",
        json={
            "expected_version": 2,
            "expected_root_version": 2,
            "expected_adjustment_version": 2,
            "target_amount": "150.00",
            "correction_reason": "补充凭证",
        },
        headers=write_headers(bob_auth, epoch),
    )
    assert resubmitted.status_code == 200, resubmitted.json()
    assert resubmitted.json()["data"]["status"] == "PENDING_REVIEW"
    assert resubmitted.json()["data"]["content"]["base_effective_amount"] == "130.00"
    assert resubmitted.json()["data"]["content"]["delta_amount"] == "20.00"
    withdrawn = api.post(
        f"ledgers/{ledger['id']}/records/{rejected_target['id']}/withdrawals",
        json={"expected_version": 3},
        headers=write_headers(bob_auth, epoch),
    )
    assert withdrawn.status_code == 200, withdrawn.json()
    assert withdrawn.json()["data"]["status"] == "WITHDRAWN"


def test_correction_validation(api):
    alice = register(api, "alice")
    bob = register(api, "bob")
    admin, epoch, _ = login(api, "alice")
    ledger = new_ledger(api, admin, epoch)
    join_member(api, admin, epoch, ledger["id"], "bob", bob["user_id"])
    root = submit_expense(
        api,
        admin,
        epoch,
        ledger["id"],
        split=equal_split(alice["user_id"], bob["user_id"]),
    ).json()["data"]
    # Corrections require an approved source.
    expect_error(
        correct(
            api,
            admin,
            epoch,
            ledger["id"],
            root["id"],
            target="90.00",
            root_version=1,
            adjustment_version=1,
        ),
        409,
        "RECORD_STATE_CONFLICT",
    )
    approve(api, admin, epoch, ledger["id"], root["id"], version=1, content_version=1)
    # Unrelated members cannot create a correction.
    register(api, "carol")
    carol_auth, _, _ = login(api, "carol")
    expect_error(
        correct(
            api,
            carol_auth,
            epoch,
            ledger["id"],
            root["id"],
            target="90.00",
            root_version=2,
            adjustment_version=1,
        ),
        404,
        "RESOURCE_NOT_FOUND",
    )
    # A zero delta is not a correction.
    expect_error(
        correct(
            api,
            admin,
            epoch,
            ledger["id"],
            root["id"],
            target="100.00",
            root_version=2,
            adjustment_version=1,
        ),
        422,
        "VALIDATION_ERROR",
    )
    expect_error(
        correct(
            api,
            admin,
            epoch,
            ledger["id"],
            root["id"],
            target="-1.00",
            root_version=2,
            adjustment_version=1,
        ),
        422,
        "VALIDATION_ERROR",
    )
    expect_error(
        correct(
            api,
            admin,
            epoch,
            ledger["id"],
            root["id"],
            target="90.00",
            reason="   ",
            root_version=2,
            adjustment_version=1,
        ),
        422,
        "VALIDATION_ERROR",
    )
    # Incomes have no split but may still be corrected for statistics.
    income = api.post(
        f"ledgers/{ledger['id']}/records",
        json={
            "entry_type": "INCOME",
            "amount": "50.00",
            "category_code": "INCOME_OTHER",
            "occurred_at": "2026-11-20T12:00:00+08:00",
        },
        headers=write_headers(admin, epoch),
    ).json()["data"]
    approve(api, admin, epoch, ledger["id"], income["id"], version=1, content_version=1)
    income_correction = correct(
        api,
        admin,
        epoch,
        ledger["id"],
        income["id"],
        target="45.00",
        root_version=2,
        adjustment_version=1,
    )
    assert income_correction.status_code == 201, income_correction.json()
    assert income_correction.json()["data"]["split"] is None
    assert income_correction.json()["data"]["amount"] == "-5.00"


def generate_settlements(
    api,
    auth,
    epoch,
    ledger_id,
    root_id,
    *,
    root_version,
    adjustment_version,
    settlement_version,
    key=None,
):
    return api.post(
        f"ledgers/{ledger_id}/records/{root_id}/settlement-generations",
        json={
            "expected_root_version": root_version,
            "expected_adjustment_version": adjustment_version,
            "expected_settlement_version": settlement_version,
        },
        headers=write_headers(auth, epoch, key),
    )


def settlement_of(api, auth, ledger_id, root_id, payer_id):
    items = api.get(
        f"ledgers/{ledger_id}/settlements",
        headers=auth,
        params={"root_record_id": root_id, "page_size": 100},
    ).json()["data"]["items"]
    return next(item for item in items if item["payer_user_id"] == payer_id)


def test_settlement_generation_payment_and_receipt(api):
    alice = register(api, "alice")
    bob = register(api, "bob")
    carol = register(api, "carol")
    admin, epoch, _ = login(api, "alice")
    ledger = new_ledger(api, admin, epoch)
    bob_auth = join_member(api, admin, epoch, ledger["id"], "bob", bob["user_id"])
    carol_auth = join_member(api, admin, epoch, ledger["id"], "carol", carol["user_id"])
    root = submit_expense(
        api,
        admin,
        epoch,
        ledger["id"],
        amount="180.00",
        split=equal_split(alice["user_id"], bob["user_id"], carol["user_id"]),
    ).json()["data"]
    approve(api, admin, epoch, ledger["id"], root["id"], version=1, content_version=1)

    preview = api.post(
        f"ledgers/{ledger['id']}/records/{root['id']}/settlement-previews",
        json={
            "expected_root_version": 2,
            "expected_adjustment_version": 1,
            "expected_settlement_version": 0,
        },
        headers=write_headers(admin, epoch),
    )
    assert preview.status_code == 200, preview.json()
    planned = {
        (item["payer_user_id"], item["payee_user_id"]): item["amount"]
        for item in preview.json()["data"]["planned_settlements"]
    }
    assert planned == {
        (bob["user_id"], alice["user_id"]): "60.00",
        (carol["user_id"], alice["user_id"]): "60.00",
    }
    assert preview.json()["data"]["active_settlement_count"] == 0

    generated = generate_settlements(
        api,
        admin,
        epoch,
        ledger["id"],
        root["id"],
        root_version=2,
        adjustment_version=1,
        settlement_version=0,
        key=uuid4(),
    )
    assert generated.status_code == 201, generated.json()
    generation = generated.json()["data"]
    assert generation["generation_number"] == 1
    assert len(generation["settlements"]) == 2
    source = api.get(
        f"ledgers/{ledger['id']}/records/{root['id']}/source", headers=admin
    ).json()["data"]
    assert source["settlement_version"] == 1
    assert source["active_settlement_count"] == 2

    # A second generation is blocked while settlements are active.
    expect_error(
        generate_settlements(
            api,
            admin,
            epoch,
            ledger["id"],
            root["id"],
            root_version=2,
            adjustment_version=1,
            settlement_version=1,
        ),
        409,
        "SOURCE_SETTLEMENT_ACTIVE",
    )
    bob_settlement = settlement_of(api, admin, ledger["id"], root["id"], bob["user_id"])
    carol_settlement = settlement_of(
        api, admin, ledger["id"], root["id"], carol["user_id"]
    )
    expect_error(
        api.post(
            f"ledgers/{ledger['id']}/settlements/{bob_settlement['id']}/payment-marks",
            json={"expected_version": 1},
            headers=write_headers(carol_auth, epoch),
        ),
        403,
        "FORBIDDEN",
    )
    marked = api.post(
        f"ledgers/{ledger['id']}/settlements/{bob_settlement['id']}/payment-marks",
        json={"expected_version": 1},
        headers=write_headers(bob_auth, epoch),
    )
    assert marked.status_code == 200, marked.json()
    assert marked.json()["data"]["status"] == "PENDING_RECEIPT"
    assert marked.json()["data"]["payment_mark_round"] == 1
    expect_error(
        api.post(
            f"ledgers/{ledger['id']}/settlements/{bob_settlement['id']}/receipt-confirmations",
            json={"expected_version": 2, "expected_payment_round": 0},
            headers=write_headers(admin, epoch),
        ),
        409,
        "PAYMENT_ROUND_MISMATCH",
    )
    confirmed = api.post(
        f"ledgers/{ledger['id']}/settlements/{bob_settlement['id']}/receipt-confirmations",
        json={"expected_version": 2, "expected_payment_round": 1},
        headers=write_headers(admin, epoch),
    )
    assert confirmed.status_code == 200, confirmed.json()
    assert confirmed.json()["data"]["status"] == "COMPLETED"
    assert confirmed.json()["data"]["confirmed_at"] is not None
    source = api.get(
        f"ledgers/{ledger['id']}/records/{root['id']}/source", headers=admin
    ).json()["data"]
    assert source["active_settlement_count"] == 1
    assert source["completed_net_payments"] == [
        {
            "payer_user_id": bob["user_id"],
            "payee_user_id": alice["user_id"],
            "amount": "60.00",
        }
    ]
    balances = api.get(
        f"ledgers/{ledger['id']}/settlement-balances", headers=admin
    ).json()["data"]["items"]
    by_user = {
        item["user_id"]: item["balance_amount"] for item in balances[0]["balances"]
    }
    assert by_user[bob["user_id"]] == "0.00"
    assert by_user[carol["user_id"]] == "60.00"
    assert carol_settlement["status"] == "PENDING_PAYMENT"
    events = api.get(
        f"ledgers/{ledger['id']}/settlements/{bob_settlement['id']}/events",
        headers=admin,
    ).json()["data"]["items"]
    assert [event["event_type"] for event in events] == [
        "RECEIPT_CONFIRMED",
        "PAYMENT_MARKED",
        "GENERATED",
    ]


def test_settlement_cancellation_request(api):
    alice = register(api, "alice")
    bob = register(api, "bob")
    admin, epoch, _ = login(api, "alice")
    ledger = new_ledger(api, admin, epoch)
    bob_auth = join_member(api, admin, epoch, ledger["id"], "bob", bob["user_id"])
    root = submit_expense(
        api,
        admin,
        epoch,
        ledger["id"],
        split=equal_split(alice["user_id"], bob["user_id"]),
    ).json()["data"]
    approve(api, admin, epoch, ledger["id"], root["id"], version=1, content_version=1)
    generate_settlements(
        api,
        admin,
        epoch,
        ledger["id"],
        root["id"],
        root_version=2,
        adjustment_version=1,
        settlement_version=0,
    )
    settlement = settlement_of(api, admin, ledger["id"], root["id"], bob["user_id"])
    expect_error(
        api.post(
            f"ledgers/{ledger['id']}/settlements/{settlement['id']}/cancellation-requests",
            json={"reason": "重复"},
            headers=write_headers(bob_auth, epoch),
        ),
        403,
        "FORBIDDEN",
    )
    requested = api.post(
        f"ledgers/{ledger['id']}/settlements/{settlement['id']}/cancellation-requests",
        json={"reason": "金额需要重算"},
        headers=write_headers(admin, epoch),
    )
    assert requested.status_code == 201, requested.json()
    request = requested.json()["data"]
    assert request["status"] == "PENDING"
    assert request["decider_user_id"] == bob["user_id"]
    expect_error(
        api.post(
            f"ledgers/{ledger['id']}/settlements/{settlement['id']}/cancellation-requests",
            json={"reason": "再次"},
            headers=write_headers(admin, epoch),
        ),
        409,
        "REQUEST_STATE_CONFLICT",
    )
    decided = api.post(
        f"ledgers/{ledger['id']}/settlement-requests/{request['id']}/decisions",
        json={
            "expected_request_version": 1,
            "expected_settlement_version": 2,
            "approve": True,
        },
        headers=write_headers(bob_auth, epoch),
    )
    assert decided.status_code == 200, decided.json()
    assert decided.json()["data"]["approved"] is True
    assert decided.json()["data"]["settlement"]["status"] == "CANCELLED"
    assert decided.json()["data"]["request"]["status"] == "APPROVED"
    event_path = f"ledgers/{ledger['id']}/events"
    request_events = api.get(
        event_path,
        headers=bob_auth,
        params={
            "object_type": "SETTLEMENT_REQUEST",
            "object_id": request["id"],
            "sort": "created_at",
        },
    ).json()["data"]["items"]
    assert [event["event_type"] for event in request_events] == ["CREATED", "APPROVED"]
    assert [event["request_id"] for event in request_events] == [
        requested.headers["X-Request-ID"],
        decided.headers["X-Request-ID"],
    ]
    generation_events = api.get(
        event_path,
        headers=bob_auth,
        params={"object_type": "SETTLEMENT_GENERATION"},
    ).json()["data"]["items"]
    [generation_event] = generation_events
    generation_detail = api.get(
        f"{event_path}/{generation_event['id']}", headers=admin
    ).json()["data"]
    assert generation_detail["references"]["root_record_id"] == root["id"]
    assert generation_detail["facts"]["root_version"] == 2

    # Cancelling does not remove the debt; a new generation is required.
    balances = api.get(
        f"ledgers/{ledger['id']}/settlement-balances", headers=admin
    ).json()["data"]["items"][0]
    assert balances["active_settlement_count"] == 0
    assert balances["balances"][0]["balance_amount"] == "50.00"
    exit_check = api.get(
        f"ledgers/{ledger['id']}/me/membership/exit-check", headers=bob_auth
    ).json()["data"]
    assert exit_check["blockers"] == [{"code": "UNSETTLED_SOURCE_BALANCE", "count": 1}]
    regenerated = generate_settlements(
        api,
        admin,
        epoch,
        ledger["id"],
        root["id"],
        root_version=2,
        adjustment_version=1,
        settlement_version=balances["settlement_version"],
    )
    assert regenerated.status_code == 201, regenerated.json()
    assert regenerated.json()["data"]["generation_number"] == 2
    second = regenerated.json()["data"]["settlements"][0]
    rejected_request = api.post(
        f"ledgers/{ledger['id']}/settlements/{second['id']}/cancellation-requests",
        json={"reason": "再试一次"},
        headers=write_headers(admin, epoch),
    ).json()["data"]
    rejected = api.post(
        f"ledgers/{ledger['id']}/settlement-requests/{rejected_request['id']}/decisions",
        json={
            "expected_request_version": 1,
            "expected_settlement_version": rejected_request["settlement_version"],
            "approve": False,
            "reason": "我确实还没付",
        },
        headers=write_headers(bob_auth, epoch),
    )
    assert rejected.status_code == 200, rejected.json()
    assert rejected.json()["data"]["approved"] is False
    assert rejected.json()["data"]["request"]["status"] == "REJECTED"
    assert rejected.json()["data"]["settlement"]["status"] == "PENDING_PAYMENT"


@pytest.mark.parametrize("use_role_endpoint", (True, False))
def test_cancellation_request_closes_and_audits_when_initiator_loses_authority(
    api, database, use_role_endpoint
):
    alice = register(api, "alice")
    bob = register(api, "bob")
    admin, epoch, _ = login(api, "alice")
    ledger_id = new_ledger(api, admin, epoch)["id"]
    bob_auth = join_member(api, admin, epoch, ledger_id, "bob", bob["user_id"])
    root = submit_expense(
        api,
        admin,
        epoch,
        ledger_id,
        split=equal_split(alice["user_id"], bob["user_id"]),
    ).json()["data"]
    assert (
        approve(
            api, admin, epoch, ledger_id, root["id"], version=1, content_version=1
        ).status_code
        == 200
    )
    generated = generate_settlements(
        api,
        admin,
        epoch,
        ledger_id,
        root["id"],
        root_version=2,
        adjustment_version=1,
        settlement_version=0,
    )
    assert generated.status_code == 201, generated.json()
    [settlement] = generated.json()["data"]["settlements"]
    base = f"ledgers/{ledger_id}/settlements/{settlement['id']}"
    created = api.post(
        f"{base}/cancellation-requests",
        json={"reason": "核对付款"},
        headers=write_headers(admin, epoch),
    )
    assert created.status_code == 201, created.json()
    request = created.json()["data"]
    request_path = f"ledgers/{ledger_id}/settlement-requests/{request['id']}"
    [action] = pending(api, bob_auth, type="SETTLEMENT_REQUEST_DECIDE")["items"]
    assert action["object_id"] == request["id"]
    if use_role_endpoint:
        bob_member = my_membership(api, bob_auth, ledger_id)
        assert (
            set_member_role(
                api, admin, epoch, ledger_id, bob_member, "ADMIN"
            ).status_code
            == 200
        )
        alice_member = my_membership(api, admin, ledger_id)
        downgraded = set_member_role(
            api, bob_auth, epoch, ledger_id, alice_member, "MEMBER"
        )
        assert downgraded.status_code == 200, downgraded.json()
        closed_before_decision = api.get(request_path, headers=bob_auth).json()["data"]
        assert closed_before_decision["status"] == "CLOSED"
        assert closed_before_decision["version"] == request["version"] + 1
        expect_error(
            api.get(f"ledgers/{ledger_id}/closure-check", headers=admin),
            403,
            "FORBIDDEN",
        )
    else:
        # Simulate a missed invalidation to exercise the defensive decision path.
        with database.begin() as conn:
            conn.execute(
                update(Membership)
                .where(
                    Membership.ledger_id == ledger_id,
                    Membership.user_id == alice["user_id"],
                )
                .values(role="MEMBER")
            )
    assert pending(api, bob_auth, type="SETTLEMENT_REQUEST_DECIDE")["total"] == 0
    if not use_role_endpoint:
        unchanged = api.get(request_path, headers=bob_auth).json()["data"]
        assert unchanged["status"] == "PENDING"
    expect_error(
        api.post(
            f"{request_path}/decisions",
            json={
                "expected_request_version": request["version"],
                "expected_settlement_version": request["settlement_version"],
                "approve": True,
            },
            headers=write_headers(bob_auth, epoch),
        ),
        409,
        "REQUEST_STATE_CONFLICT"
        if use_role_endpoint
        else "SETTLEMENT_REQUEST_NOT_APPLICABLE",
    )
    closed = api.get(request_path, headers=bob_auth).json()["data"]
    assert closed["status"] == "CLOSED"
    assert closed["closed_reason"] == "AUTHORITY_CHANGED"
    item = api.get(base, headers=bob_auth).json()["data"]
    assert item["status"] == "PENDING_PAYMENT"
    assert item["version"] == request["settlement_version"] + 1
    events = api.get(f"{base}/events", headers=bob_auth).json()["data"]["items"]
    [closure] = [
        event for event in events if event["event_type"] == "CANCEL_SETTLEMENT_CLOSED"
    ]
    assert closure["reason"] == "AUTHORITY_CHANGED"
    event_path = f"ledgers/{ledger_id}/events"
    [event] = api.get(
        event_path,
        headers=bob_auth,
        params={
            "object_type": "SETTLEMENT_REQUEST",
            "object_id": request["id"],
            "event_type": "CLOSED",
        },
    ).json()["data"]["items"]
    detail = api.get(f"{event_path}/{event['id']}", headers=bob_auth).json()["data"]
    assert detail["result_code"] == "AUTHORITY_CHANGED"
    assert detail["references"]["settlement_id"] == settlement["id"]


def test_revocation_request_returns_to_pending_payment(api):
    alice = register(api, "alice")
    bob = register(api, "bob")
    admin, epoch, _ = login(api, "alice")
    ledger = new_ledger(api, admin, epoch)
    bob_auth = join_member(api, admin, epoch, ledger["id"], "bob", bob["user_id"])
    root = submit_expense(
        api,
        admin,
        epoch,
        ledger["id"],
        split=equal_split(alice["user_id"], bob["user_id"]),
    ).json()["data"]
    approve(api, admin, epoch, ledger["id"], root["id"], version=1, content_version=1)
    generate_settlements(
        api,
        admin,
        epoch,
        ledger["id"],
        root["id"],
        root_version=2,
        adjustment_version=1,
        settlement_version=0,
    )
    settlement = settlement_of(api, admin, ledger["id"], root["id"], bob["user_id"])
    [pay] = pending(api, bob_auth)["items"]
    assert pay["type"] == "SETTLEMENT_PAY" and pay["object_id"] == settlement["id"]
    assert pending(api, admin)["total"] == 0
    api.post(
        f"ledgers/{ledger['id']}/settlements/{settlement['id']}/payment-marks",
        json={"expected_version": 1},
        headers=write_headers(bob_auth, epoch),
    )
    requested = api.post(
        f"ledgers/{ledger['id']}/settlements/{settlement['id']}"
        "/payment-mark-revocation-requests",
        json={"reason": "误点了已付款"},
        headers=write_headers(bob_auth, epoch),
    )
    assert requested.status_code == 201, requested.json()
    request = requested.json()["data"]
    assert pending(api, bob_auth)["total"] == 0
    actions = pending(api, admin)
    assert actions["total"] == 2
    by_type = {item["type"]: item for item in actions["items"]}
    assert by_type["SETTLEMENT_RECEIVE"]["payment_mark_round"] == 1
    decision = by_type["SETTLEMENT_REQUEST_DECIDE"]
    assert decision["object_id"] == request["id"]
    assert decision["settlement_version"] == request["settlement_version"]
    expect_error(
        api.post(
            f"ledgers/{ledger['id']}/settlement-requests/{request['id']}/decisions",
            json={
                "expected_request_version": 1,
                "expected_settlement_version": request["settlement_version"],
                "approve": True,
            },
            headers=write_headers(bob_auth, epoch),
        ),
        403,
        "FORBIDDEN",
    )
    decided = api.post(
        f"ledgers/{ledger['id']}/settlement-requests/{request['id']}/decisions",
        json={
            "expected_request_version": 1,
            "expected_settlement_version": request["settlement_version"],
            "approve": True,
        },
        headers=write_headers(admin, epoch),
    )
    assert decided.status_code == 200, decided.json()
    assert decided.json()["data"]["settlement"]["status"] == "PENDING_PAYMENT"
    assert decided.json()["data"]["settlement"]["paid_at"] is None
    [new_pay] = pending(api, bob_auth)["items"]
    assert new_pay["type"] == "SETTLEMENT_PAY" and new_pay["key"] != pay["key"]
    assert new_pay["created_at"] > pay["created_at"]
    assert pending(api, admin)["total"] == 0
    cancelled = api.post(
        f"ledgers/{ledger['id']}/settlements/{settlement['id']}/cancellation-requests",
        json={"reason": "核对后重新标记"},
        headers=write_headers(admin, epoch),
    )
    assert cancelled.status_code == 201, cancelled.json()
    [cancel_decision] = pending(api, bob_auth, type="SETTLEMENT_REQUEST_DECIDE")[
        "items"
    ]
    assert cancel_decision["object_id"] == cancelled.json()["data"]["id"]
    # The next mark starts a new round; the old round cannot confirm.
    marked = api.post(
        f"ledgers/{ledger['id']}/settlements/{settlement['id']}/payment-marks",
        json={"expected_version": cancelled.json()["data"]["settlement_version"]},
        headers=write_headers(bob_auth, epoch),
    )
    assert marked.status_code == 200, marked.json()
    assert marked.json()["data"]["payment_mark_round"] == 2
    assert pending(api, bob_auth)["total"] == 0
    expect_error(
        api.post(
            f"ledgers/{ledger['id']}/settlements/{settlement['id']}/receipt-confirmations",
            json={
                "expected_version": marked.json()["data"]["version"],
                "expected_payment_round": 1,
            },
            headers=write_headers(admin, epoch),
        ),
        409,
        "PAYMENT_ROUND_MISMATCH",
    )


def test_partial_settlement_then_correction_generates_net_balances(api):
    alice = register(api, "alice")
    bob = register(api, "bob")
    carol = register(api, "carol")
    admin, epoch, _ = login(api, "alice")
    ledger = new_ledger(api, admin, epoch)
    bob_auth = join_member(api, admin, epoch, ledger["id"], "bob", bob["user_id"])
    carol_auth = join_member(api, admin, epoch, ledger["id"], "carol", carol["user_id"])
    root = submit_expense(
        api,
        admin,
        epoch,
        ledger["id"],
        amount="180.00",
        split=equal_split(alice["user_id"], bob["user_id"], carol["user_id"]),
    ).json()["data"]
    approve(api, admin, epoch, ledger["id"], root["id"], version=1, content_version=1)
    generate_settlements(
        api,
        admin,
        epoch,
        ledger["id"],
        root["id"],
        root_version=2,
        adjustment_version=1,
        settlement_version=0,
    )
    bob_settlement = settlement_of(api, admin, ledger["id"], root["id"], bob["user_id"])
    carol_settlement = settlement_of(
        api, admin, ledger["id"], root["id"], carol["user_id"]
    )
    # Bob completes 60, Carol's 60 is cancelled.
    api.post(
        f"ledgers/{ledger['id']}/settlements/{bob_settlement['id']}/payment-marks",
        json={"expected_version": 1},
        headers=write_headers(bob_auth, epoch),
    )
    api.post(
        f"ledgers/{ledger['id']}/settlements/{bob_settlement['id']}/receipt-confirmations",
        json={"expected_version": 2, "expected_payment_round": 1},
        headers=write_headers(admin, epoch),
    )
    request = api.post(
        f"ledgers/{ledger['id']}/settlements/{carol_settlement['id']}/cancellation-requests",
        json={"reason": "先取消待付款单"},
        headers=write_headers(admin, epoch),
    ).json()["data"]
    api.post(
        f"ledgers/{ledger['id']}/settlement-requests/{request['id']}/decisions",
        json={
            "expected_request_version": 1,
            "expected_settlement_version": request["settlement_version"],
            "approve": True,
        },
        headers=write_headers(carol_auth, epoch),
    )
    # Correction to 171 cannot pass while a settlement is active; none are now.
    correction = correct(
        api,
        admin,
        epoch,
        ledger["id"],
        root["id"],
        target="171.00",
        reason="重新核对",
        root_version=2,
        adjustment_version=1,
    )
    assert correction.status_code == 201, correction.json()
    approved = approve(
        api,
        admin,
        epoch,
        ledger["id"],
        correction.json()["data"]["id"],
        version=1,
        content_version=1,
    )
    assert approved.status_code == 200, approved.json()
    balances = api.get(
        f"ledgers/{ledger['id']}/settlement-balances", headers=admin
    ).json()["data"]["items"][0]
    by_user = {item["user_id"]: item["balance_amount"] for item in balances["balances"]}
    assert by_user[bob["user_id"]] == "-3.00"
    assert by_user[carol["user_id"]] == "57.00"
    next_round = generate_settlements(
        api,
        admin,
        epoch,
        ledger["id"],
        root["id"],
        root_version=2,
        adjustment_version=2,
        settlement_version=balances["settlement_version"],
    )
    assert next_round.status_code == 201, next_round.json()
    planned = {
        (item["payer_user_id"], item["payee_user_id"]): item["amount"]
        for item in next_round.json()["data"]["settlements"]
    }
    assert planned == {
        (alice["user_id"], bob["user_id"]): "3.00",
        (carol["user_id"], alice["user_id"]): "57.00",
    }


def create_budget(
    api,
    auth,
    epoch,
    ledger_id,
    *,
    limit="100.00",
    category=None,
    start="2026-12-01T00:00:00+08:00",
    end="2027-01-01T00:00:00+08:00",
    key=None,
):
    return api.post(
        f"ledgers/{ledger_id}/budgets",
        json={
            "category_code": category,
            "start_at": start,
            "end_at": end,
            "limit_amount": limit,
        },
        headers=write_headers(auth, epoch, key),
    )


def approved_expense(
    api,
    auth,
    epoch,
    ledger_id,
    *,
    amount,
    occurred,
    category="EXPENSE_FOOD",
    split,
    approver=None,
):
    created = submit_expense(
        api,
        auth,
        epoch,
        ledger_id,
        amount=amount,
        occurred=occurred,
        split=split,
    )
    assert created.status_code == 201, created.json()
    record = created.json()["data"]
    if category != "EXPENSE_FOOD":
        edited = api.patch(
            f"ledgers/{ledger_id}/records/{record['id']}",
            json={"expected_version": 1, "category_code": category},
            headers=write_headers(auth, epoch),
        )
        assert edited.status_code == 200, edited.json()
        record = edited.json()["data"]
    approved = approve(
        api,
        approver or auth,
        epoch,
        ledger_id,
        record["id"],
        version=record["version"],
        content_version=record["content_version"],
    )
    assert approved.status_code == 200, approved.json()
    return approved.json()["data"]


def test_budget_thresholds_and_management(api, monkeypatch):
    monkeypatch.setattr(budgets, "now_utc", lambda: datetime(2026, 12, 1, tzinfo=UTC))
    alice = register(api, "alice")
    bob = register(api, "bob")
    admin, epoch, _ = login(api, "alice")
    ledger = new_ledger(api, admin, epoch)
    bob_auth = join_member(api, admin, epoch, ledger["id"], "bob", bob["user_id"])

    created = create_budget(api, admin, epoch, ledger["id"], key=uuid4())
    assert created.status_code == 201, created.json()
    budget = created.json()["data"]
    assert budget["limit_amount"] == "100.00"
    assert budget["usage"]["used_amount"] == "0.00"
    assert budget["enabled"] is True
    expect_error(
        create_budget(api, admin, epoch, ledger["id"], key=uuid4()),
        409,
        "BUDGET_PERIOD_OVERLAP",
    )
    expect_error(
        create_budget(api, bob_auth, epoch, ledger["id"], key=uuid4()),
        403,
        "FORBIDDEN",
    )
    category_budget = create_budget(
        api, admin, epoch, ledger["id"], category="EXPENSE_FOOD", key=uuid4()
    )
    assert category_budget.status_code == 201, category_budget.json()
    expect_error(
        create_budget(
            api,
            admin,
            epoch,
            ledger["id"],
            category="EXPENSE_FOOD",
            start="2026-12-15T00:00:00+08:00",
            end="2027-01-15T00:00:00+08:00",
            key=uuid4(),
        ),
        409,
        "BUDGET_PERIOD_OVERLAP",
    )

    approved_expense(
        api,
        admin,
        epoch,
        ledger["id"],
        amount="80.00",
        occurred="2026-12-10T12:00:00+08:00",
        split=equal_split(alice["user_id"]),
    )
    alerts = api.get(f"ledgers/{ledger['id']}/budget-alerts", headers=admin).json()[
        "data"
    ]
    thresholds = {
        item["budget_id"]: item["highest_recorded_threshold"]
        for item in alerts["items"]
    }
    assert thresholds[budget["id"]] == "REACHED_80"
    assert thresholds[category_budget.json()["data"]["id"]] == "REACHED_80"
    assert alerts["items"][0]["events"][0]["usage_amount"] == "80.00"

    approved_expense(
        api,
        admin,
        epoch,
        ledger["id"],
        amount="20.01",
        occurred="2026-12-11T12:00:00+08:00",
        split=equal_split(alice["user_id"]),
    )
    alerts = api.get(f"ledgers/{ledger['id']}/budget-alerts", headers=admin).json()[
        "data"
    ]
    assert alerts["total"] == 2
    whole = next(item for item in alerts["items"] if item["budget_id"] == budget["id"])
    assert {item["threshold"] for item in whole["events"]} == {
        "REACHED_80",
        "EXCEEDED_100",
    }
    # Repeated evaluation does not duplicate threshold events.
    updated = api.patch(
        f"ledgers/{ledger['id']}/budgets/{budget['id']}",
        json={"expected_version": 1, "limit_amount": "100.01"},
        headers=write_headers(admin, epoch),
    )
    assert updated.status_code == 200, updated.json()
    alerts = api.get(
        f"ledgers/{ledger['id']}/budget-alerts",
        headers=admin,
        params={"budget_id": budget["id"], "threshold": "EXCEEDED_100"},
    ).json()["data"]
    assert alerts["total"] == 1
    [whole] = alerts["items"]
    assert len(whole["events"]) == 2
    assert whole["highest_recorded_threshold"] == "EXCEEDED_100"
    assert whole["budget"]["usage"]["level"] == "WARNING"
    listed = api.get(f"ledgers/{ledger['id']}/budgets", headers=bob_auth).json()["data"]
    assert listed["total"] == 2
    whole = next(item for item in listed["items"] if item["id"] == budget["id"])
    assert whole["usage"]["used_amount"] == "100.01"
    assert whole["version"] == 2
    expect_error(
        api.patch(
            f"ledgers/{ledger['id']}/budgets/{budget['id']}",
            json={"expected_version": 1, "limit_amount": "50.00"},
            headers=write_headers(admin, epoch),
        ),
        409,
        "VERSION_CONFLICT",
    )
    disabled = api.post(
        f"ledgers/{ledger['id']}/budgets/{budget['id']}/disablings",
        json={"expected_version": 2},
        headers=write_headers(admin, epoch),
    )
    assert disabled.status_code == 200, disabled.json()
    assert disabled.json()["data"]["enabled"] is False
    repeated = api.post(
        f"ledgers/{ledger['id']}/budgets/{budget['id']}/disablings",
        json={"expected_version": 3},
        headers=write_headers(admin, epoch),
    )
    assert repeated.status_code == 200, repeated.json()
    assert repeated.json()["data"]["version"] == 3
    event_path = f"ledgers/{ledger['id']}/events"
    history = api.get(
        event_path,
        headers=bob_auth,
        params={"object_type": "BUDGET", "object_id": budget["id"]},
    ).json()["data"]["items"]
    assert len(history) == 5
    assert {event["event_type"] for event in history} == {
        "CREATED",
        "LIMIT_CHANGED",
        "THRESHOLD_REACHED",
        "DISABLED",
    }
    thresholds = [
        event for event in history if event["event_type"] == "THRESHOLD_REACHED"
    ]
    assert all(
        event["actor_user_id"] is None and event["system_actor"] == "BUDGET_EVALUATOR"
        for event in thresholds
    )
    snapshots = [
        api.get(f"{event_path}/{event['id']}", headers=bob_auth).json()["data"]
        for event in thresholds
    ]
    assert {event["facts"]["threshold"] for event in snapshots} == {
        "REACHED_80",
        "EXCEEDED_100",
    }
    assert all(
        event["facts"]["limit_amount"] == "100.00" and event["version_after"] == 1
        for event in snapshots
    )
    expect_error(
        api.patch(
            f"ledgers/{ledger['id']}/budgets/{budget['id']}",
            json={"expected_version": 3, "limit_amount": "50.00"},
            headers=write_headers(admin, epoch),
        ),
        409,
        "BUDGET_DISABLED",
    )


def test_concurrent_reviews_record_combined_budget_threshold(api, monkeypatch):
    alice = register(api, "alice")
    admin, epoch, _ = login(api, "alice")
    second_session, _, _ = login(api, "alice")
    ledger_id = new_ledger(api, admin, epoch)["id"]
    monkeypatch.setattr(budgets, "now_utc", lambda: datetime(2026, 12, 1, tzinfo=UTC))
    assert create_budget(api, admin, epoch, ledger_id).status_code == 201
    submitted = [
        submit_expense(
            api,
            admin,
            epoch,
            ledger_id,
            amount="45.00",
            occurred="2026-12-01T12:00:00+08:00",
            split=equal_split(alice["user_id"]),
        ).json()["data"]["id"]
        for _ in range(2)
    ]
    evaluated = Event()
    second_started = Event()
    allow_commit = Event()
    original_evaluate = budgets.evaluate_ledger_budgets
    original_lock = access.lock_ledger

    def pause_first_evaluation(db, target):
        original_evaluate(db, target)
        if not evaluated.is_set():
            evaluated.set()
            assert allow_commit.wait(5)

    def observe_second_lock_attempt(db, target, *, read=False):
        if evaluated.is_set():
            second_started.set()
        return original_lock(db, target, read=read)

    monkeypatch.setattr(budgets, "evaluate_ledger_budgets", pause_first_evaluation)
    monkeypatch.setattr(access, "lock_ledger", observe_second_lock_attempt)
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(
            approve,
            api,
            admin,
            epoch,
            ledger_id,
            submitted[0],
            version=1,
            content_version=1,
        )
        try:
            assert evaluated.wait(5)
            second = pool.submit(
                approve,
                api,
                second_session,
                epoch,
                ledger_id,
                submitted[1],
                version=1,
                content_version=1,
            )
            assert second_started.wait(5)
        finally:
            allow_commit.set()
        for future in (first, second):
            response = future.result(timeout=5)
            assert response.status_code == 200, response.json()

    alerts = api.get(f"ledgers/{ledger_id}/budget-alerts", headers=admin).json()["data"]
    [group] = alerts["items"]
    [event] = group["events"]
    assert event["threshold"] == "REACHED_80"
    assert event["usage_amount"] == "90.00"


def test_budget_job_evaluates_new_period_without_read_side_effects(
    api, database, monkeypatch
):
    alice = register(api, "alice")
    admin, epoch, _ = login(api, "alice")
    ledger_id = new_ledger(api, admin, epoch)["id"]
    clock = datetime(2026, 11, 30, 15, 59, tzinfo=UTC)
    monkeypatch.setattr(budgets, "now_utc", lambda: clock)
    assert create_budget(api, admin, epoch, ledger_id).status_code == 201
    approved_expense(
        api,
        admin,
        epoch,
        ledger_id,
        amount="100.01",
        occurred="2026-12-01T00:00:00+08:00",
        split=equal_split(alice["user_id"]),
    )
    service = budgets.BudgetService(sessionmaker(database))
    service.evaluate_current()
    clock += timedelta(minutes=1)
    path = f"ledgers/{ledger_id}/budget-alerts"
    assert api.get(path, headers=admin).json()["data"]["total"] == 0
    service.evaluate_current()
    service.evaluate_current()
    [group] = api.get(path, headers=admin).json()["data"]["items"]
    assert {event["threshold"] for event in group["events"]} == {
        "REACHED_80",
        "EXCEEDED_100",
    }


def test_statistics_summary_categories_members_and_series(api):
    alice = register(api, "alice")
    bob = register(api, "bob")
    admin, epoch, _ = login(api, "alice")
    ledger = new_ledger(api, admin, epoch)
    bob_auth = join_member(api, admin, epoch, ledger["id"], "bob", bob["user_id"])
    approved_expense(
        api,
        admin,
        epoch,
        ledger["id"],
        amount="70.00",
        occurred="2026-11-10T12:00:00+08:00",
        category="EXPENSE_OTHER",
        split=equal_split(alice["user_id"]),
    )
    approved_expense(
        api,
        admin,
        epoch,
        ledger["id"],
        amount="100.00",
        occurred="2026-12-10T12:00:00+08:00",
        split=equal_split(alice["user_id"], bob["user_id"]),
    )
    approved_expense(
        api,
        bob_auth,
        epoch,
        ledger["id"],
        amount="50.00",
        occurred="2026-12-12T12:00:00+08:00",
        category="EXPENSE_TRANSPORT",
        split=equal_split(bob["user_id"]),
        approver=admin,
    )
    income = api.post(
        f"ledgers/{ledger['id']}/records",
        json={
            "entry_type": "INCOME",
            "amount": "30.00",
            "category_code": "INCOME_BONUS",
            "occurred_at": "2026-12-15T12:00:00+08:00",
        },
        headers=write_headers(admin, epoch),
    ).json()["data"]
    approve(api, admin, epoch, ledger["id"], income["id"], version=1, content_version=1)
    # Pending records do not count.
    submit_expense(
        api,
        admin,
        epoch,
        ledger["id"],
        amount="999.00",
        occurred="2026-12-16T12:00:00+08:00",
        split=equal_split(alice["user_id"]),
    )

    period = {
        "start_at": "2026-11-01T00:00:00+08:00",
        "end_at": "2027-01-01T00:00:00+08:00",
    }
    summary = api.get(
        f"ledgers/{ledger['id']}/statistics/summary", headers=admin, params=period
    ).json()["data"]
    assert summary["income_amount"] == "30.00"
    assert summary["expense_amount"] == "220.00"
    assert summary["net_amount"] == "-190.00"
    assert summary["approved_source_count"] == 4
    assert summary["approved_correction_count"] == 0
    december = api.get(
        f"ledgers/{ledger['id']}/statistics/summary",
        headers=admin,
        params={**period, "start_at": "2026-12-01T00:00:00+08:00"},
    ).json()["data"]
    assert december["expense_amount"] == "150.00"
    assert december["income_amount"] == "30.00"
    expect_error(
        api.get(
            f"ledgers/{ledger['id']}/statistics/summary",
            headers=admin,
            params={
                "start_at": "2026-12-02T00:00:00+08:00",
                "end_at": "2026-12-01T00:00:00+08:00",
            },
        ),
        422,
        "VALIDATION_ERROR",
    )
    categories = api.get(
        f"ledgers/{ledger['id']}/statistics/categories", headers=admin, params=period
    ).json()["data"]["items"]
    by_code = {
        (item["entry_type"], item["category_code"]): item["amount"]
        for item in categories
    }
    assert by_code == {
        ("EXPENSE", "EXPENSE_FOOD"): "100.00",
        ("EXPENSE", "EXPENSE_OTHER"): "70.00",
        ("EXPENSE", "EXPENSE_TRANSPORT"): "50.00",
        ("INCOME", "INCOME_BONUS"): "30.00",
    }
    members = api.get(
        f"ledgers/{ledger['id']}/statistics/members", headers=admin, params=period
    ).json()["data"]["items"]
    by_user = {item["user_id"]: item for item in members}
    assert by_user[alice["user_id"]]["advanced_expense_amount"] == "170.00"
    assert by_user[alice["user_id"]]["shared_expense_amount"] == "120.00"
    assert by_user[alice["user_id"]]["income_amount"] == "30.00"
    assert by_user[alice["user_id"]]["source_count"] == 3
    assert by_user[bob["user_id"]]["advanced_expense_amount"] == "50.00"
    assert by_user[bob["user_id"]]["shared_expense_amount"] == "100.00"
    assert by_user[bob["user_id"]]["income_amount"] == "0.00"
    assert by_user[bob["user_id"]]["source_count"] == 2
    series = api.get(
        f"ledgers/{ledger['id']}/statistics/time-series",
        headers=admin,
        params={**period, "bucket": "MONTH"},
    ).json()["data"]["items"]
    assert [
        (item["period"], item["income_amount"], item["expense_amount"])
        for item in series
    ] == [("2026-11", "0.00", "70.00"), ("2026-12", "30.00", "150.00")]
    daily = api.get(
        f"ledgers/{ledger['id']}/statistics/time-series",
        headers=admin,
        params={**period, "start_at": "2026-11-10T09:00:00+08:00", "page_size": 1},
    ).json()["data"]
    assert daily["total"] == 4 and daily["has_next"]
    [first_day] = daily["items"]
    assert first_day["period"] == "2026-11-10"
    assert first_day["start_at"] == "2026-11-10T01:00:00Z"
