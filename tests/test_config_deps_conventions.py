"""Configuration, dependency oracle and convention miner."""

import json
import sys
from textwrap import dedent

import pytest

from helpers_repo import Repo, findings_for
from wirecheck import cli
from wirecheck.config import ALL_RULES, DEFAULT_OFF, DEFAULT_SEVERITY, RULE_DOCS, Config, load_config
from wirecheck.conventions import CAMEL, PASCAL, SNAKE, UPPER, find_hubs, mine, naming_style
from wirecheck.deps import DependencyOracle, declared_at, declared_distributions, normalise
from wirecheck.index import build_index
from wirecheck.model import Severity


def write(root, files):
    for rel, text in files.items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(dedent(text).lstrip("\n"))


# config -------------------------------------------------------------------------------
def test_every_rule_is_documented_and_numbered_by_family():
    assert set(ALL_RULES) == set(RULE_DOCS) == set(DEFAULT_SEVERITY)
    assert len(ALL_RULES) == 29
    assert {r[2] for r in ALL_RULES} == {"1", "2", "3", "4", "5", "6"}
    assert set(ALL_RULES) >= DEFAULT_OFF


@pytest.mark.parametrize("directory", ["dist", ".tox", ".nox"])
def test_default_exclusions_apply_to_nested_outputs(tmp_path, directory):
    cfg = Config(root=tmp_path)
    assert cfg.is_excluded(f"{directory}/generated.py")
    assert cfg.is_excluded(f"services/api/{directory}/lib/generated.py")
    assert not cfg.is_excluded(f"services/api/{directory}_tools/module.py")


@pytest.mark.parametrize("directory", ["build", "env"])
def test_nested_source_package_is_checked(tmp_path, directory):
    cfg = Config(root=tmp_path)
    assert cfg.is_excluded(f"{directory}/generated.py")
    assert not cfg.is_excluded(f"app/{directory}/__init__.py")


def test_rule_enabled_defaults_and_overrides(tmp_path):
    cfg = Config(root=tmp_path)
    assert cfg.rule_enabled("WC101") and not cfg.rule_enabled("WC506")
    write(
        tmp_path,
        {
            "pyproject.toml": '[tool.wirecheck]\nenable = ["docstring-drift"]\ndisable = ["wc101", "orphan-symbol"]\nfail_on = "warning"\n'
        },
    )
    cfg = load_config(tmp_path)
    assert cfg.rule_enabled("WC506") and not cfg.rule_enabled("WC101") and not cfg.rule_enabled("WC301")
    assert cfg.fail_on.value == "warning"


@pytest.mark.parametrize("rule", ["undefined-name", "WC104", "wc104"])
def test_severity_override_by_rule_name_or_id(tmp_path, capsys, rule):
    write(
        tmp_path,
        {
            "pyproject.toml": f'[tool.wirecheck.severity]\n{rule} = "warning"\n',
            "example.py": "result = missing_name\n",
        },
    )
    exit_code = cli.main(["check", "--root", str(tmp_path), "--files", "example.py", "--format", "json"])
    output = json.loads(capsys.readouterr().out)
    findings = [f for f in output["findings"] if f["rule"] == "WC104"]
    assert [f["severity"] for f in findings] == ["warning"]
    assert exit_code == 0
    assert load_config(tmp_path).severity == {"WC104": Severity.WARNING}


def test_dedicated_config_file_wins_and_bad_config_exits(tmp_path):
    write(tmp_path, {".wirecheck.toml": "min_support = 2\n", "pyproject.toml": "[tool.wirecheck]\nmin_support = 9\n"})
    assert load_config(tmp_path).min_support == 2
    write(tmp_path, {".wirecheck.toml": "min_support = [\n"})
    with pytest.raises(SystemExit):
        load_config(tmp_path)


@pytest.mark.parametrize(
    ("setting", "value", "expected"),
    [
        ("source_roots", "[1]", "a list of strings"),
        ("exclude", "5", "a list of strings"),
        ("entry_points", '["app.py", false]', "a list of strings"),
        ("tests", '"test_*.py"', "a list of strings"),
        ("disable", '"WC104"', "a list of strings"),
        ("enable", "[true]", "a list of strings"),
        ("known_packages", "[42]", "a list of strings"),
        ("severity", '"error"', "a table of strings"),
        ("severity", "{ WC104 = 1 }", "a table of strings"),
        ("fail_on", "false", "a string"),
        ("min_confidence", '"0.8"', "a number"),
        ("min_confidence", "true", "a number"),
        ("min_support", "1.5", "an integer"),
        ("min_support", "false", "an integer"),
        ("decorated_is_wired", '"false"', "a boolean"),
    ],
)
def test_wrong_setting_type_names_the_setting_and_expected_type(tmp_path, setting, value, expected):
    write(tmp_path, {".wirecheck.toml": f"{setting} = {value}\n"})
    with pytest.raises(SystemExit, match=f"{setting} must be {expected}"):
        load_config(tmp_path)


@pytest.mark.parametrize(
    ("line", "message"),
    [
        ('fail_on = "warn"', "fail_on: 'warn' is not a severity; use error, warning, info or never"),
        ('severity = { WC104 = "high" }', "severity.WC104: 'high' is not a severity; use error, warning or info"),
        (
            'severity = { undefined-name = "off" }',
            "severity.undefined-name: 'off' is not a severity; use error, warning or info",
        ),
        ("min_confidence = 5", "min_confidence must be between 0 and 1"),
        ("min_confidence = -0.1", "min_confidence must be between 0 and 1"),
        ("min_confidence = nan", "min_confidence must be between 0 and 1"),
        ("min_support = 0", "min_support must be at least 1"),
        ("min_support = -1", "min_support must be at least 1"),
    ],
)
def test_setting_value_that_makes_no_sense_names_the_setting(tmp_path, line, message):
    write(tmp_path, {".wirecheck.toml": f"{line}\n"})
    with pytest.raises(SystemExit) as raised:
        load_config(tmp_path)
    assert str(raised.value) == f"wirecheck: could not read configuration file .wirecheck.toml: {message}"


def test_setting_values_at_the_limits_are_accepted(tmp_path):
    write(tmp_path, {".wirecheck.toml": 'min_confidence = 0\nmin_support = 1\nfail_on = "INFO"\n'})
    cfg = load_config(tmp_path)
    assert (cfg.min_confidence, cfg.min_support, cfg.fail_on) == (0.0, 1, Severity.INFO)


def test_check_reports_a_string_disable_as_a_usage_error(tmp_path, capsys):
    write(tmp_path, {"pyproject.toml": '[tool.wirecheck]\ndisable = "WC104"\n', "example.py": "x = 1\n"})
    assert cli.main(["check", "--root", str(tmp_path), "--files", "example.py"]) == 2
    assert "disable must be a list of strings" in capsys.readouterr().err


def test_config_accepts_integer_confidence_and_explicit_false(tmp_path):
    write(tmp_path, {".wirecheck.toml": "min_confidence = 1\ndecorated_is_wired = false\n"})
    cfg = load_config(tmp_path)
    assert cfg.min_confidence == 1.0
    assert cfg.decorated_is_wired is False


# deps ---------------------------------------------------------------------------------
def test_declared_dependencies_from_many_formats(tmp_path):
    write(
        tmp_path,
        {
            "pyproject.toml": """
                [project]
                dependencies = ["Requests>=2", "PyYAML"]
                [project.optional-dependencies]
                dev = ["pytest"]
                [tool.poetry.dependencies]
                python = "^3.11"
                httpx = "^0.27"
            """,
            "requirements-dev.txt": "black==24.1\n# comment\n-e git+https://x/y.git#egg=mylib\n",
            "setup.cfg": "[options]\ninstall_requires =\n    click>=8\n",
        },
    )
    names = declared_distributions(tmp_path)
    assert {"requests", "pyyaml", "pytest", "httpx", "black", "mylib", "click"} <= names


@pytest.mark.parametrize("encoding", ["utf-16", "utf-16-be"])
def test_declared_dependencies_reads_utf16_requirements_and_includes(tmp_path, encoding):
    bom = b"\xff\xfe" if encoding == "utf-16" else b"\xfe\xff"
    main_bytes = "requests==2.32.0\n-r extra/dev.txt\n".encode("utf-16-le" if encoding == "utf-16" else "utf-16-be")
    extra_bytes = "pyyaml>=6.0\n".encode("utf-16-le" if encoding == "utf-16" else "utf-16-be")
    (tmp_path / "requirements.txt").write_bytes(bom + main_bytes)
    (tmp_path / "extra").mkdir()
    (tmp_path / "extra" / "dev.txt").write_bytes(bom + extra_bytes)
    assert declared_distributions(tmp_path) == {"requests", "pyyaml"}


