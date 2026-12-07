"""结构化 JSON 日志。

设计要点：
- 每条日志都带 request_id（这里是 run_id / step context），后续 Web 层直接复用。
- 绝不打印密码、token、用户输入内容原文（输入类动作只记录长度）。
- 同时输出人类可读流到 stderr，机器可解析 JSONL 落盘，方便阶段 4 直接接日志采集。
"""

from __future__ import annotations

import json
import logging
import os
import sys
import threading
import uuid
from contextvars import ContextVar
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

# 当前执行上下文 ID（一次任务运行 / 一个 HTTP 请求）
_run_id_var: ContextVar[str] = ContextVar("run_id", default="-")

# 敏感字段名，命中后值一律脱敏
_SENSITIVE_KEYS = {
    "password",
    "passwd",
    "pwd",
    "token",
    "access_token",
    "refresh_token",
    "secret",
    "api_key",
    "authorization",
    "cookie",
}


def new_run_id() -> str:
    return uuid.uuid4().hex[:12]


def set_run_id(run_id: str) -> None:
    _run_id_var.set(run_id)


def get_run_id() -> str:
    return _run_id_var.get()


def _redact(obj: Any) -> Any:
    """递归脱敏。"""
    if isinstance(obj, dict):
        out: dict[str, Any] = {}
        for k, v in obj.items():
            if k.lower() in _SENSITIVE_KEYS:
                out[k] = "***"
            else:
                out[k] = _redact(v)
        return out
    if isinstance(obj, (list, tuple)):
        return [_redact(i) for i in obj]
    if isinstance(obj, str) and len(obj) > 500:
        return obj[:500] + f"...<truncated {len(obj)} chars>"
    return obj


class JsonLineFormatter(logging.Formatter):
    """输出单行 JSON，便于 Filebeat / Loki / ClickHouse 直接消费。"""

    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "ts": datetime.now(timezone.utc).isoformat(timespec="milliseconds"),
            "level": record.levelname,
            "logger": record.name,
            "run_id": get_run_id(),
            "msg": record.getMessage(),
        }
        extra = getattr(record, "ctx", None)
        if extra:
            payload["ctx"] = _redact(extra)
        if record.exc_info:
            payload["exc"] = self.formatException(record.exc_info)
        return json.dumps(payload, ensure_ascii=False)


class HumanFormatter(logging.Formatter):
    """终端可读格式。"""

    COLORS = {
        "DEBUG": "\033[36m",
        "INFO": "\033[32m",
        "WARNING": "\033[33m",
        "ERROR": "\033[31m",
        "CRITICAL": "\033[41m",
    }
    RESET = "\033[0m"

    def __init__(self, use_color: bool = True) -> None:
        super().__init__()
        self.use_color = use_color

    def format(self, record: logging.LogRecord) -> str:
        ts = datetime.now().strftime("%H:%M:%S")
        level = record.levelname
        if self.use_color and level in self.COLORS:
            level = f"{self.COLORS[level]}{level:<7}{self.RESET}"
        else:
            level = f"{level:<7}"
        rid = get_run_id()
        line = f"{ts} {level} [{rid}] {record.getMessage()}"
        extra = getattr(record, "ctx", None)
        if extra:
            line += " " + json.dumps(_redact(extra), ensure_ascii=False)
        if record.exc_info:
            line += "\n" + self.formatException(record.exc_info)
        return line


class _CtxAdapter(logging.LoggerAdapter):
    """允许 logger.info("msg", ctx={...}) 这种写法。"""

    def process(self, msg: str, kwargs: dict[str, Any]) -> tuple[str, dict[str, Any]]:
        ctx = kwargs.pop("ctx", None)
        extra = kwargs.setdefault("extra", {})
        if ctx is not None:
            extra["ctx"] = ctx
        return msg, kwargs


_configured = False
_lock = threading.Lock()


def configure_logging(
    *,
    level: str = "INFO",
    log_dir: str | Path | None = None,
    json_file: str = "run.jsonl",
    human_console: bool = True,
) -> None:
    """初始化日志，幂等。"""
    global _configured
    with _lock:
        if _configured:
            return

        root = logging.getLogger("apptest")
        root.setLevel(getattr(logging, level.upper(), logging.INFO))
        root.handlers.clear()
        root.propagate = False

        # 第三方库降噪
        for noisy in ("airtest", "PIL", "urllib3", "adbutils", "pprint"):
            logging.getLogger(noisy).setLevel(logging.WARNING)

        if human_console:
            stream = logging.StreamHandler(sys.stderr)
            stream.setFormatter(HumanFormatter(use_color=sys.stderr.isatty()))
            root.addHandler(stream)

        if log_dir:
            d = Path(log_dir)
            d.mkdir(parents=True, exist_ok=True)
            fh = logging.FileHandler(d / json_file, encoding="utf-8")
            fh.setFormatter(JsonLineFormatter())
            root.addHandler(fh)

        _configured = True


def get_logger(name: str = "apptest") -> _CtxAdapter:
    if not name.startswith("apptest"):
        name = f"apptest.{name}"
    return _CtxAdapter(logging.getLogger(name), {})


def reset_logging() -> None:
    """测试辅助：重置日志状态。"""
    global _configured
    with _lock:
        logging.getLogger("apptest").handlers.clear()
        _configured = False


def env_level() -> str:
    return os.environ.get("APPTEST_LOG_LEVEL", "INFO")
