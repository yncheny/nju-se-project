"""Responsive NiceGUI demonstration client for the shared ledger."""

import json
from collections.abc import Awaitable, Callable
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from fastapi import Request
from nicegui import ui

from .browser_session import COOKIE, BrowserSession, sessions
from .client import ApiError, LedgerApi, Submission

ZONE = ZoneInfo("Asia/Shanghai")
STATUS = {
    "OPEN": "开放",
    "CLOSED": "已关闭",
    "ADMIN": "管理员",
    "MEMBER": "成员",
    "PENDING_REVIEW": "待审核",
    "APPROVED": "已通过",
    "REJECTED": "已驳回",
    "WITHDRAWN": "已撤回",
    "VOIDED": "已作废",
    "PENDING_PAYMENT": "待付款",
    "PENDING_RECEIPT": "待确认收款",
    "COMPLETED": "已完成",
    "CANCELLED": "已取消",
}
PENDING = {
    "INVITATION_ACCEPT": "账本邀请",
    "INVITATION_REVIEW": "审核加入申请",
    "RECORD_CONFIRM": "确认收支修改",
    "RECORD_REVIEW": "审核收支",
    "SETTLEMENT_PAY": "标记付款",
    "SETTLEMENT_RECEIVE": "确认收款",
    "SETTLEMENT_REQUEST_DECIDE": "处理结算申请",
}


def local_time(value: str) -> str:
    return datetime.fromisoformat(value).astimezone(ZONE).strftime("%Y-%m-%d %H:%M")


def month_period() -> dict[str, str]:
    start = datetime.now(ZONE).replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    end = start.replace(
        year=start.year + (start.month == 12), month=start.month % 12 + 1
    )
    return {"start_at": start.isoformat(), "end_at": end.isoformat()}


def card():
    return ui.card().classes("ledger-card")


def heading(text: str):
    return ui.label(text).classes("ledger-section")


