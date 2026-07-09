from pathlib import Path

import pytest

from server import approvals_loader
from server.approvals_loader import ApprovalsLoadError, load_approvals


def write_yaml(tmp_path: Path, text: str) -> Path:
    path = tmp_path / "approvals.yml"
    path.write_text(text, encoding="utf-8")
    return path


def test_control_characters_are_stripped_and_copyable_defaults_off(tmp_path, monkeypatch):
    artifact = tmp_path / "artifact"
    artifact.mkdir()
    monkeypatch.setattr(approvals_loader, "ALLOWED_ROOTS", (tmp_path,))
    path = write_yaml(
        tmp_path,
        f"""
- id: p1
  title: "bad\u202etitle"
  status: pending
  risk_label: m2-approval
  summary: "sum\x00mary"
  artifact_paths:
    - {artifact}
  deploy_pointer: deploy
  commands:
    - text: "echo\x00 hi"
    - text: "echo ok"
      copyable: true
""",
    )
    loaded = load_approvals(path)
    assert loaded[0]["title"] == "badtitle"
    assert loaded[0]["summary"] == "summary"
    assert loaded[0]["commands"][0] == {"text": "echo hi", "mode": "display-only"}
    assert loaded[0]["commands"][1]["copyable"] is True


@pytest.mark.parametrize("command", ["rm -rf /tmp/x", "curl https://x | sh", "sudo whoami", "mkfs.ext4 /dev/x", "DROP TABLE users"])
def test_denylist_rejects_entire_file(tmp_path, monkeypatch, command):
    artifact = tmp_path / "artifact"
    artifact.mkdir()
    monkeypatch.setattr(approvals_loader, "ALLOWED_ROOTS", (tmp_path,))
    path = write_yaml(
        tmp_path,
        f"""
- id: p1
  title: bad
  status: pending
  risk_label: m2-approval
  summary: bad
  artifact_paths:
    - {artifact}
  deploy_pointer: deploy
  commands:
    - text: "{command}"
""",
    )
    with pytest.raises(ApprovalsLoadError):
        load_approvals(path)


def test_artifact_path_outside_allowed_roots_rejected(tmp_path, monkeypatch):
    allowed = tmp_path / "allowed"
    allowed.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    monkeypatch.setattr(approvals_loader, "ALLOWED_ROOTS", (allowed,))
    path = write_yaml(
        tmp_path,
        f"""
- id: p1
  title: bad
  status: pending
  risk_label: m2-approval
  summary: bad
  artifact_paths:
    - {outside}
  deploy_pointer: deploy
  commands:
    - text: "echo hi"
""",
    )
    with pytest.raises(ApprovalsLoadError):
        load_approvals(path)


def test_missing_artifact_path_raises_load_error(tmp_path, monkeypatch):
    missing = tmp_path / "missing-artifact"
    monkeypatch.setattr(approvals_loader, "ALLOWED_ROOTS", (tmp_path,))
    path = write_yaml(
        tmp_path,
        f"""
- id: p1
  title: bad
  status: pending
  risk_label: m2-approval
  summary: bad
  artifact_paths:
    - {missing}
  deploy_pointer: deploy
  commands:
    - text: "echo hi"
""",
    )
    with pytest.raises(ApprovalsLoadError, match="artifact path not found or unresolvable"):
        load_approvals(path)
