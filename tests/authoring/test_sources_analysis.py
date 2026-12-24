"""源码定义提取、装饰器清理与静态分析的边界。"""

from __future__ import annotations

import sys
import textwrap

import pytest

from funcpatch import analyze
from funcpatch.sources import definitions, payload_of, strip_patch_decorators


def test_definitions_cover_all_member_kinds_and_payload_views():
    source = """
    import math

    LIMIT = 10
    ALIAS = LIMIT

    class Ledger:
        ratio: int = 2

        @property
        def balance(self):
            return self._balance

        @balance.setter
        def balance(self, amount):
            self._balance = amount

        @balance.deleter
        def balance(self):
            del self._balance

        @classmethod
        def open(cls):
            return cls()

        @staticmethod
        def version():
            return 1

        def apply(self, value):
            return value * self.ratio

    async def refresh(rows):
        return [row for row in rows]
    """
    table = definitions(textwrap.dedent(source))
    expected = {
        ("LIMIT", "value"),
        ("ALIAS", "value"),
        ("Ledger", "class"),
        ("Ledger.ratio", "value"),
        ("Ledger.balance", "property_get"),
        ("Ledger.balance", "property_set"),
        ("Ledger.balance", "property_delete"),
        ("Ledger.open", "classmethod"),
        ("Ledger.version", "staticmethod"),
        ("Ledger.apply", "function"),
        ("refresh", "function"),
    }
    assert expected <= set(table)
    assert table[("Ledger", "class")].code.startswith("class Ledger")
    assert "@property" in table[("Ledger.balance", "property_get")].code
    assert "def refresh(rows)" in table[("refresh", "function")].code
    assert definitions("def broken(:") == {}

    assert (
        payload_of("@classmethod\ndef open(cls):\n    return cls()\n", "classmethod")
        == "def open(cls):\n    return cls()\n"
    )
    assert (
        payload_of("@staticmethod\ndef version():\n    return 1\n", "staticmethod")
        == "def version():\n    return 1\n"
    )
    setter = payload_of(
        "@balance.setter\ndef balance(self, amount):\n    self._balance = amount\n",
        "property_set",
    )
    assert "@balance.setter" not in setter
    assert setter == "def balance(self, amount):\n    self._balance = amount\n"
    deleter = payload_of(
        "@balance.deleter\ndef balance(self):\n    del self._balance\n", "property_delete"
    )
    assert "@balance.deleter" not in deleter
    assert payload_of("@trace\ndef apply(self):\n    pass\n", "function").startswith("@trace")

    patch_imports = {"patch": "funcpatch:patch", "mock": "unittest.mock"}
    cleaned = strip_patch_decorators(
        "@patch('shop:value', owner='x')\n@trace\ndef value():\n    return 1\n",
        patch_imports,
    )
    assert "@trace" in cleaned
    assert "@patch" not in cleaned
    kept_expression = strip_patch_decorators("@registry[0]\ndef f():\n    pass\n", patch_imports)
    assert "@registry[0]" in kept_expression
    mock_patch = strip_patch_decorators(
        "@mock.patch('target')\ndef value():\n    return 1\n", patch_imports
    )
    assert "@mock.patch('target')" in mock_patch
    qualified = strip_patch_decorators(
        "@funcpatch.patch('target', owner='x')\ndef value():\n    return 1\n",
        {"funcpatch": "funcpatch"},
    )
    assert "funcpatch.patch" not in qualified
    aliased = strip_patch_decorators(
        "@fp_patch('target', owner='x')\ndef value():\n    return 1\n",
        {"fp_patch": "funcpatch:patch"},
    )
    assert "fp_patch" not in aliased
    unbound = strip_patch_decorators(
        "@patch('target')\ndef value():\n    return 1\n",
        {"mock": "unittest.mock"},
    )
    assert "@patch('target')" in unbound


def test_analysis_resolves_scopes_without_counting_locals_as_dependencies():
    source = """
    def helper(x):
        return x

    def compute(helper, rows):
        cache = {}
        total = 0
        for item in rows:
            total += helper(item) + rate
        def nested(extra):
            nonlocal total
            return total + extra + bonus
        with open(path) as handle:
            data = handle.read()
        try:
            result = [nested(index) for index in range(limit) if keep(index)]
        except ValueError as exc:
            result = str(exc)
        flag = bool(cache)
        counter = 1
        counter += step
        return result + data + unknown + len(rows)

    class Service(Base):
        SEED: int = LIMIT
        def run(self, value):
            return value + helper_name
    """
    analysis = analyze(textwrap.dedent(source))

    assert analysis.free["helper"] == []
    assert set(analysis.free["compute"]) == {
        "rate",
        "open",
        "path",
        "range",
        "limit",
        "keep",
        "ValueError",
        "str",
        "bool",
        "step",
        "unknown",
        "len",
        "bonus",
    }
    assert set(analysis.free["Service"]) >= {"Base", "LIMIT"}
    assert set(analysis.free["Service.run"]) == {"helper_name"}


