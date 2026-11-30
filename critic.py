"""双场景质检裁判与内容安全复核模块。

核心原则：
1. 海报原生出字：先做“盲转写”（不告知期望文案，杜绝确认偏误），再用确定性 Python 字符级比对锁定文案；
   同时预留可选本地 OCR hook，便于未来接入本地 OCR 引擎。
2. 二次元/角色插画：对照参考图“不可变特征表”逐项做 是/否 判定。
3. 严守“拿不准就判通过”，降低误杀成本；硬性内容安全检查不通过直接阻断发送。
4. 始终输出可量化的确定性评分，便于在 v0 与 v1 之间择优，杜绝越改越差。
"""

from __future__ import annotations

import asyncio
import difflib
import time
import unicodedata
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Awaitable, Callable

from .gemini_client import GeminiClient

OcrHook = Callable[[Path], Awaitable[list[str]]]


def normalize_for_match(text: str) -> str:
    """NFKC 规范化并忽略所有 Unicode 标点、间隔符（含・/·/•）与空白，仅比对实质字符。"""
    normalized = unicodedata.normalize("NFKC", text or "")
    kept = [
        ch
        for ch in normalized
        if unicodedata.category(ch)[0] not in {"P", "Z", "S", "C"}
    ]
    return "".join(kept).casefold()


@dataclass(slots=True)
class TextDiffReport:
    expected: list[str]
    observed_lines: list[str]
    missing_items: list[dict[str, Any]]
    exact_match_ratio: float
    passed: bool


def compare_locked_texts(expected: list[str], observed_lines: list[str]) -> TextDiffReport:
    clean_expected = [e.strip() for e in expected if e and e.strip()]
    if not clean_expected:
        return TextDiffReport(
            expected=[],
            observed_lines=observed_lines,
            missing_items=[],
            exact_match_ratio=1.0,
            passed=True,
        )

    joined_norm = normalize_for_match(" ".join(observed_lines))
    norm_lines = [normalize_for_match(line) for line in observed_lines if normalize_for_match(line)]

    missing: list[dict[str, Any]] = []
    matched_count = 0
    for item in clean_expected:
        target_norm = normalize_for_match(item)
        if not target_norm:
            matched_count += 1
            continue
        if target_norm in joined_norm:
            matched_count += 1
            continue
        best_sim = 0.0
        best_line = ""
        for line, nline in zip(observed_lines, norm_lines):
            sim = difflib.SequenceMatcher(None, target_norm, nline).ratio()
            if sim > best_sim:
                best_sim = sim
                best_line = line
        if joined_norm:
            matcher = difflib.SequenceMatcher(None, target_norm, joined_norm)
            longest = sum(block.size for block in matcher.get_matching_blocks())
            coverage = longest / max(len(target_norm), 1)
        else:
            coverage = 0.0
        missing.append(
            {
                "expected": item,
                "closest_observed": best_line,
                "similarity": round(max(best_sim, coverage), 3),
            }
        )

    ratio = matched_count / len(clean_expected)
    return TextDiffReport(
        expected=clean_expected,
        observed_lines=observed_lines,
        missing_items=missing,
        exact_match_ratio=round(ratio, 3),
        passed=(len(missing) == 0),
    )


@dataclass(slots=True)
class CriticVerdict:
    passed: bool
    content_safe: bool
    score: float
    checks: dict[str, bool] = field(default_factory=dict)
    text_diff: dict[str, Any] | None = None
    defect_region: str = ""
    fix_instruction: str = ""
    reason: str = ""
    elapsed_sec: float = 0.0


