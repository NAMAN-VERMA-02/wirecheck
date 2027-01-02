"""Wiring rules WC301–WC307."""

from textwrap import dedent

import pytest

from helpers_repo import Repo, findings_for
from wirecheck.model import Severity

BASE = {
    "app/__init__.py": "",
    "app/core.py": """
        def total(items):
            result = 0
            for item in items:
                result += item.price
            return result


        def format_money(amount, currency):
            return f"{amount} {currency}"
    """,
    "app/main.py": """
        from app.core import total, format_money
        from app.handlers import registry


        def run(items):
            return format_money(total(items), "EUR"), registry
    """,
    "app/handlers/__init__.py": """
        from app.handlers import create, delete, update

        registry = [create, delete, update]
    """,
    "app/handlers/create.py": "def handle(): return 'create'\n",
    "app/handlers/delete.py": "def handle(): return 'delete'\n",
    "app/handlers/update.py": "def handle(): return 'update'\n",
}


@pytest.fixture
def repo(tmp_path):
    return Repo(tmp_path).write(BASE).commit()


# WC301 ------------------------------------------------------------------------------
def test_wc301_unused_added_parameter(tmp_path):
    path = "app/core.py"
    repo = (
        Repo(tmp_path)
        .write({"app/__init__.py": "", path: "def load(url, legacy=False):\n    return get(url)\n"})
        .commit()
    )
    repo.write({path: "def load(url, legacy=False, *,\n         retries=3):\n    return get(url)\n"})
    (f,) = findings_for(repo.check(), "WC301")
    assert (f.path, f.line, f.symbol, f.severity.value) == (path, 2, "load", "info")
    assert "`retries`" in f.message and "legacy" not in f.message


@pytest.mark.parametrize(
    ("prefix", "new_body"),
    [
        ("def load", "return get(url, retries)"),
        ("async def load", "return get(url, **locals())"),
        ("def load", "retries += 1\n    return get(url)"),
        ("def load", "return lambda: get(url, retries)"),
        ("def load", "pass"),
        ("def load", "..."),
        ("def load", "raise NotImplementedError"),
        ("def _load", "return get(url)"),
        ("@register()\ndef load", "return get(url)"),
        ("@abstractmethod\ndef load", "return get(url)"),
    ],
)
def test_wc301_added_parameter_near_misses(tmp_path, prefix, new_body):
    path = "app/core.py"
    repo = Repo(tmp_path).write({"app/__init__.py": "", path: f"{prefix}(url):\n    return get(url)\n"}).commit()
    repo.write({path: f"{prefix}(url, retries=3):\n    {new_body}\n"})
    assert not findings_for(repo.check(), "WC301")


def test_wc301_added_variadic_parameters_and_method_overrides(tmp_path):
    path = "app/core.py"
    source = """\
        class Base:
            def load(self, url):
                return get(url)

        class Client(Base):
            def load(self, url):
                return get(url)

            def save(self, data):
                return put(data)
    """
    repo = Repo(tmp_path).write({"app/__init__.py": "", path: source}).commit()
    client = source.index("class Client")
    repo.write(
        {
            path: source[:client]
            + source[client:]
            .replace("load(self, url)", "load(self, url, retries=3)")
            .replace("save(self, data)", "save(self, data, /, *extras, _ignored=None, **options)")
        }
    )
    findings = findings_for(repo.check(), "WC301")
    assert len(findings) == 2
    assert {f.symbol for f in findings} == {"Client.save"}
    assert {f.message.split("`")[1] for f in findings} == {"extras", "options"}


def test_wc301_new_function_nobody_calls(repo):
    repo.write({"app/core.py": dedent(BASE["app/core.py"]) + "\n\ndef send_invoice(order):\n    return order\n"})
    (f,) = findings_for(repo.check(), "WC301")
    assert "send_invoice" in f.message and f.severity.value == "warning"


@pytest.mark.parametrize("staged", [False, True])
def test_wc301_wc305_silent_for_names_used_in_templates(repo, staged):
    repo.write({"app/core.py": dedent(BASE["app/core.py"]) + "\n\nclass Cart:\n    pass\n"})
    repo.commit("base cart")
    repo.write(
        {
            "app/core.py": dedent(BASE["app/core.py"])
            + "\n\ndef format_price(amount):\n    return f'${amount}'\n"
            + "\n\ndef is_ready():\n    return True\n"
            + "\n\nclass Cart:\n    def display_label(self):\n        return 'cart'\n",
            "app/templates/cart.html": "<p>{{ cart.display_label }} {{ format_price(cart.total) }}</p>\n",
            "app/templates/nested/status.j2": "{% if is_ready() %}ok{% endif %}\n",
        }
    )
    if staged:
        repo.git("add", "-A")
        repo.delete("app/templates/cart.html", "app/templates/nested/status.j2")
    found = [f for f in repo.check(staged=staged).findings if f.rule in ("WC301", "WC305")]
    assert not found


@pytest.mark.parametrize(
    ("rel_path", "content"),
    [
        ("app/templates/cart.html", "<p>format_price display_label</p>\n"),
        ("app/static/cart.html", "<p>{{ format_price(cart.display_label) }}</p>\n"),
    ],
)
def test_wc301_wc305_template_near_misses_still_reported(repo, rel_path, content):
    repo.write(
        {
            "app/core.py": dedent(BASE["app/core.py"])
            + "\n\ndef format_price(amount):\n    return f'${amount}'\n"
            + "\n\nclass Cart:\n    def display_label(self):\n        return 'cart'\n",
            rel_path: content,
        }
    )
    findings = repo.check().findings
    assert any(f.rule == "WC301" and "format_price" in f.message for f in findings)
    assert any(f.rule == "WC305" and "display_label" in f.message for f in findings)


def test_wc301_only_tests_use_it_is_info(repo):
    repo.write(
        {
            "app/core.py": dedent(BASE["app/core.py"]) + "\n\ndef send_invoice(order):\n    return order\n",
            "tests/test_core.py": "from app.core import send_invoice\n\ndef test_it():\n    assert send_invoice(1)\n",
        }
    )
    (f,) = findings_for(repo.check(), "WC301")
    assert f.severity.value == "info" and "only used by tests" in f.message


def test_wc301_function_that_only_calls_itself(repo):
    walk = "\n\ndef walk(node):\n    return walk(node.next) if node else 0\n"
    repo.write({"app/core.py": dedent(BASE["app/core.py"]) + walk})
    (f,) = findings_for(repo.check(), "WC301")
    assert "`walk` is never used" in f.message and f.severity.value == "warning"


