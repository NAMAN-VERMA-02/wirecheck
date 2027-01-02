"""Part A, steps A11–A15: facts for interface, member and honesty checks."""

import ast
from textwrap import dedent

import pytest

from wirecheck import pyfacts
from wirecheck.model import ImportRef, ParamSpec
from wirecheck.pyparse import parse_module


def parse(src: str, path: str = "pkg/mod.py", name: str = "pkg.mod", is_test: bool = False):
    return parse_module(dedent(src), path, name, is_test=is_test)


def fn(src: str) -> ast.FunctionDef:
    node = ast.parse(dedent(src)).body[0]
    assert isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
    return node


# A11 parameter specs and binding ------------------------------------------------
def test_param_spec_shapes():
    spec = pyfacts.param_spec(fn("def f(a, b=1, /, c=2, *args, d, e=3, **kw): ...").args)
    assert spec.positional == ["a", "b", "c"]
    assert spec.n_required == 1
    assert spec.posonly == 2
    assert spec.kwonly == ["d", "e"]
    assert spec.kwonly_required == ["d"]
    assert spec.vararg and spec.varkw


@pytest.mark.parametrize(
    "nargs, kws, expected",
    [
        (1, [], None),
        (2, [], None),
        (3, [], "takes at most 2"),
        (0, [], "missing required argument `email`"),
        (1, ["role"], "has no parameter `role`"),
        (1, ["name"], None),
        (1, ["email"], "multiple values for `email`"),
        (0, ["email", "name"], None),
    ],
)
def test_bind_error(nargs, kws, expected):
    spec = pyfacts.param_spec(fn("def create_user(email, name=None): ...").args)
    err = spec.bind_error(nargs, kws)
    if expected is None:
        assert err is None
    else:
        assert err is not None and expected in err


def test_bind_skips_self_for_methods():
    spec = pyfacts.param_spec(fn("def send(self, data, *, retry=False): ...").args)
    assert spec.bind_error(1, [], skip_first=True) is None
    assert "takes at most 1" in spec.bind_error(2, [], skip_first=True)
    assert spec.bind_error(1, ["retry"], skip_first=True) is None
    assert "missing required argument `data`" in spec.bind_error(0, [], skip_first=True)


def test_bind_positional_only_and_kwonly_required():
    spec = pyfacts.param_spec(fn("def f(a, /, *, flag): ...").args)
    assert "positional-only" in spec.bind_error(0, ["a", "flag"])
    assert "missing required keyword argument `flag`" in spec.bind_error(1, [])


def test_varargs_and_varkw_accept_anything():
    spec = pyfacts.param_spec(fn("def f(*args, **kwargs): ...").args)
    assert spec.bind_error(5, ["anything"]) is None


def test_render():
    assert ParamSpec(["a", "b"], 1, 1, ["k"], [], False, True).render() == "(a, /, b, *, k, **kwargs)"


# A12 class members ---------------------------------------------------------------
def test_class_members_and_attr_types():
    m = parse(
        """
        from dataclasses import dataclass

        class UserRepository:
            table = "users"
            limit: int = 10

            def __init__(self, db: Database, cache=None):
                self.db = db
                self.cache = cache
                self.mailer = Mailer()
                self._ready: bool = True

            def get_by_email(self, email: str): ...

            @property
            def size(self): ...

            @staticmethod
            def normalise(email): ...

        @dataclass
        class Point:
            x: int
            y: int = 0

        class Dynamic:
            def __getattr__(self, name): ...

        class Meta(metaclass=Registry):
            pass
        """
    )
    repo = m.classes["UserRepository"]
    assert {"__init__", "get_by_email", "size", "normalise"} <= set(repo.methods)
    assert repo.method_kinds["size"] == "property"
    assert repo.method_kinds["normalise"] == "static"
    assert {"table", "limit"} <= repo.class_attrs
    assert {"db", "cache", "mailer", "_ready"} <= repo.instance_attrs
    assert repo.attr_types["db"] == "Database"
    assert repo.attr_types["mailer"] == "Mailer"
    assert "cache" not in repo.attr_types  # unannotated parameter: unknown
    assert repo.attr_types["_ready"] == "bool"
    assert not repo.dynamic
    point = m.classes["Point"]
    assert point.dataclass_like and point.fields == ["x", "y"]
    assert m.classes["Dynamic"].dynamic
    assert m.classes["Meta"].dynamic


def test_setattr_on_self_makes_class_dynamic():
    m = parse(
        """
        class Bag:
            def __init__(self, **kw):
                for k, v in kw.items():
                    setattr(self, k, v)
        """
    )
    assert m.classes["Bag"].dynamic


def test_unknown_class_decorator_makes_class_dynamic():
    m = parse("@register\nclass A:\n    pass\n")
    assert m.classes["A"].dynamic


# A13 call sites ------------------------------------------------------------------
def test_name_calls_record_argument_shape():
    m = parse(
        """
        from pkg import users

        def go(items):
            create_user("a@b.c", name="x")
            users.create_user("a@b.c", role="admin")
            helper(*items)
            helper(**{"a": 1})
            helper(**items)
        """
    )
    calls = {(c.callee, c.call.line): c.call for c in m.name_calls}
    first = calls[("create_user", 5)]
    assert first.nargs == 1 and first.kwnames == ["name"] and first.checkable
    second = calls[("users.create_user", 6)]
    assert second.kwnames == ["role"]
    assert not calls[("helper", 7)].checkable
    assert calls[("helper", 8)].kwnames == ["a"] and calls[("helper", 8)].checkable
    assert not calls[("helper", 9)].checkable


# A14 local receiver types ----------------------------------------------------------
def test_member_accesses_on_typed_receivers():
    m = parse(
        """
        class Service:
            def __init__(self, repo: UserRepository):
                self.repo = repo

            def signup(self, email, notifier: Notifier, maybe: Optional[Cache] = None):
                user = self.repo.find_by_email(email)
                self.audit(email)
                client = HttpClient(timeout=3)
                client.post("/x", json={})
                notifier.ping()
                maybe.get("k")
                other = make_thing()
                other.anything()
                return self.missing_attr
        """
    )
    acc = {(a.receiver, a.attr): a for a in m.member_accesses}
    assert acc[("self.repo", "find_by_email")].type_expr == "UserRepository"
    assert acc[("self.repo", "find_by_email")].call.nargs == 1
    assert acc[("self", "repo")].type_expr == "@class:Service"
    assert acc[("self", "audit")].call is not None
    assert acc[("client", "post")].type_expr == "HttpClient"
    assert acc[("notifier", "ping")].type_expr == "Notifier"
    assert acc[("maybe", "get")].type_expr == "Cache"
    assert ("other", "anything") not in acc  # result of a plain function call: unknown
    assert acc[("self", "missing_attr")].call is None


