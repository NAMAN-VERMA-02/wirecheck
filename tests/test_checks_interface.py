"""Interface rules WC201–WC203."""

from textwrap import dedent, indent

import pytest

from helpers_repo import Repo, findings_for

BASE = {
    "app/__init__.py": "",
    "app/users.py": """
        from dataclasses import dataclass


        def create_user(email, name=None, *, active=True):
            return {"email": email, "name": name, "active": active}


        def flexible(*args, **kwargs):
            return args, kwargs


        class Repo:
            def __init__(self, db):
                self.db = db

            def get(self, key, default=None):
                return self.db.get(key, default)

            @staticmethod
            def normalise(key):
                return key.lower()


        @dataclass
        class Point:
            x: int
            y: int = 0


        class Plain:
            pass
    """,
    "app/api.py": """
        from app.users import create_user, Repo, Point, Plain, flexible


        def register(email):
            return create_user(email, name="x")


        def fetch(repo: Repo, key):
            return repo.get(key)
    """,
}


@pytest.fixture
def repo(tmp_path):
    return Repo(tmp_path).write(BASE).commit()


def _append(path: str, text: str) -> dict:
    return {path: dedent(BASE[path]) + "\n" + dedent(text)}


# WC201 ------------------------------------------------------------------------------
@pytest.mark.parametrize(
    ("parameters", "arguments", "problem", "signature"),
    [
        ("n", "1, 2", "takes at most 1", "f(n)"),
        ("x, y", "1", "missing required argument `y`", "f(x, y)"),
        ("n", "1, extra=True", "has no parameter `extra`", "f(n)"),
        ("*, flag", "", "missing required keyword argument `flag`", "f(*, flag)"),
        ("name, prefix='Hello'", "", "missing required argument `name`", "f(name, prefix=...)"),
        ("n, /", "n=1", "`n` is positional-only", "f(n, /)"),
        ("n, /, **options", "n=1", "missing required argument `n`", "f(n, /, **kwargs)"),
    ],
)
def test_wc201_module_lambda_bad_call(repo, parameters, arguments, problem, signature):
    repo.write({"app/api.py": f"f = lambda {parameters}: None\n"}).commit()
    repo.write({"app/api.py": f"f = lambda {parameters}: None\n\nf({arguments})\n"})

    (hit,) = findings_for(repo.check(), "WC201")
    assert (hit.path, hit.line, hit.symbol) == ("app/api.py", 3, "app.api.f")
    assert problem in hit.message
    assert f"`{signature}` at app/api.py:1" in hit.hint


@pytest.mark.parametrize(
    ("parameters", "arguments"),
    [
        ("n", "1"),
        ("x, y", "1, 2"),
        ("name, prefix='Hello'", "'Ada'"),
        ("n, *, flag", "n=1, flag=True"),
        ("n, *args", "1, 2, 3"),
        ("n, **options", "1, extra=True"),
        ("n, /, scale=1, *args, flag, **options", "1, 2, 3, flag=True, n=4"),
        ("n", "*args"),
        ("n", "**options"),
    ],
)
def test_wc201_module_lambda_valid_or_unknown_arguments(repo, parameters, arguments):
    repo.write({"app/api.py": f"f = lambda {parameters}: None\nf({arguments})\n"})
    assert not findings_for(repo.check(), "WC201")


@pytest.mark.parametrize(
    "source",
    [
        "f = lambda x: x\nf = lambda x, y: x + y\nf(1, 2)\n",
        "f = lambda x: x\nf = get_function()\nf(1, 2)\n",
        "f = lambda x: x\nf = None\nf(1, 2)\n",
        "f = lambda x: x\ndef f(x, y): return x + y\nf()\n",
        "def f(x): return x\nf = lambda x, y: x + y\nf(1, 2)\n",
        "f = lambda x: x\nif condition:\n    f = get_function()\nf(1, 2)\n",
        "if condition:\n    f = lambda x: x\nf(1, 2)\n",
        "f = lambda x: x\ndef run(f):\n    return f(1, 2)\n",
        "f = lambda x: x\ndef run():\n    from external import f\n    return f(1, 2)\n",
        "def run():\n    f = lambda x: x\n    return f(1, 2)\n",
        "f = lambda x: x\ndef run():\n    global f\n    f = get_function()\nrun()\nf(1, 2)\n",
        "f = lambda x: x\nfrom external import *\nf(1, 2)\n",
        "f = lambda x: x\nglobals()['f'] = get_function()\nf(1, 2)\n",
        "f = lambda x: x\ng = f\ng(1, 2)\n",
        "getattr(obj, 'attr', None)\ngetattr = lambda obj: obj\n",
    ],
)
def test_wc201_module_lambda_uncertain_binding(repo, source):
    repo.write({"app/api.py": source})
    assert not findings_for(repo.check(), "WC201")


def test_wc201_module_lambda_annotated_binding_in_cache(repo):
    repo.write({"app/api.py": "from typing import Callable\n\nf: Callable[[int], int] = lambda n: n\nf(1, 2)\n"})
    for _ in range(2):
        (hit,) = findings_for(repo.check(use_cache=True), "WC201")
        assert (hit.line, hit.hint) == (4, "Signature: `f(n)` at app/api.py:3")


@pytest.mark.parametrize(
    ("import_line", "call"),
    [
        ("from app import store", "store(1)"),
        ("from app import store as storage", "storage(*args)"),
        ("import app.store as storage", "storage()"),
        ("import app.store", "app.store()"),
    ],
)
def test_wc201_calling_a_project_module(repo, import_line, call):
    repo.write({"app/store.py": "def load(): ...\n"}).commit()
    repo.write({"app/api.py": f"{import_line}\n\n{call}\n"})
    (f,) = findings_for(repo.check(), "WC201")
    assert (f.path, f.line, f.symbol) == ("app/api.py", 3, "app.store")
    assert "not callable" in f.message and "app/store.py" in f.hint


def test_wc201_calling_a_module_after_only_the_import_changes(repo):
    repo.write(
        {
            "app/store.py": "def store(value): return value\n",
            "app/api.py": "from app.store import store\n\nstore(1)\n",
        }
    ).commit()
    repo.write({"app/api.py": "from app import store\n\nstore(1)\n"})
    (f,) = findings_for(repo.check(), "WC201")
    assert (f.line, f.symbol) == (3, "app.store")


@pytest.mark.parametrize(
    ("package", "module", "caller"),
    [
        ("", "def load(value): return value\n", "from app.store import load\nload(1)\n"),
        (
            "from app.store import load as store\n",
            "def load(value): return value\n",
            "from app import store\nstore(1)\n",
        ),
        ("", "", "import external as store\nstore(1)\n"),
        ("", "", "from app import store\ndef run(store):\n    return store(1)\n"),
        ("", "", "from app import store\nstore = lambda value: value\nstore(1)\n"),
        ("", "import sys\nsys.modules[__name__] = lambda: 1\n", "from app import store\nstore()\n"),
        (
            "",
            "from sys import modules as registry\nregistry[__name__] = lambda: 1\n",
            "import app.store as store\nstore()\n",
        ),
        ("", "", "import pytest\nfrom app import store\nwith pytest.raises(TypeError):\n    store()\n"),
    ],
    ids=[
        "function",
        "callable re-export",
        "external",
        "shadowed",
        "rebound",
        "module replacement",
        "registry alias",
        "expected error",
    ],
)
def test_wc201_module_call_near_misses(repo, package, module, caller):
    repo.write({"app/__init__.py": package, "app/store.py": module}).commit()
    repo.write({"app/api.py": caller})
    assert not findings_for(repo.check(), "WC201")


def test_wc201_leaves_an_existing_module_call_alone(repo):
    caller = "from app import store\n\nstore()\n"
    repo.write({"app/store.py": "", "app/api.py": caller}).commit()
    repo.write({"app/api.py": caller + "\nflag = True\n"})
    assert not findings_for(repo.check(), "WC201")


@pytest.mark.parametrize(
    "init",
    [
        "import importlib\nfor n in ['store']:\n    globals()[n] = getattr(importlib.import_module('app.' + n), n)\n",
        "import app\nimport app.store as s\nsetattr(app, 'store', s.store)\n",
    ],
)
def test_wc201_module_call_is_silent_when_the_package_binds_names_at_run_time(tmp_path, init):
    repo = Repo(tmp_path).write({"app/__init__.py": init, "app/store.py": "def store(x):\n    return x\n"}).commit()
    repo.write({"app/m.py": "from app import store\n\nstore(1)\n"})
    assert not findings_for(repo.check(), "WC201")


@pytest.mark.parametrize(
    "call, problem",
    [
        ('create_user("a", role="admin")', "has no parameter `role`"),
        ("create_user()", "missing required argument `email`"),
        ('create_user("a", "b", "c")', "takes at most 2"),
        ("Repo(db=None, cache=1)", "has no parameter `cache`"),
        ("Repo()", "missing required argument `db`"),
        ("Point(x=1, z=2)", "has no field `z`"),
        ("Plain(1)", "takes no arguments"),
        ('Repo.normalise("A", "B")', "takes at most 1"),
    ],
)
def test_wc201_bad_calls(repo, call, problem):
    repo.write(_append("app/api.py", f"def new():\n    return {call}\n"))
    found = findings_for(repo.check(), "WC201")
    assert len(found) == 1 and problem in found[0].message, found
    assert "Signature:" in found[0].hint and "app/users.py" in found[0].hint


@pytest.mark.parametrize(
    ("use", "expected_count"),
    [
        ("saved.id", 1),
        ("saved[0]", 1),
        ("for item in saved: pass", 1),
        ("saved is None", 0),
    ],
)
def test_wc201_none_result_uses(tmp_path, use, expected_count):
    existing = "def save(order):\n    print(order)\n\nsaved = save('order')\n"
    repo = Repo(tmp_path).write({"app.py": existing}).commit()

    repo.write({"app.py": existing + use + "\n"})

    found = findings_for(repo.check(), "WC201")
    assert len(found) == expected_count, found
    if expected_count:
        assert found[0].line == 5
        assert "save(order)" in found[0].hint and "app.py:1" in found[0].hint


def test_wc201_does_not_treat_constructor_result_as_none(tmp_path):
    existing = "class User:\n    def __init__(self):\n        self.id = 1\n\nuser = User()\n"
    repo = Repo(tmp_path).write({"app.py": existing}).commit()
    repo.write({"app.py": existing + "user.id\n"})
    assert not findings_for(repo.check(), "WC201")


@pytest.mark.parametrize(
    "use",
    [
        "s = save('order')\nif s is not None: s.id\n",
        "s = save('order')\nif s: s.id\n",
        "s = save('order')\ns and s.id\n",
        "s = save('order')\ns.id if s else 0\n",
        "def use():\n    s = save('order')\n    if s is None: return\n    s.id\n",
        "try:\n    save('order').id\nexcept AttributeError: pass\n",
        "s = save('order')\ntry:\n    s[0]\nexcept TypeError: pass\n",
    ],
)
def test_wc201_none_result_guarded(tmp_path, use):
    base = "def save(order):\n    print(order)\n"
    repo = Repo(tmp_path).write({"app.py": base}).commit()
    repo.write({"app.py": base + "\n" + use})
    assert not findings_for(repo.check(), "WC201")


@pytest.mark.parametrize(
    "use",
    [
        "s = save('order')\nif s.id: pass\n",
        "try:\n    save('order').id\nexcept KeyError: pass\n",
        "s = save('order')\ntry:\n    pass\nexcept AttributeError: pass\nelse:\n    s.id\n",
    ],
)
def test_wc201_none_result_still_reports(tmp_path, use):
    base = "def save(order):\n    print(order)\n"
    repo = Repo(tmp_path).write({"app.py": base}).commit()
    repo.write({"app.py": base + "\n" + use})
    assert len(findings_for(repo.check(), "WC201")) == 1


def test_wc201_none_result_always_raises(tmp_path):
    base = "def save(order):\n    raise ValueError(order)\n"
    repo = Repo(tmp_path).write({"app.py": base}).commit()
    repo.write({"app.py": base + "\nsave('order').id\n"})
    assert not findings_for(repo.check(), "WC201")


@pytest.mark.parametrize(
    "replacement",
    [
        "def wrap(fn): return lambda o: o\nsave = wrap(save)\n",
        "def replace():\n    global save\n    save = lambda o: o\nreplace()\n",
    ],
)
def test_wc201_none_result_rebound_function(tmp_path, replacement):
    base = "def save(order):\n    print(order)\n" + replacement
    repo = Repo(tmp_path).write({"app.py": base}).commit()
    repo.write({"app.py": base + "\nsave('order').id\n"})
    assert not findings_for(repo.check(), "WC201")


def test_wc201_none_result_monkeypatch(tmp_path):
    base = {
        "app/__init__.py": "",
        "app/s.py": "def save(order):\n    print(order)\n",
        "tests/test_save.py": "import app.s\napp.s.save = lambda o: o\n",
    }
    repo = Repo(tmp_path).write(base).commit()
    repo.write({"tests/test_save.py": base["tests/test_save.py"] + "app.s.save('order').id\n"})
    assert not findings_for(repo.check(), "WC201")


def test_wc201_does_not_track_stored_results_of_globals_reassigned_in_nested_functions(tmp_path):
    existing = (
        "def save():\n"
        "    print('saved')\n\n"
        "class User:\n"
        "    id = 1\n\n"
        "saved = save()\n\n"
        "def replace():\n"
        "    global saved\n"
        "    saved = User()\n\n"
        "replace()\n"
    )
    repo = Repo(tmp_path).write({"app.py": existing}).commit()
    repo.write({"app.py": existing + "saved.id\n"})
    assert not findings_for(repo.check(), "WC201")


@pytest.mark.parametrize(("override", "should_report"), [(True, False), (False, True)])
def test_wc201_none_result_method_dispatch(tmp_path, override, should_report):
    models = "class Base:\n    def save(self):\n        print('saved')\n"
    if override:
        models += "\n\nclass Derived(Base):\n    def save(self):\n        return self\n"
    use = "from app.models import Base\n\n\ndef use(repo: Base):\n    saved = repo.save()\n"
    base = {"app/__init__.py": "", "app/models.py": models, "app/use.py": use}
    repo = Repo(tmp_path).write(base).commit()
    repo.write({"app/use.py": use + "    saved.id\n"})
    found = findings_for(repo.check(), "WC201")
    if should_report:
        assert [(f.line, f.rule) for f in found] == [(6, "WC201")]
    else:
        assert not found


@pytest.mark.parametrize(
    "use",
    [
        "if isinstance(s, dict):\n        return s['a']",
        "if hasattr(s, 'id'):\n        return s.id",
        "if bool(s):\n        return s['a']",
        "match s:\n        case None:\n            return 0\n    return s.id",
        "import contextlib\n    with contextlib.suppress(AttributeError):\n        return s.id",
    ],
)
def test_wc201_none_result_is_silent_when_the_name_is_checked_or_the_error_expected(repo, use):
    repo.write({"app/s.py": "def save(o):\n    print(o)\n"}).commit()
    repo.write({"app/m.py": f"from app.s import save\n\n\ndef f(o):\n    s = save(o)\n    {use}\n"})
    assert not findings_for(repo.check(), "WC201")


def test_wc201_none_result_is_silent_in_a_test_that_patches_the_function(repo):
    repo.write({"app/s.py": "def save(o):\n    print(o)\n"}).commit()
    test = "import app.s\n\n\ndef test_a(monkeypatch):\n    monkeypatch.setattr('app.s.save', lambda o: o)\n"
    repo.write({"tests/test_m.py": test + "    assert app.s.save(1).real\n"})
    assert not findings_for(repo.check(), "WC201")


PLAIN = "def load(key=None):\n    return [1]\n"


def _await_findings(tmp_path, store, use):
    repo = Repo(tmp_path).write({"app/__init__.py": "", "app/store.py": store}).commit()
    repo.write({"app/run.py": use})
    return findings_for(repo.check(), "WC201")


@pytest.mark.parametrize(
    "store",
    [
        PLAIN,
        "def load():\n    print('x')\n",
        "def load(key=None):\n    if key:\n        return\n    return None\n",
        "def load(ok=True):\n    return 'a' if ok else {'b': 1}\n",
        "def load():\n    rows = []\n    rows.append(1)\n    return rows\n",
        "def load() -> list[int]:\n    return [1]\n",
        "def load():\n    async def later():\n        return fetch()\n    return [1]\n",
    ],
    ids=["list", "no-return", "bare-return", "either", "name", "annotated", "inner-function"],
)
def test_wc201_await_of_a_plain_function(tmp_path, store):
    (f,) = _await_findings(tmp_path, store, "from app.store import load\n\n\nasync def run():\n    await load()\n")
    assert (f.path, f.line, f.symbol) == ("app/run.py", 5, "app.store.load")
    assert f.message == "`load(...)` is not async and its result cannot be awaited"
    assert "Remove the `await`" in f.hint and "`load(" in f.hint and "app/store.py:1" in f.hint


@pytest.mark.parametrize(
    "store",
    [
        "async def load():\n    return [1]\n",
        "def load():\n    return fetch()\n",
        "def load(ok=True):\n    if ok:\n        return [1]\n    return fetch()\n",
        "def load(task=None):\n    return task\n",
        "def load() -> list[int]:\n    return fetch()\n",
        "def load():\n    task = None\n    task = fetch()\n    return task\n",
        "def load():\n    task = None\n    def go():\n        nonlocal task\n        task = fetch()\n"
        "    go()\n    return task\n",
        "def load(event=None):\n    task = None\n    match event:\n        case {'task': task}:\n            pass\n"
        "    return task\n",
        "from app.tools import background\n\n\n@background\ndef load():\n    return [1]\n",
        "import types\n\n\n@types.coroutine\ndef load():\n    yield 1\n",
        "def load():\n    yield 1\n",
        "def load():\n    ...\n",
        "def load():\n    raise NotImplementedError\n",
        PLAIN + "\n\nload = wrap(load)\n",
        PLAIN + "\n\ndef use_async():\n    global load\n    load = fetch\n",
        f"if FAST:\n    async def load():\n        return [1]\nelse:\n    {PLAIN.replace(chr(10), chr(10) + '    ')}\n",
        f"try:\n    from fast import load\nexcept ImportError:\n    {PLAIN.replace(chr(10), chr(10) + '    ')}\n",
    ],
    ids=[
        "async",
        "call",
        "one-unknown-return",
        "parameter",
        "annotation-only",
        "reassigned-name",
        "nonlocal-name",
        "match-name",
        "decorated",
        "types-coroutine",
        "generator",
        "placeholder",
        "not-implemented",
        "wrapped-later",
        "global-rebound",
        "two-definitions",
        "import-fallback",
    ],
)
def test_wc201_await_is_silent_when_the_result_may_be_awaitable(tmp_path, store):
    assert not _await_findings(tmp_path, store, "import app.store\n\n\nasync def run():\n    await app.store.load()\n")


@pytest.mark.parametrize(
    "body",
    [
        "async def run():\n    return load()",
        "async def run(load):\n    await load()",
        "async def run():\n    async def load(): ...\n    await load()",
        "async def run():\n    rows = load()\n    if inspect.isawaitable(rows):\n        rows = await rows",
        "async def run():\n    try:\n        await load()\n    except TypeError:\n        load()",
        "async def run():\n    with pytest.raises(TypeError):\n        await load()",
        "async def run():\n    await asyncio.to_thread(load)",
        "async def run():\n    await load()  # wirecheck: ignore[WC201]",
    ],
)
def test_wc201_await_is_silent_when_the_use_is_fine(tmp_path, body):
    use = f"import asyncio\nimport inspect\nimport pytest\nfrom app.store import load\n\n\n{body}\n"
    assert not _await_findings(tmp_path, PLAIN, use)


def test_wc201_await_reports_wrong_arguments_only_once(tmp_path):
    use = "from app.store import load\n\n\nasync def run():\n    await load(1, 2)\n"
    (f,) = _await_findings(tmp_path, PLAIN, use)
    assert "takes at most 1" in f.message


def test_wc201_await_is_silent_when_the_function_is_replaced(tmp_path):
    use = "import app.store\n\napp.store.load = fetch\n\n\nasync def run():\n    await app.store.load()\n"
    assert not _await_findings(tmp_path, PLAIN, use)


def test_wc201_await_is_silent_in_a_test_file(repo):
    repo.write({"app/store.py": PLAIN}).commit()
    test = "from unittest import mock\n\nimport app.store\n\n\nasync def test_a():\n"
    test += (
        "    with mock.patch('app.store.load', mock.AsyncMock()):\n        assert await app.store.load() is not None\n"
    )
    repo.write({"tests/test_store.py": test})
    assert not findings_for(repo.check(), "WC201")


PLAIN_METHOD = "class Store:\n    def load(self):\n        return [1]\n"


@pytest.mark.parametrize(
    ("store", "count"),
    [
        (PLAIN_METHOD, 1),
        (PLAIN_METHOD + "\n\nclass Quiet(Store):\n    pass\n", 1),
        (PLAIN_METHOD + "\n\nclass Remote(Store):\n    async def load(self):\n        return [2]\n", 0),
        (PLAIN_METHOD + "\n\nclass Remote(AsyncBase, Store):\n    pass\n", 0),
        (PLAIN_METHOD.replace("Store", "StoreMixin") + "\n\nclass Store(StoreMixin):\n    pass\n", 0),
        (PLAIN_METHOD + "\n    def __init__(self, load):\n        self.load = load\n", 0),
        (PLAIN_METHOD.replace("class", "@make_async\nclass"), 0),
    ],
    ids=["plain", "subclass", "async-override", "outside-base", "mixin", "instance-attribute", "class-decorator"],
)
def test_wc201_await_of_a_plain_method(tmp_path, store, count):
    use = "from app.store import Store\n\n\nasync def run(store: Store):\n    await store.load()\n"
    found = _await_findings(tmp_path, store, use)
    assert [f.message for f in found] == ["`Store.load(...)` is not async and its result cannot be awaited"] * count


def test_wc201_await_is_silent_for_an_awaitable_class(tmp_path):
    store = "class Job:\n    def __init__(self):\n        self.x = 1\n\n    def __await__(self):\n        yield\n"
    assert not _await_findings(tmp_path, store, "from app.store import Job\n\n\nasync def run():\n    await Job()\n")


