// 前端统一日志封装：业务代码请 import { logger } from '@/utils/logger'
// - info/debug：仅开发环境输出（import.meta.env.DEV）
// - warn/error：始终输出，便于线上排查
const isDev = import.meta.env?.DEV ?? false

export const logger = {
  debug(...args) {
    if (isDev) console.debug(...args)
  },
  info(...args) {
    if (isDev) console.info(...args)
  },
  warn(...args) {
    console.warn(...args)
  },
  error(...args) {
    console.error(...args)
  },
  log(...args) {
    if (isDev) console.log(...args)
  },
}

export default logger