def test_reassigned_name_loses_its_type():
    m = parse(
        """
        def f(flag):
            c = Client()
            if flag:
                c = other()
            c.send()
        """
    )
    assert not any(a.receiver == "c" for a in m.member_accesses)


def test_shadowed_self_in_nested_function_is_untyped():
    m = parse(
        """
        class A:
            def run(self):
                def inner(self):
                    return self.whatever
                return inner
        """
    )
    assert not any(a.attr == "whatever" for a in m.member_accesses)


def test_annotation_type_forms():
    t = pyfacts.annotation_type
    expr = lambda s: ast.parse(s, mode="eval").body  # noqa: E731
    assert t(expr("Foo")) == "Foo"
    assert t(expr("pkg.Foo")) == "pkg.Foo"
    assert t(expr("Optional[Foo]")) == "Foo"
    assert t(expr("Foo | None")) == "Foo"
    assert t(expr("'Foo'")) == "Foo"
    assert t(expr("list[Foo]")) == "list"
    assert t(expr("Box[Foo]")) == ""
    assert t(expr("Foo | Bar")) == ""
    assert t(expr("Any")) == ""


# A15 honesty facts -----------------------------------------------------------------
@pytest.mark.parametrize(
    "body, kind",
    [
        ("pass", "pass"),
        ("...", "ellipsis"),
        ("raise NotImplementedError", "not-implemented"),
        ("raise NotImplementedError('later')", "not-implemented"),
        ("raise NotImplemented", "not-implemented-constant"),
        ("raise NotImplemented('later')", "not-implemented-constant"),
        ("'''Only a docstring.'''", "docstring"),
        ('return "not implemented"', "return-stub"),
        ('return "TODO: later"', "return-stub"),
        ('print("not implemented yet")', "print-stub"),
        ('assert False, "TODO"', "assert-stub"),
        ('return "not found"', ""),
        ('return "TODO"', ""),
        ('return "todo.txt"', ""),
        ('return "My TODO list"', ""),
        ('print("TODO list:")', ""),
        ('print("TODO")', "print-stub"),
        ('return "501 Not Implemented"', ""),
        ('assert x, "TODO"', ""),
        ('assert False, "unreachable"', ""),
        ("return 1", ""),
        ("x = 1\n    pass", ""),
    ],
)
def test_stub_kind(body, kind):
    assert pyfacts.stub_kind(fn(f"def f():\n    {body}\n")) == kind


@pytest.mark.parametrize(
    "src, expected",
    [
        ("def f(): print(5)", True),
        ("def f(): return", True),
        ("def f(): return None", True),
        ("def f(): return 0", False),
        ("def f(): return False", False),
        ("def f(x):\n    if x: return 5", False),
        ("def f():\n    if True: raise RuntimeError\n    else: return None", False),
        ("def f():\n    if False: return None\n    else: raise RuntimeError", False),
        ("def f(): yield 5", False),
        ("async def f(): return None", False),
        ("@decorator\ndef f(): return None", False),
        ("def f(): pass", False),
        ("def f():\n    def inner(): return 5", True),
    ],
)
def test_returns_only_none(src, expected):
    assert pyfacts.returns_only_none(fn(src)) is expected


def test_parser_records_none_result():
    mod = parse("def save(): print(5)\ndef get(): return 5\n")
    assert mod.symbols["save"].returns_only_none
    assert not mod.symbols["get"].returns_only_none


def test_parser_records_none_result_attribute_use():
    mod = parse("def save(): print(5)\nsaved = save()\nsaved.id\n")
    save_call = next(call.call for call in mod.name_calls if call.callee == "save")
    assert save_call.none_result_uses == [("attribute", 3)]


def test_parser_ignores_tested_none_result_names_in_the_same_scope():
    mod = parse("def save(): print(5)\nsaved = save()\nif saved:\n    saved.id\n")
    save_call = next(call.call for call in mod.name_calls if call.callee == "save")
    assert save_call.none_result_uses == []


def test_parser_ignores_none_result_uses_only_in_caught_try_body():
    mod = parse(
        "def save(): print(5)\n"
        "saved = save()\n"
        "try:\n"
        "    saved.body\n"
        "except AttributeError:\n"
        "    pass\n"
        "else:\n"
        "    saved.other\n"
        "finally:\n"
        "    saved.last\n"
    )
    save_call = next(call.call for call in mod.name_calls if call.callee == "save")
    assert set(save_call.none_result_uses) == {("attribute", 8), ("attribute", 10)}


def test_test_facts_count_assertions_and_skips():
    m = parse(
        """
        import pytest

        @pytest.mark.skip(reason="flaky")
        def test_a():
            assert compute() == 2
            assert True

        def test_b(self):
            self.assertEqual(1, 1)
            with pytest.raises(ValueError):
                go()
            pytest.skip("not now")

        def helper():
            assert 1
        """,
        path="tests/test_mod.py",
        name="tests.test_mod",
        is_test=True,
    )
    a, b = m.symbols["test_a"], m.symbols["test_b"]
    assert a.test_asserts == 1 and a.test_skips == ["pytest.mark.skip"]
    assert b.test_asserts == 2 and b.test_skips == ["pytest.skip"]
    assert m.symbols["helper"].test_asserts == -1


