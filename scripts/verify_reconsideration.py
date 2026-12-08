#!/usr/bin/env python3
"""校验 reproduce_reconsideration.sh 保存的复议证据是否符合任务口径与预期数字。

用法: python3 scripts/verify_reconsideration.py [docs/reconsideration-output]
仅使用标准库；任何断言失败都会以非零码退出。
"""

from __future__ import annotations

import json
import sys
from pathlib import Path


H10 = "2026-11-18T10:00:00Z"
P1_H10_SEED = "RPT-DEMO-P1-ACT-20261118-H10"

# 每个证据文件的预期 HTTP 状态码（.status sidecar 由走查脚本写入）。
EXPECTED_STATUS = {
    "00-health": 200,
    "01-load-demo": 200,
    "02-supplement-h11": 201,
    "03-old-correct-h10": 201,
    "04-old-reject-h10": 200,
    "05-accounting-old-rejected": 200,
    "06-recon-init": 201,
    "07-new-correct-h10-during-recon": 201,
    "08-accounting-new-pending": 200,
    "09-recon-open-round2": 201,
    "10-late-decision-round1": 409,
    "11-decision-missing-round": 422,
    "12-decision-round2-approve": 200,
    "13-recon-case-decided": 200,
    "14-reject-new-h10": 200,
    "15-accounting-final": 200,
    "16-readings-h10": 200,
    "17-recon-by-report": 200,
    "18-recon-list-park01": 200,
    "19-reports-h10": 200,
}


def load(out_dir: Path, name: str) -> dict:
    path = out_dir / f"{name}.json"
    if not path.exists():
        raise SystemExit(f"缺少响应文件: {path}（请先运行 scripts/reproduce_reconsideration.sh）")
    with path.open("r", encoding="utf-8") as fh:
        return json.load(fh)


def load_status(out_dir: Path, name: str) -> int | None:
    path = out_dir / f"{name}.status"
    if not path.exists():
        return None
    return int(path.read_text(encoding="utf-8").strip())


class Checks:
    def __init__(self) -> None:
        self.passed = 0
        self.failures: list[str] = []

    def check(self, label: str, actual, expected) -> None:
        if actual == expected:
            self.passed += 1
            print(f"  PASS  {label}: {actual}")
        else:
            self.failures.append(f"{label}: expected {expected!r}, got {actual!r}")
            print(f"  FAIL  {label}: expected {expected!r}, got {actual!r}")

    def check_true(self, label: str, value: bool, detail: str = "") -> None:
        if value:
            self.passed += 1
            print(f"  PASS  {label}")
        else:
            self.failures.append(f"{label} {detail}")
            print(f"  FAIL  {label} {detail}")

    def close(self, label: str, actual: float | None, expected: float, tol: float = 1e-6) -> None:
        ok = actual is not None and abs(actual - expected) <= tol
        if ok:
            self.passed += 1
            print(f"  PASS  {label}: {actual} ≈ {expected}")
        else:
            self.failures.append(f"{label}: expected ~{expected}, got {actual}")
            print(f"  FAIL  {label}: expected ~{expected}, got {actual}")


def h10_detail(accounting: dict) -> dict:
    return next(d for d in accounting["hourly_detail"] if d["hour"] == H10)


