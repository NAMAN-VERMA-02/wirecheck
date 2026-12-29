"""Part A: the parser."""

from textwrap import dedent

import pytest

from wirecheck.model import Severity
from wirecheck.pyparse import parse_module, resolve_relative


def parse(src: str, path: str = "pkg/mod.py", name: str = "pkg.mod"):
    return parse_module(dedent(src), path, name)


# A1 ---------------------------------------------------------------------------
def test_severity_rank_orders_levels():
    assert Severity.ERROR.rank > Severity.WARNING.rank > Severity.INFO.rank


# A2 ---------------------------------------------------------------------------
def test_relative_import_from_module():
    assert resolve_relative("pkg.sub.mod", False, 1, "util") == "pkg.sub.util"
    assert resolve_relative("pkg.sub.mod", False, 2, "core") == "pkg.core"
    assert resolve_relative("pkg.sub.mod", False, 1, None) == "pkg.sub"


def test_relative_import_from_package_init():
    assert resolve_relative("pkg.sub", True, 1, "util") == "pkg.sub.util"
    assert resolve_relative("pkg.sub", True, 2, None) == "pkg"


def test_absolute_import_unchanged():
    assert resolve_relative("pkg.mod", False, 0, "os.path") == "os.path"


# A3 ---------------------------------------------------------------------------
def test_definitions_are_collected_with_kinds_and_spans():
    m = parse(
        """
        MAX_RETRIES = 3
        default_timeout = 5

        @decorate(1)
        def fetch(url: str, *, retries: int = 1) -> bytes:
            '''Fetch a URL.'''
            return b""

        class Client(Base, metaclass=Meta):
            def send(self, data):
                return data

            class Inner:
                def deep(self): ...

        async def poll():
            def nested(): ...
            return 1
        """
    )
    assert m.symbols["MAX_RETRIES"].kind == "constant"
    assert m.symbols["default_timeout"].kind == "variable"
    fetch = m.symbols["fetch"]
    assert fetch.kind == "function"
    assert fetch.decorators == ["decorate"]
    assert fetch.has_docstring and fetch.annotated
    assert fetch.arg_count == 2
    assert fetch.signature.startswith("def fetch(")
    assert fetch.line < fetch.end_line
    client = m.symbols["Client"]
    assert client.kind == "class" and client.bases == ["Base", "Meta"]
    assert m.symbols["Client.send"].kind == "method"
    assert "Client.Inner" not in m.symbols  # nested classes are not indexed as top-level API
    assert "Inner.deep" not in m.symbols
    assert m.symbols["poll"].signature.startswith("async def poll(")
    assert "nested" not in m.symbols  # inner functions are private implementation


def test_unannotated_function_is_not_annotated():
    m = parse("def f(a, b: int) -> int:\n    return a\n")
    assert not m.symbols["f"].annotated


# A4 ---------------------------------------------------------------------------
def test_renamed_copy_has_same_fingerprint():
    m = parse(
        """
        def total(items):
            '''Sum prices.'''
            result = 0
            for item in items:
                result += item.price
            return result

        def sum_prices(rows):
            acc = 0
            for row in rows:
                acc += row.price
            return acc

        def other(items):
            result = 1
            for item in items:
                result *= item.price
            return result
        """
    )
    assert m.symbols["total"].body_hash == m.symbols["sum_prices"].body_hash
    assert m.symbols["total"].body_hash != m.symbols["other"].body_hash
    assert m.symbols["total"].body_size >= 3


# A5 ---------------------------------------------------------------------------
def test_imports_with_flags():
    m = parse(
        """
        import os
        import xml.etree.ElementTree as ET
        from typing import TYPE_CHECKING
        from . import sibling
        from ..core import thing as other
        from .star import *
        try:
            import ujson as json
        except ImportError:
            import json
        if TYPE_CHECKING:
            from pkg.types import Hint
        """,
        path="pkg/sub/mod.py",
        name="pkg.sub.mod",
    )
    by_alias = {i.alias: i for i in m.imports}
    assert by_alias["os"].module == "os" and by_alias["os"].name is None
    assert by_alias["ET"].module == "xml.etree.ElementTree"
    assert by_alias["sibling"].module == "pkg.sub" and by_alias["sibling"].name == "sibling"
    assert by_alias["other"].module == "pkg.core" and by_alias["other"].level == 2
    assert m.has_star_import
    assert any(i.in_try and i.module == "ujson" for i in m.imports)
    assert by_alias["Hint"].type_checking
    assert {"os", "ET", "sibling", "other", "json", "Hint"} <= m.top_bound


