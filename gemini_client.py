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
        error_category: str = "",
        config_error: bool = False,
    ):
        self.status = status
        self.retryable = retryable
        self.safety_blocked = bool(safety_blocked)
        self.config_error = bool(config_error)
        if error_category:
            self.error_category = error_category
        elif self.safety_blocked:
            self.error_category = "safety"
        elif self.config_error:
            self.error_category = "config"
        else:
            self.error_category = ""
        if counts_for_circuit is not None:
            self.counts_for_circuit = bool(counts_for_circuit)
        elif self.safety_blocked or self.config_error:
            self.counts_for_circuit = False
        elif status is not None and 400 <= status < 500 and status != 429:
            self.counts_for_circuit = False
        else:
            self.counts_for_circuit = True
        super().__init__(message)


class GeminiConfigError(GeminiAPIError):
    """本地配置缺失或上游凭据失效，不应触发上游故障熔断。"""

    def __init__(
        self,
        message: str,
        *,
        log_detail: str = "",
        status: int | None = None,
        error_category: str = "config",
    ):
        self.log_detail = log_detail or message
        super().__init__(
            message,
            status=status,
            retryable=False,
            counts_for_circuit=False,
            safety_blocked=False,
            error_category=error_category,
            config_error=True,
        )


_SAFETY_ERROR_CODES = frozenset(
    {
        "content_policy_violation",
        "moderation_blocked",
        "safety_system",
        "content_filter",
        "datainspectionfailed",
        "data_inspection_failed",
        "prohibited_content",
        "safety_violation",
        "unsafe_content",
        "input_moderation_failed",
        "output_moderation_failed",
        "blocked_by_safety",
        "sensitive_content",
        "image_safety",
        "image_prohibited_content",
        "prompt_injection",
        "prompt_injection_detected",
        "guardrail_blocked",
        "guardrail_violation",
        "jailbreak_detected",
    }
)

_SAFETY_TEXT_PHRASES = (
    "content_policy_violation",
    "moderation_blocked",
    "safety_system",
    "content_filter",
    "datainspectionfailed",
    "data_inspection_failed",
    "prohibited_content",
    "flagged by moderation",
    "flagged for moderation",
    "input was flagged",
    "output was flagged",
    "content moderation",
    "rejected as a result of our safety",
    "blocked by our safety",
    "violates our usage policies",
    "violates our safety",
    "violates our content policy",
    "unsafe content",
    "inappropriate content",
    "explicit content",
    "safety policy",
    "moderation check failed",
    "prompt injection patterns detected",
    "prompt injection detected",
    "prompt injection",
    "blocked by guardrail",
    "blocked by guardrails",
    "guardrail violation",
    "jailbreak detected",
)

_AUTH_ERROR_CODES = frozenset(
    {
        "invalid_api_key",
        "authentication_error",
        "unauthenticated",
        "api_key_invalid",
        "api_key_expired",
        "invalid_authentication",
        "missing_api_key",
        "incorrect_api_key",
        "invalidapikey",
    }
)

_AUTH_TEXT_PHRASES = (
    "api key not valid",
    "invalid api key",
    "incorrect api key",
    "invalid authentication",
    "no auth credentials",
    "authentication failed",
    "expired api key",
    "api key expired",
)

_QUOTA_ERROR_CODES = frozenset(
    {
        "insufficient_quota",
        "insufficient_balance",
        "billing_hard_limit_reached",
        "billing_not_active",
        "billing_disabled",
        "arrearage",
        "payment_required",
    }
)

_QUOTA_TEXT_PHRASES = (
    "insufficient credits",
    "insufficient quota",
    "insufficient balance",
    "exceeded your current quota",
    "key limit exceeded",
    "credit limit",
    "out of credits",
    "billing hard limit",
    "check your plan and billing",
    "余额不足",
    "欠费",
)

_PERMISSION_ERROR_CODES = frozenset(
    {
        "permission_denied",
        "forbidden",
        "access_denied",
        "region_not_supported",
        "unsupported_country_region_territory",
    }
)