@pytest.mark.parametrize("site", [".venv/Lib/site-packages", "venv/lib/python3.13/site-packages"])
def test_package_in_the_projects_own_venv_is_installed(tmp_path, monkeypatch, site):
    monkeypatch.delenv("VIRTUAL_ENV", raising=False)
    (tmp_path / site / "first_fake_pkg").mkdir(parents=True)
    (tmp_path / site / "second_fake_pkg.py").write_text("")
    (tmp_path / site / "third_fake_pkg-1.0.dist-info").mkdir()
    oracle = DependencyOracle(tmp_path, set())
    assert oracle.classify("first_fake_pkg") == oracle.classify("second_fake_pkg") != "unknown"
    assert oracle.classify("third_fake_pkg") == "unknown"


def test_staged_check_reads_utf16_requirements_and_includes(tmp_path):
    repo = Repo(tmp_path).write({"app/__init__.py": "", "app/a.py": "X = 1\n"})
    (tmp_path / "requirements.txt").write_bytes("-r dev.txt\r\nfirst_fake_pkg==1\r\n".encode("utf-16"))
    (tmp_path / "dev.txt").write_bytes("second_fake_pkg==1\r\n".encode("utf-16"))
    repo.commit()
    repo.write({"app/a.py": "import first_fake_pkg\nimport second_fake_pkg\nimport third_fake_pkg\n"})
    repo.git("add", "-A")
    (f,) = findings_for(repo.check(staged=True), "WC102")
    assert f.symbol == "third_fake_pkg"


def test_pixi_dependencies_from_pixi_toml(tmp_path):
    write(
        tmp_path,
        {
            "pixi.toml": """
                [dependencies]
                polars = "1.*"

                [pypi-dependencies]
                rich = "*"

                [feature.test.dependencies]
                pytest = "*"

                [feature.lint.pypi-dependencies]
                ruff = ">=0.6"
            """,
        },
    )
    names = declared_distributions(tmp_path)
    assert {"polars", "rich", "pytest", "ruff"} <= names
    assert "numpy" not in names


def test_pixi_dependencies_from_target_tables(tmp_path):
    write(
        tmp_path,
        {
            "pixi.toml": """
                [target.linux-64.dependencies]
                numpy = "*"

                [feature.gpu.target.linux-64.pypi-dependencies]
                cupy = "*"
            """,
        },
    )
    names = declared_distributions(tmp_path)
    assert {"numpy", "cupy"} <= names


def test_pixi_dependencies_from_host_and_build_tables(tmp_path):
    write(
        tmp_path,
        {
            "pixi.toml": """
                [host-dependencies]
                python = "3.12.*"

                [build-dependencies]
                cmake = "*"

                [package.run-dependencies]
                rich = "*"
            """,
        },
    )
    names = declared_distributions(tmp_path)
    assert {"python", "cmake", "rich"} <= names
    assert "numpy" not in names


def test_pixi_dependencies_from_pyproject_tool_pixi(tmp_path):
    write(
        tmp_path,
        {
            "pyproject.toml": """
                [tool.pixi.dependencies]
                polars = "1.*"

                [tool.pixi.pypi-dependencies]
                rich = "*"

                [tool.pixi.feature.gpu.dependencies]
                cupy = "*"
            """,
        },
    )
    names = declared_distributions(tmp_path)
    assert {"polars", "rich", "cupy"} <= names
    assert "numpy" not in names


def test_pixi_dependency_is_not_reported_as_undeclared(tmp_path):
    repo = Repo(tmp_path).write({"app/__init__.py": "", "pixi.toml": '[dependencies]\nfirst_fake_pkg = "1.*"\n'})
    repo.commit()
    repo.write({"app/a.py": "import first_fake_pkg\nimport second_fake_pkg\n"})
    repo.git("add", "-A")
    (f,) = findings_for(repo.check(staged=True), "WC102")
    assert f.symbol == "second_fake_pkg"


@pytest.mark.parametrize(("manifest", "prefix"), [("pyproject.toml", "tool.hatch."), ("hatch.toml", "")])
def test_hatch_dependencies_from_all_environments(tmp_path, manifest, prefix):
    write(
        tmp_path,
        {
            manifest: f"""
                [{prefix}envs.default]
                dependencies = ["Polars>=1", "Foo_Bar[extra]; python_version >= '3.11'"]
                [{prefix}envs.test]
                extra-dependencies = ["PyYAML", "helper @ https://example.invalid/helper.whl"]
                [{prefix}envs.docs]
                dependencies = ["sphinx"]
                [{prefix}envs.empty]
                dependencies = []
                [{prefix}envs.default.scripts]
                unrelated = "ignored-package"
            """,
        },
    )
    assert declared_distributions(tmp_path) == {"polars", "foo-bar", "pyyaml", "helper", "sphinx"}


def test_hatch_ignores_non_dependency_fields_and_invalid_shapes(tmp_path):
    write(
        tmp_path,
        {
            "hatch.toml": """
                [envs.default]
                dependencies = ["polars", 42]
                extra-dependencies = { not_a_dependency = "1" }
                [envs.docs]
                dependencies = "not-a-list"
                features = ["also-not-a-dependency"]
            """,
            "requirements.txt": "click",
        },
    )
    assert declared_distributions(tmp_path) == {"polars", "click"}


@pytest.mark.parametrize(
    ("standalone", "expected"),
    [
        ('[envs.test]\ndependencies = ["standalone"]', {"project-dep", "standalone"}),
        ("[envs]", {"project-dep"}),
        ('[build]\ndirectory = "dist"', {"project-dep", "embedded"}),
        ("[envs.default\ndependencies = [", {"project-dep"}),
    ],
)
def test_hatch_standalone_envs_shallow_override_embedded(tmp_path, standalone, expected):
    write(
        tmp_path,
        {
            "pyproject.toml": """
                [project]
                dependencies = ["project-dep"]
                [tool.hatch.envs.default]
                dependencies = ["embedded"]
            """,
            "hatch.toml": standalone,
        },
    )
    assert declared_distributions(tmp_path) == expected


def test_hatch_standalone_override_in_staged_tree(tmp_path):
    import subprocess

    from wirecheck.gitdiff import StagedTree

    write(
        tmp_path,
        {
            "pyproject.toml": '[tool.hatch.envs.default]\ndependencies = ["embedded"]',
            "hatch.toml": '[envs.test]\nextra-dependencies = ["standalone"]',
        },
    )
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    subprocess.run(["git", "-C", str(tmp_path), "add", "."], check=True)
    (tmp_path / "hatch.toml").write_text('[build]\ndirectory = "dist"')
    oracle = DependencyOracle(tmp_path, set(), staged_tree=StagedTree.load(tmp_path))
    assert oracle.declared == {"standalone"}


def test_hatch_stale_embedded_dependency_still_flagged_by_cli(tmp_path, capsys):
    write(
        tmp_path,
        {
            "pyproject.toml": '[tool.hatch.envs.default]\ndependencies = ["review-embed-stale-aaa"]',
            "hatch.toml": '[envs.default]\ndependencies = ["review-standalone-live-bbb"]',
            "example.py": "import review_embed_stale_aaa\nimport review_standalone_live_bbb\n",
        },
    )
    exit_code = cli.main(["check", "--root", str(tmp_path), "--files", "example.py", "--format", "json"])
    output = json.loads(capsys.readouterr().out)
    findings = [f for f in output["findings"] if f["rule"] == "WC102"]
    assert len(findings) == 1 and "review_embed_stale_aaa" in findings[0]["message"]
    assert exit_code == 1


def test_malformed_hatch_does_not_hide_other_manifests(tmp_path):
    write(tmp_path, {"hatch.toml": "[envs.default\ndependencies = [", "requirements.txt": "click"})
    assert declared_distributions(tmp_path) == {"click"}


@pytest.mark.parametrize(("manifest", "prefix"), [("pyproject.toml", "tool.hatch."), ("hatch.toml", "")])
def test_hatch_dependencies_in_staged_tree(tmp_path, manifest, prefix):
    import subprocess

    from wirecheck.gitdiff import StagedTree

    write(
        tmp_path,
        {
            manifest: f"""
                [{prefix}envs.default]
                dependencies = ["polars"]
                [{prefix}envs.test]
                extra-dependencies = ["duckdb"]
            """,
        },
    )
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    subprocess.run(["git", "-C", str(tmp_path), "add", "."], check=True)
    (tmp_path / manifest).write_text(f"[{prefix}envs.default]\ndependencies = ['unrelated']\n")
    oracle = DependencyOracle(tmp_path, set(), staged_tree=StagedTree.load(tmp_path))
    assert oracle.declared == {"polars", "duckdb"}


