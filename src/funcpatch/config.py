"""配置层：选择哪个 owner 的清单生效。

优先级：
  1. funcpatch.toml [default] owner
  2. 环境变量 FUNC_PATCH_OWNER
  3. 未命中 -> 不应用（fail-safe）

owner 是清单级的：一个补丁清单只有一个 owner，部署时整体选中或跳过。
"""

from __future__ import annotations

import os
import sys
from dataclasses import dataclass
from pathlib import Path

try:
    import tomllib as _toml
except ImportError:
    try:
        import tomli as _toml  # type: ignore[no-redef]
    except ImportError:
        _toml = None  # type: ignore[assignment]

DEFAULT_CONFIG_FILE = "funcpatch.toml"


def parse_enabled(value: str) -> bool:
    """解析 FUNC_PATCH_ENABLED：缺省开启，显式 false/0/off/no/空关闭。"""
    lowered = value.strip().lower()
    if lowered in ("", "false", "0", "off", "no"):
        return False
    return True


@dataclass
class SelectionConfig:
    default_owner: str = ""
    enabled: bool = True


def load_config(config_path: str | Path | None = None) -> SelectionConfig:
    """从环境变量 + toml 构建选择配置。"""
    enabled = parse_enabled(os.getenv("FUNC_PATCH_ENABLED", "true"))
    default_owner = os.getenv("FUNC_PATCH_OWNER", "").strip()

    path = Path(config_path or os.getenv("FUNC_PATCH_CONFIG", DEFAULT_CONFIG_FILE))
    if not path.is_absolute():
        path = Path.cwd() / path

    if _toml is not None and path.is_file():
        try:
            with path.open("rb") as f:
                data = _toml.load(f)
            section = data.get("funcpatch", data)
            default_section = section.get("default")
            if isinstance(default_section, dict):
                default_owner = str(default_section.get("owner", default_owner))
        except Exception as exc:
            print(f"[funcpatch] 配置文件读取失败（已忽略）：{exc}", file=sys.stderr)

    return SelectionConfig(default_owner, enabled)
