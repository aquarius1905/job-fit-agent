"""Claude Codeなどから案件の判定を呼び出すためのMCPサーバー（stdio）。

判定ロジックはapp.llm / app.storageをそのまま呼ぶだけで、ここでは複製しない。
スキルシート・働き方の希望条件・履歴は、Web版の個人利用モードと同じdata/を使う。
"""
from __future__ import annotations

import json
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime
from typing import Annotated, Literal
from zoneinfo import ZoneInfo

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from pydantic import Field

from app import llm, storage

UNTITLED = "(タイトル未入力)"
HISTORY_LIMIT_MAX = 50
JST = ZoneInfo("Asia/Tokyo")

OUTCOME_RESET = "未記録に戻す"
Outcome = Literal[tuple([*storage.OUTCOME_OPTIONS, OUTCOME_RESET])]

server = MCPServer(
    "job-fit-agent",
    instructions=(
        "フリーランス/業務委託エンジニア向けの案件適合度判定ツール。"
        "事前にWeb版（/skill-sheet）で登録したスキルシートと働き方の希望条件を使って、"
        "求人票を判定する。判定結果は履歴に保存され、history_idで応募文の取得や選考結果の記録ができる。"
    ),
)


@contextmanager
def _storage_errors() -> Iterator[None]:
    """MCP SDKはToolError以外の例外の本文を利用者に返さないため、原因が伝わる形に変換する。"""
    try:
        yield
    except (OSError, json.JSONDecodeError, UnicodeDecodeError) as e:
        raise ToolError(f"data/のファイルの読み書きに失敗しました: {e}") from e


def _evaluate_and_save(job_posting_text: str, job_title: str) -> tuple[dict, dict]:
    """判定して履歴に保存し、(判定結果, 戻り値に含めるhistory_id等)を返す。

    判定は課金済みのため、保存に失敗しても例外にせず、history_idをNoneにして警告と応募文を添える。
    """
    with _storage_errors():
        skill_sheet = storage.load_skill_sheet()
        work_style = storage.load_work_style()
    if not skill_sheet:
        raise ToolError(
            "スキルシートが登録されていません。先にWeb版の/skill-sheetでスキルシートを登録してください。"
        )
    if not job_posting_text.strip():
        raise ToolError("求人票のテキストが空です。求人票の本文を渡してください。")

    work_style_text = llm.compose_work_style_text(work_style)
    try:
        result = llm.evaluate(skill_sheet, work_style_text, job_posting_text)
    except Exception as e:  # noqa: BLE001
        raise ToolError(f"判定に失敗しました: {e}") from e

    try:
        entry = storage.append_history(job_title or UNTITLED, job_posting_text, result)
    except Exception as e:  # noqa: BLE001
        return result, {
            "history_id": None,
            "warning": (
                f"履歴への保存に失敗しました（{e}）。history_idがなく後から取り出せないため、"
                "判定結果と合わせて応募文（application_letter）も返します。"
                "この案件はrecord_resultで選考結果を記録できません。"
            ),
            "application_letter": result.get("application_letter", ""),
        }
    return result, {"history_id": entry["id"]}


def _find_history(history_id: str) -> dict:
    with _storage_errors():
        entries = storage.load_history()
    entry = next((e for e in entries if e.get("id") == history_id), None)
    if entry is None:
        raise ToolError(
            f"history_id「{history_id}」の履歴が見つかりません。list_historyで正しいIDを確認してください。"
        )
    return entry


JobPostingText = Annotated[
    str,
    Field(
        description=(
            "求人票の本文テキスト。必須スキル・歓迎スキル・勤務形態（リモート可否・稼働日数）・単価などが"
            "書かれた部分を要約せずにそのまま渡す。省略すると判定精度が落ちる。"
        )
    ),
]
JobTitle = Annotated[
    str,
    Field(description="履歴に表示する案件名（例:「○○社 バックエンドエンジニア」）。省略可。"),
]
HistoryId = Annotated[
    str,
    Field(description="判定履歴のID。evaluate_job・generate_application・list_historyの結果に含まれるhistory_id（またはid）。"),
]


@server.tool(
    description=(
        "求人票を、登録済みのスキルシートと働き方の希望条件に照らして判定する。"
        "必須・歓迎スキルごとの充足度（○=満たす／△=関連経験はあるが年数・範囲が不足または不明瞭／×=満たさない）と根拠、"
        "働き方の希望条件との合致、総合スコア（0〜100）、懸念点、案件担当者への確認質問を返す。"
        "判定結果は自動で履歴に保存され、戻り値のhistory_idで応募文の取得（generate_application）や"
        "選考結果の記録（record_result）ができる。"
        "Claude APIを1回呼ぶため数十秒かかり、費用も発生する。同じ求人票を何度も判定しないこと。"
    )
)
def evaluate_job(job_posting_text: JobPostingText, job_title: JobTitle = "") -> dict:
    result, saved = _evaluate_and_save(job_posting_text, job_title)
    return {
        **saved,
        "fit_score": result.get("fit_score"),
        "fit_label": result.get("fit_label"),
        "required_skills": result.get("required_skills", []),
        "work_style_fit": result.get("work_style_fit", []),
        "concerns": result.get("concerns", []),
        "questions_to_ask": result.get("questions_to_ask", []),
    }


