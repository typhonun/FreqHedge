<!-- src/views/settings/Preferences.vue -->
<template>
  <div class="preferences-page">
    <!-- 外观 -->
    <div class="card">
      <h2 class="card-title">外观</h2>

      <div class="setting-row">
        <div class="setting-label">
          <div class="setting-title">主题色</div>
          <div class="setting-desc">用于按钮、链接、选中状态等</div>
        </div>
        <div class="color-picker">
          <div
            v-for="c in presetColors"
            :key="c.value"
            :class="['color-dot', { active: prefs.primaryColor === c.value }]"
            :style="{ background: c.value }"
            :title="c.label"
            @click="prefs.primaryColor = c.value"
          />
        </div>
      </div>

      <div class="setting-row">
        <div class="setting-label">
          <div class="setting-title">界面主题</div>
          <div class="setting-desc">深色适合长时间盯盘，浅色适合明亮环境；跟随系统会随操作系统外观自动切换</div>
        </div>
        <el-radio-group :model-value="prefs.theme" @change="onThemeChange">
          <el-radio-button value="light">浅色</el-radio-button>
          <el-radio-button value="dark">深色</el-radio-button>
          <el-radio-button value="auto">跟随系统</el-radio-button>
        </el-radio-group>
      </div>
    </div>

    <!-- 交易偏好 -->
    <div class="card">
      <h2 class="card-title">交易偏好</h2>

      <div class="setting-row">
        <div class="setting-label">
          <div class="setting-title">默认杠杆</div>
          <div class="setting-desc">新建机器人时的默认杠杆倍数</div>
        </div>
        <el-input-number
          v-model="prefs.defaultLeverage"
          :min="1"
          :max="100"
          :step="1"
          style="width: 180px"
        />
      </div>

      <div class="setting-row">
        <div class="setting-label">
          <div class="setting-title">默认投入资金 (USDT)</div>
          <div class="setting-desc">新建模拟盘机器人时的默认资金</div>
        </div>
        <el-input-number
          v-model="prefs.defaultCapital"
          :min="1"
          :step="100"
          style="width: 180px"
        />
      </div>

      <div class="setting-row">
        <div class="setting-label">
          <div class="setting-title">默认开仓金额 (USDT)</div>
          <div class="setting-desc">新建机器人时的默认单笔开仓金额</div>
        </div>
        <el-input-number
          v-model="prefs.defaultStakeAmount"
          :min="1"
          :step="10"
          style="width: 180px"
        />
      </div>
    </div>

    <!-- 数据与展示 -->
    <div class="card">
      <h2 class="card-title">数据与展示</h2>

      <div class="setting-row">
        <div class="setting-label">
          <div class="setting-title">默认回测区间</div>
          <div class="setting-desc">新建机器人且无历史记录时，回测默认选择的天数</div>
        </div>
        <el-select v-model="prefs.defaultBacktestRange" style="width: 180px">
          <el-option label="7 天" value="7" />
          <el-option label="30 天" value="30" />
          <el-option label="60 天" value="60" />
          <el-option label="90 天" value="90" />
          <el-option label="180 天" value="180" />
          <el-option label="365 天" value="365" />
        </el-select>
      </div>

      <div class="setting-row">
        <div class="setting-label">
          <div class="setting-title">收益展示周期</div>
          <div class="setting-desc">仪表盘收益曲线的默认统计周期</div>
        </div>
        <el-select v-model="prefs.profitPeriod" style="width: 180px">
          <el-option label="今日" value="today" />
          <el-option label="近 7 天" value="7d" />
          <el-option label="近 30 天" value="30d" />
          <el-option label="全部" value="all" />
        </el-select>
      </div>

      <div class="setting-row">
        <div class="setting-label">
          <div class="setting-title">列表自动刷新</div>
          <div class="setting-desc">机器人列表与仪表盘的数据自动刷新间隔，关闭则仅手动刷新</div>
        </div>
        <el-select v-model="prefs.autoRefresh" style="width: 180px">
          <el-option label="关闭" :value="0" />
          <el-option label="5 秒" :value="5" />
          <el-option label="10 秒" :value="10" />
          <el-option label="30 秒" :value="30" />
          <el-option label="60 秒" :value="60" />
        </el-select>
      </div>
    </div>

    <!-- 通知偏好（待开发） -->
    <div class="card">
      <h2 class="card-title">
        通知偏好
        <el-tag type="warning" size="small" effect="plain" style="margin-left: 8px">待开发</el-tag>
      </h2>
      <p class="card-desc">通知通道（邮件 / Telegram / Webhook）尚未接入，以下开关暂不生效。</p>

      <div class="setting-row">
        <div class="setting-label">
          <div class="setting-title">止盈止损提醒</div>
          <div class="setting-desc">触发止盈/止损时发送通知</div>
        </div>
        <el-switch v-model="prefs.notifyRiskTrigger" disabled />
      </div>

      <div class="setting-row">
        <div class="setting-label">
          <div class="setting-title">开平仓提醒</div>
          <div class="setting-desc">每次开仓/平仓时发送通知</div>
        </div>
        <el-switch v-model="prefs.notifyOrder" disabled />
      </div>

      <div class="setting-row">
        <div class="setting-label">
          <div class="setting-title">机器人异常提醒</div>
          <div class="setting-desc">机器人停止、报错时发送通知</div>
        </div>
        <el-switch v-model="prefs.notifyBotError" disabled />
      </div>

      <div class="setting-row">
        <div class="setting-label">
          <div class="setting-title">每日收益报告</div>
          <div class="setting-desc">每天定时推送账户收益汇总</div>
        </div>
        <el-switch v-model="prefs.notifyDailyReport" disabled />
      </div>
    </div>

    <!-- 保存按钮 -->
    <div class="actions">
      <el-button @click="handleReset">恢复默认</el-button>
      <el-button type="primary" :loading="saving" @click="handleSave">
        保存偏好
      </el-button>
    </div>
  </div>
