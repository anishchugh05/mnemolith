"""Whether Claude Code has Mnemolith is read from Claude Code's own files, never by running `claude` (`claude mcp
get` starts the configured server, which can start or restart the engine). Every test here uses scratch folders:
CLAUDE_CONFIG_DIR, the home folder and the managed folder are all under tmp_path."""
import argparse
import json
import os
import subprocess
import sys

import pytest

from mnemolith import cli, connect, engine, ui

from test_beta_polish_server import set_home


@pytest.fixture
def cc(tmp_path, monkeypatch):
    """A scratch Claude Code: config dir, home and project folder (a plain folder) under tmp_path."""
    home = tmp_path / "home"
    home.mkdir()
    set_home(monkeypatch, home)
    config_dir = tmp_path / "config"
    config_dir.mkdir()
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(config_dir))
    managed = tmp_path / "managed"
    monkeypatch.setattr(connect, "claude_managed_dir", lambda: managed)
    project = tmp_path / "work" / "shop"
    project.mkdir(parents=True)
    monkeypatch.chdir(project)

    class Scratch:
        pass
    s = Scratch()
    s.home, s.config, s.managed, s.project, s.tmp = home, config_dir, managed, project, tmp_path
    s.json = config_dir / ".claude.json"
    return s


REAL_MANAGED_DIR = connect.claude_managed_dir  # before the autouse fixture patches it (per test)
SERVER = {"command": "x", "args": []}


