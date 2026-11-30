"""多平台成图交付模块。

规则：
- 微信端（weixin_oc / wechat_native）：始终以原图发送（直接传递未压缩本地成品文件），不附加自动 @/引用。
- QQ 端（qq_official）：优先发送本地原图；仅当超过 QQ 约 9.5MB 单图上限时做保真压缩。
- 其他 AstrBot 平台：直接发送本地成品文件。
"""

from __future__ import annotations

import random
from pathlib import Path
from typing import Iterable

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
    "已开始生图流程，成图通过质检后会直接发给你。",
    "收到需求，正在按视觉模板规划并绘制中，请稍等片刻。",
    "画板已就绪，正在起稿绘制与细节质检，稍等一下。",
)

HELP_TEXT = """精画工坊（AstrBot Image Studio）使用说明：

【触发前提】
- 私聊：直接发送指令即可。
- 群聊：必须先 @机器人 或触发 AstrBot 唤醒词/前缀，再接下方指令（例如：@机器人 生图 ...）。

1. 通用生图（自动识别海报或二次元，套用单模板规划 + 出图 + 质检精改）：
   生图 品牌新品发布会海报，主标题「灵感无界・2026 新品品鉴会」，副标题「诚邀莅临・城市设计中心」
   生图 银白长发少女剑士站在夕阳海滨天台，精致日系动漫赛璐璐

2. 可选前缀修饰（支持自由组合：场景 / 分辨率 1K|2K / 画幅 1:1|3:4|4:3|9:16|16:9）：
   生图 海报 2K 3:4 秋季城市音乐节主视觉...
   生图 图文分离 春季建筑艺术展海报，副标题「光影与空间主题特展」（无字底图 + 本地 HTML/CSS 零错字排版）
   生图 动漫 16:9 夕阳海滨少女...

3. 带参考图生图 / 改图（最多支持 4 张参考图，无需手打「[图片]」）：
   - QQ / 支持图文混发的平台：把图片和「改图 ...」/「生图 ...」放在同一条消息里一起发（图片放文字前、中、后任意位置均可；群聊记得 @机器人），或直接「回复/引用」已有图片后再发指令。
   - 微信：微信不支持单条图文混发，请先发出图片（或找到聊天里已有的图），再长按/右键「引用」该图片并输入「改图 ...」/「生图 ...」（群聊引用时记得同时 @机器人）。
   示例：改图 把背景换成雪夜，人物发色和服饰不变"""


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


async def send_ack(event, custom_lines: Iterable[str] | None = None) -> None:
    choices = [s.strip() for s in (custom_lines or ()) if isinstance(s, str) and s.strip()]
    line = random.choice(choices or ACK_LINES)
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