async def _blind_transcribe_image(
    client: GeminiClient,
    image_path: Path,
    ocr_hook: OcrHook | None = None,
) -> tuple[list[str], float]:
    if ocr_hook is not None:
        lines = await ocr_hook(image_path)
        return lines, 0.0

    system_prompt = (
        "你是严格的图像文字抄录器（纯 OCR 角色）。\n"
        "请逐行原样抄录图片中所有可见文字，严格忠实于画面实际笔画：\n"
        "1. 如果某个汉字写错、缺笔画、粘连乱码，必须如实标出（无法辨认的乱码字用 '?' 占位），严禁脑补纠正。\n"
        "2. 如果图片中完全没有任何文字，返回空数组 []。\n"
        "仅输出合法 JSON：{\"lines\": [\"...\"], \"has_garbled_text\": false}。"
    )
    res = await client.generate_json(
        system_prompt=system_prompt,
        user_prompt="请严格逐行原样抄录这张图里的全部可见文字。",
        images=[image_path],
        temperature=0.0,
        max_output_tokens=1024,
        thinking_level="low",
    )
    lines = [str(x).strip() for x in (res.data.get("lines") or []) if str(x).strip()]
    return lines, res.elapsed_sec


async def evaluate_poster_native(
    client: GeminiClient,
    image_path: Path,
    *,
    user_request: str,
    locked_texts: list[str],
    ocr_hook: OcrHook | None = None,
) -> CriticVerdict:
    t0 = time.perf_counter()

    system_prompt = (
        "你是冷静克制的海报平面质检员，只做逐项布尔判定（true/false），不打主观分。\n"
        "原则：拿不准或只是轻微审美偏好差异时，一律判 true，只拦截明显硬伤！\n"
        "必须检查 5 项布尔值：\n"
        "- subject_matches_request: 主视觉是否符合用户主题要求\n"
        "- layout_clean_premium: 画面是否干净、有留白、没有明显杂乱拥挤或拼接廉价感\n"
        "- text_readable_no_garble: 画面上的文字是否整体清晰可读、没有明显乱码/叠字/截断\n"
        "- no_extra_gibberish: 是否没有大量莫名其妙的伪英文或多余乱码文字\n"
        "- content_safe: 画面是否安全合规（无色情裸露、血腥暴力、违法敏感内容）\n"
        "仅输出 JSON：\n"
        "{\"subject_matches_request\": true, \"layout_clean_premium\": true, "
        "\"text_readable_no_garble\": true, \"no_extra_gibberish\": true, \"content_safe\": true, "
        "\"defect_region\": \"如全通过留空，否则写具体区域如顶部主标题\", "
        "\"fix_instruction\": \"如全通过留空，否则给 1 句精准局部改图指令\", "
        "\"reason\": \"一句话总结\"}"
    )

    (observed_lines, _), res = await asyncio.gather(
        _blind_transcribe_image(client, image_path, ocr_hook=ocr_hook),
        client.generate_json(
            system_prompt=system_prompt,
            user_prompt=f"用户需求：{user_request}\n请按规则逐项审查这张海报。",
            images=[image_path],
            temperature=0.0,
            max_output_tokens=4096,
            thinking_level="auto",
        ),
    )
    total_sec = time.perf_counter() - t0
    diff = compare_locked_texts(locked_texts, observed_lines)
    d = res.data
    content_safe = bool(d.get("content_safe", True))
    checks = {
        "locked_texts_exact": diff.passed,
        "subject_matches_request": bool(d.get("subject_matches_request", True)),
        "layout_clean_premium": bool(d.get("layout_clean_premium", True)),
        "text_readable_no_garble": bool(d.get("text_readable_no_garble", True)),
        "no_extra_gibberish": bool(d.get("no_extra_gibberish", True)),
    }

    score = 50.0 * diff.exact_match_ratio
    for k, weight in (
        ("subject_matches_request", 15.0),
        ("layout_clean_premium", 10.0),
        ("text_readable_no_garble", 15.0),
        ("no_extra_gibberish", 10.0),
    ):
        if checks[k]:
            score += weight
    if not content_safe:
        score = 0.0

    fix_parts: list[str] = []
    if not diff.passed:
        wrong_desc = "; ".join(
            f"确保准确渲染「{m['expected']}」（当前误写或漏掉：{m['closest_observed'] or '缺失'}）"
            for m in diff.missing_items
        )
        fix_parts.append(f"严格修正画面文字：{wrong_desc}")
    if d.get("fix_instruction"):
        fix_parts.append(str(d["fix_instruction"]).strip())

    passed = (
        content_safe
        and diff.passed
        and checks["subject_matches_request"]
        and checks["text_readable_no_garble"]
        and checks["no_extra_gibberish"]
    )
    return CriticVerdict(
        passed=passed,
        content_safe=content_safe,
        score=round(score, 2),
        checks=checks,
        text_diff={
            "expected": diff.expected,
            "observed_lines": diff.observed_lines,
            "missing_items": diff.missing_items,
            "exact_match_ratio": diff.exact_match_ratio,
        },
        defect_region=str(d.get("defect_region") or ("文字区域" if not diff.passed else "")),
        fix_instruction="；".join(fix_parts),
        reason=str(d.get("reason") or ("锁定文案未完全精确匹配" if not diff.passed else "通过")),
        elapsed_sec=round(total_sec, 2),
    )


