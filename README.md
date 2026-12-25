<p align="center">
  <img src=".github/img/logo_hd.png" alt="AstrBot Image Studio Logo" width="420" height="420" />
</p>

# AstrBot Image Studio

AstrBot Image Studio (`v3.1.0`) is a **lightweight, zero-GPU cloud visual plugin** for [AstrBot](https://github.com/AstrBotDevs/AstrBot) v4 (`>=4.0.0, <5`) — built for users who **do not want to run local models, GPUs, Docker containers, or ComfyUI/WebUI node graphs**.

Instead of forwarding a raw one-line prompt straight to a model, it wraps your cloud APIs with a thin Python harness to handle four everyday outputs in QQ and WeChat: **static images & posters (`.png`)**, **reference-guided edits (up to 4 images)**, **editable PowerPoint drafts (`.pptx`)**, and **looping GIFs (`.gif`)**. Across typical day-to-day prompts, it aims to cover roughly **~60%–70% of routine local-workflow utility** (an empirical estimate without a formal benchmark; actual ceilings depend heavily on the chosen cloud model).

> [!WARNING]
> **Use at Your Own Risk (Personal Subscription / Bridge Routes)**: Legacy support for personal ChatGPT subscription routes (`codex_subscription` via Codex CLI and local `openai_responses` subscription bridges) is retained solely for backward compatibility and is **no longer recommended**. Driving a personal subscription through an automated bot or third-party bridge may be treated by the provider as non-compliant usage and can result in severe, unpredictable account enforcement — ranging from rate limits and feature restrictions to sudden suspension, deactivation, or permanent loss of the account and remaining subscription value — with no guarantee of notice or recovery, even for private `owner_only: true` use. **Standard official or aggregator API keys (OpenRouter, DeepSeek, Google Gemini, Alibaba DashScope, OpenAI API, etc.) are strongly recommended.** If you still intend to use any personal subscription or bridge route, **you do so entirely at your own risk and bear sole responsibility for all consequences**; never use a primary or irreplaceable account.

- **New in `v3.1.0` — Opt-in creative single-shot planner, selected-work editing & version rollback (all new toggles default to `false`)**:
  - **Creative single-shot planning (`enable_creative_single_shot: false`)**: for fresh, reference-free `general` or `anime` static images using OpenRouter GPT Image 2.5/2.6 Sunburst, replaces verbose legacy templates with a focused single-shot creative planner (spatial depth, reflection geometry, weapon-topology separation, monochrome conditional protection, explicit style-word passthrough, strict top-level JSON validation, and zero automatic redraws — at most 1 painter submission per job).
  - **Selected-work editing & version chain rollback (`enable_selected_edit: false`)**: adds `改这张 <局部要求>` (lossless PNG reference passthrough, reply-to-old-version guard, max 1 painter call per active edit), `查看版本`, `恢复上一版`, and `选第N版` (zero-cost pointer rollback backed by SQLite `work_chains` / `work_versions` with cleanup protection for active version directories).
  - **Optional native transparent markup layer (`enable_markup_edit: false`)**: strict fail-closed validation and routing for OpenRouter `openai/gpt-image-2.6*` transparent RGBA PNG markup overlays (mutually exclusive with encrypted multi-turn `edit_state`; never silently switches providers).
- **Previous `v3.0.1` — Billing, safety classification, PPTX notice & isolation fixes**:
  - **Unique billing operation IDs & editable PPT asset deduplication**: assigns monotonic internal operation IDs instead of relying on raw planner asset labels, rejects duplicate charge attempts before making paid requests, and deduplicates editable PPTX `content_images` IDs so sanitized collisions cannot overwrite files or undercount usage.
  - **Per-slide editable PPTX missing-visual notices**: audits every `split_image_text` slide against its actual independent asset (missing manifest entries, empty prompts, mismatched references, failures, and time budget exhaustion) and notifies users with affected slide numbers when falling back to a cover image or text-only layout.
  - **Safer follow-up text edits (`改字`)**: preserves punctuation and multi-amount strings accurately without falsely rejecting common poster fields.
  - **Stricter provider safety & auth error classification**: expands OpenRouter (including official Guardrail HTTP 403 prompt-injection blocks and `content_filter`), Gemini, and OpenAI-compatible error classification so explicit safety blocks and HTTP 401 auth errors stop immediately without retry or fallback delivery, while preserving transient network/503 fallbacks.
  - **Isolation & CLI guardrails**: enforces independent GIF API key/origin isolation, ownership-safe job directory cleanup, and strict no-network guards for eval CLI dry-runs.
- **New in `v3.0.0` — Follow-up editing without redrawing, image-aware PPTX layout & reliability upgrades (covered by 82 offline unit tests)**:
  - **Follow-up editing (`改字` / `换色` / `再来一张`)**: edit text or switch color palettes on recent editable posters/PPTX within 30 minutes (`followup_ttl_sec: 1800`) with **zero image API calls** (background image unchanged), isolated per user & group with fail-closed text safety checks.
  - **Image-aware adaptive poster layout (`layout_probe.py`)**: 512px post-crop pixel analysis chooses among `direct`, RGBA `gradient` scrim, and `card` tiers with WCAG contrast checks while isolating card accents and user-specified colors.
  - **Structured defects, time-budgeted PPT concurrency & default behavior change**: Critic emits structured `local`/`global` hard defects with opt-in `edit_v0_enabled_providers` (default `[]`); **default `visual_ppt_max_deck_retries` is now `2` per deck** (down from 1 retry per slide / up to 6; configurable `0–6`); editable PPTX auto-falls back to a gradient cover on transient errors and cancels sibling tasks immediately on fatal safety/config errors.
  - **Local privacy-safe telemetry (enabled by default, opt-out)**: `enable_metrics_log: true` writes only enum/timing stats to local `metrics.jsonl` (no prompts, user IDs, or group IDs; never sent externally).
  - **Upgraded offline eval CLI (`cli_eval.py`)**: unified multi-provider config support plus end-to-end `l5-calibrate` (Critic FPR/FNR) and `l6-blind` (`edit-v0` vs redraw blind grid + sign test).
- **Previous `v2.4.x` milestones**: live-verified OpenRouter `2.5`/`2.6` dual-channel switching (`openrouter_images` / `openrouter_images_26`), `reasoning_effort` passthrough, group `@bot` / `DeliveryUnconfirmedError` / SSRF hardening, and 20 MB adaptive PPTX re-packing.
- **10-repo permissive visual knowledge base (`visual_kb/`)**: 686 upstream palettes (`MIT` / `Apache-2.0` / `CC0-1.0`), 7 MIT style profiles, 21 dynamic infographic layouts, a freeform `general` track, and three-tier color priority that defers to explicit user mood/lighting.
- **On-demand spatial & optics pre/post-processing**: zero overhead on ordinary prompts. On mirror, water-reflection, hand-grip, cushion-contact, or miniature/papercraft prompts, it activates concise physics checklists, computes **3D reflection-matrix handedness locally** (`<1 ms`, zero extra API calls), runs an optional **1:1 zoomed ROI Critic re-check** (only when initial full-image review passes with valid ROIs; fail-open on timeout/error), and passes optical hard checks into `v0`/`v1` blind comparison.
- **Bounded single-retry loop & strict safety guards**: `activate -> generate v0 -> shadow-graded review -> at most 1 targeted fix v1`; ships completely blank with `owner_only: true`, `gif_admin_only: true` (and Codex sandbox GIF is hard-enforced admin-only regardless of config), `allow_retry=False` on billable image requests, and strict custom-gateway key isolation.

**当前版本 3.1.0** · **中文译名：AstrBot 精画工坊** · [开源协议 MIT](LICENSE) · [第三方归属与致谢](THIRD_PARTY_NOTICES.md) · [一眼看懂功能](#overview) · [定位与能力边界](#positioning) · [核心机制与光学增强](#architecture) · [API 通道与风险警告](#providers) · [口令速查](#usage) · [手动安装](#manual-install) · [配置项总表](#config)

<a id="install-with-ai"></a>

## Install with AI · 用 AI 安装

Give either prompt to an AI assistant that can run commands on your computer.

把下面任意一段复制给能在你电脑上执行命令的 AI 助手。[一眼看懂功能](#overview) · [定位与能力边界](#positioning) · [API 通道与风险警告](#providers) · [手动安装](#manual-install) · [配置项总表](#config)

**English**

```text
Help me install (or upgrade) AstrBot Image Studio (plugin v3.1.0) on this computer: https://github.com/ominilin-cmyk/astrbot-image-studio
1. Read the README first, verify my existing AstrBot is v4 (>=4.0.0, <5), and locate AstrBot's data/plugins directory and Python environment.
2. Clone or update the repo into the exact folder name data/plugins/astrbot_plugin_image_studio (matching metadata.yaml) without modifying other plugins, persona configs, or my existing WebUI plugin config if upgrading.
3. Install requirements.txt (aiohttp, Pillow, python-pptx) into AstrBot's Python environment. No GPU, Docker, Blender, or extra packages are needed (spatial optics uses stdlib + Pillow only and activates automatically on demand).
4. Keep owner_only and gif_admin_only enabled by default, and leave all API keys, group allowlists, and private-chat allowlists blank unless I provide them locally.
5. Run the offline unit tests from a temporary working directory so AstrBot's test import doesn't leave a stray data/ folder inside the plugin directory:
   python -m unittest discover -s <plugin_dir>/tests -p "test_*.py"
   Clean up the temporary directory afterward. Never send test messages to real QQ/WeChat groups or friends.
6. Ask for my confirmation before reloading the plugin or restarting AstrBot so the new version takes effect.
7. Guide me through picking a provider setup in AstrBot WebUI:
   - Recommended standard API routes:
     * OpenRouter all-in-one (openrouter_images + openai_compat at https://openrouter.ai/api/v1): supports GPT Image 2.5/2.6 dual-channel switching ("生图 2.5 ..." / "改图 2.6 ...") and native text-to-GIF (openrouter_images_26);
     * Cost-saving hybrid: DeepSeek V4.1 Flash 1017 (openai_compat at https://api.deepseek.com/v1, model deepseek-flash) for planning/review + OpenRouter 2.5/2.6 or Alibaba DashScope Qwen for image generation;
     * Other direct APIs: Google Gemini (gemini_native), Alibaba DashScope Qwen (dashscope_qwen), or OpenAI / compatible relays (openai_images).
   - High-risk optional legacy fallback (warn me explicitly before enabling): ChatGPT personal subscription / bridge routes (codex_subscription via Codex CLI or local openai_responses bridge) may trigger severe, unpredictable provider enforcement (including sudden restrictions, suspension, or permanent account and subscription loss). Anyone who still intends to use them does so strictly at their own risk and bears full responsibility for all consequences; never use a primary account.
   Security rule: for any custom API relay/gateway or local bridge URL, remind me to enter a dedicated key in vlm_api_key / image_api_key / gif_api_key (non-official endpoints intentionally refuse to read host vendor environment variables).
8. Finally, have me send "生图帮助" in an admin private chat to verify startup. Never print or upload my API keys.
```

**中文**

```text
请帮我在这台电脑上安装（或升级）AstrBot Image Studio（精画工坊插件 v3.1.0）：https://github.com/ominilin-cmyk/astrbot-image-studio
1. 请先读 README，确认我本机的 AstrBot 版本为 v4（>=4.0.0, <5），并定位 AstrBot 的 data/plugins 目录与运行所用的 Python 环境。
2. 将仓库安装或更新到标准目录名 data/plugins/astrbot_plugin_image_studio（与 metadata.yaml 一致）；不要改动其他插件或人格配置，若是升级不要覆盖我已有的 WebUI 插件配置。
3. 在 AstrBot 对应的 Python 环境中安装 requirements.txt（aiohttp、Pillow、python-pptx）。无需显卡、Docker、Blender 或其他额外包（空间光学前后处理仅用标准库 + Pillow，默认按需自动触发）。
4. 首次安装默认保持 owner_only 与 gif_admin_only 开启，不要擅自填写任何密钥、群白名单或私聊白名单。
5. 切换到临时工作目录运行离线单元测试（避免导入 astrbot 时在插件目录内残留临时 data/ 文件夹），测完清理该临时目录：
   python -m unittest discover -s <插件目录>/tests -p "test_*.py"
   严禁向真实 QQ/微信群或好友发送测试消息。
6. 经我确认后，重载插件或重启 AstrBot 使新版本生效。
7. 引导我在 AstrBot 管理面板选配方案：
   - 优先推荐标准 API 路线：
     * OpenRouter 一站式（openrouter_images + openai_compat，地址 https://openrouter.ai/api/v1）：已实测跑通 GPT Image 2.5/2.6 双通道切换（「生图 2.5 ...」「改图 2.6 ...」）与 2.6 原生文生 GIF（openrouter_images_26）；
     * 省余额混搭路线：DeepSeek V4.1 Flash 1017（openai_compat，地址 https://api.deepseek.com/v1，模型 deepseek-flash）做大脑规划/质检 + OpenRouter 2.5/2.6 或阿里云百炼出图；
     * 其他直连 API：Google Gemini（gemini_native）、阿里云百炼（dashscope_qwen）、OpenAI 或兼容中转站（openai_images）。
   - 高风险保留兼容项（启用前必须向我明确提示风险）：ChatGPT 个人订阅 / 订阅桥路线（codex_subscription 或本地 openai_responses 桥接）用于自动化机器人调用，可能触发服务商不可预测的严厉账户风控（包括但不限于限流、功能受限、突然停用或永久封禁及订阅权益损失，触发条件与恢复可能均不可控）。若仍打算启用，一切风险与全部后果均由使用者自行承担（后果自负），切勿使用主力账号。
   安全提醒：若填写了任何第三方中转网关或本地桥接地址，请提醒我在 vlm_api_key / image_api_key / gif_api_key 中单独填写该网关自己的密钥（非官方域名默认禁止借用系统环境变量）。
8. 最后指导我在管理员私聊里发送「生图帮助」完成首次试运行。全程不要输出或上传我的 API 密钥。
```

---

<a id="overview"></a>

## 一眼看懂：这个插件能做什么？

本插件始终保持**轻量、免本地模型**的初衷——不需要显卡、不装 Docker、不搭 ComfyUI，仅靠 AstrBot 宿主机上的纯 Python 轻量脚本（`aiohttp` + `Pillow` + `python-pptx`），把云端大模型包装成顺手的聊天室视觉工具：

| 交付类型 | 触发方式（严格口令，防误触） | 输出格式 | 典型用途 |
| --- | --- | :---: | --- |
| **常规生图 / 海报 / 信息图 / 动漫** | `生图 [2.5\|2.6] <描述>` | `.png` | 活动海报、对比/流程信息图、二次元插画、日常自由画面（OpenRouter / OpenAI 支持前置切 2.5/2.6） |
| **带参考图生图 / 定点改图** | 发图或引用图片 + `改图 [2.5\|2.6] <描述>`（最多 4 张） | `.png` | 换背景、调色、转绘风格、保留角色特征的局部修改 |
| **空间光学增强（自动按需）** | 描述含镜子/倒影/握笔/靠枕/立体书等词自动触发 | `.png` / 底图 | 降低镜面左右错乱、手背掌心拧反、小细节漏检概率 |
| **单页可编辑海报** | `生图` / `改图` 中带 `可编辑` 或 `能编辑` | `.pptx` | 生成无字主视觉底图 + 可双击改字的原生 PowerPoint 文本框 |
| **多页可编辑 PPT 初稿** | `@机器人 生成PPT <主题与页数>` | `.pptx` | 默认母版共享可编辑多页初稿（最多 15 页）；带 `整图版` 则每页封装整图（最多 6 页） |
| **循环 GIF 动图（多后端）** | `生图` / `改图` 中带独立词 `gif` | `.gif` | OpenRouter 2.6 / OpenAI 2.6 原生文生 GIF API，或 Codex CLI 沙箱分层微动 |
| **续改不重画（A1 零生图精修）** | `改字 ...` / `换色 <色系>` / `再来一张` / `续改 重画 ...` | `.pptx` / 原类型 | 可编辑海报/PPT 改字与换色 **0 生图调用、底图不变**；按用户与群聊严格隔离，默认 30 分钟内有效 |
| **已选作品原地续改与版本回退（试点开关）** | `改这张 <局部要求>` / `查看版本` / `恢复上一版` / `选第N版` | `.png` / 原类型 | 需管理员开启 `enable_selected_edit`；基于当前选中版无损透传原图定点修改（单次最多 1 次画师提交），切版/回退 0 费用且受目录清理保护 |

> 仅依赖 3 个常规 Python 包，无需 Blender、无需 PyTorch、无需额外下载 GB 级权重；空白安装后零配置即可响应用来验收的 `生图帮助`。

---

<a id="positioning"></a>

## 设计主旨与能力边界（相比本地模型能做到什么？）

**本插件不是为了取代专业本地生图工作流**，而是给**不想折腾硬件与节点图**的普通用户提供一个门槛低、出图更稳、覆盖常见群聊与办公需求的云端替代方案——综合来看大致能覆盖 **~60%～70%** 的常规本地工作流日常实用度。

> **客观声明**：下表百分比均为基于工程机制的**经验估算（无统一跑分基准）**，最终效果上限仍取决于你实际接入的云端模型本身。

| 场景 | 相对熟练本地工作流的经验水位 | 实际表现与边界 |
| --- | :---: | --- |
| **中文海报文字 / 语义理解 / 可编辑 PPT 初稿** | 约 **80%～90%+** | 中文渲染与复杂中文语义是前沿云端模型的强项，配合原生 `.pptx` 文本框通常比未精调本地模型省心；但 `.pptx` 成品定位是**版式整洁、可直接二次修改的实用初稿**，不能等同于专业设计师手排。 |
| **常规文生图 / 日常插画 / 轻度改图** | 约 **60%～75%** | 通过按需知识库、`general` 通用自由赛道、空间光学核对与单次回检收窄抽卡方差，适合换景、调色、增减元素等日常需求；本质仍是概率生成，不能“彻底消除抽卡”。 |
| **强一致性角色固定 / 精确构图与局部精修** | 约 **40%～60%** | 没有本地 **LoRA、ControlNet（OpenPose/Depth/Canny）、IP-Adapter、蒙版 Inpainting**，仅靠最多 4 张参考图与文本特征锚点；常规角度较稳，大角度转身、冷门细碎配饰或多人复杂交互仍可能飘脸。 |
| **循环 GIF 动图** | 约 **30%～50%** | 没有本地 **AnimateDiff / I2V 视频模型 / Live2D** 管线；原生 GIF API 适合短循环萌系/图标动效，沙箱方案适合静态图小幅分层微动，受 GIF 256 色限制会有轻微色彩近似。 |
| **无法替代的场景** | **0%（不适用）** | 完全离线私有化、无云端内容审查 / NSFW、加载自定义 LoRA 或微调权重、像素级节点编排、单张零边际 API 费用。 |

---

<a id="architecture"></a>

## 核心机制：为什么比“一句话直出”更稳？

```text
用户口令 -> 安全清洗 -> 局部激活 visual_kb（+ 按需空间光学核对卡）
         -> 大脑 Planner 规划（+ 镜面人手时本机硬算反射矩阵手性）
         -> 按口令通道路由画师生成 v0（支持 2.5 / 2.6 动态切模型）
         -> 影子分级回检 1 次（初审通过且有小细节疑点时按需局部 1:1 放大复检）
         -> 仅真实硬错触发最多 1 次定点重绘 v1 -> 可选 v0/v1 盲评 PK -> 交付原图 / .pptx / .gif
```

### 1. 内置 10 仓宽松协议视觉知识库（`visual_kb/`）
- 整理自 10 个宽松协议（`MIT` / `Apache-2.0` / `CC0-1.0`）上游设计/配色仓，共 **686 套原仓色板**、**7 套 MIT 风格档案**、**21 种信息图版式**（按语义动态匹配），全部采用宽松协议来源。
- **不强套模板**：普通日常自由描述默认进入 `general` 通用自由赛道；海报 / PPT / 动漫物理分仓；支持用 `风格:xx` 显式点名风格档案。
- **三档色彩优先级**：① **用户原话最高权**（写明「暮色」「黑金」「品牌配色」等显式光影/颜色时自动退让）；② **点名色板家族**（如 `和田三造`、`ghibli`、`wesanderson`、`MetBrewer`、`catppuccin`）；③ **风格档案内置配色**。传给 Planner 和画师的提示词统一过滤 `#HEX` 色号，避免画面误印文字色码。

### 2. 按需空间与光学前后处理（`optics_helper.py`）
大模型单靠口头推理很容易把「镜中左右手」「掌心还是手背」「小尺寸手指细节」画反或漏检。插件把适合确定性计算和裁图的部分留在宿主机本地执行（纯标准库 + `Pillow`，无新增依赖）：

- **4 张按需物理核对卡**（`visual_kb/core/spatial_optics_checklist.json`，单次最多激活 3 张，英文整词匹配防误伤）：`mirror_reflection`（镜面/水面反射）、`hand_grip_pose`（握笔/持物手部结构）、`weight_and_contact`（靠枕/软体受力压陷）、`micro_diorama_depth`（立体书/微缩纸艺景深，仅影子记录不重绘）。
- **前置手性矩阵硬算**：命中 `mirror_reflection` 且 Planner 返回有效 `optics_hand_check`（含人物手部）时，本机用右手系反射矩阵 `M = I - 2 n nᵀ` 与三轴行列式 `D = F · (T × P)` 算出镜中/水中位置、大拇指朝向、露手背还是掌心与三维手性，落盘 `optics_precheck.json` 并向画师追加 1 句零 `#HEX` 正向中文约束；纯风景/静物零追加。
- **后置 Critic 局部 1:1 放大复检**：仅在命中空间/光学/手部硬错卡、全图初审暂时判 `passed=true`、`max_refinements >= 1` 且初审返回合法 `inspect_rois` 时，才发起最多 1 次局部放大复检；初审已失败时不重复跑；超时或异常自动 **fail-open 放行 `v0`**，绝不丢弃已扣费成图。
- **盲评 PK 同步核查光学硬错**：开启 `enable_v0_v1_compare` 后，`_compare_v0_v1` 裁判同步接收激活的空间/光学/手部硬错项，避免修好镜面或手部错误后被平局判回 `v0`。

> **真实代价与边界说明**：普通未命中图 0 额外耗时与调用；前置手性硬算本机耗时 `< 1 ms`；仅触发后置局部放大复检时会多 1 次无搜索 VLM 识图（约 `+10–18s`），仍严格遵守最多修 1 次 `v1` 闭环。

### 3. 影子分级单次回检、任务级时间预算与 `v3.0.0` 默认行为变更
- 严格区分 **`hard_fail_items`（真实硬错，结构化标注 `local` 局部硬错 / `global` 全局硬错）** 与 **`taste_fail_items` / `style_drift_items`（审美与风格影子记录）**。
- 仅真实硬错触发最多 **1 次** 受控定点修正 `v1`（优先 `retry_ops` 局部替换并校验短硬锚点；在 `edit_v0_enabled_providers` 白名单内且全部为 `local` 硬错时可走 `edit-v0` 编辑式局部修复，默认关闭），回检异常或 `v1` 失败时自动保底交付 `v0`，所有计费 HTTP 生图接口强制 `allow_retry=False` 防重复扣费。
- **默认行为变更（`v3.0.0`）**：整图版 PPT 全稿重试上限默认由旧版「每页最多 1 次（最多 6 次）」收敛为**全稿最多 `2` 次**（受任务剩余时间预算约束，可在 WebUI 通过 `visual_ppt_max_deck_retries` 调节 `0–6`）；可编辑 PPT 封面遇瞬态异常自动降级配色渐变封面兜底（安全拦截与配置错绝不兜底），并发遇致命异常即时取消其余未完成任务避免浪费付费。

### 4. 底图感知自适应排版、多后端循环 GIF 与原生 `.pptx` 导出
- **可编辑 `.pptx` 初稿与底图感知自适应排版（`layout_probe.py`）**：单页海报（`可编辑`/`能编辑`）与多页 `16:9` PPT（`@机器人 生成PPT`）均采用无字底图 + `python-pptx` 原生文本框与母版（内置跨端字宽估算与温和缩档防溢出；铺底图自动居中裁切适配画幅防拉伸；支持 7 种版式、结论条与演讲者备注）。单页可编辑海报在裁切后的最终底图上执行 512px 像素探测（0 Token），自动在 `direct`（无卡片双向 WCAG ≥ 4.5）/ `gradient`（RGBA 透明渐变托底 + 尾部 WCAG ≥ 4.5 校验）/ `card`（89% 实体卡片）三档罩层中择优，并严格隔离卡片强调色与用户显式色。
- **多后端循环 GIF（默认 `gif_admin_only: true`）**：
  - **`openrouter_images_26`（`v2.4.0` 新增，已实测文生 GIF `200 OK`）**：走 OpenRouter 统一 `/api/v1/images` 端点（默认 `openai/gpt-image-2.6-flare`），传入 `output_format: "gif"` 直接生成原生循环动图（画师设为 `openrouter_images` 且 `gif_provider: "auto"` 时自动启用）。
  - **`openai_images_26`（OpenAI 直连原生 GIF API）**：直连 `/v1/images/generations`（`gpt-image-2.6-flare` / `gpt-image-2.6-sunburst`），传入 `output_format: "gif"`、`frame_count`、`frame_duration_ms`。（注：OpenAI 官方 `/images/edits` 暂不支持 GIF 输出。）
  - **`codex_subscription`（保留兼容，高风控风险、后果自负）**：支持带参考图 `改图 gif` 的 2D 分层微动与无参考图合成；QQ 超 9.5MB 自动保动画降色缩尺，不退化为单帧静态图。

---

<a id="providers"></a>

## 已跑通 API 通道、自由混搭与订阅桥风控警告

大脑端（规划/质检）与画师端（生图/改图）完全解耦，可任意组合。

> [!WARNING]
> **个人 ChatGPT 订阅桥 / Codex CLI 高风险与后果自负声明（请务必阅读）**
>
> 本插件保留既有的 `codex_subscription`（调用本机 Codex CLI）与 `openai_responses`（适配本地订阅桥）代码不动，仅作历史兼容，**不再作为推荐方案**：
> 1. **后果严重且触发条件不可预测**：将个人 ChatGPT 订阅账号通过 Codex CLI 或任何本地/第三方订阅桥接入聊天机器人做自动化调用，可能被服务商判定不符合使用条款，进而引发严厉且难以预知的账户处置——轻则限流、功能受限，重则账号突然停用、永久封禁以及剩余订阅权益受损；具体何时触发、判定边界如何以及能否恢复均无法确定。
> 2. **自用与 `owner_only: true` 同样无法保证安全**：即使仅限本人私用、不开放给群友，自动化调用特征仍可能落入风控范围。
> 3. **强烈建议与责任边界**：日常稳定使用请优先选择下表中的**标准官方 / 聚合 API Key 通道**（按量计费、合规稳定）。**如果你在知晓上述风险后仍打算启用任何个人订阅或订阅桥方案，即视为完全自愿承担所有不确定风险与全部后果（后果自负），切勿使用主力或不可替代的个人账号。**

### 1. 已实测跑通与常见标准 API 搭配参考

| 推荐方案 | 实测状态 & 适合人群 | 大脑端（`vlm_provider` / `vlm_api_base` / `vlm_model`） | 画师端（`image_provider` / `image_api_base` / `image_model`） | 密钥与配置要点 |
| --- | --- | --- | --- | --- |
| **OpenRouter 一站式（2.5/2.6 双通道 + 原生 GIF）** | **已真机跑通**；想稳用正版 GPT Image 2.5/2.6 且单 Key 省事 | `openai_compat` / `https://openrouter.ai/api/v1` / `openai/gpt-6.2-sol` | `openrouter_images` / `https://openrouter.ai/api/v1` / `openai/gpt-image-2.6-sunburst`（辅配 `image_model_25`: `openai/gpt-image-2.5-sunburst`） | 两端同源，填 `vlm_api_key` 或设置 `OPENROUTER_API_KEY` 即可自动复用；`gif_provider` 留 `auto` 自动启用 `openai/gpt-image-2.6-flare` |
| **DeepSeek 大脑 + OpenRouter 2.5/2.6 画师** | **已真机跑通混搭**；追求性价比，省 OpenRouter 余额 | `openai_compat` / `https://api.deepseek.com/v1` / `deepseek-flash`（自动指向 **V4.1 Flash 1017**，支持 `reasoning_effort`） | `openrouter_images` / `https://openrouter.ai/api/v1` / `openai/gpt-image-2.6-sunburst`（辅配 `image_model_25`） | 大脑填 `DEEPSEEK_API_KEY`，画师填 `OPENROUTER_API_KEY`；规划与回检成本大幅降低 |
| **全套 Gemini 官方** | **已真机跑通**；追求中文字形、构图与多图一致 | `gemini_native` / 留空 / `gemini-4-neon` | `gemini_native` / 留空 / `gemini-nano-banana-2.1` | 填 `api_key` 或设置 `GEMINI_API_KEY` |
| **DeepSeek 看图 + 百炼出图** | 国内直连、无需跨境代理 | `openai_compat` / `https://api.deepseek.com/v1` / `deepseek-flash` | `dashscope_qwen` / `https://dashscope.aliyuncs.com` / `qwen-image-2.0-pro` | 分别填 `vlm_api_key` 与 `image_api_key` |
| **全套阿里云百炼** | 国内直连省事，单 Key 复用 | `openai_compat` / `https://dashscope.aliyuncs.com/compatible-mode/v1` / `qwen3-vl-plus` | `dashscope_qwen` / `https://dashscope.aliyuncs.com` / `qwen-image-2.0-pro`（或 `3.0-pro`） | 两端同源，填 `vlm_api_key` 或 `DASHSCOPE_API_KEY` |
| **OpenAI 官方 API / 兼容中转站** | 已有 OpenAI API Key 或第三方聚合 | `openai_compat` / 官方或中转 `/v1` / `gpt-4o` 等 | `openai_images` / 官方或中转 `/v1` / `gpt-image-2.6-sunburst`（同样支持 `2.5`/`2.6` 通道词） | 官方读 `OPENAI_API_KEY`；**自定义中转必须单独填 Key** |
| **⚠️ ChatGPT 订阅路线（高风险保留兼容）** | **可能触发严厉风控，不推荐主力号** | `openai_compat`（DeepSeek 等）或本地 `openai_responses` 桥接 | `codex_subscription` / 留空 / `gpt-6.2-sol` | 画师依赖本机已 `codex login` 的官方 Codex CLI；**打算使用者一切风险与后果自负** |

### 2. OpenRouter 双通道配置与实测避坑提示
- **动态切换 `2.5` / `2.6` 通道**：使用 `openrouter_images` 或 `openai_images` 时，默认走 `image_model`（例如 `openai/gpt-image-2.6-sunburst`）；发指令时在开头加 `2.5` / `2.6` / `2.5-flare` / `2.6-flare` 即可单次切换（例：`生图 2.5 3:4 窗边橘猫`、`改图 2.6 把背景换成雨夜`）。若你配置的是 Gemini、阿里云百炼或 Codex CLI，发 `2.5`/`2.6` 且未自定义 `image_model_25`/`image_model_26` 时会自动安全沿用当前模型，不会误发 `gpt-image-*` 导致 404。
- **实测单张费用参考（以 OpenRouter 实际账单为准，价格可能随官方调整）**：
  - `openai/gpt-image-2.5-sunburst`（`1K` 文生图）：画师端实测约 `USD 0.008`/张；
  - `openai/gpt-image-2.6-sunburst`（带参考图改图）：画师端实测约 `USD 0.034`/张；
  - `openai/gpt-6.2-sol` 大脑（规划 + 回检共 2 次）：实测合计约 `USD 0.015–0.016`/次（若想省下大脑费，可将大脑端切为 DeepSeek `deepseek-flash`）。
- **地区与账单设置避坑**：OpenRouter 账号的账单国家/地区设置会影响部分上游前沿模型（如 OpenAI / Anthropic 系列）的可见性与调用权限；注册与充值前建议先在 OpenRouter 官网核对目标模型的地区可用性。

---

<a id="usage"></a>

## 严格口令速查（不干扰日常聊天）

无描述的裸发 `生图` / `改图` / `生图 2.5` / `生图 2.6` 及其他杂项写法一律放行给普通聊天，正文里的数字（如 `生图 身高 2.5 米的机械猫`）也不会误吞：

1. **查看帮助（免 Key 即可验收）**
   - 私聊：`生图帮助` ｜ 群聊：必须真实 **`@机器人 生图帮助`**
2. **常规生图**（私聊直发，群聊需 `@机器人` 或唤醒词）
   - `生图 品牌新品发布会海报，主标题「灵感无界・2026 新品品鉴会」，副标题「诚邀莅临・城市设计中心」`
   - `生图 2.5 3:4 窗边看雨的温暖橘猫插画`（单次走 2.5 通道）
   - `生图 2.6 2K 16:9 银白长发少女剑士站在暮色海滨天台，日系赛璐璐`（单次走 2.6 + 2K）
   - `生图 海报 2K 3:4 风格:丝网印 秋季城市音乐节主视觉，主标题「晚风回响」`
   - `生图 青岚画室立体书风格插画，女孩靠着懒人沙发握笔作画，后墙梳妆镜倒影清晰`（自动激活空间光学核对）
3. **单页可编辑海报（`.pptx`）**
   - 在 `生图` 或 `改图` 描述中加入 **`可编辑`** 或 **`能编辑`**：
   - `生图 春季城市艺术展海报，主题「光影漫步」，要求干净高级可编辑`
4. **带参考图生图 / 改图（最多 4 张，同样支持前置 `2.5` / `2.6`）**
   - **QQ / 图文混发平台**：图片与 `改图 ...` / `生图 ...` 放同一条消息发送（群聊记得 `@机器人`），或回复/引用已有图片后发指令。
   - **微信**：先发出或找到聊天中已有图片，长按/右键「引用」该图并发送 `改图 ...` / `生图 ...`（群聊同时 `@机器人`）。
5. **多页可编辑 PPT（严格口令）**
   - 仅接受 **`@机器人 生成PPT <主题与页数>`**（`@` 后带空格，大小写均可）：
   - `@机器人 生成PPT 2026春季新品推介方案 6页`（加 `整图版` 则每页封装整张视觉图）
6. **循环 GIF 动图（默认 `gif_admin_only: true`）**
   - 在 `生图` 或 `改图` 中加入独立词 `gif`（忽略大小写，不误伤 `gift`）：
   - `生图 一只蓝发Q版小猫眨眼摇尾巴 gif`
   - `生图 2.6-flare gif 像素风格小狐狸打哈欠`
   - `改图 gif 让角色眨眼睛，头顶呆毛摇晃`
7. **续改不重画（A1，刚出图默认 30 分钟内有效，按用户与群聊严格隔离）**
   - **零生图改字**（仅支持可编辑海报 / 可编辑 PPT，底图不变；非管理员强制经 fail-closed 文本安全复核）：
     - `改字 标题=秋季音乐节 副标题=周六晚见`
     - `改字 P2 标题=核心亮点 结论=简洁清晰`
     - `改字 把主标题改得更简洁有力量一点`
   - **零生图换色**（底图不变，仅切换文字与色块配色）：
     - `换色 暖金`（支持 `暖金` / `黑金` / `深蓝` / `青绿` / `莫兰迪` / `活力橙` 及内置色板如 `吉卜力` / `和田三造` / `cool`）
   - **原参数重画**（正常走日预算与并发校验；保留原参考图与参数）：
     - `再来一张`
     - `续改 重画 整体光线更温暖柔和`
8. **已选作品原地续改与版本回退**（默认关闭，需管理员开启 `enable_selected_edit`）：
   - `改这张 只修多余的剑刃，保留人物和机位`（仅限当前选中普通静图；若误引用旧版图片会提醒先选版防改错底图，单次最多 1 次画师提交）
   - `查看版本` / `恢复上一版` / `选第N版`（0 费用在有效版本链内切换，不消耗生图次数）

---

<a id="manual-install"></a>

## 手动安装与首次验收

### 1. 运行前提
- 已部署 **AstrBot `>=4.0.0, <5`**（Python 版本随所用 AstrBot 要求，如 `v4.30+` 需 `3.12+`）。
- 准备任意一组标准云端 API Key（推荐 OpenRouter、DeepSeek、Gemini、阿里云百炼或 OpenAI）。

### 2. 安装方式
- **WebUI 安装**：在 AstrBot 面板 **插件管理 → 安装插件** 填入 `https://github.com/ominilin-cmyk/astrbot-image-studio`，等待自动安装 [`requirements.txt`](requirements.txt)（`aiohttp`、`Pillow`、`python-pptx`）并重载。
- **手动克隆**：执行 `git clone https://github.com/ominilin-cmyk/astrbot-image-studio.git data/plugins/astrbot_plugin_image_studio`（目录名与 [`metadata.yaml`](metadata.yaml) 一致），在 AstrBot 的 Python 环境中执行 `pip install -r data/plugins/astrbot_plugin_image_studio/requirements.txt` 并重载。

### 3. 空白插件首次验收
插件默认**完全空白**发布（不含任何密钥、管理员 ID、白名单或本机路径）：
1. 重载后在管理员私聊发送 `生图帮助`，确认加载与事件过滤正常。
2. 在面板配置 `vlm_provider` 与 `image_provider` 及对应密钥（自定义中转/本地桥接必须单独填 Key）。
3. 保持 `owner_only: true`，私聊试跑 `生图`、`生图 ... 可编辑` 和 `@机器人 生成PPT ... 4页`，确认满意后再按需开放 `allowed_groups` / `allowed_users`。

---

<a id="config"></a>

## 配置项总表

完整定义见 [`_conf_schema.json`](_conf_schema.json)，在 AstrBot WebUI 修改后即时生效：

| 配置项 | 默认值 | 说明 |
| --- | --- | --- |
| `enabled` | `true` | 插件总开关 |
| `owner_only` | `true` | 仅管理员可用总开关（推荐验收期开启） |
| `gif_admin_only` | `true` | GIF 动图仅允许管理员使用（保护 API 成本与沙箱算力） |
| `admin_user_ids` | `[]` | 额外管理员账号 ID 列表（豁免白名单、冷却与个人日限额） |
| `allowed_groups` | `[]` | 群白名单（`owner_only` 关闭时生效；`["*"]` 开放全群） |
| `allowed_users` | `[]` | 私聊白名单（`owner_only` 关闭时生效；`["*"]` 开放全私聊） |
| `allowed_platforms` | `[]` | 限定生效平台列表；留空兼容全部 AstrBot 平台 |
| `vlm_provider` / `vlm_api_base` / `vlm_api_key` / `vlm_model` | `gemini_native` / `""` / `""` / `gemini-4-neon` | 大脑端（规划/质检）协议、地址、密钥与模型（兼容 OpenRouter、DeepSeek、Gemini、百炼、OpenAI） |
| `image_provider` / `image_api_base` / `image_api_key` / `image_model` | `gemini_native` / `""` / `""` / `gemini-nano-banana-2.1` | 画师端（生图/改图）协议、地址、密钥与默认模型（支持 `openrouter_images`、`gemini_native`、`openai_images`、`dashscope_qwen`、`codex_subscription` 等） |
| `image_model_25` / `image_model_26` | `""` / `""` | 可选：口令带 `2.5` / `2.6` 时的专用模型 ID（如 `openai/gpt-image-2.5-sunburst` 与 `openai/gpt-image-2.6-sunburst`；留空按协议自动推导） |
| `gif_provider` / `gif_api_base` / `gif_api_key` / `gif_env_file_path` / `gif_model` | `auto` / `""` / `""` / `""` / `""` | GIF 后端配置（`auto` / `openrouter_images_26` / `openai_images_26` / `codex_subscription`；模型留空默认对应 2.6-flare） |
| `api_key` | `""` | 兼容旧版单一 Gemini 密钥字段（推荐优先分别填写 `vlm_api_key` / `image_api_key`） |
| `vlm_thinking_level` / `default_resolution` / `image_quality` | `medium` / `1K` / `auto` | 思考档位（自动透传 Gemini / OpenRouter / OpenAI / DeepSeek 官方端点）、默认分辨率与 OpenAI/OpenRouter 质量档位 |
| `codex_path` / `codex_home` | `""` / `""` | 可选：Codex CLI 路径与登录目录（仅高风险 `codex_subscription` 生效） |
| `enable_color_rules` | `true` | 是否启用内置 10 仓 `visual_kb` 色彩与构图增强 |
| `enable_creative_single_shot` | `false` | 管理员试点开关：单张创作规划试点（仅新发起无参考图 `general`/`anime` 且 OpenRouter GPT Image 2.5/2.6 Sunburst 静图生效；严格 JSON 校验、每任务最多 1 次画师提交、硬错不自动重画） |
| `enable_selected_edit` | `false` | 管理员试点开关：已选作品原地续改与版本回退（支持 `改这张` / `查看版本` / `恢复上一版` / `选第N版`；关闭时全部放行普通聊天） |
| `enable_markup_edit` | `false` | 管理员试点开关：OpenRouter `openai/gpt-image-2.6*` 原生透明 RGBA PNG 标注层（`markup`）引导编辑（仅 `enable_selected_edit` 开启且满足严格格式校验时生效，与加密多轮状态互斥，绝不静默换厂商） |
| `enable_critic` / `max_refinements` | `true` / `1` | 影子分级单次视觉质量回检与最大修正次数（命中光学硬错卡时含按需局部 1:1 放大复检；内容安全检查前置在规划阶段） |
| `visual_ppt_max_deck_retries` | `2` | 整图版 PPT 全稿重试总上限（`0–6`；`v3.0.0` 默认由旧版每页 1 次收敛为全稿 2 次） |
| `edit_v0_enabled_providers` | `[]` | 允许对 `local` 局部硬错启用 `edit-v0` 编辑式修复的画师协议白名单（默认空列表关闭） |
| `enable_v0_v1_compare` | `false` | 触发 `v1` 重绘后，是否启用随机盲评 VLM 对比 `v0`/`v1` 硬错数量择优（同步核查光学硬错；平局留 `v0`；整图版 PPT 自动关闭） |
| `max_concurrency` | `1` | 最大并发任务数（默认 `1`，繁忙时直接拒单不排队） |
| `ack_lines` / `gif_ack_lines` / `busy_lines` / `cooldown_lines` / `quota_lines` / `help_text` | `[]` / `""` | 可选：自定义接单 / GIF 接单 / 拒单 / 冷却 / 限额话术与帮助文案 |
| `user_cooldown_sec` / `per_user_daily_limit` / `per_group_daily_limit` / `global_daily_limit` | `45` / `5` / `20` / `50` | 冷却时间与日预算上限（个人/群按任务次数且管理员豁免；`global_daily_limit` 按实际提交的生图/GIF 请求计数且管理员同样受限，已提交部分不因后续超时/发送失败退回，纯排版/改字/换色计 0；跨午夜任务退款仍退回原预约日） |
| `enable_metrics_log` | `true` | 是否启用本地隐私安全遥测（仅记枚举与耗时数值至插件数据目录 `metrics.jsonl`，绝不上报外网，可随时关闭） |
| `followup_ttl_sec` | `1800` | A1 续改不重画（改字/换色/再来一张）记忆有效期（秒，默认 30 分钟，上限 86400） |
| `shared_state_db` / `jobs_root` / `proxy` | `""` | 可选：共享 SQLite 路径、任务产物目录（自动轮转清理过期目录）与代理地址 |

---

## 安全、隐私与验证边界

### 安全隔离
- **自定义网关密钥严格隔离**：仅严格通过 `scheme + host + port` 校验的官方 HTTPS 端点（Google Gemini、OpenRouter、OpenAI、DeepSeek、阿里云百炼）允许留空读取对应单一厂商环境变量；填写自定义中转网关或本地桥接地址时，严禁借用系统环境变量或默认 `.env` 密钥；`image_api_key` / `gif_api_key` 仅在严格同源时允许复用；带凭证 POST 强制 `allow_redirects=False`。
- **Codex CLI 分级沙箱（仅高风险订阅兼容项）**：`codex_subscription` 仅透传最小环境变量并强制 `--ephemeral`。静态生图强制 `-s read-only` 并禁用全部非生图工具；GIF 沙箱合成使用 `-s workspace-write`（Windows 含 `windows.sandbox="elevated"`）仅开放受限 shell 与识图，并默认由 `gif_admin_only: true` 限制仅管理员调用。
- **输入清洗与报错脱敏**：剥离提示词注入前缀与 URL；参考图经 Pillow 重编码并剥离 EXIF；配置异常与权限拒绝回复不暴露本机路径或网关主机名。
- **本地隐私白名单遥测披露（默认开启，可关闭）**：`enable_metrics_log` 默认为 `true`，仅在本地插件数据目录写入 `metrics.jsonl`（单文件超 5MB 自动滚动，写入失败静默降级不阻塞主流程）。字段采用严格白名单，仅记录任务模式、赛道、状态枚举与耗时数值，**绝不记录任何提示词、用户 ID、群号、昵称或参考图内容，也不会向任何外部服务器上报**；如需关闭，在 WebUI 将 `enable_metrics_log` 设为 `false` 即可。

### 验证边界（区分实测与离线 mock）
- **已离线全量单测验证（`158/158 PASS`）**：AstrBot `v4.30.4` 宿主回放、强弱词双层路由与声明式规则单源、色板防错配、密钥隔离、OpenRouter `2.5`/`2.6` 通道词解析、`reasoning_effort` 透传与 400 降级、跨午夜退款、`.pptx` 导出与静态布局 lint、像素级底图感知自适应排版（`layout_probe.py`）、信号量内时间预算与并发致命异常取消、A1 续改不重画闭环（多字段改字/换色/参考图继承/fail-closed 安全复核/`DeliveryUnconfirmedError` 指针推进）、空间光学核对卡与手性矩阵硬算、`cli_eval.py` 的 L5/L6 离线流程、`v3.0.1` 的配图计费防重与多后端安全/鉴权分类，以及 `v3.1.0` 新增的单张创作规划试点（严格顶层 JSON 校验、前置画风口令透传、黑白条件式色彩保护、无后置无字正则强塞）与已选作品原地续改/版本链回退（含透明 `markup` 校验与版本目录清理保护）回归测试。
- **已端到端真图 / 真接口验证**：
  - **OpenRouter 通道（`v2.4.0` 起）**：`openai/gpt-6.2-sol` 规划与视觉回检、`openai/gpt-image-2.5-sunburst` 文生图、`openai/gpt-image-2.6-sunburst` 带参考图改图、`openai/gpt-image-2.6-flare` 文生原生 GIF（`200 OK`）；
  - **DeepSeek 官方通道**：`deepseek-flash`（V4.1 Flash 1017）多模态识图、`reasoning_effort` 思考档位与结构化 JSON 输出；
  - **其他已验证能力**：常规生图/海报/信息图、可编辑 `.pptx`、Gemini 原生通道、Codex CLI 沙箱 GIF、空间光学核对卡离线真图、`enable_creative_single_shot` 跨题材盲评对照。
- **暂仅通过离线 mock / 契约验证**：`enable_markup_edit` 原生透明标注层线上真机交互、`stateful` 加密多轮编辑状态通道、`v3.0.1` 新增的配图计费防重与多后端安全/鉴权异常分支、`layout_probe` 真实多图批量审美标定、`edit-v0` 线上盲评放量、`cli_eval.py` L5/L6 在线多后端标定实验、OpenRouter 带参考图生成 GIF、OpenAI 官方直连 `openai_images_26` 原生 GIF API、以及空间光学局部 1:1 放大复检的真实在线多模态 ROI 框选精度，欢迎实测反馈。

```bash
# 建议在临时工作目录运行，避免导入 astrbot 时在插件目录内生成临时 data/ 文件夹
python -m unittest discover -s /path/to/astrbot_plugin_image_studio/tests -p "test_*.py" -v
```

---

## 致谢、上游清单与开源协议

- 完整 10 大上游视觉知识库仓与空间光学参考来源的版权行与协议全文请见 **[`THIRD_PARTY_NOTICES.md`](THIRD_PARTY_NOTICES.md)**（全部为 `MIT` / `Apache-2.0` / `CC0-1.0` 宽松协议）。
- 本项目基于 **[MIT License](LICENSE)** 开源。
