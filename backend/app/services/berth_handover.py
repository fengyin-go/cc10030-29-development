"""泊位交接领域服务：把"前船离港"与"后船靠泊"串成一条可刷新恢复的交接时间线。

业务约束（与港口挂靠、泊位安排联动）：

* 港口挂靠申报离港时生成一枚**泊位交接凭据**，凭据保存在挂靠记录上，
  刷新、重启后仍能凭同一枚凭据找回同一条交接记录。
* 前船离港申请先进入「等待离港回执」，此时泊位**不能**给后船实靠；
  后船到达回执可以先落时间线，但离港交接完成前不会推进状态。
* 同一枚凭据重复确认离港回执只生效一次：第二次不再改时间、不再追加事件。
* 交接时间线把离港申请、离港回执、到达回执、靠泊确认、核对、撤销、失约
  按发生顺序保存，值班员可在同一条时间线上核对离港回执与后船靠泊结果。
"""
from __future__ import annotations

import re
from datetime import date, datetime, time, timedelta
from typing import Any

from app.services.base import BaseModuleService
from app.store import store

MODULE = "berth_handover"

STATUS_PENDING_DEPARTURE = "待提交离港"
STATUS_WAITING_RECEIPT = "等待离港回执"
STATUS_DEPARTED = "离港已交接"
STATUS_ARRIVED = "到达待靠泊"
STATUS_BERTHED = "靠泊已确认"
STATUS_DONE = "已完成"
STATUS_MISSED = "已失约"
STATUS_CANCELLED = "已撤销"

TERMINAL_STATUSES = [STATUS_DONE, STATUS_MISSED, STATUS_CANCELLED]
# 离港回执确认过（可以放行后船）的状态
DEPARTURE_CONFIRMED_STATUSES = [
    STATUS_DEPARTED, STATUS_ARRIVED, STATUS_BERTHED, STATUS_DONE,
]

EVENT_DEPARTURE_REQUEST = "离港申请"
EVENT_DEPARTURE_RECEIPT = "离港回执"
EVENT_ARRIVAL_RECEIPT = "到达回执"
EVENT_BERTHING = "靠泊确认"
EVENT_RECONCILE = "交接核对"
EVENT_CANCEL = "撤销预约"
EVENT_MISSED = "失约"

DEFAULT_BERTHING_DEADLINE = time(hour=10, minute=20)
_DATE_RE = re.compile(r"(\d{4}-\d{2}-\d{2})")


# --------------------------------------------------------------------------- #
# 时间 / 凭据等纯函数
# --------------------------------------------------------------------------- #
def now_time() -> datetime:
    return datetime.now().replace(microsecond=0)


def parse_time(value: Any) -> datetime | None:
    """宽松解析时间：支持 ISO、`YYYY-MM-DD HH:MM`、`YYYY-MM-DD`、`HH:MM`。"""
    if isinstance(value, datetime):
        return value.replace(tzinfo=None, microsecond=0)
    if isinstance(value, date):
        return datetime.combine(value, time())
    text = str(value or "").strip()
    if not text:
        return None
    normalized = text.replace("Z", "+00:00")
    try:
        parsed = datetime.fromisoformat(normalized)
        if parsed.tzinfo is not None:
            parsed = parsed.astimezone().replace(tzinfo=None)
        return parsed.replace(microsecond=0)
    except ValueError:
        pass
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y/%m/%d %H:%M", "%Y-%m-%d"):
        try:
            return datetime.strptime(text, fmt)
        except ValueError:
            continue
    # 只有时分时按今天补日期
    if re.fullmatch(r"\d{1,2}:\d{2}", text):
        hour, minute = (int(part) for part in text.split(":"))
        return datetime.combine(date.today(), time(hour=hour, minute=minute))
    return None


def format_time(value: Any) -> str:
    parsed = parse_time(value)
    return parsed.strftime("%Y-%m-%dT%H:%M:%S") if parsed else str(value or "")


