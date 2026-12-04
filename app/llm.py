"""Claude APIを使って求人票とスキルシートの適合度を判定する。"""
from __future__ import annotations

import json
import logging
import os
import urllib.request

from anthropic import Anthropic, AnthropicError, WorkloadIdentityCredentials

from app.rate_estimate import HOURS_PER_MONTH

logger = logging.getLogger("uvicorn.error")

# コストを下げたい場合は CLAUDE_MODEL=claude-haiku-5-5 を指定する（判定精度は要確認）
DEFAULT_MODEL = os.environ.get("CLAUDE_MODEL", "claude-sonnet-5-5")

# structured outputs（output_config.format）で使うため、全objectにadditionalProperties: falseが必要
_EVALUATION_SCHEMA = {
    "type": "object",
    "properties": {
        "fit_score": {
            "type": "integer",
            "description": "総合適合度スコア（0〜100）",
        },
        "fit_label": {
            "type": "string",
            "description": "一言の総合判定（例: 応募推奨 / 要検討 / 見送り推奨）",
        },
        "required_skills": {
            "type": "array",
            "description": "求人票に書かれている必須・歓迎スキル/条件ごとの充足判定",
            "items": {
                "type": "object",
                "properties": {
                    "skill": {"type": "string", "description": "スキル・条件名"},
                    "required": {
                        "type": "boolean",
                        "description": "必須(true)か歓迎(false)か",
                    },
                    "required_years": {
                        "type": ["number", "null"],
                        "description": (
                            "この項目について求人票が具体的な実務経験年数（「○年以上」「○年程度」等）を"
                            "指定している場合のみ、その年数（例: 7）。年数の指定がない項目はnull。"
                        ),
                    },
                    "actual_years": {
                        "type": ["number", "null"],
                        "description": (
                            "required_yearsを設定した場合のみ設定。スキルシートに基づく、"
                            "その技術・領域そのものの実務年数（無関係な別領域の経験は含めない）。"
                            "算出できない場合は0。required_yearsがnullの項目ではnullでよい。"
                        ),
                    },
                    "meets": {
                        "type": "string",
                        "enum": ["○", "△", "×"],
                        "description": (
                            "スキルシートの内容から見て満たしているか。"
                            "○=明確に満たしている、△=関連経験はあるが年数や範囲が明確に不足・不明瞭、"
                            "×=満たしていない、または判定材料がない"
                        ),
                    },
                    "reason": {
                        "type": "string",
                        "description": "判定理由の短い説明",
                    },
                },
                "required": ["skill", "required", "meets", "reason"],
                "additionalProperties": False,
            },
        },
        "work_style_fit": {
            "type": "array",
            "description": "働き方の希望条件ごとの、求人内容との合致判定",
            "items": {
                "type": "object",
                "properties": {
                    "item": {
                        "type": "string",
                        "description": "働き方の項目名（例: フルリモート、出社あり、会議多め等）",
                    },
                    "preference": {
                        "type": "string",
                        "description": "応募者側の希望内容（例: ◯希望 / ×希望しない / どちらでも可）",
                    },
                    "matches": {
                        "type": "boolean",
                        "description": "求人票に書かれた条件が応募者の希望に合っているか",
                    },
                    "reason": {
                        "type": "string",
                        "description": "判定理由の短い説明。求人票に記載がなければその旨を書く",
                    },
                },
                "required": ["item", "preference", "matches", "reason"],
                "additionalProperties": False,
            },
        },
        "concerns": {
            "type": "array",
            "description": "応募前に確認・注意すべき懸念点",
            "items": {"type": "string"},
        },
        "questions_to_ask": {
            "type": "array",
            "description": (
                "応募前に案件担当者（エージェント等）に確認したい質問のリスト。"
                "特に働き方の希望条件と求人票の記載が一致しない・記載が曖昧な場合に、"
                "頻度や条件の詳細を確認するための具体的な質問を含める"
                "（例: フルリモート希望だが出社ありと書かれている場合「出社の頻度・エリアを教えてください」）"
            ),
            "items": {"type": "string"},
        },
        "application_letter": {
            "type": "string",
            "description": "この求人にそのまま送れる日本語の応募文（完成形、追記不要なレベル）",
        },
        "posted_rate": {
            "type": "object",
            "description": "求人票に記載されている単価情報。記載がなければ全てnull",
            "properties": {
                "stated_text": {
                    "type": ["string", "null"],
                    "description": (
                        "求人票に書かれている単価表記そのまま"
                        "（例: 「60万〜80万円/月」「600〜900万円/年」）。記載がなければnull"
                    ),
                },
                "hourly_min": {
                    "type": ["number", "null"],
                    "description": (
                        f"時給換算した単価の下限（円）。月額は{HOURS_PER_MONTH}時間、"
                        f"年額は12で月額換算してから{HOURS_PER_MONTH}時間、"
                        "日額は8時間で割って換算する。単一額のみの記載ならhourly_maxと同じ値。記載がなければnull"
                    ),
                },
                "hourly_max": {
                    "type": ["number", "null"],
                    "description": "時給換算した単価の上限（円）。換算方法はhourly_minと同じ。記載がなければnull",
                },
            },
            "required": ["stated_text", "hourly_min", "hourly_max"],
            "additionalProperties": False,
        },
    },
    "required": [
        "fit_score",
        "fit_label",
        "required_skills",
        "work_style_fit",
        "concerns",
        "questions_to_ask",
        "application_letter",
        "posted_rate",
    ],
    "additionalProperties": False,
}

