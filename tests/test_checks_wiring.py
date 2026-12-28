"""Wiring rules WC301–WC307."""

from textwrap import dedent

import pytest

from helpers_repo import Repo, findings_for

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
def test_wc301_new_function_nobody_calls(repo):
    repo.write({"app/core.py": dedent(BASE["app/core.py"]) + "\n\ndef send_invoice(order):\n    return order\n"})
    (f,) = findings_for(repo.check(), "WC301")
    assert "send_invoice" in f.message and f.severity.value == "warning"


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


def test_wc301_new_parameter_the_body_never_reads(repo):
    core = dedent(BASE["app/core.py"]).replace(
        "def format_money(amount, currency):", "def format_money(amount, currency, retries=3):"
    )
    repo.write({"app/core.py": core})
    messages = [f.message for f in findings_for(repo.check(), "WC301")]
    assert any("`format_money` takes a new parameter `retries`" in m for m in messages), messages


@pytest.mark.parametrize(
    "new_def",
    [
        "def format_money(amount, currency, retries=3):\n    return f'{amount} {currency} x{retries}'\n",
        "@deco\ndef format_money(amount, currency, retries=3):\n    return f'{amount} {currency}'\n",
        "def format_money(amount, currency, retries=3):\n    return f'{amount} {currency}', locals()\n",
        "def format_money(amount, currency, _retries=3):\n    return f'{amount} {currency}'\n",
        "def format_money(amount, currency, retries=3):\n    ...\n",
        "def format_money(amount, currency, retries=3):\n    retries += 1\n    return f'{amount} {currency}'\n",
    ],
    ids=["read in body", "decorated", "locals() reads every name", "leading underscore", "stub body", "augmented assignment reads"],
)
def test_wc301_silent_for_parameter_read_or_exempt(repo, new_def):
    old = 'def format_money(amount, currency):\n    return f"{amount} {currency}"\n'
    core = dedent(BASE["app/core.py"]).replace(old, new_def)
    repo.write({"app/core.py": core})
    assert not [f for f in findings_for(repo.check(), "WC301") if "parameter" in f.message]


def test_wc301_silent_for_new_parameter_on_method_that_may_override(tmp_path):
    repo = Repo(tmp_path).write({"app/__init__.py": "", "app/cart.py": "class Base:\n    pass\n"}).commit()
    head = "class Base:\n    pass\n\n\nclass Cart(Base):\n    def close(self{}):\n        return 1\n"
    repo.write({"app/cart.py": head.format("")}).commit()
    repo.write({"app/cart.py": head.format(", force=False")})
    assert not [f for f in findings_for(repo.check(), "WC301") if "parameter" in f.message]


# WC302 ------------------------------------------------------------------------------
def test_wc302_new_module_never_imported(repo):
    repo.write({"app/billing.py": "def charge(x):\n    return x\n"})
    (f,) = findings_for(repo.check(), "WC302")
    assert "app.billing" in f.message and f.severity.value in ("error", "warning")
    assert not findings_for(repo.check(), "WC301")  # reported once, at module level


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