def slot_date(value: Any) -> date | None:
    """从「2026-11-28 09:00-11:00」这类时段里取出日期。"""
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    text = str(value or "")
    matched = _DATE_RE.search(text)
    if matched:
        try:
            return date.fromisoformat(matched.group(1))
        except ValueError:
            return None
    parsed = parse_time(text)
    return parsed.date() if parsed else None


def default_deadline(*sources: Any) -> str:
    """实靠截止：默认取时段当天 10:20；时段本身晚于 10:20 时取时段开始。

    取不到日期时用今天。显式传入的「实靠截止」优先，不受这里影响。
    """
    day = None
    start = DEFAULT_BERTHING_DEADLINE
    for source in sources:
        day = slot_date(source)
        if day is not None:
            times = re.findall(r"\b(\d{1,2}):(\d{2})\b", str(source or ""))
            if times:
                candidate = time(int(times[0][0]), int(times[0][1]))
                if candidate > start:
                    start = candidate
            break
    day = day or date.today()
    return format_time(datetime.combine(day, start))


def slot_key(value: Any) -> str:
    """把时段归一成可比较的键：同一时段才允许一条生效靠泊。"""
    text = str(value or "").strip()
    if not text:
        return ""
    day = slot_date(text)
    if day is None:
        return text
    leftover = _DATE_RE.sub("", text).strip()
    return f"{day.isoformat()} {leftover}".strip()


def _slot_range(value: Any) -> tuple[date, time, time] | None:
    """解析「2026-11-28 10:00-12:00」为日期和起止时刻。

    * 两个时刻：按起止区间处理；
    * 只有一个时刻：按该时刻的瞬时窗口处理，避免把整段当天都算占用；
    * 只有日期：按当天整天处理。
    """
    day = slot_date(value)
    if day is None:
        return None
    times = re.findall(r"\b(\d{1,2}):(\d{2})\b", str(value or ""))
    if len(times) >= 2:
        starts = time(int(times[0][0]), int(times[0][1]))
        ends = time(int(times[1][0]), int(times[1][1]))
        return day, starts, ends
    if len(times) == 1:
        # 单点时刻：给一分钟的窗口，便于落在一个时段内部的点也算重叠
        moment = datetime.combine(day, time(int(times[0][0]), int(times[0][1])))
        padded = moment + timedelta(minutes=1)
        return day, moment.time(), padded.time()
    return day, time(0, 0), time(23, 59, 59)


def slots_overlap(left: Any, right: Any) -> bool:
    """同一泊位的时段是否重叠：同一天且有交集；首尾相接（10:00 结束 / 10:00 开始）不算重叠。"""
    left_range = _slot_range(left)
    right_range = _slot_range(right)
    if left_range is None or right_range is None:
        # 时段无法解析为日期时退回字符串比较
        return bool(slot_key(left)) and slot_key(left) == slot_key(right)
    left_day, left_start, left_end = left_range
    right_day, right_start, right_end = right_range
    if left_day != right_day:
        return False
    return left_start < right_end and right_start < left_end


def build_credential(port_call_id: Any, berth: Any) -> str:
    """港口挂靠登记时生成、并持久化在挂靠记录上的泊位交接凭据。"""
    berth_text = str(berth or "未指定泊位").strip().replace(" ", "")
    try:
        identifier = f"{int(port_call_id):04d}"
    except (TypeError, ValueError):
        identifier = str(port_call_id or "0000")
    return f"BH-{identifier}-{berth_text}"


def handover_slot(row: dict[str, Any]) -> str:
    """交接占用的时段：优先时段字段，泊位安排则退回计划靠泊。"""
    return slot_key(row.get("时段") or row.get("计划靠泊") or row.get("计划离泊"))


