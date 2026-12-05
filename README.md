# 多人共享记账系统

项目沿用 `lab1-final` 的需求基线和软件工程实验二的账本领域设计。FastAPI 和 PostgreSQL
提供共享账本、收支审核、更正、结算和统计；NiceGUI 提供课程演示界面。

## 开发与检查

使用 Python 3.12 或更高版本和 `uv`。依赖安装到项目的 `.venv`：

```sh
uv sync --locked
uv run --locked pytest
uv run --locked ruff check .
uv run --locked ruff format --check .
uv build
```

`src/shared_ledger/domain/` 不依赖 HTTP 框架或数据库。支出以整数分保存，分摊使用精确权重；并列的分摊尾差按用户 ID 排序。普通收支的操作版本与内容版本分别推进。状态变更返回待保存的事件，只有创建或实际内容变更（包括完整重提）才返回新的内容快照。

## 启动 API

从项目目录执行以下命令。先启动下文的 PostgreSQL 容器，并配置 `.env.postgres`。

```sh
uv run --locked --env-file .env.postgres alembic upgrade head
uv run --locked --env-file .env.postgres uvicorn shared_ledger.api.app:create_app \
  --factory --host 127.0.0.1 --port 10001 --no-proxy-headers
```

打开 <http://127.0.0.1:10001/docs> 查看接口。API 前缀为 `/api/v1`：

1. `GET /auth/policies` 取得课程原型的使用和数据说明版本。
2. `POST /auth/register` 用 `Idempotency-Key` 请求头提交随机 UUID，提供用户名、密码、
   密码确认和上述说明的同意字段。注册成功后不会自动登录。
3. `POST /auth/login` 提交用户名、密码和同意字段，返回 Bearer 令牌；`meta` 中包含
   `business_epoch`。
4. `POST /ledgers` 提交 `{"name":"宿舍账本"}`，携带 `Authorization: Bearer <令牌>`、
   `X-Business-Epoch` 及一个新的 `Idempotency-Key`。重试本次创建时沿用原键。
5. 带令牌访问 `GET /ledgers` 或创建响应的 `Location`，查看有权限的账本。

邀请与成员流程（写请求均带 `X-Business-Epoch`，创建邀请另带 `Idempotency-Key`）：

1. 管理员 `POST /ledgers/{ledger_id}/invitations`，请求体为
   `{"invitee_user_id":"..."}`；只需要已注册用户的 UUID，不发邮件或推送。同一账本和
   受邀用户同时最多一条未完成邀请，重复发出会返回已有邀请（`existing: true`）。
2. 受邀者 `GET /me/invitations` 查看邀请，`POST /me/invitations/{id}/acceptances`
   接受。仅接受不会获得账本访问权。也可用 `declines` 拒绝；接受后可用 `withdrawals`
   撤销申请。
3. 管理员 `POST /ledgers/{ledger_id}/invitations/{id}/confirmations` 确认加入。确认与
   建立成员关系、新加入经历、邀请状态及事件在同一事务提交；重复确认返回
   `already_completed: true`，不会重复加入。管理员也可用 `cancellations` 或
   `rejections` 结束邀请，两者都必须填写原因。
4. 成员可查询 `GET /ledgers/{ledger_id}/members`（默认只列 `ACTIVE`）及
   `GET /ledgers/{ledger_id}/me/membership`。

收支记录（写请求均带 `X-Business-Epoch`，创建记录另带 `Idempotency-Key`）：

1. `GET /ledgers/{ledger_id}/record-categories` 返回内置类别。
2. `POST /ledgers/{ledger_id}/records` 提交收支。支出必须带完整 `split`
   （`EQUAL`、`WEIGHTED`、`PERCENTAGE`、`AMOUNT`），收入不写分摊。可按
   `POST /ledgers/{ledger_id}/split-previews` 先预览每人金额。
3. 记录先进入 `PENDING_REVIEW`。提交人可用 `PATCH` 修改待审核内容，用
   `confirmations` 确认管理员对他人记录的修改；管理员用 `reviews` 显式通过或驳回。
   管理员修改他人记录后必须先由原提交人确认，才能通过审核。
4. `withdrawals` 撤回待审核记录，`resubmissions` 以同一个记录 ID 完整重提。
   `voidings` 作废已审核且没有生效更正的普通记录。
5. `GET /ledgers/{ledger_id}/records` 支持状态、类别、成员、时间、金额和关键词筛选；
   `GET .../records/{id}` 查看详情、`.../split` 查看分摊、`.../events` 查看状态历史、
   `.../source` 查看来源有效金额。`GET /ledgers/{id}/record-submissions/{key}`
   用原提交键核对结果。

金额以元字符串输入，服务端转成整数分保存；响应中的分摊权重为精确分数的分子／分母。
`PATCH` 修改支出总额时，等额、权重和百分比方案按原权重重新分配；`AMOUNT` 方案或收支
类型变化会返回 `409 SPLIT_REVISION_REQUIRED`，避免只改总额留下不一致的旧明细。

