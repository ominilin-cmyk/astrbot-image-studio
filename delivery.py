"""多平台成图交付模块。

规则：
- 微信端（wechat_native）：始终以原图发送（直接传递未压缩本地成品文件），不附加自动 @/引用。
- QQ 端（qq_official）：优先发送本地原图；仅当超过 QQ 约 9.5MB 单图上限时做保真压缩。
- 其他 AstrBot 平台：直接发送本地成品文件。
"""

from __future__ import annotations

import random
from pathlib import Path

from PIL import Image as PILImage

try:
    from astrbot.api.message_components import Image as AstrImage
    from astrbot.api.message_components import Plain
    from astrbot.core.message.message_event_result import MessageChain
except ImportError:
    AstrImage = None  # type: ignore[assignment]
    Plain = None  # type: ignore[assignment]
    MessageChain = None  # type: ignore[assignment]

QQ_MAX_IMAGE_BYTES = int(9.5 * 1024 * 1024)

ACK_LINES = (
    "收到，正在规划构图、生成并自检成图，请稍候。",
    "已开始精画流程，成图通过质检后会直接发给你。",
    "收到需求，正在按视觉模板规划并绘制中，请稍等片刻。",
)

HELP_TEXT = """精画工坊（AstrBot Image Studio）使用说明：

1. 通用精画（自动识别海报或二次元，套用单模板规划 + 出图 + 自检精改）：
   精画 社区读书会招新海报，主标题「周末共读夜」，副标题「周六晚七点・城市书房」
   精画 银白长发少女剑士站在夕阳海滨天台，精致日系动漫赛璐璐

2. 可选前缀修饰（支持自由组合：场景 / 分辨率 1K|2K / 画幅 1:1|3:4|4:3|9:16|16:9）：
   精画 海报 2K 3:4 秋季城市音乐节主视觉...
   精画 图文分离 春季建筑艺术展海报，副标题「光影与空间主题特展」  （无字底图 + 本地 HTML/CSS 零错字排版）
   精画 动漫 16:9 夕阳海滨少女...

3. 带参考图创作或定点精改：
   把原图和「精画 ...」/「精改 ...」一起发送，或引用原图后发送指令。"""


def prepare_image_for_platform(image_path: Path, platform: str) -> Path:
    """微信与其他平台原样返回原图；QQ 官方端仅超限时按高质量保真转存。"""
    if platform != "qq_official":
        return image_path
    if not image_path.is_file() or image_path.stat().st_size <= QQ_MAX_IMAGE_BYTES:
        return image_path

    capped = image_path.with_name(f"{image_path.stem}_qq_capped.jpg")
    with PILImage.open(image_path) as img:
        rgb = img.convert("RGB")
        for quality in (92, 85, 78):
            rgb.save(capped, format="JPEG", quality=quality, optimize=True)
            if capped.stat().st_size <= QQ_MAX_IMAGE_BYTES:
                return capped
        rgb.thumbnail((2048, 2048), PILImage.Resampling.LANCZOS)
        rgb.save(capped, format="JPEG", quality=82, optimize=True)
    return capped


async def send_ack(event) -> None:
    line = random.choice(ACK_LINES)
    if MessageChain is not None and Plain is not None:
        await event.send(MessageChain([Plain(line)]))
    else:
        await event.send(event.plain_result(line))


async def send_text(event, text: str) -> None:
    if MessageChain is not None and Plain is not None:
        await event.send(MessageChain([Plain(text)]))
    else:
        await event.send(event.plain_result(text))


async def send_final_image(event, image_path: Path, *, platform: str, caption: str = "") -> Path:
    ready_path = prepare_image_for_platform(image_path, platform)
    components = []
    if caption and Plain is not None:
        components.append(Plain(caption))
    if AstrImage is not None:
        components.append(AstrImage.fromFileSystem(str(ready_path)))
    if MessageChain is not None and components:
        await event.send(MessageChain(components))
    else:
        await event.send(str(ready_path))
    return ready_path
