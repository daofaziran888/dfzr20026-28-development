"""按计划受理协调：站点材料 → 拟定承办 → 落实承办 → 监察派单/领取 → 开工许可 → 交接/撤回/补送重试。

领域规则（与调度台值班流程对应）：

1. 维保计划找不到有效承办单位时，值班员可按原计划发起协调受理，协调工单与监察派单
   （``tasks`` 表，task_type=监察任务）一一关联。
2. 重开某个计划（plan_ref，例如 ``P``）时，必须能区分三件事：
   ``materials_received``（收到站点材料）、``contractor_proposed``（拟定承办）、
   ``work_start_granted``（已授予开工）；另有 ``work_started``（已实际开工）。
3. 站点材料中的资质必须覆盖该计划且值班时段齐全（证据齐全）。证据齐全且原许可未生效时，
   值班员可以接着落实承办。
4. 一旦某站点的开工许可被确认实际开工，只有当前承办可以发起交接；新来的资质不能直接换人。
   交接完成后旧资格失效、新承办持有唯一有效开工资格。
5. 计划撤回必须记录撤回原因；撤回后补送的旧协调结论按结论编号幂等接收，同一提交重试
   不会产生重复结论/重复资格。
6. 每个计划全程至多一个有效开工资格（数据库部分唯一索引兜底）；其它计划的协调与办理互不影响。

存储：协调域数据放在 ``COORDINATION_DB``（默认 ``runtime/coordination.sqlite3``），
重启后状态可恢复；监察派单复用 ``DISPATCH_DB`` 的 ``tasks`` 表。
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import time
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any
from uuid import uuid4

from fastapi import APIRouter, Body, HTTPException
from fastapi.responses import JSONResponse

# ---------------------------------------------------------------------------
# 常量与小工具
# ---------------------------------------------------------------------------

PHASE_OPENED = "已受理"
PHASE_MATERIALS = "材料已收"
PHASE_PROPOSED = "承办拟定"
PHASE_CONFIRMED = "承办已落实"
PHASE_GRANTED = "开工已授予"
PHASE_STARTED = "已开工"
PHASE_HANDED_OVER = "已交接"
PHASE_WITHDRAWN = "已撤回"

PERMIT_GRANTED = "已授予"
PERMIT_STARTED = "已开工"
PERMIT_SUPERSEDED = "已替代"
PERMIT_REVOKED = "已撤销"
PERMIT_HANDED = "已交接"
PERMIT_WITHDRAWN = "随撤回失效"

ORDER_PENDING = "待领取"
ORDER_CLAIMED = "已领取"
ORDER_CONCLUDED = "已结论"
ORDER_DONE = "已完成"


class CoordinationError(Exception):
    """业务规则冲突；路由层转换为带中文消息的 HTTP 响应。"""

    def __init__(self, status_code: int, code: str, message: str, extra: dict[str, Any] | None = None):
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = message
        self.extra = extra or {}


def _now() -> float:
    return time.time()


def _iso(ts: float | None) -> str | None:
    if ts is None:
        return None
    return datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M:%S")


def _parse_time(value: Any) -> float | None:
    """把多种时间写法解析成 epoch；无法解析时返回 None（原值仍保留在记录里）。"""
    if value is None or value == "":
        return None
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return float(value)
    if isinstance(value, str):
        text = value.strip().replace("T", " ")
        if text.isdigit():
            return float(text)
        for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d"):
            try:
                return datetime.strptime(text, fmt).timestamp()
            except ValueError:
                continue
    return None


def _pick(data: dict[str, Any], *names: str, default: Any = None) -> Any:
    """按候选键名取字段，兼容 snake_case / camelCase / 中文契约。"""
    for name in names:
        if name in data and data[name] not in (None, ""):
            return data[name]
    return default


def _canonical_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _hash(value: Any) -> str:
    return hashlib.sha1(_canonical_json(value).encode("utf-8")).hexdigest()[:16]


def _slug(value: str, fallback: str = "P") -> str:
    text = re.sub(r"[^A-Za-z0-9_\-一-鿿]", "_", str(value or ""))
    return text[:48] or fallback


def _public_row(row: sqlite3.Row | None) -> dict[str, Any] | None:
    if row is None:
        return None
    data = dict(row)
    for key in ("plan_context", "payload", "evidence", "qualifications", "duty_slots", "pending_work"):
        if key in data and isinstance(data[key], str):
            try:
                data[key] = json.loads(data[key])
            except (ValueError, TypeError):
                pass
    for time_key in ("received_at", "claimed_at", "created_at", "confirmed_at", "granted_at",
                     "started_at", "ended_at", "withdrawn_at", "concluded_at", "delivered_at",
                     "completed_at", "retry_at"):
        if time_key in data and isinstance(data[time_key], (int, float)):
            data[time_key.replace("_at", "_readable")] = _iso(data[time_key])
    return data


# ---------------------------------------------------------------------------
# 证据核验：资质覆盖 P + 可值班时段齐全
# ---------------------------------------------------------------------------

def _normalize_qualifications(raw: Any, plan_ref: str, elevator_code: str) -> list[dict[str, Any]]:
    if not raw:
        return []
    if isinstance(raw, dict):
        raw = [raw]
    if isinstance(raw, str):
        raw = [{"name": raw}]
    result: list[dict[str, Any]] = []
    tokens = {str(plan_ref or "").casefold(), str(elevator_code or "").casefold()}
    for item in raw:
        if isinstance(item, str):
            item = {"name": item}
        if not isinstance(item, dict):
            continue
        name = _pick(item, "name", "资质名称", "证书名称", "qualification", "certificate", default="")
        cert_no = _pick(item, "cert_no", "certificate_no", "证书编号", "编号", default="")
        covers = _pick(item, "covers", "coverage", "cover", "覆盖范围", "覆盖计划", "覆盖",
                       "scope", "服务范围", default=[])
        if isinstance(covers, str):
            covers = [c.strip() for c in re.split(r"[,，、;；\s]+", covers) if c.strip()]
        covers = [str(c) for c in (covers or [])]
        valid_until = _pick(item, "valid_until", "expires_at", "有效期至", "有效期", "到期日期", default="")
        cover_hit = any(
            token and (token == str(c).casefold() or token in str(c).casefold()
                       or str(c).casefold() in token)
            for c in covers for token in tokens
        ) or (not covers and bool(name))
        result.append({
            "name": str(name),
            "cert_no": str(cert_no),
            "covers": covers,
            "valid_until": str(valid_until or ""),
            "coverage_matched": bool(cover_hit),
        })
    return result


def _normalize_slots(raw: Any) -> list[Any]:
    if not raw:
        return []
    if isinstance(raw, (str, dict)):
        raw = [raw]
    slots: list[Any] = []
    for item in raw:
        if isinstance(item, dict):
            label = _pick(item, "label", "time", "slot", "时段", "值班时段", "时间", default=None)
            if label:
                slots.append(label)
            else:
                start = _pick(item, "start", "start_time", "开始", default="")
                end = _pick(item, "end", "end_time", "结束", default="")
                date = _pick(item, "date", "日期", default="")
                slots.append(f"{date} {start}-{end}".strip())
        else:
            slots.append(str(item))
    return [s for s in slots if str(s).strip()]


def evaluate_evidence(submission: dict[str, Any], plan_ref: str,
                      plan_context: dict[str, Any] | None = None,
                      blacklist_names: set[str] | None = None) -> dict[str, Any]:
    """返回证据齐全性结论；``complete=True`` 才允许值班员落实承办。"""
    plan_context = plan_context or {}
    elevator_code = str(plan_context.get("elevator_code") or plan_context.get("电梯编号") or "")
    quals_raw = _pick(
        submission, "qualifications", "qualification", "qualification_list",
        "qualifications_list", "资质", "资质证明", "资质材料", default=[])
    quals = _normalize_qualifications(quals_raw, plan_ref, elevator_code)
    slots_raw = _pick(
        submission, "duty_slots", "slots", "available_slots", "duty_times",
        "可值班时段", "值班时段", "时段", default=[])
    slots = _normalize_slots(slots_raw)
    station = str(_pick(submission, "station", "station_name", "station_name_cn",
                        "站点", "站点名称", "承办单位", "contractor", "unit", default="") or "")
    missing: list[str] = []
    blockers: list[str] = []
    if not quals:
        missing.append("覆盖本计划的资质证明")
    elif not any(q["coverage_matched"] for q in quals):
        missing.append("资质覆盖计划 %s（或其电梯 %s）" % (plan_ref, elevator_code or "—"))
    if not slots:
        missing.append("可值班时段")
    if blacklist_names and station and station.casefold() in {n.casefold() for n in blacklist_names}:
        blockers.append("站点 %s 在生效黑名单中" % station)
    complete = not missing and not blockers
    return {
        "complete": complete,
        "missing": missing,
        "blockers": blockers,
        "qualifications": quals,
        "duty_slots": slots,
        "coverage_matched": any(q["coverage_matched"] for q in quals),
        "station": station,
    }


# ---------------------------------------------------------------------------
# 持久化存储
# ---------------------------------------------------------------------------

class PlanCoordinationStore:
    """协调域 SQLite 存储；每次操作一个 ``BEGIN IMMEDIATE`` 事务。"""

    TABLES = """
    CREATE TABLE IF NOT EXISTS coord_plans (
        plan_ref TEXT PRIMARY KEY,
        plan_id INTEGER,
        plan_context TEXT NOT NULL DEFAULT '{}',
        status TEXT NOT NULL DEFAULT '已受理',
        duty_officer TEXT,
        contractor_station_id TEXT,
        contractor_station TEXT,
        contractor_source TEXT,
        opened_at REAL NOT NULL,
        updated_at REAL NOT NULL,
        withdrawal_reason TEXT,
        withdrawn_at REAL,
        withdrawn_by TEXT
    );
    CREATE TABLE IF NOT EXISTS coord_submissions (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        submission_key TEXT UNIQUE NOT NULL,
        plan_ref TEXT NOT NULL,
        station_id TEXT,
        station TEXT,
        payload TEXT NOT NULL,
        payload_hash TEXT NOT NULL,
        evidence TEXT NOT NULL,
        received_at REAL NOT NULL
    );
    CREATE TABLE IF NOT EXISTS coord_orders (
        order_id TEXT PRIMARY KEY,
        plan_ref TEXT NOT NULL,
        supervision_task_id TEXT,
        title TEXT,
        content TEXT,
        inspector TEXT,
        inspector_id TEXT,
        status TEXT NOT NULL DEFAULT '待领取',
        claim_token TEXT,
        claimed_at REAL,
        completed_at REAL,
        conclusion TEXT,
        created_at REAL NOT NULL
    );
    CREATE TABLE IF NOT EXISTS coord_proposals (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        proposal_id TEXT UNIQUE NOT NULL,
        plan_ref TEXT NOT NULL,
        station_id TEXT,
        station TEXT,
        duty_officer TEXT,
        status TEXT NOT NULL DEFAULT '拟定',
        evidence TEXT NOT NULL,
        note TEXT,
        created_at REAL NOT NULL,
        confirmed_at REAL
    );
    CREATE TABLE IF NOT EXISTS coord_permits (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        permit_id TEXT UNIQUE NOT NULL,
        plan_ref TEXT NOT NULL,
        station_id TEXT,
        station TEXT,
        granted_by TEXT,
        order_id TEXT,
        state TEXT NOT NULL,
        effective INTEGER NOT NULL DEFAULT 1,
        granted_at REAL NOT NULL,
        started_at REAL,
        ended_at REAL,
        end_reason TEXT,
        note TEXT
    );
    CREATE UNIQUE INDEX IF NOT EXISTS idx_coord_permit_one_effective
        ON coord_permits(plan_ref) WHERE effective = 1;
    CREATE TABLE IF NOT EXISTS coord_handovers (
        handover_id TEXT PRIMARY KEY,
        plan_ref TEXT NOT NULL,
        from_station_id TEXT,
        from_station TEXT,
        to_station_id TEXT,
        to_station TEXT,
        reason TEXT,
        operator TEXT,
        old_permit_id TEXT,
        new_permit_id TEXT,
        created_at REAL NOT NULL
    );
    CREATE TABLE IF NOT EXISTS coord_conclusions (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        conclusion_id TEXT UNIQUE NOT NULL,
        plan_ref TEXT NOT NULL,
        order_id TEXT,
        author TEXT,
        conclusion TEXT,
        concluded_at REAL,
        delivered_at REAL NOT NULL,
        late_supplement INTEGER NOT NULL DEFAULT 0,
        payload_hash TEXT NOT NULL,
        payload TEXT NOT NULL,
        created_at REAL NOT NULL
    );
    CREATE TABLE IF NOT EXISTS coord_events (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        plan_ref TEXT NOT NULL,
        at REAL NOT NULL,
        kind TEXT NOT NULL,
        title TEXT NOT NULL,
        detail TEXT,
        actor TEXT
    );
    """

    @contextmanager
    def db(self):
        path = Path(os.environ.get("COORDINATION_DB", "runtime/coordination.sqlite3"))
        path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(path, timeout=10, isolation_level=None)
        conn.row_factory = sqlite3.Row
        try:
            conn.executescript(self.TABLES)
            conn.execute("BEGIN IMMEDIATE")
            yield conn
            conn.execute("COMMIT")
        except Exception:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise
        finally:
            conn.close()

    # -- 监察派单复用 DISPATCH_DB.tasks -------------------------------------

    @staticmethod
    def _dispatch_db_path() -> Path:
        return Path(os.environ.get("DISPATCH_DB", "runtime/dispatch.sqlite3"))

    def ensure_supervision_task(self, plan_ref: str, content: str) -> str:
        """在既有派发任务表中登记一条与计划关联的监察派单，返回 task_id（幂等）。"""
        path = self._dispatch_db_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        task_id = f"SUPCOORD-{_slug(plan_ref)}"
        conn = sqlite3.connect(path, timeout=10, isolation_level=None)
        try:
            conn.execute(
                """CREATE TABLE IF NOT EXISTS tasks (
                    id INTEGER PRIMARY KEY,
                    task_id TEXT UNIQUE NOT NULL,
                    task_type TEXT NOT NULL,
                    task_ref TEXT NOT NULL,
                    message TEXT NOT NULL,
                    priority INTEGER DEFAULT 1,
                    target_endpoint TEXT,
                    status TEXT DEFAULT 'pending',
                    worker TEXT,
                    token TEXT,
                    lease_until REAL,
                    result TEXT,
                    summary TEXT,
                    created_at REAL,
                    dispatched_at REAL,
                    completed_at REAL
                )"""
            )
            now = _now()
            conn.execute(
                "INSERT OR IGNORE INTO tasks(task_id,task_type,task_ref,message,priority,"
                "target_endpoint,status,created_at) VALUES (?,?,?,?,?,?,?,?)",
                (task_id, "监察任务", plan_ref, content, 2, "市监察局监管端", "pending", now),
            )
            conn.execute(
                "UPDATE tasks SET task_type='监察任务', task_ref=?, message=? WHERE task_id=?",
                (plan_ref, content, task_id),
            )
            row = conn.execute("SELECT task_id FROM tasks WHERE task_id=?", (task_id,)).fetchone()
            return row[0] if row else task_id
        finally:
            conn.close()

    def sync_dispatch_claim(self, task_id: str, worker: str, token: str, lease_until: float) -> None:
        conn = sqlite3.connect(self._dispatch_db_path(), timeout=10, isolation_level=None)
        try:
            conn.execute(
                "UPDATE tasks SET status='claimed', worker=?, token=?, lease_until=?, "
                "dispatched_at=? WHERE task_id=?",
                (worker, token, lease_until, _now(), task_id),
            )
        finally:
            conn.close()

    def sync_dispatch_complete(self, task_id: str, result: str, summary: str) -> None:
        conn = sqlite3.connect(self._dispatch_db_path(), timeout=10, isolation_level=None)
        try:
            conn.execute(
                "UPDATE tasks SET status='completed', result=?, summary=?, completed_at=? "
                "WHERE task_id=?",
                (result, summary, _now(), task_id),
            )
        finally:
            conn.close()

    def dispatch_task_state(self, task_id: str) -> dict[str, Any] | None:
        if not self._dispatch_db_path().exists():
            return None
        conn = sqlite3.connect(self._dispatch_db_path(), timeout=10)
        conn.row_factory = sqlite3.Row
        try:
            row = conn.execute("SELECT * FROM tasks WHERE task_id=?", (task_id,)).fetchone()
            return dict(row) if row else None
        except sqlite3.Error:
            return None
        finally:
            conn.close()


store = PlanCoordinationStore()


# ---------------------------------------------------------------------------
# 领域服务
# ---------------------------------------------------------------------------

class PlanCoordinationService:
    """协调办理的全部业务规则；方法均可脱离 HTTP 直接调用。"""

    # -- 基础读取 -----------------------------------------------------------

    def _get_plan(self, conn: sqlite3.Connection, plan_ref: str) -> sqlite3.Row | None:
        return conn.execute(
            "SELECT * FROM coord_plans WHERE plan_ref=?", (plan_ref,)
        ).fetchone()

    def _require_plan(self, conn: sqlite3.Connection, plan_ref: str) -> sqlite3.Row:
        row = self._get_plan(conn, plan_ref)
        if row is None:
            raise CoordinationError(
                404, "PLAN_NOT_FOUND",
                f"维保计划 {plan_ref} 尚未受理协调；请先登记站点材料或调用受理入口",
            )
        return row

    @staticmethod
    def _blacklist_names() -> set[str]:
        try:
            from app.store import store as workbench

            return {
                str(row.get("单位名称") or "")
                for row in workbench.rows("blacklist")
                if str(row.get("status") or "") == "生效"
            }
        except Exception:
            return set()

    def _add_event(self, conn: sqlite3.Connection, plan_ref: str, kind: str,
                   title: str, detail: str = "", actor: str = "") -> None:
        conn.execute(
            "INSERT INTO coord_events(plan_ref,at,kind,title,detail,actor) VALUES (?,?,?,?,?,?)",
            (plan_ref, _now(), kind, title, detail, actor),
        )

    #: 记录态阶段的单调次序（撤回为终态）。
    PHASE_RANK = {
        PHASE_OPENED: 0,
        PHASE_MATERIALS: 1,
        PHASE_PROPOSED: 2,
        PHASE_CONFIRMED: 3,
        PHASE_GRANTED: 4,
        PHASE_STARTED: 5,
        PHASE_HANDED_OVER: 6,
        PHASE_WITHDRAWN: 99,
    }

    def _advance_phase(self, conn: sqlite3.Connection, plan_ref: str, phase: str) -> None:
        """阶段只按业务次序向前推进，避免后续动作把看板阶段回退。"""
        row = conn.execute("SELECT status FROM coord_plans WHERE plan_ref=?", (plan_ref,)).fetchone()
        current = row["status"] if row else PHASE_OPENED
        if self.PHASE_RANK.get(phase, 0) >= self.PHASE_RANK.get(current, 0):
            conn.execute("UPDATE coord_plans SET status=?, updated_at=? WHERE plan_ref=?",
                         (phase, _now(), plan_ref))

    def _current_permit(self, conn: sqlite3.Connection, plan_ref: str) -> sqlite3.Row | None:
        return conn.execute(
            "SELECT * FROM coord_permits WHERE plan_ref=? AND effective=1 "
            "ORDER BY id DESC LIMIT 1",
            (plan_ref,),
        ).fetchone()

    def _find_submission(self, conn: sqlite3.Connection, plan_ref: str,
                         station_id: str = "", station: str = "") -> sqlite3.Row | None:
        rows = conn.execute(
            "SELECT * FROM coord_submissions WHERE plan_ref=? ORDER BY id DESC", (plan_ref,)
        ).fetchall()
        for row in rows:
            if station_id and str(row["station_id"] or "") == str(station_id):
                return row
            if station and str(row["station"] or "").casefold() == str(station).casefold():
                return row
        return rows[0] if rows else None

    # -- 受理（按计划发起协调并关联监察派单） -------------------------------

    def open_coordination(self, plan_ref: str, body: dict[str, Any]) -> dict[str, Any]:
        plan_ref = str(plan_ref or _pick(body, "plan_ref", "planRef", "计划编号", "计划") or "").strip()
        if not plan_ref:
            raise CoordinationError(400, "PLAN_REF_REQUIRED", "必须提供计划编号 plan_ref（如 P）")
        context = {
            "plan_id": _pick(body, "plan_id", "planId", "计划id"),
            "elevator_code": _pick(body, "elevator_code", "elevator", "电梯编号", "电梯"),
            "plan_type": _pick(body, "plan_type", "maintenance_type", "维保类型"),
            "plan_date": _pick(body, "plan_date", "计划日期"),
            "title": _pick(body, "title", "name", "计划名称"),
            "original_contractor": _pick(body, "original_contractor", "维保单位", "原维保单位"),
        }
        duty_officer = str(_pick(body, "duty_officer", "dutyOfficer", "值班员", "值班人",
                                  "调度员", "operator", default="") or "")
        content = str(_pick(body, "message", "content", "协调内容", default="")
                      or f"按维保计划 {plan_ref} 受理承办协调，请监察员领取协调工单并跟进开工许可")
        with store.db() as conn:
            existing = self._get_plan(conn, plan_ref)
            created = existing is None
            now = _now()
            plan_id = context.get("plan_id")
            if plan_id is None and str(plan_ref).isdigit():
                plan_id = int(plan_ref)
            if created:
                conn.execute(
                    "INSERT INTO coord_plans(plan_ref,plan_id,plan_context,status,duty_officer,"
                    "opened_at,updated_at) VALUES (?,?,?,?,?,?,?)",
                    (plan_ref, plan_id, _canonical_json(context), PHASE_OPENED, duty_officer, now, now),
                )
                order_id = f"COORD-{_slug(plan_ref)}"
                task_id = store.ensure_supervision_task(plan_ref, content)
                conn.execute(
                    "INSERT INTO coord_orders(order_id,plan_ref,supervision_task_id,title,content,"
                    "status,created_at) VALUES (?,?,?,?,?,?,?)",
                    (order_id, plan_ref, task_id,
                     f"计划 {plan_ref} 承办协调工单", content, ORDER_PENDING, now),
                )
                self._add_event(conn, plan_ref, "open", "按计划受理协调",
                                f"已创建协调工单 {order_id} 并关联监察派单 {task_id}", duty_officer)
            else:
                conn.execute(
                    "UPDATE coord_plans SET plan_context=?, duty_officer=COALESCE(NULLIF(?, ''), "
                    "duty_officer), updated_at=? WHERE plan_ref=?",
                    (_canonical_json(context), duty_officer, now, plan_ref),
                )
                order_row = conn.execute(
                    "SELECT order_id FROM coord_orders WHERE plan_ref=? ORDER BY created_at LIMIT 1",
                    (plan_ref,),
                ).fetchone()
                order_id = order_row["order_id"] if order_row else f"COORD-{_slug(plan_ref)}"
                if order_row is None:
                    task_id = store.ensure_supervision_task(plan_ref, content)
                    conn.execute(
                        "INSERT INTO coord_orders(order_id,plan_ref,supervision_task_id,title,"
                        "content,status,created_at) VALUES (?,?,?,?,?,?,?)",
                        (order_id, plan_ref, task_id, f"计划 {plan_ref} 承办协调工单",
                         content, ORDER_PENDING, now),
                    )
            snapshot = self.build_snapshot(conn, plan_ref)
            snapshot["ok"] = True
            snapshot["created"] = created
            snapshot["message"] = (
                f"计划 {plan_ref} 的协调已受理，并关联监察派单" if created
                else f"计划 {plan_ref} 的协调已存在，返回当前办理状态"
            )
            return snapshot

    # -- 站点材料 -----------------------------------------------------------

    def submit_materials(self, plan_ref: str, body: dict[str, Any]) -> dict[str, Any]:
        plan_ref = str(plan_ref or "").strip()
        if not plan_ref:
            raise CoordinationError(400, "PLAN_REF_REQUIRED", "必须提供计划编号 plan_ref")
        station = str(_pick(body, "station", "station_name", "站点", "站点名称", "承办单位",
                            "unit", default="") or "")
        station_id = str(_pick(body, "station_id", "stationId", "站点编号", "站点id",
                                "unit_id", default="") or "")
        if not station and not station_id:
            raise CoordinationError(422, "STATION_REQUIRED", "站点材料必须包含站点名称 station")
        submission_key = str(_pick(body, "submission_id", "submissionId", "idempotency_key",
                                   "request_id", "提交编号", "材料编号", default="") or "")
        payload = {k: v for k, v in body.items() if k not in ("submission_id", "submissionId")}
        if not submission_key:
            submission_key = "AUTO-" + _hash({"plan_ref": plan_ref, "station_id": station_id,
                                              "station": station, "payload": payload})
        payload_hash = _hash(payload)
        now = _now()
        with store.db() as conn:
            plan = self._get_plan(conn, plan_ref)
            if plan is None:
                # 站点先于调度台受理到达：材料到达即自动按计划开协调。
                context = {
                    "elevator_code": _pick(body, "elevator_code", "电梯编号"),
                    "plan_type": _pick(body, "plan_type", "维保类型"),
                    "plan_date": _pick(body, "plan_date", "计划日期"),
                }
                conn.execute(
                    "INSERT INTO coord_plans(plan_ref,plan_id,plan_context,status,opened_at,"
                    "updated_at) VALUES (?,?,?,?,?,?)",
                    (plan_ref, None, _canonical_json(context), PHASE_MATERIALS, now, now),
                )
                order_id = f"COORD-{_slug(plan_ref)}"
                task_id = store.ensure_supervision_task(
                    plan_ref, f"按维保计划 {plan_ref} 受理承办协调（站点材料已到达）")
                conn.execute(
                    "INSERT INTO coord_orders(order_id,plan_ref,supervision_task_id,title,content,"
                    "status,created_at) VALUES (?,?,?,?,?,?,?)",
                    (order_id, plan_ref, task_id, f"计划 {plan_ref} 承办协调工单",
                     "站点材料已到达，等待监察员领取", ORDER_PENDING, now),
                )
                self._add_event(conn, plan_ref, "open", "材料到达自动受理协调",
                                f"站点 {station or station_id} 递交材料", station)
                plan = self._require_plan(conn, plan_ref)
            else:
                context = json.loads(plan["plan_context"] or "{}")

            existing = conn.execute(
                "SELECT * FROM coord_submissions WHERE submission_key=?", (submission_key,)
            ).fetchone()
            if existing is not None:
                if existing["payload_hash"] != payload_hash:
                    raise CoordinationError(
                        409, "SUBMISSION_KEY_CONFLICT",
                        f"提交编号 {submission_key} 已用于另一份材料；同一提交须原样重试",
                    )
                self._add_event(conn, plan_ref, "material_retry", "同一提交重试",
                                f"材料提交 {submission_key} 幂等返回，未重复登记", station)
                snapshot = self.build_snapshot(conn, plan_ref)
                snapshot["ok"] = True
                snapshot["duplicate"] = True
                snapshot["message"] = "同一提交重试：返回首次登记的材料，未产生重复记录"
                snapshot["submission"] = _public_row(existing)
                return snapshot

            evidence = evaluate_evidence(payload, plan_ref, context, self._blacklist_names())
            cursor = conn.execute(
                "INSERT INTO coord_submissions(submission_key,plan_ref,station_id,station,payload,"
                "payload_hash,evidence,received_at) VALUES (?,?,?,?,?,?,?,?)",
                (submission_key, plan_ref, station_id, station, _canonical_json(payload),
                 payload_hash, _canonical_json(evidence), now),
            )
            submission_id = cursor.lastrowid
            self._add_event(
                conn, plan_ref, "material_received", "收到站点材料",
                f"站点 {station or station_id} 递交覆盖 {plan_ref} 的资质与值班时段；"
                + ("证据齐全" if evidence["complete"]
                   else "证据待补：" + "、".join(evidence["missing"] + evidence["blockers"])),
                station,
            )
            row = conn.execute("SELECT * FROM coord_submissions WHERE id=?", (submission_id,)).fetchone()
            self._advance_phase(conn, plan_ref, PHASE_MATERIALS)
            snapshot = self.build_snapshot(conn, plan_ref)
            snapshot["ok"] = True
            snapshot["duplicate"] = False
            snapshot["message"] = "已收到站点材料" + ("，证据齐全" if evidence["complete"] else "，证据尚不齐全")
            snapshot["submission"] = _public_row(row)
            snapshot["evidence"] = evidence
            return snapshot

    def retry_submission(self, plan_ref: str, submission_key: str) -> dict[str, Any]:
        """显式对同一提交做重试核对：重新核验证据并返回当前办理快照。"""
        with store.db() as conn:
            self._require_plan(conn, plan_ref)
            row = conn.execute(
                "SELECT * FROM coord_submissions WHERE plan_ref=? AND "
                "(submission_key=? OR CAST(id AS TEXT)=?)",
                (plan_ref, submission_key, str(submission_key)),
            ).fetchone()
            if row is None:
                raise CoordinationError(404, "SUBMISSION_NOT_FOUND",
                                        f"计划 {plan_ref} 下找不到提交 {submission_key}")
            payload = json.loads(row["payload"] or "{}")
            plan = self._get_plan(conn, plan_ref)
            context = json.loads(plan["plan_context"] or "{}") if plan else {}
            evidence = evaluate_evidence(payload, plan_ref, context, self._blacklist_names())
            conn.execute("UPDATE coord_submissions SET evidence=? WHERE id=?",
                        (_canonical_json(evidence), row["id"]))
            self._add_event(conn, plan_ref, "material_retry", "同一提交重试核对",
                            f"提交 {row['submission_key']} 重新核验："
                            + ("证据齐全" if evidence["complete"]
                               else "缺失：" + "、".join(evidence["missing"] + evidence["blockers"])))
            snapshot = self.build_snapshot(conn, plan_ref)
            snapshot["ok"] = True
            snapshot["message"] = "已按同一提交重试并重新核对证据"
            snapshot["submission"] = _public_row(row)
            snapshot["evidence"] = evidence
            return snapshot

    # -- 监察员领取协调工单 -------------------------------------------------

    def claim_order(self, plan_ref: str, body: dict[str, Any]) -> dict[str, Any]:
        inspector = str(_pick(body, "inspector", "inspector_name", "监察员", "监察人员",
                               "worker", default="") or "")
        inspector_id = str(_pick(body, "inspector_id", "inspectorId", "监察员编号",
                                 "worker_id", default="") or "")
        if not inspector:
            raise CoordinationError(422, "INSPECTOR_REQUIRED", "领取工单必须提供监察员姓名 inspector")
        token = "COORDTOKEN-" + hashlib.sha1(
            f"{plan_ref}|{inspector}|{_now()}".encode()).hexdigest()[:24]
        lease_until = _now() + 3600
        with store.db() as conn:
            self._require_plan(conn, plan_ref)
            order = conn.execute(
                "SELECT * FROM coord_orders WHERE plan_ref=? ORDER BY created_at LIMIT 1", (plan_ref,)
            ).fetchone()
            if order is None:
                raise CoordinationError(404, "ORDER_NOT_FOUND", f"计划 {plan_ref} 没有协调工单")
            if order["status"] == ORDER_DONE:
                raise CoordinationError(409, "ORDER_DONE", "协调工单已办结，无需重复领取")
            if order["status"] == ORDER_CLAIMED and order["inspector"]:
                same = order["inspector"] == inspector or (
                    inspector_id and order["inspector_id"] == inspector_id)
                if not same:
                    raise CoordinationError(
                        409, "ORDER_ALREADY_CLAIMED",
                        f"计划 {plan_ref} 的协调工单已由监察员 {order['inspector']} 领取")
                snapshot = self.build_snapshot(conn, plan_ref)
                snapshot["ok"] = True
                snapshot["duplicate"] = True
                snapshot["token"] = order["claim_token"]
                snapshot["message"] = f"监察员 {inspector} 已领取该协调工单（幂等返回）"
                return snapshot
            conn.execute(
                "UPDATE coord_orders SET status=?, inspector=?, inspector_id=?, claim_token=?, "
                "claimed_at=? WHERE order_id=?",
                (ORDER_CLAIMED, inspector, inspector_id, token, _now(), order["order_id"]),
            )
            if order["supervision_task_id"]:
                store.sync_dispatch_claim(order["supervision_task_id"], inspector, token, lease_until)
            self._add_event(conn, plan_ref, "order_claim", "监察员领取协调工单",
                            f"监察员 {inspector}（{inspector_id or '未编号'}）领取 {order['order_id']}，"
                            f"关联派单 {order['supervision_task_id']}", inspector)
            snapshot = self.build_snapshot(conn, plan_ref)
            snapshot["ok"] = True
            snapshot["duplicate"] = False
            snapshot["token"] = token
            snapshot["lease_until"] = lease_until
            snapshot["lease_until_readable"] = _iso(lease_until)
            snapshot["message"] = f"监察员 {inspector} 已领取计划 {plan_ref} 的协调工单"
            return snapshot

    def complete_order(self, plan_ref: str, body: dict[str, Any]) -> dict[str, Any]:
        conclusion = str(_pick(body, "conclusion", "result", "summary", "协调结论", "办结说明",
                               default="") or "")
        actor = str(_pick(body, "inspector", "operator", "监察员", "操作人", default="") or "")
        with store.db() as conn:
            self._require_plan(conn, plan_ref)
            order = conn.execute(
                "SELECT * FROM coord_orders WHERE plan_ref=? ORDER BY created_at LIMIT 1", (plan_ref,)
            ).fetchone()
            if order is None:
                raise CoordinationError(404, "ORDER_NOT_FOUND", f"计划 {plan_ref} 没有协调工单")
            if order["status"] == ORDER_DONE:
                snapshot = self.build_snapshot(conn, plan_ref)
                snapshot["ok"] = True
                snapshot["duplicate"] = True
                snapshot["message"] = "协调工单已办结（幂等返回）"
                return snapshot
            conn.execute(
                "UPDATE coord_orders SET status=?, completed_at=?, conclusion=COALESCE(NULLIF(?, ''), "
                "conclusion) WHERE order_id=?",
                (ORDER_DONE, _now(), conclusion, order["order_id"]),
            )
            if order["supervision_task_id"]:
                store.sync_dispatch_complete(
                    order["supervision_task_id"], "协调办结", conclusion or "计划协调工单已办结")
            self._add_event(conn, plan_ref, "order_complete", "协调工单办结",
                            conclusion or "监察员完成协调工作并办结工单", actor or order["inspector"] or "")
            snapshot = self.build_snapshot(conn, plan_ref)
            snapshot["ok"] = True
            snapshot["message"] = f"计划 {plan_ref} 的协调工单已办结"
            return snapshot

    # -- 拟定承办 / 落实承办 ------------------------------------------------

    def _target_station(self, body: dict[str, Any]) -> tuple[str, str]:
        station_id = str(_pick(body, "station_id", "stationId", "contractor_id", "contractorId",
                                "site_id", "siteId", "站点编号", "承办单位编号", "单位编号",
                                "unit_id", default="") or "")
        station = str(_pick(body, "station", "station_name", "stationName", "contractor",
                             "contractor_name", "site", "站点", "站点名称", "承办单位", "单位名称",
                             "unit", default="") or "")
        if not station_id and not station:
            raise CoordinationError(422, "STATION_REQUIRED", "必须指定拟承办站点 station 或 station_id")
        return station_id, station

    def _assert_can_change_contractor(self, conn: sqlite3.Connection, plan_ref: str,
                                      target_station_id: str, target_station: str,
                                      action: str) -> sqlite3.Row | None:
        """换人闸门：已实际开工后只有当前承办能走交接；直接换人一律 409。"""
        current = self._current_permit(conn, plan_ref)
        if current is not None and current["state"] == PERMIT_STARTED:
            cur_id = str(current["station_id"] or "")
            cur_name = str(current["station"] or "")
            same = (target_station_id and cur_id == target_station_id) or (
                target_station and cur_name.casefold() == target_station.casefold())
            if not same:
                raise CoordinationError(
                    409, "WORK_STARTED_HANDOVER_ONLY",
                    f"计划 {plan_ref} 已由当前承办 {cur_name or cur_id} 实际开工；"
                    "新来的资质不能直接换人，只能由当前承办发起交接（POST /handover）",
                    extra={"current_contractor": {"station_id": cur_id, "station": cur_name},
                           "permit_id": current["permit_id"]},
                )
        if current is not None and current["state"] == PERMIT_GRANTED:
            cur_id = str(current["station_id"] or "")
            cur_name = str(current["station"] or "")
            same = (target_station_id and cur_id == target_station_id) or (
                target_station and cur_name.casefold() == target_station.casefold())
            if not same:
                raise CoordinationError(
                    409, "PERMIT_ALREADY_GRANTED",
                    f"计划 {plan_ref} 已有授予 {cur_name or cur_id} 的有效开工许可且尚未开工；"
                    "值班员不能直接改派，请由监察员改授或撤销后再落实承办",
                    extra={"current_permit": _public_row(current)},
                )
        return current

    def propose_contractor(self, plan_ref: str, body: dict[str, Any]) -> dict[str, Any]:
        duty_officer = str(_pick(body, "duty_officer", "dutyOfficer", "值班员", "值班人",
                                 "调度员", "operator", default="") or "")
        note = str(_pick(body, "note", "remark", "备注", default="") or "")
        proposal_id = str(_pick(body, "proposal_id", "proposalId", "拟定编号", default="") or "")
        station_id, station = self._target_station(body)
        with store.db() as conn:
            plan = self._require_plan(conn, plan_ref)
            context = json.loads(plan["plan_context"] or "{}")
            submission = self._find_submission(conn, plan_ref, station_id, station)
            if submission is None:
                raise CoordinationError(
                    409, "MATERIAL_NOT_FOUND",
                    f"站点 {station or station_id} 尚未向计划 {plan_ref} 递交材料，不能拟定承办")
            evidence = json.loads(submission["evidence"] or "{}")
            if not evidence.get("complete"):
                fresh = evaluate_evidence(json.loads(submission["payload"] or "{}"),
                                          plan_ref, context, self._blacklist_names())
                evidence = fresh
                conn.execute("UPDATE coord_submissions SET evidence=? WHERE id=?",
                             (_canonical_json(fresh), submission["id"]))
            if not evidence.get("complete"):
                raise CoordinationError(
                    422, "EVIDENCE_INCOMPLETE",
                    "证据不齐全，不能拟定承办：" + "、".join(
                        evidence.get("missing", []) + evidence.get("blockers", [])),
                    extra={"evidence": evidence},
                )
            self._assert_can_change_contractor(conn, plan_ref, station_id, station, "拟定")

            if not proposal_id:
                n = conn.execute("SELECT COUNT(*) c FROM coord_proposals WHERE plan_ref=?",
                                 (plan_ref,)).fetchone()["c"] + 1
                proposal_id = f"PROP-{_slug(plan_ref)}-{n:02d}"
            existing = conn.execute(
                "SELECT * FROM coord_proposals WHERE proposal_id=?", (proposal_id,)
            ).fetchone()
            if existing is not None:
                snapshot = self.build_snapshot(conn, plan_ref)
                snapshot["ok"] = True
                snapshot["duplicate"] = True
                snapshot["proposal"] = _public_row(existing)
                snapshot["message"] = "承办拟定记录已存在（幂等返回）"
                return snapshot

            now = _now()
            conn.execute(
                "INSERT INTO coord_proposals(proposal_id,plan_ref,station_id,station,duty_officer,"
                "status,evidence,note,created_at) VALUES (?,?,?,?,?,?,?,?,?)",
                (proposal_id, plan_ref, station_id or submission["station_id"],
                 station or submission["station"], duty_officer, "拟定",
                 _canonical_json(evidence), note, now),
            )
            self._advance_phase(conn, plan_ref, PHASE_PROPOSED)
            self._add_event(conn, plan_ref, "propose", "拟定承办",
                            f"值班员 {duty_officer or '—'} 拟定 {station or station_id} "
                            f"为计划 {plan_ref} 的承办单位（{proposal_id}）", duty_officer)
            row = conn.execute("SELECT * FROM coord_proposals WHERE proposal_id=?",
                               (proposal_id,)).fetchone()
            snapshot = self.build_snapshot(conn, plan_ref)
            snapshot["ok"] = True
            snapshot["proposal"] = _public_row(row)
            snapshot["message"] = f"已拟定 {station or station_id} 为承办单位，待值班员落实"
            return snapshot

    def confirm_proposal(self, plan_ref: str, proposal_id: str,
                         body: dict[str, Any] | None = None) -> dict[str, Any]:
        body = body or {}
        duty_officer = str(_pick(body, "duty_officer", "dutyOfficer", "值班员", "值班人",
                                 "调度员", "operator", default="") or "")
        with store.db() as conn:
            self._require_plan(conn, plan_ref)
            proposal = conn.execute(
                "SELECT * FROM coord_proposals WHERE plan_ref=? AND proposal_id=?",
                (plan_ref, proposal_id),
            ).fetchone()
            if proposal is None:
                raise CoordinationError(404, "PROPOSAL_NOT_FOUND",
                                        f"计划 {plan_ref} 下找不到拟定记录 {proposal_id}")
            if proposal["status"] == "已落实":
                snapshot = self.build_snapshot(conn, plan_ref)
                snapshot["ok"] = True
                snapshot["duplicate"] = True
                snapshot["proposal"] = _public_row(proposal)
                snapshot["message"] = "该承办拟定已落实（幂等返回）"
                return snapshot
            self._assert_can_change_contractor(
                conn, plan_ref, proposal["station_id"] or "", proposal["station"] or "", "落实")
            now = _now()
            conn.execute(
                "UPDATE coord_proposals SET status='已落实', duty_officer=COALESCE(NULLIF(?, ''), "
                "duty_officer), confirmed_at=? WHERE proposal_id=?",
                (duty_officer, now, proposal_id),
            )
            conn.execute(
                "UPDATE coord_plans SET contractor_station_id=?, contractor_station=?, "
                "contractor_source='值班落实', duty_officer=COALESCE(NULLIF(?, ''), duty_officer), "
                "updated_at=? WHERE plan_ref=?",
                (proposal["station_id"], proposal["station"], duty_officer, now, plan_ref),
            )
            self._advance_phase(conn, plan_ref, PHASE_CONFIRMED)
            self._add_event(conn, plan_ref, "confirm", "落实承办",
                            f"值班员 {duty_officer or proposal['duty_officer'] or '—'} 沿原计划落实 "
                            f"{proposal['station'] or proposal['station_id']} 为责任人/承办单位",
                            duty_officer)
            self._sync_workbench_plan(conn, plan_ref, proposal["station"], proposal["station_id"])
            row = conn.execute("SELECT * FROM coord_proposals WHERE proposal_id=?",
                               (proposal_id,)).fetchone()
            snapshot = self.build_snapshot(conn, plan_ref)
            snapshot["ok"] = True
            snapshot["proposal"] = _public_row(row)
            snapshot["message"] = f"已沿原计划落实 {proposal['station'] or proposal['station_id']} 为承办单位"
            return snapshot

    def assign_contractor(self, plan_ref: str, body: dict[str, Any]) -> dict[str, Any]:
        """值班员「接着落实承办」的一步办理：证据齐全且原许可未生效时直接拟定并落实。"""
        proposed = self.propose_contractor(plan_ref, body)
        proposal = proposed.get("proposal") or {}
        return self.confirm_proposal(plan_ref, proposal["proposal_id"], body)

    def _sync_workbench_plan(self, conn: sqlite3.Connection, plan_ref: str,
                              station: str, station_id: str) -> None:
        """把落实的承办回写到通用维保计划模块（若 P 对应一条 workbench plan 记录）。"""
        plan = self._get_plan(conn, plan_ref)
        plan_id = plan["plan_id"] if plan else None
        try:
            from app.store import store as workbench

            target_id: int | None = int(plan_id) if plan_id is not None and str(plan_id).isdigit() else None
            if target_id is None and str(plan_ref).isdigit():
                target_id = int(plan_ref)
            row = workbench.find("plan", target_id) if target_id is not None else None
            if row is None:
                context = json.loads(plan["plan_context"] or "{}") if plan else {}
                code = str(context.get("elevator_code") or "")
                if code:
                    row = next((r for r in workbench.rows("plan")
                                if str(r.get("电梯编号") or "") == code), None)
            if row is None:
                return
            with workbench.edit("plan") as records:
                for item in records:
                    if item is row or item.get("id") == row.get("id"):
                        if station:
                            item["维保单位"] = station
                        if station_id:
                            item["承办站点编号"] = station_id
                        item["协调计划编号"] = plan_ref
                        item["承办落实方式"] = "计划协调办理"
                        break
        except Exception:
            # 回写失败不影响协调域自身的事务结论。
            pass

    # -- 开工许可 -----------------------------------------------------------

    def grant_permit(self, plan_ref: str, body: dict[str, Any]) -> dict[str, Any]:
        station_id, station = self._target_station(body)
        granted_by = str(_pick(body, "granted_by", "inspector", "inspector_name", "监察员",
                               "许可人", "operator", default="") or "")
        permit_id = str(_pick(body, "permit_id", "permitId", "许可编号", default="") or "")
        state_hint = str(_pick(body, "state", "status", "permit_state", "许可状态", default="") or "")
        start_now = bool(
            body.get("start") or body.get("actual_start") or body.get("started")
            or body.get("issue_actual") or body.get("已实际开工")
            or state_hint == PERMIT_STARTED or "已开工" in state_hint
        )
        note = str(_pick(body, "note", "remark", "备注", default="") or "")
        with store.db() as conn:
            self._require_plan(conn, plan_ref)
            order = conn.execute(
                "SELECT order_id FROM coord_orders WHERE plan_ref=? ORDER BY created_at LIMIT 1",
                (plan_ref,),
            ).fetchone()
            order_id = order["order_id"] if order else None
            current = self._current_permit(conn, plan_ref)
            if current is not None:
                same = (station_id and str(current["station_id"] or "") == station_id) or (
                    station and str(current["station"] or "").casefold() == station.casefold())
                if same:
                    if start_now and current["state"] == PERMIT_GRANTED:
                        now = _now()
                        conn.execute("UPDATE coord_permits SET state=?, started_at=? WHERE id=?",
                                     (PERMIT_STARTED, now, current["id"]))
                        self._add_event(conn, plan_ref, "start", "确认实际开工",
                                        f"当前承办 {station or current['station']} 已实际开工", granted_by)
                    snapshot = self.build_snapshot(conn, plan_ref)
                    snapshot["ok"] = True
                    snapshot["duplicate"] = True
                    snapshot["permit"] = _public_row(
                        conn.execute("SELECT * FROM coord_permits WHERE id=?", (current["id"],)).fetchone())
                    snapshot["message"] = "该站点已有有效开工资格（幂等返回）"
                    return snapshot
                if current["state"] == PERMIT_STARTED:
                    raise CoordinationError(
                        409, "WORK_STARTED_HANDOVER_ONLY",
                        f"另一站 {current['station'] or current['station_id']} 已实际开工并持有唯一有效"
                        "开工资格；向新站点直接发出许可等同于换人，必须由当前承办发起交接",
                        extra={"current_permit": _public_row(current)},
                    )
                # 旧许可仅授予未开工：监察员改授，旧资格替代失效，始终只留一个有效资格。
                conn.execute(
                    "UPDATE coord_permits SET state=?, effective=0, ended_at=?, end_reason=? "
                    "WHERE id=?",
                    (PERMIT_SUPERSEDED, _now(), f"监察员改授 {station or station_id}", current["id"]),
                )
                self._add_event(conn, plan_ref, "permit_superseded", "原开工许可被替代",
                                f"原许可 {current['permit_id']}（{current['station']}）未开工，"
                                f"被改授给 {station or station_id}", granted_by)
            if not permit_id:
                n = conn.execute("SELECT COUNT(*) c FROM coord_permits WHERE plan_ref=?",
                                 (plan_ref,)).fetchone()["c"] + 1
                permit_id = f"PERMIT-{_slug(plan_ref)}-{n:02d}"
            now = _now()
            state = PERMIT_STARTED if start_now else PERMIT_GRANTED
            conn.execute(
                "INSERT INTO coord_permits(permit_id,plan_ref,station_id,station,granted_by,order_id,"
                "state,effective,granted_at,started_at,note) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (permit_id, plan_ref, station_id, station, granted_by, order_id, state, 1, now,
                 now if start_now else None, note),
            )
            if start_now:
                self._advance_phase(conn, plan_ref, PHASE_STARTED)
            else:
                self._advance_phase(conn, plan_ref, PHASE_GRANTED)
            self._add_event(
                conn, plan_ref, "permit_grant", "授予开工许可" if not start_now else "授予并确认实际开工",
                f"监察员 {granted_by or '—'} 向站点 {station or station_id} 发出开工许可 {permit_id}"
                + ("，并确认已实际开工" if start_now else "（尚未确认开工）"), granted_by)
            row = conn.execute("SELECT * FROM coord_permits WHERE permit_id=?", (permit_id,)).fetchone()
            snapshot = self.build_snapshot(conn, plan_ref)
            snapshot["ok"] = True
            snapshot["permit"] = _public_row(row)
            snapshot["message"] = (
                f"已向 {station or station_id} 授予开工资格 {permit_id}"
                + ("，且已确认实际开工" if start_now else ""))
            return snapshot

    def start_permit(self, plan_ref: str, permit_id: str = "", body: dict[str, Any] | None = None) -> dict[str, Any]:
        body = body or {}
        operator = str(_pick(body, "operator", "inspector", "granted_by", "监察员", default="") or "")
        with store.db() as conn:
            self._require_plan(conn, plan_ref)
            if permit_id:
                permit = conn.execute(
                    "SELECT * FROM coord_permits WHERE plan_ref=? AND permit_id=?",
                    (plan_ref, permit_id),
                ).fetchone()
            else:
                permit = self._current_permit(conn, plan_ref)
            if permit is None:
                raise CoordinationError(404, "PERMIT_NOT_FOUND", f"计划 {plan_ref} 没有开工许可")
            if permit["state"] == PERMIT_STARTED:
                snapshot = self.build_snapshot(conn, plan_ref)
                snapshot["ok"] = True
                snapshot["duplicate"] = True
                snapshot["permit"] = _public_row(permit)
                snapshot["message"] = "该许可已确认实际开工（幂等返回）"
                return snapshot
            if not permit["effective"]:
                raise CoordinationError(409, "PERMIT_NOT_EFFECTIVE",
                                        f"许可 {permit['permit_id']} 已失效，不能确认开工")
            now = _now()
            conn.execute("UPDATE coord_permits SET state=?, started_at=? WHERE id=?",
                         (PERMIT_STARTED, now, permit["id"]))
            conn.execute("UPDATE coord_plans SET status=?, updated_at=? WHERE plan_ref=?",
                         (PHASE_STARTED, now, plan_ref))
            self._add_event(conn, plan_ref, "start", "确认实际开工",
                            f"站点 {permit['station'] or permit['station_id']} 依据 {permit['permit_id']} "
                            "实际开工", operator or permit["granted_by"] or "")
            row = conn.execute("SELECT * FROM coord_permits WHERE id=?", (permit["id"],)).fetchone()
            snapshot = self.build_snapshot(conn, plan_ref)
            snapshot["ok"] = True
            snapshot["permit"] = _public_row(row)
            snapshot["message"] = f"已确认 {permit['station'] or permit['station_id']} 实际开工"
            return snapshot

    # -- 当前承办交接 -------------------------------------------------------

    def handover(self, plan_ref: str, body: dict[str, Any]) -> dict[str, Any]:
        reason = str(_pick(body, "reason", "handover_reason", "交接原因", "原因", "remark",
                           default="") or "")
        operator = str(_pick(body, "operator", "handover_by", "from_operator", "交接人",
                             default="") or "")
        handover_id = str(_pick(body, "handover_id", "handoverId", "交接编号", default="") or "")
        from_id = str(_pick(body, "from_station_id", "fromStationId", "交出站点编号",
                            "current_station_id", default="") or "")
        from_name = str(_pick(body, "from_station", "from_station_name", "交出站点",
                               "current_station", default="") or "")
        to_id = str(_pick(body, "to_station_id", "new_station_id", "target_station_id",
                          "接收站点编号", default="") or "")
        to_name = str(_pick(body, "to_station", "to_station_name", "new_station",
                            "target_station", "接收站点", default="") or "")
        if not reason:
            raise CoordinationError(422, "HANDOVER_REASON_REQUIRED", "交接必须填写交接原因 reason")
        if not to_id and not to_name:
            raise CoordinationError(422, "TARGET_STATION_REQUIRED", "交接必须指定接收站点 to_station")
        if not handover_id:
            handover_id = f"HANDOVER-{_slug(plan_ref)}-{uuid4().hex[:10]}"
        with store.db() as conn:
            self._require_plan(conn, plan_ref)
            # 同一交接编号的重试优先幂等返回原结果，不受交接后当前承办变化影响。
            dup = conn.execute("SELECT * FROM coord_handovers WHERE handover_id=?",
                               (handover_id,)).fetchone()
            if dup is not None:
                snapshot = self.build_snapshot(conn, plan_ref)
                snapshot["ok"] = True
                snapshot["duplicate"] = True
                snapshot["handover"] = _public_row(dup)
                snapshot["message"] = "交接记录已存在（幂等返回）"
                return snapshot
            current = self._current_permit(conn, plan_ref)
            if current is None or current["state"] != PERMIT_STARTED:
                raise CoordinationError(
                    409, "NO_ACTIVE_WORK",
                    f"计划 {plan_ref} 当前没有已实际开工的承办，不满足交接条件；"
                    "未开工的改派请由监察员处理")
            cur_id, cur_name = str(current["station_id"] or ""), str(current["station"] or "")
            caller_match = (from_id and cur_id == from_id) or (
                from_name and cur_name.casefold() == from_name.casefold()) or (
                not from_id and not from_name)  # 未声明交出方时，以当前承办为准（服务端权威）
            if not caller_match:
                raise CoordinationError(
                    403, "NOT_CURRENT_CONTRACTOR",
                    f"只有当前承办 {cur_name or cur_id} 可以发起交接；"
                    f"声明的交出方 {from_name or from_id} 不是当前承办",
                    extra={"current_contractor": {"station_id": cur_id, "station": cur_name}})
            # 接收方必须有覆盖 P 的齐全证据——新来的资质走交接核验，而不是直接换人。
            target_sub = self._find_submission(conn, plan_ref, to_id, to_name)
            if target_sub is None:
                raise CoordinationError(
                    422, "TARGET_MATERIAL_NOT_FOUND",
                    f"接收站点 {to_name or to_id} 尚未递交覆盖 {plan_ref} 的资质材料，不能交接")
            evidence = json.loads(target_sub["evidence"] or "{}")
            if not evidence.get("complete"):
                context = json.loads(conn.execute(
                    "SELECT plan_context FROM coord_plans WHERE plan_ref=?", (plan_ref,)
                ).fetchone()["plan_context"] or "{}")
                evidence = evaluate_evidence(json.loads(target_sub["payload"] or "{}"),
                                              plan_ref, context, self._blacklist_names())
                if not evidence.get("complete"):
                    raise CoordinationError(
                        422, "TARGET_EVIDENCE_INCOMPLETE",
                        "接收站点证据不齐全，不能承接：" + "、".join(
                            evidence.get("missing", []) + evidence.get("blockers", [])),
                        extra={"evidence": evidence})

            now = _now()
            old_permit_id = current["permit_id"]
            new_permit_id = f"PERMIT-{_slug(plan_ref)}-H{uuid4().hex[:10]}"
            conn.execute(
                "UPDATE coord_permits SET state=?, effective=0, ended_at=?, end_reason=? WHERE id=?",
                (PERMIT_HANDED, now, f"交接给 {to_name or to_id}：{reason}", current["id"]),
            )
            # 交接后工作仍在进行：新承办持有唯一有效开工资格，开工时间沿续原实际开工。
            conn.execute(
                "INSERT INTO coord_permits(permit_id,plan_ref,station_id,station,granted_by,order_id,"
                "state,effective,granted_at,started_at,ended_at,end_reason,note) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (new_permit_id, plan_ref, to_id or target_sub["station_id"],
                 to_name or target_sub["station"], operator or cur_name, current["order_id"],
                 PERMIT_STARTED, 1, now, current["started_at"] or now, None, None,
                 f"由 {cur_name or cur_id} 交接承接：{reason}"),
            )
            conn.execute(
                "INSERT INTO coord_handovers(handover_id,plan_ref,from_station_id,from_station,"
                "to_station_id,to_station,reason,operator,old_permit_id,new_permit_id,created_at) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (handover_id, plan_ref, cur_id, cur_name, to_id or target_sub["station_id"],
                 to_name or target_sub["station"], reason, operator, old_permit_id,
                 new_permit_id, now),
            )
            conn.execute(
                "UPDATE coord_plans SET status=?, contractor_station_id=?, contractor_station=?, "
                "contractor_source='当前承办交接', updated_at=? WHERE plan_ref=?",
                (PHASE_HANDED_OVER, to_id or target_sub["station_id"],
                 to_name or target_sub["station"], now, plan_ref),
            )
            self._add_event(
                conn, plan_ref, "handover", "当前承办交接",
                f"{cur_name or cur_id} 经交接（{handover_id}）将计划 {plan_ref} 交给 "
                f"{to_name or to_id}；原因：{reason}", operator or cur_name)
            self._sync_workbench_plan(conn, plan_ref, to_name or target_sub["station"],
                                      to_id or target_sub["station_id"])
            snapshot = self.build_snapshot(conn, plan_ref)
            snapshot["ok"] = True
            snapshot["handover"] = _public_row(
                conn.execute("SELECT * FROM coord_handovers WHERE handover_id=?", (handover_id,)).fetchone())
            snapshot["permit"] = _public_row(
                conn.execute("SELECT * FROM coord_permits WHERE permit_id=?", (new_permit_id,)).fetchone())
            snapshot["message"] = (
                f"交接完成：{cur_name or cur_id} → {to_name or to_id}；"
                "原开工资格已终止，新承办持有唯一有效开工资格")
            return snapshot

    # -- 计划撤回 -----------------------------------------------------------

    def withdraw_plan(self, plan_ref: str, body: dict[str, Any]) -> dict[str, Any]:
        reason = str(_pick(body, "reason", "withdraw_reason", "撤回原因", "原因", "remark",
                           default="") or "").strip()
        operator = str(_pick(body, "operator", "duty_officer", "withdrawn_by", "值班员", "操作人",
                             default="") or "")
        if not reason:
            raise CoordinationError(400, "WITHDRAW_REASON_REQUIRED", "撤回计划必须记录撤回原因 reason")
        with store.db() as conn:
            plan = self._require_plan(conn, plan_ref)
            if plan["status"] == PHASE_WITHDRAWN:
                snapshot = self.build_snapshot(conn, plan_ref)
                snapshot["ok"] = True
                snapshot["duplicate"] = True
                snapshot["message"] = "计划已撤回（幂等返回），撤回原因：" + str(plan["withdrawal_reason"] or "")
                return snapshot
            now = _now()
            conn.execute(
                "UPDATE coord_plans SET status=?, withdrawal_reason=?, withdrawn_at=?, withdrawn_by=?, "
                "updated_at=? WHERE plan_ref=?",
                (PHASE_WITHDRAWN, reason, now, operator, now, plan_ref),
            )
            # 撤回后仍有效的授予（未实际开工）资格一律失效；已开工的保留历史但不再作为新有效资格。
            for permit in conn.execute(
                "SELECT * FROM coord_permits WHERE plan_ref=? AND effective=1", (plan_ref,)
            ).fetchall():
                if permit["state"] == PERMIT_STARTED:
                    conn.execute(
                        "UPDATE coord_permits SET effective=0, ended_at=?, end_reason=? WHERE id=?",
                        (now, f"计划撤回：{reason}", permit["id"]),
                    )
                else:
                    conn.execute(
                        "UPDATE coord_permits SET state=?, effective=0, ended_at=?, end_reason=? "
                        "WHERE id=?",
                        (PERMIT_WITHDRAWN, now, f"计划撤回：{reason}", permit["id"]),
                    )
            self._add_event(conn, plan_ref, "withdraw", "计划撤回",
                            f"撤回原因：{reason}", operator)
            plan_id = plan["plan_id"]
        # 同步通用维保计划模块的撤回动作与原因（独立事务）。
        self._sync_withdraw_workbench(plan_ref, plan_id, reason, operator)
        with store.db() as conn:
            snapshot = self.build_snapshot(conn, plan_ref)
        snapshot["ok"] = True
        snapshot["message"] = f"计划 {plan_ref} 已撤回，原因已记录：{reason}"
        return snapshot

    def _sync_withdraw_workbench(self, plan_ref: str, plan_id: Any, reason: str, operator: str) -> None:
        try:
            from app.services.plan import PlanService
            from app.store import store as workbench

            target_id: int | None = int(plan_id) if plan_id is not None and str(plan_id).isdigit() else None
            if target_id is None and str(plan_ref).isdigit():
                target_id = int(plan_ref)
            row = workbench.find("plan", target_id) if target_id is not None else None
            if row is None:
                return
            PlanService().run_action(row["id"], "撤回记录", reason)
        except Exception:
            pass

    # -- 旧协调结论补送 + 同一提交重试 --------------------------------------

    def add_conclusion(self, plan_ref: str, body: dict[str, Any]) -> dict[str, Any]:
        author = str(_pick(body, "author", "inspector", "concluded_by", "监察员", "结论人",
                           default="") or "")
        conclusion_text = str(_pick(body, "conclusion", "conclusion_text", "content", "summary",
                                    "coordination_conclusion", "协调结论", "协调结论内容", "结论",
                                    default="") or "")
        if not conclusion_text:
            raise CoordinationError(422, "CONCLUSION_REQUIRED", "协调结论内容不能为空")
        conclusion_id = str(_pick(body, "conclusion_id", "conclusionId", "结论编号",
                                   "协调结论编号", default="") or "")
        order_id = str(_pick(body, "order_id", "coordination_order_id", "工单编号", default="") or "")
        concluded_raw = _pick(body, "concluded_at", "conclusion_time", "结论时间", "形成时间",
                              default=None)
        delivered_raw = _pick(body, "delivered_at", "received_at", "补送时间", "送达时间",
                              default=None)
        payload = {k: v for k, v in body.items()
                   if k not in ("conclusion_id", "conclusionId")}
        payload_hash = _hash(payload)
        with store.db() as conn:
            plan = self._require_plan(conn, plan_ref)
            if not conclusion_id:
                conclusion_id = "CONC-AUTO-" + _hash(
                    {"plan_ref": plan_ref, "author": author, "conclusion": conclusion_text,
                     "concluded_at": concluded_raw})
            existing = conn.execute(
                "SELECT * FROM coord_conclusions WHERE conclusion_id=?", (conclusion_id,)
            ).fetchone()
            if existing is not None:
                if existing["payload_hash"] != payload_hash:
                    raise CoordinationError(
                        409, "CONCLUSION_KEY_CONFLICT",
                        f"协调结论编号 {conclusion_id} 已用于另一份结论；同一提交须原样重试")
                self._add_event(conn, plan_ref, "conclusion_retry", "同一结论提交重试",
                                f"结论 {conclusion_id} 幂等返回，未重复补送", author)
                snapshot = self.build_snapshot(conn, plan_ref)
                snapshot["ok"] = True
                snapshot["duplicate"] = True
                snapshot["conclusion"] = _public_row(existing)
                snapshot["message"] = "同一提交重试：旧协调结论已登记，未产生重复记录"
                return snapshot

            withdrawn_at = plan["withdrawn_at"]
            concluded_at = _parse_time(concluded_raw)
            delivered_at = _parse_time(delivered_raw) or _now()
            late = bool(withdrawn_at and delivered_at >= withdrawn_at
                        and (concluded_at is None or concluded_at <= withdrawn_at + 1))
            explicit_late = body.get("late_supplement")
            if explicit_late is not None:
                late = bool(explicit_late)
            now = _now()
            conn.execute(
                "INSERT INTO coord_conclusions(conclusion_id,plan_ref,order_id,author,conclusion,"
                "concluded_at,delivered_at,late_supplement,payload_hash,payload,created_at) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (conclusion_id, plan_ref, order_id, author, conclusion_text, concluded_at,
                 delivered_at, 1 if late else 0, payload_hash, _canonical_json(payload), now),
            )
            self._add_event(
                conn, plan_ref, "conclusion_supplement",
                "补送旧协调结论" if late else "登记协调结论",
                f"结论 {conclusion_id}（{author or '未署名'}）：{conclusion_text[:120]}"
                + ("；形成于撤回前、送达于撤回后，标记为补送" if late else ""), author)
            row = conn.execute("SELECT * FROM coord_conclusions WHERE conclusion_id=?",
                               (conclusion_id,)).fetchone()
            snapshot = self.build_snapshot(conn, plan_ref)
            snapshot["ok"] = True
            snapshot["duplicate"] = False
            snapshot["late_supplement"] = late
            snapshot["conclusion"] = _public_row(row)
            snapshot["message"] = (
                "旧协调结论已补送登记" if late else "协调结论已登记")
            return snapshot

    # -- 读取快照 / 核对 ----------------------------------------------------

    def _inspector_pending(self, conn: sqlite3.Connection, plan_ref: str,
                           order: sqlite3.Row | None, permits: list[sqlite3.Row],
                           handovers: list[sqlite3.Row], conclusions: list[sqlite3.Row],
                           withdrawal: sqlite3.Row | None) -> tuple[list[str], list[str]]:
        pending: list[str] = []
        done: list[str] = []
        if order is not None:
            if order["status"] == ORDER_DONE:
                done.append(f"协调工单 {order['order_id']} 已办结")
                return pending, done
            if order["status"] in (ORDER_PENDING,):
                pending.append("领取计划 %s 的协调工单（监察派单 %s）"
                              % (plan_ref, order["supervision_task_id"] or "—"))
            elif order["status"] == ORDER_CLAIMED:
                if not conclusions:
                    pending.append("出具并提交计划 %s 的协调结论" % plan_ref)
                else:
                    pending.append("核对补送的协调结论并确认是否采纳")
            else:
                pending.append("办结协调工单 %s" % order["order_id"])
        active_granted = [p for p in permits if p["state"] == PERMIT_GRANTED]
        active_started = [p for p in permits if p["state"] == PERMIT_STARTED and p["effective"]]
        if active_granted:
            pending.append("核查 %s 的开工条件并确认是否实际开工"
                            % "、".join(str(p["station"] or p["station_id"]) for p in active_granted))
        if active_started:
            pending.append("现场监察 %s 的实际开工与安全措施"
                            % "、".join(str(p["station"] or p["station_id"]) for p in active_started))
        if handovers:
            pending.append("监督 %s 的交接执行并核验接收站点资质"
                            % "、".join(h["handover_id"] for h in handovers))
        if withdrawal is not None and order is not None and order["status"] != ORDER_DONE:
            pending.append("核对计划撤回原因并办结关联协调工单")
        if order is not None and order["status"] == ORDER_CLAIMED and conclusions and not pending:
            pending.append("确认协调结论并办结工单")
        return pending, done

    def build_snapshot(self, conn: sqlite3.Connection, plan_ref: str) -> dict[str, Any]:
        plan = self._get_plan(conn, plan_ref)
        if plan is None:
            raise CoordinationError(404, "PLAN_NOT_FOUND", f"维保计划 {plan_ref} 不存在")
        context = json.loads(plan["plan_context"] or "{}")
        submissions = [_public_row(r) for r in conn.execute(
            "SELECT * FROM coord_submissions WHERE plan_ref=? ORDER BY id", (plan_ref,)).fetchall()]
        proposals = [_public_row(r) for r in conn.execute(
            "SELECT * FROM coord_proposals WHERE plan_ref=? ORDER BY id", (plan_ref,)).fetchall()]
        permits_rows = conn.execute(
            "SELECT * FROM coord_permits WHERE plan_ref=? ORDER BY id", (plan_ref,)).fetchall()
        permits = [_public_row(r) for r in permits_rows]
        handovers = [_public_row(r) for r in conn.execute(
            "SELECT * FROM coord_handovers WHERE plan_ref=? ORDER BY created_at, handover_id",
            (plan_ref,)).fetchall()]
        conclusions = [_public_row(r) for r in conn.execute(
            "SELECT * FROM coord_conclusions WHERE plan_ref=? ORDER BY id", (plan_ref,)).fetchall()]
        events = [_public_row(r) for r in conn.execute(
            "SELECT * FROM coord_events WHERE plan_ref=? ORDER BY id", (plan_ref,)).fetchall()]
        order = conn.execute(
            "SELECT * FROM coord_orders WHERE plan_ref=? ORDER BY created_at LIMIT 1", (plan_ref,)).fetchone()
        # 若监察员经通用 /api/business/claim 领取了关联监察派单，把领取事实同步到协调工单视图。
        if order is not None and order["status"] == ORDER_PENDING and order["supervision_task_id"]:
            task_state = store.dispatch_task_state(order["supervision_task_id"])
            if task_state and task_state.get("status") == "claimed":
                conn.execute(
                    "UPDATE coord_orders SET status=?, inspector=COALESCE(inspector,?), "
                    "claim_token=COALESCE(claim_token,?), claimed_at=COALESCE(claimed_at,?) "
                    "WHERE order_id=?",
                    (ORDER_CLAIMED, task_state.get("worker"), task_state.get("token"),
                     task_state.get("dispatched_at") or _now(), order["order_id"]),
                )
                self._add_event(conn, plan_ref, "order_claim_sync", "监察员领取协调工单（派单侧同步）",
                                f"监察员 {task_state.get('worker')} 经监察派单领取了同一协调工单",
                                task_state.get("worker") or "")
                order = conn.execute(
                    "SELECT * FROM coord_orders WHERE order_id=?", (order["order_id"],)).fetchone()
        current = self._current_permit(conn, plan_ref)
        withdrawal = {
            "withdrawn": bool(plan["status"] == PHASE_WITHDRAWN),
            "reason": plan["withdrawal_reason"],
            "withdrawn_at": plan["withdrawn_at"],
            "withdrawn_at_readable": _iso(plan["withdrawn_at"]),
            "operator": plan["withdrawn_by"],
        } if plan["withdrawn_at"] or plan["status"] == PHASE_WITHDRAWN else None
        pending_work, completed_work = self._inspector_pending(
            conn, plan_ref, order, list(permits_rows), handovers, conclusions,
            plan if withdrawal else None)

        materials_received = len(submissions) > 0
        contractor_proposed = len(proposals) > 0 or bool(plan["contractor_station"])
        work_start_granted = len(permits) > 0
        work_started = any(p["state"] == PERMIT_STARTED for p in permits)
        valid_count = sum(1 for p in permits if p.get("effective"))
        # 当前可行动阶段：以当前有效资格与最新办理动作为准；里程碑布尔量保留历史事实。
        if plan["status"] == PHASE_WITHDRAWN:
            phase = PHASE_WITHDRAWN
        elif plan["status"] == PHASE_HANDED_OVER:
            phase = PHASE_HANDED_OVER
        elif current is not None and current["state"] == PERMIT_STARTED:
            phase = PHASE_STARTED
        elif current is not None and current["state"] == PERMIT_GRANTED:
            phase = PHASE_GRANTED
        elif plan["contractor_source"]:
            phase = PHASE_CONFIRMED
        elif proposals:
            phase = PHASE_PROPOSED
        elif materials_received:
            phase = PHASE_MATERIALS
        else:
            phase = PHASE_OPENED
        snapshot = {
            "plan_ref": plan_ref,
            "plan": {**context, "plan_id": plan["plan_id"]},
            "phase": phase,
            "phase_recorded": plan["status"],
            "milestones": {
                "materials_received": materials_received,
                "contractor_proposed": contractor_proposed,
                "contractor_finalized": plan["contractor_source"] is not None,
                "work_start_granted": work_start_granted,
                "work_started": work_started,
                "withdrawn": withdrawal is not None,
            },
            "materials": submissions,
            "latest_material": submissions[-1] if submissions else None,
            "order": _public_row(order),
            "supervision_dispatch": store.dispatch_task_state(order["supervision_task_id"])
            if order and order["supervision_task_id"] else None,
            "proposals": proposals,
            "contractor": (
                {"station_id": plan["contractor_station_id"], "station": plan["contractor_station"],
                 "source": plan["contractor_source"]}
                if plan["contractor_station"] else None),
            "permits": permits,
            "current_valid_permit": _public_row(current),
            "grant_history": [
                {"permit_id": p["permit_id"], "station_id": p["station_id"], "station": p["station"],
                 "granted_by": p["granted_by"], "state": p["state"], "effective": bool(p["effective"]),
                 "granted_at": p["granted_at"], "granted_at_readable": _iso(p["granted_at"]),
                 "started_at": p["started_at"], "started_at_readable": _iso(p["started_at"]),
                 "ended_at": p["ended_at"], "end_reason": p["end_reason"]}
                for p in permits],
            "handovers": handovers,
            "conclusions": conclusions,
            "withdrawal": withdrawal,
            "inspector": {
                "name": order["inspector"] if order else None,
                "inspector_id": order["inspector_id"] if order else None,
                "order_id": order["order_id"] if order else None,
                "order_status": order["status"] if order else None,
                "pending_work": pending_work,
                "completed_work": completed_work,
            },
            "inspector_pending": pending_work,
            "events": events,
            "counts": {
                "materials": len(submissions),
                "proposals": len(proposals),
                "permits": len(permits),
                "handovers": len(handovers),
                "conclusions": len(conclusions),
                "valid_permits": valid_count,
            },
            "invariant": {
                "one_valid_work_start_qualification": valid_count <= 1,
                "valid_permit_count": valid_count,
            },
        }
        return snapshot

    def get_snapshot(self, plan_ref: str) -> dict[str, Any]:
        with store.db() as conn:
            return self.build_snapshot(conn, plan_ref)

    def reconcile(self, plan_ref: str) -> dict[str, Any]:
        """最终核对：撤回原因、谁曾获准开工、监察员剩余工作与唯一资格 invariant。"""
        snapshot = self.get_snapshot(plan_ref)
        other_plans = self.list_coordinations()
        return {
            "ok": True,
            "plan_ref": plan_ref,
            "withdrawal": snapshot["withdrawal"],
            "withdraw_reason": (snapshot["withdrawal"] or {}).get("reason"),
            "grant_history": snapshot["grant_history"],
            "ever_granted": [
                {"station_id": g["station_id"], "station": g["station"],
                 "permit_id": g["permit_id"], "state": g["state"],
                 "granted_at_readable": g["granted_at_readable"],
                 "started_at_readable": g["started_at_readable"]}
                for g in snapshot["grant_history"]
            ],
            "current_valid_permit": snapshot["current_valid_permit"],
            "valid_permit_count": snapshot["counts"]["valid_permits"],
            "one_valid_work_start_qualification":
                snapshot["invariant"]["one_valid_work_start_qualification"],
            "inspector": snapshot["inspector"],
            "inspector_pending": snapshot["inspector_pending"],
            "conclusions": snapshot["conclusions"],
            "events": snapshot["events"],
            "other_coordinations": [
                {"plan_ref": p["plan_ref"], "phase": p["phase"],
                 "contractor": p["contractor"], "valid_permit_count": p["counts"]["valid_permits"]}
                for p in other_plans if p["plan_ref"] != plan_ref
            ],
        }

    def list_coordinations(self, status: str | None = None) -> list[dict[str, Any]]:
        with store.db() as conn:
            rows = conn.execute("SELECT plan_ref FROM coord_plans ORDER BY opened_at").fetchall()
            result = []
            for row in rows:
                snap = self.build_snapshot(conn, row["plan_ref"])
                if status and snap["phase"] != status:
                    continue
                result.append(snap)
            return result

    def inspector_work(self, inspector: str = "") -> list[dict[str, Any]]:
        with store.db() as conn:
            rows = conn.execute(
                "SELECT DISTINCT plan_ref FROM coord_orders WHERE inspector IS NOT NULL "
                "AND inspector<>'' ORDER BY claimed_at").fetchall()
            out = []
            for row in rows:
                snap = self.build_snapshot(conn, row["plan_ref"])
                order = snap["order"] or {}
                if inspector:
                    haystack = f"{order.get('inspector') or ''} {order.get('inspector_id') or ''}".casefold()
                    if inspector.casefold() not in haystack:
                        continue
                out.append({
                    "plan_ref": row["plan_ref"],
                    "order_id": order.get("order_id"),
                    "supervision_task_id": order.get("supervision_task_id"),
                    "inspector": order.get("inspector"),
                    "order_status": order.get("status"),
                    "phase": snap["phase"],
                    "pending_work": snap["inspector_pending"],
                })
            return out


service = PlanCoordinationService()


# ---------------------------------------------------------------------------
# HTTP 路由（同一套办理挂到多个自然路径前缀，便于调度台/监察端按既有习惯接入）
# ---------------------------------------------------------------------------

def create_router(prefix: str) -> APIRouter:
    router = APIRouter(prefix=prefix, tags=["计划受理协调"])

    def _err(exc: CoordinationError) -> HTTPException:
        return HTTPException(status_code=exc.status_code, detail=exc.message)

    @router.get("")
    def list_coordinations(status: str | None = None):
        items = service.list_coordinations(status)
        return {"ok": True, "items": items, "total": len(items)}

    @router.post("")
    def open_coordination_root(body: dict[str, Any] = Body(default_factory=dict)):
        try:
            return service.open_coordination(str(body.get("plan_ref") or ""), body)
        except CoordinationError as exc:
            raise _err(exc)

    @router.post("/open")
    def open_coordination(body: dict[str, Any] = Body(default_factory=dict)):
        try:
            return service.open_coordination(str(body.get("plan_ref") or ""), body)
        except CoordinationError as exc:
            raise _err(exc)

    @router.post("/{plan_ref}/open")
    def open_coordination_by_plan(plan_ref: str, body: dict[str, Any] = Body(default_factory=dict)):
        try:
            return service.open_coordination(plan_ref, body)
        except CoordinationError as exc:
            raise _err(exc)

    @router.post("/{plan_ref}/accept")
    def accept_coordination(plan_ref: str, body: dict[str, Any] = Body(default_factory=dict)):
        return open_coordination_by_plan(plan_ref, body)

    @router.get("/inspector-work")
    def inspector_work(inspector: str | None = None):
        return {"ok": True, "inspector": inspector or "", "items": service.inspector_work(inspector or "")}

    @router.get("/{plan_ref}")
    def reopen_plan(plan_ref: str):
        try:
            return service.get_snapshot(plan_ref)
        except CoordinationError as exc:
            raise _err(exc)

    @router.get("/{plan_ref}/reconciliation")
    def reconcile_plan(plan_ref: str):
        try:
            return service.reconcile(plan_ref)
        except CoordinationError as exc:
            raise _err(exc)

    @router.post("/{plan_ref}/materials")
    def submit_materials(plan_ref: str, body: dict[str, Any] = Body(default_factory=dict)):
        try:
            return service.submit_materials(plan_ref, body)
        except CoordinationError as exc:
            raise _err(exc)

    @router.post("/{plan_ref}/submissions/{submission_key}/retry")
    def retry_submission(plan_ref: str, submission_key: str):
        try:
            return service.retry_submission(plan_ref, submission_key)
        except CoordinationError as exc:
            raise _err(exc)

    @router.post("/{plan_ref}/order/claim")
    def claim_order(plan_ref: str, body: dict[str, Any] = Body(default_factory=dict)):
        try:
            return service.claim_order(plan_ref, body)
        except CoordinationError as exc:
            raise _err(exc)

    @router.post("/{plan_ref}/claim")
    def claim_order_alias(plan_ref: str, body: dict[str, Any] = Body(default_factory=dict)):
        return claim_order(plan_ref, body)

    @router.post("/{plan_ref}/order/complete")
    def complete_order(plan_ref: str, body: dict[str, Any] = Body(default_factory=dict)):
        try:
            return service.complete_order(plan_ref, body)
        except CoordinationError as exc:
            raise _err(exc)

    @router.post("/{plan_ref}/order/conclude")
    def conclude_order(plan_ref: str, body: dict[str, Any] = Body(default_factory=dict)):
        return complete_order(plan_ref, body)

    @router.post("/{plan_ref}/proposals")
    def propose_contractor(plan_ref: str, body: dict[str, Any] = Body(default_factory=dict)):
        try:
            return service.propose_contractor(plan_ref, body)
        except CoordinationError as exc:
            raise _err(exc)

    @router.post("/{plan_ref}/proposals/{proposal_id}/confirm")
    def confirm_proposal(plan_ref: str, proposal_id: str,
                         body: dict[str, Any] = Body(default_factory=dict)):
        try:
            return service.confirm_proposal(plan_ref, proposal_id, body)
        except CoordinationError as exc:
            raise _err(exc)

    @router.post("/{plan_ref}/assign")
    def assign_contractor(plan_ref: str, body: dict[str, Any] = Body(default_factory=dict)):
        try:
            return service.assign_contractor(plan_ref, body)
        except CoordinationError as exc:
            raise _err(exc)

    @router.post("/{plan_ref}/contractor")
    def assign_contractor_alias(plan_ref: str, body: dict[str, Any] = Body(default_factory=dict)):
        return assign_contractor(plan_ref, body)

    @router.post("/{plan_ref}/permits")
    def grant_permit(plan_ref: str, body: dict[str, Any] = Body(default_factory=dict)):
        try:
            return service.grant_permit(plan_ref, body)
        except CoordinationError as exc:
            raise _err(exc)

    @router.post("/{plan_ref}/grant")
    def grant_permit_alias(plan_ref: str, body: dict[str, Any] = Body(default_factory=dict)):
        return grant_permit(plan_ref, body)

    @router.post("/{plan_ref}/permits/{permit_id}/start")
    def start_permit(plan_ref: str, permit_id: str,
                     body: dict[str, Any] = Body(default_factory=dict)):
        try:
            return service.start_permit(plan_ref, permit_id, body)
        except CoordinationError as exc:
            raise _err(exc)

    @router.post("/{plan_ref}/start")
    def start_current_permit(plan_ref: str, body: dict[str, Any] = Body(default_factory=dict)):
        try:
            return service.start_permit(plan_ref, "", body)
        except CoordinationError as exc:
            raise _err(exc)

    @router.post("/{plan_ref}/handover")
    def handover(plan_ref: str, body: dict[str, Any] = Body(default_factory=dict)):
        try:
            return service.handover(plan_ref, body)
        except CoordinationError as exc:
            raise _err(exc)

    @router.post("/{plan_ref}/withdraw")
    def withdraw_plan(plan_ref: str, body: dict[str, Any] = Body(default_factory=dict)):
        try:
            return service.withdraw_plan(plan_ref, body)
        except CoordinationError as exc:
            raise _err(exc)

    @router.post("/{plan_ref}/conclusions")
    def add_conclusion(plan_ref: str, body: dict[str, Any] = Body(default_factory=dict)):
        try:
            return service.add_conclusion(plan_ref, body)
        except CoordinationError as exc:
            raise _err(exc)

    @router.post("/{plan_ref}/conclusion")
    def add_conclusion_alias(plan_ref: str, body: dict[str, Any] = Body(default_factory=dict)):
        return add_conclusion(plan_ref, body)

    return router


def register_routes(app: Any) -> None:
    """把协调办理挂到三套自然路径前缀。"""
    for prefix in (
        "/api/plan-coordination",
        "/api/coordination",
        "/api/business/plan-coordination",
        "/api/business/coordination",
    ):
        app.include_router(create_router(prefix))

    @app.exception_handler(CoordinationError)
    async def _coordination_error_handler(_request: Any, exc: CoordinationError) -> JSONResponse:
        return JSONResponse(
            status_code=exc.status_code,
            content={"ok": False, "code": exc.code, "message": exc.message,
                     "detail": exc.message, **exc.extra},
        )


# 默认路由（主前缀），便于 ``from app.plan_coordination import router`` 使用。
router = create_router("/api/plan-coordination")
