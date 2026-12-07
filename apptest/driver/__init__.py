"""驱动工厂：根据配置返回真机驱动或 mock 驱动。"""

from __future__ import annotations

from pathlib import Path

from ..core.config import Settings, get_settings
from ..core.logging_setup import get_logger
from .adb import AdbClient
from .android import AndroidDriver
from .base import DeviceInfo, Driver, MockDriver, TapPoint

log = get_logger("driver")

__all__ = [
    "AdbClient",
    "AndroidDriver",
    "DeviceInfo",
    "Driver",
    "MockDriver",
    "TapPoint",
    "create_driver",
    "list_devices",
]


def create_driver(
    serial: str | None = None,
    *,
    settings: Settings | None = None,
    mock: bool | None = None,
    tmp_dir: Path | None = None,
) -> Driver:
    s = settings or get_settings()
    use_mock = s.runtime.mock_driver if mock is None else mock

    if use_mock:
        log.warning("使用 Mock 驱动（未连接真机），动作不会真正下发到设备")
        icons = sorted(
            p for p in s.runtime.elements_dir.rglob("*")
            if p.suffix.lower() in {".png", ".jpg", ".jpeg", ".bmp", ".webp"} and not p.name.startswith("_")
        )
        d = MockDriver(serial=serial or "mock-device-0001", icons=icons)
        d.connect()
        return d

    from .android import AndroidDriver

    adb = AdbClient(
        adb_path=s.android.adb_path,
        host=s.android.adb_server_host,
        port=s.android.adb_server_port,
        timeout=s.android.connect_timeout,
    )
    driver = AndroidDriver(
        serial=serial or s.android.default_serial,
        adb=adb,
        connect_timeout=s.android.connect_timeout,
        screenshot_timeout=s.android.screenshot_timeout,
        tmp_dir=tmp_dir,
        adb_path=s.android.adb_path,
        adb_host=s.android.adb_server_host,
        adb_port=s.android.adb_server_port,
    )
    driver.connect()
    return driver


def list_devices(settings: Settings | None = None) -> list[dict]:
    """列出 adb 可见设备（含未授权状态），供 CLI devices 命令使用。"""
    s = settings or get_settings()
    adb = AdbClient(
        adb_path=s.android.adb_path,
        host=s.android.adb_server_host,
        port=s.android.adb_server_port,
        timeout=s.android.connect_timeout,
    )
    if not adb.available():
        return []
    result = []
    for d in adb.devices():
        if d.status == "device":
            adb.enrich(d)
        result.append(d.to_dict())
    return result
