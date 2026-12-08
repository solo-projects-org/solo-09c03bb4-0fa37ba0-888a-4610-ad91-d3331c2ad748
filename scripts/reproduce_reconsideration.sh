#!/usr/bin/env bash
# =============================================================================
# 可重现的“旧改报复议 -> 复议通过 -> 退回新改报”API 走查（curl + 标准库 python3）。
#
# 用法：
#   1) 先启动服务：docker compose up -d --build
#      或本地：  DB_PATH=./data/accounting.db ENABLE_DEMO_ENDPOINTS=1 \
#                .venv/bin/uvicorn app.main:app --host 127.0.0.1 --port 8000
#   2) bash scripts/reproduce_reconsideration.sh
#      可选 BASE_URL=http://127.0.0.1:8000
#
# 脚本先 POST /api/v1/admin/load-demo 重置固定示范数据，然后在 PARK-01 主线
# 2026-11-18 10:00 小时（基准 100）上演示完整复议链：
#   旧改报 R_OLD 70->60 被普通复核退回(净43)
#   -> 凭原报告号发起复议(第1轮)
#   -> 复议期间受理同小时新改报 R_NEW=65(待复核临时生效,净48)
#   -> 开第2轮；第1轮迟到决定带 round_no=1 -> 409 不能结案
#   -> 不带本轮编号 -> 422
#   -> 带本轮编号 round_no=2 复议通过(R_OLD 翻为 approved；此刻最新合格仍是
#      更新的待复核 R_NEW=65，净48)
#   -> 普通复核退回 R_NEW -> 按统一取数规则排除 R_NEW，选中已复议通过的
#      R_OLD=60 -> 净削减 53
# 每个响应原样保存到 docs/reconsideration-output/<编号>-<名称>.json，
# HTTP 状态码保存到同名 .status；末尾运行 scripts/verify_reconsideration.py 断言。
# =============================================================================
set -euo pipefail

BASE_URL="${BASE_URL:-http://127.0.0.1:8000}"
ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
OUT_DIR="${ROOT_DIR}/docs/reconsideration-output"
JGET="python3 ${ROOT_DIR}/scripts/jget.py"
mkdir -p "${OUT_DIR}"

# call <输出名> <METHOD> <path> [JSON body]
# 响应体写 <name>.json，HTTP 状态码写 <name>.status（错误用例也要留证）。
call() {
  local name="$1"; local method="$2"; local path="$3"; local body="${4:-}"
  local out="${OUT_DIR}/${name}.json"
  local status_file="${OUT_DIR}/${name}.status"
  echo
  echo "────────────────────────────────────────────────────────────────────────"
  echo "▶ REQUEST  ${method} ${BASE_URL}${path}"
  if [[ -n "${body}" ]]; then
    echo "  BODY     ${body}"
  fi
  local args=(-sS -X "${method}" "${BASE_URL}${path}" -H 'Content-Type: application/json'
              -o "${out}" -w '%{http_code}')
  if [[ -n "${body}" ]]; then
    args+=(--data "${body}")
  fi
  local code
  code="$(curl "${args[@]}")"
  printf '%s\n' "${code}" > "${status_file}"
  echo "  HTTP ${code}  (saved: docs/reconsideration-output/${name}.json / .status)"
  python3 -m json.tool "${out}" || cat "${out}"
}

echo "================================================================"
echo " 园区削峰核算 —— 旧改报复议/轮次 fencing 可重现走查"
echo " BASE_URL = ${BASE_URL}"
echo " OUT_DIR  = ${OUT_DIR}"
echo "================================================================"

call 00-health GET /health

# 重置为固定示范场景（仅演示接口开启时可用）
call 01-load-demo POST /api/v1/admin/load-demo '{}'

MAIN="/api/v1/sites/PARK-01/activities/ACT-20261118-PARK01-MAIN/accounting"
H10="2026-11-18T10:00:00Z"

# ① 补报主线缺失的 11 点 85 kWh（使主线核算可出数：补报后净 43）
call 02-supplement-h11 POST /api/v1/readings '{
  "site_id": "PARK-01",
  "hour": "2026-11-18T11:00:00Z",
  "kwh": 85.0,
  "report_type": "supplement",
  "submitted_by": "recon-script",
  "note": "复议走查：先补齐 11 点"
}'

# ② 旧改报 R_OLD：10 点 70 -> 60，随后被普通复核退回（演示“旧改报判错”的旧结论）
call 03-old-correct-h10 POST /api/v1/corrections '{
  "site_id": "PARK-01",
  "hour": "2026-11-18T10:00:00Z",
  "kwh": 60.0,
  "submitted_by": "operator-li",
  "note": "旧改报：抄表认为 10 点应为 60"
}'
RID_OLD="$(${JGET} "${OUT_DIR}/03-old-correct-h10.json" report.report_id)"
echo "  >> 旧改报 report_id = ${RID_OLD}"