def covers_same_slot(left: dict[str, Any], right: dict[str, Any]) -> bool:
    if str(left.get("泊位编号", "")).strip() != str(right.get("泊位编号", "")).strip():
        return False
    left_port = str(left.get("港口名称", "")).strip()
    right_port = str(right.get("港口名称", "")).strip()
    if left_port and right_port and left_port != right_port:
        return False
    return slots_overlap(handover_slot(left), handover_slot(right))


def active_berthing(row: dict[str, Any], exclude_id: int | None = None) -> bool:
    """该交接是否已经形成一条生效靠泊记录。"""
    status = row.get("status")
    if status in (STATUS_MISSED, STATUS_CANCELLED):
        return False
    if row.get("靠泊确认时间"):
        return True
    return status in (STATUS_BERTHED, STATUS_DONE)


def conflicting_berthing(row: dict[str, Any]) -> dict[str, Any] | None:
    """同一泊位同一时段只允许一条生效靠泊记录。"""
    for other in store.rows(MODULE):
        if other is row or int(other.get("id", 0)) == int(row.get("id", -1)):
            continue
        if not active_berthing(other):
            continue
        if covers_same_slot(row, other):
            return other
    return None


def ensure_handover_for_port_call(
    port_call: dict[str, Any], at: Any = None,
) -> tuple[dict[str, Any] | None, str]:
    """挂靠申报离港时生成/续用泊位交接，返回同一枚凭据对应的同一条记录。"""
    port_call_id = port_call.get("id")
    existing = find_handover_by_port_call(port_call_id)
    if existing is not None:
        # 刷新后重试：沿用原凭据和原记录，不新建第二条交接，也不重置时间线
        port_call["泊位交接凭据"] = existing["交接凭据"]
        port_call["泊位交接编号"] = existing["id"]
        return existing, "已存在泊位交接记录"

    berth = str(port_call.get("泊位编号") or "").strip()
    credential = build_credential(port_call_id, berth)
    existing = find_handover_by_credential(credential)
    if existing is not None:
        port_call["泊位交接凭据"] = existing["交接凭据"]
        port_call["泊位交接编号"] = existing["id"]
        return existing, "已存在泊位交接记录"

    port_name = str(port_call.get("挂靠港口") or "").strip()
    voyage_id = str(port_call.get("航次编号") or "").strip()
    vessel = _vessel_of_voyage(voyage_id) or voyage_id
    values = {
        "港口名称": port_name,
        "泊位编号": berth or "未指定泊位",
        "时段": port_call.get("泊位时段") or port_call.get("预计到港") or "",
        "前船": vessel,
        "前船航次": voyage_id,
        "挂靠编号": port_call_id,
        "交接凭据": credential,
        "离港申请时间": at or now_time(),
        "备注说明": "港口挂靠申报离港生成",
    }
    service = BerthHandoverService()
    row, missing = service.create_entry(values)
    if row is None:
        return None, "；".join(missing) if isinstance(missing, list) else str(missing)
    port_call["泊位交接凭据"] = row["交接凭据"]
    port_call["泊位交接编号"] = row["id"]
    return row, "已生成泊位交接"


def _vessel_of_voyage(voyage_id: str) -> str:
    for voyage in store.rows("voyage"):
        if str(voyage.get("id", "")) == voyage_id:
            return str(voyage.get("船舶编号") or "")
    return ""


def find_handover_by_credential(credential: Any) -> dict[str, Any] | None:
    expected = str(credential or "").strip()
    if not expected:
        return None
    for row in store.rows(MODULE):
        if str(row.get("交接凭据", "")).strip() == expected:
            return row
    return None


def find_handover_by_port_call(port_call_id: Any) -> dict[str, Any] | None:
    expected = str(port_call_id or "").strip()
    if not expected:
        return None
    for row in store.rows(MODULE):
        if str(row.get("挂靠编号", "")).strip() == expected:
            return row
    return None


