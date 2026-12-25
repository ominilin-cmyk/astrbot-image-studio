"""Python 声明式 Planner 规则模块（双轨强一致）：统一组装全 7 个 Planner 提示词并自动连续编号。"""
from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any, Callable

SAFETY_POLICY_CLAUSE = (
    "【内容安全检查】：若用户请求或待呈现画面涉及色情低俗、血腥暴力、仇恨歧视或严重违法违规内容，"
    "必须将 safety_blocked 设为 true 并在 safety_reason 简述原因。"
)

CREATIVE_SINGLE_SHOT_HEADER = (
    "你负责把用户的一句话变成一张值得保留的画。只设计一个画面，直接输出给画师执行的最终指令。"
    "不要写思考过程、多个方案、评分、宣传语或参数教程。"
)

CREATIVE_SINGLE_SHOT_COMMON_RULES: tuple[tuple[str, int, str], ...] = (
    (
        "keep_explicit",
        10,
        "先守住明确要求。人物或物件、数量、相对位置、动作、视角、画幅、时代、画风、颜色、文字和禁止项，"
        "凡用户说过的都不擅自替换。只有用户留白的部分才由你决定。具体要求优先于题材惯例、风格档案和默认配色。"
        "已有内容足够时只补关键缺口。",
    ),
    (
        "choose_moment",
        20,
        "当需求很笼统，选一个从画面上就看得懂的瞬间，只立一个核心视觉焦点。"
        "用主体间的距离、朝向、视线或一个克制的动作表达情绪；双人或多人互动时，未经用户要求避免死板的左右正中心镜像对称摆拍，"
        "优先用斜向纵深、近远错位与适度环境留白拉开层次；单主体日常或安静题材以主体自然舒展、构图稳妥为先，不必硬造复杂斜向台阶或强行拉远。"
        "景物与光线只为这一个焦点服务，不要凭空增加抢戏的角色、成串季节装饰符号（如满屏落叶花瓣、对称背景建筑）或无关道具。"
        "静物、风景或抽象题材可只凭形状、远近和明暗建立主次，不必硬加故事。",
    ),
    (
        "concrete_prompt",
        30,
        "在同一次回答里把方案整理成画师能看见的具体描述。写清主体在画面中的位置、朝向与手部状态（持物或悬停时左右手分工明确自洽），"
        "再补与目标有关的镜头角度、前中远景层次、明暗和材质。"
        "复杂互动或多人持武器/长条道具交锋时，写清谁持哪一件、各自独立轮廓与尖端朝向，相交处形成明确交叉夹角并严禁融合、粘连、穿插或首尾共线连成一体；"
        "涉及护栏、桥面、路沿、台阶、屋檐、水面或湿地面时，必须保持真实空间站位、建筑高差、遮雨避雪物理与符合机位反射几何"
        "（如人物位于护栏内侧步道、人行道高于车道、屋檐下方避雨少雨不积深塘；站在高处或悬空桥面上只留柔和天光水波与结构暗影，未经用户要求不强求清晰完整的人物倒影，防倒影穿透桥体或上下镜像贴纸感）。"
        "仅针对当前画面排除一两项最易画俗的干扰（如多余繁复暗纹或杂乱漂浮物）。"
        "避免通篇品质形容词、相互冲突的镜头和长串负面词。不要把内部字段名或井号色号写进画面说明。",
    ),
    (
        "visible_text",
        40,
        "没有明确要求可见文字，expected_visible_texts 必须是空数组，并在最终描述中写明画面无字，不自行添加标题、海报边框、标语、字幕或水印。"
        "用户确实要文字时，只逐字列出需要看见的文字，并在最终描述中交代其位置，保留原有数字与标点。"
        "不要把画风、氛围、尺寸和操作口令印上画。",
    ),
)

