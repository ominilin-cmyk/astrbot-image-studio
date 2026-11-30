"""测试包加载辅助模块：兼容带连字符的仓库目录名与 AstrBot 下划线安装目录名。"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

PACKAGE_NAME = "astrbot_plugin_image_studio"


def ensure_plugin_package() -> Path:
    root = Path(__file__).resolve().parent.parent
    if PACKAGE_NAME not in sys.modules:
        spec = importlib.util.spec_from_file_location(
            PACKAGE_NAME,
            root / "__init__.py",
            submodule_search_locations=[str(root)],
        )
        if spec is None or spec.loader is None:
            raise RuntimeError(f"无法加载插件包：{root}")
        module = importlib.util.module_from_spec(spec)
        sys.modules[PACKAGE_NAME] = module
        spec.loader.exec_module(module)
    return root