def test_wc201_method_call_on_typed_receiver(repo):
    repo.write(_append("app/api.py", "def again(repo: Repo):\n    return repo.get('k', 1, 2)\n"))
    (f,) = findings_for(repo.check(), "WC201")
    assert "Repo.get" in f.message and "takes at most 2" in f.message
    assert "(key, default=...)" in f.hint  # self is not shown to the caller


@pytest.mark.parametrize(
    ("call", "problem"),
    [
        ("create_user(*[1, 2, 3])", "takes at most 2 positional"),
        ("create_user(*(1, 2, 3))", "takes at most 2 positional"),
        ('create_user("a", "b", *["c"])', "takes at most 2 positional"),
        ("create_user(*[])", "missing required argument `email`"),
        ('create_user(**{"email": "a", "bad": 2})', "has no parameter `bad`"),
        ('create_user("a", **{"email": "b"})', "got multiple values for `email`"),
        ('create_user(*["a"], nmae="x")', "has no parameter `nmae`"),
        ('Point(**{"x": 1, "z": 2})', "has no field `z`"),
    ],
)
def test_wc201_literal_unpacking_that_cannot_bind(repo, call, problem):
    repo.write(_append("app/api.py", f"def new():\n    return {call}\n"))
    (f,) = findings_for(repo.check(), "WC201")
    assert problem in f.message


@pytest.mark.parametrize(
    "call",
    [
        'create_user(*["a", "b"])',
        'create_user(**{"email": "a", "active": False})',
        'create_user(**{"email": "a", "email": "b"})',
        'create_user(*["a"], **{})',
        "create_user(*[1, 2, 3, *args])",
        "create_user(*[*args], *[1, 2, 3])",
        'create_user(**{"bad": 2, **opts})',
        'create_user(**{"bad": 2, args: 1})',
        'create_user(**{"bad": 2, 3: 1})',
        'create_user(**{"bad": 2}, **opts)',
        "create_user(*{1, 2, 3})",
    ],
)
def test_wc201_silent_for_literal_unpacking_that_may_bind(repo, call):
    repo.write(_append("app/api.py", f"def new(args, opts):\n    return {call}\n"))
    assert not findings_for(repo.check(), "WC201")


def test_wc201_keyword_typo_gets_suggestion(repo):
    repo.write(_append("app/api.py", "def again():\n    return create_user('a', nmae='x')\n"))
    (f,) = findings_for(repo.check(), "WC201")
    assert "`name`" in f.hint


@pytest.mark.parametrize(
    "call",
    [
        'create_user("a", name="b", active=False)',
        "flexible(1, 2, x=3)",
        "create_user(*args)",
        "create_user(**opts)",
        "Point(1, y=2)",
        'Repo.normalise("A")',
        "print(1, 2, sep='')",
    ],
)
def test_wc201_silent_for_valid_or_uncheckable_calls(repo, call):
    repo.write(_append("app/api.py", f"def new(args, opts):\n    return {call}\n"))
    assert not findings_for(repo.check(), "WC201")


SUPER_INIT = """import ext
from dataclasses import dataclass
from typing import Protocol


class Base:
    def __init__(self, name, *, size=1):
        self.name = name


class Mid(Base):
    pass


class Empty:
    pass


class Extra:
    def __init__(self, a, b):
        self.a = a


class Own(Empty, Extra):
    def __init__(self, name):
        self.name = name


@dataclass
class Point:
    x: int
    y: int = 0
"""


def _child(bases, call, method="__init__(self, *args, **opts)"):
    return f"class Child({bases}):\n    def {method}:\n        {call}\n"


@pytest.mark.parametrize(
    "bases, call, problem",
    [
        ("Base", 'super().__init__("a", "b")', "`Base.__init__(...)` takes at most 1"),
        ("Base", "super().__init__()", "missing required argument `name`"),
        ("Base", 'super().__init__("a", sise=2)', "has no parameter `sise`"),
        ("Mid", "super().__init__()", "missing required argument `name`"),  # inherited from `Base`
        ("Own", "super().__init__()", "missing required argument `name`"),  # found before its two bases
        ("Empty", 'super().__init__("a")', "`Empty.__init__(...)` takes no arguments"),
        ("Point", "super().__init__(1, 2, 3)", "takes at most 2"),
    ],
)
def test_wc201_super_init(repo, bases, call, problem):
    repo.write({"app/child.py": f"{SUPER_INIT}\n\n{_child(bases, call)}"})
    (f,) = findings_for(repo.check(), "WC201")
    assert problem in f.message, f
    assert "Signature:" in f.hint and "app/child.py" in f.hint


@pytest.mark.parametrize("allocator", ["", "    def __new__(cls, token):\n        return object.__new__(cls)\n\n"])
@pytest.mark.parametrize("argument", ["", '"a"'])
def test_wc201_super_init_with_custom_allocator(repo, allocator, argument):
    code = (
        f"class Base:\n{allocator}"
        "    def __init__(self, name):\n"
        "        self.name = name\n\n\n"
        "class Child(Base):\n"
        "    def __init__(self):\n"
        f"        super().__init__({argument})\n\n\n"
        "Child()\n"
    )
    repo.write({"app/child.py": code})
    findings = findings_for(repo.check(), "WC201")
    if argument:
        assert findings == []
    else:
        (finding,) = findings
        assert code.splitlines()[finding.line - 1].strip() == "super().__init__()"
        assert "missing required argument `name`" in finding.message


@pytest.mark.parametrize(
    "code",
    [
        _child("Base", 'super().__init__("a")'),
        _child("Base", 'super().__init__("a", size=2)'),
        _child("Mid", 'super().__init__(name="a")'),
        _child("Empty", "super().__init__()"),
        _child("Point", "super().__init__(1, y=2)"),
        _child("Base", "super().__init__(*args)"),
        _child("Base", "super().__init__(**opts)"),
        # with several bases, here or further down, the final class decides what comes next
        _child("Base, Extra", "super().__init__()"),
        _child("Base", 'super().__init__("a", "b")') + "\n\nclass Final(Child, Extra):\n    pass\n",
        # several bases further up: `Extra.__init__` runs, although `Empty` comes first
        "class Both(Empty, Extra):\n    pass\n\n\n" + _child("Both", "super().__init__(1, 2)"),
        # a base that cannot be read completely
        _child("ext.Model", "super().__init__(1, 2, 3)"),
        "class Outer(ext.Model):\n    pass\n\n\n" + _child("Outer", "super().__init__(1, 2, 3)"),
        "class Wrapped:\n    @ext.inject\n    def __init__(self, a):\n        pass\n\n\n"
        + _child("Wrapped", "super().__init__()"),
        "class Made:\n    __init__ = ext.make_init()\n\n\n" + _child("Made", "super().__init__(1)"),
        "try:\n    from ext import Web\nexcept ImportError:\n    class Web:\n        pass\n\n\n"
        + _child("Web", "super().__init__(1)"),
        # a protocol without `__init__` accepts anything
        "class Shape(Protocol):\n    def area(self): ...\n\n\n" + _child("Shape", "super().__init__(1)"),
        # here the object itself is the first argument
        _child("Base", 'super().__init__(object.__new__(cls), "a")', "__new__(cls)"),
        _child("Base", 'super().__init__("a")')
        + '\n    @classmethod\n    def make(cls, new):\n        super().__init__(new, "a")\n        return new\n',
    ],
)
def test_wc201_super_init_silent(repo, code):
    repo.write({"app/child.py": f"{SUPER_INIT}\n\n{code}"})
    assert not findings_for(repo.check(), "WC201")


SUPER_METHOD = """import ext


class Base:
    def total(self):
        return 0

    def add(self, item):
        return item

    @classmethod
    def build(cls, name):
        return name

    @staticmethod
    def parse(text):
        return text

    @property
    def label(self):
        return str

    @ext.inject
    def wrapped(self):
        pass

    def __new__(cls, *args):
        return super().__new__(cls)


class Mid(Base):
    pass


class Extra:
    def total(self, a):
        return a
"""


def _method(bases, call, header="run(self, *args, **opts)", decorator=""):
    return f"class Child({bases}):\n{decorator}    def {header}:\n        {call}\n"


@pytest.mark.parametrize(
    "code, problem",
    [
        (_method("Base", "super().total(1, 2)"), "`Base.total(...)` takes at most 0"),
        (_method("Base", "super().add()"), "missing required argument `item`"),
        (_method("Base", "super().add(itme=1)"), "has no parameter `itme`"),
        (_method("Mid", "super().add()"), "missing required argument `item`"),  # inherited from `Base`
        (_method("Base", "super().build()"), "missing required argument `name`"),
        (_method("Base", "super().parse()"), "missing required argument `text`"),
        (_method("Base", "super().build()", "make(cls)", "    @classmethod\n"), "missing required argument `name`"),
    ],
)
def test_wc201_super_method(repo, code, problem):
    repo.write({"app/child.py": f"{SUPER_METHOD}\n\n{code}"})
    (f,) = findings_for(repo.check(), "WC201")
    assert problem in f.message, f
    assert "Signature:" in f.hint and "app/child.py" in f.hint


@pytest.mark.parametrize(
    "code",
    [
        _method("Base", "super().total()"),
        _method("Base", "super().add(item=1)"),
        _method("Mid", "super().add(1)"),
        _method("Base", 'super().build("a")'),
        _method("Base", 'super().parse("a")'),
        _method("Base", "super().total(*args)"),
        _method("Base", "super().total(**opts)"),
        _method("Base", "super().label()"),  # calls what the property gives
        _method("Base", "super().wrapped(1)"),
        _method("Base", "super().missing(1)"),  # that is WC105
        _method("Base", "super().__new__(cls)", "__new__(cls)"),
        # in a class method the object is passed by hand
        _method("Base", "super().add(obj, 1)", "make(cls, obj)", "    @classmethod\n"),
        _method("Base", "super().total(obj)", "__new__(cls, obj)"),
        _method("Base", "super().total(1, 2)", "run(x)", "    @staticmethod\n"),
        _method("Base", "super().total(obj)", "make(cls, obj)", "    @ext.class_method\n"),
        # with several bases, here or further down, the final class decides what comes next
        _method("Base, Extra", "super().total(1)"),
        _method("Base", "super().total(1)") + "\n\nclass Final(Child, Extra):\n    pass\n",
        "class Both(Mid, Extra):\n    pass\n\n\n" + _method("Both", "super().total(1)"),
        # a base that cannot be read completely
        _method("ext.Model", "super().total(1)"),
        "class Outer(ext.Model):\n    pass\n\n\n" + _method("Outer", "super().total(1)"),
        "class Made(Base):\n    total = ext.make()\n\n\n" + _method("Made", "super().total(1)"),
        "try:\n    from ext import Web\nexcept ImportError:\n    class Web:\n        def total(self):\n"
        "            pass\n\n\n" + _method("Web", "super().total(1)"),
    ],
)
def test_wc201_super_method_silent(repo, code):
    repo.write({"app/child.py": f"{SUPER_METHOD}\n\n{code}"})
    assert not findings_for(repo.check(), "WC201")


def test_wc201_silent_for_decorated_function(repo):
    repo.write(
        {
            "app/tasks.py": """
                import functools


                def task(fn):
                    @functools.wraps(fn)
                    def wrapper(*a, **k):
                        return fn(*a, **k)
                    return wrapper


                @task
                def send(to):
                    return to


                def go():
                    return send("a", retries=3)
            """
        }
    )
    assert not findings_for(repo.check(), "WC201")


ATTRS_MODELS = """
    from dataclasses import dataclass

    import attr
    import attrs


    @attrs.define
    class Conn:
        _host: str
        port: int = 80


    @attr.s
    class Old:
        _host = attr.ib()
        port = attr.ib(default=80)


    @attrs.define
    class Aliased:
        _host: str = attrs.field(alias="address")


    @attrs.define
    class Unclear:
        _host: str = attrs.field(alias=ALIAS)


    @dataclass
    class Plain:
        _host: str
"""


@pytest.mark.parametrize(
    "call, problem, hint",
    [
        ('Conn(_host="db")', "has no field `_host`", "Did you mean `host`?"),
        ('Old(_host="db")', "has no field `_host`", "Old(host=..., port=...)"),
        ('Old(host="db", prot=1)', "has no field `prot`", "Did you mean `port`?"),
        ('Aliased(host="db")', "has no field `host`", "Aliased(address=...)"),
        ('Plain(host="db")', "has no field `host`", "Did you mean `_host`?"),
    ],
)
def test_wc201_attrs_init_names(tmp_path, call, problem, hint):
    repo = Repo(tmp_path).write({"app/__init__.py": "", "app/models.py": ATTRS_MODELS}).commit()
    repo.write({"app/use.py": f"from app.models import Conn, Old, Aliased, Plain\n\n{call}\n"})
    (f,) = findings_for(repo.check(), "WC201")
    assert problem in f.message and hint in f.hint, f


@pytest.mark.parametrize(
    "call",
    [
        'Conn(host="db", port=5432)',
        'Old(host="db", port=1)',
        'Aliased(address="db")',
        'Unclear(anything="db")',
        'Plain(_host="db")',
    ],
)
def test_wc201_attrs_init_names_silent(tmp_path, call):
    repo = Repo(tmp_path).write({"app/__init__.py": "", "app/models.py": ATTRS_MODELS}).commit()
    repo.write({"app/use.py": f"from app.models import Conn, Old, Aliased, Unclear, Plain\n\n{call}\n"})
    assert not findings_for(repo.check(), "WC201")


INIT_FALSE_MODELS = """
    import dataclasses
    from dataclasses import KW_ONLY, dataclass, field

    import attr
    import attrs


    @dataclass
    class User:
        name: str
        _: KW_ONLY
        age: int = 0
        hidden: int = field(init=False, default=0)


    @dataclass
    class Dotted:
        name: str
        _: dataclasses.KW_ONLY
        hidden: int = dataclasses.field(init=False, default=0)


    @dataclass
    class Unknown:
        hidden: int = field(init=FLAG, default=0)


    @attrs.define
    class Conn:
        host: str
        cache: dict = attrs.field(init=False, factory=dict)


    @attr.s
    class Old:
        host = attr.ib()
        cache = attr.ib(init=False, factory=dict)
"""


@pytest.mark.parametrize(
    "call, problem, hint",
    [
        ('User("a", hidden=4)', "has no field `hidden`", "User(name=..., *, age=...)"),
        ('User("a", agee=3)', "has no field `agee`", "User(name=..., *, age=...)"),
        ('Dotted("a", hidden=4)', "has no field `hidden`", "Dotted(name=...)"),
        ('Conn("db", cache={})', "has no field `cache`", "Conn(host=...)"),
        ('Old("db", cache={})', "has no field `cache`", "Old(host=...)"),
    ],
)
def test_wc201_init_false_and_kw_only(tmp_path, call, problem, hint):
    repo = Repo(tmp_path).write({"app/__init__.py": "", "app/models.py": INIT_FALSE_MODELS}).commit()
    repo.write({"app/use.py": f"from app.models import User, Dotted, Conn, Old\n\n{call}\n"})
    (f,) = findings_for(repo.check(), "WC201")
    assert problem in f.message and hint in f.hint, f


@pytest.mark.parametrize(
    "call",
    [
        'User("a", age=3)',
        'Dotted(name="a")',
        "Unknown(hidden=1)",
        'Conn(host="db")',
        'Old(host="db")',
    ],
)
def test_wc201_init_false_and_kw_only_silent(tmp_path, call):
    repo = Repo(tmp_path).write({"app/__init__.py": "", "app/models.py": INIT_FALSE_MODELS}).commit()
    repo.write({"app/use.py": f"from app.models import User, Dotted, Unknown, Conn, Old\n\n{call}\n"})
    assert not findings_for(repo.check(), "WC201")


POSITIONAL_MODELS = """
    from dataclasses import KW_ONLY, dataclass, field
    from typing import NamedTuple, TypedDict

    import attrs


    class Pt(NamedTuple):
        x: int
        y: int = 0


    @dataclass
    class User:
        name: str
        _: KW_ONLY
        age: int = 0
        nick: str = field(default="", kw_only=False)


    @dataclass(kw_only=True)
    class Opts:
        verbose: bool = False
        level: int = field(default=0, kw_only=False)


    @dataclass
    class Child(User):
        email: str = ""


    @attrs.define
    class Conn:
        host: str
        port: int = attrs.field(default=80, kw_only=True)


    @attrs.define(kw_only=True)
    class Strict:
        host: str


    @dataclass(kw_only=FLAG)
    class Maybe:
        a: int
        b: int = 0


    class Cfg(TypedDict, total=False):
        host: str
"""
POSITIONAL_NAMES = "Pt, User, Opts, Child, Conn, Strict, Maybe, Cfg"


@pytest.mark.parametrize(
    "call, problem, hint",
    [
        ("Pt(1, 2, 3)", "takes at most 2 positional argument(s) but 3 were given", "Pt(x=..., y=...)"),
        ('User("a", "n", 3)', "takes at most 2 positional", "User(name=..., nick=..., *, age=...)"),
        ("Opts(1, True)", "takes at most 1 positional", "Opts(level=..., *, verbose=...)"),
        ('Child("a", "n", "e", 4)', "takes at most 3 positional", "Child(name=..., nick=..., email=..., *, age=...)"),
        ('Conn("db", 80)', "takes at most 1 positional", "Conn(host=..., *, port=...)"),
    ],
)
def test_wc201_surplus_positionals(tmp_path, call, problem, hint):
    repo = Repo(tmp_path).write({"app/__init__.py": "", "app/models.py": POSITIONAL_MODELS}).commit()
    repo.write({"app/use.py": f"from app.models import {POSITIONAL_NAMES}\n\n{call}\n"})
    (f,) = findings_for(repo.check(), "WC201")
    assert problem in f.message and hint in f.hint, f


@pytest.mark.parametrize(
    "call",
    [
        "Pt(1, 2)",
        'User("a", "n", age=3)',
        "Opts(1, verbose=True)",
        'Child("a", "n", "e", age=1)',
        'Conn("db", port=1)',
        'Strict("db")',  # attrs class-level kw_only: unknown, so every field counts as positional
        "Maybe(1, 2)",
        'Cfg({"host": "h"})',
        'Cfg(host="h")',
    ],
)
def test_wc201_surplus_positionals_silent(tmp_path, call):
    repo = Repo(tmp_path).write({"app/__init__.py": "", "app/models.py": POSITIONAL_MODELS}).commit()
    repo.write({"app/use.py": f"from app.models import {POSITIONAL_NAMES}\n\n{call}\n"})
    assert not findings_for(repo.check(), "WC201")


@pytest.mark.parametrize(
    "code",
    [
        "class Bad: ...\nclass Good(Exception): ...\nBad = Good\ndef f():\n    raise Bad\n",
        "class Bad: ...\ndef f():\n    from ext import Bad\n    raise Bad\n",
        "class Bad: ...\ndef f():\n    class Bad(Exception): ...\n    raise Bad\n",
        "class Bad: ...\ndef f():\n    try:\n        g()\n    except OSError as Bad:\n        raise Bad\n",
        "try:\n    from ext import Bad\nexcept ImportError:\n    class Bad: ...\ndef f():\n    raise Bad\n",
        "import sys\nif sys.platform:\n    class Bad(Exception): ...\nelse:\n    class Bad: ...\ndef f():\n    raise Bad\n",
        "class Bad:\n    def __new__(cls):\n        return ValueError()\ndef f():\n    raise Bad()\n",
    ],
    ids=["rebound", "local import", "local class", "except as", "import fallback", "if else", "new"],
)
def test_wc201_raise_is_silent_when_the_name_may_be_another_class(repo, code):
    repo.write({"app/m.py": code})
    assert not findings_for(repo.check(), "WC201")


def test_wc201_raise_and_except_non_exception_class(repo):
    repo.write(
        {
            "app/api.py": dedent(BASE["app/api.py"])
            + dedent("""
            class PaymentError:
                def __init__(self, msg):
                    self.msg = msg


            def charge():
                raise PaymentError("empty")


            def handle():
                try:
                    return 1
                except Plain:
                    return 0
        """),
        }
    )
    got = findings_for(repo.check(), "WC201")
    assert any("`raise` uses `PaymentError`" in f.message for f in got)
    assert any("`except` uses `Plain`" in f.message for f in got)


def test_wc201_raise_and_except_valid_and_external_stay_silent(repo):
    repo.write(
        {
            "app/api.py": dedent(BASE["app/api.py"])
            + dedent("""
            from ext import ExternalError


            class AppError(Exception):
                pass


            class SubError(AppError):
                pass


            class UnknownBaseError(ExternalError):
                pass


            def ok():
                try:
                    raise SubError("boom")
                except (AppError, ValueError):
                    return 0


            def ok_external():
                try:
                    raise UnknownBaseError("ext")
                except UnknownBaseError:
                    return 0
        """),
        }
    )
    assert findings_for(repo.check(), "WC201") == []


@pytest.mark.parametrize(
    ("stmt", "expected"),
    [
        ('raise "the cart is empty"', "'the cart is empty'"),
        ('raise f"bad {x}"', "f'bad {x}'"),
        ("raise 42", "42"),
        ('raise b"err"', "b'err'"),
        ("raise None", "None"),
        ("raise True", "True"),
    ],
)
def test_wc201_raise_literal(repo, stmt, expected):
    repo.write({"app/m.py": f"def f(x):\n    {stmt}\n"})
    (hit,) = findings_for(repo.check(), "WC201")
    assert (hit.path, hit.line, hit.symbol) == ("app/m.py", 2, "raise")
    assert f"`raise` uses literal `{expected}`" in hit.message
    assert "BaseException" in hit.hint


@pytest.mark.parametrize(
    "body",
    [
        "try:\n        x()\n    except ValueError:\n        raise",
        'raise ValueError("msg")',
        'raise ValueError("msg") from None',
        "raise err",
        "raise make_err()",
        "class CustomError(Exception):\n        pass\n    raise CustomError",
    ],
    ids=["bare-reraise", "value-error", "from-none", "variable", "call", "subclass"],
)
def test_wc201_raise_literal_near_misses_stay_silent(repo, body):
    repo.write({"app/m.py": f"def f(x, err, make_err):\n    {body}\n"})
    assert not findings_for(repo.check(), "WC201")


def test_wc201_leaves_an_existing_raise_literal_alone(repo):
    existing = 'def f():\n    raise "old"\n'
    repo.write({"app/m.py": existing}).commit()
    repo.write({"app/m.py": existing + "\nflag = True\n"})
    assert not findings_for(repo.check(), "WC201")


