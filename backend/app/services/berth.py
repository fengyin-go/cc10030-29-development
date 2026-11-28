"""泊位安排领域服务：下一船靠泊必须凭港口挂靠产生的泊位交接凭据确认。"""
from __future__ import annotations

from typing import Any

from app.services.base import BaseModuleService
from app.services.berth_handover import (
    BerthHandoverService,
    find_handover_by_credential,
    handover_slot,
    slot_date,
    slots_overlap,
)
from app.store import store


class BerthService(BaseModuleService):
    MODULE = "berth"
    ENTITY = "泊位安排"
    OPERATION_TERM = "确认泊位"
    LIST_FIELDS = [
        "港口名称", "泊位编号", "靠泊船舶", "航次编号", "计划靠泊", "计划离泊",
        "实际靠泊", "实际离泊", "交接凭据", "交接状态", "备注说明",
    ]
    REQUIRED_FIELDS = ["港口名称", "泊位编号", "靠泊船舶"]
    STATUS_ORDER = ["草稿", "待确认", "已确认", "已完成", "已失约", "已取消"]
    ACTION_RULES = {
        "确认泊位": "已确认",
        "确认靠泊": "已确认",
        "调整时间": "待确认",
        "标记完成": "已完成",
        "撤销预约": "已取消",
    }
    NEGATIVE_ACTIONS = []
    TERMINAL_STATUSES = ["已完成", "已失约", "已取消"]

    def create_entry(self, values: dict[str, Any]) -> tuple[dict[str, Any] | None, list[str]] | tuple[dict[str, Any] | None, str]:
        # 同一泊位同一时段只允许一条生效的泊位安排；已失约/已取消的不占时段
        slot = values.get("计划靠泊") or ""
        if slot:
            for row in store.rows(self.MODULE):
                if str(row.get("泊位编号", "")).strip() != str(values.get("泊位编号", "")).strip():
                    continue
                if str(row.get("港口名称", "")).strip() != str(values.get("港口名称", "")).strip():
                    continue
                existing_slot = row.get("计划靠泊") or ""
                if not existing_slot or not slots_overlap(existing_slot, slot):
                    continue
                if row.get("status") in ("已失约", "已取消"):
                    continue
                return None, f"泊位 {values.get('泊位编号')} 在时段 {slot} 已有生效泊位安排"
        return super().create_entry(values)

    def run_action(self, entry_id: int, action: str) -> tuple[dict[str, Any] | None, str]:
        # 不带凭据的通用调用走旧动作；靠泊动作必须有港口挂靠签发的凭据
        if action in ("确认靠泊", "确认泊位"):
            return None, "下一船靠泊必须凭港口挂靠产生的泊位交接凭据"
        return super().run_action(entry_id, action)

    def run_action_with_payload(
        self, entry_id: int, action: str, payload: Any,
    ) -> tuple[dict[str, Any] | None, str]:
        credential = str(getattr(payload, "credential", None) or "").strip()
        occurred_at = getattr(payload, "occurred_at", None)
        deadline = getattr(payload, "deadline", None)

        if action in ("确认靠泊", "确认泊位"):
            # 下一船只能凭港口挂靠的泊位交接凭据确认靠泊
            return self.confirm_berthing(entry_id, credential, occurred_at, deadline)
        if action == "撤销预约":
            return self.cancel_berth(entry_id, occurred_at)
        return super().run_action(entry_id, action)

    # ------------------------------------------------------------------ #
    def confirm_berthing(
        self, entry_id: int, credential: str, occurred_at: Any = None, deadline: Any = None,
    ) -> tuple[dict[str, Any] | None, str]:
        berth = self.get_entry(entry_id)
        if berth is None:
            return None, f"{self.ENTITY} {entry_id} 不存在或已归档"
        if not credential:
            credential = str(berth.get("交接凭据") or "").strip()
        if not credential:
            return None, "下一船靠泊必须凭港口挂靠产生的泊位交接凭据"
        handover = find_handover_by_credential(credential)
        if handover is None:
            return None, f"泊位交接凭据 {credential} 不存在或与港口挂靠不匹配"
        if berth.get("status") == "已失约" or str(berth.get("交接状态") or "") == "已失约":
            return None, "该泊位安排已失约，不能用其他已办结的记录改成实际靠泊"
        # 凭据必须是这条泊位安排自己的交接，不能用上一船已办结的凭据顶替
        if str(handover.get("status") or "") in ("已完成", "已撤销"):
            return None, f"凭据对应交接已处于「{handover.get('status')}」，不能用于新的靠泊"
        if str(berth.get("交接凭据") or "").strip() and str(berth["交接凭据"]).strip() != credential:
            return None, "泊位交接凭据与这条泊位安排已登记的凭据不一致"
        # 凭据必须对得上这条泊位安排（港口/泊位/交接日/后船任一不一致都拒绝）
        if not self._credential_matches(berth, handover):
            return None, "泊位交接凭据与当前泊位安排不一致，不能确认靠泊"
        if berth.get("status") in ("已取消",):
            return None, "泊位安排已撤销预约，不能确认靠泊"
        # 同一时段同一泊位只允许一条生效靠泊记录
        conflict = self._conflicting_berth(berth)
        if conflict is not None:
            return None, (
                f"泊位 {berth.get('泊位编号', '')} 在时段 {berth.get('计划靠泊', '')} "
                f"已有生效靠泊记录（泊位安排 {conflict.get('id')}）"
            )
        # 交接上还没有登记后船时，把这条泊位安排的船作为后船绑定进去
        if not str(handover.get("后船") or "").strip():
            handover["后船"] = str(berth.get("靠泊船舶") or "")
        handover_service = BerthHandoverService()
        result, message = handover_service.confirm_berthing(
            handover["id"], credential, occurred_at, deadline,
        )
        if result is None:
            return None, message
        berth["交接凭据"] = credential
        berth["交接状态"] = result.get("交接结果") or "靠泊已确认"
        berth["实际靠泊"] = result.get("靠泊确认时间") or berth.get("实际靠泊")
        berth["靠泊船舶"] = result.get("后船") or berth.get("靠泊船舶")
        berth["status"] = "已确认"
        berth["pending"] = True
        berth["abnormal"] = False
        return berth, message

    def _conflicting_berth(self, berth: dict[str, Any]) -> dict[str, Any] | None:
        for other in store.rows(self.MODULE):
            if other is berth or int(other.get("id", 0)) == int(berth.get("id", -1)):
                continue
            if other.get("status") in ("已失约", "已取消"):
                continue
            if not other.get("实际靠泊") or str(other.get("实际靠泊")).strip() in ("", "—"):
                continue
            if str(other.get("泊位编号", "")).strip() != str(berth.get("泊位编号", "")).strip():
                continue
            if str(other.get("港口名称", "")).strip() != str(berth.get("港口名称", "")).strip():
                continue
            if slots_overlap(other.get("计划靠泊") or "", berth.get("计划靠泊") or ""):
                return other
        return None

    def _credential_matches(self, berth: dict[str, Any], handover: dict[str, Any]) -> bool:
        # 泊位安排上登记的凭据必须与凭据自身一致（若两条记录都已绑定）
        berth_credential = str(berth.get("交接凭据") or "").strip()
        if berth_credential and berth_credential != str(handover.get("交接凭据", "")).strip():
            return False
        if berth.get("泊位编号") and handover.get("泊位编号"):
            if str(berth["泊位编号"]).strip() != str(handover["泊位编号"]).strip():
                return False
        if berth.get("港口名称") and handover.get("港口名称"):
            if str(berth["港口名称"]).strip() != str(handover["港口名称"]).strip():
                return False
        # 交接已登记后船时，必须是这条泊位安排上的船，不能张冠李戴
        handover_vessel = str(handover.get("后船") or "").strip()
        berth_vessel = str(berth.get("靠泊船舶") or "").strip()
        if handover_vessel and berth_vessel and handover_vessel != berth_vessel:
            return False
        berth_slot = berth.get("计划靠泊") or ""
        handover_window = handover_slot(handover)
        if berth_slot and handover_window:
            # 前船离港与后船靠泊应在同一交接日；跨日凭据不能拿来确认
            berth_day = slot_date(berth_slot)
            handover_day = slot_date(handover_window)
            if berth_day and handover_day and berth_day != handover_day:
                return False
        return True

    def cancel_berth(self, entry_id: int, at: Any = None) -> tuple[dict[str, Any] | None, str]:
        berth = self.get_entry(entry_id)
        if berth is None:
            return None, f"{self.ENTITY} {entry_id} 不存在或已归档"
        if berth.get("实际靠泊"):
            return None, "该泊位安排已经实际靠泊，不能撤销预约"
        handover = find_handover_by_credential(berth.get("交接凭据") or "")
        if handover is not None:
            result, message = BerthHandoverService().cancel_reservation(handover["id"], at)
            if result is None:
                return None, message
        berth["status"] = "已取消"
        berth["pending"] = False
        berth["交接状态"] = "预约已撤销"
        return berth, "预约已撤销，泊位可释放给候补"

    def list_by_credential(self, credential: str) -> list[dict[str, Any]]:
        expected = str(credential or "").strip()
        return [
            row for row in store.rows(self.MODULE)
            if str(row.get("交接凭据", "")).strip() == expected
        ]
