"""fail_on accepts "never" in the configuration."""

import pytest

from wirecheck.config import load_config


@pytest.mark.parametrize("value", ["never", "NEVER", "Never"])
def test_fail_on_never_is_accepted(tmp_path, value):
    (tmp_path / ".wirecheck.toml").write_text(f'fail_on = "{value}"\n')
    assert load_config(tmp_path).fail_on == "never"


def test_fail_on_never_in_pyproject(tmp_path):
    (tmp_path / "pyproject.toml").write_text('[tool.wirecheck]\nfail_on = "never"\n')
    assert load_config(tmp_path).fail_on == "never"
