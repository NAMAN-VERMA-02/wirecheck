"""Existence rules WC101–WC105: positives and the near misses that must stay silent."""

import sys
from textwrap import dedent

import pytest

from helpers_repo import Repo, findings_for

BASE = {
    "pyproject.toml": """
        [project]
        name = "app"
        dependencies = ["requests>=2"]
    """,
    "app/__init__.py": "",
    "app/users.py": """
        class UserRepository:
            table = "users"

            def __init__(self, db):
                self.db = db

            def get_by_email(self, email):
                return self.db.get(email)

            def save(self, user):
                self.db.put(user)


        def get_user(user_id):
            return {"id": user_id}
    """,
    "app/service.py": """
        from app.users import UserRepository


        class Service:
            def __init__(self, repo: UserRepository):
                self.repo = repo

            def lookup(self, email):
                return self.repo.get_by_email(email)
    """,
}


@pytest.fixture
def repo(tmp_path):
    return Repo(tmp_path).write(BASE).commit()


# WC101 ------------------------------------------------------------------------------
def test_wc101_import_of_missing_name(repo):
    repo.write({"app/api.py": "from app.users import fetch_user\n\nfetch_user(1)\n"})
    (f,) = findings_for(repo.check(), "WC101")
    assert "`fetch_user` is not defined in `app.users`" in f.message
    assert "get_user" in f.hint


@pytest.mark.parametrize(
    ("comment", "reported"),
    [
        ("", True),
        ("  # wirecheck: ignore[WC307]", True),
        ("  # wirecheck: ignore[unknown-member]", True),
        ("  # wirecheck: ignore [WC307]", True),
        ("  # wirecheck: ignore[WC101]", False),
        ("  # wirecheck: ignore[unresolved-import]", False),
        ("  # wirecheck: ignore", False),
    ],
)
def test_wc101_ignore_comment_only_silences_the_rules_it_names(repo, comment, reported):
    repo.write({"app/api.py": f"from app.users import fetch_user{comment}\n\nfetch_user(1)\n"})
    assert bool(findings_for(repo.check(), "WC101")) is reported


def test_wc101_import_of_missing_module(repo):
    repo.write({"app/api.py": "import app.userz\n"})
    (f,) = findings_for(repo.check(), "WC101")
    assert "app.userz" in f.message and "users" in f.hint


@pytest.mark.parametrize(
    "code",
    [
        "from app.fast import go\n\ngo()\n",
        "from .fast import go\n\ngo()\n",
        "from app import fast\n\nfast.go()\n",
        "import app.fast\n\napp.fast.go()\n",
    ],
)
def test_wc101_silent_for_cython_modules(repo, code):
    repo.write({"app/fast.pyx": "def go():\n    return 1\n"}).commit("cython")
    repo.write({"app/api.py": code})
    assert not {"WC101", "WC103"} & set(repo.rules())


def test_wc101_silent_for_a_staged_cython_module(repo):
    repo.write({"app/fast.pyx": "def go():\n    return 1\n", "app/api.py": "from app import fast\n\nfast.go()\n"})
    repo.git("add", "-A")
    repo.delete("app/fast.pyx")
    assert not findings_for(repo.check(staged=True), "WC101")


@pytest.mark.parametrize("code", ["from app.slow import go\n\ngo()\n", "from app import slow\n\nslow.go()\n"])
def test_wc101_missing_module_next_to_a_cython_one(repo, code):
    repo.write({"app/fast.pyx": "def go():\n    return 1\n"}).commit("cython")
    repo.write({"app/api.py": code})
    (f,) = findings_for(repo.check(), "WC101")
    assert "slow" in f.message


def test_wc101_module_name_in_the_wrong_case(repo):
    # Windows and macOS open app/users.py for app/Users.py, but Python does not import it
    repo.write({"app/api.py": "from app import Users\n\nUsers.find(1)\n"})
    (f,) = findings_for(repo.check(), "WC101")
    assert "Users" in f.message


def test_wc101_silent_for_real_names_try_imports_and_old_lines(repo):
    repo.write(
        {
            "app/api.py": """
                from app.users import get_user, UserRepository
                try:
                    from app.optional import thing
                except ImportError:
                    thing = None
            """
        }
    )
    assert not findings_for(repo.check(), "WC101")


def test_wc101_silent_for_star_import_module(repo):
    repo.write({"app/reexport.py": "from app.users import *\n"}).commit("reexport")
    repo.write({"app/api.py": "from app.reexport import anything\n"})
    assert not findings_for(repo.check(), "WC101")