@pytest.mark.parametrize(
    ("manifest", "prefix"),
    [
        ("pyproject.toml", "tool.hatch."),
        ("hatch.toml", ""),
        ("service/hatch.toml", ""),
    ],
)
def test_hatch_declared_imports_pass_cli(tmp_path, capsys, manifest, prefix):
    write(
        tmp_path,
        {
            manifest: f"""
                [{prefix}envs.default]
                dependencies = ["wirecheck-hatch-declared-one"]
                [{prefix}envs.test]
                extra-dependencies = ["wirecheck-hatch-declared-two"]
            """,
            "service/example.py": """
                import wirecheck_hatch_declared_one
                import wirecheck_hatch_declared_two
                import wirecheck_hatch_missing
            """,
        },
    )
    exit_code = cli.main(["check", "--root", str(tmp_path), "--files", "service/example.py", "--format", "json"])
    output = json.loads(capsys.readouterr().out)
    findings = [f for f in output["findings"] if f["rule"] == "WC102"]
    assert len(findings) == 1 and "wirecheck_hatch_missing" in findings[0]["message"]
    assert exit_code == 1


def test_setup_cfg_inline_and_multiline_requirements(tmp_path):
    write(
        tmp_path,
        {
            "setup.cfg": """
                [options]
                install_requires = polars>=1
                tests_require = pytest
                [options.extras_require]
                docs = sphinx
                dev =
                    ruff>=0.6
                    helper @ https://example.org/a%20file.whl
                [tool:pytest]
                install_requires = unrelated
            """
        },
    )
    assert declared_distributions(tmp_path) == {"polars", "pytest", "sphinx", "ruff", "helper"}


def test_setup_py_requirements_behind_names(tmp_path):
    write(
        tmp_path,
        {
            "setup.py": """
                from setuptools import setup

                REQS = ["requests>=2", "PyYAML"]
                SETUP_REQS: tuple[str, ...] = ("cython",)
                DOCS = ["sphinx"]
                EXTRAS = {"docs": DOCS, "dev": DOCS + ["ruff"]}
                UNUSED = ["unrelated"]

                setup(
                    name="shop",
                    install_requires=REQS,
                    setup_requires=SETUP_REQS,
                    extras_require=EXTRAS,
                )
            """
        },
    )
    names = declared_distributions(tmp_path)
    assert {"requests", "pyyaml", "cython", "sphinx", "ruff"} <= names
    assert "unrelated" not in names


@pytest.mark.parametrize(
    "text",
    [
        'setup(install_requires=["polars>=1"], setup_requires=["cython"])\n',
        'setup(\n    setup_requires=["cython"],\n    install_requires=["polars>=1"] + unknown(),\n)\n',
        'print "Python 2"\nsetup(install_requires=["polars>=1"], setup_requires=["cython"])\n',
    ],
)
def test_setup_py_requirements_written_in_the_call(tmp_path, text):
    write(tmp_path, {"setup.py": text})
    assert {"polars", "cython"} <= declared_distributions(tmp_path)


def test_setup_py_name_that_refers_to_itself_does_not_loop(tmp_path):
    write(tmp_path, {"setup.py": 'REQS = ["click"]\nREQS = REQS + ["attrs"]\nsetup(install_requires=REQS)\n'})
    assert {"click", "attrs"} <= declared_distributions(tmp_path)


def test_bad_setup_cfg_does_not_hide_other_manifests(tmp_path):
    write(tmp_path, {"setup.cfg": "[options\ninstall_requires = polars", "requirements.txt": "click"})
    assert declared_distributions(tmp_path) == {"click"}


def test_requirements_follows_r_and_requirement_includes(tmp_path):
    write(
        tmp_path,
        {
            "requirements.txt": """
                -r deps/base.txt  # core deps
                --requirement deps/extra.txt
                --requirement=deps/pinned.txt
                -r deps/missing.txt
                -r ../outside.txt
                -r "deps/quoted.txt"
            """,
            "deps/base.txt": "polars\n-r nested/sub.txt\n",
            "deps/nested/sub.txt": "duckdb\n-r ../base.txt\n",
            "deps/extra.txt": "httpx\n",
            "deps/pinned.txt": "click==8.1.0\n",
            "deps/quoted.txt": "pyyaml\n",
        },
    )
    outside = tmp_path.parent / "outside.txt"
    outside.write_text("should_not_be_read\n")
    try:
        names = declared_distributions(tmp_path)
    finally:
        outside.unlink(missing_ok=True)
    assert {"polars", "duckdb", "httpx", "click", "pyyaml"} <= names
    assert "should-not-be-read" not in names


def test_requirements_include_without_a_known_extension(tmp_path):
    # pip reads `-r deps/base` whatever the name, so its lines count as declared.
    write(
        tmp_path,
        {
            "requirements.txt": "-r deps/base\n-r deps/base.reqs\n-r pyproject.toml\n",
            "deps/base": "polars\n-r nested/extra\n",
            "deps/base.reqs": "httpx\n",
            "deps/nested/extra": "duckdb\n",
            "pyproject.toml": '[project]\nname = "shop"\ndependencies = ["attrs>=23"]\n',
        },
    )
    names = declared_distributions(tmp_path)
    assert {"polars", "httpx", "duckdb", "attrs"} <= names
    assert "shop" not in names


def test_requirements_include_in_staged_tree(tmp_path):
    import subprocess

    from wirecheck.gitdiff import StagedTree

    write(
        tmp_path,
        {
            "requirements.txt": "-r deps/base.txt\n--requirement deps/missing.txt\n-r ../outside.txt\n",
            "deps/base.txt": "polars\n-r loop.txt\n",
            "deps/loop.txt": "duckdb\n-r base.txt\n",
        },
    )
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    subprocess.run(["git", "-C", str(tmp_path), "add", "."], check=True)
    # Remove working-tree files to prove reads come from the git index.
    (tmp_path / "deps" / "base.txt").unlink()
    (tmp_path / "deps" / "loop.txt").unlink()
    oracle = DependencyOracle(tmp_path, set(), staged_tree=StagedTree.load(tmp_path))
    assert {"polars", "duckdb"} <= oracle.declared


def test_requirements_include_without_extension_in_staged_tree(tmp_path):
    import subprocess

    from wirecheck.gitdiff import StagedTree

    write(
        tmp_path,
        {
            "requirements.txt": "-r deps/base\n",
            "deps/base": "polars\n-r nested/extra\n",
            "deps/nested/extra": "duckdb\n",
        },
    )
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    subprocess.run(["git", "-C", str(tmp_path), "add", "."], check=True)
    # Remove working-tree files to prove reads come from the git index.
    (tmp_path / "deps" / "base").unlink()
    (tmp_path / "deps" / "nested" / "extra").unlink()
    oracle = DependencyOracle(tmp_path, set(), staged_tree=StagedTree.load(tmp_path))
    assert {"polars", "duckdb"} <= oracle.declared


_SETUPTOOLS_DYNAMIC = {
    "pyproject.toml": """
        [project]
        name = "shop"
        dynamic = ["dependencies", "optional-dependencies"]

        [tool.setuptools.dynamic]
        dependencies = {file = ["deps/base.txt", "deps/extra"]}

        [tool.setuptools.dynamic.optional-dependencies]
        dev = {file = "deps/dev.txt"}
    """,
    "deps/base.txt": "polars>=1\n-r nested.txt\n",
    "deps/nested.txt": "httpx\n",
    "deps/extra": "duckdb\n",
    "deps/dev.txt": "black\n",
    "deps/unlisted.txt": "should_not_be_read\n",
}


def test_setuptools_dynamic_dependency_files(tmp_path):
    write(tmp_path, _SETUPTOOLS_DYNAMIC)
    assert declared_distributions(tmp_path) == {"polars", "httpx", "duckdb", "black"}


@pytest.mark.parametrize(
    "table",
    [
        'dependencies = {file = "../outside.txt"}',
        'dependencies = {file = ["missing.txt", 3]}',
        "dependencies = {file = 3}",
        'dependencies = {attr = "shop.DEPS"}',
        "dependencies = 3",
        "optional-dependencies = 3",
        "optional-dependencies = {dev = 3}",
    ],
)
def test_setuptools_dynamic_table_without_a_readable_file(tmp_path, table):
    root = tmp_path / "repo"
    write(tmp_path, {"outside.txt": "should_not_be_read\n"})
    write(root, {"pyproject.toml": f"[project]\ndependencies = ['click']\n[tool.setuptools.dynamic]\n{table}\n"})
    assert declared_distributions(root) == {"click"}


@pytest.mark.parametrize("folder", ["", "packages/shop/"])
@pytest.mark.parametrize("staged", [False, True])
def test_wc102_setuptools_dynamic_dependencies_are_declared(tmp_path, folder, staged):
    files = {"app/__init__.py": "", "app/a.py": "X = 1\n"}
    for path, text in _SETUPTOOLS_DYNAMIC.items():
        files[folder + path] = text.replace("polars", "first_fake_pkg").replace("duckdb", "second_fake_pkg")
    repo = Repo(tmp_path).write(files).commit()
    repo.write({"app/a.py": "import first_fake_pkg\nimport second_fake_pkg\nimport third_fake_pkg\n"})
    repo.git("add", "-A")
    if staged:  # the files must come from the git index
        repo.delete(folder + "deps/base.txt", folder + "deps/extra")
    (f,) = findings_for(repo.check(staged=staged), "WC102")
    assert f.symbol == "third_fake_pkg"


