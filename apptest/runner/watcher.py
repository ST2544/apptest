"""弹窗守护（Watcher）：拦截系统权限框、版本更新、运营广告、登录过期等异常弹窗。

设计：
- 每步执行前（以及失败重试前）扫描一次控件树，命中预设规则就自动关闭，
  然后让当前步骤重试，不中断用例。
- 规则优先用 L1 控件树匹配（resource_id / text / content_desc 包含），
  无 u2 时退化为「按关闭坐标点」（返回 None 的兜底策略）。
- 每条规则带最大关闭次数，防止弹窗关不掉时死循环。
- 规则可被用例级 watcher_rules 覆盖/追加；内置规则覆盖常见系统与厂商弹窗。

规则结构（dict）：
    name: 规则名（日志/报告用）
    match: 选择器，同 case_parser 的 by 字段（resource_id/text/content_desc/...）
           也支持 text_contains / desc_contains 模糊匹配
    close: 关闭方式
      - {by: {...}}            点这个关闭控件（推荐，走 u2）
      - {key: back}            按返回键
      - {tap: [x, y]}          点固定坐标（兜底）
    max_dismiss: 本次运行最多关闭几次，默认 3
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Any

from ..core.logging_setup import get_logger

log = get_logger("runner.watcher")

# 内置常见弹窗规则（只做匹配 + 关闭，不写死任何业务包名）
BUILTIN_RULES: list[dict[str, Any]] = [
    {
        "name": "系统权限-允许",
        "match": {"text_contains": "允许"},
        "close": {"by": {"text_contains": "允许"}},
        "max_dismiss": 3,
    },
    {
        "name": "系统权限-仅在使用中允许",
        "match": {"text_contains": "仅在使用中"},
        "close": {"by": {"text_contains": "仅在使用中"}},
        "max_dismiss": 3,
    },
    {
        "name": "系统权限-拒绝",
        "match": {"text_contains": "拒绝"},
        "close": {"by": {"text_contains": "拒绝"}},
        "max_dismiss": 3,
    },
    {
        "name": "版本更新-稍后",
        "match": {"text_contains": "稍后"},
        "close": {"by": {"text_contains": "稍后"}},
        "max_dismiss": 2,
    },
    {
        "name": "版本更新-取消",
        "match": {"text_contains": "取消"},
        "close": {"by": {"text_contains": "取消"}},
        "max_dismiss": 2,
    },
    {
        "name": "广告关闭按钮",
        "match": {"content_desc_contains": "关闭"},
        "close": {"by": {"content_desc_contains": "关闭"}},
        "max_dismiss": 3,
    },
    {
        "name": "登录过期-返回",
        "match": {"text_contains": "重新登录"},
        "close": {"key": "back"},
        "max_dismiss": 1,
    },
]


@dataclass(slots=True)
class DismissEvent:
    rule: str
    method: str
    at: float = field(default_factory=time.time)

    def to_dict(self) -> dict[str, Any]:
        return {"rule": self.rule, "method": self.method, "at": self.at}


class PopupWatcher:
    """扫描并关闭弹窗；按规则计数防死循环。"""

    def __init__(self, rules: list[dict[str, Any]] | None = None, *, max_per_rule: int = 3) -> None:
        self.rules = rules if rules is not None else list(BUILTIN_RULES)
        self._counts: dict[str, int] = {}
        self.events: list[DismissEvent] = []
        self.default_max = max_per_rule

    # ---------- 规则合并 ----------

    @classmethod
    def from_case(cls, case_rules: list[dict[str, Any]] | None) -> "PopupWatcher":
        """用例级规则追加在内置规则之后；同名规则以用例为准。"""
        if not case_rules:
            return cls()
        merged = list(BUILTIN_RULES)
        case_names = {r.get("name") for r in case_rules if r.get("name")}
        merged = [r for r in merged if r.get("name") not in case_names]
        merged.extend(case_rules)
        return cls(merged)

    # ---------- 扫描 ----------

    def _exhausted(self, rule: dict[str, Any]) -> bool:
        name = rule.get("name", "?")
        limit = int(rule.get("max_dismiss", self.default_max))
        return self._counts.get(name, 0) >= limit

    def _mark(self, rule: dict[str, Any], method: str) -> None:
        name = rule.get("name", "?")
        self._counts[name] = self._counts.get(name, 0) + 1
        self.events.append(DismissEvent(rule=name, method=method))
        log.info("已关闭弹窗", ctx={"rule": name, "method": method, "count": self._counts[name]})

    def sweep(self, driver) -> list[DismissEvent]:
        """扫描一轮；返回本次关闭的事件列表。无 u2 能力时直接返回空。"""
        self._driver = driver
        u2 = None
        try:
            u2 = driver.u2()
        except Exception:
            u2 = None
        if u2 is None:
            return []

        dismissed: list[DismissEvent] = []
        for rule in self.rules:
            if self._exhausted(rule):
                continue
            match = rule.get("match") or {}
            if not u2.exists(match, timeout=0.3):
                continue
            close = rule.get("close") or {}
            method = self._dismiss(u2, close)
            if method:
                self._mark(rule, method)
                dismissed.append(DismissEvent(rule=rule.get("name", "?"), method=method))
                # 关一个就重新扫，避免连环弹窗误点
                break
        return dismissed

    def _dismiss(self, u2, close: dict[str, Any]) -> str | None:
        """执行关闭动作，返回实际使用的方式；失败返回 None。"""
        if "by" in close:
            hit = u2.tap_by(close["by"], timeout=1.0)
            if hit is not None:
                return "by"
            return None
        if "key" in close:
            try:
                key = str(close["key"]).lower()
                self._driver.keyevent("back" if key in {"back", "backspace"} else "home")
                return "key"
            except Exception:
                return None
        if "tap" in close:
            x, y = close["tap"][0], close["tap"][1]
            try:
                self._driver.tap(int(x), int(y))
                return "tap"
            except Exception:
                return None
        return None

    def summary(self) -> dict[str, Any]:
        return {
            "dismissed_total": len(self.events),
            "counts": dict(self._counts),
            "events": [e.to_dict() for e in self.events],
        }
