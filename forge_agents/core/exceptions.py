"""异常体系与模型异常统一归类。"""

import asyncio
import json


class ForgeAgentsException(Exception):
    """ForgeAgents基础异常类"""
    pass


class LLMException(ForgeAgentsException):
    """LLM相关异常"""
    pass


class LLMTimeoutError(LLMException, TimeoutError):
    """模型调用超时（总超时、首字超时或流式空闲超时）。"""
    pass


class LLMTransientError(LLMException):
    """可重试的瞬时模型错误（网络连接错误、流中途断开、429 限流、5xx 服务端错误）。"""

    def __init__(self, message: str, *, status_code: int | None = None):
        super().__init__(message)
        self.status_code = status_code


class LLMContextLengthError(LLMException):
    """服务端报告输入或上下文长度超限。"""
    pass


class LLMAuthError(LLMException):
    """模型接口鉴权或权限错误（401 / 403）。"""
    pass


class LLMServiceError(LLMException):
    """模型服务返回的非瞬时错误（如 400 参数错误、404 模型不存在）。"""

    def __init__(self, message: str, *, status_code: int | None = None):
        super().__init__(message)
        self.status_code = status_code


class LLMResponseError(LLMException):
    """模型返回空响应或结构异常（如 choices 为空、缺少 message）。"""
    pass


class AgentException(ForgeAgentsException):
    """Agent相关异常"""
    pass


class ConfigException(ForgeAgentsException):
    """配置相关异常"""
    pass


class ToolException(ForgeAgentsException):
    """工具相关异常"""
    pass


_CONTEXT_LIMIT_HINTS = (
    "context_length_exceeded",
    "maximum context length",
    "context length",
    "context window",
    "prompt is too long",
    "input is too long",
    "max_prompt_tokens",
)

_RATE_LIMIT_TEXT_HINTS = (
    "rate limit",
    "tokens per min",
    "requests per min",
    "tpm",
    "rpm",
    "quota",
)

_PROGRAM_BUG_TYPES = (
    TypeError,
    AttributeError,
    KeyError,
    IndexError,
    NameError,
    ZeroDivisionError,
    AssertionError,
    ValueError,
)

_LLM_SDK_MODULE_PREFIXES = (
    "openai",
    "anthropic",
    "google",
    "httpx",
    "httpcore",
    "urllib3",
    "aiohttp",
    "ssl",
)

_NON_RETRYABLE_NAME_HINTS = (
    "LocalProtocol",
)

_TRANSIENT_NAME_HINTS = (
    "RateLimit",
    "APIConnection",
    "InternalServer",
    "RemoteProtocol",
    "ReadError",
    "WriteError",
    "ConnectError",
    "NetworkError",
    "StreamError",
    "ChunkedEncoding",
    "IncompleteRead",
    "ServiceUnavailable",
    "Overloaded",
)

_SERVICE_NAME_HINTS = (
    "API",
    "BadRequest",
    "NotFound",
    "Unprocessable",
    "Conflict",
    "HTTPStatus",
)


def exception_chain(exc: BaseException) -> list[BaseException]:
    """按外到内展开异常链（尊重 __suppress_context__，避免把 raise ... from None 隐藏的内部异常误算进原因链）。"""
    chain: list[BaseException] = []
    seen: set[int] = set()
    cur: BaseException | None = exc
    while cur is not None and id(cur) not in seen:
        seen.add(id(cur))
        chain.append(cur)
        if cur.__cause__ is not None:
            cur = cur.__cause__
        elif not getattr(cur, "__suppress_context__", False):
            cur = cur.__context__
        else:
            cur = None
    return chain


def extract_status_code(exc: BaseException) -> int | None:
    """从 SDK / httpx 异常及其响应对象中提取 HTTP 状态码。"""
    code = getattr(exc, "status_code", None)
    if isinstance(code, int):
        return code
    response = getattr(exc, "response", None)
    code = getattr(response, "status_code", None)
    return code if isinstance(code, int) else None


