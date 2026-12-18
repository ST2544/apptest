"""集中配置：全部来自环境变量，启动时集中校验、快速失败。

原则：
- 代码中不出现任何真实密钥、真实设备序列号、真实域名。
- 所有配置项都有默认值；只有必须显式提供的才在启动时校验。
- 阶段 5 的 Web 后台、阶段 3 的调度器都复用这份 Settings。
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .errors import ConfigValidationError
from .logging_setup import get_logger

log = get_logger("core.config")

PROJECT_ROOT = Path(__file__).resolve().parents[2]


class _Env:
    """环境变量读取 + 类型转换 + 校验记录。"""

    def __init__(self, environ: dict[str, str] | None = None) -> None:
        self._env = environ if environ is not None else dict(os.environ)
        self.errors: list[str] = []

    def raw(self, key: str) -> str | None:
        v = self._env.get(key)
        return v if v not in (None, "") else None

    def get_str(self, key: str, default: str) -> str:
        return self.raw(key) or default

    def get_opt_str(self, key: str, default: str | None = None) -> str | None:
        return self.raw(key) or default

    def get_int(self, key: str, default: int) -> int:
        v = self.raw(key)
        if v is None:
            return default
        try:
            return int(v)
        except ValueError:
            self.errors.append(f"{key} 必须是整数，当前值：{v!r}")
            return default

    def get_float(self, key: str, default: float) -> float:
        v = self.raw(key)
        if v is None:
            return default
        try:
            return float(v)
        except ValueError:
            self.errors.append(f"{key} 必须是数字，当前值：{v!r}")
            return default

    def get_bool(self, key: str, default: bool) -> bool:
        v = self.raw(key)
        if v is None:
            return default
        low = v.strip().lower()
        if low in {"1", "true", "yes", "on"}:
            return True
        if low in {"0", "false", "no", "off"}:
            return False
        self.errors.append(f"{key} 必须是布尔值(1/0,true/false)，当前值：{v!r}")
        return default

    def get_path(self, key: str, default: Path) -> Path:
        v = self.raw(key)
        p = Path(v).expanduser() if v else default
        return p if p.is_absolute() else (PROJECT_ROOT / p).resolve()

    def get_list(self, key: str, default: list[str]) -> list[str]:
        v = self.raw(key)
        if v is None:
            return default
        return [i.strip() for i in v.split(",") if i.strip()]


@dataclass(slots=True)
class AndroidSettings:
    adb_path: str = "adb"
    adb_server_host: str = "127.0.0.1"
    adb_server_port: int = 5037
    default_serial: str | None = None
    connect_timeout: int = 30
    screenshot_timeout: int = 20
    # 是否在用例结束后自动执行 am force-stop
    stop_app_on_finish: bool = False


@dataclass(slots=True)
class VisionSettings:
    # 模板匹配默认阈值
    threshold: float = 0.80
    # 允许的阈值下限/上限
    min_threshold: float = 0.30
    max_threshold: float = 0.99
    # 多尺度缩放比例，用于适配不同分辨率
    scales: list[float] = field(default_factory=lambda: [1.0])
    # 转灰度匹配：更快，但彩色差异会被忽略
    grayscale: bool = False
    # 是否开启多尺度（关闭后只用 scales 第一个值）
    multi_scale: bool = True
    # 识别超时内轮询间隔（秒）
    poll_interval: float = 1.0
    # 是否保存识别失败时的调试图
    save_failure_debug_image: bool = True


@dataclass(slots=True)
class RuntimeSettings:
    base_dir: Path = PROJECT_ROOT
    runs_dir: Path = PROJECT_ROOT / "runs"
    elements_dir: Path = PROJECT_ROOT / "elements"
    cases_dir: Path = PROJECT_ROOT / "demos" / "cases"
    # 模型识别出的候选元素先落这里，人工审核通过后才进 elements/
    candidates_dir: Path = PROJECT_ROOT / "elements_candidates"
    log_level: str = "INFO"
    # 每个用例的整体超时（秒），0 表示不限制
    case_timeout: int = 600
    # 单步超时（秒）
    step_timeout: int = 60
    # 是否保留每一步截图
    keep_step_screenshots: bool = True
    # 历史 run 保留数量，超出自动清理（阶段 4 会改成对象存储 + 策略清理）
    keep_runs: int = 50
    # 无真机时使用的 mock 驱动，便于本地开发与 CI
    mock_driver: bool = False
    # 录屏（adb screenrecord），产物落在 runs/<run_id>/video.mp4
    record_video: bool = True
    video_bitrate: str = "4M"
    # screenrecord 单次最长 180 秒，超过会自动分段（当前仅在超时后提示）
    video_time_limit: int = 180
    # ---------- 页面静止检测（替代硬 sleep） ----------
    # 动作后是否等待页面静止（UI 树连续稳定）；无 u2 时自动降级为固定等待
    wait_idle_after_action: bool = True
    # 单次等待静止的最长秒数
    idle_timeout: float = 8.0
    # 判定静止所需连续稳定轮数
    idle_stable_rounds: int = 2
    # 轮询间隔（秒）
    idle_interval: float = 0.4
    # 无 u2 时的兜底固定等待（秒）
    idle_fallback_sleep: float = 0.8


@dataclass(slots=True)
class LLMSettings:
    """OpenAI 兼容的大模型配置（DashScope/DeepSeek/Qwen-VL 等均可）。"""

    base_url: str = ""
    api_key: str = ""
    # 文本模型：自然语言 → 操作序列
    model: str = ""
    # 视觉模型：截图 → 元素坐标（留空时回退到 model）
    vision_model: str = ""
    timeout: int = 90
    max_tokens: int = 2048
    temperature: float = 0.2

    @property
    def configured(self) -> bool:
        return not self.missing

    @property
    def missing(self) -> list[str]:
        out = []
        if not self.base_url:
            out.append("APPTEST_LLM_BASE_URL")
        if not self.api_key:
            out.append("APPTEST_LLM_API_KEY")
        if not self.model:
            out.append("APPTEST_LLM_MODEL")
        return out


@dataclass(slots=True)
class Settings:
    env: str = "dev"
    android: AndroidSettings = field(default_factory=AndroidSettings)
    vision: VisionSettings = field(default_factory=VisionSettings)
    runtime: RuntimeSettings = field(default_factory=RuntimeSettings)
    llm: LLMSettings = field(default_factory=LLMSettings)

    @classmethod
    def load(cls, environ: dict[str, str] | None = None, *, validate: bool = True) -> "Settings":
        e = _Env(environ)

        android = AndroidSettings(
            adb_path=e.get_str("APPTEST_ADB_PATH", "adb"),
            adb_server_host=e.get_str("APPTEST_ADB_HOST", "127.0.0.1"),
            adb_server_port=e.get_int("APPTEST_ADB_PORT", 5037),
            default_serial=e.get_opt_str("APPTEST_DEVICE_SERIAL"),
            connect_timeout=e.get_int("APPTEST_CONNECT_TIMEOUT", 30),
            screenshot_timeout=e.get_int("APPTEST_SCREENSHOT_TIMEOUT", 20),
            stop_app_on_finish=e.get_bool("APPTEST_STOP_APP_ON_FINISH", False),
        )

        threshold = e.get_float("APPTEST_MATCH_THRESHOLD", 0.80)
        # 默认开启多尺度：真机分辨率与截图设备不一致时，单尺度容易失配。
        # 如需关闭，在 .env 里显式设 APPTEST_MATCH_SCALES=1.0。
        scales_raw = e.get_list("APPTEST_MATCH_SCALES", ["0.9", "0.95", "1.0", "1.05", "1.1"])
        try:
            scales = [float(s) for s in scales_raw]
        except ValueError:
            e.errors.append(f"APPTEST_MATCH_SCALES 必须是逗号分隔的数字，当前值：{scales_raw}")
            scales = [1.0]

        vision = VisionSettings(
            threshold=threshold,
            min_threshold=e.get_float("APPTEST_MIN_THRESHOLD", 0.30),
            max_threshold=e.get_float("APPTEST_MAX_THRESHOLD", 0.99),
            scales=scales,
            grayscale=e.get_bool("APPTEST_MATCH_GRAYSCALE", False),
            multi_scale=e.get_bool("APPTEST_MULTI_SCALE", len(scales) > 1),
            poll_interval=e.get_float("APPTEST_POLL_INTERVAL", 1.0),
            save_failure_debug_image=e.get_bool("APPTEST_SAVE_DEBUG_IMAGE", True),
        )

        runtime = RuntimeSettings(
            base_dir=PROJECT_ROOT,
            runs_dir=e.get_path("APPTEST_RUNS_DIR", PROJECT_ROOT / "runs"),
            elements_dir=e.get_path("APPTEST_ELEMENTS_DIR", PROJECT_ROOT / "elements"),
            cases_dir=e.get_path("APPTEST_CASES_DIR", PROJECT_ROOT / "demos" / "cases"),
            candidates_dir=e.get_path(
                "APPTEST_CANDIDATES_DIR", PROJECT_ROOT / "elements_candidates"
            ),
            log_level=e.get_str("APPTEST_LOG_LEVEL", "INFO").upper(),
            case_timeout=e.get_int("APPTEST_CASE_TIMEOUT", 600),
            step_timeout=e.get_int("APPTEST_STEP_TIMEOUT", 60),
            keep_step_screenshots=e.get_bool("APPTEST_KEEP_STEP_SCREENSHOTS", True),
            keep_runs=e.get_int("APPTEST_KEEP_RUNS", 50),
            mock_driver=e.get_bool("APPTEST_MOCK_DRIVER", False),
            record_video=e.get_bool("APPTEST_RECORD_VIDEO", True),
            video_bitrate=e.get_str("APPTEST_VIDEO_BITRATE", "4M"),
            video_time_limit=e.get_int("APPTEST_VIDEO_TIME_LIMIT", 180),
            wait_idle_after_action=e.get_bool("APPTEST_WAIT_IDLE_AFTER_ACTION", True),
            idle_timeout=e.get_float("APPTEST_IDLE_TIMEOUT", 8.0),
            idle_stable_rounds=e.get_int("APPTEST_IDLE_STABLE_ROUNDS", 2),
            idle_interval=e.get_float("APPTEST_IDLE_INTERVAL", 0.4),
            idle_fallback_sleep=e.get_float("APPTEST_IDLE_FALLBACK_SLEEP", 0.8),
        )

        llm = LLMSettings(
            base_url=e.get_str("APPTEST_LLM_BASE_URL", ""),
            api_key=e.get_str("APPTEST_LLM_API_KEY", ""),
            model=e.get_str("APPTEST_LLM_MODEL", ""),
            vision_model=e.get_str("APPTEST_LLM_VISION_MODEL", ""),
            timeout=e.get_int("APPTEST_LLM_TIMEOUT", 90),
            max_tokens=e.get_int("APPTEST_LLM_MAX_TOKENS", 2048),
            temperature=e.get_float("APPTEST_LLM_TEMPERATURE", 0.2),
        )

        settings = cls(
            env=e.get_str("APPTEST_ENV", "dev"),
            android=android,
            vision=vision,
            runtime=runtime,
            llm=llm,
        )

        # ---------- 校验 ----------
        if not (vision.min_threshold <= vision.threshold <= vision.max_threshold):
            e.errors.append(
                "APPTEST_MATCH_THRESHOLD 必须落在 "
                f"[{vision.min_threshold}, {vision.max_threshold}] 之间，当前值：{vision.threshold}"
            )
        if not scales:
            e.errors.append("APPTEST_MATCH_SCALES 不能为空")
        if any(s <= 0 for s in scales):
            e.errors.append(f"APPTEST_MATCH_SCALES 每项必须大于 0，当前值：{scales}")
        if android.connect_timeout <= 0:
            e.errors.append("APPTEST_CONNECT_TIMEOUT 必须大于 0")
        if android.adb_server_port <= 0 or android.adb_server_port > 65535:
            e.errors.append(f"APPTEST_ADB_PORT 非法：{android.adb_server_port}")
        if runtime.step_timeout <= 0:
            e.errors.append("APPTEST_STEP_TIMEOUT 必须大于 0")
        if runtime.log_level not in {"DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"}:
            e.errors.append(f"APPTEST_LOG_LEVEL 非法：{runtime.log_level}")
        if not (5 <= runtime.video_time_limit <= 180):
            e.errors.append(
                f"APPTEST_VIDEO_TIME_LIMIT 必须在 [5, 180] 之间（screenrecord 限制），"
                f"当前值：{runtime.video_time_limit}"
            )
        if llm.timeout <= 0:
            e.errors.append("APPTEST_LLM_TIMEOUT 必须大于 0")
        if not (0 <= llm.temperature <= 2):
            e.errors.append(f"APPTEST_LLM_TEMPERATURE 必须在 [0, 2]，当前值：{llm.temperature}")

        if validate and e.errors:
            raise ConfigValidationError(
                "配置校验失败，共 %d 项问题" % len(e.errors),
                details={"problems": e.errors},
            )

        return settings

    @property
    def runs_dir(self) -> Path:
        return self.runtime.runs_dir

    def ensure_dirs(self) -> None:
        for p in (
            self.runtime.runs_dir,
            self.runtime.elements_dir,
            self.runtime.cases_dir,
            self.runtime.candidates_dir,
        ):
            p.mkdir(parents=True, exist_ok=True)


_settings: Settings | None = None


def get_settings(*, reload: bool = False) -> Settings:
    global _settings
    if _settings is None or reload:
        _settings = Settings.load()
    return _settings


def as_public_dict(s: Settings) -> dict[str, Any]:
    """给 /health、报告头部用的可公开配置快照（不含任何敏感信息）。"""
    return {
        "env": s.env,
        "android": {
            "adb_server": f"{s.android.adb_server_host}:{s.android.adb_server_port}",
            "connect_timeout": s.android.connect_timeout,
        },
        "vision": {
            "threshold": s.vision.threshold,
            "grayscale": s.vision.grayscale,
            "multi_scale": s.vision.multi_scale,
            "scales": s.vision.scales,
        },
        "runtime": {
            "mock_driver": s.runtime.mock_driver,
            "case_timeout": s.runtime.case_timeout,
            "step_timeout": s.runtime.step_timeout,
            "record_video": s.runtime.record_video,
            "wait_idle_after_action": s.runtime.wait_idle_after_action,
            "idle_timeout": s.runtime.idle_timeout,
            "idle_stable_rounds": s.runtime.idle_stable_rounds,
            "idle_interval": s.runtime.idle_interval,
            "idle_fallback_sleep": s.runtime.idle_fallback_sleep,
        },
        "llm": {
            "model": s.llm.model or "-",
            "vision_model": s.llm.vision_model or s.llm.model or "-",
            "configured": s.llm.configured,
        },
    }
