"""计划受理协调（按计划受理、关联监察派单）端到端契约测试。

覆盖任务叙述中的全部关键规则：
- 重开 P 可区分「收到材料 / 拟定承办 / 已授予开工」三件事；
- 证据齐全且原许可未生效时值班员可接着落实承办；
- 已实际开工后只有当前承办能交接，新来资质不能直接换人；
- 计划撤回记录原因；旧协调结论撤回后补送、同一提交重试幂等；
- 核对撤回原因、谁曾获准开工、监察员剩余工作；
- 全程每个计划至多一个有效开工资格；其它计划照常办理；重启后状态可恢复。
"""
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient


def material(station_id="ST-A", station="城东维保一站", covers=None, slots=None):
    return {
        "station_id": station_id,
        "station": station,
        "qualifications": [
            {
                "name": "特种设备安装改造维修许可证",
                "cert_no": f"TS-{station_id}-001",
                "covers": covers if covers is not None else ["P"],
                "valid_until": "2027-12-31",
            }
        ],
        "duty_slots": slots if slots is not None else ["2026-12-08 08:00-12:00",
                                                        "2026-12-09 13:00-18:00"],
    }


class PlanCoordinationScenarioTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.class_tmp = tempfile.mkdtemp(prefix="pc-test-")
        os.environ["WORKBENCH_DB"] = str(Path(cls.class_tmp) / "workbench.sqlite3")
        os.environ["DISPATCH_DB"] = str(Path(cls.class_tmp) / "dispatch.sqlite3")
        os.environ["COORDINATION_DB"] = str(Path(cls.class_tmp) / "coordination.sqlite3")
        from app.main import app
        cls.app = app
        cls.client = TestClient(app)

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="pc-case-")
        self.addCleanup(self.tmp.cleanup)
        self.env = patch.dict(os.environ, {
            "COORDINATION_DB": str(Path(self.tmp.name) / "coord.sqlite3"),
            "DISPATCH_DB": str(Path(self.tmp.name) / "dispatch.sqlite3"),
        })
        self.env.start()
        self.addCleanup(self.env.stop)
        self.c = self.client

    # -- 1. 受理即建协调工单并关联监察派单 ---------------------------------

    def test_01_open_links_supervision_dispatch(self):
        resp = self.c.post("/api/plan-coordination/open", json={
            "plan_ref": "P", "elevator_code": "TJ-20230001",
            "plan_type": "半月保", "duty_officer": "值班员周敏",
        })
        self.assertEqual(resp.status_code, 200, resp.text)
        data = resp.json()
        self.assertTrue(data["ok"])
        self.assertTrue(data["created"])
        order = data["order"]
        self.assertEqual(order["plan_ref"], "P")
        self.assertEqual(order["status"], "待领取")
        self.assertTrue(order["supervision_task_id"].startswith("SUPCOORD-"))

        tasks = self.c.get("/api/business/tasks", params={"task_type": "监察任务"}).json()
        linked = [t for t in tasks if t["task_ref"] == "P"]
        self.assertEqual(len(linked), 1)
        self.assertEqual(linked[0]["task_id"], order["supervision_task_id"])

        # 重复受理返回同一协调，不重复建单。
        again = self.c.post("/api/plan-coordination/open", json={"plan_ref": "P"})
        self.assertEqual(again.status_code, 200)
        self.assertFalse(again.json()["created"])
        tasks_p = [t for t in self.c.get("/api/business/tasks",
                                          params={"task_type": "监察任务"}).json()
                   if t["task_ref"] == "P"]
        self.assertEqual(len(tasks_p), 1)

    # -- 2. 材料登记、证据核验与幂等重试 ------------------------------------

    def test_02_materials_evidence_and_idempotent_retry(self):
        r = self.c.post("/api/plan-coordination/P/materials", json=material())
        self.assertEqual(r.status_code, 200, r.text)
        body = r.json()
        self.assertTrue(body["evidence"]["complete"], body["evidence"])
        self.assertTrue(body["evidence"]["coverage_matched"])
        self.assertEqual(body["counts"]["materials"], 1)
        key = body["submission"]["submission_key"]

        # 同一提交原样重试（不带编号，确定性幂等键）。
        r2 = self.c.post("/api/plan-coordination/P/materials", json=material())
        self.assertEqual(r2.status_code, 200, r2.text)
        self.assertTrue(r2.json()["duplicate"])
        self.assertEqual(r2.json()["counts"]["materials"], 1)

        # 显式同一 submission_id 同内容也幂等。
        payload = material()
        payload["submission_id"] = "SUB-P-A-1"
        self.c.post("/api/plan-coordination/P/materials", json=payload)
        r3 = self.c.post("/api/plan-coordination/P/materials", json=payload)
        self.assertTrue(r3.json()["duplicate"])
        self.assertEqual(r3.json()["submission"]["submission_key"], "SUB-P-A-1")

        # 同一编号不同内容 -> 409 编号冲突。
        conflict = dict(payload)
        conflict["station"] = "另一个站点"
        rc = self.c.post("/api/plan-coordination/P/materials", json=conflict)
        self.assertEqual(rc.status_code, 409)

        # 显式重试端点重新核验。
        rr = self.c.post(f"/api/plan-coordination/P/submissions/{key}/retry")
        self.assertEqual(rr.status_code, 200, rr.text)
        self.assertTrue(rr.json()["evidence"]["complete"])

        # 资质不覆盖 P 且无时段 -> 证据不齐全。
        bad = material(station_id="ST-X", station="资质不符站",
                       covers=["OTHER-PLAN"], slots=[])
        rb = self.c.post("/api/plan-coordination/P-BAD/materials", json=bad)
        self.assertEqual(rb.status_code, 200)
        self.assertFalse(rb.json()["evidence"]["complete"])
        self.assertTrue(any("覆盖" in m for m in rb.json()["evidence"]["missing"]))
        self.assertIn("可值班时段", rb.json()["evidence"]["missing"])

    # -- 3. 重开 P 区分三件事 ----------------------------------------------

    def test_03_reopen_distinguishes_three_milestones(self):
        self.c.post("/api/plan-coordination/open", json={"plan_ref": "P3"})
        detail = self.c.get("/api/plan-coordination/P3").json()
        m = detail["milestones"]
        self.assertFalse(m["materials_received"])
        self.assertFalse(m["contractor_proposed"])
        self.assertFalse(m["work_start_granted"])

        self.c.post("/api/plan-coordination/P3/materials", json=material())
        detail = self.c.get("/api/plan-coordination/P3").json()
        self.assertTrue(detail["milestones"]["materials_received"])
        self.assertFalse(detail["milestones"]["contractor_proposed"])
        self.assertFalse(detail["milestones"]["work_start_granted"])
        self.assertEqual(detail["phase"], "材料已收")

        r = self.c.post("/api/plan-coordination/P3/proposals",
                        json={"station_id": "ST-A", "duty_officer": "值班员周敏"})
        self.assertEqual(r.status_code, 200, r.text)
        detail = self.c.get("/api/plan-coordination/P3").json()
        self.assertTrue(detail["milestones"]["contractor_proposed"])
        self.assertFalse(detail["milestones"]["work_start_granted"])
        self.assertEqual(detail["phase"], "承办拟定")
        self.assertEqual(len(detail["proposals"]), 1)

        r = self.c.post("/api/plan-coordination/P3/permits",
                        json={"station_id": "ST-B", "station": "监察指定乙站",
                              "granted_by": "监察员陈刚"})
        self.assertEqual(r.status_code, 200, r.text)
        detail = self.c.get("/api/plan-coordination/P3").json()
        self.assertTrue(detail["milestones"]["work_start_granted"])
        self.assertFalse(detail["milestones"]["work_started"])
        self.assertEqual(detail["phase"], "开工已授予")
        self.assertEqual(len(detail["grant_history"]), 1)
        # 事件流把三件事分别留痕。
        kinds = [e["kind"] for e in detail["events"]]
        self.assertIn("material_received", kinds)
        self.assertIn("propose", kinds)
        self.assertIn("permit_grant", kinds)

    # -- 4. 证据齐全且原许可未生效：值班员接着落实承办 -----------------------

    def test_04_duty_officer_can_finalize_when_permit_not_effective(self):
        self.c.post("/api/plan-coordination/open", json={"plan_ref": "PA"})
        self.c.post("/api/plan-coordination/PA/materials", json=material(
            covers=["PA", "TJ-20230001"]))
        self.c.post("/api/plan-coordination/PA/order/claim",
                    json={"inspector": "监察员陈刚"})
        # 旧许可已失效（模拟此前协调结论对应的许可被撤销/未生效）。
        g = self.c.post("/api/plan-coordination/PA/permits",
                        json={"station_id": "ST-OLD", "station": "旧承办站",
                              "granted_by": "监察员陈刚"})
        self.assertEqual(g.status_code, 200)
        pid = g.json()["permit"]["permit_id"]
        # 监察员撤销旧许可 -> 原许可不再生效。
        import time as _time
        from app.plan_coordination import store as coord_store
        with coord_store.db() as conn:
            conn.execute(
                "UPDATE coord_permits SET state='已撤销', effective=0, ended_at=?, "
                "end_reason='旧资质过期，许可未生效即撤销' WHERE permit_id=?",
                (_time.time(), pid))

        r = self.c.post("/api/plan-coordination/PA/assign",
                        json={"station_id": "ST-A", "duty_officer": "值班员周敏"})
        self.assertEqual(r.status_code, 200, r.text)
        body = r.json()
        self.assertTrue(body["milestones"]["contractor_finalized"])
        self.assertEqual(body["contractor"]["station_id"], "ST-A")
        self.assertEqual(body["contractor"]["source"], "值班落实")
        self.assertEqual(body["counts"]["valid_permits"], 0)

        # 分步路径：拟定 -> 按 proposal_id 落实。
        self.c.post("/api/plan-coordination/open", json={"plan_ref": "PB"})
        self.c.post("/api/plan-coordination/PB/materials", json=material())
        p = self.c.post("/api/plan-coordination/PB/proposals",
                        json={"station_id": "ST-A", "duty_officer": "值班员吴迪"})
        pid2 = p.json()["proposal"]["proposal_id"]
        c = self.c.post(f"/api/plan-coordination/PB/proposals/{pid2}/confirm",
                        json={"duty_officer": "值班员吴迪"})
        self.assertEqual(c.status_code, 200, c.text)
        self.assertEqual(c.json()["contractor"]["station"], "城东维保一站")

        # 证据不齐不能落实。
        self.c.post("/api/plan-coordination/PC/materials",
                    json=material(station_id="ST-Z", station="缺证据站",
                                 covers=["NO"], slots=[]))
        bad = self.c.post("/api/plan-coordination/PC/assign",
                           json={"station_id": "ST-Z", "duty_officer": "值班员"})
        self.assertEqual(bad.status_code, 422)
        self.assertIn("证据", bad.json()["detail"])

    # -- 5. 已实际开工：直接换人被拒，只能交接 ------------------------------

    def test_05_started_work_blocks_direct_replacement(self):
        self.c.post("/api/plan-coordination/open", json={"plan_ref": "P2"})
        # 新来的现场站点递交了覆盖 P2 的资质与时段。
        self.c.post("/api/plan-coordination/P2/materials", json=material(
            station_id="ST-NEW", station="新递交站点", covers=["P2"]))
        self.c.post("/api/plan-coordination/P2/order/claim",
                    json={"inspector": "监察员陈刚"})
        # 监察员已给另一站发出实际开工许可并确认开工（调度台重启前已发生）。
        g = self.c.post("/api/plan-coordination/P2/permits", json={
            "station_id": "ST-B", "station": "另一站乙维保",
            "granted_by": "监察员陈刚", "start": True})
        self.assertEqual(g.status_code, 200, g.text)

        detail = self.c.get("/api/plan-coordination/P2").json()
        self.assertTrue(detail["milestones"]["work_started"])
        self.assertEqual(detail["current_valid_permit"]["station_id"], "ST-B")
        self.assertEqual(detail["counts"]["valid_permits"], 1)

        # 新资质直接拟定/落实承办 -> 409，提示走交接。
        for path in ("/proposals", "/assign", "/contractor"):
            r = self.c.post(f"/api/plan-coordination/P2{path}",
                             json={"station_id": "ST-NEW", "duty_officer": "值班员周敏"})
            self.assertEqual(r.status_code, 409, path)
            self.assertIn("交接", r.json()["detail"])

        # 监察员也不能越过交接直接把有效资格改授新站。
        r = self.c.post("/api/plan-coordination/P2/permits", json={
            "station_id": "ST-NEW", "station": "新递交站点",
            "granted_by": "监察员陈刚"})
        self.assertEqual(r.status_code, 409)
        self.assertIn("交接", r.json()["detail"])

        # 非当前承办发起交接 -> 403。
        wrong = self.c.post("/api/plan-coordination/P2/handover", json={
            "from_station_id": "ST-NEW", "to_station_id": "ST-NEW",
            "reason": "试图自己接自己"})
        self.assertEqual(wrong.status_code, 403)

    # -- 6. 当前承办交接成功，全程只有一个有效资格 ---------------------------

    def test_06_handover_transfers_unique_qualification(self):
        self.c.post("/api/plan-coordination/open", json={"plan_ref": "P6"})
        self.c.post("/api/plan-coordination/P6/materials", json=material(
            station_id="ST-A", station="甲承接站", covers=["P6"]))
        self.c.post("/api/plan-coordination/P6/order/claim",
                    json={"inspector": "监察员陈刚"})
        self.c.post("/api/plan-coordination/P6/permits", json={
            "station_id": "ST-B", "station": "乙当前承办",
            "granted_by": "监察员陈刚", "start": True})

        # 交接缺少原因/接收方 -> 422。
        self.assertEqual(self.c.post("/api/plan-coordination/P6/handover",
                                     json={"to_station_id": "ST-A"}).status_code, 422)
        self.assertEqual(self.c.post("/api/plan-coordination/P6/handover",
                                     json={"reason": "资质接续"}).status_code, 422)

        # 当前承办 B 向证据齐全的 A 交接。
        r = self.c.post("/api/plan-coordination/P6/handover", json={
            "handover_id": "HO-P6-1",
            "from_station_id": "ST-B", "from_station": "乙当前承办",
            "to_station_id": "ST-A", "to_station": "甲承接站",
            "reason": "乙站资质到期，由甲站按覆盖 P6 的资质接续",
            "operator": "乙站值班长",
        })
        self.assertEqual(r.status_code, 200, r.text)
        body = r.json()
        self.assertTrue(body["ok"])
        snap = body
        self.assertEqual(snap["contractor"]["station_id"], "ST-A")
        self.assertEqual(snap["contractor"]["source"], "当前承办交接")
        self.assertEqual(snap["counts"]["valid_permits"], 1)
        current = snap["current_valid_permit"]
        self.assertEqual(current["station_id"], "ST-A")
        self.assertEqual(current["state"], "已开工")
        states = {p["permit_id"]: p["state"] for p in snap["permits"]}
        self.assertIn("已交接", list(states.values()))

        # 交接幂等：同一 handover_id 重试不产生第二条交接/第二个资格。
        r2 = self.c.post("/api/plan-coordination/P6/handover", json={
            "handover_id": "HO-P6-1",
            "from_station_id": "ST-B", "to_station_id": "ST-A",
            "reason": "乙站资质到期，由甲站接续"})
        self.assertEqual(r2.status_code, 200)
        self.assertTrue(r2.json()["duplicate"])
        self.assertEqual(len(self.c.get("/api/plan-coordination/P6").json()["handovers"]), 1)
        self.assertEqual(
            self.c.get("/api/plan-coordination/P6").json()["counts"]["valid_permits"], 1)

        # 交接后又来一个新资质站 D，仍不能直接换人；A 可再次走交接给 D。
        self.c.post("/api/plan-coordination/P6/materials", json=material(
            station_id="ST-D", station="丁新资质站", covers=["P6"]))
        direct = self.c.post("/api/plan-coordination/P6/assign",
                             json={"station_id": "ST-D", "duty_officer": "值班员"})
        self.assertEqual(direct.status_code, 409)
        ho2 = self.c.post("/api/plan-coordination/P6/handover", json={
            "from_station_id": "ST-A", "to_station_id": "ST-D",
            "reason": "甲站时段冲突，交丁站"})
        self.assertEqual(ho2.status_code, 200, ho2.text)
        final = self.c.get("/api/plan-coordination/P6").json()
        self.assertEqual(final["contractor"]["station_id"], "ST-D")
        self.assertEqual(final["counts"]["valid_permits"], 1)
        self.assertTrue(final["invariant"]["one_valid_work_start_qualification"])

    # -- 7. 计划撤回记录原因，未生效许可失效 --------------------------------

    def test_07_withdraw_records_reason_and_invalidates_permit(self):
        self.c.post("/api/plan-coordination/open", json={"plan_ref": "P7"})
        self.c.post("/api/plan-coordination/P7/materials", json=material(covers=["P7"]))
        self.c.post("/api/plan-coordination/P7/permits", json={
            "station_id": "ST-B", "station": "乙站", "granted_by": "监察员陈刚"})

        no_reason = self.c.post("/api/plan-coordination/P7/withdraw", json={})
        self.assertEqual(no_reason.status_code, 400)

        r = self.c.post("/api/plan-coordination/P7/withdraw", json={
            "reason": "计划日期变更且原承办资质过期，撤回重排", "operator": "值班员周敏"})
        self.assertEqual(r.status_code, 200, r.text)
        w = r.json()["withdrawal"]
        self.assertTrue(w["withdrawn"])
        self.assertEqual(w["reason"], "计划日期变更且原承办资质过期，撤回重排")
        self.assertEqual(w["operator"], "值班员周敏")
        detail = self.c.get("/api/plan-coordination/P7").json()
        self.assertEqual(detail["phase"], "已撤回")
        self.assertFalse(detail["milestones"]["work_started"])
        # 仅授予未开工的许可随撤回失效，有效资格数归零，历史保留。
        self.assertEqual(detail["counts"]["valid_permits"], 0)
        self.assertEqual(detail["grant_history"][0]["state"], "随撤回失效")
        # 重复撤回幂等。
        again = self.c.post("/api/plan-coordination/P7/withdraw",
                            json={"reason": "另一个原因"})
        self.assertTrue(again.json()["duplicate"])
        self.assertEqual(
            self.c.get("/api/plan-coordination/P7").json()["withdrawal"]["reason"],
            "计划日期变更且原承办资质过期，撤回重排")

    # -- 8. 旧协调结论撤回后补送，同一提交重试幂等 ---------------------------

    def test_08_late_conclusion_supplement_and_retry(self):
        self.c.post("/api/plan-coordination/open", json={"plan_ref": "P8"})
        self.c.post("/api/plan-coordination/P8/materials", json=material(covers=["P8"]))
        self.c.post("/api/plan-coordination/P8/order/claim",
                    json={"inspector": "监察员陈刚", "inspector_id": "INS-1"})
        self.c.post("/api/plan-coordination/P8/permits", json={
            "station_id": "ST-B", "station": "乙站", "granted_by": "监察员陈刚",
            "start": True})
        w = self.c.post("/api/plan-coordination/P8/withdraw",
                         json={"reason": "监察复核发现协调依据不足，撤回", "operator": "调度台"})
        self.assertEqual(w.status_code, 200)
        withdrawn_at = w.json()["withdrawal"]["withdrawn_at"]

        old_conclusion = {
            "conclusion_id": "CONC-P8-OLD-1",
            "author": "监察员陈刚",
            "conclusion": "原协调结论：同意乙站承接 P8 并已发出开工许可",
            "concluded_at": "2026-12-05 10:00:00",  # 形成于撤回之前
            "delivered_at": "2026-12-07 21:00:00",  # 撤回之后才补送
        }
        r = self.c.post("/api/plan-coordination/P8/conclusions", json=old_conclusion)
        self.assertEqual(r.status_code, 200, r.text)
        body = r.json()
        self.assertFalse(body["duplicate"])
        self.assertTrue(body["late_supplement"])
        self.assertGreaterEqual(body["conclusion"]["delivered_at"], withdrawn_at - 1)

        # 用同一提交重试：原样重发 -> 幂等，不新增结论。
        r2 = self.c.post("/api/plan-coordination/P8/conclusions", json=old_conclusion)
        self.assertEqual(r2.status_code, 200, r2.text)
        self.assertTrue(r2.json()["duplicate"])
        detail = self.c.get("/api/plan-coordination/P8").json()
        self.assertEqual(len(detail["conclusions"]), 1)

        # 同编号不同内容 -> 409。
        changed = dict(old_conclusion, conclusion="被篡改的结论")
        self.assertEqual(self.c.post("/api/plan-coordination/P8/conclusions",
                                     json=changed).status_code, 409)

    # -- 9. 核对视图：撤回原因 / 谁曾获准开工 / 监察员剩余工作 ---------------

    def test_09_reconciliation_checks_all_three_questions(self):
        self.c.post("/api/plan-coordination/open", json={"plan_ref": "P9"})
        self.c.post("/api/plan-coordination/P9/materials",
                    json=material(station_id="ST-A", station="甲站", covers=["P9"]))
        self.c.post("/api/plan-coordination/P9/order/claim",
                    json={"inspector": "监察员陈刚", "inspector_id": "INS-1"})
        self.c.post("/api/plan-coordination/P9/permits", json={
            "station_id": "ST-B", "station": "乙站", "granted_by": "监察员陈刚", "start": True})
        self.c.post("/api/plan-coordination/P9/handover", json={
            "from_station_id": "ST-B", "to_station_id": "ST-A",
            "reason": "乙站无法继续值守，交接甲站"})
        self.c.post("/api/plan-coordination/P9/withdraw", json={
            "reason": "计划整体撤销：电梯停用改造", "operator": "值班员周敏"})
        self.c.post("/api/plan-coordination/P9/conclusions", json={
            "conclusion_id": "CONC-P9-OLD", "author": "监察员陈刚",
            "conclusion": "旧协调结论：B 曾获准开工，后交接 A",
            "concluded_at": "2026-12-04 09:00", "delivered_at": "2026-12-07 20:30"})

        rec = self.c.get("/api/plan-coordination/P9/reconciliation").json()
        self.assertTrue(rec["ok"])
        # 撤回原因可核对。
        self.assertEqual(rec["withdraw_reason"], "计划整体撤销：电梯停用改造")
        self.assertTrue(rec["withdrawal"]["withdrawn"])
        # 谁曾获准开工：B（授予并开工）与 A（交接承接）都在历史中。
        granted_stations = {g["station_id"] for g in rec["ever_granted"]}
        self.assertIn("ST-B", granted_stations)
        self.assertIn("ST-A", granted_stations)
        self.assertEqual(len(rec["grant_history"]), 2)
        # 全程只有一个有效资格（撤回后归零，但任一时刻 ≤1）。
        self.assertTrue(rec["one_valid_work_start_qualification"])
        self.assertLessEqual(rec["valid_permit_count"], 1)
        # 监察员还有工作：工单已领取、结论待核对、交接需监督、撤回需办结。
        pending = " ".join(rec["inspector_pending"])
        self.assertTrue(rec["inspector_pending"])
        self.assertIn("协调", pending)
        self.assertIn("交接", pending)
        self.assertIn("撤回", pending)

        # 监察员办结工单后，剩余工作清空，并同步监察派单完成。
        done = self.c.post("/api/plan-coordination/P9/order/complete",
                           json={"inspector": "监察员陈刚", "conclusion": "核对无误，协调办结"})
        self.assertEqual(done.status_code, 200, done.text)
        rec2 = self.c.get("/api/plan-coordination/P9/reconciliation").json()
        self.assertEqual(rec2["inspector"]["order_status"], "已完成")
        self.assertEqual(rec2["inspector_pending"], [])
        task = rec2["inspector"]["order_id"]
        snap = self.c.get("/api/plan-coordination/P9").json()
        self.assertEqual(snap["supervision_dispatch"]["status"], "completed")

        # 监察员工作台聚合视图能看到该计划。
        work = self.c.get("/api/plan-coordination/inspector-work",
                          params={"inspector": "陈刚"}).json()
        refs = {item["plan_ref"] for item in work["items"]}
        self.assertIn("P9", refs)

    # -- 10. 其它已有有效承办的计划照常办理；通用计划动作/备注撤回原因 ----------

    def test_10_other_plans_and_generic_flow_unaffected(self):
        # Q 已具备有效承办，独立办理。
        self.c.post("/api/plan-coordination/open", json={"plan_ref": "Q"})
        self.c.post("/api/plan-coordination/Q/materials",
                    json=material(station_id="ST-C", station="丙有效承办站", covers=["Q"]))
        qa = self.c.post("/api/plan-coordination/Q/assign",
                         json={"station_id": "ST-C", "duty_officer": "值班员"})
        self.assertEqual(qa.status_code, 200)
        self.assertEqual(qa.json()["contractor"]["station_id"], "ST-C")

        # 通用维保计划模块照常登记与动作，remark 记录撤回原因。
        created = self.c.post("/api/plan", json={"values": {
            "电梯编号": "TJ-20260099", "维保类型": "月度保",
            "计划日期": "2026-03-01", "维保单位": "通用维保公司"}})
        self.assertEqual(created.status_code, 200, created.text)
        self.assertTrue(created.json()["ok"])
        plan_id = created.json()["entry"]["id"]
        act = self.c.post(f"/api/plan/{plan_id}/actions",
                          json={"action": "提交确认", "remark": "正常提交"})
        self.assertEqual(act.status_code, 200)
        self.assertEqual(act.json()["entry"]["status"], "待确认")
        wd = self.c.post(f"/api/plan/{plan_id}/actions",
                         json={"action": "撤回记录", "remark": "通用模块记录的撤回原因"})
        self.assertEqual(wd.status_code, 200)
        self.assertEqual(wd.json()["entry"]["status"], "已撤回")
        self.assertEqual(wd.json()["entry"]["撤回原因"], "通用模块记录的撤回原因")

        # Q 的协调状态不受通用计划操作影响。
        q = self.c.get("/api/plan-coordination/Q").json()
        self.assertEqual(q["contractor"]["station_id"], "ST-C")
        self.assertEqual(q["counts"]["valid_permits"], 0)
        listing = self.c.get("/api/plan-coordination").json()
        refs = {item["plan_ref"] for item in listing["items"]}
        self.assertIn("Q", refs)

        # 既有业务派发/领取/回执链路仍正常。
        d = self.c.post("/api/business/dispatch", json={
            "task_type": "维保计划", "task_ref": "Q-LEGACY",
            "message": "其它计划照常派发", "priority": 2})
        self.assertEqual(d.status_code, 200)
        cl = self.c.post("/api/business/claim", json={"worker": "回归测试员"})
        self.assertEqual(cl.status_code, 200)
        ack = self.c.post("/api/business/ack",
                          json={"token": cl.json()["token"], "result": "已完成"})
        self.assertEqual(ack.status_code, 200)

    # -- 11. 重启后持久化恢复 ------------------------------------------------

    def test_11_state_survives_restart(self):
        self.c.post("/api/plan-coordination/open", json={"plan_ref": "R"})
        self.c.post("/api/plan-coordination/R/materials",
                    json=material(station_id="ST-R", station="重启后仍在站", covers=["R"]))
        self.c.post("/api/plan-coordination/R/order/claim",
                    json={"inspector": "监察员陈刚"})

        # 以全新服务实例读取同一 SQLite 文件，等价于调度台重启后重开 P。
        from app.plan_coordination import PlanCoordinationService
        restarted = PlanCoordinationService()
        snap = restarted.get_snapshot("R")
        self.assertTrue(snap["milestones"]["materials_received"])
        self.assertEqual(snap["order"]["inspector"], "监察员陈刚")
        self.assertEqual(snap["materials"][0]["station"], "重启后仍在站")

    # -- 12. 多路径前缀与中文字段别名可用 ------------------------------------

    def test_12_alias_prefixes_and_chinese_fields(self):
        r = self.c.post("/api/coordination/AL/materials", json={
            "站点": "别名路径站点",
            "站点编号": "ST-AL",
            "资质": [{"资质名称": "维保资质", "证书编号": "C-AL", "覆盖": ["AL"]}],
            "可值班时段": ["2026-12-10 09:00-17:00"],
        })
        self.assertEqual(r.status_code, 200, r.text)
        self.assertTrue(r.json()["evidence"]["complete"], r.json().get("evidence"))

        g = self.c.get("/api/business/plan-coordination/AL")
        self.assertEqual(g.status_code, 200)
        self.assertEqual(g.json()["plan_ref"], "AL")

        cl = self.c.post("/api/plan-coordination/AL/claim",
                         json={"监察员": "监察员林", "监察员编号": "INS-L"})
        self.assertEqual(cl.status_code, 200, cl.text)
        self.assertEqual(cl.json()["order"]["inspector"], "监察员林")

        # 第四套前缀 /api/business/coordination 同样可用。
        self.assertEqual(
            self.c.get("/api/business/coordination/AL/reconciliation").status_code, 200)

    # -- 13. 监察员领取冲突与业务回执联动 ------------------------------------

    def test_13_claim_conflict_and_business_ack_link(self):
        self.c.post("/api/plan-coordination/open", json={"plan_ref": "S"})
        c1 = self.c.post("/api/plan-coordination/S/order/claim",
                         json={"inspector": "监察员陈刚", "inspector_id": "INS-1"})
        self.assertEqual(c1.status_code, 200)
        token = c1.json()["token"]

        # 同一监察员重复领取幂等且令牌不变语义。
        c1b = self.c.post("/api/plan-coordination/S/order/claim",
                           json={"inspector": "监察员陈刚", "inspector_id": "INS-1"})
        self.assertEqual(c1b.status_code, 200)
        self.assertTrue(c1b.json()["duplicate"])

        # 另一监察员不能领取同一工单。
        c2 = self.c.post("/api/plan-coordination/S/order/claim",
                         json={"inspector": "监察员李", "inspector_id": "INS-2"})
        self.assertEqual(c2.status_code, 409)
        self.assertIn("已由监察员", c2.json()["detail"])

        # 协调领取同步到监察派单租约，既有 /api/business/ack 可凭令牌回执。
        ack = self.c.post("/api/business/ack",
                           json={"token": token, "result": "协调工单已领取", "summary": "联动回执"})
        self.assertEqual(ack.status_code, 200, ack.text)
        snap = self.c.get("/api/plan-coordination/S").json()
        self.assertEqual(snap["supervision_dispatch"]["status"], "completed")


    # -- 14. 集合根 POST 受理；通用业务领取同步到协调工单 --------------------

    def test_14_root_post_open_and_business_claim_sync(self):
        r = self.c.post("/api/plan-coordination",
                        json={"plan_ref": "ROOT", "duty_officer": "值班员"})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertTrue(r.json()["created"])

        # 监察员经既有 /api/business/claim 领取关联监察派单（该库中唯一待领任务）。
        cl = self.c.post("/api/business/claim",
                         json={"worker": "监察员陈刚", "worker_id": "INS-1"})
        self.assertEqual(cl.status_code, 200, cl.text)

        # 重开 ROOT：协调工单视图应反映派单已被同一监察员领取。
        snap = self.c.get("/api/plan-coordination/ROOT").json()
        self.assertEqual(snap["order"]["status"], "已领取")
        self.assertEqual(snap["order"]["inspector"], "监察员陈刚")
        self.assertIn("出具并提交计划 ROOT 的协调结论", snap["inspector_pending"])

    # -- 15. 资质字段别名与开工状态提示兼容 ---------------------------------

    def test_15_field_aliases_and_start_hint(self):
        r = self.c.post("/api/plan-coordination/AL2/materials", json={
            "station_id": "ST-Q", "station_name": "别名站",
            "qualification": [{"name": "资质", "certificate_no": "C-Q",
                               "scope": ["AL2"]}],
            "available_slots": ["2026-12-10 09:00-12:00"],
        })
        self.assertEqual(r.status_code, 200, r.text)
        self.assertTrue(r.json()["evidence"]["complete"], r.json().get("evidence"))

        g = self.c.post("/api/plan-coordination/AL2/permits", json={
            "contractor_id": "ST-Q", "contractor": "别名站",
            "inspector_name": "监察员林", "state": "已开工"})
        self.assertEqual(g.status_code, 200, g.text)
        self.assertEqual(g.json()["permit"]["state"], "已开工")
        self.assertTrue(g.json()["milestones"]["work_started"])


if __name__ == "__main__":
    unittest.main()
