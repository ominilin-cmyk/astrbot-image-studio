#!/usr/bin/env python3
"""
视觉提示词与 PPTX 知识库（visual_kb）轻量按需激活路由器（v2.3.0）。

特性：
1. 三道防错配阀门 + 三档硬色彩优先级（用户显色/品牌色 > 点名色板家族 > 风格档案内置色板）；
2. 7 套薄封装内部自洽风格档案（100% MIT 溯源）：强/弱词去重打分、英文整词匹配、平票回退默认档、支持 `风格:xx` 显式指定；
3. 信息图 21 种版式按语义动态路由（移除写死的 bento-grid）；
4. PPT 双模式精准提取对应原仓风格与策略摘要（兼容顶层 summary 为空）；
5. 动漫无参考图与带参考图改图不套商业档案，严格保留原貌/光影保护。
"""

from __future__ import annotations

import json
import re
from functools import lru_cache
from pathlib import Path
from typing import Any

KB_ROOT = Path(__file__).resolve().parent

POSTER_STRONG_TRIGGERS: tuple[str, ...] = (
    "海报", "招商", "促销", "封面", "小红书", "信息图", "长图",
    "banner", "poster", "infographic", "brand",
    "公告", "邀请函", "招新", "招募", "传单", "宣传单", "展板", "易拉宝",
    "主视觉", "kv", "菜单", "价目表", "名片", "logo", "包装设计",
    "电商主图", "详情页", "横幅", "头图", "手账", "知识卡片", "科普图", "flyer", "brochure",
)
POSTER_WEAK_TRIGGERS: tuple[str, ...] = (
    "活动", "宣传", "品牌", "广告", "发布会", "交流会",
)
DESIGN_ACTION_VERBS: tuple[str, ...] = (
    "做一张", "制作一张", "设计", "排版",
)

DOMAIN_TRIGGERS: dict[str, tuple[str, ...]] = {
    "ppt": ("pptx", "ppt", "幻灯片", "演示文稿", "路演", "deck", "slides", "汇报", "方案书", "演讲"),
    "anime": ("二次元", "动漫", "动画", "漫画", "日系", "立绘", "番剧", "赛璐璐", "厚涂", "anime", "manga", "comic", "chibi"),
    "poster": POSTER_STRONG_TRIGGERS + POSTER_WEAK_TRIGGERS,
}

INFOGRAPHIC_MARKERS: tuple[str, ...] = (
    "信息图", "图解", "原理解析", "工作流", "流程图", "架构图", "对比图",
    "漏斗图", "增长漏斗", "路线图", "知识图谱", "速查表", "infographic", "diagram",
)

BRAND_COLOR_MARKERS: tuple[str, ...] = (
    "品牌配色", "品牌色", "vi色", "企业色",
)

EXPLICIT_COLOR_OR_LIGHTING_MARKERS: tuple[str, ...] = (
    "暮色", "雨夜", "紫蓝", "赛博霓虹", "黑金", "水墨留白", "金红", "黑白", "霓虹",
    "黄昏", "月夜", "暖阳", "冷色调", "暖色调", "夕阳", "极光", "青绿", "天水碧",
    "绯红", "绀青", "靛蓝", "莫兰迪", "马卡龙",
)

EXTENDED_WAKE_TRIGGERS: dict[str, tuple[str, ...]] = {
    "mattdesl/dictionary-of-colour-combinations": (
        "和田三造", "sanzo", "复古印刷", "撞色词典",
    ),
    "yeun/open-color": (
        "open-color", "色阶", "单色阶", "图表配色", "数据看板配色",
    ),
    "nextlevelbuilder/ui-ux-pro-max-skill": (
        "app", "saas", "dashboard", "软件", "ui", "界面", "仪表盘", "医疗系统", "金融系统",
    ),
}

# 显式点名 primary 池特色色板家族（避免 Tier 3 跳过 _select_palettes 时误伤）
NAMED_PRIMARY_PALETTE_TRIGGERS: dict[str, tuple[str, ...]] = {
    "ewenme/ghibli": ("吉卜力", "ghibli", "宫崎骏"),
    "karthik/wesanderson": ("韦斯安德森", "韦斯·安德森", "wes anderson", "wesanderson", "布达佩斯大饭店"),
    "BlakeRMills/MetBrewer": ("metbrewer", "大都会名画", "浮世绘配色", "印象派配色", "名画配色"),
    "catppuccin/palette": ("catppuccin",),
}

EXPLICIT_STYLE_RE = re.compile(
    r"(?:^|[\s,，;；])风格\s*[:：]\s*([A-Za-z0-9_\-\u4e00-\u9fff]{1,28})",
    re.IGNORECASE,
)

