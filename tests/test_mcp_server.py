import asyncio
import json
from datetime import datetime

import pytest
from mcp import Client

from app import llm, storage
from mcp_server import server as mcp_server


def _call(name: str, arguments: dict):
    async def _run():
        async with Client(mcp_server.server) as client:
            return await client.call_tool(name, arguments)

    return asyncio.run(_run())


def _call_ok(name: str, arguments: dict) -> dict:
    result = _call(name, arguments)
    assert not result.is_error, result.content[0].text
    return json.loads(result.content[0].text)


def _call_error(name: str, arguments: dict) -> str:
    result = _call(name, arguments)
    assert result.is_error
    return result.content[0].text


def _list_tools() -> dict:
    async def _run():
        async with Client(mcp_server.server) as client:
            return await client.list_tools()

    return {t.name: t for t in asyncio.run(_run()).tools}


@pytest.fixture
def registered_profile(isolated_data_dir):
    storage.save_skill_sheet("Python 5年")
    storage.save_work_style({"remote_options": ["フルリモート"]})


@pytest.fixture
def fake_evaluate(monkeypatch, make_evaluation):
    calls = []

    def _fake(skill_sheet_text, work_style_text, job_posting_text):
        calls.append((skill_sheet_text, work_style_text, job_posting_text))
        return make_evaluation(
            fit_score=72,
            fit_label="応募推奨",
            required_skills=[
                {"skill": "Python 3年以上", "required": True, "meets": "○", "reason": "実務5年"}
            ],
            concerns=["単価の記載なし"],
            questions_to_ask=["単価レンジを教えてください"],
            application_letter="はじめまして。",
        )

    monkeypatch.setattr(llm, "evaluate", _fake)
    return calls


def test_tools_are_registered_with_japanese_descriptions():
    tools = _list_tools()
    assert set(tools) == {"evaluate_job", "generate_application", "list_history", "record_result"}
    for tool in tools.values():
        assert tool.description
        for prop in tool.input_schema["properties"].values():
            assert prop.get("description"), f"{tool.name}の引数に説明がない"


def test_record_result_outcome_enum_matches_web_options():
    schema = _list_tools()["record_result"].input_schema
    assert schema["properties"]["outcome"]["enum"] == [*storage.OUTCOME_OPTIONS, "未記録に戻す"]


def _raise_os_error(*a, **k):
    raise OSError("Permission denied: data/history.jsonl")


@pytest.mark.parametrize(
    ("patched", "tool", "arguments"),
    [
        ("load_history", "list_history", {}),
        ("load_history", "generate_application", {"history_id": "x"}),
        ("update_history_outcome", "record_result", {"history_id": "x", "outcome": "オファー"}),
        ("load_skill_sheet", "evaluate_job", {"job_posting_text": "Python募集"}),
    ],
)
def test_storage_errors_are_reported_with_cause(isolated_data_dir, monkeypatch, patched, tool, arguments):
    """ToolError以外の例外はMCP SDKが本文を隠すため、原因が伝わる形に変換して返すこと。"""
    monkeypatch.setattr(storage, patched, _raise_os_error)

    message = _call_error(tool, arguments)

    assert "Permission denied" in message
    assert "data/" in message


def test_evaluate_job_returns_result_and_saves_history(registered_profile, fake_evaluate):
    data = _call_ok("evaluate_job", {"job_posting_text": "Python募集", "job_title": "案件A"})

    assert data["fit_score"] == 72
    assert data["fit_label"] == "応募推奨"
    assert data["required_skills"][0]["meets"] == "○"
    assert data["concerns"] == ["単価の記載なし"]
    assert data["questions_to_ask"] == ["単価レンジを教えてください"]
    assert "application_letter" not in data

    history = storage.load_history()
    assert len(history) == 1
    assert history[0]["id"] == data["history_id"]
    assert history[0]["job_title"] == "案件A"

    skill_sheet, work_style_text, posting = fake_evaluate[0]
    assert skill_sheet == "Python 5年"
    assert "フルリモート" in work_style_text
    assert posting == "Python募集"


def test_evaluate_job_without_title_uses_placeholder(registered_profile, fake_evaluate):
    _call_ok("evaluate_job", {"job_posting_text": "Python募集"})
    assert storage.load_history()[0]["job_title"] == "(タイトル未入力)"


def test_evaluate_job_without_skill_sheet_is_error(isolated_data_dir, fake_evaluate):
    message = _call_error("evaluate_job", {"job_posting_text": "Python募集"})
    assert "スキルシート" in message
    assert fake_evaluate == []


