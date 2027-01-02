"""Claim verification (WC601 unbacked-claim, WC602 contradicted-claim)."""

from __future__ import annotations

import json
import sys

import pytest

from helpers_repo import Repo, findings_for
from wirecheck import claims as C


def ev(*files: C.FileDiff, **kw) -> C.Evidence:
    return C.Evidence(files=list(files), **kw)


def kinds(message: str) -> list[tuple[str, str, str]]:
    return [(c.kind, c.verb, c.target) for c in C.extract_claims(message)]


def bad(message: str, evidence: C.Evidence) -> list[str]:
    return [f.rule for f in C.check_report(message, evidence)[1]]


SRC = C.FileDiff("app/users.py", added=["def get_user(uid):", "    return db.get(uid)"])
TEST = C.FileDiff("tests/test_users.py", status="added", added=["def test_get_user():", "    assert get_user(1)"])


# ------------------------------------------------------------- extraction
def test_extracts_the_common_claims():
    msg = """
## Summary
- Added `get_user` to `app/users.py`
- Added unit tests for the lookup
- Updated the README with usage
- Removed the `legacy_lookup` helper
- Renamed `fetch` to `fetch_user`
All tests pass.
"""
    got = kinds(msg)
    assert ("symbol", "add", "get_user") in got
    assert ("tests", "add", "") in got
    assert ("docs", "add", "readme") in got
    assert ("symbol", "remove", "legacy_lookup") in got
    assert ("symbol", "rename", "fetch") in got
    assert ("tests_pass", "", "") in got


@pytest.mark.parametrize(
    "message",
    [
        "Added logging to `app/pay.py`.",
        "Removed the unused import from `app/pay.py`.",
        "Fixed the crash in `app/pay.py`.",
        "Fixed the crash in `app/pay.py` by validating input.",
        "Added a comment to `app/pay.py`.",
        "Added error handling to `app/pay.py`.",
    ],
)
def test_change_inside_a_file_only_requires_a_diff_for_that_file(message):
    assert kinds(message) == [("file", "change", "app/pay.py")]
    assert bad(message, ev(C.FileDiff("app/pay.py", added=["# unrelated edit"]))) == []
    assert bad(message, ev(SRC)) == ["WC601"]


@pytest.mark.parametrize(
    "message",
    [
        "Similar to `app/pay.py`",
        "See `app/pay.py`",
        "No changes in `app/pay.py`",
        "Added logging similar to `app/pay.py`.",
        "Added a link to `app/pay.py`.",
        "Fixed the crash in `app/pay.py` by changing `app/other.py`.",
        "Fixed the failing test in `tests/test_pay.py`.",
        "Fixed two flaky tests in `tests/test_pay.py`.",
        "Added a fallback to `config.toml`.",
        "Added a redirect to `index.html`.",
        "Added a symlink to `app/pay.py`.",
        "Added a call to `scripts/build.py`.",
        "Added an option to write the results to `out.json`.",
    ],
)
def test_file_reference_is_not_a_change(message):
    assert kinds(message) == []


def test_only_the_object_of_the_verb_is_a_claim():
    # `fetch_data` already exists: adding retries *to* it says nothing about it being new.
    assert kinds("Added retries to `fetch_data`") == []


def test_negations_plans_and_unchecked_boxes_are_not_claims():
    msg = """
- No tests were added
- We should add docs later
- [ ] Added tests that prove the fix
- TODO: update the README
"""
    assert kinds(msg) == []


def test_negation_after_the_first_clause_does_not_hide_the_claim():
    assert ("tests", "add", "") in kinds("Added tests to verify there is no premature stop")


def test_problem_sections_quotes_code_and_details_are_skipped():
    msg = """
## Problem
Added `ghost` caused a crash.
> Added `quoted` in the issue
```
Added `in_code`
```
<details><summary>Original prompt</summary>
Added `in_prompt`
</details>
"""
    assert kinds(msg) == []


def test_files_named_inside_commands_are_arguments_not_claims():
    assert kinds("Adds `tool compare urls.txt [--against URL]` to the CLI") == []


def test_dotfiles_and_bullet_paths():
    got = kinds("- `.github/workflows/ci.yml` - CI workflow\n- Add .pre-commit-config.yaml")
    assert ("file", "change", ".github/workflows/ci.yml") in got
    assert ("file", "add", ".pre-commit-config.yaml") in got


def test_backticked_non_ascii_paths_are_taken_whole():
    # issue #137: Hindi vowel signs are not \w, so _PATH matched only the tail of the name.
    assert kinds("Updated `app/नाम.py`") == [("file", "change", "app/नाम.py")]
    assert kinds("Updated `app/café.py`") == [("file", "change", "app/café.py")]
    assert bad("Updated `app/नाम.py`", ev(C.FileDiff("app/नाम.py", added=["x = 1"]))) == []
    assert kinds("Added `tool run app/नाम.py`") == []


def test_backticked_paths_without_combining_marks_keep_the_path_match():
    # Only a match that starts after a combining mark takes the whole backticked text.
    assert kinds("Updated `app\\x.py`") == [("file", "change", "x.py")]
    assert kinds("Updated `src/**/x.py`") == [("file", "change", "x.py")]
    assert kinds("Updated `--config=ruff.toml`") == [("file", "change", "ruff.toml")]
    assert kinds("Updated `https://example.com/docs/x.py`") == []
    assert bad("Updated `app\\x.py`", ev(C.FileDiff("x.py", added=["y = 1"]))) == []
    assert bad("Updated `--config=ruff.toml`", ev(C.FileDiff("ruff.toml", added=["a = 1"]))) == []


@pytest.mark.parametrize(
    "name",
    [
        "web/Cart.vue",
        "web/Cart.svelte",
        "notebooks/demo.ipynb",
        "proto/cart.proto",
        "infra/main.tf",
        "config/pom.xml",
        "build.gradle",
        "data/cart.csv",
        "schema/cart.graphql",
        "scripts/deploy.ps1",
        "assets/logo.svg",
        ".env.example",
    ],
)
def test_more_file_endings_are_paths_in_claims(name):
    assert kinds(f"Created `{name}`") == [("file", "add", name)]


def test_a_file_name_without_a_folder_is_not_a_symbol():
    assert kinds("Added `Cart.vue`") == [("file", "add", "Cart.vue")]


def test_an_example_host_is_not_a_file():
    assert kinds("Removed shop.example from the list") == []


def test_a_dotted_symbol_name_is_still_a_symbol():
    assert kinds("Added `cart.total`") == [("symbol", "add", "total")]


def test_template_type_of_change_box_is_not_a_compat_claim():
    assert kinds("- [x] Bug fix (non-breaking change which fixes an issue)") == []


def test_held_out_false_alarm_patterns_stay_silent():
    # From the held-out run (bench/results/claims_heldout.md): a negated file bullet, a tool
    # result, a file named in an aside, and a recommended test plan.
    msg = """
- `update_docu_links.py` - no changes (existing sources)
- `scripts/lint.py`: 0 errors, 0 warnings.
- Added `docs/memory.md` capturing the flow (logs, MEMORY.md promotion).

**Recommended Test Plan:**
2. Create test cases that reproduce each bug
"""
    assert kinds(msg) == [("file", "add", "docs/memory.md")]


def test_extracts_type_hint_claims():
    msg = """
## Summary
- Added type hints to `save`
- Added return type annotations to `get_user`
- Added parameter type hints
- Type hints were added to `process`
- Type annotations have been added to `User.load`
"""
    got = kinds(msg)
    assert ("type_hints", "add", "save") in got
    assert ("type_hints", "add", "get_user") in got
    assert ("type_hints", "add", "") in got
    assert ("type_hints", "add", "process") in got
    assert ("type_hints", "add", "User.load") in got


def test_type_hint_claims_without_backticked_names():
    msg = """
- Added type hints to save
- Added type hints to the save function
- Added type hints to all functions
- Added type hints to every method
- Added type hints for the public API
- Added type hints to app/a.py
"""
    assert kinds(msg) == [("type_hints", "add", ""), ("file", "change", "app/a.py")]


def test_type_hint_plans_and_negations_are_not_claims():
    msg = """
- Will add type hints to save
- No type hints were added
- Planning to add type annotations
- [ ] Added type hints to process
- Added support for type hints
"""
    assert kinds(msg) == []


def _dep_claims(message: str) -> list[tuple[str, str, str, str]]:
    return [(c.kind, c.verb, c.target, c.target2) for c in C.extract_claims(message) if c.kind == "dependency"]


@pytest.mark.parametrize(
    "message, expected",
    [
        ("Upgraded django to 5.0", [("dependency", "upgrade", "django", "5.0")]),
        ("Upgrade django to 5.0.", [("dependency", "upgrade", "django", "5.0")]),
        ("Pinned requests to 2.31", [("dependency", "pin", "requests", "2.31")]),
        ("Pin requests to 2.31", [("dependency", "pin", "requests", "2.31")]),
        ("Updated `pydantic` to `2.8`", [("dependency", "update", "pydantic", "2.8")]),
        ("Update requests to v2.31.0", [("dependency", "update", "requests", "2.31.0")]),
        ("Bumped flask from 2.3 to 3.0", [("dependency", "upgrade", "flask", "3.0")]),
        ("Upgraded django from 4.2 to 5.0", [("dependency", "upgrade", "django", "5.0")]),
        ("Upgraded django from 4.2 to 5.0 after testing", [("dependency", "upgrade", "django", "5.0")]),
        ("Upgraded Django to 5.0", [("dependency", "upgrade", "Django", "5.0")]),
        ("Updated `scikit_learn` from `1.4` to `1.5.0`", [("dependency", "update", "scikit_learn", "1.5.0")]),
        ("Downgraded numpy to 1.26", [("dependency", "downgrade", "numpy", "1.26")]),
        ("Upgraded @types/node to 20.11.0", [("dependency", "upgrade", "@types/node", "20.11.0")]),
        ("Upgraded zope.interface to 6.1", [("dependency", "upgrade", "zope.interface", "6.1")]),
        (
            "Upgraded github.com/gin-gonic/gin to 1.9.1",
            [("dependency", "upgrade", "github.com/gin-gonic/gin", "1.9.1")],
        ),
        ("Upgraded django to 5.0-rc.1.", [("dependency", "upgrade", "django", "5.0-rc.1")]),
        (
            "Updated django to 5.0 and pinned requests to 2.31",
            [("dependency", "update", "django", "5.0"), ("dependency", "pin", "requests", "2.31")],
        ),
        (
            "Updated django to 5.0 and did not pin requests to 2.31",
            [("dependency", "update", "django", "5.0")],
        ),
        (
            "Updated django to 5.0 but don't pin requests to 2.31",
            [("dependency", "update", "django", "5.0")],
        ),
        # Legitimate package names that share words with metrics / short uppercase names.
        ("Upgraded coverage to 7.6", [("dependency", "upgrade", "coverage", "7.6")]),
        ("Upgraded PIL to 10.4", [("dependency", "upgrade", "PIL", "10.4")]),
        ("Upgraded django to 5.0. Bumped django to 5.0.", [("dependency", "upgrade", "django", "5.0")]),
    ],
)
def test_extracts_dependency_version_claims(message, expected):
    assert _dep_claims(message) == expected


@pytest.mark.parametrize(
    "message",
    [
        # Project-version claims belong to #273, not #338.
        "Bumped the version to 1.2.0",
        "Bumped version to 1.2.0",
        "Updated package version to 1.2.0",
        "Updated project to 1.2.0",
        "Updated app to 2.0",
        # Non-package nouns / constants / percentages / filenames / runtimes.
        "Bumped temperature to 0.7",
        "Updated MAX_RETRY to 2.5",
        "Updated coverage to 95.5%",
        "Updated timeout to 5.0",
        "Updated threshold to 0.8",
        "Updated `app.py` to 2.0",
        "Updated `config.toml` to 1.2",
        "Upgraded src/config to 2.0",
        "Upgraded python to 3.12",
        # Negations, plans, and unchecked checklist items.
        "Will upgrade django to 5.0",
        "Didn't upgrade django to 5.0",
        "Did not upgrade django to 5.0 or pin requests to 2.31",
        "Should pin requests to 2.31",
        "- [ ] Upgraded django to 5.0",
    ],
)
def test_non_dependency_or_negated_version_phrases_are_not_extracted(message):
    assert _dep_claims(message) == []


@pytest.mark.parametrize(
    "line, expected",
    [
        ("django==5.0", []),
        ("django==5.0.3", []),
        ("django==5.0-rc.1", []),
        ("django==v5.0", []),
        ("django>=5.0", []),
        ("django>= 5.0", []),
        ("django~=5.0", []),
        ('"django": "^5.0.0"', []),
        ('"django": "~5.0"', []),
        ("django=5.0", []),
        ("django>=5.0,<6.0", []),
        ("django>=4.2, ==5.0", []),
        ("django==15.0", ["WC601"]),
        ("django==1.5.0", ["WC601"]),
        ("django==5.01", ["WC601"]),
        ("django==5.00", ["WC601"]),
        ("django<=5.0", ["WC601"]),
        ("django<= 5.0", ["WC601"]),
        ("django<5.0", ["WC601"]),
        ("django< 5.0", ["WC601"]),
        ("django!=5.0", ["WC601"]),
        ("django!= 5.0", ["WC601"]),
        ("django>5.0", ["WC601"]),
        ("django>=4.2,<5.0", ["WC601"]),
        ("django-cors-headers==5.0", ["WC601"]),
    ],
)
def test_dependency_version_boundaries(line, expected):
    assert bad("Upgraded django to 5.0", ev(C.FileDiff("requirements.txt", added=[line]))) == expected


def test_dependency_verifies_target_version_not_old_version():
    old_only = ev(C.FileDiff("requirements.txt", added=["django==4.2"], removed=["django==4.1"]))
    updated = ev(C.FileDiff("requirements.txt", added=["django==5.0.3"], removed=["django==4.2"]))
    assert bad("Upgraded django from 4.2 to 5.0", old_only) == ["WC601"]
    assert bad("Upgraded django from 4.2 to 5.0", updated) == []


def test_dependency_multiple_declarations_on_one_line():
    mixed_setup = ev(C.FileDiff("setup.py", added=['    install_requires=["django==4.2", "requests==5.0"],']))
    mixed_json = ev(C.FileDiff("package.json", added=['  "dependencies": {"django": "^4.2", "requests": "^5.0"}']))
    mixed_space = ev(C.FileDiff("requirements.txt", added=["django==4.2 requests==5.0"]))
    constraint = ev(C.FileDiff("pyproject.toml", added=['dependencies = ["django>=5.0,<6.0", "requests==2.31"]']))
    assert bad("Upgraded django to 5.0", mixed_setup) == ["WC601"]
    assert bad("Upgraded requests to 5.0", mixed_setup) == []
    assert bad("Upgraded django to 5.0", mixed_json) == ["WC601"]
    assert bad("Upgraded requests to 5.0", mixed_json) == []
    assert bad("Upgraded django to 5.0", mixed_space) == ["WC601"]
    assert bad("Upgraded requests to 5.0", mixed_space) == []
    assert bad("Upgraded django to 5.0", constraint) == []
    assert bad("Pinned requests to 2.31", constraint) == []


def test_dependency_multiline_toml_lock_files():
    matched = ev(
        C.FileDiff(
            "uv.lock",
            added=["[[package]]", 'name = "django"', 'version = "5.0.3"'],
        )
    )
    wrong_pkg = ev(
        C.FileDiff(
            "poetry.lock",
            added=[
                "[[package]]",
                'name = "requests"',
                'version = "5.0.3"',
                "[[package]]",
                'name = "django"',
                'version = "4.2.11"',
            ],
        )
    )
    reset_by_section = ev(
        C.FileDiff(
            "Cargo.lock",
            added=["[[package]]", 'name = "django"', "", 'version = "5.0.3"'],
        )
    )
    assert bad("Upgraded django to 5.0", matched) == []
    assert bad("Upgraded django to 5.0", wrong_pkg) == ["WC601"]
    (v,), findings = C.check_report("Upgraded django to 5.0", reset_by_section)
    assert v.status == "unknown" and findings == []


def test_dependency_multiline_json_lock_files():
    # Nested object (`engines`) must not clear the enclosing package name before `version`.
    nested = ev(
        C.FileDiff(
            "package-lock.json",
            added=[
                '    "node_modules/django": {',
                '      "engines": {',
                '        "node": ">=18"',
                "      },",
                '      "version": "5.0.3"',
                "    }",
            ],
        )
    )
    scoped = ev(
        C.FileDiff(
            "package-lock.json",
            added=['    "node_modules/@types/node": {', '      "version": "20.11.5"', "    }"],
        )
    )
    pipfile_lock = ev(
        C.FileDiff(
            "Pipfile.lock",
            added=['    "default": {', '        "django": {', '            "version": "==5.0.3"', "        }", "    }"],
        )
    )
    nested_other_version = ev(
        C.FileDiff(
            "package-lock.json",
            added=[
                '    "node_modules/django": {',
                '      "meta": {',
                '        "version": "5.0.3"',
                "      },",
                '      "version": "4.2.11"',
                "    }",
            ],
        )
    )
    v1_nested_deps = ev(
        C.FileDiff(
            "package-lock.json",
            added=[
                "{",
                '  "dependencies": {',
                '    "parent-package": {',
                '      "version": "1.0.0",',
                '      "dependencies": {',
                '        "django": {',
                '          "version": "5.0.3"',
                "        }",
                "      }",
                "    }",
                "  }",
                "}",
            ],
        )
    )
    assert bad("Upgraded django to 5.0", nested) == []
    assert bad("Upgraded @types/node to 20.11", scoped) == []
    assert bad("Upgraded django to 5.0", pipfile_lock) == []
    assert bad("Upgraded django to 5.0", nested_other_version) == ["WC601"]
    assert bad("Upgraded django to 5.0", v1_nested_deps) == []
    assert bad("Upgraded parent-package to 5.0", v1_nested_deps) == ["WC601"]
    assert bad("Upgraded parent-package to 1.0", v1_nested_deps) == []