def test_wc101_importlib_import_module_of_missing_module(repo):
    repo.write(
        {
            "app/api.py": """
                import importlib

                importlib.import_module("app.users")
                importlib.import_module("app.userz")
            """
        }
    )
    (f,) = findings_for(repo.check(), "WC101")
    assert "`app.userz` is not a module in this project" in f.message
    assert "users" in f.hint
    assert f.line == 4


def test_wc101_import_module_exposed_directly_is_checked(repo):
    repo.write(
        {
            "app/api.py": """
                from importlib import import_module

                import_module("app.missing")
            """
        }
    )
    (f,) = findings_for(repo.check(), "WC101")
    assert "`app.missing` is not a module in this project" in f.message


def test_wc101_silent_for_importlib_dynamic_relative_try_and_external_names(repo):
    repo.write(
        {
            "app/api.py": """
                import importlib

                name = "app.helpr"
                importlib.import_module(name)
                importlib.import_module(".helper")
                importlib.import_module("app.users")
                importlib.import_module("os.path")
                try:
                    importlib.import_module("app.missing")
                except ImportError:
                    pass
            """
        }
    )
    assert not findings_for(repo.check(), "WC101")


@pytest.mark.parametrize("guard", ["pytest.raises(ImportError)", "suppress(ModuleNotFoundError)"])
def test_wc101_silent_when_the_import_is_expected_to_fail(repo, guard):
    head = "import importlib\nfrom contextlib import suppress\n\nimport pytest\n\n"
    repo.write(
        {
            "tests/test_gone.py": f"{head}with {guard}:\n    importlib.import_module('app.gone')\nwith {guard}:\n    import app.gone\n",
            "tests/test_other.py": f"{head}with pytest.raises(ValueError):\n    importlib.import_module('app.gone')\n",
        }
    )
    assert {f.path for f in findings_for(repo.check(), "WC101")} == {"tests/test_other.py"}


# WC102 ------------------------------------------------------------------------------
def test_wc102_hallucinated_package(repo):
    repo.write({"app/api.py": "import fastjsonxyz_not_real\n"})
    (f,) = findings_for(repo.check(), "WC102")
    assert f.severity.value == "error" and "fastjsonxyz_not_real" in f.message


def test_wc102_silent_for_stdlib_declared_and_optional(repo):
    repo.write(
        {
            "app/api.py": """
                import json
                import requests
                try:
                    import not_installed_optional_pkg
                except ImportError:
                    not_installed_optional_pkg = None
            """
        }
    )
    assert not findings_for(repo.check(), "WC102")


def test_wc102_silent_for_sibling_script_module(repo):
    repo.write({"scripts/helper.py": "X = 1\n", "scripts/run.py": "import helper\n"})
    assert not findings_for(repo.check(), "WC102")


@pytest.mark.parametrize(
    ("stmt", "module", "version", "hint_word"),
    [
        ("import distutils\n", "distutils", "3.12", "packaging"),
        ("from distutils.version import LooseVersion\n", "distutils", "3.12", "shutil"),
        ("import imp\n", "imp", "3.12", "importlib"),
        ("import asyncore\n", "asyncore", "3.12", "asyncio"),
        ("import cgi\n", "cgi", "3.13", "urllib.parse"),
        ("import imghdr\n", "imghdr", "3.13", "filetype"),
        ("import pipes\n", "pipes", "3.13", "subprocess"),
        ("import telnetlib\n", "telnetlib", "3.13", "telnetlib3"),
    ],
)
def test_wc102_removed_stdlib_modules_report_version_and_hint(repo, stmt, module, version, hint_word):
    if module in sys.stdlib_module_names:
        pytest.skip(f"{module} is still in stdlib on this Python")
    repo.write({"app/api.py": stmt})
    (f,) = findings_for(repo.check(), "WC102")
    assert f.severity.value == "error"
    assert f"`{module}` was removed in Python {version}" in f.message
    assert hint_word in f.hint
    assert "PyPI" not in f.hint


def test_wc102_removed_stdlib_inside_try_stays_silent(repo):
    repo.write(
        {
            "app/api.py": """
                try:
                    import distutils
                except ImportError:
                    distutils = None
            """
        }
    )
    assert not findings_for(repo.check(), "WC102")


# WC103 ------------------------------------------------------------------------------
def test_wc103_missing_module_attribute(repo):
    repo.write({"app/api.py": "from app import users\n\nusers.fetch_user(1)\n"})
    (f,) = findings_for(repo.check(), "WC103")
    assert "users.fetch_user" in f.message and "get_user" in f.hint


def test_wc103_silent_when_attribute_is_assigned_at_runtime(repo):
    repo.write(
        {
            "app/patch.py": "from app import users\n\nusers.extra = 1\n",
            "app/api.py": "from app import users\n\nprint(users.extra, users.get_user(1))\n",
        }
    )
    assert not findings_for(repo.check(), "WC103")


