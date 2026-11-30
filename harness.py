"""纯 Python 固定状态机生图工作流核心引擎。

流程（零 Agent CLI、零本地显卡、零 Shell 风险）：
1. 输入清洗与参考图安全重编码
2. 分类与单模板路由（enum{poster_native, poster_layout, anime}）
3. 参考图不可变特征提取（二次元带图时）
4. 单模板规划 -> 严格 JSON spec（锁定文案 / 构图 / 配色 / 画幅 / 禁用项）
5. 云端出图（支持生成与定向修改）
6. 质检闭环（海报盲转写字符比对 + 二次元特征表逐项 是/否 + 内容安全检查）
7. 最多 1 轮 Edit-to-Fix 定点修正，始终保留 v0，v0/v1 按分数择优
8. 若为图文分离海报，执行本地无头浏览器 HTML/CSS 精准排版合成 final.png
"""

from __future__ import annotations

import json
import re
import shutil
import time
import uuid
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from PIL import Image

from .critic import (
    CriticVerdict,
    OcrHook,
    evaluate_anime,
    evaluate_poster_base_clean,
    evaluate_poster_native,
)
from .gemini_client import GeminiClient, GeminiEnvConfig, load_gemini_env
from .layout_renderer import PosterLayoutFields, render_poster_layout
from .template_registry import StyleTemplate, TemplateRegistry

MAX_PROMPT_LEN = 1200
MAX_REFERENCE_IMAGES = 4
MAX_REF_SIDE = 2048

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


@dataclass(slots=True)
class HarnessRequest:
    prompt: str
    mode: str = "generate"                 # "generate" | "edit"
    category_hint: str | None = None       # None | "poster" | "anime"
    force_layout: bool = False             # True -> 图文分离零错字排版模式
    aspect_ratio: str | None = None        # None | "1:1" | "3:4" | "4:3" | "9:16" | "16:9"
    resolution: str = "1K"                 # "1K" | "2K"
    reference_images: list[Path] = field(default_factory=list)
    enable_critic: bool = True
    max_refinements: int = 1
    job_id: str | None = None


@dataclass(slots=True)
class HarnessResult:
    job_id: str
    job_dir: Path
    final_image_path: Path | None
    status: str                            # PASS | PASS_AFTER_EDIT | FALLBACK_V0 | SAFETY_BLOCKED | DIRECT_DONE
    category: str
    render_track: str
    template_id: str
    aspect_ratio: str
    resolution: str
    spec: dict[str, Any]
    v0_verdict: dict[str, Any] | None = None
    v1_verdict: dict[str, Any] | None = None
    selected_version: str = "v0"
    layout_engine: str = ""
    total_elapsed_sec: float = 0.0
    step_timings: dict[str, float] = field(default_factory=dict)
    user_notice: str = ""

    def to_report_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["job_dir"] = str(self.job_dir)
        d["final_image_path"] = str(self.final_image_path) if self.final_image_path else None
        return d