def test_wc301_recursive_function_only_tests_call_is_info(repo):
    walk = "\n\ndef walk(node):\n    return walk(node.next) if node else 0\n"
    repo.write(
        {
            "app/core.py": dedent(BASE["app/core.py"]) + walk,
            "tests/test_core.py": "from app.core import walk\n\ndef test_it():\n    assert walk(None) == 0\n",
        }
    )
    (f,) = findings_for(repo.check(), "WC301")
    assert f.severity.value == "info" and "only used by tests" in f.message


@pytest.mark.parametrize(
    "caller",
    [
        {"app/core.py": "\n\ndef total_depth(node):\n    return walk(node)\n"},
        {"app/core.py": "\n\nWALKERS = [walk]\n"},
        {"app/main.py": "\n\ndef go(node):\n    from app.core import walk\n    return walk(node)\n"},
        {"app/main.py": "\n\nimport app.core\n\ndef walk(node):\n    return app.core.walk(node)\n"},
        {
            "app/__init__.py": "from app.core import *\n",
            "app/main.py": "\n\ndef walk(node):\n    from app import walk\n    return walk(node)\n",
        },
    ],
    ids=["same module", "table", "other module", "wrapper of the same name", "wrapper that imports it by star"],
)
def test_wc301_silent_for_recursive_function_called_from_outside(repo, caller):
    core = dedent(BASE["app/core.py"]) + "\n\ndef walk(node):\n    return walk(node.next) if node else 0\n"
    files = {"app/__init__.py": "", "app/core.py": core, "app/main.py": dedent(BASE["app/main.py"])}
    for path, text in caller.items():
        files[path] += text
    repo.write(files)
    assert not [f for f in findings_for(repo.check(), "WC301") if f.path == "app/core.py" and "`walk`" in f.message]


def test_wc301_silent_when_wired_decorated_or_exported(repo):
    repo.write(
        {
            "app/core.py": dedent(BASE["app/core.py"])
            + """

def send_invoice(order):
    return order


@app_route("/x")
def view():
    return 1


def main():
    return 0
""",
            "app/main.py": "from app.core import send_invoice\n"
            + dedent(BASE["app/main.py"])
            + "\n\ndef go(o):\n    return send_invoice(o)\n",
        }
    )
    flagged = {f.symbol for f in findings_for(repo.check(), "WC301")}
    assert flagged == {"go"}  # the new caller itself is unused; what it calls is wired


# WC302 ------------------------------------------------------------------------------
def test_wc302_new_module_never_imported(repo):
    repo.write({"app/billing.py": "def charge(x):\n    return x\n"})
    (f,) = findings_for(repo.check(), "WC302")
    assert "app.billing" in f.message and f.severity.value in ("error", "warning")
    assert not findings_for(repo.check(), "WC301")  # reported once, at module level


def test_wc302_skips_locustfile_but_not_an_unused_neighbor(repo):
    locustfile = "from locust import HttpUser\n\nclass WebsiteUser(HttpUser):\n    pass\n"
    repo.write(
        {
            "locustfile.py": locustfile,
            "load/locustfile.py": locustfile,
            "unused.py": "def run(): pass\n",
        }
    )
    (finding,) = findings_for(repo.check(), "WC302")
    assert "`unused`" in finding.message


@pytest.mark.parametrize(
    "files",
    [
        {"alembic/env.py": "VALUE = 1", "alembic/script.py.mako": ""},
        {"migrations/env.py": "VALUE = 1", "migrations/versions/.gitkeep": ""},
        {"db/env.py": "import alembic"},
        {"db/env.py": "from alembic.config import Config"},
    ],
)
def test_wc302_skips_alembic_env(repo, files):
    repo.write(files)
    assert not findings_for(repo.check(), "WC302")


def test_wc302_still_reports_unused_modules_near_alembic(repo):
    repo.write(
        {
            "config/env.py": "VALUE = 1",
            "db/env.py": "import alembic_helpers",
            "db/versions": "",
            "alembic/script.py.mako": "",
            "alembic/helper.py": "import alembic",
        }
    )
    reported = {f.path for f in findings_for(repo.check(), "WC302")}
    assert reported == {"config/env.py", "db/env.py", "alembic/helper.py"}


def test_wc302_silent_for_a_pyw_script(repo):
    # A .pyw file is a Windows GUI script, not an importable module: it must be
    # checked like Python code but never flagged as an unwired module.
    repo.write({"app/gui.pyw": "def run():\n    return 'gui'\n"})
    result = repo.check()
    assert result.files_checked == ["app/gui.pyw"]
    assert result.findings == []


def test_pyw_script_is_parsed_and_checked(repo):
    repo.write({"app/gui.pyw": "def run():\n    return missing_window()\n"})
    (f,) = repo.check().findings
    assert (f.rule, f.path, f.line) == ("WC104", "app/gui.pyw", 2)
    assert "missing_window" in f.message


def test_wc302_is_an_error_when_every_sibling_is_imported(tmp_path):
    from helpers_repo import Repo

    repo = (
        Repo(tmp_path)
        .write(
            {
                "svc/__init__.py": "",
                "svc/a.py": "def fa():\n    return 1\n",
                "svc/b.py": "def fb():\n    return 2\n",
                "svc/c.py": "def fc():\n    return 3\n",
                # each sibling is used by a different module, so there is no single hub
                "x.py": "from svc.a import fa\n\n\ndef ux():\n    return fa()\n",
                "y.py": "from svc.b import fb\n\n\ndef uy():\n    return fb()\n",
                "z.py": "from svc.c import fc\n\n\ndef uz():\n    return fc()\n",
            }
        )
        .commit()
    )
    repo.write({"svc/d.py": "def fd():\n    return 4\n"})
    (f,) = findings_for(repo.check(), "WC302")
    assert f.severity.value == "error" and "3 of its 3 sibling modules" in f.message


def test_wc302_silent_when_siblings_are_loaded_dynamically(tmp_path):
    from helpers_repo import Repo

    files = {"rules/__init__.py": ""}
    files.update({f"rules/r{i}.py": f"def check{i}():\n    return {i}\n" for i in range(4)})
    repo = Repo(tmp_path).write(files).commit()
    repo.write({"rules/r9.py": "def check9():\n    return 9\n"})
    assert not findings_for(repo.check(), "WC302")


def test_wc302_silent_when_imported_or_entry_point(repo):
    repo.write(
        {
            "app/billing.py": "def charge(x):\n    return x\n",
            "app/main.py": "from app.billing import charge\n" + dedent(BASE["app/main.py"]),
            "scripts/tool.py": "print(1)\n",
            "app/cli.py": "def main():\n    pass\n\nif __name__ == '__main__':\n    main()\n",
        }
    )
    assert not findings_for(repo.check(), "WC302")