def main() -> int:
    out_dir = Path(sys.argv[1]) if len(sys.argv) > 1 else Path(__file__).resolve().parent.parent / "docs" / "reconsideration-output"
    c = Checks()

    print("\n[0] HTTP 状态码留证")
    for name, expected in EXPECTED_STATUS.items():
        code = load_status(out_dir, name)
        if code is None:
            c.check_true(f"{name} 状态码文件存在", False, "缺少 .status")
        else:
            c.check(f"{name}.http", code, expected)

    old_corr = load(out_dir, "03-old-correct-h10")
    old_reject = load(out_dir, "04-old-reject-h10")
    before_recon = load(out_dir, "05-accounting-old-rejected")
    init = load(out_dir, "06-recon-init")
    new_corr = load(out_dir, "07-new-correct-h10-during-recon")
    during_new = load(out_dir, "08-accounting-new-pending")
    round2 = load(out_dir, "09-recon-open-round2")
    late = load(out_dir, "10-late-decision-round1")
    missing_round = load(out_dir, "11-decision-missing-round")
    decision = load(out_dir, "12-decision-round2-approve")
    case_final = load(out_dir, "13-recon-case-decided")
    reject_new = load(out_dir, "14-reject-new-h10")
    final = load(out_dir, "15-accounting-final")
    readings = load(out_dir, "16-readings-h10")
    by_report = load(out_dir, "17-recon-by-report")
    recon_list = load(out_dir, "18-recon-list-park01")
    reports_h10 = load(out_dir, "19-reports-h10")

    rid_old = old_corr["report"]["report_id"]
    rid_new = new_corr["report"]["report_id"]
    case_id = init["case_id"]

    print("\n[1] 旧改报 setup：R_OLD=60 被普通复核退回 -> 按原数据 70 出数（净 43）")
    c.check("old_corr.state", old_corr["report"]["review_state"], "pending")
    c.close("old_reject.reading_h10", old_reject["reading"]["kwh"], 70.0)
    c.check("old_reject.state", old_reject["report"]["review_state"], "rejected")
    c.check("before_recon.status", before_recon["status"], "computed")
    c.close("before_recon.net", before_recon["metrics"]["net_reduction_kwh"], 43.0)
    c.close("before_recon.h10", h10_detail(before_recon)["actual_kwh"], 70.0)

    print("\n[2] 凭原报告号发起复议：案件 open、本轮编号 1、原结论快照 rejected")
    c.check("init.http_body.case_id", init["reconsideration"]["case_id"], case_id)
    c.check("init.round_no_top", init["round_no"], 1)
    c.check("init.case.status", init["reconsideration"]["status"], "open")
    c.check("init.case.current_round", init["reconsideration"]["current_round"], 1)
    c.check("init.case.origin_report_id", init["reconsideration"]["origin_report_id"], rid_old)
    c.check("init.case.origin_state", init["reconsideration"]["origin_state"], "rejected")
    c.check("init.rounds", [(r["round_no"], r["status"]) for r in init["reconsideration"]["rounds"]],
            [(1, "open")])

    print("\n[3] 复议期间照常受理同小时新改报 R_NEW=65；规则选最新合格笔 -> 净 48")
    c.check("new_corr.state", new_corr["report"]["review_state"], "pending")
    c.close("new_corr.kwh", new_corr["report"]["kwh"], 65.0)
    c.close("during_new.net", during_new["metrics"]["net_reduction_kwh"], 48.0)
    h = h10_detail(during_new)
    c.close("during_new.h10", h["actual_kwh"], 65.0)
    c.check("during_new.h10.source", h["effective_report_id"], rid_new)
    c.check("during_new.h10.selected", h["selection_selected_report_id"], rid_new)
    c.check("during_new.candidate_order",
            [x["report_id"] for x in h["selection_candidates"]],
            [P1_H10_SEED, rid_old, rid_new])

    print("\n[4] 开第二轮；旧轮迟到决定被 fencing 拒绝（409，不结案、无决定）")
    c.check("round2.round_no", round2["round_no"], 2)
    c.check("round2.current_round", round2["reconsideration"]["current_round"], 2)
    c.check("round2.round_status",
            {r["round_no"]: r["status"] for r in round2["reconsideration"]["rounds"]},
            {1: "superseded", 2: "open"})
    c.check("late.error_code", late.get("error", {}).get("code"), "conflict")
    c.check("late.details.reason", late.get("error", {}).get("details", {}).get("reason"),
            "stale_round")
    c.check("late.details.submitted_round",
            late.get("error", {}).get("details", {}).get("submitted_round_no"), 1)
    c.check("late.details.current_round",
            late.get("error", {}).get("details", {}).get("current_round"), 2)
    # 旧轮拒绝后案件仍 open、无决定这一不变量，由 pytest 全链路用例与
    # 12 号有效决定（必须 round_no=2 才成功）共同保证。

    print("\n[5] 缺本轮编号 -> 422 统一校验信封")
    c.check("missing_round.error_code",
            missing_round.get("error", {}).get("code"), "request_validation_error")

    print("\n[6] 带本轮编号 2 复议通过：旧改报翻 approved；决定与生效读数同事务返回")
    c.check("case13.status", case_final.get("status"), "decided")
    c.check("case13.decision_rounds",
            [d["round_no"] for d in case_final.get("decisions", [])], [2])
    c.check("decision.ok", decision.get("ok"), True)
    c.check("decision.round_no", decision["decision"]["round_no"], 2)
    c.check("decision.decision", decision["decision"]["decision"], "approve")
    c.check("decision.case_status", decision["reconsideration"]["status"], "decided")
    c.check("decision.final", decision["reconsideration"]["final_decision"], "approve")
    c.check("decision.origin.review_state", decision["report"]["review_state"], "approved")
    c.check("decision.origin.recon_state", decision["report"]["recon_state"], "approved")
    # 决定提交瞬间，更新的待复核 R_NEW 仍按顺序规则生效（原子快照）。
    c.close("decision.reading.kwh", decision["reading"]["kwh"], 65.0)
    c.check("decision.reading.source", decision["reading"]["effective_report_id"], rid_new)
    c.check("decision.applied_snapshot",
            decision["decision"]["applied_effective_report_id"], rid_new)

    print("\n[7] 退回新改报：退回也按统一规则取数 -> 选中已复议通过的 R_OLD=60 -> 净 53")
    c.check("reject_new.state", reject_new["report"]["review_state"], "rejected")
    c.close("reject_new.reading.kwh", reject_new["reading"]["kwh"], 60.0)
    c.check("reject_new.reading.source", reject_new["reading"]["effective_report_id"], rid_old)
    c.check("final.status", final["status"], "computed")
    m = final["metrics"]
    c.close("final.peak", m["peak_shaving_kwh"], 75.0)
    c.close("final.rebound", m["rebound_kwh"], 22.0)
    c.close("final.net", m["net_reduction_kwh"], 53.0)
    hf = h10_detail(final)
    c.close("final.h10.actual", hf["actual_kwh"], 60.0)
    c.check("final.h10.source", hf["effective_report_id"], rid_old)
    c.check("final.h10.selected", hf["selection_selected_report_id"], rid_old)
    c.check_true("final.h10 指针与规则一致", hf["selection_matches_materialized"] is True)
    sel = [x for x in hf["selection_candidates"] if x["selected_by_rule"]]
    c.check("final.h10.selected_ids", [x["report_id"] for x in sel], [rid_old])
    states = {x["report_id"]: x["review_state"] for x in hf["selection_candidates"]}
    c.check("final.candidate.old_state", states.get(rid_old), "approved")
    c.check("final.candidate.new_state", states.get(rid_new), "rejected")

    print("\n[8] 读数查询 / 历次决定可查 / 列表 / 流水")
    c.check("readings.h10.count", len(readings["readings"]), 1)
    c.close("readings.h10.kwh", readings["readings"][0]["kwh"], 60.0)
    c.check("readings.h10.source", readings["readings"][0]["effective_report_id"], rid_old)
    c.check("readings.h10.state", readings["readings"][0]["review_state"], "approved")

    c.check("by_report.report_id", by_report["report"]["report_id"], rid_old)
    c.check("by_report.case_count", len(by_report["reconsiderations"]), 1)
    bc = by_report["reconsiderations"][0]
    c.check("by_report.case_id", bc["case_id"], case_id)
    c.check("by_report.rounds",
            [(r["round_no"], r["status"]) for r in bc["rounds"]],
            [(1, "superseded"), (2, "decided")])
    c.check("by_report.decisions",
            [(d["round_no"], d["decision"]) for d in bc["decisions"]],
            [(2, "approve")])

    c.check_true("list 含本案",
                 any(x["case_id"] == case_id for x in recon_list["reconsiderations"]))
    reports = {x["report_id"]: x for x in reports_h10["reports"]}
    c.check("reports.seed.state", reports[P1_H10_SEED]["review_state"], "none")
    c.check("reports.old.state", reports[rid_old]["review_state"], "approved")
    c.check("reports.old.recon", reports[rid_old]["recon_state"], "approved")
    c.check("reports.new.state", reports[rid_new]["review_state"], "rejected")

    print("\n================================================================")
    print(f"  复议走查断言通过 {c.passed} 项；失败 {len(c.failures)} 项。")
    if c.failures:
        for f in c.failures:
            print("  -", f)
        return 1
    print("  ✅ 复议轮次 fencing 与统一取数规则全部符合预期。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
