"""Part B: project index, class table, name and callee resolution, cache."""

import json
from textwrap import dedent

import pytest

from wirecheck import __version__
from wirecheck import index as index_mod
from wirecheck.config import Config
from wirecheck.index import build_index, module_name_for
from wirecheck.model import Module


def make(tmp_path, files: dict[str, str], use_cache: bool = False):
    for rel, text in files.items():
        p = tmp_path / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(dedent(text).lstrip("\n"))
    return build_index(tmp_path, Config(root=tmp_path), use_cache=use_cache)


FILES = {
    "src/shop/__init__.py": "from shop.models import Order\n",
    "src/shop/models.py": """
        import enum
        import json
        from dataclasses import dataclass


        class Base:
            def save(self):
                return 1


        class Order(Base):
            def __init__(self, oid, *, note=None):
                self.oid = oid

            def total(self):
                return 0


        class Status(enum.Enum):
            OPEN = 1


        @dataclass
        class Line:
            sku: str
            qty: int = 1


        class Encoder(json.JSONEncoder):
            pass


        class Empty:
            pass


        def helper(x):
            return x
    """,
    "src/shop/views.py": """
        from shop import Order
        from shop.models import helper as h
        import shop.models as m
    """,
}


@pytest.fixture
def idx(tmp_path):
    return make(tmp_path, FILES)


def test_module_names_and_source_roots(idx):
    assert idx.source_roots[0] == "src"
    assert {"shop", "shop.models", "shop.views"} <= set(idx.modules)
    assert module_name_for("src/shop/a-b.py", ["src", "."]) == ""  # not importable


def test_pyw_is_a_script_and_does_not_shadow_a_module(tmp_path):
    idx = make(tmp_path, {"app/gui.py": "x = 1\n", "app/gui.pyw": "x = 2\n"})
    script = idx.module_at("app/gui.pyw")
    assert script is not None and not script.importable
    assert idx.resolve("app.gui").path == "app/gui.py"


def test_resolution_through_reexports_and_aliases(idx):
    views = idx.modules["shop.views"]
    assert idx.resolve_dotted(views, "Order").fq == "shop.models.Order"
    assert idx.resolve_dotted(views, "h").kind == "function"
    assert idx.resolve_dotted(views, "m.helper").fq == "shop.models.helper"
    assert idx.resolve_dotted(views, "m.Order.total").kind == "method"
    assert idx.resolve_dotted(views, "nothing") is None
    assert idx.resolve_dotted(views, "m.json") is None  # external


def test_member_lookup_is_three_valued(idx):
    assert idx.class_has_member("shop.models.Order", "save") is True  # inherited
    assert idx.class_has_member("shop.models.Order", "oid") is True
    assert idx.class_has_member("shop.models.Order", "missing") is False
    assert idx.class_has_member("shop.models.Encoder", "missing") is None  # external base
    assert idx.class_has_member("shop.models.Status", "value") is True
    assert idx.class_has_member("shop.models.Status", "missing") is False
    assert idx.lookup_member_owner("shop.models.Order", "save") == "shop.models.Base"


def test_constructor_specs(idx):
    spec, mode = idx.constructor_spec("shop.models.Order")
    assert mode == "init" and spec.positional == ["self", "oid"] and spec.kwonly == ["note"]
    spec, mode = idx.constructor_spec("shop.models.Line")
    assert mode == "fields" and spec.positional == ["sku", "qty"]
    assert idx.constructor_spec("shop.models.Empty")[1] == "none"
    assert idx.constructor_spec("shop.models.Encoder") is None
    assert idx.constructor_spec("shop.models.Status") is None


def test_subclasses_and_resolve_type(idx):
    assert "shop.models.Order" in idx.descendants("shop.models.Base")
    models = idx.modules["shop.models"]
    assert idx.resolve_type(models, "@class:Order") == "shop.models.Order"
    assert idx.resolve_type(idx.modules["shop.views"], "m.Line") == "shop.models.Line"
    assert idx.resolve_type(models, "json.JSONEncoder") is None


def test_cache_round_trip_preserves_every_fact(tmp_path):
    first = make(tmp_path, FILES, use_cache=True)
    first.save_cache()
    second = build_index(tmp_path, Config(root=tmp_path), use_cache=True)
    assert second.stats["parsed"] == 0
    for name, mod in first.modules.items():
        assert second.modules[name] == mod