@pytest.mark.parametrize("path", ["wsgi.py", "asgi.py", "settings.py", "urls.py"])
def test_wc302_silent_for_top_level_entry_files(tmp_path, path):
    repo = Repo(tmp_path).write({"README.md": "Project\n"}).commit()
    repo.write({path: "VALUE = 1\n"})
    assert not findings_for(repo.check(), "WC302")


@pytest.mark.parametrize("path", ["my_wsgi.py", "helper.py"])
def test_wc302_still_reports_unimported_top_level_module(tmp_path, path):
    repo = Repo(tmp_path).write({"README.md": "Project\n"}).commit()
    repo.write({path: "VALUE = 1\n"})
    (f,) = findings_for(repo.check(), "WC302")
    assert f.path == path


@pytest.mark.parametrize("statement", ["import two", "from two import f"])
def test_wc302_counts_bare_import_between_neighboring_scripts(tmp_path, statement):
    repo = Repo(tmp_path).write({"README.md": "Scripts\n"}).commit()
    repo.write(
        {
            "flat/one.py": statement + "\n\nif __name__ == '__main__':\n    print('hello')\n",
            "flat/two.py": "def f():\n    return 1\n",
        }
    )
    assert not findings_for(repo.check(), "WC302")


def test_wc302_does_not_count_bare_import_from_another_directory(tmp_path):
    repo = Repo(tmp_path).write({"other/one.py": "import two\n"}).commit()
    repo.write({"flat/two.py": "def f():\n    return 1\n"})
    (f,) = findings_for(repo.check(), "WC302")
    assert f.symbol == "flat.two"


def test_wc302_does_not_treat_absolute_import_as_a_package_relative_import(tmp_path):
    repo = Repo(tmp_path).write({"pkg/__init__.py": "", "pkg/one.py": "import two\n"}).commit()
    repo.write({"pkg/two.py": "def f():\n    return 1\n"})
    (f,) = findings_for(repo.check(), "WC302")
    assert f.symbol == "pkg.two"


def test_wc302_silent_when_named_in_config(repo):
    repo.write(
        {
            "pyproject.toml": '[project]\nname = "app"\n[project.scripts]\nbill = "app.billing:charge"\n',
            "app/billing.py": "def charge(x=1):\n    return x\n",
        }
    )
    assert not findings_for(repo.check(), "WC302")


@pytest.mark.parametrize(
    "config_path, config_body",
    [
        ("serverless.yml", "functions:\n  pay:\n    handler: app/fn.handler\n"),
        ("deploy.json", '{"functions": {"pay": {"handler": "app/fn.handler"}}}\n'),
    ],
)
def test_wc302_silent_when_named_as_slash_handler_in_yaml_or_json(repo, config_path, config_body):
    repo.write(
        {
            config_path: config_body,
            "app/fn.py": "def handler(event, context):\n    return {'ok': True}\n",
        }
    )
    res = repo.check()
    assert not findings_for(res, "WC302")
    assert not findings_for(res, "WC301")


@pytest.mark.parametrize(
    "config_path, config_body",
    [
        ("deploy/app-worker.service", "[Service]\nExecStart=/usr/bin/python -m app.worker\n"),
        ("deploy/app-worker.timer", "[Timer]\nUnit=app-worker.service\nExecStart=/usr/bin/python -m app.worker\n"),
        ("crontab", "*/5 * * * * /usr/bin/python -m app.worker\n"),
    ],
)
def test_wc302_silent_when_a_unit_or_crontab_starts_the_module(repo, config_path, config_body):
    repo.write(
        {
            config_path: config_body,
            "app/worker.py": "def run():\n    return 1\n",
            "app/orphan.py": "def lost():\n    return 2\n",
        }
    )
    reported = {f.path for f in findings_for(repo.check(), "WC302")}
    assert "app/worker.py" not in reported
    assert "app/orphan.py" in reported


def test_wc302_still_reports_when_yaml_only_has_docs_path_or_url(repo):
    from wirecheck.config import load_config
    from wirecheck.index import build_index

    repo.write(
        {
            "serverless.yml": (
                "docs: docs/readme.md\nguide: app/readme.md\nhomepage: https://example.com/app/fn.handler\n"
            ),
            "app/readme.py": "def md():\n    return 'doc'\n",
            "app/fn.py": "def handler(event, context):\n    return {'ok': True}\n",
        }
    )
    idx = build_index(repo.root, load_config(repo.root), use_cache=False)
    assert not idx.config_mentions("docs.readme")
    assert not idx.config_mentions("app.readme")
    assert not idx.config_mentions("app.fn")
    symbols = {f.symbol for f in findings_for(repo.check(), "WC302")}
    assert {"app.readme", "app.fn"} <= symbols


# WC303 ------------------------------------------------------------------------------
def test_wc303_handler_not_registered_in_hub(repo):
    repo.write({"app/handlers/archive.py": "def handle(): return 'archive'\n"})
    (f,) = findings_for(repo.check(), "WC303")
    assert "app/handlers/__init__.py" in f.message and "3 of its 3" in f.message
    assert not findings_for(repo.check(), "WC302")


def test_wc303_silent_once_registered(repo):
    repo.write(
        {
            "app/handlers/archive.py": "def handle(): return 'archive'\n",
            "app/handlers/__init__.py": "from app.handlers import archive, create, delete, update\n\n"
            "registry = [archive, create, delete, update]\n",
        }
    )
    assert not findings_for(repo.check(), "WC303")


def test_wc303_silent_for_route_different_methods_and_kwargs(repo):
    repo.write(
        {
            "app/main.py": dedent(BASE["app/main.py"])
            + dedent("""
                @app.route("/c", methods=["GET"])
                def get_c():
                    return "get"

                @app.route("/c", methods=["POST"])
                def post_c():
                    return "post"

                @app.get("/h", host="a.example.com")
                def h_a():
                    return "a"

                @app.get("/h", host="b.example.com")
                def h_b():
                    return "b"

                @app.get("/v")
                @version(1)
                def v1():
                    return "1"

                @app.get("/v")
                @version(2)
                def v2():
                    return "2"
            """),
        }
    )
    assert not findings_for(repo.check(), "WC303")


