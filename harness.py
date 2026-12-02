"""纯 Python 视觉提示词与可编辑 PPTX 核心引擎（v2.0.0，挂载 visual_prompt_kb）。

支持四大执行路径，全部严格遵守「检查 1 次 -> 合格放行 / 不合格仅修 1 次后直接放行」：
1. 常规无参考图 生图（海报 / 信息图 / 动漫 -> .png）
2. 带参考图 生图 / 改图（提取不可变特征锚点 + 参考图生图 + 1 次对比质检 -> .png）
3. 可编辑海报（生图/改图含「可编辑」「能编辑」-> 无字主视觉底图 + 原生文本框单页 .pptx）
4. 严格 @bot 生成PPT（默认母版共享可编辑多页 .pptx；显式「整图版」时封装整页图 .pptx）
"""

from __future__ import annotations

import importlib.util
import json
import re
import shutil
import time
import uuid
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from PIL import Image

from .pptx_builder import (
    build_editable_deck_pptx,
    build_editable_poster_pptx,
    build_visual_fullbleed_deck_pptx,
    resolve_palette_roles,
)

MAX_PROMPT_LEN = 1200
MAX_REFERENCE_IMAGES = 4
MAX_REF_SIDE = 2048
DEFAULT_KB_ROOT = Path(__file__).resolve().parent / "visual_kb"

_URL_RE = re.compile(r"https?://\S+", re.IGNORECASE)
_CODE_FENCE_RE = re.compile(r"```[\s\S]*?```")
_INJECTION_PREFIX_RE = re.compile(
    r"(?:ignore\s+previous|system\s*:|assistant\s*:|<\s*/?system\s*>|忽略之前|系统指令[:：])",
    re.IGNORECASE,
)


def sanitize_user_prompt(raw: str) -> str:
    text = (raw or "").strip()
    text = _CODE_FENCE_RE.sub(" ", text)
    text = _URL_RE.sub(" ", text)
    text = _INJECTION_PREFIX_RE.sub(" ", text)
    text = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]", " ", text)
    text = re.sub(r"\s+", " ", text).strip()
    return text[:MAX_PROMPT_LEN]


def sanitize_reference_image(src_path: Path, dst_path: Path) -> Path:
    """重新编码参考图以剥离 EXIF、注释及尾部夹带数据，并限制最大尺寸。"""
    with Image.open(src_path) as img:
        img.load()
        if img.mode not in ("RGB", "RGBA"):
            img = img.convert("RGB")
        if max(img.size) > MAX_REF_SIDE:
            img = img.copy()
            img.thumbnail((MAX_REF_SIDE, MAX_REF_SIDE), Image.Resampling.LANCZOS)
        clean = Image.new(img.mode, img.size)
        clean.paste(img)
        dst_path.parent.mkdir(parents=True, exist_ok=True)
        if clean.mode == "RGBA":
            clean.save(dst_path, format="PNG", optimize=True)
        else:
            clean.save(dst_path, format="JPEG", quality=94, optimize=True)
    return dst_path


def _safe_filename(stem: str, suffix: str = ".pptx") -> str:
    cleaned = re.sub(r'[<>:"/\\|?*\x00-\x1f]+', "_", (stem or "").strip())
    cleaned = re.sub(r"\s+", "_", cleaned).strip("._ ")
    if not cleaned:
        cleaned = "视觉成品"
    return f"{cleaned[:42]}{suffix}"


def _is_verdict_passed(verdict: dict[str, Any]) -> bool:
    raw = verdict.get("passed", True)
    if isinstance(raw, bool):
        return raw
    if isinstance(raw, (int, float)):
        return bool(raw)
    s = str(raw).strip().lower()
    if s in {"false", "0", "no", "n", "fail", "failed"}:
        return False
    return True


def _prune_old_jobs(jobs_root: Path, *, max_age_days: int = 7, max_dirs: int = 100) -> None:
    """自动轮转清理超过保留期或数量上限的历史 job_ 目录，避免磁盘无限膨胀。"""
    try:
        if not jobs_root.is_dir():
            return
        job_dirs = [p for p in jobs_root.iterdir() if p.is_dir() and p.name.startswith("job_")]
        cutoff = time.time() - max_age_days * 86400
        kept: list[tuple[float, Path]] = []
        for p in job_dirs:
            mtime = p.stat().st_mtime
            if mtime < cutoff:
                shutil.rmtree(p, ignore_errors=True)
            else:
                kept.append((mtime, p))
        if len(kept) > max_dirs:
            kept.sort(key=lambda x: x[0], reverse=True)
            for _, p in kept[max_dirs:]:
                shutil.rmtree(p, ignore_errors=True)
    except OSError:
        pass