def test_analysis_covers_annotations_closures_nested_imports_and_targets():
    source = textwrap.dedent(
        """
        from ...too_deep import deep_name
        from . import sibling
        if flag:
            import branch_mod
        with ctx() as handle:
            for row in rows:
                while guard:
                    import loop_mod

        def advanced(
            first: AnnoType,
            /,
            *extra: ExtraType,
            option: OptionType = default_option,
            **kwargs: KwType,
        ) -> ReturnType:
            global counter
            counter += 1
            total: TotalType = start_value
            (left, *rest) = pair
            obj.attr = source_obj
            table[key] = value
            data = [item for item in items if predicate(item)]
            mapping = {key_expr: value_expr for key_expr in keys}
            generated = (lambda arg=default_lambda: arg + captured)()
            if (bound := compute()):
                try:
                    risky()
                except Failure as exc:
                    handle_err(exc)
                except Exception:
                    fallback()
                else:
                    orelse()
                finally:
                    cleanup()
            counter += increment
            return helper() + extra_name + option + kwargs

        class Outer:
            class Inner:
                def method(self):
                    return outer_name

            attribute: AttrType = attr_value
        """
    )

    analysis = analyze(source, package="pkg")
    assert analysis.imports["deep_name"] == "too_deep:deep_name"
    assert analysis.imports["sibling"] == "pkg.sibling"
    assert analysis.imports["branch_mod"] == "branch_mod"
    assert analysis.imports["loop_mod"] == "loop_mod"
    assert set(analysis.free["advanced"]) >= {
        "AnnoType",
        "ExtraType",
        "OptionType",
        "default_option",
        "KwType",
        "ReturnType",
        "counter",
        "start_value",
        "TotalType",
        "pair",
        "source_obj",
        "key",
        "value",
        "items",
        "predicate",
        "keys",
        "default_lambda",
        "captured",
        "compute",
        "Failure",
        "risky",
        "handle_err",
        "fallback",
        "orelse",
        "cleanup",
        "increment",
        "helper",
        "extra_name",
        "obj",
        "table",
        "value_expr",
    }
    assert not {
        "first",
        "extra",
        "option",
        "kwargs",
        "total",
        "left",
        "rest",
        "data",
        "mapping",
        "generated",
        "bound",
        "exc",
        "item",
        "key_expr",
        "arg",
    } & set(analysis.free["advanced"])
    assert analysis.free["Outer.Inner.method"] == ["outer_name"]
    assert set(analysis.free["Outer"]) >= {"AttrType", "attr_value", "outer_name"}


def test_analysis_collects_imports_chains_and_dynamic_blind_spots():
    source = """
    import json
    import pkg.tools as tools
    from .helpers import shape, other as alias
    from . import nested
    from wildcard_mod import *
    if flag:
        import conditional as cond
    try:
        from .fallback import alt
    except ImportError:
        pass

    def probe(data):
        obj = getattr(data, "x")
        eval("1 + 1")
        exec("pass")
        __import__("os")
        return tools.run(data) + shape(data) + nested.fn(data) + host.system()
    """
    analysis = analyze(textwrap.dedent(source), package="svc.domain")

    assert analysis.imports["json"] == "json"
    assert analysis.imports["tools"] == "pkg.tools"
    assert analysis.imports["shape"] == "svc.domain.helpers:shape"
    assert analysis.imports["alias"] == "svc.domain.helpers:other"
    assert analysis.imports["nested"] == "svc.domain.nested"
    assert analysis.imports["cond"] == "conditional"
    assert analysis.imports["alt"] == "svc.domain.fallback:alt"
    assert {"tools", "shape", "nested", "host", "getattr", "eval", "exec"} <= set(
        analysis.free["probe"]
    )
    assert {"tools.run", "nested.fn", "host.system"} <= set(analysis.chains["probe"])

    blind_spots = {(item.kind, item.site) for item in analysis.uncertainties}
    assert ("import_star", "import *") in blind_spots
    assert ("getattr", "probe") in blind_spots
    assert ("eval", "probe") in blind_spots
    assert ("exec", "probe") in blind_spots
    assert ("dynamic_import", "probe") in blind_spots


def test_analysis_handles_match_patterns_guards_and_captures():
    source = textwrap.dedent(
        """
        def probe(subject):
            match subject:
                case Point(x=px, y=py) if guard(px, py):
                    return fallback(px, py)
                case [first, *rest]:
                    return first + rest_count + len(rest)
                case {"k": value, **others}:
                    return value + flag
                case _:
                    return 0
        """
    )
    analysis = analyze(source)
    assert set(analysis.free["probe"]) == {
        "Point",
        "guard",
        "fallback",
        "rest_count",
        "len",
        "flag",
    }
    assert not {
        "subject",
        "px",
        "py",
        "first",
        "rest",
        "value",
        "others",
    } & set(analysis.free["probe"])


@pytest.mark.skipif(sys.version_info < (3, 11), reason="except* 需要 Python 3.11+")
def test_analysis_handles_except_star():
    source = textwrap.dedent(
        """
        def bulk(items):
            try:
                for item in items:
                    handle(item)
            except* ValueError as errors:
                recover(errors)
            return finish()
        """
    )
    analysis = analyze(source)
    assert set(analysis.free["bulk"]) == {
        "handle",
        "ValueError",
        "recover",
        "finish",
    }