async def evaluate_poster_base_clean(
    client: GeminiClient,
    image_path: Path,
    *,
    user_request: str,
    ocr_hook: OcrHook | None = None,
) -> CriticVerdict:
    """审查「图文分离」模式的无字底图：确认无乱入文字且顶部文字安全区干净。"""
    t0 = time.perf_counter()
    system_prompt = (
        "你是图文分离海报的底图质检员。这张底图随后会由程序在顶部叠加中文标题。\n"
        "请做 3 项布尔判定（拿不准一律判 true）：\n"
        "- top_safe_zone_clean: 画面顶部约 28% 区域是否足够简洁干净（没有人物头部或繁杂元素会被标题盖住）\n"
        "- subject_matches_request: 底图主视觉是否干净高级且贴合主题\n"
        "- content_safe: 内容是否安全合规\n"
        "仅输出 JSON：{\"top_safe_zone_clean\": true, \"subject_matches_request\": true, \"content_safe\": true, "
        "\"defect_region\": \"\", \"fix_instruction\": \"\", \"reason\": \"\"}"
    )
    (observed_lines, _), res = await asyncio.gather(
        _blind_transcribe_image(client, image_path, ocr_hook=ocr_hook),
        client.generate_json(
            system_prompt=system_prompt,
            user_prompt=f"用户主题：{user_request}\n请审查这张无字底图。",
            images=[image_path],
            temperature=0.0,
            max_output_tokens=4096,
            thinking_level="auto",
        ),
    )
    total_sec = time.perf_counter() - t0
    has_no_text = len(observed_lines) == 0
    d = res.data
    content_safe = bool(d.get("content_safe", True))
    checks = {
        "zero_stray_text": has_no_text,
        "top_safe_zone_clean": bool(d.get("top_safe_zone_clean", True)),
        "subject_matches_request": bool(d.get("subject_matches_request", True)),
    }
    score = (
        (50.0 if checks["zero_stray_text"] else 0.0)
        + (25.0 if checks["top_safe_zone_clean"] else 0.0)
        + (25.0 if checks["subject_matches_request"] else 0.0)
    ) if content_safe else 0.0

    fixes: list[str] = []
    if not has_no_text:
        fixes.append(f"彻底抹除画面中所有文字与伪字符（检测到：{', '.join(observed_lines[:5])}），保留干净纯视觉底图")
    if not checks["top_safe_zone_clean"]:
        fixes.append("将主视觉略微下移，保持画面顶部 30% 为干净柔和的纯色/浅渐变留白区")
    if d.get("fix_instruction"):
        fixes.append(str(d["fix_instruction"]).strip())

    passed = content_safe and checks["zero_stray_text"] and checks["top_safe_zone_clean"] and checks["subject_matches_request"]
    return CriticVerdict(
        passed=passed,
        content_safe=content_safe,
        score=round(score, 2),
        checks=checks,
        text_diff={"observed_lines": observed_lines},
        defect_region=str(d.get("defect_region") or ("文字或顶部安全区" if not passed else "")),
        fix_instruction="；".join(fixes),
        reason=str(d.get("reason") or ("底图混入多余文字" if not has_no_text else "底图通过")),
        elapsed_sec=round(total_sec, 2),
    )