def write(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(data if isinstance(data, str) else json.dumps(data), encoding="utf-8")


def entry(cc, folder=None):
    return connect.claude_code_entry(folder or cc.project)


def test_nothing_anywhere_is_not_connected(cc):
    assert entry(cc) == connect.ClaudeCodeEntry("not connected")
    assert connect.claude_code_connected() is False


def test_user_scope(cc):
    write(cc.json, {"mcpServers": {"mnemolith": SERVER}})
    assert entry(cc)[:4] == ("connected", "user", "mnemolith", "")
    assert connect.claude_code_connected() is True


def test_local_scope_for_this_folder_only(cc):
    write(cc.json, {"projects": {str(cc.project): {"mcpServers": {"mnemolith": SERVER}},
                                 str(cc.tmp / "other"): {"mcpServers": {"mnemolith": SERVER}}}})
    assert entry(cc)[:3] == ("connected", "local", "mnemolith")
    other = cc.tmp / "work" / "elsewhere"
    other.mkdir()
    assert entry(cc, other).state == "not connected"


@pytest.mark.parametrize("old", ["aether-cache", "memstore"])
def test_an_old_name_is_found_and_named_but_is_not_connected(cc, old):
    write(cc.json, {"mcpServers": {old: SERVER}})
    assert entry(cc)[:4] == ("not connected", "user", old, "")
    assert connect.claude_code_connected() is False
    assert old in connect.older_entry_note(entry(cc)) and "mnemolith connect claude-code" in connect.older_entry_note(entry(cc))


def test_the_old_name_is_not_connected_when_the_real_name_is_too(cc):
    write(cc.json, {"mcpServers": {"memstore": SERVER, "mnemolith": SERVER}})
    assert entry(cc)[:3] == ("connected", "user", "mnemolith")


def test_another_server_is_not_connected(cc):
    write(cc.json, {"mcpServers": {"github": SERVER}, "projects": {str(cc.project): {"mcpServers": {"x": SERVER}}}})
    assert entry(cc).state == "not connected"


def test_claude_config_dir_moves_claude_json_and_without_it_the_home_folder_has_it(cc, monkeypatch):
    write(cc.home / ".claude.json", {"mcpServers": {"mnemolith": SERVER}})
    assert entry(cc).state == "not connected"  # CLAUDE_CONFIG_DIR is set: the home folder's file isn't read
    monkeypatch.delenv("CLAUDE_CONFIG_DIR")
    assert entry(cc)[:2] == ("connected", "user")
    assert connect.claude_json_path() == cc.home / ".claude.json"


# ---------- project .mcp.json ----------

def project_file(cc, folder=None):
    write((folder or cc.project) / ".mcp.json", {"mcpServers": {"mnemolith": SERVER}})


def test_a_project_mcp_json_nobody_approved_is_not_connected(cc):
    project_file(cc)
    assert entry(cc).state == "not connected"


def test_a_project_mcp_json_approved_in_the_project_entry(cc):
    project_file(cc)
    write(cc.json, {"projects": {str(cc.project): {"enabledMcpjsonServers": ["mnemolith"]}}})
    assert entry(cc)[:3] == ("connected", "project .mcp.json", "mnemolith")


def settings_path(cc, where):
    return {"user": cc.config / "settings.json", "project": cc.project / ".claude" / "settings.json",
            "local": cc.project / ".claude" / "settings.local.json"}[where]


def trust(cc, value=True):
    write(cc.json, {"projects": {os.path.realpath(cc.project): {"hasTrustDialogAccepted": value}}})


def test_an_approval_in_the_users_settings_needs_no_trust(cc):
    project_file(cc)
    write(settings_path(cc, "user"), {"enableAllProjectMcpServers": True})
    assert entry(cc)[:2] == ("connected", "project .mcp.json")


def test_an_approval_in_the_shared_project_settings_counts_only_in_a_trusted_folder(cc):
    project_file(cc)
    write(settings_path(cc, "project"), {"enabledMcpjsonServers": ["mnemolith"]})
    assert entry(cc).state == "not connected"  # no project entry at all
    trust(cc, False)
    assert entry(cc).state == "not connected"
    trust(cc, True)
    assert entry(cc)[:2] == ("connected", "project .mcp.json")


def test_an_untracked_local_settings_file_is_honoured_without_trust(cc):
    project_file(cc)
    write(settings_path(cc, "local"), {"enableAllProjectMcpServers": True})
    assert entry(cc)[:2] == ("connected", "project .mcp.json")
    trust(cc, False)
    assert entry(cc)[:2] == ("connected", "project .mcp.json")


def test_an_ignored_untrusted_shared_file_is_skipped_not_a_rejection(cc):
    # Opus probe G: the shared file (ignored, untrusted) says true, the user's own file says true: approved.
    project_file(cc)
    trust(cc, False)
    write(settings_path(cc, "project"), {"enableAllProjectMcpServers": False})
    write(settings_path(cc, "user"), {"enableAllProjectMcpServers": True})
    assert entry(cc)[:2] == ("connected", "project .mcp.json")


def test_enabled_lists_combine_across_honoured_files(cc):
    project_file(cc)
    write(settings_path(cc, "user"), {"enabledMcpjsonServers": ["other"]})
    assert entry(cc).state == "not connected"
    write(settings_path(cc, "local"), {"enabledMcpjsonServers": ["mnemolith"]})
    assert entry(cc).state == "connected"


@pytest.mark.parametrize("where", ["user", "local", "managed"])
def test_a_rejection_in_any_honoured_file_wins_over_every_approval(cc, where):
    project_file(cc)
    trust(cc)
    write(settings_path(cc, "project"), {"enableAllProjectMcpServers": True, "enabledMcpjsonServers": ["mnemolith"]})
    path = cc.managed / "managed-settings.json" if where == "managed" else settings_path(cc, where)
    write(path, {"disabledMcpjsonServers": ["mnemolith"]})
    assert entry(cc).state == "not connected"


def test_a_rejection_in_the_shared_file_counts_when_trusted(cc):
    project_file(cc)
    trust(cc)
    write(settings_path(cc, "user"), {"enableAllProjectMcpServers": True})
    write(settings_path(cc, "project"), {"disabledMcpjsonServers": ["mnemolith"]})
    assert entry(cc).state == "not connected"


def test_in_an_untrusted_folder_a_true_in_any_honoured_file_is_enough(cc):
    project_file(cc)
    trust(cc, False)
    write(settings_path(cc, "local"), {"enableAllProjectMcpServers": False})
    write(settings_path(cc, "user"), {"enableAllProjectMcpServers": True})
    assert entry(cc).state == "connected"


def test_in_a_trusted_folder_the_highest_precedence_enable_all_decides(cc):
    project_file(cc)
    trust(cc)
    write(settings_path(cc, "local"), {"enableAllProjectMcpServers": False})
    write(settings_path(cc, "user"), {"enableAllProjectMcpServers": True})
    assert entry(cc).state == "not connected"
    write(settings_path(cc, "local"), {"enableAllProjectMcpServers": True})
    write(cc.managed / "managed-settings.json", {"enableAllProjectMcpServers": False})
    assert entry(cc).state == "not connected"  # managed is above local
    (cc.managed / "managed-settings.json").unlink()
    assert entry(cc).state == "connected"


def test_the_project_entrys_approval_is_one_more_honoured_source(cc):
    project_file(cc)
    write(cc.json, {"projects": {os.path.realpath(cc.project): {"disabledMcpjsonServers": ["mnemolith"]}}})
    write(settings_path(cc, "user"), {"enableAllProjectMcpServers": True})
    assert entry(cc).state == "not connected"  # its rejection vetoes like any other


@pytest.mark.parametrize("key, value", [("enableAllProjectMcpServers", "yes"), ("enabledMcpjsonServers", "mnemolith"),
                                        ("disabledMcpjsonServers", {"a": 1})])
def test_an_approval_key_of_the_wrong_type_is_unknown(cc, key, value):
    project_file(cc)
    write(settings_path(cc, "user"), {key: value})
    assert entry(cc).state == "unknown"


def test_an_approval_in_the_project_entry_needs_no_trust_flag(cc):
    project_file(cc)
    write(cc.json, {"projects": {os.path.realpath(cc.project): {"enabledMcpjsonServers": ["mnemolith"],
                                                                  "hasTrustDialogAccepted": False}}})
    assert entry(cc).state == "connected"


def test_an_old_name_in_an_approved_project_mcp_json_is_an_older_entry(cc):
    write(cc.project / ".mcp.json", {"mcpServers": {"memstore": SERVER}})
    write(settings_path(cc, "user"), {"enableAllProjectMcpServers": True})
    assert entry(cc)[:3] == ("not connected", "project .mcp.json", "memstore")


def test_disabled_wins_over_approved(cc):
    project_file(cc)
    write(cc.json, {"projects": {str(cc.project): {"enabledMcpjsonServers": ["mnemolith"],
                                                   "disabledMcpjsonServers": ["mnemolith"]}}})
    write(cc.config / "settings.json", {"enableAllProjectMcpServers": True})
    assert entry(cc).state == "not connected"


def test_a_project_mcp_json_at_the_repo_top_counts_from_a_subfolder(cc):
    (cc.project / ".git").mkdir()
    sub = cc.project / "src" / "app"
    sub.mkdir(parents=True)
    project_file(cc)
    write(cc.config / "settings.json", {"enableAllProjectMcpServers": True})
    assert entry(cc, sub)[:2] == ("connected", "project .mcp.json")


# ---------- managed ----------

def test_managed_mcp_json(cc):
    write(cc.managed / "managed-mcp.json", {"mcpServers": {"mnemolith": SERVER}})
    assert entry(cc)[:3] == ("connected", "managed", "mnemolith")


def test_a_managed_mcp_json_without_ours_is_unknown_because_it_takes_exclusive_control(cc):
    write(cc.managed / "managed-mcp.json", {"mcpServers": {"corp": SERVER}})
    result = entry(cc)
    assert result.state == "unknown" and "exclusive control" in result.detail


def test_a_managed_mcp_json_without_ours_beats_a_user_entry(cc):
    write(cc.json, {"mcpServers": {"mnemolith": SERVER}})
    write(cc.managed / "managed-mcp.json", {"mcpServers": {"corp": SERVER}})
    assert entry(cc).state == "unknown"
    write(cc.managed / "managed-mcp.json", {"mcpServers": {"corp": SERVER, "mnemolith": SERVER}})
    assert entry(cc)[:2] == ("connected", "managed")


def test_an_unreadable_managed_mcp_json_is_unknown(cc):
    write(cc.managed / "managed-mcp.json", "{oops")
    write(cc.json, {"mcpServers": {"mnemolith": SERVER}})
    assert entry(cc).state == "unknown"


def test_managed_settings_drop_ins_are_read_and_the_last_one_wins(cc):
    install_plugin(cc)
    write(cc.managed / "managed-settings.json", {"enabledPlugins": {"mnemolith@mnemolith": True}})
    write(cc.managed / "managed-settings.d" / "10-a.json", {"enabledPlugins": {"mnemolith@mnemolith": False}})
    assert entry(cc).state == "not connected"
    write(cc.managed / "managed-settings.d" / "20-b.json", {"enabledPlugins": {"mnemolith@mnemolith": True}})
    assert entry(cc).state == "connected"


def test_a_project_entry_that_disables_the_server_makes_it_unknown(cc):
    write(cc.json, {"mcpServers": {"mnemolith": SERVER},
                    "projects": {os.path.realpath(cc.project): {"disabledMcpServers": ["mnemolith"]}}})
    result = entry(cc)
    assert result.state == "unknown" and "may be turned off for this project" in result.detail
    write(cc.json, {"mcpServers": {"mnemolith": SERVER},
                    "projects": {os.path.realpath(cc.project): {"disabledMcpServers": ["other"]}}})
    assert entry(cc).state == "connected"


def test_a_project_entry_that_disables_a_plugin_or_local_server_makes_it_unknown(cc):
    install_plugin(cc)
    write(cc.json, {"projects": {os.path.realpath(cc.project): {"disabledMcpServers": ["mnemolith"]}}})
    assert entry(cc).state == "unknown"
    write(cc.json, {"projects": {os.path.realpath(cc.project): {"disabledMcpServers": ["mnemolith"],
                                                                  "mcpServers": {"mnemolith": SERVER}}}})
    assert entry(cc).state == "unknown"


def test_a_disabled_mcp_servers_of_the_wrong_type_is_unknown(cc):
    write(cc.json, {"mcpServers": {"mnemolith": SERVER},
                    "projects": {os.path.realpath(cc.project): {"disabledMcpServers": "mnemolith"}}})
    assert entry(cc).state == "unknown"


@pytest.mark.parametrize("data", ['{"mcpServers": null}', '{"projects": null}', '{"mcpServers": "x"}',
                                  '{"projects": []}'])
def test_invalid_shapes_are_unknown_but_missing_keys_are_not_connected(cc, data):
    write(cc.json, data)
    assert entry(cc).state == "unknown"
    write(cc.json, "{}")
    assert entry(cc).state == "not connected"


def test_a_null_local_mcp_servers_is_unknown(cc):
    write(cc.json, {"projects": {os.path.realpath(cc.project): {"mcpServers": None}}})
    assert entry(cc).state == "unknown"


def test_the_managed_paths_are_the_documented_ones(monkeypatch):
    for platform, expected in [("darwin", "/Library/Application Support/ClaudeCode"), ("linux", "/etc/claude-code"),
                               ("win32", "C:/Program Files/ClaudeCode")]:
        monkeypatch.setattr(connect.sys, "platform", platform)
        assert REAL_MANAGED_DIR().as_posix() == expected


# ---------- plugin ----------

def install_plugin(cc, plugin_id="mnemolith@mnemolith", name_in_manifest=False):
    install = cc.config / "plugins" / "cache" / "x" / "1.0"
    if name_in_manifest:
        write(install / ".claude-plugin" / "plugin.json", {"name": "other", "mcpServers": {"mnemolith": SERVER}})
    write(cc.config / "plugins" / "installed_plugins.json",
          {"version": 2, "plugins": {plugin_id: [{"scope": "user", "installPath": str(install), "version": "1.0"}]}})


def test_an_installed_plugin_nobody_turned_off_is_connected(cc):
    install_plugin(cc)
    write(cc.config / "settings.json", {"enabledPlugins": {"ecc@ecc": True}})  # ours isn't mentioned: default on
    assert entry(cc)[:3] == ("connected", "plugin mnemolith@mnemolith", "mnemolith")


def test_a_plugin_enabled_explicitly_is_connected(cc):
    install_plugin(cc)
    write(cc.config / "settings.json", {"enabledPlugins": {"mnemolith@mnemolith": True}})
    assert entry(cc).state == "connected"


@pytest.mark.parametrize("where", ["user", "project", "local", "managed"])
def test_a_plugin_turned_off_in_any_settings_file_is_not_connected(cc, where):
    install_plugin(cc)
    path = {"user": cc.config / "settings.json", "project": cc.project / ".claude" / "settings.json",
            "local": cc.project / ".claude" / "settings.local.json",
            "managed": cc.managed / "managed-settings.json"}[where]
    write(path, {"enabledPlugins": {"mnemolith@mnemolith": False}})
    assert entry(cc).state == "not connected"


def test_a_plugin_whose_settings_cant_be_read_is_unknown(cc):
    install_plugin(cc)
    write(cc.config / "settings.json", "{oops")
    result = entry(cc)
    assert result.state == "unknown" and "settings.json" in result.detail


def test_plugin_settings_follow_precedence_highest_source_first(cc):
    install_plugin(cc)
    write(cc.config / "settings.json", {"enabledPlugins": {"mnemolith@mnemolith": False}})
    write(cc.project / ".claude" / "settings.local.json", {"enabledPlugins": {"mnemolith@mnemolith": True}})
    assert entry(cc).state == "connected"  # local on beats user off
    write(cc.project / ".claude" / "settings.local.json", {})
    write(cc.project / ".claude" / "settings.json", {"enabledPlugins": {"mnemolith@mnemolith": False}})
    write(cc.config / "settings.json", {"enabledPlugins": {"mnemolith@mnemolith": True}})
    assert entry(cc).state == "not connected"  # project off beats user on
    write(cc.managed / "managed-settings.json", {"enabledPlugins": {"mnemolith@mnemolith": True}})
    assert entry(cc).state == "connected"  # managed beats all


def test_an_unreadable_settings_file_below_the_deciding_one_doesnt_matter_but_above_it_does(cc):
    install_plugin(cc)
    write(cc.config / "settings.json", "{oops")  # the lowest
    write(cc.project / ".claude" / "settings.json", {"enabledPlugins": {"mnemolith@mnemolith": False}})
    assert entry(cc).state == "not connected"
    write(cc.project / ".claude" / "settings.local.json", "{oops")  # above it
    assert entry(cc).state == "unknown"


def test_a_project_scope_install_for_another_project_is_not_connected(cc):
    install = cc.config / "plugins" / "cache" / "x" / "1.0"
    write(cc.config / "plugins" / "installed_plugins.json", {"version": 2, "plugins": {"mnemolith@mnemolith": [
        {"scope": "project", "projectPath": str(cc.tmp / "elsewhere"), "installPath": str(install)}]}})
    assert entry(cc).state == "not connected"


@pytest.mark.parametrize("scope", ["project", "local"])
def test_a_project_scope_install_for_this_project_is_connected(cc, scope):
    install = cc.config / "plugins" / "cache" / "x" / "1.0"
    write(cc.config / "plugins" / "installed_plugins.json", {"version": 2, "plugins": {"mnemolith@mnemolith": [
        {"scope": scope, "projectPath": os.path.realpath(cc.project), "installPath": str(install)}]}})
    assert entry(cc).state == "connected"


def test_a_project_scope_install_without_a_project_path_is_unknown(cc):
    write(cc.config / "plugins" / "installed_plugins.json", {"plugins": {"mnemolith@mnemolith": [{"scope": "local"}]}})
    assert entry(cc).state == "unknown"


@pytest.mark.parametrize("value", [None, "yes", 1, {}])
def test_an_enabled_plugins_value_that_isnt_true_or_false_is_unknown(cc, value):
    install_plugin(cc)
    write(cc.config / "settings.json", {"enabledPlugins": {"mnemolith@mnemolith": value}})
    assert entry(cc).state == "unknown"


def test_the_plugins_own_default_enabled_decides_when_no_settings_mention_it(cc):
    install_plugin(cc)
    manifest = cc.config / "plugins" / "cache" / "x" / "1.0" / ".claude-plugin" / "plugin.json"
    write(manifest, {"name": "mnemolith", "defaultEnabled": False})
    assert entry(cc).state == "not connected"
    write(cc.config / "settings.json", {"enabledPlugins": {"mnemolith@mnemolith": True}})  # a mention beats it
    assert entry(cc).state == "connected"
    (cc.config / "settings.json").unlink()
    write(manifest, {"name": "mnemolith", "defaultEnabled": True})
    assert entry(cc).state == "connected"
    write(manifest, {"name": "mnemolith"})  # absent: true
    assert entry(cc).state == "connected"


def test_a_default_enabled_that_isnt_true_or_false_or_an_unreadable_manifest_is_unknown(cc):
    install_plugin(cc)
    manifest = cc.config / "plugins" / "cache" / "x" / "1.0" / ".claude-plugin" / "plugin.json"
    write(manifest, {"defaultEnabled": "no"})
    assert entry(cc).state == "unknown"
    write(manifest, "{oops")
    assert entry(cc).state == "unknown"


def test_another_plugins_unreadable_record_or_manifest_is_skipped(cc):
    # Opus probe H
    install = cc.config / "plugins" / "cache" / "x" / "1.0"
    write(install / ".claude-plugin" / "plugin.json", "{oops")
    write(cc.config / "plugins" / "installed_plugins.json", {"plugins": {
        "other@x": [{"scope": "project"}, 5, {"scope": "user", "installPath": str(install)}],
        "mnemolith@mnemolith": [{"scope": "user", "installPath": str(cc.tmp / "gone")}]}})
    assert entry(cc)[:2] == ("connected", "plugin mnemolith@mnemolith")


def test_a_plugin_is_found_by_the_server_its_manifest_declares(cc):
    install_plugin(cc, plugin_id="memory-tools@somewhere", name_in_manifest=True)
    assert entry(cc)[:2] == ("connected", "plugin memory-tools@somewhere")


def test_another_plugin_is_not_ours(cc):
    install_plugin(cc, plugin_id="ecc@ecc")
    assert entry(cc).state == "not connected"


def test_an_unreadable_plugin_list_is_unknown(cc):
    write(cc.config / "plugins" / "installed_plugins.json", "[1]")
    assert entry(cc).state == "unknown"


# ---------- unreadable ----------

@pytest.mark.parametrize("text", ["{oops", "", "[]", '{"mcpServers": []}', '{"projects": 3}',
                                  '{"projects": {"KEY": 5}}'])
def test_a_garbled_claude_json_is_unknown_not_not_connected(cc, text):
    write(cc.json, text.replace("KEY", str(cc.project)))
    result = entry(cc)
    assert result.state == "unknown" and ".claude.json" in result.detail
    assert connect.claude_code_connected() is False


def test_an_unreadable_file_is_unknown_unless_another_place_proves_connected(cc):
    write(cc.json, "{oops")
    assert entry(cc).state == "unknown"
    write(cc.managed / "managed-mcp.json", {"mcpServers": {"mnemolith": SERVER}})
    assert entry(cc)[:2] == ("connected", "managed")


def test_a_garbled_projects_member_next_to_a_user_entry_is_unknown(cc):
    # the folder's disabledMcpServers can't be read, so the user entry isn't proof
    write(cc.json, {"mcpServers": {"mnemolith": SERVER}, "projects": 3})
    result = entry(cc)
    assert result.state == "unknown" and result.unreadable and "projects" in result.detail
    write(cc.json, {"mcpServers": {"mnemolith": SERVER}, "projects": {os.path.realpath(cc.project): 5}})
    assert entry(cc).state == "unknown"
    write(cc.managed / "managed-mcp.json", {"mcpServers": {"mnemolith": SERVER}})  # managed proves it
    assert entry(cc)[:2] == ("connected", "managed")


@pytest.fixture(params=["posix", "windows"])
def read_errors(request, monkeypatch):
    """A path through a file fails with NotADirectoryError on POSIX and FileNotFoundError on Windows; "windows"
    makes this machine fail the Windows way."""
    if request.param == "windows":
        real = connect.Path.read_text

        def read_text(self, *a, **k):
            try:
                return real(self, *a, **k)
            except NotADirectoryError:
                raise FileNotFoundError(2, "The system cannot find the path specified", str(self))
        monkeypatch.setattr(connect.Path, "read_text", read_text)
    return request.param


def a_file(cc, name="afile"):
    path = cc.tmp / name
    path.write_text("x", encoding="utf-8")
    return path


def test_a_config_dir_that_is_a_file_is_unknown_not_missing(cc, monkeypatch, read_errors):
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(a_file(cc)))
    result = entry(cc)
    assert result.state == "unknown" and result.unreadable and "isn't a folder" in result.detail


