"""泊位交接业务规则测试：凭据、幂等、离港顺序、失约与候补。"""
from __future__ import annotations

import pytest

from app.services.berth import BerthService
from app.services.berth_handover import (
    BerthHandoverService,
    build_credential,
    find_handover_by_credential,
    parse_time,
    slots_overlap,
)
from app.services.port_call import PortCallService
from app.store import Store, store


@pytest.fixture(autouse=True)
def _reset_store():
    """每个用例都从同一份种子数据出发，避免事件列表互相污染。"""
    fresh = Store()
    store._tables = fresh._tables
    yield


def _make_port_call(berth="K9", slot="2026-11-28 08:00-10:00", eta="2026-11-28 08:00", voyage=3):
    service = PortCallService()
    entry, missing = service.create_entry({
        "航次编号": voyage, "挂靠港口": "上海港", "预计到港": eta,
        "泊位编号": berth, "泊位时段": slot,
    })
    assert entry is not None, missing
    return entry


def _declare(entry, at="2026-11-28 07:30"):
    result, message = PortCallService()._declare_departure(entry, at)
    assert result is not None, message
    handover = find_handover_by_credential(result["泊位交接凭据"])
    return handover


class TestCredential:
    def test_credential_persisted_on_port_call_and_handover(self):
        entry = _make_port_call()
        handover = _declare(entry)
        credential = handover["交接凭据"]
        assert credential == build_credential(entry["id"], "K9")
        assert entry["泊位交接凭据"] == credential
        # 刷新后凭同一枚凭据能找回同一条交接
        assert find_handover_by_credential(credential) is handover

    def test_redelivery_of_departure_reuses_same_handover(self):
        entry = _make_port_call()
        handover = _declare(entry)
        again = _declare(entry)
        assert again["id"] == handover["id"]
        assert len([r for r in store.rows("berth_handover")
                    if r["交接凭据"] == handover["交接凭据"]]) == 1

    def test_wrong_credential_rejected(self):
        entry = _make_port_call()
        handover = _declare(entry)
        service = BerthHandoverService()
        result, message = service.confirm_departure_receipt(handover["id"], "BH-9999-K9", "2026-11-28 08:00")
        assert result is None
        assert "不匹配" in message


class TestDepartureReceiptIdempotency:
    def test_receipt_confirmed_once_after_refresh(self):
        entry = _make_port_call()
        handover = _declare(entry)
        credential = handover["交接凭据"]
        service = BerthHandoverService()

        first, _ = service.confirm_departure_receipt(handover["id"], credential, "2026-11-28 07:45")
        assert first is not None
        confirmed_at = first["离港回执时间"]
        event_count = len(first["events"])

        # 刷新后重试：不改时间、不追加事件、仍返回同一条
        second, message = service.confirm_departure_receipt(handover["id"], credential, "2026-11-28 09:00")
        assert second is not None
        assert second["离港回执时间"] == confirmed_at
        assert len(second["events"]) == event_count
        assert "重复" in message

    def test_receipt_before_request_rejected(self):
        entry = _make_port_call()
        handover = _declare(entry, at="2026-11-28 08:30")
        service = BerthHandoverService()
        result, message = service.confirm_departure_receipt(
            handover["id"], handover["交接凭据"], "2026-11-28 08:00")
        assert result is None
        assert "早于" in message


class TestNextVesselBlockedUntilDeparture:
    def _waiting(self):
        entry = _make_port_call()
        handover = _declare(entry)
        return entry, handover

    def test_arrival_receipt_recorded_without_advancing(self):
        _entry, handover = self._waiting()
        service = BerthHandoverService()
        result, message = service.submit_arrival_receipt(
            handover["id"], handover["交接凭据"], "2026-11-28 08:10", "远洋二号")
        assert result is not None
        assert result["status"] == "等待离港回执"
        assert result["后船"] == "远洋二号"
        assert result["到达回执时间"]
        assert "暂不能实靠" in message

    def test_berthing_blocked_while_waiting(self):
        _entry, handover = self._waiting()
        service = BerthHandoverService()
        result, message = service.confirm_berthing(
            handover["id"], handover["交接凭据"], "2026-11-28 08:20")
        assert result is None
        assert "未完成离港交接" in message

    def test_berthing_allowed_after_receipt(self):
        _entry, handover = self._waiting()
        service = BerthHandoverService()
        service.submit_arrival_receipt(
            handover["id"], handover["交接凭据"], "2026-11-28 08:10", "远洋二号")
        service.confirm_departure_receipt(handover["id"], handover["交接凭据"], "2026-11-28 08:15")
        result, message = service.confirm_berthing(
            handover["id"], handover["交接凭据"], "2026-11-28 08:25")
        assert result is not None, message
        assert result["status"] == "靠泊已确认"


