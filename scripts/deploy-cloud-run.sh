#!/usr/bin/env bash
# Cloud Runへのデプロイコマンドを固定化するスクリプト。
#
# --max-instances=1 は必須。public_usage.json（1日の利用上限カウンタ）と
# telemetry.jsonlはインスタンスのローカルファイルにプロセス内ロックで
# 書き込んでおり、複数インスタンスをまたいだ共有・排他制御をしていない。
# 上限を上げると「1日20回まで」の制約がインスタンス数倍に緩んでしまう。
# 複数インスタンスに対応させるには、これらの状態をFirestore等の
# 共有ストレージに移す作り替えが別途必要（フェーズ3のマルチユーザー化と合わせて検討）。
#
# Claude APIへはAPIキーではなくWorkload Identity Federationで認証する。
# 割り当てたサービスアカウントのIDトークンを、Claude Consoleで登録した
# フェデレーションルールで短命のアクセストークンに交換する（app/llm.py）。
set -euo pipefail

cd "$(dirname "$0")/.."

# ID類は秘密情報ではないが、ライセンスなしのPublicリポジトリに組織固有の値を
# 残さないため、git管理外の.env.deployから読み込む（.env.deploy.exampleを参照）。
if [ -f .env.deploy ]; then
  set -a
  # shellcheck disable=SC1091
  source .env.deploy
  set +a
fi

PROJECT_ID="${PROJECT_ID:-$(gcloud config get-value project 2>/dev/null)}"
if [ -z "${PROJECT_ID}" ]; then
  echo "PROJECT_IDが未設定です。環境変数PROJECT_IDを指定するか、gcloud config set projectで設定してください。" >&2
  exit 1
fi
REGION="${REGION:-asia-northeast1}"

for name in ANTHROPIC_FEDERATION_RULE_ID ANTHROPIC_ORGANIZATION_ID ANTHROPIC_SERVICE_ACCOUNT_ID ANTHROPIC_WORKSPACE_ID; do
  if [ -z "${!name:-}" ]; then
    echo "${name}が未設定です。.env.deploy.exampleを.env.deployにコピーして設定してください。" >&2
    exit 1
  fi
done

# --clear-secrets: 以前のAPIキー方式のANTHROPIC_API_KEYが残っていると、
# app/llm.pyがそちらを優先してしまうため、毎回外しておく。
gcloud run deploy job-fit-agent \
  --source . \
  --project="${PROJECT_ID}" \
  --region="${REGION}" \
  --allow-unauthenticated \
  --max-instances=1 \
  --min-instances=0 \
  --service-account="job-fit-agent-runner@${PROJECT_ID}.iam.gserviceaccount.com" \
  --clear-secrets \
  --set-env-vars="ANTHROPIC_FEDERATION_RULE_ID=${ANTHROPIC_FEDERATION_RULE_ID},ANTHROPIC_ORGANIZATION_ID=${ANTHROPIC_ORGANIZATION_ID},ANTHROPIC_SERVICE_ACCOUNT_ID=${ANTHROPIC_SERVICE_ACCOUNT_ID},ANTHROPIC_WORKSPACE_ID=${ANTHROPIC_WORKSPACE_ID}"