金额更正（REQ-009）：

1. `POST /ledgers/{ledger_id}/records/{root_record_id}/correction-previews` 预览目标
   金额、总差额和每位成员的分摊差额；`POST .../corrections` 提交更正记录。
2. 更正引用原普通记录和提交时的依据版本（原记录版本、调整版本、有效金额），继承原
   类别、时间、付款人和参与成员。同一原记录同时最多一笔待审核更正。
3. 审核通过时再次核对依据没有变化，并按原冻结权重重算目标分摊。通过后原记录本身不变，
   来源的有效金额和调整版本推进；原记录只有在没有待审核或生效更正时才能作废。
4. 更正也遵循管理员修改需原提交人确认、驳回、撤回和重提规则；收入更正不产生分摊。

示例：180 元三人均分并审核后，更正为 189 元时每人分摊差额为 +3 元；再更正为 171 元时
每人差额为 -6 元。原 180 元记录和两笔更正历史都保留，来源有效金额依次为 189 和 171。

结算（REQ-011）：

1. `POST .../records/{root_record_id}/settlement-previews` 预览来源余额和建议付款单；
   `POST .../settlement-generations` 按预览依据生成一轮结算，需要 `Idempotency-Key`。
   收入只统计，不生成结算；零金额不生成单据。
2. 只有本单付款方可以 `payment-marks` 标记已付款，只有本单收款方可以
   `receipt-confirmations` 确认收到完整金额；管理员不能代替双方。确认后该金额计入来源
   的已完成净收付款。
3. 管理员可对待付款单发起 `cancellation-requests`，由付款方本人决定；付款方可在待确认
   收款时发起 `payment-mark-revocation-requests`，由收款方本人决定。付款标记会结束未处理
    的取消申请，收款确认会结束未处理的撤销申请。
   若决定时发现取消申请的发起人已失去管理资格，后端先提交关闭状态和事件，再返回
   `409 SETTLEMENT_REQUEST_NOT_APPLICABLE`；付款单仍待付款。
4. 同一来源同时最多一轮进行中结算。来源仍有进行中结算时，生成下一轮和通过更正都会
   返回 `409 SOURCE_SETTLEMENT_ACTIVE`；取消只释放占用，不消除债务。
5. `GET .../settlement-balances` 按来源列出目标分摊、已完成净付款和未结清余额。下一轮
   按“目标分摊 − 已完成净收付款”生成补付或退款单。

部分结算后的更正示例：180 元三人均分，B 的 60 元已完成、C 的 60 元待付款时，先取消 C
的待付款单，再通过 171 元更正；下一轮生成 A 向 B 退款 3 元、C 向 A 付款 57 元，B 已完成
的 60 元历史保留。

账本关闭与成员退出（REQ-002、REQ-004）：

- 管理员用 `PATCH /ledgers/{ledger_id}` 修改名称或描述，按账本 `expected_version`
  校验。`GET .../closure-check` 查看关闭阻挡项；`POST .../closures` 提交预期账本版本，
  再次检查后关闭。关闭会使未完成邀请失效，现有成员仍可读取历史。
- `PATCH .../members/{membership_id}/role` 仅管理员可改其他当前成员；降级会关闭依赖其
  管理权的未完成取消申请，但不取消付款单或免除债务。
- `GET .../me/membership/exit-check` 查看本人阻挡项；`POST .../me/membership/exits`
  提交 `expected_version` 和 `expected_episode_id`。退出后只可重试领取原退出回执，
  不能读取账本。重新加入获得新经历，旧退出请求不能影响新成员关系。
- 阻挡项按记录、单据或来源方向分别计数，可能重叠。没有付款单或取消了付款单，都不代表
  来源已结清。角色变更和退出必须保留至少一位启用的管理员；预检不保留未来的操作资格。

账本业务日志（REQ-019）：

- `GET /ledgers/{ledger_id}/events` 查询账本、邀请、成员、收支、结算及申请、生成批次和
  预算事件。支持 `object_type`、`object_id`、`event_type`、`actor_user_id`、半开时间区间
  `created_from`／`created_before`，以及分页和 `created_at`／`id` 排序。
- `GET .../events/{event_id}` 查看事件详情。收支编辑差异来自当时保存的内容版本，即使后来
  再编辑或作废也不会变化。关联请求编号来自当次 HTTP 请求；定时预算评估以系统身份留痕。
- 仅当前成员可读，关闭后仍保留查询权限。历史查询不会写入业务日志。升级前未记录的配置
  事件、请求编号或业务版本不会补造。

本人待处理（L-76、L-77）：

- `GET /me/pending-actions` 汇总邀请接受／审核、收支确认／审核、付款、收款和结算申请决定。
  可按 `type` 或 `ledger_id` 筛选，并按 `created_at`／`key` 排序和分页。
- `GET /me/pending-actions/summary` 接受同样的筛选，固定返回七类计数。计数单位是操作项；
  一笔记录可能同时需要本人确认和审核。
