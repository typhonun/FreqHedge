<template>
  <el-dialog v-model="visible" title="多因子选币" width="800px" @close="onClose">
    <div class="controls">
      <div class="control-block">
        <div class="block-title">筛选范围</div>
        <div class="fields">
          <div class="field">
            <span class="field-label">24h成交量 TopN</span>
            <el-input-number
              v-model="filters.volumeTopN" :min="0" :max="2000"
              size="small" controls-position="right" class="num-input"
            />
          </div>
          <div class="field">
            <span class="field-label">市值 TopN</span>
            <el-input-number
              v-model="filters.mcapTopN" :min="0" :max="2000"
              size="small" controls-position="right" class="num-input"
            />
          </div>
        </div>
        <div class="filter-hint">市值 TopN 设为 0 可关闭市值过滤；历史回测使用「已收盘价 × 流通供应量」在永续全集内排名。</div>
      </div>

      <div class="control-block">
        <div class="block-title">目标筛选数量{{ directionHint }}</div>
        <div class="fields">
          <div class="field" v-if="showLong">
            <span class="field-label">做多</span>
            <el-input-number
              v-model="longCount" :min="0" :max="10"
              size="small" controls-position="right" class="num-input short"
            />
          </div>
          <div class="field" v-if="showShort">
            <span class="field-label">做空</span>
            <el-input-number
              v-model="shortCount" :min="0" :max="10"
              size="small" controls-position="right" class="num-input short"
            />
          </div>
          <el-button type="primary" :loading="loading" @click="startScan" class="scan-btn">
            {{ loading ? '扫描中...' : '立即扫描' }}
          </el-button>
        </div>
        <div class="accumulate-row">
          <el-checkbox v-model="accumulate" size="small">
            最优筛选模式
          </el-checkbox>
          <span class="accumulate-hint">
            {{ accumulate
              ? '每轮按全池分数取最高且达标的 1 个逐步加入白名单，持仓钉住，未持仓可被更优候选替换，最多累积到最大持仓数'
              : '勾选后：每轮只新增 1 个达标的最高分币种，逐步累积到最大持仓数；未勾选按目标筛选数量每轮新增，同样逐步累积到最大持仓数' }}
          </span>
        </div>
        <div class="accumulate-row">
          <span class="field-label">准入最低分</span>
          <el-input-number
            v-model="optimalMinScore" :min="0" :max="100"
            size="small" controls-position="right" class="num-input short"
          />
          <span class="accumulate-hint">
            选币门槛 = 开仓门槛：预览只列出评分 ≥ 该值的候选，开仓信号出现时也要求评分 ≥ 该值；<br/>
            未持仓且不再达标的存量白名单成员会被移出，没有达标的就不补位
          </span>
        </div>
        <div class="filter-hint">
          多因子模式内置信号驱动：候选池常驻评分，开仓信号出现即按评分准入，不再有固定刷新间隔；评分过期/缺失时自动定向补扫。<br/>
          白名单容量统一为最大持仓数 × 3；已持仓币钉住，未持仓币可被更优候选替换；通过硬过滤且达到准入最低分的候选不足时实际数量会少于 N 个。
        </div>
        <div
          v-if="belowOptimalThreshold"
          class="filter-hint"
          style="color: var(--el-color-warning);"
        >
          全池最高分 {{ maxResultScore.toFixed(1) }} 低于当前准入最低分 {{ optimalMinScore }}，不会入选；
          请降低准入最低分（也可先保存启动，策略会继续按重试间隔扫描，有达标币时自动填入白名单）
        </div>
      </div>
    </div>

    <el-table
      v-if="results.length > 0"
      :data="results"
      height="350"
      border
      @selection-change="handleSelectionChange"
    >
      <el-table-column type="selection" width="45" :selectable="isRowSelectable" />
      <el-table-column prop="symbol" label="币种" min-width="130">
        <template #default="{ row }">
          <span :style="isRowTaken(row) ? 'color:var(--el-text-color-disabled)' : ''">{{ row.symbol }}<span v-if="isRowTaken(row)" style="margin-left:6px;font-size:12px;">（已有同方向机器人·禁选）</span></span>
        </template>
      </el-table-column>

      <el-table-column label="建议方向" width="90" align="center">
        <template #default="{ row }">
          <el-tag :type="row.direction === 'LONG' ? 'success' : 'danger'" size="small">
            {{ row.direction === 'LONG' ? '做多' : '做空' }}
          </el-tag>
        </template>
      </el-table-column>

      <el-table-column prop="score" label="评分" width="80" sortable align="center" />
      
      <el-table-column label="状态" width="90" align="center">
        <template #default="{ row }">
          <el-tag v-if="row.is_low_score" type="danger" size="small">低分补位</el-tag>
          <el-tag v-else-if="row.is_fallback" type="warning" size="small">补位</el-tag>
          <el-tag v-else type="success" size="small">极佳</el-tag>
        </template>
      </el-table-column>

      <el-table-column prop="atr_pct" label="波动率%" width="90" />
      <el-table-column prop="hurst" label="Hurst" width="80" />
      <el-table-column prop="adx" label="ADX" width="80" />
      <el-table-column prop="z_score" label="Z-Score" width="90" />
      <el-table-column prop="rsi" label="RSI" width="80" />

      <el-table-column label="趋势" width="80" align="center">
        <template #default="{ row }">
          <el-tag
            :type="row.regime === 'up' ? 'success' : row.regime === 'down' ? 'danger' : 'info'"
            size="small"
          >
            {{ row.regime === 'up' ? '上行' : row.regime === 'down' ? '下行' : '震荡' }}
          </el-tag>
        </template>
      </el-table-column>

      <el-table-column label="区间位置" width="90" align="center">
        <template #default="{ row }">
          {{ row.range_pos != null ? Math.round(row.range_pos * 100) + '%' : '-' }}
        </template>
      </el-table-column>

      <el-table-column label="资金费率%" width="95" align="center">
        <template #default="{ row }">
          <span :style="{ color: row.funding_rate_pct > 0.03 ? '#f56c6c' : row.funding_rate_pct < -0.03 ? '#67c23a' : '' }">
            {{ row.funding_rate_pct != null ? row.funding_rate_pct + '%' : '-' }}
          </span>
        </template>
      </el-table-column>
    </el-table>
    <el-empty
      v-else
      description="当前没有通过风控硬过滤的币种；可保存目标数量启动，动态白名单会按设定周期继续扫描。"
      :image-size="80"
    />

    <template #footer>
      <el-button @click="onClose">取消</el-button>
      <el-button
        type="primary"
        :disabled="effectiveLongCount + effectiveShortCount === 0"
        @click="confirm"
      >
        {{ selectedRows.length ? `确认选择 (已选 ${selectedRows.length} 个)` : '保存目标并启动动态筛选' }}
      </el-button>
    </template>
  </el-dialog>
