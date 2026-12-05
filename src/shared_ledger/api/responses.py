"""JSON envelopes and safe, stable public errors."""

from fastapi.responses import JSONResponse

from shared_ledger.application.common import RequestInfo
from shared_ledger.domain.errors import DomainError

_ERRORS = {
    "MALFORMED_REQUEST": (400, "请求不是合法的 JSON。"),
    "AUTH_REQUIRED": (401, "请登录后重试。"),
    "INVALID_CREDENTIALS": (401, "用户名或密码不正确，或账户不可用。"),
    "RESOURCE_NOT_FOUND": (404, "未找到所请求的资源。"),
    "METHOD_NOT_ALLOWED": (405, "不支持此请求方法。"),
    "FORBIDDEN": (403, "当前身份不能执行此操作。"),
    "MODE_NOT_SUPPORTED": (403, "当前实例模式不提供此操作。"),
    "AGREEMENT_VERSION_CHANGED": (409, "请重新阅读并确认当前版本的使用说明。"),
    "BUSINESS_EPOCH_MISMATCH": (409, "数据代际已变化，请刷新后重试。"),
    "VERSION_CONFLICT": (409, "数据已更新，请刷新后重新操作。"),
    "STATE_CONFLICT": (409, "当前状态不允许此操作。"),
    "IDEMPOTENCY_KEY_REUSED": (409, "该提交标识已用于不同的内容。"),
    "REQUEST_IN_PROGRESS": (409, "同一请求正在处理，请稍后按原标识重试。"),
    "USERNAME_UNAVAILABLE": (409, "此用户名不可用。"),
    "LEDGER_CLOSED": (409, "账本已关闭，不能再执行此操作。"),
    "ALREADY_MEMBER": (409, "该用户已是本账本成员。"),
    "SELF_ROLE_CHANGE_FORBIDDEN": (403, "不能修改自己的账本角色。"),
    "MEMBER_STATE_CONFLICT": (409, "目标不再是当前账本成员。"),
    "LAST_EFFECTIVE_ADMIN": (409, "开放账本必须保留至少一位有效管理员。"),
    "LEDGER_CLOSE_BLOCKED": (409, "账本仍有未结事项，不能关闭。"),
    "MEMBER_EXIT_BLOCKED": (409, "本人仍有未结事项，不能退出。"),
    "INVITATION_STATE_CONFLICT": (409, "邀请当前状态不允许此操作。"),
    "RECORD_STATE_CONFLICT": (409, "记录当前状态不允许此操作。"),
    "RECORD_CONFIRMATION_REQUIRED": (409, "需由原提交人确认当前内容后再审核。"),
    "SPLIT_REVISION_REQUIRED": (409, "请通过完整的金额与分摊修订提交此变更。"),
    "RECORD_VOID_BLOCKED": (409, "该记录仍有更正，不能作废。"),
    "PENDING_CORRECTION_EXISTS": (409, "该记录已有一笔待审核更正。"),
    "CORRECTION_BASIS_CONFLICT": (409, "更正依据已变化，请刷新后重新提交。"),
    "CORRECTION_PARTICIPANT_UNAVAILABLE": (409, "差额涉及已退出或不可用的成员。"),
    "SETTLEMENT_STATE_CONFLICT": (409, "结算单当前状态不允许此操作。"),
    "PAYMENT_ROUND_MISMATCH": (409, "付款标记轮次已变化，请刷新后重试。"),
    "REQUEST_STATE_CONFLICT": (409, "结算申请当前状态不允许此操作。"),
    "SETTLEMENT_REQUEST_NOT_APPLICABLE": (409, "结算申请已失效并关闭，请刷新。"),
    "NO_OUTSTANDING_BALANCE": (409, "该来源当前没有未结清余额。"),
    "SOURCE_SETTLEMENT_CONFLICT": (409, "来源或结算版本已变化，请刷新后重试。"),
    "SOURCE_SETTLEMENT_ACTIVE": (409, "该来源仍有进行中的结算。"),
    "BUDGET_PERIOD_OVERLAP": (409, "同一范围已有期间重叠的启用预算。"),
    "BUDGET_DISABLED": (409, "已停用预算不能修改额度。"),
    "SUBMISSION_RESULT_NOT_FOUND": (404, "未找到本人该次提交的结果。"),
    "PAYLOAD_TOO_LARGE": (413, "请求体超过大小限制。"),
    "UNSUPPORTED_MEDIA_TYPE": (415, "请提交 application/json 请求。"),
    "VALIDATION_ERROR": (422, "请求字段不符合要求。"),
    "RATE_LIMITED": (429, "登录尝试过多，请稍后重试。"),
    "INTERNAL_ERROR": (500, "服务未能完成请求，请使用请求编号核对。"),
    "DEPENDENCY_UNAVAILABLE": (503, "暂时无法访问所需服务。"),
    "SERVICE_MAINTENANCE": (503, "服务维护中。"),
    "SERVICE_BLOCKED": (503, "服务暂不可用。"),
}


def _headers(info: RequestInfo) -> dict[str, str]:
    return {"X-Request-ID": str(info.request_id), "Cache-Control": "no-store"}


def success(
    info: RequestInfo,
    data: dict | None,
    *,
    status: int = 200,
    location: str | None = None,
    replayed: bool | None = None,
) -> JSONResponse:
    headers = _headers(info)
    if location is not None:
        headers["Location"] = location
    if replayed is not None:
        headers["Idempotency-Replayed"] = str(replayed).lower()
    return JSONResponse(
        {"data": data, "meta": info.metadata()}, status_code=status, headers=headers
    )


def failure(
    info: RequestInfo, error: DomainError, *, allow: str | None = None
) -> JSONResponse:
    status, message = _ERRORS[error.code]
    headers = _headers(info)
    if status == 401:
        headers["WWW-Authenticate"] = "Bearer"
    if allow:
        headers["Allow"] = allow
    if error.retry_after is not None:
        headers["Retry-After"] = str(error.retry_after)
    details = (
        [{"field": error.field, "reason": error.reason or "INVALID_FIELD"}]
        if error.field is not None
        else []
    )
    if error.blockers:
        details.extend(
            {"field": "blockers", "reason": code, "count": count}
            for code, count in error.blockers.items()
            if count > 0
        )
    return JSONResponse(
        {
            "error": {"code": error.code, "message": message, "details": details},
            "meta": info.metadata(),
        },
        status_code=status,
        headers=headers,
    )
