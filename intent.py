"""双端生图/改图与严格 @bot 生成PPT 指令解析器。

支持口令：
1. 生图 <描述>（含「可编辑」或「能编辑」时输出单页可编辑海报 .pptx）
2. 改图 <描述>（需带图或引用原图；含「可编辑」或「能编辑」时输出可编辑海报 .pptx）
3. @bot 生成PPT <主题>（仅限 @bot 空格 生成PPT，大小写均可，其他写法一律放行普通聊天）
4. 生图帮助（私聊直接发「生图帮助」即可；群聊必须「@bot 生图帮助」）
"""

from __future__ import annotations

import re
from dataclasses import dataclass

TRIGGER_RE = re.compile(r"^/?(生图|改图)(?=$|[\s:：])")
PPT_REST_RE = re.compile(r"^生成ppt(?=$|[\s:：,，])(.*)$", re.IGNORECASE | re.DOTALL)
RES_RE = re.compile(r"^(1K|2K)$", re.IGNORECASE)
AR_RE = re.compile(r"^(1:1|3:4|4:3|9:16|16:9)$")
CHANNEL_TOKEN_MAP: dict[str, str] = {
    "2.5": "2.5",
    "image2.5": "2.5",
    "gpt2.5": "2.5",
    "2.5-sunburst": "2.5",
    "2.5s": "2.5",
    "2.5-flare": "2.5-flare",
    "2.5f": "2.5-flare",
    "2.6": "2.6",
    "image2.6": "2.6",
    "gpt2.6": "2.6",
    "2.6-sunburst": "2.6",
    "2.6s": "2.6",
    "2.6-flare": "2.6-flare",
    "2.6f": "2.6-flare",
}
PAGE_COUNT_RE = re.compile(r"(\d{1,2})\s*页")
STYLE_HINT_RE = re.compile(
    r"(?:^|[\s,，;；])风格\s*[:：]\s*([A-Za-z0-9_\-\u4e00-\u9fff]{1,28})",
    re.IGNORECASE,
)
GIF_WORD_RE = re.compile(r"(?<![A-Za-z0-9])gif(?![A-Za-z0-9])", re.IGNORECASE)


def _extract_style_hint(text: str) -> tuple[str | None, str]:
    m = STYLE_HINT_RE.search(text or "")
    if not m:
        return None, (text or "").strip()
    hint = m.group(1).strip()
    cleaned = (text[: m.start()] + " " + text[m.end() :]).strip()
    cleaned = re.sub(r"\s+", " ", cleaned)
    return hint, cleaned

POSTER_MODIFIERS = {"海报", "信息图", "封面", "图解", "poster"}
ANIME_MODIFIERS = {"动漫", "二次元", "插画", "q版", "Q版", "anime"}
EDITABLE_KEYWORDS = ("可编辑", "能编辑")


@dataclass(frozen=True, slots=True)
class ParsedIntent:
    kind: str                       # "help" | "generate" | "edit" | "ppt" | "ppt_help" | "followup"
    prompt: str = ""
    category_hint: str | None = None
    editable_poster: bool = False
    ppt_mode: str = "editable_pptx" # "editable_pptx" | "visual_slide_pptx"
    ppt_pages: int | None = None
    resolution: str | None = None
    aspect_ratio: str | None = None
    style_hint: str | None = None
    output_gif: bool = False
    image_channel: str | None = None
    followup_action: str | None = None  # "edit_text" | "recolor" | "regen" | "edit_selected" | "revert_prev" | "select_version" | "list_versions"
    style_command: str | None = None  # 仅记录从正文移除的画风口令，区别于风格：… 和自动分类
    version_target: int | None = None  # 用于 选第N版 / 切回第N版 / 恢复第N版


