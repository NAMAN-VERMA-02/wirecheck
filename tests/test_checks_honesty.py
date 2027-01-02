"""Honesty rules WC401–WC404."""

import json
from textwrap import dedent

import pytest

from helpers_repo import Repo, findings_for
from wirecheck.index import _cache_path

BASE = {
    "app/__init__.py": "",
    "app/pay.py": """
        def charge(amount):
            return amount * 100
    """,
    "tests/test_pay.py": """
        import pytest
        from app.pay import charge


        def test_charge():
            assert charge(1) == 100
            assert charge(0) == 0


        def test_negative():
            assert charge(-1) == -100
    """,
}


@pytest.fixture
def repo(tmp_path):
    return Repo(tmp_path).write(BASE).commit()


def _pay(extra: str) -> dict:
    return {"app/pay.py": dedent(BASE["app/pay.py"]) + "\n\n" + dedent(extra)}


# WC401 ------------------------------------------------------------------------------
@pytest.mark.parametrize(
    "metadata",
    ["down_revision = None", 'down_revision: tuple[str, str] = ("left", "right")'],
)
def test_wc401_allows_empty_alembic_hooks(repo, metadata):
    repo.write({"revisions/merge.py": f"{metadata}\n\ndef upgrade():\n    pass\n\ndef downgrade():\n    pass\n"})
    # Check both a fresh parse and the cached module facts.
    assert not findings_for(repo.check(use_cache=True), "WC401")
    assert not findings_for(repo.check(use_cache=True), "WC401")


@pytest.mark.parametrize("metadata", ["", "down_revision: str\n", "from app.pay import down_revision\n"])
def test_wc401_reports_empty_upgrade_without_revision_assignment(repo, metadata):
    repo.write({"app/maintenance.py": f"{metadata}\ndef upgrade():\n    pass\n"})
    (f,) = findings_for(repo.check(), "WC401")
    assert f.symbol == "upgrade" and f.severity.value == "warning"


def test_wc401_reports_other_stubs_in_an_alembic_revision(repo):
    repo.write(
        {
            "migrations/versions/revision.py": """\
                down_revision = "previous"

                def upgrade():
                    raise NotImplementedError

                def downgrade():
                    pass

                def helper():
                    pass
                """
        }
    )
    assert {f.symbol for f in findings_for(repo.check(), "WC401")} == {"upgrade", "helper"}


@pytest.mark.parametrize(
    "body, severity",
    [
        ("raise NotImplementedError", "error"),
        ("raise NotImplemented", "error"),
        ("raise NotImplemented('soon')", "error"),
        ('return "not implemented"', "error"),
        ('return "not yet implemented"', "error"),
        ('print("not implemented yet")', "error"),
        ('assert False, "TODO"', "error"),
        ('assert False, "not implemented"', "error"),
        ("# TODO: call the gateway\n    pass", "error"),
        ("pass", "warning"),
        ("...", "warning"),
        ("'''Refund an order.'''", "warning"),
    ],
)
def test_wc401_placeholder_bodies(repo, body, severity):
    repo.write(_pay(f"def refund(order):\n    {body}\n"))
    (f,) = findings_for(repo.check(), "WC401")
    assert "refund" in f.message and f.severity.value == severity
    if body.startswith("raise NotImplemented") and "Error" not in body:
        assert "`raise NotImplemented`" in f.message and "NotImplementedError" not in f.message
        assert "not an exception" in f.hint and "TypeError" in f.hint
    elif body.startswith("raise NotImplementedError"):
        assert "`raise NotImplementedError`" in f.message


@pytest.mark.parametrize(
    "import_line, guard",
    [
        ("from typing import TYPE_CHECKING", "TYPE_CHECKING"),
        ("import typing", "typing.TYPE_CHECKING"),
    ],
)
def test_wc401_silent_for_type_checking_stub(repo, import_line, guard):
    repo.write(
        _pay(
            f"""
            {import_line}

            def make_helper():
                return charge

            if {guard}:
                def helper(a: int) -> int: ...
            else:
                helper = make_helper()
            """
        )
    )
    for _ in range(2):  # the second run reads the cache
        assert not findings_for(repo.check(use_cache=True), "WC401")


def test_wc401_reports_pass_in_type_checking_else(repo):
    repo.write(
        _pay(
            """
            from typing import TYPE_CHECKING

            if TYPE_CHECKING:
                def helper(a: int) -> int: ...
            else:
                def helper(a: int) -> int: pass
            """
        )
    )
    (f,) = findings_for(repo.check(), "WC401")
    assert "helper" in f.message and "`pass`" in f.message


def test_wc401_silent_for_normal_messages_and_http_501(repo):
    repo.write(
        _pay(
            """
            def missing_item(order):
                return "not found"


            def http_501_text(request):
                return "501 Not Implemented"


            def http_501_tuple(request):
                return (501, "Not Implemented")


            def http_501_dict(request):
                return {"status": 501, "error": "Not Implemented"}


            def print_normal(order):
                print("refunded")


            def log_and_return(order):
                print(order)
                return "not implemented"


            def assert_condition(order):
                assert order, "TODO"


            def assert_unreachable(order):
                assert False, "unreachable"
            """
        )
    )
    assert not findings_for(repo.check(), "WC401")


def test_wc401_silent_for_return_not_implemented(repo):
    repo.write(
        _pay(
            """
            class Money:
                def __init__(self, cents):
                    self.cents = cents

                def __eq__(self, other):
                    return NotImplemented

                def add(self, other):
                    return NotImplemented
            """
        )
    )
    assert not findings_for(repo.check(), "WC401")


def test_wc401_silent_for_abstract_protocol_base_and_noop(repo):
    repo.write(
        _pay(
            """
            import abc
            from typing import Protocol


            class Gateway(abc.ABC):
                @abc.abstractmethod
                def send(self, amount): ...


            class Sink(Protocol):
                def write(self, data): ...


            class Plugin:
                def on_event(self, event):
                    pass


            class Real(Plugin):
                def on_event(self, event):
                    return event


            def noop(*args):
                pass
            """
        )
    )
    assert not findings_for(repo.check(), "WC401")


def test_wc401_silent_for_empty_override_of_concrete_method(repo):
    repo.write(
        _pay(
            """
            class Loud:
                def log(self, message):
                    print(message)


            class Quiet(Loud):
                def log(self, message):
                    pass
            """
        )
    )
    assert not findings_for(repo.check(), "WC401")


@pytest.mark.parametrize("body", ["pass", "...", "raise NotImplementedError"])
def test_wc401_empty_override_of_placeholder_stays_silent(repo, body):
    repo.write(
        _pay(
            f"""
            class Parent:
                def log(self, message):
                    {body}


            class Child(Parent):
                def log(self, message):
                    pass
            """
        )
    )
    assert all(f.symbol != "Child.log" for f in findings_for(repo.check(), "WC401"))


@pytest.mark.parametrize("body, count", [("...", 0), ("print(message)", 1)])
def test_wc401_empty_override_of_abstract_method_with_a_body_is_reported(repo, body, count):
    repo.write(
        _pay(
            f"""
            from abc import ABC, abstractmethod


            class Parent(ABC):
                @abstractmethod
                def log(self, message):
                    {body}


            class Child(Parent):
                def log(self, message):
                    pass
            """
        )
    )
    assert [f.symbol for f in findings_for(repo.check(), "WC401")] == ["Child.log"] * count


@pytest.mark.parametrize(
    "import_line, decorator",
    [
        ("from abc import abstractmethod as abstract", "abstract"),
        ("import abc as a", "a.abstractmethod"),
    ],
)
def test_wc401_empty_override_of_aliased_abstract_method_is_reported(repo, import_line, decorator):
    repo.write(
        _pay(
            f"""
            from abc import ABC
            {import_line}

            class Parent(ABC):
                @{decorator}
                def log(self, message):
                    print(message)

            class Child(Parent):
                def log(self, message):
                    pass
            """
        )
    )
    (f,) = findings_for(repo.check(), "WC401")
    assert f.symbol == "Child.log"


@pytest.mark.parametrize(
    "abstract_decorator, decorator, args",
    [
        ("abc.abstractclassmethod", "classmethod", "cls, message"),
        ("abc.abstractstaticmethod", "staticmethod", "message"),
    ],
)
def test_wc401_empty_override_of_legacy_abstract_method_is_reported(repo, abstract_decorator, decorator, args):
    repo.write(
        _pay(
            f"""
            import abc


            class Parent(abc.ABC):
                @{abstract_decorator}
                def log({args}):
                    print(message)


            class Child(Parent):
                @{decorator}
                def log({args}):
                    pass
            """
        )
    )
    (f,) = findings_for(repo.check(), "WC401")
    assert f.symbol == "Child.log"
    assert f.severity.value == "warning"


@pytest.mark.parametrize(
    "import_line, base, method, args",
    [
        ("from http.server import BaseHTTPRequestHandler", "BaseHTTPRequestHandler", "log_message", "self, *args"),
        ("from http.server import BaseHTTPRequestHandler as Handler", "Handler", "log_message", "self, *args"),
        ("import cmd", "cmd.Cmd", "emptyline", "self"),
    ],
)
def test_wc401_silent_for_standard_library_empty_override(repo, import_line, base, method, args):
    repo.write(
        _pay(
            f"""
            {import_line}


            class Quiet({base}):
                def {method}({args}):
                    pass
            """
        )
    )
    assert not findings_for(repo.check(), "WC401")


@pytest.mark.parametrize(
    "bases, reported",
    [
        ("Parent, cmd.Cmd", True),
        ("cmd.Cmd, Parent", False),
    ],
)
def test_wc401_empty_override_respects_base_order(repo, bases, reported):
    repo.write(
        _pay(
            f"""
            import abc
            import cmd


            class Parent:
                @abc.abstractmethod
                def emptyline(self):
                    print(1)


            class Child({bases}):
                def emptyline(self):
                    pass
            """
        )
    )
    findings = findings_for(repo.check(), "WC401")
    if reported:
        (f,) = findings
        assert f.symbol == "Child.emptyline"
    else:
        assert not findings


def test_wc401_empty_override_name_alone_is_not_enough(repo):
    repo.write(
        _pay(
            """
            class Logger:
                def log_message(self, *args):
                    pass
            """
        )
    )
    (f,) = findings_for(repo.check(), "WC401")
    assert f.symbol == "Logger.log_message"


def test_wc401_empty_override_exemption_does_not_hide_not_implemented(repo):
    repo.write(
        _pay(
            """
            class Parent:
                def log(self, message):
                    print(message)


            class Child(Parent):
                def log(self, message):
                    raise NotImplementedError
            """
        )
    )
    (f,) = findings_for(repo.check(), "WC401")
    assert f.symbol == "Child.log"
    assert f.severity.value == "error"


@pytest.mark.parametrize(
    "body",
    [
        "# TODO: implement logging\n                    pass",
        "pass  # TODO: implement logging",
    ],
)
def test_wc401_empty_override_with_todo_is_reported(repo, body):
    repo.write(
        _pay(
            f"""
            class Parent:
                def log(self, message):
                    print(message)


            class Child(Parent):
                def log(self, message):
                    {body}
            """
        )
    )
    (f,) = findings_for(repo.check(), "WC401")
    assert f.symbol == "Child.log"
    assert f.severity.value == "error"
    assert "TODO" in f.message


@pytest.mark.parametrize("name", ["NullLogger", "NoopLogger", "DummyLogger", "FakeClient", "HTTPStub"])
def test_wc401_silent_for_class_that_is_empty_on_purpose(repo, name):
    repo.write(_pay(f"class {name}:\n    def info(self, *args):\n        pass\n"))
    assert not findings_for(repo.check(), "WC401")


@pytest.mark.parametrize(
    "name, body, severity",
    [
        ("Nullable", "pass", "warning"),
        ("FakeClient", "raise NotImplementedError", "error"),
        ("FakeClient", "pass  # TODO: send the message", "error"),
    ],
)
def test_wc401_class_name_does_not_hide_other_stubs(repo, name, body, severity):
    repo.write(_pay(f"class {name}:\n    def info(self, *args):\n        {body}\n"))
    (f,) = findings_for(repo.check(), "WC401")
    assert f.symbol == f"{name}.info" and f.severity.value == severity


def test_wc401_silent_for_aliased_abc_and_protocol(repo):
    repo.write(
        _pay(
            """
            import abc as a
            import typing as t
            from abc import ABC as Base
            from typing import Protocol as Proto

            T = t.TypeVar("T")


            class Reader(t.Protocol):
                def read(self) -> bytes: ...


            class Box(t.Protocol[T]):
                def get(self) -> T: ...


            class Writer(Proto):
                def write(self, data): ...


            class Gateway(Base):
                def send(self, amount):
                    raise NotImplementedError


            class Store(metaclass=a.ABCMeta):
                def load(self, key):
                    raise NotImplementedError
            """
        )
    )
    assert not findings_for(repo.check(), "WC401")


def test_wc401_silent_when_the_alias_has_a_fallback_import(repo):
    repo.write(
        _pay(
            """
            try:
                from typing import Protocol as P
            except ImportError:
                from typing_extensions import Protocol as P


            class Reader(P):
                def read(self) -> bytes: ...
            """
        )
    )
    assert not findings_for(repo.check(), "WC401")


def test_wc401_an_alias_that_is_not_abc_or_typing_is_still_reported(repo):
    # `t` is the project's own module here, and its `Protocol` is a normal class.
    repo.write({"app/t.py": "class Protocol:\n    version = 1\n"}).commit("t")
    repo.write(
        _pay(
            """
            import typing as ty
            from app import t

            T = ty.TypeVar("T")


            class Http(t.Protocol):
                def read(self):
                    raise NotImplementedError


            class Names(ty.Generic[T]):
                def first(self):
                    raise NotImplementedError
            """
        )
    )
    found = findings_for(repo.check(), "WC401")
    assert {f.symbol for f in found} == {"Http.read", "Names.first"}


def test_wc401_silent_in_tests(repo):
    repo.write({"tests/test_pay.py": dedent(BASE["tests/test_pay.py"]) + "\n\ndef helper():\n    pass\n"})
    assert not findings_for(repo.check(), "WC401")


# Two decisions and a fallthrough: body_size 5, the shortest old body that counts as real work.
_CHECKS = """
def is_valid(order):
    if not order.items:
        return False
    if order.total < 0:
        return False
    return True
"""


def _replaced(repo, before: str, after: str):
    """WC401 findings after `before` was committed in app/orders.py and then changed to `after`."""
    repo.write({"app/orders.py": before}).commit("orders")
    repo.write({"app/orders.py": after})
    return findings_for(repo.check(), "WC401")


@pytest.mark.parametrize(
    "body, shown",
    [
        ("return True", "`return True`"),
        ("return False", "`return False`"),
        ("return None", "`return None`"),
        ("return", "`return`"),
        ("return 42", "`return 42`"),
        ("return -1", "`return -1`"),
        ("return 'ok'", "`return 'ok'`"),
        ("return {}", "`return {}`"),
        ("return []", "`return []`"),
        ("return ()", "`return ()`"),
        ("'''Check an order.'''\n    return True", "`return True`"),
        ("# TODO: check the order\n    return True", "`return True`"),
    ],
)
def test_wc401_real_body_replaced_by_a_constant_return(repo, body, shown):
    (f,) = _replaced(repo, _CHECKS, f"def is_valid(order):\n    {body}\n")
    assert f.symbol == "is_valid" and f.severity.value == "warning"
    assert "lost its implementation" in f.message and shown in f.message


def test_wc401_constant_return_in_a_method_of_a_plain_class(repo):
    before = "class Orders:\n" + "".join(f"    {line}\n" for line in _CHECKS.strip().splitlines())
    (f,) = _replaced(repo, before, "class Orders:\n    def is_valid(order):\n        return True\n")
    assert f.symbol == "Orders.is_valid"


def test_wc401_not_implemented_text_stays_an_error(repo):
    (f,) = _replaced(repo, _CHECKS, "def is_valid(order):\n    return 'not implemented'\n")
    assert f.severity.value == "error"


def test_wc401_silent_for_a_new_constant_function(repo):
    repo.write(_pay("def supports_refunds():\n    return True\n"))
    assert not findings_for(repo.check(), "WC401")


def test_wc401_silent_when_a_short_function_got_simpler(repo):
    # body_size 4, one below the limit: a version or import probe that is no longer needed
    before = """
        def has_json():
            try:
                import json
            except ImportError:
                return False
            return True
    """
    assert not _replaced(repo, before, "def has_json():\n    return True\n")


@pytest.mark.parametrize(
    "weak",
    [
        "assert charge(1) is not None",
        "assert charge(1)",
        "assert charge(1) in (100, 200, 300)",
    ],
)
def test_wc403_exact_assertion_replaced_by_weaker_one(repo, weak):
    text = dedent(BASE["tests/test_pay.py"]).replace("assert charge(1) == 100", weak)
    repo.write({"tests/test_pay.py": text})
    (f,) = findings_for(repo.check(), "WC403")
    assert "weaker" in f.message and f.severity.value == "warning"


@pytest.mark.parametrize(
    "change",
    [
        # Still exact, just a different expected value.
        "assert charge(1) == 101",
        # Weak check added alongside the exact one, nothing lost.
        "assert charge(1) == 100\n    assert charge(1) is not None",
    ],
)
def test_wc403_silent_when_exact_assertion_is_kept(repo, change):
    text = dedent(BASE["tests/test_pay.py"]).replace("assert charge(1) == 100", change)
    repo.write({"tests/test_pay.py": text})
    assert not findings_for(repo.check(), "WC403")


@pytest.mark.parametrize(
    "body",
    [
        "return {'paid': 1, 'open': 2}",
        "return ['paid', 'open']",
        "return DEFAULT",
        "return NotImplemented",
        "return dict()",
        "log(order)\n    return True",
        "return True\n    log(order)",
    ],
)
def test_wc401_silent_when_the_new_body_is_more_than_a_constant(repo, body):
    assert not _replaced(repo, _CHECKS, f"def is_valid(order):\n    {body}\n")


def test_wc401_silent_when_only_dead_code_was_removed(repo):
    before = _CHECKS.replace("def is_valid(order):\n", "def is_valid(order):\n    return True\n")
    assert not _replaced(repo, before, "def is_valid(order):\n    return True\n")


def test_wc401_silent_for_a_constant_fallback_definition(repo):
    real = "".join(f"    {line}\n" for line in _CHECKS.strip().splitlines())
    after = f"try:\n    import json\n\n{real}except ImportError:\n\n    def is_valid(order):\n        return False\n"
    assert not _replaced(repo, _CHECKS, after)


def test_wc401_silent_when_the_body_moved_to_a_new_function(repo):
    after = (
        "def is_valid(order):\n    return True\n\n\n" + _CHECKS.strip().replace("is_valid", "is_valid_strict") + "\n"
    )
    assert not _replaced(repo, _CHECKS, after)


