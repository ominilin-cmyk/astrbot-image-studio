"""Gemini 官方 API 异步客户端。

密钥优先级：插件配置 api_key > 环境变量 GEMINI_API_KEY > 可选 env_file_path 文件。
默认不包含任何硬编码密钥或本机路径；支持多模态结构化 JSON 输出与图像生成/编辑。
"""

from __future__ import annotations

import asyncio
import base64
import io
import json
import os
import re
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import aiohttp
from PIL import Image

Image.MAX_IMAGE_PIXELS = 40_000_000

DEFAULT_API_BASE = "https://generativelanguage.googleapis.com"
DEFAULT_VLM_MODEL = "gemini-4-neon"
DEFAULT_VLM_THINKING_LEVEL = "medium"
DEFAULT_IMAGE_MODEL = "gemini-nano-banana-2.1"

RETRYABLE_STATUS = {429, 500, 502, 503, 504}
VALID_THINKING_LEVELS = {"low", "medium", "high"}
THINKING_MODEL_TAGS = ("gemini-2.5", "gemini-3", "gemini-4", "3.8", "thinking")


def _is_official_gemini_base(api_base: str) -> bool:
    parts = urlsplit((api_base or "").strip())
    if parts.scheme.lower() != "https" or parts.username or parts.password:
        return False
    host = (parts.hostname or "").rstrip(".").lower()
    port = parts.port or 443
    return host == "generativelanguage.googleapis.com" and port == 443


def _safe_host_for_log(url: str) -> str:
    parts = urlsplit((url or "").strip())
    host = (parts.hostname or "").rstrip(".").lower()
    if not host:
        return "<invalid-url>"
    try:
        port = parts.port
    except ValueError:
        return "<invalid-url>"
    return f"{host}:{port}" if port else host


_GEMINI_SAFETY_FINISH_REASONS = frozenset(
    {
        "SAFETY",
        "PROHIBITED_CONTENT",
        "RECITATION",
        "BLOCKLIST",
        "SPII",
        "IMAGE_SAFETY",
        "IMAGE_PROHIBITED_CONTENT",
    }
)


class GeminiAPIError(RuntimeError):
    def __init__(
        self,
        message: str,
        *,
        status: int | None = None,
        retryable: bool = False,
        counts_for_circuit: bool | None = None,
        safety_blocked: bool = False,
    ):
        self.status = status
        self.retryable = retryable
        self.safety_blocked = bool(safety_blocked)
        if counts_for_circuit is not None:
            self.counts_for_circuit = bool(counts_for_circuit)
        elif self.safety_blocked:
            self.counts_for_circuit = False
        elif status is not None and 400 <= status < 500 and status != 429:
            self.counts_for_circuit = False
        else:
            self.counts_for_circuit = True
        super().__init__(message)


class GeminiConfigError(GeminiAPIError):
    """本地配置缺失（例如尚未填写 GEMINI_API_KEY），不应触发上游故障熔断。"""

    def __init__(self, message: str, *, log_detail: str = ""):
        self.log_detail = log_detail or message
        super().__init__(message)


@dataclass(slots=True)
class GeminiEnvConfig:
    api_key: str
    api_base: str = DEFAULT_API_BASE
    vlm_model: str = DEFAULT_VLM_MODEL
    vlm_thinking_level: str = DEFAULT_VLM_THINKING_LEVEL
    image_model: str = DEFAULT_IMAGE_MODEL


