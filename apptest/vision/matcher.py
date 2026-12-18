"""CV 模板匹配与页面稳定性检测。

本次改造要点：
1. 修复 `_cache` 缓存键缺失 `grayscale` 维度的问题（改为 `(path, grayscale)`）；
2. 使用 `np.fromfile` + `cv2.imdecode` / `cv2.imencode` + `tofile`，彻底兼容 Windows 中文路径；
3. 新增 `compute_frame_diff()` 计算两帧截图归一化像素差异，支撑 `wait_stable` 页面静止等待。
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from pathlib import Path

import cv2
import numpy as np

from ..core.config import VisionSettings
from ..core.errors import ElementNotFoundError, VisionError
from ..core.logging_setup import get_logger
from .registry import Element

log = get_logger("vision")


def _imread_unicode(path: Path, flags: int) -> np.ndarray | None:
    """兼容 Windows 中文路径的图像读取。"""
    try:
        data = np.fromfile(str(path), dtype=np.uint8)
        if data.size == 0:
            return None
        return cv2.imdecode(data, flags)
    except Exception:
        return None


def _imwrite_unicode(path: Path, img: np.ndarray) -> bool:
    """兼容 Windows 中文路径的图像写出。"""
    try:
        ext = path.suffix or ".png"
        ok, buf = cv2.imencode(ext, img)
        if not ok:
            return False
        path.parent.mkdir(parents=True, exist_ok=True)
        buf.tofile(str(path))
        return True
    except Exception:
        return False


def compute_frame_diff(path_a: Path, path_b: Path, *, sample_width: int = 360) -> float:
    """计算两张截图的归一化平均像素差异 (0.0=完全相同, 1.0=完全相反)。"""
    img_a = _imread_unicode(path_a, cv2.IMREAD_GRAYSCALE)
    img_b = _imread_unicode(path_b, cv2.IMREAD_GRAYSCALE)
    if img_a is None or img_b is None:
        return 1.0
    if img_a.shape != img_b.shape:
        return 1.0
    h, w = img_a.shape[:2]
    if w > sample_width > 0:
        nh = max(1, int(round(h * sample_width / w)))
        img_a = cv2.resize(img_a, (sample_width, nh), interpolation=cv2.INTER_AREA)
        img_b = cv2.resize(img_b, (sample_width, nh), interpolation=cv2.INTER_AREA)
    diff = cv2.absdiff(img_a, img_b)
    return float(np.mean(diff) / 255.0)


@dataclass(slots=True)
class MatchResult:
    found: bool
    # 匹配中心点 (屏幕绝对坐标)
    x: int = 0
    y: int = 0
    # 置信度 0~1
    score: float = 0.0
    # 命中矩形 left, top, right, bottom
    box: tuple[int, int, int, int] | None = None
    # 命中所用尺度
    scale: float = 1.0
    # 模板尺寸 (缩放后)
    template_size: tuple[int, int] = (0, 0)
    # 本次识别耗时
    elapsed_ms: int = 0
    # 识别来源: ui_tree / template / vl / manual
    source: str = "template"
    element: str = ""
    extra: dict = field(default_factory=dict)

    def to_dict(self) -> dict:
        d = {
            "found": self.found,
            "element": self.element,
            "source": self.source,
            "score": round(self.score, 4),
            "point": {"x": self.x, "y": self.y},
            "scale": self.scale,
            "elapsed_ms": self.elapsed_ms,
        }
        if self.box:
            d["box"] = list(self.box)
        if self.extra:
            d.update(self.extra)
        return d


class TemplateMatcher:
    def __init__(self, settings: VisionSettings) -> None:
        self.s = settings
        # 修复：缓存键同时包含路径与灰度模式，避免同一模板跨模式串图
        self._cache: dict[tuple[Path, bool], np.ndarray] = {}

    # ---------- 模板 ----------

    def load_template(self, path: Path, *, grayscale: bool) -> np.ndarray:
        key = (path, bool(grayscale))
        if key in self._cache:
            return self._cache[key]
        if not path.exists():
            raise VisionError(f"模板图片不存在: {path}")
        # UNCHANGED 读取以便检测 alpha 通道，并兼容中文路径
        img = _imread_unicode(path, cv2.IMREAD_UNCHANGED)
        if img is None:
            raise VisionError(f"模板图片无法解码: {path}")
        if img.ndim == 3 and img.shape[2] == 4:
            # 透明背景合成到白底，避免透明像素被当作黑色干扰匹配
            alpha = img[:, :, 3:4].astype(np.float32) / 255.0
            rgb = img[:, :, :3].astype(np.float32)
            img = (rgb * alpha + 255.0 * (1 - alpha)).astype(np.uint8)
        elif grayscale:
            img = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY)
        elif img.ndim == 2:
            img = cv2.cvtColor(img, cv2.COLOR_GRAY2BGR)
        if grayscale and img.ndim == 3:
            img = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY)
        self._cache[key] = img
        return img

    # ---------- 匹配 ----------

    def match_screen(
        self,
        screen_path: Path,
        element: Element,
        *,
        threshold: float | None = None,
    ) -> MatchResult:
        t0 = time.perf_counter()
        th = self._resolve_threshold(element, threshold)
        use_gray = self.s.grayscale if element.grayscale is None else element.grayscale
        multi = self.s.multi_scale if element.multi_scale is None else element.multi_scale
        scales = self.s.scales if multi else [1.0]

        flag = cv2.IMREAD_GRAYSCALE if use_gray else cv2.IMREAD_COLOR
        screen = _imread_unicode(screen_path, flag)
        if screen is None:
            raise VisionError(f"屏幕截图无法解码: {screen_path}")

        template = self.load_template(element.image_path, grayscale=use_gray)
        th_h, th_w = template.shape[:2]
        sc_h, sc_w = screen.shape[:2]

        if th_h > sc_h or th_w > sc_w:
            log.warning(
                "模板尺寸大于屏幕，跳过匹配",
                ctx={"element": element.key, "template": [th_w, th_h], "screen": [sc_w, sc_h]},
            )
            return MatchResult(
                found=False,
                element=element.key,
                elapsed_ms=int((time.perf_counter() - t0) * 1000),
            )

        best = MatchResult(found=False, element=element.key)
        best_val = -1.0
        best_scale = 1.0
        best_rect = None
        best_tsize = (th_w, th_h)

        for scale in scales:
            if scale <= 0:
                continue
            if abs(scale - 1.0) < 1e-6:
                tpl = template
            else:
                nw, nh = int(round(th_w * scale)), int(round(th_h * scale))
                if nw < 8 or nh < 8 or nw > sc_w or nh > sc_h:
                    continue
                interp = cv2.INTER_AREA if scale < 1 else cv2.INTER_LINEAR
                tpl = cv2.resize(template, (nw, nh), interpolation=interp)

            res = cv2.matchTemplate(screen, tpl, cv2.TM_CCOEFF_NORMED)
            _, max_val, _, max_loc = cv2.minMaxLoc(res)
            # CCOEFF 在纯色区域会产生 NaN
            if not np.isfinite(max_val):
                continue
            if max_val > best_val:
                best_val = float(max_val)
                best_scale = scale
                best_rect = max_loc
                best_tsize = (tpl.shape[1], tpl.shape[0])

        if best_rect is None:
            best.elapsed_ms = int((time.perf_counter() - t0) * 1000)
            return best

        left, top = best_rect
        w, h = best_tsize
        cx = left + w // 2 + element.tap_offset[0]
        cy = top + h // 2 + element.tap_offset[1]

        return MatchResult(
            found=best_val >= th,
            x=int(cx),
            y=int(cy),
            score=float(best_val),
            box=(int(left), int(top), int(left + w), int(top + h)),
            scale=best_scale,
            template_size=best_tsize,
            elapsed_ms=int((time.perf_counter() - t0) * 1000),
            element=element.key,
            extra={"threshold": round(th, 3), "grayscale": use_gray},
        )

    def _resolve_threshold(self, element: Element, override: float | None) -> float:
        raw = override if override is not None else (element.threshold or self.s.threshold)
        return max(self.s.min_threshold, min(self.s.max_threshold, float(raw)))

    # ---------- 失败调试图 ----------

    @staticmethod
    def save_debug_image(
        screen_path: Path,
        element: Element,
        result: MatchResult,
        out_path: Path,
    ) -> Path | None:
        """把最佳候选位置画出来，方便人工判断「差多少」。"""
        try:
            img = _imread_unicode(screen_path, cv2.IMREAD_COLOR)
            if img is None:
                return None
            if result.box:
                l, t, r, b = result.box
                color = (60, 60, 230)  # BGR 红
                cv2.rectangle(img, (l, t), (r, b), color, 3)
                label = f"{element.name} {result.score:.3f} < {result.extra.get('threshold')}"
                cv2.putText(
                    img,
                    label,
                    (max(0, l), max(20, t - 8)),
                    cv2.FONT_HERSHEY_SIMPLEX,
                    0.7,
                    color,
                    2,
                    cv2.LINE_AA,
                )
            if _imwrite_unicode(out_path, img):
                return out_path
            return None
        except Exception as exc:  # pragma: no cover
            log.warning("保存识别调试图失败", ctx={"error": str(exc)})
            return None


def find_element(
    matcher: TemplateMatcher,
    screen_path: Path,
    element: Element,
    *,
    threshold: float | None = None,
    raise_on_missing: bool = False,
    debug_dir: Path | None = None,
) -> MatchResult:
    result = matcher.match_screen(screen_path, element, threshold=threshold)
    if raise_on_missing and not result.found:
        dbg = None
        if debug_dir and matcher.s.save_failure_debug_image:
            p = debug_dir / f"notfound_{element.app}_{element.name}_{int(time.time() * 1000)}.png"
            saved = matcher.save_debug_image(screen_path, element, result, p)
            dbg = str(saved) if saved else None
        raise ElementNotFoundError(
            element.key,
            threshold=result.extra.get("threshold"),
            best_score=result.score,
            screenshot=dbg,
        )
    return result
