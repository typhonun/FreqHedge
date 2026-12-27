<template>
  <el-dialog v-model="visible" title="对冲选币（高波动 · 低方向性）" width="920px" @close="onClose">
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
          <div class="field">
            <span class="field-label">目标交易对数</span>
            <el-input-number
              v-model="targetCount" :min="1" :max="50"
              size="small" controls-position="right" class="num-input short"
            />
          </div>
          <el-button type="primary" :loading="loading" @click="startScan" class="scan-btn">
            {{ loading ? '扫描中...' : '立即扫描' }}
          </el-button>
        </div>
        <div class="filter-hint">市值 TopN 设为 0 可关闭市值过滤；历史回测使用「已收盘价 × 流通供应量」在永续全集内排名。</div>
      </div>

      <div class="control-block">
        <div class="block-title">筛选模式（与多因子同口径，评分为对冲方向中性单榜）</div>
        <div class="accumulate-row">
          <el-checkbox v-model="accumulate" size="small">
            最优筛选模式
          </el-checkbox>
          <span class="accumulate-hint">
            {{ accumulate
              ? '每轮按全池对冲评分取最高且达标的 1 个逐步加入白名单，持仓钉住，未持仓可被更优候选替换，最多累积到目标交易对数'
              : '勾选后：每轮只新增 1 个达标的最高分交易对，逐步累积到目标交易对数；未勾选按目标交易对数每轮补齐，持仓钉住' }}
          </span>
        </div>
        <div v-if="accumulate" class="accumulate-row">
          <span class="field-label">最优入选分</span>
          <el-input-number
            v-model="optimalMinScore" :min="0" :max="100"
            size="small" controls-position="right" class="num-input short"
          />
          <span class="accumulate-hint">对冲评分尺度高于多因子，建议 60~70；每轮只新增分数 ≥ 该值的最高分交易对，没有达标的就不补位</span>
        </div>
        <div class="filter-hint">
          目标交易对数 = 最大对冲对数（同时持有的对冲交易对数），每对含多/空两腿，资金按 N 对均摊。已持仓交易对钉住，未持仓可被更优候选替换；通过硬过滤的候选不足时实际数量会少于目标。
        </div>
      </div>
    </div>

    <div class="hedge-tip">
      对冲模式寻找「高波动率 + 低方向性」的币种：ATR 越高、ADX 越低（&lt;20 为震荡市）、
      EMA 均线越纠缠、Hurst 越低（均值回归）评分越高。确认后将为每个选中交易对创建多/空两个机器人。
    </div>

    <div v-if="scoreStats" class="score-stats">
      候选分数分布：最高 <b>{{ scoreStats.max.toFixed(1) }}</b> / 中位 <b>{{ scoreStats.median.toFixed(1) }}</b> / 最低 <b>{{ scoreStats.min.toFixed(1) }}</b>（共 {{ scoreStats.count }} 个）
      <span class="score-stats__hint">· 对冲评分普遍高于多因子，最优入选分建议 60~70</span>
    </div>

    <el-table
      v-if="results.length > 0"
      :data="results"
      height="360"
      border
      @selection-change="handleSelectionChange"
    >
      <el-table-column type="selection" width="45" :selectable="isRowSelectable" />

      <el-table-column prop="symbol" label="币种" min-width="140">
        <template #default="{ row }">
          <span :style="isRowTaken(row) ? 'color:var(--el-text-color-disabled)' : ''">{{ row.symbol }}<span v-if="isRowTaken(row)" style="margin-left:6px;font-size:12px;">（已有机器人占用·禁选）</span></span>
        </template>
      </el-table-column>
      <el-table-column prop="score" label="对冲评分" width="90" sortable align="center" />
      <el-table-column prop="atr_pct" label="ATR%" width="80" align="center" />
      <el-table-column prop="adx" label="ADX" width="80" align="center" />
      <el-table-column label="EMA斜率%" width="100" align="center">
        <template #default="{ row }">
          {{ row.ema_slope_pct != null ? row.ema_slope_pct : '-' }}
        </template>
      </el-table-column>
      <el-table-column prop="hurst" label="Hurst" width="80" align="center" />
      <el-table-column label="趋势" width="80" align="center">
        <template #default="{ row }">
          <el-tag
            :type="row.regime === 'range' ? 'success' : 'warning'"
            size="small"
          >
            {{ row.regime === 'range' ? '震荡' : row.regime === 'up' ? '上行' : '下行' }}
          </el-tag>
        </template>
      </el-table-column>
      <el-table-column prop="rsi" label="RSI" width="70" align="center" />
      <el-table-column prop="z_score" label="Z-Score" width="90" align="center" />
      <el-table-column label="区间位置" width="90" align="center">
        <template #default="{ row }">
          {{ row.range_pos != null ? Math.round(row.range_pos * 100) + '%' : '-' }}
        </template>
      </el-table-column>
      <el-table-column label="资金费率%" width="95" align="center">
        <template #default="{ row }">
          {{ row.funding_rate_pct != null ? row.funding_rate_pct + '%' : '-' }}
        </template>
      </el-table-column>
    </el-table>
    <el-empty
      v-else
      description="当前没有通过风控硬过滤的币种；可保存目标交易对数启动，动态白名单会按设定周期继续扫描。"
      :image-size="80"
    />

    <template #footer>
      <el-button @click="onClose">取消</el-button>
      <el-button
        type="primary"
        :disabled="!selectedRows.length && targetCount < 1"
        @click="confirm"
      >
        {{ selectedRows.length
          ? `确认选择 (已选 ${selectedRows.length} 对)`
          : '保存目标并启动动态筛选' }}
      </el-button>
    </template>
  </el-dialog>
