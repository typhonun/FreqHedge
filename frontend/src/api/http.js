// src/api/http.js
// 全局 axios 实例：统一 baseURL、token 注入与 401 处理。
// 所有业务代码应从此处引入 http 替代裸 axios，否则请求不带 token 会被后端 401。
// 同时把单例挂到全局默认实例上：未迁移的裸 `axios.get(...)` 调用也能自动带 token
// （axios 的全局拦截器对默认实例生效）。
import axios from 'axios'

export const API = ''
export const TOKEN_KEY = 'dcatp_token'

let onUnauthorized = null
export function setUnauthorizedHandler(handler) {
  onUnauthorized = handler
}

let onLicenseError = null
export function setLicenseErrorHandler(handler) {
  onLicenseError = handler
}

const LICENSE_ERROR_CODES = new Set(['FEATURE_LOCKED', 'QUOTA_EXCEEDED', 'LICENSE_EXPIRED'])

function handleLicenseError(err) {
  const detail = err.response?.data?.detail || err.response?.data || {}
  if (err.response?.status === 403 && LICENSE_ERROR_CODES.has(detail.code)) {
    if (typeof onLicenseError === 'function') onLicenseError(detail)
  }
}

export function handle401() {
  localStorage.removeItem(TOKEN_KEY)
  if (typeof onUnauthorized === 'function') {
    onUnauthorized()
  } else if (location.pathname !== '/login') {
    location.href = '/login'
  }
}

const http = axios.create({ baseURL: API })

http.interceptors.request.use((config) => {
  const token = localStorage.getItem(TOKEN_KEY)
  if (token) config.headers.Authorization = `Bearer ${token}`
  return config
})

http.interceptors.response.use(
  (res) => res,
  (err) => {
    if (err.response?.status === 401) handle401()
    handleLicenseError(err)
    return Promise.reject(err)
  }
)

// 兜底：给裸 axios 默认实例也装上拦截器，未迁移的存量调用同样自动带 token
axios.interceptors.request.use((config) => {
  const token = localStorage.getItem(TOKEN_KEY)
  if (token && !config.headers.Authorization) config.headers.Authorization = `Bearer ${token}`
  return config
})
axios.interceptors.response.use(
  (res) => res,
  (err) => {
    if (err.response?.status === 401) handle401()
    handleLicenseError(err)
    return Promise.reject(err)
  }
)

export default http
