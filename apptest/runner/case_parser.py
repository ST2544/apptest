"""用例 DSL：YAML 描述「先点啥、再点啥、点了之后输入什么」。

本次改造要点（100% 向后兼容旧用例）：
1. 支持 L1 UI 树控件定位 `selector`（`resource_id` / `id_contains` / `text` / `text_contains` /
   `content_desc` / `desc_contains` / `class_name` / `index`），可与 `element`（L2 CV）同时配置，
   执行时自动按「L1 UI 树 -> L2 CV 模板 -> L3 VL 自愈」三级漏斗降级；
2. 修复 `swipe` 的 `from` / `to` 坐标未解析的 Bug；
3. 新增 `setup` / `teardown` 生命周期步骤、`watchers` 弹窗守护规则；
4. 新增 `wait_stable`（画面静止等待）、`clear_data`（清应用数据）、`open_deeplink`（DeepLink 直达）。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

from ..core.errors import CaseError, CaseSchemaError

VAR_RE = re.compile(r"\{\{\s*([A-Za-z_][A-Za-z0-9_]*)\s*\}\}")

ACTIONS_WITH_TARGET = {
    "wait_element",
    "assert_exists",
    "assert_not_exists",
}

# 保留旧常量名，兼容 agent/planner.py 等外部引用
ACTIONS_WITH_ELEMENT = ACTIONS_WITH_TARGET | {"input"}

KNOWN_ACTIONS = ACTIONS_WITH_ELEMENT | {
    "tap",
    "long_tap",
    "launch_app",
    "stop_app",
    "install_app",
    "clear_data",
    "open_deeplink",
    "swipe",
    "keyevent",
    "sleep",
    "wait_stable",
    "screenshot",
}

DIRECTIONS = {"up", "down", "left", "right"}

SELECTOR_KEYS = {
    "resource_id",
    "id",
    "id_contains",
    "text",
    "text_contains",
    "content_desc",
    "desc",
    "desc_contains",
    "class_name",
    "class",
    "clickable",
    "enabled",
    "index",
}


@dataclass(slots=True)
class WatcherRule:
    """弹窗守护规则：当主步骤找不到目标时自动检测并点击关闭。"""

    name: str
    selector: dict[str, Any] | None = None
    element: str | None = None
    threshold: float | None = None


@dataclass(slots=True)
class Step:
    index: int
    action: str
    # 定位：支持 L1 UI 树 (selector) + L2 CV 模板 (element) + 绝对坐标 (x, y)
    selector: dict[str, Any] | None = None
    element: str | None = None
    x: int | None = None
    y: int | None = None
    # 输入
    text: str | None = None
    # 应用 / DeepLink
    package: str | None = None
    apk: str | None = None
    uri: str | None = None
    # 滑动
    direction: str | None = None
    start: tuple[int, int] | None = None
    end: tuple[int, int] | None = None
    duration: float = 0.5
    # 等待/断言/画面静止
    timeout: float = 10.0
    threshold: float | None = None
    stable_threshold: float = 0.01
    stable_interval: float = 0.5
    message: str = ""
    # 按键
    key: str | None = None
    # 睡眠
    seconds: float = 1.0
    # 原始备注
    desc: str = ""

    def describe(self) -> str:
        parts = [f"#{self.index}", self.action]
        if self.selector:
            parts.append(f"selector={self.selector}")
        if self.element:
            parts.append(f"element={self.element}")
        if self.x is not None:
            parts.append(f"pos=({self.x},{self.y})")
        if self.text is not None:
            parts.append(f"text_len={len(self.text)}")
        if self.uri:
            parts.append(f"uri={self.uri}")
        if self.direction:
            parts.append(f"dir={self.direction}")
        if self.key:
            parts.append(f"key={self.key}")
        if self.desc:
            parts.append(f"// {self.desc}")
        return " ".join(parts)


@dataclass(slots=True)
class TestCase:
    name: str
    path: Path
    app: str = "demo"
    package: str | None = None
    apk: str | None = None
    description: str = ""
    author: str = ""
    tags: list[str] = field(default_factory=list)
    params: dict[str, str] = field(default_factory=dict)
    setup: list[Step] = field(default_factory=list)
    steps: list[Step] = field(default_factory=list)
    teardown: list[Step] = field(default_factory=list)
    watchers: list[WatcherRule] = field(default_factory=list)
    enable_default_watchers: bool = True
    # 失败即停 (默认)；False 则失败后继续执行后续步骤
    fail_fast: bool = True

    @property
    def step_count(self) -> int:
        return len(self.steps)


class CaseParser:
    """解析 + 校验，错误信息必须能让人直接定位 YAML 的哪一行。"""

    def __init__(self, params: dict[str, str] | None = None) -> None:
        self.params = params or {}

    def load(self, path: str | Path) -> TestCase:
        p = Path(path)
        if not p.exists():
            raise CaseError(f"用例文件不存在: {p}")
        try:
            raw = yaml.safe_load(p.read_text(encoding="utf-8"))
        except yaml.YAMLError as exc:
            raise CaseSchemaError(
                f"YAML 语法错误: {p}", details={"error": str(exc)[:400]}
            ) from exc
        if not isinstance(raw, dict):
            raise CaseSchemaError(f"用例根节点必须是字典: {p}")

        case = TestCase(
            name=str(raw.get("name") or p.stem),
            path=p,
            app=str(raw.get("app") or "demo"),
            package=raw.get("package"),
            apk=raw.get("apk"),
            description=str(raw.get("description") or ""),
            author=str(raw.get("author") or ""),
            tags=[str(t) for t in (raw.get("tags") or [])],
            params={str(k): str(v) for k, v in (raw.get("params") or {}).items()},
            enable_default_watchers=bool(raw.get("enable_default_watchers", True)),
            fail_fast=bool(raw.get("fail_fast", True)),
        )

        steps_raw = raw.get("steps")
        if not steps_raw or not isinstance(steps_raw, list):
            raise CaseSchemaError(f"用例缺少 steps 或 steps 不是列表: {p}")

        merged_params = {**case.params, **self.params}

        for i, s in enumerate(raw.get("setup") or [], start=1):
            case.setup.append(self._parse_step(i, s, p, merged_params, section="setup"))
        for i, s in enumerate(steps_raw, start=1):
            case.steps.append(self._parse_step(i, s, p, merged_params, section="steps"))
        for i, s in enumerate(raw.get("teardown") or [], start=1):
            case.teardown.append(self._parse_step(i, s, p, merged_params, section="teardown"))
        for i, w in enumerate(raw.get("watchers") or [], start=1):
            case.watchers.append(self._parse_watcher(i, w, p, merged_params))

        self._validate(case, p)
        return case

    # ---------- 辅助替换与解析 ----------

    @staticmethod
    def _sub(v: Any, params: dict[str, str]) -> Any:
        if isinstance(v, str):
            return VAR_RE.sub(lambda m: str(params.get(m.group(1), m.group(0))), v)
        return v

    @classmethod
    def _parse_selector(
        cls, raw: Any, params: dict[str, str], where: dict[str, Any]
    ) -> dict[str, Any] | None:
        if raw is None:
            return None
        if not isinstance(raw, dict):
            raise CaseSchemaError("selector 必须是字典", details=where)
        unknown = set(raw.keys()) - SELECTOR_KEYS
        if unknown:
            raise CaseSchemaError(
                f"selector 包含未知字段: {', '.join(sorted(unknown))}",
                details=where,
            )
        out: dict[str, Any] = {}
        for k, v in raw.items():
            if v is not None:
                out[k] = cls._sub(v, params)
        return out or None

    @staticmethod
    def _parse_point(raw: Any, field_name: str, where: dict[str, Any]) -> tuple[int, int] | None:
        if raw is None:
            return None
        if isinstance(raw, (list, tuple)) and len(raw) == 2:
            return (int(raw[0]), int(raw[1]))
        raise CaseSchemaError(f"{field_name} 必须是 [x, y] 二元列表", details=where)

    def _parse_watcher(
        self, idx: int, raw: Any, case_path: Path, params: dict[str, str]
    ) -> WatcherRule:
        where = {"case": str(case_path), "watcher": idx}
        if not isinstance(raw, dict):
            raise CaseSchemaError("每个 watcher 必须是字典", details=where)
        sel = self._parse_selector(raw.get("selector"), params, where)
        el = self._sub(raw.get("element"), params)
        if not sel and not el:
            raise CaseSchemaError("watcher 必须提供 selector 或 element", details=where)
        th = float(raw["threshold"]) if raw.get("threshold") is not None else None
        return WatcherRule(
            name=str(raw.get("name") or f"watcher#{idx}"),
            selector=sel,
            element=el,
            threshold=th,
        )

    # ---------- 单步解析 ----------

    def _parse_step(
        self,
        idx: int,
        raw: Any,
        case_path: Path,
        params: dict[str, str],
        *,
        section: str = "steps",
    ) -> Step:
        where = {"case": str(case_path), "section": section, "step": idx}
        if not isinstance(raw, dict):
            raise CaseSchemaError("每个 step 必须是字典", details=where)

        action = raw.get("action")
        if not action or not isinstance(action, str):
            raise CaseSchemaError("step 缺少 action 字段", details=where)
        action = action.strip().lower()
        if action not in KNOWN_ACTIONS:
            raise CaseSchemaError(
                f"未知 action「{action}」，可用：{', '.join(sorted(KNOWN_ACTIONS))}",
                details=where,
            )

        def _coord(key: str) -> int | None:
            v = raw.get(key)
            return int(v) if v is not None else None

        direction = raw.get("direction")
        if direction is not None:
            direction = str(direction).lower()
            if direction not in DIRECTIONS:
                raise CaseSchemaError(
                    f"direction 必须是 {'/'.join(sorted(DIRECTIONS))}",
                    details=where,
                )

        # 修复：正确解析 swipe 的 from/to (兼容 start/end 别名)
        start = self._parse_point(raw.get("from", raw.get("start")), "from", where)
        end = self._parse_point(raw.get("to", raw.get("end")), "to", where)

        step = Step(
            index=idx,
            action=action,
            selector=self._parse_selector(raw.get("selector"), params, where),
            element=self._sub(raw.get("element"), params),
            x=_coord("x"),
            y=_coord("y"),
            text=self._sub(raw.get("text"), params),
            package=self._sub(raw.get("package"), params),
            apk=self._sub(raw.get("apk"), params),
            uri=self._sub(raw.get("uri"), params),
            direction=direction,
            start=start,
            end=end,
            duration=float(raw.get("duration", 0.5)),
            timeout=float(raw.get("timeout", 10.0)),
            threshold=float(raw["threshold"]) if raw.get("threshold") is not None else None,
            stable_threshold=float(raw.get("stable_threshold", 0.01)),
            stable_interval=float(raw.get("stable_interval", 0.5)),
            message=str(raw.get("message") or ""),
            key=self._sub(raw.get("key"), params),
            seconds=float(raw.get("seconds", 1.0)),
            desc=str(raw.get("desc") or raw.get("#") or ""),
        )
        if step.threshold is not None and not (0 < step.threshold <= 1):
            raise CaseSchemaError("threshold 必须在 (0, 1]", details=where)
        return step

    # ---------- 结构校验 ----------

    @staticmethod
    def _validate(case: TestCase, path: Path) -> None:
        problems: list[str] = []
        need_pos_or_target = {"tap", "long_tap"}

        all_sections = (
            ("setup", case.setup),
            ("steps", case.steps),
            ("teardown", case.teardown),
        )
        for sec_name, step_list in all_sections:
            for s in step_list:
                tag = f"{sec_name}#{s.index}({s.action})"
                has_target = bool(s.selector or s.element)
                has_xy = s.x is not None and s.y is not None

                if s.action in need_pos_or_target and not has_target and not has_xy:
                    problems.append(f"{tag}: 需要 selector、element 或 x+y 坐标")

                if s.action in ACTIONS_WITH_TARGET and not has_target:
                    problems.append(f"{tag}: 必须提供 selector 或 element")

                if s.action == "input":
                    if not has_target and not has_xy:
                        problems.append(f"{tag}: input 需要 selector、element 或 x+y 坐标")
                    if s.text is None:
                        problems.append(f"{tag}: input 必须提供 text (可为空字符串)")

                if s.action == "swipe":
                    if not s.direction and not (s.start and s.end):
                        problems.append(f"{tag}: 需要 direction 或 from+to")
                    if s.direction and (s.start or s.end):
                        problems.append(f"{tag}: direction 与 from+to 不能同时使用")

                if s.action == "keyevent" and not s.key:
                    problems.append(f"{tag}: 必须提供 key")

                if s.action == "install_app" and not s.apk and not case.apk:
                    problems.append(f"{tag}: 需要 apk 路径 (step 或用例级)")

                if s.action == "open_deeplink" and not s.uri:
                    problems.append(f"{tag}: open_deeplink 必须提供 uri")

        if problems:
            raise CaseSchemaError(
                f"用例校验失败: {path.name}",
                details={"problems": problems},
            )


def parse_swipe_coords(
    direction: str,
    screen_w: int,
    screen_h: int,
) -> tuple[tuple[int, int], tuple[int, int]]:
    """方向滑动 -> 屏幕坐标 (默认从屏幕中间 60% 区域内滑)。"""
    cx, cy = screen_w // 2, screen_h // 2
    d = int(min(screen_w, screen_h) * 0.3)
    if direction == "up":
        return (cx, cy + d), (cx, cy - d)
    if direction == "down":
        return (cx, cy - d), (cx, cy + d)
    if direction == "left":
        return (cx + d, cy), (cx - d, cy)
    if direction == "right":
        return (cx - d, cy), (cx + d, cy)
    raise CaseError(f"未知滑动方向: {direction}")
