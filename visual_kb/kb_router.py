#!/usr/bin/env python3
"""
视觉提示词与 PPTX 知识库（visual_prompt_kb）轻量按需激活路由器。
实现三道防错配阀门 + 双模式 PPT 路由 + 单次回检闭环契约。
"""

from __future__ import annotations

import json
import re
from functools import lru_cache
from pathlib import Path
from typing import Any

KB_ROOT = Path(__file__).resolve().parent

DOMAIN_TRIGGERS: dict[str, tuple[str, ...]] = {
    "ppt": ("pptx", "ppt", "幻灯片", "演示文稿", "路演", "deck", "slides", "汇报", "方案书", "演讲"),
    "anime": ("二次元", "动漫", "动画", "漫画", "日系", "立绘", "番剧", "赛璐璐", "厚涂", "anime", "manga", "comic", "chibi"),
    "poster": ("海报", "招商", "促销", "活动", "宣传", "封面", "小红书", "信息图", "长图", "banner", "poster", "infographic", "brand"),
}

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
    # 去重保序
    seen: set[str] = set()
    uniq: list[str] = []
    for t in tokens:
        if t not in seen:
            seen.add(t)
            uniq.append(t)
    return uniq


def _match_token(tok: str, text_blob: str) -> bool:
    if re.fullmatch(r"[a-z0-9\-]+", tok):
        return bool(re.search(rf"(?<![a-z0-9]){re.escape(tok)}(?![a-z0-9])", text_blob))
    return tok in text_blob


def _classify_domain(prompt_lower: str) -> str:
    scores = {
        d: sum(1 for kw in kws if _match_token(kw, prompt_lower))
        for d, kws in DOMAIN_TRIGGERS.items()
    }
    if scores["ppt"] > 0 and scores["ppt"] >= scores["anime"]:
        return "ppt"
    if scores["anime"] > 0:
        return "anime"
    return "poster"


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


def _select_templates_for_domain(domain: str, prompt_lower: str, pptx_submode: str) -> dict[str, Any]:
    tokens = _expand_query_tokens(prompt_lower)

    if domain == "poster":
        styles_mod = _load_json_cached("domains/poster/styles_and_templates.json")
        comp_mod = _load_json_cached("domains/poster/compositions_and_qa.json")
        ranked = _score_templates(styles_mod["gpt_image_2_templates"], tokens)
        if not ranked:
            ranked = [
                next(
                    (t for t in styles_mod["gpt_image_2_templates"] if t["id"] == "poster-layout-system"),
                    styles_mod["gpt_image_2_templates"][0],
                )
            ]
        top_tpls = [
            {
                "id": t["id"],
                "title": t["title"],
                "guidance": t["guidance"][:4],
                "pitfalls": t["pitfalls"][:4],
            }
            for t in ranked[:2]
        ]
        extra: dict[str, Any] = {}
        if any(t["id"] == "infographic-engine" for t in ranked[:2]):
            bento = next((x for x in comp_mod["baoyu_infographic_layouts_20"] if x["id"] == "bento-grid"), None)
            if bento:
                extra["recommended_infographic_layout"] = {
                    "id": bento["id"],
                    "summary": bento["summary"],
                    "sections": bento["sections"],
                }
        return {
            "activated_modules": ["domains/poster/styles_and_templates.json", "domains/poster/compositions_and_qa.json"],
            "matched_templates": top_tpls,
            **extra,
            "layout_guidance": comp_mod["impeccable_layout_and_type_guidance"][:3],
            "qa_checklist": comp_mod["qa_checklist"],
            "single_retry_fix_directions": comp_mod["single_retry_fix_directions"],
        }

    if domain == "ppt":
        if pptx_submode == "editable_pptx":
            mod = _load_json_cached("domains/ppt/editable_pptx_specs.json")
            return {
                "activated_modules": ["domains/ppt/editable_pptx_specs.json"],
                "pptx_submode": "editable_pptx",
                "pptx_assembly_contract": mod["pptx_assembly_contract"],
                "recommended_layouts_sample": [
                    {"layout_name": x["layout_name"], "content_zones": x["content_zones"], "grid_columns": x["grid_columns"]}
                    for x in mod["uiux_slide_layouts_25"][:4]
                ],
                "conditional_rules": [
                    {"id": r["id"], "title": r["title"], "summary": r["summary"]}
                    for r in mod["hard_rules"]
                ],
                "qa_checklist": mod["qa_checklist"],
            }
        mod = _load_json_cached("domains/ppt/visual_slide_styles.json")
        return {
            "activated_modules": ["domains/ppt/visual_slide_styles.json"],
            "pptx_submode": "visual_slide_pptx",
            "recommended_styles": [
                {"id": s["id"], "title": s["title"], "summary": s["summary"], "do": s["do"][:3], "dont": s["dont"][:3]}
                for s in mod["baoyu_slide_styles_17"][:2]
            ],
            "qa_checklist": mod["qa_checklist"],
        }

    # anime
    styles_mod = _load_json_cached("domains/anime/styles_and_tones.json")
    comp_mod = _load_json_cached("domains/anime/compositions_identity_qa.json")
    ranked = _score_templates(styles_mod["gpt_image_2_templates"], tokens)
    if not ranked:
        ranked = [
            t for t in styles_mod["gpt_image_2_templates"]
            if t["id"] in ("scene-storytelling", "illustration-art-style")
        ]
    # 除非用户显式要求设定表/三视图，否则不混入 character-design-sheet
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
    if "palettes" in data:
        for p in data["palettes"]:
            if p.get("palette_id") == pid:
                return p
    if "combinations" in data:
        for p in data["combinations"]:
            if p.get("palette_id") == pid:
                return p
    if "colors" in data:
        for p in data["colors"]:
            if p.get("palette_id") == pid:
                return p
    return {}


