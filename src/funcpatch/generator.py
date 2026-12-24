"""从 git commit 范围生成补丁清单：只读 blob，不执行目标代码。"""

from __future__ import annotations

import ast
import builtins
import logging
import subprocess
from dataclasses import dataclass
from pathlib import Path

from .analysis import DYNAMIC_CALLS, analyze
from .exceptions import GenerationError
from .fingerprint import fingerprint
from .manifest import REPLACE, VERIFY, PatchManifest, PatchUnit, Reference, Uncertainty
from .sources import Definition, definitions, payload_of

logger = logging.getLogger("funcpatch.generator")

_PATCHABLE = frozenset(
    {"function", "classmethod", "staticmethod", "property_get", "property_set", "property_delete"}
)
_METHOD_KINDS = frozenset({"function", "classmethod", "staticmethod"})
_BUILTINS = frozenset(dir(builtins))


def module_name(file: str) -> str:
    """把仓库内文件路径折算为点分模块名；不是可导入源码时返回空串。"""
    parts = Path(file).as_posix().split("/")
    if not parts or not parts[-1].endswith(".py"):
        return ""
    stem = parts[-1][:-3]
    if not stem.isidentifier():
        return ""
    parts[-1] = stem
    if parts[-1] == "__init__":
        parts.pop()
    if not parts:
        return ""
    if any(part in {"tests", "test"} for part in parts):
        return ""
    if parts and parts[0] == "src":
        parts = parts[1:]
    if not parts or any(not part.isidentifier() for part in parts):
        return ""
    return ".".join(parts)


def _git(repo: Path, args: list[str], *, text: bool = True) -> str:
    try:
        process = subprocess.run(
            ["git", *args],
            cwd=str(repo),
            capture_output=True,
            text=text,
            encoding="utf-8" if text else None,
            errors="replace" if text else None,
            check=False,
        )
    except OSError as exc:
        raise GenerationError(f"git 命令执行失败：git {' '.join(args)}：{exc}") from exc
    if process.returncode != 0:
        stderr = process.stderr.strip() if text else str(process.stderr)
        raise GenerationError(f"git 命令失败：git {' '.join(args)}：{stderr}")
    return process.stdout


def _rev_parse(repo: Path, revision: str) -> str:
    return _git(repo, ["rev-parse", "--verify", f"{revision}^{{commit}}"]).strip()


def _show_blob(repo: Path, revision: str, path: str) -> str:
    """读取指定 revision 的源码 blob；git 读取失败直接终止生成，避免静默跳过文件。"""
    try:
        process = subprocess.run(
            ["git", "show", f"{revision}:{path}"],
            cwd=str(repo),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )
    except OSError as exc:
        raise GenerationError(f"git blob 读取失败：{revision}:{path}：{exc}") from exc
    if process.returncode != 0:
        stderr = process.stderr.strip()
        raise GenerationError(f"git blob 读取失败：{revision}:{path}：{stderr}")
    return process.stdout


def _list_modules(repo: Path, revision: str) -> dict[str, str]:
    output = _git(repo, ["ls-tree", "-r", "--name-only", revision])
    result: dict[str, str] = {}
    for path in output.splitlines():
        name = module_name(path)
        if name:
            result[name] = path
    return result


@dataclass
class _ModuleChange:
    new_path: str
    module: str
    base_source: str
    head_source: str
    base_defs: dict[tuple[str, str], Definition]
    head_defs: dict[tuple[str, str], Definition]
    base_by_path: dict[str, dict[str, Definition]]
    head_by_path: dict[str, dict[str, Definition]]


@dataclass(frozen=True)
class _Symbol:
    target: str
    kind: str
    fingerprint: str
    is_module: bool = False


@dataclass
class _Candidate:
    change: _ModuleChange
    path: str
    head: Definition
    base: Definition
    kind: str

    @property
    def target(self) -> str:
        return f"{self.change.module}:{self.path}"


def _group_by_path(table: dict[tuple[str, str], Definition]) -> dict[str, dict[str, Definition]]:
    grouped: dict[str, dict[str, Definition]] = {}
    for (path, kind), definition in table.items():
        grouped.setdefault(path, {})[kind] = definition
    return grouped


