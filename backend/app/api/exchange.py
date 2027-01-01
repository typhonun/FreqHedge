# backend/app/api/exchange.py
from fastapi import APIRouter, Query, Body, HTTPException, Depends
from pydantic import BaseModel
from sqlalchemy.orm import Session
import ccxt
from app.db import get_db
from app.services.exchange_service import ExchangeService
from app.services.exchange_account_service import ExchangeAccountService
from app.services.bot_manager import BotManager
from app.services.config_service import ConfigService
from app.services.freqtrade_client import FreqtradeClient
from app.services.bot_runtime import list_running_bots, list_all_bots, get_bot_url
from app.services.license_service import LicenseService

router = APIRouter()


class ExchangeConnectionRequest(BaseModel):
    exchange: str
    apiKey: str
    apiSecret: str
    passphrase: str = ""
    tradingMode: str = "futures"


@router.post("/balance")
def account_balance(data: ExchangeConnectionRequest):
    try:
        return ExchangeService.get_account_balance(
            data.exchange, data.apiKey.strip(), data.apiSecret.strip(),
            data.passphrase.strip(), data.tradingMode
        )
    except Exception as exc:
        raise HTTPException(400, f"获取交易所余额失败：{str(exc)[:240]}")


@router.post("/wallets")
def account_wallets(data: ExchangeConnectionRequest):
    try:
        return ExchangeService.get_account_wallets(
            data.exchange, data.apiKey.strip(), data.apiSecret.strip(), data.passphrase.strip()
        )
    except Exception as exc:
        raise HTTPException(400, f"获取交易所钱包余额失败：{str(exc)[:240]}")


@router.get("/pairs")
def get_pairs(
        exchange: str = Query("binance"),
        market: str = Query("futures"),  # 接收 market 参数
):
    if exchange == "binance":
        if market == "futures":
            return ExchangeService.get_binance_usdt_futures_pairs()
        elif market == "spot":
            # ★ 调用刚才新增的现货方法
            return ExchangeService.get_binance_usdt_spot_pairs()

    # 其他交易所或模式可以留空或以后扩展
    return []


@router.get("/pair_limits")
def get_pair_limits(pair: str = Query(...)):
    """
    动态获取指定交易对的最小下单量和最小名义价值 (USDT)
    """
    default_res = {"min_qty": 0.001, "min_notional": 10.0}

    try:
        # Binance exchangeInfo is authoritative for the selected Binance
        # futures pair, including quantity-derived minimum notional.
        direct_limits = ExchangeService.get_binance_usdt_futures_pair_limits(pair)
        if direct_limits:
            return direct_limits

        # 1. 优先找正在运行的 bot
        bots = list_running_bots()
        if not bots:
            # 如果没有正在运行的，找所有非草稿状态的机器人（即使是停止的）
            bots = [b for b in list_all_bots() if b.get("status") != "draft"]

        if not bots:
            # 草稿阶段没有可借用的 bot，直接从币安获取交易对限额。
            direct_limits = ExchangeService.get_binance_usdt_futures_pair_limits(pair)
            return direct_limits or default_res

        # 2. 借用这个 bot 的 API 去查
        bot = bots[0]
        url = get_bot_url(bot["id"], "long")

        # 3. 请求 /api/v1/markets
        markets = FreqtradeClient.get(url, "/api/v1/markets")

        # 4. 解析目标交易对
        if pair not in markets:
            direct_limits = ExchangeService.get_binance_usdt_futures_pair_limits(pair)
            return direct_limits or default_res

        limits = markets[pair].get("limits", {})
        amount_limits = limits.get("amount", {})
        cost_limits = limits.get("cost", {})

        min_qty = amount_limits.get("min")
        min_notional = cost_limits.get("min")

        result = {
            "min_qty": float(min_qty) if min_qty else 0.001,
            "min_notional": float(min_notional) if min_notional else 10.0
        }
        if not min_qty and not min_notional:
            direct_limits = ExchangeService.get_binance_usdt_futures_pair_limits(pair)
            return direct_limits or result
        return result

    except Exception as e:
        print(f"[exchange] get_pair_limits failed: {e}")
        try:
            return (
                ExchangeService.get_binance_usdt_futures_pair_limits(pair)
                or default_res
            )
        except Exception as direct_error:
            print(f"[exchange] direct pair limits lookup failed: {direct_error}")
            return default_res


# ================= 账户地址簿（exchange_accounts 表） =================