# 仅用于查询侧的中英同义词检索扩展，绝不修改底层色卡与规则原数据
QUERY_SYNONYM_EXPANSION: dict[str, tuple[str, ...]] = {
    "信息图": ("infographic", "diagram", "architecture", "system design", "workflow", "cool"),
    "工作流": ("infographic", "diagram", "workflow", "system design", "cool"),
    "原理解析": ("infographic", "diagram", "explainer", "education", "cool"),
    "图解": ("infographic", "diagram", "explainer"),
    "商业": ("commerce", "business", "corporate", "luxury", "elegant", "poster", "poster-layout-system"),
    "招商": ("commerce", "business", "corporate", "luxury", "elegant", "poster", "poster-layout-system"),
    "春季": ("warm", "fresh", "spring", "vibrant"),
    "焕新": ("fresh", "vibrant", "clean"),
    "活力": ("vivid", "vibrant", "energetic"),
    "高级": ("luxury", "elegant", "premium"),
    "活动": ("event", "campaign", "poster", "announcement"),
    "发布会": ("event", "launch", "campaign", "poster", "announcement"),
    "交流会": ("event", "campaign", "poster", "announcement"),
    "战斗": ("scene", "story", "action", "illustration"),
    "交锋": ("scene", "story", "action", "illustration"),
    "动作": ("scene", "story", "action", "illustration"),
    "挥舞": ("scene", "story", "action", "illustration"),
    "设定表": ("character-design-sheet", "pose"),
    "三视图": ("character-design-sheet", "pose"),
    "人设图": ("character-design-sheet", "pose"),
    "和田三造": ("sanzo", "combination", "vintage"),
    "复古印刷": ("sanzo", "retro", "vintage", "print"),
    "吉卜力": ("ghibli", "totoro", "ponyo", "spirited"),
    "韦斯安德森": ("wesanderson", "budapest", "moonrise"),
    "韦斯·安德森": ("wesanderson", "budapest", "moonrise"),
}

ACTION_TONE_TRIGGERS: tuple[str, ...] = ("战斗", "交锋", "动作", "挥舞", "斩击", "对决", "激战", "action")


@lru_cache(maxsize=32)
def _load_json_cached(rel_path: str) -> Any:
    return json.loads((KB_ROOT / rel_path).read_text(encoding="utf-8"))


def _expand_query_tokens(prompt_lower: str) -> list[str]:
    tokens: list[str] = []
    for raw_tok in re.findall(r"[\u4e00-\u9fff]{2,}|[a-z0-9\-]+", prompt_lower):
        if len(raw_tok) >= 2:
            tokens.append(raw_tok)
    for zh_key, en_exts in QUERY_SYNONYM_EXPANSION.items():
        if zh_key in prompt_lower:
            tokens.append(zh_key)
            tokens.extend(en_exts)
    seen: set[str] = set()
    uniq: list[str] = []
    for t in tokens:
        if t not in seen:
            seen.add(t)
            uniq.append(t)
    return uniq


def _match_token(tok: str, text_blob: str) -> bool:
    t = tok.strip().lower()
    if not t:
        return False
    if re.fullmatch(r"[a-z0-9\-_]+", t):
        return bool(re.search(rf"(?<![a-z0-9]){re.escape(t)}(?![a-z0-9])", text_blob))
    return t in text_blob


def extract_explicit_style_hint(prompt: str) -> tuple[str | None, str]:
    """从提示词中提取并剥离 `风格:xx` / `风格：xx` 显式指令。"""
    text = prompt or ""
    m = EXPLICIT_STYLE_RE.search(text)
    if not m:
        return None, text.strip()
    hint = m.group(1).strip()
    cleaned = (text[: m.start()] + " " + text[m.end() :]).strip()
    cleaned = re.sub(r"\s+", " ", cleaned)
    return hint, cleaned


def _resolve_profile_by_hint(
    profiles: list[dict[str, Any]],
    hint: str | None,
    domain: str,
) -> dict[str, Any] | None:
    if not hint:
        return None
    hl = hint.strip().lower()
    if not hl:
        return None
    # 先在同赛道精确匹配 profile_id / display_name / aliases
    same_domain = [p for p in profiles if p["domain"] == domain]
    for pool in (same_domain, profiles):
        for p in pool:
            if hl == p["profile_id"].lower() or hl == p["display_name"].lower():
                return p
            if any(hl == a.lower() for a in p.get("aliases") or []):
                return p
    # 再在同赛道做包含匹配（如“蓝图风”命中“蓝图”）
    for p in same_domain:
        if any(a.lower() in hl or hl in a.lower() for a in (p.get("aliases") or []) if len(a) >= 2):
            return p
    return None


def _is_infographic_prompt(prompt_lower: str) -> bool:
    return any(_match_token(m, prompt_lower) for m in INFOGRAPHIC_MARKERS)


def _select_style_profile(
    domain: str,
    prompt_lower: str,
    *,
    has_reference_image: bool,
    explicit_hint: str | None,
    is_infographic: bool,
) -> tuple[dict[str, Any] | None, dict[str, int], str]:
    """强/弱词去重打分选风格档案；平票或低于阈值回退默认档；动漫与带参考图改图不强套商业档案。"""
    if domain == "anime" or has_reference_image:
        return None, {}, "skipped_anime_or_reference_protection"
    if domain == "general":
        return None, {}, "skipped_general_freeform"

    cfg_path = KB_ROOT / "core/style_profiles.json"
    if not cfg_path.is_file():
        return None, {}, "style_profiles_file_missing"

    cfg = _load_json_cached("core/style_profiles.json")
    all_profiles: list[dict[str, Any]] = cfg.get("profiles") or []
    contract = cfg.get("scoring_contract") or {}
    strong_w = int(contract.get("strong_weight", 3))
    weak_w = int(contract.get("weak_weight", 1))
    min_score = int(contract.get("min_score_threshold", 2))

    # 显式指定 `风格:xx` 优先级最高
    explicit_matched = _resolve_profile_by_hint(all_profiles, explicit_hint, domain)
    if explicit_matched is not None:
        return explicit_matched, {explicit_matched["profile_id"]: 99}, f"explicit_style_hint:{explicit_hint}"

    if domain == "poster":
        submode = "infographic" if is_infographic else "poster"
        pool = [p for p in all_profiles if p["domain"] == "poster" and p.get("submode") == submode]
    elif domain == "ppt":
        pool = [p for p in all_profiles if p["domain"] == "ppt"]
    else:
        pool = []

    if not pool:
        return None, {}, "no_profile_for_domain"

    default_prof = next((p for p in pool if p.get("is_default")), pool[0])
    scores: dict[str, int] = {}
    for p in pool:
        s = 0
        for kw in p.get("strong_keywords") or []:
            if _match_token(kw, prompt_lower):
                s += strong_w
        for kw in p.get("weak_keywords") or []:
            if _match_token(kw, prompt_lower):
                s += weak_w
        scores[p["profile_id"]] = s

    max_score = max(scores.values(), default=0)
    if max_score < min_score:
        return default_prof, scores, f"fallback_below_threshold(max={max_score}<{min_score})"

    top_ids = [pid for pid, sc in scores.items() if sc == max_score]
    if len(top_ids) > 1:
        return default_prof, scores, f"fallback_tie({','.join(top_ids)}={max_score})"

    chosen = next(p for p in pool if p["profile_id"] == top_ids[0])
    return chosen, scores, f"keyword_scored({chosen['profile_id']}={max_score})"


