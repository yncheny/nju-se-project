"""Server-side HTTP client; authentication stays out of the browser."""

from uuid import uuid4

import httpx

API_ORIGIN = "http://127.0.0.1:10001"


class ApiError(Exception):
    def __init__(self, message: str, status: int = 0) -> None:
        super().__init__(message)
        self.status = status


class LedgerApi:
    def __init__(self, *, transport: httpx.AsyncBaseTransport | None = None) -> None:
        self.token: str | None = None
        self.epoch: str | None = None
        self._transport = transport

    def clear(self) -> None:
        self.token = self.epoch = None

    async def call(
        self, path: str, method: str = "GET", *, body=None, params=None, key=None
    ):
        # Only fixed-origin API routes, including backend-generated navigation targets.
        if path.startswith("/api/v1/"):
            path = path.removeprefix("/api/v1/")
        if (
            path.startswith("/")
            or "://" in path
            or any(part == ".." for part in path.split("/"))
        ):
            raise ValueError("Expected a relative API path")
        headers = {}
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        if method != "GET" and self.epoch:
            headers["X-Business-Epoch"] = self.epoch
        if key:
            headers["Idempotency-Key"] = str(key)
        try:
            async with httpx.AsyncClient(
                timeout=8, trust_env=False, transport=self._transport
            ) as client:
                response = await client.request(
                    method,
                    f"{API_ORIGIN}/api/v1/{path}",
                    headers=headers,
                    json=body,
                    params=params,
                )
            result = response.json()
        except httpx.RequestError as exc:
            message = "无法连接后端，请确认 API 已启动。"
            if method != "GET":
                message += "如提交结果未知，请先刷新列表核对，不要重复创建。"
            raise ApiError(message) from exc
        except ValueError as exc:
            raise ApiError("后端未返回有效数据。", response.status_code) from exc
        if not response.is_success:
            error = result.get("error", {})
            request_id = result.get("meta", {}).get("request_id")
            message = error.get("message", "请求失败。")
            if request_id:
                message += f"（请求 {request_id}）"
            raise ApiError(message, response.status_code)
        epoch = result["meta"]["business_epoch"]
        if self.token and self.epoch is not None and epoch != self.epoch:
            self.clear()
            raise ApiError("数据代际已变化，请重新登录。", 401)
        if epoch is not None:
            self.epoch = epoch
        return result["data"]


class Submission:
    """Each unchanged form submission keeps its key if the response is lost."""

    def __init__(self) -> None:
        self.body = None
        self.key = None

    def key_for(self, body):
        if body != self.body:
            self.key = uuid4()
            self.body = body
        return self.key
