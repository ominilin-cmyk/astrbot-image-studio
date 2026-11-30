# AstrBot Image Studio

AstrBot Image Studio is a standalone, pure-Python image creation and editing plugin for [AstrBot](https://github.com/AstrBotDevs/AstrBot). Instead of sending raw user prompts straight to an image model, it runs a deterministic multi-stage workflow: single-template visual planning, structured specification generation, image rendering, automated quality inspection (blind OCR or visual trait checks + content safety review), and at most one targeted edit-to-fix pass that keeps whichever version scores higher.

Its planning/inspection brain (`vlm_provider`) and image artist (`image_provider`) are fully decoupled and can be mixed freely across providers: Google Gemini (`gemini_native`), OpenAI-compatible vision endpoints including GPT, DeepSeek multimodal (`deepseek-flash`), and Alibaba Cloud DashScope Qwen-VL (`openai_compat`), OpenAI Responses / local Sign-in-with-ChatGPT (SIWC) bridges (`openai_responses`), OpenAI Image API including GPT Image 2.5 (`openai_images`), Alibaba DashScope Qwen-Image (`dashscope_qwen`), and native ChatGPT subscription image generation via the official local Codex CLI (`codex_subscription`). It requires no local GPU, no Docker, and no ComfyUI, and ships with SQLite concurrency leases, cooldowns, three-tier daily budgets, circuit-breaker protection, separate group/private allowlists, and strict custom-gateway credential isolation (forbidding environment-variable fallback or 3xx redirects on custom API gateways).

**当前版本 1.2.0** · **中文译名：AstrBot 精画工坊** · [开源协议 MIT](LICENSE) · [多厂商混搭配置](#providers) · [手动安装与环境前提](#manual-install) · [安全与密钥隔离](#security) · [致谢与设计参考](#acknowledgements)

<a id="install-with-ai"></a>

## Install with AI · 用 AI 安装

Give either prompt to an AI assistant that can run commands on your computer.

把下面任意一段复制给能在你电脑上执行命令的 AI 助手。[手动安装](#manual-install) · [多厂商配置](#providers) · [配置项总表](#config)

**English**

```text
Help me install AstrBot Image Studio on this computer: https://github.com/ominilin-cmyk/astrbot-image-studio
Read the README first, locate my existing AstrBot plugin directory and Python environment,
and install this plugin into the AstrBot plugins folder without modifying any other plugins or persona configs.
Install the packages in requirements.txt into AstrBot's Python environment.
Keep owner_only enabled by default and leave all API keys, group allowlists, and private-chat allowlists blank
unless I provide them locally. Run the plugin's offline unit tests to verify everything loads cleanly.
Then guide me through choosing my VLM brain and image artist setup in AstrBot WebUI:
- API key routes: Gemini, OpenAI (GPT / GPT Image 2.5), DeepSeek (deepseek-flash), Alibaba DashScope (Qwen-VL / Qwen-Image), or a custom relay;
- ChatGPT subscription routes: local official Codex CLI (codex_subscription) for image generation, optionally paired with a local SIWC Responses bridge (openai_responses) for planning/inspection.
Important security rule: if I configure any custom API relay/gateway or local bridge URL, remind me to enter a dedicated key for that endpoint in vlm_api_key / image_api_key (the plugin intentionally refuses to fall back to host vendor environment variables on non-official endpoints).
Finally, verify startup by having me send "精画帮助" in an admin private chat. Never print or upload my API keys.
```

**中文**

```text
请帮我在这台电脑上安装 AstrBot Image Studio（精画工坊）：https://github.com/ominilin-cmyk/astrbot-image-studio
请先读 README，定位我本机已有的 AstrBot 插件目录和运行所用的 Python 环境，
把该插件安装到 AstrBot 插件目录，并把 requirements.txt 中的依赖装到对应 Python 环境中。
安装过程不要改动我现有的其他插件、人格或聊天配置；默认保持 owner_only 开启，不要擅自填写密钥、群白名单或私聊白名单。
安装后请运行插件自带的离线单元测试确认加载与逻辑全部通过。
然后引导我在 AstrBot 管理面板配置自己想用的大脑端与画师端方案：
- API 路线：Gemini、OpenAI（GPT / GPT Image 2.5）、DeepSeek（deepseek-flash 看图）、阿里云百炼（Qwen-VL / Qwen-Image）或兼容中转站；
- ChatGPT 订阅路线：用本机已登录的官方 Codex CLI（codex_subscription）消耗订阅额度生图，可选搭配本地 SIWC Responses 桥接（openai_responses）承担规划与质检。
安全提醒：如果我填写了任何第三方中转网关或本地桥接地址，请提醒我在 vlm_api_key / image_api_key 里单独填写该网关自己的密钥（本插件对非官方域名默认禁止借用系统环境变量）。
最后指导我在管理员私聊里发送「精画帮助」完成首次试运行。全程不要输出或上传我的 API 密钥。
```

## 它解决什么问题，平时怎么干活

直接把口语需求扔给生图模型，经常会出现三个痛点：中文海报缺笔画错字、每次构图画风随机乱飘、带参考图换场景时人物换脸或变装。

**精画工坊**把一次出图变成一条稳定、可控、零本地显卡门槛的纯 Python 流程，直接跑在 AstrBot 进程里：

1. **安装期与平时运行期边界清晰**：
   - **只走各家官方/中转 API 时**：装好本插件和 3 个 Python 基础库（`aiohttp`、`Pillow`、`PyYAML`）即可。平时**只需要 AstrBot 在线**，不需要显卡、不需要 Docker、不需要 ComfyUI，也不需要额外常驻桌面软件。
   - **想用 ChatGPT 订阅额度免 API 费生图时**：仅需在宿主机安装官方 OpenAI Codex CLI 并登录一次（`codex login`）；发消息触发 `codex_subscription` 时，插件会按需临时拉起一个只读受限的 `codex` 子进程完成画图并立刻退出，无需一直开着终端窗口。
2. **发一条消息后，实际是谁在干活（大脑 + 画师解耦）**：
   - **输入清洗与参考图预处理**：自动剥离用户输入里的提示词注入前缀、链接和代码块；附带参考图时先用 Pillow 重编码并剥离 EXIF 隐私元数据。
   - **大脑端（规划与质检）**：先识别场景大类（海报原生出字 / 海报图文分离 / 二次元角色插画），按分类**只注入 1 套最匹配的视觉模板**（避免多套规范打架），有参考图时先抽出人物不可变特征表，输出结构化设计稿 `spec.json`；成图后并行做盲转写 OCR 校对（不提前告诉模型预期标题，避免“顺着瞎说通过”）或特征逐项核验，以及内容安全拦截。
   - **画师端（出图与有限轮精改）**：按规划生成初图 `v0`；如果质检发现明显硬伤（如标题错字、图文分离底图混入乱码字、人物发色服饰走样），自动发起**最多 1 轮定点改图**生成 `v1`，并在 `v0` 与 `v1` 之间按客观得分择优返回——既避免越改越差，也防止无限重试烧干余额。
   - **跨厂商自由混搭**：大脑端与画师端完全独立，既可以全家桶用同一家，也可以按性价比自由拼装（比如 DeepSeek 看图做大脑 + 阿里云百炼出图，或者 Gemini 做大脑 + ChatGPT 订阅额度出图）。
3. **零侵入现有机器人**：仅监听 `精画`、`精改`、`精画帮助` 三个指令，不修改既有聊天插件、人格设定或其他快通道生图插件。

## 核心功能与三条视觉轨道

插件内置 8 套通用视觉模板（见 [`templates.yaml`](templates.yaml)，5 套海报/信息图 + 3 套二次元插画），每次任务仅命中 1 套：

| 轨道 | 适用场景 | 质检与成品交付方式 |
| --- | --- | --- |
| **海报原生出字** | 活动主视觉、杂志封面、社群/社团招新、Bento 知识信息图 | 对成图做“不告知预期文案的盲转写 OCR”，再用 Python 忽略中英文标点逐字比对锁定标题；发现漏字/错字时定点精改 1 轮并择优返回。 |
| **海报图文分离** | 对文字零容错、需要精确排版的通知、展览或商业海报 | 先生成彻底无文字且顶部留白干净的纯视觉底图并验图，再用本机 Edge / Chrome / Chromium 无头渲染 HTML5/CSS3 精准叠字（无浏览器时自动降级 Pillow 本地排版）。 |
| **二次元与角色插画** | 角色立绘、Q 版头像、电影感叙事/动作场景、带参考图换场景 | 带参考图时先提取发色、发型、瞳色、服饰等不可变特征表锁进规划；成图后逐项做布尔质检（拿不准判通过，只拦明显硬伤）。 |

除此之外，插件内置完整的生产防线：
- **并发与防刷**：SQLite 并发租约锁、单用户冷却秒数、单人日限额 / 单群日限额 / 全局日预算三层限流（管理员豁免冷却与单人日限额）。
- **容错与保余额**：连续上游故障自动触发短期熔断保护；缺失 Key、自定义网关未配密钥、或网关不支持工具时**自动退还配额且不触发熔断**。
- **全过程留档**：每次任务的 `spec.json`、初图 `v0`、精改图 `v1` 与评分报告 `report.json` 均按任务隔离落盘，方便离线复盘。

<a id="providers"></a>

## 多厂商接口与自由混搭

### 1. 大脑端协议（`vlm_provider`：分类 / 特征提取 / 规划 / 盲转写 / 质检）

| 协议值 | 适用厂商 / 网关 | 说明与常见模型 |
| --- | --- | --- |
| `gemini_native` | Google Gemini 官方原生 API | 默认 `gemini-4-neon`，支持 `none`/`low`/`medium`/`high` 思考档位，内置 `MAX_TOKENS` 截断自动放宽重试 |
| `openai_compat` | OpenAI / DeepSeek / 阿里云百炼 / 兼容中转站 / 本地 Ollama | 标准 `/v1/chat/completions` 多模态视觉接口；实测支持 OpenAI `gpt-4o`/`gpt-5`、DeepSeek 多模态 `deepseek-flash`（原生看图）、阿里云百炼 `qwen3-vl-plus` 等 |
| `openai_responses` | OpenAI Responses API / 本地 ChatGPT SIWC 订阅桥接 | 走 `/v1/responses`（`input_text` + `input_image`，`store=false`），可接入已合法授权的本地 ChatGPT 订阅桥接承担全部规划与质检 |

### 2. 画师端协议（`image_provider`：文生图 / 带参考图精改）

| 协议值 | 适用厂商 / 模型 | 说明 |
| --- | --- | --- |
| `gemini_native` | Google Gemini 生图模型 | 默认 `gemini-nano-banana-2.1`，原生支持文生图与多图参考精改 |
| `openai_images` | OpenAI Image API 及兼容中转站 | 走 `/v1/images/generations` 与 `/v1/images/edits`，支持 `gpt-image-2.5-sunburst`、`gpt-image-2.5-flare`、`gpt-image-2.6-*`、`gpt-image-2` 等 |
| `dashscope_qwen` | 阿里云百炼通义千问原生生图 | 走 `/api/v1/services/aigc/multimodal-generation/generation`，支持 `qwen-image-2.0-pro`、`qwen-image-3.0-pro`、`qwen-image-edit-plus` 等，兼容标准 `sk-` 与业务空间 `sk-ws-` 密钥，支持文生图与 Base64 参考图改图 |
| `codex_subscription` | ChatGPT 订阅额度生图（官方 Codex CLI） | **免 API Key**：调用本机已通过 `codex login` 登录 ChatGPT 订阅的官方 Codex CLI（强制只读沙箱 `-s read-only`、禁用 shell/浏览器/插件等全部非生图工具，仅开启 `--enable image_generation`），直接消耗订阅额度完成约 1K 文生图与最多 4 张参考图精改 |
| `openai_responses_image` | 支持 `image_generation` 工具的 Responses 端点 | 走 `/v1/responses` 调用 `image_generation` 工具 |

> **如何用 ChatGPT 订阅额度跑完整条链路（白话版）**
> - **画师端（生图/改图）**：宿主机安装官方 [OpenAI Codex CLI](https://github.com/openai/codex) 并执行一次 `codex login` 登录你的 ChatGPT 订阅账号；在插件配置中将 `image_provider` 设为 `codex_subscription`、`image_model` 设为 `gpt-6.2-sol`（或 `gpt-6.2-astra`），**无需填写任何 `image_api_key` 或 `image_api_base`**。
> - **大脑端（规划/质检）**：
>   - 想 **100% 走订阅额度**：如果你本机同时运行了合法的 Sign in with ChatGPT（SIWC）本地 Responses 桥接，可将 `vlm_provider` 设为 `openai_responses`、`vlm_api_base` 填本地桥接地址（如 `http://127.0.0.1:<PORT>/v1`），并在 **`vlm_api_key` 中填入该本地桥接要求的访问令牌**（因为 `127.0.0.1` 属于非官方自定义端点，插件禁止留空读取系统环境变量）。
>   - 想省事不搭本地桥接：完全可以用 Gemini / DeepSeek / 阿里云百炼低成本视觉模型做大脑，画师端单独选 `codex_subscription` 消耗订阅额度出图。
> - 如果误把不支持生图工具的 SIWC HTTP 桥接填到 `openai_responses_image`，插件会直接给出清晰提示、退还配额且不触发熔断。

### 3. 常见搭配速查

| 搭配方式 | 大脑端（`vlm_provider` / `vlm_api_base` / `vlm_model`） | 画师端（`image_provider` / `image_api_base` / `image_model`） | 密钥填写要点 |
| --- | --- | --- | --- |
| **全套 Gemini 官方** | `gemini_native` / 留空 / `gemini-4-neon` | `gemini_native` / 留空 / `gemini-nano-banana-2.1` | 填 `api_key` 或设置环境变量 `GEMINI_API_KEY` |
| **全套阿里云百炼官方** | `openai_compat` / `https://dashscope.aliyuncs.com/compatible-mode/v1` / `qwen3-vl-plus` | `dashscope_qwen` / `https://dashscope.aliyuncs.com` / `qwen-image-2.0-pro`（或 `3.0-pro`） | 两端严格同源（同为 `https://dashscope.aliyuncs.com`），填 `vlm_api_key` 或 `DASHSCOPE_API_KEY` 即可自动复用 |
| **DeepSeek 看图 + 百炼出图** | `openai_compat` / `https://api.deepseek.com/v1` / `deepseek-flash` | `dashscope_qwen` / `https://dashscope.aliyuncs.com` / `qwen-image-2.0-pro` | 跨厂商不同域，分别填写 `vlm_api_key` 与 `image_api_key`（或分别配 `DEEPSEEK_API_KEY` 与 `DASHSCOPE_API_KEY`） |
| **全套 OpenAI 官方 API** | `openai_compat` / `https://api.openai.com/v1` / `gpt-4o` | `openai_images` / `https://api.openai.com/v1` / `gpt-image-2.5-sunburst`（或 `2.5-flare`） | 两端严格同源，填 `vlm_api_key` 或 `OPENAI_API_KEY` 即可自动复用 |
| **全套 ChatGPT 订阅额度** | `openai_responses` / `http://127.0.0.1:<PORT>/v1` / `gpt-6.2-astra` | `codex_subscription` / 留空 / `gpt-6.2-sol` | 大脑端填本地桥接令牌到 `vlm_api_key`；画师端免 Key，依赖本机已 `codex login` 的官方 Codex CLI |
| **第三方中转站 / 自建网关** | `openai_compat` / `https://your-relay.example/v1` / 对应模型 | `openai_images` / `https://your-relay.example/v1` / 对应模型 | **必须**在 `vlm_api_key`（及不同源时的 `image_api_key`）中单独填入该中转站自己的密钥，禁止留空借用环境变量 |

## 权限控制：群白名单与私聊白名单

插件默认以**最保守模式**启动，装好后不会擅自对任何陌生群或陌生人开放额度：

1. **`owner_only`（默认 `true`）**：总开关。开启时无论群聊还是私聊，**仅管理员可用**。
2. **`admin_user_ids`**：除 AstrBot 全局管理员外，额外补充的管理员账号 ID（豁免白名单、冷却与单人日限额）。
3. **`allowed_groups`（群白名单）**：关闭 `owner_only` 后生效。**留空默认禁止所有群**；填入具体群 ID 仅对指定群开放；填入 `["*"]` 开放全部群。
4. **`allowed_users`（私聊白名单）**：关闭 `owner_only` 后生效。**留空默认禁止普通用户私聊**（避免只开放某个群时被陌生人私聊刷额度）；填入具体用户 ID 精准放行，或填入 `["*"]` 开放全部私聊。
5. **`allowed_platforms`（平台限定）**：留空兼容全部 AstrBot 平台；如需仅在特定平台生效，可填如 `["qq_official", "wechat_native"]`。

## 指令与用法

在私聊中直接发送指令；在群聊中需 `@机器人` 或满足 AstrBot 唤醒条件后再发送：

- **查看帮助（空白插件无需配置任何密钥即可直接测试）**
  - `精画帮助`
- **通用精画（自动判断海报或二次元）**
  - `精画 社区读书会招新海报，主标题「周末共读夜」，副标题「周六晚七点・城市书房」`
  - `精画 银白长发少女剑士站在夕阳海滨天台，精致日系动漫赛璐璐`
- **可选前缀修饰（可自由组合：场景 `海报`/`图文分离`/`动漫`、分辨率 `1K`/`2K`、画幅 `1:1`/`3:4`/`4:3`/`9:16`/`16:9`）**
  - `精画 海报 2K 3:4 秋季城市音乐节主视觉，主标题「晚风回响」`
  - `精画 图文分离 春季建筑艺术展海报，主标题「光影建筑艺术季」，副标题「现代空间与自然光的城市对话」`
  - `精画 动漫 16:9 雨夜霓虹街道上的赛博旅行者`
- **带参考图创作或定点精改**
  - 将原图与 `精画 ...` 或 `精改 把背景换成雪夜，人物发色和服饰不变` 一起发送，或引用原图后回复指令。

<a id="manual-install"></a>

## 手动安装与首次试运行

> **安装方式是否有变化？**
> 核心插件安装步骤**保持不变**（依旧是 AstrBot WebUI 填仓库地址安装，或手动放进 `data/plugins/astrbot_plugin_image_studio` 后安装 `requirements.txt`）。相比初版仅多了两条可选扩展：
> 1. 仅当你打算使用 `codex_subscription`（ChatGPT 订阅额度生图）时，才需要在宿主机额外安装官方 Codex CLI 并完成 `codex login`；走其他 API 路线完全不需要。
> 2. 若配置第三方中转网关或本地桥接地址，需为该地址单独填写对应 `vlm_api_key` / `image_api_key`（不再允许留空读取宿主机环境变量）。

### 1. 运行前提（按你想用的路线准备）

- **必选基础**：已正常部署并运行 **AstrBot**（Python 3.10+）。
- **模型凭证（三选一）**：
  - **路线 A（纯 API Key，最省事）**：准备至少一组可用 API Key（Google Gemini / OpenAI / DeepSeek / 阿里云百炼任选或混搭）。未填 Key 时插件仍可空白加载并响应 `精画帮助`。
  - **路线 B（纯 ChatGPT 订阅额度）**：宿主机安装官方 [OpenAI Codex CLI](https://github.com/openai/codex) 并执行 `codex login`（供画师端 `codex_subscription` 使用），另配一个本地 SIWC Responses 桥接供大脑端 `openai_responses` 使用。
  - **路线 C（订阅 + API 混搭）**：例如用 DeepSeek / Gemini / 百炼 API 做大脑，配官方 Codex CLI 做订阅生图画师。
- **可选本地浏览器（仅影响「图文分离」排版画质）**：宿主机装有 Edge、Chrome 或 Chromium 及中文字体（思源黑体/宋体、微软雅黑、Noto Sans CJK）时，可渲染毛玻璃与精细梯度排版；未安装浏览器时自动降级为 Pillow 排版，不会报错。

### 2. 安装插件

**方式 A：通过 AstrBot 管理面板安装（推荐）**

1. 打开 AstrBot WebUI，进入 **插件管理 → 安装插件**。
2. 填入仓库地址：`https://github.com/ominilin-cmyk/astrbot-image-studio`。
3. 等待 AstrBot 自动安装 [`requirements.txt`](requirements.txt) 中的依赖（`aiohttp`、`Pillow`、`PyYAML`）并重载插件。

**方式 B：手动克隆或下载到插件目录**

1. 将仓库克隆或解压到 AstrBot 插件目录，目录名保持为 `data/plugins/astrbot_plugin_image_studio`（与 [`metadata.yaml`](metadata.yaml) 中的 `name` 一致）。
2. 在 AstrBot 使用的 Python 环境中安装依赖：

```bash
pip install -r requirements.txt
```

3. 在 AstrBot 管理面板重载插件。

### 3. 空白插件首次配置与验收

插件默认以**完全空白**状态发布，不含任何预置密钥、管理员 ID、白名单、本机路径或个人测试文案：

1. 重载插件后，先在管理员私聊发送 `精画帮助`。收到使用说明即证明插件加载与指令过滤通畅。
2. 打开 AstrBot 管理面板 → 本插件配置，按 [多厂商接口与自由混搭](#providers) 选择 `vlm_provider` 与 `image_provider`：
   - **使用官方默认域名**：可直接填写面板里的 `vlm_api_key` / `image_api_key`（全套 Gemini 也可填 `api_key`），或留空并在宿主机配置对应的单一厂商环境变量（`GEMINI_API_KEY` / `OPENAI_API_KEY` / `DEEPSEEK_API_KEY` / `DASHSCOPE_API_KEY`）。
   - **使用第三方中转站、反向代理或本地桥接**：必须在对应 `vlm_api_key` / `image_api_key`（或专属 `*_env_file_path`）里单独填入该网关自己的密钥。
   - **画师端使用 `codex_subscription`**：`image_api_base` 与 `image_api_key` 保持留空，确认宿主机已安装 Codex CLI 并登录 ChatGPT 订阅即可。
3. 保持 `owner_only: true`，在管理员私聊发送 `精画 社区读书会招新海报，主标题「周末共读夜」` 跑通首次全链路验收。
4. 验收满意后，如需向群聊或特定好友开放，再关闭 `owner_only` 并分别配置 `allowed_groups` 与 `allowed_users`。

<a id="config"></a>

## 配置项总表

全部配置项定义见 [`_conf_schema.json`](_conf_schema.json)，在 AstrBot WebUI 修改后即时生效：

| 配置项 | 默认值 | 说明 |
| --- | --- | --- |
| `enabled` | `true` | 插件总开关 |
| `owner_only` | `true` | 仅管理员可用总开关（推荐验收期开启） |
| `admin_user_ids` | `[]` | 额外管理员账号 ID 列表 |
| `allowed_groups` | `[]` | 群白名单（`owner_only` 关闭时生效；留空禁全群，`["*"]` 开放全群） |
| `allowed_users` | `[]` | 私聊白名单（`owner_only` 关闭时生效；留空仅管理员可私聊，`["*"]` 开放全私聊） |
| `allowed_platforms` | `[]` | 限定生效平台列表；留空兼容全部 AstrBot 平台 |
| `vlm_provider` | `gemini_native` | 大脑端协议：`gemini_native` / `openai_compat` / `openai_responses` |
| `vlm_api_base` | `""` | 大脑端 API 基础地址（留空使用协议默认官方地址） |
| `vlm_api_key` | `""` | 大脑端 API Key（**仅官方受信任 HTTPS 域名**可留空读对应厂商环境变量；填写自定义中转网关/本地桥接时必须单独填此处或 `vlm_env_file_path`） |
| `vlm_env_file_path` | `""` | 可选：大脑端专属密钥文件路径（支持 `.env` 或 JSON 中的 `api_key`） |
| `vlm_model` | `gemini-4-neon` | 分类、特征提取、规划与质检统一多模态模型 ID |
| `vlm_thinking_level` | `medium` | 思考档位：`none` / `low` / `medium` / `high` |
| `image_provider` | `gemini_native` | 画师端协议：`gemini_native` / `openai_images` / `dashscope_qwen` / `codex_subscription` / `openai_responses_image` |
| `image_api_base` | `""` | 画师端 API 基础地址（留空使用协议默认官方地址；`codex_subscription` 无需填写） |
| `image_api_key` | `""` | 画师端 API Key（仅当与 `vlm_api_base` **严格同源**即协议+域名+端口一致时可留空复用大脑 Key，或官方域名可读对应单一厂商环境变量；自定义第三方网关必须单独填写；`codex_subscription` 无需填写） |
| `image_env_file_path` | `""` | 可选：画师端专属密钥文件路径 |
| `image_model` | `gemini-nano-banana-2.1` | 生图与改图模型 ID（`codex_subscription` 如 `gpt-6.2-sol` / `gpt-6.2-astra`） |
| `codex_path` | `""` | 可选：官方 Codex CLI 路径（仅 `codex_subscription` 生效，留空自动探测本机 `codex` / `codex.exe`） |
| `codex_home` | `""` | 可选：Codex 登录目录 `CODEX_HOME`（仅 `codex_subscription` 生效，留空默认 `~/.codex`） |
| `image_quality` | `auto` | OpenAI 生图质量档位：`auto` / `low` / `medium` / `high` / `xhigh` / `max` |
| `api_key` / `api_base` / `env_file_path` | `""` / 官方地址 / `""` | 全套 Gemini 时的便捷共用配置项（仅指向官方默认域名或与 `api_base` 成对填写时生效） |
| `default_resolution` | `1K` | 默认输出分辨率：`1K` 或 `2K` |
| `enable_critic` | `true` | 是否启用出图后盲转写/特征质检与内容安全复核 |
| `max_refinements` | `1` | 质检未通过时最多定点改图轮数（建议保持 `1`） |
| `max_concurrency` | `2` | 最大并发任务数 |
| `user_cooldown_sec` | `45` | 普通成员冷却秒数（管理员豁免） |
| `per_user_daily_limit` | `5` | 普通成员每人每日限额（管理员豁免） |
| `per_group_daily_limit` | `20` | 单个群聊每日总限额 |
| `global_daily_limit` | `50` | 全局每日总预算上限 |
| `shared_state_db` | `""` | SQLite 状态库路径（留空使用插件数据目录；多实例填同一路径可共享并发锁与日预算） |
| `jobs_root` | `""` | 任务中间产物（`spec.json`、`v0`/`v1`、`report.json`）保存目录 |
| `proxy` | `""` | 可选 HTTP 代理地址（`127.0.0.1` / `localhost` / `::1` 本地地址自动直连不走代理） |

<a id="security"></a>

## 安全与隐私边界

- **自定义网关密钥严格隔离（防误把厂商官方 Key 交给第三方）**：
  - 只有经过严格 `scheme + host + port` 校验的官方 HTTPS 端点（`generativelanguage.googleapis.com`、`api.openai.com`、`api.deepseek.com`、`dashscope.aliyuncs.com` / `dashscope-intl.aliyuncs.com` / `dashscope-us.aliyuncs.com` 及阿里云百炼官方 `*.maas.aliyuncs.com` 业务空间域名）才允许在配置留空时读取各自对应的**单一**厂商环境变量。
  - 填写任何自定义中转网关、反向代理或本地桥接地址时，插件严禁借用宿主机环境变量或默认 `.env` 中的官方厂商 Key，强制要求单独配置该网关的 `vlm_api_key` / `image_api_key`（或专属密钥文件）。
  - 画师端 `image_api_key` 留空复用大脑 Key 仅在两端**严格同源**（协议、主机名、端口完全一致）时成立，杜绝跨域名串联泄露。
  - 所有携带认证头或密钥参数的 POST 请求均强制 `allow_redirects=False`，拒绝跟随可能带出凭证的 HTTP 3xx 重定向。
- **Codex CLI 最小权限沙箱**：`codex_subscription` 模式下仅透传最小系统白名单环境变量（绝不向子进程透传任何厂商 API Key），强制 `-s read-only`、`-c forced_login_method="chatgpt"`、`--ephemeral`，并禁用 shell/浏览器/插件等全部非生图工具。
- **输入清洗与参考图脱敏**：自动过滤提示词注入前缀、代码块与链接；所有入站参考图均经 Pillow 重编码并剥离 EXIF 信息。
- **内容安全与日志脱敏**：质检内置硬性内容安全拦截；错误日志自动打码脱敏所有 API Key；缺 Key 或配置错误时自动退还配额且不触发故障熔断。

## 多平台兼容与交付策略

- **微信（`wechat_native`）**：直接发送未压缩本地原图，不附加多余提及；群聊自动识别真实提及与唤醒。
- **QQ 官方端（`qq_official`）**：优先发送原图；仅当单图超过 9.5 MB 时自动做高质量保真压缩，避免触发平台大小限制。
- **其他 AstrBot 平台（如 OneBot / `aiocqhttp` 等）**：私聊直达、群聊需唤醒后触发，直接发送本地成图。

## 自定义视觉模板与离线测试

- **定制视觉风格**：直接编辑 [`templates.yaml`](templates.yaml) 中的配色、构图规则、关键词与避坑项即可，无需改动 Python 代码。
- **运行离线单元与安全回归测试（17 项，零 API 消耗、零群发）**：

```bash
python -m unittest discover -s tests -p "test_*.py" -v
```

- **离线真模型对比评估脚本（`cli_eval.py`）**：
  - 当前 `cli_eval.py` 默认用于评估 **Gemini 原生路线**（需要设置 `GEMINI_API_KEY` 或通过 `--env-file` 指定专属 `.env` 文件），用于横向对比「裸 API 直出 vs 精画工坊工作流」：

```bash
python cli_eval.py --out ./eval_output --resolution 1K
```

<a id="acknowledgements"></a>

## 致谢与设计参考

本仓库的全部 Python 源码与 [`templates.yaml`](templates.yaml) 中文视觉模板均为独立原创编写，**未复制或搬运第三方仓库源码**。下面区分列出本项目的直接运行依赖、可选宿主工具，以及在设计阶段给予灵感的公开项目与研究：

### 直接运行依赖与可选宿主工具

- **[AstrBotDevs/AstrBot](https://github.com/AstrBotDevs/AstrBot)**：插件宿主框架、跨平台消息事件模型与插件配置体系（核心运行环境）。
- **Python 开源基础库**：[`aiohttp`](https://github.com/aio-libs/aiohttp)（异步 HTTP 请求）、[`Pillow`](https://github.com/python-pillow/Pillow)（图像预处理、EXIF 剥离与保真降级排版）、[`PyYAML`](https://github.com/yaml/pyyaml)（视觉模板加载）。
- **[openai/codex](https://github.com/openai/codex)**（可选）：仅当用户显式选择 `image_provider: codex_subscription` 时调用本机已登录的官方 OpenAI Codex CLI 消耗 ChatGPT 订阅额度生图；走其他 API 路线时无需安装。
- **Edge / Chrome / Chromium（可选）**：仅在「海报图文分离」模式下用于无头渲染 HTML5/CSS3 精准叠字；未安装时自动降级 Pillow 排版。

### 架构与视觉规范设计参考（零源码复制）

- **[JimLiu/baoyu-skills](https://github.com/JimLiu/baoyu-skills)**：参考了其静态海报视觉规范中的三级文字层级、信息图 Bento 模块化布局与配色留白克制原则（未引入或复制其任何脚本代码）。
- **[freestylefly/awesome-gpt-image-2](https://github.com/freestylefly/awesome-gpt-image-2)**：参考了其按视觉大类归纳场景风格、单次命中单一模板以及分块明确主体/构图/文字锁定/避坑项的提示词结构化组织思路（未复制其源码或数据文件）。
- **[dwzhu-pku/PaperBanana](https://github.com/dwzhu-pku/PaperBanana)**（[arXiv:2601.23265](https://arxiv.org/abs/2601.23265)）：参考了「先规划（Planner）→ 绘图（Visualizer）→ 视觉评审（Critic）→ 定向修正」的多阶段闭环工作流理念，并面向聊天机器人延迟与成本场景独立重构为轻量、有限轮（最多 1 轮精改）的纯 Python 状态机。

## 开源协议

本项目基于 [MIT License](LICENSE) 开源。