@pytest.mark.parametrize(
    "import_statement",
    [
        "import mathutils",
        "import nuke",
        "import FreeCAD",
        "import qgis.core",
        "import arcpy",
        "import sublime",
        "import vim",
        "import xbmcgui",
    ],
)
def test_wc102_silent_for_host_supplied_modules(tmp_path, import_statement):
    repo = _python_project(tmp_path).write({"app/api.py": f"{import_statement}\n"})
    assert not findings_for(repo.check(), "WC102")


def test_wc102_reports_near_miss_for_host_supplied_module(tmp_path):
    repo = _python_project(tmp_path).write({"app/api.py": "import qgis_helper\n"})
    (f,) = findings_for(repo.check(), "WC102")
    assert "qgis_helper" in f.message


def test_wc102_warns_for_dev_dependency_imported_by_application_code(tmp_path):
    repo = (
        Repo(tmp_path)
        .write(
            {
                "pyproject.toml": """
                    [project]
                    name = "app"
                    dependencies = []

                    [dependency-groups]
                    dev = ["pytest"]
                """,
                "app/__init__.py": "",
            }
        )
        .commit()
    )

    # Add application code AFTER the baseline commit.
    repo.write({"app/pay.py": "import pytest\n"})

    (f,) = findings_for(repo.check(), "WC102")
    assert f.severity.value == "warning"
    assert "pytest" in f.message


def test_wc102_runtime_dependency_wins_over_similarly_named_dev_dependency(tmp_path):
    repo = (
        Repo(tmp_path)
        .write(
            {
                "pyproject.toml": """
                    [project]
                    name = "app"
                    dependencies = ["requests", "pydantic"]

                    [dependency-groups]
                    dev = ["requests-mock", "pydantic-factories"]
                """,
                "app/__init__.py": "",
            }
        )
        .commit()
    )

    repo.write(
        {
            "app/pay.py": """
                import requests
                import pydantic
            """
        }
    )

    assert not findings_for(repo.check(), "WC102")


def test_wc102_runtime_requirements_file_wins_over_dev_group(tmp_path):
    repo = (
        Repo(tmp_path)
        .write(
            {
                "pyproject.toml": """
                    [project]
                    name = "app"

                    [dependency-groups]
                    dev = ["flask"]
                """,
                "requirements.txt": "flask>=3.0\n",
                "app/__init__.py": "",
            }
        )
        .commit()
    )

    repo.write({"app/pay.py": "import flask\n"})

    assert not findings_for(repo.check(), "WC102")


_DEV_FLASK = '[project]\nname = "app"\ndependencies = []\n[dependency-groups]\ndev = ["flask"]\n'


@pytest.mark.parametrize(
    ("files", "package"),
    [
        ({"pyproject.toml": _DEV_FLASK, "requirements-prod.txt": "flask\n"}, "flask"),
        ({"pyproject.toml": _DEV_FLASK, "environment.yml": "dependencies:\n  - flask\n"}, "flask"),
        ({"pyproject.toml": _DEV_FLASK, "pixi.toml": '[dependencies]\nflask = "*"\n'}, "flask"),
        # the runtime dependencies are not in this file
        ({"pyproject.toml": '[dependency-groups]\ndev = ["flask"]\n'}, "flask"),
        ({"pyproject.toml": _DEV_FLASK.replace("dependencies = []", 'dynamic = ["dependencies"]')}, "flask"),
        # a similar name in `dev` says nothing about the package itself
        ({"pyproject.toml": _DEV_FLASK.replace("= []", '= ["redis"]').replace("flask", "django-redis")}, "redis"),
        (
            {"pyproject.toml": _DEV_FLASK.replace("= []", '= ["psycopg2-binary"]').replace("flask", "psycopg2")},
            "psycopg2",
        ),
    ],
)
def test_wc102_any_other_declaration_wins_over_the_dev_group(tmp_path, files, package):
    repo = Repo(tmp_path).write({**files, "app/__init__.py": ""}).commit()
    repo.write({"app/pay.py": f"import {package}\n"})
    assert not findings_for(repo.check(), "WC102")


def test_wc102_allows_dev_dependency_imported_only_for_type_checking(tmp_path):
    repo = (
        Repo(tmp_path)
        .write(
            {
                "pyproject.toml": """
                    [project]
                    name = "app"

                    [dependency-groups]
                    dev = ["pytest"]
                """,
                "app/__init__.py": "",
            }
        )
        .commit()
    )

    repo.write(
        {
            "app/pay.py": """
                from typing import TYPE_CHECKING

                if TYPE_CHECKING:
                    import pytest
            """
        }
    )

    assert not findings_for(repo.check(), "WC102")


def test_wc102_warns_for_dependency_included_from_dev_group(tmp_path):
    repo = (
        Repo(tmp_path)
        .write(
            {
                "pyproject.toml": """
                    [project]
                    name = "app"

                    [dependency-groups]
                    lint = ["ruff"]
                    dev = [
                        "pytest",
                        {include-group = "lint"},
                    ]
                """,
                "app/__init__.py": "",
            }
        )
        .commit()
    )

    repo.write({"app/pay.py": "import ruff\n"})

    (f,) = findings_for(repo.check(), "WC102")
    assert f.severity.value == "warning"
    assert "ruff" in f.message


def test_wc102_allows_dev_dependency_imported_by_test_code(tmp_path):
    repo = (
        Repo(tmp_path)
        .write(
            {
                "pyproject.toml": """
                    [project]
                    name = "app"

                    [dependency-groups]
                    dev = ["pytest"]
                """,
                "app/__init__.py": "",
            }
        )
        .commit()
    )

    repo.write({"tests/test_pay.py": "import pytest\n"})

    assert not findings_for(repo.check(), "WC102")


def test_wc102_allows_dependency_also_in_nested_runtime_requirements(tmp_path):
    repo = (
        Repo(tmp_path)
        .write(
            {
                "pyproject.toml": """
                    [project]
                    name = "app"

                    [dependency-groups]
                    dev = ["flask"]
                """,
                "requirements/prod.txt": "flask>=3.0\n",
                "app/__init__.py": "",
            }
        )
        .commit()
    )

    repo.write({"app/pay.py": "import flask\n"})

    assert not findings_for(repo.check(), "WC102")


def test_wc102_allows_dependency_also_in_pipfile_packages(tmp_path):
    repo = (
        Repo(tmp_path)
        .write(
            {
                "pyproject.toml": """
                    [project]
                    name = "app"

                    [dependency-groups]
                    dev = ["flask"]
                """,
                "Pipfile": """
                    [packages]
                    flask = "*"
                """,
                "app/__init__.py": "",
            }
        )
        .commit()
    )

    repo.write({"app/pay.py": "import flask\n"})

    assert not findings_for(repo.check(), "WC102")


def test_wc102_allows_dependency_also_in_non_dev_dependency_group(tmp_path):
    repo = (
        Repo(tmp_path)
        .write(
            {
                "pyproject.toml": """
                    [project]
                    name = "app"

                    [dependency-groups]
                    dev = ["flask"]
                    web = ["flask"]
                """,
                "app/__init__.py": "",
            }
        )
        .commit()
    )

    repo.write({"app/pay.py": "import flask\n"})

    assert not findings_for(repo.check(), "WC102")


@pytest.mark.parametrize(
    "pyproject",
    [
        """
        [project]
        name = "app"
        optional-dependencies = 3

        [dependency-groups]
        dev = ["pytest"]
        """,
        """
        [project]
        name = "app"

        [dependency-groups]
        dev = ["pytest"]

        [tool.poetry]
        extras = ["a"]
        """,
    ],
)
def test_wc102_ignores_invalid_optional_dependency_types(tmp_path, pyproject):
    repo = (
        Repo(tmp_path)
        .write(
            {
                "pyproject.toml": pyproject,
                "app/__init__.py": "",
            }
        )
        .commit()
    )

    repo.write({"app/pay.py": "import pytest\n"})

    assert findings_for(repo.check(), "WC102")


@pytest.mark.parametrize(
    "path",
    [
        "noxfile.py",
        "conftest.py",
        "docs/conf.py",
        "scripts/task.py",
    ],
)
def test_wc102_allows_dev_dependency_in_tooling_files(tmp_path, path):
    repo = (
        Repo(tmp_path)
        .write(
            {
                "pyproject.toml": """
                    [project]
                    name = "app"

                    [dependency-groups]
                    dev = ["pytest"]
                """,
                "app/__init__.py": "",
            }
        )
        .commit()
    )

    repo.write({path: "import pytest\n"})

    assert not findings_for(repo.check(), "WC102")


def test_wc102_allows_optional_dependency_imported_by_application_code(tmp_path):
    repo = (
        Repo(tmp_path)
        .write(
            {
                "pyproject.toml": """
                    [project]
                    name = "app"

                    [project.optional-dependencies]
                    testing = ["pytest"]
                """,
                "app/__init__.py": "",
            }
        )
        .commit()
    )

    repo.write({"app/pay.py": "import pytest\n"})

    assert not findings_for(repo.check(), "WC102")