</template>

<script setup>
import { ref, computed, watch } from 'vue'
import axios from 'axios'
import { ElMessage } from 'element-plus'

const API = '/api/scanner'
const FILTER_STORAGE_KEY = 'grid_hedge_scanner_filters_v1'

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

const saveFilters = () => {
  try {
    localStorage.setItem(FILTER_STORAGE_KEY, JSON.stringify(filters.value))
  } catch (e) { /* ignore */ }
}

const props = defineProps({
  initialVolumeTopN: { type: Number, default: 200 },
  initialMcapTopN: { type: Number, default: 200 },
  initialTargetCount: { type: Number, default: 2 },
  initialAccumulate: { type: Boolean, default: false },
  initialOptimalMinScore: { type: Number, default: 65 },
  // 已被占用交易对 {pair: ['long'|'short']}：任一方向已占则对冲双腿会冲突，禁选
  takenPairs: { type: Object, default: () => ({}) },
})
const isRowTaken = (row) => (props.takenPairs?.[row.symbol]?.length || 0) > 0
const isRowSelectable = (row) => !isRowTaken(row)
const emit = defineEmits(['confirm'])
const visible = defineModel({ type: Boolean, default: false })
const filters = ref(loadFilters())

const targetCount = ref(Math.max(1, Number(props.initialTargetCount) || 2))
const accumulate = ref(Boolean(props.initialAccumulate))
const optimalMinScore = ref(Math.min(100, Math.max(0, Number(props.initialOptimalMinScore) || 65)))
const loading = ref(false)
const results = ref([])
const selectedRows = ref([])

watch(
  () => [props.initialVolumeTopN, props.initialMcapTopN],
  ([volumeTopN, mcapTopN]) => {
    filters.value.volumeTopN = Math.min(2000, Math.max(0, Number(volumeTopN) || 0))
    filters.value.mcapTopN = Math.min(2000, Math.max(0, Number(mcapTopN) || 0))
  },
  { immediate: true }
)
watch(
  () => props.initialTargetCount,
  (value) => {
    targetCount.value = Math.max(1, Number(value) || 2)
  }
)
watch(
  () => props.initialAccumulate,
  (value) => { accumulate.value = Boolean(value) }
)
watch(
  () => props.initialOptimalMinScore,
  (value) => {
    optimalMinScore.value = Math.min(100, Math.max(0, Number(value) || 65))
  }
)

const scoreStats = computed(() => {
  const vals = results.value
    .map((row) => Number(row.score))
    .filter((v) => Number.isFinite(v))
  if (!vals.length) return null
  const sorted = [...vals].sort((a, b) => a - b)
  const mid = Math.floor(sorted.length / 2)
  const median = sorted.length % 2 ? sorted[mid] : (sorted[mid - 1] + sorted[mid]) / 2
  return { max: sorted[sorted.length - 1], min: sorted[0], median, count: sorted.length }
})

const startScan = async () => {
  loading.value = true
  saveFilters()
  selectedRows.value = []
  try {
    const f = filters.value
    // 多选需要更多候选：按目标对数放大返回数量（上限 50）
    const scanCount = Math.min(50, Math.max(20, (Number(targetCount.value) || 1) * 3))
    const params = {
      count: scanCount,
      volume_top_n: f.volumeTopN,
      mcap_max_rank: f.mcapTopN,
      optimal_min_score: Math.min(100, Math.max(0, Number(optimalMinScore.value) || 65)),
    }
    const { data } = await axios.get(`${API}/hedge`, { params })
    results.value = data.candidates || []
    if (results.value.length === 0) {
      ElMessage.warning('当前市场没有符合对冲条件的币种，请尝试放宽筛选范围或稍后重试')
    }
  } catch (e) {
    ElMessage.error('对冲扫描失败，请检查后端服务')
  } finally {
    loading.value = false
  }
}

const handleSelectionChange = (rows) => {
  selectedRows.value = rows
  // 多选数量不得超过目标交易对数：超出时自动提升目标数量并提示
  if (rows.length > targetCount.value) {
    targetCount.value = rows.length
    ElMessage.info(`已选 ${rows.length} 对，目标交易对数自动提升为 ${rows.length}`)
  }
}

const confirm = () => {
  const finalTarget = Math.max(
    1,
    Number(targetCount.value) || 1,
    selectedRows.value.length,
  )
  emit('confirm', [...selectedRows.value], {
    ...filters.value,
    targetCount: finalTarget,
    accumulate: accumulate.value,
    optimalMinScore: optimalMinScore.value,
  })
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
  margin-bottom: 12px;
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
  margin-bottom: 6px;
  flex-wrap: wrap;
}
.accumulate-hint {
  font-size: 12px;
  color: var(--el-text-color-secondary);
}
.hedge-tip {
  font-size: 12px;
  color: var(--el-text-color-secondary);
  background: var(--el-fill-color-lighter);
  border-radius: 6px;
  padding: 8px 12px;
  margin-bottom: 10px;
  line-height: 1.6;
}
.score-stats {
  font-size: 12px;
  color: var(--el-text-color-regular);
  margin-bottom: 8px;
}
.score-stats__hint {
  color: var(--el-text-color-secondary);
  margin-left: 6px;
}
</style>