- 列表按当前权限和状态实时计算，不会修改业务对象。`target_uri` 用于重新读取详情，
  `action_codes` 仅用于展示，实际操作仍须调用对应接口并校验身份和版本。

预算与统计（REQ-013、REQ-014）：

1. 管理员用 `POST /ledgers/{ledger_id}/budgets` 提交 `start_at`、`end_at`、
   `limit_amount` 和可选的 `category_code`。同一范围的启用预算不能在半开期间重叠。
   `PATCH .../budgets/{id}` 提交 `expected_version` 和 `limit_amount`；
   `POST .../disablings` 仅提交 `expected_version`。实时使用量在 `usage` 中。
2. 使用量只计期间内已审核且未作废的支出，金额更正按原记录的类别和时间影响对应期间。
   审核、更正、作废和预算写入使用同一账本事务锁，登记 80% 和严格超额事件。
   每个预算每个阈值只登记一次；`GET .../budget-alerts` 按预算合并历史触发事件，
   同时返回当前使用状态，读取不会补发提醒。
3. `GET .../statistics/summary`、`categories`、`members`、`time-series` 都要求
   带时区的 `start_at` 和 `end_at`。时间序列按 `Asia/Shanghai` 分桶，
   `bucket=DAY`（默认）或 `MONTH`。更正归入原期间和类别；待审核、驳回、撤回和作废不计入。

受信任的部署任务可在业务时区每日启动后执行一次预算评估，处理当天开始且已经有有效支出的
预算。项目不自动配置调度器；任务可重跑，不开放 HTTP 入口：

```sh
uv run --locked --env-file .env.postgres python -m shared_ledger.application.budget_job
```

`migrations/` 管理数据库变更。创建账本时，账本、管理员关系、加入经历、操作日志和
幂等回执在同一事务提交。测试会用真实 PostgreSQL 验证重试、权限和回滚：

```sh
uv run --locked --env-file .env.postgres pytest
```

集成测试优先使用 `TEST_DATABASE_URL`，否则用 `DATABASE_URL`。测试需要有创建 schema
的权限，只会在随机命名的临时 schema 内迁移并写入测试数据，结束后删除该 schema。
未配置数据库 URL 时跳过集成测试，仍运行领域层测试。

## 启动 NiceGUI

按上文启动已完成迁移的 API 后，在另一个终端从项目目录执行：

```sh
uv run --locked python -m shared_ledger.gui.app
```

在浏览器打开 <http://127.0.0.1:10002>。如果运行在远端开发机，将其回环地址的
`10002` 转发到 Mac；GUI 服务在后端进程中访问 `127.0.0.1:10001`，浏览器无需转发该 API 端口。
只使用虚构数据。浏览器通过 `HttpOnly` Cookie 恢复登录，API 令牌只留在 GUI 进程内。
刷新、新开标签页和重开浏览器可恢复同一会话，但仍受后端 30 分钟闲置及 24 小时最长有效期限制；
退出登录会清理本地会话并请求后端撤销，重启 GUI 也需要重新登录。

界面参考课程仓库的 `labs/lab2/ui/screens/` 画板。可注册两个账号，用「我的」页复制用户 ID，
演示邀请加入、均摊支出、审核、生成结算单和双方付款确认。首页先展示账本和待处理，不虚构
跨账本总额；单账本页显示实际月度收支。非均摊录入、预算管理和平台维护等暂通过 API 操作
或尚未实现，不属于这个 GUI 首版。

## 本机 PostgreSQL 开发库

从项目目录通过 `scripts/podman-dev` 管理容器。脚本仅为本次命令设置
`XDG_RUNTIME_DIR`，使用项目内不纳入 Git 的 `.podman-runtime/`；优先连接
`/run/agent/podman.sock`，旧环境回退到 `/run/agent-podman/podman.sock`。
可用 `CONTAINER_HOST` 指定其他 Podman 服务。

```sh
scripts/podman-dev ps
scripts/podman-dev stop general-se-ledger-dev-db
scripts/podman-dev start general-se-ledger-dev-db
```

开发库为 PostgreSQL 17，数据库和用户均为 `ledger`，主机端口仅绑定
`127.0.0.1:10000`。停止或重启容器不会清除命名卷
`general-se-ledger-dev-pgdata`。密码由 Podman secret 提供，不写在容器命令行。

本机连接配置保存在不纳入 Git 的 `.env.postgres`，权限为 `0600`。文件包含
`DATABASE_URL`（驱动名 `postgresql+psycopg`）和 `REGISTRATION_RECEIPT_KEY`（由
`secrets.token_hex(32)` 生成的随机密钥）。后者用于保护注册幂等摘要；不要在保留原数据库
的情况下随意更换，否则无法验证原有注册回执。

这套配置面向本地课程开发：仅绑定回环地址、只使用虚构数据，登录限流只在单个服务进程内生效。