def test_wc102_allows_runtime_dependency_also_in_dev_group(tmp_path):
    repo = (
        Repo(tmp_path)
        .write(
            {
                "pyproject.toml": """
                    [project]
                    name = "app"
                    dependencies = ["pytest"]

                    [dependency-groups]
                    dev = ["pytest"]
                """,
                "app/__init__.py": "",
            }
        )
        .commit()
    )

    repo.write({"app/pay.py": "import pytest\n"})

    assert not findings_for(repo.check(), "WC102")


def test_dependency_classification(tmp_path):
    write(tmp_path, {"requirements.txt": "pyyaml\nscikit-learn\n"})
    oracle = DependencyOracle(tmp_path, {"myproj"})
    assert oracle.classify("json") == "stdlib"
    assert oracle.classify("myproj") == "project"
    assert oracle.classify("yaml") == "declared"
    assert oracle.classify("sklearn") == "declared"
    assert oracle.classify("surely_not_a_real_pkg_123") == "unknown"
    assert normalise("Foo_Bar.baz") == "foo-bar-baz"


def test_stdlib_modules_of_a_newer_python_are_stdlib(tmp_path, monkeypatch):
    # As on Python 3.13, whichever version runs the tests.
    newer = {"annotationlib", "compression", "profiling"}
    monkeypatch.setattr(sys, "stdlib_module_names", sys.stdlib_module_names - newer)
    oracle = DependencyOracle(tmp_path, set())
    assert {oracle.classify(name) for name in newer} == {"stdlib"}
    assert oracle.classify("annotationlibs") == "unknown"


def test_wc102_newer_stdlib_import_is_silent_and_a_made_up_one_is_not(tmp_path, monkeypatch):
    monkeypatch.setattr(sys, "stdlib_module_names", sys.stdlib_module_names - {"annotationlib", "compression"})
    repo = Repo(tmp_path).write({"app/__init__.py": "", "app/a.py": "import sys\n"}).commit()
    repo.write(
        {
            "app/a.py": """
                import sys

                if sys.version_info >= (3, 14):
                    import annotationlib
                    from compression import zstd
                    import annotationtools_not_real
            """
        }
    )
    (f,) = findings_for(repo.check(), "WC102")
    assert f.severity.value == "error" and f.symbol == "annotationtools_not_real"


def test_conda_channel_prefix_is_declared(tmp_path):
    write(
        tmp_path,
        {
            "environment.yml": """
                name: demo
                channels:
                  - conda-forge
                dependencies:
                  - conda-forge::polars=1.0
                  - pip:
                    - requests
                """,
        },
    )
    names = declared_distributions(tmp_path)
    assert "polars" in names
    assert "requests" in names
    assert "conda-forge" not in names


def test_conda_dependencies_key_with_comment_is_declared(tmp_path):
    write(
        tmp_path,
        {
            "environment.yml": """
                name: demo
                channels:
                  - conda-forge
                dependencies:  # core
                  - conda-forge::polars=1.0
                  - pip:
                    - requests
                """,
        },
    )
    names = declared_distributions(tmp_path)
    assert "polars" in names
    assert "requests" in names
    assert "conda-forge" not in names


@pytest.mark.parametrize(
    ("path", "text", "expected"),
    [
        ("Dockerfile", "RUN pip install orjson\n", {"orjson"}),
        ("Dockerfile.dev", 'RUN uv pip install "Some_Pkg[cli]>=1,<2" other.pkg==2\n', {"some-pkg", "other-pkg"}),
        (".github/workflows/ci.yml", "steps:\n  - run: pip install some_pkg\n", {"some-pkg"}),
        (
            ".github/workflows/test.yml",
            "- run: |\n    uv pip install first\n    pip install second\n",
            {"first", "second"},
        ),
        ("Makefile", "setup:\n\t@uv pip install some-pkg\n", {"some-pkg"}),
        ("Dockerfile", "RUN pip install first \\\n second && echo ignored\n", {"first", "second"}),
        ("Dockerfile", "RUN pip install first --unknown maybe\n", {"first"}),
        (".github/workflows/folded.yml", "- run: >\n    uv pip install\n    third\n", {"third"}),
    ],
)
def test_install_commands_declare_packages(tmp_path, path, text, expected):
    write(tmp_path, {path: text})
    assert declared_distributions(tmp_path) == expected


@pytest.mark.parametrize(
    "args",
    [
        "--no-cache-dir --upgrade --index-url https://example.invalid --trusted-host mirror --target dest",
        "-r deps.in --requirement=other.in -c pins -e local --find-links links",
        "--report report.json --cert ca.pem --log build.log --extra-index-url=https://example.invalid",
        "local.tar pkg.tgz local.tar.bz2 pkg.tar.xz -rdeps.in -Uq --system --no-deps",
        ". ../pkg /tmp/pkg sub/local local.whl https://example.invalid/pkg git+https://example.invalid/repo",
        "$PKG ${{ matrix.package }} $(PACKAGES) prefix-$VERSION",
    ],
)
def test_install_commands_skip_non_packages(tmp_path, args):
    write(tmp_path, {"Dockerfile": f"RUN pip install {args} literal_pkg # not_this\n", "deps.in": "indirect\n"})
    assert declared_distributions(tmp_path) == {"literal-pkg"}


def test_install_commands_ignore_near_misses(tmp_path):
    repo = (
        Repo(tmp_path)
        .write(
            {
                "Dockerfile": (
                    "# RUN pip install comment\nRUN echo pip install echo_arg\nRUN pip uninstall removed\n"
                    "RUN python -m pip install indirect\nRUN pip install 'unfinished\n"
                    "RUN pip install local_name @ file:///srv/path\n"
                ),
                "Makefile": "EXAMPLE = pip install variable\ncheck:\n\techo 'pip install quoted'\n",
                ".github/workflows/test.yml": "name: pip install title\n- run: echo pip install echoed\n",
                ".github/workflows/test.yaml": "run: pip install wrong_extension\n",
                ".github/workflows/folded.yml": "run: >\n  echo\n  pip install text\n",
                ".github/workflows/sub/test.yml": "run: pip install nested\n",
                "docs/Dockerfile": "RUN pip install example\n",
                "Makefile.dev": "setup:\n\tpip install other\n",
            },
        )
        .commit()
    )
    assert not declared_distributions(tmp_path)
    assert not declared_at(repo.root, "HEAD")


@pytest.mark.parametrize("staged", [False, True])
def test_install_commands_wc102_and_revision(tmp_path, staged):
    installs = {
        "Dockerfile.ci": "RUN pip install docker_fake_pkg\n",
        ".github/workflows/setup.yml": "run: uv pip install workflow_fake_pkg\n",
        "Makefile": "setup:\n\tpip install make_fake_pkg\n",
    }
    repo = Repo(tmp_path).write({"app/__init__.py": "", "app/a.py": "", **installs}).commit()
    repo.write(
        {
            "app/a.py": "import docker_fake_pkg\nimport workflow_fake_pkg\nimport make_fake_pkg\nimport missing_fake_pkg\n"
        }
    )
    repo.git("add", "-A")
    if staged:
        repo.delete(*installs)
    (finding,) = findings_for(repo.check(staged=staged), "WC102")
    assert finding.symbol == "missing_fake_pkg"
    assert declared_at(tmp_path, "HEAD") == {"docker-fake-pkg", "workflow-fake-pkg", "make-fake-pkg"}


@pytest.mark.parametrize("staged", [False, True])
def test_install_commands_do_not_hide_unrelated_imports(tmp_path, staged):
    files = {
        "Dockerfile.requirements.txt": (
            "RUN pip install actual_pkg 2> error_log\n"
            "RUN pip install actual_pkg |& tee build_log\n"
            "RUN pip install planned_pkg --dry-run\n"
        ),
        "Makefile": "install:\n\tpip install actual_pkg $(call extra, $(MODE) variable_pkg )\n",
        ".github/workflows/ci.yml": "run: |\n  cat <<EOF\n  pip install example_pkg\n  EOF\n",
    }
    repo = Repo(tmp_path).write({"app/__init__.py": "", **files}).commit()
    assert declared_distributions(tmp_path) == {"actual-pkg"}
    missing = {"error_log", "build_log", "planned_pkg", "variable_pkg", "example_pkg"}
    repo.write({"app/main.py": "import actual_pkg\n" + "".join(f"import {name}\n" for name in sorted(missing))})
    repo.git("add", "-A")
    if staged:
        repo.delete(*files)
    assert {f.symbol for f in findings_for(repo.check(staged=staged), "WC102")} == missing
    assert declared_at(tmp_path, "HEAD") == {"actual-pkg"}


