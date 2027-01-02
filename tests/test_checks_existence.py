"""Existence rules WC101–WC105: positives and the near misses that must stay silent."""

import sys
from textwrap import dedent

import pytest

from helpers_repo import Repo, findings_for
from wirecheck.checks.existence import _REMOVED_STDLIB
from wirecheck.model import Severity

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
@pytest.mark.parametrize("table", ["project.scripts", "project.gui-scripts", "tool.poetry.scripts"])
@pytest.mark.parametrize("target, missing", [("app.user:get_user", "app.user"), ("app.users:get_uesr", "get_uesr")])
def test_wc101_new_script_entry_point(repo, table, target, missing):
    manifest = dedent(BASE["pyproject.toml"]).lstrip() + f'\n[{table}]\nshop = "{target}"\n'
    repo.write({"pyproject.toml": manifest})
    (f,) = findings_for(repo.check(), "WC101")
    assert f.path == "pyproject.toml"
    assert f.line == len(manifest.splitlines())
    assert missing in f.message
    assert "Did you mean" in f.hint


def test_wc101_django_settings_wrong_path(repo):
    repo.write(
        {
            "app/billing/__init__.py": "",
            "app/billing/apps.py": "class BillingConfig:\n    pass\n",
        }
    ).commit("billing")
    repo.write({"app/settings.py": 'INSTALLED_APPS = [\n    "app.bliling",\n]\n'})
    (f,) = findings_for(repo.check(), "WC101")
    assert f.path == "app/settings.py"
    assert f.line == 2
    assert "bliling" in f.message


@pytest.mark.parametrize(
    "code",
    [
        'INSTALLED_APPS = ["app.billing"]\n',
        'INSTALLED_APPS = ["app.billing.apps.BillingConfig"]\n',
        'INSTALLED_APPS = ["django.contrib.admin"]\n',
        'MIDDLEWARE = ["app.billing.apps.BillingConfig"]\n',
        'ROOT_URLCONF = "app.billing"\n',
        'WSGI_APPLICATION = "app.billing.apps.BillingConfig"\n',
        'ROOT_URLCONF = "third_party.urls"\n',
    ],
)
def test_wc101_django_settings_near_misses_stay_silent(repo, code):
    repo.write(
        {
            "app/billing/__init__.py": "",
            "app/billing/apps.py": "class BillingConfig:\n    pass\n",
        }
    ).commit("billing")
    repo.write({"app/settings.py": code})
    assert not findings_for(repo.check(), "WC101")


def test_wc101_django_settings_added_with_plus(repo):
    repo.write({"app/billing/__init__.py": ""}).commit("billing")
    repo.write({"app/dev.py": 'INSTALLED_APPS = []\nINSTALLED_APPS += ["app.bliling"]\n'})
    assert findings_for(repo.check(), "WC101")


def test_wc101_django_app_with_only_templates_and_a_local_name_stay_silent(repo):
    repo.write({"app/theme/templates/a.html": "x"}).commit("theme")
    local = 'def f():\n    MIDDLEWARE = ["app.nothing"]\n    return MIDDLEWARE\n'
    repo.write({"app/settings.py": 'INSTALLED_APPS = ["app.theme"]\n\n\n' + local})
    assert not findings_for(repo.check(), "WC101")


@pytest.mark.parametrize(
    "target",
    [
        "app.users:get_user",
        "requests:unknown",
        "app.dynamic:unknown",
        "app.star:unknown",
        "app.users:UserRepository.unknown",
        "app.users:get_uesr [extra]",
    ],
)
def test_wc101_script_entry_point_near_miss(repo, target):
    repo.write(
        {
            "app/dynamic.py": "def __getattr__(name): return None\n",
            "app/star.py": "from requests import *\n",
        }
    ).commit()
    repo.write({"pyproject.toml": dedent(BASE["pyproject.toml"]) + f'\n[project.scripts]\nshop = "{target}"\n'})
    assert not findings_for(repo.check(), "WC101")


def test_wc101_script_entry_point_unchanged(repo):
    manifest = dedent(BASE["pyproject.toml"]) + '\n[project.scripts]\nshop = "app.users:get_uesr"\n'
    repo.write({"pyproject.toml": manifest}).commit()
    repo.write({"pyproject.toml": manifest + "# unrelated edit\n"})
    assert not findings_for(repo.check(), "WC101")


def test_wc101_script_entry_point_change_with_duplicate_target(repo):
    manifest = dedent(BASE["pyproject.toml"]) + '\n[project.scripts]\nold = "app.users:get_uesr"\n'
    repo.write({"pyproject.toml": manifest}).commit()
    repo.write({"pyproject.toml": manifest + 'new = "app.users:get_uesr"\n'})
    (f,) = findings_for(repo.check(), "WC101")
    assert f.line == len((manifest + 'new = "app.users:get_uesr"\n').lstrip().splitlines())


def test_wc101_script_entry_point_ignores_other_tables(repo):
    repo.write({"pyproject.toml": dedent(BASE["pyproject.toml"]) + '\n[tool.other]\nshop = "app.users:get_uesr"\n'})
    assert not findings_for(repo.check(), "WC101")


def test_wc101_script_entry_point_invalid_manifest(repo):
    repo.write({"pyproject.toml": dedent(BASE["pyproject.toml"]) + "\n[project.scripts]\nshop = \n"})
    assert not findings_for(repo.check(), "WC101")


def test_wc101_script_entry_point_changed_target(repo):
    manifest = dedent(BASE["pyproject.toml"]) + '\n[project.scripts]\nshop = "app.users:get_user"\n'
    repo.write({"pyproject.toml": manifest}).commit()
    repo.write({"pyproject.toml": manifest.replace("get_user", "get_uesr")})
    assert findings_for(repo.check(), "WC101")


def test_wc101_script_entry_point_suppressed(repo):
    repo.write(
        {
            "pyproject.toml": dedent(BASE["pyproject.toml"])
            + '\n[project.scripts]\nshop = "app.users:get_uesr" # wirecheck: ignore[WC101]\n'
        }
    )
    assert not findings_for(repo.check(), "WC101")


def test_wc101_script_entry_point_staged(repo):
    manifest = dedent(BASE["pyproject.toml"]) + '\n[project.scripts]\nshop = "app.users:get_uesr"\n'
    repo.write({"pyproject.toml": manifest})
    repo.git("add", "pyproject.toml")
    repo.write({"pyproject.toml": BASE["pyproject.toml"]})
    assert findings_for(repo.check(staged=True), "WC101")
    assert not findings_for(repo.check(), "WC101")


@pytest.mark.parametrize("name", ["json", "logging", "random"])
def test_wc101_new_stdlib_module_at_repository_root(repo, name):
    repo.write({f"{name}.py": "VALUE = 1\n"})

    (f,) = findings_for(repo.check(), "WC101")
    assert f.path == f"{name}.py"
    assert f.severity.value == "warning"
    assert name in f.message


def test_wc101_new_stdlib_module_at_detected_src_root(repo):
    repo.write(
        {
            "src/app/__init__.py": "",
            "src/random.py": "VALUE = 1\n",
        }
    )

    (f,) = findings_for(repo.check(), "WC101")
    assert f.path == "src/random.py"
    assert "random" in f.message


def test_wc101_new_stdlib_package_at_source_root(repo):
    repo.write({"json/__init__.py": "VALUE = 1\n"})

    (f,) = findings_for(repo.check(), "WC101")
    assert f.path == "json/__init__.py"
    assert "json" in f.message


def test_wc101_silent_for_stdlib_named_module_inside_package(repo):
    repo.write({"app/json.py": "VALUE = 1\n"})
    assert not findings_for(repo.check(), "WC101")


@pytest.mark.parametrize("name", ["test", "this"])
def test_wc101_silent_for_intentionally_harmless_stdlib_names(repo, name):
    repo.write({f"{name}.py": "VALUE = 1\n"})
    assert not findings_for(repo.check(), "WC101")


def test_wc101_silent_when_stdlib_named_module_is_only_modified(repo):
    repo.write({"json.py": "VALUE = 1\n"}).commit("existing module")
    repo.write({"json.py": "VALUE = 2\n"})
    assert not findings_for(repo.check(), "WC101")


def test_wc101_url_for_unknown_flask_view(repo):
    repo.write(
        {
            "app/routes.py": """
                from flask import url_for

                @app.get("/cart")
                def cart():
                    return "cart"

                def link():
                    return url_for("crat")
            """
        }
    )

    (f,) = findings_for(repo.check(), "WC101")
    assert f.path == "app/routes.py"
    assert "crat" in f.message


def test_wc101_url_for_silent_for_valid_views_static_blueprints_and_dynamic_add_url_rule(repo):
    repo.write(
        {
            "app/routes.py": """
                from flask import url_for

                @app.get("/cart")
                def cart():
                    return "cart"

                @app.route("/checkout", endpoint="custom_ep")
                def checkout():
                    return "checkout"

                def links():
                    return (
                        url_for("cart"),
                        url_for("custom_ep"),
                        url_for("static"),
                        url_for("auth.login"),
                    )
            """
        }
    )
    assert not findings_for(repo.check(), "WC101")

    repo.write(
        {
            "app/dynamic.py": """
                from flask import url_for

                app.add_url_rule("/dyn", endpoint=dynamic_name)

                def broken():
                    return url_for("missing")
            """
        }
    )
    assert not findings_for(repo.check(), "WC101")


def test_wc101_url_for_silent_for_non_flask_and_dynamic_patterns_and_old_lines(repo):
    # Starlette/FastAPI request.url_for and local def url_for must stay silent
    repo.write(
        {
            "app/starlette_app.py": """
                def url_for(name):
                    return name

                def home(request):
                    return request.url_for("home"), url_for("missing")
            """
        }
    )
    assert not findings_for(repo.check(), "WC101")

    # Flask-RESTful add_resource / Rule + @app.endpoint / helper returning app.route stay silent
    for idx, snippet in enumerate(
        [
            "api.add_resource(Item, '/i')\n",
            "Rule('/i', endpoint='index')\n@app.endpoint('index')\ndef idx(): ...\n",
            "def route_helper(p):\n    return app.route(p)\n",
        ]
    ):
        repo.write(
            {f"app/ext_{idx}.py": f"from flask import url_for\n{snippet}def f():\n    return url_for('missing')\n"}
        )
        assert not findings_for(repo.check(), "WC101")

    # Old wrong url_for on an unchanged line stays silent when another line changes
    base = 'from flask import url_for\n\ndef old():\n    return url_for("crat")\n'
    repo.write({"app/legacy.py": base}).commit("legacy")
    repo.write({"app/legacy.py": base + "\ndef ok():\n    return 1\n"})
    assert not findings_for(repo.check(), "WC101")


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


@pytest.mark.parametrize(
    "code",
    [
        "from app._native import parse\nparse()\n",
        "from ._native import parse\nparse()\n",
        "from app import _native\n_native.parse()\n",
        "import app._native\napp._native.parse()\n",
        "import importlib\nimportlib.import_module('app._native')\n",
    ],
)
def test_wc101_silent_for_maturin_module(repo, code):
    repo.write({"pyproject.toml": dedent(BASE["pyproject.toml"]) + '\n[tool.maturin]\nmodule-name = "app._native"\n'})
    repo.commit("maturin")
    repo.write({"app/api.py": code})
    assert not {"WC101", "WC103"} & set(repo.rules())


def test_wc101_maturin_does_not_hide_missing_module_next_to_it(repo):
    repo.write({"pyproject.toml": dedent(BASE["pyproject.toml"]) + '\n[tool.maturin]\nmodule-name = "app._native"\n'})
    repo.commit("maturin")
    repo.write({"app/api.py": "from app._nativ import parse\nfrom app import missing\n"})
    findings = findings_for(repo.check(), "WC101")
    assert len(findings) == 2
    assert any("app._nativ" in f.message for f in findings)
    assert any("missing" in f.message for f in findings)


def test_wc101_maturin_reads_staged_manifest(repo):
    repo.write(
        {
            "pyproject.toml": dedent(BASE["pyproject.toml"]) + '\n[tool.maturin]\nmodule-name = "app._native"\n',
            "app/api.py": "from app import _native\n",
        }
    )
    repo.git("add", "-A")
    repo.write({"pyproject.toml": BASE["pyproject.toml"]})
    assert not findings_for(repo.check(staged=True), "WC101")
    assert findings_for(repo.check(), "WC101")


@pytest.mark.parametrize(
    "config",
    [
        '[tool.hatch.build.hooks.vcs]\nversion-file = "app/_version.py"\n',
        '[tool.hatch.build.hooks.vcs]\nversion-file = "src/app/_version.py"\n',
        '[tool.setuptools_scm]\nwrite_to = "app/_version.py"\n',
        '[tool.setuptools-scm]\nversion_file = "app/_version.py"\n',
        '[tool.pdm.version]\nwrite_to = "app/_version.py"\n',
    ],
)
@pytest.mark.parametrize(
    "code",
    [
        "from app._version import version\n",
        "from app import _version\n",
        "import app._version\n",
    ],
)
def test_wc101_silent_for_generated_version_file(repo, config, code):
    repo.write({"pyproject.toml": dedent(BASE["pyproject.toml"]) + "\n" + config})
    repo.commit("version-file")
    repo.write({"app/api.py": code})
    assert not findings_for(repo.check(), "WC101")


def test_wc101_generated_version_file_does_not_hide_other_missing_modules(repo):
    repo.write(
        {
            "pyproject.toml": dedent(BASE["pyproject.toml"])
            + '\n[tool.hatch.build.hooks.vcs]\nversion-file = "app/_version.py"\n'
        }
    )
    repo.commit("version-file")
    repo.write({"app/api.py": "from app._version import version\nfrom app.missing import x\n"})
    (f,) = findings_for(repo.check(), "WC101")
    assert "app.missing" in f.message


@pytest.mark.parametrize(
    "config",
    [
        '[tool.hatch.build.hooks.vcs]\nversion-file = "../outside/_version.py"\n',
        '[tool.hatch.build.hooks.vcs]\nversion-file = "app/_version.txt"\n',
        '[tool.pdm.version]\npath = "app/_version.py"\n',
    ],
)
def test_wc101_generated_version_file_ignores_unsafe_or_non_generated_paths(repo, config):
    repo.write({"pyproject.toml": dedent(BASE["pyproject.toml"]) + "\n" + config})
    repo.commit("bad-version-file")
    repo.write({"app/api.py": "from app._version import version\n"})
    (f,) = findings_for(repo.check(), "WC101")
    assert "app._version" in f.message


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


PATCHED = {
    "app/__init__.py": "from .Net import Net\nfrom . import store\n",
    "app/Net.py": "class Net:\n    def make(self): ...\n",
    "app/store.py": """
        import json
        import os

        from app import users
        from app.users import UserRepository as Repo


        class Base:
            def ping(self): ...


        class Client(Base):
            timeout = 3

            def __init__(self):
                self.session = None

            def get(self): ...


        class Encoder(json.JSONEncoder): ...


        class Proxy:
            def __getattr__(self, name): ...


        client = Client()


        def save(user): ...
    """,
    "app/star.py": "from app.users import *\n",
    "app/lazy.py": "def __getattr__(name): ...\n",
    "app/state.py": "def setup():\n    global ready\n    ready = True\n",
    "app/setup.py": "from app import state\n\nstate.extra = 1\n",
    "space/part/mod.py": "def go(): ...\n",
}


