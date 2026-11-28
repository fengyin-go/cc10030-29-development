<template>
  <section class="page" :data-module="meta.key">
    <header class="page-head">
      <div>
        <h2>{{ meta.name }}</h2>
        <p class="page-desc">{{ meta.desc }}</p>
      </div>
      <div class="page-actions">
        <button class="btn primary" data-testid="open-create" type="button" @click="openCreate">
          登记{{ meta.entity }}
        </button>
        <button class="btn" data-testid="export" type="button" @click="exportRows">
          导出{{ meta.name }}清单
        </button>
      </div>
    </header>

    <div class="stat-row">
      <article v-for="item in stats" :key="item.label" class="stat-card">
        <span class="stat-label">{{ item.label }}</span>
        <strong class="stat-value">{{ item.value }}</strong>
      </article>
    </div>

    <p class="status-legend">
      <span v-for="item in statusSummary" :key="item.status" class="legend-item">
        {{ item.status }}：{{ item.count }}
      </span>
    </p>

    <form class="filter-bar" @submit.prevent="reload">
      <label v-for="field in filterFields" :key="field" class="filter-item">
        <span>{{ field }}</span>
        <input v-model="filters[field]" :data-testid="`filter-${field}`" :placeholder="`按${field}检索`" />
      </label>
      <button class="btn" data-testid="query" type="submit">查询</button>
      <button class="btn ghost" data-testid="reset" type="button" @click="resetFilters">重置条件</button>
    </form>

    <table class="data-table">
      <thead>
        <tr>
          <th v-for="column in meta.fields" :key="column">{{ column }}</th>
          <th>当前状态</th>
          <th>可执行动作</th>
        </tr>
      </thead>
      <tbody>
        <tr v-for="row in rows" :key="String(row.id)" :data-testid="`row-${row.id}`" :data-status="String(row.status)">
          <td v-for="column in meta.fields" :key="column">{{ row[column] ?? '—' }}</td>
          <td>{{ row.status }}</td>
          <td class="row-actions">
            <button
              v-for="action in meta.actions"
              :key="action"
              class="link"
              type="button"
              :data-testid="`action-${row.id}-${action}`"
              @click="runAction(action, row)"
            >
              {{ action }}
            </button>
            <button
              v-if="meta.key === 'berth_handover'"
              class="link"
              type="button"
              :data-testid="`timeline-${row.id}`"
              @click="openTimeline(row)"
            >
              时间线
            </button>
          </td>
        </tr>
        <tr v-if="!rows.length">
          <td :colspan="meta.fields.length + 2" class="empty-state">
            暂无{{ meta.name }}数据，可先登记{{ meta.entity }}
          </td>
        </tr>
      </tbody>
    </table>

    <div v-if="showCreate" class="modal-backdrop" data-testid="create-modal">
      <form class="modal" @submit.prevent="submitCreate">
        <h3>登记{{ meta.entity }}</h3>
        <label v-for="field in meta.fields" :key="field" class="create-field">
          <span>{{ field }}</span>
          <input v-model="createValues[field]" :data-testid="`create-${field}`" required />
        </label>
        <div class="page-actions">
          <button class="btn" type="button" @click="showCreate = false">取消</button>
          <button class="btn primary" data-testid="submit-create" type="submit" :disabled="creating">
            {{ creating ? '提交中…' : '确认登记' }}
          </button>
        </div>
      </form>
    </div>

    <div v-if="pendingAction" class="modal-backdrop" data-testid="action-modal">
      <form class="modal" @submit.prevent="submitAction">
        <h3>{{ pendingAction.action }} · {{ pendingAction.row.泊位编号 || pendingAction.row.id }}</h3>
        <p class="page-desc">办理泊位交接需要沿用港口挂靠签发的同一枚凭据；时间用于值班员核对交接。</p>
        <label class="create-field">
          <span>泊位交接凭据</span>
          <input v-model="actionValues.credential" data-testid="action-credential" placeholder="如 BH-0900-K5" />
        </label>
        <label class="create-field">
          <span>发生时间（可选，留空取当前）</span>
          <input v-model="actionValues.occurredAt" data-testid="action-occurred-at" placeholder="2026-11-28 09:20" />
        </label>
        <label v-if="pendingAction.action === '提交到达回执'" class="create-field">
          <span>下一船船名</span>
          <input v-model="actionValues.nextVessel" data-testid="action-next-vessel" placeholder="后船名称" />
        </label>
        <label v-if="pendingAction.action === '确认靠泊'" class="create-field">
          <span>实靠截止</span>
          <input v-model="actionValues.deadline" data-testid="action-deadline" placeholder="2026-11-28 10:20" />
        </label>
        <div class="page-actions">
          <button class="btn" type="button" @click="pendingAction = null">取消</button>
          <button class="btn primary" data-testid="submit-action" type="submit" :disabled="acting">
            {{ acting ? '提交中…' : '确认办理' }}
          </button>
        </div>
      </form>
    </div>

    <div v-if="timeline" class="timeline-wrap" data-testid="timeline-panel">
      <header class="page-head">
        <div>
          <h3>泊位交接时间线 · {{ timeline.handover.泊位编号 }}</h3>
          <p class="page-desc">
            凭据 {{ timeline.handover.交接凭据 }} · 当前状态 {{ timeline.handover.status }}
          </p>
        </div>
        <button class="btn ghost" type="button" @click="timeline = null">关闭</button>
      </header>
      <div v-for="event in timeline.events" :key="event.seq" class="timeline-row">
        <span class="timeline-label">{{ event.类型 }}</span>
        <div class="timeline-track">
          <span class="timeline-bar status-运行中">{{ event.说明 }}</span>
        </div>
        <span class="timeline-label">{{ event.时间 }}</span>
      </div>
      <p v-if="!timeline.events.length" class="empty-state">尚未产生交接事件</p>
    </div>

    <footer class="page-foot">
      <span>共 {{ total }} 条{{ meta.name }}记录</span>
      <span v-if="errorMessage" class="error-text">{{ errorMessage }}</span>
    </footer>
  </section>
