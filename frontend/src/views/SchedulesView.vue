<script setup lang="ts">
import { computed, onMounted, reactive, ref } from 'vue'
import { detectionGroups, detectionLevels, request, send, taskKinds, type DetectionGroup, type DetectionLevel, type JobOptions, type Schedule, type Source } from '../api'

const emit = defineEmits<{ task: [id: number]; focusTask: [id: number] }>()
const plans = ref<Schedule[]>([])
const error = ref('')
const busy = ref(false)
const kinds = taskKinds
const form = reactive({ name: '', minutes: 60, cron: '', kind: 'detect' as keyof typeof kinds })
const options = reactive({ group: 'all' as DetectionGroup, level: 'standard' as DetectionLevel, only_expired: true,
  eliminate: 0, source_ids: [] as number[] })
const sources = ref<Source[]>([])
const editing = ref<number>()
const includesDetection = computed(() => form.kind === 'detect' || form.kind === 'workflow')
const includesQuality = computed(() => form.kind === 'quality' || form.kind === 'workflow')
async function run(work: () => Promise<unknown>) {
  busy.value = true; error.value = ''
  try { await work() } catch (e) { error.value = e instanceof Error ? e.message : '操作失败' }
  finally { busy.value = false }
}
async function load() { plans.value = await request<Schedule[]>('/api/schedules') }
function create() { return run(async () => {
  const plan = plans.value.find(p => p.id === editing.value)
  const planOptions: JobOptions = plan?.kind === form.kind ? { ...plan.options } : {}
  if (includesDetection.value) { planOptions.group = options.group; planOptions.level = options.level }
  if (includesQuality.value) planOptions.only_expired = options.only_expired
  if (form.kind === 'watch') Object.assign(planOptions, { eliminate: options.eliminate, source_ids: options.source_ids })
  await send('/api/schedules' + (plan ? '/' + plan.id : ''), { ...form, name: form.name.trim(), cron: form.cron.trim() || null,
    options: planOptions, enabled: plan ? Boolean(plan.enabled) : true }, plan ? 'PUT' : 'POST')
  reset(); await load()
}) }
function reset() {
  editing.value = undefined
  Object.assign(form, { name: '', minutes: 60, cron: '', kind: 'detect' })
  Object.assign(options, { group: 'all', level: 'standard', only_expired: true, eliminate: 0, source_ids: [] })
}
function edit(plan: Schedule) {
  reset()
  editing.value = plan.id
  Object.assign(form, { name: plan.name, minutes: plan.minutes, cron: plan.cron ?? '', kind: plan.kind })
  Object.assign(options, plan.options)
  document.getElementById('plan-name')?.focus()
}
function toggle(plan: Schedule) { return run(async () => {
  const { name, kind, minutes, cron, options, enabled } = plan
  await send('/api/schedules/' + plan.id, { name, kind, minutes, cron, options, enabled: !enabled }, 'PUT')
  await load()
}) }
function remove(plan: Schedule) { if (window.confirm('删除此计划？已执行任务及其结果将保留。')) return run(async () => {
  await request('/api/schedules/' + plan.id, { method: 'DELETE' }); await load()
}) }
function start(plan: Schedule) { return run(async () => {
  const task = await send<{ task_id: number }>('/api/schedules/' + plan.id + '/run')
  if (plan.kind === 'detect' || plan.kind === 'workflow' || plan.kind === 'watch') emit('focusTask', task.task_id)
  else emit('task', task.task_id)
}) }
onMounted(() => run(async () => {
  await load()
  sources.value = (await request<Source[]>('/api/sources')).filter(source => source.remote)
}))
</script>

