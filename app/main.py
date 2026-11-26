from __future__ import annotations

import json
import os
from datetime import datetime
from pathlib import Path
from urllib.parse import urlencode
from zoneinfo import ZoneInfo

from fastapi import FastAPI, Form, Query, Request, UploadFile
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from starlette.concurrency import run_in_threadpool

from app import llm, parsing, rate_estimate, storage

BASE_DIR = Path(__file__).resolve().parent
JST = ZoneInfo("Asia/Tokyo")
RATE_OPTIONS = list(range(1000, 10001, 500))
REMOTE_OPTIONS = ["フルリモート", "一部リモート", "常駐"]
WEEKLY_DAYS_OPTIONS = ["週1日", "週2日", "週3日", "週4日", "週5日(フルタイム)"]
OUTCOME_OPTIONS = storage.OUTCOME_OPTIONS

# ホスティングしてお試し利用者に公開する時だけ1を設定する。
# この場合、スキルシート・働き方の希望条件・履歴はサーバーに保存せず、
# 利用者のブラウザ（localStorage）にのみ保存する方式に切り替わる。
# 自分専用ローカル環境では未設定のままにし、従来通りdata/直下にサーバー保存する。
PUBLIC_MODE = os.environ.get("PUBLIC_MODE", "") == "1"

# PUBLIC_MODE時のみ有効な、全利用者合計の1日あたりClaude API呼び出し上限。
# 想定外のアクセス集中でAPI費用が青天井になるのを防ぐためのセーフティネット。
PUBLIC_DAILY_EVALUATE_LIMIT = 20


app = FastAPI(title="job-fit-agent")
app.mount("/static", StaticFiles(directory=BASE_DIR / "static"), name="static")
templates = Jinja2Templates(directory=BASE_DIR / "templates")


def format_jst(iso_timestamp: str) -> str:
    dt = datetime.fromisoformat(iso_timestamp).astimezone(JST)
    return dt.strftime("%Y-%m-%d %H:%M")


templates.env.filters["jst"] = format_jst


_MEETS_STYLES = {
    "○": ("ok", "○"),
    "△": ("partial", "△"),
}
_MEETS_DEFAULT_STYLE = ("ng", "×")


def _meets_style(value: object) -> tuple[str, str]:
    if value is True:
        value = "○"
    return _MEETS_STYLES.get(value, _MEETS_DEFAULT_STYLE)


def meets_class(value: object) -> str:
    return _meets_style(value)[0]


def meets_symbol(value: object) -> str:
    return _meets_style(value)[1]


templates.env.filters["meets_class"] = meets_class
templates.env.filters["meets_symbol"] = meets_symbol


_OUTCOME_BADGE_CLASSES = {
    "オファー": "accepted",
    "オファー辞退": "declined",
    "エントリー見送り": "declined",
    "エントリー中": "in-progress",
    "書類選考で見送り": "rejected",
    "商談で見送り": "meeting-declined",
}
_OUTCOME_BADGE_DEFAULT_CLASS = "rejected"


def outcome_badge_class(value: str) -> str:
    if not value:
        return ""
    return _OUTCOME_BADGE_CLASSES.get(value, _OUTCOME_BADGE_DEFAULT_CLASS)


templates.env.filters["outcome_badge_class"] = outcome_badge_class


def is_ajax(request: Request) -> bool:
    return request.headers.get("x-requested-with") == "fetch"


def _visitor_ip(request: Request) -> str:
    """訪問者の実IPを取得する。Cloudflare Tunnel経由だとrequest.client.hostは
    常にトンネルのローカル接続元になってしまうため、CF-Connecting-IPを優先する。"""
    return request.headers.get("cf-connecting-ip") or (
        request.client.host if request.client else ""
    )


def ajax_or_redirect(
    request: Request, json_data: dict, redirect_url: str, status_code: int = 200
) -> JSONResponse | RedirectResponse:
    """Ajaxリクエストにはjson_dataを、通常のフォーム送信にはredirect_urlへのリダイレクトを返す。"""
    if is_ajax(request):
        return JSONResponse(json_data, status_code=status_code)
    return RedirectResponse(
        url=redirect_url, status_code=303 if status_code == 200 else status_code
    )