def _push_account_to_bots(account: dict) -> list:
    """把账户快照推送给所有引用它的 bot（exchangeAccountId 匹配），
    更新 bots.exchangeAccountJson 并重新生成 config 文件。
    正在运行的 bot 需要用户手动重启。返回被更新的 bot id 列表。"""
    account_id = str(account.get("id") or "")
    updated = []
    bots = BotManager.list_all()

    for bot in bots:
        if str(bot.get("exchangeAccountId") or "") != account_id:
            continue

        new_json = {
            "exchange": account.get("exchange") or "",
            "apiKey": account.get("apiKey") or "",
            "apiSecret": account.get("apiSecret") or "",
            "passphrase": account.get("passphrase") or "",
        }

        payload = {
            "base": {
                "name": bot["name"],
                "pair": bot["pair"],
                "capital": bot["capital"],
                "stakeAmount": bot.get("stakeAmount", 10),
                "leverage": bot.get("leverage", 10),
                "maxOpenTrades": bot.get("maxOpenTrades", 3),
                "dryRun": bot.get("dryRun", True),
                "enableLong": bot.get("enableLong", True),
                "enableShort": bot.get("enableShort", False),
                "hedgeMode": bot.get("hedgeMode", False),
                "tradingMode": bot.get("tradingMode", "futures"),
                "marginMode": bot.get("marginMode", "cross"),
                "strategyType": bot.get("strategyType") or "dca",
                "exchangeAccountId": bot.get("exchangeAccountId"),
                "exchangeAccount": new_json,
            },
            "risk": {
                "tp_enabled": bot.get("tp_enabled", False),
                "tp_mode": bot.get("tp_mode", "amount"),
                "tp_amount": bot.get("tp_amount", 0),
                "tp_ratio": bot.get("tp_ratio", 0),
                "sl_enabled": bot.get("sl_enabled", False),
                "sl_mode": bot.get("sl_mode", "amount"),
                "sl_amount": bot.get("sl_amount", 0),
                "sl_ratio": bot.get("sl_ratio", 0),
                "trail_enabled": bot.get("trail_enabled", False),
                "trail_mode": bot.get("trail_mode", "ratio"),
                "trail_activate_amount": bot.get("trail_activate_amount", 0),
                "trail_activate_ratio": bot.get("trail_activate_ratio", 0),
                "trail_drawdown_amount": bot.get("trail_drawdown_amount", 0),
                "trail_drawdown_ratio": bot.get("trail_drawdown_ratio", 0),
                "auto_stop_on_tp": bot.get("auto_stop_on_tp", True),
                "auto_stop_on_sl": bot.get("auto_stop_on_sl", True),
                "auto_stop_on_trail": bot.get("auto_stop_on_trail", True),
            },
            "longConfig": bot.get("longConfig"),
            "shortConfig": bot.get("shortConfig"),
            "gridConfig": bot.get("gridConfig"),
        }

        BotManager.update(bot["id"], payload)
        ConfigService.generate_configs(bot["id"], payload)
        updated.append(bot["id"])

    return updated


@router.get("/accounts")
def list_accounts(db: Session = Depends(get_db)):
    """账户列表（密钥脱敏：apiSecret/passphrase="***"，apiKey 仅后4位）。"""
    return {"accounts": ExchangeAccountService.list_accounts(db)}


@router.post("/accounts")
def create_account(account: dict = Body(...), db: Session = Depends(get_db)):
    # 已有账户（带 id）走更新分支，不占新增配额
    if not str(account.get("id") or "").strip():
        LicenseService.ensure_quota("exchange_accounts")
    saved = ExchangeAccountService.upsert(db, account)
    return {"success": True, "account": saved}


@router.put("/accounts/{account_id}")
def update_account(account_id: str, account: dict = Body(...),
                   db: Session = Depends(get_db)):
    """更新账户。密钥字段为 "***"/空 或 apiKey 为 "****xxxx" 时保留库中旧值。
    保存后自动把新快照同步到所有引用该账户的 bot。"""
    account = dict(account)
    account["id"] = account_id
    # 归一化密钥字段：脱敏占位/缺省视为沿用旧值，再与旧值比较判断是否真变更
    old = ExchangeAccountService.get_account(db, account_id, masked=False) or {}
    cred_keys = ("exchange", "apiKey", "apiSecret", "passphrase")

    def _effective(key):
        v = account.get(key)
        if v is None:
            return old.get(key)
        if key in ("apiSecret", "passphrase") and v in ("", "***"):
            return old.get(key)
        if key == "apiKey" and isinstance(v, str) and v.startswith("****"):
            return old.get(key)
        return v

    creds_changed = any(_effective(k) != old.get(k) for k in cred_keys)
    saved = ExchangeAccountService.upsert(db, account)

    synced = []
    # 仅实盘账户的密钥变更才需要推送；模拟账户无密钥，跳过避免无谓重建 config
    if creds_changed and not saved.get("isSimulation"):
        full = ExchangeAccountService.get_account(db, account_id, masked=False)
        if full:
            synced = _push_account_to_bots(full)
    return {"success": True, "account": saved, "syncedBots": synced}


@router.delete("/accounts/{account_id}")
def delete_account(account_id: str, db: Session = Depends(get_db)):
    """删除账户。bot 保存的是密钥快照，不受影响；返回引用计数供前端提示。"""
    usage = ExchangeAccountService._usage_map().get(str(account_id), 0)
    ok = ExchangeAccountService.delete(db, account_id)
    if not ok:
        raise HTTPException(404, "账户不存在")
    return {"success": True, "usedByBots": usage}