def _classify_domain(prompt_lower: str, allowed_domains: set[str] | None = None) -> str:
    allowed = allowed_domains if allowed_domains is not None else {"ppt", "anime", "poster", "general"}
    ppt_score = sum(1 for kw in DOMAIN_TRIGGERS["ppt"] if _match_token(kw, prompt_lower))
    anime_score = sum(1 for kw in DOMAIN_TRIGGERS["anime"] if _match_token(kw, prompt_lower))
    poster_score = (
        sum(3 for kw in POSTER_STRONG_TRIGGERS if _match_token(kw, prompt_lower))
        + sum(1 for kw in POSTER_WEAK_TRIGGERS if _match_token(kw, prompt_lower))
        + (2 if any(_match_token(v, prompt_lower) for v in DESIGN_ACTION_VERBS) else 0)
    )
    if "ppt" in allowed and ppt_score > 0 and ppt_score >= anime_score:
        return "ppt"
    if "anime" in allowed and anime_score > 0:
        return "anime"
    if "poster" in allowed and (poster_score >= 3 or _is_infographic_prompt(prompt_lower)):
        return "poster"
    if "general" in allowed:
        return "general"
    return next(iter(sorted(allowed)), "general")


def _detect_pptx_submode(prompt_lower: str, pptx_mode: str) -> str:
    if pptx_mode in ("visual_slide_pptx", "editable_pptx"):
        return pptx_mode
    editable_kws = ("可编辑", "editable", "换案名", "图文分离", "母版", "文本框", "模板")
    if any(kw in prompt_lower for kw in editable_kws):
        return "editable_pptx"
    return "visual_slide_pptx"


def _score_templates(templates: list[dict[str, Any]], tokens: list[str]) -> list[dict[str, Any]]:
    scored: list[tuple[int, dict[str, Any]]] = []
    for t in templates:
        id_title = f"{t['id']} {t['title']}".lower()
        tags_scenes = " ".join(t.get("tags", []) + t.get("scenes", []) + t.get("styles", [])).lower()
        use_when = f"{t.get('use_when_zh', '')} {t.get('use_when_en', '')}".lower()
        s = 0
        for tok in tokens:
            if _match_token(tok, id_title):
                s += 4
            elif _match_token(tok, tags_scenes):
                s += 3
            elif _match_token(tok, use_when):
                s += 2
        if s > 0:
            scored.append((s, t))
    scored.sort(key=lambda x: x[0], reverse=True)
    return [t for _, t in scored]


def _extract_style_excerpt(entry: dict[str, Any], *, max_chars: int = 240) -> str:
    """兼容顶层 summary 为空的原仓风格条目，从 sections / best_for 抽取精简正向摘要。"""
    raw_sum = str(entry.get("summary") or "").strip()
    if raw_sum:
        return raw_sum[:max_chars]
    secs = entry.get("sections") or {}
    parts: list[str] = []
    for key in ("Design Aesthetic", "Background", "Visual Elements", entry.get("id", "")):
        val = secs.get(key)
        if isinstance(val, str) and val.strip():
            line = re.sub(r"#[0-9A-Fa-f]{6}", "", val)
            line = re.sub(r"\s+", " ", line).strip()
            parts.append(line[:110])
        if len("；".join(parts)) >= max_chars:
            break
    if not parts and entry.get("best_for"):
        bf = entry["best_for"]
        parts.append(", ".join(bf[:4]) if isinstance(bf, list) else str(bf)[:120])
    return "；".join(parts)[:max_chars]


def _select_infographic_layout(comp_mod: dict[str, Any], prompt_lower: str) -> dict[str, Any] | None:
    """按语义从 baoyu_infographic_layouts_20（21 条）动态选出 Top-1 版式，不再写死 bento-grid。"""
    layouts = comp_mod.get("baoyu_infographic_layouts_20") or []
    if not layouts:
        return None
    by_id = {x["id"]: x for x in layouts}
    rules = (_load_json_cached("core/style_profiles.json")).get("infographic_layout_rules") or []

    best_id = "bento-grid"
    best_score = 0
    best_ties: list[str] = []
    for rule in rules:
        lid = rule["id"]
        if lid not in by_id:
            continue
        sc = 0
        for kw in rule.get("strong") or []:
            if _match_token(kw, prompt_lower):
                sc += 3
        for kw in rule.get("weak") or []:
            if _match_token(kw, prompt_lower):
                sc += 1
        if sc > best_score:
            best_score = sc
            best_id = lid
            best_ties = [lid]
        elif sc > 0 and sc == best_score:
            best_ties.append(lid)

    reason = f"semantic_match({best_id}={best_score})" if best_score > 0 else "fallback_default(bento-grid)"
    if len(best_ties) > 1 and "bento-grid" in best_ties:
        best_id = "bento-grid"
        reason = f"tie_fallback_default({','.join(best_ties)}={best_score})"

    chosen = by_id.get(best_id) or layouts[0]
    secs = chosen.get("sections") or {}
    compact_secs: dict[str, str] = {}
    for k in list(secs.keys())[:3]:
        v = str(secs[k] or "")
        v = re.sub(r"#[0-9A-Fa-f]{6}", "", v)
        v = re.sub(r"\s+", " ", v).strip()
        if v:
            compact_secs[k] = v[:140]
    return {
        "id": chosen["id"],
        "summary": _extract_style_excerpt(chosen, max_chars=180),
        "selection_reason": reason,
        "sections": compact_secs,
    }


