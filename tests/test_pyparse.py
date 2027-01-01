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


def test_path_refs_capture_only_unguarded_direct_reads():
    from wirecheck.model import NameUse

    m = parse(
        r'''
        """Module mentions data/module_doc.json."""
        import codecs
        import contextlib
        import io
        import os
        from pathlib import Path

        PLAIN = "plain text"
        ROOT = "root.json"
        URL = "https://example.com/data/rates.json"
        LOCKS = {"poetry.lock", "package-lock.json"}


        class Loader:
            """Class mentions data/class_doc.json."""

            def load(self, mode, flag, tmp):
                """Method mentions data/func_doc.json."""
                raw = open("data/rates.json").read()
                explicit = open("data/explicit.json", "r").read()
                io_read = io.open("data/io_read.json", encoding="utf-8").read()
                codecs_read = codecs.open("data/codecs_read.json", "rb").read()
                rw = open("data/rw.json", "r+").read()
                win = Path(r"data\win_rates.json").read_text()
                blob = Path("data/blob.bin").read_bytes()
                p_open = Path("data/p_open.json").open("rb").read()
                bare = open("config.json").read()
                _ = tmp / "config.json"
                _ = Path("conf") / "config.json"
                open("data/w.json", "w").write("x")
                open("data/mode_kw.json", mode="wb").write(b"x")
                open("data/append.json", "a").write("x")
                open("data/excl.json", "x").write("x")
                open("data/dyn.json", mode).read()
                Path("data/wt.json").write_text("x")
                Path("data/wb.json").write_bytes(b"x")
                Path("data/pw.json").open("w").write("x")
                if os.path.exists("data/guarded.json"):
                    open("data/guarded.json").read()
                else:
                    open("data/else_branch.json").read()
                if os.path.isfile("data/isfile.json"):
                    Path("data/isfile.json").read_text()
                if Path("data/p_exists.json").exists():
                    Path("data/p_exists.json").read_bytes()
                _ = open("data/ternary.json").read() if Path("data/ternary.json").exists() else ""
                try:
                    open("data/caught.json").read()
                except FileNotFoundError:
                    pass
                try:
                    open("data/broad_caught.json").read()
                except Exception:
                    pass
                with contextlib.suppress(FileNotFoundError):
                    open("data/suppressed.json").read()
                if flag:
                    if not os.path.exists("data/scoped.json"):
                        return None
                    open("data/scoped.json").read()
                open("data/scoped.json").read()

                def inner():
                    """Nested function mentions data/inner_doc.json."""
                    return "data/nested.json"

                return raw, explicit, io_read, codecs_read, rw, win, blob, p_open, bare, inner()
        '''
    )
    assert m.path_refs == [
        NameUse("data/rates.json", 20),
        NameUse("data/explicit.json", 21),
        NameUse("data/io_read.json", 22),
        NameUse("data/codecs_read.json", 23),
        NameUse("data/rw.json", 24),
        NameUse(r"data\win_rates.json", 25),
        NameUse("data/blob.bin", 26),
        NameUse("data/p_open.json", 27),
        NameUse("data/else_branch.json", 42),
        NameUse("data/scoped.json", 62),
    ]
    assert {"data", "rates", "json"} <= m.string_refs


