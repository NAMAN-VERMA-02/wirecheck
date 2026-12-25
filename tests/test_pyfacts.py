"""Part A, steps A11–A15: facts for interface, member and honesty checks."""

import ast
from textwrap import dedent

import pytest

from wirecheck import pyfacts
from wirecheck.model import ParamSpec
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
        """
    )
    calls = {(c.callee, c.call.line): c.call for c in m.name_calls}
    first = calls[("create_user", 5)]
    assert first.nargs == 1 and first.kwnames == ["name"] and first.checkable
    second = calls[("users.create_user", 6)]
    assert second.kwnames == ["role"]
    assert not calls[("helper", 7)].checkable
    assert not calls[("helper", 8)].checkable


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
    assert t(expr("list[Foo]")) == ""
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
        ("# your code goes here", "your code here"),
        ("# Add your code here", "your code here"),
        ("# the real call would go here", "would go here"),
        ("# actual API call goes here", "would go here"),
        ("# TBD", "TBD"),
        ("# TBD: choose retry delay", "TBD"),
        ("# stubbed out", "stubbed out"),
        ("# this handler is stubbed-out", "stubbed out"),
        ("# skipping validation for now", "skipping for now"),
        ("# for now, skip auth checks", "skipping for now"),
        ("# not production ready", "not production ready"),
        ("# not ready for production", "not production ready"),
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
        "# your code runs here inside a sandbox",
        "# format your code here before pushing",
        "# an extra column would go here if enabled",
        "# parse the TBD_STATUS environment variable",
        "# use a stubbed client in unit tests",
        "# skipping validation is allowed for admins",
        "# verify the build is production ready before release",
    ],
)
def test_give_up_markers_ignore_ordinary_comments(text):
    assert pyfacts.give_up_markers(text) == []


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