@pytest.mark.parametrize(
    "text, label",
    [
        ("# TODO: handle errors", "TODO"),
        ("# todo later", "TODO"),
        ("# TODO: refund", "TODO"),
        ("# TODO refund", "TODO"),
        ("# XXX this leaks", "XXX/HACK"),
        ("# In a real implementation this would call the API", "in a real implementation"),
        ("# For simplicity we return a fixed value", "for simplicity"),
        ("# placeholder until the service exists", "placeholder"),
        ("# using mock data here", "mock data"),
        ("# ... existing code ...", "existing code elided"),
        ("# rest of the code remains the same", "rest unchanged"),
        ("# You would need to implement retries", "you would implement"),
        ("# Replace this with the real client", "replace with real"),
        ("# mock data", "mock data"),
        ("# Fake results from the payment API", "mock data"),
        ("# Dummy data.", "mock data"),
        ("# return sample values", "mock data"),
        ("# uses some dummy data so the page renders", "mock data"),
        ("# sample data until the service exists", "mock data"),
        ("# Dummy data for testing", "mock data"),
        ("# Sample data for demonstration", "mock data"),
        ("# just dummy data", "mock data"),
        ("# For now, sample data", "mock data"),
        ("# placeholder implementation", "placeholder"),
        ("# Placeholder", "placeholder"),
        ("# placeholder: call the API here", "placeholder"),
        ("# Placeholder for actual API call", "placeholder"),
        ("# Placeholder that always returns True", "placeholder"),
        ("# return placeholder values", "placeholder"),
        ("# not implemented", "not implemented"),
        ("# Refunds are not implemented yet", "not implemented"),
        ("# WIP: add validation", "TODO"),
        ("# left as an exercise", "you would implement"),
        ("# ... (unchanged)", "rest unchanged"),
        ("# quick hack until the API is ready", "XXX/HACK"),
        ("# simulate the API call", "simulate the API call"),
        ("# Simulating the request", "simulate the API call"),
        ("return 42  # temporary workaround", "temporary workaround"),
        ("# Temporary fix", "temporary workaround"),
        ("# TBD", "TBD"),
        ("# tbd: decide the retry count", "TBD"),
        ("# stubbed out", "stubbed out"),
        ("    # Stubbed out until the queue exists", "stubbed out"),
        ("# not production ready", "not production ready"),
        ("# Not production-ready yet", "not production ready"),
        ("# this is not yet production ready", "not production ready"),
        ("# your code goes here", "your code goes here"),
        ("# Add your code here", "your code goes here"),
        ("# the real call would go here", "real call would go here"),
        ("# skipping validation for now", "skipping validation for now"),
    ],
)
def test_give_up_markers(text, label):
    assert label in pyfacts.give_up_markers(text)


@pytest.mark.parametrize(
    "text",
    [
        "# compute the total",
        "# xxx_prefix is a variable name",
        "# Todoist integration",
        "# phone format XXX-XXX-XXXX",
        "# see TODO.md for the plan",
        "# the TODO list page of the app",
        "# use SQL placeholders for parameters",
        "# the input shows placeholder text",
        "Return functions whose body is only a placeholder.",
        "# sample values from the posterior",
        "# split the sample data into two halves",
        "Make a normal distribution instance from sample data.",
        "# dummy values encode the category",
        "# Queue a dummy value for _wait_for_one().",
        "# build placeholder values for the IN clause",
        "# Placeholder shown in the empty search box",
        "# Placeholder that appears in the empty search box",
        "Placeholder type, such as `title` or `body`.",
        "# 501 Not Implemented",
        "# HTTP 501 (Not Implemented)",
        "# Not Implemented (501)",
        "# the team tracks WIP using a Kanban board",
        "# foo(...) returns the input (unchanged)",
        "# wip.append(card)",
        "# The left-hand exercise builds shoulder strength",
        "the value is unchanged",
        "# The quick hackathon starts tomorrow",
        "# simulate the market for 30 days",
        "# temporary file",
        "# temporary fixture",
        "# TBDMS ether protects the alcohol",
        "# tbd_count = 3",
        "# the network layer is stubbed in tests",
        "# stub out the clock in this test",
        "# the build is production ready",
        "# ship a production-ready image",
        "# the code goes here in the template",
        "# the real call goes through the proxy",
        "# the real call would go through the proxy",
        "# skipping validation is allowed for admins",
        "# your code here runs in a sandbox",
        "# if your code here raises, the hook retries",
        "# skip validation for now-deleted rows",
    ],
)
def test_give_up_markers_ignore_ordinary_comments(text):
    assert pyfacts.give_up_markers(text) == []


def test_give_up_matches_skip_examples_before_real_markers():
    text = "See TODO.md and XXX-XXX-XXXX. TODO: refund. XXX this leaks"
    assert pyfacts.give_up_matches(text) == [
        ("TODO", text.index("TODO:")),
        ("XXX/HACK", text.index("XXX this")),
    ]


def test_markers_from_comments_and_docstrings():
    m = parse(
        '''
        def charge(amount):
            """Placeholder implementation."""
            # TODO: call the payment gateway
            return True
        '''
    )
    kinds = {(mk.line, mk.text) for mk in m.markers}
    assert (3, "placeholder") in kinds
    assert (4, "TODO") in kinds


def test_give_up_wip_marker_on_later_docstring_line():
    m = parse(
        '''
        """Pay.

        WIP: refunds missing
        """
        '''
    )
    assert [(marker.line, marker.excerpt) for marker in m.markers] == [(4, "WIP: refunds missing")]


def test_give_up_unchanged_placeholder_must_start_docstring():
    m = parse(
        '''
        """A normal description.

        ... (unchanged)
        """
        '''
    )
    assert m.markers == []


def test_test_special_casing_is_detected():
    m = parse(
        """
        import os, sys

        def price():
            if os.environ.get("PYTEST_CURRENT_TEST"):
                return 42
            if "pytest" in sys.modules:
                return 41
            return compute()
        """
    )
    lines = [mk.line for mk in m.markers if mk.kind == "test-special-case"]
    assert 5 in lines and 7 in lines


def test_sys_modules_get_test_special_casing():
    m = parse(
        """
        import sys

        def check():
            if sys.modules.get("pytest"):
                return 1
            if sys.modules.get("unittest"):
                return 2
            if sys.modules.get("yaml"):
                return 3
            return 0
        """
    )
    lines = [mk.line for mk in m.markers if mk.kind == "test-special-case"]
    assert 5 in lines
    assert 7 in lines
    assert 9 not in lines


def test_foreign_attribute_stores_are_recorded():
    m = parse(
        """
        class A:
            def __init__(self):
                self.own = 1

        def patch(obj):
            obj.extra = 2
            A.flag = True
        """
    )
    assert m.foreign_attr_stores == {"extra", "flag"}