</template>

<script setup>
import { ref, watch, computed } from 'vue'
import axios from 'axios'
import { ElMessage } from 'element-plus'

const API = '/api/scanner'
const FILTER_STORAGE_KEY = 'grid_scanner_filters_v1'

const defaultFilters = () => ({
  volumeTopN: 200,
  mcapTopN: 200,
})

const loadFilters = () => {
  const f = defaultFilters()
  try {
    const raw = localStorage.getItem(FILTER_STORAGE_KEY)
    if (raw) Object.assign(f, JSON.parse(raw))
  } catch (e) { /* ignore */ }
  f.volumeTopN = Math.min(2000, Math.max(0, Number(f.volumeTopN) || 0))
  f.mcapTopN = Math.min(2000, Math.max(0, Number(f.mcapTopN) || 0))
  return f
}

const filters = ref(loadFilters())

const saveFilters = () => {
  try {
    localStorage.setItem(FILTER_STORAGE_KEY, JSON.stringify(filters.value))
  } catch (e) { /* ignore */ }
}
const emit = defineEmits(['confirm'])

const visible = defineModel({ type: Boolean, default: false })

// 初始目标数量由父组件传入（已持久化的该机器人的配置），默认 0
const props = defineProps({
  initialLong: { type: Number, default: 0 },
  initialShort: { type: Number, default: 0 },
  initialVolumeTopN: { type: Number, default: 200 },
  initialMcapTopN: { type: Number, default: 200 },
  initialAccumulate: { type: Boolean, default: false },
  initialOptimalMinScore: { type: Number, default: 55 },
  // 当前机器人交易方向：'long' 只筛做多、'short' 只筛做空、'both' 双向都筛
  direction: { type: String, default: 'both' },
  // 已被其他机器人同方向占用的交易对 {pair: ['long'|'short']}
  takenPairs: { type: Object, default: () => ({}) },
})
const isRowTaken = (row) => {
  const sides = props.takenPairs?.[row.symbol]
  if (!sides?.length) return false
  const dir = String(row.direction || '').toLowerCase()
  return dir === 'long' ? sides.includes('long') : dir === 'short' ? sides.includes('short') : true
}
const isRowSelectable = (row) => !isRowTaken(row)

const showLong = computed(() => props.direction !== 'short')
const showShort = computed(() => props.direction !== 'long')
const directionHint = computed(() => (
  props.direction === 'long' ? '（当前方向：做多，仅筛选做多）'
    : props.direction === 'short' ? '（当前方向：做空，仅筛选做空）'
      : ''
))
const effectiveLongCount = computed(() => (showLong.value ? (Number(longCount.value) || 0) : 0))
const effectiveShortCount = computed(() => (showShort.value ? (Number(shortCount.value) || 0) : 0))

const longCount = ref(props.initialLong || 0)
const shortCount = ref(props.initialShort || 0)
const accumulate = ref(Boolean(props.initialAccumulate))
const optimalMinScore = ref(
  Number.isFinite(Number(props.initialOptimalMinScore))
    ? Number(props.initialOptimalMinScore)
    : 55
)

// 方向为单选时反方向目标数强制清零（界面隐藏且不下发 params；切回双向需重新填）
const enforceDirectionCounts = () => {
  if (props.direction === 'long') shortCount.value = 0
  if (props.direction === 'short') longCount.value = 0
}
enforceDirectionCounts()
watch(() => props.direction, enforceDirectionCounts)

