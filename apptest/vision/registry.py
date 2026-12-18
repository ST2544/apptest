"""元素注册表：内置图标库的索引。

目录结构约定（elements/）：
    elements/
      <app_key>/
        _meta.yaml            # 该 App 的元素元数据
        login_btn.png         # 单形态元素
        close_ad/             # 多形态元素（目录名即元素名）
          01_white_x.png
          02_circle_x.png
        ...

注册表负责：
1. 扫描目录，找出所有单图文件与多形态子目录中的图片（png/jpg/jpeg/bmp/webp）。
2. 合并 _meta.yaml 中的元数据（描述、阈值覆盖、点击偏移、是否必现）。
3. 提供按「元素名」或「app_key/元素名」查询。

元素名 = 去掉扩展名的文件名 或 子目录名。例如 login_btn.png -> login_btn；close_ad/ -> close_ad
元数据全部可选，没有也能用，保证新人上手零配置。
"""

from __future__ import annotations

import shutil
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ..core.errors import ElementNotRegisteredError
from ..core.logging_setup import get_logger

log = get_logger("vision.registry")

IMAGE_SUFFIXES = {".png", ".jpg", ".jpeg", ".bmp", ".webp"}
META_FILENAME = "_meta.yaml"


@dataclass(slots=True)
class Element:
    name: str
    app: str
    image_path: Path
    # 多形态模板列表（单图时默认包含 [image_path]，多图时按文件名排序）
    image_paths: list[Path] = field(default_factory=list)
    # 元素说明，给人和阶段 2 的 LLM 看
    description: str = ""
    # 覆盖全局阈值
    threshold: float | None = None
    # 点击点相对模板的偏移，用于模板中心不是真实点击位的情况
    tap_offset: tuple[int, int] = (0, 0)
    # 是否多尺度搜索
    multi_scale: bool | None = None
    # 灰度匹配
    grayscale: bool | None = None
    # 期望出现的页面，仅作文档
    page: str = ""
    # 业务标签，便于用例分组
    tags: list[str] = field(default_factory=list)

    def __post_init__(self) -> None:
        if not self.image_paths:
            self.image_paths = [self.image_path]

    @property
    def key(self) -> str:
        return f"{self.app}/{self.name}"

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "app": self.app,
            "key": self.key,
            "image": str(self.image_path),
            "images": [str(p) for p in self.image_paths],
            "description": self.description,
            "threshold": self.threshold,
            "page": self.page,
            "tags": self.tags,
        }


