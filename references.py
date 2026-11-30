"""入站参考图提取与安全重编码模块。

支持：
- 当前消息附带图片
- 引用/回复消息（Reply.chain）中的图片
- 本地路径、file:// URI、base64://、data URL 与 HTTP(S) URL（带体积与超时限制）
"""

from __future__ import annotations

import base64
import io
import os
import tempfile
from pathlib import Path
from typing import Iterable
from urllib.parse import unquote, urlparse

import aiohttp
from PIL import Image as PILImage

try:
    from astrbot.api.message_components import Image as AstrImage
    from astrbot.api.message_components import Reply
except ImportError:  # 离线纯单测环境兜底
    AstrImage = None  # type: ignore[assignment]
    Reply = None  # type: ignore[assignment]

MAX_DOWNLOAD_BYTES = 15 * 1024 * 1024
MAX_REFS = 4


class ReferenceLoadError(RuntimeError):
    pass


def _iter_image_parts(chain: Iterable) -> list:
    found: list = []
    for part in chain or []:
        cls_name = type(part).__name__
        if (AstrImage is not None and isinstance(part, AstrImage)) or cls_name == "Image":
            found.append(part)
        elif (Reply is not None and isinstance(part, Reply)) or cls_name == "Reply":
            nested = getattr(part, "chain", None) or []
            for sub in nested:
                if (AstrImage is not None and isinstance(sub, AstrImage)) or type(sub).__name__ == "Image":
                    found.append(sub)
    return found[:MAX_REFS]


def has_empty_reply_without_images(chain: Iterable) -> bool:
    if _iter_image_parts(chain):
        return False
    for part in chain or []:
        cls_name = type(part).__name__
        if (Reply is not None and isinstance(part, Reply)) or cls_name == "Reply":
            if not (getattr(part, "chain", None) or []):
                return True
    return False


def _file_uri_to_path(value: str) -> Path | None:
    if not value:
        return None
    if value.startswith("file://"):
        parsed = urlparse(value)
        raw = unquote(parsed.path or "")
        if os.name == "nt" and raw.startswith("/") and len(raw) >= 3 and raw[2] == ":":
            raw = raw[1:]
        return Path(raw)
    p = Path(value)
    if p.is_file():
        return p
    return None


def _decode_bytes_to_file(raw: bytes, dst: Path) -> Path:
    if len(raw) > MAX_DOWNLOAD_BYTES:
        raise ReferenceLoadError("参考图体积超过 15MB 限制。")
    try:
        with PILImage.open(io.BytesIO(raw)) as img:
            img.load()
            if img.mode not in ("RGB", "RGBA"):
                img = img.convert("RGB")
            dst.parent.mkdir(parents=True, exist_ok=True)
            fmt = "PNG" if img.mode == "RGBA" else "JPEG"
            img.save(dst, format=fmt)
    except Exception as exc:
        raise ReferenceLoadError("参考图格式无法识别或已损坏。") from exc
    return dst


async def _download_http_image(url: str, dst: Path) -> Path:
    timeout = aiohttp.ClientTimeout(total=15.0)
    async with aiohttp.ClientSession(timeout=timeout, trust_env=True) as session:
        async with session.get(url) as resp:
            if resp.status >= 400:
                raise ReferenceLoadError(f"下载参考图失败（HTTP {resp.status}）。")
            chunks: list[bytes] = []
            total = 0
            async for chunk in resp.content.iter_chunked(65536):
                total += len(chunk)
                if total > MAX_DOWNLOAD_BYTES:
                    raise ReferenceLoadError("参考图体积超过 15MB 限制。")
                chunks.append(chunk)
    return _decode_bytes_to_file(b"".join(chunks), dst)


async def extract_reference_images(chain: Iterable, work_dir: Path | None = None) -> list[Path]:
    parts = _iter_image_parts(chain)
    if not parts:
        return []

    target_dir = work_dir or Path(tempfile.mkdtemp(prefix="harness_refs_"))
    target_dir.mkdir(parents=True, exist_ok=True)
    saved: list[Path] = []

    for idx, part in enumerate(parts):
        dst = target_dir / f"in_ref_{idx + 1}.png"
        candidates = [
            getattr(part, "path", None),
            getattr(part, "file", None),
            getattr(part, "url", None),
        ]
        raw_val = next((str(v).strip() for v in candidates if isinstance(v, str) and v.strip()), "")
        if not raw_val:
            continue

        if raw_val.startswith("base64://"):
            b64 = raw_val[len("base64://") :].strip()
            saved.append(_decode_bytes_to_file(base64.b64decode(b64), dst))
            continue
        if raw_val.startswith("data:image/") and ";base64," in raw_val:
            _, _, b64 = raw_val.partition(";base64,")
            saved.append(_decode_bytes_to_file(base64.b64decode(b64.strip()), dst))
            continue

        local_path = _file_uri_to_path(raw_val)
        if local_path is not None and local_path.is_file():
            saved.append(_decode_bytes_to_file(local_path.read_bytes(), dst))
            continue

        if raw_val.startswith(("http://", "https://")):
            saved.append(await _download_http_image(raw_val, dst))
            continue

        converter = getattr(part, "convert_to_file_path", None)
        if callable(converter):
            try:
                converted = await converter()
                conv_path = _file_uri_to_path(str(converted or "").strip())
                if conv_path is not None and conv_path.is_file():
                    saved.append(_decode_bytes_to_file(conv_path.read_bytes(), dst))
                    continue
            except Exception:
                pass

    return saved