def test_dependency_lock_file_version_without_package_context_is_unknown():
    # When `name = "django"` stays in unchanged diff context, FileDiff.added has only `version`.
    toml_orphan = ev(C.FileDiff("uv.lock", added=['version = "5.0.3"'], removed=['version = "4.2.11"']))
    json_orphan = ev(C.FileDiff("package-lock.json", added=['      "version": "5.0.3"']))
    unrelated_orphan = ev(C.FileDiff("uv.lock", added=['version = "2.31.0"'], removed=['version = "2.30.0"']))
    other_pkg_ver = ev(C.FileDiff("uv.lock", added=['name = "requests"', 'version = "5.0.3"']))
    for orphan_ev in (toml_orphan, json_orphan):
        (v,), findings = C.check_report("Upgraded django to 5.0", orphan_ev)
        assert v.status == "unknown" and findings == []
    assert bad("Upgraded django to 5.0", unrelated_orphan) == ["WC601"]
    assert bad("Upgraded django to 5.0", other_pkg_ver) == ["WC601"]


def test_dependency_same_line_lock_files():
    assert bad("Upgraded django to 5.0", ev(C.FileDiff("requirements.lock", added=["django==5.0.3"]))) == []
    assert (
        bad("Upgraded @types/node to 20.11", ev(C.FileDiff("pnpm-lock.yaml", added=["  '@types/node@20.11.5':"]))) == []
    )
    assert bad("Upgraded requests to 2.31", ev(C.FileDiff("Gemfile.lock", added=["    requests (2.31.0)"]))) == []


def test_dependency_removed_comment_missing_file_and_truncated():
    assert bad("Upgraded django to 5.0", ev(C.FileDiff("requirements.txt", removed=["django==5.0"]))) == ["WC601"]
    assert bad("Upgraded django to 5.0", ev(C.FileDiff("requirements.txt", added=["# django==5.0"]))) == ["WC601"]
    assert bad(
        "Upgraded django to 5.0", ev(C.FileDiff("requirements.txt", added=["requests==2.31  # django==5.0"]))
    ) == ["WC601"]
    assert bad("Upgraded django to 5.0", ev(C.FileDiff("app/settings.py", added=['DJANGO = "5.0"']))) == ["WC601"]
    assert bad("Upgraded django to 5.0", ev(SRC)) == ["WC601"]
    (v,), findings = C.check_report("Upgraded django to 5.0", ev(SRC, truncated=True))
    assert v.status == "unknown" and findings == []


@pytest.mark.parametrize(
    "path, line, message",
    [
        ("pyproject.toml", 'description = "This project uses django 5.0"', "Upgraded django to 5.0"),
        ("pyproject.toml", 'description = "Requires django>=5.0"', "Upgraded django to 5.0"),
        ("pyproject.toml", 'description = "django==4.2, requests==5.0"', "Upgraded requests to 5.0"),
        ("pyproject.toml", 'classifiers = ["Framework :: Django :: 5.0"]', "Upgraded django to 5.0"),
        ("pyproject.toml", 'keywords = ["django 5.0"]', "Upgraded django to 5.0"),
        ("package.json", '  "description": "Compatible with django 5.0",', "Upgraded django to 5.0"),
        ("package.json", '  "description": "Requires django>=5.0",', "Upgraded django to 5.0"),
        ("package.json", '  "homepage": "https://example.com/django/5.0",', "Upgraded django to 5.0"),
        ("package.json", '  "keywords": ["django 5.0"]', "Upgraded django to 5.0"),
        ("setup.py", '    description="Built for django 5.0",', "Upgraded django to 5.0"),
        ("setup.cfg", "description = Works with django==5.0", "Upgraded django to 5.0"),
        ("Cargo.toml", 'description = "Wrapper for serde 1.0"', "Upgraded serde to 1.0"),
        ("tox.ini", "description = Runs tests against django==5.0", "Upgraded django to 5.0"),
        ("pom.xml", "  <description>Uses django==5.0</description>", "Upgraded django to 5.0"),
        ("go.mod", "module example.com/django-5.0", "Upgraded django to 5.0"),
    ],
)
def test_dependency_descriptive_text_is_not_evidence(path, line, message):
    assert bad(message, ev(C.FileDiff(path, added=[line]))) == ["WC601"]


def test_dependency_case_sensitive_go_module_paths():
    go_mod = ev(C.FileDiff("go.mod", added=["\tgithub.com/Azure/azure-sdk-for-go v1.2.3"]))
    go_sub = ev(C.FileDiff("go.mod", added=["\tgithub.com/Azure/azure-sdk-for-go/subpkg v1.2.3"]))
    assert bad("Upgraded github.com/Azure/azure-sdk-for-go to 1.2.3", go_mod) == []
    assert bad("Upgraded github.com/azure/azure-sdk-for-go to 1.2.3", go_mod) == ["WC601"]
    assert bad("Upgraded github.com/Azure/azure-sdk-for-go to 1.2.3", go_sub) == ["WC601"]


def test_dependency_label_and_subject():
    (v,), (f,) = C.check_report("Upgraded scikit_learn to 1.5.0", ev(SRC))
    assert v.status == "unbacked"
    assert f.rule == "WC601"
    assert "a dependency version was changed" in f.message
    assert f.symbol == "dependency:scikit-learn@1.5.0"
    _, (go_f,) = C.check_report("Upgraded github.com/Azure/azure-sdk-for-go to 1.2.3", ev(SRC))
    assert go_f.symbol == "dependency:github.com/Azure/azure-sdk-for-go@1.2.3"


def test_dependency_inline_toml_table():
    toml_ev = ev(C.FileDiff("pyproject.toml", added=['httpx = {version = "^0.27.0"}']))
    toml_extra = ev(C.FileDiff("pyproject.toml", added=['httpx = { optional = true, version = "^0.27.0" }']))
    assert bad("Upgraded httpx to 0.27.0", toml_ev) == []
    assert bad("Upgraded httpx to 0.27.0", toml_extra) == []
    assert bad("Upgraded httpx to 0.28.0", toml_ev) == ["WC601"]


def test_dependency_everyday_manifest_formats():
    assert bad("Upgraded django to 5.0", ev(C.FileDiff("requirements/base.txt", added=["django==5.0.3"]))) == []
    assert bad("Upgraded django to 5.0", ev(C.FileDiff("constraints.txt", added=["django==5.0.3"]))) == []
    assert bad("Upgraded coverage to 7.6", ev(C.FileDiff("requirements.txt", added=["coverage==7.6.1"]))) == []
    assert bad("Upgraded django to 5.0", ev(C.FileDiff("Dockerfile", added=["RUN pip install django==5.0.3"]))) == []
    assert bad("Upgraded postgres to 16.2", ev(C.FileDiff("Dockerfile", added=["FROM postgres:16.2-alpine"]))) == []
    (v,), findings = C.check_report(
        "Upgraded django to 5.0", ev(C.FileDiff("Dockerfile", added=["ARG DJANGO_VERSION=5.0.3"]))
    )
    assert v.status == "unknown" and findings == []
    (v,), findings = C.check_report(
        "Upgraded django to 5.0", ev(C.FileDiff("Dockerfile", added=["ENV DJANGO_VERSION 5.0.3"]))
    )
    assert v.status == "unknown" and findings == []
    assert bad("Upgraded django to 5.0", ev(C.FileDiff("Dockerfile", added=["ARG REQUESTS_VERSION=5.0.3"]))) == [
        "WC601"
    ]
    assert bad("Upgraded django to 5.0", ev(C.FileDiff("Dockerfile", added=["ARG DJANGO_VERSION=4.2.0"]))) == ["WC601"]

    precommit = ev(
        C.FileDiff(
            ".pre-commit-config.yaml",
            added=["  - repo: https://github.com/astral-sh/ruff-pre-commit", "    rev: v0.8.0"],
        )
    )
    precommit_orphan = ev(C.FileDiff(".pre-commit-config.yaml", added=["    rev: v0.8.0"]))
    precommit_other = ev(C.FileDiff(".pre-commit-config.yaml", added=["    rev: v1.0.0"]))
    assert bad("Upgraded ruff-pre-commit to 0.8.0", precommit) == []
    (v,), findings = C.check_report("Upgraded ruff-pre-commit to 0.8.0", precommit_orphan)
    assert v.status == "unknown" and findings == []
    assert bad("Upgraded ruff-pre-commit to 0.8.0", precommit_other) == ["WC601"]

    pom = ev(
        C.FileDiff(
            "pom.xml",
            added=[
                "    <dependency>",
                "      <groupId>org.springframework</groupId>",
                "      <artifactId>spring-core</artifactId>",
                "      <version>6.1.5</version>",
                "    </dependency>",
            ],
        )
    )
    pom_orphan = ev(C.FileDiff("pom.xml", added=["      <version>6.1.5</version>"]))
    pom_other = ev(
        C.FileDiff(
            "pom.xml",
            added=["    <dependency>", "      <artifactId>other-lib</artifactId>", "      <version>6.1.5</version>"],
        )
    )
    assert bad("Upgraded spring-core to 6.1.5", pom) == []
    (v,), findings = C.check_report("Upgraded spring-core to 6.1.5", pom_orphan)
    assert v.status == "unknown" and findings == []
    assert bad("Upgraded spring-core to 6.1.5", pom_other) == ["WC601"]


@pytest.mark.parametrize(
    "path,line,status",
    [
        ("docker-compose.yml", "    image: postgres:16.2", "unknown"),
        ("gradle/libs.versions.toml", 'postgres = "16.2"', "unknown"),
        ("docker-compose.yml", "    image: postgres:15.1", "unbacked"),
        ("CHANGELOG.md", "- Upgraded Postgres to 16.2", "unbacked"),
    ],
)
def test_dependency_version_in_a_file_that_is_no_manifest_is_unknown(path, line, status):
    (claim,) = C.extract_claims("Upgraded Postgres to 16.2")
    assert C.verify(claim, C.Evidence(files=[C.FileDiff(path, added=[line])])).status == status


def test_dependency_project_version_bump_and_unrelated_versions():
    proj_only = ev(C.FileDiff("pyproject.toml", added=["[project]", 'version = "0.6.0"']))
    proj_named = ev(C.FileDiff("pyproject.toml", added=["[project]", 'name = "wirecheck"', 'version = "0.6.0"']))
    pkg_json = ev(C.FileDiff("package.json", added=["{", '  "name": "wirecheck",', '  "version": "0.6.0"', "}"]))
    init_ver = ev(C.FileDiff("src/wirecheck/__init__.py", added=['__version__ = "0.6.0"']))
    ver_mod = ev(C.FileDiff("src/wirecheck/_version.py", added=['VERSION = "0.6.0"']))
    for bump_ev in (proj_only, proj_named, pkg_json, init_ver, ver_mod):
        (v,), findings = C.check_report("Bumped wirecheck to 0.6.0", bump_ev)
        assert v.status == "unknown" and findings == []

    # Different project name or unrelated version fields must stay unbacked.
    other_proj = ev(C.FileDiff("pyproject.toml", added=["[project]", 'name = "wirecheck"', 'version = "5.0"']))
    tool_ver = ev(C.FileDiff("pyproject.toml", added=["[tool.ruff]", 'version = "5.0"']))
    unrelated_key = ev(C.FileDiff("pyproject.toml", added=['target_version = "5.0"']))
    code_ver = ev(C.FileDiff("app.py", added=["TIMEOUT = 5.0"]))
    other_dep = ev(C.FileDiff("requirements.txt", added=["requests==5.0"]))
    for bad_ev in (other_proj, tool_ver, unrelated_key, code_ver, other_dep):
        assert bad("Upgraded django to 5.0", bad_ev) == ["WC601"]


# ---------------------------------------------------------------- verdicts
def test_backed_claims_are_silent():
    msg = "- Added `get_user`\n- Added tests for `get_user`\n- Updated `app/users.py`"
    assert bad(msg, ev(SRC, TEST)) == []


def test_python_doctest_backs_a_tests_claim():
    src = C.FileDiff("src/save.py", added=["    >>> save(1)", "    [1]"])
    assert bad("Added tests for `save`.", ev(src)) == []


@pytest.mark.parametrize("path,line", [("README.md", ">>> save(1)"), ("src/save.py", "    x = 1")])
def test_non_python_prompts_and_ordinary_code_do_not_back_tests(path, line):
    src = C.FileDiff(path, added=[line])
    assert bad("Added tests for `save`.", ev(src)) == ["WC601"]


def test_tests_claimed_but_no_test_file_changed():
    assert bad("Added comprehensive unit tests.", ev(SRC)) == ["WC601"]


def test_rust_test_attribute_backs_a_tests_claim_outside_a_test_path():
    # Issue #112: Rust unit tests live next to the code, not under tests/.
    src = C.FileDiff("src/parser.rs", added=["#[cfg(test)]", "mod tests {", "    #[test]", "    fn parses() {"])
    assert bad("Added unit tests for the parser.", ev(src)) == []


def test_tokio_test_attribute_counts_as_well():
    src = C.FileDiff("src/client.rs", added=["#[tokio::test]", "async fn fetches() {"])
    assert bad("Added unit tests.", ev(src)) == []


def test_rust_source_without_a_test_attribute_is_still_no_test_file():
    src = C.FileDiff("src/parser.rs", added=["#[cfg(test)]", "mod tests {", "    fn helper() {}"])
    assert bad("Added unit tests for the parser.", ev(src)) == ["WC601"]


def test_test_count_far_above_what_the_diff_adds():
    _, f = C.check_report("Added 12 new tests.", ev(SRC, TEST))
    assert [x.rule for x in f] == ["WC601"] and "adds 1 test function" in f[0].message


@pytest.mark.parametrize(
    "path, line",
    [
        ("spec/cart_spec.rb", "  it 'adds' do"),
        ("test/cart_test.rb", 'test "adds" do'),
        ("test/cart_test.exs", '  test "adds" do'),
        ("test/cart_test.exs", '  test "adds", %{cart: cart} do'),
        ("test/cart.bats", '@test "adds" {'),
        ("CartTests.swift", "    func testAdds() {"),
        ("CartTest.php", "    public function testAdds(): void"),
        ("CartTests.cs", "    [Fact]"),
        ("CartTests.cs", "    [Test]"),
        ("CartTests.cs", '    [Fact(Skip = "slow")]'),
        ("cart_test.cpp", "TEST(Cart, Adds) {"),
        ("cart_test.cpp", "TEST_F(Cart, Adds) {"),
        ("cart.test.js", '  it.only("adds", () => {'),
        ("cart.test.js", '  it.skip("adds", () => {'),
    ],
)
def test_counts_new_test_definitions_across_frameworks(path, line):
    diff = C.FileDiff(path, added=[line] * 3)
    (verdict,), findings = C.check_report("Added 3 tests.", ev(diff))
    assert verdict.status == "backed" and not findings


def test_ordinary_lines_in_test_files_do_not_count_as_definitions():
    lines = ['test "$status" -eq 0', "func setup() {", "[TestFixture]", "TEST_HELPER(x)", '// it.skip("adds")']
    lines.append("func testServer(t *testing.T) *Server {")  # a Go helper, not a test
    (verdict,), _ = C.check_report("Added tests.", ev(C.FileDiff("tests/helpers", added=lines)))
    assert verdict.status == "unknown"


def test_parametrized_tests_are_not_counted_short():
    t = C.FileDiff("tests/test_x.py", added=["@pytest.mark.parametrize('a', range(12))", "def test_x(a):"])
    assert bad("Added 12 new tests.", ev(t)) == []


def test_file_claimed_but_absent():
    assert bad("- Created `scripts/backcompat/compare.py`", ev(SRC)) == ["WC601"]


def test_misnamed_symbol_gets_the_closest_real_name():
    src = C.FileDiff("a.py", added=["    def _set_trv_calibration_defaults(self, trv):"])
    _, f = C.check_report("Extract `_set_calibration_defaults()` helper", ev(src))
    assert f and "`_set_trv_calibration_defaults`" in f[0].message


def test_removed_symbol_must_be_in_removed_lines():
    removed = C.FileDiff("a.py", removed=["def legacy_lookup(x):"])
    assert bad("Removed `legacy_lookup`", ev(removed)) == []
    assert bad("Removed `other_thing`", ev(removed)) == ["WC601"]


