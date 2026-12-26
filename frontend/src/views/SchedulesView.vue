<script setup lang="ts">
import { computed, onMounted, onUnmounted, reactive, ref } from 'vue'
import { useDesktop } from '../useDesktop'
import ConfirmDialog from '../components/ConfirmDialog.vue'
import { dateLabel, detectionGroups, detectionLevels, isAbortError, request, send, taskKinds, type DetectionGroup, type DetectionLevel, type JobOptions, type Schedule, type Source } from '../api'

const emit = defineEmits<{ task: [id: number]; focusTask: [id: number] }>()
const desktop = useDesktop()
const view = new AbortController()
const plans = ref<Schedule[]>([])
const error = ref('')
const busy = ref(false)
const kinds = taskKinds
const primaryDetectionGroups: Record<'all' | 'cdn' | 'turn', string> = {
  all: detectionGroups.all,
  cdn: detectionGroups.cdn,
  turn: detectionGroups.turn,
}
const triggerMode = ref<'interval' | 'cron'>('interval')
const form = reactive({ name: '', minutes: 60, cron: '', kind: 'detect' as keyof typeof kinds })
const options = reactive({
  group: 'all' as DetectionGroup,
  level: 'standard' as DetectionLevel,
  only_expired: true,
  eliminate: 0,
  source_ids: [] as number[],
})
const sources = ref<Source[]>([])
const editing = ref<number>()
const pendingDelete = ref<Schedule | null>(null)

const includesDetection = computed(() => form.kind === 'detect' || form.kind === 'workflow')
const includesQuality = computed(() => form.kind === 'quality' || form.kind === 'workflow')

async function run(work: () => Promise<unknown>) {
  busy.value = true; error.value = ''
  try { await work() } catch (e) { if (!view.signal.aborted && !isAbortError(e)) error.value = e instanceof Error ? e.message : '操作失败' }
  finally { if (!view.signal.aborted) busy.value = false }
}

async function load() {
  const next = await request<Schedule[]>('/api/schedules', { signal: view.signal })
  if (!view.signal.aborted) plans.value = next
}

function create() {
  return run(async () => {
    const plan = plans.value.find(p => p.id === editing.value)
    const planOptions: JobOptions = plan?.kind === form.kind ? { ...plan.options } : {}
    if (includesDetection.value) { planOptions.group = options.group; planOptions.level = options.level }
    if (includesQuality.value) planOptions.only_expired = options.only_expired
    if (form.kind === 'watch') Object.assign(planOptions, { eliminate: options.eliminate, source_ids: options.source_ids })
    const cronValue = triggerMode.value === 'cron' ? form.cron.trim() || null : null
    const minutesValue = Math.min(525600, Math.max(1, Math.round(Number(form.minutes) || 60)))
    await send(
      '/api/schedules' + (plan ? '/' + plan.id : ''),
      {
        ...form,
        name: form.name.trim(),
        minutes: minutesValue,
        cron: cronValue,
        options: planOptions,
        enabled: plan ? Boolean(plan.enabled) : true,
      },
      plan ? 'PUT' : 'POST',
    )
    reset()
    await load()
  })
}

function reset() {
  editing.value = undefined
  triggerMode.value = 'interval'
  Object.assign(form, { name: '', minutes: 60, cron: '', kind: 'detect' })
  Object.assign(options, { group: 'all', level: 'standard', only_expired: true, eliminate: 0, source_ids: [] })
}

function edit(plan: Schedule) {
  reset()
  editing.value = plan.id
  triggerMode.value = plan.cron ? 'cron' : 'interval'
  Object.assign(form, { name: plan.name, minutes: plan.minutes, cron: plan.cron ?? '', kind: plan.kind })
  Object.assign(options, plan.options)
  if (!['all', 'cdn', 'turn'].includes(options.group)) options.group = 'turn'
  document.getElementById('plan-name')?.focus()
}

function toggle(plan: Schedule) {
  return run(async () => {
    const { name, kind, minutes, cron, options, enabled } = plan
    await send('/api/schedules/' + plan.id, { name, kind, minutes, cron, options, enabled: !enabled }, 'PUT')
    await load()
  })
}

function confirmRemove() {
  const plan = pendingDelete.value
  if (!plan) return
  pendingDelete.value = null
  return run(async () => {
    await request('/api/schedules/' + plan.id, { method: 'DELETE' })
    if (editing.value === plan.id) reset()
    await load()
  })
}