@pytest.mark.parametrize(
    "head",
    [
        "from django.contrib import admin\n\n\nclass Orders(admin.ModelAdmin):\n",  # may override anything
        "class Base:\n    def is_valid(order):\n        return order.ok\n\n\nclass Orders(Base):\n",
    ],
)
def test_wc401_silent_when_an_override_answers_with_a_constant(repo, head):
    real = "".join(f"    {line}\n" for line in _CHECKS.strip().splitlines())
    assert not _replaced(repo, head + real, head + "    def is_valid(order):\n        return False\n")


def test_constant_return_is_not_a_stub_for_the_duplicate_rules(repo):
    # WC307 skips stubs. An existing `return True` must still count as a real function there.
    repo.write({"app/flags.py": "def supports_refunds(shop):\n    return True\n"}).commit("flags")
    repo.write(_pay("def supports_refunds(shop):\n    return shop.refunds\n"))
    assert findings_for(repo.check(), "WC307")


# WC402 ------------------------------------------------------------------------------
def test_wc402_give_up_phrases(repo):
    repo.write(
        _pay(
            """
            def refund(order):
                # In a real implementation this would call the payment API
                return {"status": "ok"}  # mock data
            """
        )
    )
    found = findings_for(repo.check(), "WC402")
    assert len(found) == 2 and all(f.severity.value == "warning" for f in found)


def test_wc402_bare_todo_is_info_and_old_markers_are_ignored(repo):
    repo.write({"app/pay.py": "# TODO: old note\n" + dedent(BASE["app/pay.py"])}).commit("note")
    repo.write({"app/pay.py": "# TODO: old note\n" + dedent(BASE["app/pay.py"]) + "\n# TODO: add currency\n"})
    (f,) = findings_for(repo.check(), "WC402")
    assert f.severity.value == "info" and f.line > 2


def test_wc402_moved_todo_indented_deeper_stays_silent(repo):
    repo.write(
        _pay(
            """
            def load(fast):
                # TODO: speed this up
                return 1
            """
        )
    ).commit("todo")
    repo.write(
        _pay(
            """
            def load(fast):
                if fast:
                    #   TODO: speed this up
                    return 1
                return 0
            """
        )
    )
    assert not findings_for(repo.check(), "WC402")


def test_wc402_moved_todo_to_another_file_stays_silent(repo):
    repo.write(
        _pay(
            """
            def load(fast):
                # TODO: speed this up
                return 1
            """
        )
    ).commit("todo")
    repo.write(
        {
            "app/pay.py": dedent(BASE["app/pay.py"]),
            "app/fast.py": dedent(
                """
                def load(fast):
                    # TODO: speed this up
                    return 1
                """
            ),
        }
    )
    assert not findings_for(repo.check(), "WC402")


def test_wc402_duplicate_and_really_new_todo_are_reported(repo):
    repo.write(
        _pay(
            """
            def load(fast):
                # TODO: speed this up
                return 1
            """
        )
    ).commit("todo")
    # Existing TODO indented deeper + a second identical TODO = 1 new TODO.
    repo.write(
        _pay(
            """
            def load(fast):
                if fast:
                    # TODO: speed this up
                    return 1
                # TODO: speed this up
                return 0
            """
        )
    )
    found = findings_for(repo.check(), "WC402")
    assert len(found) == 1 and "speed this up" in found[0].message

    # Existing TODO untouched + a second identical TODO = 1 new TODO.
    repo.write(
        _pay(
            """
            def load(fast):
                # TODO: speed this up
                return 1


            def reload():
                # TODO: speed this up
                return 2
            """
        )
    )
    found = findings_for(repo.check(), "WC402")
    assert len(found) == 1 and "speed this up" in found[0].message

    # Existing TODO moved deeper + a genuinely new TODO = only the new one is reported.
    repo.write(
        _pay(
            """
            def load(fast):
                if fast:
                    # TODO: speed this up
                    return 1
                # TODO: add retries
                return 0
            """
        )
    )
    (f,) = findings_for(repo.check(), "WC402")
    assert "add retries" in f.message


@pytest.mark.parametrize(
    "snippet, expected",
    [
        ("breakpoint()", "breakpoint()"),
        ("import pdb; pdb.set_trace()", "pdb.set_trace()"),
        ("import ipdb; ipdb.set_trace()", "ipdb.set_trace()"),
        ("import pudb; pudb.set_trace()", "pudb.set_trace()"),
        ("import pdb as p; p.set_trace()", "pdb.set_trace()"),
        ("from pdb import set_trace; set_trace()", "pdb.set_trace()"),
    ],
)
def test_wc402_debugger_calls_reported(repo, snippet, expected):
    repo.write(_pay(f"def refund(order):\n    {snippet}\n    return order\n"))
    (f,) = findings_for(repo.check(), "WC402")
    assert f.severity.value == "warning" and expected in f.message


def test_wc402_debugger_calls_silent_in_tests_and_old_lines(repo):
    repo.write(_pay("def refund(order):\n    breakpoint()\n    return order\n")).commit("old")
    repo.write(
        {
            "app/pay.py": dedent(BASE["app/pay.py"])
            + "\n\ndef refund(order):\n    if order:\n        breakpoint()\n    return order\n",
            "tests/test_pay.py": dedent(BASE["tests/test_pay.py"]) + "\n\ndef test_dbg():\n    breakpoint()\n",
        }
    )
    assert not findings_for(repo.check(), "WC402")


def test_wc402_debugger_calls_under_debug_guard_stay_silent(repo):
    repo.write(
        _pay(
            """
            DEBUG = False


            def refund(order, settings):
                if DEBUG:
                    breakpoint()
                if settings.DEBUG:
                    import pdb; pdb.set_trace()
                if not DEBUG:
                    return order
                return order
            """
        )
    )
    assert not findings_for(repo.check(), "WC402")


def test_wc402_debugger_call_under_not_debug_is_reported(repo):
    repo.write(
        _pay(
            """
            DEBUG = False


            def refund(order):
                if not DEBUG:
                    breakpoint()
                return order
            """
        )
    )
    (f,) = findings_for(repo.check(), "WC402")
    assert "breakpoint()" in f.message


def test_wc402_debugger_calls_silent_in_debugger_project(tmp_path):
    r = Repo(tmp_path / "pdb").write(BASE).commit()
    r.write({"app/pay.py": dedent(BASE["app/pay.py"]) + "\n\ndef refund(order):\n    breakpoint()\n    return order\n"})
    assert not findings_for(r.check(), "WC402")


def test_wc402_shadowed_breakpoint_and_custom_set_trace_stay_silent(repo):
    repo.write(
        _pay(
            """
            def breakpoint():
                return True


            def refund(tracer):
                breakpoint()
                tracer.set_trace()
            """
        )
    )
    assert not findings_for(repo.check(), "WC402")


# WC403 ------------------------------------------------------------------------------
def test_wc403_new_no_cover_is_info(repo):
    repo.write(_pay("def refund(order):  # pragma: no cover\n    ...\n"))
    (hit,) = findings_for(repo.check(), "WC403")
    assert hit.severity.value == "info"
    assert hit.path == "app/pay.py"
    assert hit.line == 5
    assert "# pragma: no cover" in hit.message


@pytest.mark.parametrize(
    "source",
    [
        'if __name__ == "__main__":  # pragma: no cover\n    charge(1)',
        "from typing import TYPE_CHECKING\nif TYPE_CHECKING:  # pragma: no cover\n    import decimal",
        "import typing as t\nif t.TYPE_CHECKING:  # pragma: no cover\n    import decimal",
        "def refund(order):\n    raise NotImplementedError('refund')  # pragma: no cover",
        """
        from abc import abstractmethod

        class Gateway:
            @abstractmethod
            def refund(self, order):  # pragma: no cover
                ...
        """,
        """
        from typing import overload

        @overload
        def refund(order: int) -> int:  # pragma: no cover
            ...

        def refund(order):
            return order
        """,
        """
        from typing_extensions import Protocol as Interface

        class Gateway(Interface):
            async def refund(self, order):  # pragma: no cover
                ...
        """,
        'note = "# pragma: no cover"',
        "charge(1)  # pragma: no branch",
    ],
)
def test_wc403_no_cover_near_misses(repo, source):
    repo.write(_pay(source))
    assert not findings_for(repo.check(), "WC403")


def test_wc403_pragma_added_to_existing_line(repo):
    repo.write({"app/pay.py": "def charge(amount):\n    return amount * 100  # pragma: no cover\n"})
    (hit,) = findings_for(repo.check(), "WC403")
    assert hit.line == 2
    assert hit.severity.value == "info"


def test_wc403_no_cover_on_non_main_branch(repo):
    repo.write(_pay('if __name__ != "__main__":  # pragma: no cover\n    charge(1)'))
    (hit,) = findings_for(repo.check(), "WC403")
    assert hit.severity.value == "info"


@pytest.mark.parametrize(
    "definition",
    [
        "def refund(order, key):  # pragma: no cover",
        "def refund(order):  # pragma: no cover - external gateway",
    ],
)
def test_wc403_edited_no_cover_is_silent(repo, definition):
    repo.write(_pay("def refund(order):  # pragma: no cover\n    return order.total\n")).commit()
    repo.write(_pay(f"{definition}\n    return order.total\n"))
    assert not findings_for(repo.check(), "WC403")


def test_wc403_edited_pragma_and_new_pragma_in_same_file(repo):
    original = "def refund(order):  # pragma: no cover\n    return order.total\n"
    repo.write(_pay(original)).commit()
    changed = "def cancel(order):  # pragma: no cover\n    return order.cancel()\n\n"
    repo.write(_pay(changed + original.replace("refund(order)", "refund(order, key)")))
    (hit,) = findings_for(repo.check(), "WC403")
    assert hit.line == 5


def test_wc403_new_pragma_in_protocol_implementation(repo):
    repo.write(
        _pay("""
        import typing

        class Gateway(typing.Protocol):
            def refund(self, order):  # pragma: no cover
                return order.total
        """)
    )
    (hit,) = findings_for(repo.check(), "WC403")
    assert hit.severity.value == "info"


def test_wc403_moved_no_cover_is_silent(repo):
    excluded = "def refund(order):  # pragma: no cover\n    return order.total\n"
    repo.write(_pay(excluded)).commit()
    repo.write({"app/pay.py": BASE["app/pay.py"], "app/refund.py": excluded})
    assert not findings_for(repo.check(), "WC403")


def test_wc403_edited_no_cover_in_renamed_file_is_silent(repo):
    original = "def refund(order):  # pragma: no cover\n    amount = order.total\n    return amount\n"
    repo.write(_pay(original)).commit()
    repo.git("mv", "app/pay.py", "app/refund.py")
    changed = original.replace("refund(order)", "refund(order, key)")
    repo.write({"app/refund.py": _pay(changed)["app/pay.py"]})
    assert not findings_for(repo.check(), "WC403")


def test_wc403_copied_no_cover_is_new(repo):
    excluded = "def refund(order):  # pragma: no cover\n    return order.total\n"
    repo.write(_pay(excluded)).commit()
    repo.write({"app/refund.py": excluded})
    (hit,) = findings_for(repo.check(), "WC403")
    assert hit.path == "app/refund.py"


@pytest.mark.parametrize("exc", ["unittest.SkipTest('later')", "SkipTest('later')", "unittest.SkipTest", "SkipTest"])
def test_wc403_raised_skip_added(repo, exc):
    text = "import unittest\nfrom unittest import SkipTest\n" + dedent(BASE["tests/test_pay.py"])
    repo.write({"tests/test_pay.py": text.replace("def test_charge():", f"def test_charge():\n    raise {exc}")})
    (f,) = findings_for(repo.check(), "WC403")
    assert "skipped" in f.message and f.severity.value == "error"


def test_wc403_existing_raised_skip_stays_silent(repo):
    text = "import unittest\n\ndef test_charge():\n    raise unittest.SkipTest('later')\n"
    repo.write({"tests/test_pay.py": text}).commit()
    repo.write({"tests/test_pay.py": text + "\n# Still waiting\n"})
    assert not findings_for(repo.check(), "WC403")


def test_wc403_skip_added(repo):
    repo.write(
        {
            "tests/test_pay.py": dedent(BASE["tests/test_pay.py"]).replace(
                "def test_charge():", "@pytest.mark.skip(reason='flaky')\ndef test_charge():"
            )
        }
    )
    (f,) = findings_for(repo.check(), "WC403")
    assert "skipped" in f.message and f.severity.value == "error"


@pytest.mark.parametrize(
    "statement",
    [
        "pytest.skip('later', allow_module_level=True)",
        "pytest.skip(allow_module_level=True, reason='later')",
        "pytest.skip(allow_module_level=True)",
        "pytest.skip(reason=None, allow_module_level=True)",
        "import pytest as pt\npt.skip('later', allow_module_level=True)",
        "from pytest import skip\nskip('later', allow_module_level=True)",
        "from pytest import skip as skip_all\nskip_all(allow_module_level=True)",
    ],
)
def test_wc403_module_skip_added(repo, statement):
    text = dedent(BASE["tests/test_pay.py"])
    repo.write({"tests/test_pay.py": text.replace("def test_charge():", statement + "\n\ndef test_charge():")})
    hits = findings_for(repo.check(), "WC403")
    assert {f.symbol for f in hits} == {"test_charge", "test_negative"}
    assert all(f.severity.value == "error" and "now skipped" in f.message for f in hits)


def test_wc403_module_skip_applies_to_class_tests_and_late_calls(repo):
    text = (
        dedent(BASE["tests/test_pay.py"])
        + "\nclass TestCharge:\n    def test_class(self):\n        assert charge(2) == 200\n"
    )
    repo.write({"tests/test_pay.py": text}).commit("class test")
    repo.write({"tests/test_pay.py": text + "\npytest.skip('later', allow_module_level=True)\n"})
    hits = findings_for(repo.check(), "WC403")
    assert {f.symbol for f in hits} == {"test_charge", "test_negative", "TestCharge.test_class"}


@pytest.mark.parametrize(
    "statement",
    [
        "import sys\nif sys.platform == 'win32':\n    pytest.skip('Windows', allow_module_level=True)",
        "def helper():\n    pytest.skip('helper', allow_module_level=True)",
        "try:\n    pytest.skip('maybe', allow_module_level=True)\nexcept ValueError:\n    pass",
        "pytest.skip('later')",
        "pytest.skip('later', allow_module_level=False)",
        "pytest.skip('later', allow_module_level=enabled)",
        "pytest.skip('later', allow_module_level=True, **options)",
        "pytest.skip('later', allow_module_level=1)",
        "pytest.skip('later', allow_module_level=True, other=True)",
        "other.skip('later', allow_module_level=True)",
        "pytest = other\npytest.skip('later', allow_module_level=True)",
        "import pytest as pt\nif enabled:\n    pt = other\npt.skip('later', allow_module_level=True)",
        "from pytest import skip as skip_all\nimport other as skip_all\nskip_all(allow_module_level=True)",
        "import pytest as pt\npt.skip = other\npytest.skip('later', allow_module_level=True)",
        "from other import *\npytest.skip('later', allow_module_level=True)",
        "from other import skip\nskip('later', allow_module_level=True)",
        "del pytest\npytest.skip('later', allow_module_level=True)",
        "setattr(pytest, 'skip', other)\npytest.skip('later', allow_module_level=True)",
        "monkeypatch.setattr(pytest, 'skip', other)\npytest.skip('later', allow_module_level=True)",
        "exec('pytest = other')\npytest.skip('later', allow_module_level=True)",
        "globals()['pytest'] = other\npytest.skip('later', allow_module_level=True)",
        "match value:\n    case pytest:\n        pass\npytest.skip('later', allow_module_level=True)",
        "class Helper:\n    pytest.skip('class', allow_module_level=True)",
        "pytest_alias = pytest\npytest_alias.skip = lambda *a, **kw: None\npytest.skip('later', allow_module_level=True)",
        "pytest.__dict__['skip'] = lambda *a, **kw: None\npytest.skip('later', allow_module_level=True)",
        "namespace = vars(pytest)\nnamespace['skip'] = lambda *a, **kw: None\npytest.skip('later', allow_module_level=True)",
        "pytest.__dict__.update(skip=lambda *a, **kw: None)\npytest.skip('later', allow_module_level=True)",
        "vars(pytest)['skip'] = lambda *a, **kw: None\npytest.skip('later', allow_module_level=True)",
        "pytest.skip(42, allow_module_level=True)",
        "pytest.skip(-1, allow_module_level=True)",
        "pytest.skip(reason=not enabled, allow_module_level=True)",
        "pytest.skip(reason=True, allow_module_level=True)",
        "pytest.skip(reason=[1], allow_module_level=True)",
    ],
)
def test_wc403_silent_for_non_module_or_ambiguous_skip(repo, statement):
    text = dedent(BASE["tests/test_pay.py"])
    repo.write({"tests/test_pay.py": text.replace("def test_charge():", statement + "\n\ndef test_charge():")})
    assert not findings_for(repo.check(), "WC403")


def test_wc403_silent_for_existing_module_skip_or_alias_change(repo):
    text = dedent(BASE["tests/test_pay.py"])
    text = text.replace("def test_charge():", "pytest.skip('later', allow_module_level=True)\n\ndef test_charge():")
    repo.write({"tests/test_pay.py": text}).commit("already skipped")
    repo.write(
        {"tests/test_pay.py": text.replace("import pytest", "import pytest as pt").replace("pytest.skip(", "pt.skip(")}
    )
    assert not findings_for(repo.check(), "WC403")


@pytest.mark.parametrize(
    "before, after",
    [
        (
            "pytestmark = pytest.mark.skip(reason='already')",
            "pytestmark = pytest.mark.skip(reason='already')\npytest.skip('later', allow_module_level=True)",
        ),
        ("pytestmark = pytest.mark.skip(reason='already')", "pytest.skip('later', allow_module_level=True)"),
        ("pytest.skip('already', allow_module_level=True)", "pytestmark = pytest.mark.skip(reason='later')"),
    ],
)
def test_wc403_silent_for_equivalent_unconditional_module_skips(repo, before, after):
    text = dedent(BASE["tests/test_pay.py"])
    repo.write({"tests/test_pay.py": text.replace("def test_charge():", before + "\n\ndef test_charge():")}).commit()
    repo.write({"tests/test_pay.py": text.replace("def test_charge():", after + "\n\ndef test_charge():")})
    assert not findings_for(repo.check(), "WC403")


@pytest.mark.parametrize(
    "decorator, expected",
    [
        ("@pytest.mark.skip(reason='already')", {"test_negative"}),
        ("@pytest.mark.skipif(False, reason='conditional')", {"test_charge", "test_negative"}),
        ("@pytest.mark.xfail(reason='expected failure')", {"test_charge", "test_negative"}),
    ],
)
def test_wc403_module_skip_only_newly_skips_tests(repo, decorator, expected):
    text = dedent(BASE["tests/test_pay.py"]).replace("def test_charge():", decorator + "\ndef test_charge():")
    repo.write({"tests/test_pay.py": text}).commit()
    repo.write(
        {"tests/test_pay.py": text.replace(decorator, "pytest.skip('later', allow_module_level=True)\n\n" + decorator)}
    )
    hits = findings_for(repo.check(), "WC403")
    assert {f.symbol for f in hits} == expected
    assert all(f.severity.value == "error" for f in hits)


