"""adb 设备发现与基础信息读取。

只依赖系统 adb 可执行文件，不引入额外重依赖。
如果 adb 不存在，所有方法都会抛出 DeviceError 并给出可执行的修复提示。
"""

from __future__ import annotations

import re
import shutil
import subprocess
from dataclasses import dataclass

from ..core.errors import DeviceConnectError, DeviceError
from ..core.logging_setup import get_logger
from .base import DeviceInfo

log = get_logger("driver.adb")

_ADB_MISSING_HINT = (
    "未找到 adb 可执行文件。请安装 Android Platform Tools 并加入 PATH，"
    "或用环境变量 APPTEST_ADB_PATH 指定 adb 绝对路径。"
)

_WM_SIZE_RE = re.compile(r"(?:Override|Physical) size:\s*(\d+)x(\d+)")


@dataclass(slots=True)
class AdbResult:
    returncode: int
    stdout: str
    stderr: str

    @property
    def ok(self) -> bool:
        return self.returncode == 0


class AdbClient:
    """adb 命令封装。"""

    def __init__(
        self,
        adb_path: str = "adb",
        host: str = "127.0.0.1",
        port: int = 5037,
        timeout: int = 30,
    ) -> None:
        self.adb_path = adb_path
        self.host = host
        self.port = port
        self.timeout = timeout

    # ---------- 基础 ----------

    def available(self) -> bool:
        return shutil.which(self.adb_path) is not None

    def _base_cmd(self) -> list[str]:
        exe = shutil.which(self.adb_path) or self.adb_path
        return [exe, "-H", self.host, "-P", str(self.port)]

    def prefix(self) -> list[str]:
        """adb 命令行前缀（含 -H/-P），供自建子进程的调用方复用（如录屏）。"""
        return list(self._base_cmd())

    def run(self, *args: str, timeout: int | None = None, check: bool = False) -> AdbResult:
        if not self.available():
            raise DeviceError(_ADB_MISSING_HINT, details={"adb_path": self.adb_path})
        cmd = [*self._base_cmd(), *args]
        log.debug("exec adb", ctx={"args": list(args)})
        try:
            proc = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                timeout=timeout or self.timeout,
                errors="replace",
            )
        except subprocess.TimeoutExpired as exc:
            raise DeviceError(
                f"adb 命令超时（{timeout or self.timeout}s）",
                details={"args": list(args)},
            ) from exc

        res = AdbResult(proc.returncode, proc.stdout or "", proc.stderr or "")
        if check and not res.ok:
            raise DeviceError(
                "adb 命令执行失败",
                details={
                    "args": list(args),
                    "returncode": res.returncode,
                    "stderr": res.stderr.strip()[:500],
                },
            )
        return res

    def run_binary(self, *args: str, timeout: int | None = None) -> bytes:
        """执行返回二进制输出的 adb 命令（如 exec-out screencap -p）。"""
        if not self.available():
            raise DeviceError(_ADB_MISSING_HINT, details={"adb_path": self.adb_path})
        cmd = [*self._base_cmd(), *args]
        try:
            proc = subprocess.run(
                cmd, capture_output=True, timeout=timeout or self.timeout
            )
        except subprocess.TimeoutExpired as exc:
            raise DeviceError(
                f"adb 命令超时（{timeout or self.timeout}s）",
                details={"args": list(args)},
            ) from exc
        if proc.returncode != 0:
            err = (proc.stderr or b"").decode("utf-8", "replace").strip()[:400]
            raise DeviceError(
                "adb 命令执行失败",
                details={"args": list(args), "returncode": proc.returncode, "stderr": err},
            )
        return proc.stdout or b""

    # ---------- 设备发现 ----------

    def version(self) -> str:
        res = self.run("version")
        first = res.stdout.strip().splitlines()
        return first[0].strip() if first else ""

    def devices(self) -> list[DeviceInfo]:
        res = self.run("devices", "-l")
        out: list[DeviceInfo] = []
        for line in res.stdout.strip().splitlines()[1:]:
            line = line.strip()
            if not line or line.startswith("*"):
                continue
            parts = line.split()
            if len(parts) < 2:
                continue
            serial, status = parts[0], parts[1]
            kvs: dict[str, str] = {}
            for token in parts[2:]:
                if ":" in token:
                    k, v = token.split(":", 1)
                    kvs[k] = v
            out.append(
                DeviceInfo(
                    serial=serial,
                    model=kvs.get("model", "").replace("_", " "),
                    status=status,
                    extra={"transport_id": kvs.get("transport_id", "")},
                )
            )
        return out

    def online_devices(self) -> list[DeviceInfo]:
        return [d for d in self.devices() if d.status == "device"]

    def pick_device(self, serial: str | None = None) -> DeviceInfo:
        online = self.online_devices()
        if not online:
            raise DeviceConnectError(
                "没有检测到已授权的 Android 设备。请确认：USB 已连接、已开启 USB 调试、"
                "手机上已点击「允许调试」。",
                details={"adb_devices": [d.to_dict() for d in self.devices()]},
            )
        if serial:
            for d in online:
                if d.serial == serial:
                    return d
            raise DeviceConnectError(
                f"指定设备不在线：{serial}",
                details={"online": [d.serial for d in online]},
            )
        if len(online) > 1:
            log.warning(
                "检测到多台在线设备，将使用第一台。建议用 --serial 显式指定。",
                ctx={"online": [d.serial for d in online]},
            )
        return online[0]

    # ---------- 设备信息 ----------

    def shell(self, serial: str, *args: str, timeout: int | None = None) -> str:
        return self.run("-s", serial, "shell", *args, timeout=timeout).stdout

    def enrich(self, info: DeviceInfo) -> DeviceInfo:
        """补齐型号、品牌、系统版本、分辨率。任何一项失败都不影响主流程。"""
        serial = info.serial
        prop_map = {
            "model": "ro.product.model",
            "brand": "ro.product.brand",
            "android_version": "ro.build.version.release",
        }
        for attr, prop in prop_map.items():
            if getattr(info, attr):
                continue
            try:
                val = self.shell(serial, "getprop", prop).strip()
                if val:
                    setattr(info, attr, val)
            except DeviceError:
                pass
        try:
            info.resolution = self.get_real_resolution(serial)
        except DeviceError:
            pass
        return info

    def get_real_resolution(self, serial: str) -> tuple[int, int]:
        out = self.shell(serial, "wm", "size")
        matches = _WM_SIZE_RE.findall(out)
        if not matches:
            return (0, 0)
        # 优先取 Override size（部分机型有挖孔/手势区会改写有效区域）
        w, h = matches[0]
        return (int(w), int(h))

    def is_installed(self, serial: str, package: str) -> bool:
        out = self.shell(serial, "pm", "list", "packages")
        return f"package:{package}" in out

    def resolve_launch_activity(self, serial: str, package: str) -> str | None:
        """解析 App 的启动 Activity。"""
        res = self.run("-s", serial, "shell", "cmd", "package", "resolve-activity",
                       "--brief", "-c", "android.intent.category.LAUNCHER", package)
        lines = [ln.strip() for ln in res.stdout.strip().splitlines() if ln.strip()]
        if len(lines) >= 2 and "/" in lines[-1]:
            return lines[-1]
        # 回退方案
        res = self.run("-s", serial, "shell", "dumpsys", "package", package)
        m = re.search(r"android\.intent\.action\.MAIN.*?\n.*?([\w.]+/[\w.$]+)", res.stdout, re.S)
        return f"{package}/{m.group(1).split('/')[-1]}" if m else None
