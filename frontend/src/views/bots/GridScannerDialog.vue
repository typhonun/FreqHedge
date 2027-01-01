<template>
  <el-dialog v-model="visible" title="多因子选币" width="800px" @close="onClose">
    <div class="controls">
      <div class="control-block">
        <div class="block-title">
          筛选范围
          <el-tooltip placement="top" effect="dark" content="24h成交量/市值 TopN 用于圈定候选池；市值 TopN 设 0 可关闭市值过滤（历史回测用 已收盘价×流通供应量 在永续全集内排名）。">
            <el-icon class="label-info"><InfoFilled /></el-icon>
          </el-tooltip>
        </div>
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
      </div>

      <div class="control-block">
        <div class="block-title">
          候选池过滤
          <el-tooltip placement="top" effect="dark" content="进入候选池的硬过滤：ATR 低于下限、Hurst 高于上限、ADX 高于上限（0=禁用）的币会被剔除；默认 ATR 3.0%、Hurst 0.65、ADX 禁用。">
            <el-icon class="label-info"><InfoFilled /></el-icon>
          </el-tooltip>
        </div>
        <div class="accumulate-row">
          <span class="field-label">ATR 下限%</span>
          <el-input-number
            v-model="minAtrPct" :min="0" :max="100" :step="0.1"
            size="small" controls-position="right" class="num-input short"
          />
          <span class="field-label">Hurst 上限</span>
          <el-input-number
            v-model="maxHurst" :min="0" :max="1" :step="0.05"
            size="small" controls-position="right" class="num-input short"
          />
          <span class="field-label">ADX 上限（0 禁用）</span>
          <el-input-number
            v-model="maxAdx" :min="0" :max="100" :step="1"
            size="small" controls-position="right" class="num-input short"
          />
        </div>
        <div class="accumulate-row">
          <span class="field-label">
            日线趋势过滤（1D EMA200/50）
            <el-tooltip placement="top" effect="dark" content="开启后做多剔除 1D 收盘<EMA200 或 EMA20<EMA50 且收盘<EMA50 的币；做空镜像；1D 数据不足按不通过处理。">
              <el-icon class="label-info"><InfoFilled /></el-icon>
            </el-tooltip>
          </span>
          <el-switch v-model="dailyTrendEnable" />
        </div>
      </div>

      <div class="control-block">
        <div class="block-title">
          候选池 / 开仓资格
          <el-tooltip placement="top" effect="dark">
            <template #content>
              候选池：按准入分与硬过滤进入白名单（容量=最大持仓数×3），是有资格开仓的备选集合。<br/>
              开仓资格：还需 评分达标 + 新鲜信号 + 位置过滤 + 未冷却 + 有空余槽位 才真正开仓。<br/>
              所以白名单有币未开仓属正常（槽位满 / 无信号 / 分数回落 / 位置过高 / 冷却中）。<br/>
              多因子固定批量累积：每轮最多新增 3 个达标候选，逐步填满候选池（不提供最优/普通切换）。<br/>
              每轮新增/替换、未持仓淘汰轮数、滞回容差为高级内部参数，按默认内置，可通过配置文件覆盖。
            </template>
            <el-icon class="label-info"><InfoFilled /></el-icon>
          </el-tooltip>
        </div>
        <div class="accumulate-row">
          <span class="field-label">
            准入最低分
            <el-tooltip placement="top" effect="dark" content="入选白名单与开仓准入的最低评分（默认 55）。">
              <el-icon class="label-info"><InfoFilled /></el-icon>
            </el-tooltip>
          </span>
          <el-input-number
            v-model="optimalMinScore" :min="0" :max="100"
            size="small" controls-position="right" class="num-input short"
          />
          <template v-if="showLong">
            <span class="field-label">
              做多位置上限
              <el-tooltip placement="top" effect="dark" content="首仓位置过滤：做多拒绝区间位置高于该上限（默认 0.85）。">
                <el-icon class="label-info"><InfoFilled /></el-icon>
              </el-tooltip>
            </span>
            <el-input-number
              v-model="entryMaxRangePosLong" :min="0" :max="1" :step="0.05"
              size="small" controls-position="right" class="num-input short"
            />
          </template>
          <template v-if="showShort">
            <span class="field-label">
              做空位置下限
              <el-tooltip placement="top" effect="dark" content="首仓位置过滤：做空拒绝区间位置低于该下限（默认 0.15）。">
                <el-icon class="label-info"><InfoFilled /></el-icon>
              </el-tooltip>
            </span>
            <el-input-number
              v-model="entryMinRangePosShort" :min="0" :max="1" :step="0.05"
              size="small" controls-position="right" class="num-input short"
            />
          </template>
        </div>
        <div class="accumulate-row">
          <span class="field-label">
            定时刷新间隔(h)
            <el-tooltip placement="top" effect="dark" content="候选池定时兜底刷新间隔（小时）；兜底刷新（信号驱动为主）、0=仅平仓/信号触发、满仓自动降频（间隔×3）。">
              <el-icon class="label-info"><InfoFilled /></el-icon>
            </el-tooltip>
          </span>
          <el-input-number
            v-model="dynamicWhitelistIntervalHours" :min="0" :max="24" :step="1" :precision="0"
            size="small" controls-position="right" class="num-input short"
          />
          <span class="field-label">
            换币评分增益（0 关闭）
            <el-tooltip placement="top" effect="dark" content="替换未持仓成员时新候选须高出被替换者至少该分值，避免抖动换手；0=关闭。">
              <el-icon class="label-info"><InfoFilled /></el-icon>
            </el-tooltip>
          </span>
          <el-input-number
            v-model="swapMinScoreGain" :min="0" :max="100" :step="1" :precision="1"
            size="small" controls-position="right" class="num-input short"
          />
        </div>
        <el-button type="primary" :loading="loading" @click="startScan" class="scan-btn">
          {{ loading ? '扫描中...' : '立即扫描' }}
        </el-button>
      </div>
      <div
        v-if="belowOptimalThreshold"
        class="filter-hint"
        style="color: var(--el-color-warning);"
      >
        全池最高分 {{ maxResultScore.toFixed(1) }} 低于当前准入最低分 {{ optimalMinScore }}，不会入选；
        请降低准入最低分（也可先保存启动，策略会继续按重试间隔扫描，有达标币时自动填入白名单）
      </div>
      <div v-if="directionHint" class="filter-hint">{{ directionHint }}</div>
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
      description="当前没有通过风控硬过滤的币种；可保存启动，动态白名单会按设定周期继续扫描补位。"
      :image-size="80"
    />

    <template #footer>
      <el-button @click="onClose">取消</el-button>
      <el-button
        type="primary"
        @click="confirm"
      >
        {{ selectedRows.length ? `确认选择 (已选 ${selectedRows.length} 个)` : '保存并启动动态筛选' }}
      </el-button>
    </template>
  </el-dialog>
