"""从 git commit 范围生成补丁清单。

取 (base, head] 的净差异：每个在基线里已存在、且实现发生变化的函数生成一个
替换单元，携带基线指纹与 head 版本的实现。head 版本里被它引用的符号按
planning 层的规则归属：随清单替换、按引用校验，或随单元部署。
全程只读 git blob，不执行目标代码。
"""

from __future__ import annotations

import ast
import logging
import subprocess
from dataclasses import dataclass
from pathlib import Path

from .analysis import Analysis, Uncertainty, analyze, module_imports
from .exceptions import GenerationError
from .fingerprint import fingerprint
from .manifest import PatchManifest, PatchUnit
from .planning import Baseline, Planner, any_kind
from .sources import CLASS, VALUE, Definition, definitions, payload_of

logger = logging.getLogger("funcpatch.generator")

_SKIP_PREFIXES = ("tests/", "test/", "docs/", "examples/", "scripts/", "build/", "dist/")


def _git(repo: Path, *args: str) -> str:
    try:
        return subprocess.run(
            ["git", *args],
            cwd=str(repo),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=True,
        ).stdout
    except (OSError, subprocess.CalledProcessError) as exc:
        raise GenerationError(f"git {' '.join(args)} 失败：{exc}") from exc


def module_name(file: str) -> str:
    """仓库内文件路径 -> 点分模块名；不是可导入的源码时返回空串。"""
    path = file.replace("\\", "/")
    for prefix in ("src/", "lib/"):
        if path.startswith(prefix):
            path = path[len(prefix) :]
            break
    if not path.endswith(".py") or path.startswith(_SKIP_PREFIXES) or "/tests/" in path:
        return ""
    parts = path[:-3].split("/")
    if parts[-1] == "__init__":
        parts = parts[:-1]
    if not parts or any(not part.isidentifier() for part in parts):
        return ""
    return ".".join(parts)


def _package_of(file: str, module: str) -> str:
    """模块所属的包：包的 __init__.py 自己也属于该包，是相对导入的基准。"""
    return module if file.replace("\\", "/").endswith("__init__.py") else module.rpartition(".")[0]


def _source_files(module: str) -> tuple[str, ...]:
    """模块名 -> 仓库内可能的文件路径。"""
    dotted = module.replace(".", "/")
    return (
        f"src/{dotted}.py",
        f"{dotted}.py",
        f"src/{dotted}/__init__.py",
        f"{dotted}/__init__.py",
    )


def _changed_files(repo: Path, reader: _Repo, base: str, head: str) -> list[tuple[str, str]]:
    """(head 路径, base 路径) 列表。

    重命名用 git 默认的 50% 阈值：阈值过低会把「删一个文件、加一个内容相近的
    文件」判成重命名，进而拿旧文件当新模块的基线。改动幅度大的真重命名 git
    认不出，按「同名定义」在新增与删除的文件之间再配一次对。
    """
    lines = _git(repo, "diff", "--name-status", "-M50%", f"{base}..{head}", "--").splitlines()
    result: list[tuple[str, str]] = []
    added: list[str] = []
    deleted: list[str] = []
    for line in lines:
        parts = line.split("\t")
        if len(parts) < 2:
            continue
        status = parts[0]
        if status.startswith("R") and len(parts) >= 3:
            result.append((parts[2], parts[1]))
        elif status == "M":
            result.append((parts[1], parts[1]))
        elif status == "A":
            added.append(parts[1])
        elif status == "D":
            deleted.append(parts[1])
    result.extend(_pair_by_symbols(reader, head, added, deleted))
    return result


def _pair_by_symbols(
    reader: _Repo, head: str, added: list[str], deleted: list[str]
) -> list[tuple[str, str]]:
    """新增与删除的文件按共享定义名配对；配不上或出现并列的都不配。"""
    if not added or not deleted:
        return []
    deleted_names = {path: set(reader.parse_base(path) or {}) for path in deleted}
    pairs: list[tuple[str, str]] = []
    for new_path in added:
        if not module_name(new_path):
            continue
        try:
            names = set(definitions(reader.blob(head, new_path) or ""))
        except Exception:
            continue
        if not names:
            continue
        scores = sorted(
            ((len(names & other), old_path) for old_path, other in deleted_names.items()),
            reverse=True,
        )
        best_score, best = scores[0]
        # 至少共享一个定义，且不能与第二个候选并列，才认为是同一个文件。
        if best_score == 0 or (len(scores) > 1 and scores[1][0] == best_score):
            continue
        pairs.append((new_path, best))
    return pairs