_PERMISSION_TEXT_PHRASES = (
    "user location is not supported",
    "does not have access to this model",
    "permission denied",
    "not have permission",
)

_PARAM_INCOMPAT_FIELDS = frozenset(
    {"response_format", "reasoning_effort", "reasoning", "output_format", "frame_count"}
)

_PARAM_INCOMPAT_PHRASES = (
    "response_format",
    "json_object",
    "reasoning_effort",
    "unknown parameter",
    "unrecognized request argument",
    "unsupported parameter",
    "unsupported value",
    "extra_forbidden",
    "bad param",
    "invalid parameter",
    "additional properties are not allowed",
    "json mode is not supported",
)


def _looks_like_param_incompatible_text(text: str) -> bool:
    low = (text or "").lower()
    if any(k in low for k in _SAFETY_TEXT_PHRASES):
        return False
    if any(k in low for k in _AUTH_TEXT_PHRASES):
        return False
    if any(k in low for k in _QUOTA_TEXT_PHRASES):
        return False
    if any(k in low for k in _PERMISSION_TEXT_PHRASES):
        return False
    return any(k in low for k in _PARAM_INCOMPAT_PHRASES)


def _has_guardrail_safety_block(parsed: dict[str, Any] | None, metadata: dict[str, Any]) -> bool:
    """识别 OpenRouter 等返回的结构化 guardrail/safety 拦截结果，排除预算/地区/白名单等非安全护栏。"""
    block_actions = frozenset({"block", "blocked", "reject", "rejected", "deny", "denied"})
    guardrail_types = frozenset({"guardrail", "guardrails", "moderation", "safety", "prompt_injection"})
    non_safety_terms = ("budget", "credit", "spend", "billing", "region", "location", "allowlist", "zdr")

    candidates: list[tuple[bool, dict[str, Any]]] = []
    containers: list[dict[str, Any]] = []
    if isinstance(metadata, dict):
        containers.append(metadata)
    if isinstance(parsed, dict):
        or_meta = parsed.get("openrouter_metadata")
        if isinstance(or_meta, dict):
            containers.append(or_meta)

    for container in containers:
        pipeline = container.get("pipeline")
        if isinstance(pipeline, list):
            for item in pipeline:
                if isinstance(item, dict):
                    candidates.append((False, item))
        for key in ("guardrail", "guardrails"):
            val = container.get(key)
            if isinstance(val, dict):
                candidates.append((True, val))
            elif isinstance(val, list):
                for item in val:
                    if isinstance(item, dict):
                        candidates.append((True, item))

    for from_guardrail_key, item in candidates:
        item_type = str(item.get("type") or "").strip().lower()
        if not from_guardrail_key and item_type not in guardrail_types:
            continue
        action = str(item.get("action") or item.get("decision") or item.get("status") or "").strip().lower()
        is_blocked = action in block_actions or (item.get("blocked") is True)
        if not is_blocked:
            continue
        desc = " ".join(
            str(item.get(k) or "") for k in ("name", "rule", "reason", "category", "type")
        ).lower()
        if any(term in desc for term in non_safety_terms):
            continue
        return True
    return False


