import json
import tomllib

import pytest

from workcard import integrations


@pytest.fixture
def homes(tmp_path, monkeypatch):
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude"))
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex"))
    monkeypatch.setenv("FOREMAN_NO_VENDOR_CLI", "1")
    monkeypatch.setenv("FOREMAN_HOME", str(tmp_path / "fm"))
    return tmp_path


def test_same_skill_and_commands_for_both_vendors(homes):
    integrations.install("all")
    for root, cmd_dir in (("claude", "commands"), ("codex", "prompts")):
        skill = (homes / root / "skills" / "foreman" / "SKILL.md").read_text(encoding="utf-8")
        assert skill.startswith("---\nname: foreman\n")
        assert sorted(p.name for p in (homes / root / cmd_dir).glob("work-*.md")) == \
            ["work-approve.md", "work-breakdown.md", "work-recipe.md", "work-status.md", "work-task.md"]


def test_codex_config_is_idempotent_and_preserves_other_settings(homes):
    cfg = homes / "codex" / "config.toml"
    cfg.parent.mkdir(parents=True)
    cfg.write_text('model = "gpt-5"\n\n[mcp_servers.other]\ncommand = "x"\n', encoding="utf-8")
    integrations.install("codex")
    assert any("skip" in l for l in integrations.install("codex"))
    integrations.install("codex", force=True)
    data = tomllib.loads(cfg.read_text(encoding="utf-8"))
    assert data["model"] == "gpt-5" and data["mcp_servers"]["other"]["command"] == "x"
    fm = data["mcp_servers"]["foreman"]
    assert fm["args"] == ["-m", "workcard", "mcp"] and fm["env"]["WORKCARD_HOME"].endswith("fm")
    assert cfg.read_text(encoding="utf-8").count("[mcp_servers.foreman]") == 1


def test_claude_without_cli_prints_manual_registration(homes):
    out = integrations.install("claude")
    assert any("claude mcp add-json --scope user foreman" in l for l in out)


def test_claude_plugin_layout(homes):
    integrations.install("claude-plugin", out=str(homes / "plugin"))
    root = homes / "plugin"
    market = json.loads((root / ".claude-plugin" / "marketplace.json").read_text())
    assert market["plugins"][0]["source"] == "./foreman"
    assert json.loads((root / "foreman" / ".claude-plugin" / "plugin.json").read_text())["name"] == "foreman"
    assert json.loads((root / "foreman" / ".mcp.json").read_text())["mcpServers"]["foreman"]["args"] == ["mcp"]
    assert (root / "foreman" / "skills" / "foreman" / "SKILL.md").exists()
    assert (root / "foreman" / "commands" / "work-breakdown.md").exists()


def test_repo_integration_never_overwrites_project_instructions(tmp_path):
    (tmp_path / "AGENTS.md").write_text("# Our rules\nUse tabs.\n", encoding="utf-8")
    (tmp_path / "CLAUDE.md").write_text("Project notes.\n@AGENTS.md\n", encoding="utf-8")
    first = integrations.install("repo", out=str(tmp_path))
    agents = (tmp_path / "AGENTS.md").read_text(encoding="utf-8")
    assert agents.startswith("# Our rules\nUse tabs.\n") and "Workcard working protocol" in agents
    claude = (tmp_path / "CLAUDE.md").read_text(encoding="utf-8")
    assert claude.startswith("Project notes.\n@AGENTS.md\n") and claude.count("@AGENTS.md") == 1
    assert "appended" in first[0]
    again = integrations.install("repo", out=str(tmp_path))
    assert all("already up to date" in line for line in again)
    assert (tmp_path / "AGENTS.md").read_text(encoding="utf-8").count("foreman:begin") == 1
    (tmp_path / "AGENTS.md").write_text(agents.replace("Workcard working protocol", "old text"), encoding="utf-8")
    assert "updated" in integrations.install("repo", out=str(tmp_path))[0]
    assert (tmp_path / "AGENTS.md").read_text(encoding="utf-8").startswith("# Our rules\nUse tabs.\n")


def test_repo_integration_creates_files_when_missing(tmp_path):
    integrations.install("repo", out=str(tmp_path))
    assert "@AGENTS.md" in (tmp_path / "CLAUDE.md").read_text(encoding="utf-8")
    assert "foreman:end" in (tmp_path / "AGENTS.md").read_text(encoding="utf-8")