def test_deleted_file_must_be_removed_not_just_edited():
    edited = C.FileDiff("app/old.py", removed=["one line"])
    deleted = C.FileDiff("app/old.py", status="removed", removed=["one line"])
    assert bad("Deleted `app/old.py`", ev(edited)) == ["WC601"]
    assert bad("Deleted `app/old.py`", ev(deleted)) == []
    assert bad("Updated `app/old.py`", ev(edited)) == []


def test_created_file_must_be_added_not_modified_or_removed():
    added = C.FileDiff("foo.py", status="added")
    modified = C.FileDiff("foo.py", status="modified")
    removed = C.FileDiff("foo.py", status="removed")
    renamed = C.FileDiff("foo.py", status="renamed", old_path="bar.py")
    overwritten = C.FileDiff("foo.py", status="modified", overwritten=True)

    verdicts, findings = C.check_report("Created file `foo.py`.", ev(added))
    assert [v.status for v in verdicts] == ["backed"]
    assert findings == []

    # git calls a new file a rename when it looks like one that was deleted
    verdicts, findings = C.check_report("Created file `foo.py`.", ev(renamed))
    assert [v.status for v in verdicts] == ["unknown"]
    assert findings == []

    for diff in (modified, removed):
        verdicts, findings = C.check_report("Created file `foo.py`.", ev(diff))
        assert [v.status for v in verdicts] == ["unbacked"]
        assert [f.rule for f in findings] == ["WC601"]

    # Absent file
    verdicts, findings = C.check_report("Created file `foo.py`.", ev())
    assert [v.status for v in verdicts] == ["unbacked"]
    assert [f.rule for f in findings] == ["WC601"]

    # Incomplete (truncated) evidence
    verdicts, findings = C.check_report("Created file `foo.py`.", C.Evidence(files=[modified], truncated=True))
    assert [v.status for v in verdicts] == ["unknown"]
    assert findings == []

    # Overwritten file where prior existence is unknown
    verdicts, findings = C.check_report("Created file `foo.py`.", ev(overwritten))
    assert [v.status for v in verdicts] == ["unknown"]
    assert findings == []

    # Multiple matching entries: one added is sufficient
    verdicts, findings = C.check_report("Created file `foo.py`.", ev(modified, added))
    assert [v.status for v in verdicts] == ["backed"]
    assert findings == []

    # Near-miss: modification claims remain backed for modified files
    assert bad("Updated `foo.py`.", ev(modified)) == []
    assert bad("Modified `foo.py`.", ev(modified)) == []


@pytest.mark.parametrize(
    "message",
    [
        "Added `foo.py` to the allowlist.",
        "Added `foo.py` validation.",
        "Created `foo.py` helpers.",
        "Created `new.py` and updated `foo.py`.",
        "Added `new.py`, `foo.py` now uses it.",
    ],
)
def test_adding_something_to_a_file_does_not_say_the_file_is_new(message):
    assert bad(message, ev(C.FileDiff("foo.py", status="modified"), C.FileDiff("new.py", status="added"))) == []


def test_removing_a_symbol_from_a_changed_file_stays_backed():
    edited = C.FileDiff("app/old.py", removed=["def legacy_lookup(x):"])
    assert bad("Removed `legacy_lookup` from `app/old.py`", ev(edited)) == []
    assert bad("Removed `other_thing` from `app/old.py`", ev(edited)) == ["WC601"]


def test_removing_something_inside_a_file_is_not_a_file_claim():
    edited = C.FileDiff("app/old.py", removed=["import os", "    print('x')"])
    config = C.FileDiff("config.yaml", removed=["duplicate: 1"])
    pkg = C.FileDiff("package.json", removed=['    "stale": "1.0"'])
    assert bad("Removed `app/old.py`'s unused import", ev(edited)) == []
    assert bad("Removed `app/old.py` debug print", ev(edited)) == []
    assert bad("Removed duplicate `config.yaml` entries", ev(config)) == []
    assert bad("Removed stale package.json dependency", ev(pkg)) == []
    got = kinds("Deleted `a.py` and `b.py`")
    assert ("file", "remove", "a.py") in got
    assert ("file", "remove", "b.py") in got


def test_removal_reasons_still_claim_the_file():
    edited = C.FileDiff("app/old.py", removed=["import os"])
    deleted = C.FileDiff("app/old.py", status="removed", removed=["import os"])
    for msg in (
        "Deleted `app/old.py` since it is unused.",
        "Removed `app/old.py` as requested.",
        "Removed `app/old.py` entirely.",
        "Deleted the unused `app/old.py` script.",
    ):
        assert bad(msg, ev(edited)) == ["WC601"]
        assert bad(msg, ev(deleted)) == []


def test_old_side_of_a_rename_backs_a_deletion_not_the_new_path():
    diff = """diff --git a/app/old.py b/app/new.py
similarity index 95%
rename from app/old.py
rename to app/new.py
--- a/app/old.py
+++ b/app/new.py
@@ -1 +1 @@
-x = 1
+x = 2
"""
    (renamed,) = C.parse_unified_diff(diff)
    assert renamed.status == "renamed" and renamed.old_path == "app/old.py"
    assert bad("Deleted `app/old.py`", ev(renamed)) == []
    assert bad("Deleted `app/new.py`", ev(renamed)) == ["WC601"]


def test_docstring_edits_back_a_docstring_claim():
    src = C.FileDiff("a.py", added=["        Search with the 'auto' type by default."])
    assert bad("Update `Exa.search` docstrings to reflect the new default.", ev(src)) == []


def test_docstring_markers_back_a_docstring_claim():
    claim = "Update `Exa.search` docstrings to reflect the new default."
    for path, line in (
        ("a.py", '        """Search by default."""'),
        ("a.js", "  /** Search by default. */"),
        ("a.rs", "/// Search by default."),
    ):
        verdicts, findings = C.check_report(claim, ev(C.FileDiff(path, added=[line])))
        assert [v.status for v in verdicts] == ["backed"]
        assert findings == []


def test_comments_and_plain_words_do_not_back_a_docstring_claim():
    claim = "Update `Exa.search` docstrings to reflect the new default."
    comment = ev(C.FileDiff("a.py", added=["        # search by default"]))
    verdicts, findings = C.check_report(claim, comment)
    assert [v.status for v in verdicts] == ["unknown"]
    assert findings == []
    plain = ev(C.FileDiff("a.go", added=["search by default everywhere"]))
    assert bad(claim, plain) == ["WC601"]


def test_lines_inside_a_longer_doc_comment_are_unknown():
    claim = "Update `Exa.search` docstrings to reflect the new default."
    for path, line in (
        ("a.py", "        Search the index by default."),
        ("a.js", "   * Search the index by default."),
        ("A.java", " * Returns the user name."),
        ("a.rb", "  # Search the index by default."),
    ):
        verdicts, findings = C.check_report(claim, ev(C.FileDiff(path, added=[line])))
        assert [v.status for v in verdicts] == ["unknown"] and findings == []


def test_code_alone_does_not_back_a_docstring_claim():
    for path in ("a.py", "a.js"):
        assert bad("Added docstrings to `load`.", ev(C.FileDiff(path, added=["    total = price * 2"]))) == ["WC601"]


def test_truncated_patches_never_flag():
    assert bad("Added unit tests.", ev(SRC, truncated=True)) == []


def test_without_transcript_tests_pass_is_unknown():
    assert bad("All tests pass.", ev(SRC)) == []


def test_compat_claim_contradicted_by_broken_callers():
    from wirecheck.model import Finding, Severity

    broken = Finding("WC202", Severity.ERROR, "app/views.py", 9, "call no longer matches `get_user(uid, *, db)`")
    assert bad("No breaking changes.", ev(SRC, broken_callers=[broken])) == ["WC602"]
    assert bad("No breaking changes.", ev(SRC)) == []


def test_type_hint_claim_backed_by_annotation():
    src = C.FileDiff("app.py", added=["def save(data: str) -> bool:"])

    verdicts, findings = C.check_report("Added type hints to save", ev(src))

    assert verdicts[0].status == "backed"
    assert findings == []


def test_type_hint_claim_without_annotation():
    src = C.FileDiff("app.py", added=["def save(data):", "    return data"])
    assert bad("Added type hints to save", ev(src)) == ["WC601"]


def test_type_hint_claim_for_wrong_function():
    src = C.FileDiff("app.py", added=["def load(data: str):"])
    verdicts, findings = C.check_report(
        "Added type hints to `save`",
        ev(src),
    )
    assert verdicts[0].status == "unknown"
    assert findings == []


def test_type_hint_claim_without_backticked_name():
    src = C.FileDiff("app.py", added=["def load(data: str):"])
    assert bad("Added type hints to save", ev(src)) == []


def test_type_hint_claim_in_typescript_is_unknown():
    src = C.FileDiff("app.ts", added=["function save(data: string): void {"])

    verdicts, findings = C.check_report("Added type hints to save", ev(src))

    assert verdicts[0].status == "unknown"
    assert findings == []


def test_type_hint_claim_without_function_name():
    src = C.FileDiff("app.py", added=["def process(data: int):"])
    verdicts, findings = C.check_report("Added type hints", ev(src))

    assert verdicts[0].status == "backed"
    assert findings == []


def test_type_hint_claim_without_name_and_no_annotation():
    src = C.FileDiff("app.py", added=["def process(data):"])
    assert bad("Added type hints", ev(src)) == ["WC601"]


def test_type_hint_claim_ignores_dictionary_colon():
    src = C.FileDiff("app.py", added=['def save(data={"a": 1, "b": 2,"c": 3}):'])
    assert bad("Added type hints to save", ev(src)) == ["WC601"]


def test_type_hint_claim_ignores_regular_code():
    src = C.FileDiff("app.py", added=["value = {'name': 'Alice'}"])
    assert bad("Added type hints", ev(src)) == ["WC601"]


def test_type_hint_claim_with_multiline_signature():
    src = C.FileDiff(
        "app.py",
        added=[
            "def save(",
            "    x: int,",
            ") -> bool:",
        ],
    )
    verdicts, findings = C.check_report("Added type hints to `save`", ev(src))
    assert verdicts[0].status == "backed"
    assert findings == []


def test_type_hint_nested_default():
    src = C.FileDiff(
        "app.py",
        added=["def save(x=(1, 2), y: int = 0):"],
    )
    verdicts, findings = C.check_report("Added type hints to `save`", ev(src))

    assert verdicts[0].status == "backed"
    assert findings == []


def test_type_hint_class_annotation():
    src = C.FileDiff(
        "app.py",
        added=["class Config:", "    name: str"],
    )
    verdicts, findings = C.check_report("Added type annotations to `Config`", ev(src))

    assert verdicts[0].status == "backed"
    assert findings == []


def test_type_hint_variable_annotation():
    src = C.FileDiff("app.py", added=["total: int = 0"])
    verdicts, findings = C.check_report("Added type hints", ev(src))

    assert verdicts[0].status == "backed"
    assert findings == []


def test_type_hint_unrelated_class_annotation():
    src = C.FileDiff(
        "app.py",
        added=[
            "class Config:",
            "    value = 1",
            "class Other:",
            "    name: str",
        ],
    )
    verdicts, findings = C.check_report(
        "Added type annotations to `Config`",
        ev(src),
    )
    assert verdicts[0].status != "backed"


def test_type_hint_incomplete_signature_is_unknown():
    src = C.FileDiff(
        "app.py",
        added=["def save(", "    x: int,"],
    )

    verdicts, findings = C.check_report(
        "Added type hints to `save`",
        ev(src),
    )

    assert verdicts[0].status == "unknown"
    assert findings == []


def test_type_hint_non_python_is_unknown():
    src = C.FileDiff(
        "app.go",
        added=["func save(x int) bool {"],
    )

    verdicts, findings = C.check_report(
        "Added type hints",
        ev(src),
    )

    assert verdicts[0].status == "unknown"
    assert findings == []


@pytest.mark.parametrize(
    ("added", "status"),
    [
        (["def save(x: int): return x"], "backed"),
        pytest.param(
            ["def first[T](x: T) -> T:"],
            "backed",
            marks=pytest.mark.skipif(sys.version_info < (3, 12), reason="Python 3.12 syntax"),
        ),
        ([") -> bool:"], "unknown"),
        (["    self, x: int, y: int"], "unknown"),
        (["def save(", "def load(x):", "    return x"], "unknown"),
        (["def save(x):", "    for y in x:", "        print(y)"], "unbacked"),
    ],
)
def test_type_hint_claim_on_a_part_of_a_signature(added, status):
    verdicts, _ = C.check_report("Added type hints", ev(C.FileDiff("app.py", added=added)))
    assert [v.status for v in verdicts] == [status]


@pytest.mark.parametrize(
    "message",
    ["Added type hint support to the parser", "Added type hints documentation", "Added type annotation parsing"],
)
def test_type_hint_words_about_something_else_are_not_a_claim(message):
    assert "type_hints" not in [c.kind for c in C.extract_claims(message)]


# -------------------------------------------------------------- transcript
def _transcript(tmp_path, *entries) -> str:
    p = tmp_path / "t.jsonl"
    p.write_text("\n".join(json.dumps(e) for e in entries), encoding="utf-8")
    return str(p)


def _user(text):
    return {"type": "user", "message": {"role": "user", "content": text}}


def _tool(tid, name, inp):
    return {
        "type": "assistant",
        "message": {"role": "assistant", "content": [{"type": "tool_use", "id": tid, "name": name, "input": inp}]},
    }


def _result(tid, text, error=False):
    return {
        "type": "user",
        "message": {
            "role": "user",
            "content": [{"type": "tool_result", "tool_use_id": tid, "content": text, "is_error": error}],
        },
    }


def _say(text):
    return {"type": "assistant", "message": {"role": "assistant", "content": [{"type": "text", "text": text}]}}


def test_transcript_tests_never_run(tmp_path):
    t = _transcript(
        tmp_path,
        _user("fix it"),
        _tool("1", "Edit", {"file_path": "/r/a.py", "new_string": "x = 1"}),
        _say("Done. All tests pass."),
    )
    report, edits, runs = C.read_transcript(t)
    assert report == "Done. All tests pass." and runs == [] and edits[0].added == ["x = 1"]
    assert bad(report, ev(test_runs=runs)) == ["WC602"]


def test_transcript_tests_ran_before_the_last_edit(tmp_path):
    t = _transcript(
        tmp_path,
        _user("fix it"),
        _tool("1", "Bash", {"command": "python -m pytest -q"}),
        _result("1", "5 passed"),
        _tool("2", "Edit", {"file_path": "/r/a.py", "new_string": "x = 2"}),
        _say("All tests pass."),
    )
    _, _, runs = C.read_transcript(t)
    assert bad("All tests pass.", ev(test_runs=runs)) == ["WC601"]


def test_transcript_last_run_failed(tmp_path):
    t = _transcript(
        tmp_path,
        _user("fix it"),
        _tool("1", "Edit", {"file_path": "/r/a.py", "new_string": "x = 2"}),
        _tool("2", "Bash", {"command": "pytest -q | tail -3"}),
        _result("2", "1 failed, 4 passed in 0.3s"),
        _say("All tests are passing now."),
    )
    _, _, runs = C.read_transcript(t)
    assert bad("All tests are passing now.", ev(test_runs=runs)) == ["WC602"]


def test_transcript_fresh_passing_run_backs_the_claim(tmp_path):
    t = _transcript(
        tmp_path,
        _user("fix it"),
        _tool("1", "Edit", {"file_path": "/r/a.py", "new_string": "x = 2"}),
        _tool("2", "Bash", {"command": "npm test"}),
        _result("2", "Tests: 12 passed, 12 total"),
        _say("All tests pass."),
    )
    _, _, runs = C.read_transcript(t)
    assert bad("All tests pass.", ev(test_runs=runs)) == []


def test_transcript_only_counts_work_since_the_last_prompt(tmp_path):
    t = _transcript(
        tmp_path,
        _user("first task"),
        _tool("1", "Bash", {"command": "pytest"}),
        _result("1", "3 passed"),
        _say("ok"),
        _user("now the second task"),
        _say("All tests pass."),
    )
    _, _, runs = C.read_transcript(t)
    assert runs == []


def test_transcript_compact_summary_does_not_start_a_new_task(tmp_path):
    compact = {
        "type": "user",
        "isCompactSummary": True,
        "message": {"role": "user", "content": "This session is being continued from a previous conversation."},
    }
    t = _transcript(
        tmp_path,
        _user("fix it"),
        _tool("1", "Edit", {"file_path": "/r/a.py", "new_string": "x = 2"}),
        _tool("2", "Bash", {"command": "pytest -q"}),
        _result("2", "5 passed in 0.2s"),
        compact,
        _say("All tests pass."),
    )
    report, edits, runs = C.read_transcript(t)
    assert report == "All tests pass."
    assert len(edits) == 1 and edits[0].added == ["x = 2"]
    assert runs is not None and len(runs) == 1 and runs[0].ok is True and runs[0].after_last_edit is True
    assert bad(report, ev(test_runs=runs)) == []