class ImageHarnessEngine:
    def __init__(
        self,
        *,
        client: GeminiClient | None = None,
        env_config: GeminiEnvConfig | None = None,
        jobs_root: Path | str | None = None,
        registry: TemplateRegistry | None = None,
        ocr_hook: OcrHook | None = None,
    ):
        if client is not None:
            self.client = client
        else:
            cfg = env_config or load_gemini_env()
            self.client = GeminiClient(cfg)
        self.jobs_root = Path(jobs_root) if jobs_root else (Path(__file__).resolve().parent / ".runtime" / "jobs")
        self.registry = registry or TemplateRegistry()
        self.ocr_hook = ocr_hook

    async def _classify(self, prompt: str, *, category_hint: str | None, force_layout: bool) -> tuple[str, StyleTemplate, float]:
        if force_layout:
            tpl = self.registry.match(prompt, category_hint="poster", force_layout=True)
            return "poster", tpl, 0.0

        lowered = prompt.casefold()
        poster_hits = sum(
            1
            for k in (
                "海报", "封面", "宣传", "活动", "招募", "招新", "信息图",
                "图解", "攻略", "卡片", "通知", "公告", "展览", "音乐节",
                "poster", "infographic", "cover",
            )
            if k in lowered
        )
        anime_hits = sum(
            1
            for k in (
                "二次元", "动漫", "角色", "少女", "少年", "立绘", "插画",
                "同人", "头像", "q版", "赛璐璐", "厚涂", "anime", "chibi",
            )
            if k in lowered
        )

        if category_hint in {"poster", "anime"}:
            cat = category_hint
            tpl = self.registry.match(prompt, category_hint=cat)
            return cat, tpl, 0.0

        if poster_hits > anime_hits and poster_hits > 0:
            tpl = self.registry.match(prompt, category_hint="poster")
            return "poster", tpl, 0.0
        if anime_hits > poster_hits and anime_hits > 0:
            tpl = self.registry.match(prompt, category_hint="anime")
            return "anime", tpl, 0.0

        system_prompt = (
            "将用户的画图需求分类为 poster 或 anime，并从模板列表里选出最匹配的 1 个 template_id。\n"
            f"可选模板：\n{self.registry.catalog_summary()}\n"
            "注意：不要主动选 poster_clean_layout_template，除非用户明确要求「图文分离/精准排版/零错字模板」。\n"
            "仅输出 JSON：{\"category\": \"poster\"|\"anime\", \"template_id\": \"...\"}"
        )
        res = await self.client.generate_json(
            system_prompt=system_prompt,
            user_prompt=f"用户需求：{prompt}",
            model=self.client.config.vlm_model,
            temperature=0.0,
            max_output_tokens=256,
            thinking_level="low",
            timeout_sec=25.0,
        )
        cat = str(res.data.get("category") or "anime").strip().lower()
        if cat not in {"poster", "anime"}:
            cat = "anime"
        tid = str(res.data.get("template_id") or "").strip()
        if tid == "poster_clean_layout_template":
            tid = ""
        tpl = self.registry.match(prompt, category_hint=cat, explicit_template_id=tid or None)
        return cat, tpl, res.elapsed_sec

    async def _extract_character_anchors(self, ref_paths: list[Path], user_prompt: str) -> tuple[dict[str, Any], float]:
        system_prompt = (
            "你是二次元角色设定观察员。请从参考图中精准提取角色的不可变外观锚点，"
            "用于后续生图时严格保持人物一致性。只描述画面真实可见特征，不要脑补。\n"
            "仅输出 JSON：\n"
            "{\"hair_color\": \"\", \"hairstyle\": \"\", \"eye_color\": \"\", "
            "\"outfit\": \"\", \"signature_accessories\": \"\", \"art_style_hint\": \"\"}"
        )
        res = await self.client.generate_json(
            system_prompt=system_prompt,
            user_prompt=f"用户打算基于参考图创作：{user_prompt}\n请提取参考图中主角的不可变视觉特征。",
            images=ref_paths[:2],
            temperature=0.0,
            max_output_tokens=4096,
            thinking_level="auto",
        )
        return res.data, res.elapsed_sec

    async def _plan_spec(
        self,
        *,
        user_prompt: str,
        mode: str,
        template: StyleTemplate,
        aspect_ratio_override: str | None,
        character_anchors: dict[str, Any] | None,
        has_references: bool,
    ) -> tuple[dict[str, Any], float]:
        tpl_block = template.to_prompt_block(self.registry.global_defaults)
        anchor_block = ""
        if character_anchors:
            anchor_block = "\n【参考图已提取的角色不可变特征（必须原样锁定进 final_prompt）】\n" + json.dumps(
                character_anchors, ensure_ascii=False
            )

        if template.render_track == "poster_layout":
            extra_rule = (
                "本次走「图文分离」模式：\n"
                "1. final_prompt 必须明确要求生成**彻底不含任何文字、字母、数字或招牌符号的纯视觉底图**，且顶部 30% 保留干净简洁留白区；\n"
                "2. 同时把需要程序叠加的精准中文文案填入 layout_fields（brand_kicker, title, subtitle, badges[最多3个短标签], footer_left, footer_right, accent_color十六进制, theme为light或dark）；\n"
                "3. locked_texts 保持空数组 []（因为底图不应有字）。"
            )
        elif template.category == "poster":
            extra_rule = (
                "本次走「海报原生出字」模式：\n"
                "1. 从用户需求中抽取必须一字不差渲染在画面里的核心中文短句（主标题、副标题、最多 3 个短标签/落款），放入 locked_texts（每条尽量简洁，绝不编造长段废话）；\n"
                "2. 在 final_prompt 中用引号明确写出每一条 locked_texts 及其所在版式位置与大小层级，强调简体中文笔画清晰工整、绝不错字乱码；\n"
                "3. layout_fields 置空对象 {}。"
            )
        else:
            extra_rule = (
                "本次走「二次元/角色插画」模式：\n"
                "1. 明确写清画风、景别、镜头角度、人物动作表情、光影方向、环境叙事与景深；\n"
                "2. 若有参考图且非换装要求，必须原样复述参考图不可变特征表；\n"
                "3. 除非用户明确要求画面出现文字，否则 locked_texts 为 []，并在 final_prompt 明确声明画面无任何文字或水印；\n"
                "4. layout_fields 置空对象 {}。"
            )

        edit_rule = (
            "\n【当前为精改模式】必须基于提供的参考图进行定向修改，保留原图未要求改动的主体、构图和身份特征，严禁重画成无关画面。"
            if mode == "edit" and has_references
            else ""
        )

        system_prompt = (
            "你是资深视觉导演与生图提示词规划师。请严格按照命中的单个模板规范，将用户口语需求转化为结构化生图规格 JSON。\n"
            f"{tpl_block}{anchor_block}\n\n{extra_rule}{edit_rule}\n\n"
            "注意：\n"
            "- 用中文编写 final_prompt，语言凝练具体、画面感强；\n"
            "- 严禁把色号（如 #E8A598）或字段名写进可能被渲染成画面文字的位置；\n"
            "- aspect_ratio 仅能从 [\"1:1\", \"3:4\", \"4:3\", \"9:16\", \"16:9\"] 中选一个。\n"
            "仅输出严格 JSON：\n"
            "{\n"
            "  \"aspect_ratio\": \"3:4\",\n"
            "  \"subject\": \"核心主体\",\n"
            "  \"composition\": \"构图与留白\",\n"
            "  \"lighting_and_palette\": \"光影与配色\",\n"
            "  \"locked_texts\": [\"...\"],\n"
            "  \"layout_fields\": {},\n"
            "  \"negative_constraints\": [\"...\"],\n"
            "  \"final_prompt\": \"最终可直接发给生图模型的完整高质量提示词\"\n"
            "}"
        )
        user_msg = f"用户原始需求：{user_prompt}"
        if aspect_ratio_override:
            user_msg += f"\n用户指定画幅：{aspect_ratio_override}（必须严格采用此画幅）"

        res = await self.client.generate_json(
            system_prompt=system_prompt,
            user_prompt=user_msg,
            temperature=0.25,
            max_output_tokens=8192,
            thinking_level="auto",
        )
        spec = res.data
        if aspect_ratio_override in {"1:1", "3:4", "4:3", "9:16", "16:9"}:
            spec["aspect_ratio"] = aspect_ratio_override
        elif spec.get("aspect_ratio") not in {"1:1", "3:4", "4:3", "9:16", "16:9"}:
            spec["aspect_ratio"] = template.default_aspect_ratio

        if not str(spec.get("final_prompt") or "").strip():
            spec["final_prompt"] = user_prompt
        if not isinstance(spec.get("locked_texts"), list):
            spec["locked_texts"] = []
        if not isinstance(spec.get("layout_fields"), dict):
            spec["layout_fields"] = {}
        return spec, res.elapsed_sec

    def _build_edit_prompt(self, *, track: str, spec: dict[str, Any], verdict: CriticVerdict) -> str:
        locked = [str(x) for x in (spec.get("locked_texts") or []) if str(x).strip()]
        if track == "poster_native":
            locked_str = "；".join(f"「{t}」" for t in locked) if locked else "无"
            return (
                "请严格基于第一张待修改的海报初图进行局部定点修正，尽量保留原本已经画好的构图、配色、画风与主体：\n"
                f"- 重点修正区域：{verdict.defect_region or '文字及构图瑕疵区域'}\n"
                f"- 具体修改指令：{verdict.fix_instruction}\n"
                f"- 必须一字不差、笔画清晰工整呈现的锁定文字：{locked_str}\n"
                "- 禁止引入新的错别字、乱码或杂乱装饰，保持画面干净高级。"
            )
        if track == "poster_layout":
            return (
                "请严格基于这张底图进行局部修正，保留整体画面氛围与主体质感：\n"
                f"- 具体修改指令：{verdict.fix_instruction}\n"
                "- 强制要求：彻底移除画面中所有文字、数字、字母与招牌符号，并保持画面顶部 30% 为干净柔和的留白区。"
            )
        return (
            "请严格基于待修改的二次元初图进行局部定点修正（若附带原始角色参考图，请严格还原参考图中的角色发色、瞳色与服饰特征），"
            "保留原本已画好的整体构图、光影与氛围：\n"
            f"- 重点修正区域：{verdict.defect_region or '局部瑕疵位置'}\n"
            f"- 具体修改指令：{verdict.fix_instruction}\n"
            "- 保持精致二次元画风，不要添加任何多余文字或水印。"
        )

    async def _evaluate(
        self,
        *,
        track: str,
        image_path: Path,
        user_prompt: str,
        spec: dict[str, Any],
        character_anchors: dict[str, Any] | None,
        ref_paths: list[Path],
    ) -> CriticVerdict:
        if track == "poster_native":
            return await evaluate_poster_native(
                self.client,
                image_path,
                user_request=user_prompt,
                locked_texts=[str(x) for x in (spec.get("locked_texts") or [])],
                ocr_hook=self.ocr_hook,
            )
        if track == "poster_layout":
            return await evaluate_poster_base_clean(
                self.client,
                image_path,
                user_request=user_prompt,
                ocr_hook=self.ocr_hook,
            )
        return await evaluate_anime(
            self.client,
            image_path,
            user_request=user_prompt,
            character_anchors=character_anchors,
            reference_images=ref_paths,
        )

    async def run(self, request: HarnessRequest) -> HarnessResult:
        t_start = time.perf_counter()
        timings: dict[str, float] = {}

        clean_prompt = sanitize_user_prompt(request.prompt)
        if not clean_prompt:
            raise ValueError("提示词为空或不包含有效内容")

        job_id = request.job_id or f"{time.strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:8]}"
        job_dir = self.jobs_root / job_id
        refs_dir = job_dir / "refs"
        job_dir.mkdir(parents=True, exist_ok=True)

        # 1. 参考图安全清洗与重编码
        sanitized_refs: list[Path] = []
        for idx, raw_ref in enumerate(request.reference_images[:MAX_REFERENCE_IMAGES]):
            src = Path(raw_ref)
            if src.is_file():
                dst = refs_dir / f"ref_{idx + 1}.png"
                sanitized_refs.append(sanitize_reference_image(src, dst))

        # 2. 分类 + 命中单个视觉模板
        category, template, t_cls = await self._classify(
            clean_prompt,
            category_hint=request.category_hint,
            force_layout=request.force_layout,
        )
        timings["classify"] = t_cls

        # 3. 二次元带参考图时先提取角色不可变特征表
        character_anchors: dict[str, Any] | None = None
        if category == "anime" and sanitized_refs:
            character_anchors, t_anchor = await self._extract_character_anchors(sanitized_refs, clean_prompt)
            timings["extract_anchors"] = t_anchor

        # 4. 规划严格 JSON spec
        spec, t_plan = await self._plan_spec(
            user_prompt=clean_prompt,
            mode=request.mode,
            template=template,
            aspect_ratio_override=request.aspect_ratio,
            character_anchors=character_anchors,
            has_references=bool(sanitized_refs),
        )
        timings["plan"] = t_plan
        spec["category"] = category
        spec["render_track"] = template.render_track
        spec["template_id"] = template.id
        if character_anchors:
            spec["character_anchors"] = character_anchors
        (job_dir / "spec.json").write_text(json.dumps(spec, ensure_ascii=False, indent=2), encoding="utf-8")

        aspect_ratio = str(spec["aspect_ratio"])
        resolution = request.resolution or "1K"

        # 5. 初次云端出图 -> v0
        v0_res = await self.client.generate_image(
            prompt=str(spec["final_prompt"]),
            reference_images=sanitized_refs,
            aspect_ratio=aspect_ratio,
            resolution=resolution,
        )
        timings["generate_v0"] = v0_res.elapsed_sec
        v0_ext = ".jpg" if "jpeg" in v0_res.mime_type else ".png"
        v0_path = job_dir / f"v0{v0_ext}"
        v0_path.write_bytes(v0_res.image_bytes)

        v0_verdict: CriticVerdict | None = None
        v1_verdict: CriticVerdict | None = None
        winner_path = v0_path
        selected_version = "v0"
        status = "DIRECT_DONE"
        user_notice = ""

        # 6. 质检 + 最多 1 轮 Edit-to-Fix + v0/v1 择优
        if request.enable_critic:
            v0_verdict = await self._evaluate(
                track=template.render_track,
                image_path=v0_path,
                user_prompt=clean_prompt,
                spec=spec,
                character_anchors=character_anchors,
                ref_paths=sanitized_refs,
            )
            timings["critic_v0"] = v0_verdict.elapsed_sec

            if not v0_verdict.content_safe:
                status = "SAFETY_BLOCKED"
                winner_path = None
                user_notice = "这张生成图未通过内容安全复核，已拦截不予发送。请调整画面描述后再试。"
            elif v0_verdict.passed:
                status = "PASS"
            elif request.max_refinements >= 1 and v0_verdict.fix_instruction:
                edit_prompt = self._build_edit_prompt(
                    track=template.render_track, spec=spec, verdict=v0_verdict
                )
                (job_dir / "edit_prompt.txt").write_text(edit_prompt, encoding="utf-8")
                edit_refs = [v0_path] + (sanitized_refs[:1] if category == "anime" and sanitized_refs else [])
                try:
                    v1_res = await self.client.generate_image(
                        prompt=edit_prompt,
                        reference_images=edit_refs,
                        aspect_ratio=aspect_ratio,
                        resolution=resolution,
                    )
                    timings["generate_v1"] = v1_res.elapsed_sec
                    v1_ext = ".jpg" if "jpeg" in v1_res.mime_type else ".png"
                    v1_path = job_dir / f"v1{v1_ext}"
                    v1_path.write_bytes(v1_res.image_bytes)

                    v1_verdict = await self._evaluate(
                        track=template.render_track,
                        image_path=v1_path,
                        user_prompt=clean_prompt,
                        spec=spec,
                        character_anchors=character_anchors,
                        ref_paths=sanitized_refs,
                    )
                    timings["critic_v1"] = v1_verdict.elapsed_sec

                    if not v1_verdict.content_safe:
                        winner_path = v0_path
                        selected_version = "v0"
                        status = "FALLBACK_V0"
                    elif v1_verdict.passed or v1_verdict.score > v0_verdict.score:
                        winner_path = v1_path
                        selected_version = "v1"
                        status = "PASS_AFTER_EDIT" if v1_verdict.passed else "FALLBACK_V1_BETTER"
                    else:
                        winner_path = v0_path
                        selected_version = "v0"
                        status = "FALLBACK_V0"
                except Exception as exc:
                    timings["edit_error"] = 0.0
                    (job_dir / "edit_error.txt").write_text(str(exc), encoding="utf-8")
                    winner_path = v0_path
                    selected_version = "v0"
                    status = "FALLBACK_V0"
            else:
                status = "FALLBACK_V0"

        # 7. 最终成图落盘（若为图文分离模式则叠加本地 HTML/CSS 排版）
        final_path: Path | None = None
        layout_engine = ""
        if winner_path is not None:
            if template.render_track == "poster_layout":
                lf = spec.get("layout_fields") or {}
                fields = PosterLayoutFields(
                    brand_kicker=str(lf.get("brand_kicker") or ""),
                    title=str(lf.get("title") or clean_prompt[:18]),
                    subtitle=str(lf.get("subtitle") or ""),
                    badges=[str(b) for b in (lf.get("badges") or []) if str(b).strip()],
                    footer_left=str(lf.get("footer_left") or ""),
                    footer_right=str(lf.get("footer_right") or ""),
                    accent_color=str(lf.get("accent_color") or "#D97757"),
                    theme="dark" if str(lf.get("theme") or "light").lower() == "dark" else "light",
                )
                t_lay = time.perf_counter()
                final_path = job_dir / "final.png"
                _, layout_engine = await render_poster_layout(
                    winner_path, final_path, fields, aspect_ratio=aspect_ratio
                )
                timings["layout_render"] = round(time.perf_counter() - t_lay, 2)
            else:
                final_path = job_dir / f"final{winner_path.suffix}"
                shutil.copy2(winner_path, final_path)

        result = HarnessResult(
            job_id=job_id,
            job_dir=job_dir,
            final_image_path=final_path,
            status=status,
            category=category,
            render_track=template.render_track,
            template_id=template.id,
            aspect_ratio=aspect_ratio,
            resolution=resolution,
            spec=spec,
            v0_verdict=asdict(v0_verdict) if v0_verdict else None,
            v1_verdict=asdict(v1_verdict) if v1_verdict else None,
            selected_version=selected_version,
            layout_engine=layout_engine,
            total_elapsed_sec=round(time.perf_counter() - t_start, 2),
            step_timings=timings,
            user_notice=user_notice,
        )
        (job_dir / "report.json").write_text(
            json.dumps(result.to_report_dict(), ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        return result