def test_tox_ini_dependencies_factors_and_includes_are_declared(tmp_path):
    write(
        tmp_path,
        {
            "tox.ini": """
                [base]
                deps =
                    attrs>=23

                [testenv]
                deps =
                    {[base]deps}
                    pytest>=8
                    py312: requests>=2
                    py311,py312: httpx>=0.27
                    !py310: polars
                    py{313,314}: duckdb
                    {lint,docs}: mkdocs
                    -r deps/extra.txt
                    -r{toxinidir}/deps/more
                    -c constraints.txt
                    .

                [testenv:lint]
                deps =
                    ruff>=0.6
                """,
            "deps/extra.txt": "click>=8\n",
            "deps/more": "pyyaml>=6\n",
        },
    )
    names = declared_distributions(tmp_path)
    assert {"attrs", "pytest", "requests", "httpx", "polars", "click", "pyyaml", "ruff"} <= names
    assert {"duckdb", "mkdocs"} <= names
    assert "constraints-txt" not in names
    assert not {"py", "py312"} & names


def test_noxfile_install_dependencies_and_includes_are_declared(tmp_path):
    write(
        tmp_path,
        {
            "noxfile.py": """
                import nox

                EXTRA = ["polars>=1", "duckdb"]

                @nox.session
                def tests(session):
                    session.install(".")
                    session.install("-e", ".[dev]")
                    session.install("-e", "packages/localpkg")
                    session.install("-c", "constraints.txt", "requests>=2")
                    session.install("httpx", *EXTRA)
                    session.install("-r", "deps/dev.txt")
                    session.install("--requirement=deps/pinned")
                    session.install("--upgrade", "click>=8")
                """,
            "deps/dev.txt": "pytest>=8\n",
            "deps/pinned": "pyyaml>=6\n",
        },
    )
    names = declared_distributions(tmp_path)
    assert {"requests", "httpx", "polars", "duckdb", "pytest", "pyyaml", "click"} <= names
    assert "constraints-txt" not in names
    assert "localpkg" not in names
    assert "upgrade" not in names


@pytest.mark.parametrize("staged", [False, True])
def test_wc102_tox_and_nox_declared_imports_pass_check(tmp_path, staged):
    repo = (
        Repo(tmp_path)
        .write(
            {
                "app/__init__.py": "",
                "app/a.py": "X = 1\n",
                "tox.ini": "[testenv]\ndeps =\n    py312: first_fake_pkg>=1\n    -r deps/tox.txt\n",
                "deps/tox.txt": "second_fake_pkg\n",
                "noxfile.py": 'def tests(session):\n    session.install(".", "-e", ".", "third_fake_pkg")\n',
            }
        )
        .commit()
    )
    repo.write(
        {
            "app/a.py": (
                "import first_fake_pkg\nimport second_fake_pkg\nimport third_fake_pkg\nimport fourth_missing_pkg\n"
            )
        }
    )
    repo.git("add", "-A")
    if staged:
        repo.delete("tox.ini", "deps/tox.txt", "noxfile.py")
    (f,) = findings_for(repo.check(staged=staged), "WC102")
    assert f.symbol == "fourth_missing_pkg"


@pytest.mark.parametrize(
    "filename",
    ["environment-dev.yml", "environment-cpu.yaml", "environment_test.yml", "conda.yml", "conda-env.yaml"],
)
def test_conda_extra_filenames_are_declared(tmp_path, filename):
    write(
        tmp_path,
        {
            filename: """
                name: dev
                channels:
                  - conda-forge
                dependencies:
                  - polars=1.0
                  - pip:
                    - httpx>=0.27
                """,
        },
    )
    names = declared_distributions(tmp_path)
    assert {"polars", "httpx"} <= names
    assert "conda-forge" not in names


def test_conda_lists_without_indentation_are_declared(tmp_path):
    write(
        tmp_path,
        {
            "environment.yml": """
                channels:
                - conda-forge
                dependencies:
                - numpy=1.2
                - pip:
                  - httpx
                """,
        },
    )
    names = declared_distributions(tmp_path)
    assert {"numpy", "httpx"} <= names
    assert "conda-forge" not in names


def test_conda_short_form_dependencies_are_declared(tmp_path):
    write(
        tmp_path,
        {
            "environment-dev.yml": """
                name: demo
                channels: [conda-forge, defaults]
                dependencies: [python, "requests[socks]>=2.0,<3.0", conda-forge::polars=1.0]  # inline
                """,
            "environment-extra.yaml": """
                dependencies: [
                  httpx>=0.27,
                  'pyyaml',
                ]
                """,
            "conda.yml": """
                dependencies:
                  - pip: [click>=8, "attrs"]
                """,
        },
    )
    names = declared_distributions(tmp_path)
    assert {"python", "requests", "polars", "httpx", "pyyaml", "click", "attrs"} <= names
    assert "conda-forge" not in names
    assert "defaults" not in names


@pytest.mark.parametrize("staged", [False, True])
def test_wc102_conda_variant_filename_and_short_form_pass_check(tmp_path, staged):
    repo = (
        Repo(tmp_path)
        .write(
            {
                "app/__init__.py": "",
                "app/a.py": "X = 1\n",
                "services/ml/environment-dev.yml": "dependencies: [python, first_fake_pkg, second_fake_pkg=1.0]\n",
            }
        )
        .commit()
    )
    repo.write({"app/a.py": "import first_fake_pkg\nimport second_fake_pkg\nimport third_fake_pkg\n"})
    repo.git("add", "-A")
    if staged:
        repo.delete("services/ml/environment-dev.yml")
    (f,) = findings_for(repo.check(staged=staged), "WC102")
    assert f.symbol == "third_fake_pkg"


def test_requirements_local_folders_read_manifest_or_folder_name(tmp_path):
    root = tmp_path / "repo"
    outside = tmp_path / "outside"
    write(
        outside,
        {"pyproject.toml": '[project]\nname = "should-not-be-read"\n'},
    )
    write(
        root,
        {
            "requirements.txt": """
                ./libs/paylib
                -e ./libs/cfg_pkg
                --editable=./libs/poetry_pkg
                ./libs/bare_pkg
                ./libs/extra_pkg[dev]
                ./libs/marker_pkg; python_version >= "3.11"
                -e ../outside
                -e .
                ./libs/missing_dir
                ./wheels/pkg-1.0.whl
                -e git+https://example.invalid/repo.git#egg=vcs_pkg
                https://example.invalid/file.whl
                requests>=2.0
            """,
            "libs/paylib/pyproject.toml": '[project]\nname = "pay_core"\n',
            "libs/cfg_pkg/setup.cfg": "[metadata]\nname = cfg_dist\n",
            "libs/poetry_pkg/pyproject.toml": '[tool.poetry]\nname = "poetry_dist"\n',
            "libs/bare_pkg/README.md": "no package manifest\n",
            "libs/extra_pkg/pyproject.toml": '[project]\nname = "extra_dist"\n',
            "libs/marker_pkg/pyproject.toml": '[project]\nname = "marker_dist"\n',
            "wheels/pkg-1.0.whl": "",
            "pyproject.toml": '[project]\nname = "root_pkg"\n',
        },
    )
    names = declared_distributions(root)
    assert {
        "pay-core",
        "cfg-dist",
        "poetry-dist",
        "bare-pkg",
        "extra-dist",
        "marker-dist",
        "vcs-pkg",
        "requests",
    } <= names
    assert "should-not-be-read" not in names
    assert "outside" not in names
    assert "root-pkg" not in names
    assert "missing-dir" not in names
    assert "pkg-1-0-whl" not in names


def test_requirements_local_relative_parent_inside_repo_is_followed(tmp_path):
    write(
        tmp_path,
        {
            "services/api/requirements.txt": "-e ../../libs/shared\n",
            "libs/shared/pyproject.toml": '[project]\nname = "shared_lib"\n',
        },
    )
    oracle = DependencyOracle(tmp_path, set(), manifest_dirs=["services/api"])
    assert "shared-lib" in oracle.declared


@pytest.mark.parametrize("staged", [False, True])
def test_wc102_local_folder_in_requirements_passes_check(tmp_path, staged):
    root = tmp_path / "repo"
    write(
        tmp_path / "outside_fake",
        {"pyproject.toml": '[project]\nname = "outside_fake"\n'},
    )
    repo = (
        Repo(root)
        .write(
            {
                "app/__init__.py": "",
                "app/a.py": "X = 1\n",
                "requirements.txt": "./libs/first_dir\n-e ./libs/second_fake_pkg\n-e ../outside_fake\n",
                "libs/first_dir/pyproject.toml": '[project]\nname = "first_fake_pkg"\n',
                "libs/second_fake_pkg/README.md": "fallback to folder name\n",
            }
        )
        .commit()
    )
    repo.write({"app/a.py": "import first_fake_pkg\nimport second_fake_pkg\nimport outside_fake\n"})
    repo.git("add", "-A")
    if staged:
        repo.delete("libs/first_dir/pyproject.toml", "libs/second_fake_pkg/README.md")
    (f,) = findings_for(repo.check(staged=staged), "WC102")
    assert f.symbol == "outside_fake"


