"""Android 真机驱动（adb 原生实现，中文输入用 Yosemite 输入法广播）。

为什么不再用 Airtest 的 Android 类做连接：
1. Airtest 内部维护自己的 adb 路径与 server 参数，容易和本机 adb 版本冲突，
   典型报错：`adb -s Android:///serial get-state` -> `error: unknown host service`；
2. 我们的截图/点击/滑动本质就是 `adb exec-out screencap -p` 与 `adb shell input`，
   直接调用更透明、错误信息更准确，也方便后续阶段 4 的录屏、阶段 3 的设备管理；
3. 中文输入同样走自己的 adb shell：直接对已激活的 Yosemite 输入法发
   ADB_INPUT_TEXT 广播（需设备安装 Yosemite.apk，AirtestIDE 连接一次即可装上），
   失败可降级到 ADBKeyboard，再失败给出明确指引。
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

# 设备端 shell 特殊字符，直接拼进 input text 会被解释
_SHELL_SPECIAL = set('()<>|;&*\\~^"\'`$#!{}[]')

# 纯 ASCII 可打印字符才走 adb input text
_ASCII_PRINTABLE = re.compile(r"^[\x20-\x7e]*$")


def _escape_input_text(text: str) -> str:
    """把文本转成 `adb shell input text` 可安全接收的形式。

    - 空格用 %s 代替（input text 不接受空格）
    - shell 特殊字符加反斜杠转义
    """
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

        # 用最直接的 get-state 校验连通性，报错信息就是 adb 原文，便于排查
        res = self.adb.run("-s", serial, "get-state")
        state = res.stdout.strip()
        if state != "device":
            stderr = res.stderr.strip()
            hint = "若为 unauthorized，请在手机上点「允许 USB 调试」"
            if "unknown host service" in stderr.lower():
                hint = (
                    "adb server 版本冲突（常见于同时装了 AirtestIDE/Android Studio 自带 adb）。"
                    "请执行：adb kill-server && adb start-server，"
                    "并确保 APPTEST_ADB_PATH 指向同一个 adb.exe"
                )
            raise DeviceConnectError(
                f"设备状态异常：{serial} -> {state or stderr[:200]}",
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

        # 首选 exec-out：二进制直接回传，不经设备文件系统，最快且无残留
        try:
            data = self.adb.run_binary(
                "-s", self.info.serial, "exec-out", "screencap", "-p",
                timeout=self._screenshot_timeout,
            )
            if data.startswith(b"\x89PNG"):
                p.write_bytes(data)
                return p
            log.debug("exec-out 截图返回非 PNG，降级为 pull 方式", ctx={"size": len(data)})
        except DeviceError as exc:
            log.debug("exec-out 截图失败，降级为 pull 方式", ctx={"error": str(exc)[:150]})

        # 降级：截图到设备再拉回（兼容少数老机型/权限受限设备）
        remote = "/sdcard/apptest_shot.png"
        try:
            self.adb.run(
                "-s", self.info.serial, "shell", "screencap", "-p", remote,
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

    # ---------- 录屏 ----------

    _RECORD_REMOTE = "/sdcard/apptest_record.mp4"

    def start_recording(self, limit_s: int = 180, bitrate: str = "4M") -> None:
        """启动设备端 screenrecord（后台常驻，stop_recording 时回收）。

        screenrecord 单次上限 180 秒，超出部分不会被录制，需分段（暂未实现）。
        """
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
            *self.adb.prefix(), "-s", self.info.serial, "shell", "screenrecord",
            "--bit-rate", bitrate, "--time-limit", str(limit), self._RECORD_REMOTE,
        ]
        self._record_proc = subprocess.Popen(
            cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
        )
        log.info("开始录屏", ctx={"limit_s": limit, "bitrate": bitrate})

    def stop_recording(self, save_path: str | Path) -> Path | None:
        target = Path(save_path)
        proc, self._record_proc = self._record_proc, None

        # screenrecord 必须收到 SIGINT 才会写完 mp4 的 moov 头，否则文件不可播放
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
            "-s", self.info.serial, "shell", "input", "tap", str(int(x)), str(int(y)),
            timeout=30,
        )

    def long_tap(self, x: int, y: int, duration: float = 1.0) -> None:
        self._require_connected()
        ms = max(int(duration * 1000), 100)
        # input swipe 起终点相同 = 长按
        self.adb.run(
            "-s", self.info.serial, "shell", "input", "swipe",
            str(int(x)), str(int(y)), str(int(x)), str(int(y)), str(ms),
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
            "-s", self.info.serial, "shell", "input", "swipe",
            str(int(x1)), str(int(y1)), str(int(x2)), str(int(y2)), str(ms),
            timeout=30,
        )

    def input_text(self, text: str) -> None:
        """输入文本。ASCII 走 adb input，含中文则用设备端输入法广播。"""
        self._require_connected()
        if text == "":
            return

        if _ASCII_PRINTABLE.match(text):
            try:
                self.adb.run(
                    "-s", self.info.serial, "shell", "input", "text",
                    _escape_input_text(text), timeout=60,
                )
                return
            except DeviceError as exc:
                log.warning("adb input text 失败，转输入法", ctx={"error": str(exc)[:150]})

        self._input_by_ime(text)

    def _input_by_ime(self, text: str) -> None:
        """通过设备端输入法广播输入（支持中文/emoji）。"""
        errors: list[str] = []

        # 方案 A：Yosemite 输入法（Airtest 生态，AirtestIDE 会自动装到设备）
        if self._ime_ready is not False:
            try:
                self._yosemite_input(text)
                self._ime_ready = True
                return
            except Exception as exc:
                errors.append(f"Yosemite: {str(exc)[:120]}")
                log.debug("Yosemite 输入失败", ctx={"error": str(exc)[:150]})
                self._ime_ready = False

        # 方案 B：ADBKeyboard（独立 apk，需 adb install 一次）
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
                    "方案1：先用 AirtestIDE 连一次设备（会自动安装 Yosemite 输入法），再回到本平台",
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
            "-s", self.info.serial,
            "shell", "settings", "get", "secure", "default_input_method",
            timeout=15,
        )
        return out.stdout.strip()

    def _yosemite_input(self, text: str) -> None:
        """Yosemite 输入法广播输入，全程用自己的 adb shell，不依赖 airtest。

        为什么不用 airtest：
        1. 其 ADB(server_addr=...) 与本机 adb server 兼容性差，典型报错
           "cannot start server on remote host / cannot connect to daemon"；
        2. YosemiteIme.text() 对 versionName（如 "1.1.0.430"）做 int() 会抛
           ValueError，广播根本发不出去。
        """
        current = self._current_ime()
        if self._YOSEMITE_IME not in current:
            self.adb.shell(
                self.info.serial, "ime", "enable", self._YOSEMITE_IME, timeout=15
            )
            self.adb.shell(
                self.info.serial, "ime", "set", self._YOSEMITE_IME, timeout=15
            )
            current = self._current_ime()
            if self._YOSEMITE_PKG not in current:
                raise DeviceError(
                    "Yosemite 输入法未能激活（ime set 可能被厂商拦截，需在手机上手动确认）",
                    details={"current_ime": current},
                )
        # 广播前先握手，确保 Yosemite 服务与输入框的 InputConnection 已建立，
        # 否则文本会被静默丢弃。
        self._yosemite_handshake()
        log.info("Yosemite 文本广播", ctx={"ime": current, "text": text[:40]})
        out = self.adb.shell(
            self.info.serial,
            "am", "broadcast", "-a", "ADB_INPUT_TEXT", "--es", "msg", text,
            timeout=30,
        )
        log.debug("Yosemite 广播返回", ctx={"out": out.strip()[:200]})
        if "Broadcast completed" not in out:
            raise DeviceError(f"Yosemite 文本广播未生效：{out.strip()[:150]}")

    def _yosemite_handshake(self) -> None:
        """等 Yosemite 输入法与当前输入框建立 InputConnection（ime_onStartInput）。"""
        import socket
        import urllib.request

        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            port = s.getsockname()[1]
        self.adb.run(
            "-s", self.info.serial, "forward", f"tcp:{port}", "tcp:8181", timeout=15
        )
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
                # 握手未确认时仍尝试广播：连接大概率已就绪，只是 HTTP 通道偶发不通
                log.warning("Yosemite ime_onStartInput 握手未确认，直接广播")
        finally:
            self.adb.run(
                "-s", self.info.serial, "forward", "--remove", f"tcp:{port}", timeout=15
            )

    def _adbkeyboard_input(self, text: str) -> None:
        current = self._current_ime()
        if "adbkeyboard" not in current.lower():
            # 无接收者的广播也返回 "Broadcast completed"，必须先校验输入法，
            # 否则会把失败当成功
            raise DeviceError(
                "ADBKeyboard 未安装或不是当前输入法",
                details={"current_ime": current},
            )
        b64 = base64.b64encode(text.encode("utf-8")).decode("ascii")
        out = self.adb.shell(
            self.info.serial, "am", "broadcast", "-a", "ADB_INPUT_B64", "--es", "msg", b64
        )
        if "Broadcast completed" not in out and "result=" not in out:
            raise DeviceError(f"ADBKeyboard 广播未生效：{out.strip()[:150]}")

    def keyevent(self, key: str | int) -> None:
        self._require_connected()
        code = KEYCODES.get(key.lower()) if isinstance(key, str) else key
        if code is None:
            raise DeviceError(f"未知按键：{key}", details={"supported": sorted(KEYCODES)})
        self.adb.run(
            "-s", self.info.serial, "shell", "input", "keyevent", str(code), timeout=30
        )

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
                "-a", "android.intent.action.MAIN",
                "-c", "android.intent.category.LAUNCHER", package,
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


# 兼容旧名字
AndroidAirtestDriver = AndroidDriver