def test_a_claude_settings_folder_that_is_a_file_is_unknown(cc, monkeypatch, read_errors):
    monkeypatch.delenv("CLAUDE_CONFIG_DIR")
    (cc.home / ".claude").write_text("x", encoding="utf-8")  # ~/.claude is a file: settings and plugins are under it
    assert entry(cc).state == "unknown"


def test_a_settings_file_under_a_file_is_unknown_when_it_decides(cc, monkeypatch, read_errors):
    project_file(cc)  # approvals need the settings files
    (cc.project / ".claude").write_text("x", encoding="utf-8")
    assert entry(cc).state == "unknown"


def test_a_managed_folder_that_is_a_file_is_unknown(cc, read_errors):
    cc.managed.write_text("x", encoding="utf-8")
    assert entry(cc).state == "unknown"


def test_a_plugins_folder_that_is_a_file_is_unknown(cc, read_errors):
    (cc.config / "plugins").write_text("x", encoding="utf-8")
    assert entry(cc).state == "unknown"


def test_a_missing_path_is_still_just_missing(cc, read_errors):
    assert entry(cc).state == "not connected"  # nothing under the config dir, the project or the managed folder


@pytest.mark.skipif(sys.platform != "win32", reason="runs only on real Windows")
def test_on_real_windows_a_project_key_with_different_case_still_matches(cc):
    write(cc.json, {"projects": {str(cc.project).upper(): {"mcpServers": {"mnemolith": SERVER}}}})
    assert entry(cc)[:2] == ("connected", "local")