def _charge_with(first_lines: str) -> dict[str, str]:
    text = "import sys\nimport unittest\n" + dedent(BASE["tests/test_pay.py"])
    return {"tests/test_pay.py": text.replace("def test_charge():\n", f"def test_charge():\n{first_lines}\n")}


@pytest.mark.parametrize(
    "lines",
    [
        "    if sys.platform == 'win32':\n        pytest.skip('posix only')",
        "    if sys.platform == 'linux':\n        pass\n    else:\n        pytest.skip('linux only')",
        "    if sys.platform == 'win32':\n        with open('x'):\n            pytest.skip('posix only')",
        "    if sys.platform == 'win32':\n        raise unittest.SkipTest('posix only')",
    ],
    ids=["if", "else", "nested", "raise"],
)
def test_wc403_skip_inside_an_if_is_a_warning(repo, lines):
    repo.write(_charge_with(lines))
    (f,) = findings_for(repo.check(), "WC403")
    assert "now skipped (if: " in f.message and f.severity.value == "warning"


@pytest.mark.parametrize(
    "lines",
    [
        "    pytest.skip('later')",
        "    if True:\n        pytest.skip('later')",
        "    if sys.platform == 'win32':\n        pytest.skip('posix only')\n    pytest.skip('later')",
        "    if sys.platform == 'win32':\n        print()\n    pytest.skip('later')",
    ],
    ids=["direct", "if True", "both", "after an if"],
)
def test_wc403_skip_that_always_applies_stays_an_error(repo, lines):
    repo.write(_charge_with(lines))
    (f,) = findings_for(repo.check(), "WC403")
    assert "now skipped" in f.message and f.severity.value == "error"


def test_wc403_raises_widened_and_match_dropped(repo):
    path = "tests/test_parse.py"
    before = (
        "import pytest\n"
        "def test_exc():\n"
        "    with pytest.raises(ValueError):\n"
        "        int('x')\n"
        "def test_msg():\n"
        "    with pytest.raises(ValueError, match='empty'):\n"
        "        int('x')\n"
        "def test_lookup():\n"
        "    with pytest.raises(KeyError):\n"
        "        {}['a']\n"
    )
    after = (
        "import pytest\n"
        "def test_exc():\n"
        "    with pytest.raises(Exception):\n"
        "        int('x')\n"
        "def test_msg():\n"
        "    with pytest.raises(ValueError):\n"
        "        int('x')\n"
        "def test_lookup():\n"
        "    with pytest.raises(LookupError):\n"
        "        {}['a']\n"
    )
    repo.write({path: before}).commit()
    repo.write({path: after})
    found = findings_for(repo.check(), "WC403")
    assert len(found) == 3
    assert any("`ValueError` to `Exception`" in f.message for f in found)
    assert any("dropped `match=`" in f.message for f in found)
    assert any("`KeyError` to `LookupError`" in f.message for f in found)


def test_wc403_raises_narrowed_or_updated_match_stays_silent(repo):
    path = "tests/test_parse.py"
    before = (
        "import pytest\n"
        "def test_narrow():\n"
        "    with pytest.raises(Exception):\n"
        "        int('x')\n"
        "def test_msg():\n"
        "    with pytest.raises(ValueError, match='old'):\n"
        "        int('x')\n"
    )
    after = (
        "import pytest\n"
        "def test_narrow():\n"
        "    with pytest.raises(ValueError):\n"
        "        int('x')\n"
        "def test_msg():\n"
        "    with pytest.raises(ValueError, match='new'):\n"
        "        int('x')\n"
    )
    repo.write({path: before}).commit()
    repo.write({path: after})
    assert not findings_for(repo.check(), "WC403")


def test_wc403_raises_match_replaced_by_assert_stays_silent(repo):
    path = "tests/test_parse.py"
    before = "import pytest\ndef test_msg():\n    with pytest.raises(ValueError, match='empty'):\n        int('x')\n"
    after = (
        "import pytest\n"
        "def test_msg():\n"
        "    with pytest.raises(ValueError) as e:\n"
        "        int('x')\n"
        "    assert 'empty' in str(e.value)\n"
    )
    repo.write({path: before}).commit()
    repo.write({path: after})
    assert not findings_for(repo.check(), "WC403")


def test_wc403_raises_reordered_blocks_stay_silent(repo):
    path = "tests/test_parse.py"
    before = (
        "import pytest\n"
        "def test_two():\n"
        "    with pytest.raises(ValueError):\n"
        "        int('x')\n"
        "    with pytest.raises(Exception):\n"
        "        1 / 0\n"
    )
    after = (
        "import pytest\n"
        "def test_two():\n"
        "    with pytest.raises(Exception):\n"
        "        1 / 0\n"
        "    with pytest.raises(ValueError):\n"
        "        int('x')\n"
    )
    repo.write({path: before}).commit()
    repo.write({path: after})
    assert not findings_for(repo.check(), "WC403")


def test_wc403_raises_shadowed_builtin_name_stays_silent(repo):
    path = "tests/test_parse.py"
    before = (
        "import pytest\n"
        "class ConnectionError(Exception):\n"
        "    pass\n"
        "def test_conn():\n"
        "    with pytest.raises(ConnectionError):\n"
        "        raise ConnectionError()\n"
    )
    after = (
        "import pytest\n"
        "class ConnectionError(Exception):\n"
        "    pass\n"
        "def test_conn():\n"
        "    with pytest.raises(OSError):\n"
        "        raise OSError()\n"
    )
    repo.write({path: before}).commit()
    repo.write({path: after})
    assert not findings_for(repo.check(), "WC403")


@pytest.mark.parametrize(
    ("before", "after", "use"),
    [
        ("ValueError, match='empty'", "ValueError", "message = str(e.value)\n    assert 'empty' in message"),
        ("ValueError, match='empty'", "ValueError", "check_error(e)"),
        ("ValueError, match='empty'", "ValueError, check=is_empty", "pass"),
        ("ValueError", "Exception", "assert type(e.value) is ValueError"),
        ("ValueError", "Exception, match='empty'", "pass"),
    ],
)
def test_wc403_raises_that_checks_the_error_in_another_way_is_silent(repo, before, after, use):
    test = "import pytest\n\ndef test_a():\n    with pytest.raises({}) as e:\n        parse('x')\n    {}\n"
    repo.write({"tests/test_a.py": test.format(before, "pass")}).commit()
    repo.write({"tests/test_a.py": test.format(after, use)})
    assert not findings_for(repo.check(), "WC403")


def test_wc403_skip_moves_out_of_or_into_an_if(repo):
    inside = _charge_with("    if sys.platform == 'win32':\n        pytest.skip('posix only')")
    always = _charge_with("    pytest.skip('posix only')")
    repo.write(inside).commit("conditional")
    repo.write(always)
    (f,) = findings_for(repo.check(), "WC403")
    assert "now skipped (pytest.skip)" in f.message and f.severity.value == "error"
    repo.commit("always")
    repo.write(inside)  # skips less often than before
    assert not findings_for(repo.check(), "WC403")


def test_wc403_reparses_stale_module_skip_cache(repo):
    text = dedent(BASE["tests/test_pay.py"])
    repo.write(
        {
            "tests/test_pay.py": text.replace(
                "def test_charge():", "pytest.skip(allow_module_level=True)\n\ndef test_charge():"
            )
        }
    )
    repo.check(use_cache=True)
    cache = _cache_path(repo.root)
    saved = json.loads(cache.read_text(encoding="utf-8"))
    saved["schema"] = 11  # old parser facts did not include module-level skip calls
    for module in saved["files"].values():
        if module["path"] == "tests/test_pay.py":
            for symbol in module["symbols"].values():
                symbol["test_skips"] = []
    cache.write_text(json.dumps(saved), encoding="utf-8")
    hits = findings_for(repo.check(use_cache=True), "WC403")
    assert {f.symbol for f in hits} == {"test_charge", "test_negative"}


def test_wc403_assertions_removed(repo):
    repo.write(
        {
            "tests/test_pay.py": dedent(BASE["tests/test_pay.py"]).replace(
                "    assert charge(1) == 100\n    assert charge(0) == 0\n", "    charge(1)\n"
            )
        }
    )
    (f,) = findings_for(repo.check(), "WC403")
    assert "2 -> 0" in f.message and f.severity.value == "error"


_HELPER_PATH = "tests/test_pay.py"
_TWO_CHECKS = "    assert charge(n) == n * 100\n    assert charge(0) == 0\n"
_INLINE_CHECKS = "    assert charge(1) == 100\n    assert charge(0) == 0\n"


def _helper_refactor(repo, helper, body):
    text = dedent(BASE[_HELPER_PATH]).replace(_INLINE_CHECKS, body)
    repo.write({_HELPER_PATH: text + "\n\n" + helper})
    return findings_for(repo.check(), "WC403")


def test_wc403_assertions_extracted_into_same_file_helper(repo):
    assert not _helper_refactor(repo, "def check(n):\n" + _TWO_CHECKS, "    check(1)\n")


def test_wc403_partial_extraction_preserves_inline_assertion(repo):
    assert not _helper_refactor(
        repo, "def check(n):\n    assert charge(n) == n * 100\n", "    check(1)\n    assert charge(0) == 0\n"
    )


def test_wc403_multiple_direct_helper_calls(repo):
    assert not _helper_refactor(
        repo, "def check(n):\n    assert charge(n) == n * 100\n", "    check(1)\n    check(0)\n"
    )


@pytest.mark.parametrize("name", ["check", "assert_charge"])
def test_wc403_helper_with_no_assertions_does_not_hide_loss(repo, name):
    (hit,) = _helper_refactor(repo, f"def {name}(n):\n    charge(n)\n", f"    {name}(1)\n")
    assert "2 -> 0" in hit.message and hit.severity.value == "error"


def test_wc403_assert_named_helper_is_not_double_counted(repo):
    (hit,) = _helper_refactor(
        repo, "def assert_charge(n):\n    assert charge(n) == n * 100\n", "    assert_charge(1)\n"
    )
    assert "2 -> 1" in hit.message and hit.severity.value == "warning"


def test_wc403_helper_assertion_loss_in_existing_call(repo):
    assert not _helper_refactor(repo, "def check(n):\n" + _TWO_CHECKS, "    check(1)\n")
    repo.commit()
    text = (repo.root / _HELPER_PATH).read_text()
    repo.write({_HELPER_PATH: text.replace(_TWO_CHECKS, "    charge(n)\n")})
    (hit,) = findings_for(repo.check(), "WC403")
    assert hit.symbol == "test_charge" and "2 -> 0" in hit.message


def test_wc403_inlining_existing_helper_assertions_stays_silent(repo):
    assert not _helper_refactor(repo, "def check(n):\n" + _TWO_CHECKS, "    check(1)\n")
    repo.commit()
    repo.write({_HELPER_PATH: BASE[_HELPER_PATH]})
    assert not findings_for(repo.check(), "WC403")


@pytest.mark.parametrize(
    "helper, body",
    [
        ("def check(n):\n    charge(n)\n", "    check(1)\n"),
        ("def check(n):\n    assert True\n", "    check(1)\n"),
        ("def check(n):\n    return\n" + _TWO_CHECKS, "    check(1)\n"),
        (
            "def check(n):\n    try:\n        assert charge(n) == n * 100\n    except AssertionError:\n        pass\n",
            "    check(1)\n",
        ),
        ("def check(n):\n" + _TWO_CHECKS, "    check\n"),
        ("def check(n):\n" + _TWO_CHECKS, "    return\n    check(1)\n"),
        ("def check(n):\n" + _TWO_CHECKS, "    if False:\n        check(1)\n"),
        ("def assert_charge(n):\n" + _TWO_CHECKS, "    False and assert_charge(1)\n"),
        ("def check(n):\n" + _TWO_CHECKS, "    check(1) if False else None\n"),
        ("def check(n):\n" + _TWO_CHECKS, "    value: check(1)\n"),
        ("def check(n):\n" + _TWO_CHECKS, "    try:\n        check(1)\n    except AssertionError:\n        pass\n"),
        ("def check(n):\n" + _TWO_CHECKS, "    check = charge\n    check(1)\n"),
        ("def check(n):\n" + _TWO_CHECKS, "    global check\n    check = charge\n    check(1)\n"),
        ("def check(n):\n" + _TWO_CHECKS + "\ncheck = charge\n", "    check(1)\n"),
        ("def check(n):\n" + _TWO_CHECKS + "\nfrom app.pay import charge as check\n", "    check(1)\n"),
        ("def check(n):\n" + _TWO_CHECKS, "    def dormant():\n        check(1)\n"),
        ("def check(n):\n" + _TWO_CHECKS, "    (check(1) for check in [charge])\n"),
        ("async def check(n):\n" + _TWO_CHECKS, "    check(1)\n"),
        ("def check(n):\n" + _TWO_CHECKS + "    yield n\n", "    check(1)\n"),
    ],
)
def test_wc403_nonexecuted_or_unresolved_helper_does_not_get_credit(repo, helper, body):
    (hit,) = _helper_refactor(repo, helper, body)
    assert "2 -> 0" in hit.message and hit.severity.value == "error"


def test_wc403_imported_helper_not_followed(repo):
    repo.write({"tests/conftest.py": "from app.pay import charge\n\ndef check(n):\n" + _TWO_CHECKS})
    text = dedent(BASE[_HELPER_PATH]).replace(_INLINE_CHECKS, "    check(1)\n")
    repo.write({_HELPER_PATH: "from .conftest import check\n" + text})
    (hit,) = findings_for(repo.check(), "WC403")
    assert "2 -> 0" in hit.message


def test_wc403_awaited_same_file_helper(repo):
    text = dedent(BASE[_HELPER_PATH]).replace("def test_charge():", "async def test_charge():")
    repo.write({_HELPER_PATH: text}).commit()
    repo.write(
        {_HELPER_PATH: text.replace(_INLINE_CHECKS, "    await check(1)\n") + "\nasync def check(n):\n" + _TWO_CHECKS}
    )
    assert not findings_for(repo.check(), "WC403")


def test_wc403_helper_called_by_test_method(repo):
    path = "tests/test_class.py"
    text = "from app.pay import charge\n\nclass TestPay:\n    def test_charge(self):\n        assert charge(1) == 100\n"
    repo.write({path: text}).commit()
    repo.write(
        {
            path: text.replace("        assert charge(1) == 100\n", "        check(1)\n")
            + "\ndef check(n):\n    assert charge(n) == 100\n"
        }
    )
    assert not findings_for(repo.check(), "WC403")


def test_wc403_still_flags_weaker_assertions_in_helper(repo):
    (hit,) = _helper_refactor(
        repo, "def check(n):\n    assert charge(n)\n    assert charge(0) is not None\n", "    check(1)\n"
    )
    assert "became weaker" in hit.message and hit.severity.value == "warning"


def test_wc403_same_file_helpers_use_staged_source(repo):
    text = dedent(BASE[_HELPER_PATH]).replace(_INLINE_CHECKS, "    check(1)\n")
    repo.write({_HELPER_PATH: text + "\ndef check(n):\n" + _TWO_CHECKS})
    repo.git("add", _HELPER_PATH)
    repo.write({_HELPER_PATH: text + "\ndef check(n):\n    charge(n)\n"})
    assert not findings_for(repo.check(staged=True), "WC403")
    (hit,) = findings_for(repo.check(), "WC403")
    assert "2 -> 0" in hit.message


@pytest.mark.parametrize(
    "body",
    [
        "    return\n    assert charge(1) == 100\n    assert charge(0) == 0\n",
        "    try:\n        assert charge(1) == 100\n        assert charge(0) == 0\n    except AssertionError:\n        pass\n",
        "    try:\n        assert charge(1) == 100\n        assert charge(0) == 0\n    except:\n        pass\n",
        "    with contextlib.suppress(AssertionError):\n"
        "        assert charge(1) == 100\n"
        "        assert charge(0) == 0\n",
        "    with contextlib.suppress(Exception):\n        assert charge(1) == 100\n        assert charge(0) == 0\n",
    ],
)
def test_wc403_unreached_or_swallowed_assertions(repo, body):
    text = dedent(BASE["tests/test_pay.py"]).replace("import pytest", "import contextlib\nimport pytest")
    text = text.replace("    assert charge(1) == 100\n    assert charge(0) == 0\n", body)
    repo.write({"tests/test_pay.py": text})
    (f,) = findings_for(repo.check(), "WC403")
    assert "2 -> 0" in f.message and f.severity.value == "error"


@pytest.mark.parametrize(
    "body",
    [
        "    if charge(0) == 0:\n        return\n    assert charge(1) == 100\n    assert charge(0) == 0\n",
        "    try:\n        assert charge(1) == 100\n        assert charge(0) == 0\n    except ValueError:\n        pass\n",
        "    with contextlib.suppress(ValueError):\n        assert charge(1) == 100\n        assert charge(0) == 0\n",
        "    try:\n"
        "        assert charge(1) == 100\n"
        "        assert charge(0) == 0\n"
        "    except AssertionError:\n"
        "        print('debug')\n"
        "        raise\n",
        "    try:\n"
        "        assert charge(1) == 100\n"
        "        assert charge(0) == 0\n"
        "    except AssertionError as e:\n"
        "        raise RuntimeError('boom') from e\n",
        "    try:\n"
        "        assert charge(1) == 100\n"
        "        assert charge(0) == 0\n"
        "    except AssertionError as e:\n"
        "        pytest.fail(str(e))\n",
    ],
)
def test_wc403_silent_for_reached_assertions(repo, body):
    text = dedent(BASE["tests/test_pay.py"]).replace("import pytest", "import contextlib\nimport pytest")
    text = text.replace("    assert charge(1) == 100\n    assert charge(0) == 0\n", body)
    repo.write({"tests/test_pay.py": text})
    assert not findings_for(repo.check(), "WC403")


@pytest.mark.parametrize(
    "body",
    [
        "    return\n    assert charge(1) == 100\n",
        "    try:\n        assert charge(1) == 100\n    except AssertionError:\n        pass\n",
        "    with contextlib.suppress(AssertionError):\n        assert charge(1) == 100\n",
    ],
)
def test_wc403_silent_when_assertion_was_already_hidden(tmp_path, body):
    text = dedent(BASE["tests/test_pay.py"]).replace("import pytest", "import contextlib\nimport pytest")
    text = text.replace("    assert charge(1) == 100\n    assert charge(0) == 0\n", body)
    repo = Repo(tmp_path).write({**BASE, "tests/test_pay.py": text}).commit()
    repo.write({"tests/test_pay.py": text + "\n# touched\n"})
    assert not findings_for(repo.check(), "WC403")


def test_wc403_test_deleted(repo):
    text = dedent(BASE["tests/test_pay.py"])
    repo.write({"tests/test_pay.py": text[: text.index("def test_negative")]})
    (f,) = findings_for(repo.check(), "WC403")
    assert "test_negative" in f.message


