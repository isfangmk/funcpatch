"""运行时注册表：应用、原子失败、占用冲突、别名重绑与回滚。"""

from __future__ import annotations

import sys
import threading

import pytest

from funcpatch import (
    ConflictError,
    PatchManifest,
    PatchRejectedError,
    PatchUnit,
    Reference,
    Registry,
    claim_key,
    claims_snapshot,
    clear_claim,
    fingerprint,
)
from tests.harness import declared_manifest, strict_registry


def _unit(
    target: str,
    payload: str,
    fingerprint_value: str,
    references: tuple[Reference, ...] = (),
) -> PatchUnit:
    return PatchUnit(
        target=target,
        kind="function",
        payload=payload,
        base_fingerprint=fingerprint_value,
        references=references,
    )


def test_apply_revert_and_claim_helpers(lab):
    lab.write("rt_calc", "def double(x):\n    return x * 2\n")
    module = lab.load("rt_calc")
    original = module.double
    manifest = PatchManifest(
        owner="runtime",
        units=(
            _unit(
                "rt_calc:double",
                "def double(x):\n    return x + 100\n",
                fingerprint("def double(x):\n    return x * 2\n"),
            ),
        ),
    )
    registry = strict_registry(manifest)

    assert registry.applied_targets == ()
    assert registry.apply()
    assert registry.is_applied("rt_calc:double")
    assert not registry.is_applied("rt_calc:double", "property_get")
    assert registry.applied_targets == ("rt_calc:double",)
    assert module.double(4) == 104
    assert claims_snapshot() == {"rt_calc:double": "runtime"}

    assert claim_key("rt_calc:double") == "rt_calc:double"
    assert claim_key("rt_calc:Card.value", "property_get") == "rt_calc:Card.value#property_get"
    assert clear_claim("missing:target") is False
    assert clear_claim("rt_calc:double") is True
    assert claims_snapshot() == {}

    assert registry.revert_all() == 1
    assert module.double is original
    assert module.double(4) == 8
    assert registry.revert_all() == 0
    assert claims_snapshot() == {}


def test_top_level_replacement_rebinds_import_aliases(lab):
    lab.write("rt_alias_core", "def compute(x):\n    return x + 1\n")
    lab.write("rt_alias_consumer", "from rt_alias_core import compute\n")
    core = lab.load("rt_alias_core")
    consumer = lab.load("rt_alias_consumer")
    original = core.compute
    assert consumer.compute(3) == 4

    manifest = PatchManifest(
        owner="alias-owner",
        units=(
            _unit(
                "rt_alias_core:compute",
                "def compute(x):\n    return x * 5\n",
                fingerprint("def compute(x):\n    return x + 1\n"),
            ),
        ),
    )
    registry = strict_registry(manifest)
    assert registry.apply()
    assert core.compute(3) == 15
    assert consumer.compute(3) == 15
    assert registry.revert_all() == 1
    assert core.compute is original
    assert consumer.compute is original
    assert consumer.compute(3) == 4


def test_apply_is_atomic_and_can_retry_after_failure(lab):
    lab.write("rt_atomic", "def first(x):\n    return x\n\ndef second(x):\n    return x + 1\n")
    module = lab.load("rt_atomic")
    manifest = PatchManifest(
        owner="atomic",
        units=(
            _unit(
                "rt_atomic:first",
                "def first(x):\n    return x * 10\n",
                fingerprint("def first(x):\n    return x\n"),
            ),
            _unit(
                "rt_atomic:second",
                "def second(x):\n    return x * 10\n",
                fingerprint("def second(x):\n    return x - 1\n"),
            ),
        ),
    )
    registry = strict_registry(manifest)
    with pytest.raises(PatchRejectedError, match="基线漂移"):
        registry.apply()
    assert module.first(2) == 2
    assert registry.applied_targets == ()
    assert claims_snapshot() == {}

    lenient = Registry(manifest, strict=False)
    assert lenient.apply() is False
    assert lenient.apply() is False
    assert module.first(2) == 2
    assert claims_snapshot() == {}

    # 失败不缓存：修复基线并重新加载模块后，同一注册表可以成功重试。
    lab.write("rt_atomic", "def first(x):\n    return x\n\ndef second(x):\n    return x - 1\n")
    fixed = lab.load("rt_atomic")
    assert registry.apply()
    assert fixed.first(2) == 20
    assert fixed.second(2) == 20
    assert registry.applied_targets == ("rt_atomic:first", "rt_atomic:second")
    assert registry.revert_all() == 2
    assert fixed.first(2) == 2
    assert fixed.second(2) == 1
    assert claims_snapshot() == {}