def test_cache_round_trip_preserves_none_result_uses(tmp_path):
    source = "def save(): print(5)\nsaved = save()\nsaved.id\n"
    first = make(tmp_path, {"m.py": source}, use_cache=True)
    first.save_cache()
    second = build_index(tmp_path, Config(root=tmp_path), use_cache=True)
    (call,) = [nc.call for nc in second.modules["m"].name_calls if nc.callee == "save"]
    assert second.stats["parsed"] == 0
    assert call.none_result_uses == [("attribute", 3)]


def test_cache_round_trip_preserves_sequence_use(tmp_path):
    source = "def load(): return [1]\nlen(load())\n"
    first = make(tmp_path, {"m.py": source}, use_cache=True)
    first.save_cache()
    second = build_index(tmp_path, Config(root=tmp_path), use_cache=True)
    (call,) = [nc.call for nc in second.modules["m"].name_calls if nc.callee == "load"]
    assert second.stats["parsed"] == 0
    assert call.sequence_use == "len()"


def test_cache_keeps_modules_not_serialized_copies(tmp_path):
    first = make(tmp_path, FILES, use_cache=True)
    assert first._parse_used
    assert all(isinstance(mod, Module) for mod in first._parse_used.values())
    first.save_cache()
    second = build_index(tmp_path, Config(root=tmp_path), use_cache=True)
    assert second.stats["parsed"] == 0
    # Every loaded entry was consumed into a module; no serialized copy remains.
    assert second._parse_cache == {}
    assert all(isinstance(mod, Module) for mod in second._parse_used.values())
    for name, mod in first.modules.items():
        assert second.modules[name] == mod


def test_save_cache_streams_one_module_at_a_time(tmp_path, monkeypatch):
    first = make(tmp_path, FILES, use_cache=True)
    real_dumps = json.dumps
    seen = []

    def guard(obj, *args, **kwargs):
        seen.append(obj)
        assert not (isinstance(obj, dict) and "files" in obj), "whole cache serialized at once"
        return real_dumps(obj, *args, **kwargs)

    monkeypatch.setattr(index_mod.json, "dumps", guard)
    first.save_cache()
    monkeypatch.setattr(index_mod.json, "dumps", real_dumps)
    # One dump per module plus its key, never one dump for the whole cache.
    assert sum(isinstance(obj, dict) for obj in seen) == len(first._parse_used)
    second = build_index(tmp_path, Config(root=tmp_path), use_cache=True)
    assert second.stats["parsed"] == 0
    for name, mod in first.modules.items():
        assert second.modules[name] == mod


def test_parse_cached_returns_an_independent_copy(tmp_path):
    first = make(tmp_path, {"a.py": "X = 1\n"}, use_cache=True)
    first.save_cache()
    base = first.parse_cached("X = 1\n", "a.py", "a", False)
    base.importable = False
    base.symbols.clear()
    assert first.modules["a"].importable
    assert "X" in first.modules["a"].symbols
    again = first.parse_cached("X = 1\n", "a.py", "a", False)
    assert again.importable and "X" in again.symbols


def test_parse_cached_copy_after_a_miss_does_not_reach_the_cache(tmp_path):
    first = make(tmp_path, {"a.py": "Y = 2\n"}, use_cache=True)
    base = first.parse_cached("X = 1\n", "a.py", "a", False)  # never indexed, so not in the cache
    base.importable = False
    base.symbols.clear()
    first.save_cache()
    (tmp_path / "a.py").write_bytes(b"X = 1\n")
    second = build_index(tmp_path, Config(root=tmp_path), use_cache=True)
    assert second.stats["cache_hits"] == 1
    assert second.modules["a"].importable and "X" in second.modules["a"].symbols


def test_corrupt_cache_entry_is_reparsed_and_rewritten(tmp_path):
    (tmp_path / "a.py").write_text("X = 1\n")
    key = index_mod._cache_key("X = 1\n", "a.py", "a", False)
    cache = index_mod._cache_path(tmp_path)
    cache.parent.mkdir(parents=True)
    cache.write_text(
        json.dumps({"schema": index_mod._CACHE_SCHEMA, "version": __version__, "files": {key: {"bogus": 1}}})
    )
    first = build_index(tmp_path, Config(root=tmp_path), use_cache=True)
    assert first.stats["parsed"] == 1 and "X" in first.modules["a"].symbols
    first.save_cache()
    second = build_index(tmp_path, Config(root=tmp_path), use_cache=True)
    assert second.stats["parsed"] == 0 and second.modules["a"] == first.modules["a"]


