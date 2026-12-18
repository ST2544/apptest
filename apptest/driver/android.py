"""Android 真机驱动 (adb 原生实现，中文输入用 Yosemite 输入法广播)。

本次改造要点：
1. 新增 `dump_hierarchy()`：优先 `exec-out uiautomator dump /dev/tty`，失败回退 sdcard，支撑 L1 控件定位；
2. 新增 `current_activity()` 与 `capture_logcat()`：用于失败现场全量取证；
3. 新增 `clear_app_data()` 与 `open_deeplink()`：支撑用例隔离与测试页直达。
"""

from __future__ import annotations

import base64
import re
import subprocess
import tempfile
import time
from pathlib import Path

from ..core.errors import DeviceConnectError, DeviceError
from ..core.logging_setup import get_logger
from .adb import AdbClient
from .base import DeviceInfo, Driver

log = get_logger("driver.android")

KEYCODES: dict[str, int] = {
    "home": 3,
    "back": 4,
    "call": 5,
    "endcall": 6,
    "menu": 82,
    "power": 26,
    "volume_up": 24,
    "volume_down": 25,
    "enter": 66,
    "delete": 67,
    "tab": 61,
    "search": 84,
    "camera": 27,
    "wakeup": 224,
}

_SHELL_SPECIAL = set('()<>|;&*\\~^"\'$#!{}[]')
_ASCII_PRINTABLE = re.compile(r"^[\x20-\x7e]*$")
_FOCUS_RE = re.compile(r"([A-Za-z0-9_.]+/[A-Za-z0-9_.$]+)")


def _escape_input_text(text: str) -> str:
    """把文本转成 `adb shell input text` 可安全接收的形式。"""
    out = []
    for ch in text:
        if ch == " ":
            out.append("%s")
        elif ch in _SHELL_SPECIAL:
            out.append("\\" + ch)
        else:
            out.append(ch)
    return "".join(out)