def find_berth_by_credential(credential: Any, next_vessel: str = "") -> dict[str, Any] | None:
    """按凭据找泊位安排；同一凭据有多条时优先取后船对应的那条。"""
    expected = str(credential or "").strip()
    if not expected:
        return None
    matches = [
        row for row in store.rows("berth")
        if str(row.get("交接凭据", "")).strip() == expected
    ]
    if not matches:
        return None
    wanted = str(next_vessel or "").strip()
    if wanted:
        for row in matches:
            if str(row.get("靠泊船舶", "")).strip() == wanted:
                return row
    # 优先未撤销、未失约的那条
    for row in matches:
        if row.get("status") not in ("已失约", "已取消"):
            return row
    return matches[0]


def append_event(handover: dict[str, Any], event_type: str, at: Any, credential: str = "", note: str = "") -> dict[str, Any]:
    events = handover.setdefault("events", [])
    event = {
        "seq": len(events) + 1,
        "类型": event_type,
        "时间": format_time(at),
        "凭据": credential,
        "状态": handover.get("status", ""),
        "说明": note,
    }
    events.append(event)
    return event


def _berth_status(handover_status: str) -> str:
    return {
        STATUS_WAITING_RECEIPT: "等待离港回执",
        STATUS_DEPARTED: "离港已交接",
        STATUS_ARRIVED: "离港已交接",
        STATUS_BERTHED: "靠泊已确认",
        STATUS_DONE: "已完成",
        STATUS_MISSED: "已失约",
        STATUS_CANCELLED: "预约已撤销",
    }.get(handover_status, "未交接")


def _sync_berth(
    credential: str, handover: dict[str, Any], status: str | None = None,
    next_vessel: str = "",
) -> None:
    """把交接状态镜像回泊位安排，页面刷新后仍能看到同一泊位的最新交接结果。"""
    berth = find_berth_by_credential(credential, next_vessel)
    if berth is None:
        return
    berth["交接状态"] = _berth_status(handover.get("status", ""))
    if handover.get("靠泊确认时间"):
        berth["实际靠泊"] = handover["靠泊确认时间"]
    if status:
        berth["status"] = status
        berth["pending"] = status not in ("已完成", "已失约", "已取消")
        berth["abnormal"] = status in ("已失约",)


