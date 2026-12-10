import re
from pathlib import Path

import pytest
from pydantic import ValidationError

from src.app.config import Settings


@pytest.mark.parametrize(("env_name", "word"), [
    ("SWARM_LOGINS", "Web"),
    ("SWARM_MISSING_LOGINS", "Admin"),
])
def test_swarm_example_regex_survives_dotenv(env_name, word, tmp_path, monkeypatch):
    monkeypatch.delenv(env_name, raising=False)
    example = (Path(__file__).resolve().parents[1] / ".env.example").read_text()
    setting = next(line.removeprefix("# ") for line in example.splitlines() if line.startswith(f"# {env_name}="))
    env_file = tmp_path / "swarm.env"
    env_file.write_text(setting + "\n")
    config = Settings(_env_file=env_file)
    if env_name == "SWARM_LOGINS":
        pattern = config.swarm_logins["Web integ"]["mentions"][0]
    else:
        pattern = config.swarm_missing_logins["Admin web"]
    assert pattern == rf"\b{word}\b"
    assert re.search(pattern, f"open {word} now")
    assert not re.search(pattern, f"open {word}page now")


@pytest.mark.parametrize(("env_name", "field", "bad_json"), [
    ("SWARM_LOGINS", "swarm_logins", r'{"Web integ": {"mentions": ["\\bWeb\\b"]}}'),
    ("SWARM_MISSING_LOGINS", "swarm_missing_logins", r'{"Admin web": "\\bAdmin\\b"}'),
])
def test_swarm_rejects_dotenv_backspace(env_name, field, bad_json, tmp_path, monkeypatch):
    monkeypatch.delenv(env_name, raising=False)
    env_file = tmp_path / "swarm.env"
    env_file.write_text(f"{env_name}='{bad_json}'\n")
    with pytest.raises(ValidationError) as error:
        Settings(_env_file=env_file)
    issue, = error.value.errors()
    assert issue["loc"] == (field,)
    assert "mention pattern" in issue["msg"] and "contains a control character" in issue["msg"]
