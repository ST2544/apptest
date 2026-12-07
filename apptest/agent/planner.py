"""自然语言 → YAML 用例（步骤序列）。

产物是标准用例文件，可直接人工修改、进代码库、被 `apptest run` 复用；
大模型只是「起草」，不参与执行决策。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ..core.errors import CaseSchemaError, LLMResponseError
from ..core.logging_setup import get_logger
from ..runner.case_parser import KNOWN_ACTIONS
from .client import LLMClient, extract_json
from .prompts import PLAN_SYSTEM, plan_user_prompt

log = get_logger("agent.planner")


@dataclass(slots=True)
class CaseDraft:
    name: str
    app: str
    package: str | None
    steps: list[dict[str, Any]]
    instruction: str = ""
    warnings: list[str] = field(default_factory=list)

    def to_yaml(self) -> str:
        import yaml

        data: dict[str, Any] = {
            "name": self.name,
            "description": f"由自然语言生成：{self.instruction}" if self.instruction else "",
            "author": "ai-agent",
            "app": self.app,
        }
        if self.package:
            data["package"] = self.package
        data["fail_fast"] = True
        data["steps"] = self.steps
        return yaml.safe_dump(data, allow_unicode=True, sort_keys=False, width=120)

    def save(self, path: str | Path) -> Path:
        p = Path(path)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(self.to_yaml(), encoding="utf-8")
        log.info("用例草稿已保存", ctx={"path": str(p), "steps": len(self.steps)})
        return p

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "app": self.app,
            "package": self.package,
            "steps": self.steps,
            "instruction": self.instruction,
            "warnings": self.warnings,
        }


class Planner:
    def __init__(self, client: LLMClient) -> None:
        self.client = client

    def plan(
        self,
        instruction: str,
        *,
        app: str,
        package: str | None = None,
        catalog: list[dict[str, Any]] | None = None,
        device: dict[str, Any] | None = None,
        screen_size: tuple[int, int] = (1080, 1920),
    ) -> CaseDraft:
        prompt = plan_user_prompt(
            instruction,
            app=app,
            package=package,
            catalog=catalog or [],
            device=device or {},
            screen_size=screen_size,
        )
        raw = self.client.chat(
            [
                {"role": "system", "content": PLAN_SYSTEM},
                {"role": "user", "content": prompt},
            ],
            json_mode=True,
        )
        data = extract_json(raw)
        steps_raw = data.get("steps")
        if steps_raw is None and isinstance(data.get("case"), dict):
            steps_raw = data["case"].get("steps")
        if not isinstance(steps_raw, list) or not steps_raw:
            raise LLMResponseError("规划结果缺少 steps 列表", raw=raw)

        draft = CaseDraft(
            name=str(data.get("name") or instruction[:20] or "AI 用例"),
            app=str(data.get("app") or app),
            package=data.get("package") or package,
            steps=[],
            instruction=instruction,
        )
        for i, raw_step in enumerate(steps_raw, start=1):
            step = self._normalize_step(i, raw_step, draft.warnings)
            if step:
                draft.steps.append(step)

        if not draft.steps:
            raise LLMResponseError("规划结果中没有可用步骤", raw=raw)
        if draft.warnings:
            log.warning("规划结果存在被修正的步骤", ctx={"warnings": draft.warnings})
        log.info(
            "规划完成",
            ctx={"name": draft.name, "steps": len(draft.steps), "app": draft.app},
        )
        return draft

    # ---------- 归一化 ----------

    @staticmethod
    def _normalize_step(idx: int, raw: Any, warnings: list[str]) -> dict[str, Any] | None:
        if not isinstance(raw, dict):
            warnings.append(f"step{idx}: 不是对象，已丢弃")
            return None
        action = str(raw.get("action") or "").strip().lower()
        if action not in KNOWN_ACTIONS:
            warnings.append(f"step{idx}: 未知 action「{action}」，已丢弃")
            return None

        step: dict[str, Any] = {"action": action}
        for key in ("element", "text", "key", "message", "direction", "package", "apk", "desc"):
            if raw.get(key) not in (None, ""):
                step[key] = raw[key]
        for key in ("timeout", "duration", "seconds", "threshold"):
            if raw.get(key) is not None:
                try:
                    step[key] = float(raw[key])
                except (TypeError, ValueError):
                    warnings.append(f"step{idx}: {key} 非数字，已忽略")
        for key in ("x", "y"):
            if raw.get(key) is not None:
                try:
                    step[key] = int(float(raw[key]))
                except (TypeError, ValueError):
                    warnings.append(f"step{idx}: {key} 非整数，已忽略")

        # start/end 支持 [[x,y],[x,y]] 或 [x,y] 两种写法
        for key in ("start", "end"):
            if isinstance(raw.get(key), (list, tuple)) and len(raw[key]) == 2:
                step[key] = [int(float(v)) for v in raw[key]]

        if action in {"input", "wait_element", "assert_exists", "assert_not_exists"} and not step.get("element"):
            warnings.append(f"step{idx}: {action} 缺少 element，已丢弃")
            return None
        if action == "input" and "text" not in step:
            step["text"] = ""
        if action in {"tap", "long_tap"} and not step.get("element") and (
            "x" not in step or "y" not in step
        ):
            warnings.append(f"step{idx}: {action} 缺少 element 或坐标，已丢弃")
            return None
        if action == "keyevent" and not step.get("key"):
            warnings.append(f"step{idx}: keyevent 缺少 key，已丢弃")
            return None
        if action == "swipe" and not step.get("direction") and not (
            step.get("start") and step.get("end")
        ):
            warnings.append(f"step{idx}: swipe 缺少 direction/坐标，已丢弃")
            return None
        return step


def load_draft(path: str | Path) -> CaseDraft:  # pragma: no cover - 便于外部复用
    """从已保存的 YAML 读回草稿（审核后二次执行用）。"""
    import yaml

    p = Path(path)
    if not p.exists():
        raise CaseSchemaError(f"用例文件不存在：{p}")
    data = yaml.safe_load(p.read_text(encoding="utf-8")) or {}
    return CaseDraft(
        name=str(data.get("name") or p.stem),
        app=str(data.get("app") or "demo"),
        package=data.get("package"),
        steps=list(data.get("steps") or []),
    )