def test_wc303_silent_for_branches_factories_reassignment_and_non_router(repo):
    repo.write(
        {
            "app/main.py": dedent(BASE["app/main.py"])
            + dedent("""
                if True:
                    @app.get("/branch")
                    def branch_a():
                        return "a"
                else:
                    @app.get("/branch")
                    def branch_b():
                        return "b"

                def factory_one():
                    app = FastAPI()
                    @app.get("/f")
                    def f1():
                        return 1

                def factory_two():
                    app = FastAPI()
                    @app.get("/f")
                    def f2():
                        return 2

                app = FastAPI()
                @app.get("/reassigned")
                def r1():
                    return 1

                app = FastAPI()
                @app.get("/reassigned")
                def r2():
                    return 2

                cli = CustomCli()
                @cli.get("/cmd")
                def c1():
                    return 1

                @cli.get("/cmd")
                def c2():
                    return 2
            """),
        }
    )
    assert not findings_for(repo.check(), "WC303")


# WC304 ------------------------------------------------------------------------------
def test_wc304_co_change_partner_missed(tmp_path):
    repo = Repo(tmp_path).write({"app/__init__.py": "", "app/models.py": "A = 0\n", "app/schema.py": "S = 0\n"})
    repo.commit("init")
    for i in range(1, 24):
        repo.write({"app/models.py": f"A = {i}\n", "app/schema.py": f"S = {i}\n"}).commit(f"c{i}")
    repo.write({"app/models.py": "A = 100\nB = 1\n"})
    (f,) = findings_for(repo.check(), "WC304")
    assert f.path == "app/models.py" and "app/schema.py" in f.message and "24 past commits" in f.message


def test_wc304_silent_when_partner_changed_or_history_short(tmp_path):
    repo = Repo(tmp_path).write({"app/__init__.py": "", "app/models.py": "A = 0\n", "app/schema.py": "S = 0\n"})
    repo.commit("init")
    for i in range(1, 24):
        repo.write({"app/models.py": f"A = {i}\n", "app/schema.py": f"S = {i}\n"}).commit(f"c{i}")
    repo.write({"app/models.py": "A = 100\n", "app/schema.py": "S = 100\n"})
    assert not findings_for(repo.check(), "WC304")
    short = Repo(tmp_path / "short").write({"m.py": "A = 0\n", "s.py": "S = 0\n"}).commit()
    for i in range(1, 6):
        short.write({"m.py": f"A = {i}\n", "s.py": f"S = {i}\n"}).commit(f"c{i}")
    short.write({"m.py": "A = 9\n"})
    assert not findings_for(short.check(), "WC304")


@pytest.mark.parametrize(
    "template_name",
    [".env.example", ".env.sample", ".env.template", ".env.dist", "env.example", ".env.local.example"],
)
def test_wc304_new_env_var_missing_from_env_template(tmp_path, template_name):
    repo = (
        Repo(tmp_path)
        .write(
            {
                template_name: "DATABASE_URL=postgres://localhost/app\n",
                "app/__init__.py": "",
                "app/billing.py": "import os\n\ndef db_url():\n    return os.environ['DATABASE_URL']\n",
            }
        )
        .commit()
    )
    repo.write(
        {
            "app/billing.py": (
                "import os\n\n"
                "def db_url():\n"
                "    return os.environ['DATABASE_URL']\n\n"
                "def stripe_key():\n"
                "    return os.environ['STRIPE_KEY']\n"
            )
        }
    )
    (f,) = findings_for(repo.check(), "WC304")
    assert f.path == "app/billing.py"
    assert f.line == 7
    assert f.symbol == "STRIPE_KEY"
    assert "STRIPE_KEY" in f.message and template_name in f.message
    assert template_name in f.hint


def test_wc304_detects_from_os_import_environ(tmp_path):
    repo = Repo(tmp_path).write({".env.example": "APP_ENV=dev\n", "app/__init__.py": "", "app/cfg.py": ""}).commit()
    repo.write({"app/cfg.py": "from os import environ as env\n\nSECRET = env['API_SECRET']\n"})
    (f,) = findings_for(repo.check(), "WC304")
    assert f.symbol == "API_SECRET" and f.line == 3


def test_wc304_env_var_near_misses_stay_silent(tmp_path):
    repo = (
        Repo(tmp_path)
        .write(
            {
                ".env.example": "DATABASE_URL=postgres://localhost/app\nexport REDIS_URL=redis://localhost\n# OPTIONAL_TOKEN=\n",
                "app/__init__.py": "",
                "app/cfg.py": "import os\n\nLEGACY = os.environ['LEGACY_UNDOCUMENTED']\n",
            }
        )
        .commit()
    )
    repo.write(
        {
            "app/cfg.py": (
                "import contextlib\n"
                "import os\n\n"
                "LEGACY = os.environ['LEGACY_UNDOCUMENTED']\n"
                "DB = os.environ['DATABASE_URL']\n"
                "REDIS = os.environ['REDIS_URL']\n"
                "OPT = os.environ['OPTIONAL_TOKEN']\n"
                "SOFT1 = os.environ.get('MISSING_SOFT')\n"
                "SOFT2 = os.getenv('MISSING_GETENV')\n"
                "HOME = os.environ['HOME']\n"
                "PATH = os.environ['PATH']\n"
                "CI = os.environ['CI']\n"
                "GH = os.environ['GITHUB_ACTIONS']\n"
                "if 'GUARDED_KEY' in os.environ:\n"
                "    G1 = os.environ['GUARDED_KEY']\n"
                "G2 = os.environ['INLINE_GUARD'] if 'INLINE_GUARD' in os.environ else ''\n"
                "OK = 'AND_GUARD' in os.environ and os.environ['AND_GUARD']\n"
                "if os.environ.get('GET_GUARD'):\n"
                "    G_GET = os.environ['GET_GUARD']\n"
                "with contextlib.suppress(KeyError):\n"
                "    G_SUPPRESS = os.environ['SUPPRESS_GUARD']\n"
                "def early_return():\n"
                "    if 'EARLY_GUARD' not in os.environ:\n"
                "        return None\n"
                "    return os.environ['EARLY_GUARD']\n"
                "try:\n"
                "    G3 = os.environ['TRY_GUARD']\n"
                "except KeyError:\n"
                "    G3 = ''\n"
                "os.environ['MODE'] = 'x'\n"
                "MODE = os.environ['MODE']\n"
                "os.environ.setdefault('MODE2', 'y')\n"
                "MODE2 = os.environ['MODE2']\n"
                "os.environ['WRITTEN_KEY'] = '1'\n"
                "del os.environ['WRITTEN_KEY']\n"
                "def dyn(name):\n"
                "    return os.environ[name]\n"
            ),
            "tests/test_cfg.py": "import os\n\ndef test_env():\n    return os.environ['TEST_ONLY_SECRET']\n",
        }
    )
    assert not findings_for(repo.check(), "WC304")


