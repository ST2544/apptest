"""执行引擎：把 YAML 用例变成真实设备动作，并记录每一步的可观测数据。

本次改造要点（阶段 1 确定性底座）：
1. 三级定位漏斗：L1 UI 树 (`selector`) -> L2 OpenCV 模板 (`element`) -> L3 本地 VL 自愈 (`heal_hook`)；
2. 弹窗守护（Watcher）：定位失败时先自动检测并关闭系统权限/运营弹窗，再重试定位；
3. 复用 `TemplateMatcher` 实例，真正发挥模板缓存；修复原代码中 `sr.match` / `sr.screenshot` 未回填的问题；
4. 补齐 `setup` / `teardown` 用例生命周期与 `wait_stable` / `clear_data` / `open_deeplink` 动作；
5. 失败现场全量取证：自动保存失败截图、UI 树 XML、当前 Activity 与最近 200 行 logcat；
6. 消除 `__import__("json")` 动态导入，并为运行级日志增加 `run_id` 过滤器，支持多机并发隔离。
"""

from __future__ import annotations

import json
import logging
import time
import traceback
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from ..core.config import Settings, get_settings
from ..core.errors import AppTestError, ElementNotFoundError
from ..core.logging_setup import get_logger, new_run_id, set_run_id
from ..driver import Driver, TapPoint, create_driver
from ..driver.ui_tree import UiTree
from ..vision import ElementRegistry, MatchResult, TemplateMatcher, find_element
from ..vision.matcher import compute_frame_diff
from .case_parser import CaseParser, Step, TestCase, WatcherRule, parse_swipe_coords

log = get_logger("runner")

# 常见 Android 系统权限与引导弹窗默认守护规则（仅在目标定位失败时触发，不影响正常步骤耗时）
DEFAULT_WATCHERS: list[WatcherRule] = [
    WatcherRule(name="sys_allow_always", selector={"text": "始终允许"}),
    WatcherRule(name="sys_allow_while_using", selector={"text": "仅在使用中允许"}),
    WatcherRule(name="sys_allow_while_using_2", selector={"text": "使用时允许"}),
    WatcherRule(name="sys_allow", selector={"text": "允许"}),
    WatcherRule(name="sys_agree_continue", selector={"text": "同意并继续"}),
    WatcherRule(name="sys_got_it", selector={"text": "我知道了"}),
    WatcherRule(name="sys_allow_en", selector={"text": "Allow"}),
    WatcherRule(name="sys_allow_using_en", selector={"text": "While using the app"}),
]


class _RunIdFilter(logging.Filter):
    """按 run_id 过滤日志，避免多设备并发执行时日志文件串流。"""

    def __init__(self, run_id: str) -> None:
        super().__init__()
        self._run_id = run_id

    def filter(self, record: logging.LogRecord) -> bool:
        rec_id = getattr(record, "run_id", None)
        return rec_id is None or rec_id == self._run_id


@dataclass(slots=True)
class StepResult:
    index: int
    action: str
    desc: str = ""
    status: str = "pending"             # pending / passed / failed / skipped
    started_at: float = 0.0
    elapsed_ms: int = 0
    # 定位信息
    match: dict[str, Any] | None = None
    # 产物
    screenshot: str | None = None
    error: str | None = None
    error_code: str | None = None
    extra: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "index": self.index,
            "action": self.action,
            "desc": self.desc,
            "status": self.status,
            "elapsed_ms": self.elapsed_ms,
            "match": self.match,
            "screenshot": self.screenshot,
            "error": self.error,
            "error_code": self.error_code,
            **({"extra": self.extra} if self.extra else {}),
        }


