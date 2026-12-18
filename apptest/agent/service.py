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
from ..vision.matcher import MatchResult, TemplateMatcher, find_element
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
        """失败自愈（小模型环境版）。

        设计原则：本地开源小模型（4B 级）报的精确框坐标不可信，不能拿它的
        center() 直接 tap，否则容易点偏。因此这里的职责拆分是：

        1. 视觉模型只负责「语义确认」：目标在不在当前屏幕（found=true）。
           它返回的 box 仅作参考，不作为点击依据。
        2. 真正决定点哪里的，回退给 CV 模板匹配（find_element）：
           - 目标元素已在图标库 → 直接在新截图上重新做模板匹配，命中就点；
           - 目标元素不在图标库 → 不再用模型坐标硬点，只把候选裁进候选库，
             返回未自愈，避免点错位置污染测试结果。
        """
        if self.session is None:
            self.session = self.detector.new_session(
                tc.app or self.app or "demo", session_id=self.run_id
            )
        target = step.element or step.desc or step.action
        action = step.action

        # ---------- 第一步：模型只确认「在不在」，不取它的坐标 ----------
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
            log.info("自愈：模型判断目标不在当前屏幕，放弃", ctx={"step": step.index, "target": target})
            return None

        # ---------- 第二步：坐标交回 CV，而不是用模型框中心点 ----------
        # 纯确认类动作：模型已看到，等价于等待/断言成功，无需点击、无需 CV。
        if action in {"wait_element", "assert_exists"}:
            return self._heal_confirm(step, cand, source="vl-confirm")
        if action == "assert_not_exists":
            # 「不应存在」被模型看到了，断言反而失败，不自愈。
            return None

        # 可点击动作：优先在图标库里找该元素，用 CV 在新截图上重新定位。
        el = None
        if step.element:
            el = self.registry.try_get(step.element, app=tc.app or None)

        m: MatchResult | None = None
        if el is not None:
            try:
                m = find_element(TemplateMatcher(self.s.vision), shot, el)
            except AppTestError as exc:
                log.warning("自愈：CV 重新匹配失败", ctx={"step": step.index, "error": str(exc)[:200]})
                m = None

        if m is None or not m.found:
            # 图标库里没有 / CV 也没匹配上：小模型坐标不可信，不硬点。
            # 候选已由 detector.locate 裁进候选库，等人工审核入库后下次即可 CV 命中。
            log.info(
                "自愈：模型确认目标存在，但图标库无此元素或 CV 未命中，放弃自动点击",
                ctx={"step": step.index, "target": target, "candidate": str(self.session.dir / cand.image)},
            )
            return {
                "healed": False,
                "element": cand.name,
                "box": list(cand.box),
                "confidence": round(cand.confidence, 3),
                "candidates": str(self.session.dir),
                "note": "模型确认目标存在，但本地小模型坐标不可信且图标库无匹配模板，"
                        "未自动点击；候选已存候选库，请审核入库后由 CV 定位。",
            }

        # ---------- 第三步：CV 命中，用 CV 的坐标执行动作 ----------
        try:
            if action == "input":
                self.driver.tap(m.x, m.y)
                self.driver.wait(0.6)
                self.driver.input_text(step.text or "")
            elif action == "long_tap":
                self.driver.long_tap(m.x, m.y, duration=step.duration)
            else:
                self.driver.tap(m.x, m.y)
        except AppTestError as exc:
            log.warning("自愈动作执行失败", ctx={"step": step.index, "error": str(exc)[:200]})
            return None

        log.info(
            "视觉自愈成功（CV 重新定位）",
            ctx={
                "step": step.index,
                "action": action,
                "element": el.key if el else cand.name,
                "tap": [m.x, m.y],
                "score": round(m.score, 4),
            },
        )
        return {
            "healed": True,
            "element": el.key if el else cand.name,
            "box": list(m.box or cand.box),
            "tap": [m.x, m.y],
            "score": round(m.score, 4),
            "confidence": round(cand.confidence, 3),
            "source": "cv-after-vl-confirm",
            "candidates": str(self.session.dir),
            "note": "模型确认目标存在，CV 在新截图上重新匹配成功后点击。",
        }

    def _heal_confirm(self, step, cand, *, source: str) -> dict[str, Any]:
        """纯确认类动作（wait_element / assert_exists）：模型已看到，无需点击。"""
        log.info(
            "视觉自愈成功（模型确认存在）",
            ctx={"step": step.index, "action": step.action, "element": cand.name},
        )
        return {
            "healed": True,
            "element": cand.name,
            "box": list(cand.box),
            "confidence": round(cand.confidence, 3),
            "source": source,
            "candidates": str(self.session.dir),
            "note": "模型确认目标已出现在屏幕，等待/断言视为通过。",
        }