@router.post("/accounts/{account_id}/test")
def test_stored_account(account_id: str, db: Session = Depends(get_db)):
    """用库中存储的密钥测试连接（密钥不出后端）。"""
    creds = ExchangeAccountService.get_credentials(db, account_id)
    if not creds:
        raise HTTPException(404, "账户不存在")
    if not creds.get("apiKey") or not creds.get("apiSecret"):
        raise HTTPException(400, "该账户没有可用的 API 密钥")
    return _do_test_connection(creds["exchange"], creds["apiKey"],
                               creds["apiSecret"], creds.get("passphrase") or "")


@router.post("/accounts/{account_id}/balance")
def stored_account_balance(account_id: str, tradingMode: str = Body("futures", embed=True),
                           db: Session = Depends(get_db)):
    """用库中密钥查询账户余额（供新建 bot 时回填可用资金）。"""
    creds = ExchangeAccountService.get_credentials(db, account_id)
    if not creds:
        raise HTTPException(404, "账户不存在")
    try:
        return ExchangeService.get_account_balance(
            creds["exchange"], creds["apiKey"], creds["apiSecret"],
            creds.get("passphrase") or "", tradingMode
        )
    except Exception as exc:
        raise HTTPException(400, f"获取交易所余额失败：{str(exc)[:240]}")


@router.post("/accounts/{account_id}/refresh")
def refresh_account_balance(account_id: str, db: Session = Depends(get_db)):
    """拉取钱包余额并回写 totalCapital/status/lastChecked，返回更新后的账户。"""
    creds = ExchangeAccountService.get_credentials(db, account_id)
    if not creds:
        raise HTTPException(404, "账户不存在")
    if not creds.get("apiKey") or not creds.get("apiSecret"):
        raise HTTPException(400, "该账户没有可用的 API 密钥")
    try:
        wallets = ExchangeService.get_account_wallets(
            creds["exchange"], creds["apiKey"], creds["apiSecret"],
            creds.get("passphrase") or ""
        )
        total = sum(float((w or {}).get("total") or 0) for w in wallets.values())
        from datetime import datetime as _dt
        saved = ExchangeAccountService.update_fields(db, account_id, {
            "totalCapital": round(total, 2),
            "status": "ok",
            "lastChecked": _dt.now().strftime("%Y-%m-%d %H:%M"),
        })
        return {"success": True, "account": saved, "wallets": wallets}
    except Exception as exc:
        ExchangeAccountService.update_fields(db, account_id, {"status": "error"})
        raise HTTPException(400, f"获取交易所钱包余额失败：{str(exc)[:240]}")


@router.post("/accounts/refresh-all")
def refresh_all_accounts(db: Session = Depends(get_db)):
    """刷新所有实盘账户余额（tradeStore/Dashboard 轮询用）。逐个容错。"""
    results = []
    for acc in ExchangeAccountService.list_accounts(db, masked=False):
        if acc.get("isSimulation") or not acc.get("apiKey"):
            continue
        try:
            wallets = ExchangeService.get_account_wallets(
                acc["exchange"], acc["apiKey"], acc["apiSecret"],
                acc.get("passphrase") or ""
            )
            total = sum(float((w or {}).get("total") or 0) for w in wallets.values())
            from datetime import datetime as _dt
            ExchangeAccountService.update_fields(db, acc["id"], {
                "totalCapital": round(total, 2),
                "status": "ok",
                "lastChecked": _dt.now().strftime("%Y-%m-%d %H:%M"),
            })
            results.append({"id": acc["id"], "ok": True})
        except Exception as exc:
            ExchangeAccountService.update_fields(db, acc["id"], {"status": "error"})
            results.append({"id": acc["id"], "ok": False, "error": str(exc)[:200]})
    accounts = ExchangeAccountService.list_accounts(db)
    return {"success": True, "results": results, "accounts": accounts}


# ================= 旧接口：保留兼容，改为从地址簿读取 =================

def _do_test_connection(exchange: str, api_key: str, api_secret: str, passphrase: str = ""):
    exchange_name = {"gate": "gateio", "huobi": "htx"}.get(exchange, exchange)
    exchange_class = getattr(ccxt, exchange_name, None)
    if exchange_class is None:
        raise HTTPException(400, "不支持的交易所")
    if not api_key or not api_secret:
        raise HTTPException(400, "API Key 和 API Secret 不能为空")

    config = {
        "apiKey": api_key,
        "secret": api_secret,
        "enableRateLimit": True,
        "timeout": 10000,
    }
    config["options"] = {"defaultType": "future"}
    if passphrase:
        config["password"] = passphrase

    try:
        client = exchange_class(config)
        client.fetch_balance({"type": "future"})
        return {"success": True}
    except Exception as exc:
        raise HTTPException(400, f"交易所连接失败：{str(exc)[:240]}")


@router.post("/test-connection")
def test_connection(data: ExchangeConnectionRequest):
    """Validate real exchange credentials without persisting them."""
    return _do_test_connection(
        data.exchange, data.apiKey.strip(), data.apiSecret.strip(),
        data.passphrase.strip()
    )