def test_a_claude_json_that_is_a_folder_is_unknown(cc):
    cc.json.mkdir()
    assert entry(cc).state == "unknown"


def test_a_project_mcp_json_that_cant_be_parsed_is_unknown(cc):
    write(cc.project / ".mcp.json", "{oops")
    assert entry(cc).state == "unknown"


def test_it_never_raises(cc, monkeypatch):
    monkeypatch.setattr(connect, "_folder_dirs", lambda folder: 1 / 0)
    assert entry(cc).state == "unknown"


# ---------- which folder ----------

def test_a_symlinked_folder_is_found_by_its_real_path(cc):
    link = cc.tmp / "work" / "link"
    link.symlink_to(cc.project, target_is_directory=True)
    write(cc.json, {"projects": {os.path.realpath(cc.project): {"mcpServers": {"mnemolith": SERVER}}}})
    assert entry(cc, link)[:2] == ("connected", "local")


def test_a_subfolder_of_a_repo_is_found_by_the_repo_top(cc):
    (cc.project / ".git").mkdir()
    sub = cc.project / "src"
    sub.mkdir()
    write(cc.json, {"projects": {os.path.realpath(cc.project): {"mcpServers": {"mnemolith": SERVER}}}})
    assert entry(cc, sub)[:2] == ("connected", "local")


