"""复议（旧改报重新审理）、轮次 fencing 与统一取数规则测试。

覆盖任务新口径：
- 已通过 / 已退回的旧改报都可凭原报告号发起复议；
- 提交复议决定必须带本轮编号，旧轮/错轮决定 409 且不能结案；
- 历次决定与轮次可查（案件详情 + 按原报告号查询）；
- 复议期间照常受理同小时新改报；
- 读数查询与核算按“初报/补报/普通待复核/已通过改报中最初报送顺序最新一笔”取数，
  退回改报走同一条规则；
- 复议状态与生效读数同一事务提交，失败回滚、继续按原状态供数。
"""

from __future__ import annotations

import pytest

from app import demo, service

MAIN = "ACT-20261118-PARK01-MAIN"
H10 = "2026-11-18T10:00:00Z"
H11 = "2026-11-18T11:00:00Z"
H12 = "2026-11-18T12:00:00Z"
P1_H10_SEED = "RPT-DEMO-P1-ACT-20261118-H10"
P1_H12_SEED = "RPT-DEMO-P1-ACT-20261118-H12"


def _reset_park_with_supplement(client) -> None:
    r = client.post("/api/v1/admin/load-demo", json={})
    assert r.status_code == 200, r.text
    r = client.post(
        "/api/v1/readings",
        json={
            "site_id": "PARK-01",
            "hour": H11,
            "kwh": 85.0,
            "report_type": "supplement",
            "submitted_by": "pytest",
            "note": "补报 11 点",
        },
    )
    assert r.status_code == 201, r.text


def _main_metrics(client) -> dict:
    r = client.get(f"/api/v1/sites/PARK-01/activities/{MAIN}/accounting")
    assert r.status_code == 200, r.text
    return r.json()


def _h10_detail(accounting: dict) -> dict:
    return next(d for d in accounting["hourly_detail"] if d["hour"] == H10)


