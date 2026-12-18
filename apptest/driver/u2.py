"""uiautomator2 控件层（L1 原生控件定位）。

设计原则：
1. 可选依赖：没装 uiautomator2 或设备连不上 atx-agent 时，整个 L1 静默降级，
   上层自动回退到 L2（CV 模板）/ L3（VL 兜底），绝不让 L1 缺失导致用例跑不起来。
2. 只做「定位 + 动作」，不在这里写断言；定位结果返回屏幕坐标，交给引擎统一执行。
3. 选择器字段与 uiautomator2 原生 kwargs 对齐，常用的有：
   resource_id / text / textContains / content_desc / content_descContains /
   className / clickable / scrollable / package_name / index。

为什么用 u2 而不是裸 `uiautomator dump`：
- u2 自带 atx-agent 常驻，定位/等待/点击都是 RPC 调用，比每次 dump XML 快且稳；
- 支持 wait_exist 等待元素出现，天然适合「等元素」类步骤；
- 代价是需要 pip install uiautomator2 并在设备起一次 agent（首次会自动 push）。
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Any

from ..core.errors import DeviceError
from ..core.logging_setup import get_logger

log = get_logger("driver.u2")


@dataclass(slots=True)
class UiHit:
    """一次控件定位的命中结果。"""

    x: int
    y: int
    selector: dict[str, Any]
    resource_id: str = ""
    text: str = ""
    content_desc: str = ""
    package: str = ""
    bounds: tuple[int, int, int, int] = (0, 0, 0, 0)
    extra: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "layer": "u2",
            "point": {"x": self.x, "y": self.y},
            "resource_id": self.resource_id,
            "text": self.text,
            "content_desc": self.content_desc,
            "package": self.package,
            "bounds": list(self.bounds),
            "selector": self.selector,
            **self.extra,
        }


class U2Session:
    """对 uiautomator2.Device 的薄封装，缺失依赖时构造即失败、由调用方降级。"""

    def __init__(self, serial: str) -> None:
        try:
            import uiautomator2 as u2  # type: ignore
        except ImportError as exc:
            raise DeviceError(
                "未安装 uiautomator2（L1 控件定位不可用）。"
                "pip install uiautomator2 后可启用；当前将回退到 CV/VL 定位。",
                details={"hint": "pip install uiautomator2", "import_error": str(exc)[:200]},
            ) from exc
        try:
            self.d = u2.connect(serial)
        except Exception as exc:  # atx-agent 未起 / 设备离线等
            raise DeviceError(
                f"uiautomator2 连接设备失败（{serial}），L1 不可用，将回退 CV/VL。",
                details={"serial": serial, "error": str(exc)[:200]},
            ) from exc
        self._serial = serial

    # ---------- 选择器构造 ----------

    @staticmethod
    def _kwargs(by: dict[str, Any]) -> dict[str, Any]:
        """把用例里的 by 字典转成 u2 选择器 kwargs，过滤空值。"""
        out: dict[str, Any] = {}
        alias = {
            "resource_id": "resourceId",
            "res_id": "resourceId",
            "id": "resourceId",
            "content_desc": "description",
            "desc": "description",
            "text_contains": "textContains",
            "desc_contains": "descriptionContains",
            "class_name": "className",
            "package_name": "packageName",
        }
        for k, v in by.items():
            if v is None or v == "":
                continue
            out[alias.get(k, k)] = v
        return out

    def _query(self, by: dict[str, Any]):
        return self.d(**self._kwargs(by))

    # ---------- 定位 ----------

    def exists(self, by: dict[str, Any], *, timeout: float = 0) -> bool:
        try:
            if timeout > 0:
                return self._query(by).wait_exists(timeout=timeout)
            return self._query(by).exists
        except Exception as exc:
            log.debug("u2 exists 查询异常", ctx={"by": by, "error": str(exc)[:150]})
            return False

    def find(self, by: dict[str, Any], *, timeout: float = 0) -> UiHit | None:
        """定位元素，返回中心点；超时或不存在返回 None。"""
        q = self._query(by)
        try:
            if timeout > 0:
                ok = q.wait_exists(timeout=timeout)
                if not ok:
                    return None
            elif not q.exists:
                return None
            info = q.info
        except Exception as exc:
            log.debug("u2 find 查询异常", ctx={"by": by, "error": str(exc)[:150]})
            return None

        bounds = info.get("bounds") or {}
        l, t, r, b = bounds.get("left", 0), bounds.get("top", 0), bounds.get("right", 0), bounds.get("bottom", 0)
        cx, cy = (l + r) // 2, (t + b) // 2
        return UiHit(
            x=int(cx),
            y=int(cy),
            selector=dict(by),
            resource_id=str(info.get("resourceName") or info.get("resourceId") or ""),
            text=str(info.get("text") or ""),
            content_desc=str(info.get("contentDescription") or ""),
            package=str(info.get("packageName") or ""),
            bounds=(int(l), int(t), int(r), int(b)),
            extra={"clickable": info.get("clickable"), "scrollable": info.get("scrollable")},
        )

    # ---------- 动作（直接走 u2，坐标由引擎也可选用） ----------

    def tap_by(self, by: dict[str, Any], *, timeout: float = 5) -> UiHit | None:
        hit = self.find(by, timeout=timeout)
        if hit is None:
            return None
        try:
            self._query(by).click()
        except Exception as exc:
            # click() 失败时退回坐标点击
            log.debug("u2 语义点击失败，改坐标点击", ctx={"by": by, "error": str(exc)[:150]})
            self.d.click(hit.x, hit.y)
        return hit

    def long_tap_by(self, by: dict[str, Any], *, duration: float = 1.0, timeout: float = 5) -> UiHit | None:
        hit = self.find(by, timeout=timeout)
        if hit is None:
            return None
        try:
            self._query(by).long_click(duration=duration)
        except Exception:
            self.d.long_click(hit.x, hit.y, duration=duration)
        return hit

    def set_text(self, by: dict[str, Any], text: str, *, timeout: float = 5) -> UiHit | None:
        hit = self.find(by, timeout=timeout)
        if hit is None:
            return None
        try:
            self._query(by).click()
            time.sleep(0.3)
            self._query(by).set_text(text)
        except Exception as exc:
            log.debug("u2 set_text 异常", ctx={"by": by, "error": str(exc)[:150]})
            return None
        return hit

    # ---------- 页面状态（静止检测 / 现场留存） ----------

    def dump_hierarchy(self, *, compressed: bool = True) -> str:
        try:
            return self.d.dump_hierarchy(compressed=compressed)
        except Exception as exc:
            log.debug("u2 dump_hierarchy 失败", ctx={"error": str(exc)[:150]})
            return ""

    def current_app(self) -> dict[str, str]:
        try:
            info = self.d.app_current()
            return {k: str(v) for k, v in info.items()} if isinstance(info, dict) else {}
        except Exception:
            return {}

    def screen_hash(self) -> str:
        """UI 树的稳定指纹：用于判断页面是否还在变化。"""
        import hashlib

        xml = self.dump_hierarchy(compressed=True)
        return hashlib.md5(xml.encode("utf-8", "ignore")).hexdigest() if xml else ""

    def wait_idle(self, *, timeout: float = 8.0, stable_rounds: int = 2, interval: float = 0.4) -> bool:
        """等 UI 树连续稳定 stable_rounds 轮，视为页面静止；超时返回 False。"""
        deadline = time.time() + max(timeout, 0.5)
        prev = None
        same = 0
        while time.time() < deadline:
            h = self.screen_hash()
            if h and h == prev:
                same += 1
                if same >= stable_rounds:
                    return True
            else:
                same = 0
                prev = h
            time.sleep(interval)
        return False
