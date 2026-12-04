import anthropic
import pytest

from app import llm
from app.llm import (
    _cap_fit_score_for_unmet_conditions,
    _enforce_experience_thresholds,
    build_request_kwargs,
    compose_work_style_text,
)


@pytest.mark.parametrize(
    ("required_years", "actual_years", "initial_meets", "expected_meets"),
    [
        pytest.param(5, 5, "×", "○", id="full_match"),
        pytest.param(7, 5.6, "×", "△", id="exactly_80_percent_boundary"),
        # 実際に発生したバグ: モデルが57%(=実務4年/要件7年)と自ら計算しつつ
        # 「経験の幅がある」等を理由に△と自己申告してくるケース。
        # アプリ側の比率計算が必ず優先されなければならない。
        pytest.param(7, 4, "△", "×", id="below_80_percent_overrides_model"),
        pytest.param(None, None, "○", "○", id="no_year_requirement_untouched"),
        pytest.param(3, None, "○", "×", id="missing_actual_years_treated_as_zero"),
        # required_years=0(経験不問)はNone(条件なし)と区別しつつ、0除算を起こさず○にする
        pytest.param(0, 0, "×", "○", id="zero_required_years_always_met"),
    ],
)
def test_enforce_experience_thresholds(
    required_years, actual_years, initial_meets, expected_meets
):
    skills = [
        {"required_years": required_years, "actual_years": actual_years, "meets": initial_meets}
    ]
    _enforce_experience_thresholds(skills)
    assert skills[0]["meets"] == expected_meets


def _make_result(fit_score, fit_label, required_skills=None, work_style_fit=None):
    return {
        "fit_score": fit_score,
        "fit_label": fit_label,
        "required_skills": required_skills or [],
        "work_style_fit": work_style_fit or [],
    }


def test_cap_fit_score_when_required_skill_unmet():
    # 実際に発生したケース: 必須スキルが×/△なのに応募推奨(70点台)が出ていた
    result = _make_result(
        78,
        "応募推奨",
        required_skills=[
            {"skill": "LLM開発経験", "required": True, "meets": "×"},
            {"skill": "Python経験", "required": True, "meets": "○"},
        ],
    )
    _cap_fit_score_for_unmet_conditions(result)
    assert result["fit_score"] == 60
    assert result["fit_label"] == "要検討"


def test_cap_fit_score_when_full_remote_preference_mismatched():
    result = _make_result(
        75,
        "応募推奨",
        work_style_fit=[
            {"item": "出社に関する希望", "preference": "フルリモート希望", "matches": False},
        ],
    )
    _cap_fit_score_for_unmet_conditions(result)
    assert result["fit_score"] == 60
    assert result["fit_label"] == "要検討"


def test_cap_fit_score_when_remote_mismatch_stated_in_item_field_only():
    # 実際に発生したケース: 「フルリモート」の文言がpreferenceではなくitem側にのみ
    # 書かれることがあり、item欄も見ないと検出漏れになる
    result = _make_result(
        70,
        "応募推奨",
        work_style_fit=[
            {"item": "フルリモート", "preference": "◯希望", "matches": False},
        ],
    )
    _cap_fit_score_for_unmet_conditions(result)
    assert result["fit_score"] == 60
    assert result["fit_label"] == "要検討"


def test_cap_fit_score_untouched_when_all_required_met():
    result = _make_result(
        85,
        "応募推奨",
        required_skills=[{"skill": "Python経験", "required": True, "meets": "○"}],
        work_style_fit=[
            {"item": "出社に関する希望", "preference": "フルリモート希望", "matches": True}
        ],
    )
    _cap_fit_score_for_unmet_conditions(result)
    assert result["fit_score"] == 85
    assert result["fit_label"] == "応募推奨"


def test_cap_fit_score_does_not_raise_score_or_overwrite_cautious_label():
    result = _make_result(
        40,
        "見送り推奨",
        required_skills=[{"skill": "LLM開発経験", "required": True, "meets": "×"}],
    )
    _cap_fit_score_for_unmet_conditions(result)
    assert result["fit_score"] == 40
    assert result["fit_label"] == "見送り推奨"


def test_cap_fit_score_ignores_optional_skill_gap():
    result = _make_result(
        80,
        "応募推奨",
        required_skills=[{"skill": "リーダー経験", "required": False, "meets": "×"}],
    )
    _cap_fit_score_for_unmet_conditions(result)
    assert result["fit_score"] == 80
    assert result["fit_label"] == "応募推奨"


def test_compose_work_style_text_includes_all_sections():
    text = compose_work_style_text(
        {
            "remote_options": ["フルリモート"],
            "weekly_days": ["週3日", "週4日"],
            "rate_min": "3000",
            "rate_max": "6000",
            "leader_ok": False,
            "pm_ok": True,
            "free_text": "備考です",
        }
    )
    assert "フルリモート" in text
    assert "週3日、週4日" in text
    assert "3000円/時" in text
    assert "6000円/時" in text
    assert "リーダーポジション: NG" in text
    assert "PMポジション: OK" in text
    assert "備考です" in text