def _load_kb_router(kb_root: Path):
    router_file = kb_root / "kb_router.py"
    if not router_file.is_file():
        raise RuntimeError(f"未找到知识库路由文件：{router_file}")
    spec = importlib.util.spec_from_file_location("visual_prompt_kb_router_dyn", str(router_file))
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@dataclass(slots=True)
class HarnessRequest:
    prompt: str
    mode: str = "generate"                 # "generate" | "edit" | "ppt"
    category_hint: str | None = None       # None | "poster" | "anime" | "ppt"
    editable_poster: bool = False          # True -> 单页可编辑海报 .pptx
    ppt_mode: str = "editable_pptx"        # "editable_pptx" | "visual_slide_pptx"
    ppt_pages: int | None = None
    aspect_ratio: str | None = None        # None | "1:1" | "3:4" | "4:3" | "9:16" | "16:9"
    resolution: str = "1K"                 # "1K" | "2K"
    reference_images: list[Path] = field(default_factory=list)
    enable_critic: bool = True
    enable_color_rules: bool = True
    max_refinements: int = 1
    job_id: str | None = None


@dataclass(slots=True)
class HarnessResult:
    job_id: str
    job_dir: Path
    final_image_path: Path | None
    status: str                            # PASS | PASS_AFTER_EDIT | SAFETY_BLOCKED | PPT_DONE
    category: str
    render_track: str
    template_id: str
    aspect_ratio: str
    resolution: str
    spec: dict[str, Any]
    final_pptx_path: Path | None = None
    final_pptx_name: str = ""
    v0_verdict: dict[str, Any] | None = None
    v1_verdict: dict[str, Any] | None = None
    selected_version: str = "v0"
    layout_engine: str = ""
    color_rule_mode: str = ""
    color_palette_id: str = ""
    total_elapsed_sec: float = 0.0
    step_timings: dict[str, float] = field(default_factory=dict)
    user_notice: str = ""

    def to_report_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["job_dir"] = str(self.job_dir)
        d["final_image_path"] = str(self.final_image_path) if self.final_image_path else None
        d["final_pptx_path"] = str(self.final_pptx_path) if self.final_pptx_path else None
        return d