def _select_templates_for_domain(
    domain: str,
    prompt_lower: str,
    pptx_submode: str,
    *,
    is_infographic: bool,
    style_profile: dict[str, Any] | None,
) -> dict[str, Any]:
    tokens = _expand_query_tokens(prompt_lower)

    if domain == "general":
        return {
            "activated_modules": [],
            "matched_templates": [],
            "qa_checklist": [
                "主体角色/物体与用户原话一致，造型比例、表情神态与互动关系自然完整",
                "画面纯视觉呈现：未擅自添加用户未要求的海报标题、副标题、落款、边框或伪文字水印",
                "构图饱满协调、光影色彩自然贴合题材，无明显肢体/结构/手指/数量穿帮",
            ],
            "single_retry_fix_directions": [
                "若出现用户未要求的海报排版或多余文字：移除所有标题/落款/大面积空白排版区，恢复完整纯视觉画面",
                "若主体特征、数量或肢体结构有穿帮：明确各主体位置、比例与关键部位数量并保持独立清晰轮廓",
                "若画面偏素或脱离原意：还原题材本身应有的自然色彩、环境氛围与材质光影",
            ],
        }

    if domain == "poster":
        styles_mod = _load_json_cached("domains/poster/styles_and_templates.json")
        comp_mod = _load_json_cached("domains/poster/compositions_and_qa.json")
        ranked = _score_templates(styles_mod["gpt_image_2_templates"], tokens)
        if not ranked:
            fallback_id = "infographic-engine" if is_infographic else "poster-layout-system"
            ranked = [
                next(
                    (t for t in styles_mod["gpt_image_2_templates"] if t["id"] == fallback_id),
                    styles_mod["gpt_image_2_templates"][0],
                )
            ]
        elif is_infographic and not any(t["id"] == "infographic-engine" for t in ranked[:2]):
            info_tpl = next((t for t in styles_mod["gpt_image_2_templates"] if t["id"] == "infographic-engine"), None)
            if info_tpl:
                ranked = [info_tpl] + ranked

        top_tpls = [
            {
                "id": t["id"],
                "title": t["title"],
                "guidance": t["guidance"][:3],
                "pitfalls": t["pitfalls"][:3],
            }
            for t in ranked[:2]
        ]
        extra: dict[str, Any] = {}
        if is_infographic or any(t["id"] == "infographic-engine" for t in ranked[:2]):
            picked_layout = _select_infographic_layout(comp_mod, prompt_lower)
            if picked_layout:
                extra["recommended_infographic_layout"] = picked_layout

        return {
            "activated_modules": [
                "core/style_profiles.json",
                "domains/poster/styles_and_templates.json",
                "domains/poster/compositions_and_qa.json",
            ],
            "matched_templates": top_tpls,
            **extra,
            "layout_guidance": comp_mod["impeccable_layout_and_type_guidance"][:2],
            "qa_checklist": comp_mod["qa_checklist"],
            "single_retry_fix_directions": comp_mod["single_retry_fix_directions"],
        }

    if domain == "ppt":
        target_style_id = "corporate"
        if style_profile and style_profile.get("source_refs"):
            target_style_id = str(style_profile["source_refs"][0].get("id") or "corporate")

        vis_mod = _load_json_cached("domains/ppt/visual_slide_styles.json")
        vis_entry = next(
            (s for s in vis_mod["baoyu_slide_styles_17"] if s["id"] == target_style_id),
            vis_mod["baoyu_slide_styles_17"][0],
        )
        style_brief = {
            "id": vis_entry["id"],
            "title": vis_entry["title"],
            "excerpt": _extract_style_excerpt(vis_entry, max_chars=220),
            "do": (vis_entry.get("do") or [])[:3],
            "dont": (vis_entry.get("dont") or [])[:3],
        }

        if pptx_submode == "editable_pptx":
            mod = _load_json_cached("domains/ppt/editable_pptx_specs.json")
            # 按主题关键词从 15 条策略与 25 种版式打分精选，不再硬切片 [:4]
            strat_scored: list[tuple[int, dict[str, Any]]] = []
            for st in mod.get("uiux_slide_strategies_15") or []:
                blob = json.dumps(st, ensure_ascii=False).lower()
                sc = sum(1 for tok in tokens if _match_token(tok, blob))
                strat_scored.append((sc, st))
            strat_scored.sort(key=lambda x: x[0], reverse=True)
            top_strategy = strat_scored[0][1] if strat_scored else None

            layout_scored: list[tuple[int, dict[str, Any]]] = []
            for ly in mod.get("uiux_slide_layouts_25") or []:
                blob = f"{ly.get('layout_name', '')} {ly.get('best_for', '')} {ly.get('content_zones', '')}".lower()
                sc = sum(1 for tok in tokens if _match_token(tok, blob))
                layout_scored.append((sc, ly))
            layout_scored.sort(key=lambda x: x[0], reverse=True)
            rec_layouts = [
                {
                    "layout_name": x.get("layout_name", ""),
                    "content_zones": x.get("content_zones", ""),
                    "grid_columns": x.get("grid_columns", ""),
                }
                for _, x in layout_scored[:3]
            ]

            return {
                "activated_modules": [
                    "core/style_profiles.json",
                    "domains/ppt/editable_pptx_specs.json",
                    "domains/ppt/visual_slide_styles.json",
                ],
                "pptx_submode": "editable_pptx",
                "matched_slide_style": style_brief,
                "matched_strategy": top_strategy,
                "pptx_assembly_contract": mod["pptx_assembly_contract"],
                "recommended_layouts_sample": rec_layouts,
                "conditional_rules": [
                    {"id": r["id"], "title": r["title"], "summary": r["summary"]}
                    for r in mod["hard_rules"]
                ],
                "qa_checklist": mod["qa_checklist"],
            }

        return {
            "activated_modules": [
                "core/style_profiles.json",
                "domains/ppt/visual_slide_styles.json",
            ],
            "pptx_submode": "visual_slide_pptx",
            "matched_slide_style": style_brief,
            "recommended_styles": [style_brief],
            "qa_checklist": vis_mod["qa_checklist"],
        }

    # anime（保持原貌与动态透视强保护，不套商业档案）
    styles_mod = _load_json_cached("domains/anime/styles_and_tones.json")
    comp_mod = _load_json_cached("domains/anime/compositions_identity_qa.json")
    ranked = _score_templates(styles_mod["gpt_image_2_templates"], tokens)
    if not ranked:
        ranked = [
            t for t in styles_mod["gpt_image_2_templates"]
            if t["id"] in ("scene-storytelling", "illustration-art-style")
        ]
    if not any(k in prompt_lower for k in ("设定表", "三视图", "人设图", "character sheet", "pose")):
        ranked = [t for t in ranked if t["id"] != "character-design-sheet"] or ranked

    tone_hints: dict[str, Any] | None = None
    if any(k in prompt_lower for k in ACTION_TONE_TRIGGERS):
        act = next((t for t in styles_mod["baoyu_comic_tones_7"] if t["id"] == "action"), None)
        if act:
            tone_hints = {
                "id": act["id"],
                "summary": act["summary"],
                "lighting_and_composition": {
                    k: act["sections"][k]
                    for k in ("Lighting", "Composition")
                    if k in act["sections"]
                },
            }

    return {
        "activated_modules": ["domains/anime/styles_and_tones.json", "domains/anime/compositions_identity_qa.json"],
        "no_reference_enhancement_principle": comp_mod["no_reference_enhancement_principle"],
        "matched_templates": [
            {"id": t["id"], "title": t["title"], "guidance": t["guidance"][:3], "pitfalls": t["pitfalls"][:3]}
            for t in ranked[:2]
        ],
        **({"activated_tone": tone_hints} if tone_hints else {}),
        "qa_checklist": comp_mod["qa_checklist"],
        "single_retry_fix_directions": comp_mod["single_retry_fix_directions"],
    }