def test_imports_in_import_guard_else_and_fallback_are_optional():
    m = parse(
        """
        try:
            from urllib3.contrib import pyopenssl
        except ImportError:
            import fallback_lib
        else:
            import OpenSSL
        try:
            x = 1
        except ValueError:
            import not_guarded
        """
    )
    flags = {i.module: i.in_try for i in m.imports}
    assert flags["urllib3.contrib"] and flags["fallback_lib"] and flags["OpenSSL"]
    assert not flags["not_guarded"]


# receiver typing, guards and shared skips (fixer) --------------------------------
def _expr(src: str) -> ast.expr:
    return ast.parse(src, mode="eval").body


@pytest.mark.parametrize(
    "src, expected",
    [
        ("dep or Mailer()", "Mailer"),
        ("Mailer() if x else dep", "Mailer"),
        ("dep if dep else None", "Mailer"),
        ("dep or Other()", ""),
        ("other or Mailer()", ""),
        ("Mailer()", "Mailer"),
        ("dep", "Mailer"),
        ("None", ""),
    ],
)
def test_value_type(src, expected):
    assert pyfacts.value_type(_expr(src), {"dep": "Mailer", "other": ""}) == expected


def test_attribute_types_declaration_wins_over_untyped_assignment():
    declared = {"dep": {"Mailer"}, "raw": {""}, "clash": {"Mailer"}}
    assigned = {"dep": {""}, "raw": {"Mailer"}, "clash": {"Other"}, "plain": {"Repo"}}
    assert pyfacts.attribute_types(declared, assigned) == {"dep": "Mailer", "plain": "Repo"}


def test_guarded_members():
    body = ast.parse('if hasattr(self.dep, "flush"):\n    pass\nx = getattr(m, "close", None)\ngetattr(m, "o")\n').body
    assert pyfacts.guarded_members(body) == {("self.dep", "flush"), ("m", "close")}


def test_attribute_error_probes():
    tries = ast.parse(
        "try:\n    a\nexcept (KeyError, AttributeError):\n    pass\n"
        "try:\n    a\nexcept:\n    pass\n"
        "try:\n    a\nexcept Exception:\n    pass\n"
    ).body
    assert [pyfacts.catches_attribute_error(t) for t in tries] == [True, True, False]
    withs = ast.parse("with contextlib.suppress(AttributeError):\n    a\nwith suppress(KeyError):\n    a\n").body
    assert [pyfacts.suppresses_attribute_error(w) for w in withs] == [True, False]


@pytest.mark.parametrize(
    "src, expected",
    [
        ("AttributeError", True),
        ("builtins.AttributeError", True),
        ("mymodule.AttributeError", False),
        ("other.Error", False),
        ("(KeyError, AttributeError)", True),
        ("(AttributeError, KeyError)", True),
        ("(build.AttributeError, KeyError)", False),
        ("(AttributeError, other.Error)", True),
        ("(mymodule.AttributeError, KeyError)", False),
        ("None", False),
    ],
)
def test_names_attribute_error(src, expected):
    """Verify _names_attribute_error correctly distinguishes builtin AttributeError."""
    node = ast.parse(src, mode="eval").body
    assert pyfacts._names_attribute_error(node) == expected


def test_pytestmark_skips_and_shared_marks_reach_every_test():
    body = ast.parse("pytestmark = [pytest.mark.anyio, pytest.mark.skipif(x, reason='y')]\n").body
    assert pyfacts.pytestmark_skips(body) == ["pytestmark: pytest.mark.skipif"]
    mod = parse(
        """
        import pytest

        pytestmark = pytest.mark.xfail


        def test_a():
            assert 1


        @pytest.mark.skip
        class TestB:
            def test_b(self):
                assert 1
        """,
        path="tests/test_x.py",
        name="tests.test_x",
        is_test=True,
    )
    assert mod.symbols["test_a"].test_skips == ["pytestmark: pytest.mark.xfail"]
    assert mod.symbols["TestB.test_b"].test_skips == ["pytestmark: pytest.mark.xfail", "pytest.mark.skip"]


def test_give_up_matches_and_excerpt():
    assert pyfacts.give_up_matches("ok. TODO later") == [("TODO", 4)]
    assert pyfacts.excerpt("  a   b  ") == "a b"
    assert pyfacts.excerpt("x" * 100, limit=10) == "xxxxxxx..."


def test_parser_records_marker_excerpts_lines_and_parse_errors():
    mod = parse('def f():\n    """Load.\n\n    Implement me later.\n    """\n    return 1  # TODO: tidy\n')
    assert [(mk.line, mk.excerpt) for mk in mod.markers] == [(4, "Implement me later."), (6, "TODO: tidy")]
    broken = parse("x = 1\ndef f(:\n    pass\n")
    assert broken.parse_error and broken.parse_error_line == 2


def test_guarded_accesses_are_not_typed_member_accesses():
    mod = parse(
        """
        class Mailer:
            def send(self):
                return 1


        def go(m: Mailer):
            if hasattr(m, "flush"):
                m.flush()
            try:
                m.close()
            except AttributeError:
                pass

            def later():
                return m.late()

            return m.send(), later
        """
    )
    assert sorted(a.attr for a in mod.member_accesses) == ["late", "send"]