function start(plan: Schedule) {
  return run(async () => {
    const task = await send<{ task_id: number }>('/api/schedules/' + plan.id + '/run')
    if (plan.kind === 'detect' || plan.kind === 'workflow' || plan.kind === 'watch') emit('focusTask', task.task_id)
    else emit('task', task.task_id)
  })
}

onMounted(() => run(async () => {
  await load()
  const loaded = await request<Source[]>('/api/sources', { signal: view.signal })
  if (!view.signal.aborted) sources.value = loaded.filter(source => source.remote)
}))
onUnmounted(() => view.abort())
</script>

<template>
  <section class="panel stack">
    <div>
      <h2>{{ editing ? '编辑定时计划' : '添加定时计划' }}</h2>
      <p class="muted">计划在本机服务运行期间按本地时区执行。</p>
    </div>
    <p v-if="error" class="error-text" role="alert">{{ error }}</p>

    <form class="stack" @submit.prevent="create">
      <div class="form-grid">
        <label class="field">计划名称<input id="plan-name" v-model="form.name" maxlength="100" required placeholder="例如：每日晨间优选测速…" /></label>
        <label class="field">任务类型<select v-model="form.kind"><option v-for="(label, key) of kinds" :key="key" :value="key">{{ label }}</option></select></label>

        <div class="field">
          <span>触发周期类型</span>
          <div class="segmented" role="group" aria-label="触发周期类型">
            <button type="button" :aria-pressed="triggerMode === 'interval'" @click="triggerMode = 'interval'">固定间隔</button>
            <button type="button" :aria-pressed="triggerMode === 'cron'" @click="triggerMode = 'cron'">Cron 表达式</button>
          </div>
        </div>

        <label v-if="triggerMode === 'interval'" class="field">执行间隔（分钟）
          <input v-model.number="form.minutes" required type="number" min="1" max="525600" />
          <small class="muted">应用重启后将按上次执行时间续算下次触发，不会归零重计。</small>
        </label>
        <label v-else class="field">Cron 表达式（分 时 日 月 周）
          <input v-model="form.cron" required maxlength="120" spellcheck="false" placeholder="例如 0 8 * * *（每天 08:00）…" />
        </label>

        <template v-if="includesDetection">
          <label class="field">检测对象<select v-model="options.group"><option v-for="(label, key) in primaryDetectionGroups" :key="key" :value="key">{{ label }}</option></select></label>
          <label v-if="options.group === 'all' || options.group === 'turn'" class="field">TURN 探测深度<select v-model="options.level"><option v-for="(label, key) in detectionLevels" :key="key" :value="key">{{ label }}</option></select></label>
        </template>

        <template v-if="form.kind === 'watch'">
          <fieldset class="span-2">
            <legend>HTTPS 直链来源（留空检查所有已启用直链）</legend>
            <div v-if="sources.length" class="toolbar">
              <label v-for="source in sources" :key="source.id" class="check">
                <input v-model="options.source_ids" type="checkbox" :value="source.id" />
                {{ source.name }}{{ source.enabled ? '' : '（已暂停）' }}
              </label>
            </div>
            <p v-else class="muted">请先在「来源与订阅」中添加并启用 HTTPS 直链来源。</p>
          </fieldset>
          <label class="field span-2">每个来源淘汰数
            <input v-model.number="options.eliminate" type="number" required min="0" step="1" />
            <small class="muted">按失败、部分通过、低分顺序淘汰，后续更新自动跳过已淘汰节点；填 0 表示不淘汰。</small>
          </label>
        </template>

        <label v-if="includesQuality" class="check span-2">
          <input v-model="options.only_expired" type="checkbox" />
          <span>仅查询过期或缺少的 IP 质量结果</span>
          <small v-if="!options.only_expired" class="warning">（取消勾选将每次强刷全部 IP，易耗尽配额）</small>
        </label>
      </div>

      <div class="toolbar">
        <button type="submit" class="button primary" :disabled="busy || !form.name.trim() || (triggerMode === 'cron' && !form.cron.trim())">
          {{ editing ? '更新计划' : '保存计划' }}
        </button>
        <button v-if="editing" type="button" class="button" @click="reset">取消编辑</button>
      </div>
    </form>

    <template v-if="plans.length">
      <div v-if="desktop" class="table-wrap desktop-only">
        <table class="data-table">
          <thead><tr><th>计划</th><th>任务类型</th><th>周期</th><th>上次执行 / 下次触发</th><th>状态</th><th>操作</th></tr></thead>
          <tbody>
            <tr v-for="plan in plans" :key="plan.id">
              <td><strong>{{ plan.name }}</strong></td>
              <td>
                {{ kinds[plan.kind] }}
                <small v-if="plan.kind === 'watch'" class="muted block">{{ plan.options.source_ids?.length ? '指定 ' + plan.options.source_ids.length + ' 个来源' : '所有直链' }} · 每来源淘汰 {{ plan.options.eliminate ?? 0 }}</small>
                <small v-else-if="plan.kind === 'detect' || plan.kind === 'workflow'" class="muted block">{{ detectionGroups[plan.options.group ?? 'all'] }}</small>
              </td>
              <td>{{ plan.cron ? ('Cron: ' + plan.cron) : ('每 ' + plan.minutes + ' 分钟') }}</td>
              <td>
                <span>上次：{{ plan.last_run_at ? dateLabel(plan.last_run_at) : '尚未执行' }}</span>
                <button v-if="plan.last_task_id" type="button" class="text-button block" @click="emit('focusTask', plan.last_task_id)">查看任务 #{{ plan.last_task_id }}</button>
                <small class="muted block">下次：{{ plan.enabled ? (plan.next_run_at ? dateLabel(plan.next_run_at) : '—') : '已暂停' }}</small>
              </td>
              <td><span class="state-chip" :data-state="plan.enabled ? 'passed' : 'untested'">{{ plan.enabled ? '已启用' : '已暂停' }}</span></td>
              <td>
                <div class="toolbar">
                  <button type="button" class="button quiet" :disabled="busy" @click="start(plan)">立即执行</button>
                  <button type="button" class="button quiet" :disabled="busy" @click="edit(plan)">编辑</button>
                  <button type="button" class="button quiet" :disabled="busy" @click="toggle(plan)">{{ plan.enabled ? '暂停' : '启用' }}</button>
                  <button type="button" class="button danger" :disabled="busy" @click="pendingDelete = plan">删除</button>
                </div>
              </td>
            </tr>
          </tbody>
        </table>
      </div>

      <div v-else class="mobile-card-list mobile-only">
        <article v-for="plan in plans" :key="plan.id" class="mobile-card">
          <div class="mobile-card-head">
            <strong class="mobile-card-title">{{ plan.name }}</strong>
            <span class="state-chip" :data-state="plan.enabled ? 'passed' : 'untested'">{{ plan.enabled ? '已启用' : '已暂停' }}</span>
          </div>
          <div class="mobile-card-metrics">
            <span>{{ kinds[plan.kind] }}</span>
            <span>周期 <strong>{{ plan.cron ? plan.cron : ('每 ' + plan.minutes + ' 分钟') }}</strong></span>
            <span>下次 <strong>{{ plan.enabled ? (plan.next_run_at ? dateLabel(plan.next_run_at) : '—') : '已暂停' }}</strong></span>
          </div>
          <small class="muted">
            上次执行：{{ plan.last_run_at ? dateLabel(plan.last_run_at) : '尚未执行' }}
            <template v-if="plan.last_task_id"> · <button type="button" class="text-button" @click="emit('focusTask', plan.last_task_id)">任务 #{{ plan.last_task_id }}</button></template>
          </small>
          <div class="mobile-card-foot">
            <small class="muted">{{ plan.kind === 'watch' ? ('每来源淘汰 ' + (plan.options.eliminate ?? 0)) : detectionGroups[plan.options.group ?? 'all'] }}</small>
            <div class="toolbar">
              <button type="button" class="button compact-btn" :disabled="busy" @click="start(plan)">执行</button>
              <button type="button" class="button compact-btn" :disabled="busy" @click="edit(plan)">编辑</button>
              <button type="button" class="button compact-btn" :disabled="busy" @click="toggle(plan)">{{ plan.enabled ? '暂停' : '启用' }}</button>
              <button type="button" class="button danger compact-btn" :disabled="busy" @click="pendingDelete = plan">删除</button>
            </div>
          </div>
        </article>
      </div>
    </template>
    <p v-else-if="!busy" class="empty-state">暂无定时计划。</p>
  </section>

  <ConfirmDialog
    v-if="pendingDelete"
    :title="'删除定时计划「' + pendingDelete.name + '」？'"
    message="删除后该计划将不再自动触发，历史已执行的任务与测速结果会继续保留。"
    confirm-label="删除计划"
    danger
    :busy="busy"
    @confirm="confirmRemove"
    @cancel="pendingDelete = null"
  />
</template>
