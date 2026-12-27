"""Tests for the TypeScript and JavaScript parser slice.

Step 2 of ``docs/TYPESCRIPT.md``: the parser fills the model behind an
optional extra and no rule reads it yet. Each area has a positive case and a
near miss that must stay unknown, in line with the rule that wirecheck stays
silent on correct code.
"""

import tomllib
from pathlib import Path
from textwrap import dedent

import pytest

from wirecheck import tsparse
from wirecheck.config import Config
from wirecheck.index import build_index
from wirecheck.tsparse import language_for, parse_ts_module, parser_available

requires_extra = pytest.mark.skipif(not parser_available(), reason="typescript extra not installed")


def parse(src: str, path: str = "src/app.ts", known=("src/app.ts", "src/util.ts", "src/other.ts")):
    mod = parse_ts_module(dedent(src), path, known_files=known)
    assert mod is not None
    return mod


def test_language_for_supported_suffixes_only():
    assert language_for("src/app.ts") == "typescript"
    assert language_for("src/app.d.ts") == "typescript"
    assert language_for("src/app.tsx") == "typescript"
    assert language_for("src/app.mjs") == "javascript"
    assert language_for("src/app.py") is None
    assert language_for("src/app.json") is None


def test_missing_extra_stays_silent(monkeypatch):
    monkeypatch.setattr(tsparse, "_GRAMMARS", None)
    assert not parser_available()
    assert parse_ts_module("export const x = 1;", "src/app.ts") is None


def test_explain_says_typescript_files_were_skipped(monkeypatch, capsys):
    from wirecheck.cli import main

    monkeypatch.setattr(tsparse, "_GRAMMARS", None)
    assert main(["explain", "WC101"]) == 0
    assert "TypeScript and JavaScript files were skipped" in capsys.readouterr().out


def test_core_install_stays_without_dependencies():
    pyproject = tomllib.loads((Path(__file__).parents[1] / "pyproject.toml").read_text(encoding="utf-8"))
    assert pyproject["project"]["dependencies"] == []
    extra = pyproject["project"]["optional-dependencies"]["typescript"]
    assert any(item.startswith("tree-sitter") for item in extra)