def _fetch_palette_detail(entry: dict[str, Any]) -> dict[str, Any]:
    storage_file = entry["storage_file"]
    data = _load_json_cached(storage_file)
    pid = entry["palette_id"]
    for key in ("palettes", "combinations", "colors"):
        if key in data:
            for p in data[key]:
                if p.get("palette_id") == pid:
                    return p
    return {}


def _materialize_palette(entry: dict[str, Any]) -> dict[str, Any]:
    detail = _fetch_palette_detail(entry)
    item: dict[str, Any] = {
        "palette_id": entry["palette_id"],
        "name": entry["name"],
        "source_repo": entry["source_repo"],
        "license": entry["license"],
        "tier": entry["tier"],
        "lightness_mode": entry["lightness_mode"],
        "preview_hexes": entry["preview_hexes"],
    }
    if detail.get("palette_table"):
        item["palette_table"] = detail["palette_table"]
    elif detail.get("roles"):
        item["roles"] = detail["roles"]
    return item


def _select_palettes(
    domain: str,
    prompt: str,
    prompt_lower: str,
    *,
    has_style_profile: bool = False,
) -> tuple[str, list[dict[str, Any]], int]:
    """三档硬色彩优先级：
    Tier 1: 用户显式品牌配色 / 显式颜色与光影词（保留原枚举名兼容单测）；
    Tier 2: 用户显式点名色板家族（EXTENDED_WAKE_TRIGGERS + NAMED_PRIMARY_PALETTE_TRIGGERS）；
    Tier 3: 风格档案内置色板（跳过色板库检索，防止跨仓拼凑）；
    无档案兜底（如动漫无显色词）: 沿用原 primary 池检索。
    """
    # Tier 1a：品牌配色优先
    if any(m in prompt_lower for m in BRAND_COLOR_MARKERS):
        return "user_explicit_brand_palette_wins", [], 1

    woken_extended_repos: set[str] = set()
    for repo, triggers in EXTENDED_WAKE_TRIGGERS.items():
        if any(_match_token(tr, prompt_lower) for tr in triggers):
            woken_extended_repos.add(repo)

    woken_named_primary_repos: set[str] = set()
    for repo, triggers in NAMED_PRIMARY_PALETTE_TRIGGERS.items():
        if any(_match_token(tr, prompt_lower) for tr in triggers):
            woken_named_primary_repos.add(repo)

    # Tier 1b：显式颜色/光影词（若同时点名传统色/和田三造/特色色板家族，让位给 Tier 2 精准查表）
    explicit_markers = [m for m in EXPLICIT_COLOR_OR_LIGHTING_MARKERS if m in prompt]
    explicit_named_palette = bool(woken_named_primary_repos) or any(
        repo in woken_extended_repos
        for repo in ("mattdesl/dictionary-of-colour-combinations",)
    )
    if explicit_markers and not explicit_named_palette:
        return "user_explicit_color_or_lighting_wins", [], 1

    # Tier 3 快捷路径：命中风格档案且未显式点名任何色板家族时，直接跳过 _select_palettes！
    named_repos = woken_extended_repos | woken_named_primary_repos
    if has_style_profile and not named_repos:
        return "style_profile_palette", [], 3

    idx = _load_json_cached("palettes/palette_index.json")["entries"]
    tokens = _expand_query_tokens(prompt_lower)

    # Tier 2：显式点名色板家族时，优先在被点名仓库内检索
    if named_repos:
        candidates: list[tuple[int, dict[str, Any]]] = []
        fallback_entries: list[dict[str, Any]] = []
        for e in idx:
            if e["source_repo"] not in named_repos:
                continue
            if domain != "general" and domain not in e["allowed_domains"]:
                continue
            if len(fallback_entries) < 2:
                fallback_entries.append(e)
            name_l = e["name"].lower()
            kw_blob = " ".join([name_l, " ".join(e["keywords"]).lower()])
            score = 0
            for tok in tokens:
                if _match_token(tok, kw_blob):
                    score += 3 if _match_token(tok, name_l) else 1
            if score > 0:
                candidates.append((score + 2, e))

        candidates.sort(key=lambda x: x[0], reverse=True)
        picked = [e for _, e in candidates[:2]]
        # 若用户明确点名色板家族（非宽泛的 ui-ux 词）却无细分关键词命中，给该家族 Top-2 代表色板
        is_direct_palette_family = bool(woken_named_primary_repos) or any(
            r != "nextlevelbuilder/ui-ux-pro-max-skill" for r in woken_extended_repos
        )
        if not picked and is_direct_palette_family and fallback_entries:
            picked = fallback_entries[:2]

        if picked:
            return "woken_extended_or_primary_matched", [_materialize_palette(e) for e in picked], 2
        if has_style_profile:
            return "style_profile_palette", [], 3

    # 无风格档案时的常规 primary 池兜底
    if domain == "general":
        return "none_matched_keep_user_brief_clean", [], 0
    candidates = []
    for e in idx:
        if domain not in e["allowed_domains"]:
            continue
        if e["tier"] != "primary":
            continue
        name_l = e["name"].lower()
        kw_blob = " ".join([name_l, " ".join(e["keywords"]).lower()])
        score = 0
        for tok in tokens:
            if _match_token(tok, kw_blob):
                score += 3 if _match_token(tok, name_l) else 1
        if score >= 2:
            candidates.append((score, e))

    candidates.sort(key=lambda x: x[0], reverse=True)
    selected = [_materialize_palette(e) for _, e in candidates[:2]]
    policy = "woken_extended_or_primary_matched" if selected else "none_matched_keep_user_brief_clean"
    return policy, selected, 0