# WC202 ------------------------------------------------------------------------------
_STORE = """\
from abc import ABC as AbstractBase, abstractmethod as abstract

class Store(AbstractBase):
    @abstract
    def load(self): ...
"""
_STORE_SAVE = "\n    @abstract\n    def save(self): ...\n"


def test_wc202_added_abstract_method_breaks_an_instantiated_subclass(tmp_path):
    repo = (
        Repo(tmp_path)
        .write(
            {
                "app/__init__.py": "",
                "app/store.py": _STORE,
                "app/file.py": "from app.store import Store\n\nclass FileStore(Store):\n    def load(self): ...\n",
                "app/main.py": "from app.file import FileStore as OpenStore\n\nstore = OpenStore()\n",
            }
        )
        .commit()
    )
    repo.write({"app/store.py": _STORE + _STORE_SAVE})
    (f,) = findings_for(repo.check(), "WC202")
    assert (f.path, f.line, f.symbol) == ("app/file.py", 3, "app.file.FileStore")
    assert "`Store.save`" in f.message and "app/main.py:3" in f.message
    assert "app/store.py:8" in f.hint


@pytest.mark.parametrize(
    ("subclass", "call"),
    [
        ("class FileStore(Store):\n    def load(self): ...\n", ""),
        ("class FileStore(Store):\n    def load(self): ...\n    def save(self): ...\n", "FileStore()"),
        ("class FileStore(Store):\n    @abstract\n    def load(self): ...\n", "FileStore()"),
        (
            "class Writer:\n    def save(self): ...\n\nclass FileStore(Writer, Store):\n    def load(self): ...\n",
            "FileStore()",
        ),
        (
            "from external import External\n\nclass FileStore(External, Store):\n    def load(self): ...\n",
            "FileStore()",
        ),
    ],
    ids=["uninstantiated", "implemented", "already abstract", "inherited implementation", "unknown base"],
)
def test_wc202_added_abstract_method_near_misses(tmp_path, subclass, call):
    repo = (
        Repo(tmp_path)
        .write(
            {
                "app/__init__.py": "",
                "app/store.py": _STORE,
                "app/file.py": "from abc import abstractmethod as abstract\nfrom app.store import Store\n\n"
                + subclass
                + "\n"
                + call
                + "\n",
            }
        )
        .commit()
    )
    repo.write({"app/store.py": _STORE + _STORE_SAVE})
    assert not findings_for(repo.check(), "WC202")


def test_wc202_signature_change_breaks_existing_caller(repo):
    changed = dedent(BASE["app/users.py"]).replace(
        "def create_user(email, name=None, *, active=True):", "def create_user(email, tenant, *, active=True):"
    )
    repo.write({"app/users.py": changed})
    (f,) = findings_for(repo.check(), "WC202")
    assert f.path == "app/api.py" and "create_user" in f.message
    assert "tenant" in f.hint


def test_wc202_compatible_change_is_silent(repo):
    changed = dedent(BASE["app/users.py"]).replace(
        "def create_user(email, name=None, *, active=True):",
        "def create_user(email, name=None, *, active=True, tenant=None):",
    )
    repo.write({"app/users.py": changed})
    assert not findings_for(repo.check(), "WC202")


def test_wc202_method_signature_change(repo):
    changed = dedent(BASE["app/users.py"]).replace(
        "def get(self, key, default=None):", "def get(self, key, *, default=None, strict):"
    )
    repo.write({"app/users.py": changed})
    (f,) = findings_for(repo.check(), "WC202")
    assert f.path == "app/api.py" and "strict" in f.message


def test_wc202_classmethod_becomes_instance_method(tmp_path):
    before = "class Cart:\n    @classmethod\n    def create(cls, n):\n        return n\n"
    after = "class Cart:\n    def create(self, n):\n        return n\n"
    caller = "from models import Cart\n\nCart.create(2)\n"
    repo = Repo(tmp_path).write({"models.py": before, "use.py": caller}).commit()
    repo.write({"models.py": after})
    (f,) = findings_for(repo.check(), "WC202")
    assert (f.path, f.line, f.symbol) == ("use.py", 3, "models.Cart.create")
    assert "no longer fits" in f.message
    assert "Cart.create(self, n)" in f.hint and "models.py:2" in f.hint


def test_wc202_classmethod_to_instance_keeps_instance_calls(tmp_path):
    before = "class Cart:\n    @classmethod\n    def create(cls, n):\n        return n\n"
    after = "class Cart:\n    def create(self, n):\n        return n\n"
    caller = "from models import Cart\n\ndef build(cart: Cart):\n    return cart.create(2)\n"
    repo = Repo(tmp_path).write({"models.py": before, "use.py": caller}).commit()
    repo.write({"models.py": after})
    assert not findings_for(repo.check(), "WC202")


@pytest.mark.parametrize(
    ("declaration", "reported"),
    [("global save", True), ("nonlocal save", False), ("pass", False)],
)
def test_wc201_global_in_a_nested_function_means_the_project_function(repo, declaration, reported):
    repo.write(
        {
            "app/cart.py": (
                "def save(a, b=1): ...\n\n\n"
                "def outer(save):\n"
                "    def inner():\n"
                f"        {declaration}\n"
                "        return save(1, 2, 3)\n\n"
                "    return inner\n"
            )
        }
    )
    assert bool(findings_for(repo.check(), "WC201")) is reported


def test_wc202_classmethod_kind_change_detected_without_parameter_rename(tmp_path):
    before = "class Cart:\n    @classmethod\n    def create(cls, n):\n        return n\n"
    after = "class Cart:\n    def create(cls, n):\n        return n\n"
    caller = "from models import Cart\n\nCart.create(2)\n"
    repo = Repo(tmp_path).write({"models.py": before, "use.py": caller}).commit()
    repo.write({"models.py": after})
    (f,) = findings_for(repo.check(), "WC202")
    assert f.path == "use.py" and "no longer fits" in f.message
    assert "Cart.create(cls, n)" in f.hint


def test_wc202_super_init_broken_by_new_required_parameter(tmp_path):
    base = "class Base:\n    def __init__(self):\n        pass\n"
    child = "from base import Base\n\nclass Child(Base):\n    def __init__(self):\n        super().__init__()\n"
    repo = Repo(tmp_path).write({"base.py": base, "child.py": child}).commit()
    repo.write({"base.py": "class Base:\n    def __init__(self, name):\n        self.name = name\n"})
    (f,) = findings_for(repo.check(), "WC202")
    assert f.path == "child.py" and f.line == 5
    assert "Base.__init__" in f.message and "no longer fits" in f.message


@pytest.mark.parametrize(
    ("after", "child"),
    [
        (
            "class Base:\n    def __init__(self, name=''):\n        self.name = name\n",
            "from base import Base\n\nclass Child(Base):\n    def __init__(self):\n        super().__init__()\n",
        ),
        (
            "class Base:\n    def __init__(self, name):\n        self.name = name\n",
            "from base import Base\n\nclass Mixin:\n    pass\n\nclass Child(Base, Mixin):\n    def __init__(self):\n        super().__init__()\n",
        ),
        (
            "class Base:\n    def __init__(self, name):\n        self.name = name\n",
            "from base import Base\n\nclass Child(Base):\n    def __init__(self, *args, **kwargs):\n        super().__init__(*args, **kwargs)\n",
        ),
    ],
)
def test_wc202_super_init_near_miss_is_silent(tmp_path, after, child):
    base = "class Base:\n    def __init__(self):\n        pass\n"
    repo = Repo(tmp_path).write({"base.py": base, "child.py": child}).commit()
    repo.write({"base.py": after})
    assert not findings_for(repo.check(), "WC202")


# A property can be accessed as a value, but a converted method must not still be called.
@pytest.mark.parametrize("new_call", [False, True])
def test_wc202_method_converted_to_property(tmp_path, new_call):
    models = "class Cart:\n    def total(self):\n        return 1\n"
    caller = "from models import Cart\n\ncart = Cart()\ncart.total()\n"
    repo = Repo(tmp_path).write({"models.py": models, "use.py": caller if not new_call else ""}).commit()
    repo.write({"models.py": models.replace("    def total", "    @property\n    def total"), "use.py": caller})
    (f,) = findings_for(repo.check(), "WC202")
    assert f.path == "use.py" and f.line == 4
    assert "Cart.total" in f.message and "property" in f.message
    assert "models.py:3" in f.hint and "parentheses" in f.hint


@pytest.mark.parametrize("getter", ["return lambda: 1", "return self.callback"])
def test_wc202_callable_or_unknown_property_is_silent(tmp_path, getter):
    before = "class Cart:\n    def total(self):\n        return 1\n"
    caller = "from models import Cart\ncart = Cart()\ncart.total()\n"
    repo = Repo(tmp_path).write({"models.py": before, "use.py": caller}).commit()
    repo.write({"models.py": f"class Cart:\n    @property\n    def total(self):\n        {getter}\n"})
    assert not findings_for(repo.check(), "WC202")


def test_wc202_callable_property_annotation_is_silent(tmp_path):
    before = "from typing import Callable\nclass Cart:\n    def total(self):\n        return 1\n"
    caller = "from models import Cart\ncart = Cart()\ncart.total()\n"
    repo = Repo(tmp_path).write({"models.py": before, "use.py": caller}).commit()
    repo.write(
        {
            "models.py": "from typing import Callable\nclass Cart:\n    @property\n    def total(self) -> Callable[[], int]:\n        return lambda: 1\n"
        }
    )
    assert not findings_for(repo.check(), "WC202")


def test_wc202_existing_property_is_silent(tmp_path):
    models = "class Cart:\n    @property\n    def total(self):\n        return 1\n"
    repo = Repo(tmp_path).write({"models.py": models}).commit()
    repo.write({"use.py": "from models import Cart\ncart = Cart()\ncart.total()\n"})
    assert not findings_for(repo.check(), "WC202")


def test_wc202_property_access_without_call_is_silent(tmp_path):
    before = "class Cart:\n    def total(self):\n        return 1\n"
    repo = (
        Repo(tmp_path)
        .write({"models.py": before, "use.py": "from models import Cart\ncart = Cart()\ncart.total()\n"})
        .commit()
    )
    repo.write(
        {
            "models.py": before.replace("    def total", "    @property\n    def total"),
            "use.py": "from models import Cart\ncart = Cart()\ncart.total\n",
        }
    )
    assert not findings_for(repo.check(), "WC202")


@pytest.mark.parametrize("annotation", ["int", "str", "'int'"])
def test_wc202_annotated_non_callable_property(tmp_path, annotation):
    before = "class Cart:\n    def total(self):\n        return self.value\n"
    caller = "from models import Cart\ncart = Cart()\ncart.total()\n"
    repo = Repo(tmp_path).write({"models.py": before, "use.py": caller}).commit()
    repo.write({"models.py": before.replace("def total(self):", f"@property\n    def total(self) -> {annotation}:")})
    (f,) = findings_for(repo.check(), "WC202")
    assert f.path == "use.py" and "Cart.total" in f.message


def test_wc202_new_property_and_call_is_silent(tmp_path):
    repo = Repo(tmp_path).write({"models.py": "class Cart:\n    pass\n"}).commit()
    repo.write(
        {
            "models.py": "class Cart:\n    @property\n    def total(self):\n        return 1\n",
            "use.py": "from models import Cart\ncart = Cart()\ncart.total()\n",
        }
    )
    assert not findings_for(repo.check(), "WC202")


@pytest.mark.parametrize("override", [False, True])
def test_wc202_inherited_property_dispatch(tmp_path, override):
    child = (
        "class Child(Cart):\n    def total(self):\n        return 2\n" if override else "class Child(Cart):\n    pass\n"
    )
    models = "class Cart:\n    def total(self):\n        return 1\n\n" + child
    caller = "from models import Child\ncart = Child()\ncart.total()\n"
    repo = Repo(tmp_path).write({"models.py": models, "use.py": caller}).commit()
    repo.write({"models.py": models.replace("class Cart:\n    def", "class Cart:\n    @property\n    def", 1)})
    assert len(findings_for(repo.check(), "WC202")) == (0 if override else 1)


@pytest.mark.parametrize(
    "before",
    [
        "from external import Base\nclass Cart(Base):\n    def total(self):\n        return 1\n",
        "class Cart:\n    def __getattribute__(self, name):\n        return lambda: 1\n    def total(self):\n        return 1\n",
        "from external import property\nclass Cart:\n    def total(self):\n        return 1\n",
    ],
)
def test_wc202_uncertain_property_dispatch_is_silent(tmp_path, before):
    caller = "from models import Cart\ncart = Cart()\ncart.total()\n"
    repo = Repo(tmp_path).write({"models.py": before, "use.py": caller}).commit()
    repo.write({"models.py": before.replace("    def total", "    @property\n    def total")})
    assert not findings_for(repo.check(), "WC202")


def test_wc202_preexisting_invalid_call_is_silent(tmp_path):
    before = "class Cart:\n    def total(self):\n        return 1\n"
    caller = "from models import Cart\ncart = Cart()\ncart.total(1)\n"
    repo = Repo(tmp_path).write({"models.py": before, "use.py": caller}).commit()
    repo.write({"models.py": before.replace("    def total", "    @property\n    def total")})
    assert not findings_for(repo.check(), "WC202")


def _convert_property(
    tmp_path, reader, *, getter="return 3", after=None, extra="", current_read=None, method="def vat(self):"
):
    models = f"class Cart:\n    @property\n    def vat(self):\n        {getter}\n" + extra
    repo = Repo(tmp_path).write({"models.py": models, "use.py": reader}).commit()
    repo.write({"models.py": after or models.replace("    @property\n    def vat(self):", f"    {method}", 1)})
    if current_read is not None:
        repo.write({"use.py": current_read})
    return repo


@pytest.mark.parametrize("expr", ["cart.vat * 2", "2 + cart.vat", "-cart.vat", "cart.vat[0]"])
def test_wc202_property_becomes_method_in_unchanged_value_use(tmp_path, expr):
    reader = f"from models import Cart\ndef total(cart: Cart):\n    return {expr}\n"
    repo = _convert_property(tmp_path, reader, getter="return self.rate")
    (f,) = findings_for(repo.check(), "WC202")
    assert (f.path, f.line, f.symbol) == ("use.py", 3, "models.Cart.vat")
    assert "property" in f.message and "method" in f.message
    assert "Cart.vat()" in f.hint and "models.py:2" in f.hint


@pytest.mark.parametrize("stmt", ["value = cart.vat", "value: int = cart.vat", "return cart.vat"])
def test_wc202_property_known_value_forwarded(tmp_path, stmt):
    reader = f"from models import Cart\ndef total():\n    cart = Cart()\n    {stmt}\n"
    repo = _convert_property(tmp_path, reader, current_read=reader + "# unrelated edit\n")
    assert [f.line for f in findings_for(repo.check(), "WC202")] == [4]


def test_wc202_property_method_with_required_argument_has_accurate_hint(tmp_path):
    reader = "from models import Cart\ndef total(cart: Cart):\n    return cart.vat * 2\n"
    repo = _convert_property(tmp_path, reader, method="def vat(self, country):")
    (f,) = findings_for(repo.check(), "WC202")
    assert "Cart.vat(country)" in f.hint


@pytest.mark.parametrize("override", [False, True])
def test_wc202_property_read_with_inheritance(tmp_path, override):
    child = "\nclass Child(Cart):\n" + ("    @property\n    def vat(self): return 2\n" if override else "    pass\n")
    reader = "from models import Child, Cart\ndef f(cart: Child): return cart.vat * 2\ndef g(cart: Cart): return cart.vat * 2\n"
    repo = _convert_property(tmp_path, reader, extra=child)
    assert [f.line for f in findings_for(repo.check(), "WC202")] == ([] if override else [2, 3])


@pytest.mark.parametrize(
    ("reader", "getter"),
    [
        ("cart.vat()", "return 3"),
        ("cart.vat = 3", "return 3"),
        ("del cart.vat", "return 3"),
        ("cb = cart.vat", "return lambda: 3"),
        ("return cart.vat", "return self.unknown"),
        ("register(cart.vat)", "return lambda: 3"),
        ("return callable(cart.vat)", "return lambda: 3"),
        ("return Cart.vat", "return 3"),
        ("return '%s' % cart.vat", "return 3"),
        ("with pytest.raises(TypeError):\n        return cart.vat * 2", "return 3"),
    ],
)
def test_wc202_property_to_method_near_misses(tmp_path, reader, getter):
    use = f"from models import Cart\nimport pytest\ndef f(cart: Cart):\n    {reader}\n"
    repo = _convert_property(tmp_path, use, getter=getter)
    assert not findings_for(repo.check(), "WC202")


def test_wc202_changed_read_is_not_a_stranded_caller(tmp_path):
    old = "from models import Cart\ndef total(cart: Cart): return 0\n"
    repo = _convert_property(tmp_path, old, current_read=old.replace("return 0", "return cart.vat * 2"))
    assert not findings_for(repo.check(), "WC202")


def test_wc202_instance_read_not_class_descriptor(tmp_path):
    extra = "\n    def instance(this): return this.vat * 2\n    @classmethod\n    def desc(klass): return klass.vat\n"
    repo = _convert_property(tmp_path, "", extra=extra)
    found = findings_for(repo.check(), "WC202")
    assert [(f.path, f.line) for f in found] == [("models.py", 5)]


@pytest.mark.parametrize("method", ["@replaced\n    def vat(self):", "@property\n    def vat(self):"])
def test_wc202_no_proven_method_conversion(tmp_path, method):
    reader = "from models import Cart\ndef total(cart: Cart): return cart.vat * 2\n"
    repo = _convert_property(tmp_path, reader, method=method)
    assert not findings_for(repo.check(), "WC202")


def test_wc202_property_method_cache_parity(tmp_path):
    reader = "from models import Cart\ndef total(cart: Cart): return cart.vat * 2\n"
    repo = _convert_property(tmp_path, reader)
    expected = findings_for(repo.check(), "WC202")
    assert len(expected) == 1
    assert findings_for(repo.check(use_cache=True), "WC202") == expected
    assert findings_for(repo.check(use_cache=True), "WC202") == expected


@pytest.mark.parametrize(
    ("before", "after"),
    [
        ("cart\n        .vat()", "cart\n        .vat"),
        ("cart\n        .other", "cart\n        .vat"),
        ("cart.vat\n        is None", "cart.vat\n        * 2"),
    ],
)
def test_wc202_property_use_edited_on_a_continuation_line(tmp_path, before, after):
    reader = f"from models import Cart\ndef f(cart: Cart):\n    return (\n        {before}\n    )\n"
    repo = _convert_property(tmp_path, reader, current_read=reader.replace(before, after))
    assert not findings_for(repo.check(), "WC202")


def test_wc202_old_broken_getter_is_not_a_regression(tmp_path):
    reader = "from models import Cart\ndef f(cart: Cart): return cart.vat * 2\n"
    before = "class Cart:\n    @property\n    def vat(self, required): return 3\n"
    repo = Repo(tmp_path).write({"models.py": before, "use.py": reader}).commit()
    repo.write({"models.py": before.replace("    @property\n", "")})
    assert not findings_for(repo.check(), "WC202")


def test_wc202_removed_child_override_does_not_strand_a_callback(tmp_path):
    reader = "from models import Child\ndef f(child: Child): return child.vat\n"
    before = (
        "class Cart:\n    @property\n    def vat(self): return 3\nclass Child(Cart):\n    def vat(self): return 4\n"
    )
    repo = Repo(tmp_path).write({"models.py": before, "use.py": reader}).commit()
    repo.write({"models.py": before.replace("    @property\n", "").replace("    def vat(self): return 4", "    pass")})
    assert not findings_for(repo.check(), "WC202")


@pytest.mark.parametrize("rebind", ["annotation", "import"])
def test_wc202_changed_receiver_does_not_strand_a_callback(tmp_path, rebind):
    reader = (
        "from models import Other as T\ndef f(cart: T):\n    return cart.vat\n"
        if rebind == "import"
        else "from models import Other, Cart\ndef f(cart: Other):\n    return cart.vat\n"
    )
    current = reader.replace("Other as T", "Cart as T").replace("cart: Other", "cart: Cart")
    repo = _convert_property(
        tmp_path, reader, extra="\nclass Other:\n    def vat(self): return 3\n", current_read=current
    )
    assert not findings_for(repo.check(), "WC202")


# Two parameters change places: the old call still fits, but its arguments go to the wrong names.
def _swap(tmp_path, before, after, call):
    name = before.split()[1].split("(")[0].rstrip(":")
    caller = f"from models import {name}\n\n{call}\n"
    repo = Repo(tmp_path).write({"models.py": before, "use.py": caller}).commit()
    repo.write({"models.py": after})
    return findings_for(repo.check(), "WC202")


@pytest.mark.parametrize(
    "before, after, call",
    [
        ("def move(dst, src): ...\n", "def move(src, dst): ...\n", 'move("a", "b")'),
        ("def move(dst, src): ...\n", "def move(src, dst, force=False): ...\n", 'move("a", "b")'),
        ("def move(a=0, b=0, c=0): ...\n", "def move(c=0, a=0, b=0): ...\n", "move(1, 2)"),
        ("def move(a, b, c): ...\n", "def move(c, b, a): ...\n", "move(1, 2, 3)"),
        (
            "class Disk:\n    def move(self, dst, src): ...\n",
            "class Disk:\n    def move(self, src, dst): ...\n",
            'disk = Disk()\ndisk.move("a", "b")',
        ),
        (
            "class Move:\n    def __init__(self, dst, src): ...\n",
            "class Move:\n    def __init__(self, src, dst): ...\n",
            'Move("a", "b")',
        ),
    ],
)
def test_wc202_swapped_parameters(tmp_path, before, after, call):
    (f,) = _swap(tmp_path, before, after, call)
    assert f.path == "use.py" and f.severity == "warning"
    assert "old order" in f.message and "by keyword" in f.hint


def test_wc202_swapped_positional_only_parameters(tmp_path):
    (f,) = _swap(tmp_path, "def move(dst, src, /): ...\n", "def move(src, dst, /): ...\n", "move(1, 2)")
    assert "Reorder the arguments" in f.hint and "keyword" not in f.hint


