"""Android UI 树解析与控件定位器（L1 确定性定位层）。

零第三方依赖：直接解析 `adb exec-out uiautomator dump /dev/tty` 产出的 XML，
返回与 CV 模板匹配一致的 `MatchResult` 结构，实现「L1 UI 树 -> L2 CV 模板 -> L3 VL 自愈」
三级定位漏斗无缝衔接。
"""

from __future__ import annotations

import re
import time
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from typing import Any

from ..vision.matcher import MatchResult

_BOUNDS_RE = re.compile(r"\[(\d+),(\d+)\]\[(\d+),(\d+)\]")


@dataclass(slots=True)
class UiSelector:
    """控件定位条件，所有非 None 字段按 AND 关系匹配。"""

    resource_id: str | None = None
    id_contains: str | None = None
    text: str | None = None
    text_contains: str | None = None
    content_desc: str | None = None
    desc_contains: str | None = None
    class_name: str | None = None
    clickable: bool | None = None
    enabled: bool | None = None
    index: int = 0

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> UiSelector:
        return cls(
            resource_id=raw.get("resource_id") or raw.get("id"),
            id_contains=raw.get("id_contains"),
            text=raw.get("text"),
            text_contains=raw.get("text_contains"),
            content_desc=raw.get("content_desc") or raw.get("desc"),
            desc_contains=raw.get("desc_contains"),
            class_name=raw.get("class_name") or raw.get("class"),
            clickable=raw.get("clickable") if "clickable" in raw else None,
            enabled=raw.get("enabled") if "enabled" in raw else None,
            index=int(raw.get("index", 0)),
        )

    def describe(self) -> str:
        parts = []
        for field_name in (
            "resource_id",
            "id_contains",
            "text",
            "text_contains",
            "content_desc",
            "desc_contains",
            "class_name",
        ):
            val = getattr(self, field_name)
            if val is not None:
                parts.append(f"{field_name}={val!r}")
        if self.clickable is not None:
            parts.append(f"clickable={self.clickable}")
        if self.enabled is not None:
            parts.append(f"enabled={self.enabled}")
        if self.index:
            parts.append(f"index={self.index}")
        return ", ".join(parts) or "<empty>"


@dataclass(slots=True)
class UiNode:
    resource_id: str
    text: str
    content_desc: str
    class_name: str
    package: str
    clickable: bool
    enabled: bool
    bounds: tuple[int, int, int, int]  # left, top, right, bottom

    @property
    def center(self) -> tuple[int, int]:
        l, t, r, b = self.bounds
        return (l + r) // 2, (t + b) // 2

    @property
    def width(self) -> int:
        return max(0, self.bounds[2] - self.bounds[0])

    @property
    def height(self) -> int:
        return max(0, self.bounds[3] - self.bounds[1])

    def matches(self, sel: UiSelector) -> bool:
        if sel.resource_id is not None and self.resource_id != sel.resource_id:
            return False
        if sel.id_contains is not None and sel.id_contains not in self.resource_id:
            return False
        if sel.text is not None and self.text != sel.text:
            return False
        if sel.text_contains is not None and sel.text_contains not in self.text:
            return False
        if sel.content_desc is not None and self.content_desc != sel.content_desc:
            return False
        if sel.desc_contains is not None and sel.desc_contains not in self.content_desc:
            return False
        if sel.class_name is not None and self.class_name != sel.class_name:
            return False
        if sel.clickable is not None and self.clickable != sel.clickable:
            return False
        if sel.enabled is not None and self.enabled != sel.enabled:
            return False
        return True


def _clean_xml(raw: str) -> str:
    """剔除 `uiautomator dump /dev/tty` 尾部或头部附带的非 XML 提示文本。"""
    start = raw.find("<?xml")
    if start == -1:
        start = raw.find("<hierarchy")
    if start == -1:
        return ""
    end = raw.rfind("</hierarchy>")
    if end == -1:
        return raw[start:].strip()
    return raw[start : end + len("</hierarchy>")].strip()


class UiTree:
    """单帧 Android UI 控件树。"""

    def __init__(self, nodes: list[UiNode]) -> None:
        self.nodes = nodes

    @classmethod
    def from_xml(cls, xml_text: str) -> UiTree:
        cleaned = _clean_xml(xml_text)
        if not cleaned:
            return cls([])
        try:
            root = ET.fromstring(cleaned)
        except ET.ParseError:
            return cls([])

        nodes: list[UiNode] = []
        for elem in root.iter("node"):
            m = _BOUNDS_RE.match(elem.attrib.get("bounds", ""))
            if not m:
                continue
            l, t, r, b = (int(m.group(i)) for i in range(1, 5))
            # 过滤宽或高为 0 的不可见占位节点
            if r <= l or b <= t:
                continue
            nodes.append(
                UiNode(
                    resource_id=elem.attrib.get("resource-id", ""),
                    text=elem.attrib.get("text", ""),
                    content_desc=elem.attrib.get("content-desc", ""),
                    class_name=elem.attrib.get("class", ""),
                    package=elem.attrib.get("package", ""),
                    clickable=elem.attrib.get("clickable", "false").lower() == "true",
                    enabled=elem.attrib.get("enabled", "true").lower() == "true",
                    bounds=(l, t, r, b),
                )
            )
        return cls(nodes)

    def find_all(self, selector: UiSelector | dict[str, Any]) -> list[UiNode]:
        sel = selector if isinstance(selector, UiSelector) else UiSelector.from_dict(selector)
        return [n for n in self.nodes if n.matches(sel)]

    def find(
        self,
        selector: UiSelector | dict[str, Any],
        *,
        tap_offset: tuple[int, int] = (0, 0),
    ) -> MatchResult:
        t0 = time.perf_counter()
        sel = selector if isinstance(selector, UiSelector) else UiSelector.from_dict(selector)
        hits = [n for n in self.nodes if n.matches(sel)]
        elapsed = int((time.perf_counter() - t0) * 1000)

        if not hits or sel.index < 0 or sel.index >= len(hits):
            return MatchResult(
                found=False,
                score=0.0,
                source="ui_tree",
                element=sel.describe(),
                elapsed_ms=elapsed,
                extra={"matches": len(hits)},
            )

        node = hits[sel.index]
        cx, cy = node.center
        return MatchResult(
            found=True,
            x=cx + tap_offset[0],
            y=cy + tap_offset[1],
            score=1.0,
            box=node.bounds,
            scale=1.0,
            template_size=(node.width, node.height),
            elapsed_ms=elapsed,
            source="ui_tree",
            element=sel.describe(),
            extra={
                "resource_id": node.resource_id,
                "text": node.text,
                "content_desc": node.content_desc,
                "matches": len(hits),
            },
        )