class _Planner:
    def __init__(self, repo: Path, base: str, head: str) -> None:
        self.repo = repo
        self.base = base
        self.head = head
        self.fingerprint_cache: dict[str, str] = {}
        self.base_modules = _list_modules(repo, base)
        self.head_modules = _list_modules(repo, head)
        self.base_defs_cache: dict[str, dict[tuple[str, str], Definition]] = {}
        self.base_by_path_cache: dict[str, dict[str, dict[str, Definition]]] = {}
        self.base_imports_cache: dict[str, dict[str, str]] = {}
        self.base_sources_cache: dict[str, str] = {}
        self.head_defs_cache: dict[str, dict[tuple[str, str], Definition]] = {}
        self.head_by_path_cache: dict[str, dict[str, dict[str, Definition]]] = {}
        self.head_imports_cache: dict[str, dict[str, str]] = {}
        self.head_sources_cache: dict[str, str] = {}
        self.base_packages: dict[str, str] = {}
        self.head_packages: dict[str, str] = {}
        self.project_prefixes: set[str] = set()
        for module, path in self.base_modules.items():
            self.base_packages[module] = (
                module if path.endswith("__init__.py") else module.rpartition(".")[0]
            )
        for module, path in self.head_modules.items():
            self.head_packages[module] = (
                module if path.endswith("__init__.py") else module.rpartition(".")[0]
            )
        for module in [*self.base_modules, *self.head_modules]:
            parts = module.split(".")
            for depth in range(1, len(parts) + 1):
                self.project_prefixes.add(".".join(parts[:depth]))
        self.uncertainties: list[Uncertainty] = []
        self._uncertainty_keys: set[tuple[str, str, str]] = set()

    def fp(self, code: str) -> str:
        cached = self.fingerprint_cache.get(code)
        if cached is None:
            cached = fingerprint(code)
            self.fingerprint_cache[code] = cached
        return cached

    def add_uncertainty(self, kind: str, site: str) -> None:
        key = (kind, site, "note")
        if key not in self._uncertainty_keys:
            self._uncertainty_keys.add(key)
            self.uncertainties.append(Uncertainty(kind=kind, site=site, policy="note"))

    def base_source(self, module: str) -> str | None:
        if module in self.base_sources_cache:
            return self.base_sources_cache[module]
        path = self.base_modules.get(module)
        if path is None:
            return None
        source = _show_blob(self.repo, self.base, path)
        self.base_sources_cache[module] = source
        return source

    def base_defs(self, module: str) -> dict[tuple[str, str], Definition]:
        if module not in self.base_defs_cache:
            source = self.base_source(module)
            self.base_defs_cache[module] = definitions(source) if source is not None else {}
        return self.base_defs_cache[module]

    def base_by_path(self, module: str) -> dict[str, dict[str, Definition]]:
        if module not in self.base_by_path_cache:
            self.base_by_path_cache[module] = _group_by_path(self.base_defs(module))
        return self.base_by_path_cache[module]

    def base_imports(self, module: str) -> dict[str, str]:
        if module not in self.base_imports_cache:
            source = self.base_source(module)
            if source is None:
                self.base_imports_cache[module] = {}
            else:
                package = self.base_packages.get(module, module.rpartition(".")[0])
                self.base_imports_cache[module] = analyze(source, package=package).imports
        return self.base_imports_cache[module]

    def head_source(self, module: str) -> str | None:
        if module in self.head_sources_cache:
            return self.head_sources_cache[module]
        path = self.head_modules.get(module)
        if path is None:
            return None
        source = _show_blob(self.repo, self.head, path)
        self.head_sources_cache[module] = source
        return source

    def head_defs(self, module: str) -> dict[tuple[str, str], Definition]:
        if module not in self.head_defs_cache:
            source = self.head_source(module)
            self.head_defs_cache[module] = definitions(source) if source is not None else {}
        return self.head_defs_cache[module]

    def head_by_path(self, module: str) -> dict[str, dict[str, Definition]]:
        if module not in self.head_by_path_cache:
            self.head_by_path_cache[module] = _group_by_path(self.head_defs(module))
        return self.head_by_path_cache[module]

    def head_imports(self, module: str) -> dict[str, str]:
        if module not in self.head_imports_cache:
            source = self.head_source(module)
            if source is None:
                self.head_imports_cache[module] = {}
            else:
                package = self.head_packages.get(module, module.rpartition(".")[0])
                self.head_imports_cache[module] = analyze(source, package=package).imports
        return self.head_imports_cache[module]

    def is_project_module(self, module: str) -> bool:
        return (
            module in self.base_modules
            or module in self.head_modules
            or module in self.project_prefixes
        )

    def _resolve_import_spec(self, spec: str, seen: set[tuple[str, str]]) -> _Symbol | None:
        """解析导入绑定：可能是模块、模块内属性，也可能是子模块。"""
        if ":" not in spec:
            if self.is_project_module(spec):
                return _Symbol(target=spec, kind="module", fingerprint="", is_module=True)
            return None
        module_name, attr = spec.split(":", 1)
        submodule = f"{module_name}.{attr}"
        if "." not in attr and self.is_project_module(submodule):
            return _Symbol(target=submodule, kind="module", fingerprint="", is_module=True)
        return self.resolve_symbol(module_name, attr, seen)

    def resolve_symbol(
        self, module: str, path: str, seen: set[tuple[str, str]] | None = None
    ) -> _Symbol | None:
        seen = seen if seen is not None else set()
        key = (module, path)
        if key in seen or not path:
            return None
        seen.add(key)

        if module in self.base_modules:
            defs = self.base_defs(module)
            matches = [
                (kind, definition)
                for (def_path, kind), definition in defs.items()
                if def_path == path
            ]
            if matches:
                preference = [
                    "function",
                    "class",
                    "classmethod",
                    "staticmethod",
                    "value",
                    "property_get",
                    "property_set",
                    "property_delete",
                ]
                matches.sort(
                    key=lambda item: preference.index(item[0]) if item[0] in preference else 99
                )
                kind, definition = matches[0]
                return _Symbol(
                    target=f"{module}:{path}", kind=kind, fingerprint=self.fp(definition.code)
                )
            imports = self.base_imports(module)
            if path in imports:
                return self._resolve_import_spec(imports[path], seen)

        # 属性链的根可能是包名，逐段下降到项目子模块（含命名空间包）。
        if "." in path:
            head, rest = path.split(".", 1)
            submodule = f"{module}.{head}"
            if submodule in self.base_modules or submodule in self.head_modules:
                resolved = self.resolve_symbol(submodule, rest, seen)
                if resolved is not None:
                    return resolved
            if module in self.base_modules:
                spec = self.base_imports(module).get(head)
                if spec:
                    if ":" in spec:
                        import_module, base_attr = spec.split(":", 1)
                        resolved = self.resolve_symbol(import_module, f"{base_attr}.{rest}", seen)
                    else:
                        resolved = self.resolve_symbol(spec, rest, seen)
                    if resolved is not None:
                        return resolved

        candidate = f"{module}.{path}"
        if candidate in self.base_modules or candidate in self.head_modules:
            return _Symbol(target=candidate, kind="module", fingerprint="", is_module=True)
        return None

    # ---- git 范围与变化识别 ----

    def collect_changes(self) -> tuple[list[_ModuleChange], list[_Candidate]]:
        output = _git(self.repo, ["diff", "--name-status", "-M20%", self.base, self.head])
        pairs: list[tuple[str, str]] = []
        added: list[str] = []
        deleted: list[str] = []
        for line in output.splitlines():
            if not line.strip():
                continue
            parts = line.split("\t")
            status = parts[0]
            if status.startswith("R") and len(parts) >= 3:
                pairs.append((parts[1], parts[2]))
            elif status == "M" and len(parts) >= 2:
                pairs.append((parts[1], parts[1]))
            elif status == "A" and len(parts) >= 2:
                added.append(parts[1])
            elif status == "D" and len(parts) >= 2:
                deleted.append(parts[1])
            elif status.startswith("C") and len(parts) >= 3:
                added.append(parts[2])

        # git 认不出的重命名，按同名定义配对
        remaining_deleted = list(deleted)
        remaining_added = list(added)
        for add_path in list(remaining_added):
            add_name = module_name(add_path)
            if not add_name:
                continue
            add_source = _show_blob(self.repo, self.head, add_path)
            add_paths = {path for path, _kind in definitions(add_source)}
            best: tuple[int, str] | None = None
            for delete_path in remaining_deleted:
                delete_name = module_name(delete_path)
                if not delete_name:
                    continue
                delete_source = _show_blob(self.repo, self.base, delete_path)
                shared = add_paths & {path for path, _kind in definitions(delete_source)}
                if shared and (best is None or len(shared) > best[0]):
                    best = (len(shared), delete_path)
            if best is not None:
                pairs.append((best[1], add_path))
                remaining_deleted.remove(best[1])
                remaining_added.remove(add_path)

        changes: list[_ModuleChange] = []
        candidates: list[_Candidate] = []
        for old_path, new_path in pairs:
            if not old_path.endswith(".py") or not new_path.endswith(".py"):
                continue
            module = module_name(new_path)
            if not module:
                continue
            base_source = _show_blob(self.repo, self.base, old_path)
            head_source = _show_blob(self.repo, self.head, new_path)
            base_defs = definitions(base_source)
            head_defs = definitions(head_source)
            base_by_path = _group_by_path(base_defs)
            head_by_path = _group_by_path(head_defs)
            self.base_defs_cache[module] = base_defs
            self.base_by_path_cache[module] = base_by_path
            self.base_sources_cache[module] = base_source
            self.head_defs_cache[module] = head_defs
            self.head_by_path_cache[module] = head_by_path
            self.head_sources_cache[module] = head_source
            change = _ModuleChange(
                new_path=new_path,
                module=module,
                base_source=base_source,
                head_source=head_source,
                base_defs=base_defs,
                head_defs=head_defs,
                base_by_path=base_by_path,
                head_by_path=head_by_path,
            )
            changes.append(change)
            if module not in self.base_modules:
                self.base_packages[module] = (
                    module if new_path.endswith("__init__.py") else module.rpartition(".")[0]
                )
                self.base_imports_cache[module] = analyze(
                    base_source, package=self.base_packages[module]
                ).imports
            candidates.extend(self._diff_module(change))
        return changes, candidates

    def _diff_module(self, change: _ModuleChange) -> list[_Candidate]:
        found: list[_Candidate] = []
        base_paths = set(change.base_by_path)
        head_paths = set(change.head_by_path)
        added_paths = head_paths - base_paths
        removed_paths = base_paths - head_paths

        def has_changed_ancestor(path: str, changed_paths: set[str]) -> bool:
            parts = path.split(".")
            return any(".".join(parts[:depth]) in changed_paths for depth in range(1, len(parts)))

        # 新增或删除的定义无法由整函数替换表达，必须进入盲区而不是静默忽略。
        for path in sorted(added_paths):
            if not has_changed_ancestor(path, added_paths):
                self.add_uncertainty("definition_added", f"{change.module}:{path}")
        for path in sorted(removed_paths):
            if not has_changed_ancestor(path, removed_paths):
                self.add_uncertainty("definition_removed", f"{change.module}:{path}")

        for path, head_entries in change.head_by_path.items():
            base_entries = change.base_by_path.get(path, {})
            if not base_entries:
                continue
            for kind, head_def in head_entries.items():
                base_same = base_entries.get(kind)
                if base_same is not None:
                    if self.fp(base_same.code) == self.fp(head_def.code):
                        continue
                    base_def = base_same
                elif kind == "class":
                    self.add_uncertainty("class_changed", f"{change.module}:{path}")
                    continue
                elif len(base_entries) == 1 and len(head_entries) == 1:
                    base_def = next(iter(base_entries.values()))
                    # 只有普通方法类定义之间，或方法改为 property 时，基线实现才是可校验的函数源码。
                    if base_def.kind not in _METHOD_KINDS or kind not in _PATCHABLE:
                        self.add_uncertainty("definition_added", f"{change.module}:{path}[{kind}]")
                        continue
                else:
                    self.add_uncertainty("definition_added", f"{change.module}:{path}[{kind}]")
                    continue
                if kind == "value":
                    self.add_uncertainty("value_changed", f"{change.module}:{path}")
                    continue
                if kind == "class":
                    if _class_shell(base_def.code) != _class_shell(head_def.code):
                        self.add_uncertainty("class_changed", f"{change.module}:{path}")
                    continue
                if kind not in _PATCHABLE:
                    continue
                found.append(
                    _Candidate(
                        change=change,
                        path=path,
                        head=head_def,
                        base=base_def,
                        kind=kind,
                    )
                )
            for base_kind in base_entries:
                if base_kind not in head_entries:
                    self.add_uncertainty(
                        "definition_removed", f"{change.module}:{path}[{base_kind}]"
                    )
        return found