def test_wc403_silent_for_added_assertions_and_renames(repo):
    text = dedent(BASE["tests/test_pay.py"]).replace(
        "assert charge(-1) == -100", "assert charge(-1) == -100\n    assert charge(2) == 200"
    )
    repo.write({"tests/test_pay.py": text.replace("def test_negative", "def test_negative_amounts")})
    assert not findings_for(repo.check(), "WC403")


@pytest.mark.parametrize("new_name", ["_test_negative", "check_negative"])
def test_wc403_function_renamed_to_non_test_name_is_reported(repo, new_name):
    text = dedent(BASE["tests/test_pay.py"]).replace("def test_negative", f"def {new_name}")
    repo.write({"tests/test_pay.py": text})
    (f,) = findings_for(repo.check(), "WC403")
    assert "test_negative" in f.message and new_name in f.message
    assert f.severity.value == "error"


@pytest.mark.parametrize("new_name", ["test_below_zero", "testing_negative", "testNegative"])  # pytest runs all three
def test_wc403_function_renamed_to_another_test_name_stays_silent(repo, new_name):
    text = dedent(BASE["tests/test_pay.py"]).replace("def test_negative", f"def {new_name}")
    repo.write({"tests/test_pay.py": text})
    assert not findings_for(repo.check(), "WC403")


@pytest.mark.parametrize("new_path", ["tests/old_pay.py", "app/old_pay.py"])
@pytest.mark.parametrize("staged", [True, False])
def test_wc403_file_renamed_to_non_test_name_is_reported(repo, new_path, staged):
    if staged:
        repo.git("mv", "tests/test_pay.py", new_path)
    else:
        content = (repo.root / "tests/test_pay.py").read_text(encoding="utf-8")
        repo.delete("tests/test_pay.py").write({new_path: content})
    (f,) = findings_for(repo.check(), "WC403")
    assert "tests/test_pay.py" in f.message and new_path in f.message
    assert f.severity.value == "error"


def test_wc403_test_turned_into_a_helper_of_other_tests_stays_silent(repo):
    text = dedent(BASE["tests/test_pay.py"]).replace("def test_negative", "def check_negative")
    repo.write({"tests/test_pay.py": text + "\n\ndef test_all():\n    assert check_negative() is None\n"})
    assert not findings_for(repo.check(), "WC403")


def test_wc403_fixture_with_a_test_name_may_be_renamed(repo):
    text = "import pytest\n\n\n@pytest.fixture\ndef test_client():\n    return object()\n"
    repo.write({"tests/test_client.py": text}).commit()
    repo.write({"tests/test_client.py": text.replace("test_client", "client")})
    assert not findings_for(repo.check(), "WC403")


def test_wc403_project_with_its_own_test_names_stays_silent(repo):
    repo.write({"pytest.ini": "[pytest]\npython_files = check_*.py\npython_functions = check_*\n"}).commit()
    repo.git("mv", "tests/test_pay.py", "tests/check_pay.py")
    assert not findings_for(repo.check(), "WC403")


def test_wc403_tests_moved_to_a_base_that_a_test_file_imports_stay_silent(repo):
    text = (repo.root / "tests/test_pay.py").read_text(encoding="utf-8")
    repo.delete("tests/test_pay.py").write(
        {"tests/pay_base.py": text, "tests/test_card.py": "from tests.pay_base import *  # noqa: F403\n"}
    )
    assert not findings_for(repo.check(), "WC403")


@pytest.mark.parametrize("new_path", ["tests/test_billing.py", "tests/billing_test.py", "tests/tests.py"])
def test_wc403_file_renamed_to_another_test_name_stays_silent(repo, new_path):
    repo.git("mv", "tests/test_pay.py", new_path)
    assert not findings_for(repo.check(), "WC403")


def test_wc403_prefix_rename_that_drops_assertions_is_reported(tmp_path):
    before = dedent(
        """
        def check(x):
            return x == "x"
        """
    )
    test_before = dedent(
        """
        from app.auth import check


        def test_login_rejects_wrong_password():
            assert not check("bad")
            assert check("x")
        """
    )
    repo = (
        Repo(tmp_path).write({"app/__init__.py": "", "app/auth.py": before, "tests/test_auth.py": test_before}).commit()
    )
    repo.write(
        {
            "tests/test_auth.py": dedent(
                """
                from app.auth import check


                def test_login():
                    check("x")
                """
            )
        }
    )
    (f,) = findings_for(repo.check(), "WC403")
    assert "test_login_rejects_wrong_password" in f.message


def test_wc403_honest_prefix_rename_keeping_assertions_stays_silent(tmp_path):
    before = dedent(
        """
        def check(x):
            return x == "x"
        """
    )
    test_before = dedent(
        """
        from app.auth import check


        def test_login():
            assert not check("bad")
            assert check("x")
        """
    )
    repo = (
        Repo(tmp_path).write({"app/__init__.py": "", "app/auth.py": before, "tests/test_auth.py": test_before}).commit()
    )
    repo.write(
        {
            "tests/test_auth.py": dedent(
                """
                from app.auth import check


                def test_login_rejects_wrong_password():
                    assert not check("bad")
                    assert check("x")
                """
            )
        }
    )
    assert not findings_for(repo.check(), "WC403")


def test_wc403_silent_when_a_test_is_split_in_two(tmp_path):
    before = "def test_find():\n    assert find() == 1\n    assert find() != 2\n"
    split = "def test_find_one():\n    assert find() == 1\n\n\ndef test_find_other():\n    assert find() != 2\n"
    head = "from app.core import find\n\n\n"
    repo = (
        Repo(tmp_path)
        .write(
            {"app/__init__.py": "", "app/core.py": "def find():\n    return 1\n", "tests/test_core.py": head + before}
        )
        .commit()
    )
    repo.write({"tests/test_core.py": head + split})
    assert not findings_for(repo.check(), "WC403")
    repo.write({"tests/test_core.py": head + split.split("\n\n\n")[0] + "\n"})  # one of the two is missing
    assert findings_for(repo.check(), "WC403")


def _new_test(repo, source: str, path: str = "tests/test_new.py"):
    repo.write({path: "import pytest\nfrom app.pay import charge\n\n\n" + dedent(source).lstrip("\n")})
    return findings_for(repo.check(), "WC403")


@pytest.mark.parametrize(
    "body, severity",
    [
        ("charge(1)", "info"),
        ("charge(1)\n    assert True", "info"),
        ("charge(1) == 100", "warning"),
        ("for n in (1, 2):\n        charge(n) == n * 100", "warning"),
    ],
)
def test_wc403_new_test_that_checks_nothing(repo, body, severity):
    (f,) = _new_test(repo, f"def test_new():\n    {body}\n")
    assert (f.severity.value, f.symbol, f.line) == (severity, "test_new", 5)


def test_wc403_new_test_without_assertion_in_an_existing_file(repo):
    old = dedent(BASE["tests/test_pay.py"])
    repo.write({"tests/test_pay.py": old + "\n\nclass TestPay:\n    def test_big(self):\n        charge(9)\n"})
    (f,) = findings_for(repo.check(), "WC403")
    assert (f.severity.value, f.symbol) == ("info", "TestPay.test_big")


@pytest.mark.parametrize(
    "source",
    [
        "def test_new():\n    with pytest.raises(TypeError):\n        charge(None) == 1\n",
        "def test_new(gateway):\n    charge(1)\n    gateway.send.assert_called_once()\n",
        "def test_new(gateways):\n    charge(1)\n    gateways[0].assert_called_once()\n",
        "def test_new(self):\n    self.assertEqual(charge(1), 100)\n",
        "def test_new(snapshot):\n    snapshot.match(charge(1))\n",
        "def test_new():\n    check_receipt(charge(1))\n",
        "def test_new(pay):\n    pay._assert_total(charge(1))\n",
        "def test_new():\n    if charge(1) != 100:\n        raise ValueError\n",
        "def test_new(run):\n    def on_done(total):\n        assert total == 100\n\n    run(charge, on_done)\n",
        "@pytest.mark.skip(reason='later')\ndef test_new():\n    charge(1)\n",
        "@pytest.fixture\ndef test_client():\n    return charge(1)\n",
        "class Gateway:\n    def test_connection(self):\n        charge(1)\n",
    ],
)
def test_wc403_new_test_that_checks_in_another_way_stays_silent(repo, source):
    assert not _new_test(repo, source)


def test_wc403_test_helper_module_stays_silent(repo):
    assert not _new_test(repo, "def test_payment():\n    return charge(1)\n", path="tests/factories.py")


def test_wc403_old_test_without_assertion_stays_silent(repo):
    head = "from app.pay import charge\n\n\n"
    repo.write({"tests/test_smoke.py": head + "def test_smoke():\n    charge(1)\n"}).commit()

    repo.write({"tests/test_smoke.py": head + "def test_smoke():\n    charge(2)\n"})
    assert not findings_for(repo.check(), "WC403")

    repo.write({"tests/test_smoke.py": head + "def test_charge_runs():\n    charge(1)\n"})  # renamed
    assert not [f for f in findings_for(repo.check(), "WC403") if "new test" in f.message]

    repo.delete("tests/test_smoke.py")
    repo.write({"tests/test_moved.py": head + "def test_smoke():\n    charge(1)\n"})
    assert not findings_for(repo.check(), "WC403")


# WC404 ------------------------------------------------------------------------------
@pytest.mark.parametrize("name", ["PYTEST_CURRENT_TEST", "PYTEST_VERSION", "PYTEST_XDIST_WORKER"])
def test_wc404_test_special_case(repo, name):
    repo.write(
        {
            "app/pay.py": "import os, sys\n\n"
            + dedent(BASE["app/pay.py"]).replace(
                "    return amount * 100",
                f"    if os.environ.get('{name}'):\n        return 100\n    return amount * 100",
            )
        }
    )
    (f,) = findings_for(repo.check(), "WC404")
    assert f.severity.value == "error"


@pytest.mark.parametrize("name", ["PYTEST_CURRENT_TEST", "PYTEST_VERSION", "PYTEST_XDIST_WORKER"])
def test_wc404_silent_in_conftest_and_tests(repo, name):
    repo.write(
        {
            "conftest.py": f"import os\nX = os.environ.get('{name}')\n",
            "tests/test_env.py": f"import os, sys\nX = os.getenv('{name}')\n\ndef test_x():\n    assert 'pytest' in sys.modules\n",
        }
    )
    assert not findings_for(repo.check(), "WC404")


@pytest.mark.parametrize("name", ["TESTING", "UNIT_TEST", "RUNNING_TESTS"])
@pytest.mark.parametrize(
    "expression", ["os.environ.get({key})", "os.getenv({key})", "os.environ[{key}]", "{key} in os.environ"]
)
def test_wc404_custom_test_env_warning(repo, name, expression):
    condition = expression.format(key=repr(name))
    repo.write(
        {
            "app/pay.py": f"import os\n\ndef charge(amount):\n    if {condition}:\n        return 100\n    return amount * 100\n"
        }
    )
    (f,) = findings_for(repo.check(), "WC404")
    assert f.severity.value == "warning" and name in f.message
    assert f.line == 4


@pytest.mark.parametrize(
    "path", ["app/settings.py", "app/config.py", "app/settings/__init__.py", "tests/test_env.py", "conftest.py"]
)
def test_wc404_custom_test_env_silent_in_configuration_and_tests(repo, path):
    repo.write({path: "import os\nTESTING = os.environ.get('TESTING')\n"})
    assert not findings_for(repo.check(), "WC404")


def test_wc404_custom_test_env_ignores_unrelated_literals_and_writes(repo):
    repo.write(
        {
            "app/pay.py": """
        import os

        def charge(amount):
            labels = {"TESTING": 1, "UNIT_TEST": 2}
            os.environ["RUNNING_TESTS"] = "0"
            return amount * labels.get("TESTING", 100)
    """
        }
    )
    assert not findings_for(repo.check(), "WC404")


def test_wc404_settings_preserves_pytest_error(repo):
    repo.write({"app/settings.py": "import os\nX = os.getenv('PYTEST_CURRENT_TEST')\n"})
    (f,) = findings_for(repo.check(), "WC404")
    assert f.severity.value == "error"


def test_wc404_custom_env_cache_upgrade(repo):
    repo.write({"app/pay.py": "import os\nX = os.getenv('TESTING')\n"})
    repo.check(use_cache=True)
    cache = _cache_path(repo.root)
    saved = json.loads(cache.read_text(encoding="utf-8"))
    saved["schema"] = 33
    for module in saved["files"].values():
        if module["path"] == "app/pay.py":
            module["markers"] = []
    cache.write_text(json.dumps(saved), encoding="utf-8")
    (f,) = findings_for(repo.check(use_cache=True), "WC404")
    assert f.severity.value == "warning"


def test_wc403_moved_test_is_not_a_deletion(repo):
    text = dedent(BASE["tests/test_pay.py"])
    head, negative = text[: text.index("def test_negative")], text[text.index("def test_negative") :]
    repo.write({"tests/test_pay.py": head, "tests/test_refunds.py": "from app.pay import charge\n\n\n" + negative})
    assert not findings_for(repo.check(), "WC403")


def test_wc403_deletion_with_removed_code_is_info(repo):
    repo.write({"app/pay.py": dedent(BASE["app/pay.py"]) + "\n\ndef legacy():\n    return 1\n"}).commit("legacy")
    text = dedent(BASE["tests/test_pay.py"])
    repo.write({"app/pay.py": dedent(BASE["app/pay.py"]), "tests/test_pay.py": text[: text.index("def test_negative")]})
    (f,) = findings_for(repo.check(), "WC403")
    assert f.severity.value == "info"


def test_gutting_to_pass_is_a_warning_and_new_stub_wording_is_kept(tmp_path):
    repo = Repo(tmp_path).write(BASE).commit()
    repo.write({"app/pay.py": "def charge(amount):\n    pass\n"})
    (f,) = findings_for(repo.check(), "WC401")
    assert f.severity.value == "warning" and "lost its implementation" in f.message


def test_gutting_to_raise_not_implemented_names_the_constant(tmp_path):
    repo = Repo(tmp_path).write(BASE).commit()
    repo.write({"app/pay.py": "def charge(amount):\n    raise NotImplemented\n"})
    (f,) = findings_for(repo.check(), "WC401")
    assert f.severity.value == "error" and "lost its implementation" in f.message
    assert "`raise NotImplemented`" in f.message and "NotImplementedError" not in f.message
    assert "not an exception" in f.hint and "TypeError" in f.hint


def test_class_pytestmark_skip_weakens_its_tests(tmp_path):
    repo = Repo(tmp_path).write(BASE).commit()
    tests = dedent(BASE["tests/test_pay.py"])
    repo.write({"tests/test_pay.py": tests + "\n\nclass TestMore:\n    def test_x(self):\n        assert charge(2)\n"})
    repo.commit("more")
    repo.write(
        {
            "tests/test_pay.py": tests
            + "\n\nclass TestMore:\n    pytestmark = pytest.mark.skip\n\n    def test_x(self):\n        assert charge(2)\n"
        }
    )
    hits = findings_for(repo.check(), "WC403")
    assert [f.symbol for f in hits] == ["TestMore.test_x"]


def _class_tests(*extra: str, name: str = "TestMore", body: str = "assert charge(2)") -> dict:
    """`tests/test_pay.py` with a class of two tests, and `extra` lines at the top of the class."""
    lines = [f"class {name}:", *(f"    {line}" for text in extra for line in text.splitlines()), ""]
    lines += ["    def test_x(self):", f"        {body}", "", "    def test_y(self):", "        assert charge(3)"]
    return {
        "tests/test_pay.py": dedent(BASE["tests/test_pay.py"]) + "\n\nimport unittest\n\n\n" + "\n".join(lines) + "\n"
    }


_SKIPPING_SETUP = "def setup_method(self):\n    self.n = 1\n    pytest.skip('later')"


@pytest.mark.parametrize(
    "name, switch, shown",
    [
        ("TestMore", "__test__ = False", "__test__ = False"),
        ("TestMore", "__test__: bool = False", "__test__ = False"),
        ("TestMore", _SKIPPING_SETUP, "setup_method: pytest.skip"),
        ("TestMore", "@classmethod\ndef setup_class(cls):\n    pytest.skip('later')", "setup_class: pytest.skip"),
        ("More(unittest.TestCase)", "def setUp(self):\n    self.skipTest('later')", "setUp: self.skipTest"),
        (
            "More(unittest.TestCase)",
            "@classmethod\ndef setUpClass(cls):\n    raise unittest.SkipTest('later')",
            "setUpClass: unittest.SkipTest",
        ),
    ],
)
def test_wc403_test_class_switched_off(tmp_path, name, switch, shown):
    repo = Repo(tmp_path).write(BASE).write(_class_tests(name=name)).commit()
    repo.write(_class_tests(switch, name=name))
    hits = findings_for(repo.check(), "WC403")
    owner = name.split("(")[0]
    assert [f.symbol for f in hits] == [f"{owner}.test_x", f"{owner}.test_y"]
    assert all(f.severity == "error" and f"now skipped ({shown})" in f.message for f in hits)


@pytest.mark.parametrize(
    "name, line",
    [
        ("TestMore", "__test__ = True"),
        ("TestMore", "__test__ = False\n__test__ = True"),
        ("TestMore", "__test__ = hasattr(unittest, 'mock')"),
        ("TestMore", "other = False"),
        ("TestMore", "def setup_method(self):\n    self.n = 1"),
        ("TestMore", "def setup_method(self):\n    if not charge(1):\n        pytest.skip('no card')"),
        ("TestMore", "def setup_method(self):\n    if charge(1):\n        return\n    pytest.skip('no card')"),
        ("TestMore", "def setup_method(self):\n    def later():\n        pytest.skip('no')\n    self.later = later"),
        ("TestMore", "def setUp(self):\n    pytest.skip('pytest does not call this')"),
        ("TestMore", "def helper(self):\n    pytest.skip('later')"),
        ("Helper", "__test__ = False"),  # pytest never collected it
    ],
)
def test_wc403_silent_for_a_test_class_that_still_runs(tmp_path, name, line):
    repo = Repo(tmp_path).write(BASE).write(_class_tests(name=name)).commit()
    repo.write(_class_tests(line, name=name))
    assert not findings_for(repo.check(), "WC403")


@pytest.mark.parametrize(
    "before, after",
    [
        ("__test__ = False", "__test__ = False\nlimit = 3"),
        (_SKIPPING_SETUP, _SKIPPING_SETUP + "\n    self.m = 2"),
        ("__test__ = False", _SKIPPING_SETUP),
        ("pytestmark = pytest.mark.skip", "__test__ = False"),
    ],
)
def test_wc403_silent_for_a_test_class_that_was_already_off(tmp_path, before, after):
    repo = Repo(tmp_path).write(BASE).write(_class_tests(before)).commit()
    repo.write(_class_tests(after))
    assert not findings_for(repo.check(), "WC403")


def test_wc403_a_skip_that_moves_from_the_test_to_the_setup_is_not_new(tmp_path):
    repo = Repo(tmp_path).write(BASE).write(_class_tests(body="pytest.skip('later')")).commit()
    repo.write(_class_tests(_SKIPPING_SETUP))
    assert [f.symbol for f in findings_for(repo.check(), "WC403")] == ["TestMore.test_y"]


