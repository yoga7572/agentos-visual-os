from __future__ import annotations

import json

import pytest
from httpx import ASGITransport, AsyncClient

from server import main
from server.adapters.hooks import HooksAdapter
from server.adapters.mcp_config import McpConfigAdapter
from server.adapters.skills import SkillsAdapter
from server.contracts import SourceResult
from server.redact import redact_json


def _skill(root, dirname: str, frontmatter: str, body: str = "body must not matter") -> None:
    path = root / dirname
    path.mkdir()
    (path / "SKILL.md").write_text(f"---\n{frontmatter}\n---\n{body}\n", encoding="utf-8")


def test_skills_collects_frontmatter_only_and_excludes_non_skill_entries(tmp_path):
    _skill(tmp_path, "alpha", "name: Alpha\ndescription: " + ("d" * 700))
    _skill(tmp_path, "beta", "name: Beta\ndescription: short")
    (tmp_path / ".system").mkdir()
    (tmp_path / "SKILLS-MAP.md").write_text("map", encoding="utf-8")
    (tmp_path / "not-a-dir").write_text("ignore", encoding="utf-8")

    result = SkillsAdapter(tmp_path).collect()

    assert result.status == "ok"
    assert result.data["count"] == 2
    assert [item["dir_name"] for item in result.data["items"]] == ["alpha", "beta"]
    assert len(result.data["items"][0]["description"]) == 500
    assert "body must not matter" not in json.dumps(result.to_dict())


def test_skills_degrades_per_item_for_missing_or_bad_frontmatter(tmp_path):
    (tmp_path / "missing-md").mkdir()
    (tmp_path / "no-frontmatter").mkdir()
    (tmp_path / "no-frontmatter" / "SKILL.md").write_text("name: nope\n", encoding="utf-8")
    (tmp_path / "bad-yaml").mkdir()
    (tmp_path / "bad-yaml" / "SKILL.md").write_text("---\nname: [\n---\n", encoding="utf-8")

    result = SkillsAdapter(tmp_path).collect()

    assert result.status == "degraded"
    assert result.error_code == "parse_error"
    assert result.partial is True
    assert result.data["count"] == 3
    assert all(item["errors"][0]["error_code"] == "parse_error" for item in result.data["items"])


def test_hooks_projects_only_basenames_and_marks_unverified_guard(tmp_path):
    settings = tmp_path / "settings.json"
    settings.write_text(
        json.dumps(
            {
                "hooks": {
                    "UserPromptSubmit": [
                        {
                            "matcher": "",
                            "hooks": [
                                {
                                    "type": "command",
                                    "command": '"/opt/homebrew/bin/node" "/Applications/Clawd/hooks/clawd-hook.js" UserPromptSubmit',
                                }
                            ],
                        }
                    ],
                    "PreToolUse": [
                        {
                            "matcher": "Bash",
                            "hooks": [{"type": "command", "command": f'"{tmp_path}/hooks/loop-redline-guard.sh"'}],
                        }
                    ],
                    "PermissionRequest": [{"matcher": "", "hooks": [{"type": "http", "url": "http://127.0.0.1:9/p"}]}],
                }
            }
        ),
        encoding="utf-8",
    )
    hooks_dir = tmp_path / "hooks"
    hooks_dir.mkdir()
    (hooks_dir / "loop-redline-guard.sh").write_text("#!/bin/sh\n", encoding="utf-8")

    result = HooksAdapter(settings, hooks_dir).collect()

    assert result.status == "ok"
    assert result.data["count"] == 3
    command_rows = [item for item in result.data["items"] if item["type"] == "command"]
    assert command_rows[0]["scripts"] == [{"basename": "clawd-hook.js", "path_unverified": True}]
    assert command_rows[1]["scripts"] == [{"basename": "loop-redline-guard.sh", "category": "guard"}]
    assert [item for item in result.data["items"] if item["event"] == "PermissionRequest"][0]["scripts"] == []
    assert "/Applications/Clawd" not in json.dumps(result.to_dict())


