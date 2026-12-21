/**
 * 网格止盈/减仓线的唯一前端口径。
 * 必须与 GridBotBase._grid_reduce_distance / PositionService._grid_reduce_distance 保持一致：
 *   tp_per_grid_pct > 0  -> 该格 entry × 百分比
 *   tp_per_grid_pct <= 0 -> 网格步长
 * 减仓按每个持仓格独立计算，不再从最新成交锚点展开公共链。
 */

export function gridReduceDistance(anchor, step, tpPct) {
  const a = Number(anchor)
  // 金标准：anchor<=0 返回 0（与后端/策略同口径），避免无持仓时退回步长污染下游判断
  if (!(a > 0)) return 0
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

export function gridStepAtPrice(lower, upper, count, algo, price) {
  const lo = Number(lower)
  const hi = Number(upper)
  const n = Number(count)
  const p = Number(price)
  if (!(lo > 0) || !(hi > lo) || !(n > 0)) return 0
  if (String(algo || "arithmetic").toLowerCase() !== "geometric") {
    return (hi - lo) / n
  }
  if (!(p > 0)) return 0
  const ratio = (hi / lo) ** (1 / n)
  return Number.isFinite(ratio) && ratio > 1 ? p * (ratio - 1) : 0
}

export function gridSlotReduceLevels(
  entries, step, tpPct, isShort, lower = 0, upper = 0, count = 0, algo = "arithmetic"
) {
  const source = Array.isArray(entries)
    ? entries
    : Object.values(entries || {}).map((slot) => slot && slot.entry)
  const levels = []
  for (const raw of source) {
    const entry = Number(raw)
    if (!(entry > 0)) continue
    const slotStep = lower > 0 && upper > lower
      ? gridStepAtPrice(lower, upper, count, algo, entry)
      : step
    const target = gridNextReduce(entry, slotStep, tpPct, isShort)
    if (!(target > 0)) continue
    levels.push(Number(target.toFixed(10)))
  }
  return [...new Set(levels)].sort((a, b) => a - b)
}

export function gridNewestSlotReduce(
  entries, step, tpPct, isShort, lower = 0, upper = 0, count = 0, algo = "arithmetic"
) {
  const slots = Array.isArray(entries)
    ? entries.map((raw, index) => (
      raw && typeof raw === "object" && raw.entry !== undefined
        ? { idx: Number(raw.idx ?? index), entry: Number(raw.entry) }
        : { idx: index, entry: Number(raw) }
    ))
    : Object.keys(entries || {}).map((key) => ({
      idx: Number(key),
      entry: Number(entries[key] && entries[key].entry),
    }))
  const newest = slots
    .filter((item) => item.entry > 0 && Number.isFinite(item.idx))
    .sort((a, b) => b.idx - a.idx)[0]
  if (!newest) return 0
  const slotStep = lower > 0 && upper > lower
    ? gridStepAtPrice(lower, upper, count, algo, newest.entry)
    : step
  return gridNextReduce(newest.entry, slotStep, tpPct, isShort)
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
