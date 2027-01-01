"""Style rules WC501–WC507 and their default-off members."""

import pytest

from helpers_repo import Repo, findings_for

PYPROJECT = """
[project]
name = "app"

[tool.wirecheck]
min_support = 3
{extra}
"""


def _module(i: int) -> str:
    return f'''
import logging

import app

logger = logging.getLogger(__name__)


def compute_{i}(value: int) -> int:
    """Compute {i}."""
    try:
        return value + {i}
    except ValueError:
        logger.warning("bad")
        return 0


class Thing{i}:
    def run_it(self) -> int:
        """Run."""
        return {i}
'''


def _repo(tmp_path, extra: str = "") -> Repo:
    files = {"pyproject.toml": PYPROJECT.format(extra=extra), "app/__init__.py": ""}
    for i in range(5):
        files[f"app/mod{i}.py"] = _module(i)
        files[f"tests/test_mod{i}.py"] = (
            f"from app.mod{i} import compute_{i}\n\ndef test_it():\n    assert compute_{i}(0) == {i}\n"
        )
    return Repo(tmp_path).write(files).commit()


@pytest.fixture
def repo(tmp_path):
    return _repo(tmp_path)


NEW_MODULE = '''
import logging

logger = logging.getLogger(__name__)


def getUserName(value):
    print("debug", value)
    try:
        return value
    except:
        return None


def documented(value: int) -> int:
    """Fine."""
    return value
'''


def test_style_rules_fire_on_drift(repo):
    repo.write({"app/newmod.py": NEW_MODULE, "app/mod0.py": "import app.newmod\n" + _module(0)})
    result = repo.check()
    assert findings_for(result, "WC501") and "snake_case" in findings_for(result, "WC501")[0].message
    assert findings_for(result, "WC502")
    assert findings_for(result, "WC503")
    assert findings_for(result, "WC505")  # tests are paired with modules here
    assert not findings_for(result, "WC506") and not findings_for(result, "WC507")  # off by default


BARE_EXCEPT = """
def store(order):
    try:
        order.save()
    except:
{handler}
"""


@pytest.mark.parametrize(
    "handler",
    [
        "        raise",
        "        order.rollback()\n        raise",
        "        if order.open:\n            order.rollback()\n        raise",
    ],
)
def test_bare_except_that_raises_again_is_not_reported(repo, handler):
    repo.write({"app/store.py": BARE_EXCEPT.format(handler=handler), "app/mod0.py": "import app.store\n" + _module(0)})
    assert not findings_for(repo.check(), "WC503")


@pytest.mark.parametrize(
    "handler",
    [
        "        order.rollback()",
        "        if order.open:\n            raise",
        "        def retry():\n            raise",
        "        raise ValueError(order)",
    ],
)
def test_bare_except_that_may_hide_the_error_is_reported(repo, handler):
    repo.write({"app/store.py": BARE_EXCEPT.format(handler=handler), "app/mod0.py": "import app.store\n" + _module(0)})
    (f,) = findings_for(repo.check(), "WC503")
    assert (f.path, f.line) == ("app/store.py", 4)


SWALLOW = """
def store(order):
    for _ in range(3):
        try:
            order.save()
        {handler}
"""


def _swallow(repo, handler: str) -> list:
    """The WC503 findings for a new module with this handler; its `except` stands on line 5."""
    repo.write({"app/store.py": SWALLOW.format(handler=handler), "app/mod0.py": "import app.store\n" + _module(0)})
    return findings_for(repo.check(), "WC503")


@pytest.mark.parametrize(
    "handler",
    [
        "except Exception:\n            pass",
        "except Exception:\n            ...",
        "except Exception:\n            continue",
        "except BaseException:\n            pass",
        "except builtins.Exception:\n            pass",
        "except Exception as e:\n            pass",
        "except (Exception, ValueError):\n            pass",
        "except (KeyError, BaseException):\n            continue",
        "except Exception:\n            pass  # best effort",
        "except Exception: pass",
    ],
)
def test_broad_except_that_does_nothing_is_reported(repo, handler):
    (f,) = _swallow(repo, handler)
    assert (f.path, f.line) == ("app/store.py", 5)
    assert "does nothing" in f.message and "specific exception" in f.hint