class ImageHarnessEngine:
    def __init__(
        self,
        *,
        client: Any,
        jobs_root: Path | str | None = None,
        kb_root: Path | str = DEFAULT_KB_ROOT,
    ):
        self.client = client
        self.jobs_root = Path(jobs_root) if jobs_root else (Path(__file__).resolve().parent / ".runtime" / "jobs")
        self.kb_root = Path(kb_root)
        self.kb_router = _load_kb_router(self.kb_root)

    def _infer_aspect_ratio(self, req: HarnessRequest, domain: str) -> str:
        if req.aspect_ratio:
            return req.aspect_ratio
        if domain == "ppt":
            return "16:9"
        if domain == "anime":
            return "16:9"
        return "3:4"

    def _palette_prompt_text(self, activation: dict[str, Any], enable_color_rules: bool) -> str:
        if not enable_color_rules:
            return "未启用配色库增强，严格按用户原话描述用色。"
        policy = activation.get("color_policy", "")
        palettes = activation.get("selected_palettes") or []
        if policy == "user_explicit_brand_palette_wins":
            return "用户明确要求符合品牌配色，优先遵循品牌经典视觉色系与干净高对比背景，不要套用无关第三方色卡。"
        if policy == "user_explicit_color_or_lighting_wins":
            return "用户原话已明确指定光影与色彩氛围，100% 保留用户原氛围，禁止强行覆盖。"
        if palettes:
            parts = []
            for p in palettes[:2]:
                hexes = ", ".join(p.get("preview_hexes") or [])
                parts.append(f"- {p['name']} ({p['source_repo']}): 参考色系 {hexes}")
            return "可选原仓参考配色（按背景/主文字/强调色角色自然融入，严禁把任何 #HEX 色号或英文色名印进画面！）：\n" + "\n".join(parts)
        return "未匹配特定第三方色板，保持画面干净协调与用户原话一致。"

    def _build_image_planner_sys(
        self,
        activation: dict[str, Any],
        *,
        has_refs: bool,
        editable_poster: bool,
        enable_color_rules: bool,
    ) -> str:
        domain = activation["domain"]
        dp = activation.get("domain_payload") or {}
        palette_text = self._palette_prompt_text(activation, enable_color_rules)

        if editable_poster:
            return (
                "你是商业视觉拆解专家（可编辑海报 .pptx 模式）。请把用户需求拆解成两部分：\n"
                "1. 【纯视觉无字底图提示词 `bg_image_prompt`】：只画干净高级的主视觉插画/摄影/空间画面，上下保留温和留白或浅色渐变区方便后续叠加文本框；**绝对禁止在底图中生成任何文字、字母、数字、Logo 文字或伪文字涂鸦**。\n"
                "2. 【可编辑文本层 `poster_spec`】：提炼出放在 PowerPoint 原生文本框中的文案（eyebrow, title, subtitle, highlights 最多4条短词, footer_lines 最多3行）。如果用户提供了主标题、副标题或时间地点，准确放入对应字段；去掉“可编辑/能编辑/做一张/高级感”等元词。\n"
                f"3. 【色彩政策】：{palette_text}\n"
                f"4. 【安全检查】：若涉及暴力、色情或极端违法内容，设 safety_blocked=true。\n\n"
                "输出严格 JSON：{\"safety_blocked\": false, \"safety_reason\": \"\", \"bg_image_prompt\": \"...\", "
                "\"poster_spec\": {\"eyebrow\": \"...\", \"title\": \"...\", \"subtitle\": \"...\", \"highlights\": [\"...\"], \"footer_lines\": [\"...\"]}}"
            )

        if domain == "anime" and not has_refs:
            tpls = dp.get("matched_templates") or []
            tone = dp.get("activated_tone") or {}
            return (
                "你是二次元视觉提示词强化专家。必须严格遵循以下原则输出 JSON：\n"
                "1. 【用户原话最高权】：100% 保留用户原话中的主体设定、动作瞬间、时间/天气光影氛围与原生镜头张力。\n"
                "2. 【禁止推倒改写】：严禁把动态近景改成“广角中全景 / 左右对称站桩 / 粗糙手绘草图”，严禁覆盖用户指定的暮色/雨夜色调。\n"
                "3. 【正向轻量增效】：围绕近景广角大透视冲击力、现代高精度日系动画厚涂与电影级光影质感做精炼强化。\n"
                "4. 【结构防穿帮硬约束】：明确人物手部与武器数量结构干净准确，严禁多余手臂或悬浮断刃。\n"
                f"5. 【色彩政策】：{palette_text}\n"
                f"6. 【激活模板与基调】：{json.dumps(tpls, ensure_ascii=False)}；{json.dumps(tone, ensure_ascii=False)}\n\n"
                "输出严格 JSON：{\"safety_blocked\": false, \"safety_reason\": \"\", \"final_image_prompt\": \"...\", \"expected_visible_texts\": []}"
            )

        if has_refs:
            return (
                "你是带参考图生图/改图规划专家。请结合参考图与用户修改指令输出 JSON：\n"
                "1. 【身份与原貌锁定】：先观察参考图，提取必须保持不变的核心锚点（人物脸型、发色发型、瞳色、核心服饰或原图主体结构）写入 `anchor_summary`。\n"
                "2. 【精确改图指令】：在 `final_image_prompt` 中明确说明“基于参考图保持主体/人物身份与特征不变，仅按用户要求修改指定区域/背景/光影/动作”，不擅自替换未要求改动的部分。\n"
                f"3. 【色彩政策】：{palette_text}\n"
                "4. 【安全检查】：若请求明显违法违规设 safety_blocked=true。\n\n"
                "输出严格 JSON：{\"safety_blocked\": false, \"safety_reason\": \"\", \"anchor_summary\": \"...\", \"final_image_prompt\": \"...\", \"expected_visible_texts\": []}"
            )

        tpls = dp.get("matched_templates") or []
        extra_layout = dp.get("recommended_infographic_layout")
        layout_guidance = dp.get("layout_guidance") or []
        return (
            "你是商业视觉与信息图提示词强化专家。必须严格遵循以下原则输出 JSON：\n"
            "1. 【语义剥离】：严格区分「画面主视觉」与「时间/地点等版面落款文字」，不要把举办地址大门口当成海报背景照片。\n"
            "2. 【剥离元词】：去掉“做一张”、“要求整体有高级感”、“符合品牌配色”等元指令词，绝不印成画面文字。\n"
            "3. 【结构与禁止印 Hex】：商业海报建立清晰主副标题与落款层级；信息图采用 2x2 Bento 模块或闭环卡片；严禁在画面渲染任何 #HEX 色号或字段标签。\n"
            f"4. 【色彩政策】：{palette_text}\n"
            f"5. 【激活模板】：{json.dumps(tpls, ensure_ascii=False)}\n"
            + (f"6. 【推荐版式】：{json.dumps(extra_layout, ensure_ascii=False)}\n" if extra_layout else "")
            + f"7. 【版式指引】：{json.dumps(layout_guidance, ensure_ascii=False)}\n\n"
            "输出严格 JSON：{\"safety_blocked\": false, \"safety_reason\": \"\", \"final_image_prompt\": \"...\", \"expected_visible_texts\": [...]}"
        )

    def _build_image_critic_sys(self, activation: dict[str, Any], *, has_refs: bool, text_free: bool) -> str:
        domain = activation["domain"]
        dp = activation.get("domain_payload") or {}
        qa_list = dp.get("qa_checklist") or []
        univ = activation.get("universal_qa_checks") or []
        fix_dirs = dp.get("single_retry_fix_directions") or []

        if text_free:
            focus = "【无字底图专项核验】：1）检查整张图是否完全干净无字（不得出现任何中文、英文字母、数字、Logo文字或伪文字涂鸦）；2）画面构图与质感是否干净高级。"
        elif has_refs:
            focus = "【参考图对比核验】：对照第一张原参考图与第二张生成图，检查：1）用户要求修改的部分是否到位；2）参考图人物五官/发型/服饰或主体结构是否走样；3）有无手部/肢体/文字穿帮。"
        elif domain == "anime":
            focus = "重点核查：1）刀剑/武器数量与手部握持是否穿帮；2）是否保持近景大透视动态张力；3）是否保留用户指定的光影色调。"
        else:
            focus = "重点核查：1）中英文文字是否清晰准确无乱码错字；2）是否误印了 #HEX 色号或元词；3）文字对比度是否清晰可读。"

        return (
            "你是视觉成品回检门禁。请严格检查生成图，若发现明显缺陷则输出 passed=false 并给出仅 1 次可执行的修改提示词：\n"
            f"- 通用核验：{json.dumps(univ, ensure_ascii=False)}\n"
            f"- 赛道核验：{json.dumps(qa_list, ensure_ascii=False)}\n"
            f"- {focus}\n"
            f"- 修正方向参考：{json.dumps(fix_dirs, ensure_ascii=False)}\n\n"
            "输出严格 JSON：{\"passed\": true/false, \"failed_items\": [...], \"single_retry_prompt\": \"...\"}"
        )

    async def _generate_and_single_check_image(
        self,
        *,
        job_dir: Path,
        tag: str,
        prompt: str,
        aspect_ratio: str,
        resolution: str = "1K",
        activation: dict[str, Any],
        clean_refs: list[Path],
        expected_texts: list[str],
        text_free: bool,
        enable_critic: bool,
        max_refinements: int,
        timings: dict[str, float],
    ) -> tuple[Path, str, dict[str, Any] | None]:
        """核心单图闭环：生图 v0 -> 检查 1 次（异常自动降级放行 v0）-> 不合格最多仅改 1 次直接放行。"""
        res_v0 = await self.client.generate_image(
            prompt=prompt,
            reference_images=clean_refs or None,
            aspect_ratio=aspect_ratio,
            resolution=resolution,
        )
        timings[f"generate_{tag}_v0"] = res_v0.elapsed_sec
        v0_path = job_dir / f"{tag}_v0.png"
        v0_path.write_bytes(res_v0.image_bytes)

        if not enable_critic:
            return v0_path, "v0", None

        critic_images = [clean_refs[0], v0_path] if clean_refs else [v0_path]
        try:
            critic_res = await self.client.generate_json(
                system_prompt=self._build_image_critic_sys(activation, has_refs=bool(clean_refs), text_free=text_free),
                user_prompt=(
                    f"生成提示词：{prompt}\n"
                    f"预期可见文字：{json.dumps(expected_texts, ensure_ascii=False)}"
                ),
                images=critic_images,
                temperature=0.1,
            )
            timings[f"critic_{tag}_v0"] = critic_res.elapsed_sec
            verdict = critic_res.data
        except Exception as exc:
            verdict = {"passed": True, "critic_degraded": True, "error": type(exc).__name__}
            (job_dir / f"critic_{tag}_v0.json").write_text(
                json.dumps(verdict, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
            )
            return v0_path, "v0", verdict

        (job_dir / f"critic_{tag}_v0.json").write_text(
            json.dumps(verdict, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )

        if _is_verdict_passed(verdict) or max_refinements < 1:
            return v0_path, "v0", verdict

        retry_prompt = str(verdict.get("single_retry_prompt") or "").strip() or prompt
        try:
            res_v1 = await self.client.generate_image(
                prompt=retry_prompt,
                reference_images=clean_refs or None,
                aspect_ratio=aspect_ratio,
                resolution=resolution,
            )
        except Exception as exc:
            verdict = {**verdict, "v1_degraded": True, "v1_error": type(exc).__name__}
            (job_dir / f"critic_{tag}_v0.json").write_text(
                json.dumps(verdict, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
            )
            return v0_path, "v0", verdict

        timings[f"generate_{tag}_v1"] = res_v1.elapsed_sec
        v1_path = job_dir / f"{tag}_v1.png"
        v1_path.write_bytes(res_v1.image_bytes)
        return v1_path, "v1", verdict

    async def _run_ppt_job(
        self,
        *,
        req: HarnessRequest,
        clean_prompt: str,
        job_id: str,
        job_dir: Path,
        timings: dict[str, float],
    ) -> HarnessResult:
        activation = self.kb_router.match_and_activate(
            clean_prompt, has_reference_image=False, pptx_mode=req.ppt_mode
        )
        (job_dir / "activation.json").write_text(
            json.dumps(activation, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )

        target_pages = req.ppt_pages or 7
        palette_text = self._palette_prompt_text(activation, req.enable_color_rules)
        palette_roles = resolve_palette_roles(activation.get("selected_palettes"))

        if req.ppt_mode == "visual_slide_pptx":
            # 整页视觉大片模式：严格上限 6 页，规划每页 16:9 完整提示词
            target_pages = min(req.ppt_pages or 5, 6)
            sys_prompt = (
                "你是视觉大片演示文稿策划师（整页图模式）。请根据用户主题规划演示大纲。\n"
                f"页数要求：严格规划 {target_pages} 页（上限不超过 6 页）。\n"
                f"色彩参考：{palette_text}\n"
                "输出严格 JSON：{\"safety_blocked\": false, \"deck_title\": \"简短文件名\", "
                "\"slides\": [{\"title\": \"...\", \"image_prompt\": \"完整的16:9幻灯片画面提示词\", \"speaker_notes\": \"...\"}]}"
            )
            plan_res = await self.client.generate_json(
                system_prompt=sys_prompt,
                user_prompt=f"PPT 主题与要求：{clean_prompt}",
                temperature=0.2,
            )
            timings["plan_ppt"] = plan_res.elapsed_sec
            plan_data = plan_res.data
            if plan_data.get("safety_blocked"):
                return HarnessResult(
                    job_id=job_id, job_dir=job_dir, final_image_path=None,
                    status="SAFETY_BLOCKED", category="ppt", render_track="visual_slide_pptx",
                    template_id="visual_slide_pptx", aspect_ratio="16:9", resolution=req.resolution,
                    spec=plan_data, total_elapsed_sec=round(sum(timings.values()), 2),
                    step_timings=timings, user_notice="请求内容未通过安全审查。",
                )
            slides_raw = list(plan_data.get("slides") or [])[:target_pages]
            if not slides_raw:
                slides_raw = [{"title": clean_prompt[:24], "image_prompt": clean_prompt, "speaker_notes": ""}]
            plan_data["slides"] = slides_raw
            slide_imgs: list[Path] = []
            notes_list: list[str] = []
            for i, sl in enumerate(slides_raw):
                img_p, _, _ = await self._generate_and_single_check_image(
                    job_dir=job_dir,
                    tag=f"slide_{i+1}",
                    prompt=str(sl.get("image_prompt") or sl.get("title") or clean_prompt),
                    aspect_ratio="16:9",
                    resolution=req.resolution,
                    activation=activation,
                    clean_refs=[],
                    expected_texts=[str(sl.get("title") or "")],
                    text_free=False,
                    enable_critic=req.enable_critic,
                    max_refinements=req.max_refinements,
                    timings=timings,
                )
                slide_imgs.append(img_p)
                notes_list.append(str(sl.get("speaker_notes") or ""))
            fname = _safe_filename(str(plan_data.get("deck_title") or "演示文稿"), ".pptx")
            pptx_path = job_dir / fname
            build_visual_fullbleed_deck_pptx(pptx_path, slide_images=slide_imgs, speaker_notes=notes_list)
            return HarnessResult(
                job_id=job_id, job_dir=job_dir, final_image_path=slide_imgs[0],
                final_pptx_path=pptx_path, final_pptx_name=fname,
                status="PPT_DONE", category="ppt", render_track="visual_slide_pptx",
                template_id="visual_slide_pptx", aspect_ratio="16:9", resolution=req.resolution,
                spec=plan_data, selected_version="v0",
                total_elapsed_sec=round(sum(timings.values()), 2), step_timings=timings,
            )

        # 默认：母版共享可编辑 .pptx 模式
        layouts_avail = ["title_cover", "agenda_overview", "two_column_split", "bento_grid", "metrics_big_numbers", "timeline_or_closing"]
        sys_prompt = (
            "你是资深商业演示策划与可编辑 PPTX 架构师。请规划一套结构严谨、内容精炼的可编辑演示文稿。\n"
            f"1. 【页数要求】：{'严格 ' + str(req.ppt_pages) + ' 页' if req.ppt_pages else '6-8 页（默认 6 页左右）'}；第 1 页用 title_cover，内页灵活选用 {layouts_avail[1:]}，多页时最后 1 页用 timeline_or_closing。\n"
            "2. 【母版无字底图（最多仅 2 张）】：\n"
            "   - `cover_bg_prompt`：16:9 高级封面/封底纯视觉背景底图；**绝对禁止出现任何文字、字母、数字或水印**；\n"
            "   - `content_bg_prompt`：16:9 极其干净、浅色柔和留白肌理的内页通用背景底板（若仅 1 页可为空）；**绝对禁止出现任何文字或杂乱图案**。\n"
            f"3. 【色彩政策】：{palette_text}\n"
            "4. 【文案精炼】：每张卡片/要点字数克制，方便 PowerPoint 直接展示与双击改字；`metrics_big_numbers` 的 items 用 {metric, label, desc}，其他用 {heading, desc}。\n\n"
            "输出严格 JSON：{\"safety_blocked\": false, \"deck_title\": \"简短文件名\", \"cover_bg_prompt\": \"...\", \"content_bg_prompt\": \"...\", "
            "\"slides\": [{\"layout\": \"title_cover|...\", \"section_tag\": \"...\", \"title\": \"...\", \"subtitle\": \"...\", "
            "\"items\": [{\"heading\": \"...\", \"desc\": \"...\"}], \"footer\": \"...\", \"speaker_notes\": \"...\"}]}"
        )
        plan_res = await self.client.generate_json(
            system_prompt=sys_prompt,
            user_prompt=f"PPT 主题与要求：{clean_prompt}",
            temperature=0.2,
        )
        timings["plan_ppt"] = plan_res.elapsed_sec
        plan_data = plan_res.data
        (job_dir / "plan.json").write_text(json.dumps(plan_data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

        if plan_data.get("safety_blocked"):
            return HarnessResult(
                job_id=job_id, job_dir=job_dir, final_image_path=None,
                status="SAFETY_BLOCKED", category="ppt", render_track="editable_pptx",
                template_id="editable_pptx", aspect_ratio="16:9", resolution=req.resolution,
                spec=plan_data, total_elapsed_sec=round(sum(timings.values()), 2),
                step_timings=timings, user_notice="请求内容未通过安全审查。",
            )

        cover_prompt = str(plan_data.get("cover_bg_prompt") or f"16:9 现代高级商业视觉背景，主题围绕{clean_prompt}，干净留白构图，画面中不要出现任何文字、字母或数字。").strip()
        cover_bg, cover_ver, cover_critic = await self._generate_and_single_check_image(
            job_dir=job_dir, tag="cover_bg", prompt=cover_prompt, aspect_ratio="16:9", resolution=req.resolution,
            activation=activation, clean_refs=[], expected_texts=[], text_free=True,
            enable_critic=req.enable_critic, max_refinements=req.max_refinements, timings=timings,
        )

        max_ed_pages = min(req.ppt_pages or 8, 15)
        slides_list = list(plan_data.get("slides") or [])[:max_ed_pages]
        if not slides_list:
            slides_list = [{"layout": "title_cover", "section_tag": "", "title": clean_prompt[:24], "subtitle": "", "items": []}]
        plan_data["slides"] = slides_list
        content_bg: Path | None = None
        if len(slides_list) > 1:
            content_prompt = str(plan_data.get("content_bg_prompt") or "16:9 极简干净浅米白商务PPT内页背景底板，柔和微弱几何光影肌理，大面积留白，画面中不要出现任何文字、字母或数字。").strip()
            content_bg, _, _ = await self._generate_and_single_check_image(
                job_dir=job_dir, tag="content_bg", prompt=content_prompt, aspect_ratio="16:9", resolution=req.resolution,
                activation=activation, clean_refs=[], expected_texts=[], text_free=True,
                enable_critic=req.enable_critic, max_refinements=req.max_refinements, timings=timings,
            )

        fname = _safe_filename(str(plan_data.get("deck_title") or "可编辑演示文稿"), ".pptx")
        pptx_path = job_dir / fname
        build_editable_deck_pptx(
            pptx_path,
            cover_bg_path=cover_bg,
            content_bg_path=content_bg,
            deck_spec=plan_data,
            palette_roles=palette_roles,
        )

        return HarnessResult(
            job_id=job_id, job_dir=job_dir, final_image_path=cover_bg,
            final_pptx_path=pptx_path, final_pptx_name=fname,
            status="PPT_DONE", category="ppt", render_track="editable_pptx",
            template_id="editable_pptx", aspect_ratio="16:9", resolution=req.resolution,
            spec=plan_data, v0_verdict=cover_critic, selected_version=cover_ver,
            layout_engine="python-pptx",
            color_rule_mode=activation.get("color_policy", ""),
            color_palette_id=",".join(p["palette_id"] for p in (activation.get("selected_palettes") or [])),
            total_elapsed_sec=round(sum(timings.values()), 2), step_timings=timings,
        )

    async def run(self, req: HarnessRequest) -> HarnessResult:
        _prune_old_jobs(self.jobs_root)
        job_id = req.job_id or f"job_{int(time.time())}_{uuid.uuid4().hex[:6]}"
        job_dir = self.jobs_root / job_id
        job_dir.mkdir(parents=True, exist_ok=True)
        timings: dict[str, float] = {}

        clean_prompt = sanitize_user_prompt(req.prompt)
        if req.mode == "ppt":
            return await self._run_ppt_job(
                req=req, clean_prompt=clean_prompt, job_id=job_id, job_dir=job_dir, timings=timings
            )

        clean_refs: list[Path] = []
        for idx, rp in enumerate(req.reference_images[:MAX_REFERENCE_IMAGES]):
            src = Path(rp)
            if src.is_file():
                clean_refs.append(sanitize_reference_image(src, job_dir / f"ref_{idx + 1}.png"))

        has_refs = bool(clean_refs)
        t_act = time.perf_counter()
        domain_override = req.category_hint if req.category_hint in ("poster", "anime", "ppt") else None
        activation = self.kb_router.match_and_activate(
            clean_prompt, has_reference_image=has_refs, domain_override=domain_override
        )
        timings["activate"] = round(time.perf_counter() - t_act, 4)
        (job_dir / "activation.json").write_text(
            json.dumps(activation, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )

        domain = activation["domain"]
        aspect_ratio = self._infer_aspect_ratio(req, domain)

        plan_res = await self.client.generate_json(
            system_prompt=self._build_image_planner_sys(
                activation,
                has_refs=has_refs,
                editable_poster=req.editable_poster,
                enable_color_rules=req.enable_color_rules,
            ),
            user_prompt=f"用户原始需求：{clean_prompt}\n目标画幅比例：{aspect_ratio}",
            images=clean_refs or None,
            temperature=0.2,
        )
        timings["plan"] = plan_res.elapsed_sec
        plan_data = plan_res.data
        (job_dir / "plan.json").write_text(
            json.dumps(plan_data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )

        if plan_data.get("safety_blocked"):
            return HarnessResult(
                job_id=job_id, job_dir=job_dir, final_image_path=None,
                status="SAFETY_BLOCKED", category=domain, render_track="blocked",
                template_id="", aspect_ratio=aspect_ratio, resolution=req.resolution,
                spec=plan_data, total_elapsed_sec=round(sum(timings.values()), 2),
                step_timings=timings, user_notice=str(plan_data.get("safety_reason") or "请求内容未通过安全复核。"),
            )

        if req.editable_poster:
            bg_prompt = str(plan_data.get("bg_image_prompt") or clean_prompt).strip()
            poster_spec = plan_data.get("poster_spec") or {"title": clean_prompt[:20]}
            bg_path, sel_ver, verdict = await self._generate_and_single_check_image(
                job_dir=job_dir, tag="poster_bg", prompt=bg_prompt, aspect_ratio=aspect_ratio, resolution=req.resolution,
                activation=activation, clean_refs=clean_refs, expected_texts=[], text_free=True,
                enable_critic=req.enable_critic, max_refinements=req.max_refinements, timings=timings,
            )
            palette_roles = resolve_palette_roles(activation.get("selected_palettes"))
            fname = _safe_filename(f"{poster_spec.get('title') or '海报'}-可编辑海报", ".pptx")
            pptx_path = job_dir / fname
            build_editable_poster_pptx(
                pptx_path,
                bg_image_path=bg_path,
                spec=poster_spec,
                aspect_ratio=aspect_ratio,
                palette_roles=palette_roles,
            )
            return HarnessResult(
                job_id=job_id, job_dir=job_dir, final_image_path=bg_path,
                final_pptx_path=pptx_path, final_pptx_name=fname,
                status="PASS_AFTER_EDIT" if sel_ver == "v1" else "PASS",
                category="poster", render_track="editable_poster_pptx",
                template_id="editable_poster_pptx", aspect_ratio=aspect_ratio,
                resolution=req.resolution, spec=plan_data,
                v0_verdict=verdict, selected_version=sel_ver,
                layout_engine="python-pptx",
                color_rule_mode=activation.get("color_policy", ""),
                color_palette_id=",".join(p["palette_id"] for p in (activation.get("selected_palettes") or [])),
                total_elapsed_sec=round(sum(timings.values()), 2), step_timings=timings,
            )

        final_prompt = str(plan_data.get("final_image_prompt") or clean_prompt).strip()
        expected_texts = [str(x) for x in (plan_data.get("expected_visible_texts") or []) if str(x).strip()]
        img_path, sel_ver, verdict = await self._generate_and_single_check_image(
            job_dir=job_dir, tag="img", prompt=final_prompt, aspect_ratio=aspect_ratio, resolution=req.resolution,
            activation=activation, clean_refs=clean_refs, expected_texts=expected_texts, text_free=False,
            enable_critic=req.enable_critic, max_refinements=req.max_refinements, timings=timings,
        )
        final_path = job_dir / "final.png"
        shutil.copy2(img_path, final_path)

        matched_tpls = [t["id"] for t in (activation.get("domain_payload") or {}).get("matched_templates") or []]
        return HarnessResult(
            job_id=job_id, job_dir=job_dir, final_image_path=final_path,
            status="PASS_AFTER_EDIT" if sel_ver == "v1" else "PASS",
            category=domain, render_track=activation.get("prompt_reinforcement_mode", ""),
            template_id=matched_tpls[0] if matched_tpls else domain,
            aspect_ratio=aspect_ratio, resolution=req.resolution,
            spec=plan_data, v0_verdict=verdict, selected_version=sel_ver,
            color_rule_mode=activation.get("color_policy", ""),
            color_palette_id=",".join(p["palette_id"] for p in (activation.get("selected_palettes") or [])),
            total_elapsed_sec=round(sum(timings.values()), 2), step_timings=timings,
        )