def _class_shell(code: str) -> str | None:
    """比较类结构签名，忽略方法、类属性赋值与文档字符串的细节变化。"""
    try:
        tree = ast.parse(code)
    except SyntaxError:
        return None
    node = next((stmt for stmt in tree.body if isinstance(stmt, ast.ClassDef)), None)
    if node is None:
        return None
    body: list[str] = []
    for stmt in node.body:
        if isinstance(
            stmt,
            (
                ast.FunctionDef,
                ast.AsyncFunctionDef,
                ast.ClassDef,
                ast.Assign,
                ast.AnnAssign,
                ast.Pass,
            ),
        ):
            continue
        if (
            isinstance(stmt, ast.Expr)
            and isinstance(stmt.value, ast.Constant)
            and isinstance(stmt.value.value, str)
        ):
            continue
        body.append(ast.dump(stmt, include_attributes=False))
    type_params = [
        ast.dump(param, include_attributes=False) for param in getattr(node, "type_params", [])
    ]
    return repr(
        (
            [ast.dump(decorator, include_attributes=False) for decorator in node.decorator_list],
            [ast.dump(base, include_attributes=False) for base in node.bases],
            [
                (keyword.arg, ast.dump(keyword.value, include_attributes=False))
                for keyword in node.keywords
            ],
            type_params,
            body,
        )
    )


