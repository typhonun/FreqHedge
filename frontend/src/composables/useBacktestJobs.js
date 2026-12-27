// ══════════════════════════════════════════════════════════════
// 回测/下载任务编排（自 BotConfig.vue 外提，P1-4A）
// 含：job 轮询（download/backtest 的 start/progress/logs/cancel）、
// restoreActiveJobs 恢复、sessionStorage 兜底、回测区间状态。
// 后端 job 状态机见 backend/app/services/backtest_job.py；
// 本模块仅做 UI 侧编排与轮询节流，不定义任务语义。
// ══════════════════════════════════════════════════════════════
import axios from 'axios'
import { ElMessage, ElMessageBox } from 'element-plus'
import { computed, nextTick, ref, watch } from 'vue'

import {
  cancelBacktest,
  cancelDownload,
  downloadBacktestLogs,
  downloadBacktestReport,
  getBacktestProgress,
  getDownloadProgress,
  getJobLogs,
  listBotJobs,
  startBacktest,
  startDownload,
} from '@/api/backtest.js'
import { logger } from '@/utils/logger'
import { usePrefStore } from '@/stores/prefStore'

const STORAGE_KEY = 'backtest_range_v1'
const STORAGE_KEY_NEW = 'backtest_range_new_v1'

function fmtYMD(d) {
  const y = d.getFullYear()
  const m = String(d.getMonth() + 1).padStart(2, '0')
  const day = String(d.getDate()).padStart(2, '0')
  return `${y}${m}${day}`
}

function defaultRange(days = 60) {
  const span = Number(days) > 0 ? Number(days) : 60
  const end = new Date()
  const start = new Date()
  start.setDate(end.getDate() - span)
  return [fmtYMD(start), fmtYMD(end)]
}

function loadSavedRange(id) {
  try {
    const key = id ? `${STORAGE_KEY}_${id}` : STORAGE_KEY_NEW
    const raw = localStorage.getItem(key)
    if (!raw) return null
    const arr = JSON.parse(raw)
    if (
      Array.isArray(arr) &&
      arr.length === 2 &&
      typeof arr[0] === 'string' &&
      typeof arr[1] === 'string'
    ) {
      return arr
    }
  } catch (e) {
    logger.warn('[backtest] load saved range failed:', e)
  }
  return null
}

function saveRange(id, range) {
  if (!Array.isArray(range) || range.length !== 2) return
  try {
    const key = id ? `${STORAGE_KEY}_${id}` : STORAGE_KEY_NEW
    localStorage.setItem(key, JSON.stringify(range))
  } catch (e) {
    logger.warn('[backtest] save range failed:', e)
  }
}

function parseYYYYMMDD(s) {
  if (typeof s !== 'string' || s.length !== 8) return null
  const y = Number(s.slice(0, 4))
  const m = Number(s.slice(4, 6)) - 1
  const d = Number(s.slice(6, 8))
  return new Date(y, m, d)
}

/**
 * 创建回测编排状态机。
 * deps 注入：
 * - botId: ComputedRef<string|undefined>
 * - getSyncConfig: () => Promise<boolean>（回测/下载前的配置同步，4B 提供）
 * - getHedgePayloads: () => Array|null（对冲临时腿载荷，4B 提供）
 * - getIsHedge: () => boolean / getIsDraft / getStrategyType / getDirection / getTimeframe
 * - getBotBaseInfo: () => object（交易模式与已选交易对校验）
 * - getPairSelectMode: () => string
 * - getStrategyConfig: () => object（hedge_peer_id / hedge_side 读取）
 * - formatElapsed: (sec) => string
 * - onBacktestFinished: () => Promise<void>|void（回测结束补同步回调，4B 提供）
 */