class _Repo:
    """带缓存的 git blob 读取与源码解析。"""

    def __init__(self, repo: Path, base: str, head: str) -> None:
        self.repo = repo
        self.base = base
        self.head = head
        self._blobs: dict[tuple[str, str], str | None] = {}
        self._defs: dict[tuple[str, str], dict[tuple[str, str], Definition] | None] = {}

    def blob(self, rev: str, path: str) -> str | None:
        key = (rev, path)
        if key not in self._blobs:
            try:
                self._blobs[key] = _git(self.repo, "show", f"{rev}:{path}")
            except GenerationError:
                self._blobs[key] = None
        return self._blobs[key]

    def parse(self, rev: str, path: str) -> dict[tuple[str, str], Definition] | None:
        """某 revision 下文件的定义表；文件不存在或解析失败返回 None。"""
        key = (rev, path)
        if key not in self._defs:
            source = self.blob(rev, path)
            try:
                self._defs[key] = definitions(source) if source is not None else None
            except Exception:
                self._defs[key] = None
        return self._defs[key]

    def parse_base(self, path: str) -> dict[tuple[str, str], Definition] | None:
        """基线版本下某个文件路径的定义表。"""
        return self.parse(self.base, path)

    def base_module(self, module: str) -> dict[tuple[str, str], Definition] | None:
        for file in _source_files(module):
            table = self.parse(self.base, file)
            if table is not None:
                return table
        return None

    def base_binds(self, module: str, name: str) -> bool:
        """基线版本的模块是否绑定这个名字：本地定义或 import 进来的都算。"""
        table = self.base_module(module)
        if table is None:
            return False
        if any_kind(table, name) is not None:
            return True
        imports, _uncertainties = module_imports(
            ast.parse(self.base_module_source(module) or ""), module.rpartition(".")[0]
        )
        return name in imports

    def base_module_source(self, module: str) -> str | None:
        for file in _source_files(module):
            source = self.blob(self.base, file)
            if source is not None:
                return source
        return None

    def head_has_module(self, module: str) -> bool:
        """head 里是否存在该模块：与 base 一起区分第三方和项目内新增模块。"""
        return any(self.blob(self.head, file) is not None for file in _source_files(module))

    def baseline(self) -> Baseline:
        return Baseline(
            definition=lambda module, path: (
                any_kind(table, path) if (table := self.base_module(module)) is not None else None
            ),
            is_module=lambda module: self.base_module(module) is not None,
            binds=self.base_binds,
            exists=self.head_has_module,
        )


@dataclass(frozen=True)
class _Changed:
    """一个改动的符号。"""

    module: str
    path: str
    kind: str
    base_code: str
    head_code: str

    @property
    def target(self) -> str:
        return f"{self.module}:{self.path}"


def generate_manifest(repo: Path, base: str, head: str, *, owner: str) -> PatchManifest:
    """从 commit 范围生成补丁清单。owner 必填：清单必须有归属。"""
    if not owner:
        raise GenerationError("清单必须有 owner")
    if base == head:
        raise GenerationError("base 与 head 相同：补丁范围为空")
    for rev in (base, head):
        _git(repo, "rev-parse", "--verify", "--quiet", f"{rev}^{{commit}}")
    reader = _Repo(repo, base, head)

    uncertainties: list[Uncertainty] = []
    analyses: dict[str, Analysis] = {}
    head_tables: dict[str, dict[tuple[str, str], Definition]] = {}
    changed: list[_Changed] = []
    for head_path, base_path in _changed_files(repo, reader, base, head):
        module = module_name(head_path)
        if not module or not module_name(base_path):
            continue
        base_defs = reader.parse(base, base_path)
        head_source = reader.blob(head, head_path)
        if base_defs is None or head_source is None:
            continue
        try:
            head_defs = definitions(head_source)
            analysis = analyze(head_source, _package_of(head_path, module))
        except Exception as exc:
            uncertainties.append(Uncertainty("unresolved", f"{module}: {exc}"))
            continue
        head_tables[module] = head_defs
        analyses[module] = analysis
        for (path, kind), definition in head_defs.items():
            if kind == CLASS:
                continue
            # 函数改种类（def → @staticmethod / @property）时基线里只有原种类，
            # 按路径回退查找，否则这类变化会被静默丢掉。
            found = base_defs.get((path, kind))
            if found is None:
                fallback = any_kind(base_defs, path)
                found = fallback[1] if fallback is not None else None
            if found is None or fingerprint(found.code) == fingerprint(definition.code):
                continue
            if kind == VALUE:
                # 常量与类属性没有可调用的实现，不能作为替换单元；显式记录。
                uncertainties.append(Uncertainty("value_changed", f"{module}:{path}"))
                continue
            changed.append(_Changed(module, path, kind, found.code, definition.code))

    # 清单只描述它自己的单元；模块级盲区（如 import *）记在清单上，不逐单元重复。
    seen_uncertainties: set[tuple[str, str]] = set()
    baseline = reader.baseline()
    planned = {item.target for item in changed}

    # 第一轮：剔除依赖目标环境不存在的单元（新增符号、新增模块）。它们在那份
    # 环境里注定失败，显式记入盲区，而不是生成一个不可应用的清单。
    deployable: list[_Changed] = []
    for item in changed:
        planner = Planner(
            item.module, head_tables[item.module], analyses[item.module], planned, baseline
        )
        collected = planner.collect(item.path)
        if collected.unsupported:
            uncertainties.append(
                Uncertainty(
                    "unsupported",
                    f"{item.target}: 依赖目标环境不存在的 "
                    f"{', '.join(sorted(set(collected.unsupported)))}",
                )
            )
            continue
        deployable.append(item)

    # 第二轮：引用只能指向最终会进清单的单元，否则校验会报「引用的替换目标不在清单中」。
    final_planned = {item.target for item in deployable}
    units: list[PatchUnit] = []
    for item in deployable:
        planner = Planner(
            item.module, head_tables[item.module], analyses[item.module], final_planned, baseline
        )
        collected = planner.collect(item.path)
        units.append(
            PatchUnit(
                target=item.target,
                kind=item.kind,
                payload="".join(collected.prelude) + payload_of(item.head_code, item.kind),
                base_fingerprint=fingerprint(item.base_code),
                references=tuple(collected.references),
            )
        )
        for uncertainty in collected.uncertainties:
            key = (uncertainty.kind, uncertainty.site)
            if key not in seen_uncertainties:
                seen_uncertainties.add(key)
                uncertainties.append(uncertainty)

    logger.info("清单生成完成：owner=%s 单元=%d 盲区=%d", owner, len(units), len(uncertainties))
    return PatchManifest(
        owner=owner,
        units=tuple(units),
        uncertainties=tuple(uncertainties),
        base_commit=base,
        head_commit=head,
    )