@server.tool(
    description=(
        "求人票に対して、そのまま送れる日本語の応募文を返す。"
        "history_idかjob_posting_textのどちらか一方だけを指定する。"
        "evaluate_jobで判定済みの案件はhistory_idを指定すること（保存済みの応募文を返すだけで、APIを呼ばず費用もかからない）。"
        "job_posting_textを指定すると、判定をもう一度最初から行う（数十秒かかり費用が発生する）。"
        "その判定結果も履歴に保存され、history_idを返す。"
    )
)
def generate_application(
    history_id: Annotated[
        str | None,
        Field(description="evaluate_jobで判定済みの案件のhistory_id。判定済みの案件ではこちらを指定する。"),
    ] = None,
    job_posting_text: Annotated[
        str | None,
        Field(description="まだ判定していない求人票の本文テキスト。history_idを指定する場合は省略する。"),
    ] = None,
    job_title: JobTitle = "",
) -> dict:
    if history_id and job_posting_text:
        raise ToolError("history_idとjob_posting_textはどちらか一方だけを指定してください。")
    if history_id:
        entry = _find_history(history_id)
        letter = entry.get("evaluation", {}).get("application_letter")
        if not letter:
            raise ToolError("この履歴には応募文が保存されていません。")
        return {"history_id": entry["id"], "application_letter": letter}
    if job_posting_text is not None:
        result, saved = _evaluate_and_save(job_posting_text, job_title)
        return {**saved, "application_letter": result.get("application_letter", "")}
    raise ToolError("history_idかjob_posting_textのどちらかを指定してください。")


@server.tool(
    description=(
        "判定履歴の一覧を返す。各件のid（history_id）・判定日時（日本時間、ISO 8601形式）・案件名・総合スコア・判定ラベル・"
        "記録済みの選考結果を含む。求人票の本文や判定の詳細は含まない。"
        "選考結果を記録する前のID確認や、過去の判定の振り返りに使う。"
    )
)
def list_history(
    sort: Annotated[
        Literal["date", "score"],
        Field(description="並び順。date=判定日時の新しい順、score=総合スコアの高い順。"),
    ] = "date",
    limit: Annotated[
        int,
        Field(ge=1, le=HISTORY_LIMIT_MAX, description=f"返す件数（1〜{HISTORY_LIMIT_MAX}）。"),
    ] = 10,
) -> dict:
    with _storage_errors():
        entries = storage.load_history()
    if sort == "score":
        entries = sorted(entries, key=lambda e: e["evaluation"].get("fit_score", 0), reverse=True)
    return {
        "total": len(entries),
        "entries": [
            {
                "id": e["id"],
                "timestamp": datetime.fromisoformat(e["timestamp"]).astimezone(JST).isoformat(),
                "job_title": e.get("job_title", ""),
                "fit_score": e["evaluation"].get("fit_score"),
                "fit_label": e["evaluation"].get("fit_label"),
                "outcome": e.get("outcome", ""),
                "outcome_reason": e.get("outcome_reason", ""),
            }
            for e in entries[:limit]
        ],
    }


@server.tool(
    description=(
        "判定履歴の案件に、実際の選考結果を記録する（既に記録済みなら上書き）。"
        "判定スコアと実際の結果を突き合わせて、判定精度を検証するために使う。"
        "IDが分からない場合は先にlist_historyで確認すること。"
    )
)
def record_result(
    history_id: HistoryId,
    outcome: Annotated[
        Outcome,
        Field(
            description=(
                "選考結果。エントリー見送り=自分から応募しなかった、エントリー中=選考の結果待ち、"
                "書類選考で見送り=書類で不採用、商談で見送り=面談・商談後に不採用、"
                "オファー=採用の連絡があった、オファー辞退=採用されたが自分から辞退した。"
                f"{OUTCOME_RESET}=誤って記録した選考結果を取り消し、未記録の状態に戻す。"
            )
        ),
    ],
    reason: Annotated[
        str | None,
        Field(
            description=(
                "見送り・辞退の理由などのメモ（例:「経験年数不足」「単価が合わない」）。"
                "省略すると記録済みのメモをそのまま残す。空文字を渡すとメモを消す。"
                f"outcomeが「{OUTCOME_RESET}」の場合は、指定に関わらずメモも消える。"
            )
        ),
    ] = None,
) -> dict:
    if outcome == OUTCOME_RESET:
        outcome, reason = "", ""
    with _storage_errors():
        updated = storage.update_history_outcome(history_id, outcome, reason)
    if not updated:
        raise ToolError(
            f"history_id「{history_id}」の履歴が見つかりません。list_historyで正しいIDを確認してください。"
        )
    return {"ok": True, "history_id": history_id, "outcome": outcome}


if __name__ == "__main__":
    server.run("stdio")