@pytest.mark.parametrize(
    "before, after, call",
    [
        # Calls with keywords are fine, and so is one positional argument that moved.
        ("def move(dst, src): ...\n", "def move(src, dst): ...\n", 'move(src="b", dst="a")'),
        ("def move(x, dst, src): ...\n", "def move(x, src, dst): ...\n", "move(1)"),
        # The moved parameters are not passed.
        ("def move(a, b=0, c=0): ...\n", "def move(a, c=0, b=0): ...\n", "move(1)"),
        # A rename is not a swap, and neither is a parameter added or removed.
        ("def move(dst, src): ...\n", "def move(target, source): ...\n", "move(1, 2)"),
        ("def move(a, b): ...\n", "def move(x, a, b=0): ...\n", "move(1, 2)"),
        ("def move(a, b, c=0): ...\n", "def move(b, c=0): ...\n", "move(1, 2)"),
        ("def move(*, dst, src): ...\n", "def move(*, src, dst): ...\n", "move(dst=1, src=2)"),
    ],
)
def test_wc202_reordered_parameters_near_misses(tmp_path, before, after, call):
    assert not _swap(tmp_path, before, after, call)


@pytest.mark.parametrize("fixed", ['move(\n    "b",\n    "a",\n)', 'move(\n    "a",\n    "b",\n)'])
def test_wc202_swapped_parameters_multiline_call(tmp_path, fixed):
    """A call whose arguments were edited with the signature is not an old call, even if `move(` was not."""
    old = 'from models import move\n\nmove(\n    "a",\n    "b",\n)\n'
    repo = Repo(tmp_path).write({"models.py": "def move(dst, src): ...\n", "use.py": old}).commit()
    repo.write({"models.py": "def move(src, dst): ...\n", "use.py": f"from models import move\n\n{fixed}\n"})
    assert len(findings_for(repo.check(), "WC202")) == (0 if '"b",\n    "a"' in fixed else 1)


# A function becomes async: old calls get a coroutine instead of the result.
SYNC = "def load(n=0):\n    return [1]\n"
ASYNC = f"async {SYNC}"


def _async_change(tmp_path, before, after, body, head="import asyncio\nfrom models import load\n"):
    repo = Repo(tmp_path).write({"models.py": before, "use.py": f"{head}\n{body}\n"}).commit()
    repo.write({"models.py": after})
    return findings_for(repo.check(), "WC202")


@pytest.mark.parametrize(
    "body",
    [
        "load()",
        "load(*[1])",
        "len(load())",
        "load()[0]",
        "load().append(2)",
        "load() + [2]",
        "[1] == load()",
        "print(*load())",
        "print(f'{load()}')",
        "a, b = load()",
        "for x in load(): ...",
        "[x for x in load()]",
        "if load() and a: ...",
        "while not load(): ...",
        "assert load()",
        "with load(): ...",
        "def f(): x = load(); return x[0]",
        "def f(): x: list = load(); return len(x)",
        "def f(): x = load()",
        "async def f(): load()",
    ],
)
def test_wc202_call_of_a_function_that_became_async(tmp_path, body):
    (f,) = _async_change(tmp_path, SYNC, ASYNC, body)
    assert (f.path, f.line, f.severity) == ("use.py", 4, "error")
    assert "`load` is now async (models.py:1)" in f.message and "await load(...)" in f.hint


@pytest.mark.parametrize(
    "body",
    [
        "asyncio.run(load())",
        "tasks = [load(), load()]",
        "x = load()",  # another file may await it
        "def f(): return load()",
        "def f(): return lambda: load()",
        "def f(): yield load()",
        "def f(box): box.x = load()",
        "async def f(): await load()",
        "async def f(): await asyncio.gather(load(), load())",
        "async def f(): x = load(); await x",
        "async def f(): x = load(); await asyncio.wait([x])",
        "async def f(): x = load(); x = await x if asyncio.iscoroutine(x) else x; return x[0]",
        "def f():\n    x = load()\n    async def g(): await x\n    return g",
        "def f(): load().close()",
        "def f(load): load()[0]",
        "def len(x): ...\nlen(load())",
        "import pytest\nwith pytest.raises(TypeError):\n    load()[0]",
        "load()  # wirecheck: ignore[WC202]",
    ],
)
def test_wc202_silent_when_the_coroutine_may_be_awaited(tmp_path, body):
    assert not _async_change(tmp_path, SYNC, ASYNC, body)


@pytest.mark.parametrize("head", ["from models import load as fetch\n", "import models\nfetch = 1\n"])
def test_wc202_became_async_through_other_names(tmp_path, head):
    call = "fetch()[0]" if " as " in head else "models.load()[0]"
    assert len(_async_change(tmp_path, SYNC, ASYNC, call, head)) == 1


def test_wc202_became_async_reports_only_old_calls(repo):
    old = {"app/store.py": SYNC, "app/a.py": "from app.store import load\n\nload()[0]\n"}
    repo.write(old).commit("store")
    repo.write({"app/store.py": ASYNC, "app/b.py": "from app.store import load\n\nload()[0]\n"})
    for _ in range(2):  # the second run reads the parse cache
        assert [f.path for f in findings_for(repo.check(use_cache=True), "WC202")] == ["app/a.py"]


@pytest.mark.parametrize(
    "before, after",
    [
        (ASYNC, ASYNC.replace("[1]", "[2]")),
        (SYNC, f"@wrapped\n{ASYNC}"),  # the decorator may run it
        ("def load():\n    yield 1\n", "async def load():\n    yield 1\n"),
    ],
)
def test_wc202_silent_when_the_call_does_not_become_a_coroutine(tmp_path, before, after):
    assert not _async_change(tmp_path, before, after, "load()")


@pytest.mark.parametrize(
    "body, count",
    [
        ("cart = Cart()\ncart.total() + 1", 1),
        ("def f(cart: Cart): return cart.total() + 1", 1),
        ("class Own(Cart):\n    def show(self): return self.total() + 1", 1),
        # An object of a subclass may have a `total` that is not async, and so may an object that is given one.
        ("class Own(Cart):\n    def total(self): return 1\ndef f(cart: Cart): return cart.total() + 1", 0),
        ("class Own(Cart):\n    async def total(self): return 1\ndef f(cart: Cart): return cart.total() + 1", 1),
        ("def f(cart: Cart): return cart.total() + 1\ndef g(cart): cart.total = int", 0),
        ("def f(cart): return cart.total() + 1", 0),
    ],
)
def test_wc202_method_became_async(tmp_path, body, count):
    before = "class Cart:\n    def total(self):\n        return 1\n"
    after = before.replace("def total", "async def total")
    found = _async_change(tmp_path, before, after, body, "from models import Cart\n")
    assert len(found) == count and all("`Cart.total` is now async" in f.message for f in found)


@pytest.mark.parametrize(
    "after, count",
    [
        (SYNC, 1),
        ("def load():\n    print()\n", 1),
        ("def load():\n    yield 1\n", 1),
        ("def load() -> dict[str, int]:\n    return build()\n", 1),
        ("def load():\n    rows = []\n    rows.append(1)\n    return rows\n", 1),
        # These may still return something to await.
        ("def load():\n    return build()\n", 0),
        ("def load() -> 'Awaitable[int]':\n    return build()\n", 0),
        ("def load():\n    rows = []\n    rows = build()\n    return rows\n", 0),
        ("def load(rows=None):\n    rows = [] if rows else None\n    return rows\n", 0),
        ("def load():\n    ...\n", 0),
        ("def load():\n    print()\n    raise NotImplementedError\n", 0),
        (f"@wrapped\n{SYNC}", 0),
    ],
)
def test_wc202_await_of_a_function_that_is_no_longer_async(tmp_path, after, count):
    found = _async_change(tmp_path, ASYNC, after, "async def f(): await load()")
    assert len(found) == count
    assert all("`load` is no longer async (models.py:1)" in f.message and "Remove the `await`" in f.hint for f in found)


# WC203 ------------------------------------------------------------------------------
def test_wc203_renamed_function_still_imported(repo):
    changed = dedent(BASE["app/users.py"]).replace("def create_user(", "def make_user(")
    repo.write({"app/users.py": changed})
    found = findings_for(repo.check(), "WC203")
    assert found and all(f.path == "app/api.py" for f in found)
    assert any("renamed to `make_user`" in f.message for f in found)


# WC201: indirect constructor calls


def test_wc201_cls_constructor_bad_call(repo):
    repo.write(
        {
            "app/cart.py": """
            class Cart:
                def __init__(self, n):
                    self.n = n

                @classmethod
                def empty(cls):
                    return cls(1, 2, 3)
        """
        }
    )

    (hit,) = findings_for(repo.check(), "WC201")
    assert "takes at most 1" in hit.message


def test_wc201_cls_constructor_valid_call(repo):
    repo.write(
        {
            "app/cart.py": """
            class Cart:
                def __init__(self, n):
                    self.n = n

                @classmethod
                def empty(cls):
                    return cls(1)
        """
        }
    )

    assert not findings_for(repo.check(), "WC201")


def test_wc201_cls_constructor_subclass_override(repo):
    repo.write(
        {
            "app/cart.py": """
            class Cart:
                def __init__(self, n):
                    self.n = n

                @classmethod
                def empty(cls):
                    return cls(1, 2, 3)
        """,
            "app/special.py": """
            from app.cart import Cart

            class SpecialCart(Cart):
                def __init__(self, a, b, c):
                    self.values = (a, b, c)
        """,
        }
    )

    assert not findings_for(repo.check(), "WC201")


def test_wc201_cls_constructor_inherited(repo):
    repo.write(
        {
            "app/cart.py": """
            class Cart:
                def __init__(self, n):
                    self.n = n

                @classmethod
                def empty(cls):
                    return cls(1, 2, 3)

            class SpecialCart(Cart):
                pass
        """
        }
    )

    (hit,) = findings_for(repo.check(), "WC201")
    assert "takes at most 1" in hit.message


def test_wc201_cls_constructor_reassigned(repo):
    repo.write(
        {
            "app/cart.py": """
            class Cart:
                def __init__(self, n):
                    self.n = n

                @classmethod
                def empty(cls):
                    cls = lambda a, b, c: (a, b, c)
                    return cls(1, 2, 3)
        """
        }
    )

    assert not findings_for(repo.check(), "WC201")


def test_wc201_cls_constructor_custom_receiver(repo):
    repo.write(
        {
            "app/cart.py": """
            class Cart:
                def __init__(self, n):
                    self.n = n

                @classmethod
                def empty(klass):
                    return klass(1, 2, 3)
        """
        }
    )

    (hit,) = findings_for(repo.check(), "WC201")
    assert "takes at most 1" in hit.message


def test_wc201_cls_constructor_staticmethod(repo):
    repo.write(
        {
            "app/cart.py": """
            class Cart:
                def __init__(self, n):
                    self.n = n

                @staticmethod
                def empty(cls):
                    return cls(1, 2, 3)
        """
        }
    )

    assert not findings_for(repo.check(), "WC201")


def test_wc201_type_self_constructor_bad_call(repo):
    repo.write(
        {
            "app/cart.py": """
            class Cart:
                def __init__(self, n):
                    self.n = n

                def copy(self):
                    return type(self)(1, 2, 3)
        """
        }
    )

    (hit,) = findings_for(repo.check(), "WC201")
    assert "takes at most 1" in hit.message


def test_wc201_type_self_constructor_valid_call(repo):
    repo.write(
        {
            "app/cart.py": """
            class Cart:
                def __init__(self, n):
                    self.n = n

                def copy(self):
                    return type(self)(1)
        """
        }
    )

    assert not findings_for(repo.check(), "WC201")


def test_wc201_type_self_constructor_shadowed(repo):
    repo.write(
        {
            "app/cart.py": """
            class Cart:
                def __init__(self, n):
                    self.n = n

                def copy(self, type):
                    return type(self)(1, 2, 3)
        """
        }
    )

    assert not findings_for(repo.check(), "WC201")


def test_wc201_type_self_constructor_subclass_override(repo):
    repo.write(
        {
            "app/cart.py": """
            class Cart:
                def __init__(self, n):
                    self.n = n

                def copy(self):
                    return type(self)(1, 2, 3)
        """,
            "app/special.py": """
            from app.cart import Cart

            class SpecialCart(Cart):
                def __init__(self, a, b, c):
                    self.values = (a, b, c)
        """,
        }
    )

    assert not findings_for(repo.check(), "WC201")


def test_wc201_type_self_constructor_late_shadowing(repo):
    repo.write(
        {
            "app/api.py": """
class Cart:
    def __init__(self, n):
        self.n = n

    def copy(self):
        return type(self)(1, 2, 3)


def type(obj):
    return lambda *args: args
"""
        }
    )
    assert not findings_for(repo.check(), "WC201")


def test_wc201_cls_constructor_shadowed_decorator(repo):
    repo.write(
        {
            "app/api.py": """
def classmethod(func):
    return lambda: func(lambda *args: args)


class Cart:
    def __init__(self, n):
        self.n = n

    @classmethod
    def create(cls):
        return cls(1, 2, 3)
"""
        }
    )
    assert not findings_for(repo.check(), "WC201")


@pytest.mark.parametrize(
    "call", ["@classmethod\n    def make(cls):\n        return cls(1)", "def copy(self):\n        return type(self)(1)"]
)
def test_wc201_indirect_constructor_in_a_mixin_is_silent(repo, call):
    repo.write({"app/mixin.py": f"class Copies:\n    {call}\n"})
    assert not findings_for(repo.check(), "WC201")


def test_wc203_deleted_module_still_imported(repo):
    repo.write({"app/extra.py": "VALUE = 1\n", "app/use.py": "from app.extra import VALUE\n"}).commit("extra")
    repo.delete("app/extra.py")
    (f,) = findings_for(repo.check(), "WC203")
    assert f.path == "app/use.py" and "deletes" in f.message


def test_wc203_silent_when_callers_updated(repo):
    users = dedent(BASE["app/users.py"]).replace("def create_user(", "def make_user(")
    api = dedent(BASE["app/api.py"]).replace("create_user", "make_user")
    repo.write({"app/users.py": users, "app/api.py": api})
    assert not findings_for(repo.check(), "WC203")


STORE = """
    from app.disk import sync

    __all__ = [
        "load",
        "save",
        "sync",
    ]

    def load():
        return 1

    def save(value):
        return value
    """
WITHOUT_SAVE = dedent(STORE).replace("def save(value):\n    return value\n", "")


@pytest.mark.parametrize(
    ("changed", "line", "message", "hint"),
    [
        (WITHOUT_SAVE, 5, "lists `save`, which this change removes", "Take `save` out"),
        (
            dedent(STORE).replace("def save(", "def store("),
            5,
            "lists `save`, which this change renamed to `store`",
            "List `store` instead",
        ),
        (dedent(STORE).replace("from app.disk import sync\n", ""), 4, "lists `sync`", "Take `sync` out"),
        # The edit touches the line of `__all__` itself.
        (
            '__all__ = ["load", "save", "new"]\ndef load():\n    return 1\ndef new():\n    return 2\n',
            1,
            "lists `save`",
            "",
        ),
    ],
)
def test_wc203_removed_name_still_in_dunder_all(tmp_path, changed, line, message, hint):
    disk = "def sync():\n    return 0\n"
    repo = Repo(tmp_path).write({"app/__init__.py": "", "app/disk.py": disk, "app/store.py": STORE}).commit()
    repo.write({"app/store.py": changed})
    (f,) = findings_for(repo.check(), "WC203")
    assert (f.path, f.line) == ("app/store.py", line)
    assert message in f.message and hint in f.hint and "from app.store import *" in f.hint


@pytest.mark.parametrize(
    "changed",
    [
        WITHOUT_SAVE.replace('    "save",\n', ""),
        WITHOUT_SAVE + "\ndef __getattr__(name):\n    return name\n",
        WITHOUT_SAVE + "\nimport lazy\n__getattr__, __dir__, _ = lazy.attach(__name__)\n",
        WITHOUT_SAVE + "\nfrom app.disk import *\n",
        WITHOUT_SAVE + "\nfrom app.disk import sync as save\n",
        WITHOUT_SAVE + "\nfrom app import disk\n__all__ += disk.__all__\n",
        WITHOUT_SAVE + "\ntry:\n    from fast import save\nexcept ImportError:\n    save = None\n",
        WITHOUT_SAVE + '\n__all__.remove("save")\n',
        WITHOUT_SAVE + '\nglobals()["save"] = load\n',
    ],
    ids=[
        "updated",
        "getattr",
        "lazy-getattr",
        "star-import",
        "imported",
        "built-from-another-module",
        "try",
        "remove",
        "globals",
    ],
)
def test_wc203_dunder_all_that_still_holds_or_cannot_be_known(tmp_path, changed):
    disk = "__all__ = ['sync']\ndef sync():\n    return 0\n"
    repo = Repo(tmp_path).write({"app/__init__.py": "", "app/disk.py": disk, "app/store.py": STORE}).commit()
    repo.write({"app/store.py": changed})
    assert not findings_for(repo.check(), "WC203")


def test_wc203_name_missing_from_dunder_all_before_the_change_is_not_reported(tmp_path):
    repo = Repo(tmp_path).write({"app/__init__.py": "", "app/store.py": WITHOUT_SAVE.split("\n", 2)[2]}).commit()
    repo.write({"app/store.py": WITHOUT_SAVE.split("\n", 2)[2] + "\ndef other():\n    return 3\n"})
    assert not findings_for(repo.check(), "WC203")


def test_deleted_module_hint_names_the_new_module_that_defines_the_name(tmp_path):
    repo = (
        Repo(tmp_path)
        .write(
            {
                "app/__init__.py": "from app import b\n",
                "app/a.py": "def f(x):\n    return x\n",
                "app/b.py": "from app.a import f\nprint(f(1))\n",
            }
        )
        .commit()
    )
    repo.delete("app/a.py").write({"app/c.py": "def f(x):\n    y = x\n    return y\n"})
    (hit,) = [f for f in findings_for(repo.check(), "WC203") if f.path == "app/b.py"]
    assert "deletes" in hit.message and "from app.c import f" in hit.hint


def test_wc203_deleted_data_file_still_opened(tmp_path):
    repo = (
        Repo(tmp_path)
        .write(
            {
                "data/rates.json": '{"usd": 1}\n',
                "app/rates.py": 'def rates():\n    return open("data/rates.json").read()\n',
            }
        )
        .commit()
    )
    repo.delete("data/rates.json")
    (f,) = findings_for(repo.check(), "WC203")
    assert f.severity.value == "warning"
    assert (f.path, f.line) == ("app/rates.py", 2)
    assert "data/rates.json" in f.message and "deletes" in f.message


def test_wc203_deleted_root_data_file_and_bare_names_are_ignored(tmp_path):
    repo = (
        Repo(tmp_path)
        .write(
            {
                "config.json": '{"env": "prod"}\n',
                "package-lock.json": "{}\n",
                "conf/config.json": '{"env": "dev"}\n',
                "app/cfg.py": (
                    "from pathlib import Path\n"
                    'LOCKS = {"poetry.lock", "package-lock.json"}\n'
                    "def load(tmp):\n"
                    '    _ = tmp / "config.json"\n'
                    '    _ = Path("conf") / "config.json"\n'
                    '    return open("config.json").read()\n'
                ),
            }
        )
        .commit()
    )
    repo.delete("config.json").delete("package-lock.json")
    assert not findings_for(repo.check(), "WC203")


def test_wc203_deleted_data_file_guarded_and_write_calls_stay_silent(tmp_path):
    repo = (
        Repo(tmp_path)
        .write(
            {
                "data/r.json": '{"ok": true}\n',
                "data/s.json": '{"ok": true}\n',
                "app/use.py": (
                    "import os\n"
                    "from pathlib import Path\n"
                    "def guarded():\n"
                    '    if os.path.exists("data/r.json"):\n'
                    '        return open("data/r.json").read()\n'
                    "    return None\n"
                    "def early_return():\n"
                    '    if not Path("data/r.json").exists():\n'
                    "        return None\n"
                    '    return Path("data/r.json").read_text()\n'
                    "def expected():\n"
                    "    try:\n"
                    '        return open("data/r.json").read()\n'
                    "    except FileNotFoundError:\n"
                    "        return None\n"
                    "def writes():\n"
                    '    open("data/r.json", "w").write("x")\n'
                    '    Path("data/r.json").write_text("x")\n'
                    "def reads_bytes():\n"
                    '    return Path("data/s.json").read_bytes()\n'
                ),
            }
        )
        .commit()
    )
    repo.delete("data/r.json", "data/s.json")
    found = findings_for(repo.check(), "WC203")
    assert [(f.path, f.line, f.severity.value) for f in found] == [("app/use.py", 20, "warning")]


def test_wc203_deleted_data_file_requires_full_path(tmp_path):
    repo = (
        Repo(tmp_path)
        .write(
            {
                "data/rates.json": '{"usd": 1}\n',
                "app/rates.py": (
                    "def a():\n"
                    '    return open("rates.json").read()\n'
                    "def b():\n"
                    '    return open("sub/data/rates.json").read()\n'
                    "def c():\n"
                    '    return open("other/rates.json").read()\n'
                    "def d():\n"
                    '    return "https://example.com/data/rates.json"\n'
                ),
            }
        )
        .commit()
    )
    repo.delete("data/rates.json")
    assert not findings_for(repo.check(), "WC203")


def test_wc203_renamed_data_file_warns_old_path_only(tmp_path):
    repo = (
        Repo(tmp_path)
        .write(
            {
                "data/rates.json": '{"usd": 1}\n' * 10,
                "app/rates.py": (
                    "def old():\n"
                    '    return open("data/rates.json").read()\n'
                    "def new():\n"
                    '    return open("data/new_rates.json").read()\n'
                ),
            }
        )
        .commit()
    )
    repo.git("mv", "data/rates.json", "data/new_rates.json")
    (f,) = findings_for(repo.check(), "WC203")
    assert f.severity.value == "warning"
    assert (f.path, f.line) == ("app/rates.py", 2)
    assert "data/rates.json" in f.message and "data/new_rates.json" in f.hint


def test_wc203_data_file_multiple_refs_and_dedup_and_existing_file(tmp_path):
    repo = (
        Repo(tmp_path)
        .write(
            {
                "data/rates.json": '{"usd": 1}\n',
                "data/keep.json": '{"ok": true}\n',
                "app/rates.py": (
                    "def first():\n"
                    '    return open("data/rates.json").read(), open("./data/rates.json").read()\n'
                    "def second():\n"
                    '    return open(r"data\\rates.json").read()\n'
                    "def third():\n"
                    '    return open("data/keep.json").read()\n'
                ),
                "tests/test_rates.py": (
                    "import pytest\n"
                    "def test_missing():\n"
                    "    with pytest.raises(FileNotFoundError):\n"
                    '        open("data/rates.json")\n'
                ),
            }
        )
        .commit()
    )
    repo.delete("data/rates.json").write({"data/keep.json": '{"ok": false}\n'})
    found = findings_for(repo.check(), "WC203")
    assert [(f.path, f.line, f.severity.value) for f in found] == [
        ("app/rates.py", 2, "warning"),
        ("app/rates.py", 4, "warning"),
    ]