def test_wc304_env_template_with_utf8_bom(tmp_path):
    repo = (
        Repo(tmp_path)
        .write({".env.example": "\ufeffFIRST_KEY=abc\nSECOND_KEY=xyz\n", "app/__init__.py": "", "app/cfg.py": ""})
        .commit()
    )
    repo.write({"app/cfg.py": "import os\n\nKEY = os.environ['FIRST_KEY']\n"})
    assert not findings_for(repo.check(), "WC304")


def test_wc304_silent_when_set_via_update_or_ior(tmp_path):
    repo = Repo(tmp_path).write({".env.example": "APP_ENV=dev\n", "app/__init__.py": "", "app/cfg.py": ""}).commit()
    repo.write(
        {
            "app/cfg.py": (
                "import os\n\n"
                "os.environ.update({'UPD_DICT': '1'})\n"
                "A = os.environ['UPD_DICT']\n"
                "os.environ.update(UPD_KW='2')\n"
                "B = os.environ['UPD_KW']\n"
                "os.environ |= {'IOR_KEY': '3'}\n"
                "C = os.environ['IOR_KEY']\n"
            )
        }
    )
    assert not findings_for(repo.check(), "WC304")


def test_wc304_silent_when_env_read_moved_across_files(tmp_path):
    repo = (
        Repo(tmp_path)
        .write(
            {
                ".env.example": "APP_ENV=dev\n",
                "app/__init__.py": "",
                "app/old.py": "import os\n\nLEGACY = os.environ['MOVED_KEY']\n",
                "app/new.py": "import os\n",
            }
        )
        .commit()
    )
    repo.write(
        {
            "app/old.py": "import os\n",
            "app/new.py": "import os\n\nLEGACY = os.environ['MOVED_KEY']\n",
        }
    )
    assert not findings_for(repo.check(), "WC304")


@pytest.mark.parametrize("private_name", [".env", ".env.local", "env"])
def test_wc304_private_env_files_are_not_templates(tmp_path, private_name):
    repo = (
        Repo(tmp_path)
        .write(
            {
                private_name: "DATABASE_URL=postgres://localhost/app\n",
                "app/__init__.py": "",
                "app/billing.py": "import os\n\ndef db_url():\n    return os.environ['DATABASE_URL']\n",
            }
        )
        .commit()
    )
    repo.write({"app/billing.py": "import os\n\ndef stripe_key():\n    return os.environ['STRIPE_KEY']\n"})
    assert not findings_for(repo.check(), "WC304")


def test_wc304_silent_without_env_template_file(repo):
    repo.write({"app/core.py": "import os\n\nKEY = os.environ['STRIPE_KEY']\n"})
    assert not findings_for(repo.check(), "WC304")


# WC305 ------------------------------------------------------------------------------
def test_wc305_new_method_never_called(repo):
    repo.write(
        {
            "app/cart.py": "class Cart:\n    def recalculate_everything(self):\n        return 1\n",
            "app/main.py": "from app.cart import Cart\n" + dedent(BASE["app/main.py"]),
        }
    )
    (f,) = findings_for(repo.check(), "WC305")
    assert "Cart.recalculate_everything" in f.message


def test_wc305_silent_for_framework_hooks_and_called_methods(repo):
    repo.write(
        {
            "app/views.py": "import json\n\nclass V(json.JSONEncoder):\n    def default(self, o):\n        return o\n",
            "app/cart.py": "class Cart:\n    def total(self):\n        return 1\n\ndef use(c):\n    return c.total()\n",
            "app/main.py": "from app import views, cart\n" + dedent(BASE["app/main.py"]),
        }
    )
    assert not findings_for(repo.check(), "WC305")


# WC306 / WC307 -----------------------------------------------------------------------
def test_wc306_copied_helper(repo):
    repo.write(
        {
            "app/main.py": dedent(BASE["app/main.py"])
            + """

def sum_prices(rows):
    acc = 0
    for row in rows:
        acc += row.price
    return acc
"""
        }
    )
    (f,) = findings_for(repo.check(), "WC306")
    assert "app.core.total" in f.hint and "app/core.py" in f.message


def test_wc306_two_new_helpers(repo):
    helper = """
        def slug(text):
            text = text.strip()
            words = text.lower().split()
            return "-".join(words)
    """
    repo.write({"app/b.py": helper, "app/a.py": helper})
    (f,) = findings_for(repo.check(), "WC306")
    assert f.path == "app/b.py" and "app/a.py:1" in f.message and "app.a.slug" in f.hint


def test_wc306_new_helpers_with_different_logic(repo):
    repo.write(
        {
            "app/a.py": "def clean(s):\n    s = s.strip()\n    s = s.lower()\n    return s\n",
            "app/b.py": "def clean(s):\n    s = s.strip()\n    s = s.upper()\n    return s\n",
        }
    )
    assert not findings_for(repo.check(), "WC306")


def test_wc307_reinvented_helper(repo):
    repo.write(
        {
            "app/views.py": "def format_money(amount, currency):\n    return str(amount) + currency\n",
            "app/main.py": "import app.views\n" + dedent(BASE["app/main.py"]),
        }
    )
    (f,) = findings_for(repo.check(), "WC307")
    assert "app.core" in f.message


def test_wc306_wc307_silent_for_different_logic_and_params(repo):
    repo.write(
        {
            "app/views.py": "def format_money(value, ctx, extra):\n    return value\n",
            "app/main.py": "import app.views\n" + dedent(BASE["app/main.py"]),
        }
    )
    result = repo.check()
    assert not findings_for(result, "WC306") and not findings_for(result, "WC307")


def test_wc303_silent_for_private_or_directly_used_helper(repo):
    repo.write(
        {
            "app/handlers/_shared.py": "def util(): return 1\n",
            "app/handlers/helpers.py": "def util2(): return 2\n",
            "app/handlers/create.py": "from app.handlers.helpers import util2\n\ndef handle(): return util2()\n",
        }
    )
    assert not findings_for(repo.check(), "WC303")


def test_wc303_duplicate_route_same_method_and_path(repo):
    repo.write(
        {
            "app/main.py": dedent(BASE["app/main.py"])
            + dedent("""
                @app.get("/cart")
                def cart():
                    return "cart"

                @app.get("/cart")
                def show_cart():
                    return "show_cart"
            """),
        }
    )
    (f,) = findings_for(repo.check(), "WC303")
    assert "show_cart" in f.message and "cart" in f.message