def patch_findings(repo, body):
    """WC101 findings for a new test file; `PATCHED` is committed before it."""
    repo.write(PATCHED).commit("modules")
    repo.write({"tests/test_store.py": body})
    return findings_for(repo.check(), "WC101")


@pytest.mark.parametrize(
    ("target", "message", "hint"),
    [
        ("app.store.svae", "`svae` is not defined in `app.store` (app/store.py)", "`save`"),
        ("app.stroe.save", "`app.stroe` is not a module in this project", "`store`"),
        ("app.gone", "`gone` is not defined in `app` (app/__init__.py)", "Check `app/__init__.py`"),
        ("app.gone.save", "`app.gone` is not a module in this project", "wirecheck map"),
        ("app.store.Clinet.get", "`Clinet` is not defined in `app.store`", "`Client`"),
        ("app.store.Client.gte", "`Client` (app/store.py:12) has no member `gte`", "`get`"),
        ("app.store.Client.pnig", "`Client` (app/store.py:12) has no member `pnig`", "`ping`"),
        ("app.store.Client.open", "`Client` (app/store.py:12) has no member `open`", "Check `app/store.py`"),
        ("app.store.users.get_usr", "`get_usr` is not defined in `app.users`", "`get_user`"),
        ("app.store.Repo.svae", "`UserRepository` (app/users.py:1) has no member `svae`", "`save`"),
        ("space.part.mdo.go", "`space.part.mdo` is not a module in this project", "`mod`"),
        ("space.part.mdo", "`mdo` does not exist in `space.part`", "`mod`"),
        ("space.part.mod.og", "`og` is not defined in `space.part.mod`", "Check `space/part/mod.py`"),
    ],
)
def test_wc101_mock_patch_target_that_does_not_exist(repo, target, message, hint):
    (f,) = patch_findings(repo, f'from unittest import mock\n\nwith mock.patch("{target}"):\n    pass\n')
    assert message in f.message
    assert hint in f.hint
    assert f.line == 3


@pytest.mark.parametrize(
    "target",
    [
        "app.store.save",
        "app.store.client",
        "app.store",
        "app.store.json",  # an imported name is an attribute too
        "app.store.os.path.exits",  # what a library has is not ours to judge
        "app.store.users.get_user",
        "app.store.Client.get",
        "app.store.Client.ping",  # inherited
        "app.store.Client.timeout",
        "app.store.Client.__init__",
        "app.store.Client.get.cache",
        "app.store.Encoder.anything",  # the base class is not ours
        "app.store.Proxy.anything",
        "app.store.client.anything",  # a variable
        "app.store.save.anything",
        "app.store.open",  # mock creates the names of builtins in a module
        "app.store.__name__",
        "app.star.anything",
        "app.lazy.anything",
        "app.state.ready",
        "app.state.extra",  # set from another module
        "app.Net.make",  # the class or the module: depends on the Python version
        "space.part.mod.go",
        "json.lodas",
        "requests.gte",
        "unknown_library.name",
        "app",
        "app.",
    ],
)
def test_wc101_silent_for_mock_patch_target_that_exists_or_may(repo, target):
    assert not patch_findings(repo, f'from unittest import mock\n\nwith mock.patch("{target}"):\n    pass\n')


@pytest.mark.parametrize(
    "body",
    [
        'from unittest.mock import patch\n\n@patch("app.store.svae")\ndef test_a(m): ...\n',
        'from unittest.mock import patch as p\n\np("app.store.svae").start()\n',
        'import unittest.mock\n\nunittest.mock.patch("app.store.svae", new=1).start()\n',
        'import unittest.mock as um\n\num.patch(target="app.store.svae").start()\n',
        'import mock\n\nmock.patch("app.store.svae", create=False).start()\n',
        'def test_a(mocker):\n    x = 1\n    mocker.patch("app.store.svae")\n',
        'from unittest.mock import patch\nwith patch("app.store.save"), \\\n        patch("app.store.svae"): ...\n',
        'from unittest.mock import patch\npatch(\n    "app.store.svae",\n)\n',
    ],
)
def test_wc101_every_way_to_call_mock_patch(repo, body):
    (f,) = patch_findings(repo, body)
    assert "`svae` is not defined in `app.store`" in f.message
    assert f.line == 3


@pytest.mark.parametrize(
    "body",
    [
        'def test_a(monkeypatch):\n    monkeypatch.setattr("app.store.svae", fake)\n',
        'def test_a(monkeypatch):\n    monkeypatch.setattr("app.store.svae", fake, raising=True)\n',
        'def test_a(monkeypatch):\n    monkeypatch.setattr(target="app.store.svae", value=fake)\n',
        'def test_a(monkeypatch):\n    monkeypatch.setattr(\n        "app.store.svae", fake\n    )\n',
    ],
)
def test_wc101_monkeypatch_setattr_string_target_that_does_not_exist(repo, body):
    (f,) = patch_findings(repo, body)
    assert "`svae` is not defined in `app.store`" in f.message
    assert "`save`" in f.hint


@pytest.mark.parametrize(
    "body",
    [
        # Near misses that stay silent: the name exists, or missing is allowed.
        'def test_a(monkeypatch):\n    monkeypatch.setattr("app.store.save", fake)\n',
        'def test_a(monkeypatch):\n    monkeypatch.setattr("app.store.svae", fake, raising=False)\n',
        'def test_a(monkeypatch):\n    monkeypatch.setattr("app.store.svae", fake, raising=flag)\n',
        "def test_a(monkeypatch):\n    monkeypatch.setattr(name, fake)\n",
        'def test_a(monkeypatch):\n    monkeypatch.setattr(f"app.store.{name}", fake)\n',
        'def test_a(monkeypatch):\n    monkeypatch.setattr("svae", fake)\n',
    ],
)
def test_wc101_silent_for_monkeypatch_setattr_string_target_that_may_miss(repo, body):
    assert not patch_findings(repo, body)


@pytest.mark.parametrize(
    "body",
    [
        'with patch("app.store.svae", create=True): ...',
        'with patch("app.store.svae", 1, None, True): ...',
        'with patch("app.store.svae", create=flag): ...',
        'with patch("app.store.svae", **options): ...',
        "with patch(*options): ...",
        'with patch(f"app.store.{name}"): ...',
        "with patch(name): ...",
        'with patch.dict("app.store.svae"): ...',
        'client.patch("app.store.svae")',
        'def f(patch):\n    patch("app.store.svae")',
        'try:\n    patch("app.store.svae").start()\nexcept AttributeError:\n    pass',
        'with pytest.raises(AttributeError):\n    patch("app.store.svae").start()',
        'with pytest.raises(AttributeError), patch("app.store.svae"): ...',
        'with suppress(ImportError):\n    patch("app.stroe.save").start()',
        'patch("app.store.svae").start()  # wirecheck: ignore[WC101]',
    ],
)
def test_wc101_silent_for_mock_patch_that_may_miss_or_is_something_else(repo, body):
    assert not patch_findings(repo, f"from unittest.mock import patch\n\n{body}\n")


def test_wc101_silent_for_a_function_named_patch(repo):
    assert not patch_findings(repo, 'from app.http import patch  # wirecheck: ignore\n\npatch("app.store.svae")\n')


def test_wc101_mock_patch_only_on_new_lines_and_from_the_cache(repo):
    old = 'from unittest.mock import patch\n\npatch("app.store.svae").start()\n'
    repo.write({**PATCHED, "tests/test_store.py": old}).commit("old")
    repo.write({"tests/test_store.py": old + 'patch("app.store.laod").start()\n'})
    for _ in range(2):  # the second run reads the parse cache
        (f,) = findings_for(repo.check(use_cache=True), "WC101")
        assert f.line == 4 and "`laod`" in f.message


def test_wc101_mock_patch_in_a_package_that_exists_twice(repo):
    """Monorepos: another package of the same name may have the name."""
    copy = {
        "other/app/__init__.py": "",
        "other/app/store.py": "class Client:\n    def fetch(self): ...\ndef load(): ...\n",
    }
    repo.write(copy)
    body = (
        'from unittest.mock import patch\n\npatch("app.store.load").start()\npatch("app.store.Client.fetch").start()\n'
    )
    assert not patch_findings(repo, body)


# WC102 ------------------------------------------------------------------------------
def _stdlib_name_project(tmp_path, requires=">=3.9", files=None):
    manifest = f'[project]\nname = "app"\nrequires-python = "{requires}"\n'
    return Repo(tmp_path).write({"pyproject.toml": manifest, "app/__init__.py": "", **(files or {})}).commit()


@pytest.mark.parametrize(
    "module, name, version",
    [
        ("itertools", "batched", "3.12"),
        ("itertools", "pairwise", "3.10"),
        ("typing", "Self", "3.11"),
        ("typing", "override", "3.12"),
        ("typing", "TypeGuard", "3.10"),
        ("typing", "ParamSpec", "3.10"),
        ("enum", "StrEnum", "3.11"),
    ],
)
def test_wc102_stdlib_name_too_new(tmp_path, module, name, version):
    repo = _stdlib_name_project(tmp_path).write({"app/api.py": f"from {module} import {name} as value\n"})
    (f,) = findings_for(repo.check(), "WC102")
    assert f.symbol == f"{module}.{name}" and f.line == 1
    assert f.severity.value == "error"
    assert version in f.message and f">={version}" in f.hint
    assert "Python 3.9" in f.message


@pytest.mark.parametrize("requires", [">=3.12", "~=3.12", "", "<4"])
def test_wc102_stdlib_name_allowed(tmp_path, requires):
    repo = _stdlib_name_project(tmp_path, requires).write({"app/api.py": "from itertools import batched\n"})
    assert not findings_for(repo.check(), "WC102")


@pytest.mark.parametrize(
    "code",
    [
        "try:\n    from itertools import batched\nexcept ImportError:\n    batched = None\n",
        "import sys\nif sys.version_info >= (3, 12):\n    from itertools import batched\n",
        "from typing import TYPE_CHECKING\nif TYPE_CHECKING:\n    from typing import Self\n",
        "from itertools import chain\n",
        "import itertools\n",
    ],
)
def test_wc102_stdlib_name_guarded_or_old(tmp_path, code):
    repo = _stdlib_name_project(tmp_path).write({"app/api.py": code})
    assert not findings_for(repo.check(), "WC102")


def test_wc102_stdlib_name_multiple_imports(tmp_path):
    repo = _stdlib_name_project(tmp_path).write(
        {"app/api.py": "import typing\nfrom typing import Any, Self, override\nfrom typing import Self as S\n"}
    )
    found = findings_for(repo.check(), "WC102")
    assert [(f.symbol, f.line) for f in found] == [("typing.Self", 2), ("typing.override", 2)]


def test_wc102_stdlib_name_unrelated_guard(tmp_path):
    repo = _stdlib_name_project(tmp_path).write(
        {
            "app/api.py": "try:\n    from typing import Self\nexcept ImportError:\n    Self = None\nfrom typing import override\n"
        }
    )
    (f,) = findings_for(repo.check(), "WC102")
    assert f.symbol == "typing.override" and f.line == 5


def test_wc102_stdlib_name_existing_module_not_same_name(tmp_path):
    repo = _stdlib_name_project(tmp_path, files={"app/old.py": "from itertools import chain\n"})
    repo.write({"app/api.py": "from itertools import batched\n"})
    (f,) = findings_for(repo.check(), "WC102")
    assert f.symbol == "itertools.batched"


def test_wc102_stdlib_name_preexisting_incompatibility_is_silent(tmp_path):
    repo = _stdlib_name_project(tmp_path, files={"app/old.py": "from itertools import batched\n"})
    repo.write({"app/api.py": "from itertools import batched\n"})
    assert not findings_for(repo.check(), "WC102")


def test_wc102_stdlib_name_local_module_is_silent(tmp_path):
    repo = _stdlib_name_project(tmp_path, files={"typing.py": "Self = object()\n"})
    repo.write({"app/api.py": "from typing import Self\n"})
    assert not findings_for(repo.check(), "WC102")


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
    "code",
    [
        'import importlib.util\nif importlib.util.find_spec("fake_opt_pkg"):\n    import fake_opt_pkg\n',
        'import importlib.util\nif importlib.util.find_spec("fake_opt_pkg") is not None:\n    import fake_opt_pkg\n',
        'import importlib.util\nif None is not importlib.util.find_spec("fake_opt_pkg"):\n    from fake_opt_pkg import run\n',
        'from importlib.util import find_spec\nif find_spec("fake_opt_pkg") != None:\n    import fake_opt_pkg\n',
        'import importlib.util\nif bool(importlib.util.find_spec("fake_opt_pkg")):\n    import fake_opt_pkg\n',
        'import importlib.util\nif importlib.util.find_spec("fake_opt_pkg.sub"):\n    from fake_opt_pkg.sub import fn\n',
        'import importlib.util\nif importlib.util.find_spec("fake_opt_a") and importlib.util.find_spec("fake_opt_b"):\n    import fake_opt_a\n    import fake_opt_b\n',
        'from importlib.util import find_spec\nif find_spec(name="fake_opt_pkg"):\n    import fake_opt_pkg\n',
    ],
)
def test_wc102_silent_behind_find_spec(repo, code):
    repo.write({"app/api.py": code})
    assert not findings_for(repo.check(), "WC102")


@pytest.mark.parametrize(
    "code",
    [
        'import importlib.util\nif importlib.util.find_spec("other_pkg"):\n    import fake_opt_pkg\n',
        'import importlib.util\nif not importlib.util.find_spec("fake_opt_pkg"):\n    import fake_opt_pkg\n',
        'import importlib.util\nif importlib.util.find_spec("fake_opt_pkg") is None:\n    import fake_opt_pkg\n',
        'import importlib.util\nif importlib.util.find_spec("fake_opt_pkg") or True:\n    import fake_opt_pkg\n',
        'import importlib.util\nif importlib.util.find_spec("fake_opt_pkg"):\n    pass\nelse:\n    import fake_opt_pkg\n',
        'import importlib.util\nif importlib.util.find_spec("fake_opt_pkg"):\n    pass\nimport fake_opt_pkg\n',
    ],
)
def test_wc102_reports_find_spec_near_misses(repo, code):
    repo.write({"app/api.py": code})
    (f,) = findings_for(repo.check(), "WC102")
    assert f.symbol == "fake_opt_pkg"


@pytest.mark.parametrize(
    "code",
    [
        "import sys\nif sys.version_info >= (3, 14):\n    import annotationlib_fake\nelse:\n    annotationlib_fake = None\n",
        'import sys\nif sys.platform == "win32":\n    import win_only_fake\n',
        'import os\nif os.name == "nt":\n    import nt_only_fake\n',
        "import sys\nif sys.version_info < (3, 14):\n    raise ImportError\nimport py314_only_fake\n",
    ],
)
def test_wc102_silent_for_version_and_platform_guards(repo, code):
    repo.write({"app/api.py": code})
    assert not findings_for(repo.check(), "WC102")