def _compact_profile_for_activation(prof: dict[str, Any] | None) -> dict[str, Any] | None:
    if not prof:
        return None
    return {
        "profile_id": prof["profile_id"],
        "display_name": prof["display_name"],
        "domain": prof["domain"],
        "submode": prof.get("submode", ""),
        "source_refs": prof.get("source_refs") or [],
        "palette_roles": prof.get("palette_roles") or {},
        "color_prompt_zh": prof.get("color_prompt_zh", ""),
        "visual_direction_zh": prof.get("visual_direction_zh", ""),
        "typography_feel_zh": prof.get("typography_feel_zh", ""),
        "pptx_layout_params": prof.get("pptx_layout_params") or {},
        "critic_slop_checks": prof.get("critic_slop_checks") or [],
    }


def _match_optics_trigger(trigger: str, prompt_clean: str, prompt_lower: str) -> bool:
    t = trigger.strip()
    if not t:
        return False
    if t.isascii():
        return bool(re.search(rf"(?<![a-z0-9]){re.escape(t.lower())}(?![a-z0-9])", prompt_lower))
    return t in prompt_clean


def _select_spatial_optics_card(prompt_clean: str, prompt_lower: str) -> dict[str, Any] | None:
    """按需激活精简版空间几何、光学反射、手部握持与软体受力物理核对卡；未命中返回 None。"""
    cfg_path = KB_ROOT / "core/spatial_optics_checklist.json"
    if not cfg_path.is_file():
        return None
    cfg = _load_json_cached("core/spatial_optics_checklist.json")
    cards = cfg.get("cards") or []
    max_active = int(cfg.get("max_active_cards", 3) or 3)

    matched: list[tuple[int, dict[str, Any], list[str]]] = []
    for card in cards:
        if not isinstance(card, dict):
            continue
        hits = [
            kw
            for kw in (card.get("triggers") or [])
            if isinstance(kw, str) and _match_optics_trigger(kw, prompt_clean, prompt_lower)
        ]
        if hits:
            matched.append((len(hits), card, hits))

    if not matched:
        return None

    matched.sort(key=lambda item: (-item[0], str(item[1].get("id", ""))))
    chosen = matched[:max_active]
    planner_rules: list[dict[str, str]] = []
    critic_hard: list[str] = []
    critic_soft: list[str] = []
    matched_ids: list[str] = []
    matched_triggers: dict[str, list[str]] = {}

    for _, card, hits in chosen:
        cid = str(card.get("id") or "")
        title = str(card.get("title") or cid)
        matched_ids.append(cid)
        matched_triggers[cid] = hits[:4]
        guidance = str(card.get("planner_guidance_zh") or "").strip()
        if guidance:
            planner_rules.append({"id": cid, "title": title, "guidance": guidance})
        checks = [str(x).strip() for x in (card.get("critic_checks_zh") or []) if str(x).strip()]
        if str(card.get("severity") or "hard_check") == "soft_check":
            critic_soft.extend(checks)
        else:
            critic_hard.extend(checks)

    return {
        "schema_version": str(cfg.get("schema_version") or "1.0.0"),
        "matched_ids": matched_ids,
        "matched_triggers": matched_triggers,
        "planner_rules": planner_rules,
        "critic_hard_checks": critic_hard,
        "critic_soft_checks": critic_soft,
    }


