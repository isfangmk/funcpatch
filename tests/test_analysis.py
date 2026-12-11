"""静态分析与指纹：边界场景的行为。"""

from __future__ import annotations

from funcpatch import analyze, fingerprint
from funcpatch.sources import definitions, payload_of, strip_patch_decorators


def names(source: str, path: str) -> set[str]:
    return set(analyze(source).free[path])


def test_params_and_locals_are_not_dependencies():
    source = (
        "def helper(x):\n    return x\n\n"
        "def compute(helper, y):\n"
        "    total = helper + y\n"
        "    for item in items:\n"
        "        total += item\n"
        "    with open(path) as handle:\n"
        "        total += len(handle.read())\n"
        "    try:\n"
        "        pass\n"
        "    except ValueError as exc:\n"
        "        total += str(exc)\n"
        "    return total + helper\n"
    )
    # 参数与局部名遮蔽了同名全局；只有 items / open / path / len / ValueError / str 是外部名字
    assert names(source, "compute") == {"items", "open", "path", "len", "ValueError", "str"}


def test_nested_function_and_comprehension_scopes():
    source = (
        "def compute(rows):\n"
        "    def inner(v):\n"
        "        return scale(v) + rows\n"
        "    return [inner(r) + factor for r in rows if keep(r)]\n"
    )
    assert names(source, "compute") == {"scale", "factor", "keep"}


def test_decorators_and_defaults_are_dependencies():
    source = "@register(name=LABEL)\ndef compute(x=DEFAULT):\n    return x\n"
    assert names(source, "compute") == {"register", "LABEL", "DEFAULT"}


def test_read_before_assignment_is_a_dependency():
    source = (
        "def compute():\n    return helper()\n\ndef helper():\n    helper = 1\n    return helper\n"
    )
    # 外层 compute 引用 helper；helper 内部把 helper 赋值为局部，不算外部引用
    assert names(source, "compute") == {"helper"}
    assert names(source, "helper") == set()


def test_global_declaration_is_a_dependency():
    source = "COUNT = 0\n\ndef bump():\n    global COUNT\n    COUNT += 1\n"
    assert names(source, "bump") == {"COUNT"}


def test_class_body_and_methods():
    source = (
        "class Service(Base):\n"
        "    limit = LIMIT\n\n"
        "    def process(self, x):\n"
        "        return helper(x) + self.limit\n\n"
        "    @classmethod\n"
        "    def build(cls):\n"
        "        return cls(SEED)\n"
    )
    analysis = analyze(source)
    # 整个类随单元部署时，方法体引用的名字也是这个类的依赖
    assert set(analysis.free["Service"]) == {"Base", "LIMIT", "helper", "SEED", "classmethod"}
    # 方法体看不到类作用域的 limit；self.limit 在调用时解析
    assert set(analysis.free["Service.process"]) == {"helper"}
    # 装饰器在类作用域求值；内置名由规划层过滤，这里如实报告
    assert set(analysis.free["Service.build"]) == {"SEED", "classmethod"}
    # self 是参数：self.limit 在调用时解析，不产生需要绑定的外部引用
    assert "Service.process" not in analysis.chains


def test_imports_and_attribute_chains():
    source = (
        "import os\n"
        "from app.helpers import scale as sc\n"
        "from . import tools\n\n"
        "def compute(x):\n"
        "    return sc(x) + tools.run(x) + os.getcwd() + Config.debug\n"
    )
    analysis = analyze(source, package="app.core")
    assert analysis.imports == {
        "os": "os",
        "sc": "app.helpers:scale",
        "tools": "app.core.tools",  # from . import tools 导入的是子模块
    }
    assert set(analysis.free["compute"]) == {"sc", "tools", "os", "Config"}
    assert set(analysis.chains["compute"]) == {"tools.run", "os.getcwd", "Config.debug"}


def test_imports_wrapped_in_try_are_module_level():
    """`try: import x except ImportError` 是可选依赖的常见写法，不能漏掉。"""
    source = (
        "try:\n"
        "    from mtcnnruntime import MTCNN\n"
        "except ImportError:\n"
        "    raise ImportError('请先安装')\n\n"
        "def detect(x):\n"
        "    return MTCNN()(x)\n"
    )
    analysis = analyze(source)
    assert analysis.imports["MTCNN"] == "mtcnnruntime:MTCNN"
    assert set(analysis.free["detect"]) == {"MTCNN"}


def test_imports_wrapped_in_if_are_module_level():
    source = (
        "if sys.version_info >= (3, 11):\n"
        "    import tomllib as toml\n"
        "else:\n"
        "    import tomli as toml\n\n"
        "def load(path):\n"
        "    return toml.load(path)\n"
    )
    # 两个分支都登记，后者按源码顺序覆盖前者——同名的选择性导入必然如此。
    assert analyze(source).imports["toml"] in {"tomllib", "tomli"}