def is_context_length_message(exc: BaseException) -> bool:
    status_code = extract_status_code(exc)
    if status_code in (401, 403, 408, 429) or (status_code is not None and status_code >= 500):
        return False
    code = getattr(exc, "code", None)
    if isinstance(code, str) and code.lower() == "context_length_exceeded":
        return True
    body = getattr(exc, "body", None)
    if isinstance(body, dict):
        err = body.get("error") if isinstance(body.get("error"), dict) else body
        if str(err.get("code", "")).lower() == "context_length_exceeded":
            return True
    text = str(exc).lower()
    if any(hint in text for hint in _RATE_LIMIT_TEXT_HINTS):
        return False
    return any(hint in text for hint in _CONTEXT_LIMIT_HINTS) or "too many tokens" in text


def wrap_llm_error(exc: Exception, prefix: str = "LLM调用失败") -> Exception:
    """将底层 SDK / 网络异常归类为统一的 LLMException 子类；本地编程异常保持原样透传。"""
    from .budget import BudgetExceeded

    if isinstance(exc, (LLMException, BudgetExceeded)):
        return exc
    # json.JSONDecodeError 是 ValueError 子类，须先于本地编程异常判断：代理返回损坏 JSON 或 HTML 错误页属模型响应异常
    if isinstance(exc, json.JSONDecodeError):
        return LLMResponseError(f"{prefix}: {exc}")
    if isinstance(exc, _PROGRAM_BUG_TYPES):
        return exc

    name = type(exc).__name__
    msg = f"{prefix}: {exc}"
    status_code = extract_status_code(exc)

    if isinstance(exc, TimeoutError) or "Timeout" in name:
        return LLMTimeoutError(msg)
    if status_code in (401, 403) or "Authentication" in name or "PermissionDenied" in name:
        return LLMAuthError(msg)
    # 底层包含 LocalProtocolError（例如 OpenAI SDK 把 httpx.LocalProtocolError 包装成 APIConnectionError）
    # 属于本地协议/请求构造错误，不可重试，归为非瞬时服务错误
    if any(
        any(hint in type(item).__name__ for hint in _NON_RETRYABLE_NAME_HINTS)
        for item in exception_chain(exc)
    ):
        return LLMServiceError(msg, status_code=status_code)
    if (
        status_code in (408, 429)
        or (status_code is not None and status_code >= 500)
        or isinstance(exc, ConnectionError)
        or any(hint in name for hint in _TRANSIENT_NAME_HINTS)
    ):
        return LLMTransientError(msg, status_code=status_code)
    if is_context_length_message(exc):
        return LLMContextLengthError(msg)
    if status_code is not None or any(hint in name for hint in _SERVICE_NAME_HINTS):
        return LLMServiceError(msg, status_code=status_code)
    module = (type(exc).__module__ or "").lower()
    if any(module == m or module.startswith(m + ".") for m in _LLM_SDK_MODULE_PREFIXES):
        return LLMException(msg)
    return exc


def is_retryable_llm_error(exc: BaseException) -> bool:
    """判断异常是否属于可有限次退避重试的瞬时模型故障。"""
    from .budget import BudgetExceeded
    from ..context.types import ContextBudgetExceeded

    chain = exception_chain(exc)
    for item in chain:
        if isinstance(
            item,
            (
                asyncio.CancelledError,
                KeyboardInterrupt,
                BudgetExceeded,
                ContextBudgetExceeded,
                LLMContextLengthError,
                LLMAuthError,
                LLMServiceError,
                LLMResponseError,
            ),
        ) or any(hint in type(item).__name__ for hint in _NON_RETRYABLE_NAME_HINTS):
            return False

    for item in chain:
        if isinstance(item, (LLMTimeoutError, LLMTransientError, TimeoutError, ConnectionError)):
            return True
        name = type(item).__name__
        status_code = extract_status_code(item)
        if "Timeout" in name:
            return True
        if status_code in (408, 429) or (status_code is not None and status_code >= 500):
            return True
        if any(hint in name for hint in _TRANSIENT_NAME_HINTS):
            return True
    return False


def retry_error_reason(exc: BaseException) -> str:
    """生成面向用户的简短重试原因描述。"""
    for item in exception_chain(exc):
        name = type(item).__name__
        if isinstance(item, (LLMTimeoutError, TimeoutError)) or "Timeout" in name:
            return "响应超时"
        status_code = extract_status_code(item)
        if status_code == 429 or "RateLimit" in name:
            return "触发限流 (429)"
        if status_code is not None and status_code >= 500:
            return f"服务端错误 ({status_code})"
    return "连接中断或服务瞬时异常"
