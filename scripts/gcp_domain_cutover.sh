#!/usr/bin/env bash
# TrustForge 正式網域切換（#1494 T1 / #1495 R3）
#
# 用途：把 trustforge.hurricanesoft.com.tw 從舊 AWS A record 切到
# Cloud Run（trustforge-web-production），含前置檢查、驗證與回退指引。
#
# 執行者：Eric（或持當次生產授權者）。DNS 變更為 Plesk 手動步驟。
# 前端為同源架構（frontend 打相對 /api，web 服務同源代理），无需改 app。
#
# 用法：
#   bash scripts/gcp_domain_cutover.sh precheck   # 唯讀前置檢查（可隨時跑）
#   bash scripts/gcp_domain_cutover.sh map        # 建 domain mapping（冪等）
#   bash scripts/gcp_domain_cutover.sh verify     # 切 DNS 後驗證
#   bash scripts/gcp_domain_cutover.sh rollback   # 印出回退步驟（不自動執行）
set -euo pipefail

PROJECT=squid-com-hurricanesoft
REGION=asia-east1
SERVICE=trustforge-web-production
DOMAIN=trustforge.hurricanesoft.com.tw
# 舊 AWS A record（2026-12-09 起不再維運，非回退目標）；原始 IP 不入庫，執行時以環境變數注入。
OLD_A_RECORD="${TRUSTFORGE_LEGACY_A_RECORD:-<legacy-a-record>}"
NATIVE_URL="https://trustforge-web-production-f4cuesozga-de.a.run.app"

phase="${1:-precheck}"

case "$phase" in
precheck)
  echo "=== [precheck] Web IAM 公開綁定（2026-12-09 曾漂移為空，必查）==="
  bindings=$(gcloud run services get-iam-policy "$SERVICE" --project="$PROJECT" --region="$REGION" \
    --format="value(bindings.members)" 2>/dev/null || true)
  echo "bindings: ${bindings:-（空）}"
  echo "$bindings" | grep -q "allUsers" || {
    echo "⛔ web 服務缺 allUsers/run.invoker——先修 IAM（授權動作）："
    echo "  gcloud run services add-iam-policy-binding $SERVICE --project=$PROJECT --region=$REGION \\"
    echo "    --member=allUsers --role=roles/run.invoker"
    exit 1
  }

  echo "=== [precheck] 原生 origin 健康（回退基準，必須 200）==="
  code=$(curl -s -o /dev/null -w "%{http_code}" -m 20 "$NATIVE_URL/healthz" || echo 000)
  echo "native /healthz -> $code"
  [ "$code" = "200" ] || { echo "⛔ 原生 origin 不健康，停止"; exit 1; }

  echo "=== [precheck] 目前 DNS（預期：舊 A record 或尚未切換）==="
  dig +short "$DOMAIN" || true

  echo "=== [precheck] 現有 domain mappings（trustforge 應不存在或已存在皆可續）==="
  gcloud beta run domain-mappings list --project="$PROJECT" --region="$REGION" \
    --filter="domain=$DOMAIN" || true

  echo "=== [precheck] OK：可進入 map 階段（需生產授權）==="
  ;;

map)
  echo "=== [map] 建 Cloud Run domain mapping（additive，不影響原生 URL）==="
  if gcloud beta run domain-mappings list --project="$PROJECT" --region="$REGION" \
      --filter="domain=$DOMAIN" --format="value(domain)" | grep -q "$DOMAIN"; then
    echo "mapping 已存在，跳過建立（冪等）"
  else
    gcloud beta run domain-mappings create \
      --service="$SERVICE" --domain="$DOMAIN" \
      --project="$PROJECT" --region="$REGION"
  fi
  echo
  echo "=== [map] 下一步（Plesk 手動）："
  echo "  1. 刪除 $DOMAIN 的 A record（$OLD_A_RECORD，舊 AWS）"
  echo "  2. 新增 CNAME：$DOMAIN -> ghs.googlehosted.com"
  echo "  3. 等 DNS 生效後跑：bash $0 verify"
  ;;

verify)
  echo "=== [verify] DNS 指向 ==="
  dig +short "$DOMAIN"
  echo "=== [verify] mapping 狀態 ==="
  gcloud beta run domain-mappings describe --domain="$DOMAIN" \
    --project="$PROJECT" --region="$REGION" \
    --format="yaml(status.conditions)" || true
  echo "=== [verify] HTTPS 健康（TLS 由 Google 代管，DNS 生效後數分鐘核發）==="
  for i in $(seq 1 20); do
    code=$(curl -s -o /dev/null -w "%{http_code}" -m 20 "https://$DOMAIN/healthz" || echo 000)
    echo "  attempt $i: https://$DOMAIN/healthz -> $code"
    [ "$code" = "200" ] && break
    sleep 30
  done
  [ "$code" = "200" ] || { echo "⛔ TLS/健康未過，考慮 rollback"; exit 1; }
  echo "=== [verify] 首頁與 API 冒煙 ==="
  curl -s -o /dev/null -w "home -> %{http_code}\n" -m 20 "https://$DOMAIN/"
  curl -s -m 20 "https://$DOMAIN/api/status" | head -c 200; echo
  echo "=== [verify] 原生 origin 仍可用（回退路徑健在）==="
  curl -s -o /dev/null -w "native -> %{http_code}\n" -m 20 "$NATIVE_URL/healthz"
  echo "=== [verify] OK：請 Eric 親開瀏覽器驗 https://$DOMAIN/ 工作流程 ==="
  ;;

rollback)
  cat <<EOF
=== [rollback] 回退步驟（手動，皆為低風險 additive 逆操作）===
1. DNS：把 $DOMAIN 的 CNAME 改回 A record $OLD_A_RECORD —— ⛔ 僅在舊 AWS
   仍維運時才有意義；2026-12-09 起 AWS 不再使用，預設回退＝直接告知使用者
   改用原生 origin，DNS 留 CNAME 待修。
2. 預設回退入口（恆可用）：$NATIVE_URL
3. 若要移除 mapping：
   gcloud beta run domain-mappings delete --domain=$DOMAIN \\
     --project=$PROJECT --region=$REGION
4. 回退後驗證：curl -s -o /dev/null -w "%{http_code}" $NATIVE_URL/healthz（應 200）
EOF
  ;;

*)
  echo "usage: $0 [precheck|map|verify|rollback]"; exit 2;;
esac