class ElementRegistry:
    def __init__(self, elements_dir: Path) -> None:
        self.elements_dir = Path(elements_dir)
        self._elements: dict[str, Element] = {}
        self._loaded = False

    # ---------- 扫描 ----------

    def load(self, *, force: bool = False) -> "ElementRegistry":
        if self._loaded and not force:
            return self
        self._elements.clear()
        if not self.elements_dir.exists():
            log.warning("元素库目录不存在，将创建空库", ctx={"dir": str(self.elements_dir)})
            self.elements_dir.mkdir(parents=True, exist_ok=True)
            self._loaded = True
            return self

        for app_dir in sorted(p for p in self.elements_dir.iterdir() if p.is_dir()):
            meta = self._read_meta(app_dir)
            meta_elements: dict[str, dict[str, Any]] = meta.get("elements", {}) or {}
            meta_threshold = meta.get("default_threshold")

            # 归并单图文件与多形态子目录：element_name -> [Path, ...]
            grouped_images: dict[str, list[Path]] = {}
            for entry in sorted(app_dir.iterdir()):
                if entry.is_file() and entry.suffix.lower() in IMAGE_SUFFIXES:
                    grouped_images.setdefault(entry.stem, []).append(entry)
                elif entry.is_dir() and not entry.name.startswith((".", "_")):
                    sub_imgs = sorted(
                        p for p in entry.iterdir()
                        if p.is_file() and p.suffix.lower() in IMAGE_SUFFIXES
                    )
                    if sub_imgs:
                        grouped_images.setdefault(entry.name, []).extend(sub_imgs)

            for name, imgs in grouped_images.items():
                m = meta_elements.get(name, {}) or {}
                offset = m.get("tap_offset") or [0, 0]
                el = Element(
                    name=name,
                    app=app_dir.name,
                    image_path=imgs[0],
                    image_paths=imgs,
                    description=m.get("description", "") or meta.get("description", ""),
                    threshold=m.get("threshold", meta_threshold),
                    tap_offset=(int(offset[0]), int(offset[1])),
                    multi_scale=m.get("multi_scale"),
                    grayscale=m.get("grayscale"),
                    page=m.get("page", ""),
                    tags=list(m.get("tags") or []),
                )
                self._elements[el.key] = el
                # 无前缀别名：同名元素跨 app 冲突时保留先加载的，并记警告
                if name in self._elements:
                    log.debug(
                        "元素短名冲突，已保留先加载者",
                        ctx={"name": name, "kept": self._elements[name].key, "skipped": el.key},
                    )
                else:
                    self._elements[name] = el

            # _meta.yaml 里声明了但缺图的条目，明确提示，避免用例跑起来才发现
            for name, m in meta_elements.items():
                if name not in grouped_images:
                    if (m or {}).get("optional"):
                        continue
                    log.warning(
                        "元素声明了元数据但缺少对应图片",
                        ctx={"app": app_dir.name, "element": name},
                    )

        self._loaded = True
        log.info(
            "元素库加载完成",
            ctx={"dir": str(self.elements_dir), "count": len(self.get_unique())},
        )
        return self

    @staticmethod
    def _read_meta(app_dir: Path) -> dict[str, Any]:
        meta_path = app_dir / META_FILENAME
        if not meta_path.exists():
            # 兼容 _meta.yml
            alt = app_dir / "_meta.yml"
            meta_path = alt if alt.exists() else meta_path
        if not meta_path.exists():
            return {}
        try:
            import yaml

            with meta_path.open(encoding="utf-8") as f:
                data = yaml.safe_load(f) or {}
            if not isinstance(data, dict):
                log.warning("_meta.yaml 内容必须是字典，已忽略", ctx={"file": str(meta_path)})
                return {}
            return data
        except Exception as exc:
            log.warning("解析 _meta.yaml 失败，已忽略", ctx={"file": str(meta_path), "error": str(exc)})
            return {}

    # ---------- 查询 ----------

    def get(self, ref: str, *, app: str | None = None) -> Element:
        """按 'login_btn' 或 'demo/login_btn' 取元素。"""
        self.load()
        if ref in self._elements:
            return self._elements[ref]
        if app and f"{app}/{ref}" in self._elements:
            return self._elements[f"{app}/{ref}"]
        raise ElementNotRegisteredError(
            f"元素库中没有「{ref}」，请先把截图放入 {self.elements_dir}",
            details={"ref": ref, "app": app, "known_sample": self.names()[:10]},
        )

    def try_get(self, ref: str, *, app: str | None = None) -> Element | None:
        try:
            return self.get(ref, app=app)
        except ElementNotRegisteredError:
            return None

    def names(self) -> list[str]:
        self.load()
        return sorted(e.name for e in self.get_unique())

    def get_unique(self) -> list[Element]:
        """去掉无前缀别名产生的重复。"""
        seen: dict[str, Element] = {}
        for el in self._elements.values():
            seen[el.key] = el
        return sorted(seen.values(), key=lambda e: e.key)

    def apps(self) -> list[str]:
        return sorted({e.app for e in self.get_unique()})

    def list_by_app(self, app: str) -> list[Element]:
        return [e for e in self.get_unique() if e.app == app]

    def __len__(self) -> int:
        return len(self.get_unique())

    # ---------- 维护 ----------

    @staticmethod
    def register_image(src: Path, elements_dir: Path, app: str, name: str | None = None) -> Path:
        """把一张截图注册进图标库。阶段 5 的上传接口直接复用。"""
        src = Path(src)
        if not src.exists():
            raise FileNotFoundError(f"图片不存在：{src}")
        if src.suffix.lower() not in IMAGE_SUFFIXES:
            raise ValueError(f"不支持的图片格式：{src.suffix}")
        target_dir = Path(elements_dir) / app
        target_dir.mkdir(parents=True, exist_ok=True)
        target = target_dir / f"{(name or src.stem)}{src.suffix.lower()}"
        shutil.copy(src, target)
        log.info("元素已注册", ctx={"key": f"{app}/{target.stem}", "path": str(target)})
        return target