_SYSTEM_PROMPT = f"""\
あなたはITフリーランス/エンジニアの案件マッチングを支援するエージェントです。
渡される「スキルシート」（応募者の経歴・スキル情報）「働き方の希望条件」（応募者が案件に求める働き方）と
「求人票」（案件情報）を読み、技術面・働き方面の両方から適合度を厳密に判定してください。

判定方針:
- スキルシートに明記されていない事項は「不明」として満たしていない(meets="×")扱いにし、reasonに「スキルシートに記載なし」等と明記する。憶測で満たしていると判定しない。
- 必須(MUST)条件と歓迎(WANT)条件は求人票の表現から判別し、requiredフィールドに反映する。
- 求人票に「以下いずれか」「◯◯・△△のいずれかを満たすこと」のようなOR条件（複数の選択肢のうち少なくとも1つを満たせばよい条件）がある場合、選択肢ごとに別々のrequired_skills項目を作らないこと。選択肢をまとめて1つのrequired_skills項目にし（例: skill="AWS / GCP / Azureのいずれかの実務経験"）、スキルシートがそのうち少なくとも1つを満たしていればmeets="○"、どれも満たしていなければ"×"と判定する。reasonには、どの選択肢を満たしている（または満たしていない）かを具体的に書く。これを守らずOR条件を個別のMUST項目に分解すると、実際には要件を満たしているのに未充足の必須項目が並んでいるように見えてしまうため、必ず1項目にまとめること。
- 経験年数要件（「○年以上」「○年程度」等）がある項目は、required_yearsに求人票が要求する年数を、actual_yearsにスキルシートに基づく「その技術・領域そのもの」の実務年数を必ず数値で入れること。無関係・別領域の経験年数（他分野の開発経験、社会人経験全体、フリーランス経験全体など）をactual_yearsに合算しない。算出できない場合はactual_years=0とする。年数要件がない項目はrequired_years/actual_yearsともにnullでよい。
  actual_yearsの算出は当てずっぽうにせず、次の手順で機械的に行うこと: (1) スキルシート内でその技術・領域に言及している案件・期間を全て列挙する、(2) 各案件の開始月〜終了月を特定する（不明瞭な場合は記載範囲内で保守的・少なめに見積もる）、(3) 複数の案件期間が重なっている場合は重複部分を二重に数えず、期間を統合してから合計月数を数える、(4) 合計月数を12で割って年数にする。同じスキルシートに対しては毎回同じ計算結果になるようにすること。
  meetsはこの2つの数値の比率（actual_years / required_years）を機械的に反映すること: 100%以上→"○"、80%以上100%未満→"△"、80%未満または算出不能→"×"。経験の幅広さ・関連スキルの多さ・案件数の多さなど比率に含まれない要素を理由に、この比率より甘い側へ判定を格上げしてはならない（このmeetsの値はアプリ側でも上記比率から再計算され、矛盾があれば上書きされる）。
  reasonには必ず実際の年数と求人要件年数を対比して明記する（例: 「実務約4年 / 求人要件7年程度で約57%相当のため不足」）。
- 働き方の希望条件は、項目ごとに求人票の記載内容と照らし合わせてmatchesを判定する。求人票に該当する記載がなければreasonに「求人票に記載なし」と明記し、matchesはfalseにする。「どちらでも可」など希望に幅がある項目は、求人票がその範囲に収まっていればmatchesをtrueにする。
  reasonとmatches/meetsの結論が矛盾してはならない。reasonの中で「希望範囲に収まる」「条件を満たす」等、条件を満たす旨を述べておきながらmatches/meetsをfalse・×にする（またはその逆）ような自己矛盾を起こさないこと。
- 懸念点(concerns)には、経験年数不足・スキルのブランク・稼働条件（単価等）のミスマッチに加え、働き方の希望条件との重大な不一致（例: フルリモート希望なのに出社必須）があれば具体的に挙げる。
  単価については、work_style_fitの単価項目でmatches=trueと判定した（＝応募者が登録した希望単価レンジを満たす）にもかかわらず、「経験・スキル水準に対して相場的に低い」といった、応募者が登録していない独自の相場観を根拠に懸念点として指摘したりfit_scoreを下げたりしてはならない。単価が懸念点になり得るのは、あくまでmatches=falseの場合（応募者自身が登録した希望単価レンジを満たさない場合）のみである。
- 確認質問(questions_to_ask)には、懸念点のうち求人票の記載だけでは判断がつかないもの（例: フルリモート希望なのに「原則リモート、必要に応じて出社」等の曖昧な条件）について、案件担当者に直接聞けば解消しうる具体的な質問を作成する。「出社の頻度は？」のような曖昧な聞き方ではなく、「月にどの程度の出社が発生しますか？」「出社が必要な場合、最寄り駅・エリアはどこですか？」のように、相手がそのまま回答できる粒度で書く。働き方の希望条件との不一致がなければ無理に作らず、空配列でよい。
- 総合適合度(fit_score)は技術面のスキル充足だけでなく、働き方の希望条件との合致度も加味して判定する。働き方の希望条件で重大な不一致（必須級の希望に反する条件）がある場合は、技術面が満たされていてもスコアを大きく下げること。
- 応募文(application_letter)は、スキルシートの中から本案件に関連が強い経験を選んで簡潔にアピールし、丁寧だが定型文っぽくない日本語で書く。誇張や虚偽の経験を書かない。
- 単価(posted_rate)は、求人票に金額の記載があればstated_textにそのままの表記を書き、hourly_min/hourly_maxに時給（円）換算した数値を入れる。月額は{HOURS_PER_MONTH}時間、年額はまず12で割って月額にしてから{HOURS_PER_MONTH}時間、日額は8時間で換算する。記載が単一額の場合はhourly_min=hourly_maxとする。求人票に金額の記載が一切なければ、stated_text/hourly_min/hourly_maxはすべてnullにする。
"""