def test_patched_self_calls_positive_cases():
    mod = parse(
        """
        import pytest
        import app.store
        import app.store as st
        from app import store

        def test_direct(monkeypatch):
            monkeypatch.setattr("app.store.save", lambda n: "[1]")
            assert app.store.save(1) == "[1]"

        def test_import_aliases(monkeypatch):
            monkeypatch.setattr("app.store.save", lambda n: "[1]")
            assert store.save(1) == "[1]"
            assert st.save(1) == "[1]"

        def test_local_import_alias(monkeypatch):
            from app import store as local_store
            monkeypatch.setattr("app.store.save", lambda n: "[1]")
            assert local_store.save(1) == "[1]"

        def test_keyword_args_and_raising(monkeypatch):
            monkeypatch.setattr(target="app.store.save", value=lambda n: "[1]", raising=False)
            assert app.store.save(1) == "[1]"

        def test_assigned_result(monkeypatch):
            monkeypatch.setattr("app.store.save", lambda n: "[1]")
            result = app.store.save(1)
            assert result == "[1]"

        def test_unittest_and_raises(self, monkeypatch):
            monkeypatch.setattr("app.store.save", lambda n: "[1]")
            self.assertEqual(app.store.save(1), "[1]")
            with pytest.raises(ValueError):
                app.store.save(2)

        async def test_async(monkeypatch):
            monkeypatch.setattr("app.store.save", lambda n: "[1]")
            assert await app.store.save(1) == "[1]"

        def test_context_inside(monkeypatch):
            with monkeypatch.context():
                monkeypatch.setattr("app.store.save", lambda n: "[1]")
                assert app.store.save(1) == "[1]"
        """,
        path="tests/test_store.py",
        name="tests.test_store",
        is_test=True,
    )
    for name in (
        "test_direct",
        "test_import_aliases",
        "test_local_import_alias",
        "test_keyword_args_and_raising",
        "test_assigned_result",
        "test_unittest_and_raises",
        "test_async",
        "test_context_inside",
    ):
        assert mod.symbols[name].test_patched_calls == ["app.store.save"], name


def test_patched_self_calls_near_misses_stay_silent():
    mod = parse(
        """
        import app.store
        import app.payment
        import app.service
        from app.store import save

        def test_dependency_mock(monkeypatch):
            monkeypatch.setattr("app.gateway.send", lambda x: "ok")
            assert app.payment.charge(100) == "ok"

        def test_no_direct_assert(monkeypatch):
            called = []
            monkeypatch.setattr("app.store.save", lambda n: called.append(n))
            app.service.save_item(1)
            assert called == [1]

        def test_similar_prefix(monkeypatch):
            monkeypatch.setattr("app.store.save", lambda n: "[1]")
            assert app.store.save_all(1) == "[1]"
            assert app.store.saver(1) == "[1]"

        def test_bare_import_not_rebound(monkeypatch):
            monkeypatch.setattr("app.store.save", lambda n: "[1]")
            assert save(1) == "[1]"

        def test_patched_call_used_as_argument(monkeypatch):
            monkeypatch.setattr("app.store.save", lambda n: "[1]")
            assert app.service.format(app.store.save(1)) == "formatted:[1]"

        def test_assert_before_patch(monkeypatch):
            assert app.store.save(1) == "[1]"
            monkeypatch.setattr("app.store.save", lambda n: "[2]")

        def test_undo_clears_patch(monkeypatch):
            monkeypatch.setattr("app.store.save", lambda n: "[1]")
            result = app.store.save(1)
            monkeypatch.undo()
            assert app.store.save(1) == "[1]"
            assert result == "[1]"

        def test_context_does_not_leak(monkeypatch):
            with monkeypatch.context():
                monkeypatch.setattr("app.store.save", lambda n: "[1]")
            assert app.store.save(1) == "[1]"

        def test_if_patch_does_not_leak(monkeypatch, flag):
            if flag:
                monkeypatch.setattr("app.store.save", lambda n: "[1]")
            assert app.store.save(1) == "[1]"

        def test_reassigned_result(monkeypatch):
            monkeypatch.setattr("app.store.save", lambda n: "[1]")
            result = app.store.save(1)
            result = app.service.format(result)
            assert result == "formatted:[1]"

        def test_branch_reassignment_invalidates(monkeypatch, flag):
            monkeypatch.setattr("app.store.save", lambda n: "[1]")
            result = app.store.save(1)
            if flag:
                result = app.service.format(result)
            assert result == "[1]"

        def test_shadowed_by_fixture(monkeypatch, app):
            monkeypatch.setattr("app.store.save", lambda n: "[1]")
            assert app.store.save(1) == "[1]"

        def test_shadowed_by_local(monkeypatch):
            monkeypatch.setattr("app.store.save", lambda n: "[1]")
            app = object()
            assert app.store.save(1) == "[1]"

        def test_dynamic_and_object_targets(monkeypatch, target):
            monkeypatch.setattr(target, lambda n: "[1]")
            monkeypatch.setattr(app.store, "save", lambda n: "[1]")
            monkeypatch.setattr("single", lambda n: "[1]")
            monkeypatch.setattr("app.store.save", name="save", value=lambda n: "[1]")
            assert app.store.save(1) == "[1]"

        def test_attribute_not_called(monkeypatch):
            monkeypatch.setattr("app.store.TIMEOUT", 5)
            assert app.store.TIMEOUT == 5
        """,
        path="tests/test_store.py",
        name="tests.test_store",
        is_test=True,
    )
    for qual, sym in mod.symbols.items():
        if sym.test_asserts >= 0:
            assert sym.test_patched_calls == [], qual


def test_patched_self_calls_respects_module_level_shadowing():
    mod = parse(
        """
        app = object()

        def test_shadowed_module_global(monkeypatch):
            monkeypatch.setattr("app.store.save", lambda n: "[1]")
            assert app.store.save(1) == "[1]"
        """,
        path="tests/test_store.py",
        name="tests.test_store",
        is_test=True,
    )
    assert mod.symbols["test_shadowed_module_global"].test_patched_calls == []


@pytest.mark.parametrize(
    "raw, expected",
    [
        ("data/r.json", "data/r.json"),
        ("././data/r.json", "data/r.json"),
        ("data//r.json", "data/r.json"),
        ("data/./r.json", "data/r.json"),
        (r"data\.\r.json", "data/r.json"),
        ("data/sub/../r.json", "data/r.json"),
        ("/data/r.json", "/data/r.json"),
        ("//data//./r.json", "/data/r.json"),
        (".", ""),
    ],
)
def test_normalise_data_path_collapses_internal_and_preserves_absolute(raw, expected):
    assert pyfacts.normalise_data_path(raw) == expected


@pytest.mark.parametrize(
    "path, expected",
    [
        ("/data/r.json", True),
        (r"C:\data\r.json", True),
        (r"data\r.json", False),
        ("data/r.json", False),
        ("./data/r.json", False),
    ],
)
def test_is_absolute_data_path(path, expected):
    assert pyfacts.is_absolute_data_path(path) is expected