def _select_palettes(domain: str, prompt: str, prompt_lower: str) -> tuple[str, list[dict[str, Any]]]:
    # 阀门 3a：用户明确要求品牌配色时，直接交由品牌规则，不强塞第三方色板
    if any(m in prompt_lower for m in BRAND_COLOR_MARKERS):
        return "user_explicit_brand_palette_wins", []

    idx = _load_json_cached("palettes/palette_index.json")["entries"]

    # 阀门 2：确定被显式唤醒的扩展仓
    woken_extended_repos: set[str] = set()
    for repo, triggers in EXTENDED_WAKE_TRIGGERS.items():
        if any(_match_token(tr, prompt_lower) for tr in triggers):
            woken_extended_repos.add(repo)

    # 阀门 3b：检测用户是否已显式指定光影/配色
    explicit_markers = [m for m in EXPLICIT_COLOR_OR_LIGHTING_MARKERS if m in prompt]
    explicit_named_palette = any(
        repo in woken_extended_repos for repo in ("mattdesl/dictionary-of-colour-combinations",)
    )

    if explicit_markers and not explicit_named_palette:
        return "user_explicit_color_or_lighting_wins", []

    # 阀门 1 & 2：赛道准入过滤 + 主备池筛选 + 中英检索扩展
    tokens = _expand_query_tokens(prompt_lower)
    candidates: list[tuple[int, dict[str, Any]]] = []
    for e in idx:
        if domain not in e["allowed_domains"]:
            continue
        if e["tier"] != "primary" and e["source_repo"] not in woken_extended_repos:
            continue

        name_l = e["name"].lower()
        kw_blob = " ".join([name_l, " ".join(e["keywords"]).lower()])
        score = 0
        for tok in tokens:
            if _match_token(tok, kw_blob):
                score += 3 if _match_token(tok, name_l) else 1
        if e["source_repo"] in woken_extended_repos and score > 0:
            score += 2
        if score >= 2:
            candidates.append((score, e))

    candidates.sort(key=lambda x: x[0], reverse=True)
    selected: list[dict[str, Any]] = []
    for _, e in candidates[:2]:
        detail = _fetch_palette_detail(e)
        item: dict[str, Any] = {
            "palette_id": e["palette_id"],
            "name": e["name"],
            "source_repo": e["source_repo"],
            "license": e["license"],
            "tier": e["tier"],
            "lightness_mode": e["lightness_mode"],
            "preview_hexes": e["preview_hexes"],
        }
        if detail.get("palette_table"):
            item["palette_table"] = detail["palette_table"]
        elif detail.get("roles"):
            item["roles"] = detail["roles"]
        selected.append(item)

    policy = "woken_extended_or_primary_matched" if selected else "none_matched_keep_user_brief_clean"
    return policy, selected


def match_and_activate(
    prompt: str,
    has_reference_image: bool = False,
    pptx_mode: str = "auto",
    domain_override: str | None = None,
) -> dict[str, Any]:
    """根据用户提示词按需激活对应赛道、色板与单次回检闭环契约。"""
    prompt_clean = prompt.strip()
    prompt_lower = prompt_clean.lower()

    if domain_override in ("poster", "anime", "ppt"):
        domain = domain_override
    else:
        domain = _classify_domain(prompt_lower)
    pptx_submode = _detect_pptx_submode(prompt_lower, pptx_mode) if domain == "ppt" else ""

    sem = _load_json_cached("core/semantic_understanding.json")
    qa_core = _load_json_cached("core/qa_gate_and_single_retry.json")
    domain_payload = _select_templates_for_domain(domain, prompt_lower, pptx_submode)
    color_policy, selected_palettes = _select_palettes(domain, prompt_clean, prompt_lower)

    if domain == "anime":
        reinforcement_mode = (
            "lock_character_identity_from_reference"
            if has_reference_image
            else "preserve_user_brief_and_perspective"
        )
    elif has_reference_image:
        reinforcement_mode = "preserve_reference_subject_and_style"
    else:
        reinforcement_mode = "structured_brief_enhancement"

    return {
        "domain": domain,
        "has_reference_image": has_reference_image,
        "prompt_reinforcement_mode": reinforcement_mode,
        "color_policy": color_policy,
        "selected_palettes": selected_palettes,
        "hard_rules_active": [
            {"id": r["id"], "title": r["title"]}
            for r in sem["hard_rules"]
        ],
        "domain_payload": domain_payload,
        "universal_qa_checks": qa_core["universal_visual_checks"],
        "retry_policy": {
            "max_retries": qa_core["closed_loop_contract"]["max_retries"],
            "on_retry_exhausted": qa_core["closed_loop_contract"]["on_retry_exhausted"],
        },
    }