# A6 ---------------------------------------------------------------------------
def test_names_read_and_bound():
    m = parse(
        """
        import config

        def run(arg, *rest, flag=False, **kw):
            local = arg + 1
            total = [x for x in rest]
            try:
                pass
            except ValueError as err:
                raise err
            with open("f") as fh:
                fh.read()
            if (n := len(total)) > 2:
                return helper(local, n, config.value)
            lam = lambda y: y
            return missing_name
        """
    )
    for name in ("run", "arg", "rest", "flag", "kw", "local", "total", "x", "err", "fh", "n", "lam", "y", "config"):
        assert name in m.bound_names, name
    loads = {u.name for u in m.name_loads}
    assert {"helper", "missing_name", "local", "config"} <= loads
    assert "helper" not in m.bound_names
    assert any(r.base == "config" and r.attr == "value" for r in m.attr_refs)
    assert "value" in m.referenced_names
    assert "local" not in m.top_bound  # bound inside a function only
    assert "run" in m.top_bound


def test_match_and_type_params_bind_names():
    m = parse(
        """
        def f(cmd):
            match cmd:
                case {"op": op, **rest}:
                    return op, rest
                case [first, *others]:
                    return first, others
                case Point(x=px) as pt:
                    return px, pt
        """
    )
    for name in ("op", "rest", "first", "others", "px", "pt"):
        assert name in m.bound_names, name


def test_dunder_all_is_read():
    m = parse('__all__ = ["a", "b"]\n__all__ += ["c"]\n')
    assert m.dunder_all == ["a", "b", "c"]
    assert m.dunder_all_lines == {"a": 1, "b": 1, "c": 2} and not m.dunder_all_partial


@pytest.mark.parametrize(
    "source",
    [
        "__all__ = ['a']\n__all__ += other.__all__\n",
        "__all__ = ['a', *other.__all__]\n",
        "__all__ = names()\n",
        "__all__ = ['a']\n__all__.remove('a')\n",
    ],
)
def test_dunder_all_with_a_part_that_cannot_be_read(source):
    assert parse(source).dunder_all_partial


# A7 ---------------------------------------------------------------------------
def test_string_and_getattr_references():
    m = parse(
        """
        def dispatch(obj, name):
            handler = getattr(obj, "handle_create")
            return handler, "route_to_billing"
        """
    )
    assert "handle_create" in m.string_refs
    assert "route_to_billing" in m.string_refs


# A8 ---------------------------------------------------------------------------
def test_style_facts():
    m = parse(
        """
        import logging
        import importlib

        logger = logging.getLogger(__name__)

        def go():
            print("hi")
            try:
                pass
            except:
                pass
            importlib.import_module("x")

        if __name__ == "__main__":
            go()
        """
    )
    assert m.uses_logging
    assert m.print_calls == [8]
    assert m.bare_excepts == [11]
    assert m.dynamic_imports
    assert m.is_entry


def test_swallowed_excepts():
    m = parse(
        """
        def go(items):
            for item in items:
                try:
                    item.save()
                except ValueError:
                    pass
                except (KeyError, Exception):
                    continue
                try:
                    item.close()
                except:
                    pass
        """
    )
    assert m.has_except
    assert m.swallowed_excepts == [8]  # the bare one is in `bare_excepts`
    assert m.bare_excepts == [12]
    assert not parse("def f():\n    try:\n        pass\n    finally:\n        pass\n").has_except


def test_main_guard_inside_function_is_not_entry():
    m = parse("def f():\n    if __name__ == '__main__':\n        pass\n")
    assert not m.is_entry