@pytest.mark.parametrize("staged", [False, True])
def test_wc102_local_folder_named_in_setup_py(tmp_path, staged):
    setup = 'from setuptools import setup\n\nsetup(name="named_fake_pkg", version="1")\n'
    files = {"app/__init__.py": "", "requirements.txt": "./libs/folder\n", "libs/folder/setup.py": setup}
    repo = Repo(tmp_path).write(files).commit()
    repo.write({"app/a.py": "import named_fake_pkg\n"})
    repo.git("add", "-A")
    assert not findings_for(repo.check(staged=staged), "WC102")


@pytest.mark.parametrize(
    "module, dist",
    [
        ("bson", "pymongo"),
        ("gridfs", "pymongo"),
        ("win32con", "pywin32"),
        ("win32gui", "pywin32"),
        ("win32com", "pywin32"),
        ("pythoncom", "pywin32"),
        ("pywintypes", "pywin32"),
        ("Cryptodome", "pycryptodomex"),
        ("cv2", "opencv-contrib-python-headless"),
        ("imblearn", "imbalanced-learn"),
        ("skopt", "scikit-optimize"),
        ("community", "python-louvain"),
        ("pywt", "PyWavelets"),
        ("pylab", "matplotlib"),
        ("pyximport", "cython"),
        ("pynvml", "nvidia-ml-py"),
        ("cpuinfo", "py-cpuinfo"),
        ("wx", "wxPython"),
        ("AppKit", "pyobjc"),
        ("AppKit", "pyobjc-framework-Cocoa"),
        ("board", "adafruit-blinka"),
        ("bluetooth", "pybluez"),
        ("memcache", "python-memcached"),
        ("telebot", "pyTelegramBotAPI"),
        ("playhouse", "peewee"),
        ("grpc_tools", "grpcio-tools"),
        ("grpc_status", "grpcio-status"),
        ("skbio", "scikit-bio"),
        ("sksurv", "scikit-survival"),
        ("piptools", "pip-tools"),
        ("odf", "odfpy"),
        ("past", "future"),
        ("osgeo", "gdal"),
        ("pwn", "pwntools"),
        ("shapefile", "pyshp"),
        ("whisper", "openai-whisper"),
        ("talib", "ta-lib"),
        ("airflow", "apache-airflow"),
        ("airflow", "apache-airflow-core"),
        ("win32file", "pywin32"),
        ("win32event", "pywin32"),
        ("win32process", "pywin32"),
        ("win32service", "pywin32"),
    ],
)
def test_import_name_that_differs_from_the_package_is_declared(tmp_path, module, dist):
    write(tmp_path, {"requirements.txt": f"{dist}\n"})
    assert DependencyOracle(tmp_path, set()).classify(module) == "declared"
    write(tmp_path, {"requirements.txt": "requests\n"})
    assert DependencyOracle(tmp_path, set()).classify(module) != "declared"


def test_wc102_setup_py_allows_setuptools_pkg_resources_and_wheel_only(tmp_path):
    repo = Repo(tmp_path).write({"app/__init__.py": "", "requirements.txt": "click\n"}).commit()
    repo.write(
        {
            "setup.py": "import pkg_resources\nimport wheel\nfrom setuptools import setup\n\nsetup(name='demo')\n",
            "packages/sub/setup.py": "from setuptools import setup\n\nsetup(name='sub')\n",
        }
    )
    assert findings_for(repo.check(), "WC102") == []

    repo.write(
        {
            "setup.py": (
                "import pkg_resources\nimport wheel\nfrom setuptools import setup\n"
                "import missing_build_helper\n\nsetup(name='demo')\n"
            )
        }
    )
    (f,) = findings_for(repo.check(), "WC102")
    assert f.symbol == "missing_build_helper"


def test_wc102_other_files_still_require_setuptools_pkg_resources_and_wheel(tmp_path):
    repo = (
        Repo(tmp_path)
        .write(
            {
                "app/__init__.py": "",
                "app/a.py": "X = 1\n",
                "requirements.txt": "click\n",
                "setup.py": "import pkg_resources\nimport wheel\nfrom setuptools import setup\n\nsetup(name='demo')\n",
            }
        )
        .commit()
    )
    repo.write({"app/a.py": "import pkg_resources\nimport setuptools\nimport wheel\n"})
    found = findings_for(repo.check(), "WC102")
    assert {f.symbol for f in found} == {"setuptools", "pkg_resources", "wheel"}


# conventions ----------------------------------------------------------------------------
@pytest.mark.parametrize(
    "name, style",
    [("get_user", SNAKE), ("getUser", CAMEL), ("UserRepo", PASCAL), ("MAX_SIZE", UPPER), ("_private_x", SNAKE)],
)
def test_naming_style(name, style):
    assert naming_style(name) == style


def test_conventions_and_hubs_are_mined_with_evidence(tmp_path):
    files = {"plugins/__init__.py": "from plugins import a, b, c, d\n"}
    for n in "abcd":
        files[f"plugins/{n}.py"] = (
            f"import logging\nlog = logging.getLogger(__name__)\n\ndef run_{n}():\n    log.info('x')\n"
        )
    write(tmp_path, files)
    idx = build_index(tmp_path, load_config(tmp_path), use_cache=False)
    conv = mine(idx)
    assert conv.items["naming.function"].value == SNAKE
    assert conv.items["output.library"].value == "logging"
    hubs = find_hubs(idx, set())
    assert hubs["plugins"].hub_path == "plugins/__init__.py" and len(hubs["plugins"].registered) == 4
    assert conv.to_dict()["conventions"]


def _python_project(tmp_path, requires=">=3.9", files=None):
    pyproject = f'[project]\nname = "x"\nversion = "0"\nrequires-python = "{requires}"\n'
    base = {"pyproject.toml": pyproject, "app/__init__.py": "", "app/a.py": "import sys\n"}
    return Repo(tmp_path).write({**base, **(files or {})}).commit()


@pytest.mark.parametrize("requires", [">=3.9", ">=3.8,<4", "~=3.10", ">3.8", "==3.10.*"])
def test_wc102_stdlib_module_newer_than_requires_python(tmp_path, requires):
    repo = _python_project(tmp_path, requires).write({"app/a.py": "import tomllib\n"})
    (found,) = findings_for(repo.check(), "WC102")
    assert found.severity == Severity.ERROR and found.symbol == "tomllib"
    assert "3.11" in found.message and "tomli" in found.hint


@pytest.mark.parametrize("requires", [">=3.11", ">=3.12,<4", "~=3.11", "<4", "!=3.9.*", ""])
def test_wc102_stdlib_module_allowed_by_requires_python(tmp_path, requires):
    repo = _python_project(tmp_path, requires).write({"app/a.py": "import tomllib\n"})
    assert not findings_for(repo.check(), "WC102")


@pytest.mark.parametrize(
    "code",
    [
        "try:\n    import tomllib\nexcept ImportError:\n    tomllib = None\n",
        "import sys\nif sys.version_info >= (3, 11):\n    import tomllib\n",
        "import sys\nif sys.version_info < (3, 11):\n    pass\nelse:\n    import tomllib\n",
        "import sys\nif sys.version_info < (3, 11):\n    raise RuntimeError\nimport tomllib\n",
        "import sys\nNEW = sys.version_info >= (3, 11)\nif NEW:\n    import tomllib\n",
        "from .compat import PY311\nif PY311:\n    import tomllib\n",
        "from typing import TYPE_CHECKING\nif TYPE_CHECKING:\n    import tomllib\n",
        "import importlib.util\nif importlib.util.find_spec('tomllib'):\n    import tomllib\n",
    ],
)
def test_wc102_guarded_newer_stdlib_import_is_silent(tmp_path, code):
    repo = _python_project(tmp_path, files={"app/compat.py": "PY311 = True\n"}).write({"app/a.py": code})
    assert not findings_for(repo.check(), "WC102")


def test_wc102_a_version_check_covers_only_its_own_block(tmp_path):
    code = "import sys\nif sys.version_info >= (3, 11):\n    pass\nimport tomllib\n"
    repo = _python_project(tmp_path).write({"app/a.py": code})
    assert findings_for(repo.check(), "WC102")


def test_wc102_an_early_return_covers_only_its_function(tmp_path):
    code = "import sys\ndef f():\n    if sys.version_info < (3, 11):\n        return\n    import tomllib\nimport zoneinfo\n"
    repo = _python_project(tmp_path, ">=3.8").write({"app/a.py": code})
    assert [f.symbol for f in findings_for(repo.check(), "WC102")] == ["zoneinfo"]


def test_wc102_module_that_is_only_imported_after_a_version_check(tmp_path):
    user = "import sys\nif sys.version_info >= (3, 11):\n    from app import _py311\n"
    repo = _python_project(tmp_path, files={"app/b.py": user})
    repo.write({"app/_py311.py": "import tomllib\n"})
    assert not findings_for(repo.check(), "WC102")