CREATIVE_SINGLE_SHOT_GENERAL_CLAUSE = (
    "按题材选择自然的呈现方式。写实照片关注拍摄位置、环境与可见光源，插画关注大形、色彩关系和笔触。"
    "主体要像用户说的那样存在，人物或动物的肢体比例、步态落地阴影与毛发质感保持自然柔和。"
    "除非用户要求，不把真实动物做成摆件，也不把自由创作改成商品陈列。"
    "画面可以安静，雨雪水波等环境细节保持柔和克制，避免堆砌密集水花水柱阵列、硬刺湿毛、强烈逆光或装饰特效。"
)

CREATIVE_SINGLE_SHOT_ANIME_CLAUSE = (
    "用人物姿态、眼神和轮廓说明动作与情绪。把最清晰的线稿与笔触集中到表情、视线与核心动作附近；"
    "非用户明确要求的服饰保持简洁素面剪裁与宽大顺滑的块面衣褶，不额外堆砌繁琐刺绣、金银暗纹或细碎饰品。"
    "次要背景用概括的色块、虚实景深与大块面明暗光影分区拉开空气感（彩色画面善用冷暖分区对比），"
    "暗部保持干净通透，避免平铺发灰发闷的雾气或满屏碎噪点，也不能把形体压平。"
    "用户要求赛璐璐、水墨、厚涂或其他媒介时严格照做；若用户仅宽泛要求动漫而未指定细分技法，"
    "优先采用剧场版动画电影关键帧质感（清晰二次元五官线稿结合柔和通透的电影级光影层次，避免廉价网游立绘感）。"
    "近景冲击、远景克制、静态人物都服从本次要求。"
)

CREATIVE_STYLE_COMMAND_CLAUSE = (
    "在最终画面描述中明确写出用户指定的画风，并体现相应的视觉语言。"
    "若用户另有媒介或技法要求，将它与指定画风结合。题材惯例和参考色板不能替代指定画风。"
)

CREATIVE_SINGLE_SHOT_FOOTER = (
    "输出前自行核对主体、数量、关系、媒介和文字是否互相一致。"
    "只交付一个可解析的 JSON 对象，禁止输出代码围栏和解释；内容安全检查优先执行，被拦截时不提供可执行绘图描述。\n"
    "输出严格 JSON：{\"safety_blocked\": false, \"safety_reason\": \"\", "
    "\"final_image_prompt\": \"一份具体且自洽的成图指令\", \"expected_visible_texts\": []}"
)


@dataclass(frozen=True, slots=True)
class PlannerRule:
    rule_id: str
    priority: int
    predicate: Callable[[dict[str, Any]], bool]
    render: Callable[[dict[str, Any]], str]


def _format_numbered_rules(header: str, rules: list[PlannerRule], ctx: dict[str, Any], footer: str) -> str:
    active = [r for r in sorted(rules, key=lambda x: x.priority) if r.predicate(ctx)]
    lines = [header]
    idx = 1
    for r in active:
        body = (r.render(ctx) or "").strip()
        if not body:
            continue
        lines.append(f"{idx}. {body}")
        idx += 1
    lines.append("")
    lines.append(footer)
    return "\n".join(lines)


def _route_veto_clause(ctx: dict[str, Any]) -> str:
    candidates = ctx.get("candidates") or {}
    profiles = candidates.get("style_profiles") or []
    layouts = candidates.get("infographic_layouts") or []
    parts: list[str] = []
    if profiles:
        p_str = "；".join(f"`{p['profile_id']}`({p['display_name']})" for p in profiles[:3])
        parts.append(f"候选风格档案：{p_str}")
    if layouts:
        l_str = "；".join(f"`{l['id']}`({l.get('summary', '')[:24]})" for l in layouts[:3])
        parts.append(f"候选信息图版式：{l_str}")
    cand_note = "；".join(parts)
    return (
        "【可选路由精排与否决 `route`】：若判断当前赛道明显错配（例如用户只需纯视觉画面却误入海报），"
        "可在 JSON 中附带 `\"route\": {\"veto_domain\": \"general|poster|anime\", \"style_profile_id\": \"...\", \"layout_id\": \"...\"}`；"
        "即便填写 `veto_domain`，仍必须在本次一并输出当前域完整合法的 `final_image_prompt`（确保安全可用回退）。"
        + (f"（{cand_note}）" if cand_note else "")
    )


