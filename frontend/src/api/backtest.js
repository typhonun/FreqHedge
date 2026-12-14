// src/api/backtest.js
import axios from 'axios'

const API = 'http://localhost:9000'

/** 同步回测（保留兼容，不推荐前端使用） */
export async function runBacktest(botId, payload) {
  const { data } = await axios.post(
    `${API}/bots/${botId}/backtest`,
    payload
  )
  return data
}

/** ★ 启动异步回测，返回 { job_id, status } */
export async function startBacktest(botId, payload) {
  const { data } = await axios.post(
    `${API}/bots/${botId}/backtest/start`,
    payload
  )
  return data
}

/** ★ 查询回测进度；完成时返回体里会带 result */
export async function getBacktestProgress(botId, jobId, config = {}) {
  const { data } = await axios.get(
    `${API}/bots/${botId}/backtest/progress/${jobId}`,
    { timeout: 60000, ...config }
  )
  return data
}

/** ★ 下载回测 TXT 报告（返回完整 axios response，便于读取文件名） */
export async function downloadBacktestReport(botId, jobId) {
  return axios.get(
    `${API}/bots/${botId}/backtest/report/${jobId}`,
    { responseType: 'blob' }
  )
}

/** ★ 下载回测运行日志（返回完整 axios response，便于读取文件名） */
export async function downloadBacktestLogs(botId, jobId) {
  return axios.get(
    `${API}/bots/${botId}/backtest/logs/${jobId}`,
    { responseType: 'blob' }
  )
}

/** ★ 取消回测 */
export async function cancelBacktest(botId, jobId) {
  const { data } = await axios.post(
    `${API}/bots/${botId}/backtest/cancel/${jobId}`
  )
  return data
}

/** 下载数据（耗时可能几分钟，关闭 axios 超时） */
export async function downloadData(botId, payload) {
  const { data } = await axios.post(
    `${API}/bots/${botId}/download-data`,
    payload,
    { timeout: 0 }
  )
  return data
}

/** ★ 启动异步下载，返回 { job_id, status, skipped } */
export async function startDownload(botId, payload) {
  const { data } = await axios.post(
    `${API}/bots/${botId}/download-data/start`,
    payload
  )
  return data
}

/** ★ 查询下载进度 */
export async function getDownloadProgress(botId, jobId, config = {}) {
  const { data } = await axios.get(
    `${API}/bots/${botId}/download-data/progress/${jobId}`,
    { timeout: 10000, ...config }
  )
  return data
}

/** Fetch new task log lines from the current cursor. */
export async function getJobLogs(botId, jobId, cursor = 0, config = {}) {
  const { data } = await axios.get(
    `${API}/bots/${botId}/jobs/${jobId}/logs`,
    { params: { cursor }, timeout: 10000, ...config }
  )
  return data
}

/** ★ 取消下载 */
export async function cancelDownload(botId, jobId) {
  const { data } = await axios.post(
    `${API}/bots/${botId}/download-data/cancel/${jobId}`
  )
  return data
}

/** ★ 查询某 bot 当前所有任务（含运行中和最近完成的） */
export async function listBotJobs(botId) {
  const { data } = await axios.get(`${API}/bots/${botId}/jobs`)
  return data
}