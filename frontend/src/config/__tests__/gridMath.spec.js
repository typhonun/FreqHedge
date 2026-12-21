import { describe, expect, it } from "vitest";
import { readFileSync } from "node:fs";
import { fileURLToPath } from "node:url";
import {
  gridNextReduce,
  gridReduceDistance,
  gridStepAtPrice,
} from "@/config/gridMath.js";

// 跨 workspace 读金标准 JSON：vitest/Vite 的 fs.allow 默认禁仓库根外路径，
// 故用 fs 直读 + JSON.parse（golden 为本地可信文件）
const golden = JSON.parse(
  readFileSync(
    fileURLToPath(
      new URL("../../../../tests/golden/grid_math_cases.json", import.meta.url),
    ),
    "utf-8",
  ),
);

const TOL = 1e-9;

function close(actual, expected) {
  expect(Math.abs(actual - expected)).toBeLessThanOrEqual(TOL);
}

describe("grid_math 金标准（前端 gridMath.js，与后端/策略同口径）", () => {
  it.each(golden.grid_step.cases)("gridStepAtPrice(lower)=%s", (c) => {
    // gridMath 无独立 gridStep 函数；以 price=lower 代入 gridStepAtPrice
    // 等比时 price*(ratio-1) 在 price=lower 处即 lower*(ratio-1)，与 grid_step 同值
    close(
      gridStepAtPrice(c.lower, c.upper, c.count, c.algo, c.lower),
      c.expected,
    );
  });

  it.each(golden.grid_step_at_price.cases)("gridStepAtPrice=%s", (c) => {
    close(
      gridStepAtPrice(c.lower, c.upper, c.count, c.algo, c.price),
      c.expected,
    );
  });

  it.each(golden.grid_reduce_distance.cases)("gridReduceDistance=%s", (c) => {
    close(gridReduceDistance(c.anchor, c.step, c.tp_pct), c.expected);
  });

  it.each(golden.grid_next_reduce.cases)("gridNextReduce=%s", (c) => {
    close(
      gridNextReduce(c.anchor, c.step, c.tp_pct, c.is_short),
      c.expected,
    );
  });
});

// 前端 gridMath.js 无对应实现的组（仅后端/策略覆盖）：
//   effective_tp_pct / roi_target / grid_add_size_mult / grid_add_step_mult
//   grid_levels / unrealized_usdt
