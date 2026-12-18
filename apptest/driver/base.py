"""设备抽象层。

本次改造要点：
1. 在 Driver 基类补充 L1 UI 树导出 (`dump_hierarchy`)、当前页面 (`current_activity`)、
   日志采集 (`capture_logcat`)、数据清理 (`clear_app_data`)、DeepLink 直达 (`open_deeplink`)；
2. MockDriver 同步实现上述能力，支持无真机 CI 环境下全链路单测。
"""

from __future__ import annotations

import tempfile
import time
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ..core.errors import DeviceError


@dataclass(slots=True)
class DeviceInfo:
    serial: str
    platform: str = "android"
    model: str = ""
    brand: str = ""
    android_version: str = ""
    resolution: tuple[int, int] = (0, 0)
    status: str = "device"
    extra: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "serial": self.serial,
            "platform": self.platform,
            "model": self.model,
            "brand": self.brand,
            "android_version": self.android_version,
            "resolution": f"{self.resolution[0]}x{self.resolution[1]}",
            "status": self.status,
            **({"extra": self.extra} if self.extra else {}),
        }

    @property
    def display_name(self) -> str:
        name = " ".join(x for x in (self.brand, self.model) if x)
        return f"{name} ({self.serial})" if name else self.serial


@dataclass(slots=True)
class TapPoint:
    x: int
    y: int
    score: float = 0.0
    box: tuple[int, int, int, int] | None = None

    def to_dict(self) -> dict[str, Any]:
        d: dict[str, Any] = {"x": self.x, "y": self.y}
        if self.score:
            d["score"] = round(self.score, 4)
        if self.box:
            d["box"] = list(self.box)
        return d


class Driver(ABC):
    """设备动作统一接口。"""

    info: DeviceInfo

    # ---------- 生命周期 ----------
    @abstractmethod
    def connect(self) -> None: ...

    @abstractmethod
    def close(self) -> None: ...

    # ---------- 感知 ----------
    @abstractmethod
    def screenshot(self, save_path: str | Path | None = None) -> Path:
        """截图。返回落盘路径 (调用方负责目录)。"""

    @abstractmethod
    def window_size(self) -> tuple[int, int]: ...

    # ---------- UI 树与现场诊断 (提供安全默认实现，真机驱动覆盖) ----------

    def dump_hierarchy(self) -> str:
        """导出当前页面 UI 控件树 XML。"""
        raise DeviceError("当前驱动不支持 UI 树导出")

    def current_activity(self) -> str:
        """返回当前前台 Activity/Window 标识。"""
        return ""

    def capture_logcat(self, lines: int = 200) -> str:
        """采集最近 N 行设备日志，用于失败现场排查。"""
        return ""

    # ---------- 动作 ----------
    @abstractmethod
    def tap(self, x: int, y: int) -> None: ...

    @abstractmethod
    def long_tap(self, x: int, y: int, duration: float = 1.0) -> None: ...

    @abstractmethod
    def swipe(
        self,
        x1: int,
        y1: int,
        x2: int,
        y2: int,
        duration: float = 0.5,
    ) -> None: ...

    @abstractmethod
    def input_text(self, text: str) -> None: ...

    @abstractmethod
    def keyevent(self, key: str | int) -> None: ...

    # ---------- 应用管理 ----------
    @abstractmethod
    def list_packages(self) -> list[str]: ...

    @abstractmethod
    def install_app(self, apk_path: str | Path, *, reinstall: bool = True) -> None: ...

    @abstractmethod
    def uninstall_app(self, package: str) -> None: ...

    @abstractmethod
    def start_app(self, package: str, activity: str | None = None) -> None: ...

    @abstractmethod
    def stop_app(self, package: str) -> None: ...

    def clear_app_data(self, package: str) -> None:
        """清理应用本地数据与缓存，保证用例间状态隔离。"""
        raise DeviceError("当前驱动不支持清理应用数据")

    def open_deeplink(self, uri: str, package: str | None = None) -> None:
        """通过 DeepLink / Scheme 直达目标页面，跳过冗长前置导航。"""
        raise DeviceError("当前驱动不支持 DeepLink 跳转")

    # ---------- 录屏 (默认不支持，真机驱动覆盖) ----------

    def start_recording(self, limit_s: int = 180, bitrate: str = "4M") -> None:
        raise DeviceError("当前驱动不支持录屏")

    def stop_recording(self, save_path: str | Path) -> Path | None:
        return None

    # ---------- 辅助 ----------
    def wait(self, seconds: float) -> None:
        time.sleep(seconds)

    def _require_connected(self) -> None:
        if not getattr(self, "_connected", False):
            raise DeviceError("设备尚未连接，请先调用 connect()")


