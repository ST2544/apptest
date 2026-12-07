"""用例 DSL：YAML 描述「先点啥、再点啥、点了之后输入什么」。

最小示例（demos/cases/login.yaml）：

    name: 登录冒烟
    app: demo
    package: com.example.demo
    steps:
      - action: launch_app
      - action: tap
        element: login_btn          # 到图标库里找，没有就用 x/y
      - action: input
        element: username_icon      # 先点击该图标定位输入框
        text: "hello@test.com"
      - action: assert_exists
        element: home_avatar
        message: 登录后应能看到头像

动作一览：
    launch_app / stop_app / install_app
    tap / long_tap          element 或 x,y
    input                   element（先点击聚焦）+ text
    swipe                   from [x,y] to [x,y]，或 direction: up/down/left/right
    wait_element            element，timeout 秒内轮询
    assert_exists           element；断言失败 => 用例失败
    assert_not_exists       element
    keyevent                key: back/home/...
    sleep                   seconds

模板变量：{{var}}，来自用例 params 或运行时 --param k=v，
用于把账号等敏感数据放在环境变量/调度参数里而不是写死在用例中。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

from ..core.errors import CaseError, CaseSchemaError

VAR_RE = re.compile(r"\{\{\s*([A-Za-z_][A-Za-z0-9_]*)\s*\}\}")

ACTIONS_WITH_ELEMENT = {
    "input", "wait_element",
    "assert_exists", "assert_not_exists",
}

KNOWN_ACTIONS = ACTIONS_WITH_ELEMENT | {
    "tap", "long_tap", "launch_app", "stop_app", "install_app", "swipe",
    "keyevent", "sleep", "screenshot",
}

DIRECTIONS = {"up", "down", "left", "right"}


@dataclass(slots=True)
class Step:
    index: int
    action: str
    # 定位
    element: str | None = None
    x: int | None = None
    y: int | None = None
    # 输入
    text: str | None = None
    # 应用
    package: str | None = None
    apk: str | None = None
    # 滑动
    direction: str | None = None
    start: tuple[int, int] | None = None
    end: tuple[int, int] | None = None
    duration: float = 0.5
    # 等待/断言
    timeout: float = 10.0
    threshold: float | None = None
    message: str = ""
    # 按键
    key: str | None = None
    # 睡眠
    seconds: float = 1.0
    # 原始备注
    desc: str = ""

    def describe(self) -> str:
        parts = [f"#{self.index}", self.action]
        if self.element:
            parts.append(f"element={self.element}")
        if self.x is not None:
            parts.append(f"pos=({self.x},{self.y})")
        if self.text is not None:
            parts.append(f"text_len={len(self.text)}")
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
    steps: list[Step] = field(default_factory=list)
    # 失败即停（默认）；False 则失败后继续执行后续步骤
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
            raise CaseError(f"用例文件不存在：{p}")
        try:
            raw = yaml.safe_load(p.read_text(encoding="utf-8"))
        except yaml.YAMLError as exc:
            raise CaseSchemaError(f"YAML 语法错误：{p}", details={"error": str(exc)[:400]}) from exc
        if not isinstance(raw, dict):
            raise CaseSchemaError(f"用例根节点必须是字典：{p}")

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
            fail_fast=bool(raw.get("fail_fast", True)),
        )

        steps_raw = raw.get("steps")
        if not steps_raw or not isinstance(steps_raw, list):
            raise CaseSchemaError(f"用例缺少 steps 或 steps 不是列表：{p}")

        merged_params = {**case.params, **self.params}
        for i, s in enumerate(steps_raw, start=1):
            case.steps.append(self._parse_step(i, s, p, merged_params))
        self._validate(case, p)
        return case

    # ---------- 单步解析 ----------

    def _parse_step(self, idx: int, raw: Any, case_path: Path, params: dict[str, str]) -> Step:
        where = {"case": str(case_path), "step": idx}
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

        def _sub(v: Any) -> Any:
            """模板变量替换 {{var}}。"""
            if isinstance(v, str):
                return VAR_RE.sub(lambda m: str(params.get(m.group(1), m.group(0))), v)
            return v

        def _coord(key_x: str, key_y: str) -> int | None:
            v = raw.get(key_x)
            return int(v) if v is not None else None

        direction = raw.get("direction")
        if direction is not None:
            direction = str(direction).lower()
            if direction not in DIRECTIONS:
                raise CaseSchemaError(
                    f"direction 必须是 {'/'.join(sorted(DIRECTIONS))}",
                    details=where,
                )

        step = Step(
            index=idx,
            action=action,
            element=_sub(raw.get("element")),
            x=_coord("x", "y"),
            y=_coord("y", "x"),
            text=_sub(raw.get("text")),
            package=_sub(raw.get("package")),
            apk=_sub(raw.get("apk")),
            direction=direction,
            duration=float(raw.get("duration", 0.5)),
            timeout=float(raw.get("timeout", 10.0)),
            threshold=float(raw["threshold"]) if raw.get("threshold") is not None else None,
            message=str(raw.get("message") or ""),
            key=_sub(raw.get("key")),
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
        need_pos_or_element = {"tap", "long_tap"}

        for s in case.steps:
            tag = f"step#{s.index}({s.action})"
            if s.action in need_pos_or_element and not s.element and (s.x is None or s.y is None):
                problems.append(f"{tag}: 需要 element 或 x+y 坐标")

            if s.action in ACTIONS_WITH_ELEMENT and not s.element:
                problems.append(f"{tag}: 必须提供 element")

            if s.action == "input" and s.text is None:
                problems.append(f"{tag}: input 必须提供 text（可为空字符串）")

            if s.action == "swipe":
                if not s.direction and not (s.start and s.end):
                    # start/end 形式：from/to
                    problems.append(f"{tag}: 需要 direction 或 from+to")
                if s.direction and (s.start or s.end):
                    problems.append(f"{tag}: direction 与 from/to 不能同时使用")

            if s.action == "keyevent" and not s.key:
                problems.append(f"{tag}: 必须提供 key")

            if s.action in {"install_app"} and not s.apk and not case.apk:
                problems.append(f"{tag}: 需要 apk 路径（step 或用例级）")

        if problems:
            raise CaseSchemaError(
                f"用例校验失败：{path.name}",
                details={"problems": problems},
            )


def parse_swipe_coords(
    direction: str,
    screen_w: int,
    screen_h: int,
) -> tuple[tuple[int, int], tuple[int, int]]:
    """方向滑动 -> 屏幕坐标（默认从屏幕中间 60% 区域内滑）。"""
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
    raise CaseError(f"未知滑动方向：{direction}")