def test_path_refs_guard_isolation_and_edge_cases():
    from wirecheck.model import NameUse

    m = parse(
        """
        import contextlib
        import os
        import pytest
        import my_mod
        import my_obj

        def loop_break(items):
            for _ in items:
                if not os.path.exists("data/break.json"):
                    break
            open("data/break.json").read()

        def loop_continue(items):
            for _ in items:
                if not os.path.exists("data/cont.json"):
                    continue
                open("data/cont.json").read()
            open("data/cont.json").read()

        def loop_zero_iters(items):
            for _ in items:
                if not os.path.exists("data/zero.json"):
                    return
                open("data/zero.json").read()
            open("data/zero.json").read()

        def try_isolation():
            try:
                if not os.path.exists("data/try_guard.json"):
                    return
            except ValueError:
                if not os.path.exists("data/exc_guard.json"):
                    return
            else:
                open("data/try_guard.json").read()
            finally:
                open("data/exc_guard.json").read()
            open("data/try_guard.json").read()
            open("data/exc_guard.json").read()

        def lambda_isolation(self):
            try:
                loader = lambda: open("data/lam_try.json").read()
            except FileNotFoundError:
                pass
            if os.path.exists("data/lam_if.json"):
                loader2 = lambda: open("data/lam_if.json").read()
            self.assertRaises(FileNotFoundError, lambda: open("data/lam_ok.json").read())
            return loader, loader2

        def custom_names_and_termination(logger):
            if not os.path.exists("data/skip.json"):
                logger.skip()
            open("data/skip.json").read()
            if exists("data/unqual.json"):
                open("data/unqual.json").read()
            if os.path.lexists("data/lexists.json"):
                open("data/lexists.json").read()
            try:
                open("data/custom_err.json").read()
            except my_mod.OSError:
                pass
            try:
                open("data/bare_except.json").read()
            except:
                pass
            with my_obj.suppress(FileNotFoundError):
                open("data/custom_sup.json").read()
            with contextlib.suppress(FileNotFoundError), open("data/sup_ok.json") as f:
                f.read()
            with open("data/sup_late.json") as f, contextlib.suppress(FileNotFoundError):
                f.read()
            if os.path.exists("data/one.json"):
                open("data/one.json").read()
                open("data/other.json").read()
            if os.path.exists("data/norm.json"):
                open("data/./norm.json").read()
                open("data//norm.json").read()
        """
    )
    assert m.path_refs == [
        NameUse("data/break.json", 12),
        NameUse("data/cont.json", 18),
        NameUse("data/cont.json", 19),
        NameUse("data/zero.json", 26),
        NameUse("data/try_guard.json", 36),
        NameUse("data/exc_guard.json", 38),
        NameUse("data/try_guard.json", 39),
        NameUse("data/exc_guard.json", 40),
        NameUse("data/lam_try.json", 44),
        NameUse("data/lam_if.json", 48),
        NameUse("data/skip.json", 55),
        NameUse("data/unqual.json", 57),
        NameUse("data/lexists.json", 59),
        NameUse("data/custom_err.json", 61),
        NameUse("data/custom_sup.json", 69),
        NameUse("data/sup_late.json", 72),
        NameUse("data/other.json", 76),
    ]


def test_path_refs_reject_custom_path_suppress_and_raises():
    from wirecheck.model import NameUse

    m = parse(
        """
        from contextlib import suppress
        from pathlib import Path
        from pytest import raises

        def custom_names(helper, self):
            with suppress(FileNotFoundError):
                open("data/ok_sup.json").read()
            with raises(FileNotFoundError):
                open("data/ok_raises.json").read()
            with helper.raises(FileNotFoundError):
                open("data/fake_raises.json").read()
            with self.assertRaisesCustom(FileNotFoundError):
                open("data/fake_assert.json").read()
            helper.assertRaises(FileNotFoundError, lambda: open("data/fake_call.json").read())

        def shadowed_path():
            class Path:
                def exists(self):
                    return True
                def read_text(self):
                    return ""
            if Path("data/shadow_guard.json").exists():
                open("data/shadow_guard.json").read()
            Path("data/shadow_read.json").read_text()

        def unimported_suppress():
            def suppress(*_):
                pass
            with suppress(FileNotFoundError):
                open("data/fake_sup.json").read()
        """
    )
    assert m.path_refs == [
        NameUse("data/fake_raises.json", 12),
        NameUse("data/fake_assert.json", 14),
        NameUse("data/fake_call.json", 15),
        NameUse("data/shadow_guard.json", 24),
        NameUse("data/fake_sup.json", 31),
    ]


