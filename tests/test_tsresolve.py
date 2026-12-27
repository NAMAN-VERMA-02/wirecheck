"""Tests for the TypeScript and JavaScript resolution slice.

Each area has a positive case and a near miss that must stay unknown, in
line with the rule that wirecheck stays silent on correct code.
"""

from wirecheck.tsresolve import (
    candidate_paths,
    is_relative,
    match_tsconfig_paths,
    resolve_package_export,
    resolve_relative,
)


def test_relative_specifier_resolves_to_source_file():
    files = {"src/app.ts", "src/util.ts"}
    assert resolve_relative("./util", "src/app.ts", files) == "src/util.ts"


def test_emitted_js_specifier_resolves_to_typescript_source():
    files = {"src/app.ts", "src/util.ts"}
    assert resolve_relative("./util.js", "src/app.ts", files) == "src/util.ts"


def test_directory_specifier_resolves_to_barrel_index():
    files = {"src/app.ts", "src/handlers/index.ts"}
    assert resolve_relative("./handlers", "src/app.ts", files) == "src/handlers/index.ts"


def test_bare_specifier_stays_unknown():
    assert not is_relative("react")
    assert candidate_paths("react", "src/app.ts") == []
    assert resolve_relative("react", "src/app.ts", {"src/app.ts"}) is None


def test_relative_specifier_escaping_repo_stays_unknown():
    assert candidate_paths("../../outside", "src/app.ts") == []
    assert resolve_relative("../../outside", "src/app.ts", {"outside.ts"}) is None


def test_tsconfig_paths_longest_prefix_wins():
    paths = {"@app/*": ["src/legacy/*"], "@app/handlers/*": ["src/handlers/*"]}
    assert match_tsconfig_paths("@app/handlers/auth", paths) == [
        "src/handlers/auth",
        "src/legacy/handlers/auth",
    ]


def test_tsconfig_exact_pattern_and_near_miss():
    paths = {"config": ["src/config.ts"]}
    assert match_tsconfig_paths("config", paths) == ["src/config.ts"]
    assert match_tsconfig_paths("config/extra", paths) == []


def test_package_export_conditions_and_subpath():
    exports = {
        ".": {"types": "./dist/index.d.ts", "import": "./dist/index.js", "default": "./dist/index.cjs"},
        "./util": "./dist/util.js",
    }
    assert resolve_package_export(exports) == "./dist/index.d.ts"
    assert resolve_package_export(exports, "./util") == "./dist/util.js"


def test_package_export_star_pattern():
    exports = {"./features/*.js": "./dist/features/*.js"}
    assert resolve_package_export(exports, "./features/auth.js") == "./dist/features/auth.js"


def test_package_export_unknown_subpath_stays_unknown():
    exports = {".": "./dist/index.js"}
    assert resolve_package_export(exports, "./missing") is None
    assert resolve_package_export(None) is None
    assert resolve_package_export({"./x": {"browser": "./x.js"}}) is None
