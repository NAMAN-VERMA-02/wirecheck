"""Claim verification (WC601 unbacked-claim, WC602 contradicted-claim)."""

from __future__ import annotations

import json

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
    report, _, _, runs = C.read_task(_transcript(tmp_path, *entries, _say(claim)))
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
    report, _, runs, checks = C.read_task(_transcript(tmp_path, *log, _say("All tests pass and ruff is clean.")))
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


# ------------------------------------------------------- moved claims (#445)
@pytest.mark.parametrize(
    "message, expected",
    [
        ("Moved `load` to `app/b.py`", [("symbol", "move", "load", "app/b.py", "")]),
        ("Moved `load` from `app/a.py` to `app/b.py`.", [("symbol", "move", "load", "app/b.py", "app/a.py")]),
        ("Moved `load()` out of `app/a.py` into `app/b.py`", [("symbol", "move", "load", "app/b.py", "app/a.py")]),
        ("Moved `load` to `app/b.py` from `app/a.py`", [("symbol", "move", "load", "app/b.py", "app/a.py")]),
        ("Moved `app/a.py`'s `load` to `app/b.py`", [("symbol", "move", "load", "app/b.py", "app/a.py")]),
        ("Moved `load` in `app/a.py` to `app/b.py`", [("symbol", "move", "load", "app/b.py", "app/a.py")]),
        ("Moved `a.py` to `lib/a.py`", [("file", "move", "a.py", "lib/a.py", "")]),
        ("Moved a.py to lib/a.py", [("file", "move", "a.py", "lib/a.py", "")]),
        ("Moved `a.py` to `lib/`", [("file", "move", "a.py", "lib/", "")]),
        ("Moved a.py to lib/.", [("file", "move", "a.py", "lib/", "")]),
        ("Moved `load` -> `app/b.py`", [("symbol", "move", "load", "app/b.py", "")]),
        ("Moved `a.py` -> `lib/a.py`", [("file", "move", "a.py", "lib/a.py", "")]),
        ("Moved `load` to `app/b.py` to fix the circular import.", [("symbol", "move", "load", "app/b.py", "")]),
    ],
)
def test_extracts_moved_claims(message, expected):
    got = [(c.kind, c.verb, c.target, c.target2, c.source) for c in C.extract_claims(message)]
    assert got == expected


@pytest.mark.parametrize(
    "message",
    [
        "Moved on to the tests",
        "Moved on to `tests/test_claims.py`",
        "Moved on from `app/a.py` to `app/b.py`",
        "Moved back to the original approach",
        "Moved away from `legacy.py`",
        "Moved `load` to a helper module",
        "Moved `load` from `OldClass` to `NewClass`",
        "Moved `load` around to clean up `app/a.py`",
        "Moved the version from 1.0.0 to 2.0.0",
        "Moved `a.py` to `a.py`",
        "Moved `a.py` from `lib/` to `lib/`",
        "Will move `load` to `app/b.py`",
        "Did not move `load` to `app/b.py`",
        "- [ ] Moved `load` to `app/b.py`",
    ],
)
def test_near_miss_moved_phrases_stay_silent(message):
    assert [c for c in C.extract_claims(message) if c.verb == "move"] == []


def test_moved_symbol_without_old_file_requires_new_definition():
    new_def = C.FileDiff("app/b.py", added=["def load(path):", "    return path"])
    new_async = C.FileDiff("app/b.py", added=["async def load(path):", "    return path"])
    new_class = C.FileDiff("app/b.py", added=["class Loader:", "    pass"])
    new_const = C.FileDiff("app/b.py", added=["MAX_RETRIES = 3"])
    call_only = C.FileDiff("app/b.py", added=["from app.a import load", "x = load('x')"])
    other_def = C.FileDiff("app/b.py", added=["def load_all():", "    pass"])

    assert bad("Moved `load` to `app/b.py`", ev(new_def)) == []
    assert bad("Moved `load` to `app/b.py`", ev(new_async)) == []
    assert bad("Moved `Loader` to `app/b.py`", ev(new_class)) == []
    assert bad("Moved `MAX_RETRIES` to `app/b.py`", ev(new_const)) == []
    (verdict,), findings = C.check_report("Moved `load` to `app/b.py`", ev(call_only))
    assert verdict.status == "unknown" and findings == []
    assert bad("Moved `load` to `app/b.py`", ev(other_def)) == ["WC601"]
    assert bad("Moved `load` to `app/b.py`", ev(SRC)) == ["WC601"]


@pytest.mark.parametrize(
    "message, diff",
    [
        ("Moved `pytest` to `requirements-dev.txt`.", C.FileDiff("requirements-dev.txt", added=["pytest>=8"])),
        ("Moved `timeout` to `config.yaml`.", C.FileDiff("config.yaml", added=["timeout: 3"])),
        ("Moved the `ruff` config to `pyproject.toml`.", C.FileDiff("pyproject.toml", added=["[tool.ruff]"])),
        ("Moved the `load` call to `app/main.py`.", C.FileDiff("app/main.py", added=["    load()"])),
        ("Moved `retries` to `app/b.py`.", C.FileDiff("app/b.py", added=["        self.retries = 3"])),
    ],
)
def test_moved_non_definition_in_added_destination_lines_is_unknown(message, diff):
    verdicts, findings = C.check_report(message, ev(diff))
    assert [v.status for v in verdicts] == ["unknown"]
    assert findings == []