</template>

<script setup>
import { ref, watch, computed } from 'vue'
import axios from 'axios'
import { ElMessage } from 'element-plus'
import { InfoFilled } from '@element-plus/icons-vue'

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

const props = defineProps({
  initialVolumeTopN: { type: Number, default: 200 },
  initialMcapTopN: { type: Number, default: 200 },
  initialOptimalMinScore: { type: Number, default: 55 },
  initialMinAtrPct: { type: Number, default: 3 },
  initialMaxHurst: { type: Number, default: 0.65 },
  initialMaxAdx: { type: Number, default: 0 },
  initialDailyTrendEnable: { type: Boolean, default: false },
  initialEntryMaxRangePosLong: { type: Number, default: 0.85 },
  initialEntryMinRangePosShort: { type: Number, default: 0.15 },
  initialPerRoundBatch: { type: Number, default: 0 },
  initialDynamicWhitelistIntervalHours: { type: Number, default: 2 },
  initialSwapMinScoreGain: { type: Number, default: 5 },
  initialEvictStaleRounds: { type: Number, default: 2 },
  initialEvictHysteresis: { type: Number, default: 5 },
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
const optimalMinScore = ref(
  Number.isFinite(Number(props.initialOptimalMinScore))
    ? Number(props.initialOptimalMinScore)
    : 55
)
const minAtrPct = ref(Number.isFinite(Number(props.initialMinAtrPct)) ? Number(props.initialMinAtrPct) : 3)
const maxHurst = ref(Number.isFinite(Number(props.initialMaxHurst)) ? Number(props.initialMaxHurst) : 0.65)
const maxAdx = ref(Number.isFinite(Number(props.initialMaxAdx)) ? Number(props.initialMaxAdx) : 0)
const dailyTrendEnable = ref(Boolean(props.initialDailyTrendEnable))
const entryMaxRangePosLong = ref(
  Number.isFinite(Number(props.initialEntryMaxRangePosLong)) ? Number(props.initialEntryMaxRangePosLong) : 0.85
)
const entryMinRangePosShort = ref(
  Number.isFinite(Number(props.initialEntryMinRangePosShort)) ? Number(props.initialEntryMinRangePosShort) : 0.15
)
const perRoundBatch = ref(
  Number.isFinite(Number(props.initialPerRoundBatch)) ? Number(props.initialPerRoundBatch) : 0
)
const dynamicWhitelistIntervalHours = ref(
  Number.isFinite(Number(props.initialDynamicWhitelistIntervalHours))
    ? Number(props.initialDynamicWhitelistIntervalHours)
    : 2
)
const swapMinScoreGain = ref(
  Number.isFinite(Number(props.initialSwapMinScoreGain)) ? Number(props.initialSwapMinScoreGain) : 5
)
const evictStaleRounds = ref(
  Number.isFinite(Number(props.initialEvictStaleRounds)) ? Number(props.initialEvictStaleRounds) : 2
)
const evictHysteresis = ref(
  Number.isFinite(Number(props.initialEvictHysteresis)) ? Number(props.initialEvictHysteresis) : 5
)

watch(
  () => props.initialOptimalMinScore,
  (v) => {
    optimalMinScore.value = Number.isFinite(Number(v)) ? Number(v) : 55
  }
)
watch(
  () => props.initialMinAtrPct,
  (v) => {
    minAtrPct.value = Number.isFinite(Number(v)) ? Number(v) : 3
  }
)
watch(
  () => props.initialMaxHurst,
  (v) => {
    maxHurst.value = Number.isFinite(Number(v)) ? Number(v) : 0.65
  }
)
watch(
  () => props.initialMaxAdx,
  (v) => {
    maxAdx.value = Number.isFinite(Number(v)) ? Number(v) : 0
  }
)
watch(
  () => props.initialDailyTrendEnable,
  (v) => {
    dailyTrendEnable.value = Boolean(v)
  }
)
watch(
  () => props.initialEntryMaxRangePosLong,
  (v) => {
    entryMaxRangePosLong.value = Number.isFinite(Number(v)) ? Number(v) : 0.85
  }
)
watch(
  () => props.initialEntryMinRangePosShort,
  (v) => {
    entryMinRangePosShort.value = Number.isFinite(Number(v)) ? Number(v) : 0.15
  }
)
watch(
  () => props.initialPerRoundBatch,
  (v) => {
    perRoundBatch.value = Number.isFinite(Number(v)) ? Number(v) : 0
  }
)
watch(
  () => props.initialDynamicWhitelistIntervalHours,
  (v) => {
    dynamicWhitelistIntervalHours.value = Number.isFinite(Number(v)) ? Number(v) : 2
  }
)
watch(
  () => props.initialSwapMinScoreGain,
  (v) => {
    swapMinScoreGain.value = Number.isFinite(Number(v)) ? Number(v) : 5
  }
)
watch(
  () => props.initialEvictStaleRounds,
  (v) => {
    evictStaleRounds.value = Number.isFinite(Number(v)) ? Number(v) : 2
  }
)
watch(
  () => props.initialEvictHysteresis,
  (v) => {
    evictHysteresis.value = Number.isFinite(Number(v)) ? Number(v) : 5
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
  && results.value.length > 0
  && maxResultScore.value < Number(optimalMinScore.value || 0)
))

const startScan = async () => {
  loading.value = true
  selectedRows.value = []
  scanCompleted.value = false
  saveFilters()
  try {
    const f = filters.value
    const params = {
      volume_top_n: f.volumeTopN,
      mcap_max_rank: f.mcapTopN,
      optimal_min_score: Math.min(100, Math.max(0, Number(optimalMinScore.value) || 55)),
      min_atr_pct: Math.max(0, Number(minAtrPct.value) || 0),
      max_hurst: Number(maxHurst.value) || 0,
      max_adx: Math.max(0, Number(maxAdx.value) || 0),
      daily_trend_enable: Boolean(dailyTrendEnable.value),
      daily_ema_fast: 20,
      daily_ema_mid: 50,
      daily_ema_slow: 200,
    }

    const { data } = await axios.get(`${API}/grid`, { params })

    // 按当前机器人方向只展示该方向的候选
    const merged = []
    if (showLong.value) {
      data.longs.forEach(item => merged.push({ ...item, direction: 'LONG' }))
    }
    if (showShort.value) {
      data.shorts.forEach(item => merged.push({ ...item, direction: 'SHORT' }))
    }

    results.value = merged
    scanCompleted.value = true
    if (merged.length === 0) {
      ElMessage.info(`无候选达到准入最低分 ${optimalMinScore.value}（或 TopN/硬过滤后为空）；可先保存启动，策略会继续按重试间隔扫描补位`)
    } else if (belowOptimalThreshold.value) {
      ElMessage.warning(`全池最高分 ${maxResultScore.value.toFixed(1)} 低于准入最低分 ${optimalMinScore.value}，不会入选`)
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
    { accumulate: false },
    {
      ...filters.value,
      optimalMinScore: Math.min(100, Math.max(0, Number(optimalMinScore.value) || 55)),
      minAtrPct: Math.max(0, Number(minAtrPct.value) || 0),
      maxHurst: Number(maxHurst.value) || 0,
      maxAdx: Math.max(0, Number(maxAdx.value) || 0),
      dailyTrendEnable: Boolean(dailyTrendEnable.value),
      entryMaxRangePosLong: Math.min(1, Math.max(0, Number(entryMaxRangePosLong.value) || 0)),
      entryMinRangePosShort: Math.min(1, Math.max(0, Number(entryMinRangePosShort.value) || 0)),
      perRoundBatch: Math.max(0, Number(perRoundBatch.value) || 0),
      dynamicWhitelistIntervalHours: Math.max(0, Math.min(24, Math.round(Number(dynamicWhitelistIntervalHours.value) || 0))),
      swapMinScoreGain: Math.max(0, Number(swapMinScoreGain.value) || 0),
      evictStaleRounds: Math.max(0, Math.round(Number(evictStaleRounds.value) || 0)),
      evictHysteresis: Math.max(0, Number(evictHysteresis.value) || 0),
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
  display: inline-flex;
  align-items: center;
  gap: 3px;
  font-size: 13px;
  color: var(--el-text-color-regular);
  white-space: nowrap;
}
.label-info {
  margin-left: 3px;
  color: var(--el-color-info);
  cursor: help;
  font-size: 13px;
  vertical-align: middle;
  transition: color 0.2s;
}
.label-info:hover {
  color: var(--el-color-primary);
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