# WC104 ------------------------------------------------------------------------------
def test_wc104_undefined_name(repo):
    repo.write({"app/api.py": "def handler(title):\n    return slugify(title)\n"})
    (f,) = findings_for(repo.check(), "WC104")
    assert "`slugify`" in f.message


def test_wc104_silent_for_builtins_locals_and_star_import(repo):
    repo.write(
        {
            "app/api.py": """
                def handler(items):
                    total = sum(len(x) for x in items)
                    return total, __name__
            """,
            "app/star.py": "from app.users import *\n\nget_user(1)\n",
        }
    )
    assert not findings_for(repo.check(), "WC104")


def test_wc104_silent_for_module_level_dunder_names(repo):
    repo.write(
        {
            "app/meta.py": """
                INFO = (
                    __name__,
                    __file__,
                    __doc__,
                    __spec__,
                    __loader__,
                    __package__,
                    __cached__,
                )
            """,
        }
    )
    assert not findings_for(repo.check(), "WC104")


def test_wc104_silent_for_windows_only_builtin(repo):
    repo.write(
        {
            "app/files.py": """
                import os


                def remove(path):
                    try:
                        os.remove(path)
                    except WindowsError:
                        pass
            """,
        }
    )
    assert not findings_for(repo.check(), "WC104")


@pytest.mark.parametrize(
    "source",
    [
        "def load():\n    rows = [1]\n    return rows\n\n\ndef report():\n    load()\n    return len(rows)\n",
        "class Store:\n    rows = []\n\n    def report(self):\n        return len(rows)\n",
    ],
    ids=["local of another function", "class attribute without self"],
)
def test_wc104_name_defined_only_in_another_scope(repo, source):
    repo.write({"app/api.py": source})
    (f,) = findings_for(repo.check(), "WC104")
    assert "`rows`" in f.message and "line 2" in f.hint


def test_wc104_silent_for_names_an_enclosing_scope_defines(repo):
    repo.write(
        {
            "app/api.py": """
                COUNT = 0


                def outer(rows):
                    def inner():
                        nonlocal rows
                        global COUNT
                        COUNT += len(rows) + LIMIT
                        return [r for r in rows if (last := r)], last

                    try:
                        return inner()
                    except OSError as error:
                        return error


                LIMIT = 3


                class Store:
                    rows = [1]
                    doubled = [r * 2 for r in rows]
            """,
        }
    )
    assert not findings_for(repo.check(), "WC104")


@pytest.mark.parametrize(
    "header",
    [
        "import builtins\n\nbuiltins.rows = 1",
        "import sys\n\nsetattr(sys.modules[__name__], 'rows', 1)",
        "from enum import IntEnum, global_enum\n\n\n@global_enum\nclass E(IntEnum):\n    A = 1",
    ],
)
def test_wc104_silent_for_other_scopes_when_names_can_be_injected(repo, header):
    repo.write(
        {
            "app/api.py": f"{header}\n\n\ndef load():\n    rows = 1\n    return rows\n\n\ndef report():\n    return rows\n"
        }
    )
    assert not findings_for(repo.check(), "WC104")


# WC105 ------------------------------------------------------------------------------
def test_wc105_hallucinated_method_on_typed_attribute(repo):
    repo.write(
        {
            "app/service.py": BASE["app/service.py"]
            + """
            def signup(self, email):
                return self.repo.find_by_email(email)
    """
        }
    )
    (f,) = findings_for(repo.check(), "WC105")
    assert "self.repo.find_by_email" in f.message and "UserRepository" in f.message
    assert "get_by_email(email)" in f.hint and "app/users.py" in f.hint


def test_wc105_hallucinated_method_on_self(repo):
    repo.write(
        {
            "app/users.py": dedent(BASE["app/users.py"]).replace(
                "    def save(self, user):",
                "    def bulk(self, users):\n        return self.save_all(users)\n\n    def save(self, user):",
            )
        }
    )
    (f,) = findings_for(repo.check(), "WC105")
    assert "self.save_all" in f.message and "`save" in f.hint


def test_wc105_silent_for_dynamic_external_and_subclass_supplied(repo):
    repo.write(
        {
            "app/models.py": """
                import json


                class Dyn:
                    def __getattr__(self, name):
                        return name

                    def go(self):
                        return self.anything


                class Ext(json.JSONEncoder):
                    def go(self):
                        return self.something_from_base


                class Base:
                    def run(self):
                        return self.name


                class Child(Base):
                    name = "child"


                class LoggingMixin:
                    def log(self):
                        return self.logger
            """
        }
    )
    assert not findings_for(repo.check(), "WC105")