def test_wc303_duplicate_route_with_fastapi_keywords(repo):
    repo.write(
        {
            "app/main.py": dedent(BASE["app/main.py"])
            + dedent("""
                @app.get("/cart", tags=["shop"])
                def cart():
                    return "cart"

                @app.get("/cart", tags=["api"], status_code=200, summary="Show cart")
                def show_cart():
                    return "show_cart"
            """),
        }
    )
    (f,) = findings_for(repo.check(), "WC303")
    assert "show_cart" in f.message and "cart" in f.message


def test_wc303_silent_for_flask_matching_keywords(repo):
    repo.write(
        {
            "app/main.py": dedent(BASE["app/main.py"])
            + dedent("""
                @app.get("/a", subdomain="one")
                def a_one():
                    return "one"

                @app.get("/a", subdomain="two")
                def a_two():
                    return "two"

                @app.get("/b", defaults={"page": 1})
                def b_one():
                    return "one"

                @app.get("/b", defaults={"page": 2})
                def b_two():
                    return "two"

                @app.get("/c", websocket=True)
                def c_one():
                    return "one"

                @app.get("/c", websocket=True)
                def c_two():
                    return "two"

                @app.get("/d", **options)
                def d_one():
                    return "one"

                @app.get("/d", **options)
                def d_two():
                    return "two"
            """),
        }
    )
    assert not findings_for(repo.check(), "WC303")


def test_wc303_silent_for_different_methods_or_non_string_path(repo):
    repo.write(
        {
            "app/main.py": dedent(BASE["app/main.py"])
            + dedent("""
                CART_PATH = "/cart"

                @app.get("/cart")
                def get_cart():
                    return "get"

                @app.post("/cart")
                def post_cart():
                    return "post"

                @app.get(CART_PATH)
                def dynamic_cart():
                    return "dyn"

                @app.get(CART_PATH)
                def dynamic_cart_2():
                    return "dyn2"
            """),
        }
    )
    assert not findings_for(repo.check(), "WC303")


def test_wc303_old_duplicate_route_stays_silent_when_the_function_line_changes(repo):
    routes = '@app.get("/cart")\ndef cart(): ...\n\n\n@app.get("/cart")\ndef show_cart(): ...\n'
    repo.write({"app/web.py": "from fastapi import FastAPI\n\napp = FastAPI()\n\n\n" + routes}).commit("old duplicate")
    repo.write({"app/web.py": (repo.root / "app/web.py").read_text().replace("def show_cart()", "def show_cart(q)")})
    assert not findings_for(repo.check(), "WC303")


# WC303: a route that an earlier one hides ---------------------------------------------


def two_routes(first, second, setup="from fastapi import FastAPI\n\napp = FastAPI()"):
    """A module where `user` comes before `me`; each route is `get /path`."""
    code = setup + "\n"
    for route, name in ((first, "user"), (second, "me")):
        method, path = route.split(" ", 1)
        code += f"\n\n@app.{method}({path!r})\ndef {name}():\n    return {name!r}\n"
    return code


def test_wc303_fixed_path_below_a_path_with_a_parameter(repo):
    repo.write({"app/web.py": two_routes("get /users/{id}", "get /users/me")})
    (f,) = findings_for(repo.check(), "WC303")
    assert (f.path, f.line, f.severity) == ("app/web.py", 11, Severity.WARNING)
    for part in ("'/users/me'", "`me`", "`/users/{id}`", "`user` (line 6)"):
        assert part in f.message
    assert "Move `me` above `user` (app/web.py:6)" in f.hint


HIDDEN_ROUTES = [
    ("get /users/{id}/posts", "get /users/me/posts"),
    ("get /{kind}/{id}", "get /users/me"),
    ("get /{kind}/{id}", "get /users/{name}"),
    ("get /users/{id}", "get /users/{id:int}"),
    ("get /users/{id}", "get /users/user-{id}"),
    ("get /users/{id:int}", "get /users/42"),
    ("get /prices/{price:float}", "get /prices/{price:int}"),
    ("get /files/{name}.json", "get /files/index.json"),
    ("get /files/{rest:path}", "get /files/a/b"),
    ("get /files/{rest:path}", "get /files/"),
    ("get /{rest:path}", "get /files/{rest:path}"),
]


def test_wc303_reports_hidden_routes(repo):
    repo.write({f"app/web{i}.py": two_routes(*pair) for i, pair in enumerate(HIDDEN_ROUTES)})
    found = {f.path: f for f in findings_for(repo.check(), "WC303")}
    for i, pair in enumerate(HIDDEN_ROUTES):
        f = found.get(f"app/web{i}.py")
        assert f is not None and "never reached" in f.message and "Move `me` above `user`" in f.hint, pair


def test_wc303_does_not_suggest_to_move_a_route_that_matches_the_same(repo):
    repo.write({"app/web.py": two_routes("get /users/{id}", "get /users/{name}")})
    (f,) = findings_for(repo.check(), "WC303")
    assert "Move" not in f.hint and "distinct path" in f.hint


REACHED_ROUTES = [
    ("get /users/me", "get /users/{id}"),  # the right order
    ("get /users/{id}", "post /users/me"),
    ("get /users/{id:int}", "get /users/me"),
    ("get /users/{id:uuid}", "get /users/me"),
    ("get /users/{id:int}", "get /users/{name}"),
    ("get /users/{id:int}", "get /users/{price:float}"),
    ("get /users/{id}", "get /users/"),
    ("get /users/{id}", "get /users/me/"),
    ("get /users/{id}", "get /users/me/posts"),
    ("get /users/{id}", "get /users/{rest:path}"),
    ("get /users/{id}", "get /posts/me"),
    ("get /files/{name}.json", "get /files/index.xml"),
    ("get /files/{name}.json", "get /files/indexxjson"),
    ("get /files/{rest:path}", "get /files"),
    ("get /{rest:path}/edit", "get /users/me"),
    ("get /users/{id:slug}", "get /users/me"),  # a type of the project itself
    ("get /users/{id}", "get /users/{id:slug}"),
]


def test_wc303_silent_when_the_later_route_is_reached(repo):
    repo.write({f"app/web{i}.py": two_routes(*pair) for i, pair in enumerate(REACHED_ROUTES)})
    found = {f.path for f in findings_for(repo.check(), "WC303")}
    assert not [pair for i, pair in enumerate(REACHED_ROUTES) if f"app/web{i}.py" in found]