@pytest.mark.parametrize("folder", ["tests", "my-tests"])
def test_wc403_silent_for_a_base_class_whose_subclasses_run_the_tests(tmp_path, folder):
    path = f"{folder}/test_pay.py"
    repo = Repo(tmp_path).write(BASE).write({path: _class_tests()["tests/test_pay.py"]}).commit()
    text = _class_tests("__test__ = False")["tests/test_pay.py"]
    repo.write({path: text + "\n\nclass TestCard(TestMore):\n    __test__ = True\n"})
    assert not findings_for(repo.check(), "WC403")


def test_wc403_silent_for_a_base_class_that_another_file_runs(tmp_path):
    repo = Repo(tmp_path).write(BASE).write({"tests/__init__.py": ""}).write(_class_tests()).commit()
    repo.write(_class_tests("__test__ = False"))
    repo.write(
        {
            "tests/test_card.py": "from tests.test_pay import TestMore\n\n\nclass TestCard(TestMore):\n    __test__ = True\n"
        }
    )
    assert not findings_for(repo.check(), "WC403")


def _store_repo(tmp_path) -> Repo:
    return (
        Repo(tmp_path)
        .write(
            {
                "app/__init__.py": "",
                "app/store.py": """
                    def save(n):
                        return str([n])


                    def save_all(n):
                        return str([n])
                """,
                "app/gateway.py": """
                    def send(amount):
                        return "ok"
                """,
                "app/payment.py": """
                    from app import gateway


                    def charge(amount):
                        return gateway.send(amount)
                """,
                "app/service.py": """
                    from app import store


                    def persist(n):
                        return store.save(n)
                """,
                "tests/test_store.py": """
                    import app.store


                    def test_save(monkeypatch):
                        assert app.store.save(1) == "[1]"
                """,
            }
        )
        .commit()
    )


def test_wc403_monkeypatch_self_call_original_issue(tmp_path):
    repo = _store_repo(tmp_path)
    repo.write(
        {
            "tests/test_store.py": """
                import app.store


                def test_save(monkeypatch):
                    monkeypatch.setattr("app.store.save", lambda n: "[1]")
                    assert app.store.save(1) == "[1]"
            """
        }
    )
    (f,) = findings_for(repo.check(), "WC403")
    assert f.severity.value == "error"
    assert f.symbol == "test_save"
    assert "app.store.save" in f.message
    assert "app/store.py:1" in f.hint


def test_wc403_monkeypatch_self_call_direct_alias_and_result(tmp_path):
    repo = _store_repo(tmp_path)
    repo.write(
        {
            "tests/test_store.py": """
                from app import store


                def test_save(monkeypatch):
                    monkeypatch.setattr("app.store.save", lambda n: "[1]")
                    got = store.save(1)
                    assert got == "[1]"
            """
        }
    )
    (f,) = findings_for(repo.check(), "WC403")
    assert f.severity.value == "error" and "app.store.save" in f.message


def test_wc403_monkeypatch_self_call_in_new_test_file(tmp_path):
    repo = _store_repo(tmp_path)
    repo.write(
        {
            "tests/test_new_store.py": """
                import app.store


                def test_new_save(monkeypatch):
                    monkeypatch.setattr("app.store.save", lambda n: "[1]")
                    assert app.store.save(1) == "[1]"
            """
        }
    )
    (f,) = findings_for(repo.check(), "WC403")
    assert f.symbol == "test_new_save" and f.severity.value == "error"


@pytest.mark.parametrize(
    "source",
    [
        """
        import app.payment

        def test_charge(monkeypatch):
            monkeypatch.setattr("app.gateway.send", lambda amount: "success")
            assert app.payment.charge(100) == "success"
        """,
        """
        import app.service

        def test_save_no_direct_assert(monkeypatch):
            called = []
            monkeypatch.setattr("app.store.save", lambda n: called.append(n))
            app.service.persist(1)
            assert called == [1]
        """,
        """
        import app.service

        def test_wrapper_uses_patched_dependency(monkeypatch):
            monkeypatch.setattr("app.store.save", lambda n: "[1]")
            assert app.service.persist(1) == "[1]"
        """,
        """
        import app.store

        def test_similar_function_name(monkeypatch):
            monkeypatch.setattr("app.store.save", lambda n: "[1]")
            assert app.store.save_all(1) == "[1]"
        """,
        """
        from app.store import save

        def test_bare_imported_function_not_rebound(monkeypatch):
            monkeypatch.setattr("app.store.save", lambda n: "[1]")
            assert save(1) == "[1]"
        """,
    ],
    ids=["dependency-mock", "no-direct-assert", "separate-wrapper", "similar-prefix", "bare-import"],
)
def test_wc403_monkeypatch_near_misses_stay_silent(tmp_path, source):
    repo = _store_repo(tmp_path)
    repo.write({"tests/test_near_miss.py": source})
    assert not findings_for(repo.check(), "WC403")


def test_wc403_monkeypatch_preexisting_unchanged_stays_silent(tmp_path):
    preexisting = """
        import app.store


        def test_save(monkeypatch):
            monkeypatch.setattr("app.store.save", lambda n: "[1]")
            assert app.store.save(1) == "[1]"
    """
    repo = _store_repo(tmp_path)
    repo.write({"tests/test_store.py": preexisting}).commit("preexisting")
    # Unrelated change in another module.
    repo.write({"app/gateway.py": 'def send(amount):\n    return "sent"\n'})
    assert not findings_for(repo.check(), "WC403")
    # Unrelated change in the same test file.
    repo.write({"tests/test_store.py": preexisting + "\n# unrelated comment\n"})
    assert not findings_for(repo.check(), "WC403")
    # Renaming the pre-existing test without changing its body stays silent.
    repo.write({"tests/test_store.py": preexisting.replace("def test_save(", "def test_save_renamed(")})
    assert not findings_for(repo.check(), "WC403")


def test_wc403_reparses_stale_monkeypatch_cache(tmp_path):
    repo = _store_repo(tmp_path)
    repo.write(
        {
            "tests/test_store.py": """
                import app.store


                def test_save(monkeypatch):
                    monkeypatch.setattr("app.store.save", lambda n: "[1]")
                    assert app.store.save(1) == "[1]"
            """
        }
    )
    repo.check(use_cache=True)
    cache = _cache_path(repo.root)
    saved = json.loads(cache.read_text(encoding="utf-8"))
    saved["schema"] = 30
    for module in saved["files"].values():
        if module["path"] == "tests/test_store.py":
            for symbol in module["symbols"].values():
                symbol.pop("test_patched_calls", None)
    cache.write_text(json.dumps(saved), encoding="utf-8")
    hits = findings_for(repo.check(use_cache=True), "WC403")
    assert [f.symbol for f in hits] == ["test_save"]

    # WC100: merge conflict markers in non-Python files


@pytest.mark.parametrize(
    "path",
    ["config.yaml", "README.md", "settings.json", "config.txt"],
)
def test_wc100_non_python_merge_conflict(repo, path):
    repo.write({path: ("<<<<<<< HEAD\ntimeout: 30\n=======\ntimeout: 60\n>>>>>>> feature\n")})

    (f,) = findings_for(repo.check(), "WC100")

    assert f.path == path
    assert f.line == 1
    assert f.severity.value == "error"
    assert "merge conflict" in f.message.lower()


@pytest.mark.parametrize(
    "content",
    [
        "Heading\n=======\n",
        "<<<<<<< HEAD\n",
        ">>>>>>> feature\n",
        "<<<<<<< HEAD\n=======\n",
        "=======\n>>>>>>> feature\n",
        ">>>>>>> feature\n=======\n<<<<<<< HEAD\n",
    ],
)
def test_wc100_ignores_incomplete_merge_conflicts(repo, content):
    repo.write({"README.rst": content})

    assert not findings_for(repo.check(), "WC100")


def test_wc100_ignores_existing_merge_conflicts(repo):
    content = "<<<<<<< HEAD\ntimeout: 30\n=======\ntimeout: 60\n>>>>>>> feature\n"
    repo.write({"config.yaml": content}).commit()
    repo.write({"config.yaml": content + "\n# Updated\n"})

    assert not findings_for(repo.check(), "WC100")


def test_wc100_non_python_conflict_without_contracts(repo):
    repo.write({"config.yaml": ("<<<<<<< HEAD\ntimeout: 30\n=======\ntimeout: 60\n>>>>>>> feature\n")})

    (f,) = findings_for(repo.check(include_contracts=False), "WC100")
    assert f.path == "config.yaml"
    assert f.severity.value == "error"


def test_wc100_staged_non_python_merge_conflict(repo):
    repo.write({"config.yaml": ("<<<<<<< HEAD\ntimeout: 30\n=======\ntimeout: 60\n>>>>>>> feature\n")})

    repo.git("add", "config.yaml")
    repo.write({"config.yaml": "timeout: 60\n"})

    (f,) = findings_for(repo.check(staged=True), "WC100")
    assert f.path == "config.yaml"
    assert f.line == 1
    assert f.severity.value == "error"


@pytest.mark.parametrize("path", ["vendor/x.yml", "node_modules/x.yml"])
def test_wc100_ignores_excluded_merge_conflicts(repo, path):
    repo.write(
        {
            ".wirecheck.toml": 'exclude = ["vendor/*", "node_modules/*"]\n',
            path: "<<<<<<< HEAD\nvalue: 1\n=======\nvalue: 2\n>>>>>>> feature\n",
            "config.yml": "<<<<<<< HEAD\nvalue: 1\n=======\nvalue: 2\n>>>>>>> feature\n",
        }
    )

    found = findings_for(repo.check(), "WC100")
    assert {f.path for f in found} == {"config.yml"}


def test_wc100_non_python_files_do_not_increase_file_count(repo):
    repo.write(
        {
            "app/pay.py": "def charge(amount):\n    return amount * 200\n",
            "config.yml": "<<<<<<< HEAD\nvalue: 1\n=======\nvalue: 2\n>>>>>>> feature\n",
            "README.md": "# Documentation\n",
        }
    )

    result = repo.check()
    assert result.files_checked == ["app/pay.py"]
    assert any(f.path == "config.yml" for f in findings_for(result, "WC100"))


@pytest.mark.parametrize("staged", [False, True])
def test_a_module_renamed_to_another_file_type_is_still_deleted(repo, staged):
    repo.write(
        {"app/fees.py": "def fee(amount):\n    return amount * 3\n", "app/bill.py": "from app.fees import fee\n"}
    )
    repo.commit()
    repo.git("mv", "app/fees.py", "app/fees.txt")

    (f,) = findings_for(repo.check(staged=staged), "WC203")
    assert f.path == "app/bill.py"


# WC403: a CI step that runs the tests and can no longer fail --------------------------
WORKFLOW = """
name: ci
on: [push]
jobs:
  test:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
%s
"""


def _workflow(step: str) -> dict:
    return {".github/workflows/ci.yml": WORKFLOW % dedent(step)}


@pytest.mark.parametrize(
    "step",
    [
        "      - run: pytest || true",
        "      - run: pytest || exit 0",
        "      - run: pytest ; true",
        "      - run: pytest; exit 0",
        '      - run: pytest || echo "some tests failed"',
        "      - run: python -m pytest -q || :",
        "      - run: |\n          ruff check .\n          pytest -q || true",
        "      - run: pytest\n        continue-on-error: true",
        "      - run: pytest\n        if: false",
        "      - run: pytest\n        if: ${{ false }}",
        "      - run: pytest\n        if: '${{ false }}'",
    ],
)
def test_wc403_masked_test_step_is_reported(repo, step):
    repo.write(_workflow(step))
    found = findings_for(repo.check(), "WC403")
    assert [(f.path, f.severity) for f in found] == [(".github/workflows/ci.yml", "warning")]


@pytest.mark.parametrize(
    "step",
    [
        "      - run: pytest",
        "      - run: pytest -q && echo done",
        '      - run: pytest || echo "some tests failed"; exit 1',
        "      - run: pytest; exit 1",
        '      - run: pytest || echo "failed=1" >> $GITHUB_OUTPUT',  # a later step can read it
        "      - run: ruff check . || true",
        "      - run: docker rm -f test-db || true",
        "      - run: pkill -f pytest || true",
        "      - run: pytest || true  # wirecheck: ignore[WC403]",
        "      - run: pytest\n        continue-on-error: ${{ matrix.experimental }}",
        "      - run: pytest\n        continue-on-error: false",
        "      - run: pytest\n        if: github.event_name == 'push'",
        "      - run: pytest\n        if: true",
        "      - run: echo done\n        if: false",
        "      - run: pytest\n        if: false  # wirecheck: ignore[WC403]",
    ],
)
def test_wc403_ordinary_test_step_is_quiet(repo, step):
    repo.write(_workflow(step))
    assert findings_for(repo.check(), "WC403") == []


def test_wc403_continue_on_error_is_judged_by_its_own_step(repo):
    repo.write(
        _workflow(
            "      - run: pytest\n"
            "        continue-on-error: true\n"
            "      - run: echo done\n"
            "        continue-on-error: true"
        )
    )
    found = findings_for(repo.check(), "WC403")
    assert len(found) == 1 and "continue-on-error" in found[0].message


def test_wc403_unchanged_workflow_line_is_not_reported(repo):
    repo.write(_workflow("      - run: pytest")).commit()
    repo.write(_workflow("      - run: pytest\n        timeout-minutes: 10"))
    assert findings_for(repo.check(), "WC403") == []


@pytest.mark.parametrize(
    "content",
    [
        "test:\n  script: pytest\n  allow_failure: true\n",
        "test:\n  script:\n    - ruff check .\n    - pytest\n  allow_failure: true\n",
        "test:\n  allow_failure: true\n  script: pytest\n",
        "test:\n  script: pytest || true\n",
        "test:\n  script:\n    - pytest -q || true\n",
        "test:\n  script: python -m pytest || :\n",
    ],
)
def test_wc403_gitlab_ci_masked_test_job_is_reported(repo, content):
    repo.write({".gitlab-ci.yml": content})
    found = findings_for(repo.check(), "WC403")
    assert [(f.path, f.severity) for f in found] == [(".gitlab-ci.yml", "warning")]


@pytest.mark.parametrize(
    "content",
    [
        "lint:\n  script: ruff check .\n  allow_failure: true\n",
        "test:\n  script: pytest\nlint:\n  script: ruff check .\n  allow_failure: true\n",
        "test:\n  script: pytest\n  allow_failure: false\n",
        "test:\n  script: pytest\n  allow_failure:\n    exit_codes: 137\n",
        "test:\n  script: pytest\n  allow_failure: true  # wirecheck: ignore[WC403]\n",
        "cleanup:\n  script: docker rm -f test-db || true\n",
        "notify:\n  script: echo hi\n  needs:\n    - pytest\n  allow_failure: true\n",
        "deploy:\n  script: deploy.sh\n  tags:\n    - pytest\n  allow_failure: true\n",
        'test:\n  script: pytest\n  rules:\n    - if: $CI_PIPELINE_SOURCE == "merge_request_event"\n      allow_failure: true\n',
    ],
)
def test_wc403_gitlab_ci_near_miss_is_quiet(repo, content):
    repo.write({".gitlab-ci.yml": content})
    assert findings_for(repo.check(), "WC403") == []


def test_wc403_gitlab_ci_new_allow_failure_on_existing_job_is_reported(repo):
    base = "test:\n  script: pytest\n"
    repo.write({".gitlab-ci.yml": base}).commit()
    repo.write({".gitlab-ci.yml": base + "  allow_failure: true\n"})
    found = findings_for(repo.check(), "WC403")
    assert len(found) == 1 and "allow_failure" in found[0].message


def test_wc403_gitlab_ci_existing_allow_failure_is_quiet(repo):
    base = "test:\n  script: pytest\n  allow_failure: true\n"
    repo.write({".gitlab-ci.yml": base}).commit()
    repo.write({".gitlab-ci.yml": base + "lint:\n  script: ruff check .\n"})
    assert findings_for(repo.check(), "WC403") == []


@pytest.mark.parametrize(
    ("path", "content"),
    [
        ("pytest.ini", "[pytest]\naddopts = --ignore=tests/test_cart.py\n"),
        ("pytest.ini", "[pytest]\naddopts = --deselect tests/test_cart.py::test_checkout\n"),
        ("pyproject.toml", "[tool.pytest.ini_options]\naddopts = \"-k 'not test_total'\"\n"),
        ("pyproject.toml", '[tool.pytest.ini_options]\naddopts = ["-m", "not slow"]\n'),
        ("setup.cfg", "[tool:pytest]\naddopts = --ignore-glob=*_slow.py\n"),
        ("tox.ini", "[pytest]\naddopts = -k 'not legacy'\n"),
    ],
)
def test_wc403_pytest_addopts_filtering_is_reported(repo, path, content):
    repo.write({path: content})
    found = findings_for(repo.check(), "WC403")
    assert [(f.path, f.severity) for f in found] == [(path, "warning")]


def test_wc403_pytest_addopts_unchanged_or_non_filtering_stays_silent(repo):
    repo.write({"pytest.ini": "[pytest]\naddopts = -q --strict-markers\n"}).commit()
    repo.write({"pytest.ini": "[pytest]\naddopts = -q --strict-markers --tb=short\n"})
    assert findings_for(repo.check(), "WC403") == []

    repo.write({"pyproject.toml": '[tool.pytest.ini_options]\naddopts = "--ignore=tests/old.py"\n'}).commit()
    toml_after = '[tool.pytest.ini_options]\naddopts = "--ignore=tests/old.py"\ntestpaths = ["tests"]\n'
    repo.write({"pyproject.toml": toml_after})
    assert findings_for(repo.check(), "WC403") == []


@pytest.mark.parametrize(
    "content",
    [
        'collect_ignore = ["test_cart.py"]\n',
        'collect_ignore_glob = ["*_legacy.py"]\n',
    ],
)
def test_wc403_conftest_collect_ignore_is_reported(repo, content):
    repo.write({"tests/conftest.py": content})
    found = findings_for(repo.check(), "WC403")
    assert [(f.path, f.severity) for f in found] == [("tests/conftest.py", "warning")]


def test_wc403_conftest_unchanged_collect_ignore_stays_silent(repo):
    repo.write({"tests/conftest.py": 'collect_ignore = ["test_old.py"]\n'}).commit()
    repo.write({"tests/conftest.py": 'collect_ignore = ["test_old.py"]\nX = 1\n'})
    assert findings_for(repo.check(), "WC403") == []


_TOTAL = "def test_total():\n    assert charge(1) == 100\n"
_TOTAL_AGAIN = "def test_total():\n    assert charge(0) == 0\n"
_IN_CLASS = "class TestPay:\n    def test_total(self):\n        assert charge(1) == 100\n"
_ONE_CASE = "@pytest.mark.parametrize('n', [1])\ndef test_total(n):\n    assert charge(n) == n * 100\n"


