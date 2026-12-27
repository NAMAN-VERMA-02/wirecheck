"""Which scope each name belongs to: `Module.hidden_loads`."""

import json
import sys

import pytest

from wirecheck.index import _module_from_dict, _module_to_dict
from wirecheck.pyparse import parse_module


def hidden(source):
    mod = parse_module(source, "app/x.py", "app.x")
    assert mod.parse_error is None, mod.parse_error
    return [u.name for u in mod.hidden_loads]


@pytest.mark.parametrize(
    "source",
    [
        # a local of another function
        "def load():\n    rows = [1]\n\ndef report():\n    return len(rows)\n",
        # a parameter of another function, and of a lambda
        "def load(rows):\n    return rows\n\ndef report():\n    return rows\n",
        "key = lambda rows: rows\nrows.sort()\n",
        # a class attribute without `self.`, in a method and in a comprehension of the class body
        "class A:\n    rows = 1\n\n    def f(self):\n        return rows\n",
        "class A:\n    rows = 1\n    other = [rows for _ in range(3)]\n",
        "class A:\n    rows = 1\n\n    class B:\n        other = rows\n",
        # a comprehension variable outside the comprehension
        "def f():\n    [rows for rows in range(3)]\n    return rows\n",
        "[rows for rows in range(3)]\nprint(rows)\n",
        # the name of an except handler after the handler
        "def f():\n    try:\n        pass\n    except OSError as rows:\n        pass\n    return rows\n",
        # a guard for another error, and the handler of a NameError guard
        "def f():\n    rows = 1\n\ndef g():\n    try:\n        return rows\n    except (ValueError, OSError):\n        pass\n",
        "def f():\n    rows = 1\n\ndef g():\n    try:\n        pass\n    except NameError:\n        return rows\n",
        # an import inside another function
        "def f():\n    import rows\n\ndef g():\n    return rows\n",
    ],
)
def test_names_bound_in_a_scope_the_load_cannot_see(source):
    assert hidden(source) == ["rows"]


@pytest.mark.parametrize(
    "source",
    [
        # bound further down in the module
        "def f():\n    return rows\n\nrows = 1\n",
        "def f():\n    return g()\n\ndef g():\n    return 1\n",
        # closures, also over a name that is bound later
        "def f():\n    def g():\n        return rows\n    rows = 1\n    return g\n",
        "def f(rows):\n    return lambda: rows\n",
        # a class body sees its own names: values, defaults, decorators, annotations
        "class A:\n    rows = 1\n    other = rows + 1\n\n    def f(self, n=rows):\n        pass\n",
        "class A:\n    @property\n    def rows(self):\n        return 1\n\n    @rows.setter\n    def rows(self, v):\n        pass\n",
        "class A:\n    class Row:\n        pass\n\n    def f(self) -> Row:\n        x: Row = self\n        return x\n",
        # the first iterable of a comprehension is evaluated outside of it
        "class A:\n    rows = [1]\n    other = [x for x in rows]\n",
        "def f(rows):\n    return [x for rows in rows for x in rows]\n",
        # comprehension variables inside the comprehension, and `:=` outside it
        "def f():\n    return {k: v for k, v in {}.items() if k}\n",
        "def f(items):\n    if any((rows := x) for x in items):\n        return rows\n",
        "[rows := x for x in range(3)]\nprint(rows)\n",
        # inside the handler, or bound again elsewhere
        "def f():\n    try:\n        pass\n    except OSError as rows:\n        return [rows for _ in range(3)]\n",
        "class A:\n    x = 1\n    try:\n        pass\n    except OSError as e:\n        print(x, e)\n",
        "def f():\n    rows = None\n    try:\n        pass\n    except OSError as rows:\n        pass\n    return rows\n",
        # global and nonlocal
        "def f():\n    global rows\n    rows = 1\n\ndef g():\n    return rows\n",
        "def f():\n    rows = 0\n\n    def g():\n        nonlocal rows\n        rows += 1\n        return rows\n\n    return g\n",
        # loop, with, match and unpacking targets in the same function
        "def f(items):\n    for a, (b, *c) in items:\n        pass\n    with open(a) as d:\n        pass\n    return b, c, d\n",
        "def f(v):\n    match v:\n        case {'a': x, **rest}:\n            return x, rest\n        case [y, *z] as w:\n            return y, z, w\n",
        # code that asks whether the name exists
        "def f():\n    import rows\n\ndef g():\n    try:\n        return rows\n    except NameError:\n        return None\n",
        "def f():\n    rows = 1\n\ndef g():\n    with contextlib.suppress(ValueError, NameError):\n        return rows\n",
        "def f():\n    rows = 1\n\ndef g():\n    with pytest.raises((NameError, TypeError)):\n        rows\n",
        # a method uses `super()` and `__class__`
        "class A:\n    def f(self):\n        return __class__, super().__init__\n",
    ],
)
def test_names_that_can_be_seen(source):
    assert hidden(source) == []


@pytest.mark.skipif(sys.version_info < (3, 12), reason="type parameter syntax")
def test_type_parameters():
    source = (
        "class A[T]:\n    def f[U](self, x: U) -> T:\n        return T, U\n\n"
        "type Pair[V] = tuple[V, V]\n\ndef g[W](x):\n    return W\n"
    )
    assert hidden(source) == []
    assert hidden("def f[T](x):\n    return x\n\ndef g():\n    return T\n") == ["T"]


def test_the_line_of_the_binding_is_kept():
    mod = parse_module("def load():\n    rows = 1\n\ndef report():\n    return rows\n", "app/x.py", "app.x")
    assert [(u.line, u.bound_line) for u in mod.hidden_loads] == [(5, 2)]


def test_hidden_loads_survive_the_parse_cache():
    mod = parse_module("def load():\n    rows = 1\n\ndef report():\n    return rows\n", "app/x.py", "app.x")
    cached = json.loads(json.dumps(_module_to_dict(mod)))
    assert _module_from_dict(cached).hidden_loads == mod.hidden_loads