class TestNextVesselRequiresCredential:
    def test_berth_without_credential_rejected(self):
        service = BerthService()
        entry, missing = service.create_entry({
            "港口名称": "上海港", "泊位编号": "K9", "靠泊船舶": "后船B",
            "计划靠泊": "2026-11-28 09:00-11:00",
        })
        assert entry is not None, missing
        result, message = service.confirm_berthing(entry["id"], "")
        assert result is None
        assert "凭据" in message

    def test_berth_with_credential_succeeds_and_syncs(self):
        port_call = _make_port_call()
        handover = _declare(port_call)
        service = BerthHandoverService()
        service.confirm_departure_receipt(handover["id"], handover["交接凭据"], "2026-11-28 07:45")

        berth_service = BerthService()
        berth, missing = berth_service.create_entry({
            "港口名称": "上海港", "泊位编号": "K9", "靠泊船舶": "后船B",
            "计划靠泊": "2026-11-28 09:00-11:00",
        })
        assert berth is not None, missing
        result, message = berth_service.confirm_berthing(
            berth["id"], handover["交接凭据"], "2026-11-28 09:10")
        assert result is not None, message
        assert result["实际靠泊"]
        assert result["status"] == "已确认"


class TestSingleEffectiveBerthing:
    def test_second_berth_same_slot_rejected(self):
        service = BerthService()
        first, _ = service.create_entry({
            "港口名称": "上海港", "泊位编号": "K9", "靠泊船舶": "船A",
            "计划靠泊": "2026-11-28 09:00-11:00",
        })
        assert first is not None
        second, message = service.create_entry({
            "港口名称": "上海港", "泊位编号": "K9", "靠泊船舶": "船B",
            "计划靠泊": "2026-11-28 10:00-12:00",
        })
        assert second is None
        assert "已有生效" in message

    def test_only_one_active_berthing_record(self):
        port_call = _make_port_call()
        handover = _declare(port_call)
        credential = handover["交接凭据"]
        service = BerthHandoverService()
        service.confirm_departure_receipt(handover["id"], credential, "2026-11-28 07:45")

        berth_service = BerthService()
        berth, _ = berth_service.create_entry({
            "港口名称": "上海港", "泊位编号": "K9", "靠泊船舶": "后船B",
            "计划靠泊": "2026-11-28 09:00-11:00", "交接凭据": credential,
        })
        berth_service.confirm_berthing(berth["id"], credential, "2026-11-28 09:10")
        berth_service.confirm_berthing(berth["id"], credential, "2026-11-28 09:20")

        active = [
            row for row in store.rows("berth")
            if row.get("泊位编号") == "K9" and row.get("实际靠泊")
            and row.get("status") not in ("已失约", "已取消")
        ]
        assert len(active) == 1