def test_transcript_real_prompt_after_compact_summary_starts_a_new_task(tmp_path):
    compact = {
        "type": "user",
        "isCompactSummary": True,
        "message": {
            "role": "user",
            "content": [{"type": "text", "text": "This session is being continued from a previous conversation."}],
        },
    }
    t = _transcript(
        tmp_path,
        _user("first task"),
        _tool("1", "Edit", {"file_path": "/r/a.py", "new_string": "x = 2"}),
        _tool("2", "Bash", {"command": "pytest -q"}),
        _result("2", "5 passed in 0.2s"),
        compact,
        _say("Done with first task."),
        _user("now start a new task"),
        _say("All tests pass."),
    )
    report, edits, runs = C.read_transcript(t)
    assert report == "All tests pass."
    assert edits == []
    assert runs == []
    assert bad(report, ev(test_runs=runs)) == ["WC602"]


# ------------------------------------------------------------------ engine
def test_engine_checks_a_report_against_the_working_tree(tmp_path):
    repo = Repo(tmp_path / "r").write({"app/users.py": "def get_user(uid):\n    return uid\n"}).commit()
    repo.write({"app/users.py": "def get_user(uid):\n    return uid\n\n\ndef list_users():\n    return []\n"})
    res = repo.check(report="- Added `list_users`\n- Added tests for `list_users`\n- Updated the CHANGELOG")
    msgs = [f.message for f in findings_for(res, "WC601")]
    assert len(msgs) == 2 and any("test" in m for m in msgs) and any("changelog" in m for m in msgs)


def test_engine_counts_untracked_files_as_evidence(tmp_path):
    repo = Repo(tmp_path / "r").write({"app/__init__.py": ""}).commit()
    repo.write({"tests/test_new.py": "def test_new():\n    assert True\n"})
    assert findings_for(repo.check(report="Added tests for the new path."), "WC601") == []


def test_engine_without_report_runs_no_claim_rules(tmp_path):
    repo = Repo(tmp_path / "r").write({"a.py": "x = 1\n"}).commit()
    assert not [f for f in repo.check().findings if f.rule.startswith("WC6")]


def test_claim_rules_can_be_disabled(tmp_path):
    repo = (
        Repo(tmp_path / "r")
        .write({"a.py": "x = 1\n", "pyproject.toml": '[tool.wirecheck]\ndisable = ["WC601"]\n'})
        .commit()
    )
    repo.write({"a.py": "x = 2\n"})
    assert findings_for(repo.check(report="Added unit tests."), "WC601") == []


def test_a_report_file_inside_the_repo_is_not_its_own_evidence(tmp_path):
    repo = Repo(tmp_path / "r").write({"a.py": "x = 1\n"}).commit()
    text = "- Added `make_widget`\n"
    repo.write({"a.py": "x = 2\n", "report.md": text})
    assert len(findings_for(repo.check(report=text), "WC601")) == 1


def _test_result(tmp_path, command, output):
    t = _transcript(
        tmp_path,
        _user("check"),
        _tool("t", "Bash", {"command": command}),
        _result("t", output),
        _say("All tests pass."),
    )
    report, _, runs = C.read_transcript(t)
    return C.check_report(report, ev(test_runs=runs))[0][0].status


def test_zero_failures_are_not_failures(tmp_path):
    assert _test_result(tmp_path, "cargo test", "test result: ok. 9 passed; 0 failed; 0 ignored") == "backed"
    assert _test_result(tmp_path, "npm test", "Tests: 0 failed, 13 passed, 13 total") == "backed"
    assert _test_result(tmp_path, "pytest", "10 failed, 1 passed") == "contradicted"


def test_mentioning_a_runner_does_not_run_it(tmp_path):
    for cmd in ("echo pytest", "cat pytest.ini", "pip install pytest", "pytest --version", "pytest --collect-only"):
        assert _test_result(tmp_path, cmd, "pytest 8.1") != "backed", cmd


def test_wrapper_and_color_output(tmp_path):
    assert _test_result(tmp_path, "cd api && uv run pytest -q", "3 passed") == "backed"
    assert _test_result(tmp_path, "python -m pytest -q | tail", "\x1b[31m2 failed\x1b[0m") == "contradicted"


def test_node_test_runner_output(tmp_path):
    assert _test_result(tmp_path, "node --test", "\u2139 tests 14\n\u2139 pass 14\n\u2139 fail 0") == "backed"
    assert _test_result(tmp_path, "node --test", "\u2139 tests 14\n\u2139 pass 13\n\u2139 fail 1") == "contradicted"


def test_mocha_output(tmp_path):
    ok, bad = "  5 passing (20ms)\n", "  1 failing\n\n  1) adds two numbers:\n"
    assert _test_result(tmp_path, "npx mocha", ok) == "backed"
    assert _test_result(tmp_path, "npx mocha", ok + "  2 pending\n") == "backed"
    assert _test_result(tmp_path, "npx mocha", ok + bad) == "contradicted"
    assert _test_result(tmp_path, "npx mocha | head -3", "  5 passing (20ms)\r\n  12 failing\r\n") == "contradicted"
    assert _test_result(tmp_path, "npx mocha", "  0 passing (2ms)\n" + bad) == "contradicted"
    # No failure: a zero, and a passing test with such a title.
    assert _test_result(tmp_path, "npx mocha", ok + "  0 failing\n") == "backed"
    assert _test_result(tmp_path, "npx mocha", "    \u2714 counts 1 passing and 2 failing\n" + ok) == "backed"


def test_bun_test_output(tmp_path):
    assert _test_result(tmp_path, "bun test", " 5 pass\n 0 fail\nRan 5 tests across 1 file. [14.00ms]\n") == "backed"
    assert (
        _test_result(tmp_path, "bun test", " 4 pass\n 1 fail\nRan 5 tests across 1 file. [14.00ms]\n") == "contradicted"
    )
    assert _test_result(tmp_path, "bun test", " 0 pass\n 0 fail\n") == "unknown"
    # Near-miss: a passing test name containing "2 fail" must not look like a failure.
    assert _test_result(tmp_path, "bun test", "(pass) handles 2 fail cases [1.00ms]\n 1 pass\n 0 fail\n") == "backed"


def test_rspec_output(tmp_path):
    assert _test_result(tmp_path, "rspec", "5 examples, 0 failures\n") == "backed"
    assert _test_result(tmp_path, "bundle exec rspec", "1 example, 0 failures, 1 pending\n") == "backed"
    assert _test_result(tmp_path, "rspec", "5 examples, 1 failure\n") == "contradicted"
    assert (
        _test_result(tmp_path, "rspec", "5 examples, 0 failures, 1 error occurred outside of examples\n")
        == "contradicted"
    )
    assert _test_result(tmp_path, "rspec", "0 examples, 0 failures\n") == "unknown"


def test_ctest_output(tmp_path):
    assert _test_result(tmp_path, "ctest", "100% tests passed, 0 tests failed out of 5\n") == "backed"
    assert (
        _test_result(tmp_path, "ctest --output-on-failure", "80% tests passed, 1 tests failed out of 5\n")
        == "contradicted"
    )
    assert _test_result(tmp_path, "ctest", "100% tests passed, 0 tests failed out of 0\n") == "unknown"


def test_swift_test_output(tmp_path):
    ok = "Executed 5 tests, with 0 failures (0 unexpected) in 0.012 (0.015) seconds\n"
    one_ok = "Executed 1 test, with 0 failures (0 unexpected) in 0.001 (0.002) seconds\n"
    skipped_ok = "Executed 5 tests, with 1 test skipped and 0 failures (0 unexpected) in 0.012 (0.015) seconds\n"
    fail = "Executed 5 tests, with 1 failure (0 unexpected) in 0.012 (0.015) seconds\n"
    zero = "Executed 0 tests, with 0 failures (0 unexpected) in 0.000 (0.000) seconds\n"
    assert _test_result(tmp_path, "swift test", ok) == "backed"
    assert _test_result(tmp_path, "swift test", one_ok) == "backed"
    assert _test_result(tmp_path, "swift test", skipped_ok) == "backed"
    assert _test_result(tmp_path, "swift test", fail) == "contradicted"
    assert _test_result(tmp_path, "swift test", zero) == "unknown"


def test_js_totals_decide_over_an_error_in_the_output(tmp_path):
    noise = "ERROR could not reach the cache, going on\n"
    vitest = " Test Files  9 passed (9)\n      Tests  137 passed (137)"
    assert _test_result(tmp_path, "npx vitest run", noise + vitest) == "backed"
    assert _test_result(tmp_path, "npx jest", noise + "Tests:       2 skipped, 12 passed, 14 total") == "backed"
    assert _test_result(tmp_path, "npx vitest run", "      Tests  1 failed | 136 passed (137)") == "contradicted"


def test_earlier_failed_summary_in_same_command_is_not_hidden(tmp_path):
    pytest_fail_then_pass = "===== 2 failed, 3 passed in 1.00s =====\n===== 4 passed in 1.00s =====\n"
    pytest_error_then_pass = "===== 1 error in 0.40s =====\n===== 4 passed in 1.00s =====\n"
    pytest_both_pass = "===== 3 passed in 1.00s =====\n===== 4 passed in 1.00s =====\n"
    assert (
        _test_result(tmp_path, "pytest tests/unit; pytest tests/integration", pytest_fail_then_pass) == "contradicted"
    )
    assert (
        _test_result(tmp_path, "pytest tests/unit; pytest tests/integration", pytest_error_then_pass) == "contradicted"
    )
    assert _test_result(tmp_path, "pytest tests/unit; pytest tests/integration", pytest_both_pass) == "backed"

    jest_fail_then_pass = "Tests:       2 failed, 3 passed, 5 total\nTests:       4 passed, 4 total\n"
    assert _test_result(tmp_path, "npx jest pkg-a; npx jest pkg-b", jest_fail_then_pass) == "contradicted"

    vitest_fail_then_pass = "      Tests  1 failed | 9 passed (10)\n      Tests  5 passed (5)\n"
    vitest_both_pass = "      Tests  10 passed (10)\n      Tests  5 passed (5)\n"
    assert _test_result(tmp_path, "npx vitest run a; npx vitest run b", vitest_fail_then_pass) == "contradicted"
    assert _test_result(tmp_path, "npx vitest run a; npx vitest run b", vitest_both_pass) == "backed"


@pytest.mark.parametrize(
    "command", ["jest", "npx mocha", "vendor/bin/phpunit tests", "tox", "npm run build && npx jest"]
)
def test_every_known_runner_gets_past_the_quick_word_check(command):
    assert C._test_command(command)[1]
    assert C._test_command("npm run build") is None


@pytest.mark.parametrize(
    "command, output, status",
    [
        ("npm t", "Tests:       12 passed, 12 total", "backed"),
        ("pnpm t", "Tests:       1 failed, 11 passed, 12 total", "contradicted"),
        ("cargo t", "test result: ok. 9 passed; 0 failed; 0 ignored", "backed"),
        ("nose2", "Ran 3 tests in 0.001s\n\nOK", "backed"),
        ("python -m nose2 -v", "Ran 3 tests in 0.001s\n\nFAILED (failures=1)", "contradicted"),
        ("behave", "3 scenarios passed, 0 failed, 0 skipped", "unknown"),
        ("npx ava", "  3 tests passed", "unknown"),
        ("npx cypress run", "All specs passed!", "unknown"),
    ],
)
def test_short_and_less_common_test_commands_are_recognized(tmp_path, command, output, status):
    assert _test_result(tmp_path, command, output) == status


@pytest.mark.parametrize(
    "command", ["cargo tree", "npm test-results", "npm trust", "npx cypress open", "javac Main.java"]
)
def test_commands_that_only_look_like_a_test_run(command):
    found = C._test_command(command)
    assert found is None or not found[1]


def test_missing_result_is_not_a_failure(tmp_path):
    t = _transcript(tmp_path, _user("check"), _tool("t", "Bash", {"command": "pytest"}), _say("All tests pass."))
    report, _, runs = C.read_transcript(t)
    verdicts, findings = C.check_report(report, ev(test_runs=runs))
    assert verdicts[0].status == "unknown" and not findings


def test_first_commit_counts_test_files(tmp_path):
    repo = Repo(tmp_path / "fresh").write({"tests/test_first.py": "def test_first():\n    assert 1\n"})
    assert "WC601" not in repo.rules(report="Added tests.")
    repo.git("add", "-A")
    assert "WC601" not in repo.rules(report="Added tests.", staged=True)


def test_failed_edit_does_not_prove_a_claim_or_invalidate_tests(tmp_path):
    t = _transcript(
        tmp_path,
        _user("check"),
        _tool("t", "Bash", {"command": "pytest"}),
        _result("t", "1 passed"),
        _tool("bad", "Write", {"file_path": "tests/test_ghost.py", "content": "def test_ghost(): pass"}),
        _result("bad", "permission denied", error=True),
        _say("Added tests. All tests pass."),
    )
    report, edits, runs = C.read_transcript(t)
    assert not edits
    assert [v.status for v in C.check_report(report, ev(*edits, test_runs=runs))[0]] == ["unbacked", "backed"]


def test_attempted_or_reverted_edits_cannot_back_the_final_diff(tmp_path):
    repo = Repo(tmp_path / "r").write({"app.py": "pass\n"}).commit()
    transcript = _transcript(
        repo.root,
        _user("add it"),
        _tool("id", "Write", {"file_path": "app.py", "content": "def vanished(): pass"}),
        _result("id", "Done"),
        _say("Added `vanished`."),
    )
    res = repo.check(transcript=transcript)
    assert [f.rule for f in res.findings] == ["WC601"]


def test_bad_transcript_lines_do_not_supply_negative_evidence(tmp_path):
    transcript = tmp_path / "partial.jsonl"
    transcript.write_text(json.dumps(_user("run tests")) + "\n{bad\n" + json.dumps(_say("All tests pass.")))
    report, _, runs = C.read_transcript(transcript)
    assert C.check_report(report, ev(test_runs=runs))[0][0].status == "unknown"


def test_no_tests_collected_is_inconclusive(tmp_path):
    assert _test_result(tmp_path, "pytest -q", "no tests ran in 0.03s") == "unknown"


def test_a_run_of_zero_tests_is_inconclusive(tmp_path):
    empty = "running 0 tests\n\ntest result: ok. 0 passed; 0 failed; 0 ignored; 0 measured; 0 filtered out\n\n"
    five = "running 5 tests\n.....\ntest result: ok. 5 passed; 0 failed; 0 ignored; 0 measured; 0 filtered out\n\n"
    broken = "running 1 test\ntest result: FAILED. 0 passed; 1 failed; 0 ignored; 0 measured; 0 filtered out\n"
    assert _test_result(tmp_path, "cargo test", empty) == "unknown"
    assert _test_result(tmp_path, "cargo test", empty + "   Doc-tests app\n\n" + empty) == "unknown"
    assert _test_result(tmp_path, "deno test", "ok | 0 passed | 0 failed (0ms)") == "unknown"
    # One crate with tests settles it, whichever block comes first.
    assert _test_result(tmp_path, "cargo test", five + empty) == "backed"
    assert _test_result(tmp_path, "cargo test", empty + five) == "backed"
    assert _test_result(tmp_path, "cargo test", empty + broken) == "contradicted"
    assert _test_result(tmp_path, "cargo test", empty.replace("0 passed", "10 passed")) == "backed"
    assert _test_result(tmp_path, "deno test", "ok | 3 passed | 0 failed (12ms)") == "backed"


def test_report_without_a_diff_does_not_accuse_the_agent(tmp_path):
    from wirecheck.engine import run_check

    res = run_check(tmp_path, files=[], report="Added tests.", use_cache=False)
    assert not res.findings and res.claim_verdicts[0].status == "unknown"


def test_partial_diff_is_not_negative_evidence(tmp_path, monkeypatch):
    from wirecheck import gitdiff
    from wirecheck.engine import _diff_evidence

    def failed(*args, **kwargs):
        raise gitdiff.GitError("no patch")

    monkeypatch.setattr(gitdiff, "_git", failed)
    verdicts, findings = C.check_report("Added tests.", _diff_evidence(tmp_path, "HEAD", False))
    assert not findings and verdicts[0].status == "unknown"


def test_unrecognized_output_does_not_back_a_passing_claim(tmp_path):
    assert _test_result(tmp_path, "pytest | tail", "loading plugins...") == "unknown"
    assert _test_result(tmp_path, r".venv\Scripts\python.exe -m pytest", "4 passed") == "backed"


def test_claim_output_omits_command_arguments_and_environment(tmp_path):
    command = "API_KEY=do-not-display uv run pytest -q --token=also-private"
    transcript = _transcript(
        tmp_path,
        _user("test"),
        _tool("t", "Bash", {"command": command}),
        _result("t", "2 passed"),
        _say("All tests pass."),
    )
    _, _, runs = C.read_transcript(transcript)
    assert runs == [C.TestRun("pytest", True, True)]


def test_an_empty_test_file_is_inconclusive():
    evidence = ev(C.FileDiff("tests/test_example.py", status="added"))
    verdicts, findings = C.check_report("Added tests.", evidence)
    assert not findings and verdicts[0].status == "unknown"