def test_reconsideration_full_chain_fencing_and_selection_rule(client):
    """主线演示链：旧改报被错退 -> 复议(轮次 fencing) -> 复议通过 -> 退回新改报。"""
    _reset_park_with_supplement(client)

    # ① 旧改报 R_OLD：10 点 70 -> 60，普通复核被退回（“旧改报判错”的旧结论）。
    r = client.post(
        "/api/v1/corrections",
        json={"site_id": "PARK-01", "hour": H10, "kwh": 60.0,
              "submitted_by": "operator-li", "note": "10点疑似多计"},
    )
    assert r.status_code == 201, r.text
    rid_old = r.json()["report"]["report_id"]
    r = client.post(
        f"/api/v1/reviews/{rid_old}/reject",
        json={"reviewed_by": "reviewer-zhou", "reason": "原复核：维持 70"},
    )
    assert r.status_code == 200, r.text
    assert r.json()["reading"]["kwh"] == 70.0
    view = _main_metrics(client)
    assert view["metrics"]["net_reduction_kwh"] == 43.0
    assert _h10_detail(view)["actual_kwh"] == 70.0

    # ② 复核员发现旧判错了，凭原报告号发起复议 -> 案件 open，本轮编号 1。
    r = client.post(
        "/api/v1/reconsiderations",
        json={"report_id": rid_old, "initiated_by": "reviewer-chen",
              "reason": "封印照片与现场台账证明 10 点应为 60，原退回有误"},
    )
    assert r.status_code == 201, r.text
    init = r.json()
    case_id = init["case_id"]
    assert init["round_no"] == 1
    case = init["reconsideration"]
    assert case["case_id"] == case_id
    assert case["status"] == "open"
    assert case["current_round"] == 1
    assert case["origin_report_id"] == rid_old
    assert case["origin_state"] == "rejected"
    assert len(case["rounds"]) == 1 and case["rounds"][0]["round_no"] == 1

    # ③ 复议期间照常受理同小时新改报 R_NEW=65（不被复议案件阻塞）。
    r = client.post(
        "/api/v1/corrections",
        json={"site_id": "PARK-01", "hour": H10, "kwh": 65.0,
              "submitted_by": "operator-wang", "note": "复议期间新抄表"},
    )
    assert r.status_code == 201, r.text
    rid_new = r.json()["report"]["report_id"]
    assert r.json()["report"]["review_state"] == "pending"
    # 新待复核改报是最新合格一笔 -> 生效 65；净削减 = 70 - 22 = 48。
    view = _main_metrics(client)
    assert view["metrics"]["net_reduction_kwh"] == 48.0
    h10 = _h10_detail(view)
    assert h10["actual_kwh"] == 65.0
    assert h10["effective_report_id"] == rid_new
    assert h10["selection_selected_report_id"] == rid_new
    # 候选链按最初报送顺序：种子初报 -> 旧改报 -> 新改报。
    cand_ids = [c["report_id"] for c in h10["selection_candidates"]]
    assert cand_ids == [P1_H10_SEED, rid_old, rid_new]

    # ④ 开启第 2 轮（补充证据）；第 1 轮被作废。
    r = client.post(
        f"/api/v1/reconsiderations/{case_id}/rounds",
        json={"opened_by": "reviewer-chen", "reason": "第三方校验材料，启动第二轮"},
    )
    assert r.status_code == 201, r.text
    assert r.json()["round_no"] == 2
    case = r.json()["reconsideration"]
    assert case["current_round"] == 2
    assert {x["round_no"]: x["status"] for x in case["rounds"]} == {
        1: "superseded", 2: "open",
    }

    # ⑤ 旧轮（第 1 轮）决定迟到 -> 409，不能结案，数据不变。
    r = client.post(
        f"/api/v1/reconsiderations/{case_id}/decisions",
        json={"round_no": 1, "decision": "approve", "decided_by": "reviewer-chen",
              "note": "迟到的第一轮决定"},
    )
    assert r.status_code == 409, r.text
    err = r.json()["error"]
    assert err["code"] == "conflict"
    assert err["details"]["reason"] == "stale_round"
    assert err["details"]["current_round"] == 2

    case = client.get(f"/api/v1/reconsiderations/{case_id}").json()
    assert case["status"] == "open"
    assert case["decisions"] == []
    view = _main_metrics(client)
    assert view["metrics"]["net_reduction_kwh"] == 48.0

    # ⑥ 不带本轮编号 -> 422（“提交复议决定时须带本轮编号”）。
    r = client.post(
        f"/api/v1/reconsiderations/{case_id}/decisions",
        json={"decision": "approve", "decided_by": "reviewer-chen"},
    )
    assert r.status_code == 422
    assert r.json()["error"]["code"] == "request_validation_error"

    # 不存在的轮次编号 -> 409，同样不结案。
    r = client.post(
        f"/api/v1/reconsiderations/{case_id}/decisions",
        json={"round_no": 99, "decision": "approve"},
    )
    assert r.status_code == 409
    assert client.get(f"/api/v1/reconsiderations/{case_id}").json()["status"] == "open"

    # ⑦ 用本轮编号 2 提交“复议通过”：旧改报翻为 approved；
    #    但同小时更新的待复核新改报 R_NEW 仍按规则占据生效值 65。
    r = client.post(
        f"/api/v1/reconsiderations/{case_id}/decisions",
        json={"round_no": 2, "decision": "approve", "decided_by": "reviewer-chen",
              "note": "复议通过：认可旧改报 60 kWh"},
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["decision"]["round_no"] == 2
    assert body["decision"]["decision"] == "approve"
    assert body["reconsideration"]["status"] == "decided"
    assert body["reconsideration"]["final_decision"] == "approve"
    assert body["report"]["report_id"] == rid_old
    assert body["report"]["review_state"] == "approved"
    assert body["report"]["recon_state"] == "approved"
    assert body["reading"]["kwh"] == 65.0
    assert body["reading"]["effective_report_id"] == rid_new

    # 重复提交同一轮决定 -> 409。
    r = client.post(
        f"/api/v1/reconsiderations/{case_id}/decisions",
        json={"round_no": 2, "decision": "approve"},
    )
    assert r.status_code == 409

    # ⑧ 退回新改报 R_NEW：退回取数也走统一规则 -> 排除 R_NEW，
    #    报送顺序中最近的合格一笔是已经复议通过的旧改报 R_OLD=60。
    r = client.post(
        f"/api/v1/reviews/{rid_new}/reject",
        json={"reviewed_by": "reviewer-zhou",
              "reason": "新改报依据不足退回；旧改报已经复议通过，按报送顺序取 R_OLD=60"},
    )
    assert r.status_code == 200, r.text
    assert r.json()["report"]["review_state"] == "rejected"
    assert r.json()["reading"]["kwh"] == 60.0
    assert r.json()["reading"]["effective_report_id"] == rid_old

    # ⑨ 最终核算：h10=60 -> 削峰 75、反弹 22、净削减 53。
    view = _main_metrics(client)
    assert view["status"] == "computed"
    m = view["metrics"]
    assert (m["peak_shaving_kwh"], m["rebound_kwh"], m["net_reduction_kwh"]) == (75.0, 22.0, 53.0)
    h10 = _h10_detail(view)
    assert h10["actual_kwh"] == 60.0
    assert h10["effective_report_id"] == rid_old
    assert h10["selection_selected_report_id"] == rid_old
    assert h10["selection_matches_materialized"] is True
    selected = [c for c in h10["selection_candidates"] if c["selected_by_rule"]]
    assert [c["report_id"] for c in selected] == [rid_old]
    states = {c["report_id"]: c["review_state"] for c in h10["selection_candidates"]}
    assert states[rid_old] == "approved"
    assert states[rid_new] == "rejected"

    # ⑩ 读数查询同样按规则返回 R_OLD=60。
    r = client.get(
        "/api/v1/readings",
        params={"site_id": "PARK-01", "start": H10, "end": H10},
    )
    assert r.status_code == 200
    readings = r.json()["readings"]
    assert len(readings) == 1
    assert readings[0]["kwh"] == 60.0
    assert readings[0]["effective_report_id"] == rid_old
    assert readings[0]["review_state"] == "approved"

    # ⑪ 历次决定可查：案件详情 + 按原报告号查询 + 列表过滤。
    detail = client.get(f"/api/v1/reconsiderations/{case_id}").json()
    assert detail["status"] == "decided"
    assert [d["round_no"] for d in detail["decisions"]] == [2]
    # 决定提交瞬间与复议状态一同落库的生效读数是当时最新合格的新待复核改报 R_NEW=65；
    # 之后退回 R_NEW 才由普通复核事务把生效值切到 R_OLD（见上面 ⑧⑨⑩）。
    assert detail["decisions"][0]["applied_effective_report_id"] == rid_new
    assert detail["decisions"][0]["applied_kwh"] == 65.0
    by_report = client.get(f"/api/v1/reports/{rid_old}/reconsiderations").json()
    assert by_report["report"]["report_id"] == rid_old
    assert len(by_report["reconsiderations"]) == 1
    assert by_report["reconsiderations"][0]["case_id"] == case_id
    listed = client.get("/api/v1/reconsiderations", params={"site_id": "PARK-01"}).json()
    assert any(c["case_id"] == case_id for c in listed["reconsiderations"])
    open_list = client.get(
        "/api/v1/reconsiderations", params={"site_id": "PARK-01", "status": "open"}
    ).json()
    assert all(c["case_id"] != case_id for c in open_list["reconsiderations"])

    # 报数流水里三笔 h10 报告的最终状态。
    reports = client.get(
        "/api/v1/reports", params={"site_id": "PARK-01", "hour": H10, "limit": 50}
    ).json()["reports"]
    by_id = {x["report_id"]: x for x in reports}
    assert by_id[P1_H10_SEED]["review_state"] == "none"
    assert by_id[rid_old]["review_state"] == "approved"
    assert by_id[rid_old]["recon_state"] == "approved"
    assert by_id[rid_new]["review_state"] == "rejected"


def test_reconsideration_accepts_approved_and_rejected_but_rejects_others(client):
    _reset_park_with_supplement(client)

    # 被退回的旧改报可复议（主线已覆盖，这里再验发起响应字段）。
    c_rej = client.post(
        "/api/v1/corrections",
        json={"site_id": "PARK-01", "hour": H10, "kwh": 60.0},
    ).json()["report"]["report_id"]
    client.post(f"/api/v1/reviews/{c_rej}/reject", json={"reviewed_by": "z"})
    r = client.post("/api/v1/reconsiderations", json={"report_id": c_rej})
    assert r.status_code == 201, r.text
    assert r.json()["reconsideration"]["origin_state"] == "rejected"

    # 已通过的旧改报也能复议（12 点 100 -> 105 通过）。
    c_app = client.post(
        "/api/v1/corrections",
        json={"site_id": "PARK-01", "hour": H12, "kwh": 105.0},
    ).json()["report"]["report_id"]
    r = client.post(f"/api/v1/reviews/{c_app}/approve", json={"reviewed_by": "z"})
    assert r.status_code == 200
    r = client.post("/api/v1/reconsiderations", json={"report_id": c_app, "initiated_by": "chen"})
    assert r.status_code == 201, r.text
    assert r.json()["reconsideration"]["origin_state"] == "approved"

    # 仍在普通待复核的改报不能走复议（应先走普通复核）。
    c_pending = client.post(
        "/api/v1/corrections",
        json={"site_id": "PARK-01", "hour": "2026-11-18T13:00:00Z", "kwh": 95.0},
    ).json()["report"]["report_id"]
    r = client.post("/api/v1/reconsiderations", json={"report_id": c_pending})
    assert r.status_code == 409
    assert r.json()["error"]["details"]["review_state"] == "pending"

    # 初报不是改报 -> 409。
    r = client.post(
        "/api/v1/reconsiderations", json={"report_id": P1_H10_SEED}
    )
    assert r.status_code == 409
    assert r.json()["error"]["details"]["report_kind"] == "initial"

    # 不存在的原报告号 -> 404。
    r = client.post("/api/v1/reconsiderations", json={"report_id": "RPT-NOPE"})
    assert r.status_code == 404
    assert r.json()["error"]["code"] == "not_found"

    # 不存在的案件 -> 404；按报告号查复议历史对未知报告 -> 404。
    assert client.get("/api/v1/reconsiderations/RC-NOPE").status_code == 404
    assert client.get("/api/v1/reports/RPT-NOPE/reconsiderations").status_code == 404


def test_recon_reject_flips_wrongly_approved_old_correction_back(client):
    """反向翻案：旧改报原本通过（12 点 100->105，净 38），复议驳回后回到 100、净 43。"""
    _reset_park_with_supplement(client)
    rid = client.post(
        "/api/v1/corrections",
        json={"site_id": "PARK-01", "hour": H12, "kwh": 105.0},
    ).json()["report"]["report_id"]
    client.post(f"/api/v1/reviews/{rid}/approve", json={"reviewed_by": "zhou"})
    view = _main_metrics(client)
    assert view["metrics"]["rebound_kwh"] == 27.0
    assert view["metrics"]["net_reduction_kwh"] == 38.0
    assert _h10_detail(view) is not None  #  sanity: main computes

    rc = client.post(
        "/api/v1/reconsiderations",
        json={"report_id": rid, "initiated_by": "chen", "reason": "发现 12 点更正依据造假"},
    ).json()
    case_id = rc["case_id"]
    # 快捷驳回入口同样强制带本轮编号；用别名 round_number 也应被接受。
    r = client.post(
        f"/api/v1/reconsiderations/{case_id}/reject",
        json={"round_number": 1, "decided_by": "chen", "note": "复议驳回：撤销该改报"},
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["decision"]["decision"] == "reject"
    assert body["report"]["review_state"] == "rejected"
    assert body["report"]["recon_state"] == "rejected"
    # 12 点退出合格集合 -> 规则选回种子初报 100。
    assert body["reading"]["kwh"] == 100.0
    assert body["reading"]["effective_report_id"] == P1_H12_SEED

    view = _main_metrics(client)
    assert view["metrics"]["rebound_kwh"] == 22.0
    assert view["metrics"]["net_reduction_kwh"] == 43.0
    h12 = next(d for d in view["hourly_detail"] if d["hour"] == H12)
    assert h12["actual_kwh"] == 100.0
    assert h12["effective_report_id"] == P1_H12_SEED

    detail = client.get(f"/api/v1/reconsiderations/{case_id}").json()
    assert detail["status"] == "decided"
    assert detail["final_decision"] == "reject"
    assert len(detail["decisions"]) == 1


def test_selection_rule_picks_latest_eligible_in_submission_order(conn):
    """服务层精确验证取数规则在完整状态链上的选择结果。"""
    service.create_site(conn, "SEL", "取数规则场地")
    h = "2026-11-18T10:00:00Z"

    r0 = service.submit_reading(
        conn, site_id="SEL", hour=h, kwh=70.0, report_type="initial"
    )
    rid0 = r0["report"]["report_id"]

    c1 = service.submit_correction(conn, site_id="SEL", hour=h, kwh=60.0)
    rid1 = c1["report"]["report_id"]
    assert service.list_readings(conn, "SEL", h, h)[0]["effective_report_id"] == rid1

    # 退回 c1 -> 排除，回到初报 70（退回也按规则取数）。
    service.review_report(conn, rid1, approve=False, reviewed_by="rev")
    assert service.list_readings(conn, "SEL", h, h)[0]["kwh"] == 70.0

    # c2=65 通过 -> 最新合格。
    c2 = service.submit_correction(conn, site_id="SEL", hour=h, kwh=65.0)
    rid2 = c2["report"]["report_id"]
    service.review_report(conn, rid2, approve=True, reviewed_by="rev")
    assert service.list_readings(conn, "SEL", h, h)[0]["effective_report_id"] == rid2

    # c3=55 待复核 -> 比 c2 更新，成为生效值。
    c3 = service.submit_correction(conn, site_id="SEL", hour=h, kwh=55.0)
    rid3 = c3["report"]["report_id"]
    assert service.list_readings(conn, "SEL", h, h)[0]["kwh"] == 55.0

    # 退回 c3 -> 规则在剩余合格笔中选最近的 c2(approved)=65。
    service.review_report(conn, rid3, approve=False, reviewed_by="rev")
    assert service.list_readings(conn, "SEL", h, h)[0]["effective_report_id"] == rid2

    # 复议翻案 c1（rejected->approved）：c1 虽复活，但报送顺序早于 c2，c2 仍最新。
    rc1 = service.initiate_reconsideration(
        conn, report_id=rid1, initiated_by="chen", reason="c1 翻案"
    )
    d1 = service.submit_recon_decision(
        conn, rc1["case_id"], round_no=1, decision="approve", decided_by="chen"
    )
    assert d1["report"]["review_state"] == "approved"
    assert d1["reading"]["effective_report_id"] == rid2
    assert d1["reading"]["kwh"] == 65.0

    # 再复议驳回 c2（approved->rejected）：c2 退出 -> c1=60 成为最新合格笔。
    rc2 = service.initiate_reconsideration(
        conn, report_id=rid2, initiated_by="chen", reason="c2 也有问题"
    )
    d2 = service.submit_recon_decision(
        conn, rc2["case_id"], round_no=1, decision="reject", decided_by="chen"
    )
    assert d2["report"]["review_state"] == "rejected"
    assert d2["reading"]["effective_report_id"] == rid1
    assert d2["reading"]["kwh"] == 60.0

    ordered = service.list_reports_for_hour_ordered(conn, "SEL", h)
    assert [r["report_id"] for r in ordered] == [rid0, rid1, rid2, rid3]


def test_recon_decision_failure_rolls_back_and_service_keeps_old_state(conn, monkeypatch):
    """事务原子性：决定提交过程中失败 -> 回滚；案件未结、状态/读数保持原样；之后可成功。"""
    demo.load_demo(conn)
    service.submit_reading(
        conn, site_id="PARK-01", hour=H11, kwh=85.0, report_type="supplement"
    )
    c = service.submit_correction(
        conn, site_id="PARK-01", hour=H10, kwh=60.0, submitted_by="li"
    )
    old_rid = c["report"]["report_id"]
    service.review_report(conn, old_rid, approve=False, reviewed_by="zhou", note="退回")
    assert service.list_readings(conn, "PARK-01", H10, H10)[0]["kwh"] == 70.0

    rc = service.initiate_reconsideration(
        conn, report_id=old_rid, initiated_by="chen", reason="翻案"
    )
    case_id = rc["case_id"]

    def _boom(*_args, **_kwargs):
        raise RuntimeError("injected recompute failure")

    monkeypatch.setattr(service, "recompute_effective_reading", _boom)
    with pytest.raises(RuntimeError):
        service.submit_recon_decision(
            conn, case_id, round_no=1, decision="approve", decided_by="chen"
        )
    monkeypatch.undo()

    case = service.get_reconsideration_case(conn, case_id)
    assert case["status"] == "open"
    assert case["decisions"] == []
    assert case["rounds"][0]["status"] == "open"
    rep = conn.execute(
        "SELECT review_state, recon_state FROM reading_reports WHERE report_id=?",
        (old_rid,),
    ).fetchone()
    assert rep["review_state"] == "rejected"
    assert rep["recon_state"] == "none"
    reading = service.list_readings(conn, "PARK-01", H10, H10)[0]
    assert reading["kwh"] == 70.0
    assert reading["effective_report_id"] == P1_H10_SEED

    # 故障排除后同一轮编号仍可正常结案，且数据正确翻案。
    ok = service.submit_recon_decision(
        conn, case_id, round_no=1, decision="approve", decided_by="chen"
    )
    assert ok["reconsideration"]["status"] == "decided"
    assert ok["report"]["review_state"] == "approved"
    assert ok["reading"]["effective_report_id"] == old_rid
    assert ok["reading"]["kwh"] == 60.0


def test_recon_round_fencing_at_service_level(conn):
    """服务层直接验证：开第二轮后用第一轮编号决定抛 ConflictError 且无写入。"""
    service.create_site(conn, "RCF", "轮次场地")
    service.submit_reading(
        conn, site_id="RCF", hour=H10, kwh=70.0, report_type="initial"
    )
    c = service.submit_correction(conn, site_id="RCF", hour=H10, kwh=60.0)
    rid = c["report"]["report_id"]
    service.review_report(conn, rid, approve=False, reviewed_by="z")

    rc = service.initiate_reconsideration(conn, report_id=rid)
    case_id = rc["case_id"]
    r2 = service.open_recon_round(conn, case_id, opened_by="chen", reason="第二轮")
    assert r2["round_no"] == 2

    with pytest.raises(service.ConflictError) as exc:
        service.submit_recon_decision(
            conn, case_id, round_no=1, decision="approve"
        )
    assert exc.value.details["reason"] == "stale_round"
    case = service.get_reconsideration_case(conn, case_id)
    assert case["status"] == "open"
    assert case["decisions"] == []

    ok = service.submit_recon_decision(
        conn, case_id, round_no=2, decision="reject", decided_by="chen"
    )
    assert ok["reconsideration"]["status"] == "decided"
    assert ok["decision"]["decision"] == "reject"


def test_recon_path_nested_init_and_decide_alias(client):
    """路径式发起 POST /reports/{rid}/reconsiderations 与 /decide 别名可用。"""
    _reset_park_with_supplement(client)
    rid = client.post(
        "/api/v1/corrections",
        json={"site_id": "PARK-01", "hour": H10, "kwh": 60.0},
    ).json()["report"]["report_id"]
    client.post(f"/api/v1/reviews/{rid}/reject", json={"reviewed_by": "z"})

    # 路径中带原报告号发起（body 只需发起人/理由）。
    r = client.post(
        f"/api/v1/reports/{rid}/reconsiderations",
        json={"initiated_by": "chen", "reason": "路径式发起"},
    )
    assert r.status_code == 201, r.text
    case_id = r.json()["case_id"]
    assert r.json()["reconsideration"]["origin_report_id"] == rid

    # /decide 别名 + round 别名 + outcome 别名 + approved 取值。
    r = client.post(
        f"/api/v1/reconsiderations/{case_id}/decide",
        json={"round": 1, "outcome": "approved", "decided_by": "chen"},
    )
    assert r.status_code == 200, r.text
    assert r.json()["decision"]["decision"] == "approve"
    assert r.json()["report"]["review_state"] == "approved"

    # 路径式历史查询仍可读到该案。
    r = client.get(f"/api/v1/reports/{rid}/reconsiderations")
    assert r.status_code == 200
    assert len(r.json()["reconsiderations"]) == 1
