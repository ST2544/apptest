"""OpenAI 兼容的大模型客户端（纯标准库实现，零新增依赖）。

适配任何提供 /chat/completions 的服务：DashScope(compatible-mode)、DeepSeek、
OpenAI、内部私有化部署等，只需在 .env 里配 base_url / api_key / model。
"""

from __future__ import annotations

import base64
import json
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

from ..core.config import LLMSettings
from ..core.errors import LLMError, LLMNotConfiguredError, LLMResponseError
from ..core.logging_setup import get_logger

log = get_logger("agent.client")


def extract_json(text: str) -> dict[str, Any]:
    """从模型输出中抠出 JSON 对象（兼容 ``` 围栏与前后废话）。"""
    s = (text or "").strip()
    if s.startswith("```"):
        s = s.strip("`").strip()
        nl = s.find("\n")
        if nl != -1 and not s[:nl].strip().startswith("{"):
            s = s[nl + 1 :]

    try:
        data = json.loads(s)
        if isinstance(data, dict):
            return data
    except Exception:
        pass

    start = s.find("{")
    while start != -1:
        depth = 0
        for i in range(start, len(s)):
            ch = s[i]
            if ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0:
                    try:
                        data = json.loads(s[start : i + 1])
                    except Exception:
                        break
                    if isinstance(data, dict):
                        return data
                    break
        start = s.find("{", start + 1)

    raise LLMResponseError("模型输出不是合法 JSON", raw=text)


class LLMClient:
    def __init__(self, settings: LLMSettings) -> None:
        if not settings.configured:
            raise LLMNotConfiguredError(settings.missing)
        self.s = settings

    # ---------- 文本 ----------

    def chat(
        self,
        messages: list[dict[str, Any]],
        *,
        model: str | None = None,
        json_mode: bool = False,
        timeout: int | None = None,
    ) -> str:
        payload: dict[str, Any] = {
            "model": model or self.s.model,
            "messages": messages,
            "temperature": self.s.temperature,
            "max_tokens": self.s.max_tokens,
        }
        if json_mode:
            payload["response_format"] = {"type": "json_object"}
        return self._post(payload, timeout=timeout or self.s.timeout)

    # ---------- 视觉 ----------

    # 发给 VL 的图片短边上限：本地小模型内部会重采样，全分辨率 PNG 又大又丢细节，
    # 先自己缩到友好尺寸再传，既省带宽又让模型看得更清楚。
    _VL_MAX_SHORT_EDGE = 768
    _VL_JPEG_QUALITY = 85

    def _prepare_image(self, image: Path) -> tuple[str, str]:
        """把截图预处理成 data URL：短边缩到 768、转 JPEG。

        返回 (mime, base64)。cv2 不可用或读取失败时，退回原始 PNG 直传，
        保证功能不中断。坐标仍由 detector 按原图尺寸换算，缩放只影响观感。
        """
        raw = image.read_bytes()
        try:
            import cv2
            import numpy as np

            arr = np.frombuffer(raw, dtype=np.uint8)
            img = cv2.imdecode(arr, cv2.IMREAD_COLOR)
            if img is None:
                raise ValueError("imdecode 失败")
            h, w = img.shape[:2]
            short = min(w, h)
            if short > self._VL_MAX_SHORT_EDGE:
                scale = self._VL_MAX_SHORT_EDGE / short
                img = cv2.resize(
                    img,
                    (max(1, int(round(w * scale))), max(1, int(round(h * scale)))),
                    interpolation=cv2.INTER_AREA,
                )
            ok, buf = cv2.imencode(".jpg", img, [cv2.IMWRITE_JPEG_QUALITY, self._VL_JPEG_QUALITY])
            if not ok:
                raise ValueError("imencode 失败")
            return "image/jpeg", base64.b64encode(buf.tobytes()).decode("ascii")
        except Exception as exc:
            log.debug("图片预处理失败，退回原始 PNG 直传", ctx={"error": str(exc)[:150]})
            return "image/png", base64.b64encode(raw).decode("ascii")

    def vision(
        self,
        prompt: str,
        image: Path,
        *,
        model: str | None = None,
        json_mode: bool = True,
        timeout: int | None = None,
    ) -> str:
        img = Path(image)
        if not img.exists():
            raise LLMError(f"截图不存在：{img}")
        mime, b64 = self._prepare_image(img)
        messages = [
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": prompt},
                    {
                        "type": "image_url",
                        "image_url": {"url": f"data:{mime};base64,{b64}"},
                    },
                ],
            }
        ]
        return self.chat(
            messages,
            model=model or self.s.vision_model or self.s.model,
            json_mode=json_mode,
            timeout=timeout,
        )

    # ---------- HTTP ----------

    def _post(self, payload: dict[str, Any], *, timeout: int) -> str:
        url = self.s.base_url.rstrip("/") + "/chat/completions"
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers = {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {self.s.api_key}",
        }
        last_err: Exception | None = None
        for attempt in range(2):
            t0 = time.perf_counter()
            req = urllib.request.Request(url, data=body, headers=headers, method="POST")
            try:
                with urllib.request.urlopen(req, timeout=timeout) as resp:
                    raw = resp.read().decode("utf-8", "replace")
                elapsed = int((time.perf_counter() - t0) * 1000)
                data = json.loads(raw)
                content = (
                    data.get("choices", [{}])[0].get("message", {}).get("content", "")
                )
                if not isinstance(content, str) or not content.strip():
                    raise LLMResponseError("模型返回内容为空", raw=raw)
                log.debug(
                    "LLM 调用完成",
                    ctx={
                        "model": payload.get("model"),
                        "elapsed_ms": elapsed,
                        "chars": len(content),
                    },
                )
                return content
            except urllib.error.HTTPError as exc:
                detail = exc.read().decode("utf-8", "replace")[:400]
                last_err = LLMError(
                    f"模型接口返回 HTTP {exc.code}",
                    details={"url": url, "detail": detail},
                )
                # 4xx（除 429）重试无意义
                if exc.code != 429 and exc.code < 500:
                    raise last_err from exc
            except LLMResponseError:
                raise
            except Exception as exc:
                last_err = LLMError(
                    f"模型调用失败：{type(exc).__name__}: {exc}",
                    details={"url": url, "model": payload.get("model")},
                )
            if attempt == 0:
                log.warning("模型调用失败，1 秒后重试", ctx={"error": str(last_err)[:200]})
                time.sleep(1.0)
        raise last_err or LLMError("模型调用失败")