def classify_http_error(
    status: int,
    raw_body: str,
    *,
    provider_hint: str = "",
) -> dict[str, Any]:
    """对照官方响应结构精确区分 safety / auth / quota / permission / param_incompatible / transient / upstream。"""
    raw = str(raw_body or "")
    parsed: dict[str, Any] | None = None
    try:
        obj = json.loads(raw)
        if isinstance(obj, dict):
            parsed = obj
    except (json.JSONDecodeError, ValueError):
        parsed = None

    err_obj: dict[str, Any] = {}
    if parsed is not None:
        raw_err = parsed.get("error")
        if isinstance(raw_err, dict):
            err_obj = raw_err
        else:
            err_obj = parsed

    err_code = str(err_obj.get("code") or "").strip().lower()
    err_type = str(err_obj.get("type") or "").strip().lower()
    err_status = str(err_obj.get("status") or "").strip().lower()
    err_param = str(err_obj.get("param") or "").strip().lower()
    err_msg = str(err_obj.get("message") or "").strip()
    meta_raw = err_obj.get("metadata")
    metadata = meta_raw if isinstance(meta_raw, dict) else {}
    meta_raw_text = str(metadata.get("raw") or "")
    meta_reasons = metadata.get("reasons")
    meta_reasons_list = [str(x).strip() for x in meta_reasons if str(x).strip()] if isinstance(meta_reasons, list) else []
    meta_patterns = metadata.get("patterns")
    meta_patterns_list = [str(x).strip() for x in meta_patterns if str(x).strip()] if isinstance(meta_patterns, list) else []
    detail_reasons: set[str] = set()
    details = err_obj.get("details")
    if isinstance(details, list):
        for item in details:
            if isinstance(item, dict) and item.get("reason"):
                detail_reasons.add(str(item.get("reason")).strip().lower())

    code_tokens = {tok for tok in (err_code, err_type, err_status) if tok} | detail_reasons
    if parsed is not None:
        combined_text = " ".join(
            [
                err_code,
                err_type,
                err_status,
                err_msg,
                meta_raw_text,
                " ".join(meta_reasons_list),
                " ".join(meta_patterns_list),
                " ".join(detail_reasons),
            ]
        ).lower()
    else:
        combined_text = raw[:1500].lower()

    # 1. 内容安全拦截（优先判定，避免被 403 / 400 笼统吞掉）
    meta_flagged_input = bool(metadata.get("flagged_input"))
    meta_reasons_safety = bool(meta_reasons_list) and (
        status == 403 or any(k in combined_text for k in ("moderation", "flagged", "safety", "policy"))
    )
    meta_patterns_safety = bool(meta_patterns_list) and (
        (
            status == 403
            and not any(k in combined_text for k in _PERMISSION_TEXT_PHRASES)
            and not any(k in combined_text for k in _QUOTA_TEXT_PHRASES)
        )
        or any(
            k in combined_text
            for k in ("blocked", "injection", "guardrail", "moderation", "flagged", "safety", "policy", "detected")
        )
    )
    guardrail_safety_block = _has_guardrail_safety_block(parsed, metadata)
    if (
        meta_flagged_input
        or meta_reasons_safety
        or meta_patterns_safety
        or guardrail_safety_block
        or bool(code_tokens & _SAFETY_ERROR_CODES)
        or any(k in combined_text for k in _SAFETY_TEXT_PHRASES)
    ):
        return {
            "category": "safety",
            "safety_blocked": True,
            "retryable": False,
            "counts_for_circuit": False,
            "config_error": False,
        }

    # 2. 凭据失效（401 或明确 API Key 错误）
    if (
        status == 401
        or bool(code_tokens & _AUTH_ERROR_CODES)
        or any(k in combined_text for k in _AUTH_TEXT_PHRASES)
    ):
        return {
            "category": "auth",
            "safety_blocked": False,
            "retryable": False,
            "counts_for_circuit": False,
            "config_error": True,
        }

    # 3. 额度/余额不足（402 或 429/400/403 明确 quota/billing 码）
    if (
        status == 402
        or bool(code_tokens & _QUOTA_ERROR_CODES)
        or any(k in combined_text for k in _QUOTA_TEXT_PHRASES)
    ):
        return {
            "category": "quota",
            "safety_blocked": False,
            "retryable": False,
            "counts_for_circuit": False,
            "config_error": False,
        }

    # 4. 权限不足 / 地区受限（未命中安全/认证/额度的 403 等）
    if (
        status == 403
        or bool(code_tokens & _PERMISSION_ERROR_CODES)
        or any(k in combined_text for k in _PERMISSION_TEXT_PHRASES)
    ):
        return {
            "category": "permission",
            "safety_blocked": False,
            "retryable": False,
            "counts_for_circuit": False,
            "config_error": False,
        }

    # 5. 参数不兼容（仅在 400/422 且命中参数字段/描述时允许降级兼容参数）
    if status in (400, 422) and (
        err_param in _PARAM_INCOMPAT_FIELDS or _looks_like_param_incompatible_text(combined_text)
    ):
        return {
            "category": "param_incompatible",
            "safety_blocked": False,
            "retryable": False,
            "counts_for_circuit": False,
            "config_error": False,
        }

    # 6. 临时网络 / 限流 / 上游 5xx
    if status in RETRYABLE_STATUS:
        return {
            "category": "transient",
            "safety_blocked": False,
            "retryable": True,
            "counts_for_circuit": True,
            "config_error": False,
        }

    return {
        "category": "upstream",
        "safety_blocked": False,
        "retryable": False,
        "counts_for_circuit": False,
        "config_error": False,
    }


