# AstrBot Image Studio

AstrBot Image Studio is a standalone, pure-Python image creation and editing plugin for [AstrBot](https://github.com/AstrBotDevs/AstrBot). Instead of sending raw user prompts straight to an image model, it runs a deterministic workflow via the official Gemini API: single-template visual planning, structured specification generation, image rendering, automated quality inspection, and at most one targeted edit-to-fix pass that keeps whichever version scores higher.

The plugin supports three specialized rendering tracks out of the box—native-text posters with blind-OCR character verification, layout-separated posters rendered with clean text-free backgrounds plus local headless HTML/CSS typography, and anime illustrations with reference-image character anchor locking. It requires no local GPU, no Docker, no ComfyUI, and no external agent CLI, and ships with built-in SQLite concurrency leases, cooldowns, daily budgets, and circuit-breaker protection.

**当前版本 1.0.0** · **中文译名：AstrBot 精画工坊** · [开源协议 MIT](LICENSE) · [手动安装与配置](#manual-install) · [配置项说明](#config)

<a id="install-with-ai"></a>

## Install with AI · 用 AI 安装

Give either prompt to an AI assistant that can run commands on your computer.

把下面任意一段复制给能在你电脑上执行命令的 AI 助手。[手动安装](#manual-install) · [配置说明](#config)

**English**

```text
Help me install AstrBot Image Studio on this computer: https://github.com/ominilin-cmyk/astrbot-image-studio
Read the README first, locate my existing AstrBot plugin directory and Python environment,
and install this plugin into the AstrBot plugins folder without modifying any other plugins or persona configs.
Install the packages in requirements.txt into AstrBot's Python environment.
Leave owner_only enabled by default and keep all API keys and group allowlists blank unless I provide them locally.
Run the plugin's offline unit tests to confirm everything loads cleanly, then tell me how to configure GEMINI_API_KEY
in AstrBot WebUI and test it with "精画帮助" in a private admin chat. Never upload or print my API key.
```

**中文**

```text
请帮我在这台电脑上安装 AstrBot Image Studio（精画工坊）：https://github.com/ominilin-cmyk/astrbot-image-studio
请先读 README，定位我本机已有的 AstrBot 插件目录和运行所用的 Python 环境，
把该插件安装到 AstrBot 插件目录，并把 requirements.txt 中的依赖装到对应 Python 环境中。
安装过程不要改动我现有的其他插件、人格或聊天配置；默认保持 owner_only 开启，不要擅自填写密钥或群白名单。
安装后请运行插件自带的离线单元测试确认加载与逻辑通过，再告诉我如何在 AstrBot 管理面板填写 GEMINI_API_KEY，
以及如何在管理员私聊里用「精画帮助」完成首次试运行。全程不要输出或上传我的 API 密钥。
```

## 它解决什么问题，平时怎么干活

直接把口语化的描述发给生图模型，往往会遇到三个老大难：海报里的中文标题缺笔画或写错字、画风和构图每次抽卡不稳定、带人物参考图换场景时容易换脸或变发色。

**精画工坊**把一次生图拆成固定可控的纯 Python 流程，直接运行在 AstrBot 进程里：

1. **装完就能跑，不用额外开软件**：平时只要 AstrBot 正常在线即可，不需要本机显卡、不需要装 Docker 或 ComfyUI，也不依赖任何桌面客户端或命令行 AI 代理，全部通过官方 Gemini API 完成。
2. **发消息后实际谁在干活**：
   - 先用多模态模型（默认 `gemini-4-neon`）完成场景分类、提取参考图角色不可变特征，并按命中的**单一视觉模板**生成结构化规划 `spec.json`；
   - 再由生图模型（默认 `gemini-nano-banana-2.1`）绘制初图 `v0`；
   - 随后进入质检裁判环节：海报原生出字做“盲转写 + Python 字符比对”，二次元对照特征表逐项判定，同时执行内容安全复核；
   - 如果初图有明显硬伤（例如写错标题字或底图混入多余文字），自动发起**最多 1 轮定点改图**生成 `v1`，并在 `v0` 与 `v1` 之间按客观得分择优返回，绝不越改越差，也防止无限重试烧额度。
3. **零侵入现有机器人**：插件仅拦截 `精画`、`精改`、`精画帮助` 三个前缀指令，不干扰普通群聊、人格对话或其他生图插件。

## 三条视觉轨道

插件内置 8 套通用视觉模板（存放在 [`templates.yaml`](templates.yaml)），每次任务只按分类注入 1 套，避免多套规则互相打架：

| 轨道 | 适用场景 | 质检与成品方式 |
| --- | --- | --- |
| **海报原生出字** | 活动主视觉、杂志封面、社群招新、知识信息图 | 先对成图做“不告知预期文案的盲转写”，再用 Python 忽略标点逐字比对锁定标题；错字或漏字时定点精改 1 轮。 |
| **海报图文分离** | 对文字零容错、需要精确排版的通知、展览或商业海报 | 先生成彻底无文字且顶部留白干净的纯视觉底图并验图，再用本机 Edge / Chrome / Chromium 无头渲染 HTML5/CSS3 叠字（无浏览器时自动降级为 Pillow 排版）。 |
| **二次元与角色插画** | 角色立绘、Q 版头像、电影感场景插画、参考图换场景 | 附带参考图时先提取发色、发型、瞳色、服饰等不可变特征表锁进提示词；成图后逐项做布尔质检（拿不准判通过，只拦明显硬伤）。 |

## 指令与用法

插件默认开启 `owner_only: true`（仅管理员可用）。在私聊中可直接发送指令；在群聊中需 `@机器人` 或满足 AstrBot 唤醒条件后再发指令：

- **查看帮助（无需配置密钥即可测试）**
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
- 准备一个可用的 **Gemini API Key**（从 Google AI Studio 获取；未填写时插件仍可空白加载并响应 `精画帮助`）
- 可选：若希望「图文分离」模式输出更精细的毛玻璃/渐变排版，建议宿主机装有 Edge、Chrome 或 Chromium 及中文字体（如思源黑体/宋体、微软雅黑、Noto Sans CJK）；未安装时会自动降级为 Pillow 排版，不会报错中断

### 2. 安装方式

**方式 A：通过 AstrBot 管理面板安装（推荐）**

1. 打开 AstrBot WebUI，进入 **插件管理 → 安装插件**。
2. 填入本仓库地址 `https://github.com/ominilin-cmyk/astrbot-image-studio`（私有仓库阶段需先有访问权限，公开后可直接拉取）。
3. 等待 AstrBot 自动安装 [`requirements.txt`](requirements.txt) 中的依赖（`aiohttp`、`Pillow`、`PyYAML`）并重载插件。

**方式 B：手动下载到插件目录**

1. 将仓库下载或克隆到 AstrBot 插件目录，并确保插件文件夹名称与 [`metadata.yaml`](metadata.yaml) 中的 `name` 一致（即 `data/plugins/astrbot_plugin_image_studio`）。
2. 在 AstrBot 使用的 Python 环境中安装依赖：

```bash
pip install -r requirements.txt
```

3. 在 AstrBot 管理面板重载插件。

### 3. 空白插件配置与首次验收

本插件默认以**完全空白**状态启动：不包含任何预置密钥、管理员 ID、群白名单或本机路径。

1. 重载后，先用管理员账号在私聊里发一条 `精画帮助`。若收到使用说明，说明插件加载、路由与消息回复链已跑通。
2. 打开 AstrBot 管理面板 → 插件配置，填入你的 `api_key`（或在宿主机环境变量设置 `GEMINI_API_KEY`，二者任选其一，推荐优先用环境变量避免明文落盘）。
3. 保持 `owner_only: true`，在管理员私聊里发一条 `精画 社区读书会招新海报，主标题「周末共读夜」` 验证完整出图与质检链路。
4. 确认满意后，如要开放给指定群聊，关闭 `owner_only` 并在 `allowed_groups` 中填入允许使用的群 ID。

<a id="config"></a>

## 配置项说明

所有配置项定义见 [`_conf_schema.json`](_conf_schema.json)，均可在 AstrBot WebUI 中直接修改：

| 配置项 | 默认值 | 说明 |
| --- | --- | --- |
| `enabled` | `true` | 插件总开关 |
| `owner_only` | `true` | 是否仅允许管理员使用（默认开启，防止误消耗额度） |
| `admin_user_ids` | `[]` | 除 AstrBot 全局管理员外额外指定的管理员账号 ID |
| `allowed_groups` | `[]` | 允许使用的群聊白名单（`owner_only` 关闭时生效） |
| `allowed_platforms` | `[]` | 限定生效的平台名列表；留空表示兼容所有 AstrBot 平台 |
| `api_key` | `""` | Gemini API Key；留空时依次尝试环境变量 `GEMINI_API_KEY` 与 `env_file_path` |
| `api_base` | `https://generativelanguage.googleapis.com` | Gemini API 基础地址 |
| `env_file_path` | `""` | 可选：本地 `.env` 文件路径（留空不读取任何外部文件） |
| `image_model` | `gemini-nano-banana-2.1` | 生图与改图模型 ID，可按你的账号权限自由替换 |
| `vlm_model` | `gemini-4-neon` | 分类、规划与质检统一多模态模型 ID |
| `vlm_thinking_level` | `medium` | 思考档位：`none` / `low` / `medium` / `high`（不支持思考的模型可设为 `none`） |
| `default_resolution` | `1K` | 默认输出分辨率：`1K` 或 `2K` |
| `enable_critic` | `true` | 是否开启出图后质检与内容安全复核 |
| `max_refinements` | `1` | 质检未通过时最多定点改图轮数（建议保持 `1`） |
| `max_concurrency` | `2` | 最大并发任务数 |
| `user_cooldown_sec` | `45` | 普通成员冷却秒数（管理员豁免） |
| `per_user_daily_limit` | `5` | 普通成员每人每日限额（管理员豁免） |
| `per_group_daily_limit` | `20` | 单个群聊每日总限额 |
| `global_daily_limit` | `50` | 全局每日总预算上限 |
| `shared_state_db` | `""` | SQLite 状态库路径；留空自动存放到 AstrBot 插件数据目录，多实例共用同一路径即可共享并发锁与日预算 |
| `jobs_root` | `""` | 任务中间产物（`spec.json`、`v0`/`v1`、`report.json`）保存目录；留空自动存放到插件数据目录 |
| `proxy` | `""` | 可选 HTTP 代理地址，留空则沿用系统环境变量 |

## 多平台兼容与交付策略

- **微信（`wechat_native`）**：直接发送本地无损原图，不附加多余提及；群聊自动识别真实提及与唤醒。
- **QQ 官方端（`qq_official`）**：默认发送原图，仅当单图超过 9.5 MB 时自动做高质量保真压缩，避免触碰平台体积限制。
- **其他 AstrBot 平台（如 OneBot / `aiocqhttp` 等）**：私聊直达、群聊需唤醒后触发，直接发送本地成图。

## 自定义视觉模板与离线测试

- **定制视觉风格**：直接编辑 [`templates.yaml`](templates.yaml) 中的配色、构图规则、关键词和避坑项即可，无需改动 Python 代码。
- **运行离线单元测试（零 API 消耗、零群发）**：

```bash
python -m unittest discover -s tests -p "test_*.py" -v
```

- **离线基线对比评估（需自行设置 `GEMINI_API_KEY`）**：

```bash
python cli_eval.py --out ./eval_output --resolution 1K
```

脚本会在 `./eval_output/` 生成「裸 API 直出 vs 精画工坊」的对照图片与 `compare.html` 可视化报告，便于离线调优模型与模板。

## 安全与隐私边界

- **输入与参考图清洗**：自动剥离用户输入中的提示词注入前缀、代码块与链接；所有入站参考图均通过 Pillow 重新编码并剥离 EXIF 元数据。
- **内容安全复核**：质检阶段自带硬性内容安全拦截，未通过的成图不会发出。
- **密钥与余额保护**：所有 HTTP 错误日志自动屏蔽 API Key；缺失密钥时自动退还配额且不触发熔断；上游连续故障达到阈值自动进入保护冷却，防止异常刷费。

## 开源协议

本项目基于 [MIT License](LICENSE) 开源。