# A9 ---------------------------------------------------------------------------
def test_suppressions():
    m = parse(
        """
        import a  # wirecheck: ignore
        import b  # wirecheck: ignore[WC102, wc101]
        import c  # an ordinary comment
        """
    )
    assert m.suppressions[2] == {"*"}
    assert m.suppressions[3] == {"WC102", "WC101"}
    assert 4 not in m.suppressions


def test_file_suppressions():
    m = parse(
        """
        # wirecheck: ignore-file
        import a  # wirecheck: ignore[WC101]
        """
    )
    assert m.file_suppressions == {"*"}
    assert m.suppressions[3] == {"WC101"}


def test_file_suppression_with_a_rule_name():
    assert parse("# wirecheck: ignore-file[undefined-name]\nimport a\n").file_suppressions == {"WC104"}


def test_file_suppression_with_rules():
    m = parse("# wirecheck: ignore-file[WC104, wc102]\nimport a\n")
    assert m.file_suppressions == {"WC104", "WC102"}
    assert m.suppressions == {}


@pytest.mark.parametrize(
    "comment",
    [
        "# wirecheck: ignore-file[no-such-rule]",
        "# wirecheck: ignore-file[WC104",
        "# wirecheck: ignore-files",
        '# Do not add "# wirecheck: ignore-file" here.',
    ],
)
def test_malformed_file_suppression_silences_nothing(comment):
    m = parse(f"{comment}\nimport a\n")
    assert m.file_suppressions == set()
    assert m.suppressions == {}


def test_file_suppression_after_first_statement_is_ignored():
    m = parse("import a\n# wirecheck: ignore-file\n")
    assert m.file_suppressions == set()
    assert m.suppressions == {}


# robustness -------------------------------------------------------------------
def test_syntax_error_is_recorded_not_raised():
    m = parse("def broken(:\n")
    assert m.parse_error and "SyntaxError" in m.parse_error
    assert not m.symbols


def test_package_flag_and_module_getattr():
    m = parse_module("def __getattr__(name):\n    return 1\n", "pkg/__init__.py", "pkg")
    assert m.is_package
    assert m.has_module_getattr


# Bracketed ignore comments never fall back to silencing every rule ----------------
@pytest.mark.parametrize(
    ("comment", "expected"),
    [
        ("# wirecheck: ignore[unknown-member]", {"WC105"}),
        ("# wirecheck: ignore [WC307]", {"WC307"}),
        ("# wirecheck: ignore[WC307]", {"WC307"}),
        ("# wirecheck: ignore", {"*"}),
        ("# wirecheck: ignore[WC307, unknown-member]", {"WC307", "WC105"}),
    ],
)
def test_ignore_comment_rules(comment, expected):
    m = parse(f"import a  {comment}\n")
    assert m.suppressions[1] == expected


@pytest.mark.parametrize(
    "comment",
    [
        "# wirecheck: ignore[]",
        "# wirecheck: ignore[!!]",
        "# wirecheck: ignore[no-such-rule]",
        "# wirecheck: ignore[WC307",
    ],
)
def test_malformed_bracket_never_silences_all(comment):
    m = parse(f"import a  {comment}\n")
    assert "*" not in m.suppressions.get(1, set())


def test_path_refs_capture_literals_and_skip_docstrings_and_urls():
    from wirecheck.model import NameUse

    m = parse(
        r'''
        """Module mentions data/module_doc.json."""
        from pathlib import Path

        PLAIN = "plain text"
        ROOT = "root.json"
        URL = "https://example.com/data/rates.json"


        class Loader:
            """Class mentions data/class_doc.json."""

            def load(self):
                """Method mentions data/func_doc.json."""
                raw = open("data/rates.json").read()
                win = Path(r"data\win_rates.json").read_text()

                def inner():
                    """Nested function mentions data/inner_doc.json."""
                    return "data/nested.json"

                return raw, win, inner()
        '''
    )
    assert m.path_refs == [
        NameUse("root.json", 6),
        NameUse("data/rates.json", 15),
        NameUse(r"data\win_rates.json", 16),
        NameUse("data/nested.json", 20),
    ]
    assert {"data", "rates", "json"} <= m.string_refs
