"""Where an installed fbwatcher keeps its config, and the `config-path` command the installers use."""

from pathlib import Path

from fbwatcher import cli
from fbwatcher.config import default_config_path, user_config_dir


def test_user_config_dir_per_platform(monkeypatch):
    monkeypatch.setenv("HOME", "/home/me")
    assert user_config_dir("win32", {"APPDATA": r"C:\Users\me\AppData\Roaming"}) == Path(r"C:\Users\me\AppData\Roaming") / "fbwatcher"
    assert user_config_dir("darwin", {}) == Path("/home/me/Library/Application Support/fbwatcher")
    assert user_config_dir("linux", {}) == Path("/home/me/.config/fbwatcher")
    assert user_config_dir("linux", {"XDG_CONFIG_HOME": "/x"}) == Path("/x/fbwatcher")


def test_config_in_current_folder_wins(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    if user_config_dir() == tmp_path / "xdg" / "fbwatcher":  # Linux; elsewhere the user folder ignores XDG
        assert default_config_path() == tmp_path / "xdg" / "fbwatcher" / "config.yaml"
    (tmp_path / "config.yaml").write_text("{}", encoding="utf-8")
    assert default_config_path() == Path("config.yaml")


def test_config_path_command(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    assert cli.main(["config-path"]) == 0
    assert Path(capsys.readouterr().out.strip()) == default_config_path().resolve()
    assert cli.main(["-c", "elsewhere.yaml", "config-path"]) == 0
    assert capsys.readouterr().out.strip() == str(tmp_path / "elsewhere.yaml")


def test_example_config_ships_in_the_package():
    from fbwatcher.ui import EXAMPLE_CONFIG

    assert EXAMPLE_CONFIG.exists() and EXAMPLE_CONFIG.parent.name == "fbwatcher"