@pytest.mark.parametrize(
    "handler",
    [
        "except Exception:\n            print(order)",
        "except Exception:\n            return None",
        "except Exception:\n            raise",
        "except Exception as e:\n            raise ValueError(order) from e",
        "except Exception:\n            order.rollback()\n            continue",
        "except Exception:\n            break",
        "except ValueError:\n            pass",
        "except (KeyError, ValueError):\n            pass",
        "except order.Exception:\n            pass",
        "except Exception:  # wirecheck: ignore[WC503]\n            pass",
    ],
)
def test_except_that_handles_or_names_the_error_is_not_reported(repo, handler):
    assert not _swallow(repo, handler)


SUPPRESS = """import contextlib
from contextlib import suppress


def store(order):
    with {expr}:
        order.save()
"""


@pytest.mark.parametrize(
    "expr",
    [
        "contextlib.suppress(Exception)",
        "contextlib.suppress(BaseException)",
        "contextlib.suppress(KeyError, Exception)",
        "suppress(Exception)",
        "contextlib.suppress(builtins.Exception)",
    ],
)
def test_suppress_every_error_is_reported(repo, expr):
    repo.write({"app/store.py": SUPPRESS.format(expr=expr), "app/mod0.py": "import app.store\n" + _module(0)})
    (f,) = findings_for(repo.check(), "WC503")
    assert (f.path, f.line) == ("app/store.py", 6)
    assert "suppress(Exception)" in f.message and "specific exception" in f.hint


@pytest.mark.parametrize(
    "expr",
    [
        "contextlib.suppress(FileNotFoundError)",
        "contextlib.suppress(KeyError, ValueError)",
        "suppress(FileNotFoundError)",
        "other.suppress(Exception)",
    ],
)
def test_suppress_narrow_or_other_errors_is_not_reported(repo, expr):
    repo.write({"app/store.py": SUPPRESS.format(expr=expr), "app/mod0.py": "import app.store\n" + _module(0)})
    assert not findings_for(repo.check(), "WC503")


def test_suppress_import_alias_is_reported(repo):
    source = (
        "from contextlib import suppress as quiet\n\n"
        "def store(order):\n"
        "    with quiet(Exception):\n"
        "        order.save()\n"
    )
    repo.write({"app/store.py": source, "app/mod0.py": "import app.store\n" + _module(0)})
    (f,) = findings_for(repo.check(), "WC503")
    assert (f.path, f.line) == ("app/store.py", 4)


def test_local_suppress_function_is_not_reported(repo):
    source = """\
def suppress(exc):
    return exc


def store(order):
    with suppress(Exception):
        order.save()
"""
    repo.write({"app/store.py": source, "app/mod0.py": "import app.store\n" + _module(0)})
    assert not findings_for(repo.check(), "WC503")


def test_broad_except_that_was_there_before_is_not_reported(repo):
    old = SWALLOW.format(handler="except Exception:\n            pass")
    repo.write({"app/store.py": old}).commit()
    repo.write({"app/store.py": old + "\n\ndef load(order):\n    return order\n"})
    assert not findings_for(repo.check(), "WC503")


NAMED = "def load(x):\n    try:\n        return int(x)\n    except ValueError:\n        return 0\n"
SWALLOWS = "def load(x):\n    try:\n        x.close()\n    except Exception:\n        pass\n"
BARE = "def load(x):\n    try:\n        x.close()\n    except:\n        x.kill()\n"
NO_EXCEPT = "def load(x):\n    return x\n"