class LedgerPage:
    """One controller per browser tab; no global account, token or selected ledger."""

    def __init__(self) -> None:
        self.api = LedgerApi()
        self.user = None
        self.ledger_id = None
        self.busy = False
        self.session_id = None
        self.root = ui.column().classes("ledger-shell gap-4")

    async def remember_browser(self, result) -> None:
        session = BrowserSession(
            result["session_token"],
            self.api.epoch,
            datetime.fromisoformat(result["session"]["absolute_expires_at"]),
        )
        try:
            session_id, ticket = sessions.issue(session)
        except OverflowError as exc:
            raise ApiError("登录会话过多，请稍后重试。") from exc
        try:
            ok = await ui.run_javascript(
                f'return (await fetch("/_ledger/session", {{method: "POST", '
                f"headers: {json.dumps({'X-Ledger-Session-Ticket': ticket})}}})).ok",
                timeout=5,
            )
            if not ok:
                raise ApiError("浏览器未能保存登录，请重试。")
        except TimeoutError as exc:
            sessions.revoke(session_id)
            raise ApiError("浏览器未能保存登录，请重试。") from exc
        except Exception:
            sessions.revoke(session_id)
            raise
        self.session_id = session_id

    def forget(self) -> None:
        sessions.revoke(self.session_id)
        self.session_id = None
        self.api.clear()
        self.user = self.ledger_id = None

    async def restore(self, session_id: str | None) -> None:
        session = sessions.get(session_id)
        if session is None:
            await self.login()
            return
        self.session_id = session_id
        self.api.token, self.api.epoch = session.token, session.epoch
        try:
            self.user = await self.api.call("me")
            await self.home()
        except ApiError as exc:
            if exc.status == 401:
                self.forget()
                await self.login()
            else:
                self.root.clear()
                with self.root:
                    ui.label(str(exc))

    def action(self, function: Callable[[], Awaitable[None]]):
        async def run():
            if self.busy:
                return
            self.busy = True
            try:
                with self.root:
                    if (
                        self.session_id is not None
                        and sessions.get(self.session_id) is None
                    ):
                        raise ApiError("登录已失效，请重新登录。", 401)
                    await function()
            except ApiError as exc:
                ui.notify(str(exc), type="warning")
                if exc.status == 401 and self.user is not None:
                    self.forget()
                    await self.login()
            finally:
                self.busy = False

        return run

    def frame(self, active: str, add=None) -> None:
        self.root.clear()
        with self.root:
            with ui.row().classes("w-full items-center justify-between"):
                ui.button(icon="person", on_click=self.action(self.profile)).props(
                    "flat round"
                ).classes("bg-[#eaf2ff]")
                heading("共享记账")
                if add is None:
                    ui.element("div").classes("w-10")
                else:
                    button = (
                        ui.button(icon="add", on_click=self.action(add))
                        .props("round unelevated")
                        .style("background:#ffaa50;color:#1c1c1e")
                    )
                    button.mark(
                        "create-book" if add == self.create_book else "new-record"
                    )
            with ui.row().classes(
                "ledger-nav fixed bottom-0 left-0 right-0 z-10 justify-center gap-2 p-3"
            ):
                for name, icon, handler in (
                    ("首页", "home", self.home),
                    ("账本", "menu_book", self.books),
                    ("我的", "person_outline", self.profile),
                ):
                    ui.button(name, icon=icon, on_click=self.action(handler)).props(
                        "flat stack"
                    ).classes("w-24 " + ("chosen" if name == active else ""))

    async def login(self, register: bool = False) -> None:
        self.root.clear()
        with self.root, ui.column().classes("ledger-login items-center gap-3"):
            with ui.element("div").classes("ledger-logo"):
                ui.icon("menu_book", size="32px")
            ui.label("共享记账").classes("ledger-hero")
            ui.label("共同的生活，一笔一笔记清楚。").classes("ledger-muted")
            with card():
                try:
                    policies = await self.api.call("auth/policies")
                except ApiError as exc:
                    ui.label(str(exc))
                    ui.button("重试", on_click=self.action(self.login))
                    return
                username = ui.input("用户名").props("outlined").classes("w-full")
                password = (
                    ui.input("密码", password=True, password_toggle_button=True)
                    .props("outlined")
                    .classes("w-full")
                )
                confirmation = (
                    ui.input("确认密码", password=True, password_toggle_button=True)
                    .props("outlined")
                    .classes("w-full")
                    if register
                    else None
                )
                with ui.row().classes("ledger-consent w-full items-center"):
                    agreed = ui.checkbox("我已阅读并同意").props("dense size=xs")
                    for title in ("用户协议", "隐私政策"):
                        with ui.dialog() as dialog, card():
                            heading(title)
                            ui.label("此入口仅用于课程演示，暂无正式文本。")
                            ui.button("关闭", on_click=dialog.close)
                        ui.button(f"《{title}》", on_click=dialog.open).props(
                            "flat dense"
                        ).classes("ledger-consent-link")
                submission = Submission()

                async def submit():
                    if not agreed.value or not username.value or not password.value:
                        ui.notify("请填写账号、密码并勾选同意。", type="warning")
                        return
                    body = {
                        "username": username.value,
                        "password": password.value,
                        "agreements": {
                            "accepted": True,
                            "user_agreement_version": policies["user_agreement"][
                                "version"
                            ],
                            "privacy_policy_version": policies["privacy_policy"][
                                "version"
                            ],
                        },
                    }
                    if confirmation is not None:
                        body["password_confirmation"] = confirmation.value
                        await self.api.call(
                            "auth/register",
                            "POST",
                            body=body,
                            key=submission.key_for(body),
                        )
                        ui.notify("注册成功，请登录。", type="positive")
                        await self.login()
                    else:
                        result = await self.api.call("auth/login", "POST", body=body)
                        self.api.token = result["session_token"]
                        try:
                            await self.remember_browser(result)
                        except ApiError:
                            try:
                                await self.api.call("auth/logout", "POST")
                            except ApiError:
                                pass
                            self.forget()
                            raise
                        self.user = result["user"]
                        password.set_value("")
                        await self.home()

                ui.button(
                    "注册" if register else "登录", on_click=self.action(submit)
                ).classes("w-full")

            async def toggle():
                await self.login(not register)

            ui.button(
                "返回登录" if register else "立即注册", on_click=self.action(toggle)
            ).props("flat")

    async def home(self) -> None:
        data = await self.api.call("ledgers", params={"page_size": 3})
        actions = await self.api.call("me/pending-actions", params={"page_size": 8})
        self.frame("首页", self.create_book)
        with self.root:
            ui.label(f"你好，{self.user['nickname']}").classes("ledger-title")
            ui.label("共同的生活，一笔一笔记清楚。").classes("ledger-muted")
            heading("我的账本")
            self.book_cards(data["items"])
            if data["has_next"]:
                ui.button("查看全部账本", on_click=self.action(self.books)).props(
                    "flat"
                )
            heading(f"待处理 · {actions['total']}")
            self.action_cards(actions["items"])
            if actions["has_next"]:
                ui.button(
                    "查看全部待处理", on_click=self.action(self.all_pending)
                ).props("flat")

    def book_cards(self, books) -> None:
        if not books:
            ui.label("暂无账本，可点击右上角创建。").classes("ledger-muted")
        for book in books:
            ledger_id = book["id"]
            with card(), ui.row().classes("w-full items-center justify-between"):
                with ui.column().classes("gap-1"):
                    heading(book["name"])
                    ui.label(
                        f"{book['active_member_count']} 位成员 · {STATUS[book['status']]}"
                    ).classes("ledger-muted")
                ui.label(STATUS[book["my_membership"]["role"]]).classes("ledger-tag")
                ui.button(
                    "打开",
                    icon="chevron_right",
                    on_click=self.action(lambda target=ledger_id: self.book(target)),
                ).props("flat")

    async def books(self, page: int = 1) -> None:
        data = await self.api.call("ledgers", params={"page": page})
        self.frame("账本", self.create_book)
        with self.root:
            ui.label("我的账本").classes("ledger-title")
            self.book_cards(data["items"])
            self.pager(page, data, self.books)

    def pager(self, page, data, navigate) -> None:
        with ui.row():
            if page > 1:
                ui.button(
                    "上一页", on_click=self.action(lambda: navigate(page - 1))
                ).props("flat")
            if data["has_next"]:
                ui.button(
                    "下一页", on_click=self.action(lambda: navigate(page + 1))
                ).props("flat")

    async def all_pending(self, page: int = 1) -> None:
        data = await self.api.call("me/pending-actions", params={"page": page})
        self.frame("首页")
        with self.root:
            heading(f"待处理 · {data['total']}")
            self.action_cards(data["items"])
            self.pager(page, data, self.all_pending)

    async def create_book(self) -> None:
        submission = Submission()
        with ui.dialog() as dialog, card():
            heading("新建账本")
            name = ui.input("账本名称").classes("w-full")
            description = ui.input("描述（可选）").classes("w-full")

            async def submit():
                body = {"name": name.value, "description": description.value or None}
                result = await self.api.call(
                    "ledgers", "POST", body=body, key=submission.key_for(body)
                )
                dialog.close()
                await self.book(result["id"])

            ui.button("创建", on_click=self.action(submit)).mark("submit-book")
        dialog.open()

    async def profile(self) -> None:
        profile = await self.api.call("me")
        self.frame("我的")
        with self.root, card():
            ui.icon("account_circle", size="72px").classes("text-primary")
            heading(profile["nickname"])
            ui.label(f"用户 ID：{profile['id']}").classes("break-all ledger-muted")

            async def logout():
                sessions.revoke(self.session_id)
                try:
                    await self.api.call("auth/logout", "POST")
                except ApiError as exc:
                    ui.notify(
                        f"已从此页面退出；后端会话未确认撤销：{exc}", type="warning"
                    )
                self.forget()
                ui.run_javascript(
                    'void fetch("/_ledger/session/clear", {method: "POST", '
                    'headers: {"X-Ledger-Session-Clear": "1"}}).catch(() => {})'
                )
                await self.login()

            ui.button("退出登录", color="negative", on_click=self.action(logout)).props(
                "flat"
            )

    async def book(
        self,
        ledger_id: str,
        tab: str = "收支记录",
        page: int = 1,
        search: str = "",
        entry: str | None = None,
    ) -> None:
        base = f"ledgers/{ledger_id}"
        book = await self.api.call(base)
        self.ledger_id = ledger_id
        totals = await self.api.call(
            f"{base}/statistics/summary", params=month_period()
        )
        self.frame("账本", self.new_record if book["status"] == "OPEN" else None)
        with self.root:
            with ui.row().classes("items-center"):
                ui.label(book["name"]).classes("ledger-title")
                ui.label(STATUS[book["my_membership"]["role"]]).classes("ledger-tag")
            ui.label(
                f"{book['active_member_count']} 位成员 · {book['description'] or STATUS[book['status']]}"
            ).classes("ledger-muted")
            with card():
                heading("本月概览")
                with ui.row().classes("w-full justify-between"):
                    for name, key in (
                        ("本月支出", "expense_amount"),
                        ("本月收入", "income_amount"),
                    ):
                        with ui.column().classes("gap-0"):
                            ui.label(name).classes("ledger-muted")
                            ui.label(f"¥ {totals[key]}").classes("ledger-title")
                ui.label(f"仅计已审核记录 · 净额 ¥ {totals['net_amount']}").classes(
                    "ledger-muted"
                )
            with ui.row().classes("w-full justify-around gap-0"):
                for shortcut in ("预算与统计", "分摊与结算", "账本日志"):
                    ui.button(
                        shortcut,
                        on_click=self.action(
                            lambda target=shortcut: self.book(ledger_id, target)
                        ),
                    ).props("flat dense")
            pages = ["收支记录", "待处理", "成员"]
            view = ui.select(
                pages, value=tab if tab in pages else None, label="账本视图"
            ).classes("w-44")
            view.on_value_change(
                lambda event: self.action(lambda: self.book(ledger_id, event.value))()
            )

            async def next_page(index):
                await self.book(ledger_id, tab, index, search, entry)

            match tab:
                case "待处理":
                    data = await self.api.call(
                        "me/pending-actions",
                        params={"ledger_id": ledger_id, "page": page},
                    )
                    self.action_cards(data["items"])
                case "成员":
                    data = await self.members(base, book, page)
                case "分摊与结算":
                    data = await self.settlements(base, page)
                case "账本日志":
                    data = await self.api.call(f"{base}/events", params={"page": page})
                    for event in data["items"]:
                        with card():
                            heading(event["summary"])
                            ui.label(local_time(event["created_at"])).classes(
                                "ledger-muted"
                            )
                case "预算与统计":
                    data = await self.api.call(f"{base}/budgets", params={"page": page})
                    heading("预算")
                    for budget in data["items"]:
                        with card():
                            heading(budget["category_code"] or "整账本预算")
                            ui.label(
                                f"已用 ¥ {budget['usage']['used_amount']} / ¥ {budget['limit_amount']}"
                            )
                case _:
                    data = await self.records(base, ledger_id, page, search, entry)
            if not data["items"] and tab != "待处理":
                ui.label("暂无数据").classes("ledger-muted")
            self.pager(page, data, next_page)

    async def records(self, base, ledger_id, page, search, entry):
        params = {"page": page}
        if search:
            params["q"] = search
        if entry:
            params["entry_type"] = entry
        data = await self.api.call(f"{base}/records", params=params)
        with ui.row().classes("w-full items-end"):
            term = ui.input("搜索记录说明", value=search).classes("grow")
            filter_type = ui.select(
                {"ALL": "全部", "EXPENSE": "支出", "INCOME": "收入"},
                value=entry or "ALL",
            )

            async def filter_records():
                await self.book(
                    ledger_id,
                    search=term.value,
                    entry=None if filter_type.value == "ALL" else filter_type.value,
                )

            ui.button("筛选", icon="tune", on_click=self.action(filter_records)).props(
                "flat"
            )
        for row in data["items"]:
            with card(), ui.row().classes("w-full items-center justify-between"):
                with ui.column().classes("gap-0"):
                    heading(
                        row["note"]
                        or ("支出" if row["entry_type"] == "EXPENSE" else "收入")
                    )
                    ui.label(local_time(row["occurred_at"])).classes("ledger-muted")
                with ui.column().classes("gap-0 items-end"):
                    sign = "−" if row["entry_type"] == "EXPENSE" else "+"
                    ui.label(f"{sign} ¥ {row['amount']}")
                    ui.label(STATUS[row["status"]]).classes("ledger-muted")
                ui.button(
                    "详情",
                    on_click=self.action(
                        lambda row=row: self.record_detail(base, row["id"])
                    ),
                ).props("flat")
        return data

    async def members(self, base, book, page):
        data = await self.api.call(f"{base}/members", params={"page": page})
        if book["my_membership"]["role"] == "ADMIN" and book["status"] == "OPEN":
            ui.button(
                "邀请成员",
                icon="person_add",
                on_click=self.action(lambda: self.invite_member(base)),
            ).props("flat")
        for member in data["items"]:
            with card(), ui.row().classes("items-center w-full justify-between"):
                heading(member["nickname"])
                ui.label(STATUS[member["role"]]).classes("ledger-tag")
        return data

    async def invite_member(self, base):
        submission = Submission()
        with ui.dialog() as dialog, card():
            heading("邀请成员")
            user_id = ui.input("受邀者用户 ID（可在其「我的」页查看）").classes(
                "w-full"
            )

            async def submit():
                body = {"invitee_user_id": user_id.value.strip()}
                await self.api.call(
                    f"{base}/invitations",
                    "POST",
                    body=body,
                    key=submission.key_for(body),
                )
                dialog.close()
                ui.notify("邀请已发出。", type="positive")

            ui.button("发送邀请", on_click=self.action(submit))
        dialog.open()

    async def new_record(self):
        ledger_id = self.ledger_id
        base = f"ledgers/{ledger_id}"
        categories = (await self.api.call(f"{base}/record-categories"))["items"]
        members = (await self.api.call(f"{base}/members", params={"page_size": 100}))[
            "items"
        ]
        names = {member["user_id"]: member["nickname"] for member in members}
        me = self.user["id"]
        submission = Submission()

        def options(entry_type):
            return {
                row["code"]: row["label"]
                for row in categories
                if row["entry_type"] == entry_type
            }

        with ui.dialog() as dialog, card():
            heading("新记一笔")
            entry = ui.select(
                {"EXPENSE": "支出", "INCOME": "收入"}, value="EXPENSE"
            ).classes("w-full")
            category = ui.select(
                options("EXPENSE"), label="类别", value=next(iter(options("EXPENSE")))
            ).classes("w-full")
            amount = ui.input("金额（元）").props("inputmode=decimal").classes("w-full")
            occurred = (
                ui.input(
                    "发生时间（北京时间）",
                    value=datetime.now(ZONE).strftime("%Y-%m-%dT%H:%M"),
                )
                .props("type=datetime-local")
                .classes("w-full")
            )
            note = ui.input("说明（可选）").classes("w-full")
            people = (
                ui.select(
                    names, value=[me], label="均摊成员（付款人须参与）", multiple=True
                )
                .props("use-chips")
                .classes("w-full")
            )
            preview = ui.label("").classes("ledger-muted whitespace-pre-line")

            def change_entry(event):
                choices = options(event.value)
                category.set_options(choices, value=next(iter(choices)))
                people.set_visibility(event.value == "EXPENSE")
                preview.set_text("")

            entry.on_value_change(change_entry)

            def split():
                return {
                    "mode": "EQUAL",
                    "members": [{"user_id": user_id} for user_id in people.value],
                }

            async def estimate():
                if entry.value != "EXPENSE":
                    preview.set_text("收入不参与分摊。")
                    return
                data = await self.api.call(
                    f"{base}/split-previews",
                    "POST",
                    body={"amount": amount.value, "split": split()},
                )
                preview.set_text(
                    "\n".join(
                        f"{names.get(item['user_id'], item['user_id'])} · ¥ {item['amount']}"
                        for item in data["members"]
                    )
                )

            async def submit():
                try:
                    date = datetime.fromisoformat(occurred.value).replace(tzinfo=ZONE)
                except (TypeError, ValueError):
                    ui.notify("请选择有效时间。", type="warning")
                    return
                body = {
                    "entry_type": entry.value,
                    "amount": amount.value,
                    "category_code": category.value,
                    "occurred_at": date.isoformat(),
                    "note": note.value or None,
                }
                if entry.value == "EXPENSE":
                    body["split"] = split()
                await self.api.call(
                    f"{base}/records", "POST", body=body, key=submission.key_for(body)
                )
                dialog.close()
                await self.book(ledger_id)

            with ui.row():
                ui.button("预览分摊", on_click=self.action(estimate)).props("flat")
                ui.button("提交审核", on_click=self.action(submit))
        dialog.open()

    async def record_detail(self, base, record_id):
        item = await self.api.call(f"{base}/records/{record_id}")
        with ui.dialog() as dialog, card():
            heading(item["note"] or item["category_code"])
            ui.label(f"¥ {item['amount']} · {STATUS[item['status']]}")
            ui.label(
                f"{local_time(item['occurred_at'])} · 内容版本 {item['content_version']}"
            ).classes("ledger-muted")
            if item["split"]:
                for member in item["split"]["members"]:
                    ui.label(
                        f"{member['user_id']} · ¥ {member.get('amount', member.get('delta_amount'))}"
                    ).classes("break-all")
            ui.button("关闭", on_click=dialog.close).props("flat")
            if (
                self.ledger_id == item["ledger_id"]
                and item["status"] == "APPROVED"
                and item["entry_type"] == "EXPENSE"
                and item["kind"] == "ORDINARY"
            ):

                async def generate():
                    dialog.close()
                    await self.plan_settlement(base, item)

                ui.button("结算预览", on_click=self.action(generate)).props("flat")
        dialog.open()

    async def settlements(self, base, page):
        data = await self.api.call(f"{base}/settlements", params={"page": page})
        heading("结算单")
        for item in data["items"]:
            with card():
                heading(f"¥ {item['amount']} · {STATUS[item['status']]}")
                ui.label(f"{item['payer_user_id']} → {item['payee_user_id']}").classes(
                    "ledger-muted break-all"
                )
        return data

    async def plan_settlement(self, base, record):
        root = f"{base}/records/{record['id']}"
        source = await self.api.call(f"{root}/source")
        basis = {
            f"expected_{key}": source[key]
            for key in ("root_version", "adjustment_version", "settlement_version")
        }
        preview = await self.api.call(f"{root}/settlement-previews", "POST", body=basis)
        submission = Submission()
        with ui.dialog() as dialog, card():
            heading("结算预览")
            if preview["active_settlement_count"]:
                ui.label("已有进行中的结算，请先处理。")
            if not preview["planned_settlements"]:
                ui.label("没有未结清金额。")
            for item in preview["planned_settlements"]:
                ui.label(
                    f"¥ {item['amount']}：{item['payer_user_id']} → {item['payee_user_id']}"
                ).classes("break-all")

            async def generate():
                await self.api.call(
                    f"{root}/settlement-generations",
                    "POST",
                    body=basis,
                    key=submission.key_for(basis),
                )
                dialog.close()
                await self.book(record["ledger_id"], "分摊与结算")

            ui.button("关闭", on_click=dialog.close).props("flat")
            if (
                preview["planned_settlements"]
                and not preview["active_settlement_count"]
            ):
                ui.button("生成结算单", on_click=self.action(generate))
        dialog.open()

    def action_cards(self, actions):
        if not actions:
            ui.label("没有待处理事项。").classes("ledger-muted")
        for item in actions:
            with card(), ui.row().classes("w-full items-center justify-between"):
                with ui.column().classes("gap-1"):
                    heading(PENDING[item["type"]])
                    ui.label(
                        item["summary"].get("label") or local_time(item["created_at"])
                    ).classes("ledger-muted")
                ui.button(
                    "查看",
                    icon="chevron_right",
                    on_click=self.action(
                        lambda target=item: self.pending_detail(target)
                    ),
                ).props("flat")

    async def pending_detail(self, pending):
        path = pending["target_uri"]
        item = await self.api.call(path)
        kind = pending["type"]
        with ui.dialog() as dialog, card():
            heading(PENDING[kind])
            if kind.startswith("INVITATION"):
                ui.label(
                    item.get("ledger_name_snapshot")
                    or pending["summary"].get("label")
                    or "加入申请"
                )
            if kind == "RECORD_REVIEW":
                ui.label(
                    f"{item['note'] or item['category_code']} · ¥ {item['amount']}"
                )
                ui.label(
                    f"{local_time(item['occurred_at'])} · 内容版本 {item['content_version']}"
                )
                for member in (item["split"] or {}).get("members", []):
                    ui.label(
                        f"{member['user_id']} · ¥ {member.get('amount', member.get('delta_amount'))}"
                    ).classes("break-all")
                if item["confirmation_status"] == "REQUIRED":
                    ui.label("正在等待原提交人确认修改；当前只能驳回。").classes(
                        "ledger-muted"
                    )
            if kind == "RECORD_CONFIRM":
                ui.label("请核对修改前后的内容，再确认。")
                ui.label(
                    json.dumps(item["differences"], ensure_ascii=False, indent=2)
                ).classes("whitespace-pre-wrap break-all")
            if kind.startswith("SETTLEMENT"):
                settlement = item
                if kind == "SETTLEMENT_REQUEST_DECIDE":
                    settlement = await self.api.call(
                        f"ledgers/{pending['ledger_id']}/settlements/{item['settlement_id']}"
                    )
                    ui.label(item["reason"])
                ui.label(f"¥ {settlement['amount']} · {STATUS[settlement['status']]}")
                ui.label(
                    f"{settlement['payer_user_id']} → {settlement['payee_user_id']}"
                ).classes("break-all ledger-muted")
            reason = None
            if kind in {
                "INVITATION_REVIEW",
                "RECORD_REVIEW",
                "SETTLEMENT_RECEIVE",
                "SETTLEMENT_REQUEST_DECIDE",
            }:
                reason = ui.input("驳回或反馈时填写原因").classes("w-full")

            async def apply(suffix, body):
                await self.api.call(f"{path}/{suffix}", "POST", body=body)
                dialog.close()
                ui.notify("操作成功。", type="positive")
                await self.all_pending()

            def button(label, suffix, body, *, needs_reason=False):
                async def submit():
                    if needs_reason:
                        message = reason.value.strip()
                        if not message:
                            ui.notify("请填写原因。", type="warning")
                            return
                        await apply(suffix, {**body, "reason": message})
                    else:
                        await apply(suffix, body)

                ui.button(label, on_click=self.action(submit))

            version = {"expected_version": item["version"]}
            content = {
                **version,
                "expected_content_version": item.get("content_version"),
            }
            with ui.row():
                ui.button("关闭", on_click=dialog.close).props("flat")
                match kind:
                    case "INVITATION_ACCEPT" if item["status"] == "PENDING_ACCEPTANCE":
                        button("接受邀请", "acceptances", version)
                        button("拒绝邀请", "declines", version)
                    case "INVITATION_REVIEW" if (
                        item["status"] == "PENDING_CONFIRMATION"
                    ):
                        button("确认加入", "confirmations", version)
                        button("拒绝加入", "rejections", version, needs_reason=True)
                    case "RECORD_CONFIRM" if item["can_confirm"]:
                        path = path.removesuffix("/change-review")
                        button("确认修改", "confirmations", content)
                        button("撤回", "withdrawals", version)
                    case "RECORD_REVIEW" if item["status"] == "PENDING_REVIEW":
                        if item["confirmation_status"] != "REQUIRED":
                            button(
                                "通过审核",
                                "reviews",
                                {**content, "decision": "APPROVE"},
                            )
                        button(
                            "驳回",
                            "reviews",
                            {**content, "decision": "REJECT"},
                            needs_reason=True,
                        )
                    case "SETTLEMENT_PAY" if item["status"] == "PENDING_PAYMENT":
                        button("已线下全额付款", "payment-marks", version)
                    case "SETTLEMENT_RECEIVE" if item["status"] == "PENDING_RECEIPT":
                        receipt = {
                            **version,
                            "expected_payment_round": item["payment_mark_round"],
                        }
                        button("确认收到全额", "receipt-confirmations", receipt)
                        button(
                            "尚未收到", "nonreceipt-reports", receipt, needs_reason=True
                        )
                    case "SETTLEMENT_REQUEST_DECIDE" if item["status"] == "PENDING":
                        basis = {
                            "expected_request_version": item["version"],
                            "expected_settlement_version": settlement["version"],
                        }
                        button(
                            "已核对，同意申请", "decisions", {**basis, "approve": True}
                        )
                        button(
                            "拒绝申请",
                            "decisions",
                            {**basis, "approve": False},
                            needs_reason=True,
                        )
        dialog.open()


@ui.page("/")
async def index(request: Request):
    ui.colors(primary="#007aff")
    ui.add_css(Path(__file__).with_name("style.css").read_text(encoding="utf-8"))
    page = LedgerPage()
    await page.restore(request.cookies.get(COOKIE))


def main():
    ui.run(
        host="127.0.0.1",
        port=10002,
        title="共享记账",
        language="zh-CN",
        show=False,
        reload=False,
        proxy_headers=False,
    )


if __name__ in {"__main__", "__mp_main__"}:
    main()
