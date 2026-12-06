# AstrBot Image Studio

AstrBot Image Studio (`v2.2.0`) turns [AstrBot](https://github.com/AstrBotDevs/AstrBot) into a **design-grade AI visual, dual-engine animated GIF & editable `.pptx` creation studio** — built to eliminate raw text-to-image gacha: garbled poster text, clashing colors, cluttered collage layouts, over-rendered anime micro-noise, and characters losing their face or outfit across scenes. Powered by a bundled **10-repo permissively licensed distilled design knowledge base (`visual_kb`, 686 genuine upstream palettes, 7 MIT style profiles, and 21 dynamic infographic layouts)** with **three-tier color priority & anti-mismatch valves**, it activates only the exact slice needed per prompt, generates the asset, runs a **shadow-graded single verification pass** (hard errors trigger at most one targeted fix with optional `v0`/`v1` comparison), and never loops endlessly or overwrites your mood/lighting.

Beyond high-resolution `.png` posters, infographics, subtractive/style-preserving anime illustrations, and magazine-grade editable PowerPoint (`.pptx`) decks, **`v2.2.0` adds dual-engine looping GIF generation** right in QQ and WeChat (just include the standalone word `gif` in `生图`/`改图`): **OpenAI Images 2.6 native GIF API** (`gpt-image-2.6-flare` / `gpt-image-2.6-sunburst` via `/v1/images/generations` with `output_format="gif"`, `frame_count`, `frame_duration_ms`) and **Codex CLI restricted-sandbox layered GIF synthesis** (`codex_subscription`, supporting reference-image pixel-locked layered motion with 2D blink physics & automatic QQ animation-preserving compression). It remains one of the few AstrBot plugins supporting **native ChatGPT subscription image & GIF generation** via the official local [Codex CLI](https://github.com/openai/codex) alongside decoupled **DeepSeek V4.1 Flash (1017)** (`deepseek-flash`), **Google Gemini**, **Alibaba DashScope Qwen**, and **OpenAI / compatible relays** — with no local GPU, no Docker, dual group/private allowlists, and strict custom-gateway key isolation.

**当前版本 2.2.0** · **中文译名：AstrBot 精画工坊** · [开源协议 MIT](LICENSE) · [第三方归属与致谢](THIRD_PARTY_NOTICES.md) · [核心能力与知识库](#visual-quality) · [ChatGPT 订阅生图与混搭](#providers) · [严格口令与用法](#usage) · [手动安装](#manual-install)

<a id="install-with-ai"></a>

## Install with AI · 用 AI 安装

Give either prompt to an AI assistant that can run commands on your computer.

把下面任意一段复制给能在你电脑上执行命令的 AI 助手。[手动安装](#manual-install) · [订阅与 API 混搭](#providers) · [配置项总表](#config)

**English**

```text
Help me install AstrBot Image Studio (v2.2.0) on this computer: https://github.com/ominilin-cmyk/astrbot-image-studio
Read the README first, locate my existing AstrBot plugin directory and Python environment,
and install this plugin into the AstrBot plugins folder without modifying any other plugins or persona configs.
Install all packages in requirements.txt (including python-pptx) into AstrBot's Python environment.
Keep owner_only enabled by default and leave all API keys, group allowlists, and private-chat allowlists blank
unless I provide them locally. Run the plugin's offline unit tests to verify everything loads cleanly.
Then guide me through setting up my preferred combination in AstrBot WebUI:
- ChatGPT subscription image generation via local official Codex CLI (codex_subscription, no image API key needed), optionally paired with DeepSeek / Gemini / Qwen or a local SIWC bridge for planning;
- Or direct API keys (Gemini, DeepSeek V4.1 Flash 1017 [official API ID: deepseek-flash], DashScope Qwen, OpenAI, or custom relays).
Important security rule: if I configure any custom API relay/gateway or local bridge URL, remind me to enter a dedicated key for that endpoint in vlm_api_key / image_api_key (the plugin intentionally refuses to fall back to host vendor environment variables on non-official endpoints).
Finally, verify startup by having me send "生图帮助" in an admin private chat. Never print or upload my API keys.
```

**中文**

```text
请帮我在这台电脑上安装 AstrBot Image Studio（精画工坊 v2.2.0）：https://github.com/ominilin-cmyk/astrbot-image-studio
请先读 README，定位我本机已有的 AstrBot 插件目录和运行所用的 Python 环境，
把该插件安装到 AstrBot 插件目录，并把 requirements.txt 中的依赖（含 python-pptx）装到对应 Python 环境中。
安装过程不要改动我现有的其他插件、人格或聊天配置；默认保持 owner_only 开启，不要擅自填写密钥、群白名单或私聊白名单。
安装后请运行插件自带的离线单元测试确认加载与逻辑全部通过。
然后引导我在 AstrBot 管理面板选配自己想用的方案：
- ChatGPT 订阅直出路线：用本机已登录的官方 Codex CLI（codex_subscription）免生图 API 费直接画图，可搭配 DeepSeek / Gemini / 百炼 Qwen 或本地 SIWC 桥接做大脑；
- 或纯 API 路线：DeepSeek V4.1 Flash 1017（官方 API 模型名 deepseek-flash）、Gemini、阿里云百炼通义千问（Qwen）、OpenAI 或兼容中转站自由混搭。
安全提醒：如果我填写了任何第三方中转网关或本地桥接地址，请提醒我在 vlm_api_key / image_api_key 里单独填写该网关自己的密钥（本插件对非官方域名默认禁止借用系统环境变量）。
最后指导我在管理员私聊里发送「生图帮助」完成首次试运行。全程不要输出或上传我的 API 密钥。
```

<a id="visual-quality"></a>

## `v2.2.0` 核心升级：双引擎循环 GIF 动图（Images 2.6 原生 API + Codex 沙箱）+ 7 套 MIT 风格档案 + 杂志级 `.pptx`

普通生图插件把一句话原样丢给模型，构图、配色、文字全靠抽卡；而老版固定少数模板又容易在二次元、商业海报、PPT 之间互相打架。**精画工坊 `v2.2.0`** 在 `v2.1.0` 的「7 套 MIT 风格档案 + 三档硬色彩优先级 + 影子分级单次回检 + 杂志级原生 `.pptx`」基础上，新增**双引擎循环 GIF 动图能力**：

- **双引擎 GIF 动图（在 `生图` / `改图` 中带独立词 `gif` 触发）**：
  - **OpenAI Images 2.6 原生 GIF API（`gif_provider: openai_images_26`）**：直连 `/v1/images/generations`（`gpt-image-2.6-flare` / `gpt-image-2.6-sunburst`），原生传入 `output_format: "gif"`、`frame_count`、`frame_duration_ms` 直接文生 GIF，跳过中间底图步骤并校验真动画字节（注：OpenAI 官方 `/images/edits` 端点当前暂不支持 GIF 输出，带参考图 `改图 gif` 建议使用下方沙箱引擎）。
  - **Codex CLI 受限沙箱合成（`gif_provider: codex_subscription`）**：支持带参考图 `改图 gif` 像素级锁死原文字/气泡/背景的分层微动（内置 2D 眨眼物理铁律与峰值帧自检），以及无参考图九宫格/分层合成；QQ 超 9.5MB 自动保动画降色缩尺，绝不退化成单帧静态图；默认 `gif_admin_only: true` 保护算力与成本。

1. **内置 10 仓宽松协议蒸馏视觉库（`visual_kb/`，686 套原仓真色板 + 7 套 MIT 风格档案）**：
   - 严格从 10 个高星宽松协议（`MIT` / `Apache-2.0` / `CC0-1.0`）上游设计/配色仓蒸馏建库，零自造色卡、零编造规则；支持 `风格:xx` 显式指定档案，信息图按语义从 **21 种原仓版式**动态路由（不再写死四宫格）；
   - **三档硬色彩优先级与防错配阀门**：① **用户原话最高权**（提示词里已写明「暮色」「黑金」「品牌配色」等显式光影或颜色时自动退让）；② **显式点名色板家族**（如 `和田三造`、`ghibli`、`wesanderson`、`MetBrewer`、`catppuccin`）；③ **风格档案色板**（海报 / PPT / 动漫物理分仓，Planner 提示词零 `#HEX` 防误印）。
2. **四大交付链路（`.png` 与杂志级可编辑 `.pptx` 全打通）**：
   - **常规高清生图 / 海报 / 信息图 / 动漫（`.png`）**：海报自动控制留白与排版层级；动漫无参考图时采用**画风无关的氛围优先 + 减法克制**规则（保留用户指定画风、扎实黑位对比度与原生大透视，抑制高频微纹理与碎细节）。
   - **带参考图生图 / 定点改图（`.png`，最多 4 张）**：先抽取发色、瞳色、服饰、标志配饰作为不可变锚点，再精改并回检，换背景换动作不崩脸。
   - **可编辑海报（`.pptx`）**：在 `生图` 或 `改图` 提示词中加入 **`可编辑`** 或 **`能编辑`**，系统改为生成**干净无字主视觉底图**，并在上层叠加原生 PowerPoint 文本框（含跨端字符宽度估算与温和字号缩档，防叠字溢出）。
   - **多页可编辑 PPT（`.pptx`）**：严格口令 `@机器人 生成PPT <主题与页数>` 默认生成 `16:9` 杂志级可编辑演示文稿（非对称大片封面 + 最多 2 张 4:3 无字内页场景配图 + `split_image_text` 等 7 种原生版式 + 深浅主次卡 + 全内页结论条与演讲者备注；若显式写明 `整图版` 则输出全局风格锁整页视觉图 `.pptx`）。
3. **影子分级单次回检闭环（防死循环烧额度）**：
   - `提示词进库局部激活 -> 强化提示词生图 v0 -> 影子分级回检 1 次 -> 仅真实硬错触发最多 1 次受控定点修正 v1 -> 可选多模态硬错二选一后直接放行`（审美偏离仅记录不触发重绘，绝不无限重试烧光额度）。

<a id="providers"></a>

## ChatGPT 订阅额度直接生图 + 常用 API 自由混搭

### 1. 支持「ChatGPT 订阅额度直出生图」

如果你本机已有 **ChatGPT 订阅账号**，本插件内置 `codex_subscription` 生图执行器：

- **免额外生图 API Key**：只需在宿主机装一次官方 [OpenAI Codex CLI](https://github.com/openai/codex) 并执行 `codex login` 登录自己的 ChatGPT 订阅，即可直接消耗订阅额度完成文生图与最多 4 张参考图精改。（**合规提醒**：个人 ChatGPT 订阅额度仅供账号持有人本人自用或保持 `owner_only: true` 私有验收；如向公开多人或群聊开放，请改用标准 API Key 路线并遵守各自服务商的使用条款。）
- **最小权限只读沙箱**：触发时按需临时拉起官方 `codex` 子进程、出图即退出；强制 `-s read-only`、`-c forced_login_method="chatgpt"`、`--ephemeral`，禁用 shell / 浏览器 / 插件等非生图工具，且不透传其他厂商 API Key。

### 2. 面向中文用户的黄金搭配速查（大脑端与画师端完全解耦）

| 推荐方案 | 适合人群 | 大脑端（`vlm_provider` / `vlm_api_base` / `vlm_model`） | 画师端（`image_provider` / `image_api_base` / `image_model`） | 密钥填写要点 |
| --- | --- | --- | --- | --- |
| **ChatGPT 订阅 + DeepSeek（超省钱）** | 已有 ChatGPT 订阅、不想花生图 API 费 | `openai_compat` / `https://api.deepseek.com/v1` / `deepseek-flash`（官方自动指向 **V4.1 Flash 1017**） | `codex_subscription` / 留空 / `gpt-6.2-sol` | 大脑填 `DEEPSEEK_API_KEY`；画师免 Key（本机已 `codex login` 即可） |
| **全套 ChatGPT 订阅额度** | 已有订阅 + 本地 SIWC Responses 桥接 | `openai_responses` / `http://127.0.0.1:<PORT>/v1` / `gpt-6.2-sol` | `codex_subscription` / 留空 / `gpt-6.2-sol` | 大脑填本地桥接令牌到 `vlm_api_key`；画师免 Key |
| **全套 Gemini 官方（开箱省心）** | 追求中文字形、构图与多图一致性 | `gemini_native` / 留空 / `gemini-4-neon` | `gemini_native` / 留空 / `gemini-nano-banana-2.1` | 填 `api_key` 或设置环境变量 `GEMINI_API_KEY` |
| **DeepSeek 看图 + 百炼出图（国内直连）** | 无代理环境、性价比高、国产接口直连 | `openai_compat` / `https://api.deepseek.com/v1` / `deepseek-flash` | `dashscope_qwen` / `https://dashscope.aliyuncs.com` / `qwen-image-2.0-pro` | 分别填 `vlm_api_key` 与 `image_api_key`（或配各自环境变量） |
| **全套阿里云百炼（一个 Key 搞定）** | 国内直连省事，支持 `sk-` 与 `sk-ws-` | `openai_compat` / `https://dashscope.aliyuncs.com/compatible-mode/v1` / `qwen3-vl-plus` | `dashscope_qwen` / `https://dashscope.aliyuncs.com` / `qwen-image-2.0-pro`（或 `3.0-pro`） | 两端严格同源，填一个 `vlm_api_key` 或 `DASHSCOPE_API_KEY` 自动复用 |
| **OpenAI API / 兼容中转站** | 已有 OpenAI API Key 或第三方聚合中转 | `openai_compat` / 官方或中转 `/v1` / `gpt-4o` 等 | `openai_images` / 官方或中转 `/v1` / `gpt-image-2.5-sunburst` 等 | 官方用 `OPENAI_API_KEY`；**自定义中转站必须单独填该站 Key** |

<a id="usage"></a>

## 严格口令与用法（防日常聊天误触发）

> **`v2.0.0` 严格口令门禁**：为避免日常聊天误触发，`v2.0.0` 仅识别以下清晰口令（无描述的裸发 `生图`/`改图` 及其他杂项写法一律放行给普通聊天）：

1. **查看帮助（空白插件免 Key 即可直接测试）**
   - **私聊**：直接发送 `生图帮助`
   - **群聊**：必须真实 **`@机器人 生图帮助`**（未 `@` 直接发 `生图帮助` 不会拦截群聊）
2. **常规生图（自动匹配 10 仓视觉知识库，输出 `.png`）**
   - 私聊直发，群聊需 `@机器人` 或唤醒词：
   - `生图 品牌新品发布会海报，主标题「灵感无界・2026 新品品鉴会」，副标题「诚邀莅临・城市设计中心」`
   - `生图 海报 2K 3:4 秋季城市音乐节主视觉，主标题「晚风回响」`
   - `生图 动漫 16:9 银白长发少女剑士站在暮色海滨天台，日系赛璐璐`
3. **可编辑海报（输出可双击改字的单页 `.pptx`）**
   - 在 `生图` 或 `改图` 描述中加入 **`可编辑`** 或 **`能编辑`** 即可：
   - `生图 春季城市艺术展海报，主题「光影漫步」，要求干净高级可编辑`
4. **带参考图生图 / 改图（最多支持 4 张参考图）**
   - **QQ / 支持图文混发的平台**：把原图和 `改图 ...` / `生图 ...` 放进同一条消息一起发送（图片放文字前、中、后任意位置均可；群聊记得 `@机器人`），或直接「回复/引用」已有图片后再发指令。
   - **微信**：先发出图片（或找到聊天里已有的图），再长按/右键「引用」该图片并输入 `改图 ...` / `生图 ...`（群聊引用时记得同时 `@机器人`）。
5. **多页可编辑 PPT（严格口令门禁）**
   - **仅接受 `@机器人 生成PPT <主题与页数>`**（必须 `@` 后带空格再接 `生成PPT`，大小写均可识别，其他写法一律放行当普通聊天）：
   - `@机器人 生成PPT 2026春季新品推介方案 6页`
   - 默认生成**母版共享可编辑多页 `.pptx`**；如希望每页直接封装整张视觉设计图，请在描述中加入 `整图版`。
6. **循环 GIF 动图（双引擎，默认 `gif_admin_only: true`）**
   - 在 `生图` 或 `改图` 描述中加入独立词 `gif`（忽略大小写，不会误伤 `gift`）：
   - `生图 一只蓝发Q版小猫眨眼摇尾巴 gif`
   - `改图 gif 让角色眨眼睛，头顶呆毛摇晃`（带参考图建议用 `gif_provider: codex_subscription`）

<a id="manual-install"></a>

## 手动安装与首次试运行

### 1. 运行前提

- **必选基础**：已正常部署并运行 **AstrBot `>=4.0.0, <5`**（已在 `v4.30.3` 通过全部离线单测与宿主回放验证；Python 版本随所用 AstrBot 要求，如 `v4.30+` 需 `3.12+`）。
- **模型凭证（三选一）**：
  - **路线 A（ChatGPT 订阅 + 便宜大脑 API）**：宿主机安装官方 [OpenAI Codex CLI](https://github.com/openai/codex) 并 `codex login`，再配一个 DeepSeek / Gemini / 百炼 Key（或本地 SIWC 桥接）给大脑做规划和质检。
  - **路线 B（纯 API Key）**：准备 Gemini / DeepSeek / 阿里云百炼 / OpenAI 中任意一组或多组 Key。

### 2. 安装插件与依赖

- **方式 A（面板安装）**：在 AstrBot WebUI **插件管理 → 安装插件** 填入 `https://github.com/ominilin-cmyk/astrbot-image-studio`，等待安装 [`requirements.txt`](requirements.txt)（`aiohttp`、`Pillow`、`python-pptx`）并重载。
- **方式 B（手动克隆）**：克隆至 `data/plugins/astrbot_plugin_image_studio`（目录名与 [`metadata.yaml`](metadata.yaml) 一致），在 AstrBot 的 Python 环境中执行 `pip install -r requirements.txt` 并重载。

### 3. 空白插件首次配置与验收

插件默认以**完全空白**状态发布，不含任何密钥、管理员 ID、白名单或本机路径：

1. 重载后在管理员私聊发送 `生图帮助`（验证加载与事件过滤通畅）。
2. 在面板选好 `vlm_provider` 与 `image_provider` 并填入凭证（官方域名可留空读环境变量；自定义中转网关或本地桥接必须在面板单独填写密钥）。
3. 保持 `owner_only: true`，分别在私聊测试 `生图`、`生图 ... 可编辑` 和 `@机器人 生成PPT ... 4页`，确认满意后再按需放开 `allowed_groups` / `allowed_users`。

<a id="config"></a>

## 配置项总表

全部配置项定义见 [`_conf_schema.json`](_conf_schema.json)，在 AstrBot WebUI 修改后即时生效：

| 配置项 | 默认值 | 说明 |
| --- | --- | --- |
| `enabled` | `true` | 插件总开关 |
| `owner_only` | `true` | 仅管理员可用总开关（推荐验收期开启） |
| `admin_user_ids` | `[]` | 额外管理员账号 ID 列表（豁免白名单、冷却与个人日限额） |
| `allowed_groups` | `[]` | 群白名单（`owner_only` 关闭时生效；`["*"]` 开放全群） |
| `allowed_users` | `[]` | 私聊白名单（`owner_only` 关闭时生效；`["*"]` 开放全私聊） |
| `allowed_platforms` | `[]` | 限定生效平台列表；留空兼容全部 AstrBot 平台 |
| `vlm_provider` / `vlm_api_base` / `vlm_api_key` / `vlm_model` | `gemini_native` / `""` / `""` / `gemini-4-neon` | 大脑端（规划/质检）协议、地址、密钥与模型 |
| `image_provider` / `image_api_base` / `image_api_key` / `image_model` | `gemini_native` / `""` / `""` / `gemini-nano-banana-2.1` | 画师端（生图/改图）协议、地址、密钥与模型 |
| `vlm_thinking_level` / `default_resolution` / `image_quality` | `medium` / `1K` / `auto` | 思考档位、默认分辨率与 OpenAI 质量档位 |
| `codex_path` / `codex_home` | `""` / `""` | 可选：Codex CLI 路径与登录目录（仅 `codex_subscription` 生效） |
| `enable_color_rules` | `true` | 是否启用内置 10 仓 `visual_kb` 色彩与构图增强 |
| `enable_critic` / `max_refinements` | `true` / `1` | 出图后影子分级单次视觉质量回检（仅硬错最多重绘 `1` 次；内容安全前置检查在规划阶段执行） |
| `enable_v0_v1_compare` | `false` | 硬错触发 `v1` 重绘后，是否启用多模态 VLM 对比 `v0` 与 `v1` 硬错数量择优（平局留 `v0`，整图版 PPT 自动关闭） |
| `max_concurrency` | `1` | 最大并发任务数（默认 `1` 专注画当前任务，繁忙时直接拒单不排队） |
| `ack_lines` / `busy_lines` / `cooldown_lines` / `quota_lines` / `help_text` | `[]` / `""` | 可选：自定义随机接单/拒单/冷却/限额话术与帮助文案 |
| `user_cooldown_sec` / `per_user_daily_limit` / `per_group_daily_limit` / `global_daily_limit` | `45` / `5` / `20` / `50` | 冷却时间与三层日预算上限 |
| `shared_state_db` / `jobs_root` / `proxy` | `""` | 可选：共享 SQLite 路径、任务产物目录与代理地址 |

## 安全与隐私边界

- **自定义网关密钥严格隔离**：仅经过严格 `scheme + host + port` 校验的官方 HTTPS 端点允许留空读取各自对应的单一厂商环境变量；填写自定义中转网关或本地桥接地址时，严禁借用环境变量或默认 `.env` 密钥；`image_api_key` 仅在严格同源时允许复用大脑 Key；带凭证 POST 强制 `allow_redirects=False`。
- **Codex CLI 最小权限沙箱**：`codex_subscription` 仅透传最小系统环境变量，强制 `-s read-only`、`--ephemeral`，禁用全部非生图工具。
- **输入清洗、参考图脱敏与报错隐蔽**：剥离提示词注入前缀与 URL；参考图经 Pillow 重编码并剥离 EXIF；配置异常与权限拒绝不暴露本机路径或网关主机名。

## 离线单元测试

```bash
python -m unittest discover -s tests -p "test_*.py" -v
```

## 致谢、上游清单与开源协议

- 完整 10 大上游开源仓库协议声明与归属致谢请见 **[`THIRD_PARTY_NOTICES.md`](THIRD_PARTY_NOTICES.md)**（全部为 `MIT` / `Apache-2.0` / `CC0-1.0` 宽松协议）。
- 本项目基于 **[MIT License](LICENSE)** 开源。