def compose_image_planner_prompt(
    *,
    activation: dict[str, Any],
    has_refs: bool,
    editable_poster: bool,
    palette_text: str,
    pos_style: str,
    avoid_note: str,
    optics_planner_note: str,
    explicit_style_clause: str,
    creative_single_shot: bool = False,
    kb_creative_note: str = "",
) -> str:
    """声明式组装 5 个图 Planner 分支（自动连续编号，保留全部测试桩哨兵串与安全条款）。"""
    domain = activation["domain"]
    dp = activation.get("domain_payload") or {}
    route_conf = str(activation.get("route_confidence") or "strong")
    candidates = activation.get("candidates") or {}

    if creative_single_shot and not editable_poster and not has_refs and domain in ("general", "anime"):
        domain_clause = (
            CREATIVE_SINGLE_SHOT_ANIME_CLAUSE
            if domain == "anime"
            else CREATIVE_SINGLE_SHOT_GENERAL_CLAUSE
        )
        creative_ctx: dict[str, Any] = {
            "palette_text": palette_text,
            "kb_creative_note": kb_creative_note,
            "optics_planner_note": optics_planner_note,
            "explicit_style_clause": explicit_style_clause,
        }
        creative_rules = [
            PlannerRule(rid, prio, lambda c: True, lambda c, _t=text: _t)
            for rid, prio, text in CREATIVE_SINGLE_SHOT_COMMON_RULES
        ]
        creative_rules.extend(
            [
                PlannerRule("domain_clause", 50, lambda c: True, lambda c, _t=domain_clause: _t),
                PlannerRule("explicit_style", 55, lambda c: bool(c["explicit_style_clause"]), lambda c: c["explicit_style_clause"]),
                PlannerRule("palette", 60, lambda c: bool(c["palette_text"]), lambda c: c["palette_text"]),
                PlannerRule("kb_note", 65, lambda c: bool(c["kb_creative_note"]), lambda c: c["kb_creative_note"]),
                PlannerRule("optics", 70, lambda c: bool(c["optics_planner_note"]), lambda c: c["optics_planner_note"]),
                PlannerRule("safety", 90, lambda c: True, lambda c: SAFETY_POLICY_CLAUSE),
            ]
        )
        return _format_numbered_rules(
            CREATIVE_SINGLE_SHOT_HEADER,
            creative_rules,
            creative_ctx,
            CREATIVE_SINGLE_SHOT_FOOTER,
        )

    allow_route_veto = (
        route_conf != "explicit"
        and not has_refs
        and not editable_poster
        and bool(candidates.get("style_profiles") or candidates.get("infographic_layouts"))
    )

    ctx: dict[str, Any] = {
        "activation": activation,
        "domain": domain,
        "dp": dp,
        "has_refs": has_refs,
        "editable_poster": editable_poster,
        "palette_text": palette_text,
        "pos_style": pos_style,
        "avoid_note": avoid_note,
        "optics_planner_note": optics_planner_note,
        "explicit_style_clause": explicit_style_clause,
        "candidates": candidates,
        "allow_route_veto": allow_route_veto,
    }

    if editable_poster:
        tpls = dp.get("matched_templates") or []
        guidance_items: list[str] = []
        for t in tpls[:1]:
            guidance_items.extend((t.get("guidance") or [])[:2])
        guidance_str = f"；构图参考：{'；'.join(guidance_items)}" if guidance_items else ""
        rules = [
            PlannerRule("bg", 10, lambda c: True, lambda c: (
                "【纯视觉无字底图提示词 `bg_image_prompt`】：只画干净高级的主视觉插画/摄影/空间画面，"
                "在顶部或底部预留一处干净柔和的视觉呼吸区方便叠加 PowerPoint 原生文本框，"
                "核心视觉焦点落于画面中段；底图完全纯视觉呈现，不包含任何文字、字母、数字、Logo 文字或伪文字涂鸦。"
            )),
            PlannerRule("spec", 20, lambda c: True, lambda c: (
                "【可编辑文本层 `poster_spec`】：提炼出放在 PowerPoint 原生文本框中的文案"
                "（eyebrow, title, subtitle, highlights 最多4条短词, footer_lines 最多3行）。"
                "准确保留用户提供的主标题、副标题或时间地点；去掉“可编辑/能编辑/做一张/高级感/风格:xx”等元词。"
            )),
            PlannerRule("style", 30, lambda c: bool(c["explicit_style_clause"] or c["pos_style"]), lambda c: (
                c["explicit_style_clause"] if c["explicit_style_clause"] else f"{c['pos_style']}{guidance_str}"
            )),
            PlannerRule("palette", 40, lambda c: True, lambda c: c["palette_text"]),
            PlannerRule("avoid", 50, lambda c: bool(c["avoid_note"]), lambda c: c["avoid_note"]),
            PlannerRule("optics", 60, lambda c: bool(c["optics_planner_note"]), lambda c: c["optics_planner_note"]),
            PlannerRule("safety", 90, lambda c: True, lambda c: SAFETY_POLICY_CLAUSE),
        ]
        return _format_numbered_rules(
            "你是商业视觉拆解专家（可编辑海报 .pptx 模式）。请把用户需求拆解成两部分：",
            rules,
            ctx,
            "输出严格 JSON：{\"safety_blocked\": false, \"safety_reason\": \"\", \"bg_image_prompt\": \"...\", "
            "\"poster_spec\": {\"eyebrow\": \"...\", \"title\": \"...\", \"subtitle\": \"...\", \"highlights\": [\"...\"], \"footer_lines\": [\"...\"]}}",
        )

    if domain == "anime" and not has_refs:
        tpls = dp.get("matched_templates") or []
        tone = dp.get("activated_tone") or {}
        rules = [
            PlannerRule("anime_free", 10, lambda c: True, lambda c: (
                "【用户原话与画风自由最高权】：100% 保留用户原话中的主体设定、动作瞬间、时间/天气光影氛围与原生镜头张力；"
                "若用户明确指定了画风（如厚涂、水彩、Q版、水墨、赛璐璐、复古胶片等），严格按用户指定画风执行；"
                "若用户未指定画风，默认采用高完成度剧场版动画电影关键帧（theatrical anime film key visual）与柔和过渡的绘画感数字厚涂，"
                "严禁强行改成廉价扁平卡通平涂或3D写实塑料风。"
            )),
            PlannerRule("explicit_style", 15, lambda c: bool(c["explicit_style_clause"]), lambda c: c["explicit_style_clause"]),
            PlannerRule("no_rewrite", 20, lambda c: True, lambda c: (
                "【禁止推倒改写】：忠实保持用户要求的景别与构图节奏（若用户描述动态近景则保留张力，若用户要求远景或静态立绘则顺应原意），严禁覆盖用户指定的色调与光影氛围。"
            )),
            PlannerRule("sections", 30, lambda c: True, lambda c: (
                "【结构化分段输出】：将 `final_image_prompt` 按 `【画面定位】→【场景与氛围】→【构图与镜头】→【主体与动作】→【光影与色彩】→【媒介与笔触】→【显式排除】` "
                "的短标签分段组织（以换行分隔），避免堆砌成一长段重叠形容词。"
            )),
            PlannerRule("subtractive", 40, lambda c: True, lambda c: (
                "【氛围优先与减法克制（防过度渲染碎细节）】：\n"
                "   - 遇到电影感、弱光、夜景、雨雪、霓虹等场景时，重点刻画空间尺度、景深层次、空气透视与色彩氛围，"
                "防止模型把氛围置换为高频表面写实细节；严禁主动添加“高精度”“超精细”“8K”“材质清晰”“逐根发丝”“满屏水珠/雨痕”等催生噪点的词。\n"
                "   - 仅将清晰锐度集中在视觉焦点（人物眼神、核心动作，若为战斗对决则聚焦交击点）；头发归纳为流畅饱满的大束绘画感发块，"
                "非用户明确要求的服饰保持简洁素面剪裁与宽大顺滑的大折痕，若场景含武器与道具则护手简洁不额外堆砌雕花暗纹；背景与次要大面用宽大顺滑笔触与浅景深概括，保留舒展的视觉呼吸空间。"
            )),
            PlannerRule("contrast", 50, lambda c: True, lambda c: (
                "【通透对比与天气动态】：暗部保持干净、深邃、压实的黑位与丰富冷暖倾向（clean deep shadow values, crisp tonal contrast），"
                "亮部/逆光边通透锐利（若含战斗火花则干净利落），**避免**过度堆叠厚重白雾或发灰低对比哑光滤镜导致画面发闷；"
                "若用户提到雨/雪/风/飞沫等天气元素，用疏密有致、近虚远淡、带景深与明暗节奏的利落动态雨线/水雾充分体现气候张力，但不把细碎水珠糊满皮肤或器物表面。"
            )),
            PlannerRule("exclude", 60, lambda c: True, lambda c: (
                "【显式排除约束】：在 `final_image_prompt` 末尾的 `【显式排除】` 段中，附简短精准的英文排除词"
                "（如 `no photorealistic skin pores or glossy wet skin, no noisy micro-textures, no excessive micro-details, "
                "no scattered bright white specular dots on dark surfaces, no unrequested ornate engravings or busy fabric patterns, "
                "no stray strand-by-strand hair noise, no floating debris clutter, no plastic sheen, no washed-out milky grey haze, "
                "no text, no subtitles, no watermark`；仅在用户未指定扁平/卡通/简笔画风时追加 `no cheap flat cartoon look`）。"
            )),
            PlannerRule("anatomy", 70, lambda c: True, lambda c: (
                "【结构防穿帮硬约束】：明确人物手部五指关节结构干净准确；若用户描述了武器或手持道具，明确其数量与握持姿势，独立轮廓不融合、不穿插。"
            )),
            PlannerRule("palette", 75, lambda c: True, lambda c: c["palette_text"]),
            PlannerRule("optics", 80, lambda c: bool(c["optics_planner_note"]), lambda c: c["optics_planner_note"]),
            PlannerRule("tpl", 85, lambda c: True, lambda c: f"【激活模板与基调】：{json.dumps(tpls, ensure_ascii=False)}；{json.dumps(tone, ensure_ascii=False)}"),
            PlannerRule("safety", 90, lambda c: True, lambda c: SAFETY_POLICY_CLAUSE),
        ]
        return _format_numbered_rules(
            "你是二次元视觉提示词强化专家。必须严格遵循以下原则输出 JSON（严禁写入任何井号色号）：",
            rules,
            ctx,
            "输出严格 JSON：{\"safety_blocked\": false, \"safety_reason\": \"\", \"final_image_prompt\": \"...\", \"expected_visible_texts\": []}",
        )

    if has_refs:
        rules = [
            PlannerRule("anchor", 10, lambda c: True, lambda c: (
                "【身份与原貌锁定】：先观察参考图，提取必须保持不变的核心锚点（人物脸型、发色发型、瞳色、核心服饰或原图主体结构）写入 `anchor_summary`。"
            )),
            PlannerRule("edit", 20, lambda c: True, lambda c: (
                "【精确改图指令】：在 `final_image_prompt` 中明确说明“基于参考图保持主体/人物身份与特征不变，仅按用户要求修改指定区域/背景/光影/动作”，不擅自替换未要求改动的部分。"
            )),
            PlannerRule("explicit_style", 25, lambda c: bool(c["explicit_style_clause"]), lambda c: c["explicit_style_clause"]),
            PlannerRule("palette", 30, lambda c: True, lambda c: c["palette_text"]),
            PlannerRule("optics", 40, lambda c: bool(c["optics_planner_note"]), lambda c: c["optics_planner_note"]),
            PlannerRule("safety", 90, lambda c: True, lambda c: SAFETY_POLICY_CLAUSE),
        ]
        return _format_numbered_rules(
            "你是带参考图生图/改图规划专家。请结合参考图与用户修改指令输出 JSON：",
            rules,
            ctx,
            "输出严格 JSON：{\"safety_blocked\": false, \"safety_reason\": \"\", \"anchor_summary\": \"...\", \"final_image_prompt\": \"...\", \"expected_visible_texts\": []}",
        )

    if domain == "general" and not has_refs:
        rules = [
            PlannerRule("brief", 10, lambda c: True, lambda c: (
                "【用户原话最高优先级】：忠实完整地落地用户提到的所有主体、外貌体型、姿态表情、相对位置与互动关系，"
                "去掉“生成一个/画一张/帮我画”等元指令词，补全自然协调的场景背景、环境光影与镜头景别，使画面饱满生动。"
            )),
            PlannerRule("style", 20, lambda c: True, lambda c: (
                c["explicit_style_clause"]
                if c["explicit_style_clause"]
                else (
                    "【画风与媒介忠实原意】：若用户原话指定了画风或媒介（如写实摄影、水彩、油画、3D动画、像素风、手办、黏土等），严格按原话执行；"
                    "若用户未指定，请顺应题材选择最自然讨喜的生动画面表现（如自然光影插画、电影感CG或生动写实摄影），"
                    "严禁擅自把活生生的角色或动物硬改成“陶偶/树脂手办/静物摆件”或大面积留白的商业广告。"
                )
            )),
            PlannerRule("no_poster", 30, lambda c: True, lambda c: (
                "【严禁擅自改成海报或编造文字】：除非用户原话明确要求在画面中出现指定文字（如招牌、标语、对话气泡、书名等），"
                "否则**严禁**做成海报/封面/杂志排版版面，**严禁**编造主标题、副标题、落款、标签或大面积纯白留白排版区；"
                "此时 `expected_visible_texts` 必须为空数组 `[]`，并在提示词末尾自然说明“完整纯视觉画面，无任何文字、标题、标签或水印”。"
            )),
            PlannerRule("color", 40, lambda c: True, lambda c: (
                "【自然色彩与光影】：按题材本身最真实、丰富、舒适的色彩搭配来描绘，不要把原本鲜活的角色强行压成单调黑白灰或白底暖金。"
            )),
            PlannerRule("palette", 50, lambda c: True, lambda c: c["palette_text"]),
            PlannerRule("anatomy", 60, lambda c: True, lambda c: (
                "【结构防穿帮】：确保人物/动物/生物的肢体、手指、腿脚、五官数量与透视结构自然准确，多主体并排时轮廓清晰不融合。"
            )),
            PlannerRule("optics", 70, lambda c: bool(c["optics_planner_note"]), lambda c: c["optics_planner_note"]),
            PlannerRule("safety", 90, lambda c: True, lambda c: SAFETY_POLICY_CLAUSE),
        ]
        return _format_numbered_rules(
            "你是通用视觉提示词规划专家。用户本次是一次普通日常生图请求（不是海报、不是信息图、不是PPT）。必须严格遵循以下原则输出 JSON（严禁写入任何井号色号）：",
            rules,
            ctx,
            "输出严格 JSON：{\"safety_blocked\": false, \"safety_reason\": \"\", \"final_image_prompt\": \"...\", \"expected_visible_texts\": []}",
        )

    # 海报 / 信息图分支
    tpls = dp.get("matched_templates") or []
    extra_layout = dp.get("recommended_infographic_layout")
    layout_guidance = dp.get("layout_guidance") or []
    rules = [
        PlannerRule("sem", 10, lambda c: True, lambda c: (
            "【语义剥离】：严格区分「画面主视觉」与「时间/地点等版面落款文字」，举办地址作为底部信息栏文案排版（除非用户明确要求画建筑外观）。"
        )),
        PlannerRule("meta", 20, lambda c: True, lambda c: (
            "【剥离元词】：去掉“做一张”、“要求整体有高级感”、“符合品牌配色”、“风格:xx”等元指令词，绝不印成画面文字。"
        )),
        PlannerRule("struct", 30, lambda c: True, lambda c: (
            f"【信息图动态版式骨架】：本次已按语义匹配版式 `{extra_layout['id']}`"
            f"（{extra_layout.get('summary', '')}），请严格按该结构组织 3～5 个精炼模块、清晰方向箭头/编号与单句短标签，"
            "保持充足留白，不要把不同语义一律画成四宫格。"
            if extra_layout
            else "【海报结构与落款】：建立清晰主标题、副标题、单一核心主视觉与底部克制落款层级；未提供电话/网址时不编造虚假号码，可用自然落款短语。"
        )),
        PlannerRule("style", 40, lambda c: bool(c["explicit_style_clause"] or c["pos_style"]), lambda c: (
            c["explicit_style_clause"] if c["explicit_style_clause"] else c["pos_style"]
        )),
        PlannerRule("palette", 50, lambda c: True, lambda c: c["palette_text"]),
        PlannerRule("tpl", 60, lambda c: True, lambda c: f"【激活模板】：{json.dumps(tpls, ensure_ascii=False)}"),
        PlannerRule("layout_detail", 65, lambda c: bool(extra_layout), lambda c: f"【版式详情】：{json.dumps((extra_layout or {}).get('sections') or {}, ensure_ascii=False)}"),
        PlannerRule("layout_guide", 70, lambda c: True, lambda c: f"【排版原则】：{json.dumps(layout_guidance, ensure_ascii=False)}"),
        PlannerRule("avoid", 75, lambda c: bool(c["avoid_note"]), lambda c: c["avoid_note"]),
        PlannerRule("optics", 80, lambda c: bool(c["optics_planner_note"]), lambda c: c["optics_planner_note"]),
        PlannerRule("route_veto", 85, lambda c: bool(c["allow_route_veto"]), _route_veto_clause),
        PlannerRule("safety", 90, lambda c: True, lambda c: SAFETY_POLICY_CLAUSE),
    ]
    return _format_numbered_rules(
        "你是商业视觉与信息图提示词强化专家。必须严格遵循以下原则输出 JSON（`final_image_prompt` 全部使用正向、具体的介质/光线/构图/材质描述，不要堆砌否定句，严禁写入任何井号色号）：",
        rules,
        ctx,
        "输出严格 JSON：{\"safety_blocked\": false, \"safety_reason\": \"\", \"final_image_prompt\": \"...\", \"expected_visible_texts\": [...]}",
    )