class TestMissedDeadlineAndStandby:
    def _ready_handover(self, slot="2026-11-28 09:00-11:00"):
        port_call = _make_port_call(slot=slot, eta="2026-11-28 09:00")
        handover = _declare(port_call, at="2026-11-28 08:00")
        service = BerthHandoverService()
        service.confirm_departure_receipt(handover["id"], handover["交接凭据"], "2026-11-28 08:30")
        return port_call, handover

    def test_late_berthing_marks_missed(self):
        _port_call, handover = self._ready_handover()
        service = BerthHandoverService()
        result, message = service.confirm_berthing(
            handover["id"], handover["交接凭据"], "2026-11-28 11:00")
        assert result is None
        assert "失约" in message
        assert handover["status"] == "已失约"

    def test_agent_cancels_reservation_for_third_vessel(self):
        port_call, handover = self._ready_handover()
        service = BerthHandoverService()
        service.confirm_berthing(handover["id"], handover["交接凭据"], "2026-11-28 11:00")

        # 代理在原挂靠撤销预约
        result, message = PortCallService()._cancel_reservation(port_call, "2026-11-28 11:05")
        assert result is not None, message
        assert handover["status"] == "已失约"

        # 同一泊位同一时段可以被第三船重新预约
        berth_service = BerthService()
        third, message = berth_service.create_entry({
            "港口名称": "上海港", "泊位编号": "K9", "靠泊船舶": "第三船C",
            "计划靠泊": "2026-11-28 09:00-11:00",
        })
        assert third is not None, message

    def test_completed_record_cannot_backfill_missed(self):
        _port_call, handover = self._ready_handover()
        service = BerthHandoverService()
        service.confirm_berthing(handover["id"], handover["交接凭据"], "2026-11-28 11:00")
        assert handover["status"] == "已失约"
        result, message = service.confirm_berthing(
            handover["id"], handover["交接凭据"], "2026-11-28 11:10")
        assert result is None
        assert "失约" in message

    def test_completed_handover_credential_cannot_be_reused(self):
        port_call = _make_port_call()
        handover = _declare(port_call, at="2026-11-28 07:00")
        service = BerthHandoverService()
        service.confirm_departure_receipt(handover["id"], handover["交接凭据"], "2026-11-28 07:10")
        service.submit_arrival_receipt(handover["id"], handover["交接凭据"], "2026-11-28 07:20", "后船B")
        service.confirm_berthing(handover["id"], handover["交接凭据"], "2026-11-28 07:30")
        service.reconcile_handover(handover["id"])
        assert handover["status"] == "已完成"

        berth_service = BerthService()
        berth, _ = berth_service.create_entry({
            "港口名称": "上海港", "泊位编号": "K9", "靠泊船舶": "抢位船D",
            "计划靠泊": "2026-11-28 12:00-14:00",
        })
        result, message = berth_service.confirm_berthing(
            berth["id"], handover["交接凭据"], "2026-11-28 12:10")
        assert result is None
        assert "已完成" in message or "不能" in message


class TestReconcileTimeline:
    def test_reconcile_requires_both_results(self):
        port_call = _make_port_call()
        handover = _declare(port_call)
        service = BerthHandoverService()
        result, message = service.reconcile_handover(handover["id"])
        assert result is None
        assert "尚未齐全" in message

    def test_timeline_orders_events(self):
        port_call = _make_port_call()
        handover = _declare(port_call, at="2026-11-28 07:00")
        credential = handover["交接凭据"]
        service = BerthHandoverService()
        service.submit_arrival_receipt(handover["id"], credential, "2026-11-28 07:40", "后船B")
        service.confirm_departure_receipt(handover["id"], credential, "2026-11-28 07:20")
        service.confirm_berthing(handover["id"], credential, "2026-11-28 08:00")
        result, message = service.reconcile_handover(handover["id"])
        assert result is not None, message

        types = [event["类型"] for event in result["events"]]
        assert types == ["离港申请", "到达回执", "离港回执", "靠泊确认", "交接核对"]
        assert [event["seq"] for event in result["events"]] == [1, 2, 3, 4, 5]

    def test_reconcile_rejects_berthing_before_departure(self):
        port_call = _make_port_call()
        handover = _declare(port_call, at="2026-11-28 08:00")
        credential = handover["交接凭据"]
        service = BerthHandoverService()
        service.confirm_departure_receipt(handover["id"], credential, "2026-11-28 09:30")
        service.submit_arrival_receipt(handover["id"], credential, "2026-11-28 09:00")
        service.confirm_berthing(handover["id"], credential, "2026-11-28 09:10")
        result, message = service.reconcile_handover(handover["id"])
        assert result is None
        assert "早于" in message


class TestTimeHelpers:
    def test_slots_overlap_same_day(self):
        assert slots_overlap("2026-11-28 09:00-11:00", "2026-11-28 10:00-12:00")
        assert not slots_overlap("2026-11-28 09:00-11:00", "2026-11-28 11:30-12:00")
        assert not slots_overlap("2026-11-28 09:00-11:00", "2026-11-29 09:00-11:00")

    def test_parse_partial_time(self):
        assert parse_time("2026-11-28 10:20") is not None
        assert parse_time("10:20") is not None
        assert parse_time("") is None

    def test_default_deadline_after_morning(self):
        from app.services.berth_handover import default_deadline

        assert default_deadline("2026-11-28 08:00-10:00") == "2026-11-28T10:20:00"
        assert default_deadline("2026-11-28 12:00-14:00") == "2026-11-28T12:00:00"

    def test_seed_uses_same_credential_for_k5(self):
        handover = find_handover_by_credential("BH-0900-K5")
        assert handover is not None
        assert handover["泊位编号"] == "K5"
        assert handover["status"] == "等待离港回执"
        # 同一凭据可以在刷新后从挂靠记录找回
        port_call = store.find("port_call", 900)
        assert port_call["泊位交接凭据"] == handover["交接凭据"]
