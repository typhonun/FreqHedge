<template>

<el-table
    :data="tableData"
    border
    row-key="trade_id"
>

    <el-table-column
        prop="pair"
        label="交易对"
    >
        <template #default="{ row }">
            <el-link
                v-if="canOpenChart(row)"
                type="primary"
                :underline="false"
                @click="goToChart(row)"
            >
                {{ row.pair }}
            </el-link>
            <span v-else>{{ row.pair }}</span>
        </template>
    </el-table-column>

    <el-table-column
        prop="side"
        label="方向"
    />

    <el-table-column
        prop="stake_amount"
        label="平仓金额 (USDT)"
        :formatter="formatNumber"
    />

    <el-table-column
        prop="open_date"
        label="开仓时间"
        :formatter="formatOpenDate"
    />

    <el-table-column
        prop="close_date"
        label="平仓时间"
        :formatter="formatCloseDate"
    />

    <el-table-column label="收益%">
        <template #default="{ row }">
            <span :class="profitClass(row.profit_pct)">
                {{ Number(row.profit_pct || 0).toFixed(2) }}%
            </span>
        </template>
    </el-table-column>

    <el-table-column prop="profit_abs" label="收益 (USDT)">
        <template #default="{ row }">
            <span :class="profitClass(row.profit_abs)">
                {{ formatNumber(row, null, row.profit_abs) }}
            </span>
        </template>
    </el-table-column>

    <el-table-column
        prop="exit_reason"
        label="平仓原因"
        :formatter="formatExitReason"
    />

</el-table>

</template>

<script setup>

import { computed } from "vue"
import { useRouter } from "vue-router"

const router = useRouter()

const props = defineProps({
    positions: Object,
    bots: {
        type: Array,
        default: () => []
    }
})

const canOpenChart = row => props.bots.some(bot => bot.id === row.bot_id)

const goToChart = row => {
    if (!canOpenChart(row)) return
    router.push({
        path: "/charts",
        query: { botId: row.bot_id, pair: row.pair }
    })
}

const profitClass = value => {
    if (value === null || value === undefined || value === "") return ""
    const number = Number(value)
    if (!Number.isFinite(number) || number === 0) return ""
    return number > 0 ? "is-profit" : "is-loss"
}

const tableData = computed(() => {

    const longs =
        props.positions?.long || []

    const shorts =
        props.positions?.short || []

    const merged = [
        ...longs,
        ...shorts
    ]

    // 按平仓时间倒序，最近的排最上面
    return merged.sort((a, b) => {

        const ta = Number(
            a.close_timestamp || a.close_fill_timestamp || 0
        )

        const tb = Number(
            b.close_timestamp || b.close_fill_timestamp || 0
        )

        return tb - ta
    })
})

const EXIT_REASON_MAP = {
    force_exit: "强制退出",
    roi: "ROI止盈",
    stop_loss: "止损",
    trailing_stop_loss: "移动止损",
    custom_exit: "自定义退出",
    partial_exit: "部分退出",
    exit_signal: "信号退出",
    emergency_exit: "紧急退出",
    liquidation: "爆仓",
    exit_timeout: "超时退出",
    grid_pair_tp: "单币止盈",
    grid_stop_lower: "跌破下沿止损",
    grid_stop_upper: "突破上沿止损",
    time_stop: "时间止损",
    bot_deleted: "机器人删除结算",
}

const formatExitReason = (row, column, value) => {

    if (!value) {
        return "-"
    }

    const raw = String(value)

    // 联合止盈：combo_{组名}
    if (raw.startsWith("combo_")) {
        const name = raw.slice(6)
        return name ? `联合止盈(${name})` : "联合止盈"
    }

    const key = raw.toLowerCase()

    return EXIT_REASON_MAP[key] || value
}

const formatNumber = (
    row,
    column,
    value
) => {

    if (
        value === null ||
        value === undefined
    ) {
        return "-"
    }

    return Number(value)
        .toFixed(2)
}

const formatPercent = (
    row,
    column,
    value
) => {

    if (
        value === null ||
        value === undefined
    ) {
        return "-"
    }

    return `${Number(value).toFixed(2)}%`
}

const formatTimestamp = (ts, fallbackStr) => {

    if (ts) {
        const date = new Date(Number(ts))

        if (!isNaN(date.getTime())) {
            return formatDateTime(date)
        }
    }

    if (!fallbackStr) {
        return "-"
    }

    const parsed = new Date(String(fallbackStr).replace(" ", "T"))

    if (!isNaN(parsed.getTime())) {
        return formatDateTime(parsed)
    }

    return fallbackStr
}

const formatDateTime = (date) => {

    const pad = (n) => String(n).padStart(2, "0")

    return (
        `${date.getFullYear()}-` +
        `${pad(date.getMonth() + 1)}-` +
        `${pad(date.getDate())} ` +
        `${pad(date.getHours())}:` +
        `${pad(date.getMinutes())}:` +
        `${pad(date.getSeconds())}`
    )
}

const formatOpenDate = (row, column, value) => {
    return formatTimestamp(
        row.open_timestamp || row.open_fill_timestamp,
        value
    )
}

const formatCloseDate = (row, column, value) => {
    return formatTimestamp(
        row.close_timestamp,
        value
    )
}

</script>

<style scoped>
.is-profit,
.is-loss {
    font-size: 14px;
    font-weight: 500;
}

.is-profit {
    color: var(--el-color-success);
}

.is-loss {
    color: var(--el-color-danger);
}
</style>