def test_wc203_data_file_in_tests_warns_unless_expected_file_error(tmp_path):
    repo = (
        Repo(tmp_path)
        .write(
            {
                "tests/fixtures/rates.json": '{"usd": 1}\n',
                "data/rates.json": '{"usd": 1}\n',
                "tests/test_rates.py": (
                    "import unittest\n"
                    "import pytest\n"
                    "def test_fixture():\n"
                    '    return open("tests/fixtures/rates.json").read()\n'
                    "def test_plain_missing():\n"
                    '    return open("data/rates.json").read()\n'
                    "def test_wrong_error():\n"
                    "    with pytest.raises(ValueError):\n"
                    '        open("data/rates.json")\n'
                    "def test_broad_error():\n"
                    "    with pytest.raises(Exception):\n"
                    '        open("data/rates.json")\n'
                    "def test_expected_pytest():\n"
                    "    with pytest.raises(FileNotFoundError):\n"
                    '        open("data/rates.json")\n'
                    "    with pytest.raises(OSError):\n"
                    '        open("data/rates.json")\n'
                    "class Case(unittest.TestCase):\n"
                    "    def test_expected_unittest(self):\n"
                    "        with self.assertRaises(FileNotFoundError):\n"
                    '            open("data/rates.json")\n'
                    "        with self.assertRaisesRegex(OSError, 'missing'):\n"
                    '            open("data/rates.json")\n'
                    '        self.assertRaises(FileNotFoundError, open, "data/rates.json")\n'
                ),
            }
        )
        .commit()
    )
    repo.delete("tests/fixtures/rates.json").delete("data/rates.json")
    found = findings_for(repo.check(), "WC203")
    assert [(f.path, f.line, f.severity.value) for f in found] == [
        ("tests/test_rates.py", 4, "warning"),
        ("tests/test_rates.py", 6, "warning"),
        ("tests/test_rates.py", 9, "warning"),
        ("tests/test_rates.py", 12, "warning"),
    ]


def test_wc203_python_deletion_remains_error(tmp_path):
    repo = Repo(tmp_path).write({"app/extra.py": "VALUE = 1\n", "app/use.py": "from app.extra import VALUE\n"}).commit()
    repo.delete("app/extra.py")
    (f,) = findings_for(repo.check(), "WC203")
    assert f.severity.value == "error"


def test_wc203_data_file_internal_separators_and_absolute_path(tmp_path):
    repo = (
        Repo(tmp_path)
        .write(
            {
                "data/r.json": '{"ok": true}\n',
                "app/use.py": (
                    "def a():\n"
                    '    return open("data/./r.json").read()\n'
                    "def b():\n"
                    '    return open("data//r.json").read()\n'
                    "def c():\n"
                    '    return open("/data/r.json").read()\n'
                ),
            }
        )
        .commit()
    )
    repo.delete("data/r.json")
    found = findings_for(repo.check(), "WC203")
    assert [(f.path, f.line, f.severity.value) for f in found] == [
        ("app/use.py", 2, "warning"),
        ("app/use.py", 4, "warning"),
    ]


@pytest.mark.parametrize("staged", [False, True])
@pytest.mark.parametrize(
    "files",
    [
        {".gitignore": "data/\n"},
        {"app/make.py": "import shutil\n\n\ndef make():\n    shutil.copy('a.json', 'data/r.json')\n"},
    ],
    ids=["ignored by git", "written by the code"],
)
def test_wc203_deleted_data_file_that_the_program_makes_is_silent(tmp_path, files, staged):
    read = "def rates():\n    return open('data/r.json').read()\n"
    repo = Repo(tmp_path).write({"app/__init__.py": "", "app/m.py": read, "data/r.json": "{}\n"}).commit()
    repo.write(files).delete("data/r.json")
    repo.git("add", "-A")
    assert not findings_for(repo.check(staged=staged), "WC203")


@pytest.mark.parametrize(
    ("path", "code"),
    [
        (
            "tests/test_a.py",
            "def test_a(tmp_path, monkeypatch):\n    monkeypatch.chdir(tmp_path)\n    make()\n    {}\n",
        ),
        ("tests/test_a.py", "def test_a():\n    with CliRunner().isolated_filesystem():\n        {}\n"),
        ("svc/app/m.py", "def rates():\n    return {}\n"),
    ],
    ids=["chdir", "isolated", "subfolder project"],
)
def test_wc203_deleted_data_file_read_from_another_folder_is_silent(tmp_path, path, code):
    old = {path: code.format("open('data/r.json').read()"), "data/r.json": "{}\n", "svc/data/r.json": "{}\n"}
    repo = Repo(tmp_path).write(old).commit().delete("data/r.json")
    assert not findings_for(repo.check(), "WC203")


def test_wc203_maintainer_followup_cases(tmp_path):
    repo = (
        Repo(tmp_path)
        .write(
            {
                "data/r.json": '{"ok": true}\n',
                "app/use.py": (
                    "import os\n"
                    "def caught_broad():\n"
                    "    try:\n"
                    '        return open("data/r.json").read()\n'
                    "    except Exception:\n"
                    "        return None\n"
                    "def bool_guard():\n"
                    '    return os.path.exists("data/r.json") and open("data/r.json").read()\n'
                    "def unguarded():\n"
                    '    return open("data/r.json").read()\n'
                ),
                "tests/test_tmp.py": (
                    "def test_in_tmp(monkeypatch, tmp_path):\n"
                    "    monkeypatch.chdir(tmp_path)\n"
                    '    (tmp_path / "data").mkdir()\n'
                    '    (tmp_path / "data/r.json").write_text("x")\n'
                    '    return open("data/r.json").read()\n'
                ),
            }
        )
        .commit()
    )
    repo.delete("data/r.json")
    found = findings_for(repo.check(), "WC203")
    assert [(f.path, f.line, f.severity.value) for f in found] == [("app/use.py", 10, "warning")]
    # The program writes the file itself, so every read of it is fine.
    write = "def write():\n    with open('data/r.json', 'w') as h:\n        h.write('x')\n"
    repo.write({"app/make.py": write})
    assert not findings_for(repo.check(), "WC203")


# WC201: dataclasses.replace / _replace ----------------------------------------------
def _replace_use(imports: str, body: str) -> dict:
    return _append("app/api.py", f"{imports}\n\n\ndef bump(p: Point):\n    return {body}\n")


def test_wc201_replace_with_unknown_field_is_flagged(repo):
    repo.write(_replace_use("from dataclasses import replace", "replace(p, z=1)"))
    (hit,) = findings_for(repo.check(), "WC201")
    assert "no field `z`" in hit.message and "replace" in hit.message


def test_wc201_replace_through_module_alias_is_flagged(repo):
    repo.write(_replace_use("import dataclasses as dc", "dc.replace(p, z=1)"))
    (hit,) = findings_for(repo.check(), "WC201")
    assert "no field `z`" in hit.message


def test_wc201_replace_with_valid_field_is_silent(repo):
    repo.write(_replace_use("from dataclasses import replace", "replace(p, y=1)"))
    assert not findings_for(repo.check(), "WC201")


def test_wc201_replace_on_unknown_type_is_silent(repo):
    repo.write(_append("app/api.py", "from dataclasses import replace\n\n\ndef bump(p):\n    return replace(p, z=1)\n"))
    assert not findings_for(repo.check(), "WC201")


def test_wc201_replace_that_is_not_dataclasses_replace_is_silent(repo):
    other = "def replace(obj, **kw):\n    return obj\n"
    repo.write(_replace_use(other, "replace(p, z=1)"))
    assert not findings_for(repo.check(), "WC201")


def test_wc201_namedtuple_replace_with_unknown_field_is_flagged(repo):
    extra = "from typing import NamedTuple\n\n\nclass Pair(NamedTuple):\n    a: int\n    b: int\n"
    body = "def swap(p: Pair):\n    return p._replace(c=1)\n"
    repo.write(_append("app/api.py", f"{extra}\n\n{body}"))
    (hit,) = findings_for(repo.check(), "WC201")
    assert "no field `c`" in hit.message and "_replace" in hit.message


@pytest.mark.parametrize(
    "body",
    [
        "def f(p: Own):\n    return p._replace(b=2)\n",
        "def f(p: Point):\n    if isinstance(p, Point3):\n        return replace(p, z=2)\n    return p\n",
        "def f(p: Point):\n    def replace(o, **kw):\n        return o\n\n    return replace(p, z=2)\n",
        "def f(p: Point, replace):\n    return replace(p, xx=2)\n",
    ],
    ids=["own-method", "subclass-field", "local-function", "parameter"],
)
def test_wc201_correct_replace_calls_are_silent(repo, body):
    classes = (
        "from dataclasses import dataclass, replace\n\n\n"
        "@dataclass\nclass Point3(Point):\n    z: int = 0\n\n\n"
        "@dataclass\nclass Own:\n    a: int\n\n    def _replace(self, **kw):\n        return self\n\n\n"
    )
    repo.write(_append("app/api.py", classes + body))
    assert not findings_for(repo.check(), "WC201")


_CLI = (
    "def main():\n    return 1\n\n\ndef admin():\n    return 2\n\n\nclass App:\n    def run(self):\n        return 3\n"
)


def _installed(tmp_path, entries: str, cli: str = _CLI) -> Repo:
    manifest = f'[project]\nname = "shop"\nversion = "1"\n\n{entries}'
    return Repo(tmp_path).write({"app/__init__.py": "", "app/cli.py": cli, "pyproject.toml": manifest}).commit()


@pytest.mark.parametrize(
    "table",
    [
        "project.scripts",
        "project.gui-scripts",
        'project.entry-points."shop.plugins"',
        "project.entry-points.pytest11",
        "tool.poetry.scripts",
    ],
)
@pytest.mark.parametrize("target", ["app.cli:main", "app.cli:main [fast]", "app.cli : main"])
def test_wc203_entry_point_of_a_deleted_function(tmp_path, table, target):
    repo = _installed(tmp_path, f'[{table}]\nadmin = "app.cli:admin"\nshop = "{target}"\n')
    repo.write({"app/cli.py": _CLI.replace("def main():\n    return 1\n\n\n", "")})
    (f,) = findings_for(repo.check(), "WC203")
    assert (f.path, f.line, f.symbol) == ("pyproject.toml", 7, "app.cli.main") and f.severity == "error"
    assert "`shop`" in f.message and "removes" in f.message


def test_wc203_entry_point_of_a_renamed_function_names_the_new_one(tmp_path):
    repo = _installed(tmp_path, '[project.scripts]\nshop = "app.cli:main"\n')
    repo.write({"app/cli.py": _CLI.replace("def main", "def start")})
    (f,) = findings_for(repo.check(), "WC203")
    assert "renamed to `start`" in f.message and "`app.cli:start`" in f.hint


def test_wc203_entry_point_of_a_deleted_class(tmp_path):
    repo = _installed(tmp_path, '[project.scripts]\nshop = "app.cli:App.run"\n')
    repo.write({"app/cli.py": _CLI.split("class App")[0]})
    assert [f.symbol for f in findings_for(repo.check(), "WC203")] == ["app.cli.App"]


def test_wc203_two_entry_points_of_one_deleted_function_have_their_own_lines(tmp_path):
    entries = '[project.scripts]\na = "app.cli:main"\n\n[project.entry-points.shop]\nb = "app.cli:main"\n'
    repo = _installed(tmp_path, entries)
    repo.write({"app/cli.py": _CLI.replace("def main", "def _gone").replace("return 1", "return 9")})
    assert [f.line for f in findings_for(repo.check(), "WC203")] == [6, 9]


def test_wc203_entry_point_staged(tmp_path):
    repo = _installed(tmp_path, '[project.scripts]\nshop = "app.cli:main"\n')
    repo.write({"app/cli.py": "X = 1\n"}).git("add", "-A")
    assert [f.symbol for f in findings_for(repo.check(staged=True), "WC203")] == ["app.cli.main"]


@pytest.mark.parametrize(
    "entry, cli",
    [
        ('shop = "app.cli:main"', _CLI + "\n\ndef extra():\n    return 4\n"),  # still there
        ('shop = "app.cli:main"', "from app.start import main\n"),  # moved, and still importable from here
        ('shop = "app.cli:main"', "def __getattr__(name):\n    return print\n"),
        ('shop = "click.cli:main"', "X = 1\n"),  # not in this project
        ('# shop = "app.cli:main"', "X = 1\n"),
        ('shop = "app.cli:main"  # wirecheck: ignore[WC203]', "X = 1\n"),
    ],
)
def test_wc203_silent_for_an_entry_point_that_works_or_is_not_ours(tmp_path, entry, cli):
    repo = _installed(tmp_path, f"[project.scripts]\n{entry}\n")
    repo.write({"app/start.py": "def main():\n    return 1\n", "app/cli.py": cli})
    assert not findings_for(repo.check(), "WC203")


def test_wc203_silent_for_an_entry_point_renamed_in_both_places(tmp_path):
    repo = _installed(tmp_path, '[project.scripts]\nshop = "app.cli:main"\n')
    manifest = (repo.root / "pyproject.toml").read_text(encoding="utf-8")
    repo.write({"app/cli.py": _CLI.replace("def main", "def start")})
    repo.write({"pyproject.toml": manifest.replace("cli:main", "cli:start")})
    assert not {"WC101", "WC203"} & set(repo.rules())


def test_wc203_leaves_a_new_target_to_wc101(tmp_path):
    repo = _installed(tmp_path, '[project.scripts]\nshop = "app.cli:admin"\n')
    manifest = (repo.root / "pyproject.toml").read_text(encoding="utf-8")
    repo.write({"app/cli.py": _CLI.replace("def main():\n    return 1\n\n\n", "")})
    repo.write({"pyproject.toml": manifest.replace("cli:admin", "cli:main")})
    assert [f.rule for f in repo.check().findings if f.rule in ("WC101", "WC203")] == ["WC101"]


def _started_project(repo, config: str, text: str) -> None:
    files = {"app/worker.py": "def main():\n    pass\n", "scripts/release.py": "print(1)\n", config: text}
    repo.write(files).commit("programs")
    repo.delete("app/worker.py", "scripts/release.py")


@pytest.mark.parametrize(
    "config, text, started",
    [
        ("Dockerfile", 'CMD ["python", "-m", "app.worker"]\n', "app.worker"),
        ("Dockerfile", "RUN python3.12 -u ./scripts/release.py --now\n", "scripts/release.py"),
        ("Dockerfile", 'ENTRYPOINT ["./scripts/release.py"]\n', "scripts/release.py"),
        (".github/workflows/release.yml", "      - run: python scripts/release.py\n", "scripts/release.py"),
        (".github/workflows/release.yml", "      - run: uv run scripts/release.py\n", "scripts/release.py"),
        ("Procfile", "worker: celery -A app.worker worker\n", "app.worker"),
        ("docker-compose.yml", "    command: gunicorn app.worker:main\n", "app.worker"),
        ("pyproject.toml", '[project.scripts]\nrun = "app.worker:main"\n', "app.worker"),
    ],
)
def test_wc203_config_still_starts_a_deleted_file(repo, config, text, started):
    _started_project(repo, config, text)
    (f,) = findings_for(repo.check(), "WC203")
    assert (f.path, f.symbol) == (config, started) and f.severity == "error"
    assert f.line == len(text.splitlines())


@pytest.mark.parametrize(
    "config, text",
    [
        ("Dockerfile", "# CMD python -m app.worker\nRUN echo ok  # python scripts/release.py\n"),
        ("Dockerfile", "CMD python -m app.worker  # wirecheck: ignore[WC203]\n"),
        (".github/workflows/ci.yml", "on:\n  push:\n    paths:\n      - scripts/release.py\n"),
        (".github/workflows/ci.yml", "      - run: python -m pytest scripts/release.py\n"),
        (".github/workflows/ci.yml", "      - run: python tools/scripts/release.py\n"),
        ("Makefile", "worker:\n\techo app.workers app.worker.log release.py\n"),
        ("pyproject.toml", '[tool.coverage.run]\nomit = ["app.worker", "scripts/release.py"]\n'),
        ("data.json", '{"run": "python -m app.worker"}\n'),
    ],
)
def test_wc203_config_that_starts_nothing_removed_is_silent(repo, config, text):
    _started_project(repo, config, text)
    assert not findings_for(repo.check(), "WC203")


def test_wc203_config_updated_with_the_change(repo):
    _started_project(repo, "Dockerfile", "CMD python -m app.worker\n")
    repo.write({"Dockerfile": "CMD python -m app.api\n"})
    assert not findings_for(repo.check(), "WC203")


def test_wc203_config_names_the_new_place_of_a_renamed_file(repo):
    repo.write({"scripts/release.py": "print(1)\n", "Dockerfile": "RUN python scripts/release.py\n"}).commit("p")
    repo.git("mv", "scripts/release.py", "scripts/publish.py")
    (f,) = findings_for(repo.check(), "WC203")
    assert "renames" in f.message and "scripts/publish.py" in f.hint
    (f,) = findings_for(repo.check(staged=True), "WC203")
    assert f.path == "Dockerfile"


def test_wc203_workflow_still_starts_a_renamed_pyw_script(repo):
    workflow = ".github/workflows/gui.yml"
    repo.write({"app/gui.pyw": "print(1)\n", workflow: "      - run: python app/gui.pyw\n"}).commit("gui")
    repo.git("mv", "app/gui.pyw", "app/launcher.pyw")
    (f,) = findings_for(repo.check(), "WC203")
    assert (f.path, f.symbol) == (workflow, "app/gui.pyw")
    assert "app/launcher.pyw" in f.hint


def test_wc203_module_that_became_a_package_still_runs_by_name(repo):
    docker = "CMD python -m app.worker\nRUN python app/worker.py\n"
    repo.write({"app/worker.py": "X = 1\n", "Dockerfile": docker}).commit("p")
    repo.delete("app/worker.py")
    repo.write({"app/worker/__init__.py": "X = 1\n"})
    assert [(f.line, f.symbol) for f in findings_for(repo.check(), "WC203")] == [(2, "app/worker.py")]


def test_wc203_a_deleted_package_is_reported_once_for_each_line(repo):
    files = {"tool/__init__.py": "", "tool/jobs/__init__.py": "", "tool/jobs/nightly.py": "X = 1\n"}
    repo.write({**files, "Dockerfile": "CMD python -m tool.jobs.nightly\n"}).commit("p")
    repo.delete(*files)
    assert [f.symbol for f in findings_for(repo.check(), "WC203")] == ["tool.jobs.nightly"]


def test_wc203_deleted_main_of_a_package(repo):
    files = {"tool/__init__.py": "", "tool/__main__.py": "print(1)\n", "Dockerfile": "CMD python -m tool\n"}
    repo.write(files).commit("p")
    repo.delete("tool/__main__.py")
    (f,) = findings_for(repo.check(), "WC203")
    assert f.symbol == "tool"


def test_wc203_script_that_also_exists_next_to_the_dockerfile(repo):
    files = {"run.py": "print(1)\n", "service/run.py": "print(2)\n", "service/Dockerfile": "CMD python run.py\n"}
    repo.write(files).commit("p")
    repo.delete("run.py")
    assert not findings_for(repo.check(), "WC203")


@pytest.mark.parametrize(
    ("header", "deco"),
    [
        ("from contextlib import contextmanager\n", "@contextmanager\n"),
        ("from contextlib import asynccontextmanager\n", "@asynccontextmanager\n"),
        ("import contextlib\n", "@contextlib.contextmanager\n"),
        ("import contextlib as cl\n", "@cl.asynccontextmanager\n"),
    ],
)
def test_wc201_contextlib_decorators_preserve_signature(repo, header, deco):
    src = f'{header}{deco}def session(name):\n    yield name\n\ndef run():\n    with session("a", "b"):\n        pass\n'
    repo.write({"app/__init__.py": "", "app/main.py": src})
    (f,) = findings_for(repo.check(), "WC201")
    assert f.symbol == "app.main.session"


@pytest.mark.parametrize(
    ("header", "deco"),
    [
        ("def contextmanager(fn):\n    return fn\n", "@contextmanager\n"),
        ("from custom_lib import contextmanager\n", "@contextmanager\n"),
        ("import custom_lib as contextlib\n", "@contextlib.asynccontextmanager\n"),
    ],
)
def test_wc201_non_contextlib_decorators_stay_untrusted(repo, header, deco):
    src = f'{header}{deco}def session(name):\n    yield name\n\ndef run():\n    with session("a", "b"):\n        pass\n'
    repo.write({"app/__init__.py": "", "app/main.py": src})
    assert not findings_for(repo.check(), "WC201")


# WC202: a lost context manager --------------------------------------------------------
_MANAGER = "from contextlib import contextmanager\n\n\n@contextmanager\ndef session(name=None):\n    yield 1\n"
_BARE = "def session(name=None):\n    yield 1\n"


def _lose_manager(tmp_path, caller, old=_MANAGER, new=_BARE):
    repo = Repo(tmp_path).write({"app/__init__.py": "", "app/db.py": old, "app/api.py": caller}).commit()
    repo.write({"app/db.py": new})
    return repo


@pytest.mark.parametrize(
    "caller",
    [
        "from app.db import session\n\nwith session() as s:\n    pass\n",
        "from app.db import session as open_session\n\nwith open_session():\n    pass\n",
        "from app import db\n\ndef f():\n    with db.session() as s:\n        return s\n",
        "from app.db import session\n\ndef f(args):\n    with open('x'), session(*args) as s:\n        return s\n",
    ],
)
def test_wc202_with_on_a_function_that_lost_contextmanager(tmp_path, caller):
    (f,) = findings_for(_lose_manager(tmp_path, caller).check(), "WC202")
    assert f.path == "app/api.py" and "lost `@contextmanager`" in f.message and "TypeError" in f.message
    assert "app/db.py" in f.hint