</template>

<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'

import {
  createEntry,
  downloadEntries,
  listEntries,
  loadHandoverTimeline,
  moduleMeta,
  runAction as applyAction,
} from '@/api/backend-service'
import type { EntryRow, HandoverTimeline } from '@/data/types'

const props = defineProps<{ moduleKey: string }>()
const meta = moduleMeta(props.moduleKey)
const rows = ref<EntryRow[]>([])
const total = ref(0)
const errorMessage = ref('')
const filters = ref<Record<string, string>>({})
const filterFields = meta.fields.slice(0, 3)
const showCreate = ref(false)
const creating = ref(false)
const createValues = ref<Record<string, string>>({})
const timeline = ref<HandoverTimeline | null>(null)
const pendingAction = ref<{ action: string; row: EntryRow } | null>(null)
const actionValues = ref<{ credential: string; occurredAt: string; nextVessel: string; deadline: string }>({
  credential: '',
  occurredAt: '',
  nextVessel: '',
  deadline: '',
})
const acting = ref(false)
const stats = computed(() => [
  { label: meta.metrics[0], value: total.value },
  { label: meta.metrics[1], value: rows.value.filter((row) => row.status === meta.statuses[1]).length },
  {
    label: meta.metrics[2],
    value: rows.value.filter((row) => row.status === meta.statuses[meta.statuses.length - 1]).length,
  },
])
const statusSummary = computed(() =>
  meta.statuses.map((status) => ({
    status,
    count: rows.value.filter((row) => String(row.status) === status).length,
  })),
)

function resetFilters() {
  filters.value = {}
  void reload()
}

async function exportRows() {
  errorMessage.value = ''
  try {
    await downloadEntries(meta.key, filters.value)
  } catch (error) {
    errorMessage.value = error instanceof Error ? error.message : '导出失败'
  }
}

function openCreate() {
  createValues.value = Object.fromEntries(meta.fields.map((field) => [field, '']))
  errorMessage.value = ''
  showCreate.value = true
}

async function submitCreate() {
  creating.value = true
  errorMessage.value = ''
  try {
    const result = await createEntry(meta.key, createValues.value)
    if (!result.ok) throw new Error(result.message)
    showCreate.value = false
    await reload()
  } catch (error) {
    errorMessage.value = error instanceof Error ? error.message : '登记失败'
  } finally {
    creating.value = false
  }
}

// 泊位交接的动作要带凭据和时间：先弹层收集，再提交。
const HANDOVER_ACTIONS = new Set([
  '提交离港申请',
  '确认离港回执',
  '提交到达回执',
  '确认靠泊',
  '核对交接',
  '标记失约',
  '撤销预约',
])
const CREDENTIAL_ACTIONS = new Set(['确认离港回执', '提交到达回执', '确认靠泊'])

function runAction(action: string, row: EntryRow) {
  if (meta.key !== 'berth_handover') {
    void dispatchAction(action, row, {})
    return
  }
  if (!HANDOVER_ACTIONS.has(action) || !CREDENTIAL_ACTIONS.has(action)) {
    void dispatchAction(action, row, {})
    return
  }
  errorMessage.value = ''
  actionValues.value = {
    credential: String(row.交接凭据 ?? ''),
    occurredAt: '',
    nextVessel: String(row.后船 ?? ''),
    deadline: String(row.实靠截止 ?? ''),
  }
  pendingAction.value = { action, row }
}

async function submitAction() {
  if (!pendingAction.value) return
  await dispatchAction(pendingAction.value.action, pendingAction.value.row, {
    credential: actionValues.value.credential,
    occurredAt: actionValues.value.occurredAt,
    nextVessel: actionValues.value.nextVessel,
    deadline: actionValues.value.deadline,
  })
  if (!errorMessage.value) pendingAction.value = null
}

async function dispatchAction(
  action: string,
  row: EntryRow,
  extras: { credential?: string; occurredAt?: string; nextVessel?: string; deadline?: string },
) {
  acting.value = true
  errorMessage.value = ''
  try {
    const result = await applyAction(meta.key, Number(row.id), action, extras)
    if (!result.ok) throw new Error(result.message)
    await reload()
    if (timeline.value && Number(timeline.value.handover.id) === Number(row.id)) {
      timeline.value = await loadHandoverTimeline(Number(row.id))
    }
  } catch (error) {
    errorMessage.value = error instanceof Error ? error.message : '操作失败'
  } finally {
    acting.value = false
  }
}

async function openTimeline(row: EntryRow) {
  errorMessage.value = ''
  try {
    timeline.value = await loadHandoverTimeline(Number(row.id))
  } catch (error) {
    errorMessage.value = error instanceof Error ? error.message : '时间线读取失败'
  }
}

async function reload() {
  errorMessage.value = ''
  try {
    const payload = await listEntries(meta.key, filters.value)
    rows.value = payload.items
    total.value = payload.total
  } catch (error) {
    errorMessage.value = error instanceof Error ? error.message : '业务列表读取失败'
  }
}

onMounted(reload)
</script>