def load_gemini_env(
    env_path: Path | str | None = None,
    *,
    api_key_override: str = "",
    api_base_override: str = "",
    vlm_model_override: str = "",
    vlm_thinking_level_override: str = "",
    image_model_override: str = "",
) -> GeminiEnvConfig:
    parsed: dict[str, str] = {}
    candidate = Path(env_path).expanduser() if env_path and str(env_path).strip() else None
    if candidate is not None and candidate.is_file():
        for raw_line in candidate.read_text(encoding="utf-8-sig").splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            parsed[k.strip()] = v.strip().strip('"').strip("'")

    api_base_from_override = api_base_override.strip()
    api_base_from_env = os.environ.get("GEMINI_API_BASE", "").strip()
    api_base_from_file = parsed.get("GEMINI_API_BASE", "").strip()
    api_base = (
        api_base_from_override
        or api_base_from_env
        or api_base_from_file
        or DEFAULT_API_BASE
    ).rstrip("/")

    is_official = _is_official_gemini_base(api_base)
    if api_key_override.strip():
        api_key = api_key_override.strip()
    elif is_official:
        api_key = (
            os.environ.get("GEMINI_API_KEY", "").strip()
            or parsed.get("GEMINI_API_KEY", "").strip()
        )
    else:
        # 自定义网关禁止借用环境变量里的官方 GEMINI_API_KEY；
        # 仅当用户显式传入 api_key_override，或该自定义地址与密钥来自同一专属 env 文件时才允许。
        file_pair_bound = (
            bool(api_base_from_file)
            and not api_base_from_override
            and not api_base_from_env
            and bool(parsed.get("GEMINI_API_KEY", "").strip())
        )
        api_key = parsed.get("GEMINI_API_KEY", "").strip() if file_pair_bound else ""

    if not api_key:
        if not is_official:
            host = _safe_host_for_log(api_base)
            raise GeminiConfigError(
                "检测到自定义 Gemini 网关（api_base）：出于安全考虑，禁止自动复用环境变量或默认厂商密钥，请为其单独填写 api_key。",
                log_detail=f"自定义 Gemini 网关（{host}）缺少独立密钥，已拒绝自动复用环境变量或默认厂商密钥。",
            )
        raise GeminiConfigError(
            "尚未配置 GEMINI_API_KEY：请在 AstrBot 插件设置填写 api_key，或配置环境变量 GEMINI_API_KEY。"
        )

    raw_thinking = (
        vlm_thinking_level_override.strip()
        or os.environ.get("GEMINI_DEFAULT_VLM_THINKING_LEVEL", "").strip()
        or parsed.get("GEMINI_DEFAULT_VLM_THINKING_LEVEL", "").strip()
        or DEFAULT_VLM_THINKING_LEVEL
    ).lower()

    return GeminiEnvConfig(
        api_key=api_key,
        api_base=api_base,
        vlm_model=(
            vlm_model_override.strip()
            or os.environ.get("GEMINI_DEFAULT_VLM_MODEL", "").strip()
            or parsed.get("GEMINI_DEFAULT_VLM_MODEL", "").strip()
            or DEFAULT_VLM_MODEL
        ),
        vlm_thinking_level=raw_thinking,
        image_model=(
            image_model_override.strip()
            or os.environ.get("GEMINI_DEFAULT_IMAGE_MODEL", "").strip()
            or parsed.get("GEMINI_DEFAULT_IMAGE_MODEL", "").strip()
            or DEFAULT_IMAGE_MODEL
        ),
    )


def _redact(text: str, key: str) -> str:
    if not key:
        return text
    return text.replace(key, "***")


def _extract_json_object(raw_text: str) -> dict[str, Any]:
    text = (raw_text or "").strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*", "", text, flags=re.IGNORECASE)
        text = re.sub(r"\s*```$", "", text)
    try:
        obj = json.loads(text)
        if isinstance(obj, dict):
            return obj
    except json.JSONDecodeError:
        pass
    start = text.find("{")
    end = text.rfind("}")
    if start != -1 and end > start:
        try:
            obj = json.loads(text[start : end + 1])
            if isinstance(obj, dict):
                return obj
        except json.JSONDecodeError:
            pass
    raise GeminiAPIError(f"模型未返回有效 JSON 对象：{text[:180]}", retryable=True)


def _encode_image_part(image_path: Path | str, *, max_side: int = 1536) -> dict[str, Any]:
    """读取并规范化图片为 inlineData，自动剥离 EXIF 并控制发送体积。"""
    path = Path(image_path)
    with Image.open(path) as img:
        if img.mode not in ("RGB", "RGBA"):
            img = img.convert("RGB")
        if max(img.size) > max_side:
            img = img.copy()
            img.thumbnail((max_side, max_side), Image.Resampling.LANCZOS)
        buf = io.BytesIO()
        if img.mode == "RGBA":
            img.save(buf, format="PNG", optimize=True)
            mime = "image/png"
        else:
            img.save(buf, format="JPEG", quality=92, optimize=True)
            mime = "image/jpeg"
        b64 = base64.b64encode(buf.getvalue()).decode("ascii")
    return {"inlineData": {"mimeType": mime, "data": b64}}


@dataclass(slots=True)
class ImageGenResult:
    image_bytes: bytes
    mime_type: str
    elapsed_sec: float
    model: str
    usage: dict[str, Any]


@dataclass(slots=True)
class JsonGenResult:
    data: dict[str, Any]
    elapsed_sec: float
    model: str
    usage: dict[str, Any]