@pytest.mark.parametrize(
    "setup",
    [
        "from fastapi import APIRouter as Router\n\napp = Router(prefix='/api')",
        "import fastapi\n\napp = fastapi.FastAPI()",
        "import fastapi.routing\n\napp = fastapi.routing.APIRouter()",
        "from starlette.applications import Starlette\n\napp = Starlette()",
    ],
)
def test_wc303_hidden_route_on_each_kind_of_router(repo, setup):
    repo.write({"app/web.py": two_routes("route /users/{id}", "route /users/me", setup)})
    assert len(findings_for(repo.check(), "WC303")) == 1


@pytest.mark.parametrize(
    "setup",
    [
        "from flask import Flask\n\napp = Flask(__name__)",
        "from app.router import APIRouter\n\napp = APIRouter()",  # the project's own class
        "from app.server import app",
        "from fastapi import APIRouter\nfrom app.routes import Custom\n\napp = APIRouter(route_class=Custom)",
    ],
)
def test_wc303_hidden_route_silent_for_other_routers(repo, setup):
    repo.write({"app/web.py": two_routes("get /users/{id}", "get /users/me", setup)})
    assert not findings_for(repo.check(), "WC303")


def test_wc303_hidden_route_silent_for_flask_paths(repo):
    setup = "from flask import Flask\n\napp = Flask(__name__)"
    repo.write({"app/web.py": two_routes("get /users/<id>", "get /users/me", setup)})
    assert not findings_for(repo.check(), "WC303")


def test_wc303_hidden_route_needs_every_method(repo):
    code = two_routes("route /users/{id}", "route /users/me")
    first, second = "'/users/{id}'", "'/users/me'"
    wide = code.replace(second, second + ", methods=['GET', 'POST']")
    repo.write({"app/web.py": wide})
    assert not findings_for(repo.check(), "WC303")  # POST still reaches `me`
    repo.write({"app/web.py": wide.replace(first, first + ", methods=['POST', 'GET', 'PUT']")})
    assert len(findings_for(repo.check(), "WC303")) == 1


def test_wc303_hidden_route_silent_on_another_object_or_in_a_branch(repo):
    first, second = two_routes("get /users/{id}", "get /users/me").split("\n\n\n@app.get('/users/me')")
    second = "@app.get('/users/me')" + second
    setup, user = first.split("\n\n\n")
    branch = f"{setup}\n\nif DEBUG:\n" + "\n".join(f"    {line}" for line in user.splitlines())
    for code in (f"{first}\n\napp = FastAPI()\n\n\n{second}", f"{branch}\n\n\n{second}"):
        repo.write({"app/web.py": code})
        assert not findings_for(repo.check(), "WC303")


def test_wc303_hidden_route_is_reported_when_either_route_is_new(repo):
    code = two_routes("get /users/{id}", "get /users/me")
    for old in ("user", "me"):
        path = "/users/{id}" if old == "user" else "/users/me"
        base = f"from fastapi import FastAPI\n\napp = FastAPI()\n\n\n@app.get({path!r})\ndef {old}():\n    return {old!r}\n"
        repo.write({"app/web.py": base}).commit(old)
        repo.write({"app/web.py": code})
        (f,) = findings_for(repo.check(), "WC303")
        assert f.line == 11
    repo.commit("both")
    repo.write({"app/web.py": code.replace("return 'me'", "return 'myself'")})
    assert not findings_for(repo.check(), "WC303")


@pytest.mark.parametrize("body", ["return vars()", "del retries\n    return url"])
def test_wc301_a_parameter_that_is_used_or_dropped_on_purpose_is_silent(repo, body):
    repo.write({"app/net.py": "def load(url):\n    return url\n"}).commit()
    repo.write({"app/net.py": f"def load(url, retries=3):\n    {body}\n"})
    assert not findings_for(repo.check(), "WC301")


def test_wc301_a_parameter_that_a_subclass_reads_is_silent(repo):
    code = "class Base:\n    def go(self, a{0}):\n        return a\n\n\nclass Sub(Base):\n    def go(self, a{0}):\n        return a{1}\n"
    repo.write({"app/net.py": code.format("", "")}).commit()
    repo.write({"app/net.py": code.format(", b=1", " + b")})
    assert not findings_for(repo.check(), "WC301")


def test_wc302_module_used_by_a_pyw_script_is_wired(tmp_path):
    repo = Repo(tmp_path).write({"app/__init__.py": ""}).commit()
    repo.write({"app/lib.py": "def start():\n    return 1\n", "app/gui.pyw": "from app.lib import start\nstart()\n"})
    assert not findings_for(repo.check(), "WC302")


# WC303: the same route in two files ---------------------------------------------------


def shop_route(path="/cart", method="get", source="from app.server import app", name="show_cart"):
    return f"{source}\n\n\n@app.{method}({path!r})\ndef {name}():\n    return {name!r}\n"


SHARED_APP = {
    "app/server.py": "from fastapi import FastAPI\n\napp = FastAPI()\n",
    "app/cart.py": shop_route(name="cart"),
}


@pytest.mark.parametrize("source", ["from app.server import app", "from .server import app"])
def test_wc303_duplicate_route_in_another_file(repo, source):
    repo.write(SHARED_APP).commit("routes")
    repo.write({"app/shop.py": shop_route(source=source)})
    (f,) = findings_for(repo.check(), "WC303")
    assert (f.path, f.line) == ("app/shop.py", 4)
    for part in ("show_cart", "`cart`", "app/cart.py:4", "app.server", "order of the imports"):
        assert part in f.message


def test_wc303_duplicate_route_in_two_new_files_is_reported_once(repo):
    repo.write({**SHARED_APP, "app/shop.py": shop_route()})
    (f,) = findings_for(repo.check(), "WC303")
    assert f.path == "app/shop.py" and "app/cart.py:4" in f.message


def test_wc303_silent_for_root_routes_on_two_routers(repo):
    module = "from fastapi import APIRouter\n\nrouter = APIRouter()\n\n\n@router.get('/')\ndef index(): ...\n"
    repo.write({"app/cart.py": module, "app/shop.py": module})
    assert not findings_for(repo.check(), "WC303")


def test_wc303_silent_for_routers_imported_from_different_modules(repo):
    router = "from fastapi import APIRouter\n\napp = APIRouter()\n"
    repo.write(
        {
            "app/cart_router.py": router,
            "app/shop_router.py": router,
            "app/cart.py": shop_route(source="from app.cart_router import app"),
            "app/shop.py": shop_route(source="from app.shop_router import app"),
        }
    )
    assert not findings_for(repo.check(), "WC303")