</template>

<script setup>
import { ref, onMounted } from 'vue'
import { ElMessage, ElMessageBox } from 'element-plus'
import { usePrefStore } from '@/stores/prefStore'

const prefStore = usePrefStore()
const prefs = prefStore.prefs   // 直接编辑 store 中的响应式对象

const presetColors = [
  { label: '默认蓝', value: '#2bbdf6' },
  { label: '青绿',   value: '#00b96b' },
  { label: '紫罗兰', value: '#8b5cf6' },
  { label: '橙',     value: '#f59e0b' },
  { label: '玫红',   value: '#ec4899' },
]

const saving = ref(false)

// 主题模式即时生效（不等保存按钮），其余偏好仍需保存
const onThemeChange = (theme) => {
  prefs.theme = theme
  prefStore.applyTheme()
}

const handleSave = async () => {
  saving.value = true
  try {
    await new Promise((r) => setTimeout(r, 200))
    prefStore.save()
    ElMessage.success('偏好已保存')
  } catch (e) {
    console.error(e)
    ElMessage.error('保存失败')
  } finally {
    saving.value = false
  }
}

const handleReset = async () => {
  try {
    await ElMessageBox.confirm('确定恢复所有偏好为默认值吗？', '提示', {
      type: 'warning',
      confirmButtonText: '恢复默认',
      cancelButtonText: '取消',
    })
  } catch {
    return
  }
  prefStore.reset()
  ElMessage.success('已恢复默认')
}

onMounted(() => {
  if (!prefStore.loaded) prefStore.load()
})
</script>

<style scoped>
.preferences-page {
  display: flex;
  flex-direction: column;
  gap: 20px;
}

.card {
  background: var(--bg-card);
  border: 1px solid var(--border-color);
  border-radius: 8px;
  padding: 24px;
}

.card-title {
  margin: 0 0 8px;
  font-size: 16px;
  font-weight: 600;
  color: var(--text-main);
}

.card-desc {
  margin: 0 0 8px;
  font-size: 12px;
  color: var(--text-muted);
}

/* 每行设置项 */
.setting-row {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 24px;
  padding: 14px 0;
  border-bottom: 1px solid var(--border-color);
}
.setting-row:last-child {
  border-bottom: none;
  padding-bottom: 0;
}
.setting-row:first-of-type {
  padding-top: 8px;
}

.setting-label {
  min-width: 0;
  flex: 1;
}

.setting-title {
  font-size: 14px;
  color: var(--text-main);
  margin-bottom: 4px;
}

.setting-desc {
  font-size: 12px;
  color: var(--text-muted);
  line-height: 1.5;
}

/* 主题色选择 */
.color-picker {
  display: flex;
  gap: 10px;
}

.color-dot {
  width: 28px;
  height: 28px;
  border-radius: 50%;
  cursor: pointer;
  border: 2px solid transparent;
  transition: all 0.2s;
  position: relative;
}

.color-dot:hover {
  transform: scale(1.1);
}

.color-dot.active {
  border-color: var(--text-main);
  box-shadow: 0 0 0 2px var(--bg-card) inset;
}

/* 底部按钮 */
.actions {
  display: flex;
  justify-content: flex-end;
  gap: 12px;
  padding: 8px 0 24px;
}
</style>