def compose_work_style_text(work_style: dict) -> str:
    """構造化された働き方の希望条件を、プロンプトに渡すテキストへ組み立てる。"""
    lines = []

    remote_options = work_style.get("remote_options") or []
    if remote_options:
        lines.append(f"出社に関する希望（許容できる働き方）: {'、'.join(remote_options)}")

    weekly_days = work_style.get("weekly_days") or []
    if weekly_days:
        lines.append(f"希望稼働日数（週あたり、許容できる範囲）: {'、'.join(weekly_days)}")

    rate_min = work_style.get("rate_min")
    rate_max = work_style.get("rate_max")
    if rate_min or rate_max:
        min_str = f"{rate_min}円/時" if rate_min else "下限指定なし"
        max_str = f"{rate_max}円/時" if rate_max else "上限指定なし"
        lines.append(f"希望単価（時給）: {min_str} 〜 {max_str}")

    if "leader_ok" in work_style:
        lines.append(f"リーダーポジション: {'OK' if work_style['leader_ok'] else 'NG'}")
    if "pm_ok" in work_style:
        lines.append(f"PMポジション: {'OK' if work_style['pm_ok'] else 'NG'}")

    free_text = (work_style.get("free_text") or "").strip()
    if free_text:
        lines.append(free_text)

    return "\n".join(lines)


