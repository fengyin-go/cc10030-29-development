import { request } from './client'
import { moduleMeta } from '@/data/modules'
import type {
  ActionResult,
  EntryRow,
  HandoverTimeline,
  OverviewResult,
  PageResult,
} from '@/data/types'

export { moduleMeta }

export async function listEntries(
  key: string,
  filters: Record<string, string> = {},
): Promise<PageResult> {
  const query = new URLSearchParams(filters).toString()
  const response = await request(`/api/${key}?${query}`)
  if (!response.ok) throw new Error('业务数据读取失败')
  return await response.json()
}

export async function createEntry(
  key: string,
  values: Record<string, string>,
): Promise<ActionResult> {
  const response = await request(`/api/${key}`, {
    method: 'POST',
    body: JSON.stringify({ values }),
  })
  return await response.json()
}

export type ActionExtras = {
  credential?: string
  occurredAt?: string
  deadline?: string
  nextVessel?: string
  nextVoyage?: string
}

export async function runAction(
  key: string,
  id: number,
  action: string,
  extras: ActionExtras = {},
): Promise<ActionResult> {
  const body: Record<string, unknown> = { action }
  if (extras.credential) body.credential = extras.credential
  if (extras.occurredAt) body.occurred_at = extras.occurredAt
  if (extras.deadline) body.deadline = extras.deadline
  if (extras.nextVessel) body.next_vessel = extras.nextVessel
  if (extras.nextVoyage) body.next_voyage = extras.nextVoyage
  const response = await request(`/api/${key}/${id}/actions`, {
    method: 'POST',
    body: JSON.stringify(body),
  })
  return await response.json()
}

export async function loadHandoverTimeline(id: number): Promise<HandoverTimeline> {
  const response = await request(`/api/berth_handover/${id}/timeline`)
  if (!response.ok) throw new Error('泊位交接时间线读取失败')
  return await response.json()
}

export async function downloadEntries(
  key: string,
  filters: Record<string, string> = {},
): Promise<void> {
  const query = new URLSearchParams(filters).toString()
  const response = await request(`/api/${key}/export?${query}`)
  if (!response.ok) throw new Error('业务数据导出失败')
  const url = URL.createObjectURL(await response.blob())
  const anchor = document.createElement('a')
  anchor.href = url
  anchor.download = `${key}.csv`
  document.body.appendChild(anchor)
  anchor.click()
  document.body.removeChild(anchor)
  URL.revokeObjectURL(url)
}

export async function loadOverview(): Promise<OverviewResult> {
  const response = await request('/api/overview')
  if (!response.ok) throw new Error('运营概览读取失败')
  return await response.json()
}
