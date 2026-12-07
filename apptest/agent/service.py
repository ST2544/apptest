"""AI Agent 服务：一句话 → 规划 → 执行 → 视觉自愈 → 产物归档。

设计边界：
- 大模型只负责「起草步骤」和「在失败时看图定位」，动作仍由 Runner/driver 下发；
- 每次运行都会把模型识别到的元素裁进候选库，人工审核后才进正式图标库——
  自动识别不会被悄悄当成可信元素，避免用例随模型幻觉一起漂移。
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from ..core.config import Settings, get_settings
from ..core.errors import AppTestError, LLMError
from ..core.logging_setup import get_logger, new_run_id
from ..driver import Driver, create_driver
from ..runner.case_parser import CaseParser, TestCase
from ..runner.engine import Runner, RunResult
from ..vision.candidates import CandidateSession
from ..vision.registry import ElementRegistry
from .client import LLMClient
from .detector import ElementDetector
from .planner import CaseDraft, Planner

log = get_logger("agent.service")


class AgentService:
    def __init__(
        self,
        *,
        settings: Settings | None = None,
        driver: Driver | None = None,
        run_id: str | None = None,
    ) -> None:
        self.s = settings or get_settings()
        self._driver = driver
        self.run_id = run_id or new_run_id()
        self.client = LLMClient(self.s.llm)
        self.detector = ElementDetector(self.client, self.s.runtime.candidates_dir)
        self.registry = ElementRegistry(self.s.runtime.elements_dir).load()
        self.session: CandidateSession | None = None
        self.app = ""

    # ---------- 资源 ----------

    @property
    def driver(self) -> Driver:
        if self._driver is None:
            self._driver = create_driver(settings=self.s)
        return self._driver

    def close(self) -> None:
        if self._driver is not None:
            self._driver.close()
            self._driver = None

    @property
    def run_dir(self) -> Path:
        return self.s.runtime.runs_dir / self.run_id

    # ---------- 规划 ----------

    def plan(
        self,
        instruction: str,
        *,
        app: str | None = None,
        package: str | None = None,
        detect: bool = True,
        page: str = "",
    ) -> tuple[CaseDraft, Path]:
        """拍照 → 识别可点元素（存候选库）→ 生成用例草稿。"""
        shots = self.run_dir / "shots"
        shots.mkdir(parents=True, exist_ok=True)

        app_key = app or "demo"
        self.app = app_key
        self.session = self.detector.new_session(app_key, session_id=self.run_id)

        if detect:
            try:
                screen = self.driver.screenshot(shots / "ai_initial.png")
                self.session = self.detector.detect(
                    screen, app=app_key, page=page, session=self.session
                )
            except LLMError as exc:
                # 识别失败不阻塞规划：图标库仍可作为规划依据
                log.warning("整屏元素识别失败，仅用图标库规划", ctx={"error": str(exc)[:200]})

        catalog = self._catalog()
        draft = Planner(self.client).plan(
            instruction,
            app=app_key,
            package=package,
            catalog=catalog,
            device=self.driver.info.to_dict(),
            screen_size=self.driver.window_size(),
        )
        plan_path = draft.save(self.run_dir / "plan.yaml")
        return draft, plan_path

    def _catalog(self) -> list[dict[str, Any]]:
        catalog: list[dict[str, Any]] = [
            {"name": el.name, "description": el.description, "page": el.page}
            for el in self.registry.get_unique()
        ]
        if self.session is not None:
            known = {c["name"] for c in catalog}
            for cand in self.session.items:
                if cand.name in known:
                    continue
                catalog.append(
                    {
                        "name": cand.name,
                        "description": cand.description,
                        "page": cand.page,
                    }
                )
        return catalog

    # ---------- 执行 ----------

    def run(
        self,
        instruction: str,
        *,
        app: str | None = None,
        package: str | None = None,
        detect: bool = True,
        save_case: bool = False,
        page: str = "",
    ) -> RunResult:
        draft, plan_path = self.plan(
            instruction, app=app, package=package, detect=detect, page=page
        )
        case = CaseParser().load(plan_path)

        artifacts = {
            "plan": str(plan_path),
            "instruction": instruction,
        }
        if self.session is not None and self.session.items:
            artifacts["candidates"] = str(self.session.dir)

        runner = Runner(
            settings=self.s,
            driver=self.driver,
            registry=self.registry,
            run_id=self.run_id,
            heal_hook=self._heal,
        )
        result = runner.run_case(case, artifacts=artifacts)

        if save_case:
            target = self.s.runtime.cases_dir / "generated" / f"{self.run_id}_{plan_path.stem}.yaml"
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(draft.to_yaml(), encoding="utf-8")
            result.artifacts["case"] = str(target)
            log.info("用例已归档", ctx={"path": str(target)})
        return result

    # ---------- 视觉自愈 ----------

    def _heal(self, tc: TestCase, step, sr, shots: Path) -> dict[str, Any] | None:
        """元素匹配失败时，让视觉模型看图定位 → 裁剪入库 → 用坐标重试一次。"""
        if self.session is None:
            self.session = self.detector.new_session(tc.app or self.app or "demo", session_id=self.run_id)
        target = step.element or step.desc or step.action
        try:
            shot = self.driver.screenshot(shots / f"heal{step.index}_{step.action}.png")
            cand = self.detector.locate(
                shot,
                target,
                app=tc.app or self.app or "demo",
                session=self.session,
                name_hint=step.element,
            )
        except AppTestError as exc:
            log.warning("视觉自愈失败", ctx={"step": step.index, "error": str(exc)[:200]})
            return None
        if cand is None:
            return None

        x, y = cand.center()
        action = step.action
        try:
            if action == "input":
                self.driver.tap(x, y)
                self.driver.wait(0.6)
                self.driver.input_text(step.text or "")
            elif action == "long_tap":
                self.driver.long_tap(x, y, duration=step.duration)
            elif action in {"wait_element", "assert_exists"}:
                # 已经看到了，等价于等待/断言成功，无需点击
                pass
            elif action == "assert_not_exists":
                return None
            else:
                self.driver.tap(x, y)
        except AppTestError as exc:
            log.warning("自愈动作执行失败", ctx={"step": step.index, "error": str(exc)[:200]})
            return None

        log.info(
            "视觉自愈成功",
            ctx={
                "step": step.index,
                "action": action,
                "element": cand.name,
                "tap": [x, y],
                "candidate": str(self.session.dir / cand.image),
            },
        )
        return {
            "healed": True,
            "element": cand.name,
            "box": list(cand.box),
            "tap": [x, y],
            "confidence": round(cand.confidence, 3),
            "candidates": str(self.session.dir),
            "note": "元素未命中图标库，已由视觉模型定位并裁入候选库，请审核后入库",
        }
