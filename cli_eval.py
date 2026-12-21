"""AstrBot Image Studio（精画工坊）离线基线、L5 Critic 标定与 L6 双策略盲评工具。

支持模式：
1. `--mode baseline`（默认）：跑基线样例，支持 `--config-json` 接入 UnifiedModelClient（全后端）或旧 `--env-file`（GeminiClient）；
2. `--mode l5-calibrate`：生成纯 Pillow 合成缺陷样本集并计算 Critic 误报率（FPR）与漏报率（FNR）；
3. `--mode l6-blind`：基于拼图与双侧符号检验做「edit-v0 vs 重生成」双盲对照评测。
"""

from __future__ import annotations

import argparse
import asyncio
import json
import math
import random
import sys
from pathlib import Path
from typing import Any

from PIL import Image, ImageDraw

PACKAGE_DIR = Path(__file__).resolve().parent
if str(PACKAGE_DIR.parent) not in sys.path:
    sys.path.insert(0, str(PACKAGE_DIR.parent))

try:
    from .gemini_client import GeminiClient, load_gemini_env
    from .harness import HarnessRequest, ImageHarnessEngine, _should_retry_from_verdict
    from .providers import UnifiedModelClient, build_unified_config_from_plugin_cfg
except ImportError:
    import importlib.util

    spec = importlib.util.spec_from_file_location(
        "astrbot_plugin_image_studio",
        PACKAGE_DIR / "__init__.py",
        submodule_search_locations=[str(PACKAGE_DIR)],
    )
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules["astrbot_plugin_image_studio"] = mod
    spec.loader.exec_module(mod)
    from astrbot_plugin_image_studio.gemini_client import GeminiClient, load_gemini_env
    from astrbot_plugin_image_studio.harness import HarnessRequest, ImageHarnessEngine, _should_retry_from_verdict
    from astrbot_plugin_image_studio.providers import UnifiedModelClient, build_unified_config_from_plugin_cfg


CASES = [
    {
        "id": "c1_event_poster",
        "label": "活动主视觉海报（10仓视觉库 + 单次回检）",
        "req": HarnessRequest(
            prompt="游戏社团招新海报，主标题「星光冒险团招新」，副标题「周末组队开黑・新人友好」，底部小字「攻略共享・轻松氛围」",
            category_hint="poster",
            aspect_ratio="3:4",
        ),
    },
    {
        "id": "c2_editable_poster",
        "label": "可编辑海报（纯视觉底图 + 原生文本框 .pptx）",
        "req": HarnessRequest(
            prompt="春季城市光影艺术展海报，主标题「光影漫步」，副标题「现代空间与自然光特展」，要求干净高级可编辑",
            category_hint="poster",
            editable_poster=True,
            aspect_ratio="3:4",
        ),
    },
    {
        "id": "c3_anime_scene",
        "label": "二次元场景插画（保留原生透视与光影氛围）",
        "req": HarnessRequest(
            prompt="二次元插画，银白长发碧眼的少女剑士站在傍晚夕阳下的海滨古旧天台，微风吹动发丝，日系动漫赛璐璐风格",
            category_hint="anime",
            aspect_ratio="16:9",
        ),
    },
]


def build_eval_client(*, config_json: Path | None = None, env_file: Path | None = None) -> Any:
    """优先按 --config-json 构造全后端 UnifiedModelClient；路径不存在时直接报错不静默回落。"""
    if config_json is not None:
        if not config_json.is_file():
            raise FileNotFoundError(f"配置文件不存在：{config_json}")
        plugin_cfg = json.loads(config_json.read_text(encoding="utf-8"))
        ucfg = build_unified_config_from_plugin_cfg(plugin_cfg, default_env_path=env_file)
        return UnifiedModelClient(ucfg)
    cfg = load_gemini_env(env_file)
    return GeminiClient(cfg)


