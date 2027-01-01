<!-- src/views/settings/Subscription.vue -->
<template>
  <div class="subscription-page">
    <div class="card">
      <h2 class="card-title">订阅与授权</h2>

      <el-alert
        v-if="!license.enforced"
        type="success"
        title="自托管版：功能完整免费"
        description="当前实例未启用授权门控，无需 License Key 即可使用全部功能。"
        :closable="false"
        show-icon
        class="status-alert"
      />

      <el-alert
        v-if="license.effective === 'expired'"
        type="error"
        title="订阅已到期"
        description="已超过离线宽限期：当前处于只读模式，禁止新建/启动机器人、回测与扫描。续费并重新激活后可恢复。"
        :closable="false"
        show-icon
        class="status-alert"
      />
      <el-alert
        v-else-if="license.effective === 'grace'"
        type="warning"
        title="离线宽限期"
        description="暂时无法连接授权服务，宽限期内功能正常；请检查网络或稍后刷新状态。"
        :closable="false"
        show-icon
        class="status-alert"
      />
      <el-alert
        v-else-if="license.effective === 'unlicensed'"
        type="info"
        title="免费版"
        description="当前使用免费版配额；输入 License Key 激活订阅以解锁更多配额与高级功能。"
        :closable="false"
        show-icon
        class="status-alert"
      />

      <el-descriptions :column="2" border class="info-table">
        <el-descriptions-item label="当前套餐">
          <el-tag :type="license.isFree ? 'info' : 'success'" effect="plain">
            {{ planLabel }}
          </el-tag>
        </el-descriptions-item>
        <el-descriptions-item label="状态">
          <el-tag :type="statusTagType" effect="plain">{{ statusLabel }}</el-tag>
        </el-descriptions-item>
        <el-descriptions-item label="License Key">
          {{ license.status?.license_key_masked || '未绑定' }}
        </el-descriptions-item>
        <el-descriptions-item label="令牌到期">
          {{ formatTime(license.status?.token_expires_at) }}
        </el-descriptions-item>
        <el-descriptions-item label="最近同步">
          {{ formatTime(license.status?.last_success_at) }}
        </el-descriptions-item>
        <el-descriptions-item label="实例 ID">
          <span class="mono">{{ license.status?.instance_id || '—' }}</span>
        </el-descriptions-item>
      </el-descriptions>

      <el-form class="activate-form" @submit.prevent="handleActivate">
        <el-form-item label="激活 License">
          <div class="activate-row">
            <el-input
              v-model="licenseKeyInput"
              placeholder="FH-XXXX-XXXX-XXXX-XXXX"
              clearable
              :disabled="busy"
            />
            <el-button type="primary" :loading="busy" @click="handleActivate">
              激活
            </el-button>
          </div>
        </el-form-item>
      </el-form>

      <div class="actions">
        <el-button :loading="license.loading" @click="handleRefresh">刷新授权状态</el-button>
        <el-button v-if="!license.isFree" type="danger" plain :disabled="busy" @click="handleDeactivate">
          解绑当前实例
        </el-button>
        <el-button v-if="purchaseUrl" type="success" @click="openPurchase">续费 / 购买订阅</el-button>
      </div>

      <el-divider />

      <h3 class="section-title">套餐配额与功能</h3>
      <el-table :data="quotaRows" size="small" class="quota-table">
        <el-table-column prop="label" label="项目" />
        <el-table-column prop="usageText" label="已使用 / 上限" />
      </el-table>
      <div class="feature-tags">
        <el-tag
          v-for="(label, key) in FEATURE_LABELS"
          :key="key"
          :type="license.hasFeature(key) ? 'success' : 'info'"
          effect="plain"
          class="feature-tag"
        >
          {{ label }}：{{ license.hasFeature(key) ? '已解锁' : '未解锁' }}
        </el-tag>
      </div>

      <p v-if="license.status?.last_error" class="last-error">
        最近错误：{{ license.status.last_error }}
      </p>
    </div>
  </div>
</template>