@pytest.mark.parametrize(
    ("code", "expected"),
    [
        (
            "import sys\nif sys.version_info >= (3, 14):\n    import annotationlib_fake\n"
            "else:\n    annotationlib_fake = None\nimport always_missing_fake\n",
            "always_missing_fake",
        ),
        (
            "import sys\nif sys.version_info >= (3, 14):\n    import no_fallback_fake\n",
            "no_fallback_fake",
        ),
        (
            'class Obj:\n    name = "nt"\nobj = Obj()\nif obj.name == "nt":\n    import not_platform_fake\n',
            "not_platform_fake",
        ),
    ],
)
def test_wc102_reports_import_outside_version_guard_or_unrelated_name(repo, code, expected):
    repo.write({"app/api.py": code})
    (f,) = findings_for(repo.check(), "WC102")
    assert f.symbol == expected


@pytest.mark.parametrize(
    "module, version, hint",
    [
        ("imp", "3.12", "importlib"),
        ("asyncore", "3.12", "asyncio"),
        ("distutils", "3.12", "setuptools"),
        ("telnetlib", "3.13", "no replacement"),
        ("binhex", "3.11", "no replacement"),
    ],
)
def test_wc102_module_removed_from_the_standard_library(repo, module, version, hint):
    repo.write({"app/api.py": f"import {module}\n"})
    found = findings_for(repo.check(), "WC102")
    if module in sys.stdlib_module_names:  # this Python still has it
        assert not found
        return
    (f,) = found
    assert f.severity == "error" and hint in f.hint
    assert f.message == f"`{module}` was removed from the standard library in Python {version}"


@pytest.mark.parametrize(
    "source,symbol,version,replacement",
    [
        ("from collections import Mapping", "collections.Mapping", "3.10", "collections.abc.Mapping"),
        (
            "import collections as c\nx = c.MutableSequence",
            "collections.MutableSequence",
            "3.10",
            "collections.abc.MutableSequence",
        ),
        ("import inspect\ninspect.getargspec(run)", "inspect.getargspec", "3.11", "inspect.getfullargspec"),
        ("from asyncio import coroutine as coro", "asyncio.coroutine", "3.11", "async def"),
    ],
)
def test_wc102_removed_name(repo, source, symbol, version, replacement):
    repo.write({"app/api.py": source + "\n"})
    (problem,) = findings_for(repo.check(), "WC102")
    assert symbol in problem.message and version in problem.message
    assert replacement in problem.hint
    assert problem.line == len(source.splitlines())


@pytest.mark.parametrize(
    "source",
    [
        "from collections.abc import Mapping",
        "from collections import Counter",
        "import inspect\ninspect.getfullargspec(run)",
        "import asyncio\nasyncio.coroutines",
        "import inspect as i\ndef f():\n    from unittest.mock import sentinel as i\n    return i.getargspec",
        "import collections\ncollections.abc.Mapping",
        "try:\n    import inspect\n    inspect.getargspec(run)\nexcept ImportError:\n    pass",
        "try:\n    from collections import Mapping\nexcept ImportError:\n    from collections.abc import Mapping",
        "import inspect\ntry:\n    inspect.getargspec(run)\nexcept ImportError:\n    pass",
        "import inspect\ndef f(inspect):\n    return inspect.getargspec(run)",
        "import sys, inspect\nif sys.version_info < (3, 11):\n    inspect.getargspec(run)",
    ],
)
def test_wc102_removed_name_near_miss(repo, source):
    repo.write({"app/api.py": source + "\n"})
    assert not findings_for(repo.check(), "WC102")


def test_wc102_table_of_removed_modules_fits_this_python():
    for module, (version, _) in _REMOVED_STDLIB.items():
        gone = sys.version_info[:2] >= tuple(int(n) for n in version.split("."))
        assert gone == (module not in sys.stdlib_module_names), module


def test_wc102_removed_module_with_a_fallback(repo):
    repo.write({"app/api.py": "try:\n    import cgi\nexcept ImportError:\n    cgi = None\n"})
    assert not findings_for(repo.check(), "WC102")


@pytest.mark.parametrize(
    ("filename", "package"),
    [
        ("noxfile.py", "nox"),
        ("tasks.py", "invoke"),
        ("fabfile.py", "fabric"),
        ("SConstruct", "SCons"),
        ("conanfile.py", "conans"),
        ("conanfile.py", "conan"),
    ],
)
def test_wc102_silent_for_tool_file_imports(repo, filename, package):
    repo.write({filename: f"import {package}\n"})
    assert not findings_for(repo.check(), "WC102")


@pytest.mark.parametrize(
    "package",
    ["nox", "invoke", "fabric", "SCons", "conans", "conan"],
)
def test_wc102_tool_imports_checked_in_other_files(repo, package):
    repo.write({"app/api.py": f"import {package}\n"})
    (f,) = findings_for(repo.check(), "WC102")
    assert package in f.message


def test_wc102_tool_file_does_not_hide_unknown_packages(repo):
    repo.write({"noxfile.py": "import fastjsonxyz_not_real\n"})
    (f,) = findings_for(repo.check(), "WC102")
    assert "fastjsonxyz_not_real" in f.message


def test_wc102_existing_tool_import_does_not_hide_new_import(repo):
    repo.write({"noxfile.py": "import nox\n"}).commit()
    repo.write({"app/api.py": "import nox\n"})

    (f,) = findings_for(repo.check(), "WC102")
    assert f.path == "app/api.py"
    assert "nox" in f.message


def test_wc102_tool_file_does_not_allow_other_tool_packages(repo):
    repo.write({"noxfile.py": "import fabric\n"})

    (f,) = findings_for(repo.check(), "WC102")
    assert "fabric" in f.message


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


_NET = "class Net:\n    @classmethod\n    def make(cls):\n        return cls()\n"


@pytest.mark.parametrize(
    "init",
    [
        "from .Net import Net\n",
        "from app.Net import Net\n",
        "from .Net import *\n",
        "from .Net import Net as _Net\n\nNet = _Net\n",
        "def Net():\n    pass\n",
    ],
)
def test_wc103_silent_when_a_package_hands_out_a_class_named_like_its_file(repo, init):
    repo.write({"app/__init__.py": init, "app/Net.py": _NET}).commit()
    repo.write({"app/api.py": "from app import Net\n\nprint(Net.make())\n"})
    assert not findings_for(repo.check(), "WC103")


@pytest.mark.parametrize("init", ["", "from . import Net\n", "import app.Net\n", "from .other import *\n"])
def test_wc103_still_reads_the_file_when_the_package_does_not_replace_it(repo, init):
    repo.write({"app/__init__.py": init, "app/Net.py": _NET, "app/other.py": "y = 1\n"}).commit()
    repo.write({"app/api.py": "from app import Net\n\nprint(Net.make())\n"})
    (f,) = findings_for(repo.check(), "WC103")
    assert "`Net.make`" in f.message


@pytest.mark.parametrize(
    "use",
    [
        "if hasattr(users, 'extra'):\n    print(users.extra)",
        "try:\n    print(users.extra)\nexcept AttributeError:\n    pass",
        "with contextlib.suppress(AttributeError):\n    print(users.extra)",
        "with pytest.raises(AttributeError):\n    print(users.extra)",
    ],
)
def test_wc103_silent_when_the_attribute_may_be_missing_on_purpose(repo, use):
    repo.write({"app/api.py": f"import contextlib\n\nimport pytest\n\nfrom app import users\n\n{use}\n"})
    assert not findings_for(repo.check(), "WC103")
    repo.write({"app/api.py": f"import contextlib\n\nimport pytest\n\nfrom app import users\n\n{use}\nusers.nope()\n"})
    (f,) = findings_for(repo.check(), "WC103")
    assert "`users.nope`" in f.message


def test_wc103_silent_for_a_file_next_to_the_script(repo):
    repo.write({"helper.py": "def other():\n    pass\n", "my-tools/helper.py": "def nice():\n    pass\n"}).commit()
    repo.write({"my-tools/run.py": "import helper\n\nhelper.nice()\nhelper.nope()\n"})
    (f,) = findings_for(repo.check(), "WC103")
    assert "`helper.nope`" in f.message


_STORE = {"app/store.py": "def save(x):\n    return x\n"}


@pytest.mark.parametrize(
    ("use", "wrong"),
    [
        ("import app.store\n\napp.store.svae(1)\n", "app.store.svae"),
        ("import app.store\n\nprint(app.store.svae)\n", "app.store.svae"),
        ("import app.store as s\n\ns.svae(1)\n", "s.svae"),
        ("import app\n\napp.store.svae(1)\n", "app.store.svae"),
        ("def run():\n    import app.store\n\n    app.store.svae(1)\n", "app.store.svae"),
        ("import app.store\nimport app.users\n\napp.users.get_user(1)\napp.store.svae(1)\n", "app.store.svae"),
        ("import app.store\n\napp.store.save(1).upper()\napp.store.svae.x.y\n", "app.store.svae"),
    ],
)
def test_wc103_wrong_name_after_a_dotted_import(repo, use, wrong):
    repo.write(_STORE).commit()
    repo.write({"app/api.py": use})
    (f,) = findings_for(repo.check(), "WC103")
    assert f.message == f"`{wrong}`: module `app.store` has no `svae`"
    assert "`save`" in f.hint and f.symbol == "app.store.svae"


def test_wc103_dotted_import_reads_the_longest_module(repo):
    repo.write({"app/db/__init__.py": "", "app/db/store.py": "def save(x):\n    return x\n"}).commit()
    use = "import app.db.store\n\napp.db.store.save(1)\napp.db.store.svae(1)\napp.db.stroe.save(1)\n"
    repo.write({"app/api.py": use})
    found = findings_for(repo.check(), "WC103")
    assert [(f.line, f.message) for f in found] == [
        (4, "`app.db.store.svae`: module `app.db.store` has no `svae`"),
        (5, "`app.db.stroe`: module `app.db` has no `stroe`"),
    ]


def test_wc103_dotted_import_from_a_folder_without_init(repo):
    repo.write({"tools/store.py": "def save(x):\n    return x\n"}).commit()
    repo.write({"app/api.py": "import tools.store\n\ntools.store.save(1)\ntools.store.svae(1)\n"})
    (f,) = findings_for(repo.check(), "WC103")
    assert f.line == 4 and "`tools.store.svae`" in f.message


@pytest.mark.parametrize(
    "init",
    [
        "from .store import Store as store\n",
        "from app.store import store\n",
        "store = make_store()\n",
        "def store():\n    pass\n",
        "from .store import *\n",
        "def __getattr__(name):\n    return load(name)\n",
    ],
)
def test_wc103_dotted_import_is_silent_when_the_package_has_its_own_name(repo, init):
    store = "class Store:\n    pass\n\n\nstore = Store()\n"
    repo.write({"app/__init__.py": init, "app/store.py": store}).commit()
    repo.write({"app/api.py": "import app.store\n\napp.store.svae(1)\n"})
    assert not findings_for(repo.check(), "WC103")


@pytest.mark.parametrize(
    "use",
    [
        "app.store.save(1)",
        "app.store.save.cache.clear()",
        "app.store.__name__",
        "app = make_app()\napp.store.svae(1)",
        "def run(app):\n    app.store.svae(1)",
        "class A:\n    def run(self):\n        self.app.store.svae(1)",
        "app.store = fake\napp.store.svae(1)",
        "app.store.svae = fake\napp.store.svae(1)",
        "if hasattr(app.store, 'svae'):\n    app.store.svae(1)",
        "try:\n    app.store.svae(1)\nexcept AttributeError:\n    pass",
        "app.store.svae(1)  # wirecheck: ignore[WC103]",
    ],
)
def test_wc103_dotted_import_is_silent_when_the_use_is_fine(repo, use):
    repo.write(_STORE).commit()
    repo.write({"app/api.py": f"import app.store\n\n{use}\n"})
    assert not findings_for(repo.check(), "WC103")


@pytest.mark.parametrize("store", ["from lib import *\n", "def __getattr__(name):\n    return name\n"])
def test_wc103_dotted_import_is_silent_for_a_module_with_unknown_names(repo, store):
    repo.write({"app/store.py": store}).commit()
    repo.write({"app/api.py": "import app.store\n\napp.store.svae(1)\n"})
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


@pytest.mark.parametrize("handler", ["NameError", "(NameError, AttributeError)", "builtins.NameError"])
def test_wc104_silent_for_a_name_guarded_by_name_error(repo, handler):
    source = f"import builtins\n\n\ndef probe():\n    try:\n        return get_ipython()\n    except {handler}:\n        return misspeled\n"
    repo.write({"app/api.py": source})
    for _ in range(2):  # the second run reads the parse cache
        (f,) = findings_for(repo.check(), "WC104")
        assert "`misspeled`" in f.message


@pytest.mark.parametrize("handler", ["Exception", "mymodule.NameError"])
def test_wc104_other_handlers_do_not_guard_a_name(repo, handler):
    source = f"import mymodule\n\ntry:\n    x = misspeled\nexcept {handler}:\n    x = None\n"
    repo.write({"app/api.py": source})
    (f,) = findings_for(repo.check(), "WC104")
    assert "`misspeled`" in f.message


def test_wc104_read_before_the_line_that_sets_the_local(repo):
    repo.write({"app/api.py": "def total():\n    print(price)\n    price = 3\n    return price\n"})
    (f,) = findings_for(repo.check(), "WC104")
    assert "`price` is read here, before the line that gives it a value" in f.message
    assert "line 3" in f.hint


def test_wc104_walrus_in_a_condition_binds_before_the_line_above_it(repo):
    repo.write(
        {
            "app/x.py": "import re\n\n\ndef f(s):\n    return (\n        m.group(1)\n"
            "        if (m := re.match('a', s))\n        else None\n    )\n"
        }
    )
    assert not findings_for(repo.check(), "WC104")


def test_wc104_read_before_a_conditional_assignment(repo):
    repo.write(
        {
            "app/api.py": """
                def total(flag):
                    print(price)
                    if flag:
                        price = 3
                    return price
            """
        }
    )
    (f,) = findings_for(repo.check(), "WC104")
    assert "`price` is read here" in f.message
    assert "line 4" in f.hint


def test_wc104_one_finding_for_a_name_read_twice_before_its_local(repo):
    repo.write(
        {"app/api.py": "def total():\n    first = price\n    second = price\n    price = 3\n    return first, second\n"}
    )
    (f,) = findings_for(repo.check(), "WC104")
    assert "`price` is read here" in f.message