class MockDriver(Driver):
    """无真机时使用的假驱动。"""

    def __init__(
        self,
        serial: str = "mock-device-0001",
        size: tuple[int, int] = (1080, 1920),
        *,
        icons: list[Path] | None = None,
        mock_xml: str = "",
    ) -> None:
        self.info = DeviceInfo(
            serial=serial,
            model="Mock Phone",
            brand="AppTest",
            android_version="13",
            resolution=size,
            extra={"mock": True},
        )
        self._size = size
        self._icons = list(icons or [])
        self._mock_xml = mock_xml
        self._connected = False
        self.actions: list[dict[str, Any]] = []
        self._installed: set[str] = set()
        self._current_app: str | None = None
        self._current_activity: str = "com.example.mock/.MainActivity"
        self._screen_color = (245, 245, 245)

    def connect(self) -> None:
        self._connected = True

    def close(self) -> None:
        self._connected = False

    def set_mock_xml(self, xml_text: str) -> None:
        self._mock_xml = xml_text

    def dump_hierarchy(self) -> str:
        self._require_connected()
        return self._mock_xml

    def current_activity(self) -> str:
        self._require_connected()
        return self._current_activity

    def capture_logcat(self, lines: int = 200) -> str:
        self._require_connected()
        return f"mock logcat (last {lines} lines)\napp={self._current_app}"

    def screenshot(self, save_path: str | Path | None = None) -> Path:
        self._require_connected()
        from PIL import Image, ImageDraw

        p = Path(save_path) if save_path else (
            Path(tempfile.gettempdir()) / "apptest_shots" / "mock_screenshot.png"
        )
        p.parent.mkdir(parents=True, exist_ok=True)
        img = Image.new("RGB", self._size, self._screen_color)
        d = ImageDraw.Draw(img)
        d.text(
            (20, 20),
            f"MOCK {self.info.resolution[0]}x{self.info.resolution[1]}",
            fill=(30, 30, 30),
        )
        if self._current_app:
            d.text((20, 50), f"app: {self._current_app}", fill=(30, 30, 30))
        if self._icons:
            from PIL import Image as PILImage

            cols = max(1, self._size[0] // 320)
            cell_w, cell_h = 320, 260
            for i, icon in enumerate(self._icons):
                try:
                    ic = PILImage.open(icon).convert("RGBA")
                    px = 40 + (i % cols) * cell_w
                    py = 90 + (i // cols) * cell_h
                    if px + ic.width <= self._size[0] and py + ic.height <= self._size[1]:
                        img.paste(ic, (px, py), ic)
                except Exception:
                    continue
        img.save(p)
        self.actions.append({"action": "screenshot", "path": str(p)})
        return p

    def window_size(self) -> tuple[int, int]:
        return self._size

    def tap(self, x: int, y: int) -> None:
        self._require_connected()
        self.actions.append({"action": "tap", "x": x, "y": y})

    def long_tap(self, x: int, y: int, duration: float = 1.0) -> None:
        self._require_connected()
        self.actions.append({"action": "long_tap", "x": x, "y": y, "duration": duration})

    def swipe(self, x1: int, y1: int, x2: int, y2: int, duration: float = 0.5) -> None:
        self._require_connected()
        self.actions.append(
            {"action": "swipe", "from": [x1, y1], "to": [x2, y2], "duration": duration}
        )

    def input_text(self, text: str) -> None:
        self._require_connected()
        self.actions.append({"action": "input_text", "length": len(text)})

    def keyevent(self, key: str | int) -> None:
        self._require_connected()
        self.actions.append({"action": "keyevent", "key": key})

    def list_packages(self) -> list[str]:
        return sorted(self._installed)

    def install_app(self, apk_path: str | Path, *, reinstall: bool = True) -> None:
        self._require_connected()
        self._installed.add(Path(apk_path).stem)
        self.actions.append({"action": "install_app", "apk": Path(apk_path).name})

    def uninstall_app(self, package: str) -> None:
        self._installed.discard(package)

    def start_app(self, package: str, activity: str | None = None) -> None:
        self._require_connected()
        self._current_app = package
        if activity:
            self._current_activity = activity
        self._installed.add(package)
        self.actions.append({"action": "start_app", "package": package, "activity": activity})

    def stop_app(self, package: str) -> None:
        self._require_connected()
        if self._current_app == package:
            self._current_app = None
        self.actions.append({"action": "stop_app", "package": package})

    def clear_app_data(self, package: str) -> None:
        self._require_connected()
        self.actions.append({"action": "clear_app_data", "package": package})

    def open_deeplink(self, uri: str, package: str | None = None) -> None:
        self._require_connected()
        self.actions.append({"action": "open_deeplink", "uri": uri, "package": package})

    def start_recording(self, limit_s: int = 180, bitrate: str = "4M") -> None:
        self._require_connected()
        self.actions.append({"action": "start_recording", "limit_s": limit_s})

    def stop_recording(self, save_path: str | Path) -> Path | None:
        self.actions.append({"action": "stop_recording", "path": str(save_path)})
        return None