def test_file_error_and_suppress_helpers_are_narrow():
    bare_try = ast.parse("try:\n    pass\nexcept:\n    pass\n").body[0]
    custom_try = ast.parse("try:\n    pass\nexcept my_mod.OSError:\n    pass\n").body[0]
    custom_exc_try = ast.parse("try:\n    pass\nexcept my_mod.Exception:\n    pass\n").body[0]
    exc_try = ast.parse("try:\n    pass\nexcept Exception:\n    pass\n").body[0]
    base_exc_try = ast.parse("try:\n    pass\nexcept builtins.BaseException:\n    pass\n").body[0]
    builtin_try = ast.parse("try:\n    pass\nexcept builtins.FileNotFoundError:\n    pass\n").body[0]
    assert isinstance(bare_try, ast.Try) and pyfacts.catches_file_error(bare_try)
    assert isinstance(custom_try, ast.Try) and not pyfacts.catches_file_error(custom_try)
    assert isinstance(custom_exc_try, ast.Try) and not pyfacts.catches_file_error(custom_exc_try)
    assert isinstance(exc_try, ast.Try) and pyfacts.catches_file_error(exc_try)
    assert isinstance(base_exc_try, ast.Try) and pyfacts.catches_file_error(base_exc_try)
    assert isinstance(builtin_try, ast.Try) and pyfacts.catches_file_error(builtin_try)

    custom_with = ast.parse("with my_obj.suppress(FileNotFoundError):\n    pass\n").body[0]
    stdlib_with = ast.parse("with contextlib.suppress(FileNotFoundError):\n    pass\n").body[0]
    direct_with = ast.parse("with suppress(OSError):\n    pass\n").body[0]
    ctx_import = [ImportRef("contextlib", "suppress", "suppress", 1)]
    other_import = [ImportRef("my_mod", "suppress", "suppress", 1)]
    assert isinstance(custom_with, ast.With) and not pyfacts.suppresses_file_error(custom_with)
    assert isinstance(stdlib_with, ast.With) and pyfacts.suppresses_file_error(stdlib_with)
    assert isinstance(direct_with, ast.With) and not pyfacts.suppresses_file_error(direct_with)
    assert pyfacts.suppresses_file_error(direct_with, imports=ctx_import)
    assert not pyfacts.suppresses_file_error(direct_with, imports=other_import)
    assert not pyfacts.suppresses_file_error(direct_with, imports=ctx_import, shadowed={"suppress"})

    custom_raises = ast.parse("with pytest.raises(my_mod.OSError):\n    pass\n").body[0]
    broad_raises = ast.parse("with pytest.raises(Exception):\n    pass\n").body[0]
    base_raises = ast.parse("with pytest.raises(BaseException):\n    pass\n").body[0]
    assert isinstance(custom_raises, ast.With) and not pyfacts.expects_file_error(custom_raises)
    assert isinstance(broad_raises, ast.With) and not pyfacts.expects_file_error(broad_raises)
    assert isinstance(base_raises, ast.With) and not pyfacts.expects_file_error(base_raises)

    for bad_raises in (
        "with custom.raises(FileNotFoundError):\n    pass\n",
        "with self.raises(FileNotFoundError):\n    pass\n",
        "with raises(FileNotFoundError):\n    pass\n",
        "with self.assertRaisesCustom(FileNotFoundError):\n    pass\n",
        "with helper.assertRaises(FileNotFoundError):\n    pass\n",
    ):
        node = ast.parse(bad_raises).body[0]
        assert isinstance(node, ast.With) and not pyfacts.expects_file_error(node), bad_raises

    direct_raises = ast.parse("with raises(FileNotFoundError):\n    pass\n").body[0]
    pytest_raises_import = [ImportRef("pytest", "raises", "raises", 1)]
    assert isinstance(direct_raises, ast.With) and pyfacts.expects_file_error(
        direct_raises, imports=pytest_raises_import
    )
    assert not pyfacts.expects_file_error(direct_raises, imports=[ImportRef("my_mod", "raises", "raises", 1)])
    assert not pyfacts.expects_file_error(direct_raises, imports=pytest_raises_import, shadowed={"raises"})

    ok_unittest = ast.parse("with self.assertRaisesRegex(OSError, 'missing'):\n    pass\n").body[0]
    assert isinstance(ok_unittest, ast.With) and pyfacts.expects_file_error(ok_unittest)

    for bad_assert in (
        "self.assertRaises(my_mod.FileNotFoundError, open, 'data/r.json')\n",
        "helper.assertRaises(FileNotFoundError, open, 'data/r.json')\n",
        "self.assertRaisesCustom(FileNotFoundError, open, 'data/r.json')\n",
    ):
        call = ast.parse(bad_assert).body[0].value
        assert isinstance(call, ast.Call) and not pyfacts.is_file_error_assert_raises(call), bad_assert

    for bad_guard in (
        'exists("data/r.json")',
        'isfile("data/r.json")',
        'path.exists("data/r.json")',
        'os.path.lexists("data/r.json")',
        'Path("data/r.json").exists()',
    ):
        expr = ast.parse(bad_guard, mode="eval").body
        assert pyfacts.file_existence_guards(expr) == (set(), set()), bad_guard

    path_import = [ImportRef("pathlib", "Path", "Path", 1)]
    other_path_import = [ImportRef("my_lib", "Path", "Path", 1)]
    for good_guard in (
        'os.path.exists("data/r.json")',
        'os.path.isfile("data/r.json")',
        'os.access("data/r.json", os.R_OK)',
        'pathlib.Path("data/r.json").exists()',
        'pathlib.Path("data/r.json").is_file()',
    ):
        expr = ast.parse(good_guard, mode="eval").body
        assert pyfacts.file_existence_guards(expr) == ({"data/r.json"}, set()), good_guard

    path_exists_expr = ast.parse('Path("data/r.json").exists()', mode="eval").body
    assert pyfacts.file_existence_guards(path_exists_expr, imports=path_import) == ({"data/r.json"}, set())
    assert pyfacts.file_existence_guards(path_exists_expr, imports=other_path_import) == (set(), set())
    assert pyfacts.file_existence_guards(path_exists_expr, imports=path_import, shadowed={"Path"}) == (set(), set())

    posix_read = ast.parse('PosixPath("data/r.json").read_text()', mode="eval").body
    assert isinstance(posix_read, ast.Call)
    assert pyfacts.read_path_literal(posix_read) is None
    assert pyfacts.read_path_literal(posix_read, imports=[ImportRef("my_lib", "PosixPath", "PosixPath", 1)]) is None
    assert (
        pyfacts.read_path_literal(posix_read, imports=[ImportRef("pathlib", "PosixPath", "PosixPath", 1)]) is not None
    )

    assert not pyfacts.terminates_scope(ast.parse("logger.skip()").body[0])
    assert not pyfacts.terminates_scope(ast.parse("manager.exit()").body[0])
    assert not pyfacts.terminates_scope(ast.parse("continue").body[0])
    assert not pyfacts.terminates_scope(ast.parse("break").body[0])
    assert pyfacts.terminates_scope(ast.parse("return None").body[0])
    assert pyfacts.terminates_scope(ast.parse("raise ValueError()").body[0])
    assert pyfacts.terminates_scope(ast.parse("sys.exit(1)").body[0])
    assert pyfacts.terminates_scope(ast.parse("pytest.skip('missing')").body[0])