def test_conflicting_registries_cannot_claim_same_target(lab):
    lab.write("rt_conflict", "def value():\n    return 1\n")
    module = lab.load("rt_conflict")
    base = fingerprint("def value():\n    return 1\n")
    first_manifest = PatchManifest(
        owner="alpha",
        units=(_unit("rt_conflict:value", "def value():\n    return 2\n", base),),
    )
    second_manifest = PatchManifest(
        owner="beta",
        units=(_unit("rt_conflict:value", "def value():\n    return 3\n", base),),
    )

    first = strict_registry(first_manifest)
    assert first.apply()
    assert claims_snapshot() == {"rt_conflict:value": "alpha"}
    second = strict_registry(second_manifest)
    with pytest.raises(ConflictError, match="已被其它清单占用"):
        second.apply()
    assert module.value() == 2

    assert first.revert_all() == 1
    assert claims_snapshot() == {}
    assert second.apply()
    assert module.value() == 3
    assert second.revert_all() == 1
    assert module.value() == 1
    assert claims_snapshot() == {}


def test_module_filter_allows_incremental_application(lab):
    lab.write("rt_filter_a", "def value():\n    return 1\n")
    lab.write("rt_filter_b", "def value():\n    return 2\n")
    module_a = lab.load("rt_filter_a")
    module_b = lab.load("rt_filter_b")
    manifest = PatchManifest(
        owner="filter",
        units=(
            _unit(
                "rt_filter_a:value",
                "def value():\n    return 10\n",
                fingerprint("def value():\n    return 1\n"),
            ),
            _unit(
                "rt_filter_b:value",
                "def value():\n    return 20\n",
                fingerprint("def value():\n    return 2\n"),
            ),
        ),
    )
    registry = strict_registry(manifest)

    assert registry.apply({"rt_filter_a"})
    assert module_a.value() == 10
    assert module_b.value() == 2
    assert registry.applied_targets == ("rt_filter_a:value",)
    assert registry.apply() is True
    assert module_b.value() == 20
    assert registry.apply() is True
    assert registry.applied_targets == ("rt_filter_a:value", "rt_filter_b:value")
    assert registry.revert_all() == 2
    assert module_a.value() == 1
    assert module_b.value() == 2