def test_a_subfolder_of_a_plain_folder_is_not_its_parent(cc):
    sub = cc.project / "src"
    sub.mkdir()
    write(cc.json, {"projects": {os.path.realpath(cc.project): {"mcpServers": {"mnemolith": SERVER}}}})
    assert entry(cc, sub).state == "not connected"


@pytest.mark.skipif(sys.platform == "win32", reason="Windows paths are case-insensitive; see the Windows case test.")
def test_posix_keys_are_case_exact(cc):
    write(cc.json, {"projects": {str(cc.project).upper(): {"mcpServers": {"mnemolith": SERVER}}}})
    assert entry(cc).state == "not connected"


def test_windows_keys_ignore_case_and_separators(cc, monkeypatch):
    # os.name stays as it is (pathlib builds paths from it): only connect's own check is faked
    monkeypatch.setattr(connect, "_is_windows", lambda: True)
    key = os.path.realpath(cc.project).upper().replace("/", "\\") + "\\"
    write(cc.json, {"projects": {key: {"mcpServers": {"mnemolith": SERVER}}}})
    assert entry(cc)[:2] == ("connected", "local")
    write(cc.json, {"projects": {key.replace("SHOP", "SHOPS"): {"mcpServers": {"mnemolith": SERVER}}}})
    assert entry(cc).state == "not connected"


