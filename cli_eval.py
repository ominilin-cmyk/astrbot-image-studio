"""AstrBot Image Studio（精画工坊 v2.2）离线基线对比评估脚本（使用纯虚构通用测试样本）。

用法（需先在环境变量设置 GEMINI_API_KEY 或通过 --env-file 指定）：
  python cli_eval.py --out ./eval_output --resolution 1K
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path

PACKAGE_DIR = Path(__file__).resolve().parent
if str(PACKAGE_DIR.parent) not in sys.path:
    sys.path.insert(0, str(PACKAGE_DIR.parent))

try:
    from .gemini_client import GeminiClient, load_gemini_env
    from .harness import HarnessRequest, ImageHarnessEngine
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
    from astrbot_plugin_image_studio.harness import HarnessRequest, ImageHarnessEngine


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


async def run_eval(out_dir: Path, resolution: str, env_file: Path | None) -> None:
    cfg = load_gemini_env(env_file)
    client = GeminiClient(cfg)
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


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--out", default="./eval_output")
    parser.add_argument("--resolution", default="1K", choices=["1K", "2K"])
    parser.add_argument("--env-file", default="")
    args = parser.parse_args()
    asyncio.run(run_eval(Path(args.out), args.resolution, Path(args.env_file) if args.env_file else None))


if __name__ == "__main__":
    main()
