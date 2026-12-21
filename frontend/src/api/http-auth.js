// src/api/http-auth.js
import axios from 'axios'
import { API, TOKEN_KEY, handle401 } from './http'

const authApi = axios.create({ baseURL: API })

authApi.interceptors.request.use((config) => {
  const token = localStorage.getItem(TOKEN_KEY)
  if (token) config.headers.Authorization = `Bearer ${token}`
  return config
})

authApi.interceptors.response.use(
  (res) => res,
  (err) => {
    if (err.response?.status === 401) handle401()
    return Promise.reject(err)
  }
)

export { authApi }
export default authApi