def test_path_refs_open_and_os_import_shadowing():
    from wirecheck.model import NameUse

    m = parse(
        """
        import builtins as bi
        import codecs
        from codecs import open as c_open
        import io as my_io
        import os as my_os
        import os.path as osp
        from os.path import exists as ex

        def aliases_work():
            bi.open("data/bi_alias.json").read()
            my_io.open("data/io_alias.json").read()
            c_open(filename="data/codecs_alias.json").read()
            c_open(filename="data/codecs_write.json", mode="w").write("x")
            if my_os.path.exists("data/os_alias.json"):
                open("data/os_alias.json").read()
            if osp.isfile("data/osp_alias.json"):
                open("data/osp_alias.json").read()
            if ex("data/ex_alias.json"):
                open("data/ex_alias.json").read()

        def shadowed_reads(open, io, codecs, builtins):
            open("data/shadow_open.json").read()
            io.open("data/shadow_io.json").read()
            codecs.open("data/shadow_codecs.json").read()
            builtins.open("data/shadow_builtins.json").read()

        def shadowed_os(os, fake_os):
            if os.path.exists("data/shadow_os.json"):
                my_io.open("data/shadow_os.json").read()
            if fake_os.path.exists("data/fake_os.json"):
                my_io.open("data/fake_os.json").read()

        def shadowed_reassigned():
            codecs = object()
            codecs.open("data/reassigned_codecs.json").read()
        """
    )
    assert m.path_refs == [
        NameUse("data/bi_alias.json", 11),
        NameUse("data/io_alias.json", 12),
        NameUse("data/codecs_alias.json", 13),
        NameUse("data/shadow_os.json", 30),
        NameUse("data/fake_os.json", 32),
    ]


def test_path_refs_boolop_writes_broad_except_and_chdir():
    from wirecheck.model import NameUse

    m = parse(
        """
        import os
        from pathlib import Path
        import pytest

        def broad_except_vs_raises():
            try:
                open("data/exc.json").read()
            except Exception:
                pass
            try:
                open("data/base_exc.json").read()
            except BaseException:
                pass
            with pytest.raises(Exception):
                open("data/raises_exc.json").read()
            with pytest.raises(BaseException):
                open("data/raises_base_exc.json").read()

        def short_circuit():
            _ = os.path.exists("data/and_ok.json") and open("data/and_ok.json").read()
            _ = not os.path.exists("data/or_ok.json") or open("data/or_ok.json").read()
            _ = os.path.exists("data/or_bad.json") or open("data/or_bad.json").read()
            _ = not os.path.exists("data/and_bad.json") and open("data/and_bad.json").read()
            _ = os.path.exists("data/and_ok.json") and open("data/and_other.json").read()
            open("data/and_ok.json").read()

        def write_then_read(flag, items):
            with open("data/written.json", "w") as h:
                h.write("x")
            open("data/written.json").read()
            Path("data/wt.json").write_text("x")
            Path("data/wt.json").read_text()
            if flag:
                open("data/cond_w.json", "w").write("x")
            open("data/cond_w.json").read()
            for _ in items:
                open("data/loop_w.json", "w").write("x")
            open("data/loop_w.json").read()
            try:
                open("data/try_w.json", "w").write("x")
            except OSError:
                pass
            open("data/try_w.json").read()

        def reader_other_scope():
            open("data/written.json").read()

        def test_chdir_cases(monkeypatch, tmp_path, flag):
            open("data/before_chdir.json").read()
            monkeypatch.chdir(tmp_path)
            open("data/after_chdir.json").read()

        def after_chdir_other_fn():
            open("data/after_chdir.json").read()

        def conditional_chdir(flag, tmp_path):
            if flag:
                os.chdir(tmp_path)
            open("data/after_cond_chdir.json").read()

        def shadowed_os_chdir(os, tmp_path):
            os.chdir(tmp_path)
            open("data/shadow_chdir.json").read()
        """
    )
    assert m.path_refs == [
        NameUse("data/raises_exc.json", 16),
        NameUse("data/raises_base_exc.json", 18),
        NameUse("data/or_bad.json", 23),
        NameUse("data/and_bad.json", 24),
        NameUse("data/and_other.json", 25),
        NameUse("data/and_ok.json", 26),
        NameUse("data/cond_w.json", 36),
        NameUse("data/loop_w.json", 39),
        NameUse("data/try_w.json", 44),
        NameUse("data/written.json", 47),
        NameUse("data/before_chdir.json", 50),
        NameUse("data/after_chdir.json", 55),
        NameUse("data/shadow_chdir.json", 64),
    ]