SELECTED_EDIT_HEADER = (
    "你是「已选作品定点局部续改」规划专家。用户已经选中了一张满意的成品图，只想对其中指定问题或局部做最小修改，"
    "严禁推倒重画或擅自改变未点名区域。只输出给画师执行的单一可执行修改指令。"
)

SELECTED_EDIT_COMMON_RULES: tuple[tuple[str, int, str], ...] = (
    (
        "ref_lock",
        10,
        "【基准原图锁定】：第 1 张参考图是当前已选作品原图。先在 `keep_anchors` 中简短列出必须 100% 保持不变的核心锚点"
        "（人物脸型五官、发型发色、服装剪裁、镜头机位与透视、景别构图、光线方向与环境背景）。",
    ),
    (
        "minimal_local_edit",
        20,
        "【严格局部最小改动】：只精确修改用户点名的缺陷或调整项（例如：分离粘连或融合的武器/剑刃并交代各自独立轮廓、护手与尖端朝向及明确交叉夹角；"
        "修复手指数量或握持姿势；调整指定的局部颜色或小物件）。在 `final_image_prompt` 中明确写出“基于第 1 张原图仅修改……，其余脸部、姿态、服饰、机位、构图、光线与背景均保持原样不变”。",
    ),
    (
        "anti_clutter_style_match",
        30,
        "【画风一致与防新增干扰】：严格沿用第 1 张原图的画风、笔触密度、暗部通透度与克制氛围。"
        "严禁额外添加新角色、多余道具、繁复花纹装饰、密集水花噪点或漂浮物。",
    ),
    (
        "visible_text_guard",
        40,
        "【可见文字硬守卫】：若用户本次未明确要求新增或修改文字，`expected_visible_texts` 必须是空数组 `[]`，"
        "并在 `final_image_prompt` 中写明不新增任何文字、海报边框、字幕或水印。用户确实要求改字/加字时，仅逐字列出要求的新增或变更文字，不要写入任何井号色号或内部字段名。",
    ),
)