@app.get("/", response_class=HTMLResponse)
def index(request: Request):
    has_skill_sheet = None if PUBLIC_MODE else (storage.load_skill_sheet() is not None)
    return templates.TemplateResponse(
        request,
        "index.html",
        {"has_skill_sheet": has_skill_sheet, "result": None, "public_mode": PUBLIC_MODE},
    )


def _skill_sheet_context(error: str | None = None, saved: bool = False) -> dict:
    return {
        "skill_sheet_text": None if PUBLIC_MODE else storage.load_skill_sheet(),
        "work_style": None if PUBLIC_MODE else storage.load_work_style(),
        "rate_options": RATE_OPTIONS,
        "remote_options": REMOTE_OPTIONS,
        "weekly_days_options": WEEKLY_DAYS_OPTIONS,
        "saved": saved,
        "error": error,
        "public_mode": PUBLIC_MODE,
    }


@app.get("/skill-sheet", response_class=HTMLResponse)
def skill_sheet_form(request: Request, saved: bool = False):
    return templates.TemplateResponse(request, "skill_sheet.html", _skill_sheet_context(saved=saved))


@app.post("/skill-sheet", response_class=HTMLResponse)
async def skill_sheet_upload(
    request: Request,
    file: UploadFile | None = None,
    manual_text: str = Form(""),
):
    if file is not None and file.filename:
        content = await file.read()
        try:
            text = await run_in_threadpool(parsing.extract_text, file.filename, content)
        except ValueError as e:
            if is_ajax(request):
                return JSONResponse({"ok": False, "error": str(e)}, status_code=400)
            return templates.TemplateResponse(
                request,
                "skill_sheet.html",
                _skill_sheet_context(error=str(e)),
                status_code=400,
            )
    else:
        text = manual_text

    if not PUBLIC_MODE:
        storage.save_skill_sheet(text)
    return ajax_or_redirect(
        request, {"ok": True, "skill_sheet_text": text}, "/skill-sheet?saved=1"
    )


@app.post("/work-style", response_class=HTMLResponse)
async def work_style_upload(
    request: Request,
    remote_options: list[str] = Form([]),
    weekly_days: list[str] = Form([]),
    rate_min: str = Form(""),
    rate_max: str = Form(""),
    leader_ok: bool = Form(False),
    pm_ok: bool = Form(False),
    free_text: str = Form(""),
):
    data = {
        "remote_options": remote_options,
        "weekly_days": weekly_days,
        "rate_min": rate_min,
        "rate_max": rate_max,
        "leader_ok": leader_ok,
        "pm_ok": pm_ok,
        "free_text": free_text,
    }
    if not PUBLIC_MODE:
        storage.save_work_style(data)
    return ajax_or_redirect(request, {"ok": True, "work_style": data}, "/skill-sheet?saved=1")


@app.post("/evaluate", response_class=HTMLResponse)
async def evaluate(
    request: Request,
    job_title: str = Form(""),
    job_posting_text: str = Form(""),
    job_posting_file: UploadFile | None = None,
    client_skill_sheet: str = Form(""),
    client_work_style_json: str = Form(""),
):
    if PUBLIC_MODE:
        skill_sheet = client_skill_sheet
        try:
            work_style = json.loads(client_work_style_json) if client_work_style_json else {}
        except json.JSONDecodeError:
            work_style = {}
        if not isinstance(work_style, dict):
            work_style = {}
    else:
        skill_sheet = storage.load_skill_sheet()
        work_style = storage.load_work_style()

    if not skill_sheet:
        return RedirectResponse(url="/skill-sheet", status_code=303)
    work_style_text = llm.compose_work_style_text(work_style)

    posting_text = job_posting_text
    error = None
    result = None
    history_entry = None

    if job_posting_file is not None and job_posting_file.filename:
        content = await job_posting_file.read()
        try:
            posting_text = await run_in_threadpool(
                parsing.extract_text, job_posting_file.filename, content
            )
        except ValueError as e:
            error = str(e)

    if not error:
        if not posting_text.strip():
            error = "求人票のテキストを入力するかファイルを選択してください。"
        elif PUBLIC_MODE and not await run_in_threadpool(
            storage.increment_public_usage,
            PUBLIC_DAILY_EVALUATE_LIMIT,
            datetime.now(JST).strftime("%Y-%m-%d"),
        ):
            error = "本日の利用上限に達しました。日本時間の日付が変わるまでお待ちください。"
        else:
            try:
                result = await run_in_threadpool(
                    llm.evaluate, skill_sheet, work_style_text, posting_text
                )
            except Exception as e:  # noqa: BLE001
                error = str(e)
            else:
                title = job_title or "(タイトル未入力)"
                if PUBLIC_MODE:
                    history_entry = storage.build_history_entry(title, posting_text, result)
                    visitor_hash = storage.hash_visitor(
                        _visitor_ip(request), request.headers.get("user-agent", "")
                    )
                    await run_in_threadpool(
                        storage.append_telemetry,
                        "evaluate",
                        fit_score=result.get("fit_score"),
                        visitor_hash=visitor_hash,
                    )
                else:
                    try:
                        storage.append_history(title, posting_text, result)
                    except Exception as e:  # noqa: BLE001
                        error = f"判定結果は表示されていますが、履歴への保存に失敗しました: {e}"

    return templates.TemplateResponse(
        request,
        "index.html",
        {
            "has_skill_sheet": True,
            "result": result,
            "error": error,
            "job_title": job_title,
            "job_posting_text": posting_text,
            "public_mode": PUBLIC_MODE,
            "history_entry": history_entry,
        },
    )


