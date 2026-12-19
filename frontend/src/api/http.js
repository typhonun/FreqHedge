// src/api/http.js
// 全局 axios 实例：统一 baseURL、token 注入与 401 处理。
// 所有业务代码应从此处引入 http 替代裸 axios，否则请求不带 token 会被后端 401。
// 同时把单例挂到全局默认实例上：未迁移的裸 `axios.get(...)` 调用也能自动带 token
// （axios 的全局拦截器对默认实例生效），401 时清 token 跳登录。
import axios from 'axios'

export const API = 'http://localhost:9000'
export const TOKEN_KEY = 'dcatp_token'

const http = axios.create({ baseURL: API })

http.interceptors.request.use((config) => {
  const token = localStorage.getItem(TOKEN_KEY)
  if (token) config.headers.Authorization = `Bearer ${token}`
  return config
})

http.interceptors.response.use(
  (res) => res,
  (err) => {
    if (err.response?.status === 401) {
      localStorage.removeItem(TOKEN_KEY)
      if (location.pathname !== '/login') location.href = '/login'
    }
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
    if (err.response?.status === 401) {
      localStorage.removeItem(TOKEN_KEY)
      if (location.pathname !== '/login') location.href = '/login'
    }
    return Promise.reject(err)
  }
)

export default http