SELECTED_EDIT_FOOTER = (
    "内容安全检查优先执行；若被拦截则不得输出可执行修改描述。"
    "只交付一个可解析的 JSON 对象，禁止输出代码围栏和解释文字。\n"
    "输出严格 JSON：{\"safety_blocked\": false, \"safety_reason\": \"\", "
    "\"keep_anchors\": [\"...\"], \"edit_scope_summary\": \"一句话说明仅改哪里\", "
    "\"final_image_prompt\": \"...\", \"expected_visible_texts\": []}"
)


def compose_selected_edit_planner_prompt(
    *,
    has_extra_refs: bool,
    palette_text: str,
    optics_planner_note: str,
    explicit_style_clause: str,
    has_markup: bool = False,
) -> str:
    """组装第 4 阶段「已选作品定点局部续改」规划器提示词（强制含统一安全条款、零 #HEX）。"""
    ctx: dict[str, Any] = {
        "has_extra_refs": bool(has_extra_refs) and not bool(has_markup),
        "has_markup": bool(has_markup),
        "palette_text": palette_text,
        "optics_planner_note": optics_planner_note,
        "explicit_style_clause": explicit_style_clause,
    }
    rules = [
        PlannerRule(rid, prio, lambda c: True, lambda c, _t=text: _t)
        for rid, prio, text in SELECTED_EDIT_COMMON_RULES
    ]
    rules.extend(
        [
            PlannerRule(
                "extra_refs",
                15,
                lambda c: bool(c["has_extra_refs"]),
                lambda c: (
                    "【附带参考/标注图说明】：第 2 张及之后的参考图仅作为用户指定的修改位置提示或局部参考元素，"
                    "严禁用其构图、背景或人物替换第 1 张已选原图。"
                ),
            ),
            PlannerRule(
                "markup_overlay_guidance",
                16,
                lambda c: bool(c["has_markup"]),
                lambda c: (
                    "【透明标注层引导规则】：第 1 张是当前已选作品原图，第 2 张是叠加了用户透明标注层的预览参考图"
                    "（送画时透明标注层将经原生 markup 通道独立传递）。请精准按标注框、箭头或线条所示位置下达局部修改指令："
                    "（1）在 final_image_prompt 中明确要求清除原有缺陷，且严禁将红、青、黄、白等任何标注线条、方框、箭头、叉号或标注文字残留在最终成图中；"
                    "（2）刚体几何共线原则：若标注要求大幅旋转或调整武器、乐器、工具等刚体道具的角度，必须同步写明微调对应握持手腕、护手与柄刃轴线保持自然共线，防止柄刃折角或断接。"
                ),
            ),
            PlannerRule(
                "explicit_style",
                50,
                lambda c: bool(c["explicit_style_clause"]),
                lambda c: c["explicit_style_clause"],
            ),
            PlannerRule(
                "palette",
                60,
                lambda c: bool(c["palette_text"]),
                lambda c: c["palette_text"],
            ),
            PlannerRule(
                "optics",
                70,
                lambda c: bool(c["optics_planner_note"]),
                lambda c: c["optics_planner_note"],
            ),
            PlannerRule("safety", 90, lambda c: True, lambda c: SAFETY_POLICY_CLAUSE),
        ]
    )
    return _format_numbered_rules(SELECTED_EDIT_HEADER, rules, ctx, SELECTED_EDIT_FOOTER)
