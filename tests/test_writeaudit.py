from tests.writeaudit import diff_manifests, snapshot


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