def test_wc105_builtin_base_members_are_known(repo):
    repo.write(
        {
            "app/errors.py": """
                class AppError(Exception):
                    def describe(self):
                        return self.args, self.with_traceback, self.nope
            """
        }
    )
    (f,) = findings_for(repo.check(), "WC105")
    assert "self.nope" in f.message


def test_wc105_class_with_an_all_capital_name_is_followed(repo):
    repo.write(
        {
            "app/storage.py": """
                class DB:
                    def query(self):
                        return 1


                class Service:
                    def __init__(self):
                        self.db = DB()

                    def run(self):
                        return self.db.find()


                db = DB()
                db.query()
                db.qurey()
            """,
            "app/report.py": """
                from app import storage


                def rows():
                    db = storage.DB()
                    return db.query(), db.fetch()
            """,
        }
    )
    assert sorted(f.message.split(":")[0] for f in findings_for(repo.check(), "WC105")) == [
        "`db.fetch`",
        "`db.qurey`",
        "`self.db.find`",
    ]


def test_wc105_all_capital_call_that_is_not_a_project_class_is_silent(repo):
    repo.write(
        {
            "app/sizes.py": """
                import collections
                from decimal import MAX_EMAX

                MAX_SIZE = dict
                POINT = collections.namedtuple("POINT", "x y")


                def API():
                    return object()


                size = MAX_SIZE()
                size.anything()
                point = POINT(1, 2)
                point.anything()
                api = API()
                api.anything()
                emax = MAX_EMAX()
                emax.anything()
            """
        }
    )
    assert not findings_for(repo.check(), "WC105")


def test_wc105_unchanged_lines_are_not_judged(repo):
    repo.write({"app/users.py": BASE["app/users.py"] + "\n\nX = 1\n"})
    assert not findings_for(repo.check(), "WC105")


def test_syntax_error_names_the_running_python(tmp_path):
    repo = Repo(tmp_path).write({"app/__init__.py": ""}).commit()
    repo.write({"app/new.py": "x =\n"})
    (f,) = findings_for(repo.check(), "WC100")
    assert f.severity.value == "error" and f.line == 1
    assert f"Python {sys.version_info.major}.{sys.version_info.minor} cannot parse this file" in f.message


def test_wc101_ignores_gitignored_module(tmp_path):
    repo = Repo(tmp_path).write({".gitignore": "app/generated.py\n", "app/__init__.py": ""}).commit()
    repo.write(
        {
            "app/use.py": """
                import app.generated
                from app.generated import Schema
                import app.missing
                from app.missing import Missing
            """
        }
    )
    wc101 = findings_for(repo.check(), "WC101")
    assert [f.symbol for f in wc101] == ["app.missing", "app.missing"]


def test_syntax_error_already_present_at_base_is_information(tmp_path):
    repo = Repo(tmp_path).write({"app/__init__.py": "", "app/old.py": "print 'py2'\n"}).commit()
    repo.write({"app/old.py": "print 'py2'\nx = 1\n"})
    (f,) = findings_for(repo.check(), "WC100")
    assert f.severity.value == "info" and f.line == 1
    assert f"Python {sys.version_info.major}.{sys.version_info.minor}" in f.message


def test_mixin_enums_and_suppressed_attribute_errors_are_silent(tmp_path):
    repo = (
        Repo(tmp_path)
        .write(
            {
                "app/__init__.py": "from app import u\n",
                "app/e.py": "import enum\n\n\nclass C(str, enum.Enum):\n    A = 'a'\n\n\nclass M:\n    def send(self):\n        return 1\n",
                "app/u.py": "x = 1\n",
            }
        )
        .commit()
    )
    repo.write(
        {
            "app/u.py": """
                import contextlib

                from app.e import C, M


                def g(c: C, m: M):
                    with contextlib.suppress(AttributeError):
                        m.flush()
                    return c.upper(), m.nope()


                print(g(C.A, M()))
            """
        }
    )
    assert [f.message.split(":")[0] for f in findings_for(repo.check(), "WC105")] == ["`m.nope`"]


def test_python_files_that_are_test_data_are_not_judged(tmp_path):
    repo = Repo(tmp_path).write({"app/__init__.py": "", "app/a.py": "X = 1\n"}).commit()
    case = "import nothing_real_xyz\nfirst = second(self)\n"
    repo.write({"tests/data/cases/a.py": case, "tests/data/broken.py": "def (:\n"})
    assert not [f for f in repo.check().findings if f.severity.value == "error"]
    # A folder that is imported as a package holds code, and so does `data` outside the tests.
    repo.write({"tests/data/__init__.py": "", "tests/data/b.py": case, "app/data/c.py": case})
    assert {f.path for f in findings_for(repo.check(), "WC104")} == {"tests/data/b.py", "app/data/c.py"}
