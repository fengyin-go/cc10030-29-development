"""港口挂靠领域服务：跨模块业务链路（航次→挂靠、挂靠→通关、挂靠→泊位交接）校验。

港口挂靠是泊位交接凭据的签发点：申报离港时生成凭据并写入挂靠记录，
后续离港重试、后船靠泊、失约撤销都必须凭这枚留存下来的凭据办理。
"""
from __future__ import annotations

from typing import Any

from app.services.base import BaseModuleService
from app.services.cross_module import port_call_in_sequence, voyage_exists

HANDOVER_DEPARTURE_ACTIONS = ("确认离港回执", "提交到达回执", "确认靠泊")
HANDOVER_CANCEL_ACTION = "撤销预约"


class _EmptyPayload:
    """无附加参数时给动作方法一个统一的空载荷。"""

    credential = None
    occurred_at = None
    deadline = None


class PortCallService(BaseModuleService):
    MODULE = "port_call"
    ENTITY = "挂靠记录"
    OPERATION_TERM = "确认挂靠"
    LIST_FIELDS = [
        "航次编号", "挂靠港口", "预计到港", "实际到港", "离港时间", "停留原因",
        "代理人员", "泊位编号", "泊位时段", "泊位交接凭据", "泊位交接状态", "备注说明",
    ]
    REQUIRED_FIELDS = ["航次编号", "挂靠港口", "预计到港"]
    STATUS_ORDER = ["草稿", "待确认", "已确认", "已离港"]
    ACTION_RULES = {
        "确认挂靠": "已确认",
        "延长停留": "待确认",
        "申报离港": "已离港",
        "确认离港回执": "已离港",
        "提交到达回执": "已离港",
        "确认靠泊": "已离港",
        "撤销预约": "已离港",
    }
    NEGATIVE_ACTIONS = []

    def create_entry(self, values: dict[str, Any]) -> tuple[dict[str, Any] | None, list[str]] | tuple[dict[str, Any] | None, str]:
        # 跨模块校验必须在创建条目之前执行，避免自身条目影响顺序判断

        # 跨模块校验：航次必须存在
        voyage_id = values.get("航次编号", "")
        if voyage_id:
            ok, msg = voyage_exists(voyage_id)
            if not ok:
                return None, f"挂靠登记失败：{msg}"

        # 跨模块校验：前一个挂靠必须已离港
        if voyage_id:
            ok, msg = port_call_in_sequence(voyage_id)
            if not ok:
                return None, f"挂靠登记失败：{msg}"

        # 基础必填校验和创建
        entry, missing = super().create_entry(values)
        if entry is None:
            return None, missing
        return entry, []

    # ------------------------------------------------------------------ #
    def run_action(self, entry_id: int, action: str) -> tuple[dict[str, Any] | None, str]:
        return self.run_action_with_payload(entry_id, action, _EmptyPayload())

    def run_action_with_payload(
        self, entry_id: int, action: str, payload: Any,
    ) -> tuple[dict[str, Any] | None, str]:
        entry = self.get_entry(entry_id)
        if entry is None:
            return None, f"{self.ENTITY} {entry_id} 不存在或已归档"
        occurred_at = getattr(payload, "occurred_at", None)
        if action == "申报离港":
            return self._declare_departure(entry, occurred_at)
        if action in HANDOVER_DEPARTURE_ACTIONS:
            return self._departure_receipt(entry, action, occurred_at, payload)
        if action == HANDOVER_CANCEL_ACTION:
            return self._cancel_reservation(entry, occurred_at)
        return super().run_action(entry_id, action)

    # ------------------------------------------------------------------ #
    def _declare_departure(
        self, entry: dict[str, Any], at: Any = None,
    ) -> tuple[dict[str, Any] | None, str]:
        from app.services.berth_handover import ensure_handover_for_port_call

        handover, msg = ensure_handover_for_port_call(entry, at)
        if handover is None:
            return None, f"申报离港失败：{msg}"
        result, action_msg = super().run_action(entry["id"], "申报离港")
        if result is not None:
            result["泊位交接凭据"] = handover["交接凭据"]
            result["泊位交接编号"] = handover["id"]
            result["泊位交接状态"] = handover.get("status", "")
            entry["泊位交接凭据"] = handover["交接凭据"]
            entry["泊位交接状态"] = handover.get("status", "")
        return result, f"{action_msg}，泊位交接凭据 {handover['交接凭据']}"

    def _departure_receipt(
        self, entry: dict[str, Any], action: str, at: Any = None, payload: Any = None,
    ) -> tuple[dict[str, Any] | None, str]:
        from app.services.berth_handover import BerthHandoverService, find_handover_by_port_call

        handover = find_handover_by_port_call(entry.get("id"))
        if handover is None:
            return None, "该挂靠尚未申报离港，没有可确认的泊位交接凭据"
        credential = str(getattr(payload, "credential", None) or handover.get("交接凭据") or "").strip()
        next_vessel = getattr(payload, "next_vessel", None)
        next_voyage = getattr(payload, "next_voyage", None)
        service = BerthHandoverService()
        if action == "确认离港回执":
            result, message = service.confirm_departure_receipt(handover["id"], credential, at)
        elif action == "提交到达回执":
            result, message = service.submit_arrival_receipt(
                handover["id"], credential, at, next_vessel, next_voyage)
        else:
            result, message = service.confirm_berthing(handover["id"], credential, at)
        if result is None:
            return None, message
        entry["泊位交接凭据"] = credential
        entry["泊位交接状态"] = result.get("交接结果") or result.get("status", "")
        return entry, message

    def _cancel_reservation(
        self, entry: dict[str, Any], at: Any = None,
    ) -> tuple[dict[str, Any] | None, str]:
        from app.services.berth_handover import BerthHandoverService, find_handover_by_port_call

        handover = find_handover_by_port_call(entry.get("id"))
        if handover is None:
            # 没生成交接时，直接从挂靠释放泊位预约
            entry["泊位交接状态"] = "预约已撤销"
            entry["备注说明"] = (str(entry.get("备注说明") or "") + "；代理已撤销泊位预约").strip("；")
            return entry, "预约已撤销，泊位可释放给候补"
        result, message = BerthHandoverService().cancel_reservation(handover["id"], at)
        if result is None:
            return None, message
        entry["泊位交接状态"] = result.get("交接结果") or "预约已撤销"
        entry["泊位交接凭据"] = result.get("交接凭据", "")
        return entry, message
