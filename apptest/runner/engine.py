"""执行引擎：把 YAML 用例变成真实设备动作，并记录每一步的可观测数据。

设计要点：
1. 每一步都记录：动作、耗时、定位方式（CV 命中分数）、截图路径。
2. 失败即拍全景截图，保留上下文，报告里能直接回放当时画面。
3. 不抛裸异常 —— 所有失败收口为 StepResult.failed + cause，
   引擎永远正常返回，方便上层（CLI / 阶段 3 调度器）拿到结构化结果。
4. assert_* 是「软断言」，失败计为用例失败但不中断进程；fail_fast 控制是否继续。
"""

from __future__ import annotations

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
from ..vision import ElementRegistry, MatchResult, TemplateMatcher, find_element
from .case_parser import CaseParser, TestCase, parse_swipe_coords

log = get_logger("runner")


@dataclass(slots=True)
class StepResult:
    index: int
    action: str
    desc: str = ""
    status: str = "pending"          # pending / passed / failed / skipped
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
    status: str = "pending"          # passed / failed / error
    started_at: float = 0.0
    finished_at: float = 0.0
    steps: list[StepResult] = field(default_factory=list)
    error: str | None = None
    settings_snapshot: dict[str, Any] = field(default_factory=dict)
    # 产物清单：screenshots / video / log / plan / candidates / case ...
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
        self.run_id = run_id or new_run_id()
        # 阶段 2：步骤失败后的自愈钩子（视觉模型看图定位 → 换坐标重试）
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
                self._run_steps(tc, result, shots)
            except AppTestError as exc:
                result.status = "error"
                result.error = str(exc)
                self._capture_failure(result, shots, exc)
                log.error("用例异常终止", ctx={"error": str(exc)})
            except Exception as exc:  # 未知异常也要留下完整现场
                result.status = "error"
                result.error = f"{type(exc).__name__}: {exc}"
                result.steps.append(StepResult(
                    index=len(result.steps) + 1, action="internal",
                    status="failed", error=traceback.format_exc()[-1500:],
                    error_code="internal_error",
                ))
                self._capture_failure(result, shots, exc)
                log.error("用例未知异常", ctx={"error": result.error})
            else:
                has_fail = any(s.status == "failed" for s in result.steps)
                result.status = "failed" if has_fail else "passed"
        finally:
            if recording:
                self._stop_recording(result, out_dir)
            result.finished_at = result.finished_at or time.time()
            self._detach_run_logs(log_handlers)

        (out_dir / "result.json").write_text(
            __import__("json").dumps(result.to_dict(), ensure_ascii=False, indent=2, default=str),
            encoding="utf-8",
        )
        log.info("用例执行完成", ctx=result.summary())
        return result

    # ---------- 运行级日志 ----------

    def _attach_run_logs(self, out_dir: Path) -> list[logging.Handler]:
        """把本次运行的人类可读日志与 JSONL 落到 runs/<run_id>/ 下。"""
        handlers: list[logging.Handler] = []
        try:
            from ..core.logging_setup import HumanFormatter, JsonLineFormatter

            root = logging.getLogger("apptest")
            json_handler = logging.FileHandler(out_dir / "run.jsonl", encoding="utf-8")
            json_handler.setFormatter(JsonLineFormatter())
            human_handler = logging.FileHandler(out_dir / "run.log", encoding="utf-8")
            human_handler.setFormatter(HumanFormatter(use_color=False))
            for h in (json_handler, human_handler):
                root.addHandler(h)
                handlers.append(h)
        except Exception as exc:  # 日志落盘失败不影响用例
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
            self.driver.start_recording(
                limit_s=limit, bitrate=self.s.runtime.video_bitrate
            )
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

    # ---------- 步骤执行 ----------

    def _run_steps(self, tc: TestCase, result: RunResult, shots: Path) -> None:
        deadline = time.time() + self.s.runtime.case_timeout if self.s.runtime.case_timeout else None
        stop = False

        for step in tc.steps:
            if stop:
                result.steps.append(StepResult(
                    index=step.index, action=step.action, desc=step.desc, status="skipped",
                ))
                continue

            if deadline and time.time() > deadline:
                result.steps.append(StepResult(
                    index=step.index, action=step.action, desc=step.desc, status="failed",
                    error=f"用例整体超时（>{self.s.runtime.case_timeout}s）",
                    error_code="case_timeout",
                ))
                result.status = "failed"
                return

            sr = self._run_step(tc, step, shots)
            if sr.status == "failed" and self._heal is not None:
                self._try_heal(tc, step, sr, shots)
            result.steps.append(sr)
            if sr.status == "failed":
                if step.action.startswith("assert") or tc.fail_fast:
                    stop = True

    def _try_heal(self, tc: TestCase, step, sr: StepResult, shots: Path) -> None:
        """调用自愈钩子；成功则把失败步骤就地转为通过，并记录候选元素。"""
        try:
            healed = self._heal(tc, step, sr, shots)  # type: ignore[misc]
        except Exception as exc:  # 自愈失败不能影响主流程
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

    def _run_step(self, tc: TestCase, step, shots: Path) -> StepResult:
        sr = StepResult(index=step.index, action=step.action, desc=step.desc)
        sr.started_at = time.time()
        t0 = time.perf_counter()
        log.info("执行步骤", ctx={"step": step.describe()})

        try:
            handler = getattr(self, f"_do_{step.action}", None)
            if handler is None:
                raise AppTestError(f"动作未实现：{step.action}")
            extra = handler(tc, step, shots, sr)
            if extra:
                sr.extra.update(extra)
            sr.status = "passed"
        except AppTestError as exc:
            sr.status = "failed"
            sr.error = str(exc)
            sr.error_code = exc.code
            log.warning("步骤失败", ctx={"step": step.index, "error": str(exc)})
        except Exception as exc:
            sr.status = "failed"
            sr.error = f"{type(exc).__name__}: {exc}"
            sr.error_code = "unexpected_error"
            log.exception("步骤未知异常", ctx={"step": step.index})

        sr.elapsed_ms = int((time.perf_counter() - t0) * 1000)
        return sr

    # ---------- 各动作实现 ----------

    def _resolve_tap_point(
        self,
        step,
        shots: Path,
        *,
        prefix: str = "",
    ) -> tuple[TapPoint, MatchResult | None, str | None]:
        """有 element 走 CV 定位；否则直接用坐标。返回 (点, match, 截图路径)。"""
        if step.element:
            el = self.registry.get(step.element, app=None)
            shot = self._shot(shots, f"{prefix}step{step.index}_{step.action}".strip("_"))
            m = find_element(
                TemplateMatcher(self.s.vision), shot, el,
                threshold=step.threshold, debug_dir=shots,
            )
            if not m.found:
                raise ElementNotFoundError(
                    el.key, threshold=m.extra.get("threshold"),
                    best_score=m.score, screenshot=self._debug_image(shots, shot, el, m),
                )
            sr_match = m.to_dict()
            return TapPoint(m.x, m.y, m.score, m.box), m, str(shot)
        return TapPoint(step.x or 0, step.y or 0), None, None

    @staticmethod
    def _debug_image(shots: Path, shot: Path, el, m: MatchResult) -> str | None:
        p = shots / f"notfound_{el.app}_{el.name}.png"
        saved = TemplateMatcher.save_debug_image(shot, el, m, p)
        return str(saved) if saved else None

    def _shot(self, shots: Path, name: str) -> Path:
        return self.driver.screenshot(shots / f"{name}.png")

    def _do_launch_app(self, tc, step, shots, sr) -> dict:
        package = step.package or tc.package
        if not package:
            raise AppTestError("launch_app 需要 package（step 或用例级 package）")
        self.driver.start_app(package, activity=None)
        return {"package": package}

    def _do_stop_app(self, tc, step, shots, sr) -> dict:
        package = step.package or tc.package
        if not package:
            raise AppTestError("stop_app 需要 package")
        self.driver.stop_app(package)
        return {"package": package}

    def _do_install_app(self, tc, step, shots, sr) -> dict:
        apk = step.apk or tc.apk
        if not apk:
            raise AppTestError("install_app 需要 apk 路径")
        self.driver.install_app(apk)
        return {"apk": Path(apk).name}

    def _do_tap(self, tc, step, shots, sr) -> dict:
        pt, m, _ = self._resolve_tap_point(step, shots)
        self.driver.tap(pt.x, pt.y)
        return {"tap": pt.to_dict(), "match": m.to_dict() if m else None}

    def _do_long_tap(self, tc, step, shots, sr) -> dict:
        pt, m, _ = self._resolve_tap_point(step, shots)
        self.driver.long_tap(pt.x, pt.y, duration=step.duration)
        return {"tap": pt.to_dict(), "duration": step.duration}

    def _do_input(self, tc, step, shots, sr) -> dict:
        """点击元素聚焦输入框，再输入文本。"""
        if step.element:
            pt, m, _ = self._resolve_tap_point(step, shots, prefix="focus_")
            self.driver.tap(pt.x, pt.y)
            self.driver.wait(0.5)
            match_dict = m.to_dict() if m else None
        else:
            if step.x is None or step.y is None:
                raise AppTestError("input 需要 element 或 x+y")
            self.driver.tap(step.x, step.y)
            self.driver.wait(0.5)
            match_dict = None
        self.driver.input_text(step.text or "")
        return {"input_length": len(step.text or ""), "match": match_dict}

    def _do_swipe(self, tc, step, shots, sr) -> dict:
        w, h = self.driver.window_size()
        if step.direction:
            (x1, y1), (x2, y2) = parse_swipe_coords(step.direction, w, h)
        else:
            if not step.start or not step.end:
                raise AppTestError("swipe 需要 direction 或 from+to")
            (x1, y1), (x2, y2) = step.start, step.end
        self.driver.swipe(x1, y1, x2, y2, duration=step.duration)
        return {"from": [x1, y1], "to": [x2, y2]}

    def _do_wait_element(self, tc, step, shots, sr) -> dict:
        el = self.registry.get(step.element)
        matcher = TemplateMatcher(self.s.vision)
        deadline = time.time() + max(step.timeout, 0.1)
        poll = max(self.s.vision.poll_interval, 0.2)
        last: MatchResult | None = None
        attempt = 0
        while time.time() < deadline:
            attempt += 1
            shot = self._shot(shots, f"wait{step.index}_try{attempt}")
            last = matcher.match_screen(shot, el, threshold=step.threshold)
            if last.found:
                return {"match": last.to_dict(), "attempts": attempt}
            time.sleep(poll)
        raise ElementNotFoundError(
            el.key, threshold=last.extra.get("threshold") if last else None,
            best_score=last.score if last else None,
        )

    def _do_assert_exists(self, tc, step, shots, sr) -> dict:
        el = self.registry.get(step.element)
        shot = self._shot(shots, f"assert{step.index}_{el.name}")
        m = find_element(TemplateMatcher(self.s.vision), shot, el, threshold=step.threshold)
        if not m.found:
            raise AppTestError(
                step.message or f"断言失败：页面应存在「{el.key}」",
            )
        return {"match": m.to_dict()}

    def _do_assert_not_exists(self, tc, step, shots, sr) -> dict:
        el = self.registry.get(step.element)
        shot = self._shot(shots, f"assertnot{step.index}_{el.name}")
        m = find_element(TemplateMatcher(self.s.vision), shot, el, threshold=step.threshold)
        if m.found:
            raise AppTestError(
                step.message or f"断言失败：页面不应存在「{el.key}」",
            )
        return {"score": round(m.score, 4)}

    def _do_keyevent(self, tc, step, shots, sr) -> dict:
        self.driver.keyevent(step.key)
        return {"key": step.key}

    def _do_sleep(self, tc, step, shots, sr) -> dict:
        time.sleep(max(step.seconds, 0))
        return {"slept_s": step.seconds}

    def _do_screenshot(self, tc, step, shots, sr) -> dict:
        p = self._shot(shots, f"manual{step.index}")
        sr.screenshot = str(p)
        return {"screenshot": str(p)}

    # ---------- 失败现场 ----------

    def _capture_failure(self, result: RunResult, shots: Path, exc: Exception) -> None:
        try:
            p = self._shot(shots, "failure_final")
            result.steps.append(StepResult(
                index=len(result.steps) + 1,
                action="capture_failure",
                status="passed",
                screenshot=str(p),
                extra={"exception": f"{type(exc).__name__}: {exc}"},
            ))
        except Exception:
            log.warning("失败现场截图未成功", ctx={"dir": str(shots)})

    def _snapshot(self) -> dict[str, Any]:
        from ..core.config import as_public_dict

        return as_public_dict(self.s)