class AndroidDriver(Driver):
    """adb 原生驱动。"""

    def __init__(
        self,
        serial: str | None = None,
        *,
        adb: AdbClient | None = None,
        connect_timeout: int = 30,
        screenshot_timeout: int = 20,
        tmp_dir: Path | None = None,
        adb_path: str = "adb",
        adb_host: str = "127.0.0.1",
        adb_port: int = 5037,
    ) -> None:
        self.adb = adb or AdbClient(adb_path, adb_host, adb_port, connect_timeout)
        self._serial = serial
        self._connect_timeout = connect_timeout
        self._screenshot_timeout = screenshot_timeout
        self._tmp_dir = Path(tmp_dir or tempfile.gettempdir()) / "apptest_shots"
        self._tmp_dir.mkdir(parents=True, exist_ok=True)
        self._connected = False
        self._ime_ready: bool | None = None
        self._record_proc: subprocess.Popen | None = None
        self.info = DeviceInfo(serial=serial or "")

    # ---------- 生命周期 ----------

    def connect(self) -> None:
        picked = self.adb.pick_device(self._serial)
        self.info = self.adb.enrich(picked)
        serial = self.info.serial

        res = self.adb.run("-s", serial, "get-state")
        state = res.stdout.strip()
        if state != "device":
            stderr = res.stderr.strip()
            hint = "若为 unauthorized，请在手机上点「允许 USB 调试」"
            if "unknown host service" in stderr.lower():
                hint = (
                    "adb server 版本冲突 (常见于同时装了 AirtestIDE/Android Studio 自带 adb)。"
                    "请执行：adb kill-server && adb start-server，"
                    "并确保 APPTEST_ADB_PATH 指向同一个 adb.exe"
                )
            raise DeviceConnectError(
                f"设备状态异常: {serial} -> {state or stderr[:200]}",
                details={"serial": serial, "stderr": stderr[:300], "hint": hint},
            )

        self._connected = True
        log.info(
            "真机连接成功",
            ctx={
                "serial": serial,
                "model": self.info.model,
                "resolution": f"{self.info.resolution[0]}x{self.info.resolution[1]}",
                "android": self.info.android_version,
            },
        )

    def close(self) -> None:
        self._connected = False

    # ---------- 感知 ----------

    def screenshot(self, save_path: str | Path | None = None) -> Path:
        self._require_connected()
        p = Path(save_path) if save_path else self._tmp_dir / f"shot_{int(time.time() * 1000)}.png"
        p.parent.mkdir(parents=True, exist_ok=True)

        try:
            data = self.adb.run_binary(
                "-s",
                self.info.serial,
                "exec-out",
                "screencap",
                "-p",
                timeout=self._screenshot_timeout,
            )
            if data.startswith(b"\x89PNG"):
                p.write_bytes(data)
                return p
            log.debug("exec-out 截图返回非 PNG，降级为 pull 方式", ctx={"size": len(data)})
        except DeviceError as exc:
            log.debug("exec-out 截图失败，降级为 pull 方式", ctx={"error": str(exc)[:150]})

        remote = "/sdcard/apptest_shot.png"
        try:
            self.adb.run(
                "-s",
                self.info.serial,
                "shell",
                "screencap",
                "-p",
                remote,
                timeout=self._screenshot_timeout,
            )
            self.adb.run("-s", self.info.serial, "pull", remote, str(p), timeout=60)
            self.adb.run("-s", self.info.serial, "shell", "rm", "-f", remote)
        except DeviceError as exc:
            raise DeviceError("截图失败", details={"error": str(exc)[:300]}) from exc

        if not p.exists() or p.stat().st_size == 0:
            raise DeviceError("截图文件未生成", details={"path": str(p)})
        return p

    def window_size(self) -> tuple[int, int]:
        self._require_connected()
        w, h = self.info.resolution
        if w and h:
            return (int(w), int(h))
        w, h = self.adb.get_real_resolution(self.info.serial)
        if w and h:
            self.info.resolution = (w, h)
            return (w, h)
        raise DeviceError("获取屏幕分辨率失败", details={"serial": self.info.serial})

    # ---------- UI 树与现场诊断 ----------

    def dump_hierarchy(self) -> str:
        """导出当前页面 UI 控件树 XML。

        首选 `exec-out uiautomator dump /dev/tty` 避免落盘；
        少数 ROM 不支持 `/dev/tty` 时自动回退到 `/sdcard/apptest_uidump.xml`。
        """
        self._require_connected()
        try:
            data = self.adb.run_binary(
                "-s",
                self.info.serial,
                "exec-out",
                "uiautomator",
                "dump",
                "/dev/tty",
                timeout=15,
            )
            text = data.decode("utf-8", errors="ignore")
            if "<hierarchy" in text:
                return text
        except DeviceError as exc:
            log.debug("exec-out UI 树导出失败，降级为 sdcard 方式", ctx={"error": str(exc)[:150]})

        remote = "/sdcard/apptest_uidump.xml"
        try:
            self.adb.run(
                "-s", self.info.serial, "shell", "uiautomator", "dump", remote, timeout=20
            )
            res = self.adb.run("-s", self.info.serial, "shell", "cat", remote, timeout=15)
            return res.stdout
        except DeviceError as exc:
            log.warning("UI 树导出失败", ctx={"error": str(exc)[:200]})
            return ""
        finally:
            try:
                self.adb.run("-s", self.info.serial, "shell", "rm", "-f", remote, timeout=10)
            except DeviceError:
                pass

    def current_activity(self) -> str:
        """获取当前前台焦点的包名与 Activity。"""
        self._require_connected()
        for cmd in (
            ("dumpsys", "window"),
            ("dumpsys", "activity", "activities"),
        ):
            try:
                out = self.adb.shell(self.info.serial, *cmd, timeout=10)
            except DeviceError:
                continue
            for line in out.splitlines():
                if any(
                    k in line
                    for k in ("mCurrentFocus", "mFocusedApp", "topResumedActivity", "mResumedActivity")
                ):
                    m = _FOCUS_RE.search(line)
                    if m:
                        return m.group(1)
        return ""

    def capture_logcat(self, lines: int = 200) -> str:
        """采集最近 N 行 logcat 文本。"""
        self._require_connected()
        try:
            res = self.adb.run(
                "-s", self.info.serial, "logcat", "-d", "-t", str(max(10, int(lines))),
                timeout=15,
            )
            return res.stdout
        except DeviceError as exc:
            log.warning("采集 logcat 失败", ctx={"error": str(exc)[:150]})
            return ""

    # ---------- 录屏 ----------

    _RECORD_REMOTE = "/sdcard/apptest_record.mp4"

    def start_recording(self, limit_s: int = 180, bitrate: str = "4M") -> None:
        self._require_connected()
        if self._record_proc is not None:
            return
        limit = max(5, min(int(limit_s), 180))
        try:
            self.adb.run(
                "-s", self.info.serial, "shell", "rm", "-f", self._RECORD_REMOTE, timeout=15
            )
        except DeviceError:
            pass
        cmd = [
            *self.adb.prefix(),
            "-s",
            self.info.serial,
            "shell",
            "screenrecord",
            "--bit-rate",
            bitrate,
            "--time-limit",
            str(limit),
            self._RECORD_REMOTE,
        ]
        self._record_proc = subprocess.Popen(
            cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
        )
        log.info("开始录屏", ctx={"limit_s": limit, "bitrate": bitrate})

    def stop_recording(self, save_path: str | Path) -> Path | None:
        target = Path(save_path)
        proc, self._record_proc = self._record_proc, None

        for killer in (("pkill", "-INT", "screenrecord"), ("killall", "-INT", "screenrecord")):
            try:
                self.adb.shell(self.info.serial, *killer, timeout=10)
            except DeviceError:
                continue

        if proc is not None:
            try:
                proc.wait(timeout=20)
            except subprocess.TimeoutExpired:
                proc.terminate()

        target.parent.mkdir(parents=True, exist_ok=True)
        try:
            try:
                self.adb.run(
                    "-s", self.info.serial, "pull", self._RECORD_REMOTE, str(target), timeout=180
                )
            except DeviceError as exc:
                log.warning("录屏拉取失败", ctx={"error": str(exc)[:200]})
                return None
        finally:
            try:
                self.adb.run(
                    "-s", self.info.serial, "shell", "rm", "-f", self._RECORD_REMOTE, timeout=15
                )
            except DeviceError:
                pass

        if not target.exists() or target.stat().st_size == 0:
            log.warning("录屏文件为空", ctx={"path": str(target)})
            return None
        log.info(
            "录屏已保存",
            ctx={"path": str(target), "size_kb": target.stat().st_size // 1024},
        )
        return target

    # ---------- 动作 ----------

    def tap(self, x: int, y: int) -> None:
        self._require_connected()
        self.adb.run(
            "-s",
            self.info.serial,
            "shell",
            "input",
            "tap",
            str(int(x)),
            str(int(y)),
            timeout=30,
        )

    def long_tap(self, x: int, y: int, duration: float = 1.0) -> None:
        self._require_connected()
        ms = max(int(duration * 1000), 100)
        self.adb.run(
            "-s",
            self.info.serial,
            "shell",
            "input",
            "swipe",
            str(int(x)),
            str(int(y)),
            str(int(x)),
            str(int(y)),
            str(ms),
            timeout=30,
        )

    def swipe(
        self,
        x1: int,
        y1: int,
        x2: int,
        y2: int,
        duration: float = 0.5,
    ) -> None:
        self._require_connected()
        ms = max(int(duration * 1000), 50)
        self.adb.run(
            "-s",
            self.info.serial,
            "shell",
            "input",
            "swipe",
            str(int(x1)),
            str(int(y1)),
            str(int(x2)),
            str(int(y2)),
            str(ms),
            timeout=30,
        )

    def input_text(self, text: str) -> None:
        self._require_connected()
        if text == "":
            return

        if _ASCII_PRINTABLE.match(text):
            try:
                self.adb.run(
                    "-s",
                    self.info.serial,
                    "shell",
                    "input",
                    "text",
                    _escape_input_text(text),
                    timeout=60,
                )
                return
            except DeviceError as exc:
                log.warning("adb input text 失败，转输入法", ctx={"error": str(exc)[:150]})

        self._input_by_ime(text)

    def _input_by_ime(self, text: str) -> None:
        errors: list[str] = []

        if self._ime_ready is not False:
            try:
                self._yosemite_input(text)
                self._ime_ready = True
                return
            except Exception as exc:
                errors.append(f"Yosemite: {str(exc)[:120]}")
                log.debug("Yosemite 输入失败", ctx={"error": str(exc)[:150]})
                self._ime_ready = False

        try:
            self._adbkeyboard_input(text)
            return
        except Exception as exc:
            errors.append(f"ADBKeyboard: {str(exc)[:120]}")

        raise DeviceError(
            "中文/特殊字符输入失败：本机缺少可用的设备端输入法",
            details={
                "attempts": errors,
                "how_to_fix": [
                    "方案1：先用 AirtestIDE 连一次设备 (会自动安装 Yosemite 输入法)，再回到本平台",
                    "方案2：adb install ADBKeyboard.apk，然后 "
                    "adb shell ime enable com.android.adbkeyboard/.AdbIME",
                    "方案3：测试数据改用纯英文/数字",
                ],
            },
        )

    _YOSEMITE_IME = "com.netease.nie.yosemite/.ime.ImeService"
    _YOSEMITE_PKG = "com.netease.nie.yosemite"

    def _current_ime(self) -> str:
        out = self.adb.run(
            "-s",
            self.info.serial,
            "shell",
            "settings",
            "get",
            "secure",
            "default_input_method",
            timeout=15,
        )
        return out.stdout.strip()

    def _yosemite_input(self, text: str) -> None:
        current = self._current_ime()
        if self._YOSEMITE_IME not in current:
            self.adb.shell(self.info.serial, "ime", "enable", self._YOSEMITE_IME, timeout=15)
            self.adb.shell(self.info.serial, "ime", "set", self._YOSEMITE_IME, timeout=15)
            current = self._current_ime()
            if self._YOSEMITE_PKG not in current:
                raise DeviceError(
                    "Yosemite 输入法未能激活 (ime set 可能被厂商拦截，需在手机上手动确认)",
                    details={"current_ime": current},
                )
        self._yosemite_handshake()
        log.info("Yosemite 文本广播", ctx={"ime": current, "text": text[:40]})
        out = self.adb.shell(
            self.info.serial,
            "am",
            "broadcast",
            "-a",
            "ADB_INPUT_TEXT",
            "--es",
            "msg",
            text,
            timeout=30,
        )
        log.debug("Yosemite 广播返回", ctx={"out": out.strip()[:200]})
        if "Broadcast completed" not in out:
            raise DeviceError(f"Yosemite 文本广播未生效: {out.strip()[:150]}")

    def _yosemite_handshake(self) -> None:
        import socket
        import urllib.request

        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            port = s.getsockname()[1]
        self.adb.run("-s", self.info.serial, "forward", f"tcp:{port}", "tcp:8181", timeout=15)
        try:
            deadline = time.time() + 8
            confirmed = False
            while time.time() < deadline:
                try:
                    with urllib.request.urlopen(
                        f"http://127.0.0.1:{port}/ime_onStartInput", timeout=2
                    ) as resp:
                        if b"ime_onStartInput=ok" in resp.read():
                            confirmed = True
                            break
                except Exception:
                    time.sleep(1.0)
            if not confirmed:
                log.warning("Yosemite ime_onStartInput 握手未确认，直接广播")
        finally:
            self.adb.run("-s", self.info.serial, "forward", "--remove", f"tcp:{port}", timeout=15)

    def _adbkeyboard_input(self, text: str) -> None:
        current = self._current_ime()
        if "adbkeyboard" not in current.lower():
            raise DeviceError(
                "ADBKeyboard 未安装或不是当前输入法",
                details={"current_ime": current},
            )
        b64 = base64.b64encode(text.encode("utf-8")).decode("ascii")
        out = self.adb.shell(
            self.info.serial, "am", "broadcast", "-a", "ADB_INPUT_B64", "--es", "msg", b64
        )
        if "Broadcast completed" not in out and "result=" not in out:
            raise DeviceError(f"ADBKeyboard 广播未生效: {out.strip()[:150]}")

    def keyevent(self, key: str | int) -> None:
        self._require_connected()
        code = KEYCODES.get(key.lower()) if isinstance(key, str) else key
        if code is None:
            raise DeviceError(f"未知按键: {key}", details={"supported": sorted(KEYCODES)})
        self.adb.run("-s", self.info.serial, "shell", "input", "keyevent", str(code), timeout=30)

    # ---------- 应用管理 ----------

    def list_packages(self) -> list[str]:
        self._require_connected()
        out = self.adb.shell(self.info.serial, "pm", "list", "packages")
        return sorted(
            line.split("package:", 1)[1].strip()
            for line in out.splitlines()
            if line.startswith("package:")
        )

    def install_app(self, apk_path: str | Path, *, reinstall: bool = True) -> None:
        self._require_connected()
        apk = Path(apk_path)
        if not apk.exists():
            raise DeviceError("APK 文件不存在", details={"apk": str(apk)})
        args = ["-s", self.info.serial, "install"]
        if reinstall:
            args.append("-r")
        args.append(str(apk))
        res = self.adb.run(*args, timeout=600)
        if not res.ok or "Success" not in res.stdout:
            raise DeviceError(
                "安装 APK 失败",
                details={"stderr": (res.stderr or res.stdout).strip()[:400]},
            )
        log.info("APK 安装成功", ctx={"apk": apk.name})

    def uninstall_app(self, package: str) -> None:
        self._require_connected()
        self.adb.run("-s", self.info.serial, "uninstall", package, timeout=180)

    def start_app(self, package: str, activity: str | None = None) -> None:
        self._require_connected()
        target = activity or self.adb.resolve_launch_activity(self.info.serial, package)
        args = ["-s", self.info.serial, "shell", "am", "start", "-W"]
        if target and "/" in target:
            args += ["-n", target]
        else:
            args += [
                "-a",
                "android.intent.action.MAIN",
                "-c",
                "android.intent.category.LAUNCHER",
                package,
            ]
        res = self.adb.run(*args, timeout=120)
        if "Error" in res.stdout or "Exception" in res.stdout:
            raise DeviceError(
                "启动 App 失败",
                details={"package": package, "output": res.stdout.strip()[:400]},
            )
        log.info("App 已启动", ctx={"package": package})

    def stop_app(self, package: str) -> None:
        self._require_connected()
        self.adb.run("-s", self.info.serial, "shell", "am", "force-stop", package, timeout=60)

    def clear_app_data(self, package: str) -> None:
        self._require_connected()
        res = self.adb.run("-s", self.info.serial, "shell", "pm", "clear", package, timeout=60)
        if not res.ok or "Success" not in res.stdout:
            raise DeviceError(
                "清理应用数据失败",
                details={"package": package, "output": (res.stdout or res.stderr).strip()[:300]},
            )
        log.info("App 数据已清理", ctx={"package": package})

    def open_deeplink(self, uri: str, package: str | None = None) -> None:
        self._require_connected()
        args = [
            "-s",
            self.info.serial,
            "shell",
            "am",
            "start",
            "-W",
            "-a",
            "android.intent.action.VIEW",
            "-d",
            uri,
        ]
        if package:
            args.append(package)
        res = self.adb.run(*args, timeout=60)
        if "Error" in res.stdout or "Exception" in res.stdout:
            raise DeviceError(
                "DeepLink 跳转失败",
                details={"uri": uri, "output": res.stdout.strip()[:300]},
            )
        log.info("DeepLink 已跳转", ctx={"uri": uri, "package": package})


# 兼容旧名字
AndroidAirtestDriver = AndroidDriver