def test_compose_work_style_text_empty():
    assert compose_work_style_text({}) == ""


def test_build_request_kwargs_caches_stable_prefix_only():
    # プロンプトキャッシュは前方一致。system(判定ルール)とスキルシート側に区切りを置き、
    # 毎回変わる求人票はキャッシュ区切りより後ろに置かれていなければならない。
    kwargs = build_request_kwargs("スキルシート本文", "フルリモート希望", "求人票本文")

    system = kwargs["system"]
    assert len(system) == 1
    assert system[0]["cache_control"] == {"type": "ephemeral"}

    content = kwargs["messages"][0]["content"]
    assert len(content) == 2
    profile, posting = content
    assert "スキルシート本文" in profile["text"]
    assert "フルリモート希望" in profile["text"]
    assert profile["cache_control"] == {"type": "ephemeral"}
    assert "求人票本文" in posting["text"]
    assert "cache_control" not in posting
    assert "求人票本文" not in profile["text"]


def test_build_request_kwargs_profile_block_is_identical_across_postings():
    # 同じスキルシートなら求人票が変わってもキャッシュ対象部分は1文字も変わらないこと
    a = build_request_kwargs("シート", "条件", "求人A")["messages"][0]["content"][0]
    b = build_request_kwargs("シート", "条件", "求人B")["messages"][0]["content"][0]
    assert a == b


_FEDERATION_ENV = {
    "ANTHROPIC_FEDERATION_RULE_ID": "fdrl_test",
    "ANTHROPIC_ORGANIZATION_ID": "00000000-0000-0000-0000-000000000000",
    "ANTHROPIC_SERVICE_ACCOUNT_ID": "svac_test",
    "ANTHROPIC_WORKSPACE_ID": "wrkspc_test",
}


@pytest.fixture
def clean_auth_env(monkeypatch):
    for name in ["ANTHROPIC_API_KEY", *_FEDERATION_ENV]:
        monkeypatch.delenv(name, raising=False)


@pytest.fixture
def fake_sdk(monkeypatch):
    """Anthropic / WorkloadIdentityCredentialsに渡された引数を記録する。"""
    calls = {}
    monkeypatch.setattr(llm, "Anthropic", lambda **kw: calls.setdefault("client", kw))
    monkeypatch.setattr(
        llm, "WorkloadIdentityCredentials", lambda **kw: calls.setdefault("wif", kw) and "WIF"
    )
    return calls


def test_create_client_strips_whitespace_from_api_key(clean_auth_env, monkeypatch, fake_sdk):
    """Secret Managerに末尾の改行ごと登録されたキーは不正なヘッダー値になり、
    「Connection error.」で全判定が失敗するため、前後の空白・改行を除いて使うこと。"""
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-test\n")

    llm._create_client()

    assert fake_sdk["client"] == {"api_key": "sk-ant-test"}


def test_create_client_uses_workload_identity_without_api_key(clean_auth_env, monkeypatch, fake_sdk):
    for name, value in _FEDERATION_ENV.items():
        monkeypatch.setenv(name, value)

    llm._create_client()

    assert fake_sdk["client"] == {"credentials": "WIF"}
    assert fake_sdk["wif"] == {
        "identity_token_provider": llm._fetch_gcp_identity_token,
        "federation_rule_id": "fdrl_test",
        "organization_id": "00000000-0000-0000-0000-000000000000",
        "service_account_id": "svac_test",
        "workspace_id": "wrkspc_test",
    }


def test_create_client_falls_back_to_cli_sign_in(clean_auth_env, fake_sdk):
    """キーもフェデレーションの設定もなければ、ant auth loginで保存された認証情報を
    SDKに解決させる（ローカルでAPIキーを持たずに使うため）。"""
    llm._create_client()

    assert fake_sdk["client"] == {}


def test_create_client_without_any_credentials_explains_how_to_sign_in(clean_auth_env, monkeypatch):
    def _no_profile(**kw):
        raise anthropic.AnthropicError("Config file not found at ~/.config/anthropic/configs/default.json")

    monkeypatch.setattr(llm, "Anthropic", _no_profile)

    with pytest.raises(RuntimeError, match="ant auth login"):
        llm._create_client()


def test_fetch_gcp_identity_token_requests_metadata_server(monkeypatch):
    seen = {}

    class _Response:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def read(self):
            return b"header.payload.signature\n"

    def fake_urlopen(request, timeout):
        seen["url"] = request.full_url
        seen["flavor"] = request.get_header("Metadata-flavor")
        return _Response()

    monkeypatch.setattr(llm.urllib.request, "urlopen", fake_urlopen)

    assert llm._fetch_gcp_identity_token() == "header.payload.signature"
    assert seen["url"].startswith("http://metadata.google.internal/")
    assert "audience=https://api.anthropic.com" in seen["url"]
    assert "format=full" in seen["url"]
    assert seen["flavor"] == "Google"
