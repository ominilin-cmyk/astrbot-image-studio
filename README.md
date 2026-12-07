<p align="center">
  <img src=".github/img/logo_hd.png" alt="AstrBot Image Studio Logo" width="420" height="420" />
</p>

# AstrBot Image Studio

AstrBot Image Studio (`v2.3.0`) is a **lightweight, zero-GPU cloud visual plugin** for [AstrBot](https://github.com/AstrBotDevs/AstrBot) v4 (`>=4.0.0, <5`) — built for users who **do not want to run local models, GPUs, Docker containers, or ComfyUI/WebUI node graphs**.

Instead of forwarding a raw one-line prompt straight to a model, it puts a thin Python harness around your cloud APIs or locally logged-in official [Codex CLI](https://github.com/openai/codex) subscription to handle four everyday outputs in QQ and WeChat: **static images & posters (`.png`)**, **reference-guided edits (up to 4 images)**, **editable PowerPoint drafts (`.pptx`)**, and **looping GIFs (`.gif`)**. Across typical day-to-day prompts, it aims to cover roughly **~60%–70% of routine local-workflow utility** (an empirical estimate without a formal benchmark; actual ceilings depend heavily on the chosen cloud model).

- **10-repo permissive visual knowledge base (`visual_kb/`)**: 686 upstream palettes (`MIT` / `Apache-2.0` / `CC0-1.0`), 7 MIT style profiles, 21 dynamic infographic layouts, a freeform `general` track, and three-tier color priority that defers to explicit user mood/lighting.
- **New in `v2.3.0` — On-demand spatial & optics pre/post-processing**: zero overhead on ordinary prompts. On mirror, water-reflection, hand-grip, cushion-contact, or miniature/papercraft prompts, it activates concise physics checklists, computes **3D reflection-matrix handedness locally** (`<1 ms`, zero extra API calls), runs an optional **1:1 zoomed ROI Critic re-check** (only when initial full-image review passes with valid ROIs; fail-open on timeout/error), and passes optical hard checks into `v0`/`v1` blind comparison.
- **Bounded single-retry loop**: `activate -> generate v0 -> shadow-graded review -> at most 1 targeted fix v1` (only for real hard errors, never looping on taste tweaks).
- **Decoupled providers & strict safety guards**: mix ChatGPT subscription (`codex_subscription` via Codex CLI) with **DeepSeek V4.1 Flash (1017)** (`deepseek-flash`), **Google Gemini**, **Alibaba DashScope Qwen**, and **OpenAI / compatible relays**; ships completely blank with `owner_only: true`, `gif_admin_only: true`, and strict custom-gateway key isolation.

**当前版本 2.3.0** · **中文译名：AstrBot 精画工坊** · [开源协议 MIT](LICENSE) · [第三方归属与致谢](THIRD_PARTY_NOTICES.md) · [一眼看懂功能](#overview) · [定位与能力边界](#positioning) · [核心机制与 v2.3.0 光学增强](#architecture) · [订阅与 API 混搭](#providers) · [口令速查](#usage) · [手动安装](#manual-install) · [配置项总表](#config)

<a id="install-with-ai"></a>

## Install with AI · 用 AI 安装

Give either prompt to an AI assistant that can run commands on your computer.

把下面任意一段复制给能在你电脑上执行命令的 AI 助手。[一眼看懂功能](#overview) · [定位与能力边界](#positioning) · [手动安装](#manual-install) · [配置项总表](#config)

**English**

```text
Help me install (or upgrade) AstrBot Image Studio (plugin v2.3.0) on this computer: https://github.com/ominilin-cmyk/astrbot-image-studio
1. Read the README first, verify my existing AstrBot is v4 (>=4.0.0, <5), and locate AstrBot's data/plugins directory and Python environment.
2. Clone or update the repo into the exact folder name data/plugins/astrbot_plugin_image_studio (matching metadata.yaml) without modifying other plugins, persona configs, or my existing WebUI plugin config if upgrading.
3. Install requirements.txt (aiohttp, Pillow, python-pptx) into AstrBot's Python environment. No GPU, Docker, Blender, or extra packages are needed (v2.3.0 spatial optics uses stdlib + Pillow only and activates automatically on demand).
4. Keep owner_only and gif_admin_only enabled by default, and leave all API keys, group allowlists, and private-chat allowlists blank unless I provide them locally.
5. Run the offline unit tests from a temporary working directory so AstrBot's test import doesn't leave a stray data/ folder inside the plugin directory:
   python -m unittest discover -s <plugin_dir>/tests -p "test_*.py"
   Clean up the temporary directory afterward. Never send test messages to real QQ/WeChat groups or friends.
6. Ask for my confirmation before reloading the plugin or restarting AstrBot so the new version takes effect.
7. Guide me through picking a provider setup in AstrBot WebUI:
   - ChatGPT subscription route: local official Codex CLI (codex_subscription, no image API key needed, supports images & sandbox GIFs) paired with DeepSeek / Gemini / Qwen or a local openai_responses bridge for planning;
   - Direct API route: Gemini, DeepSeek V4.1 Flash 1017 (official API ID: deepseek-flash), DashScope Qwen, OpenAI, or compatible relays;
   - Optional GIF backend (gif_provider): codex_subscription (supports reference-image "改图 gif") or openai_images_26 (text-to-GIF only; OpenAI /images/edits does not currently support GIF output).
   Security rule: for any custom API relay/gateway or local bridge URL, remind me to enter a dedicated key in vlm_api_key / image_api_key / gif_api_key (non-official endpoints intentionally refuse to read host vendor environment variables).
8. Finally, have me send "生图帮助" in an admin private chat to verify startup. Never print or upload my API keys.
```

**中文**

```text
请帮我在这台电脑上安装（或升级）AstrBot Image Studio（精画工坊插件 v2.3.0）：https://github.com/ominilin-cmyk/astrbot-image-studio
1. 请先读 README，确认我本机的 AstrBot 版本为 v4（>=4.0.0, <5），并定位 AstrBot 的 data/plugins 目录与运行所用的 Python 环境。
2. 将仓库安装或更新到标准目录名 data/plugins/astrbot_plugin_image_studio（与 metadata.yaml 一致）；不要改动其他插件或人格配置，若是升级不要覆盖我已有的 WebUI 插件配置。
3. 在 AstrBot 对应的 Python 环境中安装 requirements.txt（aiohttp、Pillow、python-pptx）。无需显卡、Docker、Blender 或其他额外包（v2.3.0 空间光学前后处理仅用标准库 + Pillow，默认按需自动触发）。
4. 首次安装默认保持 owner_only 与 gif_admin_only 开启，不要擅自填写任何密钥、群白名单或私聊白名单。
5. 切换到临时工作目录运行离线单元测试（避免导入 astrbot 时在插件目录内残留临时 data/ 文件夹），测完清理该临时目录：
   python -m unittest discover -s <插件目录>/tests -p "test_*.py"
   严禁向真实 QQ/微信群或好友发送测试消息。
6. 经我确认后，重载插件或重启 AstrBot 使新版本生效。
7. 引导我在 AstrBot 管理面板选配方案：
   - ChatGPT 订阅路线：用本机已登录的官方 Codex CLI（codex_subscription，免生图 API 费，支持生图与沙箱 GIF），搭配 DeepSeek / Gemini / 百炼 Qwen 或本地 openai_responses 桥接做大脑规划；
   - 纯 API 路线：DeepSeek V4.1 Flash 1017（官方 API 模型名 deepseek-flash）、Gemini、阿里云百炼通义千问（Qwen）、OpenAI 或兼容中转站自由混搭；
   - 可选 GIF 后端（gif_provider）：codex_subscription（支持带参考图「改图 gif」）或 openai_images_26（仅文生 GIF，OpenAI 官方 /images/edits 暂不支持 GIF 输出）。
   安全提醒：若填写了任何第三方中转网关或本地桥接地址，请提醒我在 vlm_api_key / image_api_key / gif_api_key 中单独填写该网关自己的密钥（非官方域名默认禁止借用系统环境变量）。
8. 最后指导我在管理员私聊里发送「生图帮助」完成首次试运行。全程不要输出或上传我的 API 密钥。
```

---

<a id="overview"></a>

## 一眼看懂：这个插件能做什么？

本插件始终保持**轻量、免本地模型**的初衷——不需要显卡、不装 Docker、不搭 ComfyUI，仅靠 AstrBot 宿主机上的纯 Python 轻量脚本（`aiohttp` + `Pillow` + `python-pptx`），把云端大模型包装成顺手的聊天室视觉工具：

| 交付类型 | 触发方式（严格口令，防误触） | 输出格式 | 典型用途 |
| --- | --- | :---: | --- |
| **常规生图 / 海报 / 信息图 / 动漫** | `生图 <描述>` | `.png` | 活动海报、对比/流程信息图、二次元插画、日常自由画面 |
| **带参考图生图 / 定点改图** | 发图或引用图片 + `改图 <描述>`（最多 4 张） | `.png` | 换背景、调色、转绘风格、保留角色特征的局部修改 |
| **空间光学增强（`v2.3.0` 自动按需）** | 描述含镜子/倒影/握笔/靠枕/立体书等词自动触发 | `.png` / 底图 | 降低镜面左右错乱、手背掌心拧反、小细节漏检概率 |
| **单页可编辑海报** | `生图` / `改图` 中带 `可编辑` 或 `能编辑` | `.pptx` | 生成无字主视觉底图 + 可双击改字的原生 PowerPoint 文本框 |
| **多页可编辑 PPT 初稿** | `@机器人 生成PPT <主题与页数>` | `.pptx` | 默认母版共享可编辑多页初稿（最多 15 页）；带 `整图版` 则每页封装整图（最多 6 页） |
| **循环 GIF 动图（双引擎）** | `生图` / `改图` 中带独立词 `gif` | `.gif` | 文生原生 GIF（OpenAI Images 2.6 API）或表情包分层微动（Codex CLI 沙箱） |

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
| **循环 GIF 动图** | 约 **30%～50%** | 没有本地 **AnimateDiff / I2V 视频模型 / Live2D** 管线；沙箱方案适合静态图小幅分层微动（眨眼、呆毛/小饰件轻晃），大幅连续动作有限，且受 GIF 256 色调色板限制会有轻微色彩近似。 |
| **无法替代的场景** | **0%（不适用）** | 完全离线私有化、无云端内容审查 / NSFW、加载自定义 LoRA 或微调权重、像素级节点编排、单张零边际 API 费用。 |

---

<a id="architecture"></a>

## 核心机制：为什么比“一句话直出”更稳？

```text
用户口令 -> 安全清洗 -> 局部激活 visual_kb（+ 按需空间光学核对卡）
         -> 大脑 Planner 规划（+ 镜面人手时本机硬算反射矩阵手性）
         -> 画师生成 v0 -> 影子分级回检 1 次（初审通过且有小细节疑点时按需局部 1:1 放大复检）
         -> 仅真实硬错触发最多 1 次定点重绘 v1 -> 可选 v0/v1 盲评 PK -> 交付原图 / .pptx / .gif
```

### 1. 内置 10 仓宽松协议视觉知识库（`visual_kb/`）
- 整理自 10 个宽松协议（`MIT` / `Apache-2.0` / `CC0-1.0`）上游设计/配色仓，共 **686 套原仓色板**、**7 套 MIT 风格档案**、**21 种信息图版式**（按语义动态匹配），全部采用宽松协议来源。
- **不强套模板**：普通日常自由描述默认进入 `general` 通用自由赛道；海报 / PPT / 动漫物理分仓；支持用 `风格:xx` 显式点名风格档案。
- **三档色彩优先级**：① **用户原话最高权**（写明「暮色」「黑金」「品牌配色」等显式光影/颜色时自动退让）；② **点名色板家族**（如 `和田三造`、`ghibli`、`wesanderson`、`MetBrewer`、`catppuccin`）；③ **风格档案内置配色**。传给 Planner 和画师的提示词统一过滤 `#HEX` 色号，避免画面误印文字色码。

### 2. `v2.3.0` 新增：按需空间与光学前后处理（`optics_helper.py`）
大模型单靠口头推理很容易把「镜中左右手」「掌心还是手背」「小尺寸手指细节」画反或漏检。`v2.3.0` 把适合确定性计算和裁图的部分留在宿主机本地执行（纯标准库 + `Pillow`，无新增依赖）：

- **4 张按需物理核对卡**（`visual_kb/core/spatial_optics_checklist.json`，单次最多激活 3 张，英文整词匹配防误伤）：
  - `mirror_reflection`（镜面/水面反射，硬错检查）
  - `hand_grip_pose`（握笔/持物手部结构，硬错检查）
  - `weight_and_contact`（靠枕/软体受力压陷，硬错检查）
  - `micro_diorama_depth`（立体书/微缩纸艺景深与接触阴影，仅记入影子观察项，不因主观审美触发重绘）
- **前置手性矩阵硬算**：命中 `mirror_reflection` 且 Planner 返回有效 `optics_hand_check`（含人物手部）时，本机用右手系反射矩阵 `M = I - 2 n nᵀ` 与三轴行列式 `D = F · (T × P)` 算出镜中/水中位置、大拇指朝向、露手背还是掌心与三维手性（自动纠正矛盾的 `thumb_dir`），落盘 `optics_precheck.json` 并向画师追加 1 句零 `#HEX` 正向中文约束；纯风景/静物零追加。
- **后置 Critic 局部 1:1 放大复检**：**仅**在命中空间/光学/手部硬错卡、全图初审暂时判 `passed=true`、`max_refinements >= 1` 且初审返回合法 `inspect_rois`（最多 2 个归一化框，自动过滤 `>65%` 过大框与 `<0.15%` / `<24px` 噪点框，外扩 `8%` 上下文，过小区域 `LANCZOS` 平滑放大至 `384px`）时，才发起最多 1 次局部放大复检；初审已失败时不重复跑；复检超时或异常自动 **fail-open 放行 `v0`**，绝不丢弃已扣费成图。
- **盲评 PK 同步核查光学硬错**：开启 `enable_v0_v1_compare` 后，`_compare_v0_v1` 裁判同步接收激活的空间/光学/手部硬错项，避免修好镜面或手部错误后被平局判回 `v0`。

> **真实代价与边界说明**：
> - **普通未命中图**：0 额外耗时、0 额外 API 调用、0 提示词注入。
> - **前置手性硬算**：本机耗时 `< 1 ms`、0 额外 API 调用；但前提是 Planner 填对现实手部的基本朝向，且画师模型偶发不听提示词时仍需靠后置复检兜底。
> - **后置局部放大复检**：触发时会多 1 次无搜索 VLM 识图（按同类 VLM 识图经验估算约 `+10–18s`，外加 1–2 张小图视觉 Token），仍严格遵守**最多修 1 次 `v1`** 闭环。

### 3. 影子分级单次回检闭环
- 严格区分 **`hard_fail_items`（真实硬错：错字、乱码、误印色号、手部/镜面穿帮、参考图严重走样）** 与 **`taste_fail_items` / `style_drift_items`（审美与风格影子记录）**。
- 仅真实硬错触发最多 **1 次** 受控定点修正 `v1`（优先 `retry_ops` 局部替换并校验短硬锚点），回检异常或 `v1` 失败时自动保底交付 `v0`，计费 HTTP 生图接口强制 `allow_retry=False` 防重复扣费。

### 4. 双引擎 GIF 与原生 `.pptx` 导出
- **可编辑 `.pptx` 初稿**：单页海报（`可编辑`/`能编辑`）与多页 `16:9` PPT（`@机器人 生成PPT`）均采用无字底图 + `python-pptx` 原生文本框与母版（内置跨端字宽估算与温和缩档防溢出；铺底图自动居中裁切适配画幅防拉伸；支持 7 种版式、结论条与演讲者备注）。
- **双引擎循环 GIF（默认 `gif_admin_only: true`）**：
  - **`openai_images_26`（原生 GIF API）**：直连 `/v1/images/generations`（`gpt-image-2.6-flare` / `gpt-image-2.6-sunburst`），传入 `output_format: "gif"`、`frame_count`、`frame_duration_ms` 直接文生 GIF。（注：OpenAI 官方 `/images/edits` 暂不支持 GIF 输出，带参考图 `改图 gif` 请使用沙箱引擎。）
  - **`codex_subscription`（Codex CLI 受限沙箱）**：支持带参考图 `改图 gif` 的 2D 分层微动（通过遮罩尽量保留原文字/气泡/背景，受 GIF 256 色限制仍可能有轻微色差）与无参考图合成；QQ 超 9.5MB 自动保动画降色缩尺，不退化为单帧静态图。

---

<a id="providers"></a>

## 订阅额度与常用 API 自由混搭

大脑端（规划/质检）与画师端（生图/改图）完全解耦，可任意组合。

### 1. 支持 ChatGPT 订阅额度（`codex_subscription`）
只需在宿主机安装官方 [OpenAI Codex CLI](https://github.com/openai/codex) 并执行 `codex login` 登录自己的 ChatGPT 订阅，即可免额外生图 API Key 出图与做沙箱 GIF。

> **合规提醒**：个人 ChatGPT 订阅额度仅供账号持有人本人自用或保持 `owner_only: true` 私有验收；若向公开多人或群聊开放，请改用标准 API Key 路线并遵守各服务商的使用条款。

### 2. 常见搭配参考

| 推荐方案 | 适合人群 | 大脑端（`vlm_provider` / `vlm_api_base` / `vlm_model`） | 画师端（`image_provider` / `image_api_base` / `image_model`） | 密钥要点 |
| --- | --- | --- | --- | --- |
| **ChatGPT 订阅 + DeepSeek** | 已有订阅、想省生图 API 费 | `openai_compat` / `https://api.deepseek.com/v1` / `deepseek-flash`（自动指向 **V4.1 Flash 1017**） | `codex_subscription` / 留空 / `gpt-6.2-sol` | 大脑填 `DEEPSEEK_API_KEY`；画师免 Key |
| **全套 ChatGPT 订阅** | 已有订阅 + 本地 Responses 桥接 | `openai_responses` / `http://127.0.0.1:<PORT>/v1` / `gpt-6.2-sol` | `codex_subscription` / 留空 / `gpt-6.2-sol` | 大脑填本地桥接令牌到 `vlm_api_key`；画师免 Key |
| **全套 Gemini 官方** | 追求中文字形、构图与多图一致 | `gemini_native` / 留空 / `gemini-4-neon` | `gemini_native` / 留空 / `gemini-nano-banana-2.1` | 填 `api_key` 或设置 `GEMINI_API_KEY` |
| **DeepSeek 看图 + 百炼出图** | 无代理、国内直连 | `openai_compat` / `https://api.deepseek.com/v1` / `deepseek-flash` | `dashscope_qwen` / `https://dashscope.aliyuncs.com` / `qwen-image-2.0-pro` | 分别填 `vlm_api_key` 与 `image_api_key` |
| **全套阿里云百炼** | 国内直连省事，单 Key 复用 | `openai_compat` / `https://dashscope.aliyuncs.com/compatible-mode/v1` / `qwen3-vl-plus` | `dashscope_qwen` / `https://dashscope.aliyuncs.com` / `qwen-image-2.0-pro`（或 `3.0-pro`） | 两端同源，填 `vlm_api_key` 或 `DASHSCOPE_API_KEY` |
| **OpenAI API / 兼容中转站** | 已有 OpenAI Key 或第三方聚合 | `openai_compat` / 官方或中转 `/v1` / `gpt-4o` 等 | `openai_images` / 官方或中转 `/v1` / `gpt-image-2.5-sunburst` 或 `gpt-image-2.6-flare` 等 | 官方读 `OPENAI_API_KEY`；**自定义中转必须单独填 Key** |

---

<a id="usage"></a>

## 严格口令速查（不干扰日常聊天）

无描述的裸发 `生图`/`改图` 及其他杂项写法一律放行给普通聊天，不会误拦截：

1. **查看帮助（免 Key 即可验收）**
   - 私聊：`生图帮助` ｜ 群聊：必须真实 **`@机器人 生图帮助`**
2. **常规生图**（私聊直发，群聊需 `@机器人` 或唤醒词）
   - `生图 品牌新品发布会海报，主标题「灵感无界・2026 新品品鉴会」，副标题「诚邀莅临・城市设计中心」`
   - `生图 海报 2K 3:4 风格:丝网印 秋季城市音乐节主视觉，主标题「晚风回响」`
   - `生图 动漫 16:9 银白长发少女剑士站在暮色海滨天台，日系赛璐璐`
   - `生图 青岚画室立体书风格插画，女孩靠着懒人沙发握笔作画，后墙梳妆镜倒影清晰`（自动激活空间光学核对）
3. **单页可编辑海报（`.pptx`）**
   - 在 `生图` 或 `改图` 描述中加入 **`可编辑`** 或 **`能编辑`**：
   - `生图 春季城市艺术展海报，主题「光影漫步」，要求干净高级可编辑`
4. **带参考图生图 / 改图（最多 4 张）**
   - **QQ / 图文混发平台**：图片与 `改图 ...` / `生图 ...` 放同一条消息发送（群聊记得 `@机器人`），或回复/引用已有图片后发指令。
   - **微信**：先发出或找到聊天中已有图片，长按/右键「引用」该图并发送 `改图 ...` / `生图 ...`（群聊同时 `@机器人`）。
5. **多页可编辑 PPT（严格口令）**
   - 仅接受 **`@机器人 生成PPT <主题与页数>`**（`@` 后带空格，大小写均可）：
   - `@机器人 生成PPT 2026春季新品推介方案 6页`（加 `整图版` 则每页封装整张视觉图）
6. **循环 GIF 动图（默认 `gif_admin_only: true`）**
   - 在 `生图` 或 `改图` 中加入独立词 `gif`（忽略大小写，不误伤 `gift`）：
   - `生图 一只蓝发Q版小猫眨眼摇尾巴 gif`
   - `改图 gif 让角色眨眼睛，头顶呆毛摇晃`（带参考图请用 `codex_subscription`）

---

<a id="manual-install"></a>

## 手动安装与首次验收

### 1. 运行前提
- 已部署 **AstrBot `>=4.0.0, <5`**（Python 版本随所用 AstrBot 要求，如 `v4.30+` 需 `3.12+`）。
- 准备模型凭据（二选一）：本机已 `codex login` 的官方 Codex CLI + 大脑 API Key，或任意一组直连 API Key。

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
| `vlm_provider` / `vlm_api_base` / `vlm_api_key` / `vlm_model` | `gemini_native` / `""` / `""` / `gemini-4-neon` | 大脑端（规划/质检）协议、地址、密钥与模型 |
| `image_provider` / `image_api_base` / `image_api_key` / `image_model` | `gemini_native` / `""` / `""` / `gemini-nano-banana-2.1` | 画师端（生图/改图）协议、地址、密钥与模型 |
| `gif_provider` / `gif_api_base` / `gif_api_key` / `gif_env_file_path` / `gif_model` | `auto` / `""` / `""` / `""` / `""` | GIF 后端配置（`auto` / `openai_images_26` / `codex_subscription`；模型留空默认 `gpt-image-2.6-flare`） |
| `api_key` | `""` | 兼容旧版单一 Gemini 密钥字段（推荐优先分别填写 `vlm_api_key` / `image_api_key`） |
| `vlm_thinking_level` / `default_resolution` / `image_quality` | `medium` / `1K` / `auto` | 思考档位、默认分辨率与 OpenAI 质量档位 |
| `codex_path` / `codex_home` | `""` / `""` | 可选：Codex CLI 路径与登录目录（仅 `codex_subscription` 生效） |
| `enable_color_rules` | `true` | 是否启用内置 10 仓 `visual_kb` 色彩与构图增强 |
| `enable_critic` / `max_refinements` | `true` / `1` | 影子分级单次视觉质量回检与最大修正次数（命中光学硬错卡时含按需局部 1:1 放大复检；内容安全检查前置在规划阶段） |
| `enable_v0_v1_compare` | `false` | 触发 `v1` 重绘后，是否启用随机盲评 VLM 对比 `v0`/`v1` 硬错数量择优（同步核查光学硬错；平局留 `v0`；整图版 PPT 自动关闭） |
| `max_concurrency` | `1` | 最大并发任务数（默认 `1`，繁忙时直接拒单不排队） |
| `ack_lines` / `gif_ack_lines` / `busy_lines` / `cooldown_lines` / `quota_lines` / `help_text` | `[]` / `""` | 可选：自定义接单 / GIF 接单 / 拒单 / 冷却 / 限额话术与帮助文案 |
| `user_cooldown_sec` / `per_user_daily_limit` / `per_group_daily_limit` / `global_daily_limit` | `45` / `5` / `20` / `50` | 冷却时间与三层日预算上限（跨午夜退款自动退回原预约日） |
| `shared_state_db` / `jobs_root` / `proxy` | `""` | 可选：共享 SQLite 路径、任务产物目录（自动轮转清理过期目录）与代理地址 |

---

## 安全、隐私与验证边界

### 安全隔离
- **自定义网关密钥严格隔离**：仅严格通过 `scheme + host + port` 校验的官方 HTTPS 端点允许留空读取对应单一厂商环境变量；填写自定义中转网关或本地桥接地址时，严禁借用系统环境变量或默认 `.env` 密钥；`image_api_key` / `gif_api_key` 仅在严格同源时允许复用；带凭证 POST 强制 `allow_redirects=False`。
- **Codex CLI 分级沙箱**：`codex_subscription` 仅透传最小环境变量并强制 `--ephemeral`。**静态生图/改图**强制 `-s read-only` 并禁用全部非生图工具；**GIF 沙箱合成**因需在隔离临时目录运行 Python 逐帧合成脚本，使用 `-s workspace-write`（Windows 含 `windows.sandbox="elevated"`）仅开放受限 shell 与识图，禁用生图/浏览器/桌面控制等工具，并默认由 `gif_admin_only: true` 限制仅管理员调用。
- **输入清洗与报错脱敏**：剥离提示词注入前缀与 URL；参考图经 Pillow 重编码并剥离 EXIF；配置异常与权限拒绝回复不暴露本机路径或网关主机名。

### 验证边界（区分实测与离线 mock）
- **已离线全量单测验证**：AstrBot `v4.30.3` 宿主回放、路由/色板防错配、密钥隔离、跨午夜退款、`.pptx` 导出与溢出缩档、空间光学核对卡按需激活、手性反射矩阵硬算、Critic 局部 1:1 放大复检（含字符串 `"false"`、fail-open 超时兜底与非硬错不重绘）、PK 硬错透传。
- **已端到端真图验证**：常规生图/海报/信息图、可编辑 `.pptx`、Codex CLI 沙箱 GIF、空间光学核对卡（人像与非人像海报离线真图）。
- **暂仅通过离线 mock / 契约验证**：`openai_images_26` 原生 GIF API（因暂无付费 OpenAI API Key，尚未执行真图扣费调用）；`v2.3.0` 前置手性硬算与 Critic 局部 1:1 放大复检的真实在线多模态 ROI 框选精度与端到端耗时，欢迎实测反馈。

```bash
# 建议在临时工作目录运行，避免导入 astrbot 时在插件目录内生成临时 data/ 文件夹
python -m unittest discover -s /path/to/astrbot_plugin_image_studio/tests -p "test_*.py" -v
```

---

## 致谢、上游清单与开源协议

- 完整 10 大上游视觉知识库仓与空间光学参考来源的版权行与协议全文请见 **[`THIRD_PARTY_NOTICES.md`](THIRD_PARTY_NOTICES.md)**（全部为 `MIT` / `Apache-2.0` / `CC0-1.0` 宽松协议）。
- 本项目基于 **[MIT License](LICENSE)** 开源。