@pytest.mark.parametrize(
    "source",
    [
        "def total():\n    price = 3\n    return price\n",
        "def total(items):\n    for item in items:\n        print(price)\n        price = item\n",
        "def total():\n    try:\n        print(price)\n        price = 3\n    except OSError:\n        pass\n",
        "def total():\n    def show():\n        return price\n    price = 3\n    return show\n",
        "def total(price):\n    print(price)\n    price = 3\n    return price\n",
        "PRICE = 0\n\n\ndef total():\n    print(PRICE)\n    global PRICE\n    PRICE = 3\n",
        "print(price)\nprice = 3\n",
        "def total():\n    try:\n        return price\n    except NameError:\n        price = 3\n    return price\n",
        "def outer():\n    price = 1\n\n    def inner():\n        return price\n    return inner\n",
        "def total(items):\n    return [price for price in items]\n",
    ],
    ids=[
        "assigned first",
        "assigned in a loop",
        "read inside a try",
        "read in a nested function",
        "parameter",
        "global name",
        "module level",
        "guarded by except NameError",
        "local of the enclosing function",
        "comprehension variable",
    ],
)
def test_wc104_silent_when_a_local_binding_may_already_hold_the_name(repo, source):
    repo.write({"app/api.py": source})
    assert not findings_for(repo.check(), "WC104")


def test_wc105_method_a_list_does_not_have(repo):
    repo.write({"app/api.py": "def add():\n    items = []\n    items.push(1)\n"})
    (f,) = findings_for(repo.check(), "WC105")
    assert "`items.push`: `list` has no `push`" in f.message
    assert "`append`" in f.hint


def test_wc105_method_a_string_does_not_have(repo):
    repo.write({"app/api.py": 'def clean():\n    text = " a "\n    text.trim()\n'})
    (f,) = findings_for(repo.check(), "WC105")
    assert "`text.trim`: `str` has no `trim`" in f.message
    assert "`strip`" in f.hint


def test_wc105_method_a_dict_does_not_have(repo):
    repo.write({"app/api.py": 'def load():\n    row = {}\n    row.has_key("a")\n'})
    (f,) = findings_for(repo.check(), "WC105")
    assert "`row.has_key`: `dict` has no `has_key`" in f.message
    assert "`key in d`" in f.hint


def test_wc105_on_a_literal_and_an_annotated_parameter(repo):
    repo.write(
        {
            "app/api.py": """
                def clean():
                    " a ".trim()


                def show(count: int):
                    return count.toString()
            """
        }
    )
    found = findings_for(repo.check(), "WC105")
    assert {f.message for f in found} == {
        "`' a '.trim`: `str` has no `trim`",
        "`count.toString`: `int` has no `toString`",
    }


@pytest.mark.parametrize(
    "source",
    [
        "def add():\n    items = []\n    items.append(1)\n",
        "def add():\n    items = []\n    items = [1]\n    items.push(1)\n",
        "def add(make):\n    items = make()\n    items.push(1)\n",
        "def add(items: Unknown):\n    items.push(1)\n",
        "def add():\n    items = []\n    try:\n        items.push(1)\n    except AttributeError:\n        pass\n",
        'def add():\n    items = []\n    if hasattr(items, "push"):\n        items.push(1)\n',
        "def add():\n    items = []\n    return items.__class__\n",
    ],
    ids=[
        "real method",
        "assigned twice",
        "from a call",
        "unknown annotation",
        "inside a try",
        "probed with hasattr",
        "dunder",
    ],
)
def test_wc105_silent_when_the_builtin_type_is_not_certain(repo, source):
    repo.write({"app/api.py": source})
    assert not findings_for(repo.check(), "WC105")


# A name that a function binds itself is not the module of that name.
@pytest.mark.parametrize(
    "body",
    [
        "def f(config):\n    config.load(1)\n    return config.debug\n",
        "def f(rows):\n    key, config = rows[0]\n    config.load(1)\n    return config.debug\n",
        "def f(rows):\n    for config in rows:\n        config.load(config.debug)\n",
        "def f(rows):\n    return [config.load(config.debug) for config in rows]\n",
        "def f(path):\n    with open(path) as config:\n        config.load(config.debug)\n",
        "def f(config):\n    def inner():\n        config.load(1)\n        return config.debug\n\n    return inner\n",
        "def f():\n    try:\n        return 1\n    except ValueError as config:\n        return config.debug\n",
        "def f(load):\n    return load(1)\n",
        "config = config.load()\n\n\ndef f():\n    config.load(1)\n    return config.debug\n",
        "for config in ():\n    print(config.debug)\n",
    ],
)
def test_a_local_name_hides_the_import(repo, body):
    repo.write({"app/__init__.py": "", "app/config.py": "def load():\n    return 1\n"}).commit()
    repo.write({"app/use.py": "from app import config\nfrom app.config import load\n\n\n" + body})
    for _ in range(2):  # the second run reads the parse cache
        assert not {"WC103", "WC201"} & set(repo.rules())


@pytest.mark.parametrize(
    "body",
    [
        "from app import config\n\n\ndef f():\n    config.load(1)\n    return config.debug\n",
        "from app import config\n\n\ndef g(config):\n    return config\n\n\ndef f():\n    config.load(1)\n    return config.debug\n",
        "def f():\n    from app import config\n\n    config.load(1)\n    return config.debug\n",
        "def f():\n    try:\n        return 1\n    except ValueError as exc:\n        from app import config\n\n        config.load(1)\n        return config.debug, exc\n",
        "from app import config\n\n\nclass A:\n    config = 1\n\n    def f(self):\n        config.load(1)\n        return config.debug\n",
    ],
    ids=["plain", "hidden elsewhere", "local import", "import in a handler", "class attribute"],
)
def test_the_import_is_still_checked_where_nothing_hides_it(repo, body):
    repo.write({"app/__init__.py": "", "app/config.py": "def load():\n    return 1\n"}).commit()
    repo.write({"app/use.py": body})
    assert {"WC103", "WC201"} <= set(repo.rules())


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
            """,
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
            """,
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
            """,
        }
    )
    assert not findings_for(repo.check(), "WC105")


# WC105 ------------------------------------------------------------------------------
@pytest.mark.parametrize(
    ("call", "missing", "suggestion"),
    [
        ('monkeypatch.setattr(store, "svae", fake)', "svae", "save"),
        ('patch.object(Client, "gett")', "gett", "get"),
        ('monkeypatch.setattr(store.Client, "pign", fake, raising=True)', "pign", "ping"),
        ('mock.patch.object(store, "svae", create=False)', "svae", "save"),
    ],
)
def test_wc105_missing_patch_attribute(repo, call, missing, suggestion):
    repo.write(PATCHED).commit("modules")
    repo.write(
        {
            "tests/test_store.py": f"""
        from unittest import mock
        from unittest.mock import patch
        from app import store
        from app.store import Client

        def test_store(monkeypatch, fake):
            {call}
    """
        }
    )
    result = repo.check()
    (f,) = findings_for(result, "WC105")
    assert missing in f.message
    assert suggestion in f.hint
    assert not findings_for(result, "WC101")


def test_wc105_patch_alias_only_on_new_lines_and_from_cache(repo):
    old = 'from unittest.mock import patch as p\nimport app.store as db\np.object(db, "old")\n'
    repo.write(PATCHED).write({"tests/test_store.py": old}).commit("existing patch")
    repo.write({"tests/test_store.py": old + 'p.object(db,\n    "svae")\n'})
    for _ in range(2):
        (f,) = findings_for(repo.check(use_cache=True), "WC105")
        assert f.line == 5 and "save" in f.hint


def test_wc105_silent_for_valid_or_uncertain_patch_attributes(repo):
    repo.write(PATCHED).commit("modules")
    repo.write(
        {
            "tests/test_store.py": """
        from unittest.mock import patch
        import os
        import pytest
        from app import store, lazy, Net
        from app.store import Client

        def test_store(monkeypatch, fake, flag, options, name):
            monkeypatch.setattr(store, "save", fake)
            patch.object(Client, "ping")
            monkeypatch.setattr(store, "svae", fake, raising=False)
            monkeypatch.setattr(Client, "gett", fake, False)
            patch.object(Client, "gett", create=True)
            patch.object(store, "svae", fake, None, True)
            patch.object(store, "svae", create=flag)
            monkeypatch.setattr(store, "svae", fake, raising=flag)
            patch.object(Client, "gett", **options)
            monkeypatch.setattr(store, name, fake)
            patch.object(Client, f"get{name}")
            patch.object(store.client, "gett")
            patch.object(os, "svae")
            patch.object(lazy, "svae")
            patch.object(store, "open")
            patch.object(Net, "make")  # package exports the class, not the module
            with pytest.raises(AttributeError):
                patch.object(Client, "gett")

        def test_shadowed(store, patch, monkeypatch, fake):
            monkeypatch.setattr(store, "svae", fake)
            patch.object(Client, "gett")
    """
        }
    )
    assert not findings_for(repo.check(), "WC105")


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


def _generated_repo(tmp_path, ignore: str = "*_pb2.py\n") -> Repo:
    return Repo(tmp_path).write({".gitignore": ignore, "app/__init__.py": "", "app/store.py": "X = 1\n"}).commit()


@pytest.mark.parametrize(
    "code",
    [
        "from app import thing_pb2\n\nthing_pb2.Message()\n",
        "from . import thing_pb2\n\nthing_pb2.Message()\n",
        "import app.thing_pb2\n\napp.thing_pb2.Message()\n",
        "import app.store\nimport app.thing_pb2 as pb\n\npb.Message()\napp.thing_pb2.Message()\n",
    ],
)
def test_wc101_wc103_silent_for_a_generated_submodule(tmp_path, code):
    repo = _generated_repo(tmp_path).write({"app/use.py": code})
    assert not {"WC101", "WC103"} & set(repo.rules())


def test_wc101_wc103_missing_name_next_to_a_generated_submodule(tmp_path):
    repo = _generated_repo(tmp_path).write(
        {"app/use.py": "import app.thing_pb2\nfrom app import nothing_here, thing_pb2\n\napp.nothing_else.run()\n"}
    )
    found = repo.check()
    assert [(f.line, f.symbol) for f in findings_for(found, "WC101")] == [(2, "app.nothing_here")]
    assert [(f.line, f.symbol) for f in findings_for(found, "WC103")] == [(4, "app.nothing_else")]


def test_wc101_wc103_report_the_submodule_when_git_does_not_ignore_it(tmp_path):
    repo = _generated_repo(tmp_path, ignore="*.log\n").write(
        {"app/use.py": "from app import thing_pb2\nimport app.store\n\napp.thing_pb2.Message()\n"}
    )
    found = repo.check()
    assert [f.symbol for f in findings_for(found, "WC101")] == ["app.thing_pb2"]
    assert [f.symbol for f in findings_for(found, "WC103")] == ["app.thing_pb2"]


def test_wc101_wc103_an_ignored_name_inside_a_plain_module_is_still_missing(tmp_path):
    repo = _generated_repo(tmp_path).write(
        {"app/use.py": "from app import store\nfrom app.store import thing_pb2\n\nstore.other_pb2.Message()\n"}
    )
    found = repo.check()
    assert [f.symbol for f in findings_for(found, "WC101")] == ["app.store.thing_pb2"]
    assert [f.symbol for f in findings_for(found, "WC103")] == ["app.store.other_pb2"]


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


CART = """
import contextlib
from functools import cached_property


class Cart:
    @property
    def vat(self):
        return 2
"""


@pytest.mark.parametrize(
    "code",
    [
        "def reset(cart: Cart):\n    cart.vat = 0\n",
        "def raise_it(cart: Cart):\n    cart.vat += 1\n",
        "def build():\n    cart = Cart()\n    cart.vat = 0\n",
        "def spread(cart: Cart):\n    cart.vat, other = 0, 1\n",
        "class Basket(Cart):\n    def clear(self):\n        self.vat = 0\n",
    ],
)
def test_wc105_assigning_a_property_without_a_setter(repo, code):
    repo.write({"app/cart.py": f"{CART}\n\n{code}"})
    (f,) = findings_for(repo.check(), "WC105")
    assert "cannot be assigned: `Cart.vat` (app/cart.py:7) is a property with no setter" in f.message
    assert "@vat.setter" in f.hint


@pytest.mark.parametrize("accessor", ["getter", "deleter"])
def test_wc105_a_getter_or_deleter_does_not_make_a_property_writable(repo, accessor):
    code = f"{CART}\n    @vat.{accessor}\n    def vat(self):\n        return 3\n\n\ndef reset(cart: Cart):\n    cart.vat = 0\n"
    repo.write({"app/cart.py": code})
    assert len(findings_for(repo.check(), "WC105")) == 1


@pytest.mark.parametrize(
    "code",
    [
        # something makes the write work
        "    @vat.setter\n    def vat(self, value):\n        pass\n",
        "    if True:\n        @vat.setter\n        def vat(self, value):\n            pass\n",
        "    vat = vat.setter(print)\n",
        "    def __setattr__(self, name, value):\n        pass\n",
        "\n\nclass Open(Cart):\n    @Cart.vat.setter\n    def vat(self, value):\n        pass\n",
        "\n\nclass Open(Cart):\n    vat = 3\n",
        "\n\nclass Open(Cart):\n    def __setattr__(self, name, value):\n        pass\n",
    ],
)
def test_wc105_a_property_that_may_be_writable_is_silent(repo, code):
    repo.write({"app/cart.py": f"{CART}{code}\n\ndef reset(cart: Cart):\n    cart.vat = 0\n"})
    assert not findings_for(repo.check(), "WC105")


@pytest.mark.parametrize(
    "code",
    [
        # the write fails on purpose, or assigns nothing
        "def test_read_only(cart: Cart):\n    with pytest.raises(AttributeError):\n        cart.vat = 0\n",
        "def reset(cart: Cart):\n    with contextlib.suppress(AttributeError):\n        cart.vat = 0\n",
        "def reset(cart: Cart):\n    try:\n        cart.vat = 0\n    except AttributeError:\n        pass\n",
        "def declare(cart: Cart):\n    cart.vat: int\n",
        "def patch():\n    Cart.vat = 0\n",
    ],
)
def test_wc105_an_intended_or_empty_write_is_silent(repo, code):
    repo.write({"app/cart.py": f"import pytest\n{CART}\n\n{code}"})
    assert not findings_for(repo.check(), "WC105")


@pytest.mark.parametrize(
    "class_code",
    [
        "from functools import cached_property\n\n\nclass Cart:\n    @cached_property\n    def vat(self):\n        return 2\n",
        "from ext import Model\n\n\nclass Cart(Model):\n    @property\n    def vat(self):\n        return 2\n",
        "from typing import Protocol\n\n\nclass Cart(Protocol):\n    @property\n    def vat(self) -> int: ...\n",
        "from abc import abstractmethod\n\n\nclass Cart:\n    @property\n    @abstractmethod\n    def vat(self): ...\n",
    ],
)
def test_wc105_property_writes_that_cannot_be_judged_are_silent(repo, class_code):
    repo.write({"app/cart.py": f"{class_code}\n\ndef reset(cart: Cart):\n    cart.vat = 0\n"})
    assert not findings_for(repo.check(), "WC105")


def test_wc105_an_old_property_write_is_not_reported(repo):
    repo.write({"app/cart.py": f"{CART}\n\ndef reset(cart: Cart):\n    cart.vat = 0\n"}).commit()
    repo.write({"app/cart.py": f"{CART}\n\ndef reset(cart: Cart):\n    cart.vat = 0\n\n\nX = 1\n"})
    assert not findings_for(repo.check(), "WC105")


SUPER_CART = """class Shelf:
    def close(self):
        return 0