def test_evaluate_job_with_blank_posting_is_error(registered_profile, fake_evaluate):
    message = _call_error("evaluate_job", {"job_posting_text": "   "})
    assert "求人票" in message
    assert fake_evaluate == []


def test_evaluate_job_llm_failure_is_error_and_not_saved(registered_profile, monkeypatch):
    def _fail(*a, **k):
        raise RuntimeError("ANTHROPIC_API_KEY が設定されていません。")

    monkeypatch.setattr(llm, "evaluate", _fail)
    message = _call_error("evaluate_job", {"job_posting_text": "Python募集"})
    assert "ANTHROPIC_API_KEY" in message
    assert storage.load_history() == []


def _fail_append(*a, **k):
    raise OSError("No space left on device")


def test_evaluate_job_returns_result_even_if_history_save_fails(
    registered_profile, fake_evaluate, monkeypatch
):
    """判定は課金済みなので、履歴の保存に失敗しても結果は捨てずに返すこと（Web版と同じ方針）。"""
    monkeypatch.setattr(storage, "append_history", _fail_append)

    data = _call_ok("evaluate_job", {"job_posting_text": "Python募集"})

    assert data["history_id"] is None
    assert data["fit_score"] == 72
    assert "No space left on device" in data["warning"]
    # history_idがなく後から取り出せないため、保存失敗時だけは応募文も返す
    assert data["application_letter"] == "はじめまして。"


def test_generate_application_returns_letter_even_if_history_save_fails(
    registered_profile, fake_evaluate, monkeypatch
):
    monkeypatch.setattr(storage, "append_history", _fail_append)

    data = _call_ok("generate_application", {"job_posting_text": "Python募集"})

    assert data["history_id"] is None
    assert data["application_letter"] == "はじめまして。"
    assert "warning" in data


def test_evaluate_job_has_no_warning_when_saved(registered_profile, fake_evaluate):
    assert "warning" not in _call_ok("evaluate_job", {"job_posting_text": "Python募集"})


def test_generate_application_from_history_does_not_call_llm(registered_profile, fake_evaluate):
    entry = storage.append_history("案件A", "求人票", {"fit_score": 50, "application_letter": "保存済みの応募文"})

    data = _call_ok("generate_application", {"history_id": entry["id"]})

    assert data == {"history_id": entry["id"], "application_letter": "保存済みの応募文"}
    assert fake_evaluate == []


def test_generate_application_from_posting_evaluates_and_saves(registered_profile, fake_evaluate):
    data = _call_ok("generate_application", {"job_posting_text": "Python募集", "job_title": "案件B"})

    assert data["application_letter"] == "はじめまして。"
    history = storage.load_history()
    assert history[0]["id"] == data["history_id"]
    assert history[0]["job_title"] == "案件B"
    assert len(fake_evaluate) == 1


def test_generate_application_unknown_history_id_is_error(registered_profile, fake_evaluate):
    message = _call_error("generate_application", {"history_id": "no-such-id"})
    assert "履歴" in message


def test_generate_application_without_arguments_is_error(registered_profile, fake_evaluate):
    message = _call_error("generate_application", {})
    assert "history_id" in message
    assert fake_evaluate == []


def test_generate_application_with_both_arguments_is_error(registered_profile, fake_evaluate):
    message = _call_error("generate_application", {"history_id": "x", "job_posting_text": "y"})
    assert "どちらか一方" in message
    assert fake_evaluate == []


def _seed_history(scores: list[int]) -> list[dict]:
    return [storage.append_history(f"案件{i}", "求人票", {"fit_score": s, "fit_label": "要検討"})
            for i, s in enumerate(scores)]


def test_list_history_sorts_by_date_newest_first(isolated_data_dir):
    entries = _seed_history([30, 80, 50])

    data = _call_ok("list_history", {})

    assert [e["id"] for e in data["entries"]] == [entries[2]["id"], entries[1]["id"], entries[0]["id"]]
    assert data["total"] == 3
    first = data["entries"][0]
    assert set(first) == {"id", "timestamp", "job_title", "fit_score", "fit_label", "outcome", "outcome_reason"}


def test_list_history_returns_timestamp_in_jst(isolated_data_dir):
    """Web版の履歴表示（JST）と日付がずれないよう、判定日時はJSTで返すこと。"""
    entry = _seed_history([60])[0]

    returned = _call_ok("list_history", {})["entries"][0]["timestamp"]

    assert returned.endswith("+09:00")
    assert datetime.fromisoformat(returned) == datetime.fromisoformat(entry["timestamp"])


def test_list_history_sorts_by_score_and_limits(isolated_data_dir):
    _seed_history([30, 80, 50, 70])

    data = _call_ok("list_history", {"sort": "score", "limit": 2})

    assert [e["fit_score"] for e in data["entries"]] == [80, 70]
    assert data["total"] == 4