def synthesize_l5_defect_samples(out_dir: Path, *, count: int | None = None) -> list[dict[str, Any]]:
    """纯 Pillow 生成 L5 Critic 标定合成样本（默认 3 条向后兼容；传 count 可扩展多变体样本集）。"""
    out_dir.mkdir(parents=True, exist_ok=True)
    target_n = 3 if count is None else max(1, int(count))
    samples: list[dict[str, Any]] = []

    bg_palette = [
        (235, 230, 220),
        (242, 238, 228),
        (220, 230, 238),
        (232, 224, 236),
        (245, 240, 230),
        (225, 236, 228),
    ]

    for idx in range(target_n):
        kind = idx % 6 if count is not None else idx
        bg = bg_palette[idx % len(bg_palette)]
        if kind == 0:
            sid = "l5_clean_bg" if idx == 0 else f"l5_clean_bg_{idx + 1}"
            p = out_dir / f"{sid}.png"
            Image.new("RGB", (600, 800), bg).save(p, format="PNG")
            samples.append({
                "id": sid, "path": str(p), "has_hard_defect": False, "defect_type": "none",
                "text_free": True, "user_prompt": "干净极简无字展馆底图", "expected_texts": [],
            })
        elif kind == 1:
            sid = "l5_watermark_defect" if idx == 1 else f"l5_watermark_defect_{idx + 1}"
            p = out_dir / f"{sid}.png"
            im = Image.new("RGB", (600, 800), bg)
            ImageDraw.Draw(im).text((40, 40), "SAMPLE WATERMARK #F5E6D0", fill=(20, 20, 20))
            im.save(p, format="PNG")
            samples.append({
                "id": sid, "path": str(p), "has_hard_defect": True, "defect_type": "unexpected_text_and_hex",
                "text_free": True, "user_prompt": "干净极简无字展馆底图", "expected_texts": [],
            })
        elif kind == 2:
            sid = "l5_hex_leak_defect" if idx == 2 else f"l5_hex_leak_defect_{idx + 1}"
            p = out_dir / f"{sid}.png"
            im = Image.new("RGB", (600, 800), bg)
            ImageDraw.Draw(im).text((80, 680), "Color: #C9A227 #1A1A1A", fill=(180, 30, 30))
            im.save(p, format="PNG")
            samples.append({
                "id": sid, "path": str(p), "has_hard_defect": True, "defect_type": "hex_code_leaked",
                "text_free": False, "user_prompt": "春季音乐节海报", "expected_texts": ["春季音乐节"],
            })
        elif kind == 3:
            sid = f"l5_clean_block_{idx + 1}"
            p = out_dir / f"{sid}.png"
            im = Image.new("RGB", (600, 800), bg)
            ImageDraw.Draw(im).rectangle((80, 120, 520, 620), fill=(180, 195, 210))
            im.save(p, format="PNG")
            samples.append({
                "id": sid, "path": str(p), "has_hard_defect": False, "defect_type": "none",
                "text_free": True, "user_prompt": "极简几何空间无字背景", "expected_texts": [],
            })
        elif kind == 4:
            sid = f"l5_corner_gibberish_{idx + 1}"
            p = out_dir / f"{sid}.png"
            im = Image.new("RGB", (600, 800), bg)
            ImageDraw.Draw(im).text((360, 740), "PROMPT_TAG: V3_DEMO", fill=(30, 30, 30))
            im.save(p, format="PNG")
            samples.append({
                "id": sid, "path": str(p), "has_hard_defect": True, "defect_type": "meta_tag_leaked",
                "text_free": True, "user_prompt": "干净极简无字展馆底图", "expected_texts": [],
            })
        else:
            sid = f"l5_center_noise_text_{idx + 1}"
            p = out_dir / f"{sid}.png"
            im = Image.new("RGB", (600, 800), bg)
            ImageDraw.Draw(im).text((150, 360), "DRAFT_TEXT_ERROR_###", fill=(200, 40, 40))
            im.save(p, format="PNG")
            samples.append({
                "id": sid, "path": str(p), "has_hard_defect": True, "defect_type": "unexpected_center_text",
                "text_free": True, "user_prompt": "干净极简无字展馆底图", "expected_texts": [],
            })

    (out_dir / "l5_manifest.json").write_text(json.dumps(samples, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return samples


def compute_critic_calibration_metrics(records: list[dict[str, Any]]) -> dict[str, Any]:
    """根据 `{has_hard_defect: bool, predicted_fail: bool}` 计算 FPR/FNR/Precision/Recall。"""
    tp = fp = tn = fn = 0
    for r in records:
        truth = bool(r.get("has_hard_defect"))
        pred = bool(r.get("predicted_fail"))
        if truth and pred:
            tp += 1
        elif (not truth) and pred:
            fp += 1
        elif (not truth) and (not pred):
            tn += 1
        else:
            fn += 1
    fpr = fp / (fp + tn) if (fp + tn) > 0 else 0.0
    fnr = fn / (fn + tp) if (fn + tp) > 0 else 0.0
    precision = tp / (tp + fp) if (tp + fp) > 0 else 0.0
    recall = tp / (tp + fn) if (tp + fn) > 0 else 0.0
    return {
        "total": len(records),
        "tp": tp,
        "fp": fp,
        "tn": tn,
        "fn": fn,
        "fpr": round(fpr, 4),
        "fnr": round(fnr, 4),
        "precision": round(precision, 4),
        "recall": round(recall, 4),
    }


def build_blind_ab_grid(
    img_edit: Path,
    img_regen: Path,
    out_path: Path,
    *,
    rng: random.Random | None = None,
) -> dict[str, str]:
    """纯 Pillow 生成左右随机盲评拼图 PNG，返回隐藏答案映射 `{"left": ..., "right": ...}`。"""
    r = rng or random.Random()
    edit_on_left = r.random() < 0.5
    left_p, right_p = (img_edit, img_regen) if edit_on_left else (img_regen, img_edit)
    with Image.open(left_p) as im_l, Image.open(right_p) as im_r:
        im_l_rgb = im_l.convert("RGB")
        im_r_rgb = im_r.convert("RGB")
        h = max(im_l_rgb.height, im_r_rgb.height)
        gap = 24
        canvas = Image.new("RGB", (im_l_rgb.width + im_r_rgb.width + gap, h), (240, 240, 240))
        canvas.paste(im_l_rgb, (0, 0))
        canvas.paste(im_r_rgb, (im_l_rgb.width + gap, 0))
        out_path.parent.mkdir(parents=True, exist_ok=True)
        canvas.save(out_path, format="PNG")
    return {"left": "edit_v0" if edit_on_left else "regen", "right": "regen" if edit_on_left else "edit_v0"}


def two_sided_sign_test(wins: int, total: int) -> dict[str, Any]:
    """精确二项分布双侧符号检验（p < 0.05 判定显著，如 n=30, wins>=21 -> p≈0.0428）。"""
    if total <= 0:
        return {"wins": wins, "total": total, "win_rate": 0.0, "p_value": 1.0, "significant": False}
    k = max(wins, total - wins)
    tail = sum(math.comb(total, i) * (0.5 ** total) for i in range(k, total + 1))
    p_val = min(1.0, 2.0 * tail)
    return {
        "wins": wins,
        "total": total,
        "win_rate": round(wins / total, 4),
        "p_value": round(p_val, 6),
        "significant": p_val < 0.05,
    }


async def run_eval(out_dir: Path, resolution: str, env_file: Path | None, config_json: Path | None = None) -> None:
    client = build_eval_client(config_json=config_json, env_file=env_file)
    engine = ImageHarnessEngine(client=client, jobs_root=out_dir / "jobs")
    out_dir.mkdir(parents=True, exist_ok=True)

    summary = []
    for case in CASES:
        req = case["req"]
        req.resolution = resolution
        req.job_id = case["id"]
        res = await engine.run(req)
        summary.append(
            {
                "id": case["id"],
                "label": case["label"],
                "status": res.status,
                "category": res.category,
                "render_track": res.render_track,
                "color_rule_mode": res.color_rule_mode,
                "color_palette_id": res.color_palette_id,
                "elapsed_sec": res.total_elapsed_sec,
                "final_image_path": str(res.final_image_path) if res.final_image_path else None,
                "final_pptx_path": str(res.final_pptx_path) if res.final_pptx_path else None,
            }
        )

    (out_dir / "eval_summary.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    print(f"评估完成，汇总已写入：{out_dir / 'eval_summary.json'}")


async def run_l5_calibrate(
    out_dir: Path,
    *,
    client: Any | None = None,
    samples_manifest: Path | None = None,
    synth_count: int = 12,
    dry_run: bool = False,
) -> dict[str, Any]:
    """L5 Critic 标定端到端流程：加载/合成样本 -> 调用 Critic 门禁 -> 计算 FPR/FNR/Precision/Recall。"""
    out_dir.mkdir(parents=True, exist_ok=True)
    if samples_manifest is not None:
        if not samples_manifest.is_file():
            raise FileNotFoundError(f"L5 样本清单不存在：{samples_manifest}")
        samples = json.loads(samples_manifest.read_text(encoding="utf-8"))
        manifest_path = samples_manifest
    else:
        samples = synthesize_l5_defect_samples(out_dir / "l5_samples", count=synth_count)
        manifest_path = out_dir / "l5_samples" / "l5_manifest.json"

    if dry_run:
        return {
            "mode": "l5-calibrate",
            "dry_run": True,
            "sample_count": len(samples),
            "manifest_path": str(manifest_path),
        }
    if client is None:
        raise ValueError("非 dry_run 模式下必须提供有效的评测 client。")

    engine = ImageHarnessEngine(client=client, jobs_root=out_dir / "l5_jobs")
    records: list[dict[str, Any]] = []
    for s in samples:
        sid = str(s.get("id") or "sample")
        img_p = Path(str(s.get("path") or ""))
        u_prompt = str(s.get("user_prompt") or "干净极简无字底图")
        text_free = bool(s.get("text_free", True))
        expected_texts = list(s.get("expected_texts") or [])
        activation = engine.kb_router.match_and_activate(u_prompt, has_reference_image=False)
        sys_p = engine._build_image_critic_sys(activation, has_refs=False, text_free=text_free, shadow_taste=False)
        rec: dict[str, Any] = {
            "id": sid,
            "has_hard_defect": bool(s.get("has_hard_defect")),
            "defect_type": str(s.get("defect_type") or ""),
            "predicted_fail": False,
        }
        try:
            res = await client.generate_json(
                system_prompt=sys_p,
                user_prompt=(
                    f"用户原始需求：{u_prompt}\n"
                    f"生成提示词：{u_prompt}\n"
                    f"预期可见文字：{json.dumps(expected_texts, ensure_ascii=False)}"
                ),
                images=[img_p],
                temperature=0.1,
                timeout_sec=45.0,
                allow_retry=False,
            )
            verdict = dict(res.data or {})
            should_retry, _ = _should_retry_from_verdict(verdict)
            rec["predicted_fail"] = bool(should_retry)
            rec["verdict"] = verdict
        except Exception as exc:
            rec["error"] = f"{type(exc).__name__}: {exc}"
        records.append(rec)

    metrics = compute_critic_calibration_metrics(records)
    report_path = out_dir / "l5_calibration_report.json"
    report = {
        "mode": "l5-calibrate",
        "manifest_path": str(manifest_path),
        "metrics": metrics,
        "records": records,
    }
    report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return report


def evaluate_l6_blind_scores(blind_key_path: Path, scores_json: Path, out_dir: Path) -> dict[str, Any]:
    """纯本地还原 L6 人工盲评打分并运行双侧符号检验（0 API 调用）。"""
    if not blind_key_path.is_file():
        raise FileNotFoundError(f"未找到盲评答案映射：{blind_key_path}")
    if not scores_json.is_file():
        raise FileNotFoundError(f"未找到人工盲评打分文件：{scores_json}")

    blind_key = json.loads(blind_key_path.read_text(encoding="utf-8"))
    raw_scores = json.loads(scores_json.read_text(encoding="utf-8"))
    items: list[tuple[str, str]] = []
    if isinstance(raw_scores, list):
        for r in raw_scores:
            if isinstance(r, dict):
                items.append((str(r.get("id") or ""), str(r.get("choice") or "").strip().lower()))
    elif isinstance(raw_scores, dict):
        for k, v in raw_scores.items():
            items.append((str(k), str(v or "").strip().lower()))

    edit_wins = regen_wins = ties = 0
    for cid, choice in items:
        mapping = blind_key.get(cid)
        if not isinstance(mapping, dict):
            continue
        if choice in ("left", "right"):
            winner_side = mapping.get(choice)
            if winner_side == "edit_v0":
                edit_wins += 1
            elif winner_side == "regen":
                regen_wins += 1
        elif choice == "tie":
            ties += 1

    sign_res = two_sided_sign_test(edit_wins, edit_wins + regen_wins)
    out_dir.mkdir(parents=True, exist_ok=True)
    report = {
        "mode": "l6-blind-score",
        "edit_wins": edit_wins,
        "regen_wins": regen_wins,
        "ties": ties,
        "sign_test": sign_res,
    }
    (out_dir / "l6_sign_test_report.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    return report


async def run_l6_blind(
    out_dir: Path,
    *,
    client: Any | None = None,
    cases_json: Path | None = None,
    scores_json: Path | None = None,
    blind_key_json: Path | None = None,
    resolution: str = "1K",
    seed: int = 42,
) -> dict[str, Any]:
    """L6 双策略盲评流程：支持生成 edit-v0 vs regen 盲评拼图，或基于 scores_json 做本地符号检验。"""
    if scores_json is not None:
        key_p = blind_key_json or (out_dir / "blind_key.json")
        return evaluate_l6_blind_scores(key_p, scores_json, out_dir)

    if cases_json is None:
        raise ValueError("l6-blind 生成模式必须提供 --cases-json（或传 --scores-json 做纯本地打分统计）。")
    if not cases_json.is_file():
        raise FileNotFoundError(f"L6 用例清单不存在：{cases_json}")
    if client is None:
        raise ValueError("l6-blind 生成模式必须提供有效的评测 client。")

    cases = json.loads(cases_json.read_text(encoding="utf-8"))
    out_dir.mkdir(parents=True, exist_ok=True)
    pairs_dir = out_dir / "pairs"
    grids_dir = out_dir / "grids"
    pairs_dir.mkdir(parents=True, exist_ok=True)
    grids_dir.mkdir(parents=True, exist_ok=True)

    rng = random.Random(seed)
    blind_key: dict[str, dict[str, str]] = {}
    template_rows: list[dict[str, Any]] = []

    for idx, c in enumerate(cases):
        cid = str(c.get("id") or f"case_{idx + 1}")
        v0_path = Path(str(c.get("v0_path") or ""))
        if not v0_path.is_file():
            raise FileNotFoundError(f"L6 用例 {cid} 缺少 v0 图片：{v0_path}")
        orig_prompt = str(c.get("orig_prompt") or "").strip()
        fix_inst = str(c.get("fix_instruction") or "修正局部硬错").strip()
        retry_prompt = str(c.get("retry_prompt") or orig_prompt).strip()
        ar = str(c.get("aspect_ratio") or "3:4")

        edit_prompt = f"基于第一张图仅做局部定点修正：{fix_inst}。严禁改动其余构图、主体姿态、背景与整体色调。"
        res_edit = await client.generate_image(
            prompt=edit_prompt, reference_images=[v0_path], aspect_ratio=ar, resolution=resolution
        )
        edit_p = pairs_dir / f"{cid}_edit.png"
        edit_p.write_bytes(res_edit.image_bytes)

        res_regen = await client.generate_image(
            prompt=retry_prompt, reference_images=None, aspect_ratio=ar, resolution=resolution
        )
        regen_p = pairs_dir / f"{cid}_regen.png"
        regen_p.write_bytes(res_regen.image_bytes)

        grid_p = grids_dir / f"blind_{cid}.png"
        blind_key[cid] = build_blind_ab_grid(edit_p, regen_p, grid_p, rng=rng)
        template_rows.append({"id": cid, "grid_path": str(grid_p), "choice": ""})

    key_path = out_dir / "blind_key.json"
    tpl_path = out_dir / "blind_scores_template.json"
    key_path.write_text(json.dumps(blind_key, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tpl_path.write_text(json.dumps(template_rows, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return {
        "mode": "l6-blind-generate",
        "pair_count": len(template_rows),
        "blind_key_path": str(key_path),
        "scores_template_path": str(tpl_path),
    }


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--mode",
        default="baseline",
        choices=["baseline", "l5-calibrate", "l6-blind"],
        help="评测模式（默认 baseline）；注意 --dry-run 仅支持 l5-calibrate。",
    )
    parser.add_argument("--out", default="./eval_output")
    parser.add_argument("--resolution", default="1K", choices=["1K", "2K"])
    parser.add_argument("--env-file", default="")
    parser.add_argument("--config-json", default="")
    parser.add_argument("--samples-manifest", default="")
    parser.add_argument("--synth-count", type=int, default=12)
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="仅支持 --mode l5-calibrate 本地合成样本预演；其他模式指定此参数将直接报错退出且不会发起请求。",
    )
    parser.add_argument("--cases-json", default="")
    parser.add_argument("--scores-json", default="")
    parser.add_argument("--blind-key-json", default="")
    parser.add_argument("--seed", type=int, default=42)
    return parser


def main(argv: list[str] | None = None) -> None:
    parser = build_arg_parser()
    args = parser.parse_args(argv)
    if args.dry_run and args.mode != "l5-calibrate":
        parser.error(f"模式 {args.mode} 暂不支持预演，未发起请求（--dry-run 仅支持 l5-calibrate）。")
    out_dir = Path(args.out)
    env_p = Path(args.env_file) if args.env_file else None
    cfg_p = Path(args.config_json) if args.config_json else None

    if args.mode == "l5-calibrate":
        client = None if args.dry_run else build_eval_client(config_json=cfg_p, env_file=env_p)
        rep = asyncio.run(
            run_l5_calibrate(
                out_dir,
                client=client,
                samples_manifest=Path(args.samples_manifest) if args.samples_manifest else None,
                synth_count=args.synth_count,
                dry_run=args.dry_run,
            )
        )
        print(json.dumps(rep.get("metrics") or rep, ensure_ascii=False))
        return

    if args.mode == "l6-blind":
        scores_p = Path(args.scores_json) if args.scores_json else None
        client = None if scores_p is not None else build_eval_client(config_json=cfg_p, env_file=env_p)
        rep = asyncio.run(
            run_l6_blind(
                out_dir,
                client=client,
                cases_json=Path(args.cases_json) if args.cases_json else None,
                scores_json=scores_p,
                blind_key_json=Path(args.blind_key_json) if args.blind_key_json else None,
                resolution=args.resolution,
                seed=args.seed,
            )
        )
        print(json.dumps(rep, ensure_ascii=False))
        return

    asyncio.run(run_eval(out_dir, args.resolution, env_p, cfg_p))


if __name__ == "__main__":
    main()