def build_http_api_error(
    status: int,
    raw_body: str,
    *,
    secret: str = "",
    prefix: str = "",
    provider_hint: str = "",
) -> GeminiAPIError:
    info = classify_http_error(status, raw_body, provider_hint=provider_hint)
    err_detail = _redact(str(raw_body or "")[:400], secret)
    head = prefix or f"HTTP {status}"
    category = str(info["category"])
    if category == "auth":
        return GeminiConfigError(
            f"上游 API 凭据失效或未通过认证（HTTP {status}），请检查插件中的 API Key 配置。",
            log_detail=f"{head}: {err_detail}",
            status=status,
            error_category="auth",
        )
    return GeminiAPIError(
        f"{head}: {err_detail}",
        status=status,
        retryable=bool(info["retryable"]),
        counts_for_circuit=bool(info["counts_for_circuit"]),
        safety_blocked=bool(info["safety_blocked"]),
        error_category=category,
        config_error=bool(info["config_error"]),
    )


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
    edit_state: dict[str, Any] | list[dict[str, Any]] | None = None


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
                            cls_info = classify_http_error(resp.status, raw, provider_hint="gemini")
                            if not cls_info["retryable"]:
                                raise build_http_api_error(
                                    resp.status,
                                    raw,
                                    secret=self.config.api_key,
                                    prefix=f"Gemini HTTP {resp.status}",
                                    provider_hint="gemini",
                                )
                            err_msg = _redact(raw[:300], self.config.api_key)
                            last_err = GeminiAPIError(
                                f"Gemini HTTP {resp.status}: {err_msg}",
                                status=resp.status,
                                retryable=True,
                                error_category="transient",
                            )
                            if attempt + 1 < max_attempts:
                                await asyncio.sleep(delay)
                                delay *= 2
                                continue
                            raise last_err
                        if resp.status >= 400:
                            raise build_http_api_error(
                                resp.status,
                                raw,
                                secret=self.config.api_key,
                                prefix=f"Gemini HTTP {resp.status}",
                                provider_hint="gemini",
                            )
                        return json.loads(raw)
                except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
                    last_err = GeminiAPIError(
                        f"Gemini 网络或超时错误: {type(exc).__name__}: {_redact(str(exc)[:200], self.config.api_key)}",
                        retryable=True,
                        error_category="transient",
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
                    error_category="safety" if is_safety else "upstream",
                )

            finish = candidates[0].get("finishReason")
            prompt_block = (resp.get("promptFeedback") or {}).get("blockReason")
            if str(finish or "").strip().upper() in _GEMINI_SAFETY_FINISH_REASONS or bool(prompt_block):
                raise GeminiAPIError(
                    f"模型因内容安全拒绝输出（finishReason={finish or prompt_block}）",
                    retryable=False,
                    counts_for_circuit=False,
                    safety_blocked=True,
                    error_category="safety",
                )
            cand_parts = (candidates[0].get("content") or {}).get("parts") or []
            text_chunks = [
                p.get("text", "")
                for p in cand_parts
                if isinstance(p, dict) and not p.get("thought") and isinstance(p.get("text"), str)
            ]
            raw_text = "\n".join(text_chunks).strip()
            if not raw_text:
                last_err = GeminiAPIError(
                    f"模型返回空文本（finishReason={finish}）",
                    retryable=True,
                    error_category="transient",
                )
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
        before_submit: Any | None = None,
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
        if before_submit is not None:
            await before_submit()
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
                error_category="safety" if is_safety else "upstream",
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
            error_category="safety" if is_safety else "upstream",
        )