def test_runtime_rejections_for_owner_reference_and_source_errors(lab):
    lab.write(
        "rt_dep",
        """
        def rate():
            return 2

        def apply(x):
            return x * rate()
        """,
    )
    lab.load("rt_dep")
    apply_fp = fingerprint("def apply(x):\n    return x * rate()\n")
    rate_fp = fingerprint("def rate():\n    return 2\n")

    drifted = PatchManifest(
        owner="o",
        units=(
            _unit(
                "rt_dep:apply",
                "def apply(x):\n    return x * rate()\n",
                apply_fp,
                (Reference("rt_dep:rate", "function", "verify", "rate", "stale-fp"),),
            ),
        ),
    )
    with pytest.raises(PatchRejectedError, match="依赖漂移 rt_dep:rate"):
        strict_registry(drifted).apply()
    assert claims_snapshot() == {}

    unknown_mode = PatchManifest(
        owner="o",
        units=(
            _unit(
                "rt_dep:apply",
                "def apply(x):\n    return x * rate()\n",
                apply_fp,
                (Reference("rt_dep:rate", "function", "bogus", "rate", ""),),
            ),
        ),
    )
    with pytest.raises(PatchRejectedError, match="未知引用模式"):
        strict_registry(unknown_mode).apply()

    mismatch = PatchManifest(
        owner="north",
        units=(
            _unit(
                "rt_dep:apply",
                "def apply(x):\n    return x\n",
                apply_fp,
            ),
        ),
    )
    with pytest.raises(PatchRejectedError, match="owner 未命中"):
        strict_registry(mismatch, selected_owner="south").apply()
    with pytest.raises(PatchRejectedError, match="清单缺少 owner"):
        strict_registry(PatchManifest(owner="")).apply()

    unreadable = PatchManifest(
        owner="o",
        units=(_unit("builtins:len", "def len(x):\n    return 0\n", "unused"),),
    )
    with pytest.raises(PatchRejectedError, match="源码不可读取"):
        strict_registry(unreadable).apply()

    valid = PatchManifest(
        owner="o",
        units=(
            _unit(
                "rt_dep:rate",
                "def rate():\n    return 5\n",
                rate_fp,
            ),
        ),
    )
    registry = strict_registry(valid)
    assert registry.apply()
    registry.revert_all()
    assert claims_snapshot() == {}


def test_replace_reference_and_original_recursion(lab):
    lab.write(
        "rt_chain_core",
        """
        def base(x):
            return x + 1

        def upper(x):
            return base(x) * 2
        """,
    )
    lab.write(
        "rt_chain_plugin",
        """
        from funcpatch import patch

        @patch("rt_chain_core:base", owner="team")
        def base(x):
            return __funcpatch_original__(x) + 10

        @patch("rt_chain_core:upper", owner="team")
        def upper(x):
            return base(x) + 1
        """,
    )
    core = lab.load("rt_chain_core")
    plugin = lab.load("rt_chain_plugin")
    manifest = declared_manifest(plugin, owner="team")
    upper_unit = manifest.unit_for("rt_chain_core:upper")
    assert upper_unit is not None
    assert any(
        ref.target == "rt_chain_core:base" and ref.mode == "replace"
        for ref in upper_unit.references
    )
    assert core.base(1) == 2
    assert core.upper(1) == 4

    registry = strict_registry(manifest)
    assert registry.apply()
    assert core.base(1) == 12
    assert core.upper(1) == 13
    assert registry.revert_all() == 2
    assert core.base(1) == 2
    assert core.upper(1) == 4


def test_apply_static_validation_precedes_target_import():
    manifest = PatchManifest(
        owner="o",
        units=(
            PatchUnit(
                target="never_imported_mod_xyz:fn",
                kind="unknown",
                payload="def fn():\n    return 1\n",
                base_fingerprint="fp",
            ),
        ),
    )
    registry = strict_registry(manifest)
    with pytest.raises(PatchRejectedError, match="清单校验失败"):
        registry.apply()
    assert "never_imported_mod_xyz" not in sys.modules
    assert claims_snapshot() == {}


def test_apply_uses_target_future_annotations(lab):
    lab.write(
        "rt_future",
        """
        from __future__ import annotations


        def compute(value: Later) -> Later:
            return value
        """,
    )
    module = lab.load("rt_future")
    manifest = PatchManifest(
        owner="future",
        units=(
            _unit(
                "rt_future:compute",
                "def compute(value: Later) -> Later:\n    return [value]\n",
                fingerprint("def compute(value: Later) -> Later:\n    return value\n"),
            ),
        ),
    )
    registry = strict_registry(manifest)
    assert registry.apply()
    assert module.compute(3) == [3]
    assert module.compute.__annotations__ == {"value": "Later", "return": "Later"}
    assert registry.revert_all() == 1
    assert module.compute(3) == 3


