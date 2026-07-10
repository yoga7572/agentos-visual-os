import json

from tests.writeaudit import diff_manifests, snapshot
from tests.writeaudit_service import _jsonable_diff


def test_writeaudit_detects_one_byte_modification(tmp_path):
    fixture = tmp_path / "fixture"
    fixture.mkdir()
    target = fixture / "a.txt"
    target.write_text("abc", encoding="utf-8")
    before = snapshot(fixture)
    target.write_text("abd", encoding="utf-8")
    after = snapshot(fixture)
    diff = diff_manifests(before, after)
    assert len(diff) == 1
    assert diff[0]["path"] == "a.txt"
    assert diff[0]["change"] == "modified"


def test_writeaudit_service_json_mode_serializes_nonempty_diff(tmp_path):
    fixture = tmp_path / "fixture"
    fixture.mkdir()
    target = fixture / "a.txt"
    target.write_text("abc", encoding="utf-8")
    before = snapshot(fixture)
    target.write_text("abd", encoding="utf-8")
    after = snapshot(fixture)

    payload = {"diffs": [_jsonable_diff(diff) for diff in diff_manifests(before, after)]}

    encoded = json.dumps(payload, ensure_ascii=False)
    assert '"change": "modified"' in encoded
    assert payload["diffs"][0]["before"]["path"] == "a.txt"
    assert payload["diffs"][0]["after"]["path"] == "a.txt"