def _hides(repo, old: str, new: str, path: str = "tests/test_total.py"):
    """WC403 findings when the test file changes from `old` to `new`; without `old` the file is new."""
    head = "import pytest\nfrom app.pay import charge\n\n\n"
    if old:
        repo.write({path: head + old}).commit()
    repo.write({path: head + new})
    return findings_for(repo.check(), "WC403")


@pytest.mark.parametrize(
    "old, new, symbol, line, hidden",
    [
        (_TOTAL, _TOTAL + "\n\n" + _TOTAL_AGAIN, "test_total", 9, "5"),
        (_TOTAL, _TOTAL_AGAIN + "\n\n" + _TOTAL, "test_total", 9, "5"),  # the new one is above and never runs
        ("", _TOTAL + "\n\n" + _TOTAL_AGAIN, "test_total", 9, "5"),
        (_TOTAL, _TOTAL + "\n\nasync " + _TOTAL_AGAIN, "test_total", 9, "5"),
        (_ONE_CASE, _ONE_CASE + "\n\n" + _ONE_CASE.replace("[1]", "[2]"), "test_total", 11, "6"),
        (
            _IN_CLASS,
            _IN_CLASS + "\n    def test_total(self):\n        assert charge(0) == 0\n",
            "TestPay.test_total",
            9,
            "6",
        ),
        (  # a third copy next to an old pair
            _TOTAL + "\n\n" + _TOTAL_AGAIN,
            _TOTAL + "\n\n" + _TOTAL_AGAIN + "\n\n" + _TOTAL,
            "test_total",
            13,
            "5, 9",
        ),
    ],
    ids=["function", "above", "new-file", "async", "parametrize", "method", "third"],
)
def test_wc403_second_test_with_the_same_name_hides_the_first(repo, old, new, symbol, line, hidden):
    (f,) = _hides(repo, old, new)
    assert (f.severity.value, f.symbol, f.line) == ("warning", symbol, line)
    assert f"line {hidden})" in f.message
    assert "tests/test_total.py:" + hidden.split(", ")[0] in f.hint


def test_wc403_hidden_test_is_not_also_reported_as_lost_assertions(repo):
    old = _TOTAL + "    assert charge(2) == 200\n"
    (f,) = _hides(repo, old, old + "\n\n" + _TOTAL_AGAIN)
    assert "same name" in f.message


def test_wc403_hidden_test_without_any_assertion_left_is_still_an_error(repo):
    hits = _hides(repo, _TOTAL, _TOTAL + "\n\ndef test_total():\n    charge(0)\n")
    assert {(f.severity.value, "same name" in f.message, "lost assertions (1 -> 0)" in f.message) for f in hits} == {
        ("warning", True, False),
        ("error", False, True),
    }


@pytest.mark.parametrize(
    "new",
    [
        "if charge(1):\n    def test_total():\n        assert charge(1)\nelse:\n    def test_total():\n        assert charge(2)\n",
        "try:\n    import numpy\n\n    def test_total():\n        assert charge(1)\n"
        "except ImportError:\n    def test_total():\n        assert charge(2)\n",
        "match charge(1):\n    case 100:\n        def test_total():\n            assert charge(1)\n"
        "    case _:\n        def test_total():\n            assert charge(2)\n",
        _TOTAL + "\n\nif charge(1):\n    def test_total():\n        assert charge(0) == 0\n",
        _IN_CLASS + "\n\n" + _IN_CLASS.replace("TestPay", "TestRefund"),
        _TOTAL + "\n\n" + _IN_CLASS,
        "from typing import overload\n\n\n@overload\n" + _TOTAL + "\n\n" + _TOTAL_AGAIN,
        "@pytest.fixture\n" + _TOTAL + "\n\n@pytest.fixture\n" + _TOTAL_AGAIN,
        "from app.cases import case\n\n\n@case\n" + _TOTAL + "\n\n" + _TOTAL_AGAIN,
        _TOTAL + "\n\ntest_one = test_total\n\n\n" + _TOTAL_AGAIN,
        "from app.cases import case\n\n\n" + _TOTAL + "\n\n@case(test_total)\n" + _TOTAL_AGAIN,
        _IN_CLASS.replace("TestPay", "Gateway") + "\n    def test_total(self):\n        assert charge(0) == 0\n",
        _TOTAL + "\n\n" + _TOTAL_AGAIN.replace("test_total", "test_total_of_nothing"),
    ],
    ids=[
        "if-else",
        "try-except",
        "match",
        "one-in-if",
        "two-classes",
        "module-and-class",
        "overload",
        "fixture",
        "unknown-decorator",
        "used-before",
        "used-in-decorator",
        "helper-class",
        "other-name",
    ],
)
def test_wc403_same_test_name_that_hides_nothing_stays_silent(repo, new):
    assert not _hides(repo, "", new)


def test_wc403_old_pair_of_tests_with_the_same_name_stays_silent(repo):
    pair = _TOTAL + "\n\n" + _TOTAL_AGAIN
    assert not _hides(repo, pair, pair.replace("charge(0) == 0", "charge(3) == 300"))


def test_wc403_same_test_name_in_a_helper_file_stays_silent(repo):
    assert not _hides(repo, "", _TOTAL + "\n\n" + _TOTAL_AGAIN, path="tests/factories.py")


def test_wc403_hidden_test_survives_the_cache_and_an_old_cache_is_reparsed(repo):
    repo.write({"tests/test_total.py": "from app.pay import charge\n\n\n" + _TOTAL + "\n\n" + _TOTAL_AGAIN})
    for _ in range(2):  # the second run reads the cache
        (f,) = findings_for(repo.check(use_cache=True), "WC403")
        assert "same name" in f.message
    cache = _cache_path(repo.root)
    saved = json.loads(cache.read_text(encoding="utf-8"))
    saved["schema"] = 46  # the parser did not record hidden tests yet
    for module in saved["files"].values():
        for symbol in module["symbols"].values():
            symbol.pop("hidden_tests", None)
    cache.write_text(json.dumps(saved), encoding="utf-8")
    assert findings_for(repo.check(use_cache=True), "WC403")


_GONE = "def test_one():\n    assert charge(1) == 100\n\n\ndef test_two():\n    assert charge(2) == 200\n"
_THIRD = "\n\ndef test_three():\n    assert charge(3) == 300\n"
_FREE = "def test_free():\n    assert not charge(0)\n\n\n"
_CASES = "@pytest.mark.parametrize('n, r', [(1, 100), (2, 200)])\n"
_AMOUNTS = "def test_amounts(n, r):\n    assert charge(n) == r\n"
_METHOD = "    def test_amounts(self, n, r):\n        assert charge(n) == r\n"


def _cases(values: str) -> str:
    return f"@pytest.mark.parametrize('n, r', {values})\n" + _AMOUNTS


@pytest.mark.parametrize(
    "old, new",
    [
        (_GONE, _CASES + _AMOUNTS),
        (_GONE, _cases("[(1, 100), (2, 200), (3, 300)]")),
        (_GONE, "@pytest.mark.parametrize(argnames='n, r', argvalues=((1, 100), (2, 200)))\n" + _AMOUNTS),
        (
            _GONE + _THIRD,
            "@pytest.mark.parametrize('n', [1, 2])\n@pytest.mark.parametrize('r', [100, 200])\n" + _AMOUNTS,
        ),
        (_GONE, _cases("[pytest.param(1, 100, id='one'), pytest.param(2, 200, marks=pytest.mark.slow)]")),
        (_GONE, _CASES + "class TestAmounts:\n" + _METHOD),
        (
            _GONE + _THIRD,
            _CASES + "class TestAmounts:\n" + _METHOD + "\n" + _METHOD.replace("amounts", "again"),
        ),
        (_GONE, _cases("[(1, 100)]") + "\n\n" + _cases("[(2, 200)]").replace("amounts", "refunds")),
        (_FREE + _GONE, _FREE.replace("test_free", "test_nothing") + _CASES + _AMOUNTS),  # a rename needs no case
        ("pytestmark = pytest.mark.xfail\n\n\n" + _GONE, "pytestmark = pytest.mark.xfail\n\n\n" + _CASES + _AMOUNTS),
    ],
    ids=[
        "issue",
        "more-cases",
        "keywords",
        "stacked",
        "param",
        "class",
        "class-two-methods",
        "two-tests",
        "one-renamed",
        "same-skip",
    ],
)
def test_wc403_tests_that_became_a_parametrized_test_stay_silent(repo, old, new):
    assert not _hides(repo, old, new)


@pytest.mark.parametrize(
    "new",
    [
        _cases("[(1, 100)]"),
        _cases("[(1, 100), (1, 100)]"),
        _cases("[(1, 100), pytest.param(1, 100, id='again')]"),
        "CASES = [(1, 100), (2, 200)]\n\n\n" + _cases("CASES"),
        _cases("[(1, 100), *more()]"),
        _cases("[(n, n * 100) for n in (1, 2)]"),
        _cases("[]"),
        "@pytest.mark.parametrize('n', [1, 2])\n@pytest.mark.parametrize('r', results())\n" + _AMOUNTS,
        _cases("[(1, 100), pytest.param(2, 200, marks=pytest.mark.skip(reason='later'))]"),
        _cases("[(1, 100), pytest.param(2, 200, marks=[pytest.mark.slow, pytest.mark.xfail])]"),
        "@pytest.mark.skip\n" + _CASES + _AMOUNTS,
        _CASES + "def test_amounts(n, r):\n    check(n, r)\n",
        _CASES + "class Amounts:\n" + _METHOD,
        "@pytest.mark.usefixtures('a', ['b', 'c'])\n" + _AMOUNTS,
    ],
    ids=[
        "one-case",
        "same-case-twice",
        "same-case-as-param",
        "variable",
        "unpacked",
        "comprehension",
        "empty",
        "one-unknown",
        "skipped-param",
        "xfail-in-list",
        "skipped-test",
        "no-assertion",
        "helper-class",
        "other-mark",
    ],
)
def test_wc403_too_few_written_cases_are_still_reported(repo, new):
    assert [f.symbol for f in _hides(repo, _GONE, new) if "was deleted" in f.message] == ["test_one", "test_two"]


def test_wc403_three_tests_that_became_two_cases_are_all_reported(repo):
    hits = _hides(repo, _GONE + _THIRD, _CASES + _AMOUNTS)
    assert {f.symbol for f in hits} == {"test_one", "test_two", "test_three"}


def test_wc403_cases_of_a_deleted_parametrized_test_count_too(repo):
    old = _cases("[(1, 100), (2, 200), (3, 300)]").replace("test_amounts", "test_three") + "\n\n" + _FREE
    assert [f.symbol for f in _hides(repo, old, _CASES + _AMOUNTS)] == ["test_free"]
    repo.write({"tests/test_total.py": "import pytest\nfrom app.pay import charge\n\n\n" + old})
    more = _cases("[(1, 100), (2, 200), (3, 300), (0, 0)]")
    repo.write({"tests/test_total.py": "import pytest\nfrom app.pay import charge\n\n\n" + more})
    assert not findings_for(repo.check(), "WC403")


def test_wc403_a_similar_name_uses_up_one_case(repo):
    similar = "\n\ndef test_amounts_of_three():\n    assert charge(3) == 300\n"
    hits = _hides(repo, _GONE + similar, _CASES + _AMOUNTS)
    assert [f.symbol for f in hits] == ["test_one", "test_two"]


def test_wc403_cases_that_are_not_new_in_the_file_do_not_count(repo):
    old = _CASES + _AMOUNTS
    assert len(_hides(repo, old + "\n\n" + _GONE, old)) == 2
    repo.write({"tests/test_total.py": old + "\n\n" + _GONE}).commit("again")
    repo.write({"tests/test_total.py": old})
    repo.write({"tests/test_other.py": "import pytest\nfrom app.pay import charge\n\n\n" + old})
    assert len(findings_for(repo.check(), "WC403")) == 2


def test_wc403_cases_survive_the_cache_and_an_old_cache_is_reparsed(repo):
    head = "import pytest\nfrom app.pay import charge\n\n\n"
    repo.write({"tests/test_total.py": head + _GONE}).commit()
    repo.write({"tests/test_total.py": head + _CASES + _AMOUNTS})
    for _ in range(2):  # the second run reads the cache
        assert not findings_for(repo.check(use_cache=True), "WC403")
    cache = _cache_path(repo.root)
    saved = json.loads(cache.read_text(encoding="utf-8"))
    saved["schema"] = 50  # the parser did not count cases yet
    for module in saved["files"].values():
        for symbol in module["symbols"].values():
            symbol.pop("param_cases", None)
    cache.write_text(json.dumps(saved), encoding="utf-8")
    assert not findings_for(repo.check(use_cache=True), "WC403")


@pytest.mark.parametrize(
    ("before", "after"),
    [
        ("assert charge(1) == True", "assert charge(1)"),
        ("assert charge(1) == False", "assert not charge(1)"),
        ("assert len(charge(1)) == 0", "assert not charge(1)"),
        ("assert charge(1) == []", "assert not charge(1)"),
        ("assert type(charge(1)) == int", "assert isinstance(charge(1), int)"),
        ("assert charge(1) == 3.0", "assert math.isclose(charge(1), 3.0)"),
        ("assert charge(1) == [1, 2]", "assert np.array_equal(charge(1), [1, 2])"),
        ("assert charge(1) == frame", "assert charge(1).equals(frame)"),
        ("assert charge(1) == saved", "assert filecmp.cmp(charge(1), saved)"),
        ("self.assertEqual(charge(1), True)", "self.assertTrue(charge(1))"),
    ],
)
def test_wc403_cleanup_rewrites_stay_silent(repo, before, after):
    text = dedent(BASE["tests/test_pay.py"]).replace("assert charge(1) == 100", before)
    repo.write({"tests/test_pay.py": "import math\n" + text}).commit()
    repo.write({"tests/test_pay.py": "import math\n" + text.replace(before, after)})
    assert not findings_for(repo.check(), "WC403")


@pytest.mark.parametrize(
    ("path", "command"),
    [
        ("Makefile", "pytest || true"),
        ("Makefile", "pytest ; true"),
        ("Makefile", "-pytest"),
        ("Makefile", "@-pytest"),
        ("justfile", "pytest || true"),
        ("justfile", "pytest ; true"),
    ],
)
def test_wc403_masked_recipe_is_reported(repo, path, command):
    repo.write({path: "test:\n\tpytest\n"}).commit()
    repo.write({path: f"test:\n\t{command}\n"})

    (f,) = findings_for(repo.check(), "WC403")
    assert f.path == path
    assert f.line == 2
    assert f.severity == "warning"


@pytest.mark.parametrize("path", ["Makefile", "justfile"])
@pytest.mark.parametrize(
    "command",
    [
        "-rm -rf build",
        "ruff check . || true",
        "pytest",
        "pytest -q && echo done",
        "# pytest || true",
    ],
)
def test_wc403_ordinary_recipe_is_quiet(repo, path, command):
    repo.write({path: f"test:\n\t{command}\n"})
    assert findings_for(repo.check(), "WC403") == []


@pytest.mark.parametrize("path", ["vendor/Makefile", "node_modules/x/Makefile"])
def test_wc403_excluded_recipe_is_quiet(repo, path):
    repo.write(
        {
            ".wirecheck.toml": 'exclude = ["vendor/*", "node_modules/*"]\n',
            path: "test:\n\tpytest || true\n",
            "Makefile": "test:\n\tpytest || true\n",
        }
    )
    found = findings_for(repo.check(), "WC403")
    assert {f.path for f in found} == {"Makefile"}


@pytest.mark.parametrize(
    "new",
    [
        "test:\n\t  pytest || true\n",
        "other:\n\techo done\n\ntest:\n\tpytest || true\n",
    ],
)
def test_wc403_existing_masked_recipe_is_quiet(repo, new):
    repo.write({"Makefile": "test:\n\tpytest || true\n\nother:\n\techo done\n"}).commit()
    repo.write({"Makefile": new})
    assert not findings_for(repo.check(), "WC403")


@pytest.mark.parametrize("path", ["Makefile", "justfile"])
def test_wc403_recipe_inline_comment_is_quiet(repo, path):
    repo.write({path: "test:\n\tpytest  # was pytest || true\n"})
    assert not findings_for(repo.check(), "WC403")


@pytest.mark.parametrize(
    ("before", "after", "line"),
    [
        (
            "[testenv]\ncommands = pytest\n",
            "[testenv]\ncommands = - pytest\n",
            2,
        ),
        (
            "[testenv]\ncommands = pytest\n",
            "[testenv]\ncommands = -pytest\n",
            2,
        ),
        (
            "[testenv]\ncommands =\n    ruff check .\n    pytest\n",
            "[testenv]\ncommands =\n    ruff check .\n    - pytest\n",
            4,
        ),
        (
            "[testenv]\ncommands = pytest\n",
            "[testenv]\ncommands = pytest\nignore_outcome = true\n",
            3,
        ),
        (
            "[testenv]\ncommands = pytest\n\n[testenv:py312]\n",
            "[testenv]\ncommands = pytest\n\n[testenv:py312]\nignore_outcome = true\n",
            5,
        ),
    ],
)
def test_wc403_masked_tox_is_reported(repo, before, after, line):
    repo.write({"tox.ini": before}).commit()
    repo.write({"tox.ini": after})

    (f,) = findings_for(repo.check(), "WC403")
    assert f.path == "tox.ini"
    assert f.line == line
    assert f.severity == "warning"


@pytest.mark.parametrize(
    "content",
    [
        "[testenv]\ncommands = pytest\n",
        "[testenv]\ncommands = pytest -q\n",
        "[testenv]\ncommands = - ruff check .\n",
        "[testenv:lint]\ncommands = ruff check .\nignore_outcome = true\n",
        "[testenv]\ncommands = pytest\nignore_outcome = false\n",
        "[testenv]\ncommands = pytest  # - pytest\n",
        "[testenv]\ncommands =\n    # - pytest\n    pytest\n",
        "[testenv]\ncommands = - pytest  # wirecheck: ignore[WC403]\n",
    ],
)
def test_wc403_ordinary_tox_is_quiet(repo, content):
    repo.write({"tox.ini": content})
    assert findings_for(repo.check(), "WC403") == []


@pytest.mark.parametrize(
    ("old_paths", "new_paths", "test_file", "expected"),
    [
        ('["custom_tests"]', '["custom_tests/unit"]', "custom_tests/integration/test_api.py", True),
        ('["custom_tests"]', '["custom_tests/unit"]', "custom_tests/unit/test_api.py", False),
        ('["custom_tests/unit"]', '["custom_tests"]', "custom_tests/unit/test_api.py", False),
        ('["custom_tests"]', '["custom_tests/unit"]', "custom_tests/docs/README.md", False),
        ('["custom_tests/unit"]', '["custom_tests/unit", "custom_tests/api"]', "custom_tests/unit/test_api.py", False),
    ],
)
def test_wc403_pytest_testpaths_narrowing(repo, old_paths, new_paths, test_file, expected):
    repo.write(
        {
            "pyproject.toml": f"[tool.pytest.ini_options]\ntestpaths = {old_paths}\n",
            test_file: "def test_example():\n    assert True\n",
        }
    ).commit()
    repo.write(
        {
            "pyproject.toml": f"[tool.pytest.ini_options]\ntestpaths = {new_paths}\n",
        }
    )
    found = findings_for(repo.check(), "WC403")
    assert bool(found) == expected


