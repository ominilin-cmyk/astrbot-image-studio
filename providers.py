"""多厂商统一模型与生图协议适配层。

支持的大脑端（分类 / 角色特征提取 / 规划 / 盲转写 / 视觉质检）协议：
- gemini_native    : Google Gemini 官方原生 :generateContent（支持思考档位与截断重试）
- openai_compat    : 标准 OpenAI Chat Completions 视觉接口（兼容 OpenRouter、GPT、DeepSeek deepseek-flash、阿里百炼 Qwen-VL、中转站、Ollama 等；官方端点支持 reasoning_effort 透传）
- openai_responses : OpenAI Responses API（兼容官方 /v1/responses 与本地 Responses 订阅桥接；个人订阅桥接可能触发不可预测的严厉账户风控，打算使用者后果自负，详见 README 风险声明）

支持的画师端（文生图 / 带参考图精改）协议：
- gemini_native          : Gemini 原生生图/改图（如 gemini-nano-banana-2.1）
- openai_images          : OpenAI 标准 /images/generations 与 /images/edits（兼容 GPT Image 2.5/2.6/2 与兼容中转站）
- openrouter_images      : OpenRouter 统一图像接口 /api/v1/images（兼容 openai/gpt-image-2.5-sunburst、openai/gpt-image-2.6-sunburst/flare 文生图、改图与原生 GIF）
- dashscope_qwen         : 阿里百炼原生 multimodal-generation（兼容 qwen-image-2.0-pro / qwen-image-3.0-pro / qwen-image-edit 等）
- codex_subscription     : 本机已登录 ChatGPT 订阅的官方 OpenAI Codex CLI 只读受限沙箱生图（免 API Key；接入自动化机器人可能触发不可预测的严厉账户风控，打算使用者后果自负，详见 README 风险声明）
- openai_responses_image : OpenAI Responses API image_generation 工具（用于支持该工具的 Responses 端点）
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import io
import ipaddress
import json
import os
import re
import socket
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urljoin, urlsplit

import aiohttp
from PIL import Image

Image.MAX_IMAGE_PIXELS = 40_000_000

from .gemini_client import (
    DEFAULT_API_BASE as GEMINI_DEFAULT_API_BASE,
    DEFAULT_IMAGE_MODEL as GEMINI_DEFAULT_IMAGE_MODEL,
    DEFAULT_VLM_MODEL as GEMINI_DEFAULT_VLM_MODEL,
    DEFAULT_VLM_THINKING_LEVEL,
    GeminiAPIError,
    GeminiClient,
    GeminiConfigError,
    GeminiEnvConfig,
    ImageGenResult,
    JsonGenResult,
    RETRYABLE_STATUS,
    _extract_json_object,
    _looks_like_param_incompatible_text,
    _redact,
    build_http_api_error,
    classify_http_error,
)

ProviderAPIError = GeminiAPIError
ProviderConfigError = GeminiConfigError

_OPENAI_SAFETY_FINISH_REASONS = frozenset(
    {
        "content_filter",
        "safety",
        "prohibited_content",
        "recitation",
        "blocklist",
        "spii",
        "moderation",
        "sensitive",
        "image_safety",
        "image_prohibited_content",
    }
)
_TRUNCATED_FINISH_REASONS = frozenset({"length", "max_tokens", "max_output_tokens", "incomplete"})
_STRICT_FENCE_RE = re.compile(r"^```(?:json)?[ \t]*\r?\n([\s\S]*?)\r?\n?[ \t]*```$", re.IGNORECASE)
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


def _extract_strict_json_object(raw_text: str) -> dict[str, Any]:
    """严格解析顶层 JSON 对象：禁止子串截取，仅允许可选的一层完整代码围栏。"""
    text = (raw_text or "").strip()
    if not text:
        raise ProviderAPIError(
            "模型未返回有效 JSON 对象：空内容",
            retryable=False,
            counts_for_circuit=False,
            error_category="invalid_json_structure",
        )
    if text.startswith("```"):
        m = _STRICT_FENCE_RE.fullmatch(text)
        if not m:
            raise ProviderAPIError(
                "模型返回了未闭合或格式异常的代码围栏 JSON",
                retryable=False,
                counts_for_circuit=False,
                error_category="invalid_json_structure",
            )
        inner = m.group(1).strip()
        if "```" in inner:
            raise ProviderAPIError(
                "模型返回了嵌套代码围栏，无法确认为单一 JSON 对象",
                retryable=False,
                counts_for_circuit=False,
                error_category="invalid_json_structure",
            )
        text = inner
    if not (text.startswith("{") and text.endswith("}")):
        raise ProviderAPIError(
            f"模型未返回顶层 JSON 对象：{text[:120]}",
            retryable=False,
            counts_for_circuit=False,
            error_category="invalid_json_structure",
        )
    try:
        obj = json.loads(text)
    except json.JSONDecodeError as exc:
        raise ProviderAPIError(
            f"模型返回的 JSON 对象语法错误：{text[:120]}",
            retryable=False,
            counts_for_circuit=False,
            error_category="invalid_json_structure",
        ) from exc
    if not isinstance(obj, dict):
        raise ProviderAPIError(
            f"模型返回顶层类型非对象：{type(obj).__name__}",
            retryable=False,
            counts_for_circuit=False,
            error_category="invalid_json_structure",
        )
    return obj

VALID_VLM_PROVIDERS = {"gemini_native", "openai_compat", "openai_responses"}
VALID_IMAGE_PROVIDERS = {
    "gemini_native",
    "openai_images",
    "openrouter_images",
    "dashscope_qwen",
    "codex_subscription",
    "openai_responses_image",
}
VALID_GIF_PROVIDERS = {"auto", "codex_subscription", "openai_images_26", "openrouter_images_26"}
VALID_EDIT_TRANSPORT_MODES = frozenset({"reference_image", "markup", "stateful"})
ENABLED_ADVANCED_EDIT_MODES: frozenset[str] = frozenset()
MARKUP_SUPPORTED_PROVIDERS: frozenset[str] = frozenset({"openrouter_images"})
MARKUP_SUPPORTED_MODEL_PREFIXES: tuple[str, ...] = ("openai/gpt-image-2.6",)
MAX_MARKUP_PNG_BYTES = 15 * 1024 * 1024
MAX_LOSSLESS_PNG_BYTES = 15 * 1024 * 1024
DEFAULT_GIF_API_MODEL = "gpt-image-2.6-flare"
DEFAULT_OPENROUTER_IMAGE_25 = "openai/gpt-image-2.5-sunburst"
DEFAULT_OPENROUTER_IMAGE_25_FLARE = "openai/gpt-image-2.5-flare"
DEFAULT_OPENROUTER_IMAGE_26 = "openai/gpt-image-2.6-sunburst"
DEFAULT_OPENROUTER_IMAGE_26_FLARE = "openai/gpt-image-2.6-flare"
OPENROUTER_ASPECT_RATIOS = frozenset(
    {"1:1", "3:2", "2:3", "4:3", "3:4", "16:9", "9:16", "21:9", "auto", "4:5", "5:4", "2:1", "1:2", "3:1", "1:3"}
)
VALID_THINKING_LEVELS = {"low", "medium", "high"}

DEFAULT_BASES: dict[str, str] = {
    "gemini_native": GEMINI_DEFAULT_API_BASE,
    "openai_compat": "https://api.openai.com/v1",
    "openai_responses": "https://api.openai.com/v1",
    "openai_images": "https://api.openai.com/v1",
    "openrouter_images": "https://openrouter.ai/api/v1",
    "openai_responses_image": "https://api.openai.com/v1",
    "dashscope_qwen": "https://dashscope.aliyuncs.com",
    "codex_subscription": "",
}

OPENAI_IMAGE_SIZES: dict[str, str] = {
    "1:1": "1024x1024",
    "3:4": "1024x1536",
    "9:16": "1024x1536",
    "4:3": "1536x1024",
    "16:9": "1536x1024",
}

DASHSCOPE_SIZES_1K: dict[str, str] = {
    "1:1": "1024*1024",
    "3:4": "960*1280",
    "4:3": "1280*960",
    "9:16": "720*1280",
    "16:9": "1280*720",
}

DASHSCOPE_SIZES_2K: dict[str, str] = {
    "1:1": "1536*1536",
    "3:4": "1200*1600",
    "4:3": "1600*1200",
    "9:16": "1080*1920",
    "16:9": "1920*1080",
}


@dataclass(slots=True)
class VLMProviderConfig:
    provider: str = "gemini_native"
    api_key: str = ""
    api_base: str = GEMINI_DEFAULT_API_BASE
    model: str = GEMINI_DEFAULT_VLM_MODEL
    thinking_level: str = DEFAULT_VLM_THINKING_LEVEL
    proxy: str | None = None


@dataclass(slots=True)
class ImageProviderConfig:
    provider: str = "gemini_native"
    api_key: str = ""
    api_base: str = GEMINI_DEFAULT_API_BASE
    model: str = GEMINI_DEFAULT_IMAGE_MODEL
    model_25: str = ""
    model_26: str = ""
    quality: str = "auto"
    proxy: str | None = None
    codex_path: str = ""
    codex_home: str = ""


@dataclass(slots=True)
class GifProviderConfig:
    provider: str = "auto"
    api_key: str = ""
    api_base: str = "https://api.openai.com/v1"
    model: str = ""
    proxy: str | None = None
    explicit_configured: bool = False
    config_error: str = ""
    config_error_log: str = ""


@dataclass(slots=True)
class UnifiedClientConfig:
    vlm: VLMProviderConfig
    image: ImageProviderConfig
    gif: GifProviderConfig | None = None

    @property
    def vlm_model(self) -> str:
        return self.vlm.model

    @property
    def vlm_thinking_level(self) -> str:
        return self.vlm.thinking_level

    @property
    def image_model(self) -> str:
        return self.image.model


def _parse_key_file(path_str: str | Path | None) -> dict[str, str]:
    if not path_str or not str(path_str).strip():
        return {}
    p = Path(path_str).expanduser()
    if not p.is_file():
        return {}
    text = p.read_text(encoding="utf-8-sig").strip()
    if not text:
        return {}
    if p.suffix.lower() == ".json" or text.startswith("{"):
        try:
            obj = json.loads(text)
            if isinstance(obj, dict):
                return {str(k): str(v) for k, v in obj.items() if isinstance(v, (str, int, float))}
        except json.JSONDecodeError:
            pass
    parsed: dict[str, str] = {}
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        parsed[k.strip()] = v.strip().strip('"').strip("'")
    return parsed


_DASHSCOPE_EXACT_HOSTS = frozenset(
    {
        "dashscope.aliyuncs.com",
        "dashscope-intl.aliyuncs.com",
        "dashscope-us.aliyuncs.com",
    }
)
_DASHSCOPE_MAAS_RE = re.compile(
    r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.(?:cn-beijing|cn-shanghai|ap-southeast-1|us-west-1)\.maas\.aliyuncs\.com$"
)


def _parse_origin(url: str) -> tuple[str, str, int] | None:
    raw = (url or "").strip()
    if not raw:
        return None
    parts = urlsplit(raw)
    scheme = parts.scheme.lower()
    if scheme not in {"http", "https"}:
        return None
    if parts.username or parts.password:
        return None
    host = (parts.hostname or "").rstrip(".").lower()
    if not host:
        return None
    try:
        port = parts.port or (443 if scheme == "https" else 80)
    except ValueError:
        return None
    return scheme, host, port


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


def _is_loopback_url(url: str) -> bool:
    origin = _parse_origin(url)
    return bool(origin and origin[1] in {"127.0.0.1", "localhost", "::1"})


def _is_dashscope_official_host(host: str) -> bool:
    return host in _DASHSCOPE_EXACT_HOSTS or bool(_DASHSCOPE_MAAS_RE.match(host))


def _official_env_vars(provider: str, api_base: str) -> tuple[str, ...]:
    """仅对经过严格 Origin 校验的官方受信任端点返回对应的单一厂商环境变量；自定义网关一律返回空元组。"""
    origin = _parse_origin(api_base)
    if origin is None:
        return ()
    scheme, host, port = origin
    if scheme != "https" or port != 443:
        return ()
    if provider == "gemini_native":
        return ("GEMINI_API_KEY",) if host == "generativelanguage.googleapis.com" else ()
    if provider == "dashscope_qwen":
        return ("DASHSCOPE_API_KEY", "QWEN_API_KEY") if _is_dashscope_official_host(host) else ()
    if provider == "openrouter_images":
        return ("OPENROUTER_API_KEY",) if host == "openrouter.ai" else ()
    if provider in {"openai_compat", "openai_responses", "openai_images", "openai_responses_image"}:
        if host == "api.openai.com":
            return ("OPENAI_API_KEY",)
        if provider == "openai_compat" and host == "openrouter.ai":
            return ("OPENROUTER_API_KEY",)
        if provider == "openai_compat" and host == "api.deepseek.com":
            return ("DEEPSEEK_API_KEY",)
        if provider == "openai_compat" and _is_dashscope_official_host(host):
            return ("DASHSCOPE_API_KEY", "QWEN_API_KEY")
    return ()


def is_official_endpoint(provider: str, api_base: str) -> bool:
    return bool(_official_env_vars(provider, api_base))


def _resolve_api_key(
    *,
    explicit_key: str,
    env_file: str | Path | None,
    provider: str,
    api_base: str,
    fallback_key: str = "",
    env_file_explicit: bool = False,
) -> str:
    if explicit_key and explicit_key.strip():
        return explicit_key.strip()

    official_vars = _official_env_vars(provider, api_base)
    parsed = _parse_key_file(env_file)

    def _read_from_file() -> str:
        if not parsed:
            return ""
        file_keys = (*official_vars, "api_key", "API_KEY") if official_vars else (
            "api_key", "API_KEY", "OPENROUTER_API_KEY", "GEMINI_API_KEY", "OPENAI_API_KEY", "DEEPSEEK_API_KEY", "DASHSCOPE_API_KEY", "QWEN_API_KEY",
        )
        for var_name in file_keys:
            val = parsed.get(var_name, "").strip()
            if val:
                return val
        return ""

    # 若用户显式指定了该端点的专属密钥文件，优先于宿主机环境变量
    if env_file_explicit:
        file_val = _read_from_file()
        if file_val:
            return file_val

    # 仅官方受信任端点才允许从宿主机环境变量自动读取对应厂商的密钥，防止把已有密钥误发给自定义第三方网关
    for var_name in official_vars:
        val = os.environ.get(var_name, "").strip()
        if val:
            return val

    if not env_file_explicit:
        file_val = _read_from_file()
        if file_val:
            return file_val

    if fallback_key and fallback_key.strip():
        return fallback_key.strip()
    return ""


def _normalize_openai_v1_base(api_base: str) -> str:
    base = (api_base or "https://api.openai.com/v1").strip().rstrip("/")
    for suffix in ("/chat/completions", "/responses", "/images/generations", "/images/edits", "/images"):
        if base.endswith(suffix):
            base = base[: -len(suffix)]
    if base.endswith("/v1") or "/compatible-mode/v1" in base:
        return base
    if base.count("/") == 2:
        return f"{base}/v1"
    return base


def _normalize_dashscope_url(api_base: str) -> str:
    base = (api_base or "https://dashscope.aliyuncs.com").strip().rstrip("/")
    if "/services/aigc/multimodal-generation/generation" in base:
        return base
    if base.endswith("/compatible-mode/v1"):
        base = base[: -len("/compatible-mode/v1")]
    if base.endswith("/api/v1"):
        return f"{base}/services/aigc/multimodal-generation/generation"
    return f"{base}/api/v1/services/aigc/multimodal-generation/generation"


def _is_lossless_ref_path(img_path: Path | str, preserve_lossless_refs: set[Path] | frozenset[Path] | None) -> bool:
    if not preserve_lossless_refs:
        return False
    try:
        cand = Path(img_path).resolve()
    except OSError:
        return False
    for ref in preserve_lossless_refs:
        try:
            if Path(ref).resolve() == cand:
                return True
        except OSError:
            continue
    return False


def _is_valid_edit_state(val: Any) -> bool:
    if isinstance(val, dict) and bool(val):
        return True
    if isinstance(val, list) and bool(val) and all(isinstance(x, dict) for x in val):
        return True
    return False


def _extract_optional_edit_state(
    first_item: dict[str, Any], resp_data: dict[str, Any]
) -> dict[str, Any] | list[dict[str, Any]] | None:
    for cand in (
        first_item.get("image_edit_details"),
        resp_data.get("image_edit_details"),
        first_item.get("edit_state"),
        resp_data.get("edit_state"),
    ):
        if _is_valid_edit_state(cand):
            return cand
    return None


def _inspect_markup_png(markup_path: Path, base_path: Path) -> tuple[int, int]:
    """严格校验 markup 透明标注图：非软链 PNG、RGBA 模式、与主底图像素尺寸完全相等、且含透明背景与可见标注像素。"""
    if not base_path.is_file() or base_path.is_symlink():
        raise ProviderConfigError("结构化标注通道（markup）缺少有效的主底图文件，已拒绝执行。")
    try:
        with Image.open(base_path) as base_img:
            base_img.load()
            base_size = base_img.size
    except Exception as exc:
        raise ProviderConfigError("结构化标注通道（markup）主底图无法解析，已拒绝执行。") from exc

    if not markup_path.is_file() or markup_path.is_symlink():
        raise ProviderConfigError("结构化标注通道（markup）标注文件不存在或非法，已拒绝执行。")
    try:
        raw = markup_path.read_bytes()
    except OSError as exc:
        raise ProviderConfigError("结构化标注通道（markup）标注文件读取失败，已拒绝执行。") from exc
    if not raw or len(raw) > MAX_MARKUP_PNG_BYTES:
        raise ProviderConfigError("结构化标注通道（markup）标注文件为空或超过 15MB 上限，已拒绝执行。")
    if not raw.startswith(b"\x89PNG\r\n\x1a\n"):
        raise ProviderConfigError("结构化标注通道（markup）要求 PNG 格式透明标注图，已拒绝执行。")

    try:
        with Image.open(io.BytesIO(raw)) as mk_img:
            mk_img.load()
            if mk_img.mode != "RGBA":
                raise ProviderConfigError(
                    f"结构化标注通道（markup）要求透明 RGBA 模式 PNG（当前为 {mk_img.mode}），已拒绝执行。"
                )
            if mk_img.size != base_size:
                raise ProviderConfigError(
                    f"结构化标注通道（markup）标注图尺寸 {mk_img.size[0]}×{mk_img.size[1]} "
                    f"与主底图尺寸 {base_size[0]}×{base_size[1]} 不一致，已拒绝执行。"
                )
            alpha_min, alpha_max = mk_img.getchannel("A").getextrema()
            if alpha_min >= 255:
                raise ProviderConfigError("结构化标注通道（markup）标注图缺乏透明背景（alpha 全为 255），已拒绝执行。")
            if alpha_max <= 0:
                raise ProviderConfigError("结构化标注通道（markup）标注图全空（alpha 全为 0），已拒绝执行。")
            return mk_img.size
    except ProviderConfigError:
        raise
    except Exception as exc:
        raise ProviderConfigError("结构化标注通道（markup）标注 PNG 已损坏或无法解码，已拒绝执行。") from exc


def _encode_markup_png_data_uri(markup_path: Path | str, *, max_side: int = 2048) -> str:
    """无损编码透明 RGBA PNG 标注层为 data URI（严禁转 JPEG 丢失透明通道）。"""
    path = Path(markup_path)
    if not path.is_file() or path.is_symlink():
        raise ProviderConfigError("结构化标注通道（markup）标注文件不存在或非法，已拒绝执行。")
    raw = path.read_bytes()
    if not raw.startswith(b"\x89PNG\r\n\x1a\n") or len(raw) > MAX_MARKUP_PNG_BYTES:
        raise ProviderConfigError("结构化标注通道（markup）标注文件不是合法且未超限的 PNG，已拒绝执行。")
    with Image.open(io.BytesIO(raw)) as img:
        img.load()
        if img.mode != "RGBA":
            raise ProviderConfigError(f"结构化标注通道（markup）要求 RGBA PNG（当前为 {img.mode}），已拒绝执行。")
        if max(img.size) <= max_side:
            b64 = base64.b64encode(raw).decode("ascii")
            return f"data:image/png;base64,{b64}"
        scaled = img.copy()
        scaled.thumbnail((max_side, max_side), Image.Resampling.LANCZOS)
        buf = io.BytesIO()
        scaled.save(buf, format="PNG", optimize=True)
        b64 = base64.b64encode(buf.getvalue()).decode("ascii")
        return f"data:image/png;base64,{b64}"


def validate_edit_transport_request(
    *,
    provider: str,
    model: str,
    edit_transport_mode: str = "reference_image",
    reference_images: list[Path | str] | None = None,
    mask_path: Path | str | None = None,
    markup_spec: dict[str, Any] | None = None,
    edit_state: dict[str, Any] | list[dict[str, Any]] | None = None,
    source_asset_meta: dict[str, Any] | None = None,
    enabled_advanced_modes: set[str] | frozenset[str] | None = None,
) -> None:
    """校验第 4 阶段三条编辑通道边界，严禁不合法混用、伪造状态配对或静默换厂商/重画。"""
    mode = (edit_transport_mode or "reference_image").strip().lower()
    if mode not in VALID_EDIT_TRANSPORT_MODES:
        raise ProviderConfigError(f"不支持的编辑传输模式：edit_transport_mode={mode}")

    allowed_adv = (
        ENABLED_ADVANCED_EDIT_MODES
        if enabled_advanced_modes is None
        else frozenset(str(x).strip().lower() for x in enabled_advanced_modes)
    )
    prov = (provider or "").strip().lower()
    eff_model = (model or "").strip()
    refs = list(reference_images or [])
    has_mask_or_markup = bool(mask_path) or bool(markup_spec)

    if mode == "reference_image":
        if edit_state and has_mask_or_markup:
            raise ProviderConfigError("连续编辑状态（edit_state）禁止与蒙版或标注（mask/markup）同传，已拒绝执行。")
        return

    if mode == "stateful":
        if has_mask_or_markup or len(refs) > 1:
            raise ProviderConfigError(
                "连续加密状态编辑（stateful）禁止与蒙版、标注或额外参考图同传，已拒绝执行。"
            )
        if not refs:
            raise ProviderConfigError("连续加密状态编辑（stateful）缺少原始底图文件，已拒绝执行。")
        meta = source_asset_meta if isinstance(source_asset_meta, dict) else {}
        if meta.get("is_original_provider_output") is not True:
            raise ProviderConfigError(
                "连续加密状态编辑（stateful）要求底图必须是后端原始返回文件（非重压/合成图），已拒绝执行。"
            )
        meta_prov = str(meta.get("provider") or "").strip().lower()
        meta_model = str(meta.get("model") or "").strip()
        if not meta_prov or meta_prov != prov:
            raise ProviderConfigError(
                "连续加密状态编辑（stateful）要求与原图同源画师协议，禁止跨厂商切换，已拒绝执行。"
            )
        if not meta_model or meta_model != eff_model:
            raise ProviderConfigError(
                "连续加密状态编辑（stateful）要求与原图使用相同画师模型，已拒绝执行。"
            )
        eff_state = edit_state if _is_valid_edit_state(edit_state) else meta.get("edit_state")
        if not _is_valid_edit_state(eff_state):
            raise ProviderConfigError("连续加密状态编辑（stateful）缺少有效 edit_state 状态对象，已拒绝执行。")
        expected_sha = str(meta.get("sha256") or "").strip().lower()
        if not expected_sha:
            raise ProviderConfigError("连续加密状态编辑（stateful）缺少原始底图 SHA-256 校验值，已拒绝执行。")
        ref_path = Path(refs[0])
        if not ref_path.is_file():
            raise ProviderConfigError("连续加密状态编辑（stateful）底图文件不存在，已拒绝执行。")
        actual_sha = hashlib.sha256(ref_path.read_bytes()).hexdigest().lower()
        if actual_sha != expected_sha:
            raise ProviderConfigError(
                "连续加密状态编辑（stateful）检测到原图字节与记录的 SHA-256 不一致（可能已重压或改动），已拒绝执行。"
            )
        if "stateful" not in allowed_adv:
            raise ProviderConfigError(
                "连续加密状态编辑通道（stateful）尚未经实测开放，已拒绝执行，不会自动换厂商或重画。"
            )
        return

    # mode == "markup"
    if _is_valid_edit_state(edit_state) or bool(mask_path):
        raise ProviderConfigError("结构化标注通道（markup）禁止与 edit_state 或 mask_path 同传，已拒绝执行。")
    if prov not in MARKUP_SUPPORTED_PROVIDERS:
        raise ProviderConfigError(
            f"当前画师协议（{prov or 'unknown'}）不支持结构化标注通道（markup），已拒绝执行，不会自动换厂商。"
        )
    if not eff_model.lower().startswith(MARKUP_SUPPORTED_MODEL_PREFIXES):
        raise ProviderConfigError(
            f"当前画师模型（{eff_model or 'unknown'}）不支持 OpenRouter markup 通道（仅支持 openai/gpt-image-2.6 系列），已拒绝执行，不会自动换模型或重画。"
        )
    if "markup" not in allowed_adv:
        raise ProviderConfigError(
            "结构化标注通道（markup）尚未启用（请先开启 enable_markup_edit 试点开关），已拒绝执行，不会自动换厂商或重画。"
        )
    if len(refs) != 1:
        raise ProviderConfigError("结构化标注通道（markup）要求且仅允许传入 1 张主底图参考图，已拒绝执行。")
    raw_mp = (markup_spec or {}).get("path") if isinstance(markup_spec, dict) else None
    if not raw_mp or not str(raw_mp).strip():
        raise ProviderConfigError("结构化标注通道（markup）缺少有效的透明 RGBA PNG 标注文件路径，已拒绝执行。")
    _inspect_markup_png(Path(str(raw_mp)), Path(refs[0]))


def _encode_image_data_uri(
    image_path: Path | str,
    *,
    max_side: int = 1536,
    preserve_lossless_png: bool = False,
) -> tuple[str, bytes, str]:
    path = Path(image_path)
    if preserve_lossless_png:
        orig_bytes = path.read_bytes()
        if orig_bytes.startswith(b"\x89PNG\r\n\x1a\n") and len(orig_bytes) <= MAX_LOSSLESS_PNG_BYTES:
            with Image.open(io.BytesIO(orig_bytes)) as img:
                img.load()
                if max(img.size) <= max_side:
                    b64 = base64.b64encode(orig_bytes).decode("ascii")
                    return f"data:image/png;base64,{b64}", orig_bytes, "image/png"
                if img.mode not in ("RGB", "RGBA"):
                    img = img.convert("RGB")
                img = img.copy()
                img.thumbnail((max_side, max_side), Image.Resampling.LANCZOS)
                buf = io.BytesIO()
                img.save(buf, format="PNG", optimize=True)
                raw_bytes = buf.getvalue()
            b64 = base64.b64encode(raw_bytes).decode("ascii")
            return f"data:image/png;base64,{b64}", raw_bytes, "image/png"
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
        raw_bytes = buf.getvalue()
    b64 = base64.b64encode(raw_bytes).decode("ascii")
    return f"data:{mime};base64,{b64}", raw_bytes, mime


def _guess_mime_from_bytes(raw: bytes, fallback: str = "image/png") -> str:
    if raw.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    if raw.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if raw.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if raw.startswith(b"RIFF") and raw[8:12] == b"WEBP":
        return "image/webp"
    return fallback


def _validate_gif_bytes(raw: bytes) -> bytes:
    """校验返回字节确为多帧动画 GIF（防中转站返回静态 PNG/JPEG 或损坏文件）。"""
    if not raw or not raw.startswith((b"GIF87a", b"GIF89a")):
        raise ProviderAPIError("GIF 接口返回的字节不是合法 GIF 文件（缺少 GIF87a/GIF89a 文件头）。")
    try:
        with Image.open(io.BytesIO(raw)) as img:
            if (img.format or "").upper() != "GIF":
                raise ProviderAPIError(f"GIF 接口返回格式异常：{img.format}")
            n_frames = int(getattr(img, "n_frames", 1))
            is_animated = bool(getattr(img, "is_animated", n_frames > 1))
            if not is_animated or n_frames < 2 or n_frames > 64:
                raise ProviderAPIError(
                    f"GIF 接口返回的图像不是有效多帧动图（n_frames={n_frames}，要求 2~64 帧）。"
                )
    except ProviderAPIError:
        raise
    except Exception as exc:
        raise ProviderAPIError(f"GIF 文件校验失败：{exc}") from exc
    return raw


def _is_same_origin(b1: str, b2: str) -> bool:
    o1 = _parse_origin(b1)
    o2 = _parse_origin(b2)
    return bool(o1 is not None and o1 == o2)


def build_unified_config_from_plugin_cfg(
    cfg: dict[str, Any],
    *,
    default_env_path: str = "",
) -> UnifiedClientConfig:
    """将 AstrBot 插件配置字典解析为大脑端 + 画师端统一配置（自定义网关严禁借用环境变量或默认厂商密钥）。"""
    vlm_provider = str(cfg.get("vlm_provider") or "gemini_native").strip().lower()
    if vlm_provider not in VALID_VLM_PROVIDERS:
        raise ProviderConfigError(f"不支持的规划/质检协议 vlm_provider={vlm_provider}")

    image_provider = str(cfg.get("image_provider") or "gemini_native").strip().lower()
    if image_provider not in VALID_IMAGE_PROVIDERS:
        raise ProviderConfigError(f"不支持的生图协议 image_provider={image_provider}")

    shared_proxy = str(cfg.get("proxy") or "").strip() or None
    user_legacy_env_file = str(cfg.get("env_file_path") or "").strip()
    legacy_env_file = user_legacy_env_file
    if not legacy_env_file and vlm_provider == "gemini_native" and image_provider == "gemini_native":
        legacy_env_file = default_env_path
    legacy_api_key = str(cfg.get("api_key") or "").strip()
    legacy_api_base = str(cfg.get("api_base") or "").strip()

    # 1. 大脑端（VLM）
    vlm_explicit_env_file = str(cfg.get("vlm_env_file_path") or "").strip()
    vlm_explicit_base = str(cfg.get("vlm_api_base") or "").strip()
    vlm_provisional_base = (
        vlm_explicit_base
        or (legacy_api_base if vlm_provider == "gemini_native" else "")
        or DEFAULT_BASES[vlm_provider]
    ).rstrip("/")
    vlm_is_official_provisional = is_official_endpoint(vlm_provider, vlm_provisional_base)

    # 自定义网关绝不自动读取共享兜底的 env_file_path（仅官方端点或用户显式填写 vlm_env_file_path 时才读文件）
    vlm_env_file = vlm_explicit_env_file or (
        legacy_env_file if (vlm_provider == "gemini_native" and vlm_is_official_provisional) else ""
    )
    vlm_parsed = _parse_key_file(vlm_env_file)
    vlm_base = (
        vlm_explicit_base
        or (legacy_api_base if vlm_provider == "gemini_native" else "")
        or (vlm_parsed.get("GEMINI_API_BASE", "").strip() if vlm_provider == "gemini_native" else "")
        or DEFAULT_BASES[vlm_provider]
    ).rstrip("/")
    vlm_is_official = is_official_endpoint(vlm_provider, vlm_base)
    if not vlm_is_official and not vlm_explicit_env_file:
        vlm_env_file = ""

    vlm_explicit_key = str(cfg.get("vlm_api_key") or "").strip()
    if not vlm_explicit_key and vlm_provider == "gemini_native":
        # 仅当指向官方地址，或用户通过旧字段 api_base + api_key 成对配置时，才接受共享 api_key
        if vlm_is_official or (not vlm_explicit_base and bool(legacy_api_base)):
            vlm_explicit_key = legacy_api_key

    vlm_key = _resolve_api_key(
        explicit_key=vlm_explicit_key,
        env_file=vlm_env_file,
        provider=vlm_provider,
        api_base=vlm_base,
        env_file_explicit=bool(
            vlm_explicit_env_file
            or (vlm_provider == "gemini_native" and user_legacy_env_file and vlm_env_file == user_legacy_env_file)
        ),
    )
    if not vlm_key:
        if not vlm_is_official:
            host = _safe_host_for_log(vlm_base)
            raise ProviderConfigError(
                "检测到规划/质检端（vlm_api_base）使用自定义网关：出于安全考虑，禁止自动复用环境变量或默认厂商密钥。"
                "请在插件设置中为该网关单独填写 vlm_api_key（或 vlm_env_file_path）。",
                log_detail=f"规划/质检端自定义网关（{host}）缺少独立密钥，已拒绝自动复用环境变量或默认厂商密钥。",
            )
        raise ProviderConfigError(
            f"尚未配置规划/质检模型（{vlm_provider}）的 API Key：请在 AstrBot 插件设置填写 vlm_api_key（或 api_key），或配置对应环境变量。"
        )

    vlm_model = (
        str(cfg.get("vlm_model") or "").strip()
        or (vlm_parsed.get("GEMINI_DEFAULT_VLM_MODEL", "").strip() if vlm_provider == "gemini_native" else "")
        or GEMINI_DEFAULT_VLM_MODEL
    )
    vlm_thinking = (
        str(cfg.get("vlm_thinking_level") or "").strip().lower()
        or (vlm_parsed.get("GEMINI_DEFAULT_VLM_THINKING_LEVEL", "").strip().lower() if vlm_provider == "gemini_native" else "")
        or DEFAULT_VLM_THINKING_LEVEL
    )
    vlm_proxy = str(cfg.get("vlm_proxy") or "").strip() or (None if _is_loopback_url(vlm_base) else shared_proxy)

    # 2. 画师端（Image）
    img_explicit_env_file = str(cfg.get("image_env_file_path") or "").strip()
    img_explicit_base = str(cfg.get("image_api_base") or "").strip()
    img_provisional_base = (
        img_explicit_base
        or (legacy_api_base if image_provider == "gemini_native" else "")
        or DEFAULT_BASES[image_provider]
    ).rstrip("/")
    img_is_official_provisional = is_official_endpoint(image_provider, img_provisional_base)

    img_env_file = img_explicit_env_file or (
        legacy_env_file if (image_provider == "gemini_native" and img_is_official_provisional) else ""
    )
    img_parsed = _parse_key_file(img_env_file)
    img_base = (
        img_explicit_base
        or (legacy_api_base if image_provider == "gemini_native" else "")
        or (img_parsed.get("GEMINI_API_BASE", "").strip() if image_provider == "gemini_native" else "")
        or (img_parsed.get("OPENROUTER_API_BASE", "").strip() if image_provider == "openrouter_images" else "")
        or DEFAULT_BASES[image_provider]
    ).rstrip("/")
    img_is_official = is_official_endpoint(image_provider, img_base)
    if not img_is_official and not img_explicit_env_file:
        img_env_file = ""

    if image_provider == "codex_subscription":
        img_key = ""
    else:
        # 仅当大脑端与画师端严格同源（scheme + host + port 完全一致）才允许画师留空复用大脑密钥
        reuse_vlm_key = vlm_key if _is_same_origin(vlm_base, img_base) else ""
        img_explicit_key = str(cfg.get("image_api_key") or "").strip()
        if not img_explicit_key and image_provider == "gemini_native":
            if img_is_official or (not img_explicit_base and bool(legacy_api_base)):
                img_explicit_key = legacy_api_key
        img_key = _resolve_api_key(
            explicit_key=img_explicit_key,
            env_file=img_env_file,
            provider=image_provider,
            api_base=img_base,
            fallback_key=reuse_vlm_key,
            env_file_explicit=bool(
                img_explicit_env_file
                or (image_provider == "gemini_native" and user_legacy_env_file and img_env_file == user_legacy_env_file)
            ),
        )
        if not img_key:
            if not img_is_official:
                host = _safe_host_for_log(img_base)
                raise ProviderConfigError(
                    "检测到生图端（image_api_base）使用自定义网关：出于安全考虑，禁止自动复用环境变量或默认厂商密钥。"
                    "请在插件设置中为该网关单独填写 image_api_key（或 image_env_file_path）。",
                    log_detail=f"生图端自定义网关（{host}）缺少独立密钥，已拒绝自动复用环境变量或默认厂商密钥。",
                )
            raise ProviderConfigError(
                f"尚未配置生图模型（{image_provider}）的 API Key：请在 AstrBot 插件设置填写 image_api_key，或配置对应环境变量。"
            )

    raw_img_model = (
        str(cfg.get("image_model") or "").strip()
        or (img_parsed.get("GEMINI_DEFAULT_IMAGE_MODEL", "").strip() if image_provider == "gemini_native" else "")
        or (img_parsed.get("OPENROUTER_IMAGE_26_MODEL", "").strip() if image_provider == "openrouter_images" else "")
    )
    img_model_25 = (
        str(cfg.get("image_model_25") or "").strip()
        or (img_parsed.get("OPENROUTER_IMAGE_25_MODEL", "").strip() if image_provider == "openrouter_images" else "")
    )
    img_model_26 = (
        str(cfg.get("image_model_26") or "").strip()
        or (img_parsed.get("OPENROUTER_IMAGE_26_MODEL", "").strip() if image_provider == "openrouter_images" else "")
    )
    if image_provider == "codex_subscription":
        img_model = raw_img_model if (raw_img_model and not raw_img_model.lower().startswith("gemini")) else "gpt-6.2-sol"
    elif image_provider == "openrouter_images":
        img_model = raw_img_model or img_model_26 or DEFAULT_OPENROUTER_IMAGE_26
        img_model_25 = img_model_25 or DEFAULT_OPENROUTER_IMAGE_25
        img_model_26 = img_model_26 or DEFAULT_OPENROUTER_IMAGE_26
    else:
        img_model = raw_img_model or GEMINI_DEFAULT_IMAGE_MODEL
    img_quality = str(cfg.get("image_quality") or "auto").strip().lower() or "auto"
    img_proxy = str(cfg.get("image_proxy") or "").strip() or (None if _is_loopback_url(img_base) else shared_proxy)

    # 3. GIF 专用端（可选：auto / openrouter_images_26 / openai_images_26 / codex_subscription；密钥缺失延迟到调用 GIF 时再报错）
    gif_provider = str(cfg.get("gif_provider") or "auto").strip().lower() or "auto"
    if gif_provider not in VALID_GIF_PROVIDERS:
        raise ProviderConfigError(f"不支持的 GIF 协议 gif_provider={gif_provider}")
    gif_explicit_base = str(cfg.get("gif_api_base") or "").strip()
    gif_explicit_key = str(cfg.get("gif_api_key") or "").strip()
    gif_explicit_env_file = str(cfg.get("gif_env_file_path") or "").strip()
    gif_explicit_model = str(cfg.get("gif_model") or "").strip()
    has_gif_cred = bool(gif_explicit_key or gif_explicit_env_file)
    gif_explicit_configured = bool(
        gif_explicit_base
        or gif_explicit_key
        or gif_explicit_env_file
        or gif_explicit_model.lower().startswith(("gpt-image-2.6", "openai/gpt-image-2.6"))
    )

    if gif_provider == "openrouter_images_26":
        is_openrouter_gif = True
    elif gif_provider == "openai_images_26":
        is_openrouter_gif = False
    elif gif_provider == "codex_subscription":
        is_openrouter_gif = False
    elif gif_explicit_base:
        is_openrouter_gif = bool(
            is_official_endpoint("openrouter_images", gif_explicit_base)
            or (image_provider == "openrouter_images" and _is_same_origin(img_base, gif_explicit_base))
        )
    else:
        is_openrouter_gif = bool(
            image_provider == "openrouter_images"
            or (
                image_provider not in {"openai_images", "openrouter_images"}
                and gif_explicit_model.lower().startswith("openai/gpt-image-2.6")
            )
        )
    gif_protocol_key = "openrouter_images" if is_openrouter_gif else "openai_images"
    same_vendor_image = (image_provider == gif_protocol_key) and bool(img_base)
    img_is_official_for_gif = same_vendor_image and is_official_endpoint(gif_protocol_key, img_base)

    gif_config_error = ""
    gif_config_error_log = ""
    gif_key = ""
    gif_parsed: dict[str, str] = {}

    if gif_provider == "codex_subscription":
        gif_base = ""
        gif_proxy = None
    else:
        if gif_explicit_base:
            gif_base = gif_explicit_base.rstrip("/")
        elif gif_provider in {"openrouter_images_26", "openai_images_26"}:
            # 显式指定 GIF 协议且地址留空时，始终使用该协议官方默认地址，严禁继承自定义画师中转站
            gif_base = DEFAULT_BASES[gif_protocol_key].rstrip("/")
        elif same_vendor_image:
            if not img_is_official_for_gif and has_gif_cred:
                host = _safe_host_for_log(img_base)
                gif_base = ""
                gif_config_error = (
                    "检测到 gif_provider=auto 且已单独配置 GIF 密钥，但画师端使用自定义网关且 gif_api_base 留空："
                    "为避免密钥发往未指定地址，请显式填写 gif_api_base（并确认 gif_provider）。"
                )
                gif_config_error_log = (
                    f"gif_provider=auto 且存在独立 GIF 凭据，画师端自定义网关（{host}）未在 gif_api_base 明确指定，已拒绝隐式复用。"
                )
            else:
                gif_base = img_base.rstrip("/")
        else:
            gif_base = DEFAULT_BASES[gif_protocol_key].rstrip("/")

        if not gif_config_error:
            gif_is_official = is_official_endpoint(gif_protocol_key, gif_base)
            gif_env_file = gif_explicit_env_file if (gif_is_official or gif_explicit_env_file) else ""

            reuse_gif_key = ""
            if image_provider != "codex_subscription" and img_key and _is_same_origin(img_base, gif_base):
                reuse_gif_key = img_key
            elif vlm_key and _is_same_origin(vlm_base, gif_base):
                reuse_gif_key = vlm_key

            gif_key = _resolve_api_key(
                explicit_key=gif_explicit_key,
                env_file=gif_env_file,
                provider=gif_protocol_key,
                api_base=gif_base,
                fallback_key=reuse_gif_key,
                env_file_explicit=bool(gif_explicit_env_file),
            )
            gif_parsed = _parse_key_file(gif_env_file) if gif_env_file else {}
            if not gif_explicit_model and is_openrouter_gif:
                gif_explicit_model = gif_parsed.get("OPENROUTER_GIF_MODEL", "").strip()
                if not gif_explicit_model and same_vendor_image and _is_same_origin(img_base, gif_base):
                    gif_explicit_model = img_parsed.get("OPENROUTER_GIF_MODEL", "").strip()
            if (gif_provider in {"openai_images_26", "openrouter_images_26"} or gif_explicit_configured) and not gif_key:
                if not gif_is_official:
                    host = _safe_host_for_log(gif_base)
                    gif_config_error = (
                        "检测到 GIF 端（gif_api_base）使用自定义网关：出于安全考虑，禁止自动复用环境变量或默认厂商密钥。"
                        "请在插件设置中为该网关单独填写 gif_api_key（或 gif_env_file_path）。"
                    )
                    gif_config_error_log = (
                        f"GIF 端自定义网关（{host}）缺少独立密钥，已拒绝自动复用环境变量或默认厂商密钥。"
                    )
                else:
                    gif_config_error = (
                        "尚未配置 OpenRouter 2.6 原生 GIF 的 API Key：请在 AstrBot 插件设置填写 gif_api_key，或配置 OPENROUTER_API_KEY 环境变量。"
                        if is_openrouter_gif
                        else "尚未配置 OpenAI Images 2.6 原生 GIF 的 API Key：请在 AstrBot 插件设置填写 gif_api_key，或配置 OPENAI_API_KEY 环境变量。"
                    )
        gif_proxy = str(cfg.get("gif_proxy") or "").strip() or (
            None if (gif_base and _is_loopback_url(gif_base)) else shared_proxy
        )

    return UnifiedClientConfig(
        vlm=VLMProviderConfig(
            provider=vlm_provider,
            api_key=vlm_key,
            api_base=vlm_base,
            model=vlm_model,
            thinking_level=vlm_thinking,
            proxy=vlm_proxy,
        ),
        image=ImageProviderConfig(
            provider=image_provider,
            api_key=img_key,
            api_base=img_base,
            model=img_model,
            model_25=img_model_25,
            model_26=img_model_26,
            quality=img_quality,
            proxy=img_proxy,
            codex_path=str(cfg.get("codex_path") or "").strip(),
            codex_home=str(cfg.get("codex_home") or "").strip(),
        ),
        gif=GifProviderConfig(
            provider=gif_provider,
            api_key=gif_key,
            api_base=gif_base,
            model=gif_explicit_model,
            proxy=gif_proxy,
            explicit_configured=gif_explicit_configured,
            config_error=gif_config_error,
            config_error_log=gif_config_error_log,
        ),
    )


class UnifiedModelClient:
    """跨厂商统一异步模型客户端：大脑端与画师端协议完全解耦，可任意混搭。"""

    def __init__(
        self,
        config: UnifiedClientConfig,
        *,
        timeout_sec: float = 120.0,
        max_retries: int = 2,
    ):
        self.config = config
        self.timeout_sec = timeout_sec
        self.max_retries = max_retries
        self._gemini_vlm: GeminiClient | None = None
        self._gemini_img: GeminiClient | None = None

        if config.vlm.provider == "gemini_native":
            self._gemini_vlm = GeminiClient(
                GeminiEnvConfig(
                    api_key=config.vlm.api_key,
                    api_base=config.vlm.api_base,
                    vlm_model=config.vlm.model,
                    vlm_thinking_level=config.vlm.thinking_level,
                    image_model=config.image.model,
                ),
                timeout_sec=timeout_sec,
                max_retries=max_retries,
                proxy=config.vlm.proxy,
            )
        if config.image.provider == "gemini_native":
            self._gemini_img = GeminiClient(
                GeminiEnvConfig(
                    api_key=config.image.api_key,
                    api_base=config.image.api_base,
                    vlm_model=config.vlm.model,
                    vlm_thinking_level=config.vlm.thinking_level,
                    image_model=config.image.model,
                ),
                timeout_sec=timeout_sec,
                max_retries=max_retries,
                proxy=config.image.proxy,
            )

    async def _post_json(
        self,
        url: str,
        *,
        headers: dict[str, str],
        payload: dict[str, Any],
        secret: str,
        proxy: str | None,
        timeout_sec: float,
        allow_retry: bool = True,
    ) -> dict[str, Any]:
        delay = 1.5
        last_err: Exception | None = None
        is_local = _is_loopback_url(url)
        max_attempts = (self.max_retries + 1) if allow_retry else 1
        timeout = aiohttp.ClientTimeout(total=timeout_sec)
        async with aiohttp.ClientSession(timeout=timeout, trust_env=not is_local) as session:
            for attempt in range(max_attempts):
                try:
                    async with session.post(
                        url,
                        headers=headers,
                        json=payload,
                        proxy=proxy,
                        allow_redirects=False,
                    ) as resp:
                        raw = await resp.text()
                        if 300 <= resp.status < 400:
                            raise ProviderAPIError(
                                f"HTTP {resp.status}: 拒绝跟随携带密钥的重定向响应",
                                status=resp.status,
                                retryable=False,
                            )
                        if resp.status in RETRYABLE_STATUS:
                            cls_info = classify_http_error(resp.status, raw)
                            if not cls_info["retryable"]:
                                raise build_http_api_error(
                                    resp.status,
                                    raw,
                                    secret=secret,
                                    prefix=f"HTTP {resp.status}",
                                )
                            err_msg = _redact(raw[:300], secret)
                            last_err = ProviderAPIError(
                                f"HTTP {resp.status}: {err_msg}",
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
                                secret=secret,
                                prefix=f"HTTP {resp.status}",
                            )
                        parsed_json = json.loads(raw)
                        if isinstance(parsed_json, dict) and not any(
                            parsed_json.get(k) for k in ("choices", "data", "output", "candidates")
                        ):
                            err_obj = parsed_json.get("error")
                            if isinstance(err_obj, dict):
                                raw_code = err_obj.get("code")
                                err_status = raw_code if isinstance(raw_code, int) and 400 <= raw_code <= 599 else 400
                                raise build_http_api_error(
                                    err_status,
                                    raw,
                                    secret=secret,
                                    prefix=f"HTTP {err_status}",
                                )
                            if parsed_json.get("code") and parsed_json.get("message"):
                                raise build_http_api_error(
                                    400,
                                    raw,
                                    secret=secret,
                                    prefix="HTTP 400",
                                )
                        return parsed_json
                except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
                    last_err = ProviderAPIError(
                        f"网络或超时错误: {type(exc).__name__}: {_redact(str(exc)[:200], secret)}",
                        retryable=True,
                        error_category="transient",
                    )
                    if attempt + 1 < max_attempts:
                        await asyncio.sleep(delay)
                        delay *= 2
                        continue
                    raise last_err from exc
        raise last_err or ProviderAPIError("上游接口调用失败")

    @staticmethod
    def _is_blocked_ip(ip_text: str) -> bool:
        try:
            ip = ipaddress.ip_address(ip_text)
        except ValueError:
            return True
        return bool(
            ip.is_private
            or ip.is_loopback
            or ip.is_link_local
            or ip.is_multicast
            or ip.is_reserved
            or ip.is_unspecified
        )

    async def _validate_download_url(
        self,
        url: str,
        *,
        allowed_origin: tuple[str, str, int] | None = None,
    ) -> tuple[str, str, int]:
        origin = _parse_origin(url)
        if origin is None:
            raise ProviderAPIError("下载图片链接格式非法或包含凭据", counts_for_circuit=False)
        if allowed_origin is not None and origin == allowed_origin:
            return origin
        _, host, port = origin
        if host in {"localhost", "localhost.localdomain"} or host.endswith(".localhost"):
            raise ProviderAPIError("拒绝下载内网或受限地址的图片", counts_for_circuit=False)
        try:
            ipaddress.ip_address(host)
            is_literal = True
        except ValueError:
            is_literal = False
        if is_literal:
            if self._is_blocked_ip(host):
                raise ProviderAPIError("拒绝下载内网或受限地址的图片", counts_for_circuit=False)
            return origin
        loop = asyncio.get_running_loop()
        try:
            infos = await loop.getaddrinfo(host, port, type=socket.SOCK_STREAM)
        except OSError as exc:
            raise ProviderAPIError("无法解析图片下载主机地址", retryable=True) from exc
        if not infos:
            raise ProviderAPIError("无法解析图片下载主机地址", retryable=True)
        for info in infos:
            sockaddr = info[4]
            if sockaddr and self._is_blocked_ip(str(sockaddr[0])):
                raise ProviderAPIError("拒绝下载内网或受限地址的图片", counts_for_circuit=False)
        return origin

    async def _download_bytes(
        self,
        url: str,
        *,
        proxy: str | None,
        timeout_sec: float = 60.0,
        max_bytes: int = 30 * 1024 * 1024,
        allowed_origin: tuple[str, str, int] | None = None,
    ) -> tuple[bytes, str]:
        current_url = url
        initial_origin = await self._validate_download_url(current_url, allowed_origin=allowed_origin)
        timeout = aiohttp.ClientTimeout(total=timeout_sec)
        async with aiohttp.ClientSession(timeout=timeout, trust_env=not _is_loopback_url(current_url)) as session:
            for _ in range(3):
                origin = await self._validate_download_url(current_url, allowed_origin=allowed_origin)
                if origin[1] != initial_origin[1]:
                    raise ProviderAPIError("拒绝跟随跨主机图片下载重定向", counts_for_circuit=False)
                async with session.get(current_url, proxy=proxy, allow_redirects=False) as resp:
                    if 300 <= resp.status < 400:
                        loc = resp.headers.get("Location")
                        if not loc:
                            raise ProviderAPIError(f"下载生成图片失败（HTTP {resp.status}）", status=resp.status)
                        next_url = urljoin(current_url, loc)
                        next_origin = _parse_origin(next_url)
                        if next_origin is None or next_origin[1] != initial_origin[1]:
                            raise ProviderAPIError("拒绝跟随跨主机图片下载重定向", counts_for_circuit=False)
                        current_url = next_url
                        continue
                    if resp.status >= 400:
                        raise ProviderAPIError(f"下载生成图片失败（HTTP {resp.status}）", status=resp.status)
                    chunks: list[bytes] = []
                    total = 0
                    async for chunk in resp.content.iter_chunked(65536):
                        total += len(chunk)
                        if total > max_bytes:
                            raise ProviderAPIError("下载生成图片体积超出限制", counts_for_circuit=False)
                        chunks.append(chunk)
                    raw = b"".join(chunks)
                    ctype = (resp.headers.get("Content-Type") or "").split(";")[0].strip()
                    return raw, _guess_mime_from_bytes(raw, ctype or "image/png")
        raise ProviderAPIError("下载生成图片重定向次数过多", counts_for_circuit=False)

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
        strict_json_object: bool = False,
    ) -> JsonGenResult:
        prov = self.config.vlm.provider
        if prov == "gemini_native":
            assert self._gemini_vlm is not None
            if strict_json_object:
                return await self._generate_json_gemini_strict(
                    system_prompt=system_prompt,
                    user_prompt=user_prompt,
                    images=images,
                    model=model,
                    temperature=temperature,
                    max_output_tokens=max_output_tokens,
                    thinking_level=thinking_level,
                    timeout_sec=timeout_sec,
                    allow_retry=allow_retry,
                )
            return await self._gemini_vlm.generate_json(
                system_prompt=system_prompt,
                user_prompt=user_prompt,
                images=images,
                model=model,
                temperature=temperature,
                max_output_tokens=max_output_tokens,
                thinking_level=thinking_level,
                timeout_sec=timeout_sec,
                allow_retry=allow_retry,
            )
        if prov == "openai_compat":
            return await self._generate_json_openai_compat(
                system_prompt=system_prompt,
                user_prompt=user_prompt,
                images=images,
                model=model or self.config.vlm.model,
                temperature=temperature,
                max_output_tokens=max_output_tokens,
                thinking_level=thinking_level,
                timeout_sec=max(timeout_sec, 90.0) if allow_retry else timeout_sec,
                allow_retry=allow_retry,
                strict_json_object=strict_json_object,
            )
        if prov == "openai_responses":
            return await self._generate_json_openai_responses(
                system_prompt=system_prompt,
                user_prompt=user_prompt,
                images=images,
                model=model or self.config.vlm.model,
                thinking_level=thinking_level,
                timeout_sec=max(timeout_sec, 120.0) if allow_retry else timeout_sec,
                allow_retry=allow_retry,
                strict_json_object=strict_json_object,
            )
        raise ProviderConfigError(f"未知规划/质检协议：{prov}")

    async def _generate_json_gemini_strict(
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
        """在不修改 gemini_client.py 的前提下，为试点提供严格顶层 JSON 对象与截断校验。"""
        from .gemini_client import THINKING_MODEL_TAGS, _encode_image_part

        assert self._gemini_vlm is not None
        target_model = model or self._gemini_vlm.config.vlm_model
        parts: list[dict[str, Any]] = []
        for img_path in images or []:
            parts.append(await asyncio.to_thread(_encode_image_part, img_path))
        parts.append({"text": user_prompt})

        cfg_thinking = (self._gemini_vlm.config.vlm_thinking_level or "").strip().lower()
        if cfg_thinking == "none":
            effective_thinking = None
        elif thinking_level == "auto":
            effective_thinking = cfg_thinking if cfg_thinking in VALID_THINKING_LEVELS else None
        else:
            lvl = (thinking_level or "").strip().lower()
            effective_thinking = lvl if lvl in VALID_THINKING_LEVELS else None

        supports_thinking = bool(effective_thinking and any(tag in target_model.lower() for tag in THINKING_MODEL_TAGS))
        effective_max_tokens = max(max_output_tokens, 8192 if effective_thinking in {"medium", "high"} else 4096) if supports_thinking else max_output_tokens
        gen_cfg: dict[str, Any] = {
            "temperature": temperature,
            "maxOutputTokens": effective_max_tokens,
            "responseMimeType": "application/json",
        }
        if supports_thinking and effective_thinking:
            gen_cfg["thinkingConfig"] = {"thinkingLevel": effective_thinking}
        payload: dict[str, Any] = {
            "systemInstruction": {"parts": [{"text": system_prompt}]},
            "contents": [{"role": "user", "parts": parts}],
            "generationConfig": gen_cfg,
        }
        t0 = time.perf_counter()
        resp = await self._gemini_vlm._post_generate_content(target_model, payload, timeout_sec=timeout_sec, allow_retry=allow_retry)
        candidates = resp.get("candidates") or []
        if not candidates:
            block_reason = (resp.get("promptFeedback") or {}).get("blockReason")
            is_safety = bool(block_reason)
            raise ProviderAPIError(
                f"模型未返回候选结果（blockReason={block_reason}）",
                retryable=False,
                counts_for_circuit=False,
                safety_blocked=is_safety,
                error_category="safety" if is_safety else "upstream",
            )
        finish = candidates[0].get("finishReason")
        finish_u = str(finish or "").strip().upper()
        prompt_block = (resp.get("promptFeedback") or {}).get("blockReason")
        if finish_u in _GEMINI_SAFETY_FINISH_REASONS or bool(prompt_block):
            raise ProviderAPIError(
                f"模型因内容安全拒绝输出（finishReason={finish or prompt_block}）",
                retryable=False,
                counts_for_circuit=False,
                safety_blocked=True,
                error_category="safety",
            )
        if finish_u == "MAX_TOKENS":
            raise ProviderAPIError(
                f"模型规划输出被截断（finishReason={finish}）",
                retryable=False,
                counts_for_circuit=False,
                error_category="plan_truncated",
            )
        cand_parts = (candidates[0].get("content") or {}).get("parts") or []
        raw_text = "\n".join(
            p.get("text", "")
            for p in cand_parts
            if isinstance(p, dict) and not p.get("thought") and isinstance(p.get("text"), str)
        ).strip()
        data = _extract_strict_json_object(raw_text)
        return JsonGenResult(
            data=data,
            elapsed_sec=round(time.perf_counter() - t0, 2),
            model=target_model,
            usage=resp.get("usageMetadata") or {},
        )

    async def _generate_json_openai_compat(
        self,
        *,
        system_prompt: str,
        user_prompt: str,
        images: list[Path | str] | None,
        model: str,
        temperature: float,
        max_output_tokens: int,
        thinking_level: str | None = "auto",
        timeout_sec: float,
        allow_retry: bool = True,
        strict_json_object: bool = False,
    ) -> JsonGenResult:
        base = _normalize_openai_v1_base(self.config.vlm.api_base)
        url = f"{base}/chat/completions"
        origin = _parse_origin(base)
        host = origin[1] if origin else ""
        headers = {
            "Authorization": f"Bearer {self.config.vlm.api_key}",
            "Content-Type": "application/json",
        }
        if host == "openrouter.ai":
            headers["HTTP-Referer"] = "https://astrbot.app"
            headers["X-Title"] = "AstrBot Image Studio"

        user_content: list[dict[str, Any]] | str
        if images:
            content_parts: list[dict[str, Any]] = []
            for img_path in images:
                data_uri, _, _ = await asyncio.to_thread(_encode_image_data_uri, img_path)
                content_parts.append({"type": "image_url", "image_url": {"url": data_uri}})
            content_parts.append({"type": "text", "text": user_prompt})
            user_content = content_parts
        else:
            user_content = user_prompt

        messages = [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_content},
        ]

        cfg_thinking = (self.config.vlm.thinking_level or "").strip().lower()
        if cfg_thinking == "none":
            effort: str | None = None
        elif thinking_level == "auto":
            effort = cfg_thinking if cfg_thinking in VALID_THINKING_LEVELS else None
        else:
            lvl = (thinking_level or "").strip().lower()
            effort = lvl if lvl in VALID_THINKING_LEVELS else None
        supports_reasoning = host in {"openrouter.ai", "api.openai.com", "api.deepseek.com"}

        tok_floor = max(max_output_tokens, 4096)
        attempts = [
            (tok_floor, True, bool(effort and supports_reasoning)),
            (max(tok_floor * 2, 8192), False, False),
        ]

        t0 = time.perf_counter()
        last_err: Exception | None = None
        for idx, (tok_limit, use_json_mode, use_reasoning) in enumerate(attempts):
            payload: dict[str, Any] = {
                "model": model,
                "messages": messages,
                "temperature": temperature,
                "max_tokens": tok_limit,
            }
            if use_json_mode:
                payload["response_format"] = {"type": "json_object"}
            if use_reasoning and effort:
                payload["reasoning_effort"] = effort
            try:
                resp = await self._post_json(
                    url,
                    headers=headers,
                    payload=payload,
                    secret=self.config.vlm.api_key,
                    proxy=self.config.vlm.proxy,
                    timeout_sec=timeout_sec,
                    allow_retry=allow_retry,
                )
            except ProviderAPIError as exc:
                err_cat = getattr(exc, "error_category", "")
                can_fallback_param = (
                    (use_json_mode or use_reasoning)
                    and idx + 1 < len(attempts)
                    and not getattr(exc, "safety_blocked", False)
                    and not getattr(exc, "config_error", False)
                    and err_cat not in {"safety", "auth", "permission", "quota"}
                    and exc.status == 400
                    and (
                        err_cat == "param_incompatible"
                        or (not err_cat and _looks_like_param_incompatible_text(str(exc)))
                    )
                )
                if can_fallback_param:
                    last_err = exc
                    continue
                raise

            choices = resp.get("choices") or []
            if not choices:
                last_err = ProviderAPIError("OpenAI 兼容接口未返回 choices", retryable=True, error_category="transient")
                if allow_retry and idx + 1 < len(attempts):
                    continue
                raise last_err

            choice0 = choices[0] if isinstance(choices[0], dict) else {}
            msg = choice0.get("message") or {}
            finish = choice0.get("finish_reason")
            native_finish = choice0.get("native_finish_reason")
            refusal = msg.get("refusal")
            raw_content = msg.get("content")
            if isinstance(raw_content, list):
                raw_text = "\n".join(
                    str(p.get("text") or "") for p in raw_content if isinstance(p, dict)
                ).strip()
            else:
                raw_text = str(raw_content or "").strip()

            finish_l = str(finish or "").strip().lower()
            native_l = str(native_finish or "").strip().lower()
            if (
                finish_l in _OPENAI_SAFETY_FINISH_REASONS
                or native_l in _OPENAI_SAFETY_FINISH_REASONS
                or (not raw_text and isinstance(refusal, str) and refusal.strip())
            ):
                raise ProviderAPIError(
                    f"模型因内容安全拒绝输出（finish_reason={finish or native_finish or 'refusal'}）",
                    retryable=False,
                    counts_for_circuit=False,
                    safety_blocked=True,
                    error_category="safety",
                )

            if strict_json_object and (
                finish_l in _TRUNCATED_FINISH_REASONS or native_l in _TRUNCATED_FINISH_REASONS
            ):
                raise ProviderAPIError(
                    f"模型规划输出被截断（finish_reason={finish or native_finish}）",
                    retryable=False,
                    counts_for_circuit=False,
                    error_category="plan_truncated",
                )

            if not raw_text:
                if strict_json_object:
                    raise ProviderAPIError(
                        f"模型返回空内容（finish_reason={finish}）",
                        retryable=False,
                        counts_for_circuit=False,
                        error_category="invalid_json_structure",
                    )
                last_err = ProviderAPIError(
                    f"模型返回空内容（finish_reason={finish}）",
                    retryable=True,
                    error_category="transient",
                )
                if allow_retry and idx + 1 < len(attempts):
                    continue
                raise last_err
            try:
                data = _extract_strict_json_object(raw_text) if strict_json_object else _extract_json_object(raw_text)
                return JsonGenResult(
                    data=data,
                    elapsed_sec=round(time.perf_counter() - t0, 2),
                    model=model,
                    usage=resp.get("usage") or {},
                )
            except ProviderAPIError as exc:
                if strict_json_object:
                    raise
                last_err = exc
                if allow_retry and idx + 1 < len(attempts):
                    continue
                raise
        raise last_err or ProviderAPIError("OpenAI 兼容接口未能输出合法 JSON")

    async def _generate_json_openai_responses(
        self,
        *,
        system_prompt: str,
        user_prompt: str,
        images: list[Path | str] | None,
        model: str,
        thinking_level: str | None,
        timeout_sec: float,
        allow_retry: bool = True,
        strict_json_object: bool = False,
    ) -> JsonGenResult:
        base = _normalize_openai_v1_base(self.config.vlm.api_base)
        url = f"{base}/responses"
        headers = {
            "Authorization": f"Bearer {self.config.vlm.api_key}",
            "Content-Type": "application/json",
        }

        content_parts: list[dict[str, Any]] = []
        for img_path in images or []:
            data_uri, _, _ = await asyncio.to_thread(_encode_image_data_uri, img_path)
            content_parts.append({"type": "input_image", "image_url": data_uri})
        content_parts.append({"type": "input_text", "text": user_prompt})

        cfg_thinking = (self.config.vlm.thinking_level or "").strip().lower()
        if cfg_thinking == "none":
            effort = None
        elif thinking_level == "auto":
            effort = cfg_thinking if cfg_thinking in VALID_THINKING_LEVELS else "medium"
        else:
            lvl = (thinking_level or "").strip().lower()
            effort = lvl if lvl in VALID_THINKING_LEVELS else None

        payload: dict[str, Any] = {
            "model": model,
            "instructions": system_prompt + "\n\n重要：严格只输出一个合法 JSON 对象，不要包含额外解释文字。",
            "input": [{"role": "user", "content": content_parts}],
            "store": False,
            "stream": False,
        }
        if effort:
            payload["reasoning"] = {"effort": effort}

        t0 = time.perf_counter()
        resp = await self._post_json(
            url,
            headers=headers,
            payload=payload,
            secret=self.config.vlm.api_key,
            proxy=self.config.vlm.proxy,
            timeout_sec=timeout_sec,
            allow_retry=allow_retry,
        )

        text_chunks: list[str] = []
        has_refusal = False
        if isinstance(resp.get("output_text"), str) and resp["output_text"].strip():
            text_chunks.append(resp["output_text"].strip())
        else:
            for item in resp.get("output") or []:
                if not isinstance(item, dict) or item.get("type") != "message":
                    continue
                for part in item.get("content") or []:
                    if not isinstance(part, dict):
                        continue
                    if part.get("type") == "output_text" and isinstance(part.get("text"), str):
                        text_chunks.append(part["text"])
                    elif part.get("type") == "refusal":
                        has_refusal = True
        raw_text = "\n".join(text_chunks).strip()
        inc_reason = str((resp.get("incomplete_details") or {}).get("reason") or "").strip().lower()
        if (resp.get("status") == "incomplete" and inc_reason in _OPENAI_SAFETY_FINISH_REASONS) or (not raw_text and has_refusal):
            raise ProviderAPIError(
                f"Responses 接口因内容安全拒绝输出（reason={inc_reason or 'refusal'}）",
                retryable=False,
                counts_for_circuit=False,
                safety_blocked=True,
                error_category="safety",
            )
        if strict_json_object and (
            str(resp.get("status") or "").strip().lower() == "incomplete"
            or inc_reason in _TRUNCATED_FINISH_REASONS
        ):
            raise ProviderAPIError(
                f"Responses 规划输出被截断（status={resp.get('status')}, reason={inc_reason}）",
                retryable=False,
                counts_for_circuit=False,
                error_category="plan_truncated",
            )
        if not raw_text:
            raise ProviderAPIError("Responses 接口未返回文本内容", retryable=True, error_category="transient")

        data = _extract_strict_json_object(raw_text) if strict_json_object else _extract_json_object(raw_text)
        return JsonGenResult(
            data=data,
            elapsed_sec=round(time.perf_counter() - t0, 2),
            model=model,
            usage=resp.get("usage") or {},
        )

    def resolve_image_model(self, channel: str | None = None, *, for_gif: bool = False) -> str:
        """按口令通道（2.5 / 2.5-flare / 2.6 / 2.6-flare）与当前协议解析最终画师模型 ID。"""
        ch = (channel or "").strip().lower()
        prov = self.config.image.provider
        gif_backend = self.resolve_gif_backend() if for_gif else ""

        if for_gif:
            is_or = gif_backend == "openrouter_images_26"
            gif_default = (
                (self.config.gif.model.strip() if self.config.gif and self.config.gif.model else "")
                or (DEFAULT_OPENROUTER_IMAGE_26_FLARE if is_or else DEFAULT_GIF_API_MODEL)
            )
            if gif_backend not in {"openrouter_images_26", "openai_images_26"}:
                return self.config.image.model
            if ch == "2.6-flare":
                return DEFAULT_OPENROUTER_IMAGE_26_FLARE if is_or else "gpt-image-2.6-flare"
            if ch == "2.6":
                cand = (self.config.image.model_26 or "").strip()
                if cand and "2.6" in cand.lower():
                    if is_or or not cand.lower().startswith("openai/"):
                        return cand
                return DEFAULT_OPENROUTER_IMAGE_26 if is_or else "gpt-image-2.6-sunburst"
            # 2.5 系列不支持原生 GIF，自动使用 2.6 GIF 通道兜底
            return gif_default

        if not ch:
            return self.config.image.model

        # 仅在 GPT Image 系列协议（openrouter_images / openai_images）或用户显式配置了对应槽位时切换，
        # 避免其他厂商（Gemini / 百炼 / Codex CLI）误把 gpt-image-2.5-* 当成模型 ID 导致 404
        is_gpt_image_protocol = prov in {"openrouter_images", "openai_images"}
        is_openrouter = prov == "openrouter_images" or (self.config.image.model or "").startswith("openai/")
        if ch == "2.5":
            if self.config.image.model_25:
                return self.config.image.model_25
            return (DEFAULT_OPENROUTER_IMAGE_25 if is_openrouter else "gpt-image-2.5-sunburst") if is_gpt_image_protocol else self.config.image.model
        if ch == "2.5-flare":
            return (DEFAULT_OPENROUTER_IMAGE_25_FLARE if is_openrouter else "gpt-image-2.5-flare") if is_gpt_image_protocol else self.config.image.model
        if ch == "2.6":
            if self.config.image.model_26:
                return self.config.image.model_26
            return (DEFAULT_OPENROUTER_IMAGE_26 if is_openrouter else "gpt-image-2.6-sunburst") if is_gpt_image_protocol else self.config.image.model
        if ch == "2.6-flare":
            return (DEFAULT_OPENROUTER_IMAGE_26_FLARE if is_openrouter else "gpt-image-2.6-flare") if is_gpt_image_protocol else self.config.image.model
        return self.config.image.model

    def supports_edit_v0(self, model: str | None = None) -> bool:
        """当前画师后端是否支持以 v0 为基底做局部编辑修复（保守白名单）。"""
        prov = (self.config.image.provider or "").strip().lower()
        if prov in {"gemini_native", "openrouter_images", "openai_images"}:
            return True
        if prov == "dashscope_qwen":
            eff_model = (model or self.config.image.model or "").strip().lower()
            return "edit" in eff_model
        return False

    def min_image_timeout_sec(self) -> float:
        """返回当前画师端硬编码超时下限，供 JobBudget 准确计算剩余时间门槛。"""
        prov = (self.config.image.provider or "").strip().lower()
        if prov == "codex_subscription":
            return 300.0
        if prov in {"openrouter_images", "dashscope_qwen", "openai_responses_image"}:
            return 150.0
        return 120.0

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
        preserve_lossless_refs: set[Path] | frozenset[Path] | None = None,
        edit_transport_mode: str = "reference_image",
        edit_state: dict[str, Any] | list[dict[str, Any]] | None = None,
        markup_spec: dict[str, Any] | None = None,
        mask_path: Path | str | None = None,
        source_asset_meta: dict[str, Any] | None = None,
        enabled_advanced_modes: set[str] | frozenset[str] | None = None,
    ) -> ImageGenResult:
        prov = self.config.image.provider
        eff_model = model or self.config.image.model
        validate_edit_transport_request(
            provider=prov,
            model=eff_model,
            edit_transport_mode=edit_transport_mode,
            reference_images=reference_images,
            mask_path=mask_path,
            markup_spec=markup_spec,
            edit_state=edit_state,
            source_asset_meta=source_asset_meta,
            enabled_advanced_modes=enabled_advanced_modes,
        )
        if prov == "gemini_native":
            assert self._gemini_img is not None
            return await self._gemini_img.generate_image(
                prompt=prompt,
                reference_images=reference_images,
                aspect_ratio=aspect_ratio,
                resolution=resolution,
                model=model,
                timeout_sec=timeout_sec,
                before_submit=before_submit,
            )
        if prov == "openai_images":
            return await self._generate_image_openai(
                prompt=prompt,
                reference_images=reference_images,
                aspect_ratio=aspect_ratio,
                resolution=resolution,
                model=eff_model,
                timeout_sec=max(timeout_sec, 120.0),
                before_submit=before_submit,
                preserve_lossless_refs=preserve_lossless_refs,
            )
        if prov == "openrouter_images":
            return await self._generate_image_openrouter(
                prompt=prompt,
                reference_images=reference_images,
                aspect_ratio=aspect_ratio,
                resolution=resolution,
                model=eff_model,
                timeout_sec=max(timeout_sec, 150.0),
                before_submit=before_submit,
                preserve_lossless_refs=preserve_lossless_refs,
                edit_transport_mode=edit_transport_mode,
                markup_spec=markup_spec,
            )
        if prov == "dashscope_qwen":
            return await self._generate_image_dashscope(
                prompt=prompt,
                reference_images=reference_images,
                aspect_ratio=aspect_ratio,
                resolution=resolution,
                model=model or self.config.image.model,
                timeout_sec=max(timeout_sec, 150.0),
                before_submit=before_submit,
            )
        if prov == "codex_subscription":
            from .codex_sub_image import generate_image_via_codex_subscription

            return await generate_image_via_codex_subscription(
                prompt=prompt,
                model=model or self.config.image.model,
                reference_images=reference_images,
                aspect_ratio=aspect_ratio,
                quality=self.config.image.quality,
                codex_path=self.config.image.codex_path,
                codex_home=self.config.image.codex_home,
                proxy=self.config.image.proxy,
                timeout_sec=max(timeout_sec, 300.0),
                before_submit=before_submit,
            )
        if prov == "openai_responses_image":
            return await self._generate_image_openai_responses(
                prompt=prompt,
                reference_images=reference_images,
                aspect_ratio=aspect_ratio,
                resolution=resolution,
                model=model or self.config.image.model,
                timeout_sec=max(timeout_sec, 150.0),
                before_submit=before_submit,
            )
        raise ProviderConfigError(f"未知生图协议：{prov}")

    def resolve_gif_backend(self) -> str:
        """决定本次 GIF 任务应走哪个后端：openrouter_images_26 / openai_images_26 / codex_subscription / ''。"""
        gif_cfg = self.config.gif
        if gif_cfg is not None:
            if gif_cfg.provider == "openrouter_images_26":
                return "openrouter_images_26"
            if gif_cfg.provider == "openai_images_26":
                return "openai_images_26"
            if gif_cfg.provider == "codex_subscription":
                return "codex_subscription"
            if gif_cfg.explicit_configured or gif_cfg.config_error:
                if is_official_endpoint("openrouter_images", gif_cfg.api_base) or (
                    self.config.image.provider == "openrouter_images" and _is_same_origin(self.config.image.api_base, gif_cfg.api_base)
                ):
                    return "openrouter_images_26"
                return "openai_images_26"
        if self.config.image.provider == "openrouter_images":
            return "openrouter_images_26"
        if (
            self.config.image.provider == "openai_images"
            and (self.config.image.model or "").strip().lower().startswith("gpt-image-2.6")
        ):
            return "openai_images_26"
        if self.config.image.provider == "codex_subscription":
            return "codex_subscription"
        return ""

    async def generate_gif(
        self,
        *,
        prompt: str,
        reference_images: list[Path | str] | None = None,
        strategy: str = "layered_motion",
        frame_count: int = 9,
        frame_duration_ms: int = 160,
        aspect_ratio: str = "1:1",
        model: str | None = None,
        timeout_sec: float = 480.0,
        before_submit: Any | None = None,
    ) -> ImageGenResult:
        backend = self.resolve_gif_backend()
        if backend == "openrouter_images_26":
            return await self._generate_gif_openrouter_26(
                prompt=prompt,
                reference_images=reference_images,
                aspect_ratio=aspect_ratio,
                model=model,
                timeout_sec=min(max(timeout_sec, 120.0), 300.0),
                before_submit=before_submit,
            )
        if backend == "openai_images_26":
            return await self._generate_gif_openai_26(
                prompt=prompt,
                reference_images=reference_images,
                frame_count=frame_count,
                frame_duration_ms=frame_duration_ms,
                aspect_ratio=aspect_ratio,
                model=model,
                timeout_sec=min(max(timeout_sec, 120.0), 300.0),
                before_submit=before_submit,
            )
        if backend == "codex_subscription":
            from .codex_sub_image import generate_gif_via_codex_subscription

            return await generate_gif_via_codex_subscription(
                prompt=prompt,
                model=model or self.config.image.model,
                reference_images=reference_images,
                strategy=strategy,
                frame_count=frame_count,
                frame_duration_ms=frame_duration_ms,
                codex_path=self.config.image.codex_path,
                codex_home=self.config.image.codex_home,
                proxy=self.config.image.proxy,
                timeout_sec=max(timeout_sec, 480.0),
                before_submit=before_submit,
            )
        raise ProviderConfigError(
            "当前未配置可用的 GIF 生成后端：请将 gif_provider 设为 openrouter_images_26 / openai_images_26，"
            "或设为 codex_subscription（使用本机已登录的官方 Codex CLI 沙箱合成）。"
        )

    async def _generate_image_openrouter(
        self,
        *,
        prompt: str,
        reference_images: list[Path | str] | None,
        aspect_ratio: str,
        resolution: str,
        model: str,
        timeout_sec: float,
        before_submit: Any | None = None,
        preserve_lossless_refs: set[Path] | frozenset[Path] | None = None,
        edit_transport_mode: str = "reference_image",
        markup_spec: dict[str, Any] | None = None,
    ) -> ImageGenResult:
        base = _normalize_openai_v1_base(self.config.image.api_base or DEFAULT_BASES["openrouter_images"])
        url = f"{base}/images"
        ar = aspect_ratio if aspect_ratio in OPENROUTER_ASPECT_RATIOS else "3:4"
        quality = self._resolve_openai_quality(resolution)
        headers = {
            "Authorization": f"Bearer {self.config.image.api_key}",
            "Content-Type": "application/json",
            "HTTP-Referer": "https://astrbot.app",
            "X-Title": "AstrBot Image Studio",
        }
        payload: dict[str, Any] = {
            "model": model,
            "prompt": prompt,
            "n": 1,
            "aspect_ratio": ar,
            "quality": quality,
            "response_format": "b64_json",
            "output_format": "png",
        }
        mode = (edit_transport_mode or "reference_image").strip().lower()
        if reference_images:
            refs_iter = list(reference_images)[:1] if mode == "markup" else list(reference_images)[:16]
            refs_payload: list[dict[str, Any]] = []
            for img_path in refs_iter:
                keep_png = _is_lossless_ref_path(img_path, preserve_lossless_refs)
                data_uri, _, _ = await asyncio.to_thread(
                    _encode_image_data_uri, img_path, max_side=2048, preserve_lossless_png=keep_png
                )
                refs_payload.append({"type": "image_url", "image_url": {"url": data_uri}})
            payload["input_references"] = refs_payload
        if mode == "markup":
            markup_path = Path(str((markup_spec or {}).get("path") or ""))
            markup_uri = await asyncio.to_thread(_encode_markup_png_data_uri, markup_path, max_side=2048)
            payload["markup"] = {"type": "image_url", "image_url": {"url": markup_uri}}
            payload.pop("image_edit_details", None)

        t0 = time.perf_counter()
        if before_submit is not None:
            await before_submit()
        data = await self._post_json(
            url,
            headers=headers,
            payload=payload,
            secret=self.config.image.api_key,
            proxy=self.config.image.proxy,
            timeout_sec=timeout_sec,
            allow_retry=False,
        )
        items = data.get("data") or []
        if not items or not isinstance(items[0], dict):
            raise ProviderAPIError("OpenRouter 生图接口未返回图像数据")

        first = items[0]
        if first.get("b64_json"):
            img_bytes = base64.b64decode(first["b64_json"])
            mime = _guess_mime_from_bytes(img_bytes, str(first.get("media_type") or "image/png"))
        elif first.get("url"):
            img_bytes, mime = await self._download_bytes(str(first["url"]), proxy=self.config.image.proxy)
        else:
            raise ProviderAPIError("OpenRouter 生图响应缺少 b64_json 或 url")

        return ImageGenResult(
            image_bytes=img_bytes,
            mime_type=mime,
            elapsed_sec=round(time.perf_counter() - t0, 2),
            model=model,
            usage=data.get("usage") or {},
            edit_state=_extract_optional_edit_state(first, data),
        )

    async def _generate_gif_openrouter_26(
        self,
        *,
        prompt: str,
        reference_images: list[Path | str] | None,
        aspect_ratio: str,
        model: str | None,
        timeout_sec: float,
        before_submit: Any | None = None,
    ) -> ImageGenResult:
        gif_cfg = self.config.gif
        if gif_cfg is not None and gif_cfg.config_error:
            raise ProviderConfigError(
                gif_cfg.config_error,
                log_detail=gif_cfg.config_error_log or gif_cfg.config_error,
            )

        api_base = (gif_cfg.api_base if gif_cfg and gif_cfg.api_base else "").rstrip("/")
        if not api_base:
            if (
                gif_cfg is not None
                and gif_cfg.provider == "auto"
                and self.config.image.provider == "openrouter_images"
                and self.config.image.api_base
            ):
                api_base = self.config.image.api_base.rstrip("/")
            else:
                api_base = DEFAULT_BASES["openrouter_images"].rstrip("/")
        api_key = (gif_cfg.api_key if gif_cfg else "").strip()
        if (
            not api_key
            and self.config.image.provider == "openrouter_images"
            and self.config.image.api_key
            and _is_same_origin(self.config.image.api_base, api_base)
        ):
            api_key = self.config.image.api_key
        proxy = gif_cfg.proxy if gif_cfg is not None else self.config.image.proxy
        if not api_key:
            if not is_official_endpoint("openrouter_images", api_base):
                host = _safe_host_for_log(api_base)
                raise ProviderConfigError(
                    "检测到 GIF 端（gif_api_base）使用自定义网关：出于安全考虑，禁止自动复用跨源密钥。"
                    "请在插件设置中为该网关单独填写 gif_api_key（或 gif_env_file_path）。",
                    log_detail=f"GIF 端自定义网关（{host}）缺少独立密钥，已拒绝跨源借用画师密钥。",
                )
            raise ProviderConfigError(
                "尚未配置 OpenRouter 2.6 原生 GIF 的 API Key：请在 AstrBot 插件设置填写 gif_api_key，或配置 OPENROUTER_API_KEY 环境变量。"
            )

        resolved_model = (
            (model or "").strip()
            or (gif_cfg.model.strip() if gif_cfg and gif_cfg.model else "")
            or DEFAULT_OPENROUTER_IMAGE_26_FLARE
        )
        if "2.6" not in resolved_model.lower():
            resolved_model = DEFAULT_OPENROUTER_IMAGE_26_FLARE

        base = _normalize_openai_v1_base(api_base)
        url = f"{base}/images"
        ar = aspect_ratio if aspect_ratio in OPENROUTER_ASPECT_RATIOS else "1:1"
        headers = {
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
            "HTTP-Referer": "https://astrbot.app",
            "X-Title": "AstrBot Image Studio",
        }
        payload: dict[str, Any] = {
            "model": resolved_model,
            "prompt": prompt,
            "n": 1,
            "aspect_ratio": ar,
            "quality": "medium",
            "response_format": "b64_json",
            "output_format": "gif",
        }
        if reference_images:
            refs_payload: list[dict[str, Any]] = []
            for img_path in list(reference_images)[:16]:
                data_uri, _, _ = await asyncio.to_thread(_encode_image_data_uri, img_path, max_side=2048)
                refs_payload.append({"type": "image_url", "image_url": {"url": data_uri}})
            payload["input_references"] = refs_payload

        t0 = time.perf_counter()
        if before_submit is not None:
            await before_submit()
        data = await self._post_json(
            url,
            headers=headers,
            payload=payload,
            secret=api_key,
            proxy=proxy,
            timeout_sec=timeout_sec,
            allow_retry=False,
        )
        items = data.get("data") or []
        if not items or not isinstance(items[0], dict):
            raise ProviderAPIError("OpenRouter 2.6 GIF 接口未返回图像数据")

        first = items[0]
        if first.get("b64_json"):
            gif_bytes = base64.b64decode(first["b64_json"])
        elif first.get("url"):
            gif_bytes, _ = await self._download_bytes(str(first["url"]), proxy=proxy)
        else:
            raise ProviderAPIError("OpenRouter 2.6 GIF 响应缺少 b64_json 或 url")

        _validate_gif_bytes(gif_bytes)
        return ImageGenResult(
            image_bytes=gif_bytes,
            mime_type="image/gif",
            elapsed_sec=round(time.perf_counter() - t0, 2),
            model=resolved_model,
            usage=data.get("usage") or {},
        )

    async def _generate_gif_openai_26(
        self,
        *,
        prompt: str,
        reference_images: list[Path | str] | None,
        frame_count: int,
        frame_duration_ms: int,
        aspect_ratio: str,
        model: str | None,
        timeout_sec: float,
        before_submit: Any | None = None,
    ) -> ImageGenResult:
        gif_cfg = self.config.gif
        if gif_cfg is not None and gif_cfg.config_error:
            raise ProviderConfigError(
                gif_cfg.config_error,
                log_detail=gif_cfg.config_error_log or gif_cfg.config_error,
            )

        api_base = (gif_cfg.api_base if gif_cfg and gif_cfg.api_base else "").rstrip("/")
        if not api_base:
            if (
                gif_cfg is not None
                and gif_cfg.provider == "auto"
                and self.config.image.provider == "openai_images"
                and self.config.image.api_base
            ):
                api_base = self.config.image.api_base.rstrip("/")
            else:
                api_base = DEFAULT_BASES["openai_images"].rstrip("/")
        api_key = (gif_cfg.api_key if gif_cfg else "").strip()
        if (
            not api_key
            and self.config.image.provider == "openai_images"
            and self.config.image.api_key
            and _is_same_origin(self.config.image.api_base, api_base)
        ):
            api_key = self.config.image.api_key
        proxy = gif_cfg.proxy if gif_cfg is not None else self.config.image.proxy
        if not api_key:
            if not is_official_endpoint("openai_images", api_base):
                host = _safe_host_for_log(api_base)
                raise ProviderConfigError(
                    "检测到 GIF 端（gif_api_base）使用自定义网关：出于安全考虑，禁止自动复用跨源密钥。"
                    "请在插件设置中为该网关单独填写 gif_api_key（或 gif_env_file_path）。",
                    log_detail=f"GIF 端自定义网关（{host}）缺少独立密钥，已拒绝跨源借用画师密钥。",
                )
            raise ProviderConfigError(
                "尚未配置 OpenAI Images 2.6 原生 GIF 的 API Key：请在 AstrBot 插件设置填写 gif_api_key，或配置 OPENAI_API_KEY 环境变量。"
            )

        resolved_model = (
            (model or "").strip()
            or (gif_cfg.model.strip() if gif_cfg and gif_cfg.model else "")
            or (
                self.config.image.model.strip()
                if self.config.image.provider == "openai_images"
                and self.config.image.model.strip().lower().startswith("gpt-image-2.6")
                else ""
            )
            or DEFAULT_GIF_API_MODEL
        )
        fc = max(2, min(int(frame_count or 9), 16))
        fd = max(20, min(int(round(int(frame_duration_ms or 200) / 10.0) * 10), 2000))
        base = _normalize_openai_v1_base(api_base)
        t0 = time.perf_counter()

        if reference_images:
            url = f"{base}/images/edits"
            form = aiohttp.FormData()
            form.add_field("model", resolved_model)
            form.add_field("prompt", prompt)
            form.add_field("size", "auto")
            form.add_field("output_format", "gif")
            form.add_field("frame_count", str(fc))
            form.add_field("frame_duration_ms", str(fd))
            for idx, img_path in enumerate(reference_images):
                _, raw_bytes, mime = await asyncio.to_thread(_encode_image_data_uri, img_path, max_side=2048)
                ext = "png" if mime == "image/png" else "jpg"
                field_name = "image[]" if len(reference_images) > 1 or "gpt-image" in resolved_model.lower() else "image"
                form.add_field(field_name, raw_bytes, filename=f"ref_{idx + 1}.{ext}", content_type=mime)

            headers = {"Authorization": f"Bearer {api_key}"}
            timeout = aiohttp.ClientTimeout(total=timeout_sec)
            is_local = _is_loopback_url(url)
            if before_submit is not None:
                await before_submit()
            async with aiohttp.ClientSession(timeout=timeout, trust_env=not is_local) as session:
                async with session.post(
                    url,
                    headers=headers,
                    data=form,
                    proxy=proxy,
                    allow_redirects=False,
                ) as resp:
                    raw = await resp.text()
                    if 300 <= resp.status < 400:
                        raise ProviderAPIError(
                            f"OpenAI Images 2.6 GIF Edit HTTP {resp.status}: 拒绝跟随携带密钥的重定向响应",
                            status=resp.status,
                            retryable=False,
                        )
                    if resp.status >= 400:
                        cls_info = classify_http_error(resp.status, raw)
                        low = raw.lower()
                        if (
                            not cls_info["safety_blocked"]
                            and cls_info["category"] != "auth"
                            and resp.status in (400, 404, 422)
                            and any(
                                k in low for k in ("gif", "output_format", "frame_count", "unsupported", "not supported")
                            )
                        ):
                            raise ProviderAPIError(
                                "当前 OpenAI /images/edits 端点暂不支持原生 GIF 输出（官方仅 /images/generations 支持文生 GIF）；"
                                "如需带参考图「改图 gif」，请将 gif_provider 设为 codex_subscription 使用沙箱分层合成。",
                                status=resp.status,
                                retryable=False,
                                counts_for_circuit=False,
                                error_category="param_incompatible",
                            )
                        raise build_http_api_error(
                            resp.status,
                            raw,
                            secret=api_key,
                            prefix=f"OpenAI Images 2.6 GIF Edit HTTP {resp.status}",
                        )
                    data = json.loads(raw)
        else:
            url = f"{base}/images/generations"
            headers = {
                "Authorization": f"Bearer {api_key}",
                "Content-Type": "application/json",
            }
            payload: dict[str, Any] = {
                "model": resolved_model,
                "prompt": prompt,
                "n": 1,
                "size": "auto",
                "output_format": "gif",
                "frame_count": fc,
                "frame_duration_ms": fd,
            }
            if before_submit is not None:
                await before_submit()
            data = await self._post_json(
                url,
                headers=headers,
                payload=payload,
                secret=api_key,
                proxy=proxy,
                timeout_sec=timeout_sec,
                allow_retry=False,
            )

        items = data.get("data") or []
        if not items or not isinstance(items[0], dict):
            raise ProviderAPIError("OpenAI Images 2.6 GIF 接口未返回图像数据")

        first = items[0]
        if first.get("b64_json"):
            gif_bytes = base64.b64decode(first["b64_json"])
        elif first.get("url"):
            gif_bytes, _ = await self._download_bytes(str(first["url"]), proxy=proxy)
        else:
            raise ProviderAPIError("OpenAI Images 2.6 GIF 响应缺少 b64_json 或 url")

        _validate_gif_bytes(gif_bytes)
        return ImageGenResult(
            image_bytes=gif_bytes,
            mime_type="image/gif",
            elapsed_sec=round(time.perf_counter() - t0, 2),
            model=resolved_model,
            usage=data.get("usage") or {},
        )

    def _resolve_openai_quality(self, resolution: str) -> str:
        q = (self.config.image.quality or "auto").strip().lower()
        if q in {"low", "medium", "high", "xhigh", "max"}:
            return q
        return "high" if (resolution or "").upper() == "2K" else "medium"

    async def _generate_image_openai(
        self,
        *,
        prompt: str,
        reference_images: list[Path | str] | None,
        aspect_ratio: str,
        resolution: str,
        model: str,
        timeout_sec: float,
        before_submit: Any | None = None,
        preserve_lossless_refs: set[Path] | frozenset[Path] | None = None,
    ) -> ImageGenResult:
        base = _normalize_openai_v1_base(self.config.image.api_base)
        size = OPENAI_IMAGE_SIZES.get(aspect_ratio or "3:4", "1024x1536")
        quality = self._resolve_openai_quality(resolution)
        t0 = time.perf_counter()

        if reference_images:
            url = f"{base}/images/edits"
            form = aiohttp.FormData()
            form.add_field("model", model)
            form.add_field("prompt", prompt)
            form.add_field("size", size)
            form.add_field("quality", quality)
            for idx, img_path in enumerate(reference_images):
                keep_png = _is_lossless_ref_path(img_path, preserve_lossless_refs)
                _, raw_bytes, mime = await asyncio.to_thread(
                    _encode_image_data_uri, img_path, max_side=2048, preserve_lossless_png=keep_png
                )
                ext = "png" if mime == "image/png" else "jpg"
                field_name = "image[]" if len(reference_images) > 1 or "gpt-image" in model.lower() else "image"
                form.add_field(field_name, raw_bytes, filename=f"ref_{idx + 1}.{ext}", content_type=mime)

            headers = {"Authorization": f"Bearer {self.config.image.api_key}"}
            timeout = aiohttp.ClientTimeout(total=timeout_sec)
            is_local = _is_loopback_url(url)
            if before_submit is not None:
                await before_submit()
            async with aiohttp.ClientSession(timeout=timeout, trust_env=not is_local) as session:
                async with session.post(
                    url,
                    headers=headers,
                    data=form,
                    proxy=self.config.image.proxy,
                    allow_redirects=False,
                ) as resp:
                    raw = await resp.text()
                    if 300 <= resp.status < 400:
                        raise ProviderAPIError(
                            f"OpenAI Images Edit HTTP {resp.status}: 拒绝跟随携带密钥的重定向响应",
                            status=resp.status,
                            retryable=False,
                        )
                    if resp.status >= 400:
                        raise build_http_api_error(
                            resp.status,
                            raw,
                            secret=self.config.image.api_key,
                            prefix=f"OpenAI Images Edit HTTP {resp.status}",
                        )
                    data = json.loads(raw)
        else:
            url = f"{base}/images/generations"
            headers = {
                "Authorization": f"Bearer {self.config.image.api_key}",
                "Content-Type": "application/json",
            }
            payload: dict[str, Any] = {
                "model": model,
                "prompt": prompt,
                "n": 1,
                "size": size,
                "quality": quality,
            }
            if before_submit is not None:
                await before_submit()
            data = await self._post_json(
                url,
                headers=headers,
                payload=payload,
                secret=self.config.image.api_key,
                proxy=self.config.image.proxy,
                timeout_sec=timeout_sec,
                allow_retry=False,
            )

        items = data.get("data") or []
        if not items or not isinstance(items[0], dict):
            raise ProviderAPIError("OpenAI 生图接口未返回图像数据")

        first = items[0]
        if first.get("b64_json"):
            img_bytes = base64.b64decode(first["b64_json"])
            mime = _guess_mime_from_bytes(img_bytes, "image/png")
        elif first.get("url"):
            img_bytes, mime = await self._download_bytes(str(first["url"]), proxy=self.config.image.proxy)
        else:
            raise ProviderAPIError("OpenAI 生图响应缺少 b64_json 或 url")

        return ImageGenResult(
            image_bytes=img_bytes,
            mime_type=mime,
            elapsed_sec=round(time.perf_counter() - t0, 2),
            model=model,
            usage=data.get("usage") or {},
            edit_state=_extract_optional_edit_state(first, data),
        )

    async def _generate_image_dashscope(
        self,
        *,
        prompt: str,
        reference_images: list[Path | str] | None,
        aspect_ratio: str,
        resolution: str,
        model: str,
        timeout_sec: float,
        before_submit: Any | None = None,
    ) -> ImageGenResult:
        url = _normalize_dashscope_url(self.config.image.api_base)
        headers = {
            "Authorization": f"Bearer {self.config.image.api_key}",
            "Content-Type": "application/json",
        }
        size_map = DASHSCOPE_SIZES_2K if (resolution or "").upper() == "2K" else DASHSCOPE_SIZES_1K
        size = size_map.get(aspect_ratio or "3:4", "960*1280")

        content_parts: list[dict[str, Any]] = []
        for img_path in reference_images or []:
            data_uri, _, _ = await asyncio.to_thread(_encode_image_data_uri, img_path, max_side=2048)
            content_parts.append({"image": data_uri})
        content_parts.append({"text": prompt})

        payload: dict[str, Any] = {
            "model": model,
            "input": {"messages": [{"role": "user", "content": content_parts}]},
            "parameters": {
                "n": 1,
                "size": size,
                "watermark": False,
            },
        }
        t0 = time.perf_counter()
        if before_submit is not None:
            await before_submit()
        resp = await self._post_json(
            url,
            headers=headers,
            payload=payload,
            secret=self.config.image.api_key,
            proxy=self.config.image.proxy,
            timeout_sec=timeout_sec,
            allow_retry=False,
        )

        choices = (resp.get("output") or {}).get("choices") or []
        img_url = ""
        for choice in choices:
            for item in ((choice.get("message") or {}).get("content") or []):
                if isinstance(item, dict) and isinstance(item.get("image"), str) and item["image"].strip():
                    img_url = item["image"].strip()
                    break
            if img_url:
                break
        if not img_url:
            raise ProviderAPIError(f"百炼生图接口未返回图片地址：{str(resp)[:260]}")

        if img_url.startswith("data:image/") and ";base64," in img_url:
            _, _, b64 = img_url.partition(";base64,")
            img_bytes = base64.b64decode(b64)
            mime = _guess_mime_from_bytes(img_bytes, "image/png")
        else:
            img_bytes, mime = await self._download_bytes(img_url, proxy=self.config.image.proxy)

        return ImageGenResult(
            image_bytes=img_bytes,
            mime_type=mime,
            elapsed_sec=round(time.perf_counter() - t0, 2),
            model=model,
            usage=resp.get("usage") or {},
        )

    async def _generate_image_openai_responses(
        self,
        *,
        prompt: str,
        reference_images: list[Path | str] | None,
        aspect_ratio: str,
        resolution: str,
        model: str,
        timeout_sec: float,
        before_submit: Any | None = None,
    ) -> ImageGenResult:
        base = _normalize_openai_v1_base(self.config.image.api_base)
        url = f"{base}/responses"
        headers = {
            "Authorization": f"Bearer {self.config.image.api_key}",
            "Content-Type": "application/json",
        }
        size = OPENAI_IMAGE_SIZES.get(aspect_ratio or "3:4", "1024x1536")
        quality = self._resolve_openai_quality(resolution)

        content_parts: list[dict[str, Any]] = []
        for img_path in reference_images or []:
            data_uri, _, _ = await asyncio.to_thread(_encode_image_data_uri, img_path, max_side=2048)
            content_parts.append({"type": "input_image", "image_url": data_uri})
        content_parts.append({"type": "input_text", "text": prompt})

        payload: dict[str, Any] = {
            "model": model,
            "input": [{"role": "user", "content": content_parts}],
            "tools": [{"type": "image_generation", "size": size, "quality": quality}],
            "store": False,
            "stream": False,
        }
        t0 = time.perf_counter()
        if before_submit is not None:
            await before_submit()
        try:
            resp = await self._post_json(
                url,
                headers=headers,
                payload=payload,
                secret=self.config.image.api_key,
                proxy=self.config.image.proxy,
                timeout_sec=timeout_sec,
                allow_retry=False,
            )
        except ProviderAPIError as exc:
            if isinstance(exc, ProviderConfigError) or getattr(exc, "safety_blocked", False):
                raise
            msg_l = str(exc).lower()
            if exc.status in (400, 403, 404) and any(
                k in msg_l for k in ("unsupported_tool", "image_generation", "不支持此工具")
            ):
                raise ProviderConfigError(
                    "当前 Responses/订阅桥接接口不支持 image_generation 图像生成工具（OpenAI SIWC HTTP 桥接通常仅开放推理/识图）；"
                    "如需继续用 ChatGPT 订阅额度生图，请将 image_provider 设为 codex_subscription（调用本机已登录的官方 Codex CLI）；"
                    "或将 image_provider 设为 gemini_native / openai_images / dashscope_qwen 混搭使用。"
                ) from exc
            raise

        for item in resp.get("output") or []:
            if isinstance(item, dict) and item.get("type") == "image_generation_call" and item.get("result"):
                img_bytes = base64.b64decode(item["result"])
                mime = _guess_mime_from_bytes(img_bytes, "image/png")
                return ImageGenResult(
                    image_bytes=img_bytes,
                    mime_type=mime,
                    elapsed_sec=round(time.perf_counter() - t0, 2),
                    model=model,
                    usage=resp.get("usage") or {},
                )
        raise ProviderAPIError("Responses 接口未返回 image_generation_call 图像结果")