export function useBacktestJobs(deps) {
  const {
    botId,
    getSyncConfig,
    getHedgePayloads,
    getIsHedge,
    getIsDraft,
    getStrategyType,
    getDirection,
    getTimeframe,
    getBotBaseInfo,
    getPairSelectMode,
    getStrategyConfig,
    formatElapsed,
  } = deps

  // ── 回测区间状态 ──
  // 「偏好-默认回测区间」仅在无该 bot 历史记录时生效；rangePreset 初始值与之一致
  const prefDays = computed(() => {
    const d = Number(usePrefStore().prefs.defaultBacktestRange)
    return [7, 30, 60, 90, 180, 365].includes(d) ? d : 60
  })
  const rangePreset = ref(String(prefDays.value))
  const currentBotIdForStorage = computed(() => botId.value || null)
  const backtestRange = ref(
    loadSavedRange(currentBotIdForStorage.value) || defaultRange(prefDays.value)
  )
  const customStart = ref('')
  const customEnd = ref('')

  const displayRange = computed(() => {
    const r = backtestRange.value
    if (!Array.isArray(r) || r.length !== 2) return '未选择'
    const fmt = (s) => {
      if (typeof s === 'string' && s.length === 8) {
        return `${s.slice(0, 4)}-${s.slice(4, 6)}-${s.slice(6, 8)}`
      }
      try {
        const d = new Date(s)
        return `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, '0')}-${String(d.getDate()).padStart(2, '0')}`
      } catch {
        return String(s)
      }
    }
    return `${fmt(r[0])} ~ ${fmt(r[1])}`
  })

  watch(
    backtestRange,
    (val) => {
      if (Array.isArray(val) && val.length === 2) {
        customStart.value = val[0]
        customEnd.value = val[1]
      }
    },
    { immediate: true }
  )

  const onBacktestRangeChange = (val) => {
    const next = val || defaultRange(prefDays.value)
    backtestRange.value = next
    saveRange(currentBotIdForStorage.value, next)
  }

  const onCustomDateChange = () => {
    if (!customStart.value || !customEnd.value) return
    if (Number(customStart.value) > Number(customEnd.value)) {
      const tmp = customStart.value
      customStart.value = customEnd.value
      customEnd.value = tmp
    }
    backtestRange.value = [customStart.value, customEnd.value]
    onBacktestRangeChange(backtestRange.value)
  }

  const onPresetChange = (val) => {
    if (val === 'custom') {
      if (!customStart.value || !customEnd.value) {
        customStart.value = backtestRange.value?.[0] || ''
        customEnd.value = backtestRange.value?.[1] || ''
      }
      return
    }
    const days = Number(val)
    if (!Number.isFinite(days) || days <= 0) return
    const end = new Date()
    const start = new Date()
    start.setDate(end.getDate() - days)
    const range = [fmtYMD(start), fmtYMD(end)]
    backtestRange.value = range
    onBacktestRangeChange(range)
  }

  const disabledStartDate = (date) => {
    if (date.getTime() > Date.now()) return true
    if (customEnd.value) {
      const end = parseYYYYMMDD(customEnd.value)
      if (end) {
        const d = new Date(date.getFullYear(), date.getMonth(), date.getDate())
        return d.getTime() > end.getTime()
      }
    }
    return false
  }

  const disabledEndDate = (date) => {
    if (date.getTime() > Date.now()) return true
    if (customStart.value) {
      const start = parseYYYYMMDD(customStart.value)
      if (start) {
        const d = new Date(date.getFullYear(), date.getMonth(), date.getDate())
        return d.getTime() < start.getTime()
      }
    }
    return false
  }

  const inferPresetFromRange = () => {
    const r = backtestRange.value
    if (!Array.isArray(r) || r.length !== 2) {
      rangePreset.value = String(prefDays.value)
      return
    }
    const [startStr, endStr] = r
    const end = new Date()
    const today = `${end.getFullYear()}${String(end.getMonth() + 1).padStart(2, '0')}${String(end.getDate()).padStart(2, '0')}`
    if (endStr !== today) {
      rangePreset.value = 'custom'
      return
    }
    const startDate = parseYYYYMMDD(startStr)
    const endDate = parseYYYYMMDD(endStr)
    if (!startDate || !endDate) {
      rangePreset.value = 'custom'
      return
    }
    const days = Math.round((endDate - startDate) / (1000 * 60 * 60 * 24))
    const presets = [7, 30, 60, 90, 180, 365]
    rangePreset.value = presets.includes(days) ? String(days) : 'custom'
  }

  // ── 页面常驻任务消息 ──
  // ElMessage 只负责即时提醒；这里保存同一事件的页面内记录，
  // 避免下载/回测结束后用户错过原因，只能翻日志猜测。
  const JOB_MESSAGE_LIMIT = 30
  const JOB_MESSAGE_TEXT_LIMIT = 4000
  const jobMessages = ref([])
  let jobMessageSeq = 0

  const pushJobMessage = ({
    kind = 'general',
    type = 'info',
    title = '',
    message = '',
    jobId = null,
  } = {}) => {
    const titleText = String(title || '').trim()
    let rawMessage = ''
    if (typeof message === 'string') {
      rawMessage = message
    } else if (message != null) {
      try {
        rawMessage = JSON.stringify(message)
      } catch {
        rawMessage = String(message)
      }
    }
    rawMessage = rawMessage.trim()
    if (!titleText && !rawMessage) return null
    const messageText = rawMessage.length > JOB_MESSAGE_TEXT_LIMIT
      ? `${rawMessage.slice(0, JOB_MESSAGE_TEXT_LIMIT)}…`
      : rawMessage
    const normalizedType = ['success', 'warning', 'error', 'info'].includes(type)
      ? type
      : 'info'
    const normalizedKind = ['download', 'backtest'].includes(kind) ? kind : 'general'
    const item = {
      id: `${Date.now()}-${++jobMessageSeq}`,
      kind: normalizedKind,
      type: normalizedType,
      title: titleText || (normalizedKind === 'download' ? '下载数据' : normalizedKind === 'backtest' ? '回测' : '提示'),
      message: messageText,
      jobId,
      time: new Date().toLocaleTimeString('zh-CN', { hour12: false }),
    }
    jobMessages.value = [item, ...jobMessages.value].slice(0, JOB_MESSAGE_LIMIT)
    return item
  }

  const removeJobMessage = (id) => {
    jobMessages.value = jobMessages.value.filter(item => item.id !== id)
  }

  const clearJobMessages = () => {
    jobMessages.value = []
  }

  watch(botId, (newId, oldId) => {
    if (newId !== oldId) clearJobMessages()
  })

  // ── 下载状态 ──
  const saving = ref(false)
  const saved = ref(false)
  const downloading = ref(false)
  const downloadJobId = ref(null)
  const downloadStage = ref('')
  const downloadPercent = ref(0)
  const downloadElapsed = ref(0)
  const downloadProgressCurrent = ref(0)
  const downloadProgressTotal = ref(0)
  // 页面内常驻提示：与 ElMessage 弹窗并存，弹窗消失后回测页仍可看到下载结果
  const downloadNotice = ref(null) // { type: 'success'|'warning'|'error'|'info', title, message }
  const setDownloadNotice = (type, title, message, jobId = null) => {
    downloadNotice.value = { type, title, message }
    pushJobMessage({ kind: 'download', type, title, message, jobId })
  }
  const clearDownloadNotice = () => {
    downloadNotice.value = null
  }
  const downloadLogsVisible = ref(false)
  const downloadLogText = ref('')
  const downloadLogCursor = ref(0)
  const downloadLogPanel = ref(null)
  let downloadLogFetchInFlight = false
  let downloadPollTimer = null
  let downloadElapsedTimer = null
  let downloadPollToken = 0
  let downloadPollAbort = null
  const DOWNLOAD_POLL_INTERVAL = 1200
  const DOWNLOAD_POLL_MAX_INTERVAL = 8000
  let lastDownloadLogUserScroll = 0
  let lastBacktestLogUserScroll = 0
  const LOG_AUTO_SCROLL_DELAY = 10000

  const backtestLogsVisible = ref(false)
  const backtestLogText = ref('')
  const backtestLogCursor = ref(0)
  const backtestLogPanel = ref(null)
  let backtestLogFetchInFlight = false

  const fetchJobLogs = async (id, jobId, kind) => {
    const isDownload = kind === 'download'
    if (isDownload ? downloadLogFetchInFlight : backtestLogFetchInFlight) return
    if (isDownload) downloadLogFetchInFlight = true
    else backtestLogFetchInFlight = true
    try {
      const cursor = isDownload ? downloadLogCursor.value : backtestLogCursor.value
      const data = await getJobLogs(id, jobId, cursor)
      if (isDownload) {
        downloadLogCursor.value = data.cursor
        downloadLogText.value += data.lines || ''
        await nextTick()
        if (downloadLogPanel.value) {
          const now = Date.now()
          if (now - lastDownloadLogUserScroll > LOG_AUTO_SCROLL_DELAY) {
            downloadLogPanel.value.scrollTop = downloadLogPanel.value.scrollHeight
          }
        }
      } else {
        backtestLogCursor.value = data.cursor
        backtestLogText.value += data.lines || ''
        await nextTick()
        if (backtestLogPanel.value) {
          const now = Date.now()
          if (now - lastBacktestLogUserScroll > LOG_AUTO_SCROLL_DELAY) {
            backtestLogPanel.value.scrollTop = backtestLogPanel.value.scrollHeight
          }
        }
      }
    } finally {
      if (isDownload) downloadLogFetchInFlight = false
      else backtestLogFetchInFlight = false
    }
  }

  const handleDownloadLogScroll = () => {
    lastDownloadLogUserScroll = Date.now()
  }
  const handleBacktestLogScroll = () => {
    lastBacktestLogUserScroll = Date.now()
  }

  const toggleDownloadLogs = async () => {
    downloadLogsVisible.value = !downloadLogsVisible.value
    if (downloadLogsVisible.value && botId.value && downloadJobId.value) {
      downloadLogCursor.value = 0
      downloadLogText.value = ''
      lastDownloadLogUserScroll = 0
      try {
        await fetchJobLogs(botId.value, downloadJobId.value, 'download')
      } catch (e) {
        logger.error('[download log fetch] failed', e)
        pushJobMessage({
          kind: 'download',
          type: 'warning',
          title: '下载日志加载失败',
          message: '日志加载失败，请稍后重试',
          jobId: downloadJobId.value,
        })
        ElMessage.warning('日志加载失败，请稍后重试')
      }
    }
  }

  const toggleBacktestLogs = async () => {
    backtestLogsVisible.value = !backtestLogsVisible.value
    if (backtestLogsVisible.value && botId.value && backtestJobId.value) {
      backtestLogCursor.value = 0
      backtestLogText.value = ''
      lastBacktestLogUserScroll = 0
      try {
        await fetchJobLogs(botId.value, backtestJobId.value, 'backtest')
      } catch (e) {
        logger.error('[backtest log fetch] failed', e)
        pushJobMessage({
          kind: 'backtest',
          type: 'warning',
          title: '回测日志加载失败',
          message: '日志加载失败，请稍后重试',
          jobId: backtestJobId.value,
        })
        ElMessage.warning('日志加载失败，请稍后重试')
      }
    }
  }

  const clearDownloadTimers = () => {
    downloadPollToken += 1
    if (downloadPollTimer) {
      clearTimeout(downloadPollTimer)
      downloadPollTimer = null
    }
    if (downloadElapsedTimer) {
      clearInterval(downloadElapsedTimer)
      downloadElapsedTimer = null
    }
    if (downloadPollAbort) {
      downloadPollAbort.abort()
      downloadPollAbort = null
    }
  }

  const finishDownloadJob = (id, jobId, data, { silent = false } = {}) => {
    clearDownloadTimers()
    downloading.value = false
    clearJobId('download', id)
    const toast = (fn) => {
      if (!silent) fn()
    }

    if (data.status === 'success') {
      downloadPercent.value = 100
      const r = data.result || {}
      const elapsedText = formatElapsed(downloadElapsed.value)
      if (r.skipped) {
        const msg = r.message || '数据已下载'
        setDownloadNotice('success', '数据已下载（跳过重复下载）', msg, jobId)
        toast(() => ElMessage.success(msg))
      } else if (typeof r.candidate_count === 'number') {
        const coverageMessage =
          `候选市场 ${r.candidate_count} 个，4h 数据可用 ${r.available_4h_count || 0} 个；` +
          `历史入选并集 ${r.selected_union_count || 0} 个，资金费率缺失 ${r.missing_funding_count || 0} 个；交易周期文件 ` +
          `${r.trading_files_completed || 0}/${r.trading_files || 0}`
        const incomplete =
          (r.missing_4h_count || 0) > 0 ||
          (r.missing_funding_count || 0) > 0 ||
          (r.trading_files_completed || 0) < (r.trading_files || 0)
        setDownloadNotice(
          incomplete ? 'warning' : 'success',
          incomplete ? `数据下载完成（部分不完整，耗时 ${elapsedText}）` : `数据下载完成，耗时 ${elapsedText}`,
          coverageMessage,
          jobId,
        )
        toast(() => ElMessage[incomplete ? 'warning' : 'success']({
          message: coverageMessage,
          duration: 8000,
          showClose: true,
        }))
      } else {
        if (r.message && r.message.includes('实际可用数据区间')) {
          setDownloadNotice('warning', `数据下载完成，耗时 ${elapsedText}`, r.message, jobId)
          toast(() => ElMessage.warning({
            message: r.message,
            duration: 8000,
            showClose: true,
          }))
        } else {
          const msg = r.message || `数据下载完成，耗时 ${elapsedText}`
          setDownloadNotice('success', msg, '', jobId)
          toast(() => ElMessage.success(msg))
        }
      }
    } else if (data.status === 'failed') {
      const msg = data.error || '下载失败，请展开日志查看详细原因'
      setDownloadNotice('error', '数据下载失败', msg, jobId)
      toast(() => ElMessage.error(msg))
    } else if (data.status === 'cancelled') {
      setDownloadNotice('info', '下载已取消', '', jobId)
      toast(() => ElMessage.info('下载已取消'))
    }
  }

  const startDownloadPolling = (id, jobId) => {
    clearDownloadTimers()
    const token = downloadPollToken
    let delay = DOWNLOAD_POLL_INTERVAL

    const poll = async () => {
      if (token !== downloadPollToken) return
      const controller = new AbortController()
      downloadPollAbort = controller
      try {
        const res = await getDownloadProgress(id, jobId, { signal: controller.signal })
        if (token !== downloadPollToken) return
        const data = res?.data || res
        delay = DOWNLOAD_POLL_INTERVAL

        downloadStage.value = data.stage || ''
        if (typeof data.percent === 'number') {
          downloadPercent.value = data.percent
        }
        if (typeof data.elapsed === 'number') {
          downloadElapsed.value = data.elapsed
        }
        downloadProgressCurrent.value = data.progress_current || 0
        downloadProgressTotal.value = data.progress_total || 0
        const downloadFinished = ['success', 'failed', 'cancelled'].includes(data.status)
        if (downloadLogsVisible.value || downloadFinished) {
          if (downloadFinished && !downloadLogText.value) {
            downloadLogCursor.value = 0
          }
          try {
            await fetchJobLogs(id, jobId, 'download')
          } catch (e) {
            logger.error('[download log polling] failed', e)
          }
        }

        if (downloadFinished) {
          finishDownloadJob(id, jobId, data)
          return
        }
      } catch (e) {
        if (token !== downloadPollToken || axios.isCancel(e)) return
        logger.error('[download polling] failed', e)

        if (e?.response?.status === 404) {
          clearDownloadTimers()
          downloading.value = false
          clearJobId('download', id)
          downloadJobId.value = null
          setDownloadNotice('warning', '下载任务已丢失', '下载任务不存在或已丢失（后端可能已重启），请重新发起下载', jobId)
          ElMessage.warning('下载任务不存在或已丢失（后端可能已重启），请重新发起下载')
          return
        }

        delay = Math.min(Math.round(delay * 1.5), DOWNLOAD_POLL_MAX_INTERVAL)
      } finally {
        if (downloadPollAbort === controller) downloadPollAbort = null
      }

      if (token !== downloadPollToken) return
      downloadPollTimer = setTimeout(poll, delay)
    }

    downloadPollTimer = setTimeout(poll, 0)
  }

  // ── 任务恢复 ──
  const JOB_STORAGE_PREFIX = 'freqhedge_job_'

  function saveJobId(kind, id, jobId) {
    if (!id || !jobId) return
    try {
      sessionStorage.setItem(`${JOB_STORAGE_PREFIX}${kind}_${id}`, jobId)
    } catch (e) {
      logger.warn('[job storage] save failed', e)
    }
  }

  function loadJobId(kind, id) {
    if (!id) return null
    try {
      return sessionStorage.getItem(`${JOB_STORAGE_PREFIX}${kind}_${id}`)
    } catch {
      return null
    }
  }

  function clearJobId(kind, id) {
    if (!id) return
    try {
      sessionStorage.removeItem(`${JOB_STORAGE_PREFIX}${kind}_${id}`)
    } catch {
      // ignore
    }
  }

  const restoreFinishedDownload = async (id, jobId) => {
    try {
      const res = await getDownloadProgress(id, jobId)
      const data = res?.data || res
      if (!['success', 'failed', 'cancelled'].includes(data?.status)) return
      downloadJobId.value = jobId
      downloadStage.value = data.stage || ''
      if (typeof data.percent === 'number') downloadPercent.value = data.percent
      if (typeof data.elapsed === 'number') downloadElapsed.value = data.elapsed
      downloadProgressCurrent.value = data.progress_current || 0
      downloadProgressTotal.value = data.progress_total || 0
      finishDownloadJob(id, jobId, data, { silent: true })
    } catch (e) {
      logger.warn('[restore download result] failed', e)
      pushJobMessage({
        kind: 'download',
        type: 'warning',
        title: '恢复下载结果失败',
        message: e?.response?.data?.detail || e?.message || '无法获取最近下载任务状态',
        jobId,
      })
    }
  }

  const restoreActiveJobs = async () => {
    const id = botId.value
    if (!id) return

    let apiOk = false
    try {
      const result = await listBotJobs(id)
      apiOk = true
      const jobs = result?.jobs || []
      let foundDownload = false
      let foundBacktest = false
      const latestFinished = { download: null, backtest: null }

      for (const job of jobs) {
        if (!['running', 'pending', 'queued'].includes(job.status)) {
          const kind = job.kind === 'download' ? 'download' : 'backtest'
          if (!latestFinished[kind]) latestFinished[kind] = job.job_id
          continue
        }

        if (job.kind === 'download') {
          foundDownload = true
          if (!(downloading.value && downloadJobId.value === job.job_id)) {
            downloadJobId.value = job.job_id
            downloading.value = true
            downloadStage.value = job.stage || ''
            downloadPercent.value = job.percent || 0
            downloadProgressCurrent.value = job.progress_current || 0
            downloadProgressTotal.value = job.progress_total || 0
            saveJobId('download', id, job.job_id)
            startDownloadPolling(id, job.job_id)
            logger.log('[restore] 恢复下载任务', job.job_id)
          }
        } else if (job.kind === 'backtest') {
          foundBacktest = true
          if (!(backtesting.value && backtestJobId.value === job.job_id)) {
            backtestJobId.value = job.job_id
            backtesting.value = true
            backtestStage.value = job.stage || ''
            backtestPercent.value = job.percent || 0
            saveJobId('backtest', id, job.job_id)
            startPolling(id, job.job_id)
            logger.log('[restore] 恢复回测任务', job.job_id)
          }
        }
      }

      if (!foundDownload) {
        if (latestFinished.download && !downloading.value) {
          await restoreFinishedDownload(id, latestFinished.download)
        } else {
          clearJobId('download', id)
          if (!downloading.value) downloadJobId.value = null
        }
      }
      if (!foundBacktest) {
        if (latestFinished.backtest && !backtesting.value) {
          await restoreFinishedBacktest(id, latestFinished.backtest)
        } else {
          clearJobId('backtest', id)
          if (!backtesting.value) backtestJobId.value = null
        }
      }
    } catch (e) {
      logger.warn('[restore jobs] API 查询失败，尝试 sessionStorage 兜底', e)
      if (!apiOk) {
        const savedDownloadJobId = loadJobId('download', id)
        if (savedDownloadJobId && !downloading.value) {
          downloadJobId.value = savedDownloadJobId
          downloading.value = true
          startDownloadPolling(id, savedDownloadJobId)
          logger.log('[restore] sessionStorage 恢复下载任务', savedDownloadJobId)
        }
        const savedBacktestJobId = loadJobId('backtest', id)
        if (savedBacktestJobId && !backtesting.value) {
          backtestJobId.value = savedBacktestJobId
          backtesting.value = true
          startPolling(id, savedBacktestJobId)
          logger.log('[restore] sessionStorage 恢复回测任务', savedBacktestJobId)
        }
      }
    }
  }

  // ── 回测状态 ──
  const backtesting = ref(false)
  const backtestResult = ref(null)
  const backtestJobId = ref(null)
  const backtestStage = ref('')
  const backtestPercent = ref(0)
  const backtestElapsed = ref(0)
  const backtestError = ref('')
  const backtestErrorStage = ref('')
  const downloadingReport = ref(false)
  const downloadingLogs = ref(false)
  const isAnyRunning = computed(() => downloading.value || backtesting.value)
  const downloadExcludedPairs = ref([])
  const downloadExcludedSummary = computed(() => {
    const shown = downloadExcludedPairs.value.slice(0, 12)
    const details = shown.map(item => `${item.pair}（${item.reason}）`).join('、')
    const remaining = downloadExcludedPairs.value.length - shown.length
    return remaining > 0 ? `${details}，另有 ${remaining} 个` : details
  })
  const backtestExcludedPairs = ref([])
  const backtestExcludedSummary = computed(() => {
    const shown = backtestExcludedPairs.value.slice(0, 12)
    const details = shown.map(item => `${item.pair}（${item.reason}）`).join('、')
    const remaining = backtestExcludedPairs.value.length - shown.length
    const capped = backtestExcludedPairs.value.some(
      item => typeof item.reason === 'string' && item.reason.includes('内存保护')
    )
    const prefix = capped
      ? '已达到单次回测内存保护上限，优先保留历史入选次数最多的交易对。'
      : ''
    return `${prefix}${details}${remaining > 0 ? `，另有 ${remaining} 个` : ''}`
  })
  let pollTimer = null
  let elapsedTimer = null
  let backtestPollToken = 0
  let backtestPollAbort = null
  const BACKTEST_POLL_INTERVAL = 1200
  const BACKTEST_POLL_MAX_INTERVAL = 8000

  const configDirtyDuringBacktest = ref(false)

  const clearBacktestTimers = () => {
    backtestPollToken += 1
    if (pollTimer) {
      clearTimeout(pollTimer)
      pollTimer = null
    }
    if (elapsedTimer) {
      clearInterval(elapsedTimer)
      elapsedTimer = null
    }
    if (backtestPollAbort) {
      backtestPollAbort.abort()
      backtestPollAbort = null
    }
  }

  const equityCurve = computed(() => {
    const mtm = backtestResult.value?.equity_curve
    if (Array.isArray(mtm) && mtm.length >= 2) {
      const maxPoints = 600
      const step = Math.max(1, Math.ceil(mtm.length / maxPoints))
      const pts = []
      for (let i = 0; i < mtm.length; i += step) {
        const p = mtm[i]
        if (p && Number.isFinite(p.time) && Number.isFinite(p.balance)) {
          pts.push({ x: p.time, y: p.balance })
        }
      }
      const last = mtm[mtm.length - 1]
      if (last && Number.isFinite(last.time) && Number.isFinite(last.balance)
          && pts.length && pts[pts.length - 1].x !== last.time) {
        pts.push({ x: last.time, y: last.balance })
      }
      if (pts.length >= 2) return pts
    }
    const trades = backtestResult.value?.trades || []
    if (!trades.length) return []
    let balance = backtestResult.value?.summary?.starting_balance || 100
    const points = [{ x: 0, y: balance }]
    trades.forEach((t, i) => {
      balance += t.profit_abs || 0
      points.push({ x: i + 1, y: balance })
    })
    return points
  })

  const chartWidth = 400
  const chartHeight = 160

  const equityCurvePoints = computed(() => {
    const pts = equityCurve.value
    if (pts.length < 2) return ''
    const xs = pts.map((p) => p.x)
    const ys = pts.map((p) => p.y)
    const minX = Math.min(...xs)
    const maxX = Math.max(...xs)
    const minY = Math.min(...ys)
    const maxY = Math.max(...ys)
    const padX = 10
    const padY = 10
    return pts
      .map((p) => {
        const x = padX + ((p.x - minX) / (maxX - minX || 1)) * (chartWidth - padX * 2)
        const y = chartHeight - padY - ((p.y - minY) / (maxY - minY || 1)) * (chartHeight - padY * 2)
        return `${x.toFixed(1)},${y.toFixed(1)}`
      })
      .join(' ')
  })

  const hedgeLegTrades = (leg) => leg?.total_trades ?? leg?.summary?.total_trades ?? '-'
  const hedgeLegProfit = (leg) => leg?.absolute_profit ?? leg?.summary?.absolute_profit
  const hedgeLegProfitText = (leg) => {
    const v = hedgeLegProfit(leg)
    return typeof v === 'number' ? v.toFixed(2) : '-'
  }

  const normalizeBacktestResult = (result) => {
    if (
      !result
      || typeof result !== 'object'
      || !result.summary
      || typeof result.summary !== 'object'
    ) {
      return null
    }
    return {
      ...result,
      summary: { ...result.summary },
      pairs: Array.isArray(result.pairs) ? result.pairs : [],
      exit_reasons: Array.isArray(result.exit_reasons) ? result.exit_reasons : [],
      trades: Array.isArray(result.trades) ? result.trades : [],
    }
  }

  let onBacktestResync = null

  const finishBacktestJob = async (id, jobId, data, { silent = false } = {}) => {
    clearBacktestTimers()
    backtesting.value = false
    clearJobId('backtest', id)
    const toast = (fn) => {
      if (!silent) fn()
    }

    if (configDirtyDuringBacktest.value) {
      configDirtyDuringBacktest.value = false
      try {
        if (onBacktestResync) await onBacktestResync()
        logger.log('[backtest] 回测结束，已补同步 config')
      } catch (e) {
        logger.warn('[backtest] 回测结束补同步失败', e)
      }
    }

    if (data.status === 'success') {
      const normalized = normalizeBacktestResult(data.result)
      if (!normalized) {
        backtestResult.value = null
        backtestErrorStage.value = data.stage || '解析结果失败'
        backtestError.value = (
          '回测已结束，但后端没有返回有效的回测结果（summary/trades 缺失）。'
          + '请展开回测日志确认 freqtrade 是否正常产出报告。'
        )
        pushJobMessage({
          kind: 'backtest',
          type: 'error',
          title: '回测结果异常',
          message: backtestError.value,
          jobId,
        })
        toast(() => ElMessage.error('回测已完成，但结果为空或格式异常'))
        return
      }
      backtestError.value = ''
      backtestErrorStage.value = ''
      backtestResult.value = normalized
      const summary = normalized.summary || {}
      const parts = [`耗时 ${formatElapsed(data.elapsed)}`]
      if (typeof summary.total_trades === 'number') parts.push(`${summary.total_trades} 笔交易`)
      if (typeof summary.absolute_profit === 'number') {
        parts.push(`收益 ${summary.absolute_profit.toFixed(2)} USDT`)
      }
      pushJobMessage({
        kind: 'backtest',
        type: 'success',
        title: '回测完成',
        message: parts.join('；'),
        jobId,
      })
      toast(() => ElMessage.success(`回测完成，耗时 ${formatElapsed(data.elapsed)}`))
    } else if (data.status === 'cancelled') {
      backtestResult.value = null
      backtestError.value = ''
      backtestErrorStage.value = ''
      backtestStage.value = '已取消'
      pushJobMessage({
        kind: 'backtest',
        type: 'info',
        title: '回测已取消',
        message: '回测任务已取消，未产出新结果',
        jobId,
      })
      toast(() => ElMessage.info('回测已取消'))
    } else {
      backtestResult.value = null
      const err = data.error || '回测失败，freqtrade 未返回详细错误'
      backtestErrorStage.value = data.stage || '回测失败'
      backtestError.value = err
      pushJobMessage({
        kind: 'backtest',
        type: 'error',
        title: `回测失败${backtestErrorStage.value ? `（${backtestErrorStage.value}）` : ''}`,
        message: err,
        jobId,
      })
      if (
        err.includes('No data') ||
        err.includes('no data') ||
        err.includes('missing') ||
        err.includes('not found')
      ) {
        toast(() => ElMessage.warning({
          message: '该时间区间数据缺失，请先点「下载数据」',
          duration: 5000,
        }))
      } else {
        toast(() => ElMessage.error(err))
      }
    }
  }

  const restoreFinishedBacktest = async (id, jobId) => {
    try {
      const res = await getBacktestProgress(id, jobId)
      const data = res?.data || res
      if (!['success', 'failed', 'cancelled'].includes(data?.status)) return
      backtestJobId.value = jobId
      backtestStage.value = data.stage || ''
      if (typeof data.percent === 'number') backtestPercent.value = data.percent
      if (typeof data.elapsed === 'number') backtestElapsed.value = data.elapsed
      await finishBacktestJob(id, jobId, data, { silent: true })
    } catch (e) {
      logger.warn('[restore backtest result] failed', e)
      pushJobMessage({
        kind: 'backtest',
        type: 'warning',
        title: '恢复回测结果失败',
        message: e?.response?.data?.detail || e?.message || '无法获取最近回测任务状态',
        jobId,
      })
    }
  }

  const startPolling = (id, jobId) => {
    clearBacktestTimers()
    const token = backtestPollToken
    let delay = BACKTEST_POLL_INTERVAL
    let pollFailures = 0

    elapsedTimer = setInterval(() => {
      backtestElapsed.value += 0.8
    }, 800)

    const poll = async () => {
      if (token !== backtestPollToken) return
      const controller = new AbortController()
      backtestPollAbort = controller
      try {
        const res = await getBacktestProgress(id, jobId, { signal: controller.signal })
        if (token !== backtestPollToken) return
        const data = res?.data || res
        delay = BACKTEST_POLL_INTERVAL
        pollFailures = 0

        backtestStage.value = data.stage || ''
        backtestPercent.value = data.percent || 0
        if (typeof data.elapsed === 'number') {
          backtestElapsed.value = data.elapsed
        }
        const backtestFinished = ['success', 'failed', 'cancelled'].includes(data.status)
        if (backtestLogsVisible.value || backtestFinished) {
          if (backtestFinished && !backtestLogText.value) {
            backtestLogCursor.value = 0
          }
          try {
            await fetchJobLogs(id, jobId, 'backtest')
          } catch (e) {
            logger.error('[backtest log polling] failed', e)
          }
        }

        if (backtestFinished) {
          await finishBacktestJob(id, jobId, data)
          return
        }
      } catch (e) {
        if (token !== backtestPollToken || axios.isCancel(e)) return
        logger.error('[backtest polling] failed', e)
        pollFailures += 1

        if (e?.response?.status === 404) {
          clearBacktestTimers()
          backtesting.value = false
          clearJobId('backtest', id)
          backtestJobId.value = null
          backtestErrorStage.value = '查询回测进度失败'
          backtestError.value = (
            '回测任务不存在或已丢失（后端可能已重启）。请重新发起回测。'
          )
          pushJobMessage({
            kind: 'backtest',
            type: 'error',
            title: '回测任务丢失',
            message: backtestError.value,
          })
          return
        }

        if (pollFailures >= 5) {
          clearBacktestTimers()
          backtesting.value = false
          backtestErrorStage.value = '查询回测进度失败'
          backtestError.value = (
            `连续 ${pollFailures} 次无法获取回测进度：`
            + `${e?.message || e}。请检查后端服务与网络后重试。`
          )
          pushJobMessage({
            kind: 'backtest',
            type: 'error',
            title: '回测进度查询失败',
            message: backtestError.value,
          })
          ElMessage.error('无法获取回测进度，请查看页面提示')
          return
        }

        delay = Math.min(Math.round(delay * 1.5), BACKTEST_POLL_MAX_INTERVAL)
      } finally {
        if (backtestPollAbort === controller) backtestPollAbort = null
      }

      if (token !== backtestPollToken) return
      pollTimer = setTimeout(poll, delay)
    }

    pollTimer = setTimeout(poll, 0)
  }

  const enabledBotRiskLabels = () => {
    const risk = getBotBaseInfo()?.risk || {}
    const labels = []
    if (risk.tp_enabled) labels.push('止盈')
    if (risk.sl_enabled) labels.push('止损')
    if (risk.trail_enabled) labels.push('追踪止损')
    if (
      (risk.tp_enabled && risk.auto_stop_on_tp)
      || (risk.sl_enabled && risk.auto_stop_on_sl)
      || (risk.trail_enabled && risk.auto_stop_on_trail)
    ) {
      labels.push('自动停止')
    }
    return labels
  }

  const isBotInComboGroup = async () => {
    const id = Number(botId.value)
    if (!id) return false
    const ids = [id]
    const peerId = Number(getStrategyConfig()?.grid?.hedge_peer_id) || null
    if (getIsHedge() && peerId) ids.push(peerId)
    try {
      const { data } = await axios.get('/combo', { baseURL: '' })
      const groups = Array.isArray(data?.groups) ? data.groups : []
      return groups.some(group => {
        if (group?.enabled === false || !(Number(group?.target_profit) > 0)) return false
        const groupIds = (group?.bot_ids || []).map(Number)
        return ids.every(item => groupIds.includes(item))
      })
    } catch (e) {
      logger.warn('[backtest] 读取联合止盈分组失败，跳过该提示', e)
      return false
    }
  }

  const warnBacktestRiskUnsupported = async () => {
    const labels = enabledBotRiskLabels()
    const inCombo = await isBotInComboGroup()
    const peerId = Number(getStrategyConfig()?.grid?.hedge_peer_id) || null
    const hedgeComboSimulated = inCombo && getIsHedge() && !getIsDraft() && !!peerId
    const comboUnsupported = inCombo && !hedgeComboSimulated

    if (!labels.length && !comboUnsupported) return

    const unsupported = []
    if (labels.length) unsupported.push(`bot 级${labels.join('、')}`)
    if (comboUnsupported) unsupported.push('跨 bot 联合止盈')
    const note = hedgeComboSimulated
      ? '对冲模式下会由 HedgeGridBacktest 按策略内仿真回放单币/组合两级止盈；换币是否执行取决于两腿的「单币止盈换币 / 对冲组合止盈换币」开关。'
      : ''
    const message = `回测暂不支持 ${unsupported.join('、')}，本次结果仅包含策略自身的网格止盈/止损逻辑。` +
      `${note}点击「继续回测」仍会正常执行回测。`
    pushJobMessage({
      kind: 'backtest',
      type: 'warning',
      title: '回测提示',
      message,
    })

    try {
      await ElMessageBox.alert(
        message,
        '回测提示',
        {
          type: 'warning',
          confirmButtonText: '继续回测',
          showClose: true,
        }
      )
    } catch {
      // 用户直接关闭弹窗时也继续发起回测
    }
  }

  const handleBacktest = async () => {
    if (backtesting.value) return

    if (getBotBaseInfo()?.tradingMode === 'spot') {
      pushJobMessage({
        kind: 'backtest',
        type: 'warning',
        title: '无法启动回测',
        message: '暂不支持 spot 回测，请切换为合约模式后再试',
      })
      ElMessage.warning('暂不支持 spot 回测，请切换为合约模式后再试')
      return
    }
    if (!getBotBaseInfo()?.pair?.length && !['scanner', 'hedge'].includes(getPairSelectMode())) {
      pushJobMessage({
        kind: 'backtest',
        type: 'warning',
        title: '无法启动回测',
        message: '请先选择交易对',
      })
      ElMessage.warning('请先选择交易对')
      return
    }
    if (!getTimeframe()) {
      pushJobMessage({
        kind: 'backtest',
        type: 'warning',
        title: '无法启动回测',
        message: '请先选择 K 线周期',
      })
      ElMessage.warning('请先选择 K 线周期')
      return
    }
    if (!botId.value) {
      pushJobMessage({
        kind: 'backtest',
        type: 'warning',
        title: '无法启动回测',
        message: '请先保存机器人',
      })
      ElMessage.warning('请先保存机器人')
      return
    }

    if (!backtestRange.value || backtestRange.value.length !== 2) {
      backtestRange.value = defaultRange(prefDays.value)
    }

    const synced = getSyncConfig ? await getSyncConfig({ silent: false }) : true
    if (!synced) {
      pushJobMessage({
        kind: 'backtest',
        type: 'warning',
        title: '无法启动回测',
        message: '配置尚未同步成功，请检查资金与参数后再试',
      })
      ElMessage.warning('配置尚未同步成功，请检查资金与参数后再试')
      return
    }

    await warnBacktestRiskUnsupported()

    const [startStr, endStr] = backtestRange.value
    const timerange = `${startStr}-${endStr}`
    const side = getStrategyType() === 'grid'
      ? (getStrategyConfig()?.grid?.hedge_side || (getDirection() === 'short' ? 'short' : 'long'))
      : getDirection()

    saveRange(botId.value, backtestRange.value)

    backtesting.value = true
    backtestResult.value = null
    backtestError.value = ''
    backtestErrorStage.value = ''
    backtestExcludedPairs.value = []
    backtestStage.value = '提交任务'
    backtestPercent.value = 0
    backtestElapsed.value = 0
    backtestLogsVisible.value = false
    backtestLogText.value = ''
    backtestLogCursor.value = 0

    try {
      const hedgePayloads = getIsHedge() ? getHedgePayloads() : null
      const hedgePeerId = Number(getStrategyConfig()?.grid?.hedge_peer_id) || null
      const useTempHedge = !!hedgePayloads && (getIsDraft() || !hedgePeerId)
      const payload = {
        side,
        timeframe: getTimeframe() || (getStrategyType() === 'grid' ? '5m' : '30m'),
        timerange,
        auto_download: false,
      }
      if (useTempHedge) {
        payload.hedge_legs = hedgePayloads.map(item => ({
          side: item.side,
          data: item.data,
        }))
      }
      const res = await startBacktest(botId.value, payload)
      const data = res?.data || res
      if (!data?.job_id) {
        throw new Error('后端未返回 job_id，回测任务未启动')
      }
      backtestJobId.value = data.job_id
      saveJobId('backtest', botId.value, data.job_id)
      backtestExcludedPairs.value = data.excluded_pairs || []
      if (backtestExcludedPairs.value.length) {
        pushJobMessage({
          kind: 'backtest',
          type: 'warning',
          title: `回测预检过滤 ${backtestExcludedPairs.value.length} 个交易对`,
          message: backtestExcludedSummary.value,
          jobId: data.job_id,
        })
      }
      if (data.hedge) {
        const hedge = data.hedge
        const tempLabel = hedge.temporary ? '（草稿临时配置，不创建机器人）' : ''
        const pairsLabel = hedge.max_pairs ? `（最多 ${hedge.max_pairs} 对）` : ''
        let message = `对冲回测已启动：共享钱包双腿固定单币${pairsLabel}${tempLabel}`
        if (hedge.switch_enabled) {
          message = `对冲回测已启动：共享钱包多对双腿${pairsLabel} + 两级止盈平仓 + 换币仿真${tempLabel}`
        } else if (hedge.combo_close_enabled) {
          message = `对冲回测已启动：共享钱包多对双腿${pairsLabel} + 两级止盈平仓（不换币）${tempLabel}`
        }
        pushJobMessage({
          kind: 'backtest',
          type: 'info',
          title: '对冲回测已启动',
          message,
          jobId: data.job_id,
        })
        ElMessage.info({ message, duration: 6000 })
      }
      startPolling(botId.value, data.job_id)
    } catch (e) {
      backtesting.value = false
      clearBacktestTimers()
      logger.error(e)
      const detail = e?.response?.data?.detail || e?.message || '回测启动失败'
      backtestErrorStage.value = '启动回测失败'
      backtestError.value = typeof detail === 'string' ? detail : JSON.stringify(detail)
      pushJobMessage({
        kind: 'backtest',
        type: 'error',
        title: '启动回测失败',
        message: backtestError.value,
      })
      ElMessage.error(backtestError.value)
    }
  }

  const handleCancelBacktest = async () => {
    if (!backtestJobId.value || !botId.value) return
    const id = botId.value
    const jobId = backtestJobId.value
    try {
      await cancelBacktest(id, jobId)
      pushJobMessage({
        kind: 'backtest',
        type: 'info',
        title: '回测已取消',
        message: '已请求取消回测',
        jobId,
      })
      ElMessage.info('已请求取消回测')
    } catch (e) {
      logger.error(e)
      clearBacktestTimers()
      backtesting.value = false
      clearJobId('backtest', id)
      backtestJobId.value = null
      pushJobMessage({
        kind: 'backtest',
        type: 'warning',
        title: '取消回测失败',
        message: '任务已丢失（后端可能已重启），已在本地清理状态',
        jobId,
      })
      ElMessage.warning('任务已丢失（后端可能已重启），已在本地清理状态')
      return
    }
    // 后端取消是置状态 + 杀子进程；本地立即回落，避免轮询失败时界面粘住
    clearBacktestTimers()
    backtesting.value = false
    clearJobId('backtest', id)
    backtestJobId.value = null
    backtestStage.value = '已取消'
  }

  const handleDownloadBacktestReport = async () => {
    if (downloadingReport.value) return
    if (!botId.value || !backtestJobId.value || !backtestResult.value) return

    downloadingReport.value = true
    try {
      const res = await downloadBacktestReport(botId.value, backtestJobId.value)
      const blob = res?.data
      if (!(blob instanceof Blob)) {
        throw new Error('回测报告响应不是文件')
      }

      const disposition = res?.headers?.['content-disposition'] || ''
      const match = disposition.match(/filename\*?=(?:UTF-8'')?"?([^";]+)"?/i)
      const filename = match?.[1]
        ? decodeURIComponent(match[1])
        : `backtest_report_bot${botId.value}_${backtestJobId.value}.txt`

      const url = URL.createObjectURL(blob)
      const link = document.createElement('a')
      link.href = url
      link.download = filename
      document.body.appendChild(link)
      link.click()
      link.remove()
      setTimeout(() => URL.revokeObjectURL(url), 0)
      ElMessage.success('回测报告已下载')
    } catch (e) {
      logger.error(e)
      let message = '回测报告下载失败'
      const data = e?.response?.data
      if (data instanceof Blob) {
        try {
          const text = await data.text()
          const parsed = JSON.parse(text)
          message = parsed?.detail || message
        } catch {
          // 保留默认错误提示
        }
      } else if (data?.detail) {
        message = data.detail
      }
      pushJobMessage({
        kind: 'backtest',
        type: 'error',
        title: '回测报告下载失败',
        message,
        jobId: backtestJobId.value,
      })
      ElMessage.error(message)
    } finally {
      downloadingReport.value = false
    }
  }

  const handleDownloadBacktestLogs = async () => {
    if (downloadingLogs.value) return
    if (!botId.value || !backtestJobId.value) return

    downloadingLogs.value = true
    try {
      const res = await downloadBacktestLogs(botId.value, backtestJobId.value)
      const blob = res?.data
      if (!(blob instanceof Blob)) {
        throw new Error('回测日志响应不是文件')
      }

      const disposition = res?.headers?.['content-disposition'] || ''
      const match = disposition.match(/filename\*?=(?:UTF-8'')?"?([^";]+)"?/i)
      const filename = match?.[1]
        ? decodeURIComponent(match[1])
        : `backtest_logs_bot${botId.value}_${backtestJobId.value}.txt`

      const url = URL.createObjectURL(blob)
      const link = document.createElement('a')
      link.href = url
      link.download = filename
      document.body.appendChild(link)
      link.click()
      link.remove()
      setTimeout(() => URL.revokeObjectURL(url), 0)
      ElMessage.success('回测日志已下载')
    } catch (e) {
      logger.error(e)
      let message = '回测日志下载失败'
      const data = e?.response?.data
      if (data instanceof Blob) {
        try {
          const text = await data.text()
          const parsed = JSON.parse(text)
          message = parsed?.detail || message
        } catch {
          // 保留默认错误提示
        }
      } else if (data?.detail) {
        message = data.detail
      }
      pushJobMessage({
        kind: 'backtest',
        type: 'error',
        title: '回测日志下载失败',
        message,
        jobId: backtestJobId.value,
      })
      ElMessage.error(message)
    } finally {
      downloadingLogs.value = false
    }
  }

  const handleDownloadData = async () => {
    if (downloading.value) return

    if (getBotBaseInfo()?.tradingMode === 'spot') {
      pushJobMessage({
        kind: 'download',
        type: 'warning',
        title: '无法下载数据',
        message: '暂不支持 spot 回测，请切换为合约模式后再试',
      })
      ElMessage.warning('暂不支持 spot 回测，请切换为合约模式后再试')
      return
    }
    if (!getBotBaseInfo()?.pair?.length && !['scanner', 'hedge'].includes(getPairSelectMode())) {
      pushJobMessage({
        kind: 'download',
        type: 'warning',
        title: '无法下载数据',
        message: '请先选择交易对',
      })
      ElMessage.warning('请先选择交易对')
      return
    }
    if (!getTimeframe()) {
      pushJobMessage({
        kind: 'download',
        type: 'warning',
        title: '无法下载数据',
        message: '请先选择 K 线周期',
      })
      ElMessage.warning('请先选择 K 线周期')
      return
    }
    if (!backtestRange.value || backtestRange.value.length !== 2) {
      backtestRange.value = defaultRange(prefDays.value)
    }
    if (!botId.value) {
      pushJobMessage({
        kind: 'download',
        type: 'warning',
        title: '无法下载数据',
        message: '请先保存机器人',
      })
      ElMessage.warning('请先保存机器人')
      return
    }

    const synced = getSyncConfig ? await getSyncConfig({ silent: false }) : true
    if (!synced) {
      pushJobMessage({
        kind: 'download',
        type: 'warning',
        title: '无法下载数据',
        message: '配置尚未同步成功，请检查资金与参数后再试',
      })
      ElMessage.warning('配置尚未同步成功，请检查资金与参数后再试')
      return
    }

    const [startStr, endStr] = backtestRange.value
    const timerange = `${startStr}-${endStr}`
    const side = getStrategyType() === 'grid'
      ? (getStrategyConfig()?.grid?.hedge_side || (getDirection() === 'short' ? 'short' : 'long'))
      : getDirection()

    saveRange(botId.value, backtestRange.value)

    downloading.value = true
    // 下载新数据后旧回测结果作废：清空避免下载结束跳回旧结果造成误解，
    // 下载完成只显示下载成功提示，需重新点「回测」才再出结果。
    backtestResult.value = null
    backtestError.value = ''
    backtestErrorStage.value = ''
    backtestExcludedPairs.value = []
    downloadPercent.value = 0
    downloadElapsed.value = 0
    downloadStage.value = '提交任务'
    downloadProgressCurrent.value = 0
    downloadProgressTotal.value = 0
    downloadLogsVisible.value = false
    downloadLogText.value = ''
    downloadLogCursor.value = 0
    downloadExcludedPairs.value = []
    clearDownloadNotice()

    try {
      const res = await startDownload(botId.value, {
        side,
        timeframe: getTimeframe() || (getStrategyType() === 'grid' ? '5m' : '30m'),
        timerange,
      })
      const data = res?.data || res
      downloadExcludedPairs.value = data.excluded_pairs || []
      if (downloadExcludedPairs.value.length) {
        pushJobMessage({
          kind: 'download',
          type: 'warning',
          title: `下载预检过滤 ${downloadExcludedPairs.value.length} 个交易对`,
          message: downloadExcludedSummary.value,
        })
      }

      if (data.skipped) {
        downloading.value = false
        downloadPercent.value = 100
        setDownloadNotice('success', '数据已下载（跳过重复下载）', data.message || '', data.job_id)
        ElMessage.success('数据已下载')
        return
      }

      downloadJobId.value = data.job_id
      saveJobId('download', botId.value, data.job_id)
      startDownloadPolling(botId.value, data.job_id)
    } catch (e) {
      downloading.value = false
      clearDownloadTimers()
      logger.error(e)
      const detail = e?.response?.data?.detail || '下载启动失败'
      const msg = typeof detail === 'string' ? detail : JSON.stringify(detail)
      setDownloadNotice('error', '下载启动失败', msg)
      ElMessage.error(msg)
    }
  }

  const handleCancelDownload = async () => {
    if (!downloadJobId.value || !botId.value) return
    const id = botId.value
    const jobId = downloadJobId.value
    try {
      await cancelDownload(id, jobId)
      setDownloadNotice('info', '下载已取消', '已请求取消下载', jobId)
      ElMessage.info('已请求取消下载')
    } catch (e) {
      logger.error(e)
      clearDownloadTimers()
      downloading.value = false
      clearJobId('download', id)
      downloadJobId.value = null
      setDownloadNotice('warning', '取消下载失败', '任务已丢失（后端可能已重启），已在本地清理状态', jobId)
      ElMessage.warning('任务已丢失（后端可能已重启），已在本地清理状态')
      return
    }
    clearDownloadTimers()
    downloading.value = false
    clearJobId('download', id)
    downloadJobId.value = null
    downloadStage.value = '已取消'
  }

  const setOnBacktestResync = (fn) => {
    onBacktestResync = fn
  }

  const cleanup = () => {
    clearDownloadTimers()
    clearBacktestTimers()
  }

  return {
    // 区间
    rangePreset,
    backtestRange,
    customStart,
    customEnd,
    displayRange,
    onPresetChange,
    onBacktestRangeChange,
    onCustomDateChange,
    disabledStartDate,
    disabledEndDate,
    inferPresetFromRange,
    defaultRange,
    saveRange,
    // 下载
    saving,
    saved,
    downloading,
    downloadJobId,
    downloadStage,
    downloadPercent,
    downloadElapsed,
    downloadProgressCurrent,
    downloadProgressTotal,
    downloadLogsVisible,
    downloadLogText,
    downloadLogPanel,
    downloadNotice,
    clearDownloadNotice,
    jobMessages,
    removeJobMessage,
    clearJobMessages,
    downloadExcludedPairs,
    downloadExcludedSummary,
    // 回测
    backtesting,
    backtestResult,
    backtestJobId,
    backtestStage,
    backtestPercent,
    backtestElapsed,
    backtestError,
    backtestErrorStage,
    downloadingReport,
    downloadingLogs,
    isAnyRunning,
    backtestExcludedPairs,
    backtestExcludedSummary,
    backtestLogsVisible,
    backtestLogText,
    backtestLogPanel,
    configDirtyDuringBacktest,
    // 曲线与展示
    equityCurve,
    equityCurvePoints,
    hedgeLegTrades,
    hedgeLegProfit,
    hedgeLegProfitText,
    // 方法
    fetchJobLogs,
    formatElapsed,
    handleDownloadLogScroll,
    handleBacktestLogScroll,
    toggleDownloadLogs,
    toggleBacktestLogs,
    startDownloadPolling,
    startPolling,
    clearDownloadTimers,
    clearBacktestTimers,
    saveJobId,
    loadJobId,
    clearJobId,
    restoreActiveJobs,
    handleBacktest,
    handleCancelBacktest,
    handleDownloadBacktestReport,
    handleDownloadBacktestLogs,
    handleDownloadData,
    handleCancelDownload,
    setOnBacktestResync,
    cleanup,
  }
}

export { defaultRange, saveRange, loadSavedRange, parseYYYYMMDD }