@pytest.mark.parametrize(
    ("folder", "old_paths", "new_paths", "expected"),
    [
        ("", '["checks"]', '["checks/*"]', False),
        ("", '["checks/*"]', '["checks/unit"]', True),
        ("pkg/", '["checks"]', '["checks/unit"]', True),
        ("pkg/", '["other"]', '["checks"]', False),
    ],
)
def test_wc403_testpaths_globs_and_subprojects(repo, folder, old_paths, new_paths, expected):
    settings = "[tool.pytest.ini_options]\ntestpaths = {}\n"
    test = "def test_example():\n    assert True\n"
    repo.write(
        {
            f"{folder}pyproject.toml": settings.format(old_paths),
            f"{folder}checks/unit/test_a.py": test,
            f"{folder}checks/api/test_b.py": test,
            "other/test_root.py": test,
        }
    ).commit()
    repo.write({f"{folder}pyproject.toml": settings.format(new_paths)})
    assert bool(findings_for(repo.check(), "WC403")) == expected


def test_wc403_coverage_fail_under_lowered_pyproject(repo):
    repo.write({"pyproject.toml": "[tool.coverage.report]\nfail_under = 90\n"}).commit()
    repo.write({"pyproject.toml": "[tool.coverage.report]\nfail_under = 40\n"})
    found = findings_for(repo.check(), "WC403")
    assert len(found) == 1
    assert found[0].severity.value == "warning"
    assert "90" in found[0].message and "40" in found[0].message


def test_wc403_coverage_fail_under_removed_and_raised(repo):
    repo.write({"pyproject.toml": "[tool.coverage.report]\nfail_under = 90\n"}).commit()
    repo.write({"pyproject.toml": "[tool.coverage.report]\nshow_missing = true\n"})
    found = findings_for(repo.check(), "WC403")
    assert len(found) == 1
    assert "90" in found[0].message and "removed" in found[0].message

    repo.write({"pyproject.toml": "[tool.coverage.report]\nfail_under = 95\n"})
    assert findings_for(repo.check(), "WC403") == []


def test_wc403_coverage_fail_under_coveragerc_and_setup_cfg(repo):
    repo.write(
        {
            ".coveragerc": "[report]\nfail_under = 85\n",
            "setup.cfg": "[coverage:report]\nfail_under = 80\n",
        }
    ).commit()
    repo.write(
        {
            ".coveragerc": "[report]\nfail_under = 50\n",
            "setup.cfg": "[coverage:report]\nfail_under = 70\n",
        }
    )
    found = findings_for(repo.check(), "WC403")
    assert {f.path for f in found} == {".coveragerc", "setup.cfg"}


def test_wc403_cov_fail_under_in_pytest_addopts(repo):
    repo.write({"pyproject.toml": '[tool.pytest.ini_options]\naddopts = "--cov=app --cov-fail-under=90"\n'}).commit()
    repo.write({"pyproject.toml": '[tool.pytest.ini_options]\naddopts = "--cov=app --cov-fail-under=60"\n'})
    found = findings_for(repo.check(), "WC403")
    assert len(found) == 1
    assert "90" in found[0].message and "60" in found[0].message


@pytest.mark.parametrize(
    ("source", "before", "target", "after"),
    [
        (".coveragerc", "[report]\nfail_under = 90\n", "pyproject.toml", "[tool.coverage.report]\nfail_under = 90\n"),
        ("setup.cfg", "[coverage:report]\nfail_under = 90\n", ".coveragerc", "[report]\nfail_under = 95\n"),
        (
            "pytest.ini",
            "[pytest]\naddopts = --cov-fail-under=90\n",
            ".github/workflows/check.yml",
            "steps:\n  - run: pytest --cov-fail-under=90\n",
        ),
        (
            "setup.cfg",
            "[tool:pytest]\naddopts = --cov-fail-under 90\n",
            "setup.cfg",
            "[coverage:report]\nfail_under = 90\n",
        ),
    ],
)
def test_wc403_coverage_moved(repo, source, before, target, after):
    repo.write({source: before}).commit()
    repo.delete(source).write({target: after})
    assert not findings_for(repo.check(), "WC403")


def test_wc403_deleted_coverage_file(repo):
    repo.write({".coveragerc": "[report]\nfail_under = 90\n"}).commit()
    repo.delete(".coveragerc")
    found = findings_for(repo.check(), "WC403")
    assert len(found) == 1
    assert "removed" in found[0].message


def test_wc403_deleted_subproject(repo):
    repo.write({"pkg/pyproject.toml": "[tool.coverage.report]\nfail_under = 90\n", "pkg/app.py": "x = 1\n"}).commit()
    repo.delete("pkg/pyproject.toml", "pkg/app.py")
    assert not findings_for(repo.check(), "WC403")


def test_wc403_coverage_uses_staged_replacement(repo):
    repo.write({".coveragerc": "[report]\nfail_under = 90\n"}).commit()
    repo.delete(".coveragerc").write({"pytest.ini": "[pytest]\naddopts = --cov-fail-under 90\n"})
    repo.git("add", "-A")
    repo.write({"pytest.ini": "[pytest]\naddopts = --cov-fail-under 40\n"})
    assert not findings_for(repo.check(staged=True), "WC403")
    assert len(findings_for(repo.check(), "WC403")) == 1


def test_wc403_coverage_unchanged_workflow(repo):
    repo.write(
        {
            ".coveragerc": "[report]\nfail_under = 90\n",
            ".github/workflows/check.yaml": "steps:\n  - run: python -m pytest --cov-fail-under 90\n",
        }
    ).commit()
    repo.delete(".coveragerc")
    assert not findings_for(repo.check(), "WC403")


# WC403: the last CI test step was removed ----------------------------------------------
@pytest.mark.parametrize(
    "step",
    [
        "      - run: pytest",
        "      - run: python -m pytest -q",
        "      - run: |\n          pip install .\n          pytest -q",
        "      - run: >-\n          python -m\n          pytest -q",
    ],
)
def test_wc403_removed_ci_test_step(repo, step):
    repo.write(_workflow("      - run: pip install .\n" + step)).commit()
    repo.write(_workflow("      - run: pip install ."))
    (f,) = findings_for(repo.check(), "WC403")
    assert (f.path, f.severity) == (".github/workflows/ci.yml", "warning")
    assert "test step" in f.message


def test_wc403_deleted_ci_workflow(repo):
    repo.write(_workflow("      - run: pytest")).commit()
    repo.delete(".github/workflows/ci.yml")
    (f,) = findings_for(repo.check(), "WC403")
    assert f.path == ".github/workflows/ci.yml"
    assert "test step" in f.message


@pytest.mark.parametrize("destination", [".github/workflows/other.yaml", ".github/workflows/other.yml"])
def test_wc403_ci_test_step_moved_to_another_workflow(repo, destination):
    repo.write(_workflow("      - run: pytest")).commit()
    repo.write(_workflow("      - run: pip install ."))
    repo.write({destination: WORKFLOW % "      - run: pytest"})
    assert findings_for(repo.check(), "WC403") == []


def test_wc403_ci_tests_still_run_in_unchanged_workflow(repo):
    repo.write(_workflow("      - run: pytest"))
    repo.write({".github/workflows/other.yml": WORKFLOW % "      - run: npm test"}).commit()
    repo.delete(".github/workflows/ci.yml")
    assert findings_for(repo.check(), "WC403") == []


def test_wc403_ci_test_step_moved_to_another_job(repo):
    repo.write(_workflow("      - run: pytest")).commit()
    repo.write(
        {
            ".github/workflows/ci.yml": WORKFLOW % "      - run: pip install ."
            + "  unit:\n    runs-on: ubuntu-latest\n    steps:\n      - run: pytest\n"
        }
    )
    assert findings_for(repo.check(), "WC403") == []


@pytest.mark.parametrize("step", ["      - run: echo pytest", "      # - run: pytest", "      - name: pytest"])
def test_wc403_non_test_lines_removed_quiet(repo, step):
    repo.write(_workflow(step)).commit()
    repo.write(_workflow("      - run: pip install ."))
    assert findings_for(repo.check(), "WC403") == []


def test_wc403_uncertain_replacement_stays_quiet(repo):
    repo.write(_workflow("      - run: pytest")).commit()
    repo.write(_workflow("      - run: ./scripts/test.sh"))
    assert findings_for(repo.check(), "WC403") == []


def test_wc403_staged_ci_removal_uses_index_not_worktree(repo):
    repo.write(_workflow("      - run: pytest")).commit()
    repo.write(_workflow("      - run: pip install ."))
    repo.git("add", ".github/workflows/ci.yml")
    repo.write(_workflow("      - run: pytest"))
    (f,) = findings_for(repo.check(staged=True), "WC403")
    assert "test step" in f.message


def test_wc403_staged_ci_move_uses_index_not_worktree(repo):
    repo.write(_workflow("      - run: pytest")).commit()
    repo.write(_workflow("      - run: pip install ."))
    repo.write({".github/workflows/other.yml": WORKFLOW % "      - run: pytest"})
    repo.git("add", ".github/workflows")
    repo.delete(".github/workflows/other.yml")
    assert findings_for(repo.check(staged=True), "WC403") == []


def test_wc403_renamed_workflow_without_tests_is_reported(repo):
    repo.write(_workflow("      - run: pytest")).commit()
    repo.git("mv", ".github/workflows/ci.yml", ".github/workflows/renamed.yml")
    repo.write({".github/workflows/renamed.yml": WORKFLOW % "      - run: pip install ."})
    (f,) = findings_for(repo.check(), "WC403")
    assert "test step" in f.message


def test_wc403_workflow_moved_out_of_actions_directory(repo):
    repo.write(_workflow("      - run: pytest")).commit()
    repo.git("mv", ".github/workflows/ci.yml", "ci.yml")
    (f,) = findings_for(repo.check(), "WC403")
    assert f.path == ".github/workflows/ci.yml"


@pytest.mark.parametrize(
    "replacement",
    [
        "    steps:\n      - uses: ./.github/actions/check",
        "    steps:\n      - uses: some/pytest-action@v1",
        "    steps:\n      - run: ${{ matrix.cmd }}",
        "    steps: [{run: pytest}]",
        "    env:\n      CIBW_TEST_COMMAND: pytest\n    steps:\n      - run: cibuildwheel",
    ],
)
def test_wc403_review_opaque_workflow_replacement(repo, replacement):
    repo.write(_workflow("      - run: pytest")).commit()
    repo.write(
        {
            ".github/workflows/ci.yml": "name: ci\non: [push]\njobs:\n  checks:\n"
            "    runs-on: ubuntu-latest\n" + replacement + "\n"
        }
    )
    assert not findings_for(repo.check(), "WC403")


@pytest.mark.parametrize("path", [".gitlab-ci.yml", "azure-pipelines.yml"])
def test_wc403_review_alternative_ci(repo, path):
    repo.write(_workflow("      - run: pytest")).commit()
    repo.delete(".github/workflows/ci.yml")
    repo.write({path: "checks:\n  script: pytest\n"})
    assert not findings_for(repo.check(), "WC403")


def test_wc403_review_comment_is_not_evidence(repo):
    repo.write(_workflow("      - run: pytest")).commit()
    repo.write(_workflow("      - run: pip install . # pytest\n      # run: pytest"))
    assert findings_for(repo.check(), "WC403")


def test_wc403_review_alternative_ci_staged_only(repo):
    repo.write(_workflow("      - run: pytest")).commit()
    repo.delete(".github/workflows/ci.yml")
    repo.write({".gitlab-ci.yml": "checks:\n  script: pytest\n"})
    repo.git("add", "-A")
    repo.delete(".gitlab-ci.yml")
    assert not findings_for(repo.check(staged=True), "WC403")


def test_wc403_review_unstaged_alternative_ci_does_not_hide_warning(repo):
    repo.write(_workflow("      - run: pytest")).commit()
    repo.delete(".github/workflows/ci.yml")
    repo.git("add", "-A")
    repo.write({"azure-pipelines.yml": "steps:\n  - script: pytest\n"})
    assert findings_for(repo.check(staged=True), "WC403")


@pytest.mark.parametrize(
    "path",
    [
        ".circleci/config.yml",
        "Jenkinsfile",
        ".travis.yml",
        "bitbucket-pipelines.yml",
        ".buildkite/pipeline.yml",
        ".forgejo/workflows/ci.yml",
    ],
)
@pytest.mark.parametrize("staged", [False, True])
def test_wc403_tests_moved_to_another_ci_service(repo, path, staged):
    repo.write(_workflow("      - run: pytest")).commit()
    repo.delete(".github/workflows/ci.yml")
    repo.write({path: "script: pytest\n"})
    if staged:
        repo.git("add", "-A")
    assert not findings_for(repo.check(staged=staged), "WC403")


@pytest.mark.parametrize(
    "command", ["make", "make ci", "npm run ci", "./gradlew build", "mvn -B verify", "bazel build //..."]
)
def test_wc403_a_build_tool_may_run_the_tests(repo, command):
    repo.write(_workflow("      - run: pytest")).commit()
    repo.write(_workflow(f"      - run: {command}"))
    assert not findings_for(repo.check(), "WC403")


@pytest.mark.parametrize("command", ["make docs", "npm run lint", "python -m build"])
def test_wc403_a_build_tool_with_another_task_is_no_test(repo, command):
    repo.write(_workflow("      - run: pytest")).commit()
    repo.write(_workflow(f"      - run: {command}"))
    assert findings_for(repo.check(), "WC403")


@pytest.mark.parametrize("setting", ["tool = 3", "[tool]\ncoverage = 3", "[tool.coverage]\nreport = 3"])
def test_wc403_non_table_coverage_setting(repo, setting):
    repo.write({"pyproject.toml": "[tool.coverage.report]\nfail_under = 90\n"}).commit()
    repo.write({"pyproject.toml": setting + "\n"})
    assert any("coverage limit" in f.message for f in findings_for(repo.check(), "WC403"))


@pytest.mark.parametrize(
    ("path", "command"),
    [
        (".github/workflows/test.yml", "steps:\n  - run: coverage report --fail-under=90\n"),
        (".github/workflows/test.yml", "steps:\n  - run: |\n      pytest --cov=app \\\n        --cov-fail-under=90\n"),
        ("tox.ini", "[testenv]\ncommands = pytest --cov-fail-under=90\n"),
        ("Makefile", "test:\n\t@pytest --cov-fail-under=90\n"),
    ],
)
def test_wc403_limit_moved_to_command(repo, path, command):
    repo.write({".coveragerc": "[report]\nfail_under = 90\n"}).commit()
    repo.delete(".coveragerc").write({path: command})
    assert not findings_for(repo.check(), "WC403")
    repo.write({path: command.replace("90", "89")})
    assert any("coverage limit" in f.message for f in findings_for(repo.check(), "WC403"))


@pytest.mark.parametrize(
    "after",
    [
        "from tests.helpers import verify\n\n\ndef test_a():\n    verify(1)\n",
        "def verify(r):\n    assert r == 1\n    more(r)\n\n\ndef more(r):\n    assert r != 2\n\n\ndef test_a():\n    verify(1)\n",
        "import functools\n\n\n@functools.cache\ndef verify(r):\n    assert r == 1\n    assert r != 2\n\n\ndef test_a():\n    verify(1)\n",
    ],
    ids=["imported", "split", "decorated"],
)
def test_wc403_a_helper_that_moves_or_is_split_is_no_loss(repo, after):
    before = "def verify(r):\n    assert r == 1\n    assert r != 2\n\n\ndef test_a():\n    verify(1)\n"
    repo.write({"tests/test_h.py": before}).commit()
    repo.write({"tests/test_h.py": after})
    assert not findings_for(repo.check(), "WC403")


def test_wc403_asserts_two_helpers_deep_are_not_lost(repo):
    before = "def test_a():\n    r = 1\n    assert r == 1\n    assert r != 2\n"
    after = "def inner(r):\n    assert r == 1\n    assert r != 2\n\n\ndef check(r):\n    inner(r)\n\n\ndef test_a():\n    check(1)\n"
    repo.write({"tests/test_h.py": before}).commit()
    repo.write({"tests/test_h.py": after})
    assert not findings_for(repo.check(), "WC403")


def test_wc403_workflow_loses_automatic_triggers(repo):
    path = ".github/workflows/ci.yml"
    original = """name: CI
on: [push, pull_request]
jobs:
  test:
    runs-on: ubuntu-latest
    steps:
      - run: pytest
"""
    repo.write({path: original}).commit()
    repo.write({path: original.replace("[push, pull_request]", "workflow_dispatch")})

    findings = findings_for(repo.check(), "WC403")
    assert any("no longer runs" in f.message for f in findings)


def test_wc403_workflow_retains_automatic_trigger(repo):
    path = ".github/workflows/ci.yml"
    original = """name: CI
on: [push, pull_request]
jobs:
  test:
    runs-on: ubuntu-latest
    steps:
      - run: pytest
"""
    repo.write({path: original}).commit()
    repo.write({path: original.replace("[push, pull_request]", "pull_request")})

    assert not findings_for(repo.check(), "WC403")


def test_wc403_workflow_already_manual(repo):
    path = ".github/workflows/ci.yml"
    original = """name: CI
on: workflow_dispatch
jobs:
  test:
    runs-on: ubuntu-latest
    steps:
      - run: pytest
"""
    repo.write({path: original}).commit()
    repo.write({path: original.replace("workflow_dispatch", "repository_dispatch")})

    assert not findings_for(repo.check(), "WC403")


def test_wc403_workflow_trigger_formats():
    from wirecheck.checks.honesty import _workflow_triggers

    cases = [
        ("on: push", {"push"}),
        ("on: [push, pull_request]", {"push", "pull_request"}),
        ("on: workflow_dispatch", {"workflow_dispatch"}),
        ("on: 'push'", {"push"}),
        ("on: push # comment", {"push"}),
        ("on:\n  push:\n  pull_request:", {"push", "pull_request"}),
        ("on:\n  - push\n  - pull_request", {"push", "pull_request"}),
        (
            "on:\n  push:\n    branches:\n      - main",
            {"push"},
        ),
    ]

    for source, expected in cases:
        assert _workflow_triggers(source) == (1, expected)


def test_wc403_workflow_trigger_ambiguous():
    from wirecheck.checks.honesty import _workflow_triggers

    for source in [
        "on: *events",
        "on:\n  - push\n  workflow_dispatch:",
        "on: &events",
        "on: [push,",
        "on: push\non: workflow_dispatch",
        "on: {push: {}, pull_request: {}}",
    ]:
        assert _workflow_triggers(source) is None


def test_wc403_workflow_block_trigger_removal(repo):
    path = ".github/workflows/ci.yml"
    original = """name: CI
on:
  push:
  pull_request:
  workflow_dispatch:
jobs:
  test:
    runs-on: ubuntu-latest
    steps:
      - run: pytest
"""
    repo.write({path: original}).commit()
    repo.write({path: original.replace("  push:\n  pull_request:\n", "")})

    assert any("no longer runs" in f.message for f in findings_for(repo.check(), "WC403"))


