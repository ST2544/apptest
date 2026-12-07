"""类型化错误体系。

所有对外抛出的异常都继承 AppTestError，携带稳定的 code，
便于 CLI 映射退出码、后续 Web 层映射 HTTP 状态码。
"""

from __future__ import annotations

from typing import Any


class AppTestError(Exception):
    """所有业务异常的基类。"""

    code: str = "apptest_error"
    exit_code: int = 1
    http_status: int = 500

    def __init__(self, message: str, *, details: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.message = message
        self.details = details or {}

    def to_dict(self) -> dict[str, Any]:
        return {
            "code": self.code,
            "message": self.message,
            "details": self.details,
        }

    def __str__(self) -> str:  # pragma: no cover - 仅用于日志展示
        if self.details:
            return f"[{self.code}] {self.message} | {self.details}"
        return f"[{self.code}] {self.message}"


# ---------- 配置类 ----------


class ConfigError(AppTestError):
    code = "config_error"
    exit_code = 2
    http_status = 500


class ConfigValidationError(AppTestError):
    code = "config_validation_error"
    exit_code = 2
    http_status = 500


# ---------- 设备类 ----------


class DeviceError(AppTestError):
    code = "device_error"
    exit_code = 3
    http_status = 503


class DeviceNotFoundError(DeviceError):
    code = "device_not_found"
    http_status = 404


class DeviceConnectError(DeviceError):
    code = "device_connect_error"
    http_status = 503


# ---------- 识别类 ----------


class VisionError(AppTestError):
    code = "vision_error"
    exit_code = 4
    http_status = 500


class ElementNotFoundError(VisionError):
    code = "element_not_found"
    http_status = 404

    def __init__(
        self,
        element: str,
        *,
        threshold: float | None = None,
        best_score: float | None = None,
        screenshot: str | None = None,
    ) -> None:
        details: dict[str, Any] = {"element": element}
        if threshold is not None:
            details["threshold"] = threshold
        if best_score is not None:
            details["best_score"] = round(best_score, 4)
        if screenshot:
            details["debug_screenshot"] = screenshot
        super().__init__(f"画面中未找到元素「{element}」", details=details)


class ElementNotRegisteredError(VisionError):
    code = "element_not_registered"
    http_status = 404


# ---------- 用例与执行类 ----------


class CaseError(AppTestError):
    code = "case_error"
    exit_code = 5
    http_status = 400


class CaseSchemaError(CaseError):
    code = "case_schema_error"
    http_status = 400


class StepExecutionError(AppTestError):
    code = "step_execution_error"
    exit_code = 6
    http_status = 500

    def __init__(
        self,
        message: str,
        *,
        step_index: int | None = None,
        action: str | None = None,
        details: dict[str, Any] | None = None,
    ) -> None:
        d = dict(details or {})
        if step_index is not None:
            d["step_index"] = step_index
        if action:
            d["action"] = action
        super().__init__(message, details=d)


class StepAssertionError(StepExecutionError):
    code = "step_assertion_failed"
    exit_code = 7
    http_status = 400


# ---------- AI / 大模型类 ----------


class LLMError(AppTestError):
    code = "llm_error"
    exit_code = 8
    http_status = 502


class LLMNotConfiguredError(LLMError):
    code = "llm_not_configured"
    exit_code = 2
    http_status = 500

    def __init__(self, missing: list[str]) -> None:
        super().__init__(
            "未配置大模型，无法使用 AI 能力。请在 .env 中补充：" + "、".join(missing),
            details={
                "missing": missing,
                "example": [
                    "APPTEST_LLM_BASE_URL=https://dashscope.aliyuncs.com/compatible-mode/v1",
                    "APPTEST_LLM_API_KEY=sk-xxx",
                    "APPTEST_LLM_MODEL=qwen-plus",
                    "APPTEST_LLM_VISION_MODEL=qwen-vl-max",
                ],
            },
        )


class LLMResponseError(LLMError):
    code = "llm_bad_response"
    http_status = 502

    def __init__(self, message: str, *, raw: str | None = None) -> None:
        super().__init__(
            message,
            details={"raw": (raw or "")[:800]} if raw else None,
        )
