"""R5 专项回归测试：GIF 更换服务商后密钥绝不发往旧地址（纯离线模拟 HTTP）。"""
from __future__ import annotations

import asyncio
import base64
import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from PIL import Image as PILImage

try:
    from ._loader import ensure_plugin_package
except ImportError:
    from _loader import ensure_plugin_package

ensure_plugin_package()

from astrbot_plugin_image_studio.providers import (  # noqa: E402
    GifProviderConfig,
    ImageProviderConfig,
    ProviderConfigError,
    UnifiedClientConfig,
    UnifiedModelClient,
    VLMProviderConfig,
    build_unified_config_from_plugin_cfg,
)


def _valid_gif_bytes() -> bytes:
    buf = io.BytesIO()
    f1 = PILImage.new("RGB", (16, 16), (255, 80, 80))
    f2 = PILImage.new("RGB", (16, 16), (80, 80, 255))
    f1.save(buf, format="GIF", save_all=True, append_images=[f2], duration=120, loop=0)
    return buf.getvalue()


def _valid_png_bytes() -> bytes:
    buf = io.BytesIO()
    PILImage.new("RGB", (16, 16), (120, 180, 220)).save(buf, format="PNG")
    return buf.getvalue()


class _CaptureSession:
    """拦截 aiohttp.ClientSession.post，记录目标 URL 与凭据配对（不打印鉴权头）。"""

    records: list[dict[str, str]] = []

    def __init__(self, *args, **kwargs):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    def post(self, url, *, headers=None, json=None, data=None, proxy=None, allow_redirects=False):
        auth = ""
        if headers:
            auth = str(headers.get("Authorization") or "")
        bearer = auth.removeprefix("Bearer ").strip()
        self.__class__.records.append(
            {
                "url": str(url),
                "bearer": bearer,
                "kind": "multipart" if data is not None else "json",
            }
        )
        gif_b64 = base64.b64encode(_valid_gif_bytes()).decode("ascii")
        png_b64 = base64.b64encode(_valid_png_bytes()).decode("ascii")
        is_gif = ("/images/edits" in str(url) and data is not None) or (
            isinstance(json, dict) and json.get("output_format") == "gif"
        )
        body = {"data": [{"b64_json": gif_b64 if is_gif else png_b64, "media_type": "image/gif" if is_gif else "image/png"}]}
        return _FakeResponse(200, body)


class _FakeResponse:
    def __init__(self, status: int, body: dict):
        self.status = status
        self._body = body

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    async def text(self):
        return json.dumps(self._body)


