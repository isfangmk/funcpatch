"""领域异常定义。"""

from __future__ import annotations


class FuncpatchError(Exception):
    """所有领域异常的基类。"""


class PatchRejectedError(FuncpatchError):
    """补丁应用被拒绝：owner 未命中、基线漂移、依赖漂移或合成失败。"""


class TargetNotFoundError(FuncpatchError):
    """清单指向的目标在运行环境中不存在。"""


class ConflictError(FuncpatchError):
    """目标已被其它清单占用。"""


class ValidationError(FuncpatchError):
    """清单或声明结构不合法。"""


class GenerationError(FuncpatchError):
    """从 git 仓库生成清单失败。"""