@dataclass(slots=True)
class RunResult:
    run_id: str
    case_name: str
    case_path: str
    device: dict[str, Any]
    status: str = "pending"             # passed / failed / error
    started_at: float = 0.0
    finished_at: float = 0.0
    steps: list[StepResult] = field(default_factory=list)
    error: str | None = None
    settings_snapshot: dict[str, Any] = field(default_factory=dict)
    artifacts: dict[str, Any] = field(default_factory=dict)

    @property
    def passed(self) -> bool:
        return self.status == "passed"

    @property
    def duration_s(self) -> float:
        return round(self.finished_at - self.started_at, 2) if self.finished_at else 0.0

    def summary(self) -> dict[str, Any]:
        n_pass = sum(1 for s in self.steps if s.status == "passed")
        n_fail = sum(1 for s in self.steps if s.status == "failed")
        n_skip = sum(1 for s in self.steps if s.status == "skipped")
        return {
            "run_id": self.run_id,
            "case": self.case_name,
            "status": self.status,
            "duration_s": self.duration_s,
            "steps_total": len(self.steps),
            "steps_passed": n_pass,
            "steps_failed": n_fail,
            "steps_skipped": n_skip,
            "error": self.error,
        }

    def to_dict(self) -> dict[str, Any]:
        return {
            **self.summary(),
            "case_path": self.case_path,
            "device": self.device,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "steps": [s.to_dict() for s in self.steps],
            "settings": self.settings_snapshot,
            "artifacts": self.artifacts,
        }


