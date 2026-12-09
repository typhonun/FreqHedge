/**
 * 网格止盈/减仓线的唯一前端口径。
 * 必须与 GridBotBase._grid_reduce_distance / PositionService._grid_reduce_distance 保持一致：
 *   tp_per_grid_pct > 0  -> 锚点 × 百分比
 *   tp_per_grid_pct <= 0 -> 网格步长
 */

export function gridReduceDistance(anchor, step, tpPct) {
  const a = Number(anchor)
  const p = Number(tpPct)
  if (Number.isFinite(a) && a > 0 && Number.isFinite(p) && p > 0) {
    return (a * p) / 100
  }
  const s = Number(step)
  return Number.isFinite(s) && s > 0 ? s : 0
}

export function gridNextReduce(anchor, step, tpPct, isShort) {
  const a = Number(anchor)
  const distance = gridReduceDistance(a, step, tpPct)
  if (!(a > 0) || distance <= 0) return 0
  return isShort ? a - distance : a + distance
}

export function gridReduceChain(anchor, step, tpPct, isShort, count, lower, upper) {
  const levels = []
  let p = Number(anchor)
  if (!(p > 0)) return levels
  const pct = Number(tpPct)
  const limit = Math.max(0, Number(count) || 0) + 2
  const lo = Number(lower) > 0 ? Number(lower) : 0
  const hi = Number(upper) > 0 ? Number(upper) : Infinity

  if (Number.isFinite(pct) && pct > 0) {
    while (levels.length < limit) {
      const d = gridReduceDistance(p, step, pct)
      if (d <= 0) break
      p = isShort ? p - d : p + d
      if (isShort && p < lo) break
      if (!isShort && p > hi) break
      levels.push(p)
    }
  } else {
    const s = Number(step)
    if (!(s > 0)) return levels
    p = isShort ? p - s : p + s
    while (levels.length < limit) {
      if (isShort && p < lo) break
      if (!isShort && p > hi) break
      levels.push(p)
      p = isShort ? p - s : p + s
    }
  }
  return levels
}