def test_hooks_script_candidates_do_not_treat_url_flag_values_as_paths(tmp_path):
    settings = tmp_path / "settings.json"
    settings.write_text(
        json.dumps(
            {
                "hooks": {
                    "UserPromptSubmit": [
                        {
                            "matcher": "",
                            "hooks": [
                                {
                                    "type": "command",
                                    "command": "python3 /x/y/script.py --notify-token=假token123456 --url=https://u:p@h/",
                                }
                            ],
                        }
                    ]
                }
            }
        ),
        encoding="utf-8",
    )

    result = HooksAdapter(settings, tmp_path / "hooks").collect()
    serialized = json.dumps(redact_json(result.to_dict()), ensure_ascii=False)

    assert result.status == "ok"
    assert result.data["items"][0]["scripts"] == [{"basename": "script.py", "path_unverified": True}]
    assert "u:p@h" not in serialized
    assert "假token123456" not in serialized


def test_hooks_failure_modes(tmp_path):
    missing = HooksAdapter(tmp_path / "missing.json").collect()
    assert (missing.status, missing.error_code) == ("error", "permission_denied")

    bad = tmp_path / "bad.json"
    bad.write_text("{", encoding="utf-8")
    bad_result = HooksAdapter(bad).collect()
    assert (bad_result.status, bad_result.error_code) == ("error", "parse_error")

    no_hooks = tmp_path / "no-hooks.json"
    no_hooks.write_text("{}", encoding="utf-8")
    empty = HooksAdapter(no_hooks).collect()
    assert (empty.status, empty.error_code, empty.data["count"]) == ("empty", "none", 0)


def test_mcp_config_allowlist_strips_secrets_and_url_userinfo(tmp_path):
    config = tmp_path / ".claude.json"
    config.write_text(
        json.dumps(
            {
                "mcpServers": {
                    "remote": {
                        "type": "http",
                        "url": "https://user:pass@example.com:8443/path?api_key=AIzaFAKEFAKEFAKEFAKEFAKEFAKE",
                        "headers": {"X-Goog-Api-Key": "AIzaFAKEFAKEFAKEFAKEFAKEFAKE", "Authorization": "Bearer secretsecretsecretsecret"},
                    },
                    "local": {
                        "type": "stdio",
                        "command": "/usr/local/bin/my-mcp",
                        "args": ["--token", "ghp_FAKEFAKEFAKEFAKEFAKEFAKEFAKEFAKE"],
                        "env": {"API_TOKEN": "sk-proj-FAKEFAKEFAKEFAKEFAKEFAKE"},
                    },
                },
                "globalMcpServers": {},
            }
        ),
        encoding="utf-8",
    )

    result = McpConfigAdapter(config).collect()
    serialized = json.dumps(redact_json(result.to_dict()), ensure_ascii=False)

    assert result.status == "ok"
    assert result.data["items"] == [
        {"name": "remote", "state": "declared", "section": "mcpServers", "type": "http", "url_host": "example.com:8443"},
        {"name": "local", "state": "declared", "section": "mcpServers", "type": "stdio", "command_basename": "my-mcp"},
    ]
    for forbidden in ["X-Goog", "api_key", "Bearer ", "user:pass", "@", "FAKEFAKE", "headers", "env", "args"]:
        assert forbidden not in serialized


def test_mcp_config_failure_modes(tmp_path):
    missing = McpConfigAdapter(tmp_path / "missing.json").collect()
    assert (missing.status, missing.error_code) == ("error", "permission_denied")

    bad = tmp_path / "bad.json"
    bad.write_text("{", encoding="utf-8")
    bad_result = McpConfigAdapter(bad).collect()
    assert (bad_result.status, bad_result.error_code) == ("error", "parse_error")

    no_mcp = tmp_path / "no-mcp.json"
    no_mcp.write_text("{}", encoding="utf-8")
    empty = McpConfigAdapter(no_mcp).collect()
    assert (empty.status, empty.error_code, empty.data["count"]) == ("empty", "none", 0)


@pytest.mark.anyio
async def test_source_detail_paginates_cached_items(monkeypatch):
    class FakeScheduler:
        def source(self, source_id):
            assert source_id == "skills"
            return SourceResult(status="ok", reason="fixture", data={"items": [{"n": n} for n in range(5)], "count": 5}).to_dict()

        def overview(self):
            return []

    monkeypatch.setattr(main, "scheduler", FakeScheduler())

    async with AsyncClient(transport=ASGITransport(app=main.app), base_url="http://test") as client:
        response = await client.get("/api/sources/skills?page=2&limit=2")

    assert response.status_code == 200
    payload = response.json()
    assert payload["data"]["items"] == [{"n": 2}, {"n": 3}]
    assert payload["data"]["limit"] == 2
    assert payload["data"]["total_items"] == 5
