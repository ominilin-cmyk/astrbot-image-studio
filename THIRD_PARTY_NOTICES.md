# Third-Party Notices and Upstream Attributions

**AstrBot Image Studio (`astrbot_plugin_image_studio`)** is licensed under the **MIT License** (see [`LICENSE`](LICENSE)).

All Python runtime code in this repository is written independently. The bundled `visual_kb/` directory contains distilled design guidelines, layout schemas, and verbatim color palettes extracted strictly from the **10 permissively licensed upstream repositories** (`MIT`, `Apache-2.0`, and `CC0-1.0`) listed below.

> **Compliance Notice (`v2.0.1`)**: An earlier commit (`4a91056`) inadvertently carried an unused `chinese_harmony_logics_11` summary field inside `visual_kb/core/color_theory_and_roles.json` originating from a `GPL-3.0` repository (`nevertoday/zhongguo-traditional-colors`). That unused field has been completely removed in `v2.0.1`; the runtime router and engine never read it, and no GPL-licensed content remains anywhere in this repository.

---

## 1. Distilled Knowledge Base Sources (10 Permissive Upstream Repositories)

1. **nextlevelbuilder/ui-ux-pro-max-skill** (<https://github.com/nextlevelbuilder/ui-ux-pro-max-skill>)
   - License: **MIT**
   - Copyright: `Copyright (c) 2024 Next Level Builder`
   - Usage: Slide deck layouts (25), copywriting formulas (25), presentation strategies (15), typography pairings (74), industry palettes (194, poster/ppt domains only), visual styles (80), banner art directions (22), CIP brand styles (20).

2. **pbakaus/impeccable** (<https://github.com/pbakaus/impeccable>)
   - License: **Apache-2.0**
   - Author / Copyright: `Copyright 2025-2026 Paul Bakaus`
   - Usage: Semantic intent rules (`Brief Wins` & 4 adaptation modes), color roles & contrast guidance, typography/layout hierarchy, post-generation QA checklist (verbatim quotes retained in `visual_kb/core/` and `visual_kb/domains/`).

3. **freestylefly/awesome-gpt-image-2** (<https://github.com/freestylefly/awesome-gpt-image-2>)
   - License: **MIT**
   - Copyright: `Copyright (c) freestylefly and contributors`
   - Usage: 22 domain templates (poster, infographic, anime, illustration, scene storytelling, etc.) with original guidance and pitfalls.

4. **JimLiu/baoyu-skills** (<https://github.com/JimLiu/baoyu-skills>)
   - License: **MIT**
   - Copyright: `Copyright (c) 2026 Jim Liu`
   - Usage: 17 slide deck visual styles, 11 cover palettes, 21 infographic layouts, 22 infographic styles, 12 editorial presets, 6 comic art styles, 7 comic tones, 7 comic layouts, 23 illustration styles.

5. **catppuccin/palette** (<https://github.com/catppuccin/palette>)
   - License: **MIT**
   - Copyright: `Copyright (c) 2021 Catppuccin`
   - Usage: 4 official curated palettes (`Latte`, `Frappe`, `Macchiato`, `Mocha`) with named semantic roles.

6. **yeun/open-color** (<https://github.com/yeun/open-color>)
   - License: **MIT**
   - Copyright: `Copyright (c) 2016 heeyeun`
   - Usage: 15 perceptually uniform color scales for charts, infographics, and clean slides.

7. **karthik/wesanderson** (<https://github.com/karthik/wesanderson>)
   - License: **MIT**
   - Copyright: `Copyright (c) 2022 Karthik Ram`
   - Usage: 24 cinema-inspired color palettes.

8. **BlakeRMills/MetBrewer** (<https://github.com/BlakeRMills/MetBrewer>)
   - License: **CC0-1.0 Universal** (Public Domain Dedication)
   - Contributor: `Blake Robert Mills`
   - Usage: 56 museum artwork color palettes (including ukiyo-e and impressionist collections).

9. **mattdesl/dictionary-of-colour-combinations** (<https://github.com/mattdesl/dictionary-of-colour-combinations>)
   - License: **MIT**
   - Copyright: `Copyright (c) 2020 Matt DesLauriers`
   - Usage: Sanzo Wada 159 colors and 348 classic color combinations.

10. **ewenme/ghibli** (<https://github.com/ewenme/ghibli>)
    - License: **MIT**
    - Copyright: `Copyright (c) 2020 Ewen Henderson`
    - Usage: 27 Studio Ghibli-inspired animation color palettes.

---

## 2. Workflow Inspiration & Spatial Optics References (Zero Code Copied)

- **dwzhu-pku/PaperBanana** (<https://github.com/dwzhu-pku/PaperBanana>, [arXiv:2601.23265](https://arxiv.org/abs/2601.23265)): Inspired the multi-stage closed-loop architecture (local KB activation -> Planner -> Visualizer -> Critic -> bounded 1-pass edit).
- **xikhar/papercraft** (<https://github.com/xikhar/papercraft>) — **MIT License**, `Copyright (c) 2026 Shikhar`: Conceptual reference for contact-hardening shadows, environment-tinted ambient occlusion, three-layer depth, and interior-framing cues summarized in `visual_kb/core/spatial_optics_checklist.json`.
- **RayTracing/raytracing.github.io** (<https://github.com/RayTracing/raytracing.github.io>) — **CC0-1.0 Universal** (Public Domain Dedication): Conceptual reference for planar reflection, ray-intersection occlusion, and thin-lens depth notes in `visual_kb/core/spatial_optics_checklist.json`.
- **ssloy/tinyrenderer** (<https://github.com/ssloy/tinyrenderer>): Referenced solely for general public mathematical principles of perspective projection and depth ordering (zero code or assets copied).

---

## 3. Runtime Dependencies

- **AstrBotDevs/AstrBot** (<https://github.com/AstrBotDevs/AstrBot>) — `AGPL-3.0` external plugin host runtime
- **aiohttp** (<https://github.com/aio-libs/aiohttp>) — `Apache-2.0`
- **Pillow** (<https://github.com/python-pillow/Pillow>) — `MIT-CMU`
- **python-pptx** (<https://github.com/scanny/python-pptx>) — `MIT`, `Copyright (c) 2013 Steve Canny`
- **openai/codex** (<https://github.com/openai/codex>) — `Apache-2.0` (optional external CLI invoked only when `image_provider: codex_subscription` is selected)

---

## 4. License Texts

### Standard MIT License Text (Applies to All MIT-Licensed Components Above)

```text
Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.
```

### Apache License 2.0 Notice (`pbakaus/impeccable`)

Licensed under the Apache License, Version 2.0 (the "License"); you may not use these design excerpts except in compliance with the License. You may obtain a copy of the License at <https://www.apache.org/licenses/LICENSE-2.0>. Unless required by applicable law or agreed to in writing, software distributed under the License is distributed on an "AS IS" BASIS, WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.

### CC0 1.0 Universal (`BlakeRMills/MetBrewer`, `RayTracing/raytracing.github.io`)

The person who associated a work with this deed has dedicated the work to the public domain by waiving all of his or her rights to the work worldwide under copyright law, including all related and neighboring rights, to the extent allowed by law (<https://creativecommons.org/publicdomain/zero/1.0/>).
