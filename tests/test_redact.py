import json

from server.redact import redact_json, redact_string


CASES = [
    ("sk-ant-" + "a" * 24, "openai"),
    ("prefix sk-proj-" + "A" * 40 + " suffix", "openai"),
    ("AKIAABCDEFGHIJKLMNOP", "aws_access_key"),
    ("ghp_" + "a" * 36, "github_token"),
    ("github_pat_" + "A" * 22 + "_" + "B" * 20, "github_pat"),
    ("glpat-" + "aB_" * 8, "gitlab_pat"),
    ("hf_" + "a" * 32, "huggingface"),
    ("AIza" + "a" * 32, "google_api_key"),
    ("xoxb-123456789012-ABCDEFGHIJKL", "slack_token"),
    ("xoxp-123456789012-ABCDEFGHIJKL", "slack_token"),
    ("Bearer " + "a" * 48, "bearer"),
    ("eyJ" + "a" * 20 + "." + "b" * 20 + "." + "c" * 20, "jwt"),
    ("-----BEGIN PRIVATE KEY-----\n" + "A" * 64 + "\n-----END PRIVATE KEY-----", "pem"),
    ("https://user:pass@example.com/a", "url_userinfo"),
    ("https://example.com/cb?token=abc123456789&ok=1", "query"),
    ("cookie=abc123456789", "key_value"),
    ("password = hunter2", "key_value"),
    ("api_key=" + "z" * 20, "key_value"),
    ("a" * 40, "long_hex"),
    ("sk-A1b2-C3d4_E5f6-G7h8_I9j0-K1l2_M3n4-O5p6", "openai_generic"),
    ("sk-T3BlbkFJ_A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8S9t0", "openai_generic"),
    ("QUJD" * 16, "long_b64"),
    ("中文混排ghp_" + "b" * 36 + "结束", "github_token"),
    ("sk\x00-proj-" + "C" * 36, "openai"),
]


def test_redact_adversarial_strings_cover_secret_shapes():
    assert len(CASES) >= 20
    for raw, secret_type in CASES:
        redacted = redact_string(raw)
        assert f"[REDACTED:{secret_type}]" in redacted
        assert raw.replace("\x00", "") not in redacted


def test_redact_recurses_nested_lists_and_dicts_without_redacting_keys():
    data = {
        "keep_ghp_key_name": [
            {"level2": "safe"},
            {"deep": {"token": "Bearer " + "B" * 40}},
        ]
    }
    redacted = redact_json(data)
    assert "keep_ghp_key_name" in redacted
    assert redacted["keep_ghp_key_name"][1]["deep"]["token"] == "[REDACTED:bearer]"


def test_redact_control_injected_url_query_and_chinese_boundary():
    raw = "提示：https://u:p@example.com/path?cookie=abc\u202esecret&name=正常"
    redacted = redact_string(raw)
    assert "[REDACTED:url_userinfo]" in redacted
    assert "[REDACTED:query]" in redacted
    assert "\u202e" not in redacted


def test_redact_prefix_tripwire_covers_chinese_mixed_secret_fragments():
    serialized = json.dumps(
        redact_json({"k": "sk-ant-假串deadbeef1234567890abcdefgh"}),
        ensure_ascii=False,
    )
    assert "[REDACTED:prefix_tripwire]" in serialized
    for forbidden in ["sk-ant-", "假串", "deadbeef", "1234567890", "abcdefgh"]:
        assert forbidden not in serialized

    serialized = json.dumps(redact_json({"k": "ghp_中文断裂abcdef123456"}), ensure_ascii=False)
    assert "[REDACTED:prefix_tripwire]" in serialized
    for forbidden in ["ghp_", "中文断裂", "abcdef123456"]:
        assert forbidden not in serialized

    assert redact_string("这是sk测试文案") == "这是sk测试文案"