class Cart(Shelf):
    def total(self, vat):
        return 1
"""


@pytest.mark.parametrize(
    "child",
    [
        "class Child(Cart):\n    def pay(self):\n        return super().totl(2)\n",
        "class Child(Cart):\n    def pay(self):\n        return super().totl\n",
        "class Child(Cart):\n    def totl(self):\n        return super().totl(2)\n",  # only the override has the name
        "class Child(Cart):\n    @classmethod\n    def make(cls):\n        return super().totl(2)\n",
        "class Child(Cart, ABC):\n    def pay(self):\n        return super().totl(2)\n",
        "class Child(Cart):\n    def pay(self):\n        return super().totl(2)\n\n\nclass Kid(Child):\n    totl = 1\n",
        "class Child(Cart):\n    def pay(self):\n        return super().totl(2)\n\n\nclass Other(Cart, dict):\n    pass\n",
    ],
)
def test_wc105_a_wrong_name_after_super(repo, child):
    head = "from abc import ABC\n\nfrom app.cart import Cart\n\n\n"
    repo.write({"app/cart.py": SUPER_CART, "app/child.py": head + child})
    (f,) = findings_for(repo.check(), "WC105")
    assert "`super().totl`: `Cart` (app/cart.py:6) has no member `totl`" in f.message
    assert "total(vat)" in f.hint


@pytest.mark.parametrize(
    "code",
    [
        "class Child(Cart):\n    def pay(self):\n        return super().total(2), super().close()\n",
        # the final class decides what comes after `Child`
        "class Child(Cart, Extra):\n    def pay(self):\n        return super().totl()\n",
        "class Child(Cart):\n    def pay(self):\n        return super().totl()\n\n\nclass Final(Child, Extra):\n    pass\n",
        "class Child(Cart):\n    def pay(self):\n        return super().totl()\n\n\nclass Mid(Child):\n    pass\n\n\n"
        "class Final(Mid, Extra):\n    pass\n",
        "class CartMixin(Cart):\n    def pay(self):\n        return super().totl()\n",
        # a base that cannot be read, or none at all
        "class Child(ext.Model):\n    def pay(self):\n        return super().totl()\n",
        "class Mid(ext.Model):\n    pass\n\n\nclass Child(Mid):\n    def pay(self):\n        return super().totl()\n",
        "class Dyn:\n    def __getattr__(self, name):\n        return name\n\n\n"
        "class Child(Dyn):\n    def pay(self):\n        return super().totl()\n",
        "class Child:\n    def pay(self):\n        return super().totl()\n",
        "class Bag(dict):\n    pass\n\n\nclass Child(Bag):\n    def pay(self):\n        return super().items()\n",
        "@ext.rebuild\nclass Child(Cart):\n    def pay(self):\n        return super().totl()\n",
        # the code expects that the name may be missing
        "class Child(Cart):\n    def pay(self):\n        if hasattr(super(), 'totl'):\n            return super().totl()\n",
        "class Child(Cart):\n    def pay(self):\n        return getattr(super(), 'totl', None) and super().totl()\n",
        "class Child(Cart):\n    def pay(self):\n        try:\n            return super().totl()\n"
        "        except AttributeError:\n            return 0\n",
        # `super()` belongs to the inner class, or is not the builtin
        "class Child(Cart):\n    def pay(self):\n        class Inner(Extra):\n            def go(self):\n"
        "                return super().totl()\n\n        return Inner\n",
        "from ext import super\n\n\nclass Child(Cart):\n    def pay(self):\n        return super().totl()\n",
    ],
)
def test_wc105_after_super_is_silent_when_the_name_exists_or_cannot_be_known(repo, code):
    extra = "class Extra:\n    def totl(self):\n        return 1\n"
    repo.write({"app/cart.py": f"import ext\n\n\n{SUPER_CART}\n\n{extra}\n\n{code}"})
    assert not findings_for(repo.check(), "WC105")


def test_wc104_databricks_notebook_globals_are_silent(repo):
    repo.write(
        {
            "app/nb.py": (
                "# Databricks notebook source\n"
                'df = spark.table("orders")\n'
                "display(df)\n"
                'displayHTML("<b>ok</b>")\n'
                "sc.version\n"
                "dbutils.fs.ls('/')\n"
                'sqlContext.sql("SELECT 1")\n'
                'table("orders")\n'
                "nope()\n"
            )
        }
    )
    (f,) = findings_for(repo.check(), "WC104")
    assert f.symbol == "nope"


@pytest.mark.parametrize(
    "code",
    [
        'df = spark.table("orders")\ndisplay(df)\n',
        '# Databricks notebook\ndf = spark.table("orders")\ndisplay(df)\n',
        'x = 1\n# Databricks notebook source\ndf = spark.table("orders")\n',
    ],
    ids=["no-header", "partial-header", "header-on-line-2"],
)
def test_wc104_databricks_near_misses_still_report(repo, code):
    repo.write({"app/nb.py": code})
    symbols = {f.symbol for f in findings_for(repo.check(), "WC104")}
    assert "spark" in symbols


@pytest.mark.parametrize("marker", ["Snakefile", "workflow/Snakefile", "rules/plot.smk"])
def test_wc104_silent_for_snakemake_when_project_has_snakemake_file(repo, marker):
    repo.write(
        {
            marker: "rule all:\n    input: 'result.txt'\n",
            "scripts/plot.py": "print(snakemake.input[0])\n",
        }
    )
    assert not findings_for(repo.check(), "WC104")


def test_wc104_silent_for_snakemake_with_an_existing_snakefile(repo):
    repo.write({"Snakefile": "rule all:\n    input: 'result.txt'\n"}).commit("snakefile")
    repo.write({"scripts/plot.py": "print(snakemake.input[0])\n"})
    assert not findings_for(repo.check(), "WC104")


@pytest.mark.parametrize("marker", ["Snakefile.txt", "rules/plot.smk.bak", "rules/snakefile"])
def test_wc104_reports_snakemake_without_snakefile_or_smk(repo, marker):
    repo.write({marker: "not a Snakemake file\n", "scripts/plot.py": "print(snakemake.input[0])\n"})
    (f,) = findings_for(repo.check(), "WC104")
    assert f.symbol == "snakemake"


@pytest.mark.parametrize(
    "path",
    [
        "jupyter_notebook_config.py",
        "jupyter_server_config.py",
        "config/jupyter_lab_config.py",
        "ipython_config.py",
        "config/ipython_config.py",
    ],
)
def test_wc104_silent_for_get_config_in_jupyter_and_ipython_config(repo, path):
    repo.write({path: "c = get_config()\nc.NotebookApp.port = 8888\n"})
    assert not findings_for(repo.check(), "WC104")


@pytest.mark.parametrize(
    "path",
    [
        "app/config.py",
        "jupyter_config.py",
        "my_jupyter_notebook_config.py",
        "custom_ipython_config.py",
    ],
)
def test_wc104_reports_get_config_in_other_files(repo, path):
    repo.write({path: "c = get_config()\n"})
    (f,) = findings_for(repo.check(), "WC104")
    assert f.symbol == "get_config"


def test_wc105_silent_about_a_name_a_nested_function_rebinds(repo):
    repo.write(
        {
            "app/api.py": """
                def f():
                    attrs = ["a"]

                    def up(attrs):  # another `attrs`
                        return attrs.items()

                    return up({}), attrs
            """
        }
    )
    assert not findings_for(repo.check(), "WC105")


def test_wc105_silent_when_a_function_rebinds_a_module_name_as_global(repo):
    repo.write(
        {
            "app/api.py": """
                x = []


                def load():
                    global x
                    x = open("a")


                load()
                x.readline()
            """
        }
    )
    assert not findings_for(repo.check(), "WC105")


def test_wc105_silent_about_a_name_a_match_captures(repo):
    repo.write(
        {
            "app/api.py": """
                def f(cmd):
                    match cmd:
                        case [x]:
                            return x.push(1)
                        case {"rows": rows, **rest}:
                            return rows.push(1), rest.size()
            """
        }
    )
    assert not findings_for(repo.check(), "WC105")


@pytest.mark.parametrize("name", ["list", "str"])
def test_wc105_silent_when_the_project_has_its_own_class_of_that_name(repo, name):
    repo.write(
        {
            "app/api.py": f"""
                class {name}:
                    def push(self, value):
                        return value


                def f(items: {name}):
                    return items.push(1)
            """
        }
    )
    assert not findings_for(repo.check(), "WC105")


@pytest.mark.parametrize(
    "source",
    [
        "def f():\n    values = []\n    with pytest.raises(AttributeError):\n        values.push(1)\n",
        "def f():\n    values = []\n    with suppress(AttributeError):\n        values.push(1)\n",
        'def f():\n    with pytest.raises(AttributeError):\n        " a ".trim()\n',
    ],
    ids=["pytest-raises", "suppress", "literal"],
)
def test_wc105_silent_where_the_missing_attribute_is_expected(repo, source):
    repo.write({"app/api.py": source})
    assert not findings_for(repo.check(), "WC105")


def test_wc105_prefers_the_value_over_the_annotation(repo):
    repo.write(
        {
            "app/api.py": """
                from collections import Counter


                def g():
                    c: dict = Counter()
                    return c.most_common()
            """
        }
    )
    assert not findings_for(repo.check(), "WC105")


def test_wc105_still_reports_an_annotated_name_with_no_value(repo):
    repo.write({"app/api.py": "def f(items: list):\n    return items.push(1)\n"})
    (f,) = findings_for(repo.check(), "WC105")
    assert "`items.push`: `list` has no `push`" in f.message


def test_wc105_reads_the_attributes_from_the_running_interpreter(repo):
    # `float.from_number` is real from 3.14 on, so the answer has to come from this interpreter
    # and not from a name list written down here.
    repo.write({"app/api.py": "def f(count: float):\n    return count.from_number(1)\n"})
    found = findings_for(repo.check(), "WC105")
    if hasattr(float, "from_number"):
        assert not found
    else:
        assert [f.message for f in found] == ["`count.from_number`: `float` has no `from_number`"]


def test_wc105_reports_an_attribute_no_python_version_has(repo):
    repo.write({"app/api.py": "def f(count: float):\n    return count.from_text(1)\n"})
    (f,) = findings_for(repo.check(), "WC105")
    assert "`count.from_text`: `float` has no `from_text`" in f.message


def test_wc105_finding_survives_the_parse_cache(repo):
    repo.write({"app/api.py": "def add():\n    items = []\n    items.push(1)\n"})
    first = findings_for(repo.check(use_cache=True), "WC105")
    second = findings_for(repo.check(use_cache=True), "WC105")
    assert [f.message for f in first] == [f.message for f in second]
    assert second


@pytest.mark.parametrize(
    "module",
    ["bpy", "bmesh", "gdb", "lldb", "idaapi", "idc", "maya", "hou", "unreal", "machine", "micropython"],
)
def test_wc102_silent_for_host_supplied_modules(repo, module):
    repo.write({"app/api.py": f"import {module}\n"})
    assert not findings_for(repo.check(), "WC102")


def test_wc102_reports_near_miss_for_host_supplied_module(repo):
    repo.write({"app/api.py": "import bpy_helper\n"})
    (f,) = findings_for(repo.check(), "WC102")
    assert "bpy_helper" in f.message


_CARTS = """
    class Cart:
        def add(self, item):
            return item


    class HalfCart:
        def __enter__(self):
            return self


    class Base:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return None


    class GoodCart(Base):
        pass