@pytest.mark.parametrize(
    "modules, reported",
    [
        ([NAMED] * 4 + [SWALLOWS], True),  # 80% do not swallow
        ([NAMED] * 3 + [SWALLOWS], False),  # 75%
        ([NAMED] * 3 + [BARE], False),
        ([NAMED] * 3 + [SWALLOWS] + [NO_EXCEPT] * 10, False),  # a module without `except` shows no habit
        ([NAMED] * 2 + [NO_EXCEPT] * 10, False),  # below min_support
        ([NO_EXCEPT] * 10, False),
    ],
)
def test_broad_except_is_compared_with_the_habit_of_the_project(tmp_path, modules, reported):
    files = {f"app/m{i}.py": source for i, source in enumerate(modules)}
    repo = Repo(tmp_path).write({"pyproject.toml": PYPROJECT.format(extra=""), "app/__init__.py": "", **files}).commit()
    repo.write({"app/store.py": SWALLOWS})
    assert bool(findings_for(repo.check(), "WC503")) == reported


def test_suppress_every_error_respects_the_habit_of_the_project(tmp_path):
    pyproject = PYPROJECT.format(extra="")
    named = "def load(x):\n    try:\n        return int(x)\n    except ValueError:\n        return 0\n"
    suppress = "import contextlib\n\ndef load(x):\n    with contextlib.suppress(Exception):\n        x.close()\n"
    for case, (modules, reported) in enumerate((([named] * 4 + [suppress], True), ([named] + [suppress] * 4, False))):
        files = {"pyproject.toml": pyproject, "app/__init__.py": ""}
        files.update({f"app/m{i}.py": source for i, source in enumerate(modules)})
        repo = Repo(tmp_path / str(case)).write(files).commit()
        repo.write({"app/store.py": suppress})
        assert bool(findings_for(repo.check(), "WC503")) == reported


def test_bare_except_is_reported_whatever_the_habit_with_broad_ones(tmp_path):
    files = {f"app/m{i}.py": SWALLOWS for i in range(5)}
    repo = Repo(tmp_path).write({"pyproject.toml": PYPROJECT.format(extra=""), "app/__init__.py": "", **files}).commit()
    repo.write({"app/store.py": BARE})
    (f,) = findings_for(repo.check(), "WC503")
    assert "bare `except:`" in f.message


def test_docstring_and_type_rules_can_be_enabled(tmp_path):
    repo = _repo(tmp_path, 'enable = ["WC506", "type-hint-drift"]')
    repo.write({"app/newmod.py": NEW_MODULE, "app/mod0.py": "import app.newmod\n" + _module(0)})
    result = repo.check()
    assert findings_for(result, "WC506") and findings_for(result, "WC507")


def test_style_rules_silent_when_code_matches(repo):
    repo.write(
        {
            "app/mod5.py": _module(5),
            "tests/test_mod5.py": "from app.mod5 import compute_5\n\ndef test_it():\n    assert compute_5(0) == 5\n",
            "app/mod0.py": "import app.mod5\n" + _module(0),
        }
    )
    result = repo.check()
    for rule in ("WC501", "WC502", "WC503", "WC504", "WC505"):
        assert not findings_for(result, rule), rule


LIBRARY_CLASS = """
import logging


class Clock(logging.Formatter):
    def formatTime(self, record, datefmt=None):
        return ""


class UtcClock(Clock):
    def formatException(self, info):
        return ""


class Plain:
    def readTime(self):
        return ""


class Loud(Plain):
    def readTime(self):
        return "!"

    def shoutTime(self):
        return "!"
"""


def test_method_names_that_a_base_class_prescribes_are_not_reported(repo):
    repo.write({"app/clock.py": LIBRARY_CLASS, "app/mod0.py": "import app.clock\n" + _module(0)})
    assert [f.symbol for f in findings_for(repo.check(), "WC501")] == ["Plain.readTime", "Loud.shoutTime"]