@pytest.mark.parametrize("written", ["asynccontextmanager", "contextlib.asynccontextmanager"])
def test_wc202_async_with_on_a_function_that_lost_asynccontextmanager(tmp_path, written):
    top = "import contextlib" if "." in written else f"from contextlib import {written}"
    old = f"{top}\n\n\n@{written}\nasync def session():\n    yield 1\n"
    caller = "from app.db import session\n\nasync def f():\n    async with session() as s:\n        return s\n"
    repo = _lose_manager(tmp_path, caller, old, "async def session():\n    yield 1\n")
    (f,) = findings_for(repo.check(), "WC202")
    assert f"lost `@{written}`" in f.message and "`async with`" in f.message


@pytest.mark.parametrize(
    "caller",
    [
        "from app.db import Repo\n\ndef f(repo: Repo):\n    with repo.session():\n        pass\n",
        "from app.db import Repo\n\ndef f():\n    repo = Repo()\n    with repo.session():\n        pass\n",
        "from app.db import Repo\n\nclass Sub(Repo):\n    def f(self):\n        with self.session():\n            pass\n",
    ],
)
def test_wc202_with_on_a_method_that_lost_contextmanager(tmp_path, caller):
    old = (
        "from contextlib import contextmanager\n\n\nclass Repo:\n"
        "    @contextmanager\n    def session(self):\n        yield 1\n"
    )
    repo = _lose_manager(tmp_path, caller, old, "class Repo:\n    def session(self):\n        yield 1\n")
    (f,) = findings_for(repo.check(), "WC202")
    assert "`Repo.session` lost" in f.message


def test_wc202_with_on_a_static_method_that_lost_contextmanager(tmp_path):
    new = "class Repo:\n    @staticmethod\n    def session():\n        yield 1\n"
    old = "from contextlib import contextmanager\n\n\n" + new.replace(
        "    def session", "    @contextmanager\n    def session"
    )
    caller = "from app.db import Repo\n\nwith Repo.session():\n    pass\n"
    assert len(findings_for(_lose_manager(tmp_path, caller, old, new).check(), "WC202")) == 1


@pytest.mark.parametrize(
    "new",
    [
        # still a context manager
        "class session:\n    def __enter__(self):\n        return 1\n\n    def __exit__(self, *exc):\n        pass\n",
        "from app.tools import managed\n\n\n@managed\ndef session(name=None):\n    yield 1\n",
        "from app.tools import Lock\n\n\ndef session(name=None):\n    return Lock()\n",
        "from contextlib import contextmanager\n\n\ndef session(name=None):\n"
        "    @contextmanager\n    def inner():\n        yield 1\n\n    return inner()\n",
        "from contextlib import contextmanager\n\n\n" + _BARE + "\n\nsession = contextmanager(session)\n",
        "from contextlib import contextmanager\n\n\n"
        + _BARE
        + "\n\nfor _name in ('session',):\n    globals()[_name] = contextmanager(globals()[_name])\n",
    ],
)
def test_wc202_silent_when_the_name_may_still_be_a_context_manager(tmp_path, new):
    caller = "from app.db import session\n\nwith session() as s:\n    pass\n"
    assert not findings_for(_lose_manager(tmp_path, caller, new=new).check(), "WC202")


@pytest.mark.parametrize(
    "caller",
    [
        "from app.db import session\n\nfor s in session():\n    pass\nrows = list(session())\n",
        "from contextlib import contextmanager\n\nfrom app.db import session\n\nwith contextmanager(session)():\n    pass\n",
        "from contextlib import closing\n\nfrom app.db import session\n\nwith closing(session()):\n    pass\n",
        "from contextlib import contextmanager\n\nfrom app.db import session\n\n"
        "session = contextmanager(session)\nwith session():\n    pass\n",
        "from app.db import session\n\ndef f(session):\n    with session():\n        pass\n",
        # already broken before the change
        "from app.db import session\n\nasync def f():\n    async with session():\n        pass\n",
        "import pytest\n\nfrom app.db import session\n\ndef test_f():\n"
        "    with pytest.raises(TypeError):\n        with session():\n            pass\n",
    ],
)
def test_wc202_silent_for_uses_that_do_not_enter_the_lost_context_manager(tmp_path, caller):
    assert not findings_for(_lose_manager(tmp_path, caller).check(), "WC202")


@pytest.mark.parametrize(
    "old, new",
    [
        # a subclass may still give a context manager
        (
            "class Repo:\n    @contextmanager\n    def session(self):\n        yield 1\n\n"
            "    def use(self):\n        with self.session():\n            pass\n\n\n"
            "class Sub(Repo):\n    @contextmanager\n    def session(self):\n        yield 2\n",
            "    @contextmanager\n    def session(self):\n        yield 1\n",
        ),
        # wrapped again in the class body
        (
            "class Repo:\n    @contextmanager\n    def session(self):\n        yield 1\n\n"
            "    def use(self):\n        with self.session():\n            pass\n",
            None,
        ),
    ],
)
def test_wc202_silent_for_methods_that_may_still_be_context_managers(tmp_path, old, new):
    old = "from contextlib import contextmanager\n\n\n" + old
    if new:
        changed = old.replace(new, new.replace("    @contextmanager\n", ""), 1)
    else:
        changed = old.replace("    @contextmanager\n", "").replace(
            "        yield 1\n", "        yield 1\n\n    session = contextmanager(session)\n"
        )
    repo = Repo(tmp_path).write({"app/__init__.py": "", "app/db.py": old}).commit()
    repo.write({"app/db.py": changed})
    assert not findings_for(repo.check(), "WC202")


def test_wc202_silent_for_a_with_line_the_change_wrote(tmp_path):
    repo = _lose_manager(tmp_path, "X = 1\n")
    repo.write({"app/api.py": "from app.db import session\n\nwith session():\n    pass\n"})
    assert not findings_for(repo.check(), "WC202")


def test_wc202_lost_contextmanager_is_found_from_a_warm_cache(tmp_path):
    caller = "from app.db import session\n\nwith session():\n    pass\n"
    repo = _lose_manager(tmp_path, caller)
    for _ in range(2):  # the second run reads the parsed modules back from the cache
        assert len(findings_for(repo.check(use_cache=True), "WC202")) == 1


# WC203: deleted or renamed methods ----------------------------------------------------
def test_wc203_deleted_method_still_called_in_other_file(tmp_path):
    old = "class Repo:\n    def all_rows(self):\n        return [1]\n"
    new = "class Repo:\n    pass\n"
    caller = "from app.db import Repo\n\n\ndef run(repo: Repo):\n    return repo.all_rows()\n"
    repo = Repo(tmp_path).write({"app/__init__.py": "", "app/db.py": old, "app/api.py": caller}).commit()
    repo.write({"app/db.py": new})
    (f,) = findings_for(repo.check(), "WC203")
    assert f.path == "app/api.py" and f.symbol == "app.db.Repo.all_rows"
    assert "removes" in f.message


def test_wc203_renamed_method_still_called_names_new_method_in_hint(tmp_path):
    old = "class Repo:\n    def all_rows(self):\n        return [1, 2]\n"
    new = "class Repo:\n    def every_row(self):\n        return [1, 2]\n"
    caller = "from app.db import Repo\n\n\ndef run(repo: Repo):\n    return repo.all_rows()\n"
    repo = Repo(tmp_path).write({"app/__init__.py": "", "app/db.py": old, "app/api.py": caller}).commit()
    repo.write({"app/db.py": new})
    (f,) = findings_for(repo.check(), "WC203")
    assert f.path == "app/api.py" and f.symbol == "app.db.Repo.all_rows"
    assert "every_row" in f.message and "every_row" in f.hint


@pytest.mark.parametrize(
    ("old", "new", "caller"),
    [
        # base class still defines the method
        (
            "class Base:\n    def all_rows(self):\n        return [1]\n\n\n"
            "class Repo(Base):\n    def all_rows(self):\n        return [2]\n",
            "class Base:\n    def all_rows(self):\n        return [1]\n\n\nclass Repo(Base):\n    pass\n",
            "from app.db import Repo\n\n\ndef run(repo: Repo):\n    return repo.all_rows()\n",
        ),
        # subclass still defines the method
        (
            "class Repo:\n    def all_rows(self):\n        return [1]\n\n\n"
            "class Sub(Repo):\n    def all_rows(self):\n        return [2]\n",
            "class Repo:\n    pass\n\n\nclass Sub(Repo):\n    def all_rows(self):\n        return [2]\n",
            "from app.db import Repo\n\n\ndef run(repo: Repo):\n    return repo.all_rows()\n",
        ),
        # unknown receiver type
        (
            "class Repo:\n    def all_rows(self):\n        return [1]\n",
            "class Repo:\n    pass\n",
            "def run(repo):\n    return repo.all_rows()\n",
        ),
    ],
    ids=["base-has-method", "subclass-has-method", "unknown-type"],
)
def test_wc203_deleted_method_silent_when_inherited_or_unknown_type(tmp_path, old, new, caller):
    repo = Repo(tmp_path).write({"app/__init__.py": "", "app/db.py": old, "app/api.py": caller}).commit()
    repo.write({"app/db.py": new})
    assert not findings_for(repo.check(), "WC203")


# WC203: Sphinx autodoc references in .rst files -------------------------------------
def test_wc203_sphinx_rst_autofunction_full_name(tmp_path):
    store = "def load():\n    return 1\n\n\ndef keep():\n    return 2\n"
    docs = "API\n===\n\n.. autofunction:: app.store.load\n"
    repo = Repo(tmp_path).write({"app/__init__.py": "", "app/store.py": store, "docs/api.rst": docs}).commit()
    repo.write({"app/store.py": "def keep():\n    return 2\n"})
    (f,) = findings_for(repo.check(), "WC203")
    assert (f.path, f.line, f.severity.value, f.symbol) == ("docs/api.rst", 4, "warning", "app.store.load")
    assert f.message == "references `app.store.load`, which this change removes"
    assert f.hint


def test_wc203_sphinx_rst_currentmodule_short_name(tmp_path):
    store = "def load():\n    return 1\n\n\ndef keep():\n    return 2\n"
    docs = "API\n===\n\n.. currentmodule:: app.store\n\n.. autofunction:: load\n.. autofunction:: keep\n"
    repo = Repo(tmp_path).write({"app/__init__.py": "", "app/store.py": store, "docs/api.rst": docs}).commit()
    repo.write({"app/store.py": "def keep():\n    return 2\n"})
    (f,) = findings_for(repo.check(), "WC203")
    assert (f.path, f.line, f.severity.value, f.symbol) == ("docs/api.rst", 6, "warning", "app.store.load")
    assert "removes" in f.message


def test_wc203_sphinx_rst_autoclass_and_automethod(tmp_path):
    store = (
        "class Store:\n"
        "    def load(self):\n"
        "        return 1\n\n"
        "    def save(self):\n"
        "        return 2\n\n\n"
        "class Legacy:\n"
        "    pass\n"
    )
    docs = (
        ".. currentmodule:: app.store\n\n"
        ".. autoclass:: Legacy\n"
        ".. automethod:: Store.load\n"
        ".. automethod:: app.store.Store.save\n"
    )
    repo = Repo(tmp_path).write({"app/__init__.py": "", "app/store.py": store, "docs/api.rst": docs}).commit()
    repo.write({"app/store.py": "class Store:\n    def save(self):\n        return 2\n"})
    found = findings_for(repo.check(), "WC203")
    assert [(f.path, f.line, f.severity.value, f.symbol) for f in found] == [
        ("docs/api.rst", 3, "warning", "app.store.Legacy"),
        ("docs/api.rst", 4, "warning", "app.store.Store.load"),
    ]


def test_wc203_sphinx_rst_automodule_deleted(tmp_path):
    repo = (
        Repo(tmp_path)
        .write(
            {
                "app/__init__.py": "",
                "app/store.py": "def load():\n    return 1\n",
                "docs/api.rst": ".. automodule:: app.store\n   :members:\n",
            }
        )
        .commit()
    )
    repo.delete("app/store.py")
    (f,) = findings_for(repo.check(), "WC203")
    assert (f.path, f.line, f.severity.value, f.symbol) == ("docs/api.rst", 1, "warning", "app.store")
    assert "deletes" in f.message


def test_wc203_sphinx_rst_near_misses_stay_silent(tmp_path):
    files = {
        "app/__init__.py": "",
        "app/store.py": "def load():\n    return 1\n\n\ndef keep():\n    return 2\n",
        "app/other.py": "def load():\n    return 3\n",
        "docs/api.rst": (
            ".. currentmodule:: app.other\n\n"
            ".. autofunction:: load\n"
            ".. currentmodule:: app.store\n"
            ".. autofunction:: keep\n"
            ".. currentmodule:: None\n"
            ".. autofunction:: load\n"
            ".. currentmodule:: app.store\n"
            ".. module:: app.other\n"
            ".. autofunction:: load\n"
        ),
    }
    repo = Repo(tmp_path).write(files).commit()
    repo.write({"app/store.py": "def keep():\n    return 2\n"})
    assert not findings_for(repo.check(), "WC203")


@pytest.mark.parametrize(
    "call, problem",
    [
        ("len(items, 1)", "takes at most 1"),
        ("len()", "missing required argument"),
        ("isinstance(order)", "missing required argument"),
        ("getattr(obj)", "missing required argument"),
        ("getattr(obj, 'x', None, 1)", "takes at most 3"),
        ("sorted(items, None)", "takes at most 1"),
    ],
)
def test_wc201_bad_builtin_calls(repo, call, problem):
    repo.write(_append("app/api.py", f"def new():\n    return {call}\n"))
    (f,) = findings_for(repo.check(), "WC201")
    assert problem in f.message
    assert "Signature:" in f.hint


@pytest.mark.parametrize(
    "call",
    [
        "len(items)",
        "isinstance(order, dict)",
        "getattr(obj, 'x')",
        "getattr(obj, 'x', None)",
        "sorted(items, reverse=True)",
        "sorted(items, key=str)",
        "len(*args)",
        "sorted(items, **opts)",
    ],
)
def test_wc201_valid_builtin_calls(repo, call):
    repo.write(_append("app/api.py", f"def new(args, opts):\n    return {call}\n"))
    assert not findings_for(repo.check(), "WC201")


@pytest.mark.parametrize(
    "body",
    [
        "def len(a, b): return a\nlen(1, 2)",
        "def new(len): return len(1, 2)",
        "len = lambda a, b: a\nlen(1, 2)",
        "from external import len\nlen(1, 2)",
        "from external import *\nlen(1, 2)",
        "def new():\n    def len(a, b): return a\n    return len(1, 2)",
        "def new():\n    from math import hypot as len\n    return len(3, 4)",
    ],
)
def test_wc201_shadowed_builtin_calls(repo, body):
    repo.write(_append("app/api.py", body + "\n"))
    assert not findings_for(repo.check(), "WC201")


# WC201: a method that takes no `self`
def test_wc201_method_without_self(repo):
    repo.write({"app/cart.py": "class Cart:\n    def total():\n        return 1\n"})
    (f,) = findings_for(repo.check(), "WC201")
    assert "`Cart.total` takes no `self`" in f.message
    assert "@staticmethod" in f.hint


def test_wc201_reports_the_example_from_the_issue(repo):
    repo.write({"app/cart.py": "class Cart:\n    def total():\n        return 1\n\n\nCart().total()\n"})
    (f,) = findings_for(repo.check(), "WC201")
    assert "`Cart.total` takes no `self`" in f.message


def test_wc201_silent_when_the_class_is_used_as_a_namespace(repo):
    repo.write({"app/cart.py": "class Cart:\n    def total():\n        return 1\n\n\nCart.total()\n"})
    assert not findings_for(repo.check(), "WC201")


@pytest.mark.parametrize(
    "use",
    [
        "from app.cart import Cart\n\n\nCart.total()\n",
        "from app.cart import Cart as C\n\n\nC.total()\n",
        "from app import cart\n\n\ncart.Cart.total()\n",
        "import app.cart\n\n\napp.cart.Cart.total()\n",
    ],
)
def test_wc201_silent_when_another_module_uses_the_class_as_a_namespace(repo, use):
    repo.write({"app/cart.py": "class Cart:\n    def total():\n        return 1\n", "app/use.py": use})
    assert not findings_for(repo.check(), "WC201")


def test_wc201_silent_when_a_base_has_a_metaclass(repo):
    repo.write(
        {
            "app/cart.py": """
                class Meta(type):
                    pass


                class Base(metaclass=Meta):
                    pass


                class Cart(Base):
                    def total():
                        return 1
            """
        }
    )
    assert not findings_for(repo.check(), "WC201")


def test_wc201_silent_when_a_grandparent_has_a_metaclass(repo):
    repo.write(
        {
            "app/base.py": "class Base(metaclass=type):\n    pass\n",
            "app/cart.py": "from app.base import Base\n\n\nclass Cart(Base):\n    def total():\n        return 1\n",
        }
    )
    assert not findings_for(repo.check(), "WC201")


@pytest.mark.parametrize(
    "source",
    [
        "class Cart:\n    def total(self):\n        return 1\n",
        "class Cart:\n    @staticmethod\n    def total():\n        return 1\n",
        "class Cart:\n    @classmethod\n    def make(cls):\n        return cls()\n",
        "class Cart:\n    @property\n    def total(self):\n        return 1\n",
        "class Cart:\n    def total(*args):\n        return args\n",
        "class Cart:\n    def __len__():\n        return 0\n",
        "class Cart:\n    def total():\n        return 1\n\n    value = total()\n",
        "from unknown_pkg import Base\n\n\nclass Cart(Base):\n    def total():\n        return 1\n",
    ],
    ids=[
        "takes self",
        "staticmethod",
        "classmethod",
        "property",
        "only varargs",
        "dunder",
        "called in the class body",
        "unknown base",
    ],
)
def test_wc201_silent_when_the_method_may_be_fine(repo, source):
    repo.write({"app/cart.py": source})
    assert not findings_for(repo.check(), "WC201")


@pytest.mark.parametrize(
    ("option", "param", "passed"),
    [
        ('"--user-name"', "username", "user_name"),
        ('"-u", "--user-name"', "u", "user_name"),
        ('"--from", "--since"', "since", "from"),
        ('"--shout/--no-shout"', "no_shout", "shout"),
        ('"--name", "who"', "name", "who"),
        ('"-v"', "verbose", "v"),
    ],
)
def test_wc201_click_option_that_does_not_fit_the_function(repo, option, param, passed):
    code = f"import click\n\n\n@click.command()\n@click.option({option})\ndef go({param}):\n    return {param}\n"
    repo.write({"app/cli.py": code})
    (f,) = findings_for(repo.check(), "WC201")
    assert f"click passes `{passed}`" in f.message, f


def test_wc201_click_group_command_and_imported_names(repo):
    code = """
        from click import group, option


        @group()
        def cli():
            pass


        @cli.command()
        @option("--user-name")
        def go(username):
            return username
    """
    repo.write({"app/cli.py": dedent(code)})
    (f,) = findings_for(repo.check(), "WC201")
    assert "`user_name`" in f.message


@pytest.mark.parametrize(
    "decorated",
    [
        '@click.command()\n@click.option("--user-name")\ndef go(user_name):\n',
        '@click.command()\n@click.option("--user-name")\ndef go(**kwargs):\n',
        '@click.command()\n@click.option("--yes", expose_value=False)\ndef go():\n',
        '@click.command()\n@click.option("--user-name", cls=Custom)\ndef go(username):\n',
        '@click.command()\n@inject\n@click.option("--user-name")\ndef go(username):\n',
        '@click.command(cls=Custom)\n@click.option("--user-name")\ndef go(username):\n',
        '@click.option("--user-name")\ndef go(username):\n',
        '@other.command()\n@click.option("--user-name")\ndef go(username):\n',
    ],
)
def test_wc201_click_near_misses_stay_silent(repo, decorated):
    repo.write({"app/cli.py": f"import click\n\n\n{decorated}    return 1\n"})
    assert not findings_for(repo.check(), "WC201")


# WC201: Flask routes ------------------------------------------------------------------
FLASK = "from flask import Blueprint, Flask\n\napp = Flask(__name__)\nbp = Blueprint('b', __name__)\n\n\n"


@pytest.mark.parametrize(
    "route, problem",
    [
        ('@app.get("/users/<int:user_id>")\ndef show(uid):\n', "passes `user_id` to `show`"),
        ('@bp.route("/users/<user_id>")\ndef show(uid=None):\n', "passes `user_id` to `show`"),
        ('@app.route("/users")\ndef show(uid):\n', "`show` needs `uid`"),
        ('@app.route("/users")\n@app.route("/users/<uid>")\ndef show(uid):\n', "`show` needs `uid`"),
    ],
)
def test_wc201_flask_route_that_does_not_fit_the_function(repo, route, problem):
    repo.write({"app/web.py": f"{FLASK}{route}    return ''\n"})
    (f,) = findings_for(repo.check(), "WC201")
    assert problem in f.message and "app/web.py" in f.hint, f


def test_wc201_flask_parameter_renamed_under_an_old_route(repo):
    repo.write({"app/web.py": f"{FLASK}@app.get('/users/<user_id>')\ndef show(user_id): return user_id\n"}).commit()
    repo.write({"app/web.py": f"{FLASK}@app.get('/users/<user_id>')\ndef show(uid): return uid\n"})
    (f,) = findings_for(repo.check(), "WC201")
    assert "passes `user_id`" in f.message, f


@pytest.mark.parametrize(
    "route",
    [
        '@app.get("/users/<int:user_id>")\ndef show(user_id):\n',
        '@app.get("/users/<int:user_id>")\ndef show(**kwargs):\n',
        '@app.route("/users")\n@app.route("/users/<uid>")\ndef show(uid=None):\n',
        '@bp.get("/posts")\ndef show(user_id):\n',
        '@app.get("/users", defaults={"uid": 1})\ndef show(uid):\n',
        '@app.get("/users", subdomain="<uid>")\ndef show(uid):\n',
        '@app.get(PREFIX + "/users")\ndef show(uid):\n',
        '@app.get("/users/<user_id>")\n@load_user\ndef show(user):\n',
        "@app.before_request\ndef show(uid):\n",
    ],
)
def test_wc201_flask_near_misses_stay_silent(repo, route):
    repo.write({"app/web.py": f"{FLASK}{route}    return ''\n"})
    assert not findings_for(repo.check(), "WC201")


def test_wc201_flask_silent_without_flask_or_with_a_url_value_preprocessor(repo):
    route = '@app.get("/users/<user_id>")\ndef show(uid):\n    return uid\n'
    repo.write({"app/web.py": f"from other import app\n\n\n{route}"})
    assert not findings_for(repo.check(), "WC201")
    repo.write(
        {"app/web.py": FLASK + route, "app/hooks.py": "from app.web import app\n\napp.url_value_preprocessor(print)\n"}
    )
    assert not findings_for(repo.check(), "WC201")


