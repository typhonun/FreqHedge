<template>
  <el-dialog v-model="visible" title="对冲选币（高波动 · 低方向性）" width="860px" @close="onClose">
    <div class="controls">
      <div class="control-block">
        <div class="block-title">筛选范围</div>
        <div class="fields">
          <div class="field">
            <span class="field-label">24h成交量 TopN</span>
            <el-input-number
              v-model="filters.volumeTopN" :min="50" :max="2000"
              size="small" controls-position="right" class="num-input"
            />
          </div>
          <div class="field">
            <span class="field-label">市值 TopN</span>
            <el-input-number
              v-model="filters.mcapTopN" :min="50" :max="2000"
              size="small" controls-position="right" class="num-input"
            />
          </div>
          <div class="field">
            <span class="field-label">返回数量</span>
            <el-input-number
              v-model="count" :min="1" :max="50"
              size="small" controls-position="right" class="num-input short"
            />
          </div>
          <el-button type="primary" :loading="loading" @click="startScan" class="scan-btn">
            {{ loading ? '扫描中...' : '立即扫描' }}
          </el-button>
        </div>
      </div>
    </div>

    <div class="hedge-tip">
      对冲模式寻找「高波动率 + 低方向性」的币种：ATR 越高、ADX 越低（&lt;20 为震荡市）、
      EMA 均线越纠缠、Hurst 越低（均值回归）评分越高。确认后将创建多/空两个机器人对冲同一交易对。
    </div>

    <el-table
      v-if="results.length > 0"
      :data="results"
      height="380"
      border
      highlight-current-row
      @row-click="handleRowClick"
    >
      <el-table-column label="选择" width="60" align="center">
        <template #default="{ row }">
          <el-radio
            :model-value="selectedRow === row ? row.symbol : ''"
            :label="row.symbol"
            @change="selectedRow = row"
          />
        </template>
      </el-table-column>

      <el-table-column prop="symbol" label="币种" min-width="130" />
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

    <template #footer>
      <el-button @click="onClose">取消</el-button>
      <el-button type="primary" :disabled="!selectedRow" @click="confirm">
        确认选择{{ selectedRow ? `（${selectedRow.symbol}）` : '' }}
      </el-button>
    </template>
  </el-dialog>
</template>

<script setup>
import { ref } from 'vue'
import axios from 'axios'
import { ElMessage } from 'element-plus'

const API = 'http://localhost:9000/api/scanner'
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
  f.volumeTopN = Math.min(2000, Math.max(50, Number(f.volumeTopN) || 200))
  f.mcapTopN = Math.min(2000, Math.max(50, Number(f.mcapTopN) || 200))
  return f
}

const saveFilters = () => {
  try {
    localStorage.setItem(FILTER_STORAGE_KEY, JSON.stringify(filters))
  } catch (e) { /* ignore */ }
}

const emit = defineEmits(['confirm'])
const visible = defineModel({ type: Boolean, default: false })

const count = ref(10)
const loading = ref(false)
const results = ref([])
const selectedRow = ref(null)
const filters = ref(loadFilters())

const startScan = async () => {
  loading.value = true
  saveFilters()
  selectedRow.value = null
  try {
    const f = filters.value
    const params = {
      count: count.value,
      volume_top_n: f.volumeTopN,
      mcap_max_rank: f.mcapTopN,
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

const handleRowClick = (row) => {
  selectedRow.value = row
}

const confirm = () => {
  if (!selectedRow.value) return
  emit('confirm', [selectedRow.value])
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
.hedge-tip {
  font-size: 12px;
  color: var(--el-text-color-secondary);
  background: var(--el-fill-color-lighter);
  border-radius: 6px;
  padding: 8px 12px;
  margin-bottom: 12px;
  line-height: 1.6;
}
</style>