def test_moved_non_definition_absent_from_destination_stays_unbacked():
    assert bad("Moved `timeout` to `config.yaml`.", ev(C.FileDiff("config.yaml", added=["port: 8080"]))) == ["WC601"]


def test_moved_symbol_with_old_file_verifies_removal_from_old_file():
    old_removed = C.FileDiff("app/a.py", removed=["def load(path):", "    return path"])
    old_reexport = C.FileDiff(
        "app/a.py",
        removed=["def load(path):", "    return path"],
        added=["from app.b import load"],
    )
    old_deleted = C.FileDiff("app/a.py", status="removed", removed=["x = 1"])
    old_still_defined = C.FileDiff(
        "app/a.py",
        removed=["def load(path):", "    return 1"],
        added=["def load(path):", "    return 2"],
    )
    old_only_call_removed = C.FileDiff("app/a.py", removed=["    load()"])
    new_def = C.FileDiff("app/b.py", added=["def load(path):", "    return path"])

    claim = "Moved `load` from `app/a.py` to `app/b.py`"
    assert bad(claim, ev(old_removed, new_def)) == []
    assert bad(claim, ev(old_reexport, new_def)) == []
    assert bad(claim, ev(old_deleted, new_def)) == []
    assert bad(claim, ev(new_def)) == ["WC601"]
    assert bad(claim, ev(old_still_defined, new_def)) == ["WC601"]
    assert bad(claim, ev(old_only_call_removed, new_def)) == ["WC601"]


def test_moved_symbol_with_same_basename_does_not_confuse_new_and_old_files():
    new_only = C.FileDiff("lib/a.py", status="added", added=["def load():", "    return 1"])
    assert bad("Moved `load` from `a.py` to `lib/a.py`", ev(new_only)) == ["WC601"]

    moved_to_root_old = C.FileDiff("lib/a.py", removed=["def load():", "    return 1"])
    moved_to_root_new = C.FileDiff("a.py", added=["def load():", "    return 1"])
    assert bad("Moved `load` from `lib/a.py` to `a.py`", ev(moved_to_root_old, moved_to_root_new)) == []
    assert bad("Moved `load` from `lib/a.py` to `a.py`", ev(moved_to_root_old)) == ["WC601"]


def test_moved_file_claim_backed_and_unbacked():
    deleted_old = C.FileDiff("a.py", status="removed", removed=["x = 1"])
    edited_old = C.FileDiff("a.py", removed=["x = 1"])
    added_new = C.FileDiff("lib/a.py", status="added", added=["x = 1"])
    renamed = C.FileDiff("lib/a.py", status="renamed", old_path="a.py")
    renamed_elsewhere = C.FileDiff("other/a.py", status="renamed", old_path="a.py")

    assert bad("Moved `a.py` to `lib/a.py`", ev(deleted_old, added_new)) == []
    assert bad("Moved `a.py` to `lib/a.py`", ev(renamed)) == []
    assert bad("Moved `a.py` to `lib/`", ev(deleted_old, added_new)) == []
    assert bad("Moved `a.py` to `lib/a.py`", ev(edited_old, added_new)) == ["WC601"]
    assert bad("Moved `a.py` to `lib/a.py`", ev(added_new)) == ["WC601"]
    assert bad("Moved `a.py` to `lib/a.py`", ev(deleted_old)) == ["WC601"]
    assert bad("Moved `a.py` to `lib/a.py`", ev(renamed_elsewhere)) == ["WC601"]

    removed_sub = C.FileDiff("lib/a.py", status="removed", removed=["x = 1"])
    edited_sub = C.FileDiff("lib/a.py", removed=["x = 1"])
    added_root = C.FileDiff("a.py", status="added", added=["x = 1"])
    assert bad("Moved `lib/a.py` to `a.py`", ev(removed_sub, added_root)) == []
    assert bad("Moved `lib/a.py` to `a.py`", ev(edited_sub)) == ["WC601"]


def test_moved_claims_respect_truncation_and_trail_clauses():
    assert C.extract_claims("Moved `load` to `app/b.py` to keep `app/c.py` small.") == [
        C.Claim(
            "symbol",
            1,
            "Moved `load` to `app/b.py` to keep `app/c.py` small.",
            verb="move",
            target="load",
            target2="app/b.py",
        )
    ]
    verdicts, findings = C.check_report("Moved `load` from `app/a.py` to `app/b.py`", ev(truncated=True))
    assert [v.status for v in verdicts] == ["unknown"] and findings == []
    verdicts, findings = C.check_report("Moved `a.py` to `lib/a.py`", ev(truncated=True))
    assert [v.status for v in verdicts] == ["unknown"] and findings == []


def test_engine_verifies_moved_symbol_and_file_end_to_end(tmp_path):
    repo = Repo(tmp_path / "r").write({"app/a.py": "def load():\n    return 1\n", "app/b.py": "x = 1\n"}).commit()
    repo.write({"app/a.py": "from app.b import load\n", "app/b.py": "x = 1\n\n\ndef load():\n    return 1\n"})
    res = repo.check(report="Moved `load` from `app/a.py` to `app/b.py`.")
    assert [v.status for v in res.claim_verdicts] == ["backed"]
    assert findings_for(res, "WC601") == []

    repo.git("add", "-A")
    repo.commit("move load")
    (repo.root / "lib").mkdir()
    repo.git("mv", "app/b.py", "lib/b.py")
    res2 = repo.check(report="Moved `app/b.py` to `lib/b.py`.", staged=True)
    assert [v.status for v in res2.claim_verdicts] == ["backed"]
    assert findings_for(res2, "WC601") == []