"""


@pytest.mark.parametrize(
    ("body", "missing"),
    [
        ("def use():\n    with Cart() as cart:\n        return cart\n", "`__enter__` and `__exit__`"),
        ("def use():\n    with HalfCart():\n        pass\n", "no `__exit__`"),
        ("async def use():\n    async with GoodCart():\n        pass\n", "`__aenter__` and `__aexit__`"),
    ],
)
def test_wc105_with_on_a_class_that_is_not_a_context_manager(repo, body, missing):
    repo.write({"app/carts.py": dedent(_CARTS) + "\n\n" + body})
    (f,) = findings_for(repo.check(), "WC105")
    assert "raises TypeError" in f.message and missing in f.message, f


@pytest.mark.parametrize(
    "body",
    [
        "def use():\n    with GoodCart():\n        pass\n",
        "def use():\n    with Cart().add(1):\n        pass\n",
        "from contextlib import closing\n\n\ndef use():\n    with closing(Cart()):\n        pass\n",
        "import pytest\n\n\ndef use():\n    with pytest.raises(TypeError):\n        with Cart():\n            pass\n",
        "Cart.__enter__ = lambda self: self\nCart.__exit__ = lambda *a: None\n\n\ndef use():\n    with Cart():\n        pass\n",
        "from vendor import Thing\n\n\nclass Child(Thing):\n    pass\n\n\ndef use():\n    with Child():\n        pass\n",
        "class Lock:\n    def __new__(cls):\n        return open('x')\n\n\ndef use():\n    with Lock():\n        pass\n",
    ],
)
def test_wc105_with_near_misses_stay_silent(repo, body):
    repo.write({"app/carts.py": dedent(_CARTS) + "\n\n" + body})
    assert not findings_for(repo.check(), "WC105")


_GETITEM_BOX = "class Box:\n    def run(self):\n        pass\n"


@pytest.mark.parametrize(
    "code",
    [
        'def f(b: Box):\n    return b["total"]\n',
        'def f():\n    b = Box()\n    return b["total"]\n',
        "class Sub(Box):\n    pass\n\n\ndef f(s: Sub):\n    return s[0]\n",
    ],
)
def test_wc105_indexing_a_class_without_getitem(repo, code):
    repo.write({"app/box.py": f"{_GETITEM_BOX}\n\n{code}"})
    (f,) = findings_for(repo.check(), "WC105")
    assert "__getitem__" in f.message


@pytest.mark.parametrize(
    "code",
    [
        'class Box:\n    def __getitem__(self, key):\n        return 0\n\n\ndef f(b: Box):\n    return b["total"]\n',
        'class Base:\n    def __getitem__(self, key):\n        return 0\n\n\nclass Box(Base):\n    pass\n\n\ndef f(b: Box):\n    return b["total"]\n',
        'class Sub(Box):\n    def __getitem__(self, key):\n        return 0\n\n\ndef f(b: Box):\n    return b["total"]\n',
        'class Box(dict):\n    pass\n\n\ndef f(b: Box):\n    return b["total"]\n',
        f"{_GETITEM_BOX}\n\ndef f(b: list):\n    return b[0]\n",
        f'{_GETITEM_BOX}\n\ndef f(b: Box):\n    if isinstance(b, dict):\n        return b["total"]\n',
        f'{_GETITEM_BOX}\n\ndef f(b: Box):\n    return b["total"] if hasattr(b, "__getitem__") else 0\n',
        f'{_GETITEM_BOX}\n\ndef f(b: Box):\n    try:\n        return b["total"]\n    except TypeError:\n        return 0\n',
        f'{_GETITEM_BOX}\n\nBox.__getitem__ = lambda self, key: 0\n\n\ndef f(b: Box):\n    return b["total"]\n',
        f'{_GETITEM_BOX}\n\nsetattr(Box, "__getitem__", lambda self, key: 0)\n\n\ndef f(b: Box):\n    return b["total"]\n',
        'from typing import Protocol\n\n\nclass Box(Protocol):\n    x: int\n\n\ndef f(b: Box):\n    return b["total"]\n',
    ],
)
def test_wc105_indexing_a_subscriptable_class_is_silent(repo, code):
    repo.write({"app/box.py": code})
    assert not findings_for(repo.check(), "WC105")


def test_wc105_class_getitem_does_not_make_instances_indexable(repo):
    repo.write(
        {
            "app/box.py": "class Box:\n    def __class_getitem__(cls, item):\n        return cls\n"
            "\n\ndef f(b: Box):\n    Box[int]\n    return b[0]\n"
        }
    )
    (f,) = findings_for(repo.check(), "WC105")
    assert "__getitem__" in f.message


def test_wc105_indexing_is_silent_when_a_project_decorator_may_add_getitem(repo):
    repo.write(
        {
            "app/box.py": "def indexable(cls):\n    cls.__getitem__ = lambda self, key: 0\n    return cls\n"
            "\n\n@indexable\nclass Box:\n    pass\n"
            '\n\ndef f(b: Box):\n    return b["total"]\n'
        }
    )
    assert not findings_for(repo.check(), "WC105")


def test_wc105_indexing_is_silent_when_a_decorator_rebuilds_the_class(repo):
    repo.write(
        {
            "app/box.py": "def indexable(cls):\n"
            '    return type(cls.__name__, (cls,), {"__getitem__": lambda self, key: 0})\n'
            "\n\n@indexable\nclass Box:\n    pass\n"
            '\n\ndef f(b: Box):\n    return b["total"]\n'
        }
    )
    assert not findings_for(repo.check(), "WC105")


_LEN_BOX = "class Box:\n    def run(self):\n        pass\n"


@pytest.mark.parametrize(
    "code",
    [
        "def f(b: Box):\n    return len(b)\n",
        "def f():\n    b = Box()\n    return len(b)\n",
        "class Sub(Box):\n    pass\n\n\ndef f(s: Sub):\n    return len(s)\n",
        "class Box:\n    def __getitem__(self, key):\n        return 0\n\n\ndef f(b: Box):\n    return len(b)\n",
    ],
)
def test_wc105_len_on_a_class_without_len(repo, code):
    repo.write({"app/box.py": f"{_LEN_BOX}\n\n{code}"})
    (f,) = findings_for(repo.check(), "WC105")
    assert "__len__" in f.message


@pytest.mark.parametrize(
    "code",
    [
        "class Box:\n    def __len__(self):\n        return 0\n\n\ndef f(b: Box):\n    return len(b)\n",
        "class Base:\n    def __len__(self):\n        return 0\n\n\nclass Box(Base):\n    pass\n\n\ndef f(b: Box):\n    return len(b)\n",
        "class Sub(Box):\n    def __len__(self):\n        return 0\n\n\ndef f(b: Box):\n    return len(b)\n",
        "class Box(list):\n    pass\n\n\ndef f(b: Box):\n    return len(b)\n",
        f"{_LEN_BOX}\n\ndef f(b: list):\n    return len(b)\n",
        f"{_LEN_BOX}\n\ndef f(b: Box):\n    len = lambda x: 1\n    return len(b)\n",
        f"{_LEN_BOX}\n\ndef len(x):\n    return 1\n\n\ndef f(b: Box):\n    return len(b)\n",
        f"{_LEN_BOX}\n\ndef f(b: Box):\n    if isinstance(b, dict):\n        return len(b)\n",
        f'{_LEN_BOX}\n\ndef f(b: Box):\n    return len(b) if hasattr(b, "__len__") else 0\n',
        f"{_LEN_BOX}\n\ndef f(b: Box):\n    try:\n        return len(b)\n    except TypeError:\n        return 0\n",
        f"{_LEN_BOX}\n\nBox.__len__ = lambda self: 0\n\n\ndef f(b: Box):\n    return len(b)\n",
        f'{_LEN_BOX}\n\nsetattr(Box, "__len__", lambda self: 0)\n\n\ndef f(b: Box):\n    return len(b)\n',
        "from typing import Protocol\n\n\nclass Box(Protocol):\n    x: int\n\n\ndef f(b: Box):\n    return len(b)\n",
        'def indexable(cls):\n    return type(cls.__name__, (cls,), {"__len__": lambda self: 0})\n\n\n@indexable\nclass Box:\n    pass\n\n\ndef f(b: Box):\n    return len(b)\n',
        "class Box:\n    def __new__(cls):\n        return []\n\n\ndef f(b: Box):\n    return len(b)\n",
    ],
)
def test_wc105_len_on_a_sized_class_is_silent(repo, code):
    repo.write({"app/box.py": code})
    assert not findings_for(repo.check(), "WC105")


_ITER_BOX = "class Box:\n    def run(self):\n        pass\n"


@pytest.mark.parametrize(
    "code",
    [
        "def f(b: Box):\n    for item in b:\n        print(item)\n",
        "def f():\n    b = Box()\n    for item in b:\n        print(item)\n",
        "class Sub(Box):\n    pass\n\n\ndef f(s: Sub):\n    for item in s:\n        print(item)\n",
    ],
)
def test_wc105_looping_over_a_class_without_iter(repo, code):
    repo.write({"app/box.py": f"{_ITER_BOX}\n\n{code}"})
    (f,) = findings_for(repo.check(), "WC105")
    assert "__iter__" in f.message


@pytest.mark.parametrize(
    "code",
    [
        "class Box:\n    def __iter__(self):\n        return iter(())\n\n\ndef f(b: Box):\n    for item in b:\n        print(item)\n",
        "class Box:\n    def __getitem__(self, i):\n        return 0\n\n\ndef f(b: Box):\n    for item in b:\n        print(item)\n",
        "class Base:\n    def __iter__(self):\n        return iter(())\n\n\nclass Box(Base):\n    pass\n\n\ndef f(b: Box):\n    for item in b:\n        print(item)\n",
        "class Sub(Box):\n    def __iter__(self):\n        return iter(())\n\n\ndef f(b: Box):\n    for item in b:\n        print(item)\n",
        "class Box(list):\n    pass\n\n\ndef f(b: Box):\n    for item in b:\n        print(item)\n",
        f"{_ITER_BOX}\n\ndef f(b: list):\n    for item in b:\n        print(item)\n",
        f"{_ITER_BOX}\n\ndef f(b: Box):\n    if isinstance(b, list):\n        for item in b:\n            print(item)\n",
        f'{_ITER_BOX}\n\ndef f(b: Box):\n    if hasattr(b, "__iter__"):\n        for item in b:\n            print(item)\n',
        f"{_ITER_BOX}\n\ndef f(b: Box):\n    try:\n        for item in b:\n            print(item)\n    except TypeError:\n        pass\n",
        f"{_ITER_BOX}\n\nBox.__iter__ = lambda self: iter(())\n\n\ndef f(b: Box):\n    for item in b:\n        print(item)\n",
        f'{_ITER_BOX}\n\nsetattr(Box, "__iter__", lambda self: iter(()))\n\n\ndef f(b: Box):\n    for item in b:\n        print(item)\n',
        "from typing import Protocol\n\n\nclass Box(Protocol):\n    x: int\n\n\ndef f(b: Box):\n    for item in b:\n        print(item)\n",
        'def indexable(cls):\n    return type(cls.__name__, (cls,), {"__iter__": lambda self: iter(())})\n\n\n@indexable\nclass Box:\n    pass\n\n\ndef f(b: Box):\n    for item in b:\n        print(item)\n',
        "class Box:\n    def __new__(cls):\n        return []\n\n\ndef f(b: Box):\n    for item in b:\n        print(item)\n",
        "class Box:\n    def __aiter__(self):\n        return self\n\n\nasync def f(b: Box):\n    async for item in b:\n        print(item)\n",
    ],
)
def test_wc105_looping_over_an_iterable_class_is_silent(repo, code):
    repo.write({"app/box.py": code})
    assert not findings_for(repo.check(), "WC105")


def test_wc105_indexing_is_silent_when_new_returns_another_type(repo):
    repo.write(
        {
            "app/box.py": 'class Box:\n    def __new__(cls):\n        return {"a": 1}\n'
            '\n\ndef f(b: Box):\n    return b["total"]\n'
        }
    )
    assert not findings_for(repo.check(), "WC105")


def test_wc105_indexing_a_value_that_is_assigned_is_not_judged(repo):
    repo.write({"app/box.py": f'{_GETITEM_BOX}\n\ndef f(b: Box):\n    b["total"] = 1\n'})
    assert not findings_for(repo.check(), "WC105")


@pytest.mark.parametrize(
    "extra",
    [
        "def page():\n    return 1\n\n\napp.route('/z')(page)\n",
        "def on(path):\n    made = app.route(path)\n    return made\n",
        "@api.route('/i')\nclass Item(Resource): ...\n",
        "@app.route('/q', endpoint=NAME)\ndef q(): ...\n",
        "app.view_functions['z'] = print\n",
    ],
)
def test_wc101_url_for_silent_when_an_endpoint_cannot_be_read(repo, extra):
    view = "from flask import url_for\n\n\n@app.get('/cart')\ndef cart():\n    return url_for('missing')\n\n\n"
    repo.write({"app/web.py": view})
    assert findings_for(repo.check(), "WC101")
    repo.write({"app/web.py": view + extra})
    assert not [f for f in findings_for(repo.check(), "WC101") if "url_for" in f.message]


def test_wc101_url_for_silent_when_the_project_has_no_view(repo):
    repo.write({"app/links.py": "from flask import url_for\n\n\ndef home():\n    return url_for('index')\n"})
    assert not findings_for(repo.check(), "WC101")


def test_wc101_reports_new_import_that_closes_direct_cycle(repo):
    repo.write(
        {
            "app/a.py": "def h(): ...\n",
            "app/b.py": "from app.a import h\n\ndef g(): ...\n",
        }
    ).commit("existing imports")

    repo.write(
        {
            "app/a.py": "from app.b import g\n\ndef h(): ...\n",
        }
    )

    findings = findings_for(repo.check(), "WC101")

    cycle = [f for f in findings if "circular" in f.message.lower()]
    assert cycle
    assert cycle[0].line == 1


def test_wc101_reports_new_import_that_closes_transitive_cycle(repo):
    repo.write(
        {
            "app/a.py": "def h(): ...\n",
            "app/b.py": "from app.a import h\n",
            "app/c.py": "from app.b import h\n",
        }
    ).commit("existing imports")

    repo.write(
        {
            "app/a.py": "from app.c import h\n",
        }
    )

    findings = findings_for(repo.check(), "WC101")

    assert any("circular" in f.message.lower() for f in findings)


def test_wc101_silent_for_function_local_circular_import(repo):
    repo.write(
        {
            "app/a.py": "def h(): ...\n",
            "app/b.py": "from app.a import h\n",
        }
    ).commit("existing imports")

    repo.write(
        {
            "app/a.py": "def load():\n    from app.b import g\n",
            "app/b.py": "from app.a import h\n\ndef g(): ...\n",
        }
    )

    assert not [f for f in findings_for(repo.check(), "WC101") if "circular" in f.message.lower()]


def test_wc101_silent_for_type_checking_circular_import(repo):
    repo.write(
        {
            "app/a.py": "def h(): ...\n",
            "app/b.py": "from app.a import h\n",
        }
    ).commit("existing imports")

    repo.write(
        {
            "app/a.py": "from typing import TYPE_CHECKING\n\nif TYPE_CHECKING:\n    from app.b import g\n",
            "app/b.py": "from app.a import h\n\ndef g(): ...\n",
        }
    )

    assert not [f for f in findings_for(repo.check(), "WC101") if "circular" in f.message.lower()]


def test_wc101_silent_for_plain_module_import_cycle(repo):
    repo.write(
        {
            "app/a.py": "def h(): ...\n",
            "app/b.py": "from app.a import h\n",
        }
    ).commit("existing imports")

    repo.write(
        {
            "app/a.py": "import app.b\n\ndef h(): ...\n",
        }
    )

    assert not [f for f in findings_for(repo.check(), "WC101") if "circular" in f.message.lower()]


def test_wc101_treats_from_imported_submodule_as_module_dependency(repo):
    repo.write(
        {
            "app/__init__.py": "from app.a import h\\n",
            "app/a.py": "def h(): ...\\n",
        }
    ).commit("existing package import")

    repo.write(
        {
            "app/a.py": "from app import utils\\n\\ndef h(): ...\\n",
            "app/utils.py": "VALUE = 1\\n",
        }
    )

    circular = [f for f in findings_for(repo.check(), "WC101") if "circular" in f.message.lower()]
    assert not circular


def test_wc101_silent_when_requested_package_name_precedes_cycle(repo):
    repo.write(
        {
            "app/__init__.py": '__version__ = "1"\\nfrom app.a import h\\n',
            "app/a.py": "def h(): ...\\n",
        }
    ).commit("existing package initialization")

    repo.write(
        {
            "app/a.py": "from app import __version__\\n\\ndef h(): ...\\n",
        }
    )

    circular = [f for f in findings_for(repo.check(), "WC101") if "circular" in f.message.lower()]
    assert not circular


def test_wc101_silent_for_import_only_inside_main_guard(repo):
    repo.write(
        {
            "app/a.py": "from app.b import y\\nx = 1\\n",
            "app/b.py": ('y = 1\\nif __name__ == "__main__":\\n    from app.c import z\\n'),
            "app/c.py": "from app.a import x\\nz = 1\\n",
        }
    )

    circular = [f for f in findings_for(repo.check(), "WC101") if "circular" in f.message.lower()]
    assert not circular


def test_wc101_silent_when_name_is_bound_on_other_side_of_cycle(repo):
    repo.write(
        {
            "app/__init__.py": '__version__ = "1"\\nfrom app.a import h\\n',
            "app/a.py": "from app import __version__\\nh = 1\\n",
        }
    )

    circular = [f for f in findings_for(repo.check(), "WC101") if "circular" in f.message.lower()]
    assert not circular


def test_wc101_silent_for_relative_import_of_package_submodule(repo):
    repo.write(
        {
            "app/__init__.py": "VALUE = 1\n",
            "app/u.py": "VALUE = 2\n",
        }
    ).commit("existing package")

    repo.write({"app/__init__.py": "from . import u\n"})

    circular = [f for f in findings_for(repo.check(), "WC101") if "circular" in f.message.lower()]
    assert not circular


def test_wc101_silent_for_absolute_submodule_import_in_package_init(repo):
    repo.write(
        {
            "app/__init__.py": "from app.a import h\n",
            "app/a.py": "def h(): ...\n",
            "app/u.py": "VALUE = 1\n",
        }
    ).commit("existing package")

    repo.write({"app/__init__.py": "from app.a import h\nfrom app import u\n"})

    circular = [f for f in findings_for(repo.check(), "WC101") if "circular" in f.message.lower()]
    assert not circular


def test_wc101_silent_for_absolute_submodule_import_from_package_child(repo):
    repo.write(
        {
            "app/__init__.py": "from app.a import h\n",
            "app/a.py": "def h(): ...\n",
            "app/u.py": "VALUE = 1\n",
        }
    ).commit("existing package")

    repo.write({"app/a.py": "from app import u\n\ndef h(): ...\n"})

    circular = [f for f in findings_for(repo.check(), "WC101") if "circular" in f.message.lower()]
    assert not circular


def test_wc101_circular_import_silent_when_one_start_works(repo):
    # `compat` binds `Wrapper` before it imports `console`, so the circle loads when `compat` comes first.
    repo.write(
        {
            "app/compat.py": "class Wrapper: ...\n\n\nfrom app.console import stream\n",
            "app/console.py": "from app.compat import Wrapper\n\n\ndef stream(): ...\n",
        }
    )
    assert not findings_for(repo.check(), "WC101")

    repo.write({"app/compat.py": "from app.console import stream\n\n\nclass Wrapper: ...\n"})
    assert findings_for(repo.check(), "WC101")


def test_wc101_uvicorn_run_missing_target(repo):
    repo.write({"app/main.py": "app = object()\n"}).commit("main")
    repo.write({"app/start.py": 'import uvicorn\n\nuvicorn.run("app.main:ap")\n'})
    (f,) = findings_for(repo.check(), "WC101")
    assert f.path == "app/start.py"
    assert f.line == 3
    assert "`ap` is not defined in `app.main`" in f.message
    assert "app" in f.hint


@pytest.mark.parametrize(
    "code",
    [
        'import uvicorn\n\nuvicorn.run("app.main:app")\n',
        'import uvicorn\n\nuvicorn.run("app.main:create_app()")\n',
        'import uvicorn\n\nuvicorn.run("app.main:app.asgi")\n',
        'from uvicorn import run\n\nrun(app="app.main:app")\n',
        'import uvicorn\n\nuvicorn.run("third_party.main:ap")\n',
    ],
)
def test_wc101_uvicorn_run_near_misses_stay_silent(repo, code):
    repo.write(
        {
            "app/main.py": "app = object()\n\n\ndef create_app():\n    return app\n",
        }
    ).commit("main")
    repo.write({"app/start.py": code})
    assert not findings_for(repo.check(), "WC101")


def _argparse_source(body, options='parser.add_argument("--dry-run", action="store_true")'):
    lines = [*options.splitlines(), "args = parser.parse_args()", *body.splitlines()]
    head = "import argparse\n\n\ndef main():\n    parser = argparse.ArgumentParser()\n"
    return head + "".join(f"    {line}\n" for line in lines)


def _argparse_findings(tmp_path, source, base="x = 1\n"):
    repo = Repo(tmp_path).write({"app/cli.py": base}).commit()
    repo.write({"app/cli.py": source})
    return findings_for(repo.check(), "WC201")


@pytest.mark.parametrize(
    ("options", "read"),
    [
        ('parser.add_argument("--dry-run", action="store_true")', "dryrun"),
        ('parser.add_argument("-n", "--dry-run", "--simulate")', "n"),
        ('parser.add_argument("-n", "--dry-run", "--simulate")', "simulate"),
        ('parser.add_argument("--out", dest="target")', "out"),
        ('parser.add_argument("in-file")', "in_file"),
        ('group = parser.add_argument_group("g")\ngroup.add_argument("--dry-run")', "dryrun"),
        ('parser.add_mutually_exclusive_group().add_argument("--dry-run")', "dryrun"),
        ('parser.add_argument("--version", action="version", version="1")', "version"),
    ],
)
def test_wc201_argparse_option_read_under_a_wrong_name(tmp_path, options, read):
    [found] = _argparse_findings(tmp_path, _argparse_source(f"print(args.{read})", options))
    assert f"is stored as `{read}`" in found.message


@pytest.mark.parametrize(
    ("options", "body"),
    [
        ('parser.add_argument("--dry-run")', "print(args.dry_run)"),
        ('parser.add_argument("-v")\nparser.add_argument("in-file")', "print(args.v)"),
        ('parser.add_argument("--color", action=argparse.BooleanOptionalAction)', "print(args.color)"),
        ('parser.add_argument("--x", action=MyAction)', "print(args.other)"),
        ("parser.add_argument(*FLAGS)", "print(args.other)"),
        ('parser.add_argument("--x", **extra)', "print(args.other)"),
        ("parser.set_defaults(func=print)", "args.func()"),
        ('sub = parser.add_subparsers(dest="cmd")', "print(args.other)"),
        ("add_common(parser)", "print(args.other)"),
        ("", "args.seen = 1\nprint(args.seen)"),
        ("", "setup(args)\nprint(args.added)"),
        ("", "vars(args)['added'] = 1\nprint(args.added)"),
        ("", "for item in [1, 2]:\n    print(args.added)\n    setup(args)"),
        ("", 'if hasattr(args, "added"):\n    print(args.added)'),
        ("", "try:\n    print(args.added)\nexcept AttributeError:\n    pass"),
        ("", "args = load()\nprint(args.added)"),
        ("", 'if "added" in args:\n    print(args.added)'),
        ("", "args.__dict__.update(added=1)\nprint(args.added)"),
        ("", "import contextlib\nwith contextlib.suppress(AttributeError):\n    print(args.added)"),
        ('action = parser.add_argument("--x")\naction.dest = "y"', "print(args.y)"),
    ],
)
def test_wc201_argparse_read_that_may_work(tmp_path, options, body):
    assert not _argparse_findings(tmp_path, _argparse_source(body, options))


@pytest.mark.parametrize("arguments", ["parents=[base]", 'prefix_chars="+"'], ids=["parents", "prefix_chars"])
def test_wc201_argparse_parser_that_cannot_be_known(tmp_path, arguments):
    source = _argparse_source("print(args.other)").replace("ArgumentParser()", f"ArgumentParser({arguments})")
    assert not _argparse_findings(tmp_path, source)


def test_wc201_argparse_renamed_option_breaks_an_old_read(tmp_path):
    base = _argparse_source("print(args.dryrun)", 'parser.add_argument("--dryrun")')
    [found] = _argparse_findings(tmp_path, _argparse_source("print(args.dryrun)"), base=base)
    assert "`dry_run`" in found.hint


def test_wc201_argparse_old_wrong_read_is_not_reported_again(tmp_path):
    base = _argparse_source("print(args.dryrun)")
    assert not _argparse_findings(tmp_path, base + "    print(1)\n", base=base)


def _syntax_findings(tmp_path, added, *, requires=">=3.9", base="x = 1\n", path="app/mod.py"):
    repo = Repo(tmp_path)
    project = f'[project]\nname = "x"\nversion = "0"\nrequires-python = "{requires}"\n'
    repo.write({"pyproject.toml": project, "app/__init__.py": "", path: base}).commit()
    repo.write({path: added})
    return findings_for(repo.check(), "WC100")


_MATCH = 'status = "paid"\nmatch status:\n    case "paid":\n        pass\n'
_EXCEPT_STAR = "try:\n    pass\nexcept* ValueError:\n    pass\n"


@pytest.mark.parametrize(
    ("code", "requires", "needed", "line"),
    [
        (_MATCH, ">=3.9", "3.10", 2),
        (_EXCEPT_STAR, ">=3.10", "3.11", 3),
        ("type Ids = list[int]\n", ">=3.11", "3.12", 1),
        ("def first[T](items: list[T]) -> T:\n    return items[0]\n", ">=3.11", "3.12", 1),
        ("class Box[T]:\n    pass\n", ">=3.11", "3.12", 1),
    ],
)
def test_wc100_syntax_newer_than_requires_python(tmp_path, code, requires, needed, line):
    if needed == "3.12" and sys.version_info < (3, 12):
        pytest.skip("this Python cannot parse the syntax")
    [found] = _syntax_findings(tmp_path, code, requires=requires)
    assert found.severity == Severity.WARNING and found.line == line
    assert f"needs Python {needed}" in found.message


@pytest.mark.parametrize(
    ("code", "requires"),
    [
        (_MATCH, ">=3.10"),
        (_EXCEPT_STAR, ">=3.11"),
        (_MATCH, "<4"),
        ('match = "paid"\ntype = match\nprint(type, match)\n', ">=3.9"),
        ("try:\n    pass\nexcept ValueError:\n    pass\n", ">=3.9"),
        ('from typing import TypeVar\n\nT = TypeVar("T")\n', ">=3.9"),
    ],
)
def test_wc100_syntax_the_project_allows(tmp_path, code, requires):
    assert not _syntax_findings(tmp_path, code, requires=requires)


def test_wc100_file_already_used_the_syntax(tmp_path):
    assert not _syntax_findings(tmp_path, _MATCH + _MATCH, base=_MATCH)


def test_wc100_stub_file(tmp_path):
    assert not _syntax_findings(tmp_path, _MATCH, path="app/mod.pyi", base="x: int\n")


@pytest.mark.parametrize(
    "guard",
    [
        "import sys\n\nif sys.version_info >= (3, 10):\n    import app.mod\n",
        "try:\n    import app.mod\nexcept SyntaxError:\n    pass\n",
    ],
)
def test_wc100_module_imported_only_under_a_guard(tmp_path, guard):
    Repo(tmp_path).write({"app/main.py": guard})
    assert not _syntax_findings(tmp_path, _MATCH)


@pytest.mark.parametrize(("inner", "count"), [(">=3.10", 0), (">=3.9", 1)])
def test_wc100_requires_python_of_the_nearest_project(tmp_path, inner, count):
    project = f'[project]\nname = "tool"\nversion = "0"\nrequires-python = "{inner}"\n'
    Repo(tmp_path).write({"tool/pyproject.toml": project})
    outer = ">=3.9" if inner == ">=3.10" else ">=3.12"
    assert len(_syntax_findings(tmp_path, _MATCH, requires=outer, path="tool/mod.py")) == count


@pytest.mark.parametrize(("target", "count"), [("py310", 0), ("py39", 1)])
def test_wc100_ruff_target_version_of_one_file(tmp_path, target, count):
    project = f"""
        [project]
        name = "x"
        requires-python = ">=3.9"

        [tool.ruff.per-file-target-version]
        "app/mod.py" = "{target}"
    """
    repo = Repo(tmp_path).write({"pyproject.toml": project, "app/mod.py": "x = 1\n"}).commit()
    repo.write({"app/mod.py": _MATCH})
    assert len(findings_for(repo.check(), "WC100")) == count


def test_wc100_test_file_that_pytest_may_leave_out(tmp_path):
    conftest = 'import sys\n\ncollect_ignore = [] if sys.version_info >= (3, 10) else ["test_match.py"]\n'
    Repo(tmp_path).write({"tests/conftest.py": conftest})
    assert not _syntax_findings(tmp_path, _MATCH, path="tests/test_match.py")


@pytest.mark.parametrize(
    "tool, head, count",
    [
        ("[tool]\nruff = 3\n", "", 1),
        ("[tool.ruff]\nper-file-target-version = 3\n", "", 1),
        ("", '# /// script\n# requires-python = ">=3.12"\n# ///\n', 0),
    ],
)
def test_wc100_newer_syntax_odd_ruff_table_and_inline_script(tmp_path, tool, head, count):
    project = '[project]\nname = "app"\nversion = "1"\nrequires-python = ">=3.9"\n'
    repo = Repo(tmp_path).write({"pyproject.toml": project + tool}).commit()
    repo.write({"run.py": head + "match 1:\n    case _:\n        pass\n"})
    assert len(findings_for(repo.check(), "WC100")) == count


@pytest.mark.parametrize("first", [True, False])
def test_wc104_multiline_statement_ignore(repo, first):
    comment = "  # wirecheck: ignore[WC104]"
    source = (
        "def handler():\n"
        f"    return dict({comment if first else ''}\n"
        "        total=undefined_total,\n"
        f"    ){'' if first else comment}\n"
        "\ndef other():\n"
        "    return unrelated\n"
    )
    repo.write({"app/api.py": source})
    for _ in range(2):
        (f,) = findings_for(repo.check(use_cache=True), "WC104")
        assert "`unrelated`" in f.message


def test_wc105_imported_module_object_catches_missing_method(repo):
    repo.write(
        {
            "app/shared.py": "class Cart:\n    def total(self):\n        return 0\n\ncart = Cart()\n",
            "app/pay.py": "from app.shared import cart\n\ndef run():\n    return cart.totl()\n",
        }
    )
    (f,) = findings_for(repo.check(), "WC105")
    assert "`cart.totl`" in f.message and "total" in f.hint


@pytest.mark.parametrize(
    ("shared", "pay"),
    [
        (
            "class Cart:\n    def total(self):\n        return 0\n\ncart = Cart()\ncart = object()\n",
            "from app.shared import cart\n\ndef run():\n    return cart.totl()\n",
        ),
        (
            "class Cart:\n    def total(self):\n        return 0\n\ncart = Cart()\n\ndef reset():\n    global cart\n    cart = Cart()\n",
            "from app.shared import cart\n\ndef run():\n    return cart.totl()\n",
        ),
        (
            "class Cart:\n    def total(self):\n        return 0\n\ncart = Cart()\n",
            "from app.shared import cart\ncart = object()\n\ndef run():\n    return cart.totl()\n",
        ),
    ],
    ids=["reassigned-in-owner", "global-rebind-in-owner", "reassigned-in-importer"],
)
def test_wc105_imported_module_object_silent_when_reassigned(repo, shared, pay):
    repo.write({"app/shared.py": shared, "app/pay.py": pay})


def test_wc105_imported_module_object_silent_when_another_module_sets_it(repo):
    repo.write(
        {
            "app/shared.py": "class Cart:\n    def total(self):\n        return 0\n\ncart = Cart()\n",
            "app/boot.py": "from app import shared\n\nshared.cart = object()\n",
            "app/pay.py": "from app.shared import cart\n\ndef run():\n    return cart.totl()\n",
        }
    )
    assert not findings_for(repo.check(), "WC105")


@pytest.mark.parametrize(
    "decorator_import, decorator",
    [
        ("from functools import cached_property\n", "@cached_property"),
        ("", "@property"),
    ],
)
def test_wc105_uses_annotated_property_return_type(repo, decorator_import, decorator):
    repo.write(
        {
            "app/shop.py": (
                f"{decorator_import}"
                "class Cart:\n"
                "    def total(self) -> int:\n"
                "        return 0\n\n"
                "class Order:\n"
                f"    {decorator}\n"
                "    def cart(self) -> Cart:\n"
                "        return Cart()\n\n"
                "    def pay(self):\n"
                "        return self.cart.totl()\n"
            )
        }
    )
    (f,) = findings_for(repo.check(), "WC105")
    assert "`self.cart.totl`" in f.message
    assert "`total()`" in f.hint


_CART = "class Cart:\n    def total(self):\n        return 0\n"


def _loop_findings(tmp_path, body):
    repo = Repo(tmp_path).write({"app/__init__.py": "", "app/cart.py": _CART, "app/report.py": "x = 1\n"}).commit()
    repo.write({"app/report.py": "from typing import Iterable, Sequence\nfrom app.cart import Cart\n\n\n" + body})
    return [f for f in findings_for(repo.check(), "WC105") if "totl" in f.message]


@pytest.mark.parametrize(
    "annotation",
    ["list[Cart]", "set[Cart]", "tuple[Cart, ...]", "Iterable[Cart]", "Sequence[Cart]", '"list[Cart]"'],
)
def test_wc105_loop_variable_of_an_annotated_container(tmp_path, annotation):
    body = f"def report(carts: {annotation}):\n    for cart in carts:\n        cart.totl()\n"
    assert len(_loop_findings(tmp_path, body)) == 1


def test_wc105_loop_over_an_annotated_local(tmp_path):
    body = "def report():\n    carts: list[Cart] = []\n    for cart in carts:\n        cart.totl()\n"
    assert len(_loop_findings(tmp_path, body)) == 1


@pytest.mark.parametrize(
    "body",
    [
        "def report(carts: dict[Cart, int]):\n    for cart in carts:\n        cart.totl()\n",
        "def report(carts: tuple[Cart, int]):\n    for cart in carts:\n        cart.totl()\n",
        "def report(carts: list):\n    for cart in carts:\n        cart.totl()\n",
        "def report(carts: list[Cart | int]):\n    for cart in carts:\n        cart.totl()\n",
        "def report(carts: list[Cart]):\n    carts = load()\n    for cart in carts:\n        cart.totl()\n",
        "def report(carts: list[Cart]):\n    for cart in carts:\n        cart = wrap(cart)\n        cart.totl()\n",
        "def report(carts: list[Cart]):\n    for n, cart in carts:\n        cart.totl()\n",
        "def report(carts: list[Cart]):\n    for cart in reversed(carts):\n        cart.totl()\n",
        "def report(carts: list[Cart], other):\n    for cart in carts:\n        pass\n"
        "    for cart in other:\n        cart.totl()\n",
    ],
)
def test_wc105_loop_variable_that_stays_unknown(tmp_path, body):
    assert not _loop_findings(tmp_path, body)


_LOOP = "    for cart in carts:\n        cart.totl()\n"


@pytest.mark.parametrize(
    "body",
    [
        # a `Sequence` of the project's own says nothing about the items
        "from app.seq import Sequence\n\n\ndef report(carts: Sequence[Cart]):\n" + _LOOP,
        "class Sequence:\n    pass\n\n\ndef report(carts: Sequence[Cart]):\n" + _LOOP,
        # a `match` pattern binds the name again
        "def report(carts: list[Cart], value):\n    match value:\n        case [*carts]:\n            pass\n" + _LOOP,
        "def report(carts: list[Cart], value):\n    match value:\n        case carts:\n            pass\n" + _LOOP,
        "def report(carts: list[Cart], value):\n    match value:\n        case {**carts}:\n            pass\n" + _LOOP,
        # another function assigns a new list
        "def report(carts: list[Cart]):\n    def reset():\n        nonlocal carts\n        carts = load()\n\n"
        "    reset()\n" + _LOOP,
        "carts: list[Cart] = []\n\n\ndef reset():\n    global carts\n    carts = load()\n\n\nreset()\n"
        "for cart in carts:\n    cart.totl()\n",
    ],
)
def test_wc105_container_whose_items_are_not_certain(tmp_path, body):
    Repo(tmp_path).write({"app/seq.py": "class Sequence:\n    pass\n"})
    repo = Repo(tmp_path).write({"app/__init__.py": "", "app/cart.py": _CART, "app/report.py": "x = 1\n"}).commit()
    repo.write({"app/report.py": "from app.cart import Cart\n\n\n" + body})
    assert not [f for f in findings_for(repo.check(), "WC105") if "totl" in f.message]


@pytest.mark.parametrize(
    "header",
    [
        "from typing import Sequence",
        "from collections.abc import Sequence",
        "from typing import Sequence as Seq",
        "import typing as t",
        "import collections.abc",
    ],
)
def test_wc105_container_imported_from_typing_or_collections(tmp_path, header):
    name = {"import typing as t": "t.Sequence", "import collections.abc": "collections.abc.Sequence"}.get(
        header, "Seq" if header.endswith("Seq") else "Sequence"
    )
    repo = Repo(tmp_path).write({"app/__init__.py": "", "app/cart.py": _CART, "app/report.py": "x = 1\n"}).commit()
    body = f"def report(carts: {name}[Cart]):\n{_LOOP}"
    repo.write({"app/report.py": f"{header}\nfrom app.cart import Cart\n\n\n{body}"})
    assert len([f for f in findings_for(repo.check(), "WC105") if "totl" in f.message]) == 1


def test_wc105_property_with_setter_keeps_getter_return_type(repo):
    repo.write(
        {
            "app/shop.py": (
                "class Cart:\n"
                "    def total(self) -> int:\n"
                "        return 0\n\n"
                "class Order:\n"
                "    @property\n"
                "    def cart(self) -> Cart:\n"
                "        return Cart()\n\n"
                "    @cart.setter\n"
                "    def cart(self, value):\n"
                "        pass\n\n"
                "    def pay(self):\n"
                "        return self.cart.totl()\n"
            )
        }
    )
    (f,) = findings_for(repo.check(), "WC105")
    assert "`self.cart.totl`" in f.message


def test_wc105_property_silent_when_subclass_overrides_property(repo):
    repo.write(
        {
            "app/shop.py": (
                "class Cart:\n"
                "    def total(self) -> int:\n"
                "        return 0\n\n"
                "class SpecialCart:\n"
                "    def totl(self) -> int:\n"
                "        return 1\n\n"
                "class Order:\n"
                "    @property\n"
                "    def cart(self) -> Cart:\n"
                "        return Cart()\n\n"
                "    def pay(self):\n"
                "        return self.cart.totl()\n"
            ),
            "app/special.py": (
                "from app.shop import Order, SpecialCart\n\n"
                "class SpecialOrder(Order):\n"
                "    @property\n"
                "    def cart(self) -> SpecialCart:\n"
                "        return SpecialCart()\n"
            ),
        }
    )
    assert not findings_for(repo.check(), "WC105")


def test_wc105_property_silent_when_unannotated(repo):
    repo.write(
        {
            "app/shop.py": (
                "from functools import cached_property\n\n"
                "class Order:\n"
                "    @cached_property\n"
                "    def cart(self):\n"
                "        return object()\n\n"
                "    def pay(self):\n"
                "        return self.cart.totl()\n"
            )
        }
    )
    assert not findings_for(repo.check(), "WC105")


def test_wc105_property_silent_for_async_getter(repo):
    repo.write(
        {
            "app/shop.py": (
                "class Item:\n"
                "    def name(self):\n"
                "        return 'x'\n\n"
                "class Order:\n"
                "    @property\n"
                "    async def it(self) -> Item:\n"
                "        return Item()\n\n"
                "    def use(self):\n"
                "        return self.it.send(None)\n"
            )
        }
    )
    assert not findings_for(repo.check(), "WC105")


def test_wc105_property_silent_with_extra_decorator(repo):
    repo.write(
        {
            "app/shop.py": (
                "def wrap(fn):\n"
                "    return fn\n\n"
                "class Item:\n"
                "    def name(self):\n"
                "        return 'x'\n\n"
                "class Order:\n"
                "    @property\n"
                "    @wrap\n"
                "    def it(self) -> Item:\n"
                "        return Item()\n\n"
                "    def use(self):\n"
                "        return self.it.other()\n"
            )
        }
    )
    assert not findings_for(repo.check(), "WC105")


@pytest.mark.parametrize(
    "rebind",
    [
        "    it = 'text'\n",
        "    it: str = 'text'\n",
        "    if True:\n        it = 'text'\n",
    ],
    ids=["assign", "ann-assign", "conditional-assign"],
)
def test_wc105_property_silent_when_rebound_later_in_class(repo, rebind):
    repo.write(
        {
            "app/shop.py": (
                "class Item:\n"
                "    def name(self):\n"
                "        return 'x'\n\n"
                "class Order:\n"
                "    @property\n"
                "    def it(self) -> Item:\n"
                "        return Item()\n\n"
                f"{rebind}\n"
                "    def use(self):\n"
                "        return self.it.upper()\n"
            )
        }
    )
    assert not findings_for(repo.check(), "WC105")


@pytest.mark.parametrize(
    "export", ['__all__ = ["save_all"]', '__all__ = ("save_all",)', '__all__ = []\n__all__ += ["save_all"]']
)
def test_wc101_new_dunder_all_name(repo, export):
    repo.write({"app/store.py": export + "\ndef save_everything(): pass\n"})
    (f,) = findings_for(repo.check(), "WC101")
    assert f.path == "app/store.py"
    assert f.line == len(export.splitlines())
    assert f.symbol == "app.store.save_all"
    assert "__all__" in f.message and "save_all" in f.message
    assert "save_all" in f.hint


def test_wc101_new_dunder_all_name_on_existing_line(repo):
    repo.write({"app/store.py": '__all__ = ["old_missing", "load"]\ndef load(): pass\n'}).commit()
    repo.write({"app/store.py": '__all__ = ["old_missing", "load", "new_missing"]\ndef load(): pass\n'})
    (f,) = findings_for(repo.check(), "WC101")
    assert f.symbol == "app.store.new_missing"


@pytest.mark.parametrize(
    "tail",
    [
        "\ndef save_all(): pass\n",
        "\nfrom requests import get as save_all\n",
        "\nfrom requests import *\n",
        "\ndef __getattr__(name): return None\n",
        "\nimport lazy\n__getattr__, __dir__, _ = lazy.attach(__name__)\n",
        "\nfrom app.users import get_user\n__all__ += extra_exports\n",
        '\n__all__.remove("save_all")\n',
        '\nglobals()["save_all"] = lambda: None\n',
        "\ntry:\n    from fast import save_all\nexcept ImportError:\n    save_all = None\n",
    ],
)
def test_wc101_new_dunder_all_name_silent(repo, tail):
    repo.write({"app/store.py": '__all__ = ["save_all"]\n' + tail})
    assert not findings_for(repo.check(), "WC101")


def test_wc101_existing_dunder_all_name_unchanged(repo):
    repo.write({"app/store.py": '__all__ = ["missing"]\n'}).commit()
    repo.write({"app/store.py": '__all__ = ["missing"]\nvalue = 1\n'})
    assert not findings_for(repo.check(), "WC101")


def test_wc101_dunder_all_removed_binding_is_wc203(repo):
    repo.write({"app/store.py": '__all__ = ["load"]\ndef load(): pass\n'}).commit()
    repo.write({"app/store.py": '__all__ = ["load", "new"]\nnew = 1\n'})
    result = repo.check()
    assert not findings_for(result, "WC101")
    assert findings_for(result, "WC203")


def test_wc101_dunder_all_submodule_export(repo):
    repo.write(
        {
            "app/pkg/__init__.py": '__all__ = ["child"]\n',
            "app/pkg/child.py": "value = 1\n",
        }
    )
    assert not findings_for(repo.check(), "WC101")


@pytest.mark.parametrize(
    "name, files",
    [
        ("fast", {"app/fast.pyx": "def go(): return 1\n"}),
        ("a_pb2", {".gitignore": "app/a_pb2.py\n"}),
        ("ns", {"app/ns/child.py": "value = 1\n"}),
    ],
)
def test_wc101_dunder_all_unindexed_submodule(repo, name, files):
    repo.write(files).commit()
    repo.write({"app/__init__.py": f'__all__ = ["{name}", "missing"]\n'})
    (f,) = findings_for(repo.check(), "WC101")
    assert f.symbol == "app.missing"


@pytest.mark.parametrize(
    "annotation",
    ["list[int]", "dict[str, int]", "set[int]", "tuple[int, ...]"],
)
def test_wc105_builtin_generic_parameter(repo, annotation):
    repo.write({"app/shop.py": (f"def add(rows: {annotation}):\n    rows.push(1)\n")})
    (f,) = findings_for(repo.check(), "WC105")
    assert "rows.push" in f.message


@pytest.mark.parametrize(
    "annotation, method",
    [
        ("list[int]", "append"),
        ("dict[str, int]", "get"),
        ("set[int]", "add"),
        ("tuple[int, ...]", "count"),
    ],
)
def test_wc105_builtin_generic_parameter_valid_method(repo, annotation, method):
    repo.write({"app/shop.py": (f"def add(rows: {annotation}):\n    rows.{method}(1)\n")})
    assert not findings_for(repo.check(), "WC105")


@pytest.mark.parametrize("method", ["run", "call", "check_call", "check_output", "Popen"])
def test_wc101_subprocess_missing_module(repo, method):
    repo.write(
        {
            "app/worker.py": "",
            "start.py": f'import subprocess, sys\nsubprocess.{method}([sys.executable, "-m", "app.wroker"])\n',
        }
    )
    (error,) = findings_for(repo.check(), "WC101")
    assert "app.wroker" in error.message
    assert "worker" in error.hint
    assert error.line == 2


@pytest.mark.parametrize(
    "args",
    [
        'sys.executable, "-m", "app.users"',
        'sys.executable, "-m", "app.cli"',
        'sys.executable, "-m", "pytest"',
        'sys.executable, "-m", "pip"',
        'sys.executable, "-m", name',
        '"git", "commit", "-m", "app.wroker"',
        'sys.executable, "script.py", "-m", "app.wroker"',
    ],
)
def test_wc101_subprocess_near_miss(repo, args):
    repo.write(
        {
            "app/cli/__init__.py": "",
            "app/cli/__main__.py": "",
            "start.py": f"import subprocess, sys\nsubprocess.run([{args}])\n",
        }
    )
    assert not findings_for(repo.check(), "WC101")


@pytest.mark.parametrize(
    "call",
    [
        "subprocess.run(CMD, cwd=folder)",
        "subprocess.run(CMD, env={'PYTHONPATH': folder})",
        "subprocess.run(CMD, **options)",
        "os.chdir(folder)\n    subprocess.run(CMD)",
        "with pytest.raises(subprocess.CalledProcessError):\n        subprocess.run(CMD, check=True)",
    ],
)
def test_wc101_subprocess_that_may_find_other_modules_is_silent(repo, call):
    call = call.replace("CMD", '[sys.executable, "-m", "app.made"]')
    repo.write({"start.py": f"import os, subprocess, sys\nimport pytest\n\ndef test_a(folder, options):\n    {call}\n"})
    assert not findings_for(repo.check(), "WC101")


def test_wc105_tuple_assignment_missing_member(repo):
    repo.write(
        {
            "app/cart.py": """
                class Cart:
                    def total(self):
                        return 3

                def run():
                    cart, count = Cart(), 2
                    return cart.totl()
            """
        }
    )
    (f,) = findings_for(repo.check(), "WC105")
    assert "totl" in f.message and "total" in f.hint


def test_wc105_tuple_assignment_valid_and_ambiguous_stay_silent(repo):
    repo.write(
        {
            "app/cart.py": """
                class Cart:
                    def total(self):
                        return 3

                def get_objects():
                    return Cart(), 2

                def run(xs):
                    cart, count = Cart(), 2
                    a, b = get_objects()
                    c, *rest = Cart(), 2
                    return cart.total(), a.totl(), c.totl()
            """
        }
    )
    assert not findings_for(repo.check(), "WC105")