def test_import_style_drift(repo):
    repo.write({"app/mod1.py": "from . import mod0\n" + _module(1)})
    (f,) = findings_for(repo.check(), "WC504")
    assert "absolute" in f.message


def test_disable_and_severity_override(tmp_path):
    repo = _repo(tmp_path, 'disable = ["WC502"]\nseverity = { WC501 = "error" }')
    repo.write({"app/newmod.py": NEW_MODULE, "app/mod0.py": "import app.newmod\n" + _module(0)})
    result = repo.check()
    assert not findings_for(result, "WC502")
    assert findings_for(result, "WC501")[0].severity.value == "error"


def test_inline_suppression(repo):
    repo.write(
        {
            "app/newmod.py": NEW_MODULE.replace(
                'print("debug", value)', 'print("debug", value)  # wirecheck: ignore[WC502]'
            ),
            "app/mod0.py": "import app.newmod\n" + _module(0),
        }
    )
    assert not findings_for(repo.check(), "WC502")


@pytest.mark.parametrize("header", ["# wirecheck: ignore-file", "# wirecheck: ignore-file[WC502]"])
def test_file_suppression(repo, header):
    repo.write(
        {
            "app/newmod.py": header + "\n" + NEW_MODULE,
            "app/mod0.py": "import app.newmod\n" + _module(0),
        }
    )
    assert not findings_for(repo.check(), "WC502")


def test_file_suppression_after_first_statement_has_no_effect(repo):
    repo.write(
        {
            "app/newmod.py": NEW_MODULE.replace("import logging", "import logging\n# wirecheck: ignore-file"),
            "app/mod0.py": "import app.newmod\n" + _module(0),
        }
    )
    assert findings_for(repo.check(), "WC502")


@pytest.mark.parametrize(
    ("call", "reported"),
    [
        ('print("debug", value)', True),
        ('print("debug", value, file=None)', True),
        ('print("debug", value, file=sys.stdout)', True),
        ('print("debug", value, file=sys.stderr)', False),
        ('print("debug", value, file=handle)', False),
    ],
)
def test_print_to_a_file_is_not_reported_as_wc502(repo, call, reported):
    source = "import sys\nhandle = None\n" + NEW_MODULE.replace('print("debug", value)', call)
    repo.write({"app/newmod.py": source, "app/mod0.py": "import app.newmod\n" + _module(0)})
    assert bool(findings_for(repo.check(), "WC502")) is reported


# WC505 ------------------------------------------------------------------------------
CART = {"app/cart.py": "def total(items: list) -> int:\n    return sum(items)\n"}


@pytest.mark.parametrize(
    "path, code",
    [
        ("tests/test_app_cart.py", "from app.cart import total\n"),
        ("tests/test_cart_api.py", "from app import cart\n"),
        ("tests/cart/test_all.py", "import app.cart\n"),
        ("tests/tests_cart.py", "import subprocess\n"),  # the name is enough
        ("tests/cart_test.py", "import subprocess\n"),
    ],
)
def test_wc505_silent_for_a_test_under_another_name(repo, path, code):
    repo.write({**CART, path: code + "\n\ndef test_it():\n    assert True\n"})
    assert not findings_for(repo.check(), "WC505")


@pytest.mark.parametrize(
    "path, code",
    [
        (
            "tests/test_app_cart.py",
            "from app.mod1 import compute_1\n\n\ndef test_it():\n    assert compute_1(1) == 2\n",
        ),
        ("tests/conftest.py", "from app.cart import total\n"),
        ("app/main.py", "from app.cart import total\n\nprint(total([1]))\n"),
    ],
    ids=["test of another module", "conftest", "application code"],
)
def test_wc505_still_reports_a_module_without_a_test(repo, path, code):
    repo.write({**CART, path: code})
    assert "app.cart" in {f.symbol for f in findings_for(repo.check(), "WC505")}