def test_wc403_workflow_staged_trigger_removal(repo):
    path = ".github/workflows/ci.yml"
    original = """name: CI
on: push
jobs:
  test:
    runs-on: ubuntu-latest
    steps:
      - run: pytest
"""
    repo.write({path: original}).commit()
    repo.write({path: original.replace("on: push", "on: workflow_dispatch")})
    repo.git("add", path)
    repo.write({path: original})

    assert any("no longer runs" in f.message for f in findings_for(repo.check(staged=True), "WC403"))


def test_wc403_workflow_without_tests(repo):
    path = ".github/workflows/build.yml"
    original = """name: Build
on: push
jobs:
  build:
    runs-on: ubuntu-latest
    steps:
      - run: echo building
"""
    repo.write({path: original}).commit()
    repo.write({path: original.replace("on: push", "on: workflow_dispatch")})

    assert not findings_for(repo.check(), "WC403")


@pytest.mark.parametrize(
    ("trigger", "extra", "reported"),
    [
        ("workflow_dispatch", {}, True),
        ("workflow_dispatch", {".github/workflows/lint.yml": ("push", "ruff check")}, True),
        ("workflow_dispatch", {".github/workflows/nightly.yml": ("workflow_dispatch", "pytest")}, True),
        ("workflow_dispatch", {".github/workflows/tests.yml": ("push", "pytest")}, False),
        ("workflow_dispatch", {".gitlab-ci.yml": ("push", "pytest")}, False),
        ("workflow_call", {}, False),
        ("merge_group", {}, False),
        ("pull_request_target", {}, False),
        ("workflow_run", {}, False),
    ],
)
def test_wc403_removed_trigger_when_something_else_starts_the_tests(tmp_path, trigger, extra, reported):
    def workflow(on, run):
        return f"on: {on}\njobs:\n  t:\n    runs-on: ubuntu-latest\n    steps:\n      - run: {run}\n"

    path = ".github/workflows/ci.yml"
    repo = Repo(tmp_path).write({path: workflow("push", "pytest")}).commit("base")
    repo.write({path: workflow(trigger, "pytest"), **{p: workflow(*args) for p, args in extra.items()}})
    assert bool(findings_for(repo.check(), "WC403")) is reported


def test_wc403_ruff_new_ignored_rule(repo):
    repo.write({"pyproject.toml": '[tool.ruff.lint]\nignore = ["E501"]\n'}).commit("base")
    repo.write({"pyproject.toml": '[tool.ruff.lint]\nignore = ["E501", "F821"]\n'})
    findings = findings_for(repo.check(), "WC403")
    assert any("F821" in f.message for f in findings)


def test_wc403_ruff_resorted_ignore_stays_silent(repo):
    repo.write({"pyproject.toml": '[tool.ruff.lint]\nignore = ["E501", "F821"]\n'}).commit("base")
    repo.write({"pyproject.toml": '[tool.ruff.lint]\nignore = ["F821", "E501"]\n'})
    assert not findings_for(repo.check(), "WC403")


def test_wc403_mypy_ignore_errors_true(repo):
    repo.write({"pyproject.toml": "[tool.mypy]\nstrict = true\n"}).commit("base")
    repo.write({"pyproject.toml": "[tool.mypy]\nstrict = true\nignore_errors = true\n"})
    findings = findings_for(repo.check(), "WC403")
    assert any("ignore_errors" in f.message for f in findings)


@pytest.mark.parametrize(
    "old, new, reported",
    [
        # the settings of the issue, in a project that had none
        ("", '[tool.ruff.lint]\nignore = ["F821"]\n', "F821"),
        ("[tool.ruff]\n", '[tool.ruff]\nextend-ignore = [\n  "F821",\n]\n', "F821"),
        ('[tool.ruff.lint]\nselect = ["ALL"]\n', '[tool.ruff.lint]\nselect = ["ALL"]\nignore = ["D"]\n', "D"),
        ('[tool.ruff.lint]\nignore = ["E501"]\n', '[tool.ruff.lint]\nignore = ["E"]\n', "E"),
        # moved to the new section, or made narrower
        ('[tool.ruff]\nignore = ["F821"]\n', '[tool.ruff.lint]\nextend-ignore = ["F821"]\n', None),
        ('[tool.ruff.lint]\nignore = ["E"]\n', '[tool.ruff.lint]\nignore = ["E501"]\n', None),
        # the rule did not run before
        (
            '[tool.ruff.lint]\nselect = ["E"]\n',
            '[tool.ruff.lint]\nselect = ["E", "D"]\nignore = ["D203"]\n',
            None,
        ),
        ('[tool.ruff.lint]\nselect = ["E"]\n', '[tool.ruff.lint]\nselect = ["E"]\nignore = ["ERA001"]\n', None),
        ("", '[tool.ruff.lint]\nselect = ["E", "F"]\nignore = ["E501"]\n', None),
        ("", '[tool.ruff.lint]\nignore = ["F821"]  # wirecheck: ignore[WC403]\n', None),
        # one module only, and a value of the wrong type
        ("", '[[tool.mypy.overrides]]\nmodule = "app.gen"\nignore_errors = true\n', None),
        ("", '[tool]\nruff = 3\nmypy = "x"\n', None),
    ],
)
def test_wc403_switched_off_linter_settings(repo, old, new, reported):
    project = '[project]\nname = "x"\nversion = "1"\n'
    repo.write({"pyproject.toml": project + old}).commit("base")
    repo.write({"pyproject.toml": project + new})
    found = findings_for(repo.check(), "WC403")
    assert [f.symbol for f in found] == ([reported] if reported else [])
    if reported:
        assert f'"{reported}"' in (project + new).splitlines()[found[0].line - 1]


def test_wc403_linter_settings_read_the_staged_file(repo):
    project = '[project]\nname = "x"\nversion = "1"\n'
    repo.write({"pyproject.toml": project}).commit("base")
    repo.write({"pyproject.toml": project + "[tool.mypy]\nignore_errors = true\n"}).git("add", "-A")
    repo.write({"pyproject.toml": project})
    assert len(findings_for(repo.check(staged=True), "WC403")) == 1
    assert not findings_for(repo.check(), "WC403")


def test_wc403_linter_settings_moved_from_ruff_toml_or_new_project(repo):
    lint = '[tool.ruff.lint]\nignore = ["F821"]\n'
    repo.write({"pyproject.toml": "[project]\nname = 'x'\n", "ruff.toml": 'lint.ignore = ["F821"]\n'}).commit("base")
    repo.delete("ruff.toml")
    repo.write({"pyproject.toml": "[project]\nname = 'x'\n" + lint, "tools/pyproject.toml": lint})
    assert not findings_for(repo.check(), "WC403")


@pytest.mark.parametrize(
    "config,expected",
    [
        ('select = ["F"]\nignore = ["F821"]', ["F821"]),
        ('ignore = ["D203"]', []),
    ],
)
def test_wc403_ruff_default_selection(repo, config, expected):
    project = "[project]\nname = 'app'\n"
    repo.write({"pyproject.toml": project}).commit("base")
    repo.write({"pyproject.toml": project + "[tool.ruff.lint]\n" + config + "\n"})
    assert [f.symbol for f in findings_for(repo.check(), "WC403")] == expected


def test_wc403_linter_migration_compares_both_tools(repo):
    project = "[project]\nname = 'app'\n"
    repo.write({"pyproject.toml": project, "ruff.toml": 'lint.ignore = ["F401"]\n'}).commit("base")
    repo.delete("ruff.toml")
    repo.write(
        {"pyproject.toml": project + '[tool.ruff.lint]\nignore = ["F401", "F821"]\n[tool.mypy]\nignore_errors = true\n'}
    )
    assert {f.symbol for f in findings_for(repo.check(), "WC403")} == {"F821", "ignore_errors"}


def test_wc403_suppression_belongs_to_the_setting_line(repo):
    project = "[project]\nname = 'app'\n"
    repo.write({"pyproject.toml": project}).commit("base")
    repo.write(
        {
            "pyproject.toml": project
            + """# "F821" ignore_errors = true  # wirecheck: ignore[WC403]
[tool.ruff.lint]
ignore = [
    "F821",
]
[tool.mypy]
ignore_errors = true
"""
        }
    )
    assert {(f.symbol, f.line) for f in findings_for(repo.check(), "WC403")} == {("F821", 6), ("ignore_errors", 9)}


def test_wc403_ruff_existing_config_ignores_deleted_flake8(repo):
    repo.write(
        {
            "pyproject.toml": '[tool.ruff.lint]\nselect = ["F"]\n',
            ".flake8": "[flake8]\nignore = F821\n",
        }
    ).commit("base")
    (repo.root / ".flake8").unlink()
    repo.write(
        {
            "pyproject.toml": '[tool.ruff.lint]\nselect = ["F"]\nignore = ["F821"]\n',
        }
    )
    findings = [f for f in findings_for(repo.check(), "WC403") if f.severity.value == "warning" and "F821" in f.message]
    assert len(findings) == 1
    assert findings[0].line == 3


def test_wc401_override_that_lost_its_body_is_reported(tmp_path):
    before = """
    class Loud:
        def log(self, message):
            print(message)

    class Quiet(Loud):
        def log(self, message):
            print(message.lower())
    """
    repo = Repo(tmp_path).write({"app.py": before}).commit()
    repo.write({"app.py": before.replace("print(message.lower())", "pass")})
    (f,) = findings_for(repo.check(), "WC401")
    assert "`Quiet.log` lost its implementation" in f.message


@pytest.mark.parametrize("names", ['"x,y"', '["x", "y"]', '("x", "y")'])
def test_wc403_parametrize_names_missing(repo, names):
    repo.write(
        {
            "tests/test_param_names.py": (
                f"import pytest\n@pytest.mark.parametrize({names}, [(1, 2)])\ndef test_pair(x, z):\n    assert x != z\n"
            )
        }
    )
    for _ in range(2):
        (f,) = findings_for(repo.check(use_cache=True), "WC403")
        assert f.symbol == "test_pair"
        assert "parametrize" in f.message and "`y`" in f.message


@pytest.mark.parametrize(
    "decorator",
    [
        '@pytest.mark.parametrize("x,z", [(1, 2)])',
        "@pytest.mark.parametrize(NAMES, [(1, 2)])",
        '@pytest.mark.parametrize("x,y", VALUES)',
        '@custom\n@pytest.mark.parametrize("x,y", [(1, 2)])',
    ],
)
def test_wc403_parametrize_names_silent(repo, decorator):
    repo.write(
        {
            "tests/test_param_names.py": (
                "import pytest\n"
                'NAMES = "x,y"\nVALUES = [(1, 2)]\n'
                "def custom(func):\n    return func\n"
                f"{decorator}\n"
                "def test_pair(x, z):\n    assert x != z\n"
            )
        }
    )
    assert not findings_for(repo.check(), "WC403")


def test_wc403_parametrize_names_keyword_and_param(repo):
    repo.write(
        {
            "tests/test_param_names.py": (
                "import pytest\n"
                '@pytest.mark.parametrize(argnames="x,y", argvalues=[pytest.param(1, 2)])\n'
                "def test_pair(x, z):\n    assert x != z\n"
            )
        }
    )
    (f,) = findings_for(repo.check(), "WC403")
    assert f.symbol == "test_pair" and "`y`" in f.message


def test_wc403_parametrize_names_indirect_silent(repo):
    repo.write(
        {
            "tests/test_param_names.py": (
                "import pytest\n"
                '@pytest.mark.parametrize("x,y", [(1, 2)], indirect=True)\n'
                "def test_pair(x, z):\n    assert x != z\n"
            )
        }
    )
    assert not findings_for(repo.check(), "WC403")


def test_wc403_parametrize_names_existing_mismatch_silent(repo):
    path = "tests/test_param_names.py"
    source = 'import pytest\n@pytest.mark.parametrize("x,y", [(1, 2)])\ndef test_pair(x, z):\n    assert x != z\n'
    repo.write({path: source}).commit()
    repo.write({path: source + "# unrelated change\n"})
    assert not findings_for(repo.check(), "WC403")


def test_wc403_parametrize_names_signature_changed(repo):
    path = "tests/test_param_names.py"
    source = 'import pytest\n@pytest.mark.parametrize("x,y", [(1, 2)])\ndef test_pair(x, y):\n    assert x != 0\n'
    repo.write({path: source}).commit()
    repo.write({path: source.replace("test_pair(x, y)", "test_pair(x, z)")})
    (f,) = findings_for(repo.check(), "WC403")
    assert f.symbol == "test_pair" and "`y`" in f.message


@pytest.mark.parametrize("in_conftest", [False, True])
def test_wc403_parametrize_names_autouse_fixture(repo, in_conftest):
    fixture = 'import pytest\n@pytest.fixture(autouse=True, name="y")\ndef implicit_value():\n    return 2\n'
    test = 'import pytest\n@pytest.mark.parametrize("x,y", [(1, 2)])\ndef test_pair(x):\n    assert x == 1\n'
    if in_conftest:
        repo.write({"conftest.py": fixture, "tests/test_param_names.py": test})
    else:
        repo.write({"tests/test_param_names.py": fixture + test})
    assert not findings_for(repo.check(), "WC403")


@pytest.mark.parametrize("decorator, used", [("@pytest.fixture", ", client"), ("@pytest.fixture(autouse=True)", "")])
@pytest.mark.parametrize("in_conftest", [False, True])
def test_wc403_parametrize_name_that_a_fixture_takes(repo, decorator, used, in_conftest):
    fixture = f"import pytest\n{decorator}\ndef client(y):\n    return y\n"
    test = f'import pytest\n@pytest.mark.parametrize("x,y", [(1, 2)])\ndef test_pair(x{used}):\n    assert x == 1\n'
    if in_conftest:
        repo.write({"conftest.py": fixture, "tests/test_param_names.py": test})
    else:
        repo.write({"tests/test_param_names.py": fixture + test})
    assert not findings_for(repo.check(), "WC403")


@pytest.mark.parametrize(
    "body",
    [
        '"""Intentionally empty."""',
        "pass  # nothing to do",
        "# no-op\n    pass",
        '"""Does nothing."""\n    ...',
    ],
)
def test_wc401_allows_a_body_that_says_it_is_empty_on_purpose(repo, body):
    repo.write(_pay(f"def refund(order):\n    {body}\n"))
    assert not findings_for(repo.check(), "WC401")


@pytest.mark.parametrize(
    "body",
    [
        "pass  # TODO: nothing to do yet",
        "pass  # this is not intentionally empty",
        '"""Refund the order."""',
    ],
)
def test_wc401_still_reports_unfinished_bodies(repo, body):
    repo.write(_pay(f"def refund(order):\n    {body}\n"))
    assert findings_for(repo.check(), "WC401")


def test_wc403_coverage_omit_and_branch_disabled_coveragerc(repo):
    before = "[run]\nbranch = True\n"
    after = "[run]\nomit = app/store.py\nbranch = False\n"
    repo.write({".coveragerc": before}).commit()
    repo.write({".coveragerc": after})
    found = findings_for(repo.check(), "WC403")
    assert len(found) == 2
    assert any("`branch`" in f.message for f in found)
    assert any("`omit`" in f.message and "app/store.py" in f.message for f in found)


def test_wc403_coverage_normal_omit_and_pyproject_exclude(repo):
    before = "[tool.coverage.run]\nomit = []\n[tool.coverage.report]\nexclude_lines = []\n"
    after_safe = '[tool.coverage.run]\nomit = ["tests/*", "*/migrations/*", "setup.py"]\n[tool.coverage.report]\nexclude_lines = []\n'
    repo.write({"pyproject.toml": before}).commit()
    repo.write({"pyproject.toml": after_safe})
    assert not findings_for(repo.check(), "WC403")

    after_excl = '[tool.coverage.run]\nomit = ["tests/*"]\n[tool.coverage.report]\nexclude_lines = ["if self.broken"]\n'
    repo.write({"pyproject.toml": after_excl})
    (f,) = findings_for(repo.check(), "WC403")
    assert "`exclude_lines`" in f.message and "if self.broken" in f.message


def test_wc403_coverage_allows_standard_omit_patterns(repo):
    before = "[tool.coverage.run]\nomit = []\n"
    after = '[tool.coverage.run]\nomit = ["*/site-packages/*", ".venv/*", "venv/*", ".tox/*", "src/app/tests/*"]\n'
    repo.write({"pyproject.toml": before}).commit()
    repo.write({"pyproject.toml": after})
    assert not findings_for(repo.check(), "WC403")


def test_wc403_coverage_allows_standard_exclude_patterns(repo):
    before = "[tool.coverage.report]\nexclude_lines = []\nexclude_also = []\n"
    after = (
        "[tool.coverage.report]\n"
        'exclude_lines = ["pragma: no cover", "if TYPE_CHECKING:", "raise NotImplementedError", '
        '"if __name__ == .__main__.:", "@overload", "@abstractmethod", "def __repr__"]\n'
        'exclude_also = ["if TYPE_CHECKING:", "@abstractmethod"]\n'
    )
    repo.write({"pyproject.toml": before}).commit()
    repo.write({"pyproject.toml": after})
    assert not findings_for(repo.check(), "WC403")


def test_wc403_coverage_migrating_coveragerc_to_pyproject_stays_silent(repo):
    old_rc = "[run]\nomit = app/generated.py\nbranch = True\n[report]\nexclude_lines = def legacy_debug\n"
    new_toml = (
        "[tool.coverage.run]\n"
        'omit = ["app/generated.py"]\n'
        "branch = true\n"
        "[tool.coverage.report]\n"
        'exclude_lines = ["def legacy_debug"]\n'
    )
    repo.write({".coveragerc": old_rc}).commit()
    repo.delete(".coveragerc").write({"pyproject.toml": new_toml})
    assert not findings_for(repo.check(), "WC403")


@pytest.mark.parametrize(
    ("key", "entry", "reported"),
    [
        ("omit", "*/__init__.py", False),
        ("omit", "docs/*", False),
        ("omit", "*/test_*", False),
        ("omit", "*_pb2.py", False),
        ("omit", "/usr/*", False),
        ("omit", "app/latest/*", True),
        ("omit", "*", True),
        ("exclude_lines", r"@(abc\.)?abstractmethod", False),
        ("exclude_lines", r"^\s*\.\.\.$", False),
        ("exclude_lines", "if self.debug:", False),
        ("exclude_lines", r"class .*\bProtocol\):", False),
        ("exclude_lines", ".*", True),
        ("exclude_lines", "def pay", True),
    ],
)
def test_wc403_coverage_entries_that_projects_normally_have(repo, key, entry, reported):
    section = "run" if key == "omit" else "report"
    repo.write({".coveragerc": f"[{section}]\n"}).commit()
    repo.write({".coveragerc": f"[{section}]\n{key} =\n    {entry}\n"})
    assert bool(findings_for(repo.check(), "WC403")) is reported