class GeminiClient:
    def __init__(
        self,
        config: GeminiEnvConfig,
        *,
        timeout_sec: float = 120.0,
        max_retries: int = 2,
        proxy: str | None = None,
    ):
        self.config = config
        self.timeout_sec = timeout_sec
        self.max_retries = max_retries
        self.proxy = proxy or None

    async def _post_generate_content(
        self,
        model: str,
        payload: dict[str, Any],
        *,
        timeout_sec: float | None = None,
        allow_retry: bool = True,
    ) -> dict[str, Any]:
        url = f"{self.config.api_base}/v1beta/models/{model}:generateContent"
        headers = {
            "Content-Type": "application/json",
            "x-goog-api-key": self.config.api_key,
        }
        effective_timeout = timeout_sec or self.timeout_sec
        delay = 1.5
        last_err: Exception | None = None
        max_attempts = (self.max_retries + 1) if allow_retry else 1

        timeout = aiohttp.ClientTimeout(total=effective_timeout)
        async with aiohttp.ClientSession(timeout=timeout, trust_env=True) as session:
            for attempt in range(max_attempts):
                try:
                    async with session.post(
                        url,
                        headers=headers,
                        json=payload,
                        proxy=self.proxy,
                        allow_redirects=False,
                    ) as resp:
                        raw = await resp.text()
                        if 300 <= resp.status < 400:
                            raise GeminiAPIError(
                                f"Gemini HTTP {resp.status}: 拒绝跟随携带密钥的重定向响应",
                                status=resp.status,
                                retryable=False,
                            )
                        if resp.status in RETRYABLE_STATUS:
                            err_msg = _redact(raw[:300], self.config.api_key)
                            last_err = GeminiAPIError(
                                f"Gemini HTTP {resp.status}: {err_msg}",
                                status=resp.status,
                                retryable=True,
                            )
                            if attempt + 1 < max_attempts:
                                await asyncio.sleep(delay)
                                delay *= 2
                                continue
                            raise last_err
                        if resp.status >= 400:
                            err_msg = _redact(raw[:400], self.config.api_key)
                            raise GeminiAPIError(
                                f"Gemini HTTP {resp.status}: {err_msg}",
                                status=resp.status,
                                retryable=False,
                            )
                        return json.loads(raw)
                except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
                    last_err = GeminiAPIError(
                        f"Gemini 网络或超时错误: {type(exc).__name__}: {_redact(str(exc)[:200], self.config.api_key)}",
                        retryable=True,
                    )
                    if attempt + 1 < max_attempts:
                        await asyncio.sleep(delay)
                        delay *= 2
                        continue
                    raise last_err from exc
        raise last_err or GeminiAPIError("Gemini 调用失败")

    async def generate_json(
        self,
        *,
        system_prompt: str,
        user_prompt: str,
        images: list[Path | str] | None = None,
        model: str | None = None,
        temperature: float = 0.2,
        max_output_tokens: int = 8192,
        thinking_level: str | None = "auto",
        timeout_sec: float = 60.0,
        allow_retry: bool = True,
    ) -> JsonGenResult:
        target_model = model or self.config.vlm_model
        parts: list[dict[str, Any]] = []
        for img_path in images or []:
            parts.append(await asyncio.to_thread(_encode_image_part, img_path))
        parts.append({"text": user_prompt})

        cfg_thinking = (self.config.vlm_thinking_level or "").strip().lower()
        if cfg_thinking == "none":
            effective_thinking = None
        elif thinking_level == "auto":
            effective_thinking = cfg_thinking if cfg_thinking in VALID_THINKING_LEVELS else None
        else:
            lvl = (thinking_level or "").strip().lower()
            effective_thinking = lvl if lvl in VALID_THINKING_LEVELS else None

        lowered_model = target_model.lower()
        supports_thinking = bool(
            effective_thinking and any(tag in lowered_model for tag in THINKING_MODEL_TAGS)
        )

        # Gemini 思考模型的 maxOutputTokens 包含 thinkingTokens，必须为 medium/high 留足天花板
        if supports_thinking:
            floor = 8192 if effective_thinking in {"medium", "high"} else 4096
            effective_max_tokens = max(max_output_tokens, floor)
        else:
            effective_max_tokens = max_output_tokens

        attempts: list[tuple[int, str | None]] = [
            (effective_max_tokens, effective_thinking if supports_thinking else None)
        ]
        if supports_thinking:
            attempts.append((max(effective_max_tokens, 16384), "low"))
        else:
            attempts.append((max(effective_max_tokens, 8192), None))
        if not allow_retry:
            attempts = attempts[:1]

        t0 = time.perf_counter()
        last_err: Exception | None = None
        for idx, (tok_limit, think_lvl) in enumerate(attempts):
            gen_cfg: dict[str, Any] = {
                "temperature": temperature,
                "maxOutputTokens": tok_limit,
                "responseMimeType": "application/json",
            }
            if think_lvl:
                gen_cfg["thinkingConfig"] = {"thinkingLevel": think_lvl}

            payload: dict[str, Any] = {
                "systemInstruction": {"parts": [{"text": system_prompt}]},
                "contents": [{"role": "user", "parts": parts}],
                "generationConfig": gen_cfg,
            }
            if allow_retry:
                resp = await self._post_generate_content(target_model, payload, timeout_sec=timeout_sec)
            else:
                resp = await self._post_generate_content(
                    target_model, payload, timeout_sec=timeout_sec, allow_retry=False
                )

            candidates = resp.get("candidates") or []
            if not candidates:
                block_reason = (resp.get("promptFeedback") or {}).get("blockReason")
                is_safety = bool(block_reason)
                raise GeminiAPIError(
                    f"模型未返回候选结果（blockReason={block_reason}）",
                    retryable=False,
                    counts_for_circuit=False,
                    safety_blocked=is_safety,
                )

            finish = candidates[0].get("finishReason")
            cand_parts = (candidates[0].get("content") or {}).get("parts") or []
            text_chunks = [
                p.get("text", "")
                for p in cand_parts
                if isinstance(p, dict) and not p.get("thought") and isinstance(p.get("text"), str)
            ]
            raw_text = "\n".join(text_chunks).strip()
            if not raw_text:
                last_err = GeminiAPIError(f"模型返回空文本（finishReason={finish}）", retryable=True)
                if idx + 1 < len(attempts):
                    continue
                raise last_err
            try:
                data = _extract_json_object(raw_text)
                return JsonGenResult(
                    data=data,
                    elapsed_sec=round(time.perf_counter() - t0, 2),
                    model=target_model,
                    usage=resp.get("usageMetadata") or {},
                )
            except GeminiAPIError as exc:
                last_err = GeminiAPIError(f"{exc}（finishReason={finish}）", retryable=True)
                if idx + 1 < len(attempts):
                    continue
                raise last_err from exc
        raise last_err or GeminiAPIError("模型未能输出合法 JSON")

    async def generate_image(
        self,
        *,
        prompt: str,
        reference_images: list[Path | str] | None = None,
        aspect_ratio: str = "3:4",
        resolution: str = "1K",
        model: str | None = None,
        timeout_sec: float = 120.0,
    ) -> ImageGenResult:
        target_model = model or self.config.image_model
        parts: list[dict[str, Any]] = []
        for img_path in reference_images or []:
            parts.append(await asyncio.to_thread(_encode_image_part, img_path, max_side=2048))
        parts.append({"text": prompt})

        size_upper = resolution.upper() if resolution else "1K"
        if size_upper not in {"1K", "2K", "4K"}:
            size_upper = "1K"

        payload: dict[str, Any] = {
            "contents": [{"role": "user", "parts": parts}],
            "generationConfig": {
                "responseModalities": ["IMAGE"],
                "imageConfig": {
                    "aspectRatio": aspect_ratio or "3:4",
                    "imageSize": size_upper,
                },
            },
        }
        t0 = time.perf_counter()
        # 计费生图请求禁止超时/5xx 自动重试，避免重复扣费
        resp = await self._post_generate_content(
            target_model, payload, timeout_sec=timeout_sec, allow_retry=False
        )
        elapsed = round(time.perf_counter() - t0, 2)

        candidates = resp.get("candidates") or []
        if not candidates:
            block_reason = (resp.get("promptFeedback") or {}).get("blockReason")
            is_safety = bool(block_reason)
            raise GeminiAPIError(
                f"生图被拦截或无候选结果（blockReason={block_reason}）",
                retryable=False,
                counts_for_circuit=False,
                safety_blocked=is_safety,
            )

        cand_parts = (candidates[0].get("content") or {}).get("parts") or []
        for part in cand_parts:
            inline = part.get("inlineData") if isinstance(part, dict) else None
            if isinstance(inline, dict) and inline.get("data"):
                raw_bytes = base64.b64decode(inline["data"])
                mime = inline.get("mimeType") or "image/png"
                return ImageGenResult(
                    image_bytes=raw_bytes,
                    mime_type=mime,
                    elapsed_sec=elapsed,
                    model=target_model,
                    usage=resp.get("usageMetadata") or {},
                )

        finish = candidates[0].get("finishReason")
        text_fallback = " ".join(
            p.get("text", "") for p in cand_parts if isinstance(p, dict) and isinstance(p.get("text"), str)
        )[:200]
        is_safety = str(finish or "").upper() in _GEMINI_SAFETY_FINISH_REASONS
        raise GeminiAPIError(
            f"模型未返回图像数据（finishReason={finish}，reply={text_fallback}）",
            retryable=False,
            counts_for_circuit=False,
            safety_blocked=is_safety,
        )
