import pytest
from wirecheck.config import load_config

def test_config_type_validation(tmp_path):
    def write_cfg(content):
        (tmp_path / "pyproject.toml").write_text(f"[tool.wirecheck]\n{content}")

    write_cfg('disable = "WC104"')
    with pytest.raises(ValueError, match="disable must be a list of strings"):
        load_config(tmp_path)

    write_cfg('exclude = 5')
    with pytest.raises(ValueError, match="exclude must be a list of strings"):
        load_config(tmp_path)

    write_cfg('severity = "error"')
    with pytest.raises(ValueError, match="severity must be a dictionary"):
        load_config(tmp_path)