def test_read_path_literal_open_imports_and_shadowing():
    def call(src: str) -> ast.Call:
        node = ast.parse(src, mode="eval").body
        assert isinstance(node, ast.Call)
        return node

    bare_open = call('open("data/r.json")')
    assert pyfacts.read_path_literal(bare_open, imports=[]) is not None
    assert pyfacts.read_path_literal(bare_open, imports=[], shadowed={"open"}) is None
    assert pyfacts.read_path_literal(bare_open, imports=[ImportRef("my_mod", "open", "open", 1)]) is None
    assert (
        pyfacts.read_path_literal(
            bare_open,
            imports=[ImportRef("a", "open", "open", 1), ImportRef("b", "open", "open", 1)],
        )
        is None
    )
    assert pyfacts.read_path_literal(bare_open, imports=[ImportRef("", "open", "open", 1)]) is None
    assert pyfacts.read_path_literal(call('open(file="data/r.json")'), imports=[]) is not None
    assert (
        pyfacts.read_path_literal(call('open(file="data/r.json")'), imports=[ImportRef("my_mod", "open", "open", 1)])
        is None
    )

    builtins_open = call('builtins.open("data/r.json")')
    assert pyfacts.read_path_literal(builtins_open, imports=[ImportRef("builtins", None, "builtins", 1)]) is not None
    assert pyfacts.read_path_literal(builtins_open, imports=[]) is None
    assert pyfacts.read_path_literal(builtins_open, imports=[ImportRef("my_b", None, "builtins", 1)]) is None
    assert (
        pyfacts.read_path_literal(
            builtins_open, imports=[ImportRef("builtins", None, "builtins", 1)], shadowed={"builtins"}
        )
        is None
    )
    assert (
        pyfacts.read_path_literal(call('bi.open("data/r.json")'), imports=[ImportRef("builtins", None, "bi", 1)])
        is not None
    )

    io_open = call('io.open("data/r.json")')
    assert pyfacts.read_path_literal(io_open, imports=[ImportRef("io", None, "io", 1)]) is not None
    assert pyfacts.read_path_literal(io_open, imports=[]) is None
    assert pyfacts.read_path_literal(io_open, imports=[ImportRef("my_mod", "io", "io", 1)]) is None
    assert pyfacts.read_path_literal(io_open, imports=[ImportRef("io", None, "io", 1)], shadowed={"io"}) is None
    assert (
        pyfacts.read_path_literal(call('my_io.open("data/r.json")'), imports=[ImportRef("io", None, "my_io", 1)])
        is not None
    )
    io_alias = [ImportRef("io", "open", "io_open", 1)]
    assert pyfacts.read_path_literal(call('io_open("data/r.json", "r")'), imports=io_alias) is not None
    assert pyfacts.read_path_literal(call('io_open("data/r.json", "w")'), imports=io_alias) is None

    codecs_open = call('codecs.open(filename="data/r.json")')
    codecs_mod = [ImportRef("codecs", None, "codecs", 1)]
    codecs_alias = [ImportRef("codecs", "open", "c_open", 1)]
    assert pyfacts.read_path_literal(codecs_open, imports=codecs_mod) is not None
    assert pyfacts.read_path_literal(codecs_open, imports=[]) is None
    assert pyfacts.read_path_literal(codecs_open, imports=codecs_mod, shadowed={"codecs"}) is None
    assert pyfacts.read_path_literal(call('c_open(filename="data/r.json")'), imports=codecs_alias) is not None
    assert pyfacts.read_path_literal(call('c_open(filename="data/r.json", mode="wb")'), imports=codecs_alias) is None


def test_file_existence_guards_os_imports_and_shadowing():
    def expr(src: str) -> ast.expr:
        return ast.parse(src, mode="eval").body

    os_exists = expr('os.path.exists("data/r.json")')
    assert pyfacts.file_existence_guards(os_exists, imports=[ImportRef("os", None, "os", 1)]) == (
        {"data/r.json"},
        set(),
    )
    assert pyfacts.file_existence_guards(os_exists, imports=[ImportRef("os.path", None, "os.path", 1)]) == (
        {"data/r.json"},
        set(),
    )
    assert pyfacts.file_existence_guards(os_exists, imports=[]) == (set(), set())
    assert pyfacts.file_existence_guards(os_exists, imports=[ImportRef("my_os", None, "os", 1)]) == (set(), set())
    assert pyfacts.file_existence_guards(os_exists, imports=[ImportRef("os", None, "os", 1)], shadowed={"os"}) == (
        set(),
        set(),
    )

    assert pyfacts.file_existence_guards(
        expr('my_os.path.isfile("data/r.json")'), imports=[ImportRef("os", None, "my_os", 1)]
    ) == ({"data/r.json"}, set())
    assert pyfacts.file_existence_guards(
        expr('osp.exists("data/r.json")'), imports=[ImportRef("os.path", None, "osp", 1)]
    ) == ({"data/r.json"}, set())
    assert pyfacts.file_existence_guards(
        expr('path.isfile("data/r.json")'), imports=[ImportRef("os", "path", "path", 1)]
    ) == ({"data/r.json"}, set())
    assert pyfacts.file_existence_guards(
        expr('path.isfile("data/r.json")'), imports=[ImportRef("my_mod", "path", "path", 1)]
    ) == (set(), set())
    assert pyfacts.file_existence_guards(
        expr('ex("data/r.json")'), imports=[ImportRef("os.path", "exists", "ex", 1)]
    ) == ({"data/r.json"}, set())
    assert pyfacts.file_existence_guards(
        expr('ex("data/r.json")'), imports=[ImportRef("os.path", "exists", "ex", 1)], shadowed={"ex"}
    ) == (set(), set())
    assert pyfacts.file_existence_guards(
        expr('my_os.access("data/r.json", my_os.R_OK)'), imports=[ImportRef("os", None, "my_os", 1)]
    ) == ({"data/r.json"}, set())
    assert pyfacts.file_existence_guards(expr('my_os.access("data/r.json", my_os.R_OK)'), imports=[]) == (
        set(),
        set(),
    )


