"""统一资源接口：查询、导出、登记和动作按模块 key 分派到领域服务。"""
from __future__ import annotations

import csv
import io
from typing import Any

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import StreamingResponse

from app.schemas import ActionPayload, ActionResult, EntryPayload, PageResult
from app.services import service_for

router = APIRouter(prefix="/api", tags=["业务资源"])


def require_service(module: str):
    service = service_for(module)
    if service is None:
        raise HTTPException(status_code=404, detail=f"未知业务模块：{module}")
    return service


@router.get("/{module}", response_model=PageResult[dict])
def list_entries(
    module: str,
    request: Request,
    keyword: str | None = Query(default=None),
    status: str | None = Query(default=None),
    page: int = Query(default=1, ge=1),
    size: int = Query(default=20, ge=1, le=200),
) -> PageResult[dict]:
    service = require_service(module)
    filters = {
        key: value.strip()
        for key, value in request.query_params.items()
        if key in service.LIST_FIELDS and value.strip()
    }
    items, total = service.list_entries(
        filters=filters, keyword=keyword, status=status, page=page, size=size)
    return PageResult(items=items, total=total, page=page, size=size)


@router.get("/{module}/export")
def export_entries(
    module: str,
    request: Request,
    keyword: str | None = Query(default=None),
    status: str | None = Query(default=None),
) -> StreamingResponse:
    service = require_service(module)
    filters = {
        key: value.strip()
        for key, value in request.query_params.items()
        if key in service.LIST_FIELDS and value.strip()
    }
    items, _ = service.list_entries(
        filters=filters, keyword=keyword, status=status, page=1, size=1_000_000)
    output = io.StringIO()
    output.write("\ufeff")
    writer = csv.writer(output, lineterminator="\n")
    writer.writerow(["id", *service.LIST_FIELDS, "status"])
    for item in items:
        values = [item.get("id"), *(item.get(field, "") for field in service.LIST_FIELDS),
                  item.get("status", "")]
        writer.writerow([
            "'" + str(value) if str(value or "").startswith(("=", "+", "-", "@")) else value
            for value in values
        ])
    return StreamingResponse(
        iter([output.getvalue()]), media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{module}.csv"'},
    )


@router.get("/berth_handover/by-credential/{credential}", response_model=dict)
def get_handover_by_credential(credential: str) -> dict[str, Any]:
    """凭港口挂靠产生的泊位交接凭据找回同一条交接，用于刷新后恢复。"""
    from app.services.berth_handover import find_handover_by_credential

    handover = find_handover_by_credential(credential)
    if handover is None:
        raise HTTPException(status_code=404, detail=f"泊位交接凭据 {credential} 不存在")
    return handover


@router.get("/berth_handover/{entry_id}/timeline", response_model=dict)
def get_handover_timeline(entry_id: int) -> dict[str, Any]:
    """泊位交接时间线：按发生顺序返回离港申请、离港回执、到达回执、靠泊与核对记录。"""
    from app.services.berth_handover import BerthHandoverService

    payload = BerthHandoverService().timeline(entry_id)
    if payload is None:
        raise HTTPException(status_code=404, detail=f"泊位交接 {entry_id} 不存在或已归档")
    return payload


@router.get("/{module}/{entry_id}", response_model=dict)
def get_entry(module: str, entry_id: int) -> dict[str, Any]:
    service = require_service(module)
    entry = service.get_entry(entry_id)
    if entry is None:
        raise HTTPException(status_code=404, detail=f"{service.ENTITY} {entry_id} 不存在或已归档")
    return entry


@router.post("/{module}", response_model=ActionResult)
def create_entry(module: str, payload: EntryPayload) -> ActionResult:
    service = require_service(module)
    entry, missing = service.create_entry(payload.values)
    if entry is None:
        # 领域服务可能返回缺字段列表，也可能返回一整句业务失败原因
        if isinstance(missing, str):
            return ActionResult(ok=False, message=missing)
        return ActionResult(ok=False, message=f"缺少必填字段：{'、'.join(missing)}")
    return ActionResult(ok=True, message=f"{service.ENTITY}已登记", entry=entry)


@router.post("/{module}/{entry_id}/actions", response_model=ActionResult)
def run_action(module: str, entry_id: int, payload: ActionPayload) -> ActionResult:
    service = require_service(module)
    # 泊位交接动作要带凭据和时间；普通模块只走 action。
    if module == "berth_handover":
        entry, message = _run_handover_action(service, entry_id, payload)
    elif module == "berth":
        entry, message = service.run_action_with_payload(entry_id, payload.action.strip(), payload)
    elif module == "port_call":
        entry, message = service.run_action_with_payload(entry_id, payload.action.strip(), payload)
    else:
        entry, message = service.run_action(entry_id, payload.action.strip())
    return ActionResult(ok=entry is not None, message=message, entry=entry)


def _run_handover_action(service, entry_id: int, payload: ActionPayload):
    action = payload.action.strip()
    if action == "确认离港回执":
        return service.confirm_departure_receipt(
            entry_id, payload.credential, payload.occurred_at)
    if action == "提交到达回执":
        return service.submit_arrival_receipt(
            entry_id, payload.credential, payload.occurred_at,
            payload.next_vessel, payload.next_voyage)
    if action == "确认靠泊":
        return service.confirm_berthing(
            entry_id, payload.credential, payload.occurred_at, payload.deadline)
    if action == "提交离港申请":
        return service.submit_departure_request(entry_id, payload.occurred_at)
    if action == "标记失约":
        return service.mark_missed(entry_id, payload.occurred_at)
    if action == "撤销预约":
        return service.cancel_reservation(entry_id, payload.occurred_at)
    return service.run_action(entry_id, action)
