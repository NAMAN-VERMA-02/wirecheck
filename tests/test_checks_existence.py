"""Existence rules WC101–WC105: positives and the near misses that must stay silent."""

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


def test_wc101_import_of_missing_module(repo):
    repo.write({"app/api.py": "import app.userz\n"})
    (f,) = findings_for(repo.check(), "WC101")
    assert "app.userz" in f.message and "users" in f.hint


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


# New tests for WC105 attribute error suppression
def test_wc105_silent_for_builtins_attribute_error(repo):
    """Qualified `except builtins.AttributeError` should suppress WC105."""
    repo.write(
        {
            "app/e.py": "class M:\n    def send(self):\n        return 1\n",
            "app/u.py": """
                import builtins

                from app.e import M

                def g(m: M):
                    try:
                        m.nope()
                    except builtins.AttributeError:
                        pass
            """
        }
    )
    assert not findings_for(repo.check(), "WC105")


def test_wc105_custom_module_attribute_error_does_not_suppress(repo):
    """A custom exception named AttributeError from another module must NOT suppress WC105."""
    repo.write(
        {
            "app/e.py": "class M:\n    def send(self):\n        return 1\n",
            "app/u.py": """
                import mymodule

                from app.e import M

                def g(m: M):
                    try:
                        m.nope()
                    except mymodule.AttributeError:
                        pass
            """
        }
    )
    (f,) = findings_for(repo.check(), "WC105")
    assert "`m.nope`" in f.message


def test_wc105_contextlib_suppress_builtins_attribute_error(repo):
    """contextlib.suppress(builtins.AttributeError) should suppress WC105."""
    repo.write(
        {
            "app/e.py": "class M:\n    def send(self):\n        return 1\n",
            "app/u.py": """
                import contextlib
                import builtins

                from app.e import M

                def g(m: M):
                    with contextlib.suppress(builtins.AttributeError):
                        m.nope()
            """
        }
    )
    assert not findings_for(repo.check(), "WC105")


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


def test_wc105_unchanged_lines_are_not_judged(repo):
    repo.write({"app/users.py": BASE["app/users.py"] + "\n\nX = 1\n"})
    assert not findings_for(repo.check(), "WC105")


def test_syntax_error_already_present_at_base_is_information(tmp_path):
    repo = Repo(tmp_path).write({"app/__init__.py": "", "app/old.py": "print 'py2'\n"}).commit()
    repo.write({"app/old.py": "print 'py2'\nx = 1\n"})
    (f,) = findings_for(repo.check(), "WC100")
    assert f.severity.value == "info" and f.line == 1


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