@pytest.mark.parametrize(
    "app",
    [
        "from flask_openapi3 import OpenAPI\napp = OpenAPI(__name__)",
        "class App(Flask):\n    pass\napp = App(__name__)",
    ],
)
def test_wc201_flask_routes_of_another_app_class_stay_silent(repo, app):
    repo.write(
        {"app/web.py": f"from flask import Flask\n{app}\n\n@app.get('/u/<int:uid>')\ndef user(path):\n    return 'x'\n"}
    )
    assert not findings_for(repo.check(), "WC201")


# WC201: wrong key in a TypedDict ----------------------------------------------------
TYPED_DICT_MODELS = """
    from typing import TypedDict

    from external import ExternalBase


    class BaseMovie(TypedDict):
        title: str


    class Movie(BaseMovie):
        year: int


    class ExternalMovie(BaseMovie, ExternalBase):
        rating: int
"""


def test_wc201_typed_dict_wrong_key_in_literal_and_subscript(tmp_path):
    code = """
        from typing import TypedDict


        class Movie(TypedDict):
            title: str


        movie: Movie = {"titel": "Up"}
        movie["titel"]
    """
    repo = Repo(tmp_path).write({"app/__init__.py": "", "app/movies.py": code})
    found = findings_for(repo.check(), "WC201")
    assert [(f.line, f.message) for f in found] == [
        (8, "`Movie` has no key `titel`"),
        (9, "`Movie` has no key `titel`"),
    ]
    assert all("`title`" in f.hint for f in found)


def test_wc201_typed_dict_subclass_reports_missing_key(tmp_path):
    repo = Repo(tmp_path).write({"app/__init__.py": "", "app/models.py": TYPED_DICT_MODELS}).commit()
    repo.write(
        {
            "app/use.py": """
                from app.models import Movie

                m: Movie = {"titel": "Up", "year": 2009}
                m["titel"]
            """
        }
    )
    found = findings_for(repo.check(), "WC201")
    assert [(f.line, f.message) for f in found] == [
        (3, "`Movie` has no key `titel`"),
        (4, "`Movie` has no key `titel`"),
    ]
    assert all("Did you mean `title`?" in f.hint for f in found)


def test_wc201_typed_dict_unpack_still_checks_other_keys_and_typing_alias(tmp_path):
    code = """
        import typing


        class Movie(typing.TypedDict):
            title: str


        def f(extra):
            m: Movie = {
                **extra,
                "titel": "Up",
            }
            return m
    """
    repo = Repo(tmp_path).write({"app/__init__.py": "", "app/movies.py": code})
    (f,) = findings_for(repo.check(), "WC201")
    assert (f.line, f.message) == (11, "`Movie` has no key `titel`")


@pytest.mark.parametrize(
    "body",
    [
        'm: Movie = {"title": "Up", "year": 2009}\n',
        'm: Movie = {"title": "Up", "year": 2009}\nm["title"]\nm["year"]\n',
        'def f(m: Movie):\n    return m.get("x")\n',
        "def f(m: Movie, key: str):\n    return m[key]\n",
        'def f(key: str):\n    m: Movie = {key: "Up"}\n    return m\n',
        'def f(extra):\n    m: Movie = {"title": "Up", **extra}\n    return m\n',
        'def f():\n    m: Movie = {"title": "Up"}\n    return m\n\ndef g():\n    return m["titel"]\n',
        'class C:\n    m: Movie = {"title": "Up"}\n\n    def method(self):\n        return m["titel"]\n',
        'def f(other):\n    m: Movie = {"title": "Up"}\n    m = other\n    return m["titel"]\n',
        'def f(m: ExternalMovie):\n    return m["unknown"]\n',
        'm: ExternalMovie = {"unknown": 1}\n',
        'def f(movie: Movie):\n    class C:\n        other = 1\n    return movie["title"]\n',
    ],
    ids=[
        "valid-literal",
        "valid-subscript-and-inherited-key",
        "dict-get",
        "dynamic-subscript-key",
        "dynamic-literal-key",
        "dict-unpack",
        "scope-does-not-leak-to-sibling-func",
        "class-scope-does-not-leak-to-method",
        "reassigned-variable-subscript",
        "external-base-subscript",
        "external-base-literal",
        "valid-param-subscript",
    ],
)
def test_wc201_typed_dict_near_misses_stay_silent(tmp_path, body):
    repo = Repo(tmp_path).write({"app/__init__.py": "", "app/models.py": TYPED_DICT_MODELS}).commit()
    repo.write({"app/use.py": f"from app.models import ExternalMovie, Movie\n\n{body}"})
    assert not findings_for(repo.check(), "WC201")


@pytest.mark.parametrize(
    "body",
    [
        'def f(m: Movie):\n    if "x" in m:\n        return m["x"]\n',
        'def f(m: Movie):\n    if "x" not in m:\n        return None\n    return m["x"]\n',
        'def f(m: Movie):\n    if "x" in m.keys():\n        return m["x"]\n',
        'def f(m: Movie):\n    if "x" not in m.keys():\n        return None\n    return m["x"]\n',
        'def f(m: Movie):\n    if m.get("x"):\n        return m["x"]\n',
        'def f(m: Movie):\n    m.update({"x": 1})\n    return m["x"]\n',
        'def f(m: Movie):\n    return m["x"] if "x" in m else None\n',
        'def f(m: Movie):\n    try:\n        return m["x"]\n    except KeyError:\n        return None\n',
        'import contextlib\n\ndef f(m: Movie):\n    with contextlib.suppress(KeyError):\n        return m["x"]\n',
        'import pytest\n\ndef f(m: Movie):\n    with pytest.raises(KeyError):\n        return m["x"]\n',
        'def f(m: Movie):\n    return m["x"]  # type: ignore[typeddict-item]\n',
        'def f(m: Movie, data):\n    match data:\n        case {"a": m}:\n            return m["x"]\n',
        'm: Movie = {"title": "Up", "year": 2009}\n\ndef reset():\n    global m\n    m = {}\n\nm["x"]\n',
    ],
    ids=[
        "in-check",
        "not-in-early-return",
        "in-keys-check",
        "not-in-keys-early-return",
        "get-check",
        "update-dict",
        "ternary-in-check",
        "try-except-keyerror",
        "contextlib-suppress-keyerror",
        "pytest-raises-keyerror",
        "type-ignore-typeddict-item",
        "match-case-rebind",
        "global-rebind",
    ],
)
def test_wc201_typed_dict_review_silencing_rules(tmp_path, body):
    repo = Repo(tmp_path).write({"app/__init__.py": "", "app/models.py": TYPED_DICT_MODELS}).commit()
    repo.write({"app/use.py": f"from app.models import Movie\n\n{body}"})
    assert not findings_for(repo.check(), "WC201")


@pytest.mark.parametrize(
    "definition",
    [
        "from typing import TypedDict\n\nclass Movie(TypedDict, extra_items=int):\n    title: str\n",
        "from typing import TypedDict\n\nclass Movie(TypedDict, closed=False):\n    title: str\n",
        "import sys\nfrom typing import TypedDict\n\nclass Movie(TypedDict):\n    title: str\n    if sys.version_info > (3, 12):\n        extra: str\n",
        "import sys\nfrom typing import TypedDict\n\nif sys.version_info > (3, 12):\n    class Movie(TypedDict):\n        title: str\nelse:\n    class Movie(TypedDict):\n        title: str\n        extra: str\n",
        "class TypedDict:\n    pass\n\nclass Movie(TypedDict):\n    title: str\n",
    ],
    ids=[
        "extra-items-keyword",
        "closed-false-keyword",
        "conditional-field-in-body",
        "duplicate-if-else-class",
        "local-class-named-typeddict",
    ],
)
def test_wc201_typed_dict_open_or_ambiguous_classes_stay_silent(tmp_path, definition):
    repo = Repo(tmp_path).write(
        {"app/__init__.py": "", "app/movies.py": f'{definition}\nm: Movie = {{"x": 1}}\nm["x"]\n'}
    )
    assert not findings_for(repo.check(), "WC201")


def test_wc201_typed_dict_unrelated_in_check_and_docstring_pass_still_report(tmp_path):
    code = '''
        from typing import TypedDict


        class Movie(TypedDict):
            """A movie record."""

            title: str
            pass


        def f(m: Movie, other: dict):
            if "title" in m and "x" in other:
                return m["titel"], m["x"]
    '''
    repo = Repo(tmp_path).write({"app/__init__.py": "", "app/movies.py": code})
    found = findings_for(repo.check(), "WC201")
    assert [(f.line, f.message) for f in found] == [
        (13, "`Movie` has no key `titel`"),
        (13, "`Movie` has no key `x`"),
    ]


@pytest.mark.parametrize(
    "guard",
    [
        'm.get("title")',
        'm.update({"title": "Up"})',
    ],
    ids=["get-other-key", "update-other-key"],
)
def test_wc201_typed_dict_unrelated_get_or_update_still_reports(tmp_path, guard):
    code = f"""
        from typing import TypedDict


        class Movie(TypedDict):
            title: str


        def f(m: Movie):
            {guard}
            return m["titel"]
    """
    repo = Repo(tmp_path).write({"app/__init__.py": "", "app/movies.py": code})
    (f,) = findings_for(repo.check(), "WC201")
    assert (f.line, f.message) == (10, "`Movie` has no key `titel`")


# WC201: a new call of an `async` function without `await` --------------------------------
ASYNC_LOAD = "async def load(): ...\n"


def _unawaited(tmp_path, models, body, head="import asyncio\nfrom models import load\n", name="main.py"):
    r = Repo(tmp_path / "unawaited")
    r.write({"models.py": models, name: head})
    r.commit("base")
    r.write({name: head + body + "\n"})
    return [f for f in findings_for(r.check(), "WC201") if "does not await it" in f.message]


@pytest.mark.parametrize(
    "body",
    [
        "async def f(): load()",
        "async def f(): return len(load())",
        "async def f(): return load()[0]",
        "async def f(): return load().name",
        "async def f():\n    for x in load():\n        pass",
        "async def f(): x = load(); return x[0]",
        "def f(): load()",
        "load()",
    ],
)
def test_wc201_call_of_an_async_function_without_await(tmp_path, body):
    (f,) = _unawaited(tmp_path, ASYNC_LOAD, body)
    assert "`load` is async (models.py:1)" in f.message and "await load(...)" in f.hint


@pytest.mark.parametrize(
    "body",
    [
        "async def f(): await load()",
        "async def f(): return load()",
        "async def f(): asyncio.create_task(load())",
        "async def f(): await asyncio.gather(load(), load())",
        "async def f(): x = load(); await x",
        "async def f(): return [await c for c in [load()]]",
        "asyncio.run(load())",
        "def f(): load().close()",
        "def f(load): load()",
    ],
)
def test_wc201_coroutine_that_may_still_be_awaited(tmp_path, body):
    assert not _unawaited(tmp_path, ASYNC_LOAD, body)


@pytest.mark.parametrize(
    "models",
    [
        "def load(): ...\n",
        "async def load():\n    yield 1\n",
        "from contextlib import asynccontextmanager as acm\n@acm\nasync def load():\n    yield 1\n",
        "from x import sync\n@sync\nasync def load(): ...\n",
        "from x import sync\nasync def load(): ...\nload = sync(load)\n",
        "try:\n    def load(): return 1\nexcept ImportError:\n    async def load(): return 1\n",
    ],
)
def test_wc201_call_that_may_not_give_a_coroutine(tmp_path, models):
    assert not _unawaited(tmp_path, models, "def f():\n    with load():\n        pass\n    load()")


@pytest.mark.parametrize(
    "models, body, count",
    [
        ("", "def f(cart: Cart): cart.total()", 1),
        ("    async def run(self): self.total()\n", "", 0),
        ("    total = sync(total)\n", "def f(cart: Cart): cart.total()", 0),
        ("", "class Plain(Cart):\n    def total(self): return 1\ndef f(cart: Cart): cart.total()", 0),
        ("", "def f(cart: Cart):\n    cart.total = int\n    cart.total()", 0),
    ],
)
def test_wc201_async_method_without_await(tmp_path, models, body, count):
    source = "class Cart:\n    async def total(self): return 1\n" + models
    assert len(_unawaited(tmp_path, source, body, "from models import Cart\n")) == count


def test_wc201_async_method_without_await_in_its_own_class(tmp_path):
    r = Repo(tmp_path / "own")
    r.write({"models.py": "class Cart:\n    async def total(self): return 1\n"})
    r.commit("base")
    r.write(
        {
            "models.py": "class Cart:\n    async def total(self): return 1\n    async def run(self):\n        self.total()\n"
        }
    )
    (f,) = findings_for(r.check(), "WC201")
    assert f.line == 4 and "`Cart.total` is async" in f.message


def test_wc201_patched_async_function_in_a_test(tmp_path):
    body = "def test_load(monkeypatch):\n    monkeypatch.setattr(models, 'load', lambda: 1)\n    models.load()"
    assert not _unawaited(tmp_path, ASYNC_LOAD, body, "import models\n", "test_main.py")


def test_wc201_unawaited_call_reports_only_new_calls(tmp_path):
    r = Repo(tmp_path / "old")
    r.write({"models.py": ASYNC_LOAD, "main.py": "from models import load\ndef f(): load()\n"})
    r.commit("base")
    r.write({"main.py": "from models import load\ndef f(): load()\ndef g(): pass\n"})
    assert not findings_for(r.check(), "WC201")


_LOADER = """
def load():
    return [1]


class Store:
    def rows(self):
        return [1]
"""
_GENERATOR = """
def load():
    yield 1


class Store:
    def rows(self):
        yield from [1]
"""
_IMPORTS = "from app.load import Store, load\n"


def _generator_findings(tmp_path, caller, before=_LOADER, after=_GENERATOR):
    repo = Repo(tmp_path).write({"app/__init__.py": "", "app/load.py": before, "app/use.py": caller}).commit()
    repo.write({"app/load.py": after})
    return findings_for(repo.check(), "WC202")


@pytest.mark.parametrize(
    ("caller", "label", "use"),
    [
        (_IMPORTS + "len(load())\n", "load", "len()"),
        (_IMPORTS + "load()[0]\n", "load", "[...]"),
        ("from app.load import load as fetch\nfetch()[1:]\n", "load", "[...]"),
        ("from app import load\nlen(load.load())\n", "load", "len()"),
        (_IMPORTS + "def f():\n    store = Store()\n    return len(store.rows())\n", "Store.rows", "len()"),
        (_IMPORTS + "def f(store: Store):\n    return store.rows()[0]\n", "Store.rows", "[...]"),
    ],
)
def test_wc202_function_that_becomes_a_generator(tmp_path, caller, label, use):
    (f,) = _generator_findings(tmp_path, caller)
    assert f.path == "app/use.py"
    assert f.message.startswith(f"`{label}` now has a `yield` (app/load.py:")
    assert f"so `{use}` on its result raises TypeError" in f.message
    assert "`list(...)`" in f.hint


@pytest.mark.parametrize(
    "caller",
    [
        "for row in load():\n    print(row)\n",
        "len(list(load()))\n",
        "list(load())[0]\n",
        "rows = load()\n",
        "def len(x):\n    return 0\n\n\nlen(load())\n",
        "import pytest\nwith pytest.raises(TypeError):\n    len(load())\n",
        "def f(store):\n    return len(store.rows())\n",
        "class Fixed(Store):\n    def rows(self):\n        return [1]\n\n\n"
        "def f(store: Store):\n    return len(store.rows())\n",
        "from app import load as module\nmodule.load = lambda: [1]\nlen(load())\n",
    ],
)
def test_wc202_generator_result_used_in_a_way_that_may_work_is_silent(tmp_path, caller):
    assert not _generator_findings(tmp_path, _IMPORTS + caller)


@pytest.mark.parametrize(
    ("before", "after"),
    [
        (_LOADER, _LOADER.replace("return [1]\n\n", "def inner():\n        yield 1\n\n    return list(inner())\n\n")),
        (_GENERATOR, _GENERATOR.replace("yield 1", "yield 2")),
        (_LOADER, "from app.deco import collect\n\n\n@collect\ndef load():\n    yield 1\n"),
        ("def load():\n    raise NotImplementedError\n", "def load():\n    yield 1\n"),
        ("def load():\n    print()\n", "def load():\n    yield 1\n"),
        (_LOADER, "def load():\n    yield 1\n\n\nload = list_of(load)\n"),
    ],
    ids=["nested-yield", "was-a-generator", "decorated", "was-a-stub", "returned-none", "wrapped"],
)
def test_wc202_unclear_or_unchanged_generator_is_silent(tmp_path, before, after):
    assert not _generator_findings(tmp_path, "from app.load import load\nlen(load())\n", before, after)


def _for_loop_findings(tmp_path, caller: str, defs: str | None = None) -> list:
    if defs is None:
        defs = (
            "async def rows():\n    yield 1\n\n\n"
            "def load():\n    return [1]\n\n\n"
            "def pair():\n    return (1, 2)\n\n\n"
            "def mapping():\n    return {'a': 1}\n\n\n"
            "def text():\n    return 'abc'\n"
        )
    r = Repo(tmp_path / "for-loops")
    r.write({"app/__init__.py": "", "app/data.py": defs, "app/use.py": ""})
    r.commit("base")
    r.write({"app/use.py": caller})
    return findings_for(r.check(), "WC201")


@pytest.mark.parametrize(
    ("caller", "expected"),
    [
        ("from app.data import rows\nasync def f():\n    for r in rows():\n        print(r)\n", "async for"),
        ("from app.data import rows\nasync def f():\n    return [r for r in rows()]\n", "async for"),
        ("from app.data import load\nasync def f():\n    async for x in load():\n        print(x)\n", "use `for`"),
        ("from app.data import pair\nasync def f():\n    return [x async for x in pair()]\n", "use `for`"),
        (
            "from app.data import mapping\nasync def f():\n    async for k in mapping():\n        print(k)\n",
            "use `for`",
        ),
        ("from app.data import text\nasync def f():\n    async for ch in text():\n        print(ch)\n", "use `for`"),
    ],
)
def test_wc201_for_and_async_for_mismatch(tmp_path, caller, expected):
    (f,) = _for_loop_findings(tmp_path, caller)
    assert f.path == "app/use.py"
    assert expected in f.message
    assert "app/data.py:" in f.hint


@pytest.mark.parametrize(
    ("defs", "caller"),
    [
        (None, "from app.data import rows\nasync def f():\n    async for r in rows():\n        print(r)\n"),
        (None, "from app.data import load\nasync def f():\n    for x in load():\n        print(x)\n"),
        (None, "from app.data import rows\nasync def f():\n    return [r async for r in rows()]\n"),
        (
            "def wrap(fn):\n    return fn\n\n\n@wrap\nasync def rows():\n    yield 1\n",
            "from app.data import rows\nfor r in rows():\n    print(r)\n",
        ),
        (
            "def wrap(fn):\n    return fn\n\n\n@wrap\ndef load():\n    return [1]\n",
            "from app.data import load\nasync def f():\n    async for x in load():\n        print(x)\n",
        ),
        (
            "def load(src):\n    return src\n",
            "from app.data import load\nasync def f(src):\n    async for x in load(src):\n        print(x)\n",
        ),
        (
            "async def rows():\n    yield 1\n",
            "from app.data import rows\ndef f(rows):\n    for r in rows():\n        print(r)\n",
        ),
        (
            "async def rows():\n    yield 1\n",
            "from app.data import rows\ntry:\n    for r in rows():\n        pass\nexcept TypeError:\n    pass\n",
        ),
    ],
    ids=[
        "correct-async-for",
        "correct-for",
        "correct-async-comp",
        "decorated-async-gen",
        "decorated-sync-fn",
        "unknown-return",
        "shadowed-param",
        "caught-type-error",
    ],
)
def test_wc201_for_and_async_for_near_misses_stay_silent(tmp_path, defs, caller):
    assert not _for_loop_findings(tmp_path, caller, defs)


_OLD_LOAD = "def load():\n    rows = read()\n    return rows\n"
_NEW_LOAD = "def load():\n    rows = read()\n"


def _lost_return_findings(tmp_path, caller, old=_OLD_LOAD, new=_NEW_LOAD, path="app/report.py"):
    head = "from app.store import load\n\n\n"
    repo = Repo(tmp_path).write({"app/__init__.py": "", "app/store.py": old, path: head + caller}).commit()
    repo.write({"app/store.py": new})
    return [f for f in findings_for(repo.check(), "WC202") if "no longer returns" in f.message]


@pytest.mark.parametrize(
    "caller",
    [
        "total = len(load())\n",
        "first = load()[0]\n",
        "name = load().name\n",
        "for row in load():\n    print(row)\n",
        "def report():\n    rows = load()\n    rows.sort()\n",
    ],
)
def test_wc202_result_used_after_the_return_is_gone(tmp_path, caller):
    [found] = _lost_return_findings(tmp_path, caller)
    assert found.path == "app/report.py" and "app/store.py" in found.message


@pytest.mark.parametrize(
    "caller",
    [
        "load()\n",
        "rows = load()\n",
        "print(load())\n",
        "def report():\n    return load()\n",
        "def report():\n    rows = load()\n    if rows:\n        rows.sort()\n",
        "try:\n    load().sort()\nexcept AttributeError:\n    pass\n",
    ],
)
def test_wc202_result_that_is_not_used_in_a_failing_way(tmp_path, caller):
    assert not _lost_return_findings(tmp_path, caller)


@pytest.mark.parametrize(
    ("old", "new"),
    [
        (_OLD_LOAD, "def load():\n    rows = read()\n    if rows:\n        return rows\n"),
        ("def load():\n    if ready():\n        return read()\n", _NEW_LOAD),
        (_OLD_LOAD, "def load():\n    raise RuntimeError\n"),
        (_OLD_LOAD, "def load():\n    sys.exit(1)\n"),
        (_OLD_LOAD, "def load():\n    yield 1\n"),
        (_OLD_LOAD, "async def load():\n    await read()\n"),
        (_OLD_LOAD, "@wrap\ndef load():\n    read()\n"),
        (_OLD_LOAD, "def load():\n    ...\n"),
    ],
)
def test_wc202_function_that_may_still_give_something(tmp_path, old, new):
    assert not _lost_return_findings(tmp_path, "total = len(load())\n", old, new)


