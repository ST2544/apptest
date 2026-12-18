"""视觉模型（VL）识别：整屏枚举可点元素 / 单目标定位。

两种产出一致：都裁剪成候选图存入 elements_candidates/，等人工审核后入库。
"""

from __future__ import annotations

import shutil
from pathlib import Path
from typing import Any

from ..core.errors import LLMError
from ..core.logging_setup import get_logger
from ..vision.candidates import Candidate, CandidateSession, new_session_id, sanitize_name
from .client import LLMClient, extract_json
from .prompts import detect_prompt, locate_prompt

log = get_logger("agent.detector")


def _screen_size(screen: Path) -> tuple[int, int]:
    import cv2
    import numpy as np

    # 兼容中文/非 ASCII 路径：np.fromfile + imdecode，避免 cv2.imread 返回 None
    try:
        data = np.fromfile(str(screen), dtype=np.uint8)
        img = cv2.imdecode(data, cv2.IMREAD_COLOR) if data.size else None
    except OSError:
        img = None
    if img is None:
        raise LLMError(f"截图无法解码：{screen}")
    h, w = img.shape[:2]
    return (w, h)


def _plausible(box: tuple[float, float, float, float], w: int, h: int) -> bool:
    x1, y1, x2, y2 = box
    if not (0 <= x1 < x2 <= w and 0 <= y1 < y2 <= h):
        return False
    ratio = (x2 - x1) * (y2 - y1) / float(w * h)
    return 0.0005 <= ratio <= 0.6


def normalize_box(
    raw: Any, *, width: int, height: int
) -> tuple[int, int, int, int] | None:
    """把模型给的框统一成原图像素坐标，兼容 0~1 / 0~1000 归一化写法。

    判断顺序：0~1 归一化 → 直接当像素（只要框合理）→ 0~1000 归一化。
    宁可判错归一化，也不能把像素框按比例缩小导致点错位置。
    """
    if not isinstance(raw, (list, tuple)) or len(raw) < 4:
        return None
    try:
        vals = [float(v) for v in list(raw)[:4]]
    except (TypeError, ValueError):
        return None
    x1, y1, x2, y2 = vals
    if max(abs(x1), abs(y1), abs(x2), abs(y2)) <= 1.5:
        x1, x2 = x1 * width, x2 * width
        y1, y2 = y1 * height, y2 * height
    else:
        x1, x2 = sorted((x1, x2))
        y1, y2 = sorted((y1, y2))
        if not _plausible((x1, y1, x2, y2), width, height):
            # 像素解释不合理时，再尝试 0~1000 归一化
            sx1, sx2 = x1 / 1000 * width, x2 / 1000 * width
            sy1, sy2 = y1 / 1000 * height, y2 / 1000 * height
            if _plausible((sx1, sy1, sx2, sy2), width, height):
                x1, y1, x2, y2 = sx1, sy1, sx2, sy2

    x1, x2 = sorted((x1, x2))
    y1, y2 = sorted((y1, y2))
    # 完全越界的框直接丢弃
    if x2 <= 0 or y2 <= 0 or x1 >= width or y1 >= height:
        return None
    x1, y1 = max(0, x1), max(0, y1)
    x2, y2 = min(width, x2), min(height, y2)
    if x2 - x1 < 6 or y2 - y1 < 6:
        return None
    return (int(round(x1)), int(round(y1)), int(round(x2)), int(round(y2)))


class ElementDetector:
    def __init__(self, client: LLMClient, candidates_dir: Path) -> None:
        self.client = client
        self.candidates_dir = Path(candidates_dir)

    # ---------- 会话 ----------

    def new_session(self, app: str, *, session_id: str | None = None) -> CandidateSession:
        sid = session_id or new_session_id()
        return CandidateSession(self.candidates_dir / app / sid, app, sid)

    # ---------- 整屏枚举 ----------

    def detect(
        self,
        screen: Path,
        *,
        app: str,
        page: str = "",
        hint: str = "",
        max_elements: int = 12,
        session: CandidateSession | None = None,
        session_id: str | None = None,
    ) -> CandidateSession:
        screen = Path(screen)
        w, h = _screen_size(screen)
        sess = session or self.new_session(app, session_id=session_id)
        sess.ensure_dirs()

        # 整图留一份在会话里，审核页要用它画框
        shot_copy = sess.dir / "screen.png"
        if not shot_copy.exists():
            shutil.copy(screen, shot_copy)
        sess.screen = shot_copy.name

        raw = self.client.vision(
            detect_prompt(screen_size=(w, h), page=page, hint=hint, max_elements=max_elements),
            screen,
        )
        data = extract_json(raw)
        items = data.get("elements") or data.get("candidates") or []
        if not isinstance(items, list):
            raise LLMError("识别结果 elements 不是列表", details={"raw": raw[:400]})

        for i, item in enumerate(items[:max_elements], start=1):
            if not isinstance(item, dict):
                continue
            box = normalize_box(item.get("box") or item.get("bbox"), width=w, height=h)
            if box is None:
                log.debug("候选框非法，跳过", ctx={"index": i, "box": item.get("box")})
                continue
            sess.add(
                screen,
                Candidate(
                    name=sanitize_name(str(item.get("name") or ""), fallback=f"el_{i:02d}"),
                    description=str(item.get("description") or ""),
                    page=str(item.get("page") or page),
                    box=box,
                    confidence=float(item.get("confidence") or 0.0),
                    source="vl",
                    tags=["ai-candidate"],
                ),
            )

        sess.write(shot_copy)
        log.info(
            "整屏元素识别完成",
            ctx={"app": app, "count": len(sess.items), "dir": str(sess.dir)},
        )
        return sess

    # ---------- 单目标定位（自愈） ----------

    def locate(
        self,
        screen: Path,
        target: str,
        *,
        app: str,
        session: CandidateSession | None = None,
        name_hint: str | None = None,
    ) -> Candidate | None:
        screen = Path(screen)
        w, h = _screen_size(screen)
        raw = self.client.vision(locate_prompt(target, screen_size=(w, h)), screen)
        data = extract_json(raw)
        if not data.get("found", True):
            log.info("视觉定位未命中", ctx={"target": target, "reason": data.get("reason")})
            return None
        box = normalize_box(data.get("box") or data.get("bbox"), width=w, height=h)
        if box is None:
            log.warning("视觉定位返回非法框", ctx={"target": target, "box": data.get("box")})
            return None

        cand = Candidate(
            name=sanitize_name(str(name_hint or data.get("name") or target), fallback="healed"),
            description=str(data.get("description") or target),
            page="",
            box=box,
            confidence=float(data.get("confidence") or 0.0),
            source="vl-locate",
            tags=["ai-healed"],
        )
        if session is not None:
            session.add(screen, cand)
            # 保证整图也在会话目录里，审核页才有对照
            shot_copy = session.dir / "screen.png"
            if not shot_copy.exists():
                shutil.copy(screen, shot_copy)
                session.screen = shot_copy.name
            session.write(shot_copy)
            cand = session.get(cand.name) or cand
            log.info(
                "视觉定位命中，候选已保存",
                ctx={"target": target, "element": cand.name, "dir": str(session.dir)},
            )
        else:
            log.info("视觉定位命中", ctx={"target": target, "box": box})
        return cand