def parse_intent(raw_text: str) -> ParsedIntent | None:
    text = (raw_text or "").strip()
    if not text:
        return None
    m = TRIGGER_RE.match(text)
    if not m:
        return None

    cmd = m.group(1)
    rest = text[m.end() :].lstrip(" \t\r\n:：")
    if not rest:
        return None

    category_hint: str | None = None
    resolution: str | None = None
    aspect_ratio: str | None = None
    style_hint: str | None = None
    style_command: str | None = None
    output_gif: bool = False
    image_channel: str | None = None

    tokens_consumed = 0
    while tokens_consumed < 4 and rest:
        parts = rest.split(maxsplit=1)
        head = parts[0].strip()
        tail = parts[1].lstrip() if len(parts) == 2 else ""

        mapped_channel = CHANNEL_TOKEN_MAP.get(head.lower())
        if mapped_channel and image_channel is None:
            image_channel = mapped_channel
            rest = tail
            tokens_consumed += 1
            continue

        if head.lower() == "gif" and not output_gif:
            output_gif = True
            if tail:
                rest = tail
                tokens_consumed += 1
                continue
            break

        if head in POSTER_MODIFIERS and category_hint is None:
            category_hint = "poster"
            if tail:
                if head in {"信息图", "封面", "图解"}:
                    rest = f"{head} {tail}"
                    break
                rest = tail
                tokens_consumed += 1
                continue
            break
        if head in ANIME_MODIFIERS and category_hint is None:
            category_hint = "anime"
            if tail:
                if head in {"q版", "Q版"}:
                    rest = f"{head} {tail}"
                    break
                style_command = head
                rest = tail
                tokens_consumed += 1
                continue
            break
        if RES_RE.match(head) and resolution is None:
            resolution = head.upper()
            rest = tail
            tokens_consumed += 1
            continue
        if AR_RE.match(head) and aspect_ratio is None:
            aspect_ratio = head
            rest = tail
            tokens_consumed += 1
            continue
        break

    rest = rest.strip()
    style_hint, rest = _extract_style_hint(rest)
    if not rest:
        if output_gif and cmd == "改图":
            rest = "将参考图制作成自然可爱的无缝循环 GIF 动图"
        else:
            return None

    if not output_gif and GIF_WORD_RE.search(rest):
        output_gif = True

    editable_poster = any(kw in rest for kw in EDITABLE_KEYWORDS)
    if editable_poster:
        output_gif = False
        if category_hint is None:
            category_hint = "poster"

    if output_gif:
        non_gif_text = re.sub(r"[\s:：,，。.!！?？]+", "", GIF_WORD_RE.sub("", rest))
        if not non_gif_text:
            if cmd == "生图":
                return None
            rest = "将参考图制作成自然可爱的无缝循环 GIF 动图"

    return ParsedIntent(
        kind="edit" if cmd == "改图" else "generate",
        prompt=rest,
        category_hint=category_hint,
        editable_poster=editable_poster,
        resolution=resolution,
        aspect_ratio=aspect_ratio,
        style_hint=style_hint,
        style_command=style_command,
        output_gif=output_gif,
        image_channel=image_channel,
    )


def parse_ppt_command_rest(rest_text: str) -> ParsedIntent | None:
    """解析已经过严格 @bot (空格) 校验后的 生成PPT 文本段。"""
    text = (rest_text or "").strip()
    m = PPT_REST_RE.match(text)
    if not m:
        return None
    body = m.group(1).lstrip(" \t\r\n:：,，").strip()
    style_hint, body = _extract_style_hint(body)
    if not body:
        return ParsedIntent(kind="ppt_help")

    ppt_mode = "visual_slide_pptx" if "整图版" in body else "editable_pptx"
    pages: int | None = None
    pm = PAGE_COUNT_RE.search(body)
    if pm:
        val = int(pm.group(1))
        if ppt_mode == "visual_slide_pptx":
            if 1 <= val <= 15:
                pages = min(val, 6)
        elif 1 <= val <= 15:
            pages = val

    return ParsedIntent(
        kind="ppt",
        prompt=body,
        category_hint="ppt",
        ppt_mode=ppt_mode,
        ppt_pages=pages,
        aspect_ratio="16:9",
        style_hint=style_hint,
    )