def test_wc202_lost_return_in_a_test_file(tmp_path):
    assert not _lost_return_findings(tmp_path, "total = len(load())\n", path="tests/test_report.py")


@pytest.mark.parametrize(
    "old",
    [
        "def load():\n    for row in read():\n        print(row)\n    return 1\n",
        "def load():\n    if ready():\n        return 1\n    else:\n        raise RuntimeError\n",
        "def load():\n    try:\n        return read()\n    except OSError:\n        return []\n",
    ],
)
def test_wc202_lost_return_with_branches_in_the_old_function(tmp_path, old):
    assert len(_lost_return_findings(tmp_path, "total = len(load())\n", old)) == 1


_CART = """
class Cart:
    def total(self):
        return 1

    def other(self):
        return 2

    @staticmethod
    def count():
        return 0

    @classmethod
    def size(cls):
        return 0

    @property
    def price(self):
        return 3
"""


def _uncalled_findings(tmp_path, body, cart=_CART, extra=None):
    repo = Repo(tmp_path).write({"cart.py": cart, **(extra or {})}).commit()
    repo.write({"use.py": "from cart import Cart\n\n\ndef use(cart: Cart):\n" + indent(body, "    ")})
    return findings_for(repo.check(), "WC201")


@pytest.mark.parametrize(
    ("body", "effect"),
    [
        ("if cart.total:\n    pass", "always true"),
        ("if cart:\n    pass\nelif cart.count:\n    pass", "always true"),
        ("while cart.size:\n    pass", "always true"),
        ("return cart.total > 3", "raises TypeError"),
        ("return -1.5 <= cart.total", "raises TypeError"),
        ("return 0 < cart.total < 10", "raises TypeError"),
        ('return cart.total == "ten"', "always False"),
    ],
)
def test_wc201_method_used_without_calling_it(tmp_path, body, effect):
    (f,) = _uncalled_findings(tmp_path, body)
    assert "is a method that is not called" in f.message and effect in f.message
    assert "Call it" in f.hint and "cart.py:" in f.hint


def test_wc201_method_of_self_used_without_calling_it(tmp_path):
    cart = _CART + "\n    def check(self):\n        if self.total:\n            pass\n"
    repo = Repo(tmp_path).commit()
    repo.write({"cart.py": cart})
    (f,) = findings_for(repo.check(), "WC201")
    assert f.symbol == "cart.Cart.total"


def test_wc201_method_passed_stored_or_called_is_silent(tmp_path):
    body = """
    if cart.total() > 3 or cart.price > 3:
        pass
    if cart.price:
        pass
    if cart.total is not None:
        pass
    if not callable(cart.total):
        pass
    sorted([cart], key=cart.total)
    saved = cart.total
    same = cart.total == cart.other
    different = cart.total != 3
    missing = cart.total == None
    return cart.total
    """
    assert not _uncalled_findings(tmp_path, dedent(body).lstrip())


@pytest.mark.parametrize(
    "addition",
    [
        "class Sub(Cart):\n    total = 5",
        "class Sub(Cart):\n    @property\n    def total(self):\n        return 5",
        "class Sub(Cart):\n    def __init__(self):\n        self.total = 5",
        "def fill(cart):\n    cart.total = 5",
    ],
    ids=["subclass-attribute", "subclass-property", "subclass-instance-attribute", "assigned-from-outside"],
)
def test_wc201_method_that_may_be_something_else_is_silent(tmp_path, addition):
    assert not _uncalled_findings(tmp_path, "if cart.total:\n    pass", cart=f"{_CART}\n\n{addition}\n")


@pytest.mark.parametrize(
    "cart",
    [
        "class Cart:\n    @cached\n    def total(self):\n        return 1",
        "class Cart:\n    def __getattr__(self, name):\n        return 1\n\n    def total(self):\n        return 1",
        "from vendor import Base\n\nclass Cart(Base):\n    def total(self):\n        return 1",
        "class Base:\n    def __init__(self):\n        self.total = 5\n\n"
        "class Cart(Base):\n    def total(self):\n        return 1",
        "from typing import Protocol\n\nclass Cart(Protocol):\n    def total(self): ...",
    ],
    ids=["decorator", "dynamic-class", "unknown-base", "attribute-of-a-base", "protocol"],
)
def test_wc201_method_of_an_uncertain_class_is_silent(tmp_path, cart):
    assert not _uncalled_findings(tmp_path, "if cart.total:\n    pass", cart=cart + "\n")


@pytest.mark.parametrize(
    "body",
    [
        'if hasattr(cart, "total") and cart.total:\n    pass\nif cart.total:\n    pass',
        "with pytest.raises(TypeError):\n    cart.total > 3",
    ],
    ids=["probed", "expected-error"],
)
def test_wc201_uncalled_method_on_purpose_is_silent(tmp_path, body):
    assert not _uncalled_findings(tmp_path, body)


@pytest.mark.parametrize("target", ['"cart.Cart.total"', 'Cart, "total"'])
def test_wc201_uncalled_method_that_a_test_patches_is_silent(tmp_path, target):
    test = (
        "from cart import Cart\n\n\ndef test_total(monkeypatch):\n"
        f"    monkeypatch.setattr({target}, 5)\n    cart = Cart()\n    assert cart.total == 5\n"
    )
    repo = Repo(tmp_path).write({"cart.py": _CART}).commit()
    repo.write({"tests/test_cart.py": test})
    assert not findings_for(repo.check(), "WC201")


@pytest.mark.parametrize(
    ("before", "after", "use"),
    [
        ("def LIMIT():\n    return 5\n", "LIMIT = 5\n", "x = callable(LIMIT) and LIMIT()\n"),
        (
            "def LIMIT():\n    return 5\n",
            "LIMIT = 5\n",
            "def f():\n    if not callable(LIMIT):\n        return 1\n    return LIMIT()\n",
        ),
        ("def LIMIT():\n    return 5\n", "LIMIT = 5\n", "with suppress(TypeError):\n    LIMIT()\n"),
        ("def LIMIT():\n    return 5\n", "LIMIT = 5\n", "try:\n    LIMIT()\nexcept:\n    pass\n"),
        ("LIMIT = 5\n", "def LIMIT():\n    return 5\n", "x = LIMIT + 1 if isinstance(LIMIT, int) else LIMIT()\n"),
        ("LIMIT = 5\n", "def LIMIT():\n    return 5\n", "with suppress(TypeError):\n    LIMIT + 1\n"),
        ("LIMIT = 5\n", "def LIMIT():\n    return 5\n", "for LIMIT in range(3):\n    print(LIMIT + 1)\n"),
        ("LIMIT = 5\n", "def LIMIT():\n    return 5\n", "class A:\n    LIMIT = 3\n    X = LIMIT + 1\n"),
        ("LIMIT = 5\n", "def LIMIT():\n    return 5\n", "x = LIMIT in [1]\n"),
        ("LIMIT = 5\n", "def LIMIT():\n    return 5\n", "TEXT = 'limit: %s'\nx = TEXT % LIMIT\n"),
    ],
)
def test_wc202_function_value_swap_silent_when_the_use_may_be_right(tmp_path, before, after, use):
    repo = Repo(tmp_path).write({"app/c.py": before, "app/u.py": f"from app.c import LIMIT\n\n{use}"}).commit()
    repo.write({"app/c.py": after})
    assert not findings_for(repo.check(), "WC202")


def _swap_findings(tmp_path, before: str, after: str, caller: str) -> list:
    r = Repo(tmp_path / "swap")
    r.write({"app/__init__.py": "", "app/limits.py": before, "app/use.py": caller})
    r.commit("base")
    r.write({"app/limits.py": after})
    return findings_for(r.check(), "WC202")


@pytest.mark.parametrize(
    ("before", "after", "caller", "expected"),
    [
        (
            "def LIMIT():\n    return 5\n",
            "LIMIT = 5\n",
            "from app.limits import LIMIT\nprint(LIMIT())\n",
            "plain value",
        ),
        (
            "def LIMIT():\n    return 5\n",
            "LIMIT = 5\n",
            "from app import limits\nprint(limits.LIMIT())\n",
            "plain value",
        ),
        (
            "def LIMIT():\n    return 5\n",
            "LIMIT = 5\n",
            "from app.limits import LIMIT as lim\nprint(lim())\n",
            "plain value",
        ),
        ("LIMIT = 5\n", "def LIMIT():\n    return 5\n", "from app.limits import LIMIT\nx = LIMIT + 1\n", "function"),
        ("LIMIT = 5\n", "def LIMIT():\n    return 5\n", "from app.limits import LIMIT\nok = LIMIT < 10\n", "function"),
        ("LIMIT = 5\n", "def LIMIT():\n    return 5\n", "from app import limits\nx = limits.LIMIT + 1\n", "function"),
        (
            "LIMIT = 5\n",
            "def LIMIT():\n    return 5\n",
            "from app.limits import LIMIT as lim\nx = lim + 1\n",
            "function",
        ),
        (
            "ITEMS = [1, 2]\n",
            "def ITEMS():\n    return [1, 2]\n",
            "from app.limits import ITEMS\nx = ITEMS[0]\n",
            "function",
        ),
    ],
)
def test_wc202_function_value_swaps(tmp_path, before, after, caller, expected):
    (f,) = _swap_findings(tmp_path, before, after, caller)
    assert f.path == "app/use.py"
    assert expected in f.message
    assert "app/limits.py:" in f.message


@pytest.mark.parametrize(
    ("before", "after", "caller"),
    [
        ("def LIMIT():\n    return 5\n", "LIMIT = lambda: 5\n", "from app.limits import LIMIT\nprint(LIMIT())\n"),
        (
            "def LIMIT():\n    return 5\n",
            "def other(): return 5\nLIMIT = other\n",
            "from app.limits import LIMIT\nprint(LIMIT())\n",
        ),
        ("def LIMIT():\n    return 5\n", "LIMIT = make()\n", "from app.limits import LIMIT\nprint(LIMIT())\n"),
        ("LIMIT = 5\n", "def LIMIT():\n    return 5\n", "from app.limits import LIMIT\ndef f(): return LIMIT\n"),
        ("LIMIT = 5\n", "def LIMIT():\n    return 5\n", "from app.limits import LIMIT\nhandler = LIMIT\n"),
        ("LIMIT = 5\n", "def LIMIT():\n    return 5\n", "from app.limits import LIMIT\nprint(LIMIT)\n"),
        (
            "LIMIT = 5\n",
            "def LIMIT():\n    return 5\n",
            "from app.limits import LIMIT\ndef f(LIMIT): return LIMIT + 1\n",
        ),
        (
            "LIMIT = 5\n",
            "def LIMIT():\n    return 5\n",
            "from app.limits import LIMIT\ntry:\n    x = LIMIT + 1\nexcept TypeError:\n    x = 0\n",
        ),
        (
            "def LIMIT():\n    return 5\n",
            "LIMIT = 5\n",
            "from app.limits import LIMIT\nx = LIMIT() if callable(LIMIT) else LIMIT\n",
        ),
        (
            "def LIMIT():\n    return 5\n",
            "LIMIT = 5\n",
            "from app.limits import LIMIT\ntry:\n    x = LIMIT()\nexcept TypeError:\n    x = LIMIT\n",
        ),
        (
            "LIMIT = 5\n",
            "def LIMIT():\n    return 5\n",
            "from app.limits import LIMIT\ntry:\n    x = LIMIT + 1\nexcept (TypeError, ValueError):\n    x = 1\n",
        ),
        (
            "LIMIT = 5\n",
            "def LIMIT():\n    return 5\n",
            "import pytest\nfrom app.limits import LIMIT\nwith pytest.raises(TypeError):\n    LIMIT + 1\n",
        ),
        (
            "LIMIT = 5\n",
            "def LIMIT():\n    return 5\n",
            "from app.limits import LIMIT\nx = [LIMIT + 1 for LIMIT in range(3)]\n",
        ),
        (
            "LIMIT = 5\n",
            "def LIMIT():\n    return 5\n",
            "from app.limits import LIMIT\ns = 'limit: %s' % LIMIT\n",
        ),
        (
            "LIMIT = 5\n",
            "if True:\n    def LIMIT():\n        return 5\nelse:\n    LIMIT = 5\n",
            "from app.limits import LIMIT\nx = LIMIT + 1\n",
        ),
        (
            "def LIMIT():\n    return 5\n",
            "if True:\n    def LIMIT():\n        return 5\nelse:\n    LIMIT = 5\n",
            "from app.limits import LIMIT\nx = LIMIT()\n",
        ),
    ],
    ids=[
        "replaced-with-lambda",
        "replaced-with-alias",
        "replaced-with-factory-call",
        "returned-as-reference",
        "stored-as-reference",
        "passed-as-argument",
        "shadowed-param",
        "caught-type-error",
        "callable-guard",
        "call-caught-type-error",
        "tuple-except-type-error",
        "pytest-raises-type-error",
        "comprehension-shadowing",
        "percent-format-string",
        "conditional-branch-value-to-func",
        "conditional-branch-func-to-value",
    ],
)
def test_wc202_function_value_swap_near_misses_stay_silent(tmp_path, before, after, caller):
    assert not _swap_findings(tmp_path, before, after, caller)


def test_wc203_deleted_template_still_rendered_by_bare_name(tmp_path):
    repo = (
        Repo(tmp_path)
        .write(
            {
                "app/__init__.py": "",
                "app/templates/cart.html": "<p>cart</p>\n",
                "app/views.py": 'def cart():\n    return render_template("cart.html")\n',
            }
        )
        .commit()
    )
    repo.delete("app/templates/cart.html")
    (f,) = findings_for(repo.check(), "WC203")
    assert f.severity.value == "warning"
    assert (f.path, f.line) == ("app/views.py", 2)
    assert "cart.html" in f.message
    assert "app/templates/cart.html" in f.hint


@pytest.mark.parametrize(
    ("files", "views"),
    [
        (
            {"admin/templates/cart.html": "<p>admin cart</p>\n"},
            'def cart():\n    return render_template("cart.html")\n',
        ),
        (
            {"admin/templates/cart.html": "<p>admin cart</p>\n"},
            'def cart():\n    return render(request, template_name="cart.html")\n',
        ),
    ],
    ids=["another templates folder has the file", "template_name keyword, file still in another folder"],
)
def test_wc203_deleted_template_silent_when_another_templates_folder_has_it(tmp_path, files, views):
    repo = (
        Repo(tmp_path)
        .write({"app/__init__.py": "", "app/templates/cart.html": "<p>cart</p>\n", "app/views.py": views, **files})
        .commit()
    )
    repo.delete("app/templates/cart.html")
    assert not findings_for(repo.check(), "WC203")


def test_wc203_deleted_file_outside_templates_with_bare_string_is_silent(tmp_path):
    repo = (
        Repo(tmp_path)
        .write(
            {
                "app/__init__.py": "",
                "docs/cart.html": "<p>cart</p>\n",
                "app/views.py": 'def cart():\n    return render_template("cart.html")\n',
            }
        )
        .commit()
    )
    repo.delete("docs/cart.html")
    assert not findings_for(repo.check(), "WC203")


def test_wc203_deleted_template_named_only_in_a_test_is_silent(tmp_path):
    repo = (
        Repo(tmp_path)
        .write(
            {
                "app/__init__.py": "",
                "app/templates/cart.html": "<p>cart</p>\n",
                "tests/test_views.py": 'def test_cart(client):\n    assert render_template("cart.html")\n',
            }
        )
        .commit()
    )
    repo.delete("app/templates/cart.html")
    assert not findings_for(repo.check(), "WC203")


def test_wc203_deleted_template_in_a_comment_or_log_message_is_silent(tmp_path):
    views = (
        "def cart():\n"
        '    # old code: return render_template("cart.html")\n'
        '    log.info("serving cart.html")\n'
        "    return None\n"
    )
    repo = (
        Repo(tmp_path)
        .write({"app/__init__.py": "", "app/templates/cart.html": "<p>cart</p>\n", "app/views.py": views})
        .commit()
    )
    repo.delete("app/templates/cart.html")
    assert not findings_for(repo.check(), "WC203")


def test_wc203_deleted_template_passed_to_a_bare_render_function_is_silent(tmp_path):
    repo = (
        Repo(tmp_path)
        .write(
            {
                "app/__init__.py": "",
                "app/templates/cart.html": "<p>cart</p>\n",
                "app/views.py": 'def cart():\n    return render("cart.html")\n',
            }
        )
        .commit()
    )
    repo.delete("app/templates/cart.html")
    assert not findings_for(repo.check(), "WC203")


def test_wc203_deleted_template_passed_to_a_django_style_render_is_reported(tmp_path):
    repo = (
        Repo(tmp_path)
        .write(
            {
                "app/__init__.py": "",
                "app/templates/cart.html": "<p>cart</p>\n",
                "app/views.py": 'def cart(request):\n    return render(request, "cart.html")\n',
            }
        )
        .commit()
    )
    repo.delete("app/templates/cart.html")
    (f,) = findings_for(repo.check(), "WC203")
    assert f.severity.value == "warning"
    assert (f.path, f.line) == ("app/views.py", 2)
    assert "cart.html" in f.message


@pytest.mark.parametrize(
    ("files", "views"),
    [
        ({"app/emails/cart.html": "hi\n"}, 'def cart(env):\n    return env.get_template("cart.html")\n'),
        (
            {},
            "def cart():\n    try:\n"
            '        return render_template("cart.html")\n'
            "    except TemplateNotFound:\n        return ''\n",
        ),
    ],
    ids=["a loader for a folder with another name", "a missing template is handled"],
)
def test_wc203_deleted_template_that_is_not_needed_is_silent(tmp_path, files, views):
    repo = (
        Repo(tmp_path)
        .write({"app/__init__.py": "", "app/templates/cart.html": "<p>cart</p>\n", "app/views.py": views, **files})
        .commit()
    )
    repo.delete("app/templates/cart.html")
    assert not findings_for(repo.check(), "WC203")


# WC203: mock.patch / monkeypatch.setattr targets --------------------------------------
PATCH_STORE = "def load():\n    return 1\n\n\ndef save(value):\n    return value\n"
PATCH_STORE_WITHOUT_SAVE = "def load():\n    return 1\n"


@pytest.mark.parametrize(
    "test_source",
    [
        "from unittest import mock\n\n\ndef test_a():\n    with mock.patch('app.store.save'):\n        pass\n",
        "import unittest.mock\n\n\ndef test_a():\n    with unittest.mock.patch('app.store.save'):\n        pass\n",
        "from unittest.mock import patch\n\n\n@patch('app.store.save')\ndef test_a(mock_save):\n    pass\n",
        "def test_a(monkeypatch):\n    monkeypatch.setattr('app.store.save', lambda v: v)\n",
    ],
    ids=["mock-patch", "unittest-mock-patch", "direct-patch", "monkeypatch-setattr"],
)
def test_wc203_patch_of_deleted_function(tmp_path, test_source):
    repo = (
        Repo(tmp_path)
        .write({"app/__init__.py": "", "app/store.py": PATCH_STORE, "tests/test_store.py": test_source})
        .commit()
    )
    repo.write({"app/store.py": PATCH_STORE_WITHOUT_SAVE})
    (f,) = findings_for(repo.check(), "WC203")
    assert f.path == "tests/test_store.py" and f.symbol == "app.store.save"
    assert f.message == "uses `app.store.save`, which this change removes"
    assert f.severity.value == "error"


def test_wc203_patch_of_renamed_function(tmp_path):
    test_source = "from unittest import mock\n\n\ndef test_a():\n    with mock.patch('app.store.save'):\n        pass\n"
    repo = (
        Repo(tmp_path)
        .write({"app/__init__.py": "", "app/store.py": PATCH_STORE, "tests/test_store.py": test_source})
        .commit()
    )
    repo.write({"app/store.py": PATCH_STORE.replace("def save(", "def persist(")})
    (f,) = findings_for(repo.check(), "WC203")
    assert f.path == "tests/test_store.py" and f.symbol == "app.store.save"
    assert "renamed to `persist`" in f.message and "`persist`" in f.hint


def test_wc203_patch_of_deleted_module(tmp_path):
    test_source = "from unittest import mock\n\n\ndef test_a():\n    with mock.patch('app.store.save'):\n        pass\n"
    repo = (
        Repo(tmp_path)
        .write({"app/__init__.py": "", "app/store.py": PATCH_STORE, "tests/test_store.py": test_source})
        .commit()
    )
    repo.delete("app/store.py")
    (f,) = findings_for(repo.check(), "WC203")
    assert f.path == "tests/test_store.py" and f.symbol == "app.store"
    assert "deletes" in f.message


def test_wc203_patch_of_renamed_module(tmp_path):
    test_source = "from unittest import mock\n\n\ndef test_a():\n    with mock.patch('app.store.save'):\n        pass\n"
    repo = (
        Repo(tmp_path)
        .write({"app/__init__.py": "", "app/store.py": PATCH_STORE, "tests/test_store.py": test_source})
        .commit()
    )
    repo.git("mv", "app/store.py", "app/storage.py")
    (f,) = findings_for(repo.check(), "WC203")
    assert f.path == "tests/test_store.py" and f.symbol == "app.store"
    assert "renames to `app.storage`" in f.message and "`app.storage`" in f.hint


@pytest.mark.parametrize(
    "test_source",
    [
        "from unittest import mock\n\n\ndef test_a():\n    with mock.patch('app.store.save', create=True):\n        pass\n",
        "def test_a(monkeypatch):\n    monkeypatch.setattr('app.store.save', lambda v: v, raising=False)\n",
        "from unittest import mock\n\n\ndef test_a():\n    with mock.patch('json.loads'):\n        pass\n",
        "from unittest import mock\n\n\ndef test_a():\n    with mock.patch('requests.get'):\n        pass\n",
        "from unittest import mock\n\n\ndef test_a():\n    with mock.patch('app.store.load'):\n        pass\n",
    ],
    ids=["create-true", "raising-false", "stdlib", "third-party", "not-deleted"],
)
def test_wc203_patch_near_misses_stay_silent(tmp_path, test_source):
    repo = (
        Repo(tmp_path)
        .write({"app/__init__.py": "", "app/store.py": PATCH_STORE, "tests/test_store.py": test_source})
        .commit()
    )
    repo.write({"app/store.py": PATCH_STORE_WITHOUT_SAVE})
    assert not findings_for(repo.check(), "WC203")