def test_list_history_empty(isolated_data_dir):
    assert _call_ok("list_history", {}) == {"total": 0, "entries": []}


def test_list_history_rejects_out_of_range_limit(isolated_data_dir):
    _call_error("list_history", {"limit": 51})
    _call_error("list_history", {"limit": 0})


def test_record_result_updates_history(isolated_data_dir):
    entry = _seed_history([60])[0]

    data = _call_ok("record_result", {"history_id": entry["id"], "outcome": "書類選考で見送り", "reason": "経験年数不足"})

    assert data == {"ok": True, "history_id": entry["id"], "outcome": "書類選考で見送り"}
    saved = storage.load_history()[0]
    assert saved["outcome"] == "書類選考で見送り"
    assert saved["outcome_reason"] == "経験年数不足"


def test_record_result_without_reason_keeps_existing_reason(isolated_data_dir):
    entry = _seed_history([60])[0]
    _call_ok("record_result", {"history_id": entry["id"], "outcome": "エントリー中", "reason": "単価交渉中"})

    _call_ok("record_result", {"history_id": entry["id"], "outcome": "オファー"})

    saved = storage.load_history()[0]
    assert saved["outcome"] == "オファー"
    assert saved["outcome_reason"] == "単価交渉中"


def test_record_result_with_empty_reason_clears_it(isolated_data_dir):
    entry = _seed_history([60])[0]
    _call_ok("record_result", {"history_id": entry["id"], "outcome": "エントリー中", "reason": "単価交渉中"})

    _call_ok("record_result", {"history_id": entry["id"], "outcome": "オファー", "reason": ""})

    assert storage.load_history()[0]["outcome_reason"] == ""


def test_record_result_can_reset_to_unrecorded(isolated_data_dir):
    entry = _seed_history([60])[0]
    _call_ok("record_result", {"history_id": entry["id"], "outcome": "オファー", "reason": "誤記録"})

    data = _call_ok("record_result", {"history_id": entry["id"], "outcome": "未記録に戻す", "reason": ""})

    assert data["outcome"] == ""
    saved = storage.load_history()[0]
    assert saved["outcome"] == ""
    assert saved["outcome_reason"] == ""


def test_record_result_reset_without_reason_also_clears_reason(isolated_data_dir):
    """取り消したのに理由メモだけ残ると、誤記録の痕跡が履歴に残り続けるため、メモも消すこと。"""
    entry = _seed_history([60])[0]
    _call_ok("record_result", {"history_id": entry["id"], "outcome": "オファー", "reason": "誤記録"})

    _call_ok("record_result", {"history_id": entry["id"], "outcome": "未記録に戻す"})

    saved = storage.load_history()[0]
    assert saved["outcome"] == ""
    assert saved["outcome_reason"] == ""


def test_record_result_reset_ignores_given_reason(isolated_data_dir):
    """「未記録に戻す」は記録前の状態に完全に戻す操作なので、渡された理由も保存しないこと。"""
    entry = _seed_history([60])[0]
    _call_ok("record_result", {"history_id": entry["id"], "outcome": "オファー", "reason": "誤記録"})

    _call_ok("record_result", {"history_id": entry["id"], "outcome": "未記録に戻す", "reason": "誤記録のため"})

    saved = storage.load_history()[0]
    assert saved["outcome"] == ""
    assert saved["outcome_reason"] == ""


@pytest.mark.parametrize(
    ("write_invalid", "tool", "arguments"),
    [
        (lambda: storage.SKILL_SHEET_PATH.write_bytes(b"\x82\xa0\xff"), "evaluate_job", {"job_posting_text": "Python募集"}),
        (lambda: storage.HISTORY_PATH.write_bytes(b'{"id": "\xe3\x81'), "list_history", {}),
    ],
)
def test_invalid_utf8_in_data_files_is_reported_with_cause(
    isolated_data_dir, fake_evaluate, write_invalid, tool, arguments
):
    isolated_data_dir.mkdir(parents=True, exist_ok=True)
    write_invalid()

    message = _call_error(tool, arguments)

    assert "data/" in message
    assert "decode" in message


def test_record_result_rejects_unknown_outcome(isolated_data_dir):
    entry = _seed_history([60])[0]
    _call_error("record_result", {"history_id": entry["id"], "outcome": "書類で見送り"})
    assert storage.load_history()[0]["outcome"] == ""


def test_record_result_unknown_history_id_is_error(isolated_data_dir):
    _seed_history([60])
    message = _call_error("record_result", {"history_id": "no-such-id", "outcome": "オファー"})
    assert "履歴" in message