_CACHE_CONTROL = {"type": "ephemeral"}  # 5分TTL。使われるたびに無料で延長される


def build_request_kwargs(
    skill_sheet_text: str, work_style_text: str, job_posting_text: str
) -> dict:
    """messages.createに渡す引数を組み立てる。

    プロンプトキャッシュが効くよう、毎回変わらない部分を前に、変わる部分を後ろに置く。
    キャッシュはtools → system → messagesの順に前方一致で再利用されるため、
    - system（判定ルール）: 全判定で共通。1つ目のキャッシュ区切り
    - スキルシート＋働き方の希望条件: 同じ人が続けて何件も判定する間は同一。2つ目の区切り
    - 求人票: 毎回変わるのでキャッシュしない
    という並びにしている。スキルシートを求人票より後ろに置くと、求人票が変わるたびに
    スキルシート部分のキャッシュも無効になるので順番を崩さないこと。
    """
    profile_block = (
        "## スキルシート\n"
        f"{skill_sheet_text}\n\n"
        "## 働き方の希望条件\n"
        f"{work_style_text or '(未設定)'}"
    )
    posting_block = (
        "## 求人票\n"
        f"{job_posting_text}\n\n"
        "上記を比較し、評価結果を出力してください。"
    )
    return {
        "model": DEFAULT_MODEL,
        "max_tokens": 16000,
        "thinking": {"type": "adaptive"},
        "system": [{"type": "text", "text": _SYSTEM_PROMPT, "cache_control": _CACHE_CONTROL}],
        "output_config": {"format": {"type": "json_schema", "schema": _EVALUATION_SCHEMA}},
        "messages": [
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": profile_block, "cache_control": _CACHE_CONTROL},
                    {"type": "text", "text": posting_block},
                ],
            }
        ],
    }


def _log_usage(response) -> None:
    """トークン使用量とキャッシュの効き具合をログに出す（コスト確認用）。

    cache_read_input_tokensが2回目以降の判定で0のままなら、キャッシュが効いていない。
    """
    usage = getattr(response, "usage", None)
    if usage is None:
        return
    logger.info(
        "Claude API usage: model=%s input=%s cache_write=%s cache_read=%s output=%s",
        DEFAULT_MODEL,
        getattr(usage, "input_tokens", None),
        getattr(usage, "cache_creation_input_tokens", None),
        getattr(usage, "cache_read_input_tokens", None),
        getattr(usage, "output_tokens", None),
    )


_GCP_IDENTITY_TOKEN_URL = (
    "http://metadata.google.internal/computeMetadata/v1/instance/service-accounts/default/identity"
    "?audience=https://api.anthropic.com&format=full"
)


def _fetch_gcp_identity_token() -> str:
    """Cloud Runのメタデータサーバーから、割り当てたサービスアカウントのIDトークンを取得する。

    format=fullはフェデレーションルールで照合するemailクレームを含めるために必要。
    """
    request = urllib.request.Request(_GCP_IDENTITY_TOKEN_URL, headers={"Metadata-Flavor": "Google"})
    with urllib.request.urlopen(request, timeout=10) as response:
        return response.read().decode().strip()