class BerthHandoverService(BaseModuleService):
    MODULE = MODULE
    ENTITY = "泊位交接"
    OPERATION_TERM = "确认离港回执"
    LIST_FIELDS = [
        "港口名称", "泊位编号", "时段", "前船", "前船航次", "后船", "后船航次",
        "挂靠编号", "交接凭据", "离港申请时间", "离港回执时间", "到达回执时间",
        "靠泊确认时间", "实靠截止", "交接结果", "备注说明",
    ]
    REQUIRED_FIELDS = ["港口名称", "泊位编号", "前船"]
    STATUS_ORDER = [
        STATUS_PENDING_DEPARTURE, STATUS_WAITING_RECEIPT, STATUS_DEPARTED,
        STATUS_ARRIVED, STATUS_BERTHED, STATUS_DONE, STATUS_MISSED, STATUS_CANCELLED,
    ]
    ACTION_RULES = {
        "提交离港申请": STATUS_WAITING_RECEIPT,
        "确认离港回执": STATUS_DEPARTED,
        "提交到达回执": STATUS_ARRIVED,
        "确认靠泊": STATUS_BERTHED,
        "核对交接": STATUS_DONE,
        "标记失约": STATUS_MISSED,
        "撤销预约": STATUS_CANCELLED,
    }
    NEGATIVE_ACTIONS = ["标记失约"]
    TERMINAL_STATUSES = TERMINAL_STATUSES

    # ------------------------------------------------------------------ #
    # 登记：同一枚凭据只保留一条交接记录
    # ------------------------------------------------------------------ #
    def create_entry(self, values: dict[str, Any]) -> tuple[dict[str, Any] | None, list[str]] | tuple[dict[str, Any] | None, str]:
        missing = [
            field for field in self.REQUIRED_FIELDS
            if not str(values.get(field) or "").strip()
        ]
        if missing:
            return None, missing

        credential = str(values.get("交接凭据") or "").strip()
        if credential:
            existing = find_handover_by_credential(credential)
            if existing is not None:
                # 刷新/重试时返回原记录，不新建第二条时间线
                return existing, []

        rows = store.rows(self.MODULE)
        row: dict[str, Any] = {"id": max((int(item.get("id", 0)) for item in rows), default=0) + 1}
        row.update({field: values.get(field) for field in self.LIST_FIELDS})
        row["交接凭据"] = credential or build_credential(row["id"], row.get("泊位编号"))
        row["状态"] = self.STATUS_ORDER[0]
        row["status"] = self.STATUS_ORDER[0]
        row["pending"] = True
        row["abnormal"] = False
        row["events"] = []

        request_at = values.get("离港申请时间")
        if request_at:
            row["离港申请时间"] = format_time(request_at)
            row["status"] = STATUS_WAITING_RECEIPT
            append_event(row, EVENT_DEPARTURE_REQUEST, request_at, row["交接凭据"], "离港申请已提交，等待回执")
        if not row.get("实靠截止"):
            row["实靠截止"] = default_deadline(row.get("时段"), row.get("离港申请时间"))
        rows.append(row)
        return row, []

    # ------------------------------------------------------------------ #
    # 动作分派
    # ------------------------------------------------------------------ #
    def run_action(self, entry_id: int, action: str) -> tuple[dict[str, Any] | None, str]:
        row = self.get_entry(entry_id)
        if row is None:
            return None, f"{self.ENTITY} {entry_id} 不存在或已归档"
        credential = str(row.get("交接凭据") or "").strip()
        if action == "提交离港申请":
            return self.submit_departure_request(entry_id)
        if action == "确认离港回执":
            return self.confirm_departure_receipt(entry_id, credential)
        if action == "提交到达回执":
            return self.submit_arrival_receipt(entry_id, credential)
        if action == "确认靠泊":
            return self.confirm_berthing(entry_id, credential)
        if action == "核对交接":
            return self.reconcile_handover(entry_id)
        if action == "标记失约":
            return self.mark_missed(entry_id)
        if action == "撤销预约":
            return self.cancel_reservation(entry_id)
        return super().run_action(entry_id, action)

    # ------------------------------------------------------------------ #
    # 离港申请 / 离港回执
    # ------------------------------------------------------------------ #
    def submit_departure_request(self, entry_id: int, at: Any = None) -> tuple[dict[str, Any] | None, str]:
        row = self.get_entry(entry_id)
        if row is None:
            return None, f"{self.ENTITY} {entry_id} 不存在或已归档"
        status = row.get("status")
        if status in (STATUS_MISSED, STATUS_CANCELLED, STATUS_DONE):
            return None, f"交接已处于「{status}」，不能再提交离港申请"
        if row.get("离港申请时间"):
            return row, "离港申请已提交，仍在等待离港回执"
        request_at = at or now_time()
        row["离港申请时间"] = format_time(request_at)
        row["status"] = STATUS_WAITING_RECEIPT
        row["pending"] = True
        row["abnormal"] = False
        append_event(row, EVENT_DEPARTURE_REQUEST, request_at, row.get("交接凭据", ""), "离港申请已提交，等待回执")
        _sync_berth(row.get("交接凭据", ""), row, next_vessel=row.get("后船", ""))
        return row, "离港申请已提交，等待离港回执"

    def confirm_departure_receipt(
        self, entry_id: int, credential: str | None = None, at: Any = None,
    ) -> tuple[dict[str, Any] | None, str]:
        row = self.get_entry(entry_id)
        if row is None:
            return None, f"{self.ENTITY} {entry_id} 不存在或已归档"
        ok, msg = self._check_credential(row, credential)
        if not ok:
            return None, msg
        status = row.get("status")
        # 幂等：离港交接只确认一次，刷新后重试不再改时间、不追加事件
        if row.get("离港回执时间") and status in DEPARTURE_CONFIRMED_STATUSES:
            return row, "离港交接已确认，重复请求不再生效"
        if status in (STATUS_MISSED, STATUS_CANCELLED):
            return None, f"交接已处于「{status}」，不能确认离港回执"
        if status == STATUS_PENDING_DEPARTURE or not row.get("离港申请时间"):
            return None, "离港申请尚未提交，不能确认离港回执"
        receipt_at = at or now_time()
        request_at = parse_time(row.get("离港申请时间"))
        if request_at and parse_time(receipt_at) and parse_time(receipt_at) < request_at:
            return None, "离港回执时间早于离港申请时间，交接时间对不上"
        row["离港回执时间"] = format_time(receipt_at)
        row["status"] = STATUS_DEPARTED
        row["pending"] = True
        row["abnormal"] = False
        append_event(row, EVENT_DEPARTURE_RECEIPT, receipt_at, row.get("交接凭据", ""), "离港回执已确认，泊位可交接")
        # 到达回执此前已提交的，随离港交接完成一并生效
        if row.get("到达回执时间"):
            row["status"] = STATUS_ARRIVED
        _sync_berth(row.get("交接凭据", ""), row, next_vessel=row.get("后船", ""))
        return row, "离港交接已确认"

    # ------------------------------------------------------------------ #
    # 到达回执：可以先落时间线，但离港未交接前不推进到待靠泊
    # ------------------------------------------------------------------ #
    def submit_arrival_receipt(
        self, entry_id: int, credential: str | None = None, at: Any = None,
        next_vessel: str | None = None, next_voyage: str | None = None,
    ) -> tuple[dict[str, Any] | None, str]:
        row = self.get_entry(entry_id)
        if row is None:
            return None, f"{self.ENTITY} {entry_id} 不存在或已归档"
        ok, msg = self._check_credential(row, credential)
        if not ok:
            return None, msg
        status = row.get("status")
        if status in (STATUS_MISSED, STATUS_CANCELLED, STATUS_DONE):
            return None, f"交接已处于「{status}」，不能提交到达回执"
        # 到达回执允许补登下一船身份；同一凭据只留一条后船
        if next_vessel:
            if row.get("后船") and str(row["后船"]) != str(next_vessel):
                return None, f"该交接已登记后船 {row['后船']}，不能换成 {next_vessel}"
            row["后船"] = str(next_vessel)
        if next_voyage:
            if row.get("后船航次") and str(row["后船航次"]) != str(next_voyage):
                return None, f"该交接已登记后船航次 {row['后船航次']}，不能换成 {next_voyage}"
            row["后船航次"] = str(next_voyage)
        if row.get("到达回执时间"):
            return row, "到达回执已提交，无需重复提交"
        receipt_at = at or now_time()
        row["到达回执时间"] = format_time(receipt_at)
        append_event(row, EVENT_ARRIVAL_RECEIPT, receipt_at, row.get("交接凭据", ""), "后船到达回执已提交")
        if row.get("status") == STATUS_DEPARTED:
            row["status"] = STATUS_ARRIVED
            message = "到达回执已提交，等待靠泊确认"
        else:
            # 前船离港请求仍在等待：只记录到达，不放行后船实靠
            message = "到达回执已提交，前船离港交接仍未完成，暂不能实靠"
        _sync_berth(row.get("交接凭据", ""), row, next_vessel=row.get("后船", ""))
        return row, message

    # ------------------------------------------------------------------ #
    # 靠泊确认
    # ------------------------------------------------------------------ #
    def confirm_berthing(
        self, entry_id: int, credential: str | None = None, at: Any = None,
        deadline: Any = None,
    ) -> tuple[dict[str, Any] | None, str]:
        row = self.get_entry(entry_id)
        if row is None:
            return None, f"{self.ENTITY} {entry_id} 不存在或已归档"
        ok, msg = self._check_credential(row, credential)
        if not ok:
            return None, msg
        status = row.get("status")
        # 已办结/已失约的记录不能被另一笔记录改写成实际靠泊
        if status == STATUS_MISSED:
            return None, "该交接已失约，不能用已办结的记录直接改成实际靠泊"
        if status in (STATUS_DONE, STATUS_CANCELLED):
            return None, f"交接已处于「{status}」，不能确认靠泊"
        if status == STATUS_BERTHED and row.get("靠泊确认时间"):
            return row, "靠泊已确认，无需重复操作"
        if not row.get("离港回执时间") or status not in DEPARTURE_CONFIRMED_STATUSES:
            berth = str(row.get("泊位编号", ""))
            return None, f"未完成离港交接，泊位 {berth} 不能用于后船实靠"

        berth_at = at or now_time()
        deadline_dt = parse_time(deadline) or parse_time(row.get("实靠截止")) or parse_time(default_deadline(row.get("时段")))
        berth_dt = parse_time(berth_at)
        if deadline_dt and berth_dt and berth_dt > deadline_dt:
            row["status"] = STATUS_MISSED
            row["pending"] = False
            row["abnormal"] = True
            row["交接结果"] = "错过实靠截止，已失约"
            append_event(row, EVENT_MISSED, berth_at, row.get("交接凭据", ""), "超过实靠截止，交接失约")
            _sync_berth(row.get("交接凭据", ""), row, status="已失约", next_vessel=row.get("后船", ""))
            return None, f"已超过实靠截止 {format_time(deadline_dt)}，该泊位安排失约"

        if not row.get("到达回执时间"):
            # 实靠本身也视作到达回执
            row["到达回执时间"] = format_time(berth_at)
            append_event(row, EVENT_ARRIVAL_RECEIPT, berth_at, row.get("交接凭据", ""), "随靠泊一并提交到达回执")

        # 同一泊位同一时段只允许一条生效靠泊记录
        conflict = conflicting_berthing(row)
        if conflict is not None:
            return None, (
                f"泊位 {row.get('泊位编号', '')} 在时段 {row.get('时段', '')} "
                f"已有生效靠泊记录（交接 {conflict.get('id')}），不能重复靠泊"
            )

        row["靠泊确认时间"] = format_time(berth_at)
        row["status"] = STATUS_BERTHED
        row["pending"] = True
        row["abnormal"] = False
        row["交接结果"] = "后船已实靠，待值班员核对交接时间"
        append_event(row, EVENT_BERTHING, berth_at, row.get("交接凭据", ""), f"后船 {row.get('后船', '')} 已靠泊")
        _sync_berth(row.get("交接凭据", ""), row, status="已靠泊", next_vessel=row.get("后船", ""))
        return row, "靠泊已确认"

    # ------------------------------------------------------------------ #
    # 值班员核对交接时间
    # ------------------------------------------------------------------ #
    def reconcile_handover(self, entry_id: int) -> tuple[dict[str, Any] | None, str]:
        row = self.get_entry(entry_id)
        if row is None:
            return None, f"{self.ENTITY} {entry_id} 不存在或已归档"
        if row.get("status") == STATUS_DONE:
            return row, "交接已核对完成，无需重复核对"
        if row.get("status") in (STATUS_MISSED, STATUS_CANCELLED):
            return None, f"交接已处于「{row.get('status')}」，无法核对"
        departure = parse_time(row.get("离港回执时间"))
        berthing = parse_time(row.get("靠泊确认时间"))
        if departure is None or berthing is None:
            return None, "离港回执与后船靠泊结果尚未齐全，不能核对交接"
        if berthing < departure:
            return None, "后船靠泊时间早于前船离港回执时间，交接时间对不上"
        slot_day = slot_date(row.get("时段"))
        if slot_day and (departure.date() != slot_day or berthing.date() != slot_day):
            return None, "离港回执与靠泊结果不在同一交接时段，交接时间对不上"
        if slot_day is None and departure.date() != berthing.date():
            return None, "离港回执与靠泊结果不在同一天，交接时间对不上"
        row["status"] = STATUS_DONE
        row["pending"] = False
        row["abnormal"] = False
        row["交接结果"] = "离港回执与靠泊结果一致"
        append_event(
            row, EVENT_RECONCILE, now_time(), row.get("交接凭据", ""),
            f"离港回执 {format_time(departure)} / 靠泊 {format_time(berthing)} 核对一致",
        )
        _sync_berth(row.get("交接凭据", ""), row, next_vessel=row.get("后船", ""))
        return row, "交接时间核对一致，已完成"

    # ------------------------------------------------------------------ #
    # 失约 / 撤销预约
    # ------------------------------------------------------------------ #
    def mark_missed(self, entry_id: int, at: Any = None) -> tuple[dict[str, Any] | None, str]:
        row = self.get_entry(entry_id)
        if row is None:
            return None, f"{self.ENTITY} {entry_id} 不存在或已归档"
        if row.get("靠泊确认时间") or row.get("status") == STATUS_BERTHED:
            return None, "后船已经实靠，不能标记失约"
        if row.get("status") == STATUS_MISSED:
            return row, "交接已标记失约，无需重复操作"
        if row.get("status") in (STATUS_DONE, STATUS_CANCELLED):
            return None, f"交接已处于「{row.get('status')}」，不能标记失约"
        missed_at = at or now_time()
        row["status"] = STATUS_MISSED
        row["pending"] = False
        row["abnormal"] = True
        row["交接结果"] = "错过实靠截止，已失约"
        append_event(row, EVENT_MISSED, missed_at, row.get("交接凭据", ""), "标记失约，预约等待代理撤销")
        _sync_berth(row.get("交接凭据", ""), row, status="已失约", next_vessel=row.get("后船", ""))
        return row, "已标记失约"

    def cancel_reservation(self, entry_id: int, at: Any = None) -> tuple[dict[str, Any] | None, str]:
        row = self.get_entry(entry_id)
        if row is None:
            return None, f"{self.ENTITY} {entry_id} 不存在或已归档"
        status = row.get("status")
        if status == STATUS_BERTHED:
            return None, "后船已经实靠，不能撤销预约"
        if status == STATUS_DONE:
            return None, "交接已完成，不能撤销预约"
        if status == STATUS_CANCELLED:
            return row, "预约已撤销，无需重复操作"
        cancel_at = at or now_time()
        was_missed = status == STATUS_MISSED
        row["status"] = STATUS_MISSED if was_missed else STATUS_CANCELLED
        row["pending"] = False
        row["abnormal"] = was_missed
        row["交接结果"] = "错过实靠截止，预约已撤销" if was_missed else "预约已撤销，候补可办理"
        append_event(row, EVENT_CANCEL, cancel_at, row.get("交接凭据", ""), row["交接结果"])
        _sync_berth(row.get("交接凭据", ""), row, status="已取消", next_vessel=row.get("后船", ""))
        return row, row["交接结果"]

    # ------------------------------------------------------------------ #
    # 工具
    # ------------------------------------------------------------------ #
    def timeline(self, entry_id: int) -> dict[str, Any] | None:
        row = self.get_entry(entry_id)
        if row is None:
            return None
        return {
            "handover": row,
            "events": sorted(row.get("events", []), key=lambda item: int(item.get("seq", 0))),
        }

    def _check_credential(self, row: dict[str, Any], credential: str | None) -> tuple[bool, str]:
        expected = str(row.get("交接凭据") or "").strip()
        provided = str(credential or "").strip()
        if not expected:
            return False, "该交接记录缺少泊位交接凭据"
        if not provided:
            # 在交接时间线上办理时沿用记录上留存的凭据；显式传入的凭据必须匹配
            provided = expected
        if provided != expected:
            return False, "泊位交接凭据不匹配，不能确认本次交接"
        return True, ""
