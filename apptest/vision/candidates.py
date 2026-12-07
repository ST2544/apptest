"""候选元素库：模型识别出的按钮/图标先落这里，人工审核通过后才进正式图标库。

为什么要有这一层：
- VL 识别会有误判、重复、框不准，直接写 elements/ 会污染图标库，让用例悄悄变脆；
- 人工审核成本要尽量低：一个 HTML 页面看完全部候选，一条命令批量入库。

目录约定（默认 elements_candidates/，刻意放在 elements/ 之外，
避免被 ElementRegistry 当成一个 app 目录扫描）：
    elements_candidates/<app>/<session_id>/
        index.json        # 候选元数据（名字/描述/页面/坐标/裁剪图）
        _meta.yaml        # 与 elements/<app>/_meta.yaml 同结构，可直接并入
        overlay.png       # 原图上画出候选框，方便肉眼核对
        crops/<name>.png  # 裁剪后的元素图
        review.html       # 单文件审核页，可直接发给同事
"""

from __future__ import annotations

import base64
import html
import json
import re
import shutil
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

from ..core.errors import AppTestError
from ..core.logging_setup import get_logger

log = get_logger("vision.candidates")

INDEX_FILENAME = "index.json"
META_FILENAME = "_meta.yaml"
REVIEW_FILENAME = "review.html"
CROPS_DIRNAME = "crops"

_NAME_SAFE = re.compile(r"[^0-9a-zA-Z_]+")


def sanitize_name(raw: str, fallback: str = "element") -> str:
    """元素名必须是可用作文件名的 ASCII 标识符（中文描述另行保存在 description）。"""
    s = _NAME_SAFE.sub("_", (raw or "").strip()).strip("_").lower()
    if not s:
        s = fallback
    if s[0].isdigit():
        s = f"el_{s}"
    return s[:40]


def new_session_id() -> str:
    return datetime.now().strftime("%Y%m%d_%H%M%S")


