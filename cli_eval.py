"""离线命令行与裸 API vs 精画工作流对照评估工具。

用法（需先在环境变量设置 GEMINI_API_KEY 或通过 --env-file 指定）：
  python cli_eval.py --out ./eval_output --resolution 1K
"""

from __future__ import annotations

import argparse
import asyncio
import html
import importlib.util
import json
import sys
import time
from pathlib import Path

PACKAGE_NAME = "astrbot_plugin_image_studio"


def _ensure_package_loaded() -> None:
    if PACKAGE_NAME in sys.modules:
        return
    root = Path(__file__).resolve().parent
    spec = importlib.util.spec_from_file_location(
        PACKAGE_NAME,
        root / "__init__.py",
        submodule_search_locations=[str(root)],
    )
    if spec is None or spec.loader is None:
        raise RuntimeError(f"无法加载插件包目录：{root}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[PACKAGE_NAME] = module
    spec.loader.exec_module(module)


_ensure_package_loaded()

from astrbot_plugin_image_studio.critic import evaluate_anime, evaluate_poster_native  # noqa: E402
from astrbot_plugin_image_studio.gemini_client import GeminiClient, load_gemini_env  # noqa: E402
from astrbot_plugin_image_studio.harness import HarnessRequest, ImageHarnessEngine  # noqa: E402

DEFAULT_CASES = [
    {
        "id": "01_poster_community_recruit",
        "label": "社群活动海报（原生出字 + 盲转写校对）",
        "category_hint": "poster",
        "force_layout": False,
        "aspect_ratio": "3:4",
        "prompt": (
            "游戏社团招新海报，主标题「星光冒险团招新」，"
            "副标题「周末组队开黑・新人友好」，"
            "三个标签「氛围轻松」「攻略共享」「定期活动」，"
            "画面中央偏下为可爱的 Q 版冒险者角色，蓝天白云清爽草地，画面干净舒适不拥挤。"
        ),
    },
    {
        "id": "02_poster_exhibition_layout",
        "label": "展览宣传海报（图文分离 + 本地 HTML/CSS 零错字）",
        "category_hint": "poster",
        "force_layout": True,
        "aspect_ratio": "3:4",
        "prompt": (
            "图文分离 展览海报，顶标「2026 春季特展」，主标题「光影建筑艺术季」，"
            "副标题「现代空间与自然光的城市对话」，"
            "标签「免费预约」「周末导览」「亲子友好」，落款「示例美术馆」，"
            "画面为阳光通透的现代美术馆中庭与极简清水混凝土光影空间，干净简洁高级感。"
        ),
    },
    {
        "id": "03_anime_character_sunset",
        "label": "二次元角色插画（构图光影约束 + VLM 质检）",
        "category_hint": "anime",
        "force_layout": False,
        "aspect_ratio": "3:4",
        "prompt": (
            "二次元插画，银白长发碧眼的少女剑士站在傍晚夕阳下的海滨古旧天台，"
            "海风吹起白色风衣和深红围巾，手扶长剑回眸微笑，温暖橙紫晚霞与电影感逆光，"
            "精致日系动画赛璐璐画风，画面干净通透。"
        ),
    },
]


async def run_suite(
    out_dir: Path,
    cases: list[dict],
    *,
    resolution: str = "1K",
    env_file: str | None = None,
) -> dict:
    out_dir.mkdir(parents=True, exist_ok=True)
    env_cfg = load_gemini_env(env_file)
    client = GeminiClient(env_cfg)
    engine = ImageHarnessEngine(client=client, jobs_root=out_dir / "harness_jobs")

    records = []
    for case in cases:
        cid = case["id"]
        print(f"\n=== Running case: {cid} ({case['label']}) ===", flush=True)

        base_res = await client.generate_image(
            prompt=case["prompt"],
            aspect_ratio=case.get("aspect_ratio") or "3:4",
            resolution=resolution,
        )
        base_ext = ".jpg" if "jpeg" in base_res.mime_type else ".png"
        base_path = out_dir / f"{cid}_baseline{base_ext}"
        base_path.write_bytes(base_res.image_bytes)
        print(f"  [Baseline] done in {base_res.elapsed_sec}s -> {base_path.name}", flush=True)

        h_res = await engine.run(
            HarnessRequest(
                prompt=case["prompt"],
                category_hint=case.get("category_hint"),
                force_layout=bool(case.get("force_layout")),
                aspect_ratio=case.get("aspect_ratio"),
                resolution=resolution,
                enable_critic=True,
                max_refinements=1,
                job_id=f"{cid}_harness",
            )
        )
        print(
            f"  [Studio]   status={h_res.status} selected={h_res.selected_version} "
            f"track={h_res.render_track} tpl={h_res.template_id} "
            f"total={h_res.total_elapsed_sec}s layout={h_res.layout_engine or '-'}",
            flush=True,
        )

        locked = [str(x) for x in (h_res.spec.get("locked_texts") or [])]
        if not locked and case.get("force_layout"):
            lf = h_res.spec.get("layout_fields") or {}
            locked = [str(x) for x in [lf.get("title"), lf.get("subtitle"), *(lf.get("badges") or [])] if x]

        if case.get("category_hint") == "poster":
            base_verdict = await evaluate_poster_native(
                client, base_path, user_request=case["prompt"], locked_texts=locked
            )
            harness_final_verdict = (
                await evaluate_poster_native(
                    client, h_res.final_image_path, user_request=case["prompt"], locked_texts=locked
                )
                if h_res.final_image_path and h_res.render_track == "poster_layout"
                else None
            )
        else:
            base_verdict = await evaluate_anime(client, base_path, user_request=case["prompt"])
            harness_final_verdict = None

        rec = {
            "id": cid,
            "label": case["label"],
            "prompt": case["prompt"],
            "baseline_image": str(base_path),
            "baseline_elapsed_sec": base_res.elapsed_sec,
            "baseline_score": base_verdict.score,
            "baseline_passed": base_verdict.passed,
            "baseline_reason": base_verdict.reason,
            "baseline_text_diff": base_verdict.text_diff,
            "harness_final_image": str(h_res.final_image_path) if h_res.final_image_path else None,
            "harness_status": h_res.status,
            "harness_selected": h_res.selected_version,
            "harness_track": h_res.render_track,
            "harness_template": h_res.template_id,
            "harness_layout_engine": h_res.layout_engine,
            "harness_elapsed_sec": h_res.total_elapsed_sec,
            "harness_step_timings": h_res.step_timings,
            "harness_v0_verdict": h_res.v0_verdict,
            "harness_v1_verdict": h_res.v1_verdict,
            "harness_post_layout_verdict": (
                {
                    "score": harness_final_verdict.score,
                    "passed": harness_final_verdict.passed,
                    "text_diff": harness_final_verdict.text_diff,
                }
                if harness_final_verdict
                else None
            ),
        }
        records.append(rec)

    summary = {
        "timestamp": time.strftime("%Y-%m-%d %H:%M:%S"),
        "image_model": env_cfg.image_model,
        "vlm_model": env_cfg.vlm_model,
        "cases": records,
    }
    (out_dir / "summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    _write_html_report(out_dir / "compare.html", out_dir, records)
    return summary


def _write_html_report(report_path: Path, base_dir: Path, records: list[dict]) -> None:
    esc = html.escape
    cards = []
    for r in records:
        b_rel = Path(r["baseline_image"]).relative_to(base_dir).as_posix()
        h_rel = Path(r["harness_final_image"]).relative_to(base_dir).as_posix() if r["harness_final_image"] else ""
        h_v = r["harness_post_layout_verdict"] or (
            r["harness_v1_verdict"] if r["harness_selected"] == "v1" and r["harness_v1_verdict"] else r["harness_v0_verdict"]
        )
        h_score = h_v.get("score") if isinstance(h_v, dict) else "-"
        cards.append(f"""
        <section class="case">
          <h2>{esc(r['label'])} <code>{esc(r['id'])}</code></h2>
          <p class="prompt">{esc(r['prompt'])}</p>
          <div class="grid">
            <div class="col">
              <h3>基线直出（裸 API）</h3>
              <p>耗时：{r['baseline_elapsed_sec']}s ｜ 质检分：{r['baseline_score']} ｜ 通过：{r['baseline_passed']}</p>
              <img src="{esc(b_rel)}" />
            </div>
            <div class="col">
              <h3>精画工坊成图（{esc(r['harness_track'])} / {esc(r['harness_template'])}）</h3>
              <p>耗时：{r['harness_elapsed_sec']}s ｜ 选版：{esc(r['harness_selected'])} ({esc(r['harness_status'])}) ｜ 质检分：{h_score}</p>
              <img src="{esc(h_rel)}" />
            </div>
          </div>
        </section>
        """)
    doc = f"""<!DOCTYPE html><html lang="zh-CN"><head><meta charset="utf-8" />
    <title>AstrBot Image Studio 离线基线对照报告</title>
    <style>
      body {{ font-family: "Noto Sans SC", "Microsoft YaHei", sans-serif; background: #f6f7f9; color: #1f2937; margin: 24px; }}
      .case {{ background: #fff; border-radius: 16px; padding: 20px; margin-bottom: 24px; box-shadow: 0 4px 16px rgba(0,0,0,0.06); }}
      .prompt {{ color: #4b5563; font-size: 14px; background: #f3f4f6; padding: 10px 14px; border-radius: 8px; }}
      .grid {{ display: grid; grid-template-columns: 1fr 1fr; gap: 20px; }}
      .col img {{ width: 100%; border-radius: 12px; border: 1px solid #e5e7eb; }}
    </style></head><body><h1>AstrBot Image Studio 离线基线对照报告</h1>{''.join(cards)}</body></html>"""
    report_path.write_text(doc, encoding="utf-8")


def main() -> None:
    parser = argparse.ArgumentParser(description="AstrBot Image Studio 离线基线对比脚本")
    parser.add_argument("--out", default="./eval_output", help="输出目录（默认 ./eval_output）")
    parser.add_argument("--resolution", default="1K", choices=["1K", "2K"], help="出图分辨率")
    parser.add_argument("--env-file", default="", help="可选 .env 密钥文件路径")
    args = parser.parse_args()
    summary = asyncio.run(
        run_suite(
            Path(args.out),
            DEFAULT_CASES,
            resolution=args.resolution,
            env_file=args.env_file or None,
        )
    )
    print("\n=== EVAL SUMMARY ===")
    for c in summary["cases"]:
        hv = c["harness_post_layout_verdict"] or (
            c["harness_v1_verdict"] if c["harness_selected"] == "v1" and c["harness_v1_verdict"] else c["harness_v0_verdict"]
        )
        print(
            f"{c['id']}: baseline={c['baseline_score']}({c['baseline_elapsed_sec']}s) "
            f"vs studio={hv['score'] if hv else '-'}({c['harness_elapsed_sec']}s, {c['harness_status']}, {c['harness_selected']})"
        )


if __name__ == "__main__":
    main()
