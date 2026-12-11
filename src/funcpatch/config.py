"""部署配置：哪一份清单生效。

owner 是清单级的：选中则整份清单应用，否则整份跳过。未配置 owner 时不应用
任何补丁——这是失败安全，不是缺陷。

优先级：环境变量 FUNC_PATCH_OWNER 覆盖 funcpatch.toml 的 [funcpatch] owner。
"""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass
from pathlib import Path

logger = logging.getLogger("funcpatch.config")

try:
    import tomllib as _toml
except ImportError:  # pragma: no cover - 仅 Python 3.10 且未装 tomli 时走到
    try:
        import tomli as _toml  # type: ignore[no-redef]
    except ImportError:
        _toml = None  # type: ignore[assignment]

CONFIG_FILE = "funcpatch.toml"
ENV_OWNER = "FUNC_PATCH_OWNER"
ENV_ENABLED = "FUNC_PATCH_ENABLED"
ENV_CONFIG = "FUNC_PATCH_CONFIG"

_FALSE = frozenset({"", "0", "false", "off", "no"})


@dataclass(frozen=True)
class Selection:
    """部署期的选择结果。"""

    owner: str = ""
    enabled: bool = True

    def selects(self, manifest_owner: str) -> bool:
        return bool(self.enabled and self.owner and manifest_owner == self.owner)


def parse_enabled(value: str) -> bool:
    """解析开关：缺省开启，显式 false/0/off/no/空串关闭。"""
    return value.strip().lower() not in _FALSE


def load_selection(path: str | Path | None = None) -> Selection:
    """读取 funcpatch.toml 与环境变量。"""
    owner = ""
    config = Path(path or os.getenv(ENV_CONFIG) or CONFIG_FILE)
    if not config.is_absolute():
        config = Path.cwd() / config
    if config.is_file():
        if _toml is None:
            # 明明配了文件却读不到，会让补丁整份静默不生效；必须让人看见。
            logger.error("发现配置文件 %s，但当前 Python 没有 TOML 解析器（请安装 tomli）", config)
        else:
            with config.open("rb") as handle:
                data = _toml.load(handle)
            section = data.get("funcpatch", {})
            if isinstance(section, dict):
                owner = str(section.get("owner", "")).strip()
    owner = os.getenv(ENV_OWNER, "").strip() or owner
    return Selection(owner=owner, enabled=parse_enabled(os.getenv(ENV_ENABLED, "true")))