def test_write_failure_rolls_back_target_aliases_and_claims(lab):
    lab.write(
        "rt_rollback",
        """
        class _BlockingMeta(type):
            blocked = ""

            def __setattr__(cls, name, value):
                if name == cls.blocked:
                    raise RuntimeError("write blocked")
                super().__setattr__(name, value)

        class Target(metaclass=_BlockingMeta):
            def first(self):
                return 1

            def second(self):
                return 2

        def compute(x):
            return x + 1
        """,
    )
    lab.write("rt_rollback_consumer", "from rt_rollback import compute\n")
    module = lab.load("rt_rollback")
    consumer = lab.load("rt_rollback_consumer")
    original_compute = module.compute
    assert consumer.compute is original_compute
    module.Target.blocked = "second"

    manifest = PatchManifest(
        owner="rollback",
        units=(
            PatchUnit(
                target="rt_rollback:compute",
                kind="function",
                payload="def compute(x):\n    return x + 10\n",
                base_fingerprint=fingerprint("def compute(x):\n    return x + 1\n"),
            ),
            PatchUnit(
                target="rt_rollback:Target.second",
                kind="function",
                payload="def second(self):\n    return 20\n",
                base_fingerprint=fingerprint("def second(self):\n    return 2\n"),
            ),
        ),
    )
    registry = strict_registry(manifest)
    with pytest.raises(PatchRejectedError, match="写入失败"):
        registry.apply()
    assert module.compute is original_compute
    assert consumer.compute is original_compute
    assert module.Target().second() == 2
    assert registry.applied_targets == ()
    assert claims_snapshot() == {}


def test_method_can_call_same_named_replaced_module_function(lab):
    lab.write(
        "rt_same_name",
        """
        def load(x):
            return x + 1

        class Service:
            def load(self, x):
                return load(x) + 1
        """,
    )
    module = lab.load("rt_same_name")
    manifest = PatchManifest(
        owner="same-name",
        units=(
            _unit(
                "rt_same_name:load",
                "def load(x):\n    return x + 5\n",
                fingerprint("def load(x):\n    return x + 1\n"),
            ),
            _unit(
                "rt_same_name:Service.load",
                "def load(self, x):\n    return load(x) * 10\n",
                fingerprint("def load(self, x):\n    return load(x) + 1\n"),
                (Reference("rt_same_name:load", "function", "replace", "load", ""),),
            ),
        ),
    )
    registry = strict_registry(manifest)
    assert registry.apply()
    assert module.load(2) == 7
    assert module.Service().load(2) == 70
    assert registry.revert_all() == 2
    assert module.load(2) == 3
    assert module.Service().load(2) == 4


def test_top_level_replacement_rebinds_captured_references(lab):
    source = """
def compute(x):
    return x + 1

alias = compute


def with_default(callback=compute):
    return callback(10)


def make_closure():
    captured = compute

    def call(x):
        return captured(x)

    return call


closure = make_closure()


class Holder:
    direct = compute
    static = staticmethod(compute)
"""
    lab.write("rt_capture", source)
    module = lab.load("rt_capture")
    manifest = PatchManifest(
        owner="capture-owner",
        units=(
            _unit(
                "rt_capture:compute",
                "def compute(x):\n    return x * 2\n",
                fingerprint("def compute(x):\n    return x + 1\n"),
            ),
        ),
    )
    registry = strict_registry(manifest)
    assert registry.apply()
    assert module.compute(3) == 6
    assert module.alias(3) == 6
    assert module.with_default() == 20
    assert module.closure(3) == 6
    assert module.Holder.direct(3) == 6
    assert module.Holder.static(3) == 6

    assert registry.revert_all() == 1
    assert module.compute(3) == 4
    assert module.alias(3) == 4
    assert module.with_default() == 11
    assert module.closure(3) == 4
    assert module.Holder.direct(3) == 4
    assert module.Holder.static(3) == 4