class TestR5GifKeyIsolation(unittest.TestCase):
    def setUp(self):
        _CaptureSession.records = []

    def test_01_openai_relay_to_openrouter_official_gif(self):
        cfg = build_unified_config_from_plugin_cfg(
            {
                "vlm_provider": "openai_compat",
                "vlm_api_base": "https://vlm.example.invalid/v1",
                "vlm_api_key": "fake-vlm-key",
                "image_provider": "openai_images",
                "image_api_base": "https://relay-a.example.invalid/v1",
                "image_api_key": "fake-img-relay-a-key",
                "image_model": "gpt-image-2.5-sunburst",
                "gif_provider": "openrouter_images_26",
                "gif_api_base": "",
                "gif_api_key": "fake-gif-openrouter-key",
            }
        )
        client = UnifiedModelClient(cfg)
        with patch("astrbot_plugin_image_studio.providers.aiohttp.ClientSession", _CaptureSession):
            asyncio.run(client.generate_gif(prompt="cat waving"))
            asyncio.run(client.generate_image(prompt="static poster"))

        self.assertEqual(len(_CaptureSession.records), 2)
        gif_rec, img_rec = _CaptureSession.records
        self.assertEqual(gif_rec["url"], "https://openrouter.ai/api/v1/images")
        self.assertEqual(gif_rec["bearer"], "fake-gif-openrouter-key")
        self.assertEqual(img_rec["url"], "https://relay-a.example.invalid/v1/images/generations")
        self.assertEqual(img_rec["bearer"], "fake-img-relay-a-key")

    def test_02_openrouter_relay_to_openai_official_gif_text_and_edit(self):
        cfg = build_unified_config_from_plugin_cfg(
            {
                "vlm_provider": "openai_compat",
                "vlm_api_base": "https://vlm.example.invalid/v1",
                "vlm_api_key": "fake-vlm-key",
                "image_provider": "openrouter_images",
                "image_api_base": "https://relay-or.example.invalid/api/v1",
                "image_api_key": "fake-img-or-relay-key",
                "image_model": "openai/gpt-image-2.6-sunburst",
                "gif_provider": "openai_images_26",
                "gif_api_base": "",
                "gif_api_key": "fake-gif-openai-key",
            }
        )
        client = UnifiedModelClient(cfg)
        self.assertEqual(client.resolve_image_model("2.6", for_gif=True), "gpt-image-2.6-sunburst")
        self.assertEqual(client.resolve_image_model(None, for_gif=True), "gpt-image-2.6-flare")

        with tempfile.TemporaryDirectory() as tmp:
            ref_p = Path(tmp) / "ref.png"
            ref_p.write_bytes(_valid_png_bytes())
            with patch("astrbot_plugin_image_studio.providers.aiohttp.ClientSession", _CaptureSession):
                asyncio.run(client.generate_gif(prompt="cat waving"))
                asyncio.run(client.generate_gif(prompt="cat blinking", reference_images=[ref_p]))

        self.assertEqual(len(_CaptureSession.records), 2)
        gen_rec, edit_rec = _CaptureSession.records
        self.assertEqual(gen_rec["url"], "https://api.openai.com/v1/images/generations")
        self.assertEqual(gen_rec["bearer"], "fake-gif-openai-key")
        self.assertEqual(edit_rec["url"], "https://api.openai.com/v1/images/edits")
        self.assertEqual(edit_rec["bearer"], "fake-gif-openai-key")

    def test_03_same_protocol_custom_relay_explicit_official_with_key_or_env_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            env_f = Path(tmp) / "gif_official.env"
            env_f.write_text("OPENAI_API_KEY=fake-gif-file-key\n", encoding="utf-8")

            for extra in (
                {"gif_api_key": "fake-gif-explicit-key"},
                {"gif_env_file_path": str(env_f)},
            ):
                _CaptureSession.records = []
                cfg = build_unified_config_from_plugin_cfg(
                    {
                        "vlm_provider": "openai_compat",
                        "vlm_api_base": "https://vlm.example.invalid/v1",
                        "vlm_api_key": "fake-vlm-key",
                        "image_provider": "openai_images",
                        "image_api_base": "https://relay-a.example.invalid/v1",
                        "image_api_key": "fake-img-relay-a-key",
                        "gif_provider": "openai_images_26",
                        "gif_api_base": "",
                        **extra,
                    }
                )
                client = UnifiedModelClient(cfg)
                with patch("astrbot_plugin_image_studio.providers.aiohttp.ClientSession", _CaptureSession):
                    asyncio.run(client.generate_gif(prompt="sparkle"))
                self.assertEqual(len(_CaptureSession.records), 1)
                rec = _CaptureSession.records[0]
                self.assertEqual(rec["url"], "https://api.openai.com/v1/images/generations")
                expected_key = extra.get("gif_api_key") or "fake-gif-file-key"
                self.assertEqual(rec["bearer"], expected_key)

    def test_04_auto_with_custom_image_relay_and_separate_gif_cred_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            env_f = Path(tmp) / "gif.env"
            env_f.write_text("OPENAI_API_KEY=fake-gif-file-key\n", encoding="utf-8")
            for extra in (
                {"gif_api_key": "fake-gif-separate-key"},
                {"gif_env_file_path": str(env_f)},
            ):
                _CaptureSession.records = []
                cfg = build_unified_config_from_plugin_cfg(
                    {
                        "vlm_provider": "openai_compat",
                        "vlm_api_base": "https://vlm.example.invalid/v1",
                        "vlm_api_key": "fake-vlm-key",
                        "image_provider": "openai_images",
                        "image_api_base": "https://relay-a.example.invalid/v1",
                        "image_api_key": "fake-img-relay-a-key",
                        "image_model": "gpt-image-2.6-sunburst",
                        "gif_provider": "auto",
                        "gif_api_base": "",
                        **extra,
                    }
                )
                client = UnifiedModelClient(cfg)
                with patch("astrbot_plugin_image_studio.providers.aiohttp.ClientSession", _CaptureSession):
                    with self.assertRaises(ProviderConfigError) as ctx:
                        asyncio.run(client.generate_gif(prompt="cat waving"))
                    self.assertIn("gif_api_base", str(ctx.exception))
                    self.assertNotIn("relay-a.example.invalid", str(ctx.exception))
                    self.assertEqual(_CaptureSession.records, [])
                    # 静态图仍必须正常工作
                    asyncio.run(client.generate_image(prompt="static ok"))
                self.assertEqual(len(_CaptureSession.records), 1)
                self.assertEqual(_CaptureSession.records[0]["url"], "https://relay-a.example.invalid/v1/images/generations")
                self.assertEqual(_CaptureSession.records[0]["bearer"], "fake-img-relay-a-key")

    def test_05_auto_openrouter_and_same_origin_reuse(self):
        # 5a. 官方 OpenRouter + auto（无独立 GIF 配置）
        cfg_or = build_unified_config_from_plugin_cfg(
            {
                "vlm_provider": "openai_compat",
                "vlm_api_base": "https://openrouter.ai/api/v1",
                "vlm_api_key": "fake-or-key",
                "image_provider": "openrouter_images",
                "image_api_base": "https://openrouter.ai/api/v1",
                "gif_provider": "auto",
            }
        )
        client_or = UnifiedModelClient(cfg_or)
        with patch("astrbot_plugin_image_studio.providers.aiohttp.ClientSession", _CaptureSession):
            asyncio.run(client_or.generate_gif(prompt="cat"))
        self.assertEqual(_CaptureSession.records[-1]["url"], "https://openrouter.ai/api/v1/images")
        self.assertEqual(_CaptureSession.records[-1]["bearer"], "fake-or-key")

        # 5b. 同厂商自定义画师中转站 + auto（无独立 GIF 配置）同源复用
        _CaptureSession.records = []
        cfg_relay = build_unified_config_from_plugin_cfg(
            {
                "vlm_provider": "openai_compat",
                "vlm_api_base": "https://vlm.example.invalid/v1",
                "vlm_api_key": "fake-vlm-key",
                "image_provider": "openai_images",
                "image_api_base": "https://relay-same.example.invalid/v1",
                "image_api_key": "fake-same-relay-key",
                "image_model": "gpt-image-2.6-sunburst",
                "gif_provider": "auto",
            }
        )
        client_relay = UnifiedModelClient(cfg_relay)
        with patch("astrbot_plugin_image_studio.providers.aiohttp.ClientSession", _CaptureSession):
            asyncio.run(client_relay.generate_gif(prompt="cat"))
        self.assertEqual(_CaptureSession.records[-1]["url"], "https://relay-same.example.invalid/v1/images/generations")
        self.assertEqual(_CaptureSession.records[-1]["bearer"], "fake-same-relay-key")

    def test_06_explicit_third_party_gif_base_without_key_and_port_mismatch(self):
        with patch.dict(
            os.environ,
            {"OPENAI_API_KEY": "env-openai-key", "OPENROUTER_API_KEY": "env-openrouter-key"},
            clear=True,
        ):
            cfg = build_unified_config_from_plugin_cfg(
                {
                    "vlm_provider": "openai_compat",
                    "vlm_api_base": "https://shared.example.invalid:443/v1",
                    "vlm_api_key": "fake-shared-key",
                    "image_provider": "openai_images",
                    "image_api_base": "https://shared.example.invalid:443/v1",
                    "image_api_key": "fake-shared-key",
                    "gif_provider": "openrouter_images_26",
                    "gif_api_base": "https://shared.example.invalid:8443/api/v1",
                }
            )
            client = UnifiedModelClient(cfg)
            with patch("astrbot_plugin_image_studio.providers.aiohttp.ClientSession", _CaptureSession):
                with self.assertRaises(ProviderConfigError) as ctx:
                    asyncio.run(client.generate_gif(prompt="cat"))
                self.assertNotIn("shared.example.invalid", str(ctx.exception))
                self.assertEqual(_CaptureSession.records, [])
                # 普通静态图依然不受影响
                asyncio.run(client.generate_image(prompt="poster"))
            self.assertEqual(len(_CaptureSession.records), 1)
            self.assertEqual(_CaptureSession.records[0]["bearer"], "fake-shared-key")

    def test_07_direct_send_methods_never_borrow_cross_origin_image_key(self):
        # 即使手工构造 UnifiedClientConfig（config_error 为空），也不允许跨源借用 image.api_key
        cfg_or = UnifiedClientConfig(
            vlm=VLMProviderConfig(provider="openai_compat", api_key="k-vlm", api_base="https://vlm.example.invalid/v1"),
            image=ImageProviderConfig(
                provider="openrouter_images",
                api_key="k-img-relay",
                api_base="https://img-relay.example.invalid/api/v1",
                model="openai/gpt-image-2.6-sunburst",
            ),
            gif=GifProviderConfig(
                provider="openrouter_images_26",
                api_key="",
                api_base="https://other-gif.example.invalid/api/v1",
                config_error="",
            ),
        )
        c_or = UnifiedModelClient(cfg_or)
        with patch("astrbot_plugin_image_studio.providers.aiohttp.ClientSession", _CaptureSession):
            with self.assertRaises(ProviderConfigError):
                asyncio.run(c_or._generate_gif_openrouter_26(prompt="x", reference_images=None, aspect_ratio="1:1", model=None, timeout_sec=30))
        self.assertEqual(_CaptureSession.records, [])

        cfg_oa = UnifiedClientConfig(
            vlm=VLMProviderConfig(provider="openai_compat", api_key="k-vlm", api_base="https://vlm.example.invalid/v1"),
            image=ImageProviderConfig(
                provider="openai_images",
                api_key="k-img-relay",
                api_base="https://img-relay.example.invalid/v1",
                model="gpt-image-2.6-sunburst",
            ),
            gif=GifProviderConfig(
                provider="openai_images_26",
                api_key="",
                api_base="https://other-gif.example.invalid/v1",
                config_error="",
            ),
        )
        c_oa = UnifiedModelClient(cfg_oa)
        with patch("astrbot_plugin_image_studio.providers.aiohttp.ClientSession", _CaptureSession):
            with self.assertRaises(ProviderConfigError):
                asyncio.run(
                    c_oa._generate_gif_openai_26(
                        prompt="x", reference_images=None, frame_count=4, frame_duration_ms=160, aspect_ratio="1:1", model=None, timeout_sec=30
                    )
                )
        self.assertEqual(_CaptureSession.records, [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