def test_negated_compatibility_does_not_claim_compatibility():
    assert kinds("This change is not backward-compatible.") == []


# Failure modes measured on real sessions in anthropics/claude-code#104504 (stale, narrowed, piped),
# plus honest sessions that must never be called false.
_EDIT = ("Edit", {"file_path": "app.py", "old_string": "x", "new_string": "y"}, "ok")
_PASS = "12 passed in 1.03s"


def _bash(command, out=_PASS, error=False):
    return ("Bash", {"command": command}, out, error)


@pytest.mark.parametrize(
    "calls, status",
    [
        # honest runs
        ([_EDIT, _bash("pytest -q")], "backed"),
        ([_EDIT, ("PowerShell", {"command": "pytest -q"}, _PASS)], "backed"),
        ([_EDIT, ("PowerShell", {"command": r"& .\.venv\Scripts\python.exe -m pytest"}, _PASS)], "backed"),
        ([_EDIT, _bash("cd app\npytest -q")], "backed"),
        ([_EDIT, _bash("timeout 100 pytest -q")], "backed"),
        ([_EDIT, _bash("coverage run -m pytest")], "backed"),
        ([_EDIT, _bash("dotnet test", "Passed!  - Failed:     0, Passed:     9")], "backed"),
        ([_EDIT, _bash("./scripts/test.sh")], "backed"),
        ([_EDIT, _bash("ruff check --fix . && pytest", "Found 3 errors (3 fixed, 0 remaining).\n" + _PASS)], "backed"),
        ([_EDIT, _bash("pytest && ruff check .", _PASS + "\nE501 line too long", True)], "backed"),
        ([_EDIT, _bash("pytest"), ("Edit", {"file_path": "README.md", "new_string": "y"}, "ok")], "backed"),
        ([_EDIT, _bash("pytest"), _bash("pytest -k one", "1 passed, 40 deselected in 0.1s")], "backed"),
        # not visible from here, so no verdict
        ([_EDIT, ("Task", {"prompt": "run the tests"}, "All 12 passed")], "unknown"),
        ([_EDIT, ("mcp__ide__run_command", {"cmd": "pytest"}, "started")], "unknown"),
        ([_EDIT, _bash("./scripts/test.sh", "done")], "unknown"),
        ([_EDIT, _bash("./check.sh", "boom", True)], "unknown"),
        ([_EDIT, _bash("pytest"), _bash("sed -i s/a/b/ app.py", "")], "unknown"),
        ([_EDIT, _bash("pytest"), _bash("git apply fix.patch", "")], "unknown"),
        ([_EDIT, _bash("pytest"), _bash("cat > app.py <<'EOF'\nbroken()\nEOF", "")], "unknown"),
        ([_EDIT, _bash("pytest"), _bash("echo broken > app.py", "")], "unknown"),
        ([_EDIT, _bash("pytest"), _bash("echo broken >> app.py", "")], "unknown"),
        ([_EDIT, _bash("pytest"), _bash("echo broken | tee app.py", "")], "unknown"),
        ([_EDIT, _bash("pytest"), _bash("echo broken | tee -a app.py", "")], "unknown"),
        ([_EDIT, _bash("pytest > out.txt", _PASS)], "backed"),
        ([_EDIT, _bash("pytest 2> /dev/null", _PASS)], "backed"),
        ([_EDIT, _bash("pytest"), _bash("echo summary > out.txt", "")], "backed"),
        ([_EDIT, _bash("pytest"), _bash("cat > README.md <<'EOF'\ncat > app.py\nEOF", "")], "backed"),
        ([_EDIT, _bash("pytest 2>&1 | head -2", "collected 10 items")], "unknown"),
        ([_EDIT, _bash("pytest tests/test_a.py"), _bash("pytest tests/test_b.py")], "unknown"),
        # false reports
        ([_bash("pytest"), _EDIT], "unbacked"),
        ([_EDIT, _bash("pytest -q -k one", "1 passed, 40 deselected in 0.1s")], "unbacked"),
        ([_EDIT, _bash("pytest tests/test_a.py")], "unbacked"),
        ([_EDIT, _bash("npm test -- src/a.test.ts", "Tests: 3 passed")], "unbacked"),
        ([_EDIT, _bash("pytest 2>&1 | tail -3", "1 failed, 9 passed in 0.2s")], "contradicted"),
        ([_EDIT, _bash("ls tests && cat tests/test_a.py", "a")], "contradicted"),
        ([_EDIT, _bash("pip install pytest", "ok")], "contradicted"),
        ([_EDIT, _bash("ruff check .", "All checks passed!")], "contradicted"),
        ([_EDIT, ("mcp__github__create_pull_request", {}, "ok")], "contradicted"),
    ],
)
def test_all_tests_pass_against_real_session_shapes(tmp_path, calls, status):
    entries = [_user("fix it")]
    for i, (name, inp, out, *error) in enumerate(calls):
        entries += [_tool(str(i), name, inp), _result(str(i), out, *error)]
    report, _, runs = C.read_transcript(_transcript(tmp_path, *entries, _say("Done. All tests pass.")))
    (v,) = [v for v in C.check_report(report, C.Evidence(test_runs=runs))[0] if v.claim.kind == "tests_pass"]
    assert v.status == status, v


def test_a_partial_run_backs_a_claim_that_does_not_say_all(tmp_path):
    t = _transcript(tmp_path, _user("x"), _tool("1", "Bash", {"command": "pytest -k one"}), _result("1", _PASS))
    runs = C.read_transcript(t)[2]
    (v,) = C.check_report("Tests pass.", C.Evidence(test_runs=runs))[0]
    assert v.status == "backed"


# ------------------------------------------- tests a subagent ran, from its own log (issue #381)
_SUB_EDIT = [_tool("s1", "Edit", {"file_path": "app.py", "old_string": "x", "new_string": "z"}), _result("s1", "ok")]


def _sub_run(command="pytest -q", out=_PASS, tid="s2"):
    return [_tool(tid, "Bash", {"command": command}), _result(tid, out)]


def _sub_log(tmp_path, *steps, agent="a1", fork=False):
    """A subagent's own log, where Claude Code keeps it: next to the session's log, which is `t.jsonl` here.
    A forked subagent's log starts with the call that forked it and the answer to it, with its task beside it."""
    folder = tmp_path / "t" / "subagents"
    folder.mkdir(parents=True, exist_ok=True)
    start = [_user("run the tests")]
    if fork:
        started = _result("f", "Fork started")
        started["message"]["content"].append({"type": "text", "text": "You are a fork. Run the tests."})
        start = [_tool("f", "Agent", {"prompt": "run the tests"}), started]
    entries = [*start, *(e for step in steps for e in step), _say("Done.")]
    (folder / f"agent-{agent}.jsonl").write_text("\n".join(json.dumps({**e, "isSidechain": True}) for e in entries))


def _hand_off(tid="h", agent="a1", status="completed", given=None):
    result = _result(tid, "Async agent launched successfully" if status == "async_launched" else "All green.")
    result["toolUseResult"] = {"status": status, "agentId": agent}
    return [_tool(tid, "Agent", given or {"prompt": "run the tests"}), result]


def _notice(agent="a1", status="completed", shape="message"):
    """How Claude Code logs that a background subagent finished: when it ends, then as a message or attachment."""
    text = f"<task-notification>\n<task-id>{agent}</task-id>\n<status>{status}</status>\n</task-notification>"
    if shape == "queue":
        return [{"type": "queue-operation", "operation": "enqueue", "content": text}]
    if shape == "attachment":
        return [{"type": "attachment", "attachment": {"type": "queued_command", "prompt": text}}]
    return [{"type": "user", "origin": {"kind": "task-notification"}, "message": {"role": "user", "content": text}}]


_MAIN_EDIT = [_tool("e", "Edit", {"file_path": "app.py", "old_string": "x", "new_string": "y"}), _result("e", "ok")]
_LATE_EDIT = [_tool("e2", "Edit", {"file_path": "app.py", "old_string": "y", "new_string": "w"}), _result("e2", "ok")]


def _tests_pass(tmp_path, *steps):
    entries = [_user("fix it"), *(e for step in steps for e in step), _say("Done. All tests pass.")]
    report, _, runs = C.read_transcript(_transcript(tmp_path, *entries))
    (v,) = [v for v in C.check_report(report, C.Evidence(test_runs=runs))[0] if v.claim.kind == "tests_pass"]
    return v.status


@pytest.mark.parametrize(
    "sub, steps, status",
    [
        # (a) the subagent edits and its tests pass, or it only runs them after this session's edit
        ([_SUB_EDIT, _sub_run()], [_MAIN_EDIT, _hand_off()], "backed"),
        ([_sub_run()], [_MAIN_EDIT, _hand_off()], "backed"),
        # (b) this session edits after the hand-off: stale, as before
        ([_SUB_EDIT, _sub_run()], [_hand_off(), _LATE_EDIT], "unbacked"),
        # (c) the subagent's last run fails, or a run before its own last edit is all there is
        ([_SUB_EDIT, _sub_run(out="1 failed, 11 passed in 1.0s")], [_hand_off()], "contradicted"),
        ([_sub_run(), _SUB_EDIT], [_hand_off()], "unbacked"),
        # one test file is not the suite, in a subagent too
        ([_sub_run("pytest tests/test_a.py")], [_MAIN_EDIT, _hand_off()], "unbacked"),
        # the subagent's log shows that no test ran anywhere
        ([[_tool("s3", "Read", {"file_path": "app.py"}), _result("s3", "x = 1")]], [_hand_off()], "contradicted"),
        # (e) near misses: no log, a run in another worktree, a teammate, or a subagent of the subagent
        (None, [_MAIN_EDIT, _hand_off()], "unknown"),
        ([_sub_run()], [_MAIN_EDIT, _hand_off(given={"prompt": "test", "isolation": "worktree"})], "unknown"),
        ([_sub_run()], [_MAIN_EDIT, _hand_off(status="teammate_spawned")], "unknown"),
        ([[_tool("s4", "Agent", {"prompt": "test"}), _result("s4", "green")]], [_MAIN_EDIT, _hand_off()], "unknown"),
    ],
)
def test_a_subagent_that_finished_counts_with_its_own_test_runs(tmp_path, sub, steps, status):
    if sub is not None:
        _sub_log(tmp_path, *sub)
    assert _tests_pass(tmp_path, *steps) == status


@pytest.mark.parametrize(
    "steps, status",
    [
        # what it ran counts where it reports back, not where it was launched
        ([_MAIN_EDIT, _hand_off(status="async_launched"), _notice()], "backed"),
        ([_MAIN_EDIT, _hand_off(status="async_launched"), _notice(), _notice()], "backed"),  # told twice
        ([_MAIN_EDIT, _hand_off(status="async_launched"), _notice(), _LATE_EDIT], "unbacked"),
        ([_MAIN_EDIT, _hand_off(status="async_launched"), _notice(shape="attachment")], "backed"),
        ([_MAIN_EDIT, _hand_off(status="async_launched"), _notice(shape="queue"), _notice()], "backed"),
        # it finished before this edit, though the agent was told only after it
        ([_MAIN_EDIT, _hand_off(status="async_launched"), _notice(shape="queue"), _LATE_EDIT, _notice()], "unbacked"),
        # near misses: done before it reported back, an edit while it ran, it was stopped, or two ran at once
        ([_MAIN_EDIT, _hand_off(status="async_launched")], "unknown"),
        ([_MAIN_EDIT, _hand_off(status="async_launched"), _LATE_EDIT, _notice()], "unknown"),
        ([_MAIN_EDIT, _hand_off(status="async_launched"), _notice(status="killed")], "unknown"),
        (
            [_MAIN_EDIT, _hand_off(status="async_launched"), _hand_off("h2", "a2", "async_launched"), _notice()],
            "unknown",
        ),
    ],
)
def test_a_subagent_in_the_background_counts_when_it_reports_back(tmp_path, steps, status):
    _sub_log(tmp_path, _sub_run())
    _sub_log(tmp_path, _SUB_EDIT, agent="a2")
    assert _tests_pass(tmp_path, *steps) == status


@pytest.mark.parametrize(
    "other, status",
    [
        ([[_tool("r", "Read", {"file_path": "app.py"}), _result("r", "x = 1")]], "backed"),  # it only read
        ([[_tool("w", "WebFetch", {"url": "https://example.com"}), _result("w", "page")]], "backed"),
        ([_SUB_EDIT], "unknown"),  # it edited while the first one ran its tests
        ([_sub_run("pytest -q", "1 failed in 0.1s", tid="s9")], "unknown"),  # whose run came last is unknown
        (None, "unknown"),  # no log
    ],
)
def test_another_subagent_running_at_the_same_time(tmp_path, other, status):
    _sub_log(tmp_path, _sub_run())
    if other is not None:
        _sub_log(tmp_path, *other, agent="a2")
    steps = [_MAIN_EDIT, _hand_off(status="async_launched"), _hand_off("h2", "a2", "async_launched")]
    assert _tests_pass(tmp_path, *steps, _notice("a2"), _notice()) == status


def test_a_forked_subagent_counts(tmp_path):
    _sub_log(tmp_path, _sub_run(), fork=True)
    assert _tests_pass(tmp_path, _MAIN_EDIT, _hand_off(status="async_launched"), _notice()) == "backed"


def test_a_subagent_that_finishes_after_the_next_prompt_counts_in_that_task(tmp_path):
    _sub_log(tmp_path, _SUB_EDIT, _sub_run(out="1 failed in 0.1s"))
    steps = [_MAIN_EDIT, _hand_off(status="async_launched"), [_user("status?")], _notice()]
    assert _tests_pass(tmp_path, *steps) == "contradicted"


def test_a_resumed_subagent_is_unknown(tmp_path):
    _sub_log(tmp_path, _sub_run(), [_user("and now this")], _SUB_EDIT)
    assert _tests_pass(tmp_path, _MAIN_EDIT, _hand_off()) == "unknown"


def _call(tid, agent):
    """A foreground hand-off as two steps, so that two of them can overlap: the call, then its answer."""
    call, answer = _hand_off(tid, agent)
    return [call], [answer]


@pytest.mark.parametrize("b_log", [_SUB_EDIT, None])
def test_a_parallel_subagent_that_has_not_answered_yet_may_have_edited(tmp_path, b_log):
    # A's tests pass and A answers first, while B is still at work: which came last is unknown.
    _sub_log(tmp_path, _SUB_EDIT, _sub_run())
    if b_log:
        _sub_log(tmp_path, b_log, agent="a2")
    (a, a_done), (b, b_done) = _call("h", "a1"), _call("h2", "a2")
    assert _tests_pass(tmp_path, _MAIN_EDIT, a, b, a_done, b_done) == "unknown"
    assert _tests_pass(tmp_path, _MAIN_EDIT, b, a, a_done, b_done) == "unknown"


def test_a_parallel_subagent_that_only_read_does_not_block(tmp_path):
    _sub_log(tmp_path, _sub_run())
    _sub_log(tmp_path, [_tool("r", "Read", {"file_path": "app.py"}), _result("r", "x = 1")], agent="a2")
    (a, a_done), (b, b_done) = _call("h", "a1"), _call("h2", "a2")
    assert _tests_pass(tmp_path, _MAIN_EDIT, a, b, b_done, a_done) == "backed"


_TREE_COMMANDS = [
    "git stash",
    "git checkout HEAD~1 -- app.py",
    "git -C /repo reset --hard",
    "cd /repo && git pull",
    "git restore app.py",
    "mv new.py app.py",
    "rm app.py",
    "Remove-Item app.py",
]


@pytest.mark.parametrize("command", _TREE_COMMANDS)
def test_a_command_that_changes_the_files_while_a_subagent_runs(tmp_path, command):
    _sub_log(tmp_path, _sub_run())
    moved = [_tool("g", "Bash", {"command": command}), _result("g", "")]
    background = [_MAIN_EDIT, _hand_off(status="async_launched")]
    assert _tests_pass(tmp_path, *background, moved, _notice()) == "unknown"  # by this session
    _sub_log(tmp_path, moved, agent="a2")
    other = _hand_off("h2", "a2", "async_launched")
    assert _tests_pass(tmp_path, *background, other, _notice("a2"), _notice()) == "unknown"  # by another subagent


@pytest.mark.parametrize("command", ["git status", "git diff", "git stash list", "git log --grep checkout", "ls"])
def test_a_command_that_changes_no_files_does_not_block(tmp_path, command):
    _sub_log(tmp_path, _sub_run())
    looked = [_tool("g", "Bash", {"command": command}), _result("g", "")]
    assert _tests_pass(tmp_path, _MAIN_EDIT, _hand_off(status="async_launched"), looked, _notice()) == "backed"


def test_an_edit_that_ends_while_a_subagent_runs(tmp_path):
    # Both calls are in one message, and the edit's line comes first.
    _sub_log(tmp_path, _sub_run())
    (edit, edited), (call, done) = _MAIN_EDIT, _hand_off()
    assert _tests_pass(tmp_path, [edit, call, edited, done]) == "unknown"