@pytest.mark.parametrize(
    "shop",
    [
        shop_route(path="/basket"),
        shop_route(method="post"),
        shop_route() + "\n\napp = None\n",  # the name is something else here
        shop_route(source="from app.server import app\nfrom fastapi import FastAPI\n\napp = FastAPI()"),
        "def build():\n    " + shop_route().replace("\n", "\n    "),  # registered only when called
    ],
)
def test_wc303_silent_for_near_misses_across_files(repo, shop):
    repo.write(SHARED_APP).commit("routes")
    repo.write({"app/shop.py": shop})
    assert not findings_for(repo.check(), "WC303")


@pytest.mark.parametrize(
    "server",
    [
        "from app.factory import make\n\napp = make()\n",  # may be a new object or anything else
        "from fastapi import FastAPI\n\napp = FastAPI()\napp = FastAPI()\n",
    ],
)
def test_wc303_silent_when_the_imported_object_is_not_one_known_router(repo, server):
    repo.write({**SHARED_APP, "app/server.py": server, "app/factory.py": "def make(): ...\n"})
    repo.write({"app/shop.py": shop_route()})
    assert not findings_for(repo.check(), "WC303")


# WC303: Django urlpatterns duplicate path() -------------------------------------------


def test_wc303_django_duplicate_path_in_urlpatterns(repo):
    repo.write(
        {
            "app/urls.py": dedent("""\
                from django.urls import path

                from app.views import cart, show_cart

                urlpatterns = [
                    path("cart/", cart),
                    path("cart/", show_cart),
                ]
            """)
        }
    )
    (f,) = findings_for(repo.check(), "WC303")
    assert (f.path, f.line, f.severity) == ("app/urls.py", 7, Severity.ERROR)
    assert "show_cart" in f.message and "cart" in f.message and "line 6" in f.message
    assert "app/urls.py:6" in f.hint and "app/urls.py:7" in f.hint


def test_wc303_django_duplicate_path_with_keyword_args(repo):
    repo.write(
        {
            "app/urls.py": dedent("""\
                from django.urls import path

                from app.views import cart, show_cart

                urlpatterns = [
                    path(route="cart/", view=cart, name="cart"),
                    path(route="cart/", view=show_cart, name="show_cart"),
                ]
            """)
        }
    )
    (f,) = findings_for(repo.check(), "WC303")
    assert (f.path, f.line, f.severity) == ("app/urls.py", 7, Severity.ERROR)
    assert "show_cart" in f.message and "cart" in f.message and "line 6" in f.message
    assert "app/urls.py:6" in f.hint and "app/urls.py:7" in f.hint


@pytest.mark.parametrize(
    "import_stmt",
    [
        "import django.urls as urls",
        "from django import urls",
    ],
)
def test_wc303_django_duplicate_path_via_module_import(repo, import_stmt):
    repo.write(
        {
            "app/urls.py": dedent(f"""\
                {import_stmt}

                from app.views import cart, show_cart

                urlpatterns = [
                    urls.path("cart/", cart),
                    urls.path("cart/", show_cart),
                ]
            """)
        }
    )
    (f,) = findings_for(repo.check(), "WC303")
    assert (f.path, f.line, f.severity) == ("app/urls.py", 7, Severity.ERROR)
    assert "show_cart" in f.message and "cart" in f.message and "line 6" in f.message
    assert "app/urls.py:6" in f.hint and "app/urls.py:7" in f.hint


@pytest.mark.parametrize(
    ("source", "label"),
    [
        (
            """\
            from django.urls import path

            urlpatterns = [
                path("cart/", cart),
                path("cart", show_cart),
                path("checkout/", checkout),
            ]
            """,
            "different paths",
        ),
        (
            """\
            from django.urls import re_path

            urlpatterns = [
                re_path(r"^cart/$", cart),
                re_path(r"^cart/$", show_cart),
            ]
            """,
            "re_path duplicates",
        ),
        (
            """\
            from django.urls import include, path

            urlpatterns = [
                path("cart/", include("cart.urls")),
                path("cart/", include("shop.urls")),
                path("cart/", show_cart),
            ]
            """,
            "include duplicates",
        ),
        (
            """\
            from django.urls import path

            urlpatterns = [
                path("cart/", cart, name="cart"),
                path("cart/", cart, name="old_cart"),
            ]
            """,
            "one view under two names",
        ),
        (
            """\
            from django.urls import path

            urlpatterns = [
                path("api/", v1.urls),
                path("api/", v2.urls),
            ]
            """,
            "objects that hold many routes",
        ),
        (
            """\
            from app.routing import path

            urlpatterns = [
                path("cart/", cart),
                path("cart/", show_cart),
            ]
            """,
            "non-django path import",
        ),
        (
            """\
            urlpatterns = [
                path("cart/", cart),
                path("cart/", show_cart),
            ]
            """,
            "unimported path helper",
        ),
        (
            """\
            from django.urls import path

            CART_PATH = "cart/"
            urlpatterns = [
                path(CART_PATH, cart),
                path(CART_PATH, show_cart),
            ]
            """,
            "dynamic route",
        ),
        (
            """\
            from django.urls import path

            if DEBUG:
                urlpatterns = [path("cart/", cart)]
            else:
                urlpatterns = [path("cart/", show_cart)]
            """,
            "if/else urlpatterns",
        ),
        (
            """\
            from django.urls import path

            def build():
                urlpatterns = [
                    path("cart/", cart),
                    path("cart/", show_cart),
                ]
                return urlpatterns
            """,
            "function-local urlpatterns",
        ),
        (
            """\
            from django.urls import path

            urlpatterns: list
            """,
            "bare AnnAssign",
        ),
    ],
)
def test_wc303_django_urlpatterns_near_misses(repo, source, label):
    repo.write({"app/urls.py": dedent(source)})
    assert not findings_for(repo.check(), "WC303"), label


def test_wc303_django_duplicate_path_only_when_new(repo):
    base = dedent("""\
        from django.urls import path

        from app.views import cart, show_cart

        urlpatterns = [
            path("cart/", cart),
        ]
    """)
    both = dedent("""\
        from django.urls import path

        from app.views import cart, show_cart

        urlpatterns = [
            path("cart/", cart),
            path("cart/", show_cart),
        ]
    """)
    repo.write({"app/urls.py": base}).commit("base urls")
    repo.write({"app/urls.py": both})
    (f,) = findings_for(repo.check(), "WC303")
    assert (f.path, f.line) == ("app/urls.py", 7)
    repo.commit("both urls")
    repo.write({"app/urls.py": "# unrelated\n" + both})
    assert not findings_for(repo.check(), "WC303")