@dataclass(slots=True)
class Candidate:
    name: str
    description: str = ""
    page: str = ""
    # (left, top, right, bottom)，原图像素坐标
    box: tuple[int, int, int, int] = (0, 0, 0, 0)
    # 相对 session 目录的路径，如 crops/publish_btn.png
    image: str = ""
    confidence: float = 0.0
    source: str = "vl"
    tags: list[str] = field(default_factory=list)

    @property
    def key(self) -> str:
        return self.name

    def center(self) -> tuple[int, int]:
        l, t, r, b = self.box
        return ((l + r) // 2, (t + b) // 2)

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "description": self.description,
            "page": self.page,
            "box": list(self.box),
            "image": self.image,
            "confidence": round(float(self.confidence), 4),
            "source": self.source,
            "tags": self.tags,
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "Candidate":
        box = raw.get("box") or [0, 0, 0, 0]
        return cls(
            name=str(raw.get("name") or "element"),
            description=str(raw.get("description") or ""),
            page=str(raw.get("page") or ""),
            box=tuple(int(v) for v in (list(box) + [0, 0, 0, 0])[:4]),  # type: ignore[arg-type]
            image=str(raw.get("image") or ""),
            confidence=float(raw.get("confidence") or 0.0),
            source=str(raw.get("source") or "vl"),
            tags=[str(t) for t in (raw.get("tags") or [])],
        )


def _clamp_box(
    box: tuple[int, int, int, int], w: int, h: int, pad: int
) -> tuple[int, int, int, int]:
    l, t, r, b = box
    l, r = min(l, r), max(l, r)
    t, b = min(t, b), max(t, b)
    l, t = max(0, l - pad), max(0, t - pad)
    r, b = min(w, r + pad), min(h, b + pad)
    # 过小的框放大到 8px，避免裁出空图
    if r - l < 8:
        r = min(w, l + 8)
    if b - t < 8:
        b = min(h, t + 8)
    return (int(l), int(t), int(r), int(b))


class CandidateSession:
    """一次识别产出的候选集。"""

    def __init__(self, directory: Path, app: str, session_id: str | None = None) -> None:
        self.dir = Path(directory)
        self.app = app
        self.session_id = session_id or self.dir.name or new_session_id()
        self.crops_dir = self.dir / CROPS_DIRNAME
        self.items: list[Candidate] = []
        # 原始截图（用于审核页的整图框选预览），可选
        self.screen: str | None = None

    # ---------- 路径 ----------

    @property
    def index_path(self) -> Path:
        return self.dir / INDEX_FILENAME

    @property
    def review_path(self) -> Path:
        return self.dir / REVIEW_FILENAME

    # ---------- 写入 ----------

    def ensure_dirs(self) -> None:
        self.crops_dir.mkdir(parents=True, exist_ok=True)

    def add(
        self,
        screen: Path,
        candidate: Candidate,
        *,
        pad: int = 8,
        overwrite: bool = False,
    ) -> Candidate:
        """裁剪单个候选并登记到本次 session。"""
        self.ensure_dirs()
        from PIL import Image

        img = Image.open(screen)
        w, h = img.size
        box = _clamp_box(candidate.box, w, h, pad)
        name = sanitize_name(candidate.name, fallback=f"el_{len(self.items) + 1:02d}")
        existing = {c.name for c in self.items}
        if name in existing and not overwrite:
            base, n = name, 2
            while name in existing:
                name = f"{base}_{n}"
                n += 1
        out = self.crops_dir / f"{name}.png"
        img.crop(box).save(out)
        candidate = Candidate(
            name=name,
            description=candidate.description,
            page=candidate.page,
            box=box,
            image=f"{CROPS_DIRNAME}/{name}.png",
            confidence=candidate.confidence,
            source=candidate.source,
            tags=list(candidate.tags),
        )
        self.items.append(candidate)
        if self.screen is None:
            self.screen = screen.name
        return candidate

    def write(self, screen: Path | None = None) -> Path:
        """落盘 index.json / _meta.yaml / overlay.png / review.html，返回 session 目录。"""
        self.ensure_dirs()
        payload = {
            "app": self.app,
            "session_id": self.session_id,
            "created_at": datetime.now().isoformat(timespec="seconds"),
            "screen": self.screen,
            "count": len(self.items),
            "candidates": [c.to_dict() for c in self.items],
        }
        self.index_path.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        self._write_meta()
        overlay = self._write_overlay(screen)
        self.review_path.write_text(
            _review_html(self, overlay), encoding="utf-8"
        )
        log.info(
            "候选元素已保存",
            ctx={"dir": str(self.dir), "count": len(self.items)},
        )
        return self.dir

    def _write_meta(self) -> Path:
        import yaml

        meta = {
            "default_threshold": 0.82,
            "elements": {
                c.name: {
                    "description": c.description,
                    "page": c.page,
                    "tags": c.tags or ["ai-candidate"],
                }
                for c in self.items
            },
        }
        p = self.dir / META_FILENAME
        p.write_text(
            yaml.safe_dump(meta, allow_unicode=True, sort_keys=False), encoding="utf-8"
        )
        return p

    def _write_overlay(self, screen: Path | None) -> Path | None:
        src = screen
        if src is None and self.screen:
            # 调用方没传整图时，用 session 目录里的副本
            candidate = self.dir / self.screen
            src = candidate if candidate.exists() else None
        if src is None or not Path(src).exists():
            return None
        try:
            from PIL import Image, ImageDraw

            img = Image.open(src).convert("RGB")
            draw = ImageDraw.Draw(img)
            for c in self.items:
                l, t, r, b = c.box
                draw.rectangle([l, t, r, b], outline=(220, 40, 40), width=3)
                draw.text((l + 4, max(0, t - 14)), c.name, fill=(220, 40, 40))
            out = self.dir / "overlay.png"
            img.save(out)
            return out
        except Exception as exc:  # pragma: no cover - 仅影响审核体验
            log.warning("候选框图生成失败", ctx={"error": str(exc)[:150]})
            return None

    # ---------- 读取 ----------

    @classmethod
    def load(cls, directory: Path) -> "CandidateSession":
        d = Path(directory)
        index = d / INDEX_FILENAME
        if not index.exists():
            raise AppTestError(
                f"候选目录缺少 {INDEX_FILENAME}：{d}",
                details={"dir": str(d)},
            )
        data = json.loads(index.read_text(encoding="utf-8"))
        app = str(data.get("app") or d.parent.name)
        sess = cls(d, app, str(data.get("session_id") or d.name))
        sess.screen = data.get("screen")
        sess.items = [Candidate.from_dict(i) for i in data.get("candidates", [])]
        return sess

    def names(self) -> list[str]:
        return [c.name for c in self.items]

    def get(self, name: str) -> Candidate | None:
        for c in self.items:
            if c.name == name:
                return c
        return None


# ---------- 会话发现 ----------


def list_sessions(candidates_dir: Path, app: str | None = None) -> list[Path]:
    root = Path(candidates_dir)
    if not root.exists():
        return []
    apps = [root / app] if app else [p for p in root.iterdir() if p.is_dir()]
    out: list[Path] = []
    for app_dir in apps:
        if not app_dir.is_dir():
            continue
        out.extend(
            sorted(
                (p for p in app_dir.iterdir() if p.is_dir() and (p / INDEX_FILENAME).exists()),
                key=lambda p: p.name,
                reverse=True,
            )
        )
    return out


def latest_session(candidates_dir: Path, app: str) -> Path | None:
    sessions = list_sessions(candidates_dir, app)
    return sessions[0] if sessions else None


# ---------- 审核入库 ----------


def approve(
    candidates_dir: Path,
    app: str,
    elements_dir: Path,
    *,
    names: list[str] | None = None,
    session: Path | None = None,
    overwrite: bool = False,
) -> list[Path]:
    """把候选图并入正式图标库，并合并 _meta.yaml。"""
    import yaml

    sess_dir = Path(session) if session else latest_session(candidates_dir, app)
    if sess_dir is None:
        raise AppTestError(
            f"没有找到 {app} 的候选元素会话，请先执行 apptest elements detect",
            details={"candidates_dir": str(candidates_dir), "app": app},
        )
    sess = CandidateSession.load(sess_dir)
    targets = sess.items if not names else [c for c in sess.items if c.name in set(names)]
    if not targets:
        raise AppTestError(
            "没有匹配的候选元素可入库",
            details={"names": names, "available": sess.names()},
        )

    app_dir = Path(elements_dir) / app
    app_dir.mkdir(parents=True, exist_ok=True)
    meta_path = app_dir / META_FILENAME
    meta: dict[str, Any] = {}
    if meta_path.exists():
        try:
            loaded = yaml.safe_load(meta_path.read_text(encoding="utf-8")) or {}
            if isinstance(loaded, dict):
                meta = loaded
        except Exception as exc:
            log.warning("已有 _meta.yaml 解析失败，将重建", ctx={"error": str(exc)[:150]})
    elements = meta.setdefault("elements", {})
    if not isinstance(elements, dict):
        elements = meta["elements"] = {}

    merged: list[Path] = []
    for c in targets:
        src = sess_dir / c.image
        if not src.exists():
            log.warning("候选图缺失，跳过", ctx={"name": c.name, "path": str(src)})
            continue
        dst = app_dir / f"{c.name}.png"
        if dst.exists() and not overwrite:
            log.warning("正式库已存在同名元素，跳过（--overwrite 覆盖）", ctx={"element": c.name})
            continue
        shutil.copy(src, dst)
        elements[c.name] = {
            "description": c.description,
            "page": c.page,
            "tags": c.tags or ["ai-approved"],
        }
        merged.append(dst)

    meta_path.write_text(
        yaml.safe_dump(meta, allow_unicode=True, sort_keys=False), encoding="utf-8"
    )
    log.info(
        "候选元素已入库",
        ctx={"app": app, "count": len(merged), "meta": str(meta_path)},
    )
    return merged


# ---------- 审核页 ----------


def _b64(path: Path) -> str:
    try:
        return base64.b64encode(Path(path).read_bytes()).decode()
    except Exception:
        return ""


_REVIEW_TEMPLATE = """<!DOCTYPE html>
<html lang="zh-CN"><head><meta charset="utf-8">
<title>候选元素审核 - {app}</title>
<style>
  body {{ margin:0; font-family:-apple-system,"PingFang SC","Microsoft YaHei",sans-serif;
         background:#f6f7f9; color:#111827; }}
  .wrap {{ max-width:1100px; margin:0 auto; padding:24px 16px 60px; }}
  .card {{ background:#fff; border:1px solid #e5e7eb; border-radius:12px;
          padding:18px 22px; margin-bottom:16px; }}
  h1 {{ font-size:19px; margin:0 0 6px; }}
  h2 {{ font-size:15px; margin:0 0 12px; }}
  .muted {{ color:#6b7280; font-size:13px; }}
  code {{ background:#0f172a; color:#e2e8f0; padding:2px 6px; border-radius:6px;
         font-size:12px; }}
  pre {{ background:#0f172a; color:#e2e8f0; padding:12px 14px; border-radius:8px;
        overflow:auto; font-size:12px; }}
  .grid {{ display:flex; flex-wrap:wrap; gap:14px; }}
  .item {{ width:220px; border:1px solid #e5e7eb; border-radius:10px; padding:10px;
          background:#fafafa; }}
  .item img {{ max-width:200px; max-height:120px; display:block; margin:0 auto 8px;
              border:1px dashed #cbd5e1; background:#fff; }}
  .name {{ font-weight:600; font-size:13px; }}
  .desc {{ color:#6b7280; font-size:12px; margin-top:2px; }}
  .full img {{ max-width:100%; border:1px solid #e5e7eb; border-radius:8px; }}
</style></head>
<body><div class="wrap">
  <div class="card">
    <h1>候选元素审核 · {app}</h1>
    <div class="muted">会话 {session_id} · 共 {count} 个候选 · 来源 {source}</div>
    <p class="muted">审核通过后执行下面命令并入正式图标库（会同时合并 _meta.yaml）：</p>
    <pre>python -m apptest elements approve --app {app} --session "{session_path}"
# 只入库部分：--names {sample_names}
# 覆盖同名：--overwrite</pre>
  </div>
  <div class="card"><h2>候选清单</h2><div class="grid">{items}</div></div>
  {overlay_block}
</div></body></html>"""


def _review_html(sess: CandidateSession, overlay: Path | None) -> str:
    items = []
    for c in sess.items:
        img = _b64(sess.dir / c.image) if c.image else ""
        items.append(
            "<div class='item'>"
            f"<img src='data:image/png;base64,{img}' alt='{html.escape(c.name)}'>"
            f"<div class='name'>{html.escape(c.name)}</div>"
            f"<div class='desc'>{html.escape(c.description or '-')}</div>"
            f"<div class='desc'>box={list(c.box)} conf={c.confidence:.2f}</div>"
            "</div>"
        )
    overlay_block = ""
    if overlay and overlay.exists():
        overlay_block = (
            "<div class='card full'><h2>候选框位置预览</h2>"
            f"<img src='data:image/png;base64,{_b64(overlay)}'></div>"
        )
    return _REVIEW_TEMPLATE.format(
        app=html.escape(sess.app),
        session_id=html.escape(sess.session_id),
        count=len(sess.items),
        source=html.escape(sess.items[0].source if sess.items else "-"),
        session_path=html.escape(str(sess.dir)),
        sample_names=html.escape(",".join(sess.names()[:3])),
        items="".join(items) or "<span class='muted'>没有候选</span>",
        overlay_block=overlay_block,
    )