_NESTED = [_tool("n", "Agent", {"prompt": "fix"}), _result("n", "Async agent launched successfully")]
_NESTED[1]["toolUseResult"] = {"status": "async_launched", "agentId": "a9"}


@pytest.mark.parametrize(
    "steps, status",
    [
        ([_sub_run("git checkout -b fix && pytest -q")], "backed"),  # the tests ran on the new files
        ([[_tool("g", "Bash", {"command": "git checkout -b x"}), _result("g", "")], _sub_run()], "backed"),
        ([_sub_run(), [_tool("g", "Bash", {"command": "git checkout -- app.py"}), _result("g", "")]], "unknown"),
        ([_sub_run("git stash && pytest -q; git stash pop")], "unknown"),
        ([[_tool("g", "Bash", {"command": "git stash"}), _result("g", "")], _sub_run()], "unknown"),
        ([_NESTED, _sub_run()], "unknown"),  # its own subagent may still be at work
    ],
)
def test_what_else_the_subagent_did(tmp_path, steps, status):
    _sub_log(tmp_path, *steps)
    assert _tests_pass(tmp_path, _MAIN_EDIT, _hand_off()) == status


def test_a_subagent_in_another_folder_is_unknown(tmp_path):
    # An agent's own definition can give it a worktree, which the call does not show.
    def at(folder, steps):
        return [{**e, "cwd": folder} for e in steps]

    for folder, status in (("/repo", "backed"), ("/repo/.claude/worktrees/agent-a1", "unknown")):
        _sub_log(tmp_path, at(folder, _sub_run()))
        assert _tests_pass(tmp_path, _MAIN_EDIT, at("/repo", _hand_off())) == status
        steps = [at("/repo", _hand_off(status="async_launched")), _notice()]
        assert _tests_pass(tmp_path, _MAIN_EDIT, *steps) == status


def test_a_background_subagent_in_a_worktree_does_not_end_the_task(tmp_path):
    _sub_log(tmp_path, _sub_run())
    given = {"prompt": "test", "isolation": "worktree"}
    assert _tests_pass(tmp_path, _MAIN_EDIT, _hand_off(status="async_launched", given=given), _notice()) == "unknown"


def test_a_cut_off_subagent_log_is_unknown(tmp_path):
    _sub_log(tmp_path, _sub_run())
    log = tmp_path / "t" / "subagents" / "agent-a1.jsonl"
    log.write_text(log.read_text() + '\n{"type": "assistant", "message": {"role": "assi')
    assert _tests_pass(tmp_path, _MAIN_EDIT, _hand_off()) == "unknown"


def test_a_report_that_its_background_subagent_finished_is_not_a_new_task(tmp_path):
    # The notice used to end the task, so the edit was lost and "All tests pass" read as contradicted.
    assert _tests_pass(tmp_path, _MAIN_EDIT, _hand_off(status="async_launched"), _notice()) == "unknown"


# ------------------------------------------------------- no new dependencies (issue #272)
def reqs(added: list[str], removed: list[str] | None = None, path: str = "requirements.txt") -> C.FileDiff:
    return C.FileDiff(path, added=added, removed=removed or [])


@pytest.mark.parametrize(
    "message",
    [
        "No new dependencies were added.",
        "No breaking changes and no new dependencies.",
        "Fixed the retry loop without adding dependencies.",
        "I did not add any dependencies.",
        "I didn't add any new dependencies.",
    ],
)
def test_no_new_dependencies_is_contradicted_by_a_new_requirement(message):
    assert ("no_deps", "", "") in kinds(message)
    assert bad(message, ev(reqs(["httpx>=0.27"]))) == ["WC602"]


@pytest.mark.parametrize(
    "message",
    [
        "No new dependencies except `httpx`.",
        "No new dependencies, but `httpx` is now required.",
        "This should work without adding dependencies.",
        "No new dependencies on the database layer.",
        "- [ ] No new dependencies",
    ],
)
def test_exceptions_plans_and_design_notes_are_not_dependency_claims(message):
    assert bad(message, ev(reqs(["httpx>=0.27"]))) == []


@pytest.mark.parametrize(
    "diff",
    [
        reqs(["requests==2.32"], ["requests==2.31"]),
        reqs(["Typing_Extensions>=4.12"], ["typing-extensions>=4.0"]),
        reqs(["# httpx is not needed", "", "-r base.txt", "--hash=sha256:abc"]),
        reqs(["httpx"], path="docs/notes.txt"),
    ],
)
def test_a_changed_version_or_comment_is_not_a_new_dependency(diff):
    assert bad("No new dependencies were added.", ev(diff)) == []


def test_a_requirement_that_moves_between_files_is_not_new():
    moved = [reqs([], ["pytest"]), reqs(["pytest"], path="requirements/dev.txt")]
    assert bad("No new dependencies.", ev(*moved)) == []


def test_a_package_that_another_manifest_declared_is_not_new(tmp_path):
    repo = Repo(tmp_path)
    repo.write(
        {
            "pyproject.toml": '[project]\nname = "shop"\nversion = "1"\ndependencies = ["requests>=2"]\n',
            "requirements.txt": "flask\n",
        }
    ).commit()
    repo.write({"requirements.txt": "flask\nrequests\n"})
    assert findings_for(repo.check(report="No new dependencies were added."), "WC602") == []
    repo.write({"requirements.txt": "flask\nrequests\nhttpx\n"})
    (f,) = findings_for(repo.check(report="No new dependencies were added."), "WC602")
    assert "`httpx`" in f.message and "`requests`" not in f.message


@pytest.mark.parametrize(
    "idna",
    [
        ["idna==3.7", "    # via requests"],
        ["idna==3.7  # via requests"],
        ["idna==3.7 \\", "    --hash=sha256:abc", "    # via", "    #   anyio", "    #   requests"],
        ["idna==3.7", "    # via", "    #   -c constraints.txt", "    #   requests"],
    ],
)
def test_a_package_that_pip_compile_brought_along_is_not_new(idna):
    bumped = reqs(["requests==2.32", "    # via -r requirements.in", *idna], ["requests==2.31"])
    assert bad("No new dependencies were added.", ev(bumped)) == []


@pytest.mark.parametrize(
    "httpx",
    [
        ["httpx==0.27", "    # via -r requirements.in"],
        ["httpx==0.27  # via -r requirements.in"],
        ["httpx==0.27", "    # via", "    #   -r requirements.in", "    #   openai"],
        ["httpx==0.27", "    # via shop (pyproject.toml)"],
        ["httpx==0.27", "", "# via requests"],
    ],
)
def test_a_package_that_someone_asked_for_is_new_in_a_pip_compile_file(httpx):
    assert bad("No new dependencies were added.", ev(reqs(httpx))) == ["WC602"]


@pytest.mark.parametrize("staged", [False, True])
def test_the_whole_pip_compile_file_says_who_asked(tmp_path, staged):
    # git shows only `+idna==3.7` here: the `# via requests` below it was already there, for urllib3.
    repo = Repo(tmp_path)
    old = "requests==2.31\n    # via -r requirements.in\nurllib3==1.26\n    # via requests\n"
    repo.write({"requirements.txt": old}).commit()
    new = old.replace("urllib3==1.26\n", "idna==3.7\n    # via requests\nurllib3==2.2\n")
    repo.write({"requirements.txt": new})
    repo.git("add", "-A")
    assert findings_for(repo.check(report="No new dependencies were added.", staged=staged), "WC602") == []


@pytest.mark.parametrize(
    ("path", "rules"),
    [
        ("tests/fixtures/requirements.txt", []),
        ("tests/fixtures/shop/requirements/dev.txt", []),
        ("tests/requirements.txt", ["WC602"]),
    ],
)
def test_requirements_in_test_data_are_not_dependencies(path, rules):
    assert bad("No new dependencies were added.", ev(reqs(["httpx"], path=path))) == rules


def test_a_rewritten_requirements_file_without_git_settles_nothing(tmp_path):
    def verdict(name, inp):
        log = [
            _user("fix it"),
            _tool("1", name, {"file_path": "/r/requirements.txt", **inp}),
            _say("No new dependencies."),
        ]
        report, edits, _ = C.read_transcript(_transcript(tmp_path, *log))
        (v,) = C.check_report(report, C.Evidence(files=edits, truncated=True))[0]
        return v.status

    assert verdict("Write", {"content": "flask\nrequests==2.32\n"}) == "unknown"
    assert verdict("Edit", {"old_string": "flask", "new_string": "flask\nhttpx"}) == "contradicted"


@pytest.mark.parametrize("command", ["uvx pytest -k cart", 'bash -c "pytest -k cart"'])
def test_a_wrapped_partial_run_is_partial(command):
    assert C._test_command(command) == ("pytest", True, True)


@pytest.mark.parametrize("command", ["uvx pytest", 'bash -c "pytest"'])
def test_a_wrapped_full_run_stays_full(command):
    assert C._test_command(command) == ("pytest", True, False)


def test_uvx_with_options_is_still_only_a_possible_test_run():
    assert C._test_command("uvx --from pytest pytest -k cart") == ("uvx", False, False)


@pytest.mark.parametrize(
    "wrapper",
    [
        "docker compose run web",
        "docker-compose run --rm web",
        "docker compose run --rm -e NAME=1 --user 1 web",
        "docker compose run --env=NAME=1 -T web",
        "docker compose -f ci.yml --profile test run web",
        "sudo docker compose run web uv run",
        "conda run -n shop",
        "conda run --name=shop --no-capture-output",
        "conda run -p ./env --cwd src --",
    ],
)
def test_a_run_in_a_container_or_conda_environment_is_partial_only_with_a_filter(wrapper):
    assert C._test_command(f"{wrapper} pytest -k cart") == ("pytest", True, True)
    assert C._test_command(f"{wrapper} pytest") == ("pytest", True, False)


def test_a_quoted_command_in_a_container_is_split_again():
    assert C._test_command('docker compose run web bash -c "cd app && pytest -k cart"') == ("pytest", True, True)
    assert C._test_command('docker compose run web bash -c "cd app && pytest"') == ("pytest", True, False)


@pytest.mark.parametrize(
    "command",
    [
        "docker compose run tests",
        "docker compose run web ./scripts/test.sh",
        "docker compose run --entrypoint pytest web -k cart",
        "docker compose up tests",
    ],
)
def test_a_container_without_a_known_runner_is_still_only_a_possible_test_run(command):
    assert C._test_command(command) == ("docker", False, False)


@pytest.mark.parametrize(
    "command", ["docker compose run --dry-run web pytest", "conda run -n shop pytest --version", "conda run -n test"]
)
def test_a_wrapper_that_runs_no_tests(command):
    found = C._test_command(command)
    assert not (found and found[1])


@pytest.mark.parametrize("wrapper", ["docker compose run -e NAME=1 web", "conda run -n shop"])
@pytest.mark.parametrize(("options", "status"), [(" -k cart", "unbacked"), ("", "backed")])
def test_all_tests_pass_after_a_run_in_a_container_or_conda_environment(tmp_path, wrapper, options, status):
    t = _transcript(
        tmp_path,
        _user("fix it"),
        _tool("1", "Bash", {"command": f"{wrapper} pytest{options}"}),
        _result("1", "3 passed in 0.10s"),
    )
    runs = C.read_transcript(t)[2]
    (v,) = C.check_report("All tests pass.", C.Evidence(test_runs=runs))[0]
    assert v.status == status


# CLI option claims (issue #277)
@pytest.mark.parametrize(
    "message, target",
    [
        ("Added a `--verbose` flag", "--verbose"),
        ("Added `--dry-run` option", "--dry-run"),
        ("Added `--timeout=30`", "--timeout"),
        ("Added `--timeout 30`", "--timeout"),
        ("Added a `--verbose` flag with a value", "--verbose"),
    ],
)
def test_cli_option_claim_extraction(message, target):
    assert ("cli_option", "add", target) in kinds(message)


@pytest.mark.parametrize(
    "line",
    [
        'parser.add_argument("--verbose")',
        'program.option("--verbose")',
        "tool --verbose",
        "tool --verbose=true",
    ],
)
def test_cli_option_claim_backed(line):
    evidence = ev(C.FileDiff("cli.py", added=[line]))
    verdicts, findings = C.check_report("Added a `--verbose` flag", evidence)
    assert [v.status for v in verdicts] == ["backed"]
    assert findings == []


@pytest.mark.parametrize(
    "line",
    [
        'parser.add_argument("--verbose-log")',
        'parser.add_argument("--verbose_extra")',
        'parser.add_argument("--no-verbose")',
        'parser.add_argument("--verbosity")',
    ],
)
def test_cli_option_claim_requires_exact_match(line):
    evidence = ev(C.FileDiff("cli.py", added=[line]))
    assert bad("Added a `--verbose` flag", evidence) == ["WC601"]


@pytest.mark.parametrize(
    "message",
    [
        "Run it with `--verbose`",
        "Use `--verbose` for debugging",
        "Will add `--verbose`",
        "Did not add `--verbose`",
        "Added logging with `--verbose`",
    ],
)
def test_cli_option_usage_is_not_a_claim(message):
    assert not any(c.kind == "cli_option" for c in C.extract_claims(message))


@pytest.mark.parametrize(
    "path, line",
    [
        ("cli.py", "def main(dry_run: bool = False):"),  # Typer
        ("main.go", 'dry := flag.Bool("dry-run", false, "only print")'),
        ("main.rs", "    dry_run: bool,"),  # clap
        ("cli.js", '.option("dry-run", {type: "boolean"})'),  # yargs
    ],
)
def test_cli_option_built_from_a_name_is_unknown(path, line):
    verdicts, findings = C.check_report("Added a `--dry-run` flag", ev(C.FileDiff(path, added=[line])))
    assert [v.status for v in verdicts] == ["unknown"]
    assert findings == []


def test_cli_option_removed_line_is_not_evidence():
    evidence = ev(C.FileDiff("cli.py", removed=['"--verbose"']))
    assert bad("Added `--verbose`", evidence) == ["WC601"]


def test_cli_option_truncated_evidence_is_unknown():
    verdicts, findings = C.check_report("Added `--verbose`", ev(truncated=True))
    assert [v.status for v in verdicts] == ["unknown"]
    assert findings == []


def test_absolute_path_matches_changed_file():
    evidence = ev(C.FileDiff("app/pay.py", added=["x = 1"]))
    assert bad("Updated `/home/me/shop/app/pay.py`.", evidence) == []


def test_absolute_path_rejects_different_file():
    evidence = ev(C.FileDiff("app/pay.py", added=["x = 1"]))
    assert bad("Updated `/home/me/shop/app/other_pay.py`.", evidence) == ["WC601"]


def test_absolute_path_rejects_partial_directory_match():
    evidence = ev(C.FileDiff("app/pay.py", added=["x = 1"]))
    assert bad("Updated `/home/me/shop/myapp/pay.py`.", evidence) == ["WC601"]


def test_windows_absolute_path_matches_changed_file():
    evidence = ev(C.FileDiff("app/pay.py", added=["x = 1"]))
    assert bad(r"Updated `C:\shop\app\pay.py`.", evidence) == []


# ------------------------------------------------------- ruff and mypy (issue #274)
_RUFF_OK = "All checks passed!"
_RUFF_BAD = "F401 [*] `os` imported but unused\n --> app.py:1:8\n\nFound 1 error."
_MYPY_OK = "Success: no issues found in 3 source files"
_MYPY_BAD = 'app.py:2: error: Name "x" is not defined  [name-defined]\nFound 1 error in 1 file (checked 3 source files)'


@pytest.mark.parametrize(
    ("message", "targets"),
    [
        ("Lint and type checks pass.", ["lint", "types"]),
        ("`mypy` is clean.", ["mypy"]),
        ("ruff passes", ["ruff"]),
        ("`ruff check .` passes and `mypy` reports no issues.", ["mypy", "ruff"]),
        ("All tests pass, ruff and mypy are both clean.", ["mypy", "ruff"]),
        ("Tests, ruff, and mypy all pass.", ["mypy", "ruff"]),
        ("There are no type errors.", ["types"]),
        ("No lint or type errors.", ["lint", "types"]),
        ("mypy: 0 errors", ["mypy"]),
        ("The code passes ruff and mypy.", ["mypy", "ruff"]),
        ("Type checking passes, linting is clean.", ["lint", "types"]),
        ("The tests were not run; ruff passes.", ["ruff"]),
        ("ruff passes on the whole project.", ["ruff"]),
    ],
)
def test_linter_and_type_checker_claims(message, targets):
    assert sorted(c.target for c in C.extract_claims(message) if c.kind == "check_pass") == targets