def test_parallel_pool_failure_falls_back_to_serial(tmp_path, monkeypatch):
    files = {f"pkg/m{i}.py": f"VALUE_{i} = {i}\n" for i in range(12)}
    files["pkg/__init__.py"] = ""
    serial = make(tmp_path, files)

    def boom(*args, **kwargs):
        raise RuntimeError("no pool")

    monkeypatch.setattr(index_mod, "_PARALLEL_THRESHOLD", 2)
    monkeypatch.setattr(index_mod.concurrent.futures, "ProcessPoolExecutor", boom)
    fallback = build_index(tmp_path, Config(root=tmp_path), use_cache=False)
    assert serial.modules == fallback.modules


def test_parallel_parse_matches_serial(tmp_path, monkeypatch):
    files = {f"pkg/m{i}.py": f"class C{i}:\n    def f(self, a, b=1):\n        return self.g(a)\n" for i in range(12)}
    files["pkg/__init__.py"] = ""
    serial = make(tmp_path, files)
    monkeypatch.setattr(index_mod, "_PARALLEL_THRESHOLD", 2)
    parallel = build_index(tmp_path, Config(root=tmp_path), use_cache=False)
    assert serial.modules == parallel.modules


def test_overrides_replace_and_drop_files(tmp_path):
    idx = make(tmp_path, {"a.py": "X = 1\n", "b.py": "Y = 2\n"})
    assert "a" in idx.modules
    other = build_index(tmp_path, Config(root=tmp_path), overrides={"a.py": "Z = 3\n", "b.py": None}, use_cache=False)
    assert "Z" in other.modules["a"].symbols and "b" not in other.modules


def test_monorepo_manifest_roots_and_scripts(tmp_path):
    idx = make(
        tmp_path,
        {
            "packages/alpha/pyproject.toml": '[project]\nname = "alpha"\n',
            "packages/alpha/src/alpha/__init__.py": "",
            "packages/beta/setup.py": "",
            "packages/beta/beta/__init__.py": "from alpha import x\n",
            "tests/data/setup.py": "",
            "tests/data/fixture/__init__.py": "",
            "scripts/build-docs.py": "class K:\n    pass\n",
        },
    )
    assert idx.source_roots == ["packages/alpha/src", "packages/beta", "."]
    assert {"alpha", "beta"} <= set(idx.modules) and "fixture" not in idx.modules
    assert set(idx.manifests) == {"packages/alpha", "packages/beta", "tests/data"}
    script = idx.module_at("scripts/build-docs.py")
    assert script is not None and not script.importable and script.name == "<scripts/build-docs.py>"
    assert script not in idx.modules.values() and idx.resolve(script.name) is script
    assert idx.class_info("<scripts/build-docs.py>.K") is not None


def test_bare_imported_package_parent_becomes_a_root(tmp_path):
    idx = make(
        tmp_path,
        {
            "app/__init__.py": "import gamma\n",
            "libs/gamma/__init__.py": "",
            "tools/kit/__init__.py": "",
            "app/use.py": "from tools.kit import x\nimport kit\n",
        },
    )
    assert idx.source_roots == ["libs", "."] and "gamma" in idx.modules and "tools.kit" in idx.modules


def test_int_and_str_enums_have_builtin_members():
    has = index_mod.ProjectIndex._builtin_has
    assert has("enum.IntEnum", "bit_length") and has("IntFlag", "bit_length") and has("StrEnum", "upper")
    assert not has("Enum", "upper") and has("Enum", "value")


