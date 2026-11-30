"""生图/改图指令解析器（兼容旧别名精画/精改）。

支持格式：
  生图 社区读书会海报，标题「周末共读夜」
  生图 海报 2K 3:4 秋季音乐节主视觉...
  生图 图文分离 春季建筑艺术展海报...
  生图 动漫 16:9 银白长发少女剑士...
  改图 把背景换成雨夜，人物发型服饰不变
  生图帮助
"""

from __future__ import annotations

import re
from dataclasses import dataclass

TRIGGER_RE = re.compile(r"^/?(生图帮助|精画帮助|生图|改图|精画|精改)(?=$|[\s:：])")
RES_RE = re.compile(r"^(1K|2K)$", re.IGNORECASE)
AR_RE = re.compile(r"^(1:1|3:4|4:3|9:16|16:9)$")

POSTER_MODIFIERS = {"海报", "信息图", "封面", "图解", "poster"}
LAYOUT_MODIFIERS = {"图文分离", "模板海报", "零错字", "精准排版", "layout"}
ANIME_MODIFIERS = {"动漫", "二次元", "插画", "q版", "Q版", "anime"}


@dataclass(frozen=True, slots=True)
class ParsedIntent:
    kind: str                       # "help" | "generate" | "edit"
    prompt: str = ""
    category_hint: str | None = None
    force_layout: bool = False
    resolution: str | None = None
    aspect_ratio: str | None = None


def parse_intent(raw_text: str) -> ParsedIntent | None:
    text = (raw_text or "").strip()
    if not text:
        return None
    m = TRIGGER_RE.match(text)
    if not m:
        return None

    cmd = m.group(1)
    if cmd in {"生图帮助", "精画帮助"}:
        return ParsedIntent(kind="help")

    rest = text[m.end() :].lstrip(" \t\r\n:：")
    if not rest:
        return ParsedIntent(kind="help")

    category_hint: str | None = None
    force_layout = False
    resolution: str | None = None
    aspect_ratio: str | None = None

    # 顺序剥离前缀修饰参数（最多检查前 4 个空白分隔词，不误伤正文内容）
    tokens_consumed = 0
    while tokens_consumed < 4 and rest:
        parts = rest.split(maxsplit=1)
        head = parts[0].strip()
        tail = parts[1].lstrip() if len(parts) == 2 else ""

        if head in LAYOUT_MODIFIERS:
            force_layout = True
            category_hint = "poster"
            rest = tail
            tokens_consumed += 1
            continue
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
    if not rest:
        return ParsedIntent(kind="help")

    return ParsedIntent(
        kind="edit" if cmd in {"改图", "精改"} else "generate",
        prompt=rest,
        category_hint=category_hint,
        force_layout=force_layout,
        resolution=resolution,
        aspect_ratio=aspect_ratio,
    )