def test_index_does_not_read_typescript_files_yet(tmp_path):
    (tmp_path / "app.ts").write_text("import { missing } from './nowhere';\n", encoding="utf-8")
    (tmp_path / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
    index = build_index(tmp_path, Config(root=tmp_path), use_cache=False)
    assert "app.ts" not in index.by_path
    assert set(index.by_path) == {"app.py"}


@requires_extra
def test_imports_default_named_namespace_and_side_effect():
    mod = parse(
        """
        import main, { fetchUser, type User, save as store } from "./util";
        import * as ns from "./other";
        import "./util";
        import react from "react";
        """
    )
    by_alias = {imp.alias: imp for imp in mod.imports}
    assert by_alias["main"].name == "default"
    assert by_alias["main"].module == "src/util.ts"
    assert by_alias["fetchUser"].name == "fetchUser"
    assert by_alias["User"].type_checking
    assert not by_alias["fetchUser"].type_checking
    assert by_alias["store"].name == "save"
    assert by_alias["ns"].name is None
    assert by_alias["ns"].module == "src/other.ts"
    assert by_alias[""].name is None
    assert by_alias["react"].module == "react"  # bare specifier stays raw, never missing


@requires_extra
def test_import_type_marks_every_binding():
    mod = parse('import type { User } from "./util";')
    assert mod.imports[0].type_checking


@requires_extra
def test_exports_local_default_and_renamed():
    mod = parse(
        """
        export const LIMIT = 3;
        export function fetchUser(id: string) { return id; }
        const helper = () => 1;
        export { helper as assist };
        export default fetchUser;
        """
    )
    assert mod.exports["LIMIT"] == ("src/app.ts", "LIMIT")
    assert mod.exports["fetchUser"] == ("src/app.ts", "fetchUser")
    assert mod.exports["assist"] == ("src/app.ts", "helper")
    assert mod.exports["default"] == ("src/app.ts", "fetchUser")
    assert mod.symbols["LIMIT"].kind == "constant"
    assert mod.symbols["helper"].kind == "function"


@requires_extra
def test_reexports_and_star_and_namespace():
    mod = parse(
        """
        export { fetchUser as load, type User } from "./util";
        export * as util from "./util";
        export * from "./other";
        """,
        path="src/index.ts",
        known=("src/index.ts", "src/util.ts", "src/other.ts"),
    )
    assert mod.is_package
    assert mod.exports["load"] == ("src/util.ts", "fetchUser")
    assert mod.exports["User"] == ("src/util.ts", "User")
    assert mod.exports["util"] == ("src/util.ts", "*")
    assert mod.has_star_reexport
    assert mod.imports == []  # reexports are their own fact, not local bindings


@requires_extra
def test_declarations_and_param_specs():
    mod = parse(
        """
        export interface User { id: string; greet(name: string): string; }
        export type Id = string;
        export enum Role { Admin, Member }
        export function greet(name: string, punct?: string, ...rest: number[]) { return name; }
        export const arrow = (a: number, b = 2) => a + b;
        const local = 1;
        """
    )
    assert mod.language == "typescript"
    assert mod.name == "src/app.ts"
    assert mod.symbols["User"].kind == "interface"
    assert mod.symbols["Id"].kind == "type"
    assert mod.symbols["Role"].kind == "enum"
    assert mod.classes["User"].class_attrs == {"id"}
    assert mod.classes["User"].methods["greet"].positional == ["name"]
    greet = mod.symbols["greet"].params
    assert greet.positional == ["name", "punct"]
    assert greet.n_required == 1
    assert greet.vararg
    arrow = mod.symbols["arrow"].params
    assert arrow.positional == ["a", "b"] and arrow.n_required == 1
    assert "local" in mod.top_bound


@requires_extra
def test_class_members_bases_and_parameter_properties():
    mod = parse(
        """
        export class Service extends Base {
          static count = 0;
          constructor(private readonly dep: Dep, public name: string) {}
          async fetch(id: string) { return id; }
          get label() { return this.name; }
          static make() { return new Service(); }
        }
        """
    )
    info = mod.classes["Service"]
    assert info.bases == ["Base"]
    assert info.class_attrs == {"count"}
    assert info.instance_attrs == {"dep", "name"}
    assert info.fields == ["dep", "name"]
    assert info.methods["fetch"].positional == ["id"]
    assert info.method_kinds["label"] == "property"
    assert info.method_kinds["make"] == "static"
    assert mod.symbols["Service.fetch"].kind == "method"


@requires_extra
def test_unknown_forms_stay_unknown():
    mod = parse(
        """
        const lazy = () => import("./util");
        const legacy = require("./util");
        declare module "external" { export const x: number; }
        """
    )
    assert mod.dynamic_imports
    assert mod.imports == []
    assert mod.export_unknown
    assert "x" not in mod.symbols


@requires_extra
def test_commonjs_exports_object_and_variable():
    known = parse("const a = 1; module.exports = { a, b: 2 };", path="src/app.js", known=("src/app.js",))
    assert known.language == "javascript"
    assert known.exports["a"] == ("src/app.js", "a")
    assert known.exports["b"] == ("src/app.js", "b")
    unknown = parse("module.exports = build();", path="src/app.js", known=("src/app.js",))
    assert unknown.export_unknown
    assert unknown.exports == {}


@requires_extra
def test_overloads_and_destructured_params_are_unknown():
    mod = parse(
        """
        export function pick(a: string): string;
        export function pick(a: number): number;
        export function pick(a: unknown) { return a; }
        export function draw({ x, y }: Point) { return x; }
        """
    )
    assert mod.symbols["pick"].params is None
    assert mod.symbols["draw"].params is None


@requires_extra
def test_tsx_and_test_paths_and_broken_code():
    mod = parse("export const App = () => <main>{1}</main>;", path="src/App.test.tsx", known=("src/App.test.tsx",))
    assert mod.is_test
    assert mod.symbols["App"].kind == "function"
    broken = parse("export function f( {", path="src/broken.ts", known=("src/broken.ts",))
    assert broken.parse_error