def test_cache_deferred_fields_are_positional_rows(tmp_path):
    files = {"a.py": "def f(x):\n    return x\n\n\nVALUE = f(1)\n"}
    first = make(tmp_path, files, use_cache=True)
    first.save_cache()
    raw = json.loads(index_mod._cache_path(tmp_path).read_text(encoding="utf-8"))
    for entry in raw["files"].values():
        for field_name in ("attr_refs", "name_loads", "name_calls", "member_accesses", "member_stores"):
            assert all(isinstance(row, list) for row in entry[field_name])
    second = build_index(tmp_path, Config(root=tmp_path), use_cache=True)
    assert second.stats["parsed"] == 0
    for name, mod in first.modules.items():
        assert second.modules[name] == mod
    # Reading a deferred list after a warm load gives the same records, and
    # saving again without touching the rest keeps every fact.
    assert [call.callee for call in second.modules["a"].name_calls] == ["f"]
    second._cache_dirty = True
    second.save_cache()
    third = build_index(tmp_path, Config(root=tmp_path), use_cache=True)
    assert third.stats["parsed"] == 0
    for name, mod in first.modules.items():
        assert third.modules[name] == mod


def test_is_ignored_detects_gitignored_paths_across_multiple_candidates(tmp_path):
    from helpers_repo import Repo

    repo = Repo(tmp_path).write({".gitignore": "pkg/generated.py\n*_pb2.py\n", "pkg/__init__.py": ""}).commit()
    idx = build_index(repo.root, repo.config(), use_cache=False)

    assert idx.is_ignored([]) is False
    # Multiple candidates (as passed by _candidate_paths): must not fail due to Windows CRLF translation.
    assert idx.is_ignored(["pkg/generated.py", "pkg/generated/__init__.py", "pkg/generated.pyi", "pkg/generated.pyx"])
    assert idx.is_ignored(["pkg/other.py", "pkg/schema_pb2.py"])
    assert idx.is_ignored(["pkg/other.py", "pkg/another.py"]) is False


def test_is_ignored_avoids_newline_delimited_stdin(tmp_path, monkeypatch):
    from helpers_repo import Repo

    repo = Repo(tmp_path).write({".gitignore": "pkg/ignored.py\n", "pkg/__init__.py": ""}).commit()
    idx = build_index(repo.root, repo.config(), use_cache=False)
    captured: list[tuple[list[str], str]] = []
    real_run = index_mod.subprocess.run

    def spy_run(cmd, *args, **kwargs):
        captured.append((list(cmd), kwargs.get("input", "")))
        return real_run(cmd, *args, **kwargs)

    monkeypatch.setattr(index_mod.subprocess, "run", spy_run)
    assert idx.is_ignored(["pkg/ignored.py", "pkg/other.py"]) is True
    assert len(captured) == 1
    cmd, stdin_data = captured[0]
    assert "-z" in cmd
    assert "\n" not in stdin_data
    assert stdin_data == "pkg/ignored.py\0pkg/other.py"


def test_path_refs_cache_parity_and_schema_invalidation(tmp_path):
    files = {"a.py": 'def load():\n    return open("data/rates.json").read()\n'}
    first = make(tmp_path, files, use_cache=True)
    first.save_cache()
    raw = json.loads(index_mod._cache_path(tmp_path).read_text(encoding="utf-8"))
    assert raw["schema"] == index_mod._CACHE_SCHEMA
    for entry in raw["files"].values():
        assert entry["path_refs"] == [["data/rates.json", 2]]

    second = build_index(tmp_path, Config(root=tmp_path), use_cache=True)
    assert second.stats["parsed"] == 0
    assert second.modules["a"].path_refs == first.modules["a"].path_refs

    # An older cache schema must be invalidated and re-parsed.
    raw["schema"] = index_mod._CACHE_SCHEMA - 1
    index_mod._cache_path(tmp_path).write_text(json.dumps(raw), encoding="utf-8")
    third = build_index(tmp_path, Config(root=tmp_path), use_cache=True)
    assert third.stats["parsed"] == 1
    assert third.modules["a"].path_refs == first.modules["a"].path_refs


def test_old_cache_schema_is_ignored(tmp_path):
    (tmp_path / "a.py").write_text("VALUE = 42\n")

    cache = index_mod._cache_path(tmp_path)
    cache.parent.mkdir(parents=True, exist_ok=True)
    cache.write_text(
        json.dumps(
            {
                "schema": 55,
                "version": __version__,
                "files": {},
            }
        )
    )

    result = build_index(
        tmp_path,
        Config(root=tmp_path),
        use_cache=True,
    )

    assert result.stats["parsed"] == 1
    assert result.stats["cache_hits"] == 0
    assert result.modules["a"].symbols["VALUE"]