<script setup>
import { computed, onMounted, ref } from 'vue'
import { ElMessage, ElMessageBox } from 'element-plus'
import { useLicenseStore } from '@/stores/licenseStore'

const license = useLicenseStore()
const licenseKeyInput = ref('')
const busy = ref(false)

const purchaseUrl = import.meta.env.VITE_PURCHASE_URL || ''

const FEATURE_LABELS = {
  scanner_multi: '多因子选币 / 动态白名单',
  hedge_group: '网格多空对冲组',
  portfolio_risk: '组合级全局风控',
  backtest_export: '回测报告导出',
}

const RESOURCE_LABELS = {
  bots: '机器人数量',
  exchange_accounts: '交易所账户数量',
  backtest_concurrency: '并发回测任务数',
}

const planLabel = computed(() => {
  if (license.plan === 'free') return '免费版'
  if (license.plan === 'pro') return 'Pro 订阅'
  return license.plan
})

const statusLabel = computed(() => ({
  dev: '开发模式（不校验）',
  unlicensed: '未激活',
  active: '已激活',
  grace: '离线宽限',
  expired: '已到期',
}[license.effective] || license.effective))

const statusTagType = computed(() => ({
  dev: 'info',
  unlicensed: 'info',
  active: 'success',
  grace: 'warning',
  expired: 'danger',
}[license.effective] || 'info'))

const quotaRows = computed(() => Object.keys(RESOURCE_LABELS).map((key) => ({
  label: RESOURCE_LABELS[key],
  usageText: `${license.usage?.[key] ?? 0} / ${license.limits?.[key] ?? '—'}`,
})))

const formatTime = (value) => {
  if (!value) return '—'
  const date = new Date(value.endsWith('Z') ? value : `${value}Z`)
  return Number.isNaN(date.getTime()) ? value : date.toLocaleString()
}

const handleActivate = async () => {
  const key = licenseKeyInput.value.trim()
  if (!key) {
    ElMessage.warning('请输入 License Key')
    return
  }
  busy.value = true
  try {
    await license.activate(key)
    licenseKeyInput.value = ''
    ElMessage.success('激活成功')
  } catch (e) {
    ElMessage.error(e?.response?.data?.detail?.message || '激活失败')
  } finally {
    busy.value = false
  }
}

const handleRefresh = async () => {
  try {
    await license.refresh()
    ElMessage.success('已刷新授权状态')
  } catch (e) {
    ElMessage.error('刷新失败，请检查网络或授权服务')
  }
}

const handleDeactivate = async () => {
  try {
    await ElMessageBox.confirm('解绑后本实例将回到免费版配额，确定继续？', '解绑实例', {
      type: 'warning',
    })
  } catch {
    return
  }
  busy.value = true
  try {
    await license.deactivate()
    ElMessage.success('已解绑')
  } catch (e) {
    ElMessage.error('解绑失败')
  } finally {
    busy.value = false
  }
}

const openPurchase = () => {
  window.open(purchaseUrl, '_blank', 'noopener')
}

onMounted(() => {
  license.fetchStatus().catch(() => {})
})
</script>

<style scoped>
.subscription-page {
  display: flex;
  flex-direction: column;
  gap: 16px;
}

.card {
  background: var(--bg-card);
  border: 1px solid var(--border-color);
  border-radius: 8px;
  padding: 20px;
}

.card-title {
  margin: 0 0 16px;
  font-size: 16px;
  color: var(--text-main);
}

.status-alert {
  margin-bottom: 16px;
}

.info-table {
  margin-bottom: 16px;
}

.activate-form {
  margin-bottom: 8px;
}

.activate-row {
  display: flex;
  gap: 10px;
  width: 100%;
}

.actions {
  display: flex;
  gap: 10px;
  flex-wrap: wrap;
}

.section-title {
  margin: 0 0 10px;
  font-size: 14px;
  color: var(--text-main);
}

.feature-tags {
  margin-top: 12px;
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
}

.mono {
  font-family: monospace;
  font-size: 12px;
}

.last-error {
  margin-top: 12px;
  font-size: 12px;
  color: var(--text-muted);
}
</style>
