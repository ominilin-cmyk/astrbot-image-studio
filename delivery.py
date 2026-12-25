"""多平台成图与 .pptx 文件交付模块。

规则：
- 微信端（weixin_oc / wechat_native）：图片始终以原图发送（直接传递未压缩本地成品文件），不附加自动 @/引用；.pptx 通过标准 File 组件交付。
- QQ 端（qq_official）：优先发送本地原图；仅当超过 QQ 约 9.5MB 单图上限时做保真压缩；.pptx 通过标准 File 组件交付。
- 其他 AstrBot 平台：直接发送本地成品图片或 .pptx 文件。
"""

from __future__ import annotations

import asyncio
import random
import re
from pathlib import Path
from typing import Iterable

from PIL import Image as PILImage

try:
    from astrbot.api.message_components import File as AstrFile
    from astrbot.api.message_components import Image as AstrImage
    from astrbot.api.message_components import Plain
    from astrbot.core.message.message_event_result import MessageChain
except ImportError:
    AstrFile = None  # type: ignore[assignment]
    AstrImage = None  # type: ignore[assignment]
    Plain = None  # type: ignore[assignment]
    MessageChain = None  # type: ignore[assignment]

QQ_MAX_IMAGE_BYTES = int(9.5 * 1024 * 1024)
MAX_PPTX_BYTES = 20 * 1024 * 1024


class TransportUnavailableError(RuntimeError):
    """提交前确定性通道不可用（未提交至发送后端，不会重复发件）。"""


class DeliveryUnconfirmedError(RuntimeError):
    """成图或文件已进入发送阶段但回执未确认，禁止自动重发或退还额度。"""

ACK_LINES = (
    "收到，正在按视觉规范局部激活、绘制并回检成图，请稍候。",
    "已开始生图流程，成图通过复核后会直接发给你。",
    "收到需求，正在规划构图与色彩并绘制中，请稍等片刻。",
    "画板已就绪，正在起稿绘制与细节回检，稍等一下。",
)

GIF_ACK_LINES = (
    "收到，正在制作循环 GIF 动图，完成后直接发给你。",
    "动图制作中，会比静态生图稍慢一些，请稍候片刻。",
    "已开始制作循环动图，生成后会第一时间发给你。",
    "收到动图需求，正在逐帧合成处理，请稍等一下。",
)

HELP_TEXT = """精画工坊（AstrBot Image Studio v3.1）使用说明：

【触发前提】
- 私聊：直接发送「生图 ...」「改图 ...」或「生图帮助」即可。
- 群聊：必须先 @机器人（或使用唤醒词）再发「生图 / 改图 ...」；查看帮助必须「@机器人 生图帮助」；生成多页 PPT 仅限严格口令「@机器人 生成PPT <主题>」。

1. 通用生图（自动匹配 10 仓视觉知识库；使用 OpenRouter / OpenAI 协议时支持前置 2.5 / 2.6 切换模型通道；镜面/倒影/手部/微缩场景按需启用手性硬算与局部放大复检，仅硬错最多修 1 次）：
   生图 品牌新品发布会海报，主标题「灵感无界・2026 新品品鉴会」，副标题「诚邀莅临・城市设计中心」
   生图 2.5 3:4 窗边看雨的温暖橘猫插画
   生图 2.6 2K 16:9 银发青瞳少女剑士站在暮色海滨天台，日系动漫

2. 可编辑海报（输出可双击改字的 .pptx 文件）：
   在「生图」或「改图」内容里加上「可编辑」或「能编辑」即可，例如：
   生图 春季城市艺术展海报，主题「光影漫步」，要求干净高级可编辑

3. 带参考图生图 / 改图（最多支持 4 张参考图，同样支持前置 2.5 / 2.6 与 1K / 2K，无需手打「[图片]」）：
   - QQ / 支持图文混发的平台：把图片和「改图 ...」/「生图 ...」放在同一条消息里一起发（图片放文字前、中、后任意位置均可；群聊记得 @机器人），或直接「回复/引用」已有图片后再发指令。
   - 微信：先发出图片（或找到聊天里已有的图），再长按/右键「引用」该图片并输入「改图 ...」/「生图 ...」（群聊引用时记得同时 @机器人）。

4. 生成多页可编辑 PPT（仅限严格口令）：
   @机器人 生成PPT 2026春季新品推介方案 6页

5. 生成循环 GIF 动图（支持 OpenRouter / OpenAI 2.6 原生 GIF API 与 Codex CLI 沙箱后端）：
   在「生图」或「改图」内容里加上独立词 gif 即可，例如：
   生图 一只蓝发Q版小猫眨眼摇尾巴 gif
   改图 gif 让角色眨眼睛，头顶呆毛摇晃

6. 续改不重画（刚出图 30 分钟内有效，改字与换色不消耗生图次数且底图不变）：
   改字 标题=秋季音乐节 副标题=周六晚见
   改字 P2 标题=核心亮点 结论=简洁清晰
   换色 暖金（或 黑金 / 深蓝 / 青绿 / 莫兰迪 / 活力橙 / 吉卜力 / 和田三造）
   再来一张（或 续改 重画 整体更明亮一点）

7. 已选作品原地续改与版本回退（管理员开启 `enable_selected_edit` 后生效，基于当前选中版）：
   改这张 <局部修改要求>（单次主动编辑最多 1 次画师提交）
   查看版本 / 恢复上一版 / 选第N版（0 费用切换历史版本）"""

