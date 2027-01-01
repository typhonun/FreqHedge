// src/stores/authStore.js
import { defineStore } from 'pinia'
import { TOKEN_KEY } from '@/api/http'
import { authApi } from '@/api/http-auth'
import { useLicenseStore } from '@/stores/licenseStore'

const api = authApi

export const useAuthStore = defineStore('auth', {
  state: () => ({
    user: null,
    token: localStorage.getItem(TOKEN_KEY) || '',
    initialized: false,
  }),
  getters: {
    isLoggedIn: (s) => !!s.token,
  },
  actions: {
    async register({ email, password, nickname }) {
      const { data } = await api.post('/auth/register', { email, password, nickname })
      this._setAuth(data)
    },
    async login({ email, password }) {
      const { data } = await api.post('/auth/login', { email, password })
      this._setAuth(data)
    },
    async fetchMe() {
      if (!this.token) return
      try {
        const { data } = await api.get('/auth/me')
        this.user = data
      } catch (e) {
        // 只有明确 401 才判定登录失效并登出；网络抖动/5xx 不清 token，
        // 避免刷新瞬间一次失败导致后续请求全部裸奔 401。
        if (e?.response?.status === 401) this.logout()
      } finally {
        this.initialized = true
      }
    },
    async updateProfile(nickname) {
      const { data } = await api.put('/auth/profile', { nickname })
      // 更新本地 user
      this.user = { ...this.user, ...data }
      return data
    },
    async changePassword(oldPassword, newPassword) {
      await api.post('/auth/change-password', {
        old_password: oldPassword,
        new_password: newPassword,
      })
    },
    async sendVerifyEmail() {
      await api.post('/auth/send-verify')
    },
    async verifyEmail(token) {
      const { data } = await api.post('/auth/verify', { token })
      // 若当前已登录，刷新用户信息拿到 is_verified
      if (this.token) await this.fetchMe()
      return data
    },
    async forgot(email) {
      const { data } = await api.post('/auth/forgot', { email })
      return data      // ★ 把后端的响应返回出去
    },
    async reset(token, newPassword) {
      await api.post('/auth/reset', { token, new_password: newPassword })
    },
    logout() {
      this.token = ''
      this.user = null
      localStorage.removeItem(TOKEN_KEY)
    },
    _setAuth({ access_token, user }) {
      this.token = access_token
      this.user = user
      localStorage.setItem(TOKEN_KEY, access_token)
      useLicenseStore().fetchStatus().catch(() => {})
    },
  },
})

export { authApi }