def test_write_path_literal_and_chdir_helpers():
    def call(src: str) -> ast.Call:
        node = ast.parse(src, mode="eval").body
        assert isinstance(node, ast.Call)
        return node

    path_import = [ImportRef("pathlib", "Path", "Path", 1)]
    codecs_import = [ImportRef("codecs", None, "codecs", 1)]
    assert pyfacts.write_path_literal(call('open("data/r.json", "w")'), imports=[]) is not None
    assert pyfacts.write_path_literal(call('open("data/r.json", "a")'), imports=[]) is not None
    assert pyfacts.write_path_literal(call('open("data/r.json", "x")'), imports=[]) is not None
    assert pyfacts.write_path_literal(call('open("data/r.json", mode="wb")'), imports=[]) is not None
    assert pyfacts.write_path_literal(call('open("data/r.json", "w+")'), imports=[]) is not None
    assert pyfacts.write_path_literal(call('open("data/r.json", "r")'), imports=[]) is None
    assert pyfacts.write_path_literal(call('open("data/r.json", "r+")'), imports=[]) is None
    assert pyfacts.write_path_literal(call('open("data/r.json")'), imports=[]) is None
    assert pyfacts.write_path_literal(call('open("data/r.json", mode)'), imports=[]) is None
    assert pyfacts.write_path_literal(call('open("data/r.json", "w")'), imports=[], shadowed={"open"}) is None
    assert pyfacts.write_path_literal(call('Path("data/r.json").write_text("x")'), imports=path_import) is not None
    assert pyfacts.write_path_literal(call('Path("data/r.json").write_bytes(b"x")'), imports=path_import) is not None
    assert pyfacts.write_path_literal(call('Path("data/r.json").open("w")'), imports=path_import) is not None
    assert pyfacts.write_path_literal(call('Path("data/r.json").open("r")'), imports=path_import) is None
    assert pyfacts.write_path_literal(call('Path("data/r.json").write_text("x")'), imports=[]) is None
    assert (
        pyfacts.write_path_literal(call('codecs.open(filename="data/r.json", mode="w")'), imports=codecs_import)
        is not None
    )

    assert pyfacts.is_chdir_call(call("monkeypatch.chdir(tmp_path)"), imports=[], shadowed={"monkeypatch"})
    assert pyfacts.is_chdir_call(call("os.chdir(tmp_path)"), imports=[ImportRef("os", None, "os", 1)])
    assert pyfacts.is_chdir_call(call("my_os.chdir(tmp_path)"), imports=[ImportRef("os", None, "my_os", 1)])
    assert pyfacts.is_chdir_call(call("chdir(tmp_path)"), imports=[ImportRef("os", "chdir", "chdir", 1)])
    assert not pyfacts.is_chdir_call(call("os.chdir(tmp_path)"), imports=[])
    assert not pyfacts.is_chdir_call(
        call("os.chdir(tmp_path)"), imports=[ImportRef("os", None, "os", 1)], shadowed={"os"}
    )


@pytest.mark.parametrize(
    "text",
    [
        "A todo item.",
        "The todo list",
        "All todos",
        "# Display the todo item",
        "# Return the TODO list",
    ],
)
def test_give_up_ignores_todo_nouns(text):
    assert pyfacts.give_up_markers(text) == []
    assert pyfacts.give_up_matches(text) == []


def test_give_up_todo_class_docstring():
    m = parse(
        '''
        class Todo:
            """A todo item."""
        '''
    )
    assert m.markers == []


def test_give_up_todo_class_with_real_markers():
    m = parse(
        '''
        class Todo:
            """A todo item."""

            def total(self):
                """TODO"""
                # TODO: check the total
                return 0
        '''
    )
    assert [(mk.text, mk.excerpt) for mk in m.markers] == [
        ("TODO", "TODO"),
        ("TODO", "TODO: check the total"),
    ]


def test_give_up_todo_noun_before_real_marker():
    text = "A todo item. TODO: check the total"
    assert pyfacts.give_up_matches(text) == [
        ("TODO", text.index("TODO")),
    ]


@pytest.mark.parametrize(
    "text",
    [
        "# TODO list all users",
        "# TODO: create a todo item",
        "# todo later",
        "# FIXME: handle errors",
    ],
)
def test_give_up_preserves_actionable_todo_markers(text):
    assert "TODO" in pyfacts.give_up_markers(text)


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        ("cart = Cart()", {"cart": "Cart"}),
        ("cart, count = Cart(), 2", {"cart": "Cart", "count": ""}),
        ("cart, other = Cart(), Order()", {"cart": "Cart", "other": "Order"}),
        ("cart, other = get_objects()", {"cart": "", "other": ""}),
        ("cart, *other = Cart(), Order()", {"cart": "", "other": ""}),
        ("cart, *other = get_objects()", {"cart": "", "other": ""}),
        ("cart, other = *xs, Order()", {"cart": "", "other": ""}),
        ("cart, other = Cart(), Order(), 3", {"cart": "", "other": ""}),
        ("cart, other = dep, Order()", {"cart": "", "other": "Order"}),
        ("(a, b), c = (Cart(), Order()), 2", {"a": "", "b": "", "c": ""}),
        ("cart, other = Cart(), 1\ncart = Order()", {"cart": "", "other": ""}),
        ("cart, other = Cart(), 1\ncart, count = Cart(), 2", {"cart": "Cart", "other": "", "count": ""}),
    ],
)
def test_local_types_tuple_assignment(source, expected):
    import ast

    assert pyfacts.local_types(None, ast.parse(source).body) == expected