call 04-old-reject-h10 POST "/api/v1/reviews/${RID_OLD}/reject" '{
  "reviewed_by": "reviewer-zhou",
  "reason": "旧复核结论：现场表计无误，退回旧改报，维持 70 kWh（事后发现该判定有误）"
}'

call 05-accounting-old-rejected GET "${MAIN}"

# ③ 复核员凭原报告号发起复议 -> 案件 RC-...，本轮编号 round_no=1
call 06-recon-init POST /api/v1/reconsiderations "{
  \"report_id\": \"${RID_OLD}\",
  \"initiated_by\": \"reviewer-chen\",
  \"reason\": \"复查表计封印与现场台账照片，10 点读数确为 60；原退回判定错误，发起复议\"
}"
CASE_ID="$(${JGET} "${OUT_DIR}/06-recon-init.json" case_id)"
ROUND1="$(${JGET} "${OUT_DIR}/06-recon-init.json" round_no)"
echo "  >> 复议案件 case_id = ${CASE_ID}；首轮编号 = ${ROUND1}"

# ④ 复议期间照常受理同小时的新改报 R_NEW=65（待复核，按规则临时成为最新生效值）
call 07-new-correct-h10-during-recon POST /api/v1/corrections '{
  "site_id": "PARK-01",
  "hour": "2026-11-18T10:00:00Z",
  "kwh": 65.0,
  "submitted_by": "operator-wang",
  "note": "复议进行中同小时新改报：新一轮抄表 65"
}'
RID_NEW="$(${JGET} "${OUT_DIR}/07-new-correct-h10-during-recon.json" report.report_id)"
echo "  >> 复议期间新改报 report_id = ${RID_NEW}"

call 08-accounting-new-pending GET "${MAIN}"

# ⑤ 开启第 2 轮（补充第三方校验材料）；第 1 轮变为 superseded
call 09-recon-open-round2 POST "/api/v1/reconsiderations/${CASE_ID}/rounds" '{
  "opened_by": "reviewer-chen",
  "reason": "补充第三方校验报告，开启第二轮复议"
}'
ROUND2="$(${JGET} "${OUT_DIR}/09-recon-open-round2.json" round_no)"
echo "  >> 当前本轮编号 = ${ROUND2}"

# ⑥ 旧轮（第 1 轮）决定迟到：携带 round_no=1 -> 预期 409，不能结案
call 10-late-decision-round1 POST "/api/v1/reconsiderations/${CASE_ID}/decisions" "{
  \"round_no\": ${ROUND1},
  \"decision\": \"approve\",
  \"decided_by\": \"reviewer-chen\",
  \"note\": \"第一轮的决定迟到送达：支持旧改报 60\"
}"

# ⑦ 提交决定不带本轮编号 -> 预期 422
call 11-decision-missing-round POST "/api/v1/reconsiderations/${CASE_ID}/decisions" '{
  "decision": "approve",
  "decided_by": "reviewer-chen",
  "note": "未带本轮编号的决定"
}'

# ⑧ 携带本轮编号 2 提交复议通过：R_OLD 翻为 approved；
#    此刻同小时更新的待复核 R_NEW=65 仍按报送顺序规则占据生效值。
call 12-decision-round2-approve POST "/api/v1/reconsiderations/${CASE_ID}/decisions" "{
  \"round_no\": ${ROUND2},
  \"decision\": \"approve\",
  \"decided_by\": \"reviewer-chen\",
  \"note\": \"第二轮复议结论：旧改报 60 kWh 成立，原退回决定撤销\"
}"

call 13-recon-case-decided GET "/api/v1/reconsiderations/${CASE_ID}"

# ⑨ 退回复议期间提交的新改报 R_NEW：退回取数同样走统一规则，
#    R_NEW 被排除后选中已复议通过的 R_OLD=60 -> 最终净削减 53。
call 14-reject-new-h10 POST "/api/v1/reviews/${RID_NEW}/reject" '{
  "reviewed_by": "reviewer-zhou",
  "reason": "新改报 65 依据不足，予以退回；同小时旧改报 R_OLD 已经复议通过(60)，按最初报送顺序取最新合格一笔"
}'

call 15-accounting-final GET "${MAIN}"

# ⑩ 读数查询 / 复议历史 / 列表 / 报数流水留证
call 16-readings-h10 GET "/api/v1/readings?site_id=PARK-01&start=${H10}&end=${H10}"
call 17-recon-by-report GET "/api/v1/reports/${RID_OLD}/reconsiderations"
call 18-recon-list-park01 GET "/api/v1/reconsiderations?site_id=PARK-01&limit=50"
call 19-reports-h10 GET "/api/v1/reports?site_id=PARK-01&hour=${H10}&limit=50"

echo
echo "================================================================"
echo " 关键断言（scripts/verify_reconsideration.py）"
echo "================================================================"
python3 "${ROOT_DIR}/scripts/verify_reconsideration.py" "${OUT_DIR}"

echo
echo "✅ 复议走查完成。响应证据目录：${OUT_DIR}"