HISTORY_PAGE_SIZE = 10


def _parse_score_bound(value: str) -> int | None:
    value = (value or "").strip()
    if not value:
        return None
    try:
        return int(value)
    except ValueError:
        return None


def _build_history_view(
    entries: list[dict],
    page: int,
    sort: str,
    query: str = "",
    outcomes: list[str] | None = None,
    score_min: str = "",
    score_max: str = "",
) -> dict:
    # 検索件数に関わらず単価推定は全履歴から算出する（検索結果に左右されないように）。
    rate = rate_estimate.estimate_hourly_rate(entries)

    query = (query or "").strip()
    q_lower = query.lower()
    outcomes = outcomes or []
    min_bound = _parse_score_bound(score_min)
    max_bound = _parse_score_bound(score_max)

    def _matches(e: dict) -> bool:
        if q_lower and q_lower not in (e.get("job_title") or "").lower():
            return False
        if outcomes and e.get("outcome", "") not in outcomes:
            return False
        fit_score = e["evaluation"]["fit_score"]
        if min_bound is not None and fit_score < min_bound:
            return False
        return max_bound is None or fit_score <= max_bound

    entries = [e for e in entries if _matches(e)]

    if sort == "score":
        entries = sorted(entries, key=lambda e: e["evaluation"]["fit_score"], reverse=True)
    else:
        sort = "date"

    total_pages = max(1, -(-len(entries) // HISTORY_PAGE_SIZE))
    page = min(max(page, 1), total_pages)
    start = (page - 1) * HISTORY_PAGE_SIZE
    page_entries = entries[start : start + HISTORY_PAGE_SIZE]

    # ソート・ページ送りのリンクに絞り込み条件を引き継ぐためのクエリ文字列
    # （テンプレート側で個別にq/outcome/score_min/score_maxを組み立てる必要がないように、
    # ここで一度だけ組み立てる）。
    extra_pairs = [("q", query)] if query else []
    extra_pairs += [("outcome", o) for o in outcomes]
    if score_min:
        extra_pairs.append(("score_min", score_min))
    if score_max:
        extra_pairs.append(("score_max", score_max))
    extra_qs = ("&" + urlencode(extra_pairs)) if extra_pairs else ""

    return {
        "entries": page_entries,
        "page": page,
        "total_pages": total_pages,
        "sort": sort,
        "query": query,
        "selected_outcomes": outcomes,
        "score_min": score_min or "",
        "score_max": score_max or "",
        "extra_qs": extra_qs,
        "outcome_options": OUTCOME_OPTIONS,
        "rate": rate,
        "rate_min_fit_score": rate_estimate.MIN_FIT_SCORE,
    }


@app.get("/history", response_class=HTMLResponse)
def history(
    request: Request,
    page: int = 1,
    sort: str = "date",
    q: str = "",
    outcome: list[str] = Query([]),
    score_min: str = "",
    score_max: str = "",
):
    entries = [] if PUBLIC_MODE else storage.load_history()
    context = _build_history_view(entries, page, sort, q, outcome, score_min, score_max)
    context.update(
        {
            "outcome_badge_classes": _OUTCOME_BADGE_CLASSES,
            "outcome_badge_default_class": _OUTCOME_BADGE_DEFAULT_CLASS,
            "public_mode": PUBLIC_MODE,
        }
    )
    return templates.TemplateResponse(request, "history.html", context)


def _is_valid_history_entry(entry: object) -> bool:
    """ブラウザ側(localStorage)から送られてきたエントリが、描画に必要な最低限の形を
    満たしているか検証する。壊れたデータでテンプレート描画やソートが例外にならないように
    フィルタする（ブラウザ拡張等による改変・スキーマ変更時の破損データを想定）。"""
    if not isinstance(entry, dict):
        return False
    evaluation = entry.get("evaluation")
    if not isinstance(evaluation, dict) or not isinstance(evaluation.get("fit_score"), (int, float)):
        return False
    timestamp = entry.get("timestamp")
    if not isinstance(timestamp, str):
        return False
    try:
        datetime.fromisoformat(timestamp)
    except ValueError:
        return False
    return True


@app.post("/history/render", response_class=HTMLResponse)
async def history_render(
    request: Request,
    history_json: str = Form("[]"),
    page: int = Form(1),
    sort: str = Form("date"),
    q: str = Form(""),
    outcome: list[str] = Form([]),
    score_min: str = Form(""),
    score_max: str = Form(""),
):
    """PUBLIC_MODEで、ブラウザ側(localStorage)の履歴データを受け取って描画するだけの
    ステートレスなエンドポイント。サーバー側には何も保存しない。"""
    try:
        raw_entries = json.loads(history_json)
    except json.JSONDecodeError:
        raw_entries = []
    if not isinstance(raw_entries, list):
        raw_entries = []
    entries = [e for e in raw_entries if _is_valid_history_entry(e)]

    context = _build_history_view(entries, page, sort, q, outcome, score_min, score_max)
    return templates.TemplateResponse(request, "_history_content.html", context)


@app.post("/history/{entry_id}/outcome")
async def set_history_outcome(
    request: Request, entry_id: str, outcome: str | None = Form(None), reason: str | None = Form(None)
):
    """送らなかった項目は記録済みの値を残す。画面を開いたままの間にMCPサーバー等から
    記録された値を、画面に表示されている古い値で上書きしないため。"""
    if PUBLIC_MODE:
        # PUBLIC_MODEでは履歴はブラウザ側にしかないため、サーバー側の共有ファイルには
        # 一切書き込まない（他の保存系エンドポイントと同じ方針）。
        return ajax_or_redirect(
            request, {"ok": False, "error": "この操作はサポートされていません"}, "/history", status_code=404
        )

    if outcome and outcome not in OUTCOME_OPTIONS:
        return ajax_or_redirect(
            request, {"ok": False, "error": "不正な選考結果です"}, "/history", status_code=400
        )

    updated = storage.update_history_outcome(entry_id, outcome, reason)
    if not updated:
        return ajax_or_redirect(
            request,
            {"ok": False, "error": "該当する履歴が見つかりません"},
            "/history",
            status_code=404,
        )

    return ajax_or_redirect(request, {"ok": True}, "/history")


@app.post("/telemetry/outcome")
async def telemetry_outcome(request: Request, outcome: str = Form(""), fit_score: int = Form(...)):
    """PUBLIC_MODEで、選考結果を記録した際に匿名の利用統計を1件追記するだけの
    エンドポイント。内容（スキルシート・求人票・応募文等）は一切受け取らない。"""
    if not PUBLIC_MODE:
        return JSONResponse({"ok": False}, status_code=404)
    if outcome and outcome not in OUTCOME_OPTIONS:
        return JSONResponse({"ok": False}, status_code=400)

    visitor_hash = storage.hash_visitor(_visitor_ip(request), request.headers.get("user-agent", ""))
    await run_in_threadpool(
        storage.append_telemetry,
        "outcome",
        outcome=outcome,
        fit_score=fit_score,
        visitor_hash=visitor_hash,
    )
    return JSONResponse({"ok": True})