def test_no_git_runs_to_find_the_repo_top(cc, monkeypatch):
    (cc.project / ".git").mkdir()
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: pytest.fail("a subprocess ran"))
    assert entry(cc, cc.project / ".git").state == "not connected"


# ---------- callers ----------

def say_status(cc, monkeypatch, capsys):
    monkeypatch.setattr(engine, "probe", lambda: None)
    assert cli.cmd_status(argparse.Namespace()) == 0
    return capsys.readouterr().out


def say_doctor(monkeypatch, capsys):
    monkeypatch.setattr(connect, "detected", lambda: ["claude-code"])
    monkeypatch.setattr(engine, "find_java", lambda: ("java", 17))
    monkeypatch.setattr(engine, "probe", lambda: None)
    cli.cmd_doctor(argparse.Namespace())
    return capsys.readouterr().out


def tools(monkeypatch):
    monkeypatch.setattr(connect, "detected", lambda: ["claude-code"])
    return {t["id"]: t for t in ui.api_tools({}, {})["tools"]}


def test_status_doctor_and_the_dashboard_when_connected(cc, monkeypatch, capsys):
    write(cc.json, {"mcpServers": {"mnemolith": SERVER}})
    assert "Connected tools: claude-code" in say_status(cc, monkeypatch, capsys)
    assert "Connected to claude-code" in say_doctor(monkeypatch, capsys)
    tool = tools(monkeypatch)["claude-code"]
    assert tool["connected"] is True and tool["state"] == "connected" and tool["where"] == "user"


def test_status_doctor_and_the_dashboard_when_not_connected(cc, monkeypatch, capsys):
    assert "none (run `mnemolith connect`)" in say_status(cc, monkeypatch, capsys)
    assert "claude-code is installed but not connected" in say_doctor(monkeypatch, capsys)
    tool = tools(monkeypatch)["claude-code"]
    assert tool["connected"] is False and tool["state"] == "not connected"


def test_an_older_entry_is_not_connected_and_says_to_run_connect_in_status_doctor_and_the_dashboard(cc, monkeypatch, capsys):
    write(cc.json, {"mcpServers": {"memstore": SERVER}})
    status = say_status(cc, monkeypatch, capsys)
    assert "Connected tools: none (run" in status and "older entry under the name `memstore`" in status
    doctor = say_doctor(monkeypatch, capsys)
    assert "Connected to claude-code" not in doctor and "older entry under the name `memstore`" in doctor
    tool = tools(monkeypatch)["claude-code"]
    assert tool["connected"] is False and tool["state"] == "not connected" and "memstore" in tool["older"]
    page = (ui.Path(ui.__file__).parent / "ui" / "index.html").read_text(encoding="utf-8")
    assert "tool.older" in page


@pytest.mark.parametrize("where, said", [
    ("project .mcp.json", "Remove it from this project's .mcp.json"),
    ("managed", "ask your administrator"),
    ("user", "Run `mnemolith connect claude-code` to replace it")])
def test_the_older_entry_note_says_where_to_remove_it(where, said):
    note = connect.older_entry_note(connect.ClaudeCodeEntry("not connected", where, "memstore"))
    assert said in note and "memstore" in note
    assert (where == "user") == ("mnemolith connect" in note)


def disabled_here(cc):
    write(cc.json, {"mcpServers": {"mnemolith": SERVER},
                    "projects": {os.path.realpath(cc.project): {"disabledMcpServers": ["mnemolith"]}}})


def test_a_server_listed_in_disabled_mcp_servers_gets_no_older_entry_line_anywhere(cc, monkeypatch, capsys):
    disabled_here(cc)
    assert connect.older_entry_note(entry(cc)) == ""
    assert "older entry" not in say_status(cc, monkeypatch, capsys)
    assert "older entry" not in say_doctor(monkeypatch, capsys)
    assert tools(monkeypatch)["claude-code"]["older"] == ""


def test_unknown_because_the_files_dont_settle_it_says_so_not_that_it_couldnt_read_them(cc, monkeypatch, capsys):
    causes = {"disabled": lambda: disabled_here(cc),
              "managed": lambda: write(cc.managed / "managed-mcp.json", {"mcpServers": {"corp": SERVER}})}
    for name, make in causes.items():
        write(cc.json, {})
        make()
        result = entry(cc)
        assert result.state == "unknown" and result.unreadable is False
        doctor = say_doctor(monkeypatch, capsys)
        assert "Couldn't tell whether Claude Code uses Mnemolith" in doctor, name
        assert "Couldn't read Claude Code's settings" not in doctor
        tool = tools(monkeypatch)["claude-code"]
        assert tool["state"] == "unknown" and tool["note"].startswith("Couldn't tell whether Claude Code uses")
        assert "Couldn't check: claude-code" in say_status(cc, monkeypatch, capsys)
        if name == "managed":
            (cc.managed / "managed-mcp.json").unlink()


def test_unknown_because_a_file_couldnt_be_read_says_so(cc, monkeypatch, capsys):
    write(cc.json, "{oops")
    assert entry(cc).unreadable is True
    assert "Couldn't read Claude Code's settings" in say_doctor(monkeypatch, capsys)
    assert tools(monkeypatch)["claude-code"]["note"].startswith("Couldn't read Claude Code's settings")
    write(cc.json, {"mcpServers": {"mnemolith": SERVER}, "projects": 3})  # a garbled project section: unreadable
    assert entry(cc).unreadable is True