def test_package_init_uses_itself_as_package():
    """包的 __init__.py 自身就是相对导入的基准，不能再取上一级。"""
    source = "from .creator import IDCreator\n\n__all__ = ['IDCreator']\n"
    analysis = analyze(source, package="hivision")
    assert analysis.imports["IDCreator"] == "hivision.creator:IDCreator"


def test_uncertainties():
    source = (
        "from app import *\n\n"
        "def compute(x):\n"
        "    return getattr(x, name) + eval(expr) + __import__(mod).f()\n"
    )
    kinds = {(u.kind, u.site) for u in analyze(source).uncertainties}
    assert ("import_star", "import *") in kinds
    assert ("getattr", "compute") in kinds
    assert ("eval", "compute") in kinds
    assert ("dynamic_import", "compute") in kinds


def test_fingerprint_ignores_indent_of_multi_line_string_literal():
    """函数体中间的裸字符串：外层缩进不同不应让指纹不同。

    清单生成期用 LibCST 输出单个定义（def 在行首），运行期 inspect.getsource
    带类内缩进；若字符串内容的缩进不归一化，同一份实现会算出两个指纹。
    """
    from_libcst = (
        "def __init__(self, value):\n"
        "    self.value = value\n"
        '    """\n'
        "    仅换底时为 None\n"
        '    """\n'
    )
    from_inspect = "".join(f"    {line}\n" if line else "\n" for line in from_libcst.splitlines())
    assert fingerprint(from_libcst) == fingerprint(from_inspect)
    # 文字真的变了仍然要能区分
    changed = from_libcst.replace("仅换底时为 None", "换了说法")
    assert fingerprint(from_libcst) != fingerprint(changed)


def test_fingerprint_ignores_formatting_and_docstring():
    a = "def f(x):\n    return x + 1\n"
    b = 'def f(x):\n    """说明。"""\n    # 注释\n    return  x+1\n'
    c = "def f(x):\n    return x + 2\n"
    assert fingerprint(a) == fingerprint(b)
    assert fingerprint(a) != fingerprint(c)
    # 解析不了的源码按原文本比对：只差格式也判为不同
    assert fingerprint("def f(x:") != fingerprint("def f(x) ")
    assert len(fingerprint("def f(x:")) == 16


def test_definitions_cover_kinds():
    source = (
        "VALUE = 1\n"
        "ANNOTATED: int = 2\n\n"
        "def fn():\n    pass\n\n"
        "class K:\n"
        "    attr = 1\n"
        "    @property\n"
        "    def p(self):\n        return 1\n\n"
        "    @p.setter\n"
        "    def p(self, v):\n        pass\n\n"
        "    @p.deleter\n"
        "    def p(self):\n        pass\n\n"
        "    @classmethod\n"
        "    def c(cls):\n        pass\n\n"
        "    @staticmethod\n"
        "    def s():\n        pass\n"
    )
    table = definitions(source)
    assert set(table) == {
        ("VALUE", "value"),
        ("ANNOTATED", "value"),
        ("fn", "function"),
        ("K", "class"),
        ("K.attr", "value"),
        ("K.p", "property_get"),
        ("K.p", "property_set"),
        ("K.p", "property_delete"),
        ("K.c", "classmethod"),
        ("K.s", "staticmethod"),
    }
    assert table[("K.p", "property_set")].code.startswith("@p.setter")


def test_payload_strips_property_decorators():
    source = "class K:\n    @property\n    def p(self):\n        return 1\n\n    @p.setter\n    def p(self, v):\n        self._v = v\n"
    table = definitions(source)
    getter = payload_of(table[("K.p", "property_get")].code, "property_get")
    setter = payload_of(table[("K.p", "property_set")].code, "property_set")
    assert getter == "def p(self):\n    return 1\n"
    assert setter == "def p(self, v):\n    self._v = v\n"


def test_lambda_has_its_own_scope():
    """lambda 的 body 是单个表达式，参数遮蔽外层同名名字。"""
    analysis = analyze("def compute(xs):\n    return sorted(xs, key=lambda v: -v + offset)\n")
    assert set(analysis.free["compute"]) == {"sorted", "offset"}


def test_strip_patch_decorators():
    source = (
        "from funcpatch import patch\n\n"
        "@patch('m:f', owner='a')\n"
        "@staticmethod\n"
        "def f():\n    return 1\n"
    )
    stripped = strip_patch_decorators(source)
    assert "patch(" not in stripped
    assert "@staticmethod" in stripped