def _value_analysis(code: str, name: str) -> tuple[set[str], set[str], tuple[Uncertainty, ...]]:
    """分析随单元打包的赋值定义：自由名、属性链与动态调用盲区。"""
    try:
        tree = ast.parse(code)
    except SyntaxError:
        return set(), set(), ()
    free: set[str] = set()
    chains: set[str] = set()
    uncertainties: dict[str, Uncertainty] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load) and node.id != name:
            free.add(node.id)
        elif isinstance(node, ast.Attribute):
            parts: list[str] = []
            current: ast.AST = node
            while isinstance(current, ast.Attribute):
                parts.append(current.attr)
                current = current.value
            if isinstance(current, ast.Name):
                parts.append(current.id)
                parts.reverse()
                chains.add(".".join(parts))
        elif isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
            uncertainty_kind = DYNAMIC_CALLS.get(node.func.id)
            if uncertainty_kind is not None and uncertainty_kind not in uncertainties:
                uncertainties[uncertainty_kind] = Uncertainty(kind=uncertainty_kind, site=name)
    return free, chains, tuple(uncertainties.values())


class _UnitBuilder:
    def __init__(
        self,
        planner: _Planner,
        candidates: list[_Candidate],
    ) -> None:
        self.planner = planner
        self.candidates = candidates
        self.candidate_by_target: dict[tuple[str, str], _Candidate] = {}
        for candidate in candidates:
            self.candidate_by_target[(candidate.target, candidate.kind)] = candidate

    def candidate_for(self, target: str, kind: str) -> _Candidate | None:
        """按目标查找候选单元：方法种类切换时候选种类与基线种类可能不同。"""
        exact = self.candidate_by_target.get((target, kind))
        if exact is not None:
            return exact
        matches = [candidate for candidate in self.candidates if candidate.target == target]
        return matches[0] if len(matches) == 1 else None

    def build(self) -> list[PatchUnit]:
        built: dict[tuple[str, str], PatchUnit | None] = {}
        for candidate in self.candidates:
            built[(candidate.target, candidate.kind)] = self._build_unit(candidate)
        # 依赖的替换单元未生成时，当前单元的替换实现会调用旧实现，必须一并跳过。
        changed = True
        while changed:
            changed = False
            available = {(unit.target, unit.kind) for unit in built.values() if unit is not None}
            for candidate in self.candidates:
                key = (candidate.target, candidate.kind)
                unit = built[key]
                if unit is None:
                    continue
                if any(
                    ref.mode == REPLACE and (ref.target, ref.kind) not in available
                    for ref in unit.references
                ):
                    logger.warning("跳过依赖未生成单元的单元：%s", candidate.target)
                    self.planner.add_uncertainty("unsupported", candidate.target)
                    built[key] = None
                    changed = True
        return [
            unit
            for candidate in self.candidates
            if (unit := built[(candidate.target, candidate.kind)]) is not None
        ]

    def _analyze_definition(
        self, definition: Definition, path: str
    ) -> tuple[set[str], set[str], tuple[Uncertainty, ...]]:
        if definition.kind in {"class", "value"}:
            if definition.kind == "class":
                analysis = analyze(definition.code)
                free: set[str] = set()
                chains: set[str] = set()
                root = path.split(".")[-1]
                for key, value in analysis.free.items():
                    if key == root or key.startswith(f"{root}."):
                        free.update(value)
                for key, value in analysis.chains.items():
                    if key == root or key.startswith(f"{root}."):
                        chains.update(value)
                return free, chains, analysis.uncertainties
            return _value_analysis(definition.code, path.split(".")[-1])
        code = payload_of(definition.code, definition.kind)
        analysis = analyze(code)
        name = path.split(".")[-1]
        key = name if name in analysis.free else (sorted(analysis.free)[0] if analysis.free else "")
        free = set(analysis.free.get(key, []))
        chains = set(analysis.chains.get(key, []))
        return free, chains, analysis.uncertainties

    def _build_unit(self, candidate: _Candidate) -> PatchUnit | None:
        change = candidate.change
        module = change.module
        refs: list[Reference] = []
        ref_keys: set[tuple[str, str, str, str]] = set()
        prelude: list[str] = []
        bundled: set[tuple[str, str, str]] = set()
        bundled_paths: set[str] = set()
        aliases: set[tuple[str, str]] = set()
        unsupported: list[bool] = [False]

        def add_ref(ref: Reference) -> None:
            key = (ref.target, ref.kind, ref.mode, ref.name)
            if key not in ref_keys:
                ref_keys.add(key)
                refs.append(ref)

        def record_analysis_uncertainties(
            items: tuple[Uncertainty, ...], *, site_module: str
        ) -> None:
            for item in items:
                site = item.site if item.site == "import *" else f"{site_module}:{item.site}"
                self.planner.add_uncertainty(item.kind, site)

        def head_definition(module_name: str, path: str, kind: str) -> Definition | None:
            entries = self.planner.head_by_path(module_name).get(path, {})
            definition = entries.get(kind)
            if definition is None and len(entries) == 1:
                definition = next(iter(entries.values()))
            return definition

        def handle_project_symbol(
            symbol: _Symbol,
            *,
            name: str,
            ctx_module: str,
            context_path: str,
        ) -> None:
            target = symbol.target
            other = self.candidate_for(target, symbol.kind)
            if other is not None:
                if other is not candidate:
                    add_ref(
                        Reference(
                            target=target,
                            kind=other.kind,
                            mode=REPLACE,
                            name=name,
                            base_fingerprint="",
                        )
                    )
                return
            if ":" in target and not symbol.is_module:
                head_module_name, attr_path = target.split(":", 1)
                head_def = head_definition(head_module_name, attr_path, symbol.kind)
                if head_def is not None and self.planner.fp(head_def.code) != symbol.fingerprint:
                    # 类、值或未单独成单元的已变定义必须按 head 源码内联，避免调用方继续使用基线旧定义。
                    bundle_definition(
                        head_module_name,
                        attr_path,
                        head_def,
                        context_path=context_path,
                        bind_name=name,
                    )
                    return
            add_ref(
                Reference(
                    target=target,
                    kind=symbol.kind,
                    mode=VERIFY,
                    name=name,
                    base_fingerprint="" if symbol.is_module else symbol.fingerprint,
                )
            )

        def bundle_definition(
            ctx_module: str,
            path: str,
            head_def: Definition,
            *,
            context_path: str,
            bind_name: str = "",
        ) -> None:
            key = (ctx_module, path, head_def.kind)
            defined_name = path.split(".")[-1]
            if key in bundled:
                if (
                    bind_name
                    and bind_name != defined_name
                    and (bind_name, defined_name) not in aliases
                ):
                    aliases.add((bind_name, defined_name))
                    bundled_paths.add(bind_name)
                    prelude.append(f"{bind_name} = {defined_name}\n")
                return
            bundled.add(key)
            bundled_paths.add(path)
            bundled_paths.add(defined_name)
            if bind_name:
                bundled_paths.add(bind_name)
            free, chains, helper_uncertainties = self._analyze_definition(head_def, path)
            record_analysis_uncertainties(helper_uncertainties, site_module=ctx_module)
            for helper_name in sorted(free):
                handle_name(
                    helper_name,
                    context_path=context_path,
                    ctx_module=ctx_module,
                )
            for chain in sorted(chains):
                handle_chain(chain, context_path=context_path, ctx_module=ctx_module)
            if head_def.kind in {"value", "class"}:
                prelude.append(head_def.code.strip("\n") + "\n")
            else:
                prelude.append(payload_of(head_def.code, head_def.kind).strip("\n") + "\n")
            if bind_name and bind_name != defined_name and (bind_name, defined_name) not in aliases:
                aliases.add((bind_name, defined_name))
                prelude.append(f"{bind_name} = {defined_name}\n")

        def handle_name(name: str, *, context_path: str, ctx_module: str) -> None:
            if not name or name in _BUILTINS or name.startswith("__funcpatch"):
                return
            if ctx_module == module and name == candidate.path and "." not in name:
                return
            head_by_path = self.planner.head_by_path(ctx_module)
            base_by_path = self.planner.base_by_path(ctx_module)
            head_entries = head_by_path.get(name, {})
            base_entries = base_by_path.get(name, {})
            if head_entries:
                head_def = next(iter(head_entries.values()))
                other = self.candidate_by_target.get((f"{ctx_module}:{name}", head_def.kind))
                if other is not None and base_entries and other.path != candidate.path:
                    handle_project_symbol(
                        _Symbol(
                            target=f"{ctx_module}:{name}",
                            kind=other.kind,
                            fingerprint=self.planner.fp(other.base.code),
                        ),
                        name=name,
                        ctx_module=ctx_module,
                        context_path=context_path,
                    )
                    return
                if not base_entries:
                    bundle_definition(
                        ctx_module, name, head_def, context_path=context_path, bind_name=name
                    )
                    return
                if head_def.kind == "value":
                    base_value = base_entries.get("value")
                    if base_value is None or self.planner.fp(base_value.code) != self.planner.fp(
                        head_def.code
                    ):
                        bundle_definition(
                            ctx_module, name, head_def, context_path=context_path, bind_name=name
                        )
                        return
                elif head_def.kind == "class":
                    base_class = base_entries.get("class")
                    if base_class is None or self.planner.fp(base_class.code) != self.planner.fp(
                        head_def.code
                    ):
                        bundle_definition(
                            ctx_module, name, head_def, context_path=context_path, bind_name=name
                        )
                        return
                elif head_def.kind in _PATCHABLE:
                    base_same = base_entries.get(head_def.kind)
                    if base_same is None or self.planner.fp(base_same.code) != self.planner.fp(
                        head_def.code
                    ):
                        bundle_definition(
                            ctx_module, name, head_def, context_path=context_path, bind_name=name
                        )
                        return
                add_ref(
                    Reference(
                        target=f"{ctx_module}:{name}",
                        kind=head_def.kind,
                        mode=VERIFY,
                        name=name,
                        base_fingerprint=self.planner.fp(head_def.code),
                    )
                )
                return
            spec = self.planner.head_imports(ctx_module).get(name)
            if spec:
                handle_import(name, spec, ctx_module=ctx_module, context_path=context_path)
                return
            self.planner.add_uncertainty("unresolved", f"{ctx_module}:{context_path}: {name}")

        def handle_import(name: str, spec: str, *, ctx_module: str, context_path: str) -> None:
            if ":" not in spec:
                add_ref(
                    Reference(
                        target=spec,
                        kind="module",
                        mode=VERIFY,
                        name=name,
                        base_fingerprint="",
                    )
                )
                return
            import_module, attr = spec.split(":", 1)
            submodule = f"{import_module}.{attr}"
            if "." not in attr and self.planner.is_project_module(submodule):
                add_ref(
                    Reference(
                        target=submodule,
                        kind="module",
                        mode=VERIFY,
                        name=name,
                        base_fingerprint="",
                    )
                )
                return
            symbol = self.planner.resolve_symbol(import_module, attr)
            if symbol is not None:
                handle_project_symbol(
                    symbol,
                    name=name,
                    ctx_module=ctx_module,
                    context_path=context_path,
                )
                return
            if self.planner.is_project_module(import_module):
                head_entries = self.planner.head_by_path(import_module).get(attr, {})
                if head_entries:
                    head_def = next(iter(head_entries.values()))
                    bundle_definition(
                        import_module,
                        attr,
                        head_def,
                        context_path=context_path,
                        bind_name=name,
                    )
                    return
                unsupported[0] = True
                self.planner.add_uncertainty("unsupported", f"{import_module}:{attr}")
                return
            add_ref(
                Reference(
                    target=f"{import_module}:{attr}",
                    kind="value",
                    mode=VERIFY,
                    name=name,
                    base_fingerprint="",
                )
            )

        def handle_chain(chain: str, *, context_path: str, ctx_module: str) -> None:
            root, _, rest = chain.partition(".")
            if not rest or root in bundled_paths:
                return
            spec = self.planner.head_imports(ctx_module).get(root)
            if spec is not None:
                if ":" in spec:
                    import_module, base_attr = spec.split(":", 1)
                    target_module = import_module
                    target_path = f"{base_attr}.{rest}"
                else:
                    target_module = spec
                    target_path = rest
                project_root = self.planner.is_project_module(target_module)
                symbol = self.planner.resolve_symbol(target_module, target_path)
                if symbol is not None:
                    other = self.candidate_for(symbol.target, symbol.kind)
                    if other is not None:
                        if other is not candidate:
                            add_ref(
                                Reference(
                                    target=other.target,
                                    kind=other.kind,
                                    mode=REPLACE,
                                    name="",
                                    base_fingerprint="",
                                )
                            )
                        return
                    if ":" in symbol.target and not symbol.is_module:
                        head_module, attr_path = symbol.target.split(":", 1)
                        head_def = head_definition(head_module, attr_path, symbol.kind)
                        if (
                            head_def is not None
                            and self.planner.fp(head_def.code) != symbol.fingerprint
                        ):
                            # 链式调用指向未单独成单元的已变定义时无法改绑模块属性，整单元跳过。
                            unsupported[0] = True
                            self.planner.add_uncertainty(
                                "unsupported", f"{ctx_module}:{context_path}: {chain}"
                            )
                            return
                    add_ref(
                        Reference(
                            target=symbol.target,
                            kind=symbol.kind,
                            mode=VERIFY,
                            name="",
                            base_fingerprint="" if symbol.is_module else symbol.fingerprint,
                        )
                    )
                elif project_root:
                    self.planner.add_uncertainty(
                        "unresolved", f"{ctx_module}:{context_path}: {chain}"
                    )
                return
            head_entries = self.planner.head_by_path(ctx_module).get(root, {})
            if not head_entries:
                return
            symbol = self.planner.resolve_symbol(ctx_module, f"{root}.{rest}")
            if symbol is not None:
                other = self.candidate_for(symbol.target, symbol.kind)
                if other is not None:
                    if other is not candidate:
                        add_ref(
                            Reference(
                                target=other.target,
                                kind=other.kind,
                                mode=REPLACE,
                                name="",
                                base_fingerprint="",
                            )
                        )
                    return
                if ":" in symbol.target and not symbol.is_module:
                    head_module, attr_path = symbol.target.split(":", 1)
                    head_def = head_definition(head_module, attr_path, symbol.kind)
                    if (
                        head_def is not None
                        and self.planner.fp(head_def.code) != symbol.fingerprint
                    ):
                        unsupported[0] = True
                        self.planner.add_uncertainty(
                            "unsupported", f"{ctx_module}:{context_path}: {chain}"
                        )
                        return
                add_ref(
                    Reference(
                        target=symbol.target,
                        kind=symbol.kind,
                        mode=VERIFY,
                        name="",
                        base_fingerprint="" if symbol.is_module else symbol.fingerprint,
                    )
                )
            else:
                self.planner.add_uncertainty("unresolved", f"{ctx_module}:{context_path}: {chain}")

        free, chains, analysis_uncertainties = self._analyze_definition(
            candidate.head, candidate.path
        )
        record_analysis_uncertainties(analysis_uncertainties, site_module=module)
        for name in sorted(free):
            handle_name(name, context_path=candidate.path, ctx_module=module)
            if unsupported[0]:
                break
        if not unsupported[0]:
            for chain in sorted(chains):
                handle_chain(chain, context_path=candidate.path, ctx_module=module)
        if unsupported[0]:
            logger.warning("跳过引用未解析项目的单元：%s", candidate.target)
            return None

        head_def = candidate.head
        if head_def.kind == "class":
            target_code = head_def.code
        else:
            target_code = payload_of(head_def.code, head_def.kind)
        payload = "".join(prelude) + target_code.strip("\n") + "\n"
        references = tuple(sorted(refs, key=lambda ref: (ref.target, ref.name, ref.kind, ref.mode)))
        return PatchUnit(
            target=candidate.target,
            kind=candidate.kind,
            payload=payload,
            base_fingerprint=self.planner.fp(candidate.base.code),
            references=references,
        )


def generate_manifest(repo: str | Path, base: str, head: str, *, owner: str) -> PatchManifest:
    """从 git commit 范围 (base, head] 生成清单。"""
    if not owner or not isinstance(owner, str):
        raise GenerationError("owner 不能为空")
    repo_path = Path(repo)
    base_sha = _rev_parse(repo_path, base)
    head_sha = _rev_parse(repo_path, head)
    if base_sha == head_sha:
        raise GenerationError("base 与 head 相同，没有可生成的变更")
    planner = _Planner(repo_path, base_sha, head_sha)
    changes, candidates = planner.collect_changes()
    builder = _UnitBuilder(planner, candidates)
    units = builder.build()
    logger.info(
        "生成 git 清单 owner=%s base=%s head=%s 模块=%d 候选=%d 单元=%d 盲区=%d",
        owner,
        base_sha[:12],
        head_sha[:12],
        len(changes),
        len(candidates),
        len(units),
        len(planner.uncertainties),
    )
    return PatchManifest(
        owner=owner,
        units=tuple(units),
        uncertainties=tuple(planner.uncertainties),
        base_commit=base_sha,
        head_commit=head_sha,
    )
