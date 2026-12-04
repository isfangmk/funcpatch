"""funcpatch 领域异常。

按失败原因分层，让调用方能精确捕获，而不是只能捕获裸 Exception。
"""

from __future__ import annotations


class FunCPatchError(Exception):
    """funcpatch 异常基类。"""


class PatchRejectedError(FunCPatchError):
    """补丁被拒绝（版本校验失败、owner 未命中、调用约定不兼容等）。"""

    def __init__(self, target: str, reason: str) -> None:
        self.target = target
        self.reason = reason
        super().__init__(f"补丁被拒绝 {target}: {reason}")


class PathResolutionError(FunCPatchError):
    """目标模块或属性路径无法解析。"""


class TargetNotFoundError(FunCPatchError):
    """目标未注册或不存在。"""


class ConflictError(FunCPatchError):
    """目标已被其它 owner 占用。"""


class ValidationError(FunCPatchError):
    """清单校验失败（依赖缺失、歧义、未解析符号等）。"""


class GenerationError(FunCPatchError):
    """补丁清单生成失败（git 错误、符号歧义、无法锚定等）。"""


class FunCPatchWarning(UserWarning):
    """funcpatch 非致命问题警告。"""


class DeprecatedTargetWarning(FunCPatchWarning):
    """目标已废弃。"""