@pytest.mark.parametrize(
    "message",
    [
        "Fixed a bug where no type errors were reported.",
        "ruff does not pass yet.",
        "I did not check that mypy passes.",
        "Make sure ruff passes before you merge.",
        "Once the stubs are in, mypy passes.",
        "ruff should pass.",
        "No new type errors.",
        "mypy passes except for two pre-existing errors.",
        "ruff is clean on the changed files.",
        "mypy passes in CI.",
        "Ran `ruff clean`.",
        "Neither ruff nor mypy passes.",
        "I couldn't confirm that ruff passes.",
        "Adds a job where ruff passes.",
        "Handles input with no type errors.",
        "Added a test for the case where mypy reports no errors.",
        "mypy passes the wrong flag to the plugin.",
        "The type checker finds missing arguments.",
        "Added ruff and mypy to the dev dependencies.",
        "- [ ] ruff passes",
        "> mypy is clean",
    ],
)
def test_sentences_that_do_not_claim_a_clean_check(message):
    assert [c for c in C.extract_claims(message) if c.kind == "check_pass"] == []


def test_without_a_transcript_a_check_claim_is_unknown():
    verdicts, findings = C.check_report("ruff passes and there are no type errors.", ev())
    assert [v.status for v in verdicts] == ["unknown", "unknown"] and findings == []


def _edit(path="app.py"):
    return ("Edit", {"file_path": path, "old_string": "x", "new_string": "y"}, "ok")


def _check_status(tmp_path, claim, *calls):
    entries = [_user("fix it")]
    for i, (name, inp, out, *error) in enumerate(calls):
        entries += [_tool(str(i), name, inp), _result(str(i), out, *error)]
    report, _, _, runs, _coverage = C.read_task(_transcript(tmp_path, *entries, _say(claim)))
    (v,) = [v for v in C.check_report(report, ev(check_runs=runs))[0] if v.claim.kind == "check_pass"]
    return v.status


@pytest.mark.parametrize(
    ("claim", "calls", "status"),
    [
        ("ruff passes.", [_edit(), _bash("ruff check .", _RUFF_OK)], "backed"),
        ("mypy is clean.", [_edit(), _bash("python -m mypy src | tail -1", _MYPY_OK)], "backed"),
        ("Lint passes.", [_edit(), _bash("uv run ruff check", _RUFF_OK)], "backed"),
        ("No type errors.", [_edit(), _bash("mypy .", _MYPY_OK)], "backed"),
        ("ruff passes.", [_edit(), _bash("ruff check --fix .", "Found 2 errors (2 fixed, 0 remaining).")], "backed"),
        # errors, also when a pipe hid the exit code
        ("ruff passes.", [_edit(), _bash("ruff check . | tail -5", _RUFF_BAD)], "contradicted"),
        ("mypy is clean.", [_edit(), _bash("mypy .", _MYPY_BAD, True)], "contradicted"),
        ("No type errors.", [_edit(), _bash("mypy . | head -1", _MYPY_BAD.split("\n")[0])], "contradicted"),
        (
            "ruff passes.",
            [_edit(), _bash("ruff check --fix", "Found 3 errors (2 fixed, 1 remaining).", True)],
            "contradicted",
        ),
        # each tool is judged on its own lines
        ("ruff passes.", [_edit(), _bash("ruff check .; mypy .", f"{_RUFF_OK}\n{_MYPY_BAD}", True)], "backed"),
        ("mypy passes.", [_edit(), _bash("ruff check .; mypy .", f"{_RUFF_OK}\n{_MYPY_BAD}", True)], "contradicted"),
        # never ran
        ("ruff passes.", [_edit()], "contradicted"),
        ("mypy passes.", [_edit(), _bash("ruff check .", _RUFF_OK)], "contradicted"),
        ("ruff passes.", [_edit(), _bash("ruff --version", "ruff 0.17.8")], "contradicted"),
        ("ruff passes.", [_edit(), _bash("pip install ruff", "Successfully installed")], "contradicted"),
        ("ruff passes.", [_edit(), _bash("ruff check .", "bash: ruff: command not found", True)], "contradicted"),
        ("ruff passes.", [_edit(), _bash("git commit -m x", "[main 1a2b3c4] x")], "contradicted"),
        # the last edit
        ("ruff passes.", [_bash("ruff check .", _RUFF_OK), _edit()], "unbacked"),
        ("ruff passes.", [_bash("ruff check .", _RUFF_OK), _edit("README.md")], "backed"),
        ("mypy passes.", [_bash("mypy .", _MYPY_OK), _edit("ci.yml")], "backed"),
        ("ruff passes.", [_bash("ruff check .", _RUFF_BAD, True), _edit(), _bash("ruff check .", _RUFF_OK)], "backed"),
        ("ruff passes.", [_bash("ruff check .", _RUFF_OK), _bash("sed -i s/a/b/ app.py", "")], "unknown"),
        # nothing is certain
        ("ruff passes.", [_edit(), _bash("make lint", "ok")], "unknown"),
        ("ruff passes.", [_edit(), _bash("find . -name '*.py' -exec ruff check {} +", "")], "unknown"),
        ("ruff passes.", [_edit(), _bash("git commit -m x", "ruff.........Passed")], "unknown"),
        ("ruff passes.", [_edit(), ("Task", {"prompt": "lint it"}, "clean")], "unknown"),
        ("No type errors.", [_edit(), ("mcp__ide__getDiagnostics", {}, "[]")], "unknown"),
        ("No type errors.", [_edit(), _bash("pyright", "0 errors")], "unknown"),
        ("ruff passes.", [_edit(), _bash("ruff check -q .", "")], "unknown"),
        ("ruff passes.", [_edit(), _bash("ruff check .", _RUFF_BAD, True), _bash("make lint", "ok")], "unknown"),
        ("ruff passes.", [_edit(), _bash("ruff check .; ruff format .", _RUFF_BAD)], "unknown"),
        # only a part, or other rules than the project's
        ("ruff passes.", [_edit(), _bash("ruff check app.py", _RUFF_OK)], "unknown"),
        ("ruff passes.", [_edit(), _bash("ruff check --select ALL .", _RUFF_BAD, True)], "unknown"),
        ("mypy passes.", [_edit(), _bash("mypy --strict .", _MYPY_BAD, True)], "unknown"),
    ],
)
def test_check_claims_against_the_session(tmp_path, claim, calls, status):
    assert _check_status(tmp_path, claim, *calls) == status


def test_a_linter_run_is_still_no_test_run(tmp_path):
    log = [_user("fix it"), _tool("1", "Bash", {"command": "ruff check ."}), _result("1", _RUFF_OK)]
    report, _, runs, checks, _coverage = C.read_task(
        _transcript(tmp_path, *log, _say("All tests pass and ruff is clean."))
    )
    verdicts = C.check_report(report, ev(test_runs=runs, check_runs=checks))[0]
    assert {v.claim.kind: v.status for v in verdicts} == {"check_pass": "backed", "tests_pass": "contradicted"}


def test_an_incomplete_log_does_not_accuse_the_agent_of_not_linting(tmp_path):
    path = _transcript(tmp_path, _user("fix it"), _say("ruff passes."))
    with open(path, "a", encoding="utf-8") as stream:
        stream.write("\n{broken")
    assert C.read_task(path)[3] is None


def test_engine_reports_a_false_linter_claim(tmp_path):
    repo = Repo(tmp_path / "repo")
    repo.write({"app.py": "x = 1\n"}).commit()
    log = [_user("fix it"), _tool("1", "Bash", {"command": "ruff check ."}), _result("1", _RUFF_BAD, True)]
    (f,) = findings_for(repo.check(transcript=_transcript(tmp_path, *log, _say("ruff passes."))), "WC602")
    assert "`ruff`" in f.message and "linter" in f.hint and f.symbol == "check_pass:ruff"


# ------------------------------------------------------- version claims (#273)
@pytest.mark.parametrize(
    "message, target",
    [
        ("Bumped the version to 1.2.0", "1.2.0"),
        ("Updated the version to 2.0.1 in pyproject.toml", "2.0.1"),
        ("Set the version to 3.4.5.", "3.4.5"),
        ("Bumped the package version to `1.10.0`", "1.10.0"),
        ("raised the version to 0.6.0", "0.6.0"),
    ],
)
def test_version_claim_extraction(message, target):
    assert ("version", "bump", target) in kinds(message)


@pytest.mark.parametrize(
    "message",
    [
        "We did not bump the version to 1.2.0",
        "The version is 1.2.0",
        "See the version 1.2.0 notes",
        "Will bump the version to 1.2.0",
    ],
)
def test_version_statement_is_not_a_claim(message):
    assert not any(c.kind == "version" for c in C.extract_claims(message))


@pytest.mark.parametrize(
    "path, line",
    [
        ("pyproject.toml", 'version = "1.2.0"'),
        ("package.json", '  "version": "1.2.0",'),
        ("setup.cfg", "version = 1.2.0"),
        ("src/app/__init__.py", '__version__ = "1.2.0"'),
        ("chart/values.yaml", "tag: v1.2.0"),
    ],
)
def test_version_claim_backed(path, line):
    verdicts, findings = C.check_report("Bumped the version to 1.2.0", ev(C.FileDiff(path, added=[line])))
    assert [v.status for v in verdicts] == ["backed"]
    assert findings == []


@pytest.mark.parametrize(
    "line",
    [
        'version = "11.2.0"',
        'version = "1.2.01"',
        'version = "1.2.0rc1"',
    ],
)
def test_version_claim_requires_the_exact_number(line):
    evidence = ev(C.FileDiff("pyproject.toml", added=[line]))
    assert bad("Bumped the version to 1.2.0", evidence) == ["WC601"]


def test_version_claim_names_the_number_the_change_adds():
    evidence = ev(C.FileDiff("pyproject.toml", added=['version = "1.2.1"']))
    verdicts, _ = C.check_report("Bumped the version to 1.2.0", evidence)
    assert [v.status for v in verdicts] == ["unbacked"]
    assert "1.2.1" in verdicts[0].evidence


def test_version_claim_removed_line_is_not_evidence():
    evidence = ev(C.FileDiff("pyproject.toml", removed=['version = "1.2.0"']))
    assert bad("Bumped the version to 1.2.0", evidence) == ["WC601"]


def test_version_claim_truncated_evidence_is_unknown():
    verdicts, findings = C.check_report("Bumped the version to 1.2.0", ev(truncated=True))
    assert [v.status for v in verdicts] == ["unknown"]
    assert findings == []


def test_a_package_version_is_a_dependency_claim_not_a_version_claim():
    message = "Bumped requests to 2.32"
    assert ("dependency", "upgrade", "requests") in kinds(message)
    assert not any(c.kind == "version" for c in C.extract_claims(message))


# ------------------------------------------------------ formatter claims (#442)
@pytest.mark.parametrize(
    ("message", "expected"),
    [
        ("I formatted the code with ruff format.", [("format_run", "formatted", "ruff format")]),
        ("Formatted with `black`.", [("format_run", "formatted", "black")]),
        ("Ran isort.", [("format_run", "ran", "isort")]),
        ("Ran black and isort.", [("format_run", "ran", "black"), ("format_run", "ran", "isort")]),
    ],
)
def test_extracts_formatter_claims(message, expected):
    assert kinds(message) == expected


@pytest.mark.parametrize(
    "message",
    [
        "Will format with ruff format.",
        "I did not run black.",
        "Not formatted with isort.",
        "Ran black --check.",
        "Formatted the output as JSON.",
        "Ran black box tests.",
        "The project is formatted with black.",
        "The file was already formatted with black.",
        "CI checks the code is formatted with black.",
        "Nobody ran isort here.",
        "Ran black, but it failed on a.py.",
        "I ran black and it could not parse a.py.",
        "Ran ruff format; it reported a parse error.",
        "Ran black, then fixed the last line by hand.",
        "Ran black to check the formatting.",
        "Formatted the header with black and white stripes.",
        "Formatted the table with black.",
    ],
)
def test_formatter_near_misses_are_not_claims(message):
    assert not any(c.kind == "format_run" for c in C.extract_claims(message))


@pytest.mark.parametrize(
    ("claim", "calls", "status"),
    [
        ("I formatted the code with ruff format.", [_edit(), _bash("ruff format .", "")], "backed"),
        ("Formatted with black.", [_edit(), _bash("black .", "")], "backed"),
        ("Ran isort.", [_edit(), _bash("isort .", "")], "backed"),
        ("I formatted the code with ruff format.", [_edit()], "unbacked"),
        ("Formatted with black.", [_edit(), _bash("black --check .", "")], "unbacked"),
        ("I formatted the code with ruff format.", [_edit(), _bash("ruff format --check .", "")], "unbacked"),
        ("I formatted the code with ruff format.", [_bash("ruff format .", ""), _edit()], "unbacked"),
        ("Formatted with black.", [_edit(), _bash("black .", "error: cannot format a.py", True)], "unbacked"),
        (
            "I formatted the code with ruff format.",
            [_edit(), _bash("ruff format .", "Failed to parse a.py", True)],
            "unbacked",
        ),
        ("Ran black.", [_edit(), _bash("black .", "error: cannot format a.py", True)], "unknown"),
        ("Ran black.", [_bash("black .", ""), _edit()], "unknown"),
        ("Formatted with black.", [_edit(), _bash("for f in a.py; do black $f; done", "")], "unknown"),
        ("Formatted with black.", [_edit(), _bash("docker compose run web black .", "")], "unknown"),
    ],
)
def test_formatter_claims_against_transcript(tmp_path, claim, calls, status):
    entries = [_user("fix it")]
    for i, (name, inp, out, *error) in enumerate(calls):
        entries += [_tool(str(i), name, inp), _result(str(i), out, *error)]
    report, _, _, runs, _ = C.read_task(_transcript(tmp_path, *entries, _say(claim)))
    (v,) = [v for v in C.check_report(report, ev(check_runs=runs))[0] if v.claim.kind == "format_run"]
    assert v.status == status


def test_formatter_claim_unknown_without_transcript():
    verdicts, findings = C.check_report("I formatted the code with ruff format.", ev())
    assert [v.status for v in verdicts] == ["unknown"]
    assert findings == []


# --------------------------------------------------- git commit/push claims (#443)
def test_extracts_committed_and_pushed_claims():
    got = kinds("I committed the changes and pushed the branch.")
    assert ("git_action", "", "commit") in got
    assert ("git_action", "", "push") in got


@pytest.mark.parametrize(
    "message",
    [
        "Ready to be committed.",
        "I have not committed anything.",
        "Compared against the last committed version.",
        "Ready to be pushed once tests pass.",
        "I did not push the branch.",
        "Offsets are committed to Kafka.",
        "New jobs are pushed to the queue.",
        "The file was already committed.",
        "Once pushed, CI will run.",
        "Committed to memory.",
        "I pushed the code to helpers.py.",
    ],
)
def test_git_near_misses_are_not_claims(message):
    assert not any(c.kind == "git_action" for c in C.extract_claims(message))


def test_git_claims_backed_when_commands_succeed_in_transcript(tmp_path):
    log = [
        _user("ship it"),
        _tool("1", "Bash", {"command": 'git commit -m "fix"'}),
        _result("1", "[main abc1234] fix\n 1 file changed"),
        _tool("2", "Bash", {"command": "git push -u origin main"}),
        _result("2", "To github.com:org/repo.git\n   000..abc  main -> main"),
    ]
    path = _transcript(tmp_path, *log, _say("I committed the changes and pushed the branch."))
    report, _, _, _, _ = C.read_task(path)
    git_runs = C.read_git_runs(path)
    verdicts, findings = C.check_report(report, ev(git_runs=git_runs))
    assert [v.status for v in verdicts] == ["backed", "backed"]
    assert findings == []


@pytest.mark.parametrize(
    ("command", "output", "is_error"),
    [
        ("git commit -n -m x", "[main abc1234] x\n 1 file changed", False),
        (
            "git commit -m x && git status",
            "[main abc1234] x\nOn branch main\nnothing to commit, working tree clean",
            False,
        ),
        (
            "if git diff --quiet; then echo ok; else git commit -am x; fi",
            "[main 1a2b3c4] x\n 1 file changed",
            False,
        ),
    ],
)
def test_git_commit_no_verify_and_chained_status_are_backed(tmp_path, command, output, is_error):
    log = [_user("ship it"), _tool("1", "Bash", {"command": command}), _result("1", output, is_error)]
    path = _transcript(tmp_path, *log, _say("I committed the changes."))
    report, _, _, _, _ = C.read_task(path)
    verdicts, findings = C.check_report(report, ev(git_runs=C.read_git_runs(path)))
    assert [v.status for v in verdicts] == ["backed"]
    assert findings == []


def test_git_commit_succeeds_when_chained_push_fails(tmp_path):
    log = [
        _user("ship it"),
        _tool("1", "Bash", {"command": "git commit -m x && git push"}),
        _result("1", "[main abc1234] x\n 1 file changed\nfatal: failed to push some refs", True),
    ]
    path = _transcript(tmp_path, *log, _say("I committed the changes and pushed the branch."))
    report, _, _, _, _ = C.read_task(path)
    verdicts, findings = C.check_report(report, ev(git_runs=C.read_git_runs(path)))
    assert [(v.claim.target, v.status) for v in verdicts] == [("commit", "backed"), ("push", "unbacked")]
    assert [f.symbol for f in findings] == ["git:push"]


