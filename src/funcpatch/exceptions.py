"""funcpatch 领域异常。

按失败原因分层，让调用方能精确捕获，而不是只能捕获裸 Exception。
"""

from __future__ import annotations


class FuncpatchError(Exception):
    """funcpatch 异常基类。"""


class PatchRejectedError(FuncpatchError):
    """补丁被拒绝（基线漂移、owner 未命中、依赖不可解析等）。"""

    def __init__(self, target: str, reason: str) -> None:
        self.target = target
        self.reason = reason
        super().__init__(f"补丁被拒绝 {target}: {reason}")


class TargetNotFoundError(FuncpatchError):
    """目标模块或属性路径不存在。"""


class ConflictError(FuncpatchError):
    """目标已被其它清单占用。"""


class ValidationError(FuncpatchError):
    """清单校验失败。"""


class GenerationError(FuncpatchError):
    """清单生成失败（git 错误、声明歧义、无法锚定等）。"""
