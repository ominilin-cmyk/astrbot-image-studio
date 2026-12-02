# Third-Party Notices and Upstream Attributions

**AstrBot Image Studio (`astrbot_plugin_image_studio` v2.0.0)** is licensed under the **MIT License** (see [`LICENSE`](LICENSE)).

All Python runtime code in this repository is written independently. The bundled `visual_kb/` directory contains distilled design guidelines, layout schemas, and verbatim color palettes extracted strictly from the following **10 permissively licensed upstream repositories** (`MIT`, `Apache-2.0`, and `CC0-1.0`). No GPL-licensed datasets or scripts are included in this distribution.

---

## 1. Distilled Knowledge Base Sources (10 Permissive Upstream Repositories)

| Repository | License | Usage in `visual_kb/` |
| --- | --- | --- |
| [nextlevelbuilder/ui-ux-pro-max-skill](https://github.com/nextlevelbuilder/ui-ux-pro-max-skill) | **MIT** | Slide deck layouts (25), copywriting formulas (25), presentation strategies (15), typography pairings (74), industry palettes (194, poster/ppt domains only), visual styles (80), banner art directions (22), CIP brand styles (20) |
| [pbakaus/impeccable](https://github.com/pbakaus/impeccable) | **Apache-2.0** | Semantic intent rules (`Brief Wins` & 4 adaptation modes), color roles & contrast guidance, typography/layout hierarchy, post-generation QA checklist |
| [freestylefly/awesome-gpt-image-2](https://github.com/freestylefly/awesome-gpt-image-2) | **MIT** | 22 domain templates (poster, infographic, anime, illustration, scene storytelling, etc.) with original guidance and pitfalls |
| [JimLiu/baoyu-skills](https://github.com/JimLiu/baoyu-skills) | **MIT** | 17 slide deck visual styles, 11 cover palettes, 21 infographic layouts, 22 infographic styles, 12 editorial presets, 6 comic art styles, 7 comic tones, 7 comic layouts, 23 illustration styles |
| [catppuccin/palette](https://github.com/catppuccin/palette) | **MIT** | 4 official curated palettes (Latte, Frappe, Macchiato, Mocha) with named semantic roles |
| [yeun/open-color](https://github.com/yeun/open-color) | **MIT** | 15 perceptually uniform color scales for charts, infographics, and clean slides |
| [karthik/wesanderson](https://github.com/karthik/wesanderson) | **MIT** | 24 cinema-inspired color palettes |
| [BlakeRMills/MetBrewer](https://github.com/BlakeRMills/MetBrewer) | **CC0-1.0** | 56 museum artwork color palettes (including ukiyo-e and impressionist collections) |
| [mattdesl/dictionary-of-colour-combinations](https://github.com/mattdesl/dictionary-of-colour-combinations) | **MIT** | Sanzo Wada 159 colors and 348 classic color combinations |
| [ewenme/ghibli](https://github.com/ewenme/ghibli) | **MIT** | 27 Studio Ghibli-inspired animation color palettes |

### Apache-2.0 Notice (`pbakaus/impeccable`)

Design methodology excerpts and rule summaries distilled from [pbakaus/impeccable](https://github.com/pbakaus/impeccable) are used in accordance with the Apache License, Version 2.0 (<https://www.apache.org/licenses/LICENSE-2.0>). All distilled rules retain verbatim source attribution in `visual_kb/core/` and `visual_kb/domains/`.

---

## 2. Workflow Inspiration (Zero Code Copied)

- **[dwzhu-pku/PaperBanana](https://github.com/dwzhu-pku/PaperBanana)** ([arXiv:2601.23265](https://arxiv.org/abs/2601.23265)): Inspired the multi-stage closed-loop architecture (local KB activation -> Planner -> Visualizer -> Critic -> bounded 1-pass edit).

---

## 3. Runtime Dependencies

- **[AstrBotDevs/AstrBot](https://github.com/AstrBotDevs/AstrBot)** (`AGPL-3.0` host plugin framework — external runtime environment)
- **[aiohttp](https://github.com/aio-libs/aiohttp)** (`Apache-2.0`)
- **[Pillow](https://github.com/python-pillow/Pillow)** (`MIT-CMU`)
- **[python-pptx](https://github.com/scanny/python-pptx)** (`MIT`)
- **[openai/codex](https://github.com/openai/codex)** (`Apache-2.0`, optional external CLI invoked only when the user selects `image_provider: codex_subscription`)