_FOLLOWUP_REVERT_PREV_RE = re.compile(r"^/?(?:恢复|回退)上一版$")
_FOLLOWUP_LIST_VERSIONS_RE = re.compile(r"^/?(?:查看版本|版本列表)$")
_FOLLOWUP_SELECT_VERSION_RE = re.compile(r"^/?(?:选|切回|恢复)(?:第\s*([1-9]\d{0,2})\s*版|[vV]([1-9]\d{0,2}))$")
_FOLLOWUP_EDIT_SELECTED_RE = re.compile(r"^/?改这张(?=$|[\s:：])(.*)$", re.DOTALL)
_FOLLOWUP_REGEN_EXACT_RE = re.compile(r"^/?再来一张$")
_FOLLOWUP_REGEN_TWEAK_RE = re.compile(r"^/?续改[\s:：]+重画(?=$|[\s:：])(.*)$", re.DOTALL)
_FOLLOWUP_EDIT_TEXT_RE = re.compile(r"^/?(?:改字|续改)[\s:：]+(.+)$", re.DOTALL)
_FOLLOWUP_RECOLOR_RE = re.compile(r"^/?换色[\s:：]+(.+)$", re.DOTALL)


def parse_followup_intent(raw_text: str) -> ParsedIntent | None:
    """解析 A1 续改口令与第 4 阶段续改/版本回退口令（裸发无后续内容直接放行；整句锚定防误伤聊天）。"""
    text = (raw_text or "").strip()
    if not text:
        return None
    if _FOLLOWUP_REVERT_PREV_RE.fullmatch(text):
        return ParsedIntent(kind="followup", followup_action="revert_prev", prompt="")
    if _FOLLOWUP_LIST_VERSIONS_RE.fullmatch(text):
        return ParsedIntent(kind="followup", followup_action="list_versions", prompt="")
    m_sv = _FOLLOWUP_SELECT_VERSION_RE.fullmatch(text)
    if m_sv:
        target_str = m_sv.group(1) or m_sv.group(2)
        return ParsedIntent(
            kind="followup",
            followup_action="select_version",
            prompt="",
            version_target=int(target_str),
        )
    m_es = _FOLLOWUP_EDIT_SELECTED_RE.match(text)
    if m_es:
        rest = m_es.group(1).lstrip(" \t\r\n:：")
        if not rest:
            return None
        image_channel: str | None = None
        resolution: str | None = None
        tokens_consumed = 0
        while tokens_consumed < 2 and rest:
            parts = rest.split(maxsplit=1)
            head = parts[0].strip()
            tail = parts[1].lstrip() if len(parts) == 2 else ""
            mapped_channel = CHANNEL_TOKEN_MAP.get(head.lower())
            if mapped_channel and image_channel is None:
                image_channel = mapped_channel
                rest = tail
                tokens_consumed += 1
                continue
            if RES_RE.match(head) and resolution is None:
                resolution = head.upper()
                rest = tail
                tokens_consumed += 1
                continue
            break
        rest = rest.strip()
        if not rest:
            return None
        return ParsedIntent(
            kind="followup",
            followup_action="edit_selected",
            prompt=rest,
            resolution=resolution,
            image_channel=image_channel,
        )
    if _FOLLOWUP_REGEN_EXACT_RE.fullmatch(text):
        return ParsedIntent(kind="followup", followup_action="regen", prompt="")
    m_rt = _FOLLOWUP_REGEN_TWEAK_RE.match(text)
    if m_rt:
        return ParsedIntent(kind="followup", followup_action="regen", prompt=m_rt.group(1).strip())
    m_rc = _FOLLOWUP_RECOLOR_RE.match(text)
    if m_rc:
        body = m_rc.group(1).strip()
        return ParsedIntent(kind="followup", followup_action="recolor", prompt=body) if body else None
    m_et = _FOLLOWUP_EDIT_TEXT_RE.match(text)
    if m_et:
        body = m_et.group(1).strip()
        return ParsedIntent(kind="followup", followup_action="edit_text", prompt=body) if body else None
    return None