PPT_HELP_TEXT = "请在「@机器人 生成PPT 」后面写明主题或页数要求（例如：@机器人 生成PPT 2026春季新品推介方案 6页）。"


def _compress_gif_for_qq(image_path: Path, max_bytes: int = QQ_MAX_IMAGE_BYTES) -> Path:
    """QQ 端 GIF 超限时保动画降色缩尺，绝不转成单帧 JPEG。"""
    capped = image_path.with_name(f"{image_path.stem}_qq_capped.gif")
    frames_rgba: list[PILImage.Image] = []
    durations: list[int] = []
    with PILImage.open(image_path) as img:
        n_frames = int(getattr(img, "n_frames", 1))
        for idx in range(n_frames):
            img.seek(idx)
            frames_rgba.append(img.convert("RGBA"))
            durations.append(int(img.info.get("duration") or 160))

    for max_side, colors in ((512, 128), (400, 128), (360, 96), (320, 64), (256, 64)):
        out_frames: list[PILImage.Image] = []
        for fr in frames_rgba:
            resized = fr.copy()
            if max(resized.size) > max_side:
                resized.thumbnail((max_side, max_side), PILImage.Resampling.LANCZOS)
            pal = resized.convert("RGB").convert("P", palette=PILImage.Palette.ADAPTIVE, colors=colors)
            out_frames.append(pal)
        if not out_frames:
            break
        out_frames[0].save(
            capped,
            format="GIF",
            save_all=True,
            append_images=out_frames[1:],
            duration=durations,
            loop=0,
            optimize=True,
            disposal=2,
        )
        if capped.is_file() and capped.stat().st_size <= max_bytes:
            return capped
    return capped if capped.is_file() else image_path


def prepare_image_for_platform(image_path: Path, platform: str) -> Path:
    """微信与其他平台原样返回原图；QQ 官方端仅超限时按高质量保真转存（GIF 保持动图不转单帧 JPEG）。"""
    if platform != "qq_official":
        return image_path
    if not image_path.is_file() or image_path.stat().st_size <= QQ_MAX_IMAGE_BYTES:
        return image_path
    if image_path.suffix.lower() == ".gif":
        return _compress_gif_for_qq(image_path, max_bytes=QQ_MAX_IMAGE_BYTES)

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


def _sanitize_file_name(name: str, fallback: str = "演示文稿.pptx") -> str:
    cleaned = re.sub(r'[<>:"/\\|?*\x00-\x1f]+', "_", (name or "").strip())
    if not cleaned:
        cleaned = fallback
    if not cleaned.lower().endswith(".pptx"):
        cleaned += ".pptx"
    return cleaned


async def send_ack(
    event,
    custom_lines: Iterable[str] | None = None,
    *,
    fallback_lines: Iterable[str] = ACK_LINES,
) -> None:
    choices = [s.strip() for s in (custom_lines or ()) if isinstance(s, str) and s.strip()]
    defaults = [s.strip() for s in (fallback_lines or ()) if isinstance(s, str) and s.strip()]
    line = random.choice(choices or defaults or list(ACK_LINES))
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
    ready_path = await asyncio.to_thread(prepare_image_for_platform, image_path, platform)
    components = []
    if caption and Plain is not None:
        components.append(Plain(caption))
    if AstrImage is not None:
        components.append(AstrImage.fromFileSystem(str(ready_path)))
    try:
        if MessageChain is not None and components:
            await event.send(MessageChain(components))
        else:
            await event.send(str(ready_path))
    except DeliveryUnconfirmedError:
        raise
    except Exception as exc:
        raise DeliveryUnconfirmedError(f"图片投递未确认: {type(exc).__name__}") from exc
    return ready_path


async def send_final_file(event, file_path: Path, *, platform: str, file_name: str = "") -> Path:
    """将校验合格的 .pptx 文件通过 AstrBot 标准 File 组件发送至目标聊天。"""
    del platform
    if not file_path.is_file():
        raise FileNotFoundError(f"待发送文件不存在：{file_path}")
    data = await asyncio.to_thread(file_path.read_bytes)
    if not (0 < len(data) <= MAX_PPTX_BYTES):
        raise ValueError("PPTX 文件体积超出 20MB 发送限制")
    if not data.startswith(b"PK\x03\x04"):
        raise ValueError("无效的 PPTX 文件格式")

    safe_name = _sanitize_file_name(file_name or file_path.name)
    try:
        if AstrFile is not None and MessageChain is not None:
            await event.send(MessageChain([AstrFile(name=safe_name, file=str(file_path))]))
        else:
            await event.send(str(file_path))
    except DeliveryUnconfirmedError:
        raise
    except Exception as exc:
        raise DeliveryUnconfirmedError(f"文件投递未确认: {type(exc).__name__}") from exc
    return file_path