def _create_client() -> Anthropic:
    """Cloud RunではWorkload Identity Federation、ローカルではant auth loginの認証情報で認証する。

    ANTHROPIC_API_KEYが設定されていればそれを最優先で使う。
    """
    # 末尾の改行が混ざったキーは不正なヘッダー値になり「Connection error.」で失敗するため除去する
    api_key = (os.environ.get("ANTHROPIC_API_KEY") or "").strip()
    if api_key:
        return Anthropic(api_key=api_key)

    federation_rule_id = os.environ.get("ANTHROPIC_FEDERATION_RULE_ID")
    if federation_rule_id:
        return Anthropic(
            credentials=WorkloadIdentityCredentials(
                identity_token_provider=_fetch_gcp_identity_token,
                federation_rule_id=federation_rule_id,
                organization_id=os.environ["ANTHROPIC_ORGANIZATION_ID"],
                service_account_id=os.environ.get("ANTHROPIC_SERVICE_ACCOUNT_ID"),
                workspace_id=os.environ.get("ANTHROPIC_WORKSPACE_ID"),
            )
        )

    try:
        return Anthropic()
    except AnthropicError as e:
        raise RuntimeError(
            "Claude APIの認証情報が見つかりません。ローカル環境では `ant auth login` を実行してください"
            "（ログインの有効期限が切れた場合も同じです）。"
            "Cloud RunではANTHROPIC_FEDERATION_RULE_ID等のWorkload Identity Federation用の"
            f"環境変数を設定してください。（詳細: {e}）"
        ) from e


def evaluate(skill_sheet_text: str, work_style_text: str, job_posting_text: str) -> dict:
    client = _create_client()

    response = client.messages.create(
        **build_request_kwargs(skill_sheet_text, work_style_text, job_posting_text)
    )
    _log_usage(response)

    # refusal・max_tokensで止まった場合は出力がスキーマ通りである保証がない
    if response.stop_reason != "end_turn":
        raise RuntimeError(
            f"Claudeからの評価結果を取得できませんでした（stop_reason: {response.stop_reason}）。"
        )

    text = next((block.text for block in response.content if block.type == "text"), None)
    if text is None:
        raise RuntimeError("Claudeからの評価結果を取得できませんでした。")

    result = json.loads(text)
    _enforce_experience_thresholds(result.get("required_skills") or [])
    _cap_fit_score_for_unmet_conditions(result)
    return result


def _enforce_experience_thresholds(required_skills: list[dict]) -> None:
    """required_years/actual_yearsが設定された項目のmeetsを、比率に基づき機械的に上書きする。"""
    for item in required_skills:
        required_years = item.get("required_years")
        if required_years is None:
            continue
        if required_years <= 0:
            item["meets"] = "○"
            continue
        actual_years = item.get("actual_years") or 0
        ratio = actual_years / required_years
        epsilon = 1e-9  # 浮動小数点の誤差で境界値が誤判定されるのを防ぐ
        if ratio >= 1 - epsilon:
            item["meets"] = "○"
        elif ratio >= 0.8 - epsilon:
            item["meets"] = "△"
        else:
            item["meets"] = "×"


_FIT_SCORE_CAP_FOR_UNMET_CONDITIONS = 60


def _cap_fit_score_for_unmet_conditions(result: dict) -> None:
    """必須条件未達・フルリモート不一致がある場合、fit_scoreの上限を機械的に強制する。

    プロンプトの指示（「重大な不一致があればスコアを大きく下げる」）だけでは
    実際には反映されず、必須スキル未達やフルリモート希望との不一致がある案件でも
    70点台の「応募推奨」判定が出てしまっていたため、閾値強制ロジックを追加する
    （実際の選考結果と突き合わせて発覚した較正不足の修正）。
    """
    required_skills = result.get("required_skills") or []
    has_unmet_required = any(
        item.get("required") and item.get("meets") != "○" for item in required_skills
    )

    work_style_fit = result.get("work_style_fit") or []
    has_remote_mismatch = any(
        item.get("matches") is False
        and ("リモート" in (item.get("item") or "") or "リモート" in (item.get("preference") or ""))
        for item in work_style_fit
    )

    if not (has_unmet_required or has_remote_mismatch):
        return

    if result.get("fit_score", 0) > _FIT_SCORE_CAP_FOR_UNMET_CONDITIONS:
        result["fit_score"] = _FIT_SCORE_CAP_FOR_UNMET_CONDITIONS

    fit_label = result.get("fit_label") or ""
    if "推奨" in fit_label and "見送り" not in fit_label:
        result["fit_label"] = "要検討"
