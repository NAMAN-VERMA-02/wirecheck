"""Configuration parsing and warnings."""

import json

import pytest

from wirecheck import cli
from wirecheck.config import load_config
from wirecheck.model import Severity


@pytest.mark.parametrize("value", ["never", "NEVER", "Never"])
def test_fail_on_never_is_accepted(tmp_path, value):
    (tmp_path / ".wirecheck.toml").write_text(f'fail_on = "{value}"\n')
    assert load_config(tmp_path).fail_on == "never"


def test_fail_on_never_in_pyproject(tmp_path):
    (tmp_path / "pyproject.toml").write_text('[tool.wirecheck]\nfail_on = "never"\n')
    assert load_config(tmp_path).fail_on == "never"


@pytest.mark.parametrize("filename", [".wirecheck.toml", "pyproject.toml"])
def test_unknown_config_warnings(tmp_path, capsys, filename):
    prefix = "[tool.wirecheck]\n" if filename == "pyproject.toml" else ""
    (tmp_path / filename).write_text(
        prefix
        + 'disabled = ["WC104"]\n'
        + 'disable = ["WC999", "WC999", "wc104"]\n'
        + 'enable = ["docstring-drif", "docstring-drift"]\n'
        + 'severity = { "unknown-membe" = "warning", "WC101" = "info" }\n'
        + "future_option = true\n"
    )
    cfg = load_config(tmp_path)
    out, err = capsys.readouterr()
    assert out == ""
    lines = err.splitlines()
    assert len(lines) == 5
    assert "unknown setting 'disabled'; did you mean 'disable'?" in err
    assert "unknown rule in disable 'WC999'" in err
    assert "unknown rule in enable 'docstring-drif'; did you mean 'docstring-drift'?" in err
    assert "unknown rule in severity 'unknown-membe'; did you mean 'unknown-member'?" in err
    assert "unknown setting 'future_option'" in err
    assert not cfg.rule_enabled("WC104")
    assert cfg.rule_enabled("WC506")
    assert cfg.severity["WC101"] == Severity.INFO


def test_known_config_is_silent(tmp_path, capsys):
    (tmp_path / ".wirecheck.toml").write_text(
        'source_roots = ["."]\nexclude = ["generated/*"]\nentry_points = ["app.py"]\n'
        'tests = ["spec/*"]\nknown_packages = ["example"]\n'
        'disable = ["wc104", "unresolved-import"]\n'
        'enable = ["docstring-drift", "wc507"]\n'
        'severity = { "UNDEFINED-NAME" = "warning", "wc101" = "info" }\n'
        'fail_on = "never"\nmin_confidence = 0.5\nmin_support = 2\ndecorated_is_wired = false\n'
    )
    cfg = load_config(tmp_path)
    assert cfg.severity == {"WC104": Severity.WARNING, "WC101": Severity.INFO}
    assert capsys.readouterr() == ("", "")


@pytest.mark.parametrize("source", ["x = 1\n", "x = missing_name\n"])
def test_config_warning_preserves_json_and_exit_code(tmp_path, capsys, source):
    (tmp_path / "example.py").write_text(source)
    settings = tmp_path / ".wirecheck.toml"
    settings.write_text('fail_on = "error"\n')
    args = ["check", "--root", str(tmp_path), "--files", "example.py", "--format", "json", "--no-cache"]
    expected_code = cli.main(args)
    expected = capsys.readouterr()
    settings.write_text('fail_on = "error"\ndisabled = ["WC104"]\ndisable = ["WC999"]\n')
    assert cli.main(args) == expected_code
    actual = capsys.readouterr()
    assert json.loads(actual.out)["findings"] == json.loads(expected.out)["findings"]
    assert "unknown setting 'disabled'" in actual.err
    assert "unknown rule in disable 'WC999'" in actual.err