def test_path_refs_cwd_changed_persistence_and_branches():
    from wirecheck.model import NameUse

    m = parse(
        """
        import contextlib
        import os

        def if_branch(flag, tmp_path):
            if flag:
                os.chdir(tmp_path)
                open("data/in_if.json").read()
            else:
                open("data/in_else.json").read()
            open("data/after_if.json").read()
            open("/data/abs.json").read()

        def ifexp_branch(flag, tmp_path):
            _ = (os.chdir(tmp_path) or open("data/ifexp_body.json").read()) if flag else open("data/ifexp_else.json").read()
            open("data/ifexp_after.json").read()

        def loop_chdir(items, tmp_path):
            for _ in items:
                os.chdir(tmp_path)
            else:
                open("data/loop_else.json").read()
            open("data/after_loop.json").read()

        def try_chdir(tmp_path):
            try:
                os.chdir(tmp_path)
            except OSError:
                open("data/in_try_exc.json").read()
            open("data/after_try.json").read()

        def try_handler_mutual_exclusion(tmp_path):
            try:
                risky()
            except ValueError:
                os.chdir(tmp_path)
            except KeyError:
                open("data/other_handler.json").read()
            else:
                open("data/try_else.json").read()
            finally:
                open("data/try_finally.json").read()
            open("data/after_handler_try.json").read()

        def with_and_boolop_chdir(flag, tmp_path):
            with contextlib.suppress(OSError):
                os.chdir(tmp_path)
            open("data/after_with.json").read()

        def boolop_chdir(flag, tmp_path):
            _ = flag and os.chdir(tmp_path)
            open("data/after_boolop.json").read()

        def independent_fn():
            open("data/independent.json").read()
        """
    )
    assert m.path_refs == [
        NameUse("data/in_else.json", 10),
        NameUse("/data/abs.json", 12),
        NameUse("data/ifexp_else.json", 15),
        NameUse("data/other_handler.json", 38),
        NameUse("data/try_else.json", 40),
        NameUse("data/independent.json", 55),
    ]


@pytest.mark.parametrize("first", [True, False])
def test_multiline_ignore_97_statement_edges(first):
    comment = "  # wirecheck: ignore[WC104]"
    src = (
        "def f():\n"
        f"    return dict({comment if first else ''}\n"
        "        total=undefined_total,\n"
        f"    ){'' if first else comment}\n"
        "    print(unrelated)\n"
    )
    m = parse(src)
    assert all(m.suppressions[line] == {"WC104"} for line in (2, 3, 4))
    assert 5 not in m.suppressions


@pytest.mark.parametrize(
    "source",
    [
        "def f():  # wirecheck: ignore[WC104]\n    return missing\n",
        "if ready:  # wirecheck: ignore[WC104]\n    print(missing)\n",
        "def f(\n    x,\n):  # wirecheck: ignore[WC104]\n    return missing\n",
    ],
)
def test_multiline_ignore_97_compound_body_not_suppressed(source):
    m = parse(source)
    assert len(m.suppressions) == 1
    assert len(source.splitlines()) not in m.suppressions


def test_multiline_ignore_97_middle_line_stays_local():
    m = parse("x = dict(\n    a=missing,  # wirecheck: ignore[WC104]\n    b=other,\n)\n")
    assert m.suppressions == {2: {"WC104"}}