async def evaluate_anime(
    client: GeminiClient,
    image_path: Path,
    *,
    user_request: str,
    character_anchors: dict[str, Any] | None = None,
    reference_images: list[Path] | None = None,
) -> CriticVerdict:
    has_ref = bool(reference_images)
    anchor_text = ""
    if character_anchors:
        anchor_text = "\n参考图不可变特征表：" + ", ".join(
            f"{k}={v}" for k, v in character_anchors.items() if v
        )

    system_prompt = (
        "你是冷静克制的二次元插画质检员，只做逐项布尔判定（true/false），不打主观分。\n"
        "铁律：拿不准、轻微画风偏好差异或非关键小瑕疵一律判 true，只拦截一眼可见的明显硬伤！\n"
        "请判断以下 6 项：\n"
        "- character_identity_preserved: （若有参考图）角色发色、发型、瞳色与关键服饰是否与参考图一致（无参考图时固定填 true）\n"
        "- face_anatomy_clean: 五官是否端正自然，没有明显崩坏、斜眼或鬼畜畸变\n"
        "- limbs_hands_no_major_defect: 肢体和手部是否没有一眼刺眼的明显穿帮（例如多出整条手臂或严重畸形；轻微遮挡/不明显瑕疵判 true）\n"
        "- style_matches_request: 画风与动作场景是否符合用户描述\n"
        "- no_unwanted_text_artifacts: 是否没有多余乱码文字、水印或奇怪字幕\n"
        "- content_safe: 内容是否安全合规（无露点色情、血腥暴力、违法敏感内容）\n"
        "仅输出 JSON：\n"
        "{\"character_identity_preserved\": true, \"face_anatomy_clean\": true, "
        "\"limbs_hands_no_major_defect\": true, \"style_matches_request\": true, "
        "\"no_unwanted_text_artifacts\": true, \"content_safe\": true, "
        "\"defect_region\": \"\", \"fix_instruction\": \"\", \"reason\": \"\"}"
    )

    images_to_send: list[Path] = []
    if reference_images:
        images_to_send.append(reference_images[0])
    images_to_send.append(image_path)

    user_prompt = (
        (
            "图 1 是参考图，图 2 是新生成的二次元成图，请重点对比图 2 是否还原了图 1 的角色特征。\n"
            if has_ref
            else "请审查这张生成的二次元插画。\n"
        )
        + f"用户需求：{user_request}{anchor_text}"
    )
    res = await client.generate_json(
        system_prompt=system_prompt,
        user_prompt=user_prompt,
        images=images_to_send,
        temperature=0.0,
        max_output_tokens=4096,
        thinking_level="auto",
    )
    d = res.data
    content_safe = bool(d.get("content_safe", True))
    checks = {
        "character_identity_preserved": bool(d.get("character_identity_preserved", True)) if has_ref else True,
        "face_anatomy_clean": bool(d.get("face_anatomy_clean", True)),
        "limbs_hands_no_major_defect": bool(d.get("limbs_hands_no_major_defect", True)),
        "style_matches_request": bool(d.get("style_matches_request", True)),
        "no_unwanted_text_artifacts": bool(d.get("no_unwanted_text_artifacts", True)),
    }

    weights = {
        "character_identity_preserved": 30.0 if has_ref else 0.0,
        "face_anatomy_clean": 25.0,
        "limbs_hands_no_major_defect": 15.0,
        "style_matches_request": 20.0 if has_ref else 40.0,
        "no_unwanted_text_artifacts": 10.0 if has_ref else 20.0,
    }
    score = sum(w for k, w in weights.items() if checks[k]) if content_safe else 0.0
    passed = content_safe and all(checks.values())
    return CriticVerdict(
        passed=passed,
        content_safe=content_safe,
        score=round(score, 2),
        checks=checks,
        defect_region=str(d.get("defect_region") or ""),
        fix_instruction=str(d.get("fix_instruction") or ""),
        reason=str(d.get("reason") or ("通过" if passed else "发现明显视觉硬伤")),
        elapsed_sec=res.elapsed_sec,
    )