<template>
  <section class="panel">
    <h2>{{ editing ? '编辑定时计划' : '添加定时计划' }}</h2>
    <p class="muted">计划仅在 NodeMaster 运行期间执行。请先核对将检测的节点与已启用的来源。</p>
    <p v-if="error" role="alert">{{ error }}</p>
    <form class="form-grid" @submit.prevent="create">
      <label class="field">计划名称<input id="plan-name" v-model="form.name" maxlength="100" required /></label>
      <label class="field">任务类型<select v-model="form.kind"><option v-for="(label, key) of kinds" :key="key" :value="key">{{ label }}</option></select></label>
      <label class="field">间隔（分钟）<input v-model.number="form.minutes" required type="number" min="1" max="525600" /></label>
      <label class="field">Cron（可选，填写后优先）<input v-model="form.cron" maxlength="120" placeholder="0 8 * * *" /></label>
      <template v-if="includesDetection">
        <label class="field">检测范围<select v-model="options.group"><option v-for="(label, key) in detectionGroups" :key="key" :value="key">{{ label }}</option></select></label>
        <label v-if="options.group === 'all' || options.group === 'turn'" class="field">TURN 检测等级<select v-model="options.level"><option v-for="(label, key) in detectionLevels" :key="key" :value="key">{{ label }}</option></select></label>
      </template>
      <template v-if="form.kind === 'watch'">
        <fieldset class="span-2"><legend>HTTPS 直链来源（留空检查所有已启用直链）</legend>
          <div v-if="sources.length" class="toolbar"><label v-for="source in sources" :key="source.id" class="check"><input v-model="options.source_ids" type="checkbox" :value="source.id" />{{ source.name }}{{ source.enabled ? '' : '（已暂停）' }}</label></div>
          <p v-else class="muted">请先在「来源与订阅」添加并启用直链。</p>
        </fieldset>
        <label class="field">每个来源淘汰数<input v-model.number="options.eliminate" type="number" required min="0" step="1" /><small class="muted">按失败、部分通过、低分的顺序淘汰。该来源今后会跳过已淘汰节点。0 表示本轮保留全部候选。</small></label>
      </template>
      <label v-if="includesQuality" class="check span-2"><input v-model="options.only_expired" type="checkbox" /> 仅查询过期或缺少的 IP 质量结果<small v-if="!options.only_expired" class="warning">（取消勾选将每次强刷全部 IP，易耗尽 API 配额并触发超时冷却）</small></label>
      <div class="toolbar span-2"><button class="button primary" :disabled="busy || !form.name.trim()">保存计划</button><button v-if="editing" type="button" class="button" @click="reset">取消编辑</button></div>
    </form>

    <template v-if="plans.length">
      <div class="table-wrap desktop-only">
        <table class="data-table">
          <thead><tr><th>计划</th><th>任务类型</th><th>周期</th><th>状态</th><th>操作</th></tr></thead>
          <tbody>
            <tr v-for="plan in plans" :key="plan.id">
              <td>{{ plan.name }}</td>
              <td>{{ kinds[plan.kind] }}<small v-if="plan.kind === 'watch'" class="muted block">{{ plan.options.source_ids?.length ? '指定 ' + plan.options.source_ids.length + ' 个来源' : '所有直链' }} · 每来源淘汰 {{ plan.options.eliminate ?? 0 }}</small><small v-else-if="plan.kind === 'detect' || plan.kind === 'workflow'" class="muted block">{{ detectionGroups[plan.options.group ?? 'all'] }}</small></td>
              <td>{{ plan.cron || ('每 ' + plan.minutes + ' 分钟') }}</td>
              <td>{{ plan.enabled ? '已启用' : '已暂停' }}</td>
              <td>
                <div class="toolbar">
                  <button class="button quiet" :disabled="busy" @click="start(plan)">立即执行</button>
                  <button class="button quiet" :disabled="busy" @click="edit(plan)">编辑</button>
                  <button class="button quiet" :disabled="busy" @click="toggle(plan)">{{ plan.enabled ? '暂停' : '启用' }}</button>
                  <button class="button danger" :disabled="busy" @click="remove(plan)">删除</button>
                </div>
              </td>
            </tr>
          </tbody>
        </table>
      </div>

      <div class="mobile-card-list mobile-only">
        <article v-for="plan in plans" :key="plan.id" class="mobile-card">
          <div class="mobile-card-head">
            <span class="mobile-card-title">{{ plan.name }}</span>
            <span class="state-chip" :data-state="plan.enabled ? 'passed' : 'untested'">{{ plan.enabled ? '已启用' : '已暂停' }}</span>
          </div>
          <div class="mobile-card-meta">
            <span>{{ kinds[plan.kind] }}</span>
            <span v-if="plan.kind === 'watch'">{{ plan.options.source_ids?.length ? '指定 ' + plan.options.source_ids.length + ' 个来源' : '所有直链' }} · 淘汰 {{ plan.options.eliminate ?? 0 }}</span>
            <span v-else-if="plan.kind === 'detect' || plan.kind === 'workflow'">{{ detectionGroups[plan.options.group ?? 'all'] }}</span>
            <span class="metric-pill">{{ plan.cron || ('每 ' + plan.minutes + ' 分钟') }}</span>
          </div>
          <div class="mobile-card-actions">
            <button type="button" class="button" :disabled="busy" @click="start(plan)">立即执行</button>
            <button type="button" class="button quiet" :disabled="busy" @click="edit(plan)">编辑</button>
            <button type="button" class="button quiet" :disabled="busy" @click="toggle(plan)">{{ plan.enabled ? '暂停' : '启用' }}</button>
            <button type="button" class="button danger" :disabled="busy" @click="remove(plan)">删除</button>
          </div>
        </article>
      </div>
    </template>
    <p v-else-if="!busy" class="empty-state">暂无定时计划。</p>
  </section>
</template>
