# AstrBot Image Studio

AstrBot Image Studio is a standalone, pure-Python image creation and editing plugin for [AstrBot](https://github.com/AstrBotDevs/AstrBot). Instead of sending raw user prompts straight to an image model, it runs a deterministic workflow: single-template visual planning, structured specification generation, image rendering, automated quality inspection, and at most one targeted edit-to-fix pass that keeps whichever version scores higher.

The planning/inspection brain and the image renderer are fully decoupled and can be mixed across providers: Google Gemini (`gemini_native`), OpenAI-compatible vision endpoints including GPT, DeepSeek multimodal (`deepseek-flash`), and Alibaba Cloud DashScope Qwen-VL (`openai_compat`), ChatGPT Sign-in-with-ChatGPT (SIWC) Responses bridges (`openai_responses`), OpenAI Image API including GPT Image 2.5 (`openai_images`), Alibaba DashScope Qwen-Image (`dashscope_qwen`), and ChatGPT subscription image generation via the official local Codex CLI (`codex_subscription`). It requires no local GPU, no Docker, and no ComfyUI, and ships with SQLite concurrency leases, cooldowns, daily budgets, circuit-breaker protection, and separate group/private allowlists.

**当前版本 1.2.0** · **中文译名：AstrBot 精画工坊** · [开源协议 MIT](LICENSE) · [多厂商混搭配置](#providers) · [手动安装](#manual-install) · [致谢与设计参考](#acknowledgements)

<a id="install-with-ai"></a>

## Install with AI · 用 AI 安装

Give either prompt to an AI assistant that can run commands on your computer.

把下面任意一段复制给能在你电脑上执行命令的 AI 助手。[手动安装](#manual-install) · [多厂商配置](#providers)

**English**

```text
Help me install AstrBot Image Studio on this computer: https://github.com/ominilin-cmyk/astrbot-image-studio
Read the README first, locate my existing AstrBot plugin directory and Python environment,
and install this plugin into the AstrBot plugins folder without modifying any other plugins or persona configs.
Install the packages in requirements.txt into AstrBot's Python environment.
Keep owner_only enabled by default and leave all API keys, group allowlists, and private-chat allowlists blank
unless I provide them locally. Run the plugin's offline unit tests to verify everything loads cleanly,
then guide me through configuring my preferred VLM and image provider (Gemini, OpenAI, DeepSeek, DashScope Qwen,
or a local ChatGPT subscription Responses bridge) in AstrBot WebUI and testing with "精画帮助" in an admin private chat.
Never print or upload my API keys.
```

**中文**

```text
请帮我在这台电脑上安装 AstrBot Image Studio（精画工坊）：https://github.com/ominilin-cmyk/astrbot-image-studio
请先读 README，定位我本机已有的 AstrBot 插件目录和运行所用的 Python 环境，
把该插件安装到 AstrBot 插件目录，并把 requirements.txt 中的依赖装到对应 Python 环境中。
安装过程不要改动我现有的其他插件、人格或聊天配置；默认保持 owner_only 开启，不要擅自填写密钥、群白名单或私聊白名单。
安装后请运行插件自带的离线单元测试确认加载与逻辑通过，再引导我在 AstrBot 管理面板配置自己想用的大脑与画师厂商
（支持 Gemini、OpenAI、DeepSeek、阿里云百炼 Qwen 或本地 ChatGPT 订阅 Responses 桥接），
并在管理员私聊里用「精画帮助」完成首次试运行。全程不要输出或上传我的 API 密钥。
```

## 它解决什么问题，平时怎么干活

直接把口语描述发给生图模型，常会遇到中文海报缺笔画错字、每次构图画风飘忽、带参考图换场景时人物换脸等问题。

**精画工坊**把一次生图拆成稳定可控的纯 Python 流程，直接运行在 AstrBot 进程里：

1. **轻量化部署，零本地显卡与零 Docker**：平时只需 AstrBot 正常在线即可，不依赖本机显卡、不装 Docker、不装 ComfyUI；走各厂商 API 时全程同进程纯 Python 执行（仅显式选择 `codex_subscription` 订阅生图模式时，才在只读受限沙箱中调用本机官方 Codex CLI）。
2. **发消息后谁在干活（大脑 + 画师解耦）**：
   - **大脑端（规划与质检）**：用多模态视觉模型完成场景分类、提取参考图人物不可变特征、按命中的**单一视觉模板**生成结构化规划 `spec.json`，并在出图后做盲转写 OCR、特征表逐项核验和内容安全复核。
   - **画师端（生图与精改）**：用图像模型绘制初图 `v0`；如果大脑质检发现硬伤（如写错标题字或底图混入多余文字），自动发起**最多 1 轮定点改图**生成 `v1`，并在 `v0` 与 `v1` 之间按客观得分择优返回，避免越改越差，也防止无限重试耗费余额。
   - **自由混搭**：大脑端与画师端完全独立，既可以全套用同一家服务商，也可以跨厂商混搭（例如用 DeepSeek 或 ChatGPT 订阅桥承担规划与质检，用 Gemini / GPT Image 2.5 / 阿里百炼 Qwen-Image 负责出图）。
3. **零侵入现有机器人**：仅拦截 `精画`、`精改`、`精画帮助` 三个指令，不干扰普通聊天、人格对话或其他生图插件。

<a id="providers"></a>

## 多厂商接口与自由混搭

### 支持的大脑端协议（`vlm_provider`）

| 协议值 | 适用厂商 / 网关 | 说明与推荐模型 |
| --- | --- | --- |
| `gemini_native` | Google Gemini 官方原生 API | 默认 `gemini-4-neon`，原生支持思考档位与截断自动重试 |
| `openai_compat` | OpenAI / DeepSeek / 阿里云百炼 / 中转站 / 本地 Ollama | 标准 `/v1/chat/completions` 视觉协议；兼容 `gpt-4o`/`gpt-5`、DeepSeek 多模态 `deepseek-flash`（原生支持看图）、百炼 `qwen3-vl-plus` 等 |
| `openai_responses` | OpenAI Responses API / 本地 ChatGPT SIWC 订阅桥接 | 走 `/v1/responses`（`input_text` + `input_image`、`store=false`），可直接消耗已合法授权的 ChatGPT 订阅额度承担全部规划与质检 |

### 支持的画师端协议（`image_provider`）

| 协议值 | 适用厂商 / 模型 | 说明 |
| --- | --- | --- |
| `gemini_native` | Google Gemini 生图模型 | 如 `gemini-nano-banana-2.1`，原生支持文生图与多图参考精改 |
| `openai_images` | OpenAI Image API 及兼容中转站 | 走 `/v1/images/generations` 与 `/v1/images/edits`，支持 `gpt-image-2.5-sunburst`、`gpt-image-2.5-flare`、`gpt-image-2.6-*`、`gpt-image-2` 等 |
| `dashscope_qwen` | 阿里云百炼通义千问原生生图 | 走 `/api/v1/services/aigc/multimodal-generation/generation`，支持 `qwen-image-3.0-pro`、`qwen-image-2.0-pro`、`qwen-image-edit-plus` 等，兼容 `sk-` 与业务空间 `sk-ws-` 密钥，同时支持文生图与 Base64 参考图改图 |
| `codex_subscription` | ChatGPT 订阅额度生图（官方 Codex CLI） | 无需任何 API Key：调用本机已登录 ChatGPT 订阅的官方 `codex` CLI（强制只读沙箱 `-s read-only`、禁用 shell/浏览器/插件等全部非生图工具，仅开启 `--enable image_generation`），直接消耗 ChatGPT 订阅额度完成约 1K 文生图与最多 4 张参考图精改 |
| `openai_responses_image` | 支持 `image_generation` 工具的 Responses 端点 | 走 `/v1/responses` 调用 `image_generation` 工具 |

> **如何用 ChatGPT 订阅额度跑完整条链路**：
> - **生图/改图（画师端）**：宿主机安装官方 OpenAI Codex CLI 并完成 `codex login`（ChatGPT 订阅登录），将 `image_provider` 设为 `codex_subscription`、`image_model` 设为 `gpt-6.2-sol`（或 `gpt-6.2-astra`），即可免 API Key 消耗订阅额度生图。
> - **规划/质检（大脑端）**：如果宿主机同时运行了合法的 Sign in with ChatGPT（SIWC）本地 Responses 桥接，可将 `vlm_provider` 设为 `openai_responses`，从而实现**规划 + 生图 + 视觉质检 100% 走 ChatGPT 订阅额度**；也可混搭 Gemini / DeepSeek / 百炼 Qwen-VL 做大脑。
> - 若误将不支持生图工具的 SIWC HTTP 桥接填到 `openai_responses_image`，插件会直接给出友好指引、自动退还配额且不触发故障熔断。

### 常见搭配速查

| 搭配方式 | `vlm_provider` / `vlm_api_base` / `vlm_model` | `image_provider` / `image_api_base` / `image_model` |
| --- | --- | --- |
| **全套 Gemini** | `gemini_native` / 留空 / `gemini-4-neon` | `gemini_native` / 留空 / `gemini-nano-banana-2.1` |
| **全套阿里云百炼** | `openai_compat` / `https://dashscope.aliyuncs.com/compatible-mode/v1` / `qwen3-vl-plus` | `dashscope_qwen` / `https://dashscope.aliyuncs.com` / `qwen-image-2.0-pro`（或 `qwen-image-3.0-pro`；留空 `image_api_key` 自动复用大脑 Key） |
| **DeepSeek 看图 + 百炼出图** | `openai_compat` / `https://api.deepseek.com/v1` / `deepseek-flash` | `dashscope_qwen` / `https://dashscope.aliyuncs.com` / `qwen-image-2.0-pro` |
| **全套 OpenAI API** | `openai_compat` / `https://api.openai.com/v1` / `gpt-4o` | `openai_images` / `https://api.openai.com/v1` / `gpt-image-2.5-sunburst`（或 `gpt-image-2.5-flare`；留空 `image_api_key` 自动复用） |
| **全套 ChatGPT 订阅额度（零 API Key 费）** | `openai_responses` / `http://127.0.0.1:<PORT>/v1` / `gpt-6.2-astra` | `codex_subscription` / 留空 / `gpt-6.2-sol`（调用本机已登录的官方 Codex CLI） |

## 三条视觉轨道

插件内置 8 套通用视觉模板（[`templates.yaml`](templates.yaml)），每次任务只按分类注入 1 套，避免规范互相冲突：

| 轨道 | 适用场景 | 质检与成品方式 |
| --- | --- | --- |
| **海报原生出字** | 活动主视觉、杂志封面、社群招新、知识信息图 | 先对成图做“不告知预期文案的盲转写”，再用 Python 忽略标点逐字比对锁定标题；错字或漏字时定点精改 1 轮。 |
| **海报图文分离** | 对文字零容错、需要精确排版的通知、展览或商业海报 | 先生成彻底无文字且顶部留白干净的纯视觉底图并验图，再用本机 Edge / Chrome / Chromium 无头渲染 HTML5/CSS3 叠字（无浏览器时自动降级为 Pillow 排版）。 |
| **二次元与角色插画** | 角色立绘、Q 版头像、电影感场景插画、参考图换场景 | 附带参考图时先提取发色、发型、瞳色、服饰等不可变特征表锁进提示词；成图后逐项做布尔质检（拿不准判通过，只拦明显硬伤）。 |

## 权限控制：群白名单与私聊白名单

插件提供四层权限与防刷保护，默认以最保守模式启动：

1. **`owner_only`（默认 `true`）**：总开关。开启时无论群聊还是私聊，**仅管理员可用**。
2. **`admin_user_ids`**：除 AstrBot 全局管理员外，额外补充的管理员账号 ID（豁免白名单、冷却与单人日限额）。
3. **`allowed_groups`（群白名单）**：关闭 `owner_only` 后生效。**留空默认禁止所有群**；填入具体群 ID 仅对指定群开放；填入 `["*"]` 表示开放所有群。
4. **`allowed_users`（私聊白名单）**：关闭 `owner_only` 后生效。**留空默认禁止普通用户私聊**（避免只开放某个群时被陌生人私聊刷额度）；填入具体用户 ID 精准放行，或填入 `["*"]` 表示开放所有私聊。

## 指令与用法

在私聊中直接发送指令；在群聊中需 `@机器人` 或满足 AstrBot 唤醒条件后再发送：

- **查看帮助（无需配置任何密钥即可测试）**
  - `精画帮助`
- **通用精画（自动识别海报或二次元）**
  - `精画 社区读书会招新海报，主标题「周末共读夜」，副标题「周六晚七点・城市书房」`
  - `精画 银白长发少女剑士站在夕阳海滨天台，精致日系动漫赛璐璐`
- **带前缀修饰（可自由组合场景、分辨率 `1K`/`2K`、画幅 `1:1`/`3:4`/`4:3`/`9:16`/`16:9`）**
  - `精画 海报 2K 3:4 秋季城市音乐节主视觉，主标题「晚风回响」`
  - `精画 图文分离 春季建筑艺术展海报，主标题「光影建筑艺术季」，副标题「现代空间与自然光的城市对话」`
  - `精画 动漫 16:9 雨夜霓虹街道上的赛博旅行者`
- **带参考图创作或定点精改**
  - 将原图与 `精画 ...` 或 `精改 把背景换成雪夜，人物发色和服饰不变` 一起发送，或引用原图后回复指令。

<a id="manual-install"></a>

## 手动安装与首次试运行

### 1. 运行前提

- 已正常部署并运行 **AstrBot**（Python 3.10+）
- 准备好至少一组可用的模型 API Key（Gemini / OpenAI / DeepSeek / 阿里云百炼任选或混搭；未填写时插件仍可空白加载并响应 `精画帮助`）
- 可选：若希望「图文分离」模式呈现毛玻璃/渐变精细排版，建议宿主机装有 Edge、Chrome 或 Chromium 及中文字体（思源黑体/宋体、微软雅黑、Noto Sans CJK）；未安装时自动降级 Pillow 排版

### 2. 安装方式

**方式 A：通过 AstrBot 管理面板安装（推荐）**

1. 打开 AstrBot WebUI，进入 **插件管理 → 安装插件**。
2. 填入本仓库地址 `https://github.com/ominilin-cmyk/astrbot-image-studio`。
3. 等待 AstrBot 自动安装 [`requirements.txt`](requirements.txt) 中的依赖（`aiohttp`、`Pillow`、`PyYAML`）并重载插件。

**方式 B：手动下载到插件目录**

1. 将仓库克隆或解压到 AstrBot 插件目录，文件夹名称与 [`metadata.yaml`](metadata.yaml) 中的 `name` 保持一致（`data/plugins/astrbot_plugin_image_studio`）。
2. 在 AstrBot 使用的 Python 环境中安装依赖：

```bash
pip install -r requirements.txt
```

3. 在 AstrBot 管理面板重载插件。

### 3. 空白插件配置与验收步骤

插件默认以**完全空白**状态启动，不包含任何预置密钥、管理员 ID、群白名单、私聊白名单或本机路径。

1. 重载后，先在管理员私聊发送 `精画帮助`。收到使用说明即证明加载与事件路由通畅。
2. 打开 AstrBot 管理面板 → 插件配置，按 [多厂商混搭配置](#providers) 选好 `vlm_provider` 与 `image_provider` 并填入 Key（或在宿主机设置对应环境变量 `GEMINI_API_KEY` / `OPENAI_API_KEY` / `DEEPSEEK_API_KEY` / `DASHSCOPE_API_KEY`）。
3. 保持 `owner_only: true`，在管理员私聊发送 `精画 社区读书会招新海报，主标题「周末共读夜」` 完成首次全链路验收。
4. 确认满意后，如要开放给群友或特定好友，关闭 `owner_only`，并分别按需填写 `allowed_groups` 与 `allowed_users`。

<a id="config"></a>

## 配置项总表

所有配置项定义见 [`_conf_schema.json`](_conf_schema.json)，在 AstrBot WebUI 修改后即时生效：

| 配置项 | 默认值 | 说明 |
| --- | --- | --- |
| `enabled` | `true` | 插件总开关 |
| `owner_only` | `true` | 仅管理员可用总开关 |
| `admin_user_ids` | `[]` | 额外管理员账号 ID 列表 |
| `allowed_groups` | `[]` | 群白名单（`owner_only` 关闭时生效，填 `["*"]` 开放全群） |
| `allowed_users` | `[]` | 私聊白名单（`owner_only` 关闭时生效，留空仅管理员可私聊，填 `["*"]` 开放全私聊） |
| `allowed_platforms` | `[]` | 限定生效平台列表；留空兼容所有 AstrBot 平台 |
| `vlm_provider` | `gemini_native` | 大脑端协议：`gemini_native` / `openai_compat` / `openai_responses` |
| `vlm_api_base` | `""` | 大脑端 API 地址（留空按协议填默认官方地址） |
| `vlm_api_key` | `""` | 大脑端 API Key（留空自动查环境变量或 `vlm_env_file_path`） |
| `vlm_env_file_path` | `""` | 可选：大脑端密钥文件路径（支持 `.env` 或 JSON 配置中的 `api_key`） |
| `vlm_model` | `gemini-4-neon` | 分类、规划与质检模型 ID |
| `vlm_thinking_level` | `medium` | 思考档位：`none` / `low` / `medium` / `high` |
| `image_provider` | `gemini_native` | 画师端协议：`gemini_native` / `openai_images` / `dashscope_qwen` / `codex_subscription` / `openai_responses_image` |
| `image_api_base` | `""` | 画师端 API 地址（留空按协议填默认官方地址；`codex_subscription` 无需填写） |
| `image_api_key` | `""` | 画师端 API Key（同厂商/同域名时留空自动复用大脑 Key；`codex_subscription` 无需填写） |
| `image_env_file_path` | `""` | 可选：画师端密钥文件路径 |
| `image_model` | `gemini-nano-banana-2.1` | 生图与改图模型 ID（`codex_subscription` 模式如 `gpt-6.2-sol` / `gpt-6.2-astra`） |
| `codex_path` | `""` | 可选：官方 Codex CLI 路径（仅 `codex_subscription` 模式生效，留空自动查找） |
| `codex_home` | `""` | 可选：Codex 登录目录 `CODEX_HOME`（仅 `codex_subscription` 模式生效，留空默认 `~/.codex`） |
| `image_quality` | `auto` | OpenAI 生图质量档位：`auto` / `low` / `medium` / `high` / `xhigh` / `max` |
| `api_key` / `api_base` / `env_file_path` | `""` / 官方地址 / `""` | 全套 Gemini 时的便捷共用配置项 |
| `default_resolution` | `1K` | 默认输出分辨率：`1K` 或 `2K` |
| `enable_critic` | `true` | 是否启用出图后盲转写/特征质检与内容安全复核 |
| `max_refinements` | `1` | 质检未通过时最多定点改图轮数（建议保持 `1`） |
| `max_concurrency` | `2` | 最大并发任务数 |
| `user_cooldown_sec` | `45` | 普通成员冷却秒数（管理员豁免） |
| `per_user_daily_limit` | `5` | 普通成员每人每日限额（管理员豁免） |
| `per_group_daily_limit` | `20` | 单个群聊每日总限额 |
| `global_daily_limit` | `50` | 全局每日总预算上限 |
| `shared_state_db` | `""` | SQLite 状态库路径（留空使用插件数据目录；多实例共用同一路径可共享并发锁与预算） |
| `jobs_root` | `""` | 任务中间产物（`spec.json`、`v0`/`v1`、`report.json`）保存目录 |
| `proxy` | `""` | 可选 HTTP 代理地址（本地 `127.0.0.1` 地址自动直连不走代理） |

## 多平台兼容与交付策略

- **微信（`wechat_native`）**：直接发送本地无损原图，不附加多余提及；群聊自动识别真实提及与唤醒。
- **QQ 官方端（`qq_official`）**：优先发送原图，仅当单图超过 9.5 MB 时自动做高质量保真压缩，避免触碰平台上限。
- **其他 AstrBot 平台（如 OneBot / `aiocqhttp` 等）**：私聊直达、群聊需唤醒后触发，直接发送本地成图。

## 自定义视觉模板与离线测试

- **定制视觉风格**：直接编辑 [`templates.yaml`](templates.yaml) 中的配色、构图规则、关键词与避坑项即可，无需改动 Python 代码。
- **运行离线单元测试（零 API 消耗、零群发）**：

```bash
python -m unittest discover -s tests -p "test_*.py" -v
```

- **离线基线对比评估（需自行配置 API Key 环境变量）**：

```bash
python cli_eval.py --out ./eval_output --resolution 1K
```

## 安全与隐私边界

- **输入与参考图清洗**：自动剥离用户输入中的提示词注入前缀、代码块与链接；所有入站参考图均通过 Pillow 重新编码并剥离 EXIF 元数据。
- **内容安全复核**：质检阶段自带硬性内容安全拦截，未通过的成图不会发出。
- **自定义网关密钥隔离（防误发第三方）**：只有经过严格主机名校验的官方 HTTPS 端点（`generativelanguage.googleapis.com`、`api.openai.com`、`api.deepseek.com`、`dashscope*.aliyuncs.com` 及阿里云百炼官方业务空间域名）才允许留空自动读取各自单一厂商环境变量；填写任何自定义中转网关或反向代理时，插件强制要求单独填写该网关的 `vlm_api_key` / `image_api_key`（或专属密钥文件），严禁借用宿主机已有厂商环境变量或跨主机复用密钥，且所有携带凭证的 POST 请求均禁用 HTTP 3xx 自动重定向。
- **密钥与余额保护**：所有错误日志自动脱敏屏蔽 API Key；缺失密钥或网关不支持某工具时自动退还配额且不触发熔断；上游连续故障达到阈值自动进入保护冷却。

<a id="acknowledgements"></a>

## 致谢与设计参考

本仓库的所有 Python 源码及 [`templates.yaml`](templates.yaml) 中的中文模板规则均为独立原创编写，未直接复制或搬运第三方仓库源码。在架构设计与视觉规范梳理过程中参考了以下公开生态与设计思路，特此致谢：

- **[AstrBot](https://github.com/AstrBotDevs/AstrBot)**：提供了插件框架、跨平台消息事件模型与插件配置体系（本插件运行依赖 AstrBot 宿主环境）。
- **[JimLiu/baoyu-skills](https://github.com/JimLiu/baoyu-skills)**：参考了其海报版式层级、信息图 Bento 模块化布局与配色留白克制等静态视觉规范思路。
- **社区图像风格模板实践（如 `awesome-gpt-image-2` 风格分类与分块提示词思路）**：参考了按场景大类匹配单一模板、明确主体/构图/文字锁定/禁用项的结构化提示词组织方式。
- **多模态工程社区实践**：参考了「规划 → 生成 → 盲转写/特征质检 → 有限轮定向修正择优（Generate-Critique-Edit）」与「纯视觉底图 + 无头浏览器 HTML/CSS 排版」等公开工作流模式。
- **开源基础库**：运行时依赖 [`aiohttp`](https://github.com/aio-libs/aiohttp)、[`Pillow`](https://github.com/python-pillow/Pillow) 与 [`PyYAML`](https://github.com/yaml/pyyaml)。

## 开源协议

本项目基于 [MIT License](LICENSE) 开源。