// 切换机器人/重新打开时同步已保存的目标数量
watch(
  () => [props.initialLong, props.initialShort],
  ([l, s]) => {
    longCount.value = l || 0
    shortCount.value = s || 0
    enforceDirectionCounts()
  }
)
watch(
  () => props.initialAccumulate,
  (v) => {
    accumulate.value = Boolean(v)
  }
)
watch(
  () => props.initialOptimalMinScore,
  (v) => {
    optimalMinScore.value = Number.isFinite(Number(v)) ? Number(v) : 55
  }
)
watch(
  () => [props.initialVolumeTopN, props.initialMcapTopN],
  ([volumeTopN, mcapTopN]) => {
    filters.value.volumeTopN = Math.min(2000, Math.max(0, Number(volumeTopN) || 0))
    filters.value.mcapTopN = Math.min(2000, Math.max(0, Number(mcapTopN) || 0))
  },
  { immediate: true }
)
const loading = ref(false)
const results = ref([])
const selectedRows = ref([])
const scanCompleted = ref(false)

const maxResultScore = computed(() => results.value.reduce(
  (m, r) => Math.max(m, Number(r.score) || 0), 0
))
const belowOptimalThreshold = computed(() => (
  scanCompleted.value
  && accumulate.value
  && results.value.length > 0
  && maxResultScore.value < Number(optimalMinScore.value || 0)
))

const startScan = async () => {
  if (effectiveLongCount.value + effectiveShortCount.value === 0) {
    ElMessage.warning(
      props.direction === 'long' ? '请设置做多目标数量'
        : props.direction === 'short' ? '请设置做空目标数量'
          : '请至少设置一个做多或做空目标数量',
    )
    return
  }

  loading.value = true
  selectedRows.value = []
  scanCompleted.value = false
  saveFilters()
  try {
    const f = filters.value
    // 单向模式只下发该方向数量（另一方向恒 0），后端只返回该方向候选
    const params = {
      long_count: effectiveLongCount.value,
      short_count: effectiveShortCount.value,
      volume_top_n: f.volumeTopN,
      mcap_max_rank: f.mcapTopN,
      optimal_min_score: Math.min(100, Math.max(0, Number(optimalMinScore.value) || 55)),
    }

    const { data } = await axios.get(`${API}/grid`, { params })

    // 把多和空合并成一个列表方便展示
    const merged = []
    data.longs.forEach(item => merged.push({ ...item, direction: 'LONG' }))
    data.shorts.forEach(item => merged.push({ ...item, direction: 'SHORT' }))

    results.value = merged
    scanCompleted.value = true
    if (merged.length === 0) {
      ElMessage.info(`无候选达到准入最低分 ${optimalMinScore.value}（或 TopN/硬过滤后为空）；可先保存目标数量启动，策略会继续按重试间隔扫描补位`)
    } else if (belowOptimalThreshold.value) {
      ElMessage.warning(`全池最高分 ${maxResultScore.value.toFixed(1)} 低于准入最低分 ${optimalMinScore.value}，最优筛选模式下不会入选`)
    }
  } catch (e) {
    ElMessage.error('扫描失败，请检查后端服务')
  } finally {
    loading.value = false
  }
}

const handleSelectionChange = (val) => {
  selectedRows.value = val
}

const confirm = () => {
  emit(
    'confirm',
    selectedRows.value,
    { long: effectiveLongCount.value, short: effectiveShortCount.value, accumulate: accumulate.value },
    {
      ...filters.value,
      optimalMinScore: Math.min(100, Math.max(0, Number(optimalMinScore.value) || 55)),
    }
  )
  onClose()
}

const onClose = () => {
  visible.value = false
}
</script>

<style scoped>
.controls {
  display: flex;
  flex-direction: column;
  gap: 12px;
  margin-bottom: 16px;
}
.control-block {
  background: var(--el-fill-color-light);
  border: 1px solid var(--el-border-color-lighter);
  border-radius: 8px;
  padding: 10px 14px;
}
.block-title {
  font-size: 12px;
  color: var(--el-text-color-secondary);
  margin-bottom: 8px;
  letter-spacing: 0.5px;
}
.filter-hint {
  margin-top: 6px;
  color: var(--el-text-color-secondary);
  font-size: 12px;
}
.fields {
  display: flex;
  align-items: center;
  gap: 16px;
  flex-wrap: wrap;
}
.field {
  display: flex;
  align-items: center;
  gap: 8px;
}
.field-label {
  font-size: 13px;
  color: var(--el-text-color-regular);
  white-space: nowrap;
}
.num-input {
  width: 130px;
}
.num-input.short {
  width: 90px;
}
.scan-btn {
  margin-left: auto;
}
.accumulate-row {
  display: flex;
  align-items: center;
  gap: 10px;
  margin-top: 8px;
}
.accumulate-hint {
  font-size: 12px;
  color: var(--el-text-color-secondary);
}
</style>