def claude_code_tool(monkeypatch):
    monkeypatch.setattr(connect, "detected", lambda: [])  # no `claude` on PATH
    return {t["id"]: t for t in ui.api_tools({}, {})["tools"]}["claude-code"]


def test_the_dashboard_says_not_installed_only_when_neither_claude_nor_its_config_exists(cc, monkeypatch):
    cc.config.rmdir()  # no config folder either
    assert claude_code_tool(monkeypatch)["installed"] is False
    cc.config.mkdir()  # a config folder is a sign of Claude Code
    assert claude_code_tool(monkeypatch)["installed"] is True
    cc.config.rmdir()
    write(cc.home / ".claude.json", {})
    monkeypatch.delenv("CLAUDE_CONFIG_DIR")
    assert claude_code_tool(monkeypatch)["installed"] is True


@pytest.mark.parametrize("make, state", [
    (lambda cc: write(cc.json, {"mcpServers": {"mnemolith": SERVER}}), "connected"),
    (lambda cc: write(cc.json, "{oops"), "unknown"),
    (lambda cc: write(cc.managed / "managed-mcp.json", {"mcpServers": {"corp": SERVER}}), "unknown"),
    (lambda cc: write(cc.json, {"mcpServers": {"memstore": SERVER}}), "not connected")])
def test_with_no_claude_on_path_a_config_still_shows_the_real_state_and_installed(cc, monkeypatch, make, state):
    make(cc)
    tool = claude_code_tool(monkeypatch)
    assert tool["state"] == state and tool["installed"] is True


def test_the_page_shows_the_unknown_row_whether_or_not_claude_is_installed():
    page = (ui.Path(ui.__file__).parent / "ui" / "index.html").read_text(encoding="utf-8")
    assert 'tool.state === "unknown" && tool.installed' not in page
    assert 'if (tool.state === "unknown") {' in page and "tool.note" in page


def test_a_garbled_claude_json_is_unknown_in_status_doctor_and_the_dashboard(cc, monkeypatch, capsys):
    write(cc.json, "{oops")
    status = say_status(cc, monkeypatch, capsys)
    assert "Couldn't check: claude-code" in status and ".claude.json" in status and "unknown" in status
    assert "run `mnemolith connect`" not in status
    doctor = say_doctor(monkeypatch, capsys)
    assert "Couldn't read Claude Code's settings" in doctor and "unknown" in doctor
    assert "claude-code is installed but not connected" not in doctor and "mnemolith connect claude-code" not in doctor
    tool = tools(monkeypatch)["claude-code"]
    assert tool["connected"] is False and tool["state"] == "unknown" and ".claude.json" in tool["detail"]


def test_status_says_unknown_for_an_unreadable_claude_desktop_extension_list_too(cc, tmp_path, monkeypatch, capsys):
    user_data = tmp_path / "Claude"
    user_data.mkdir()
    (user_data / "extensions-installations.json").write_text("{oops", encoding="utf-8")
    monkeypatch.setattr(connect, "claude_desktop_config", lambda: user_data / "claude_desktop_config.json")
    status = say_status(cc, monkeypatch, capsys)
    assert "Couldn't check: claude-desktop (couldn't read its list of extensions)" in status
    assert "run `mnemolith connect`" not in status


def test_the_dashboard_page_offers_no_connect_for_unknown():
    page = (ui.Path(ui.__file__).parent / "ui" / "index.html").read_text(encoding="utf-8")
    block = page[page.index('tool.state === "unknown"'):]
    block = block[:block.index("const word")]
    assert "Couldn’t check" in block
    assert "button" not in block and "onclick" not in block


# ---------- connect / disconnect never ask `claude mcp get` ----------

class FakeClaude:
    """Stands in for `claude`: records every call, and removes/adds entries in the scratch .claude.json like it."""
    def __init__(self, cc, monkeypatch):
        self.calls = []
        self.cc = cc
        monkeypatch.setattr(connect.shutil, "which", lambda name: "/fake/claude" if name == "claude" else None)
        monkeypatch.setattr(connect, "_claude", self)

    def __call__(self, *args):
        self.calls.append(args)
        assert args[1] != "get" and args[1] != "list", "this would start the configured server"
        data = json.loads(self.cc.json.read_text(encoding="utf-8")) if self.cc.json.exists() else {}
        servers = data.setdefault("mcpServers", {})
        code = 1
        if args[1] == "remove" and args[2] in servers and args[-1] == "user":
            del servers[args[2]]
            code = 0
        if args[1] == "add":
            servers[args[2]] = SERVER
            code = 0
        write(self.cc.json, data)
        return subprocess.CompletedProcess(args, code, "", "")


def test_connect_replaces_old_names_without_asking_get(cc, monkeypatch):
    write(cc.json, {"mcpServers": {"memstore": SERVER}})
    fake = FakeClaude(cc, monkeypatch)
    done, message = connect.connect_claude_code()
    assert done and "replaced the old `memstore` entry" in message
    assert ("mcp", "remove", "memstore", "--scope", "user") in fake.calls
    assert entry(cc)[:3] == ("connected", "user", "mnemolith")


def test_connect_when_nothing_is_there_only_adds(cc, monkeypatch):
    fake = FakeClaude(cc, monkeypatch)
    assert connect.connect_claude_code()[0]
    assert [c[1] for c in fake.calls] == ["add"]


def test_disconnect_removes_and_confirms_from_the_files(cc, monkeypatch):
    write(cc.json, {"mcpServers": {"mnemolith": SERVER}})
    FakeClaude(cc, monkeypatch)
    done, message = connect.disconnect_claude_code()
    assert done and "removed the MCP server" in message
    assert entry(cc).state == "not connected"


