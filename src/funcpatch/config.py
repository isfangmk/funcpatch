"""部署配置：owner 选择与全局开关。"""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass
from pathlib import Path

logger = logging.getLogger("funcpatch.config")

try:  # Python 3.11+
    import tomllib as _toml
except ModuleNotFoundError:  # pragma: no cover - Python 3.10
    try:
        import tomli as _toml  # type: ignore[no-redef]
    except ModuleNotFoundError:
        _toml = None  # type: ignore[assignment]


@dataclass(frozen=True)
class Selection:
    owner: str = ""
    enabled: bool = True

    def selects(self, manifest_owner: str) -> bool:
        return bool(self.enabled and self.owner and manifest_owner and self.owner == manifest_owner)


def parse_enabled(value: str) -> bool:
    """解析部署开关：只接受明确的开关值，未知值按关闭处理并记录警告。"""
    normalized = value.strip().lower()
    if normalized in {"1", "true", "yes", "on"}:
        return True
    if normalized in {"0", "false", "no", "off", ""}:
        return False
    logger.warning("无法识别的 FUNC_PATCH_ENABLED 值 %r，按关闭处理", value)
    return False


def load_selection(path: str | Path | None = None) -> Selection:
    if path is not None:
        config_path = Path(path)
    else:
        env_path = os.environ.get("FUNC_PATCH_CONFIG")
        config_path = Path(env_path) if env_path else Path("funcpatch.toml")

    owner = ""
    enabled = True
    if config_path.exists():
        if _toml is None:
            logger.error("无法解析 TOML 配置文件 %s：缺少 tomllib/tomli 解析器", config_path)
        else:
            try:
                data = _toml.loads(config_path.read_text(encoding="utf-8"))
                section = data.get("funcpatch", {}) if isinstance(data, dict) else {}
                if isinstance(section, dict):
                    raw_owner = section.get("owner", "")
                    if isinstance(raw_owner, str):
                        owner = raw_owner
                    if "enabled" in section:
                        raw_enabled = section["enabled"]
                        enabled = (
                            raw_enabled
                            if isinstance(raw_enabled, bool)
                            else parse_enabled(str(raw_enabled))
                        )
            except Exception as exc:
                logger.error("读取 TOML 配置文件 %s 失败：%s", config_path, exc)

    if "FUNC_PATCH_OWNER" in os.environ:
        owner = os.environ["FUNC_PATCH_OWNER"]
    if "FUNC_PATCH_ENABLED" in os.environ:
        enabled = parse_enabled(os.environ["FUNC_PATCH_ENABLED"])

    selection = Selection(owner=owner, enabled=enabled)
    logger.debug("部署选择 owner=%r enabled=%s", selection.owner, selection.enabled)
    return selection
