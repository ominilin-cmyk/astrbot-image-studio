# AstrBot Image Studio

AstrBot Image Studio turns [AstrBot](https://github.com/AstrBotDevs/AstrBot) into a **design-grade AI visual creation studio** — built to eliminate the classic frustrations of raw text-to-image prompting: garbled Chinese poster characters, cluttered collage layouts, and anime characters losing their face or outfit across scenes. Instead of blind gacha generation, it runs a disciplined pure-Python workflow: single-template art direction (clean hierarchy, restrained palette, generous whitespace), structured layout planning, high-resolution rendering, blind-OCR or visual trait inspection, and at most one surgical edit-to-fix pass that keeps whichever version scores higher. From commercial posters with zero-typo headless HTML/CSS typography and crisp Bento infographics to cinematic anime illustrations with strict reference-image character locking, it delivers studio-grade visuals straight inside group and private chats.

It is also one of the very few AstrBot plugins with **native ChatGPT subscription image generation** via the official local [Codex CLI](https://github.com/openai/codex) (running inside a read-only sandbox with zero extra image API billing, optionally paired with a local SIWC Responses bridge for end-to-end subscription execution). Its planning brain and image artist are fully decoupled so you can freely mix Chinese-user favorites like **DeepSeek V4.1 Flash (1017)** (official API model ID `deepseek-flash`, native multimodal vision), **Google Gemini**, and **Alibaba DashScope Qwen** — plus OpenAI API or compatible relays — with no local GPU, no Docker, dual group/private allowlists, and strict custom-gateway key isolation. Visual guidelines and workflow ideas were gratefully inspired by [baoyu-skills](https://github.com/JimLiu/baoyu-skills), [awesome-gpt-image-2](https://github.com/freestylefly/awesome-gpt-image-2), and [PaperBanana](https://github.com/dwzhu-pku/PaperBanana) (all source code and templates are written from scratch; see [致谢与设计参考](#acknowledgements)).

**当前版本 1.3.0** · **中文译名：AstrBot 精画工坊** · [开源协议 MIT](LICENSE) · [画面硬实力](#visual-quality) · [ChatGPT 订阅生图与混搭](#providers) · [指令与发图方式](#usage) · [手动安装](#manual-install) · [致谢与设计参考](#acknowledgements)

<a id="install-with-ai"></a>

## Install with AI · 用 AI 安装

Give either prompt to an AI assistant that can run commands on your computer.

把下面任意一段复制给能在你电脑上执行命令的 AI 助手。[手动安装](#manual-install) · [订阅与 API 混搭](#providers) · [配置项总表](#config)

**English**

```text
Help me install AstrBot Image Studio on this computer: https://github.com/ominilin-cmyk/astrbot-image-studio
Read the README first, locate my existing AstrBot plugin directory and Python environment,
and install this plugin into the AstrBot plugins folder without modifying any other plugins or persona configs.
Install the packages in requirements.txt into AstrBot's Python environment.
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
请帮我在这台电脑上安装 AstrBot Image Studio（精画工坊）：https://github.com/ominilin-cmyk/astrbot-image-studio
请先读 README，定位我本机已有的 AstrBot 插件目录和运行所用的 Python 环境，
把该插件安装到 AstrBot 插件目录，并把 requirements.txt 中的依赖装到对应 Python 环境中。
安装过程不要改动我现有的其他插件、人格或聊天配置；默认保持 owner_only 开启，不要擅自填写密钥、群白名单或私聊白名单。
安装后请运行插件自带的离线单元测试确认加载与逻辑全部通过。
然后引导我在 AstrBot 管理面板选配自己想用的方案：
- ChatGPT 订阅直出路线：用本机已登录的官方 Codex CLI（codex_subscription）免生图 API 费直接画图，可搭配 DeepSeek / Gemini / 百炼 Qwen 或本地 SIWC 桥接做大脑；
- 或纯 API 路线：DeepSeek V4.1 Flash 1017（官方 API 模型名 deepseek-flash）、Gemini、阿里云百炼通义千问（Qwen）、OpenAI 或兼容中转站自由混搭。
安全提醒：如果我填写了任何第三方中转网关或本地桥接地址，请提醒我在 vlm_api_key / image_api_key 里单独填写该网关自己的密钥（本插件对非官方域名默认禁止借用系统环境变量）。
最后指导我在管理员私聊里发送「生图帮助」完成首次试运行。全程不要输出或上传我的 API 密钥。
```

<a id="visual-quality"></a>

## 它能做出什么级别的画面？（告别直出抽卡翻车）

普通生图插件只是把你随口说的一句话原样丢给生图接口，结果全看运气：中文海报动不动缺笔画乱码、画面像廉价贴纸大杂烩、带参考图换个场景人物直接换脸换衣服。

**精画工坊**把设计师的工作流搬进了聊天机器人——发一条指令，就能在 QQ / 微信里直接产出**能直接发群、发朋友圈、做封面甚至做活动物料的成品级画面**：

- **中文海报高级感拉满，彻底告别错别字与土味拼接**
  - 内置 5 套海报与信息图视觉规范（高级感商业主视觉、杂志编辑风封面、Q 版游戏/社群招新、Bento 便当盒信息图、零错字图文分离海报），严格控制配色不超过 3 种主色、强制预留 35%–55% 呼吸留白，拒绝杂乱贴纸与密密麻麻文字墙。
  - **海报原生出字模式**：成图后先由视觉大脑做“**不提前告知预期标题的盲转写 OCR**”，再用 Python 忽略标点逐字核对锁定文案；抓出缺字、错字或乱码时自动定点修图 1 轮。
  - **海报图文分离模式（100% 零错字）**：先让画师生成彻底干净无字、顶部留白通透的纯视觉底图并验图，再用本机 Edge / Chrome / Chromium 无头渲染 HTML5/CSS3 专业中文字体精准叠字——既有电影级插画/摄影质感，又保证每一个标点、日期、标题都像素级锐利零错字（无浏览器时自动降级 Pillow 本地排版）。
- **二次元与角色插画：光影通透、构图有电影感，参考图死锁人设不崩脸**
  - 内置日系赛璐璐角色立绘、2–2.5 头身软萌 Q 版头像、16:9 电影感叙事/动作场景 3 套专属动漫模板，强调景别、动态视线、轮廓逆光与攻防动势清晰可读，告别呆板“证件照站桩”。
  - **带参考图跨场景不换脸**：发参考图换背景或改动作时，大脑先抽出角色的发色、发型、瞳色、标志服饰与配饰做成**不可变特征表**锁进设计稿；出图后再按特征表逐项硬伤核验（拿不准判通过，只拦明显翻车），真走样了自动定点修一轮。
- **自动视觉质检 + 有限 1 轮择优，只把最好的一张发给你**
  - 初图 `v0` 质检通过直接出货；发现硬伤才发起**最多 1 轮定点精改**得到 `v1`，最后在 `v0` 与 `v1` 之间按客观得分择优交付——既绝不会“越改越烂”，也不会无限重试把额度烧光。

### 三条视觉轨道一览（[`templates.yaml`](templates.yaml) 内置 8 套模板，单次仅命中 1 套防规范打架）

| 轨道 | 擅长做出的成图效果 | 质检与出货方式 |
| --- | --- | --- |
| **海报原生出字** | 高级感活动主视觉、极简杂志封面、清透不拥挤的 Q 版社群招新、Bento 知识图解卡片 | 盲转写 OCR + Python 忽略标点逐字比对锁定标题；错字/漏字定点精改 1 轮并择优返回。 |
| **海报图文分离** | 对文字零容错的展览、商业通知、品牌海报（干净高级感，标题锐利如专业设计稿） | 先生成彻底无文字且顶部安全区干净的纯视觉底图并验图，再由无头浏览器 HTML5/CSS3 精准叠字（无浏览器自动降级 Pillow）。 |
| **二次元与角色插画** | 通透日系赛璐璐立绘、高辨识度 Q 版头像、电影级光影战斗/风景横图、参考图换场景 | 带参考图先锁不可变特征表；成图后逐项布尔质检 + 内容安全拦截，明显走样时精改 1 轮择优。 |

<a id="providers"></a>

## 稀缺亮点：ChatGPT 订阅额度直接生图 + 常用 API 自由混搭

### 1. 市面上极少数支持「ChatGPT 订阅额度直出生图」的 AstrBot 插件

大多数 AstrBot 生图插件必须额外充值生图 API 余额。如果你本来就有 **ChatGPT 订阅账号**，本插件直接内置了 `codex_subscription` 生图执行器：

- **免额外生图 API Key**：只需在宿主机装一次官方 [OpenAI Codex CLI](https://github.com/openai/codex) 并执行 `codex login` 登录自己的 ChatGPT 订阅，即可直接消耗订阅额度完成约 1K 文生图与最多 4 张参考图精改。
- **最小权限只读沙箱**：触发时按需临时拉起官方 `codex` 子进程、出图即退出（平时不需要开终端窗口）；强制 `-s read-only`、`-c forced_login_method="chatgpt"`、`--ephemeral`，彻底禁用 shell / 浏览器 / 插件等全部非生图工具，且绝不向子进程透传其他厂商 API Key。
- **可与大脑自由组合，甚至 100% 走订阅**：
  - **省心混搭（推荐）**：大脑用极低成本的 **DeepSeek V4.1 Flash 1017**（官方 API 模型名 `deepseek-flash`，自动路由至最新 1017 原生多模态版；第三方中转按平台填如 `deepseek-v4.1-flash-1017`） / **Gemini** / **阿里云百炼 Qwen-VL**，画师选 `codex_subscription` 用 ChatGPT 订阅额度画图。
  - **100% 订阅闭环**：如果你本机同时部署了合法的 Sign in with ChatGPT（SIWC）本地 Responses 桥接，大脑端选 `openai_responses`、画师端选 `codex_subscription`，整条「规划 → 生图 → 视觉质检 → 定点精改」全程零 API Key 费用（注：`127.0.0.1` 本地桥接属于非官方端点，按安全规则需在 `vlm_api_key` 填入该桥接自己的令牌）。

### 2. 面向中文用户的黄金搭配速查（大脑端与画师端完全解耦）

| 推荐方案 | 适合人群 | 大脑端（`vlm_provider` / `vlm_api_base` / `vlm_model`） | 画师端（`image_provider` / `image_api_base` / `image_model`） | 密钥填写要点 |
| --- | --- | --- | --- | --- |
| **ChatGPT 订阅 + DeepSeek（超省钱）** | 已有 ChatGPT 订阅、不想花生图 API 费 | `openai_compat` / `https://api.deepseek.com/v1` / `deepseek-flash`（官方自动指向 **V4.1 Flash 1017**） | `codex_subscription` / 留空 / `gpt-6.2-sol` | 大脑填 `DEEPSEEK_API_KEY`；画师免 Key（本机已 `codex login` 即可） |
| **全套 ChatGPT 订阅额度** | 已有订阅 + 本地 SIWC Responses 桥接 | `openai_responses` / `http://127.0.0.1:<PORT>/v1` / `gpt-6.2-astra` | `codex_subscription` / 留空 / `gpt-6.2-sol` | 大脑填本地桥接令牌到 `vlm_api_key`；画师免 Key |
| **全套 Gemini 官方（开箱最省心）** | 追求中文字形、构图高级感与多图一致性一步到位 | `gemini_native` / 留空 / `gemini-4-neon` | `gemini_native` / 留空 / `gemini-nano-banana-2.1` | 填 `api_key` 或设置环境变量 `GEMINI_API_KEY` |
| **DeepSeek 看图 + 百炼出图（国内直连）** | 无代理环境、性价比高、国产接口直连 | `openai_compat` / `https://api.deepseek.com/v1` / `deepseek-flash`（官方 **V4.1 Flash 1017**） | `dashscope_qwen` / `https://dashscope.aliyuncs.com` / `qwen-image-2.0-pro` | 分别填 `vlm_api_key` 与 `image_api_key`（或配各自环境变量） |
| **全套阿里云百炼（一个 Key 搞定）** | 国内直连省事，支持标准 `sk-` 与业务空间 `sk-ws-` | `openai_compat` / `https://dashscope.aliyuncs.com/compatible-mode/v1` / `qwen3-vl-plus` | `dashscope_qwen` / `https://dashscope.aliyuncs.com` / `qwen-image-2.0-pro`（或 `3.0-pro`） | 两端严格同源，填一个 `vlm_api_key` 或 `DASHSCOPE_API_KEY` 自动复用 |
| **OpenAI API / 兼容中转站** | 已有 OpenAI API Key 或第三方聚合中转 | `openai_compat` / 官方或中转 `/v1` / `gpt-4o` 等 | `openai_images` / 官方或中转 `/v1` / `gpt-image-2.5-sunburst` 等 | 官方用 `OPENAI_API_KEY`；**自定义中转站必须单独填该站 Key**，禁止留空读环境变量 |

<details>
<summary>展开查看完整协议枚举（3 种大脑协议 × 5 种画师协议）</summary>

- **大脑端 `vlm_provider`（分类 / 特征提取 / 规划 / 盲转写 / 质检）**：
  - `gemini_native`：Google Gemini 官方原生 API（默认 `gemini-4-neon`，支持思考档位与截断自动放宽重试）
  - `openai_compat`：标准 `/v1/chat/completions` 视觉协议（实测兼容 DeepSeek V4.1 Flash 1017 [官方 API 模型名 `deepseek-flash`，第三方中转可填 `deepseek-v4.1-flash-1017`]、阿里云百炼 `qwen3-vl-plus`、OpenAI `gpt-4o`/`gpt-5`、第三方中转站、本地 Ollama）
  - `openai_responses`：OpenAI `/v1/responses`（兼容官方端点与本地 ChatGPT SIWC 订阅桥接）
- **画师端 `image_provider`（文生图 / 带参考图精改）**：
  - `codex_subscription`：本机官方 Codex CLI 消耗 ChatGPT 订阅额度生图（免 API Key，支持最多 4 张参考图精改）
  - `gemini_native`：Gemini 原生生图/多图精改（如 `gemini-nano-banana-2.1`）
  - `dashscope_qwen`：阿里云百炼通义千问原生生图（如 `qwen-image-2.0-pro`、`qwen-image-3.0-pro`、`qwen-image-edit-plus`）
  - `openai_images`：OpenAI `/v1/images/generations` 与 `/v1/images/edits`（如 `gpt-image-2.5-sunburst` / `2.5-flare` / `2.6-*`）
  - `openai_responses_image`：支持 `image_generation` 工具的 Responses 端点（若误配了不支持该工具的 SIWC HTTP 桥接，会自动友好提示改用 `codex_subscription` 并退还配额，不触发熔断）

</details>

## 平时怎么运行、谁在干活

1. **零本地显卡、零 Docker、零 ComfyUI**：纯 Python 固定状态机直接跑在 AstrBot 进程内。平时**只要 AstrBot 正常在线**就能干活，不需常驻任何额外桌面客户端。
2. **零侵入现有机器人**：仅监听 `生图`、`改图`、`生图帮助` 指令（同时兼容旧别名 `精画`、`精改`、`精画帮助`），绝不改动或干扰日常闲聊与人格设定。
3. **生产级防刷、并发控制与可自定义人格随机话术**：
   - 内置 SQLite 并发租约锁、单用户冷却、单人/单群/全局三层日预算、连续上游故障熔断，每次任务的 `spec.json`、`v0`/`v1` 与质检 `report.json` 均按任务目录留档。
   - 默认 `max_concurrency = 1`（一次专注画一张）：正在画图时若又收到新请求，**不排队、不扣次数，直接拒单并从随机话术池回复一句**（如需多人同时并行画，可在面板把 `max_concurrency` 调大）。
   - 支持在 AstrBot 面板里直接配置 4 组**多句随机话术列表**（`ack_lines` 开画接话、`busy_lines` 正在忙拒单、`cooldown_lines` 冷却提示、`quota_lines` 超限推辞），零改代码即可贴合你自己的机器人人格口吻！

## 权限控制：群白名单与私聊白名单

插件默认以**最保守模式**启动，装好后绝不擅自对陌生群或陌生人开放额度：

1. **`owner_only`（默认 `true`）**：总开关。开启时无论群聊还是私聊，**仅管理员可用**。
2. **`admin_user_ids`**：除 AstrBot 全局管理员外，额外补充的管理员账号 ID（豁免白名单、冷却与单人日限额）。
3. **`allowed_groups`（群白名单）**：关闭 `owner_only` 后生效。**留空默认禁止所有群**；填具体群 ID 精准开放；填 `["*"]` 开放全部群。
4. **`allowed_users`（私聊白名单）**：关闭 `owner_only` 后生效。**留空默认禁止普通用户私聊**（避免只开某个群时被陌生人私聊刷额度）；填具体用户 ID 精准放行，或填 `["*"]` 开放全部私聊。
5. **`allowed_platforms`（平台限定）**：留空兼容所有 AstrBot 平台；如需限定，可填如 `["qq_official", "weixin_oc"]`。

<a id="usage"></a>

## 指令与用法（含 QQ / 微信带图发法详解）

> **触发前提**：**私聊**可直接发送下方指令；**群聊**必须先 **`@机器人`** 或使用 **AstrBot 唤醒词/激活前缀**，再接指令（例如 `@机器人 生图 ...`）。同时向后兼容旧别名 `精画` / `精改` / `精画帮助`。

- **查看帮助（空白插件免 Key 即可直接测试）**
  - `生图帮助`
- **通用生图（自动判断海报或二次元并套用单一最佳模板）**
  - `生图 社区读书会招新海报，主标题「周末共读夜」，副标题「周六晚七点・城市书房」`
  - `生图 银白长发少女剑士站在夕阳海滨天台，精致日系动漫赛璐璐`
- **自由组合前缀（场景 `海报`/`图文分离`/`动漫` + 分辨率 `1K`/`2K` + 画幅 `1:1`/`3:4`/`4:3`/`9:16`/`16:9`）**
  - `生图 海报 2K 3:4 秋季城市音乐节主视觉，主标题「晚风回响」`
  - `生图 图文分离 春季建筑艺术展海报，主标题「光影建筑艺术季」，副标题「现代空间与自然光的城市对话」`
  - `生图 动漫 16:9 雨夜霓虹街道上的赛博旅行者`
- **带参考图生图 / 定点改图（最多支持 4 张参考图，不用自己手打 `[图片]`）**
  - **`生图 ...` + 原图**：照着参考图的人物外貌、画风或构图新画一张（如换场景、换服饰）。
  - **`改图 ...` + 原图**：在原图基础上做定点修改（如 `改图 把背景换成雪夜，人物发色和服饰不变`）。
  - **不同平台怎么把图片附带上？**
    - **QQ（`qq_official` / OneBot `aiocqhttp` 等支持图文混发的平台）**：
      1. **同一条消息图文同发（最方便）**：把图片和 `改图 ...` / `生图 ...` 放进同一条消息一起发出，**图片插在文字前面、中间或后面任意位置都可以**（群聊记得 `@机器人`）；
      2. **引用已有图片**：如果图已经在聊天记录里，直接长按/右键「回复（引用）」那张图片，再输入 `改图 ...` 或 `生图 ...`（群聊记得 `@机器人`）。
    - **微信（`weixin_oc` / `wechat_native` 等个人微信客户端）**：
      - 微信客户端无法在一条消息里同时混发图片和文字，请**分两步操作**：先发出图片（或找到聊天里已有的图），再**长按/右键「引用」那张图片**，在回复框里输入 `改图 ...` 或 `生图 ...`（群聊引用时记得同时 `@机器人`）。
    - **Telegram / Discord / 飞书 / 钉钉 / 企业微信**：同样支持图文同发或回复引用原图后发指令。

<a id="manual-install"></a>

## 手动安装与首次试运行

> **安装方式说明**：核心安装步骤就是标准的 AstrBot 插件装法（面板填仓库地址或放入 `data/plugins/astrbot_plugin_image_studio` + 装 `requirements.txt`）。只有当你打算启用 **`codex_subscription`（ChatGPT 订阅额度生图）** 时，才需要在宿主机额外安装一次官方 Codex CLI 并 `codex login`；走 DeepSeek / Gemini / 百炼等 API 路线完全不需要装任何额外工具。

### 1. 运行前提（按路线准备）

- **必选基础**：已正常部署并运行 **AstrBot**（Python 3.10+）。
- **模型凭证（三选一）**：
  - **路线 A（推荐：ChatGPT 订阅 + 便宜大脑 API 混搭）**：宿主机安装官方 [OpenAI Codex CLI](https://github.com/openai/codex) 并执行 `codex login` 登录 ChatGPT 订阅（免生图 API Key），再配一个 DeepSeek / Gemini / 百炼 Key（或本地 SIWC 桥接）给大脑做规划和质检。
  - **路线 B（纯 API Key，零额外工具）**：准备 Gemini / DeepSeek / 阿里云百炼 / OpenAI 中任意一组或多组 API Key。未填 Key 时插件仍可空白加载并响应 `生图帮助`。
- **可选浏览器（仅增强「图文分离」排版画质）**：宿主机装有 Edge、Chrome 或 Chromium 及中文字体（思源黑体/宋体、微软雅黑、Noto Sans CJK）时，可呈现毛玻璃与精细梯度排版；未安装浏览器时自动降级 Pillow 排版，不会报错。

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

1. 重载插件后，先在管理员私聊发送 `生图帮助`。收到使用说明即证明加载与事件过滤通畅。
2. 打开 AstrBot 管理面板 → 本插件配置，按 [订阅生图与 API 混搭](#providers) 选好 `vlm_provider` 与 `image_provider`：
   - **官方默认域名**：填 `vlm_api_key` / `image_api_key`（全套 Gemini 也可填 `api_key`），或留空并在宿主机配置对应单一环境变量（`GEMINI_API_KEY` / `DEEPSEEK_API_KEY` / `DASHSCOPE_API_KEY` / `OPENAI_API_KEY`）。
   - **第三方中转站、反向代理或本地桥接**：必须在 `vlm_api_key` / `image_api_key`（或专属 `*_env_file_path`）里单独填写该网关自己的密钥。
   - **画师端选 `codex_subscription`**：`image_api_base` 与 `image_api_key` 留空即可，确认本机已装 Codex CLI 并完成 `codex login`。
3. 保持 `owner_only: true`，在管理员私聊发送 `生图 社区读书会招新海报，主标题「周末共读夜」` 完成首次全链路验收。
4. 确认满意后，再按需关闭 `owner_only` 并填写 `allowed_groups` / `allowed_users`。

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
| `image_provider` | `gemini_native` | 画师端协议：`gemini_native` / `codex_subscription` / `dashscope_qwen` / `openai_images` / `openai_responses_image` |
| `image_api_base` | `""` | 画师端 API 基础地址（留空使用协议默认官方地址；`codex_subscription` 无需填写） |
| `image_api_key` | `""` | 画师端 API Key（仅当与 `vlm_api_base` **严格同源**时可留空复用大脑 Key，或官方域名可读对应单一环境变量；自定义第三方网关必须单独填写；`codex_subscription` 无需填写） |
| `image_env_file_path` | `""` | 可选：画师端专属密钥文件路径 |
| `image_model` | `gemini-nano-banana-2.1` | 生图与改图模型 ID（`codex_subscription` 如 `gpt-6.2-sol` / `gpt-6.2-astra`） |
| `codex_path` | `""` | 可选：官方 Codex CLI 路径（仅 `codex_subscription` 生效，留空自动探测本机 `codex` / `codex.exe`） |
| `codex_home` | `""` | 可选：Codex 登录目录 `CODEX_HOME`（仅 `codex_subscription` 生效，留空默认 `~/.codex`） |
| `image_quality` | `auto` | OpenAI 生图质量档位：`auto` / `low` / `medium` / `high` / `xhigh` / `max` |
| `api_key` / `api_base` / `env_file_path` | `""` / 官方地址 / `""` | 全套 Gemini 时的便捷共用配置项（仅指向官方默认域名或与 `api_base` 成对填写时生效） |
| `default_resolution` | `1K` | 默认输出分辨率：`1K` 或 `2K` |
| `enable_critic` | `true` | 是否启用出图后盲转写/特征质检与内容安全复核 |
| `max_refinements` | `1` | 质检未通过时最多定点改图轮数（建议保持 `1`） |
| `max_concurrency` | `1` | 最大并发任务数（默认 `1` 一次专注画一张，画着时新请求直接走繁忙随机拒单不排队；改大可并行） |
| `ack_lines` | `[]` | 可选：开画接话随机话术列表（留空使用内置中性随机池；可填多句贴合自身机器人人格） |
| `busy_lines` | `[]` | 可选：正在画/并发已满时的随机拒单话术列表（留空使用内置中性随机池） |
| `cooldown_lines` | `[]` | 可选：冷却期随机提示话术列表（支持 `{seconds}` 占位符；留空使用内置中性随机池） |
| `quota_lines` | `[]` | 可选：个人/群/全局日限额用完时的随机推辞话术列表（留空使用内置中性随机池） |
| `help_text` | `""` | 可选：自定义 `生图帮助` 回复文案（留空使用内置说明，仅对有权限的聊天成员可见，请勿填写密钥或内部地址） |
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
  - 只有经过严格 `scheme + host + port` 校验的官方 HTTPS 端点（`generativelanguage.googleapis.com`、`api.openai.com`、`api.deepseek.com`、`dashscope*.aliyuncs.com` 及阿里云百炼官方 `*.maas.aliyuncs.com` 业务空间域名）才允许留空读取各自对应的**单一**厂商环境变量。
  - 填写任何自定义中转网关、反向代理或本地桥接地址时，插件严禁借用宿主机环境变量或默认 `.env` 中的官方厂商 Key，强制要求单独填写该网关的 `vlm_api_key` / `image_api_key`（或专属密钥文件）。
  - 画师端 `image_api_key` 留空复用大脑 Key 仅在两端**严格同源**（协议、主机名、端口完全一致）时成立，杜绝跨域名串联泄露。
  - 所有携带凭证的 POST 请求均强制 `allow_redirects=False`，拒绝跟随可能带出密钥的 HTTP 3xx 重定向。
- **Codex CLI 最小权限沙箱**：`codex_subscription` 模式下仅透传最小系统白名单环境变量（绝不把其他厂商 API Key 透传进子进程），强制 `-s read-only`、`-c forced_login_method="chatgpt"`、`--ephemeral`，并禁用 shell / 浏览器 / 插件等全部非生图工具。
- **输入清洗与参考图脱敏**：自动剥离提示词注入前缀、代码块与链接；所有入站参考图均经 Pillow 重编码并剥离 EXIF 信息。
- **内容安全与日志脱敏**：质检内置硬性内容安全拦截；错误日志自动脱敏所有 API Key；缺 Key 或配置错误时自动退还配额且不触发故障熔断。

## 多平台兼容与交付策略

- **微信（`weixin_oc` / `wechat_native`）**：直接发送未压缩本地原图，不附加多余提及；群聊自动识别真实提及与唤醒。
- **QQ 官方端（`qq_official`）**：优先发送原图；仅当单图超过 9.5 MB 时自动做高质量保真压缩，避免触发平台大小限制。
- **其他 AstrBot 平台（OneBot `aiocqhttp`、企业微信 `wecom`、Telegram、Discord、飞书 `lark`、钉钉 `dingtalk` 等）**：私聊直达、群聊需唤醒后触发，直接发送本地成图。

## 自定义视觉模板与离线测试

- **定制视觉风格**：直接编辑 [`templates.yaml`](templates.yaml) 中的配色、构图规则、关键词与避坑项即可，无需改动 Python 代码。
- **运行离线单元与安全回归测试（17 项，零 API 消耗、零群发）**：

```bash
python -m unittest discover -s tests -p "test_*.py" -v
```

- **离线真模型对比评估脚本（`cli_eval.py`）**：
  - 当前 `cli_eval.py` 默认用于评估 **Gemini 原生路线**（需设置 `GEMINI_API_KEY` 或通过 `--env-file` 指定专属 `.env` 文件），用于横向对比「裸 API 直出 vs 精画工坊工作流」：

```bash
python cli_eval.py --out ./eval_output --resolution 1K
```

<a id="acknowledgements"></a>

## 致谢与设计参考

本仓库的全部 Python 源码与 [`templates.yaml`](templates.yaml) 中文视觉模板均为独立原创编写，**未复制或搬运第三方仓库源码**。衷心感谢以下开源项目、工具生态与学术研究给予的依赖支持和设计灵感：

### 架构与视觉规范设计参考（零源码复制）

- **[JimLiu/baoyu-skills](https://github.com/JimLiu/baoyu-skills)**：参考了其静态海报视觉规范中的三级文字层级、信息图 Bento 模块化分块与配色留白克制原则（未引入或复制其任何脚本代码）。
- **[freestylefly/awesome-gpt-image-2](https://github.com/freestylefly/awesome-gpt-image-2)**：参考了其按视觉大类归纳场景风格、单次命中单一模板以及分块锁定主体/构图/文字/避坑项的提示词结构化组织思路（未复制其源码或数据文件）。
- **[dwzhu-pku/PaperBanana](https://github.com/dwzhu-pku/PaperBanana)**（[arXiv:2601.23265](https://arxiv.org/abs/2601.23265)）：参考了「规划（Planner）→ 绘图（Visualizer）→ 视觉评审（Critic）→ 定向修正」的多阶段闭环工作流理念，并面向聊天机器人延迟与成本场景独立重构为轻量、有限轮（最多 1 轮精改）的纯 Python 状态机。

### 直接运行依赖与可选宿主工具

- **[AstrBotDevs/AstrBot](https://github.com/AstrBotDevs/AstrBot)**：插件宿主框架、跨平台消息事件模型与插件配置体系（核心运行环境）。
- **[openai/codex](https://github.com/openai/codex)**（可选）：仅当用户显式选择 `image_provider: codex_subscription` 时调用本机已登录的官方 OpenAI Codex CLI 消耗 ChatGPT 订阅额度生图；走其他 API 路线时无需安装。
- **Python 开源基础库**：[`aiohttp`](https://github.com/aio-libs/aiohttp)（异步 HTTP）、[`Pillow`](https://github.com/python-pillow/Pillow)（图像预处理、EXIF 剥离与保真降级排版）、[`PyYAML`](https://github.com/yaml/pyyaml)（视觉模板加载）。
- **Edge / Chrome / Chromium（可选）**：仅在「海报图文分离」模式下用于无头渲染 HTML5/CSS3 精准叠字；未安装时自动降级 Pillow 排版。

## 开源协议

本项目基于 [MIT License](LICENSE) 开源。