def test_wc102_newer_stdlib_import_that_the_project_already_needs(tmp_path):
    repo = _python_project(tmp_path, files={"app/old.py": "import tomllib\n"})
    repo.write({"app/a.py": "import tomllib\n"})
    assert not findings_for(repo.check(), "WC102")


def test_wc102_guarded_use_elsewhere_does_not_excuse_an_unguarded_one(tmp_path):
    old = "try:\n    import tomllib\nexcept ImportError:\n    tomllib = None\n"
    repo = _python_project(tmp_path, files={"app/old.py": old}).write({"app/a.py": "import tomllib\n"})
    assert findings_for(repo.check(), "WC102")


def test_wc102_lazy_and_test_imports_of_a_newer_module(tmp_path):
    repo = _python_project(tmp_path)
    repo.write(
        {
            "app/a.py": "def load():\n    import tomllib\n",
            "tests/test_a.py": "def test_a():\n    import zoneinfo\n",
            "tests/test_b.py": "import sys\nimport pytest\n"
            "pytestmark = pytest.mark.skipif(sys.version_info < (3, 11), reason='new')\nimport tomllib\n",
        }
    )
    (found,) = findings_for(repo.check(), "WC102")
    assert found.path == "app/a.py" and found.severity == Severity.WARNING


def test_wc102_requires_python_of_the_nearest_project(tmp_path):
    inner = '[project]\nname = "new"\nversion = "0"\nrequires-python = ">=3.12"\n'
    repo = _python_project(tmp_path, files={"packages/new/pyproject.toml": inner})
    repo.write({"packages/new/new/__init__.py": "import tomllib\n"})
    assert not findings_for(repo.check(), "WC102")


def test_wc102_staged_check_reads_the_staged_requires_python(tmp_path):
    repo = _python_project(tmp_path).write({"app/a.py": "import tomllib\n"})
    repo.git("add", "-A")
    (tmp_path / "pyproject.toml").write_text('[project]\nrequires-python = ">=3.12"\n')
    assert findings_for(repo.check(staged=True), "WC102")


def test_wc102_allows_dependency_also_in_setup_cfg_install_requires(tmp_path):
    repo = (
        Repo(tmp_path)
        .write(
            {
                "pyproject.toml": """
                    [project]
                    name = "app"

                    [dependency-groups]
                    dev = ["flask"]
                """,
                "setup.cfg": """
                    [options]
                    install_requires =
                        flask>=3.0
                """,
                "app/__init__.py": "",
            }
        )
        .commit()
    )

    repo.write({"app/pay.py": "import flask\n"})

    assert not findings_for(repo.check(), "WC102")


def test_wc102_allows_dependency_also_in_dynamic_setuptools_dependencies(tmp_path):
    repo = (
        Repo(tmp_path)
        .write(
            {
                "pyproject.toml": """
                    [project]
                    name = "app"
                    dynamic = ["dependencies"]

                    [dependency-groups]
                    dev = ["flask"]

                    [tool.setuptools.dynamic]
                    dependencies = {file = ["requirements/base.txt"]}
                """,
                "requirements/base.txt": "flask>=3.0\n",
                "app/__init__.py": "",
            }
        )
        .commit()
    )

    repo.write({"app/pay.py": "import flask\n"})

    assert not findings_for(repo.check(), "WC102")


@pytest.mark.parametrize(
    "requirement",
    [
        "git+https://github.com/acme/paylib.git",
        "git+https://github.com/acme/paylib@v1.2",
        "git+ssh://git@github.com/acme/paylib.git",
        "https://github.com/acme/paylib/archive/main.zip",
        "git+https://github.com/acme/paylib.git@feature/test",
        "git+https://github.com/acme/paylib.git#subdirectory=src",
    ],
)
def test_requirements_infers_git_repository_name(tmp_path, requirement):
    write(tmp_path, {"requirements.txt": requirement + "\n"})
    assert declared_distributions(tmp_path) == {"paylib"}


@pytest.mark.parametrize(
    ("requirement", "expected"),
    [
        ("git+https://github.com/acme/paylib.git#egg=otherlib", {"otherlib"}),
        ("otherlib @ git+https://github.com/acme/paylib.git", {"otherlib"}),
        ("git+https://github.com/acme/Pay_Lib.git", {"pay-lib"}),
        ("--index-url https://example.org/simple", set()),
        ("https://example.org/", set()),
        ("requests>=2.0", {"requests"}),
    ],
)
def test_requirements_git_name_precedence(tmp_path, requirement, expected):
    write(tmp_path, {"requirements.txt": requirement + "\n"})
    assert declared_distributions(tmp_path) == expected


def test_wc102_accepts_git_repository_dependency(tmp_path):
    repo = Repo(tmp_path).write(
        {
            "app/__init__.py": "",
            "requirements.txt": "git+https://github.com/acme/paylib.git\n",
        }
    )
    repo.commit()
    repo.write({"app/a.py": "import paylib\nimport wirecheck_missing_fake_pkg\n"})
    repo.git("add", "-A")

    (finding,) = findings_for(repo.check(staged=True), "WC102")
    assert finding.symbol == "wirecheck_missing_fake_pkg"


@pytest.mark.parametrize(
    "requirement",
    [
        "https://example.com/downloads/requests",
        "https://example.com/packages/paylib.whl",
        "https://github.com/acme/paylib",
        "https://example.com/",
        "git+https://github.com/",
        "git+https://[invalid/acme/paylib.git",
    ],
)
def test_requirements_does_not_infer_unrelated_url_names(tmp_path, requirement):
    write(tmp_path, {"requirements.txt": requirement + "\n"})
    assert declared_distributions(tmp_path) == set()


@pytest.mark.parametrize(
    "requirement",
    [
        'git+https://github.com/acme/paylib.git ; python_version > "3"',
        "--editable=git+https://github.com/acme/paylib.git",
        "git+https://github.com/acme/mono.git#subdirectory=libs/paylib",
        "git+https://github.com/acme/mono.git#subdirectory=libs/x&egg=paylib",
    ],
)
def test_requirements_git_line_with_marker_option_or_subdirectory(tmp_path, requirement):
    write(tmp_path, {"requirements.txt": requirement + "\n"})
    assert "paylib" in declared_distributions(tmp_path)


@pytest.mark.parametrize(("filename", "prefix"), [("tox.toml", ""), ("pyproject.toml", "tool.tox.")])
@pytest.mark.parametrize("staged", [False, True])
def test_wc102_tox_toml_deps(tmp_path, filename, prefix, staged):
    repo = (
        Repo(tmp_path)
        .write(
            {
                "app.py": "",
                filename: f"""
            [{prefix}env_run_base]
            deps = ["respx", {{ replace = "ref", key = "not_a_dependency" }}]
            [{prefix}env.docs]
            deps = ["mkdocs-gen", "-r deps/extra"]
            [{prefix}env.test]
            deps = ["another_fake_pkg>=1"]
        """,
                "deps/extra": "extra_fake_pkg\n",
            }
        )
        .commit()
    )
    repo.write({"app.py": "import respx\nimport mkdocs_gen\nimport extra_fake_pkg\nimport another_fake_pkg\n"})
    repo.git("add", "-A")
    if staged:
        repo.delete(filename, "deps/extra")
    assert not findings_for(repo.check(staged=staged), "WC102")


def test_tox_toml_ignores_replacements_and_unrelated_tables(tmp_path):
    write(
        tmp_path,
        {
            "tox.toml": """
        [env_run_base]
        deps = [{ replace = "ref", key = "unrelated" }]
        [env.docs]
        deps = "wrong_shape"
        [other]
        deps = ["unrelated"]
    """
        },
    )
    assert "unrelated" not in declared_distributions(tmp_path)
    assert "wrong-shape" not in declared_distributions(tmp_path)


def test_django_import_aliases_are_declared(tmp_path, capsys):
    write(
        tmp_path,
        {
            "requirements.txt": """
                djangorestframework-simplejwt
                django-oauth-toolkit
                django-rest-swagger
            """,
            "example.py": """
                import oauth2_provider
                import rest_framework_simplejwt
                import rest_framework_swagger
                import wirecheck_fake_pkg
            """,
        },
    )
    cli.main(["check", "--root", str(tmp_path), "--files", "example.py", "--format", "json"])
    output = json.loads(capsys.readouterr().out)
    findings = [f for f in output["findings"] if f["rule"] == "WC102"]
    assert len(findings) == 1 and "wirecheck_fake_pkg" in findings[0]["message"]


def test_django_import_alias_with_other_spelling_stays_silent(tmp_path, capsys):
    write(
        tmp_path,
        {
            "requirements.txt": "Django_OAuth_Toolkit>=2.0\n",
            "example.py": "from oauth2_provider.models import Application\n",
        },
    )
    cli.main(["check", "--root", str(tmp_path), "--files", "example.py", "--format", "json"])
    output = json.loads(capsys.readouterr().out)
    assert not [f for f in output["findings"] if f["rule"] == "WC102"]