def test_disconnect_says_where_it_still_is_when_it_isnt_ours_to_remove(cc, monkeypatch):
    write(cc.managed / "managed-mcp.json", {"mcpServers": {"mnemolith": SERVER}})
    FakeClaude(cc, monkeypatch)
    done, message = connect.disconnect_claude_code()
    assert done is False and "managed" in message


def test_connect_with_no_claude_on_path_says_it_couldnt_find_the_command_not_that_claude_isnt_installed(cc, monkeypatch):
    monkeypatch.setattr(connect.shutil, "which", lambda name: None)
    monkeypatch.setattr(connect, "_claude", lambda *a: pytest.fail("claude ran"))
    done, message = connect.connect_claude_code()
    assert done is False and "isn't installed" not in message
    assert message == ("Couldn't find the `claude` command from here (the dashboard may have been started without it "
                       "on PATH). Open a terminal and run: `mnemolith connect claude-code`")


def test_doctor_says_unknown_once(cc, monkeypatch, capsys):
    disabled_here(cc)
    line = next(l for l in say_doctor(monkeypatch, capsys).splitlines() if "Couldn't tell" in l)
    assert line.endswith("Couldn't tell whether Claude Code uses Mnemolith (" + entry(cc).detail + ").")
    assert "is unknown" not in line and "so whether" not in line
    write(cc.json, "{oops")
    line = next(l for l in say_doctor(monkeypatch, capsys).splitlines() if "Couldn't read" in l)
    assert line.endswith("so whether Claude Code uses Mnemolith is unknown.")


def test_the_unknown_row_gives_the_note_its_own_sentence_and_doesnt_repeat_it():
    page = (ui.Path(ui.__file__).parent / "ui" / "index.html").read_text(encoding="utf-8")
    block = page[page.index('tool.state === "unknown"'):]
    block = block[:block.index("const word")]
    assert 'tool.note + "."' in block and "So it can’t tell" not in block
    assert 'startsWith("Couldn\'t read")' in block


def test_disconnect_with_no_claude_on_path_never_claims_success_while_the_entry_is_there(cc, monkeypatch):
    write(cc.json, {"mcpServers": {"mnemolith": SERVER}})
    monkeypatch.setattr(connect.shutil, "which", lambda name: None)
    monkeypatch.setattr(connect, "_claude", lambda *a: pytest.fail("claude ran"))
    done, message = connect.disconnect_claude_code()
    assert done is False and "no `claude` command on PATH" in message and "claude mcp remove mnemolith --scope user" in message


def test_disconnect_with_no_claude_on_path_and_nothing_there_is_fine(cc, monkeypatch):
    monkeypatch.setattr(connect.shutil, "which", lambda name: None)
    assert connect.disconnect_claude_code() == (True, "Claude Code: disconnected (it wasn't connected).")


def test_disconnect_when_the_plugin_still_brings_it_says_what_was_removed_and_how_to_turn_the_plugin_off(cc, monkeypatch):
    write(cc.json, {"mcpServers": {"mnemolith": SERVER}})
    install_plugin(cc)
    connect.add_instructions(connect.claude_instructions_file())
    FakeClaude(cc, monkeypatch)
    done, message = connect.disconnect_claude_code()
    assert done is False
    assert "removed the MCP server" in message and "plugin (mnemolith@mnemolith)" in message and "/plugin" in message
    assert "claude mcp remove" not in message
    assert not connect.claude_instructions_file().exists()  # our section was all of it: still cleaned up
    assert "mcpServers" in cc.json.read_text(encoding="utf-8") and "mnemolith" not in json.loads(
        cc.json.read_text(encoding="utf-8"))["mcpServers"]


def test_disconnect_names_the_project_mcp_json_when_that_is_where_it_still_is(cc, monkeypatch):
    project_file(cc)
    write(settings_path(cc, "user"), {"enableAllProjectMcpServers": True})
    FakeClaude(cc, monkeypatch)
    done, message = connect.disconnect_claude_code()
    assert done is False and "this project's .mcp.json" in message and "remove it from that file" in message


def test_disconnect_checks_the_old_names_too(cc, monkeypatch):
    write(cc.project / ".mcp.json", {"mcpServers": {"memstore": SERVER}})
    write(settings_path(cc, "user"), {"enableAllProjectMcpServers": True})
    FakeClaude(cc, monkeypatch)
    done, message = connect.disconnect_claude_code()
    assert done is False and "`memstore`" in message


def test_disconnect_stays_unknown_even_after_a_partial_removal(cc, monkeypatch):
    write(cc.json, {"mcpServers": {"mnemolith": SERVER}})
    write(cc.project / ".mcp.json", "{oops")  # can't tell whether the project lists it too
    FakeClaude(cc, monkeypatch)
    done, message = connect.disconnect_claude_code()
    assert done is False and "removed the MCP server" in message and "couldn't check that nothing is left" in message


# ---------- no subprocess ----------

def test_nothing_runs_a_subprocess_to_find_out(cc, monkeypatch, capsys):
    for name, where in [("run", subprocess), ("Popen", subprocess), ("check_output", subprocess),
                        ("check_call", subprocess), ("call", subprocess), ("system", os), ("popen", os)]:
        monkeypatch.setattr(where, name, lambda *a, **k: pytest.fail("a subprocess ran"))
    for data in (None, {"mcpServers": {"mnemolith": SERVER}}, "{oops"):
        if data is not None:
            write(cc.json, data)
        say_status(cc, monkeypatch, capsys)
        say_doctor(monkeypatch, capsys)
        tools(monkeypatch)
        connect.claude_code_connected()
        connect.claude_code_entry(cc.project)
