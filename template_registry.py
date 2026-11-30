"""视觉风格模板加载与单模板匹配引擎。

每次请求仅选中并注入 1 个精简模板（约 300-600 字），避免多套规范冲突。
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

TEMPLATES_PATH = Path(__file__).with_name("templates.yaml")


@dataclass(frozen=True, slots=True)
class StyleTemplate:
    id: str
    category: str          # "poster" | "anime"
    render_track: str      # "poster_native" | "poster_layout" | "anime"
    name: str
    keywords: tuple[str, ...]
    default_aspect_ratio: str
    palette: dict[str, str]
    layout_rules: tuple[str, ...]
    pitfalls: tuple[str, ...]

    def to_prompt_block(self, global_defaults: dict[str, Any]) -> str:
        lines = [
            f"【命中模板】{self.name} ({self.id})",
            f"【默认画幅】{self.default_aspect_ratio}",
            f"【审美底线】{global_defaults.get('aesthetic_baseline', '').strip()}",
            f"【配色基调】氛围={self.palette.get('mood', '')}；主色={self.palette.get('primary', '')}；原则={self.palette.get('rule', '')}",
            "【版式与构图硬规则】",
            *[f"- {r}" for r in self.layout_rules],
            "【重点避坑】",
            *[f"- {p}" for p in self.pitfalls],
            "【全局禁用】",
            *[f"- {n}" for n in global_defaults.get("negative_baseline", [])],
        ]
        return "\n".join(lines)


class TemplateRegistry:
    def __init__(self, path: Path | str = TEMPLATES_PATH):
        self.path = Path(path)
        raw = yaml.safe_load(self.path.read_text(encoding="utf-8")) or {}
        self.global_defaults: dict[str, Any] = raw.get("global_defaults") or {}
        self.templates: list[StyleTemplate] = []
        self._by_id: dict[str, StyleTemplate] = {}
        for item in raw.get("templates") or []:
            tpl = StyleTemplate(
                id=str(item["id"]),
                category=str(item["category"]),
                render_track=str(item["render_track"]),
                name=str(item["name"]),
                keywords=tuple(str(k).casefold() for k in (item.get("keywords") or [])),
                default_aspect_ratio=str(item.get("default_aspect_ratio") or "3:4"),
                palette=dict(item.get("palette") or {}),
                layout_rules=tuple(str(r) for r in (item.get("layout_rules") or [])),
                pitfalls=tuple(str(p) for p in (item.get("pitfalls") or [])),
            )
            self.templates.append(tpl)
            self._by_id[tpl.id] = tpl

    def get(self, template_id: str) -> StyleTemplate | None:
        return self._by_id.get(template_id)

    def by_category(self, category: str) -> list[StyleTemplate]:
        return [t for t in self.templates if t.category == category]

    def match(
        self,
        prompt: str,
        *,
        category_hint: str | None = None,
        force_layout: bool = False,
        explicit_template_id: str | None = None,
    ) -> StyleTemplate:
        if explicit_template_id and explicit_template_id in self._by_id:
            return self._by_id[explicit_template_id]

        if force_layout:
            return self._by_id["poster_clean_layout_template"]

        lowered = (prompt or "").casefold()
        candidates = (
            self.by_category(category_hint)
            if category_hint in {"poster", "anime"}
            else list(self.templates)
        )
        # 图文分离模板仅在明确命中关键词或 force_layout 时启用，避免普通主视觉海报误走纯排版
        scored: list[tuple[int, int, StyleTemplate]] = []
        for idx, tpl in enumerate(candidates):
            hits = sum(2 if len(kw) >= 2 else 1 for kw in tpl.keywords if kw and kw in lowered)
            if tpl.render_track == "poster_layout" and hits == 0:
                continue
            scored.append((hits, -idx, tpl))

        scored.sort(key=lambda item: (item[0], item[1]), reverse=True)
        if scored and scored[0][0] > 0:
            return scored[0][2]

        # 无显式关键词命中时按大类回退到最稳默认模板
        if category_hint == "poster":
            return self._by_id["poster_commercial_premium"]
        if category_hint == "anime":
            return self._by_id["anime_character_illustration"]
        return self._by_id["anime_character_illustration"]

    def catalog_summary(self) -> str:
        return "\n".join(
            f"- {t.id} (category={t.category}, track={t.render_track}): {t.name}"
            for t in self.templates
        )