class Runner:
    def __init__(
        self,
        *,
        settings: Settings | None = None,
        driver: Driver | None = None,
        registry: ElementRegistry | None = None,
        run_id: str | None = None,
        heal_hook: Callable[[TestCase, Any, StepResult, Path], dict[str, Any] | None] | None = None,
    ) -> None:
        self.s = settings or get_settings()
        self._driver = driver
        self._registry = registry
        self._matcher = TemplateMatcher(self.s.vision)
        self.run_id = run_id or new_run_id()
        # 阶段 2：步骤失败后的自愈钩子（本地 VL 看图定位 -> 换坐标重试）
        self._heal = heal_hook

    # ---------- 资源 ----------

    @property
    def driver(self) -> Driver:
        if self._driver is None:
            self._driver = create_driver(settings=self.s)
        return self._driver

    @property
    def registry(self) -> ElementRegistry:
        if self._registry is None:
            self._registry = ElementRegistry(self.s.runtime.elements_dir).load()
        return self._registry

    def close(self) -> None:
        if self._driver is not None:
            self._driver.close()
            self._driver = None

    # ---------- 入口 ----------

    def run_case(
        self,
        case: str | Path | TestCase,
        *,
        params: dict[str, str] | None = None,
        artifacts: dict[str, Any] | None = None,
    ) -> RunResult:
        tc = case if isinstance(case, TestCase) else CaseParser(params).load(case)
        set_run_id(self.run_id)

        out_dir = self.s.runtime.runs_dir / self.run_id
        shots = out_dir / "shots"
        shots.mkdir(parents=True, exist_ok=True)
        log_handlers = self._attach_run_logs(out_dir)

        result = RunResult(
            run_id=self.run_id,
            case_name=tc.name,
            case_path=str(tc.path),
            device=self.driver.info.to_dict(),
            started_at=time.time(),
            settings_snapshot=self._snapshot(),
            artifacts={
                "screenshots": str(shots),
                "log": str(out_dir / "run.log"),
                "log_jsonl": str(out_dir / "run.jsonl"),
            },
        )
        if artifacts:
            result.artifacts.update({k: v for k, v in artifacts.items() if v})

        log.info(
            "开始执行用例",
            ctx={"case": tc.name, "steps": tc.step_count, "run_dir": str(out_dir)},
        )

        recording = False
        try:
            recording = self._start_recording()
            try:
                setup_ok = self._run_lifecycle_steps(tc, tc.setup, result, shots, phase="setup")
                if setup_ok:
                    self._run_steps(tc, result, shots)
            except AppTestError as exc:
                result.status = "error"
                result.error = str(exc)
                self._capture_failure(result, shots, out_dir, exc)
                log.error("用例异常终止", ctx={"error": str(exc)})
            except Exception as exc:
                result.status = "error"
                result.error = f"{type(exc).__name__}: {exc}"
                result.steps.append(
                    StepResult(
                        index=len(result.steps) + 1,
                        action="internal",
                        status="failed",
                        error=traceback.format_exc()[-1500:],
                        error_code="internal_error",
                    )
                )
                self._capture_failure(result, shots, out_dir, exc)
                log.error("用例未知异常", ctx={"error": result.error})
            else:
                has_fail = any(s.status == "failed" for s in result.steps)
                result.status = "failed" if has_fail else "passed"
                if has_fail:
                    self._capture_failure(result, shots, out_dir, AppTestError("用例包含失败步骤"))
            finally:
                # teardown 始终执行，保证状态清理且不覆盖主流程已判定状态
                if tc.teardown:
                    self._run_lifecycle_steps(tc, tc.teardown, result, shots, phase="teardown")
        finally:
            if recording:
                self._stop_recording(result, out_dir)
            result.finished_at = result.finished_at or time.time()
            self._detach_run_logs(log_handlers)

        (out_dir / "result.json").write_text(
            json.dumps(result.to_dict(), ensure_ascii=False, indent=2, default=str),
            encoding="utf-8",
        )
        log.info("用例执行完成", ctx=result.summary())
        return result

    # ---------- 运行级日志 ----------

    def _attach_run_logs(self, out_dir: Path) -> list[logging.Handler]:
        handlers: list[logging.Handler] = []
        try:
            from ..core.logging_setup import HumanFormatter, JsonLineFormatter

            root = logging.getLogger("apptest")
            run_filter = _RunIdFilter(self.run_id)

            json_handler = logging.FileHandler(out_dir / "run.jsonl", encoding="utf-8")
            json_handler.setFormatter(JsonLineFormatter())
            json_handler.addFilter(run_filter)

            human_handler = logging.FileHandler(out_dir / "run.log", encoding="utf-8")
            human_handler.setFormatter(HumanFormatter(use_color=False))
            human_handler.addFilter(run_filter)

            for h in (json_handler, human_handler):
                root.addHandler(h)
                handlers.append(h)
        except Exception as exc:
            log.warning("运行级日志文件创建失败", ctx={"error": str(exc)[:150]})
        return handlers

    @staticmethod
    def _detach_run_logs(handlers: list[logging.Handler]) -> None:
        root = logging.getLogger("apptest")
        for h in handlers:
            root.removeHandler(h)
            try:
                h.close()
            except Exception:
                pass

    # ---------- 录屏 ----------

    def _start_recording(self) -> bool:
        if not self.s.runtime.record_video:
            return False
        try:
            limit = max(5, min(int(self.s.runtime.video_time_limit), 180))
            self.driver.start_recording(limit_s=limit, bitrate=self.s.runtime.video_bitrate)
            return True
        except Exception as exc:
            log.warning("录屏启动失败，继续执行用例", ctx={"error": str(exc)[:200]})
            return False

    def _stop_recording(self, result: RunResult, out_dir: Path) -> None:
        try:
            video = self.driver.stop_recording(out_dir / "video.mp4")
        except Exception as exc:
            log.warning("录屏收尾失败", ctx={"error": str(exc)[:200]})
            return
        if video:
            result.artifacts["video"] = str(video)

    # ---------- 生命周期与步骤执行 ----------

    def _run_lifecycle_steps(
        self,
        tc: TestCase,
        steps: list[Step],
        result: RunResult,
        shots: Path,
        *,
        phase: str,
    ) -> bool:
        all_ok = True
        for step in steps:
            sr = self._run_step(tc, step, shots, phase=phase)
            sr.extra["phase"] = phase
            result.steps.append(sr)
            if sr.status == "failed":
                all_ok = False
                if phase == "setup":
                    return False
        return all_ok

    def _run_steps(self, tc: TestCase, result: RunResult, shots: Path) -> None:
        deadline = time.time() + self.s.runtime.case_timeout if self.s.runtime.case_timeout else None
        stop = False
        for step in tc.steps:
            if stop:
                result.steps.append(
                    StepResult(
                        index=step.index,
                        action=step.action,
                        desc=step.desc,
                        status="skipped",
                    )
                )
                continue

            if deadline and time.time() > deadline:
                result.steps.append(
                    StepResult(
                        index=step.index,
                        action=step.action,
                        desc=step.desc,
                        status="failed",
                        error=f"用例整体超时 (>{self.s.runtime.case_timeout}s)",
                        error_code="case_timeout",
                    )
                )
                result.status = "failed"
                return

            sr = self._run_step(tc, step, shots)
            if sr.status == "failed" and self._heal is not None:
                self._try_heal(tc, step, sr, shots)
            result.steps.append(sr)
            if sr.status == "failed":
                if step.action.startswith("assert") or tc.fail_fast:
                    stop = True

    def _try_heal(self, tc: TestCase, step: Step, sr: StepResult, shots: Path) -> None:
        """调用 L3 视觉自愈钩子；成功则把失败步骤就地转为通过。"""
        try:
            healed = self._heal(tc, step, sr, shots)  # type: ignore[misc]
        except Exception as exc:
            log.warning(
                "自愈钩子异常",
                ctx={"step": step.index, "error": f"{type(exc).__name__}: {exc}"[:200]},
            )
            return
        if not healed:
            return
        sr.status = "passed"
        sr.error = None
        sr.error_code = None
        sr.extra["healed"] = healed
        log.info(
            "步骤经视觉自愈通过",
            ctx={"step": step.index, "action": step.action, "detail": healed},
        )

    def _run_step(
        self, tc: TestCase, step: Step, shots: Path, *, phase: str = "steps"
    ) -> StepResult:
        sr = StepResult(index=step.index, action=step.action, desc=step.desc)
        sr.started_at = time.time()
        t0 = time.perf_counter()
        log.info("执行步骤", ctx={"phase": phase, "step": step.describe()})

        try:
            handler = getattr(self, f"_do_{step.action}", None)
            if handler is None:
                raise AppTestError(f"动作未实现: {step.action}")
            extra = handler(tc, step, shots, sr)
            if extra:
                sr.extra.update(extra)
            sr.status = "passed"
        except AppTestError as exc:
            sr.status = "failed"
            sr.error = str(exc)
            sr.error_code = exc.code
            log.warning("步骤失败", ctx={"phase": phase, "step": step.index, "error": str(exc)})
        except Exception as exc:
            sr.status = "failed"
            sr.error = f"{type(exc).__name__}: {exc}"
            sr.error_code = "unexpected_error"
            log.exception("步骤未知异常", ctx={"phase": phase, "step": step.index})

        sr.elapsed_ms = int((time.perf_counter() - t0) * 1000)
        return sr

    # ---------- 三级定位漏斗（L1 UI 树 -> L2 CV 模板）与弹窗守护 ----------

    def _active_watchers(self, tc: TestCase) -> list[WatcherRule]:
        rules = list(tc.watchers)
        if tc.enable_default_watchers:
            rules.extend(DEFAULT_WATCHERS)
        return rules

    def _dismiss_popups(self, tc: TestCase, shots: Path, *, max_rounds: int = 2) -> list[str]:
        """检测并关闭遮挡弹窗，返回已关闭的弹窗规则名称列表。"""
        rules = self._active_watchers(tc)
        if not rules:
            return []

        dismissed: list[str] = []
        for round_idx in range(max_rounds):
            hit_any = False
            # 先尝试 UI 树规则（一次 dump 批量检查，开销最低）
            ui_rules = [r for r in rules if r.selector]
            if ui_rules:
                try:
                    xml_text = self.driver.dump_hierarchy()
                except Exception:
                    xml_text = ""
                if xml_text:
                    tree = UiTree.from_xml(xml_text)
                    for r in ui_rules:
                        m = tree.find(r.selector)  # type: ignore[arg-type]
                        if m.found:
                            self.driver.tap(m.x, m.y)
                            dismissed.append(r.name)
                            log.info("弹窗守护已处理 (UI树)", ctx={"watcher": r.name, "point": [m.x, m.y]})
                            self.driver.wait(0.5)
                            hit_any = True
                            break
            if hit_any:
                continue

            # 再尝试 CV 规则
            cv_rules = [r for r in rules if r.element]
            if cv_rules:
                shot = self._shot(shots, f"watcher_r{round_idx + 1}")
                for r in cv_rules:
                    try:
                        el = self.registry.get(r.element, app=tc.app)  # type: ignore[arg-type]
                        m = self._matcher.match_screen(shot, el, threshold=r.threshold)
                        if m.found:
                            self.driver.tap(m.x, m.y)
                            dismissed.append(r.name)
                            log.info("弹窗守护已处理 (CV)", ctx={"watcher": r.name, "score": round(m.score, 3)})
                            self.driver.wait(0.5)
                            hit_any = True
                            break
                    except Exception:
                        continue

            if not hit_any:
                break
        return dismissed

    def _match_once(
        self,
        tc: TestCase,
        step: Step,
        shots: Path,
        *,
        shot_name: str,
    ) -> tuple[MatchResult | None, Path | None]:
        """执行单次 L1 (UI 树) -> L2 (CV) 定位，不中断弹窗守护重试链路。"""
        # L1：原生 UI 树控件定位
        if step.selector:
            try:
                xml_text = self.driver.dump_hierarchy()
                if xml_text:
                    m_ui = UiTree.from_xml(xml_text).find(step.selector)
                    if m_ui.found:
                        return m_ui, None
            except Exception as exc:
                log.debug("L1 UI 树定位不可用，降级到 L2 CV", ctx={"error": str(exc)[:120]})

        # L2：OpenCV 模板匹配（若未注册该元素且同时配置了 selector，则平滑返回未命中以允许弹窗守护重试）
        if step.element:
            try:
                el = self.registry.get(step.element, app=tc.app)
            except ElementNotFoundError:
                log.debug("元素库中未找到 L2 模板，跳过本次 CV 匹配", ctx={"element": step.element})
                return MatchResult(found=False, source="template", element=step.element), None
            shot = self._shot(shots, shot_name)
            m_cv = find_element(
                self._matcher,
                shot,
                el,
                threshold=step.threshold,
                debug_dir=shots,
            )
            return m_cv, shot

        return MatchResult(found=False, source="ui_tree", element=str(step.selector)), None

    def _resolve_tap_point(
        self,
        tc: TestCase,
        step: Step,
        shots: Path,
        sr: StepResult,
        *,
        prefix: str = "",
    ) -> tuple[TapPoint, MatchResult | None, str | None]:
        """三级漏斗前两级：L1 UI 树 -> L2 CV；未命中时触发弹窗守护并重试一次。"""
        if not step.selector and not step.element:
            return TapPoint(step.x or 0, step.y or 0), None, None

        shot_name = f"{prefix}step{step.index}_{step.action}".strip("_")
        m, shot = self._match_once(tc, step, shots, shot_name=shot_name)

        if not (m and m.found):
            dismissed = self._dismiss_popups(tc, shots)
            if dismissed:
                sr.extra["watchers_triggered"] = dismissed
                m, shot = self._match_once(tc, step, shots, shot_name=f"{shot_name}_retry")

        if not (m and m.found):
            dbg = None
            if step.element and shot and m:
                try:
                    el = self.registry.get(step.element, app=tc.app)
                    dbg = self._debug_image(shots, shot, el, m)
                except ElementNotFoundError:
                    dbg = None
            target_key = step.element or str(step.selector)
            raise ElementNotFoundError(
                target_key,
                threshold=m.extra.get("threshold") if m else None,
                best_score=m.score if m else 0.0,
                screenshot=dbg,
            )

        sr.match = m.to_dict()
        if shot:
            sr.screenshot = str(shot)
        return TapPoint(m.x, m.y, m.score, m.box), m, (str(shot) if shot else None)

    @staticmethod
    def _debug_image(shots: Path, shot: Path, el, m: MatchResult) -> str | None:
        p = shots / f"notfound_{el.app}_{el.name}.png"
        saved = TemplateMatcher.save_debug_image(shot, el, m, p)
        return str(saved) if saved else None

    def _shot(self, shots: Path, name: str) -> Path:
        return self.driver.screenshot(shots / f"{name}.png")

    # ---------- 各动作实现 ----------

    def _do_launch_app(self, tc: TestCase, step: Step, shots: Path, sr: StepResult) -> dict:
        package = step.package or tc.package
        if not package:
            raise AppTestError("launch_app 需要 package (step 或用例级 package)")
        self.driver.start_app(package, activity=None)
        return {"package": package}

    def _do_stop_app(self, tc: TestCase, step: Step, shots: Path, sr: StepResult) -> dict:
        package = step.package or tc.package
        if not package:
            raise AppTestError("stop_app 需要 package")
        self.driver.stop_app(package)
        return {"package": package}

    def _do_clear_data(self, tc: TestCase, step: Step, shots: Path, sr: StepResult) -> dict:
        package = step.package or tc.package
        if not package:
            raise AppTestError("clear_data 需要 package (step 或用例级 package)")
        self.driver.clear_app_data(package)
        return {"package": package}

    def _do_open_deeplink(self, tc: TestCase, step: Step, shots: Path, sr: StepResult) -> dict:
        package = step.package or tc.package
        self.driver.open_deeplink(step.uri or "", package=package)
        return {"uri": step.uri, "package": package}

    def _do_install_app(self, tc: TestCase, step: Step, shots: Path, sr: StepResult) -> dict:
        apk = step.apk or tc.apk
        if not apk:
            raise AppTestError("install_app 需要 apk 路径")
        self.driver.install_app(apk)
        return {"apk": Path(apk).name}

    def _do_tap(self, tc: TestCase, step: Step, shots: Path, sr: StepResult) -> dict:
        pt, m, _ = self._resolve_tap_point(tc, step, shots, sr)
        self.driver.tap(pt.x, pt.y)
        return {"tap": pt.to_dict(), "match": m.to_dict() if m else None}

    def _do_long_tap(self, tc: TestCase, step: Step, shots: Path, sr: StepResult) -> dict:
        pt, m, _ = self._resolve_tap_point(tc, step, shots, sr)
        self.driver.long_tap(pt.x, pt.y, duration=step.duration)
        return {"tap": pt.to_dict(), "duration": step.duration}

    def _do_input(self, tc: TestCase, step: Step, shots: Path, sr: StepResult) -> dict:
        """点击元素聚焦输入框，再输入文本。"""
        if step.selector or step.element:
            pt, m, _ = self._resolve_tap_point(tc, step, shots, sr, prefix="focus_")
            self.driver.tap(pt.x, pt.y)
            self.driver.wait(0.5)
            match_dict = m.to_dict() if m else None
        else:
            if step.x is None or step.y is None:
                raise AppTestError("input 需要 selector、element 或 x+y")
            self.driver.tap(step.x, step.y)
            self.driver.wait(0.5)
            match_dict = None
        self.driver.input_text(step.text or "")
        return {"input_length": len(step.text or ""), "match": match_dict}

    def _do_swipe(self, tc: TestCase, step: Step, shots: Path, sr: StepResult) -> dict:
        w, h = self.driver.window_size()
        if step.direction:
            (x1, y1), (x2, y2) = parse_swipe_coords(step.direction, w, h)
        else:
            if not step.start or not step.end:
                raise AppTestError("swipe 需要 direction 或 from+to")
            (x1, y1), (x2, y2) = step.start, step.end
        self.driver.swipe(x1, y1, x2, y2, duration=step.duration)
        return {"from": [x1, y1], "to": [x2, y2]}

    def _do_wait_element(self, tc: TestCase, step: Step, shots: Path, sr: StepResult) -> dict:
        deadline = time.time() + max(step.timeout, 0.1)
        poll = max(self.s.vision.poll_interval, 0.2)
        last: MatchResult | None = None
        attempt = 0
        watcher_checked = False
        while time.time() < deadline:
            attempt += 1
            last, shot = self._match_once(tc, step, shots, shot_name=f"wait{step.index}_try{attempt}")
            if last and last.found:
                sr.match = last.to_dict()
                if shot:
                    sr.screenshot = str(shot)
                return {"match": last.to_dict(), "attempts": attempt}
            # 轮询过半仍未出现时，检查一次是否有弹窗遮挡
            if not watcher_checked and attempt >= 2:
                watcher_checked = True
                dismissed = self._dismiss_popups(tc, shots, max_rounds=1)
                if dismissed:
                    sr.extra["watchers_triggered"] = dismissed
                    continue
            time.sleep(poll)

        target_key = step.element or str(step.selector)
        raise ElementNotFoundError(
            target_key,
            threshold=last.extra.get("threshold") if last else None,
            best_score=last.score if last else None,
        )

    def _do_wait_stable(self, tc: TestCase, step: Step, shots: Path, sr: StepResult) -> dict:
        """等待页面渲染静止（连续两帧像素差异 <= stable_threshold），替代硬编码 sleep。"""
        deadline = time.time() + max(step.timeout, 0.5)
        interval = max(step.stable_interval, 0.2)
        prev = self._shot(shots, f"stable{step.index}_0")
        attempt = 0
        last_diff = 1.0
        while time.time() < deadline:
            time.sleep(interval)
            attempt += 1
            curr = self._shot(shots, f"stable{step.index}_{attempt}")
            last_diff = compute_frame_diff(prev, curr)
            if last_diff <= step.stable_threshold:
                sr.screenshot = str(curr)
                return {
                    "stable": True,
                    "diff": round(last_diff, 5),
                    "attempts": attempt,
                }
            prev = curr
        sr.screenshot = str(prev)
        return {"stable": False, "diff": round(last_diff, 5), "attempts": attempt}

    def _do_assert_exists(self, tc: TestCase, step: Step, shots: Path, sr: StepResult) -> dict:
        m, shot = self._match_once(tc, step, shots, shot_name=f"assert{step.index}")
        if not (m and m.found):
            dismissed = self._dismiss_popups(tc, shots)
            if dismissed:
                sr.extra["watchers_triggered"] = dismissed
                m, shot = self._match_once(tc, step, shots, shot_name=f"assert{step.index}_retry")
        if not (m and m.found):
            target_key = step.element or str(step.selector)
            raise AppTestError(step.message or f"断言失败：页面应存在「{target_key}」")
        sr.match = m.to_dict()
        if shot:
            sr.screenshot = str(shot)
        return {"match": m.to_dict()}

    def _do_assert_not_exists(self, tc: TestCase, step: Step, shots: Path, sr: StepResult) -> dict:
        m, shot = self._match_once(tc, step, shots, shot_name=f"assertnot{step.index}")
        if m and m.found:
            target_key = step.element or str(step.selector)
            raise AppTestError(step.message or f"断言失败：页面不应存在「{target_key}」")
        if shot:
            sr.screenshot = str(shot)
        return {"score": round(m.score, 4) if m else 0.0}

    def _do_keyevent(self, tc: TestCase, step: Step, shots: Path, sr: StepResult) -> dict:
        self.driver.keyevent(step.key)
        return {"key": step.key}

    def _do_sleep(self, tc: TestCase, step: Step, shots: Path, sr: StepResult) -> dict:
        time.sleep(max(step.seconds, 0))
        return {"slept_s": step.seconds}

    def _do_screenshot(self, tc: TestCase, step: Step, shots: Path, sr: StepResult) -> dict:
        p = self._shot(shots, f"manual{step.index}")
        sr.screenshot = str(p)
        return {"screenshot": str(p)}

    # ---------- 失败全量现场取证 ----------

    def _capture_failure(
        self, result: RunResult, shots: Path, out_dir: Path, exc: Exception
    ) -> None:
        extra: dict[str, Any] = {"exception": f"{type(exc).__name__}: {exc}"}
        shot_path: str | None = None

        try:
            p = self._shot(shots, "failure_final")
            shot_path = str(p)
            result.artifacts["failure_screenshot"] = shot_path
        except Exception:
            log.warning("失败现场截图未成功", ctx={"dir": str(shots)})

        try:
            act = self.driver.current_activity()
            if act:
                extra["current_activity"] = act
                result.artifacts["failure_activity"] = act
        except Exception:
            pass

        try:
            xml_text = self.driver.dump_hierarchy()
            if xml_text:
                xml_path = out_dir / "failure_ui.xml"
                xml_path.write_text(xml_text, encoding="utf-8")
                extra["ui_xml"] = str(xml_path)
                result.artifacts["failure_ui_xml"] = str(xml_path)
        except Exception:
            pass

        try:
            logcat_text = self.driver.capture_logcat(lines=200)
            if logcat_text:
                lc_path = out_dir / "failure_logcat.txt"
                lc_path.write_text(logcat_text, encoding="utf-8")
                extra["logcat"] = str(lc_path)
                result.artifacts["failure_logcat"] = str(lc_path)
        except Exception:
            pass

        result.steps.append(
            StepResult(
                index=len(result.steps) + 1,
                action="capture_failure",
                status="passed",
                screenshot=shot_path,
                extra=extra,
            )
        )

    def _snapshot(self) -> dict[str, Any]:
        from ..core.config import as_public_dict

        return as_public_dict(self.s)