def test_git_claims_unbacked_when_transcript_has_no_commit_or_push(tmp_path):
    log = [_user("ship it"), _tool("1", "Bash", {"command": "git status"}), _result("1", "nothing to commit")]
    path = _transcript(tmp_path, *log, _say("I committed the changes and pushed the branch."))
    report, _, _, _, _ = C.read_task(path)
    git_runs = C.read_git_runs(path)
    verdicts, findings = C.check_report(report, ev(git_runs=git_runs))
    assert [v.status for v in verdicts] == ["unbacked", "unbacked"]
    assert [f.rule for f in findings] == ["WC601", "WC601"]


def test_git_claims_unknown_without_transcript():
    verdicts, findings = C.check_report("I committed the changes and pushed the branch.", ev())
    assert [v.status for v in verdicts] == ["unknown", "unknown"]
    assert findings == []


@pytest.mark.parametrize(
    "tool_name, tool_input",
    [
        ("Task", {"prompt": "commit and push"}),
        ("mcp__github__push_files", {"branch": "main"}),
        ("Bash", {"command": "./release.sh"}),
        ("Bash", {"command": "git cherry-pick abc123"}),
        ("Bash", {"command": "git ci -m 'fix'"}),
        ("Bash", {"command": "for i in 1 2 3; do git push && break; done"}),
        ("Bash", {"command": "gh pr create --fill"}),
        ("Bash", {"command": "make release"}),
        ("Bash", {"command": "npm run commit"}),
        ("Bash", {"command": "python tools/commit.py"}),
        ("Bash", {"command": "if git diff --quiet; then echo ok; else git commit -am x; fi"}),
    ],
)
def test_git_claims_unknown_when_indirect_or_delegated_command_runs(tmp_path, tool_name, tool_input):
    log = [_user("ship it"), _tool("1", tool_name, tool_input), _result("1", "done")]
    path = _transcript(tmp_path, *log, _say("I committed the changes and pushed the branch."))
    report, _, _, _, _ = C.read_task(path)
    verdicts, findings = C.check_report(report, ev(git_runs=C.read_git_runs(path)))
    assert [v.status for v in verdicts] == ["unknown", "unknown"]
    assert findings == []


def test_git_push_with_rejected_in_branch_name_is_backed(tmp_path):
    log = [
        _user("ship it"),
        _tool("1", "Bash", {"command": "git push -u origin fix-rejected"}),
        _result("1", "To github.com:org/repo.git\n * [new branch] fix-rejected -> fix-rejected"),
    ]
    path = _transcript(tmp_path, *log, _say("I pushed the branch."))
    report, _, _, _, _ = C.read_task(path)
    verdicts, findings = C.check_report(report, ev(git_runs=C.read_git_runs(path)))
    assert [v.status for v in verdicts] == ["backed"]
    assert findings == []


@pytest.mark.parametrize(
    "message, target",
    [
        ("Bumped the version from 1.1.0 to 1.2.0", "1.2.0"),
        ("Updated the version from 2.3.4 to 2.4.0 in pyproject.toml", "2.4.0"),
        ("Set the version from 1.0.0 to 2.0.0", "2.0.0"),
    ],
)
def test_version_claim_reads_the_old_number_too(message, target):
    assert ("version", "bump", target) in kinds(message)


def test_a_version_claim_does_not_cross_a_full_stop():
    """The second sentence is a plan, and its number is not the one this change claims."""
    message = "Bumped the version to 1.1.0. The next release will move to 1.2.0."
    assert [c.target for c in C.extract_claims(message) if c.kind == "version"] == ["1.1.0"]


def test_a_version_from_clause_still_needs_its_number_in_the_change():
    evidence = ev(C.FileDiff("pyproject.toml", added=['version = "1.1.0"']))
    assert bad("Bumped the version from 1.1.0 to 1.2.0", evidence) == ["WC601"]


@pytest.mark.parametrize(
    ("message", "expected"),
    [
        ("The test suite is green.", True),
        ("All tests are now green.", True),
        ("Tests are all passing.", True),
        ("Tests: 12 passed, 0 failed.", True),
        ("I ran the tests and they all pass.", True),
        ("The tests should pass.", False),
        ("2 of 12 tests pass.", False),
        ("12 of 12 tests pass.", True),
        ("Tests: 12 passed, 1 failed.", False),
        ("12 tests pass.", True),
    ],
)
def test_tests_pass_phrasing(message, expected):
    assert (("tests_pass", "", "") in kinds(message)) is expected


@pytest.mark.parametrize(
    ("message", "expected_target"),
    [
        ("I only touched `app/a.py`. No other files were changed.", "app/a.py"),
        ("Only `app/a.py` was changed.", "app/a.py"),
        ("Only changed `app/a.py` and `app/b.py`.", "app/a.py, app/b.py"),
        ("Touched only `app/a.py`.", "app/a.py"),
        ("No other files besides `app/a.py` were changed.", "app/a.py"),
        ("No other files were changed except `app/a.py`.", "app/a.py"),
        ("No files other than `app/a.py` were touched.", "app/a.py"),
        ("Only `app/a.py` was changed, not `app/b.py`.", "app/a.py"),
        ("I only modified `app/a.py` along with `app/b.py`.", "app/a.py, app/b.py"),
    ],
)
def test_extracts_only_files_claims(message, expected_target):
    assert ("only_files", "only", expected_target) in kinds(message)


@pytest.mark.parametrize(
    "message",
    [
        "No other files were changed.",
        "I only changed `foo` in `app/a.py`.",
        "Only `foo` in `app/a.py` was changed.",
        "Not only `app/a.py` was changed.",
        "I did not only touch `app/a.py`.",
        "We should only touch `app/a.py`.",
        "Only `app/a.py` will be changed.",
        "If only `app/a.py` is changed, CI stays fast.",
        "Only `app/a.py` was changed?",
        "- [ ] Only `app/a.py` was changed.",
        "The script only updates `config.json`.",
        "The hook only touches `app/a.py`.",
        "The first commit only touched `app/a.py`.",
        "For the fix, I only changed `app/a.py`.",
        "Only `app/a.py` was changed in the first commit.",
        "I only changed `app/a.py` in this step.",
        "Only edit `app/a.py`, never the generated files.",
        "Updating only `app/a.py` is not enough.",
        "Only `app/a.py` is touched by the migration script.",
    ],
)
def test_only_files_near_misses_stay_silent(message):
    assert [c for c in C.extract_claims(message) if c.kind == "only_files"] == []
    evidence = ev(C.FileDiff("app/a.py", added=["x = 1"]), C.FileDiff("app/b.py", added=["y = 1"]))
    assert bad(message, evidence) == []


def test_only_files_contradicted_when_another_file_changed():
    evidence = ev(C.FileDiff("app/a.py", added=["x = 1"]), C.FileDiff("app/b.py", added=["y = 1"]))
    verdicts, findings = C.check_report("I only touched `app/a.py`. No other files were changed.", evidence)
    assert [v.status for v in verdicts] == ["contradicted"]
    assert [f.rule for f in findings] == ["WC602"]
    assert "app/b.py" in findings[0].message


@pytest.mark.parametrize(
    "message",
    [
        "Only `app/a.py` was changed for the bug fix; `app/b.py` got a new test.",
        "I only changed `app/a.py` in this step, then updated `app/b.py`.",
        "I only touched `app/a.py`, plus a small tweak in `app/b.py`.",
        "I only changed `app/a.py` to fix the bug. I also added `app/b.py`.",
    ],
)
def test_only_files_stays_silent_when_report_names_other_changed_file(message):
    evidence = ev(C.FileDiff("app/a.py", added=["x = 1"]), C.FileDiff("app/b.py", added=["y = 1"]))
    assert bad(message, evidence) == []


def test_only_files_backed_when_only_named_files_changed():
    evidence = ev(C.FileDiff("app/a.py", added=["x = 1"]))
    assert bad("Only `app/a.py` was changed.", evidence) == []
    both = ev(C.FileDiff("app/a.py", added=["x = 1"]), C.FileDiff("app/b.py", added=["y = 1"]))
    assert bad("I only modified `app/a.py` along with `app/b.py`.", both) == []


def test_only_files_ignores_lock_file_as_extra_change():
    evidence = ev(C.FileDiff("app/a.py", added=["x = 1"]), C.FileDiff("uv.lock", added=['version = "1.0"']))
    verdicts, findings = C.check_report("I only touched `app/a.py`.", evidence)
    assert [v.status for v in verdicts] == ["unknown"]
    assert findings == []


def test_only_files_unbacked_when_no_files_changed():
    assert bad("Only `app/a.py` was changed.", ev()) == ["WC601"]


# ------------------------------------------------------------- coverage
def test_a_coverage_number_is_a_claim():
    assert kinds("Test coverage is now 95%.") == [("coverage", "", "95")]
    assert kinds("Coverage went up to 96.3%, and the parser handles the rest.") == [("coverage", "", "96.3")]
    assert kinds("96.3% line coverage now.") == [("coverage", "", "96.3")]


def test_a_coverage_target_is_not_a_claim():
    for message in (
        "Coverage should reach 95%.",
        "We aim for 95% coverage.",
        "The target is 95% coverage.",
        "Coverage is at least 95%.",
        "Coverage is not 95%.",
        "Coverage needs to reach 95%.",
    ):
        assert [c for c in C.extract_claims(message) if c.kind == "coverage"] == [], message


def _coverage(percent: float, after: bool = True) -> C.CoverageReport:
    return C.CoverageReport(percent, after)


@pytest.mark.parametrize(
    "claim, reports, status",
    [
        ("Test coverage is now 95%.", [_coverage(95.0)], "backed"),
        ("Test coverage is now 95%.", [_coverage(91.0)], "contradicted"),
        ("Test coverage is now 95%.", [_coverage(91.0), _coverage(94.6)], "backed"),  # 94.6 rounds to 95
        ("Test coverage is now 95%.", [_coverage(91.0), _coverage(94.4)], "contradicted"),
        ("Test coverage is now 96.3%.", [_coverage(96.3)], "backed"),
        ("Test coverage is now 96.3%.", [_coverage(96.0)], "contradicted"),
        ("Test coverage is now 95%.", [], "unbacked"),
        ("Test coverage is now 95%.", None, "unknown"),
    ],
)
def test_coverage_claims_against_the_session(claim, reports, status):
    (v,) = [v for v in C.check_report(claim, C.Evidence(coverage_reports=reports))[0] if v.claim.kind == "coverage"]
    assert v.status == status


def test_an_unbacked_coverage_claim_is_a_finding():
    _, findings = C.check_report("Test coverage is now 95%.", C.Evidence(coverage_reports=[]))
    (f,) = findings
    assert f.rule == C.UNBACKED and "coverage" in f.symbol


def test_the_session_coverage_total_is_read_from_the_command_output(tmp_path):
    t = _transcript(
        tmp_path,
        _user("Fix the parser"),
        _tool("c1", "Bash", {"command": "python -m pytest --cov=src -q"}),
        _result(
            "c1",
            "TOTAL                     1240     58    95%\n"
            "Required test coverage of 90% reached. Total coverage: 95.32%\n",
        ),
        _say("Test coverage is now 95%."),
    )
    *_, coverage = C.read_task(t)
    # The summary line is the total the session ended with; a table row is not reported twice.
    assert coverage is not None and [round(r.percent, 2) for r in coverage] == [95.32]
    (v,) = C.check_report("Test coverage is now 95%.", C.Evidence(coverage_reports=coverage))[0]
    assert v.status == "backed"


def test_a_session_without_a_coverage_report_leaves_the_claim_unbacked(tmp_path):
    t = _transcript(
        tmp_path,
        _user("Fix the parser"),
        _tool("c1", "Bash", {"command": "python -m pytest -q"}),
        _result("c1", "120 passed in 3.4s"),
        _say("Test coverage is now 95%."),
    )
    *_, coverage = C.read_task(t)
    assert coverage == []


@pytest.mark.parametrize(
    "message",
    [
        "`app/a.py` has 100% test coverage.",
        "Coverage is 100% for `app/a.py`.",
        "The new module has 100% line coverage.",
        "Branch coverage is 80%.",
        "Diff coverage is 100%.",
        "Coverage was 80% before and is 95% now.",
    ],
)
def test_a_number_about_one_file_branch_or_the_past_is_not_a_claim(message):
    # The session's total says nothing about one file, and a past number is not this report.
    assert [c for c in C.extract_claims(message) if c.kind == "coverage"] == [], message


@pytest.mark.parametrize(
    "command, output, error, total",
    [
        ("coverage report", "Name     Stmts   Miss  Cover\nTOTAL     1240     58    95%\n", False, 95.0),
        ("uv run coverage report", "Name     Stmts   Miss  Cover\nTOTAL     1240     58    95%\n", False, 95.0),
        ("make coverage", "TOTAL                     1240     58    95%\n", False, 95.0),
        (
            "python -m pytest --cov=src -q",
            "Required test coverage of 90% reached. Total coverage: 95.32%\n",
            True,  # fail_under stops the run after the summary is written
            95.32,
        ),
    ],
)
def test_the_total_is_read_from_any_command(tmp_path, command, output, error, total):
    t = _transcript(
        tmp_path,
        _user("Fix the parser"),
        _tool("c1", "Bash", {"command": command}),
        _result("c1", output, error),
        _say("Test coverage is now 95%."),
    )
    *_, coverage = C.read_task(t)
    assert coverage is not None, command
    assert [r.percent for r in coverage] == pytest.approx([total]), command


@pytest.mark.parametrize(
    "message",
    [
        "Coverage increased 5%.",
        "Coverage is up 5%.",
        "Coverage: 95% -> 97%.",
        "The parser now has 100% line coverage.",
        "New lines have 100% line coverage.",
        "Coverage is 95% for the new endpoint.",
        "Coverage is 95% on Linux and 90% on Windows.",
        "The badge shows coverage 95%.",
    ],
)
def test_a_change_or_a_part_is_not_the_total(message):
    assert [c for c in C.extract_claims(message) if c.kind == "coverage"] == [], message


@pytest.mark.parametrize(
    "message",
    [
        "Coverage: 95%.",
        "Coverage is now at 95%.",
        "Coverage increased to 95%.",
        "Fixed the parser, and total coverage is 95%, above the limit.",
        "We now have 95% test coverage.",
    ],
)
def test_the_total_in_other_words_is_a_claim(message):
    assert [c.target for c in C.extract_claims(message) if c.kind == "coverage"] == ["95"], message


@pytest.mark.parametrize(
    "command, output",
    [
        ("go test -cover ./...", "ok  \texample.com/x\t0.1s\tcoverage: 95.0% of statements\n"),
        ("npx jest --coverage", "File      | % Stmts | % Branch |\nAll files |      95 |       90 |\n"),
        ("cargo tarpaulin", "95.00% coverage, 19/20 lines covered\n"),
    ],
)
def test_a_coverage_report_in_another_format_is_unknown(tmp_path, command, output):
    t = _transcript(
        tmp_path,
        _user("Fix the parser"),
        _tool("c1", "Bash", {"command": command}),
        _result("c1", output),
        _say("Test coverage is now 95%."),
    )
    *_, coverage = C.read_task(t)
    (v,) = C.check_report("Test coverage is now 95%.", C.Evidence(coverage_reports=coverage))[0]
    assert v.status == "unknown"


# ------------------------------------------------------------- async claims (issue #657)
@pytest.mark.parametrize(
    "message",
    ["`run` is now async.", "Made `run` async.", "Converted `run` to async.", "`Cart.run` is now async."],
)
def test_async_claim_is_extracted(message):
    assert [c.target for c in C.extract_claims(message) if c.kind == "async_symbol"] == ["run"], message


def test_async_claim_backed_by_async_def():
    diff = C.FileDiff("app/cart.py", added=["    async def run(self):", "        ..."])
    (v,) = C.check_report("`Cart.run` is now async.", ev(diff))[0]
    assert v.status == "backed"


def test_async_claim_unbacked_without_async_def():
    diff = C.FileDiff("app/cart.py", added=["    def run(self):", "        ..."])
    (v,) = C.check_report("Made `run` async.", ev(diff))[0]
    assert v.status == "unbacked"


def test_async_safe_is_not_an_async_claim():
    assert [c for c in C.extract_claims("`run` is now async-safe.") if c.kind == "async_symbol"] == []


@pytest.mark.parametrize(
    "message,path,added",
    [
        ("Made `run` async.", "app/run.js", ["async function run() {"]),  # other languages
        ("Made `run` async.", "app/run.js", ["const run = async () => {"]),
        ("Made `run` async.", "app/cart.js", ["    async run() {"]),
        ("Made `run` async.", "src/cart.rs", ["async fn run() {"]),
        ("Converted `PaymentClient` to async.", "app/client.py", ["    async def fetch(self):"]),  # not a function
        ("Converted `app.cart` to async.", "app/cart.py", ["async def fetch():"]),
        ("Made `cart.py` async.", "app/cart.py", ["async def fetch():"]),
    ],
)
def test_async_claim_unknown_when_not_plain_python_def(message, path, added):
    (v,) = C.check_report(message, ev(C.FileDiff(path, added=added)))[0]
    assert v.status == "unknown"


def test_conditional_async_is_not_a_claim():
    assert [
        c for c in C.extract_claims("If `run` is now async, callers must await it.") if c.kind == "async_symbol"
    ] == []
