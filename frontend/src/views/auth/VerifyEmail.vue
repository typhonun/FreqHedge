<template>
  <div class="auth-page">
    <div class="auth-card">
      <div class="brand">
        <div class="brand-logo">FH</div>
        <h1 class="brand-title">邮箱验证</h1>
        <p class="brand-sub">{{ subtitle }}</p>
      </div>

      <div v-if="loading" class="state-box">
        <el-icon class="is-loading" :size="28"><Loading /></el-icon>
        <p>正在验证...</p>
      </div>

      <template v-else-if="success">
        <el-result icon="success" title="验证成功" :sub-title="successMsg">
          <template #extra>
            <el-button type="primary" @click="goDashboard">
              {{ auth.isLoggedIn ? '返回仪表盘' : '去登录' }}
            </el-button>
          </template>
        </el-result>
      </template>

      <template v-else>
        <el-result icon="error" title="验证失败" :sub-title="errorMsg">
          <template #extra>
            <el-button v-if="auth.isLoggedIn" @click="goDashboard">返回仪表盘</el-button>
            <el-button type="primary" @click="goLogin">去登录</el-button>
          </template>
        </el-result>
      </template>
    </div>
  </div>
</template>

<script setup>
import { ref, computed, onMounted } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { Loading } from '@element-plus/icons-vue'
import { useAuthStore } from '@/stores/authStore'

const route = useRoute()
const router = useRouter()
const auth = useAuthStore()

const token = route.query.token || ''
const loading = ref(true)
const success = ref(false)
const successMsg = ref('')
const errorMsg = ref('')

const subtitle = computed(() =>
  loading.value ? '请稍候' : success.value ? '邮箱已验证' : '链接无效或已过期'
)

const goDashboard = () => router.push('/dashboard')
const goLogin = () => router.push('/login')

onMounted(async () => {
  if (!token) {
    loading.value = false
    errorMsg.value = '链接缺少 token 参数，请从验证邮件中重新打开链接'
    return
  }
  try {
    const { message } = await auth.verifyEmail(token)
    success.value = true
    successMsg.value = message || '你的邮箱已完成验证'
  } catch (e) {
    errorMsg.value = e?.response?.data?.detail || '验证链接无效或已过期，请重新发送验证邮件'
  } finally {
    loading.value = false
  }
})
</script>

<style scoped>
.auth-page {
  min-height: 100vh; display: flex; align-items: center; justify-content: center;
  background: radial-gradient(circle at 20% 20%, #1a1f2c 0%, #0b0d12 60%); padding: 20px;
}
.auth-card {
  width: 440px; background: rgba(20,24,32,0.9);
  border: 1px solid rgba(255,255,255,0.06); border-radius: 14px;
  padding: 40px 32px; box-shadow: 0 20px 60px rgba(0,0,0,0.5);
}
.brand { text-align: center; margin-bottom: 20px; }
.brand-logo {
  width: 52px; height: 52px; border-radius: 14px;
  background: linear-gradient(135deg, #2bbdf6, #7c5cff);
  color: #fff; font-size: 26px; font-weight: 700;
  display: flex; align-items: center; justify-content: center;
  margin: 0 auto 12px;
}
.brand-title { margin: 0; font-size: 22px; color: #fff; font-weight: 600; }
.brand-sub { margin: 6px 0 0; font-size: 13px; color: #8b95a5; }
.state-box {
  display: flex; flex-direction: column; align-items: center; gap: 12px;
  color: #8b95a5; padding: 24px 0;
}
</style>
