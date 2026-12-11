"""Context slimming."""
import json

from gideon.gateway.slim import compress_history, slim_tool_result


def test_big_dict_gets_per_key_view_and_all_keys_show():
    # Fails if: reverted to hard-cutting the first N chars -> later keys (tail_key) are lost
    big = {"a": "x" * 20000, "b": "y" * 20000, "tail_key": "needle"}
    out = slim_tool_result(big, 3000)
    assert len(out) <= 3000 and "tail_key" in out and "needle" in out and "per-key view" in out


def test_small_result_untouched_and_nondict_truncated_with_note():
    # Fails if: small results are rewritten / a truncated long list carries no note
    assert json.loads(slim_tool_result({"k": 1})) == {"k": 1}
    out = slim_tool_result(["z" * 100] * 100, 500)
    assert len(out) <= 500 and "truncated," in out


def test_history_old_turns_compressed_recent_kept():
    # Fails if: the latest N lines get compressed / older ones don't
    rows = [f"Alex: 第{i}条 " + "话" * 300 for i in range(20)]
    out = compress_history(rows, budget=2500, keep_recent=3)
    assert all(r in out for r in rows[-3:]) and rows[0] not in out
    assert len(out) <= 2500 and "compressed to gists" in out


def test_short_history_verbatim():
    # Fails if: rewritten while under budget
    assert compress_history(["a: 1", "b: 2"]) == "a: 1\nb: 2"