def match_and_activate(
    prompt: str,
    has_reference_image: bool = False,
    pptx_mode: str = "auto",
    domain_override: str | None = None,
    style_hint: str | None = None,
    allowed_domains: set[str] | None = None,
) -> dict[str, Any]:
    """根据用户提示词按需激活对应赛道、风格档案、色板与单次回检闭环契约。"""
    inline_hint, prompt_no_style = extract_explicit_style_hint(prompt)
    effective_hint = (style_hint or "").strip() or inline_hint
    prompt_clean = (prompt_no_style or prompt).strip()
    prompt_lower = prompt_clean.lower()
    allowed = set(allowed_domains) if allowed_domains is not None else {"poster", "anime", "ppt", "general"}

    hint_is_infographic = False
    if domain_override in ("poster", "anime", "ppt", "general") and domain_override in allowed:
        domain = domain_override
    else:
        domain = _classify_domain(prompt_lower, allowed_domains=allowed)
        if domain == "general" and effective_hint and "poster" in allowed:
            cfg_path = KB_ROOT / "core/style_profiles.json"
            if cfg_path.is_file():
                cfg = _load_json_cached("core/style_profiles.json")
                poster_profiles = [p for p in (cfg.get("profiles") or []) if p.get("domain") == "poster"]
                matched_hint = _resolve_profile_by_hint(poster_profiles, effective_hint, "poster")
                if matched_hint is not None:
                    domain = "poster"
                    if matched_hint.get("submode") == "infographic":
                        hint_is_infographic = True
    pptx_submode = _detect_pptx_submode(prompt_lower, pptx_mode) if domain == "ppt" else ""
    is_infographic = domain == "poster" and (_is_infographic_prompt(prompt_lower) or hint_is_infographic)

    sem = _load_json_cached("core/semantic_understanding.json")
    qa_core = _load_json_cached("core/qa_gate_and_single_retry.json")

    raw_profile, profile_scores, selection_reason = _select_style_profile(
        domain,
        prompt_lower,
        has_reference_image=has_reference_image,
        explicit_hint=effective_hint,
        is_infographic=is_infographic,
    )
    domain_payload = _select_templates_for_domain(
        domain,
        prompt_lower,
        pptx_submode,
        is_infographic=is_infographic,
        style_profile=raw_profile,
    )
    color_policy, selected_palettes, color_tier = _select_palettes(
        domain,
        prompt_clean,
        prompt_lower,
        has_style_profile=raw_profile is not None,
    )
    explicit_color_markers = [m for m in EXPLICIT_COLOR_OR_LIGHTING_MARKERS if m in prompt_clean]
    spatial_optics_card = _select_spatial_optics_card(prompt_clean, prompt_lower)

    if domain == "anime":
        reinforcement_mode = (
            "lock_character_identity_from_reference"
            if has_reference_image
            else "preserve_user_brief_and_perspective"
        )
    elif has_reference_image:
        reinforcement_mode = "preserve_reference_subject_and_style"
    elif domain == "general":
        reinforcement_mode = "natural_brief_enhancement"
    else:
        reinforcement_mode = "structured_brief_enhancement"

    route_confidence = (
        "explicit"
        if (domain_override is not None or bool(effective_hint))
        else ("strong" if domain in ("ppt", "anime", "poster") else "weak")
    )
    candidates: dict[str, list[dict[str, Any]]] = {"style_profiles": [], "infographic_layouts": []}
    if domain == "poster":
        cfg_p = KB_ROOT / "core/style_profiles.json"
        if cfg_p.is_file():
            all_p = (_load_json_cached("core/style_profiles.json").get("profiles") or [])
            submode = "infographic" if is_infographic else "poster"
            candidates["style_profiles"] = [
                {"profile_id": p["profile_id"], "display_name": p.get("display_name", "")}
                for p in all_p
                if p.get("domain") == "poster" and p.get("submode") == submode
            ][:3]
        if is_infographic:
            comp_mod = _load_json_cached("domains/poster/compositions_and_qa.json")
            layouts_raw = comp_mod.get("baoyu_infographic_layouts_21") or []
            candidates["infographic_layouts"] = [
                {"id": x.get("id", ""), "summary": str(x.get("summary") or "")[:40]}
                for x in layouts_raw[:3]
                if isinstance(x, dict) and x.get("id")
            ]

    return {
        "domain": domain,
        "route_confidence": route_confidence,
        "candidates": candidates,
        "has_reference_image": has_reference_image,
        "prompt_reinforcement_mode": reinforcement_mode,
        "color_policy": color_policy,
        "color_priority_tier": color_tier,
        "explicit_color_markers": explicit_color_markers,
        "selected_palettes": selected_palettes,
        "explicit_style_requested": effective_hint or "",
        "style_profile": _compact_profile_for_activation(raw_profile),
        "style_profile_scores": profile_scores,
        "style_selection_reason": selection_reason,
        "hard_rules_active": [
            {"id": r["id"], "title": r["title"]}
            for r in sem["hard_rules"]
        ],
        "domain_payload": domain_payload,
        "spatial_optics_card": spatial_optics_card,
        "universal_qa_checks": qa_core["universal_visual_checks"],
        "retry_policy": {
            "max_retries": qa_core["closed_loop_contract"]["max_retries"],
            "on_retry_exhausted": qa_core["closed_loop_contract"]["on_retry_exhausted"],
        },
    }


