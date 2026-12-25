"""入站参考图提取与安全重编码模块。

支持：
- 当前消息附带图片
- 引用/回复消息（Reply.chain）中的图片
- 本地路径、file:// URI、base64://、data URL 与 HTTP(S) URL（带体积与超时限制）
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import hashlib
import io
import ipaddress
import os
import socket
import tempfile
from pathlib import Path
from typing import Any, Iterable
from urllib.parse import unquote, urljoin, urlparse, urlsplit

import aiohttp
from PIL import Image as PILImage

PILImage.MAX_IMAGE_PIXELS = 40_000_000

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


def _iter_image_parts_tagged(chain: Iterable) -> list[tuple[Any, bool]]:
    found: list[tuple[Any, bool]] = []
    for part in chain or []:
        cls_name = type(part).__name__
        if (AstrImage is not None and isinstance(part, AstrImage)) or cls_name == "Image":
            found.append((part, False))
        elif (Reply is not None and isinstance(part, Reply)) or cls_name == "Reply":
            nested = getattr(part, "chain", None) or []
            for sub in nested:
                if (AstrImage is not None and isinstance(sub, AstrImage)) or type(sub).__name__ == "Image":
                    found.append((sub, True))
    return found[:MAX_REFS]


def _iter_image_parts(chain: Iterable) -> list:
    return [p for p, _ in _iter_image_parts_tagged(chain)]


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


def _decode_bytes_to_file_with_sha(raw: bytes, dst: Path) -> tuple[Path, str]:
    raw_sha = hashlib.sha256(raw).hexdigest()
    return _decode_bytes_to_file(raw, dst), raw_sha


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


async def _validate_public_http_url(url: str) -> None:
    parts = urlsplit((url or "").strip())
    scheme = parts.scheme.lower()
    if scheme not in {"http", "https"} or parts.username or parts.password:
        raise ReferenceLoadError("参考图链接格式不受支持或包含非法凭据。")
    host = (parts.hostname or "").rstrip(".").lower()
    if not host or host in {"localhost", "localhost.localdomain"} or host.endswith(".localhost"):
        raise ReferenceLoadError("不允许下载内网或受限地址的参考图。")
    try:
        port = parts.port or (443 if scheme == "https" else 80)
    except ValueError as exc:
        raise ReferenceLoadError("参考图链接端口非法。") from exc

    try:
        ipaddress.ip_address(host)
        is_literal_ip = True
    except ValueError:
        is_literal_ip = False

    if is_literal_ip:
        if _is_blocked_ip(host):
            raise ReferenceLoadError("不允许下载内网或受限地址的参考图。")
        return

    loop = asyncio.get_running_loop()
    try:
        infos = await loop.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except OSError as exc:
        raise ReferenceLoadError("无法解析参考图链接主机地址。") from exc
    if not infos:
        raise ReferenceLoadError("无法解析参考图链接主机地址。")
    for info in infos:
        sockaddr = info[4]
        if sockaddr and _is_blocked_ip(str(sockaddr[0])):
            raise ReferenceLoadError("不允许下载内网或受限地址的参考图。")


async def _download_http_image_with_sha(url: str, dst: Path) -> tuple[Path, str]:
    current_url = url
    timeout = aiohttp.ClientTimeout(total=15.0)
    async with aiohttp.ClientSession(timeout=timeout, trust_env=True) as session:
        for _ in range(4):
            await _validate_public_http_url(current_url)
            async with session.get(current_url, allow_redirects=False) as resp:
                if 300 <= resp.status < 400:
                    loc = resp.headers.get("Location")
                    if not loc:
                        raise ReferenceLoadError(f"下载参考图失败（HTTP {resp.status}）。")
                    current_url = urljoin(current_url, loc)
                    continue
                if resp.status >= 400:
                    raise ReferenceLoadError(f"下载参考图失败（HTTP {resp.status}）。")
                chunks: list[bytes] = []
                total = 0
                async for chunk in resp.content.iter_chunked(65536):
                    total += len(chunk)
                    if total > MAX_DOWNLOAD_BYTES:
                        raise ReferenceLoadError("参考图体积超过 15MB 限制。")
                    chunks.append(chunk)
                return await asyncio.to_thread(_decode_bytes_to_file_with_sha, b"".join(chunks), dst)
    raise ReferenceLoadError("参考图链接重定向次数过多。")


async def _download_http_image(url: str, dst: Path) -> Path:
    saved_path, _ = await _download_http_image_with_sha(url, dst)
    return saved_path


async def extract_reference_images_detailed(chain: Iterable, work_dir: Path | None = None) -> list[dict[str, Any]]:
    tagged_parts = _iter_image_parts_tagged(chain)
    if not tagged_parts:
        return []

    target_dir = work_dir or Path(tempfile.mkdtemp(prefix="harness_refs_"))
    target_dir.mkdir(parents=True, exist_ok=True)
    saved: list[dict[str, Any]] = []

    for idx, (part, from_reply) in enumerate(tagged_parts):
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
            try:
                raw_bytes = base64.b64decode(b64, validate=True)
            except (ValueError, binascii.Error) as exc:
                raise ReferenceLoadError("参考图 Base64 数据损坏或无效。") from exc
            saved_path, raw_sha = await asyncio.to_thread(_decode_bytes_to_file_with_sha, raw_bytes, dst)
            saved.append({"path": saved_path, "from_reply": from_reply, "raw_sha256": raw_sha})
            continue
        if raw_val.startswith("data:image/") and ";base64," in raw_val:
            _, _, b64 = raw_val.partition(";base64,")
            try:
                raw_bytes = base64.b64decode(b64.strip(), validate=True)
            except (ValueError, binascii.Error) as exc:
                raise ReferenceLoadError("参考图 Base64 数据损坏或无效。") from exc
            saved_path, raw_sha = await asyncio.to_thread(_decode_bytes_to_file_with_sha, raw_bytes, dst)
            saved.append({"path": saved_path, "from_reply": from_reply, "raw_sha256": raw_sha})
            continue

        local_path = _file_uri_to_path(raw_val)
        if local_path is not None and local_path.is_file():
            raw_local = await asyncio.to_thread(local_path.read_bytes)
            saved_path, raw_sha = await asyncio.to_thread(_decode_bytes_to_file_with_sha, raw_local, dst)
            saved.append({"path": saved_path, "from_reply": from_reply, "raw_sha256": raw_sha})
            continue

        if raw_val.startswith(("http://", "https://")):
            saved_path, raw_sha = await _download_http_image_with_sha(raw_val, dst)
            saved.append({"path": saved_path, "from_reply": from_reply, "raw_sha256": raw_sha})
            continue

        converter = getattr(part, "convert_to_file_path", None)
        if callable(converter):
            try:
                converted = await converter()
                conv_path = _file_uri_to_path(str(converted or "").strip())
                if conv_path is not None and conv_path.is_file():
                    raw_conv = await asyncio.to_thread(conv_path.read_bytes)
                    saved_path, raw_sha = await asyncio.to_thread(_decode_bytes_to_file_with_sha, raw_conv, dst)
                    saved.append({"path": saved_path, "from_reply": from_reply, "raw_sha256": raw_sha})
                    continue
            except Exception:
                pass

    return saved


async def extract_reference_images(chain: Iterable, work_dir: Path | None = None) -> list[Path]:
    items = await extract_reference_images_detailed(chain, work_dir=work_dir)
    return [item["path"] for item in items]