def test_failed_incremental_apply_keeps_applied_replace_bindings(lab):
    lab.write(
        "rt_rebind_a",
        """
        from rt_rebind_b import value


        def combine(x):
            return value(x) + 1
        """,
    )
    lab.write("rt_rebind_b", "def value(x):\n    return x * 2\n")
    lab.write(
        "rt_rebind_c",
        """
        class _BlockingMeta(type):
            def __setattr__(cls, name, value):
                if name == "blocked":
                    raise RuntimeError("write blocked")
                super().__setattr__(name, value)


        class Target(metaclass=_BlockingMeta):
            def blocked(self):
                return 1
        """,
    )
    module_a = lab.load("rt_rebind_a")
    module_b = lab.load("rt_rebind_b")
    lab.load("rt_rebind_c")

    manifest = PatchManifest(
        owner="rebind",
        units=(
            _unit(
                "rt_rebind_a:combine",
                "def combine(x):\n    return value(x) + 100\n",
                fingerprint("def combine(x):\n    return value(x) + 1\n"),
                (Reference("rt_rebind_b:value", "function", "replace", "value", ""),),
            ),
            _unit(
                "rt_rebind_b:value",
                "def value(x):\n    return x * 10\n",
                fingerprint("def value(x):\n    return x * 2\n"),
            ),
            _unit(
                "rt_rebind_c:Target.blocked",
                "def blocked(self):\n    return 2\n",
                fingerprint("def blocked(self):\n    return 1\n"),
            ),
        ),
    )
    registry = strict_registry(manifest)
    assert registry.apply({"rt_rebind_a"})
    assert module_a.combine(3) == 106

    with pytest.raises(PatchRejectedError, match="写入失败"):
        registry.apply({"rt_rebind_b", "rt_rebind_c"})
    assert module_b.value(3) == 6
    assert module_a.combine(3) == 106
    assert registry.applied_targets == ("rt_rebind_a:combine",)
    assert claims_snapshot() == {"rt_rebind_a:combine": "rebind"}
    assert registry.revert_all() == 1
    assert module_a.combine(3) == 7


def test_concurrent_registries_compete_and_retry_after_release(lab):
    lab.write("rt_race", "def value():\n    return 1\n")
    module = lab.load("rt_race")
    base = fingerprint("def value():\n    return 1\n")
    manifests = {
        "alpha": PatchManifest(
            owner="alpha",
            units=(_unit("rt_race:value", "def value():\n    return 2\n", base),),
        ),
        "beta": PatchManifest(
            owner="beta",
            units=(_unit("rt_race:value", "def value():\n    return 3\n", base),),
        ),
    }
    expected = {"alpha": 2, "beta": 3}
    registries = {owner: strict_registry(manifest) for owner, manifest in manifests.items()}
    barrier = threading.Barrier(2)
    results: dict[str, bool] = {}
    errors: dict[str, Exception] = {}

    def worker(owner: str) -> None:
        barrier.wait()
        try:
            results[owner] = registries[owner].apply()
        except Exception as exc:
            errors[owner] = exc

    threads = [threading.Thread(target=worker, args=(owner,)) for owner in registries]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert len(results) == 1 and len(errors) == 1
    winner = next(iter(results))
    loser = next(iter(errors))
    assert isinstance(errors[loser], ConflictError)
    assert module.value() == expected[winner]
    assert claims_snapshot() == {"rt_race:value": winner}

    assert registries[winner].revert_all() == 1
    assert module.value() == 1
    assert claims_snapshot() == {}
    assert registries[loser].apply()
    assert module.value() == expected[loser]
    assert registries[loser].revert_all() == 1


def test_registry_lock_serializes_parallel_apply(lab):
    lab.write("rt_parallel", "def value():\n    return 1\n")
    module = lab.load("rt_parallel")
    manifest = PatchManifest(
        owner="parallel",
        units=(
            _unit(
                "rt_parallel:value",
                "def value():\n    return 2\n",
                fingerprint("def value():\n    return 1\n"),
            ),
        ),
    )
    registry = strict_registry(manifest)
    barrier = threading.Barrier(2)
    results: list[bool] = []

    def worker() -> None:
        barrier.wait()
        results.append(registry.apply())

    threads = [threading.Thread(target=worker) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert results == [True, True]
    assert registry.applied_targets == ("rt_parallel:value",)
    assert module.value() == 2
    assert registry.revert_all() == 1
    assert module.value() == 1