_NAMED_COLOR_PRESETS: dict[str, dict[str, str]] = {
    "暖金": {"bg_hex": "#FAFAFA", "card_hex": "#FFFFFF", "title_hex": "#1A1A1A", "body_hex": "#4A5568", "accent_hex": "#C9A227", "secondary_accent_hex": "#2D5A3D", "border_hex": "#E5E7EB", "cover_panel_hex": "#1C1917", "watermark_hex": "#F3F4F6"},
    "黑金": {"bg_hex": "#141418", "card_hex": "#1E1E24", "title_hex": "#F8FAFC", "body_hex": "#CBD5E1", "accent_hex": "#D4AF37", "secondary_accent_hex": "#94A3B8", "border_hex": "#334155", "cover_panel_hex": "#0F172A", "watermark_hex": "#1E293B"},
    "深蓝": {"bg_hex": "#F8FAFC", "card_hex": "#FFFFFF", "title_hex": "#0F172A", "body_hex": "#475569", "accent_hex": "#1D4ED8", "secondary_accent_hex": "#0EA5E9", "border_hex": "#E2E8F0", "cover_panel_hex": "#0F172A", "watermark_hex": "#E2E8F0"},
    "青绿": {"bg_hex": "#F4FAF7", "card_hex": "#FFFFFF", "title_hex": "#0F2922", "body_hex": "#3B5950", "accent_hex": "#0D9488", "secondary_accent_hex": "#D97706", "border_hex": "#D1FAE5", "cover_panel_hex": "#134E4A", "watermark_hex": "#CCFBF1"},
    "莫兰迪": {"bg_hex": "#F5F2EE", "card_hex": "#FCFBF9", "title_hex": "#2D2A26", "body_hex": "#5C564E", "accent_hex": "#8C7A6B", "secondary_accent_hex": "#6B7F8C", "border_hex": "#E5DFD7", "cover_panel_hex": "#3B3530", "watermark_hex": "#EBE5DD"},
    "活力橙": {"bg_hex": "#FFFBF5", "card_hex": "#FFFFFF", "title_hex": "#1C1917", "body_hex": "#57534E", "accent_hex": "#EA580C", "secondary_accent_hex": "#0D9488", "border_hex": "#FED7AA", "cover_panel_hex": "#292524", "watermark_hex": "#FFEDD5"},
}


_PALETTE_QUERY_ALIASES: dict[str, str] = {
    "吉卜力": "ghibli",
    "宫崎骏": "ghibli",
    "和田三造": "sanzo",
    "复古印刷": "sanzo",
    "韦斯安德森": "wesanderson",
    "韦斯·安德森": "wesanderson",
    "布达佩斯大饭店": "budapest",
    "大都会": "metbrewer",
    "莫奈": "monet",
    "浮世绘": "hokusai",
    "赛博": "neon",
    "暗黑": "dark",
    "冷色": "cool",
    "暖色": "warm",
    "极简": "minimal",
}


def resolve_palette_by_name(query: str) -> tuple[dict[str, Any] | None, str]:
    """公开色板/色系查询接口（供续改换色调用）：返回 `(palette_roles_or_palette_dict, matched_label)`。"""
    q = (query or "").strip()
    if not q:
        return None, ""
    ql = q.lower()
    for name, roles in _NAMED_COLOR_PRESETS.items():
        if name in q:
            return dict(roles), name

    alias_terms = [en for zh, en in _PALETTE_QUERY_ALIASES.items() if zh in q]
    if len(ql) < 2 and not alias_terms:
        return None, ""

    search_terms = list(dict.fromkeys([*alias_terms, *([ql] if len(ql) >= 2 else [])]))
    # 回退检索内置 palette_index（真实键为 entries）
    try:
        idx = _load_json_cached("palettes/palette_index.json")
        entries = idx.get("entries") if isinstance(idx, dict) else (idx if isinstance(idx, list) else [])
        if not isinstance(entries, list):
            return None, ""
        # 优先精确/短名匹配，再子串匹配
        best_item: dict[str, Any] | None = None
        for item in entries:
            if not isinstance(item, dict):
                continue
            pid = str(item.get("palette_id") or "").lower()
            nm = str(item.get("name") or "").lower()
            if any(t == pid or t == nm for t in search_terms):
                best_item = item
                break
        if best_item is None:
            for item in entries:
                if not isinstance(item, dict):
                    continue
                kws = " ".join(str(k) for k in (item.get("keywords") or []))
                blob = f"{item.get('name', '')} {item.get('source_repo', '')} {item.get('palette_id', '')} {kws}".lower()
                if any(t in blob for t in search_terms):
                    best_item = item
                    break
        if best_item is not None:
            mat = _materialize_palette(best_item)
            if mat:
                return mat, str(best_item.get("name") or q)
    except Exception:
        pass
    return None, ""
