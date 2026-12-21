"""碎片尾仓清理可执行性 & 扫描器异常映射测试。"""
import ast
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parent.parent


def _load_function(file: str, name: str, namespace: dict):
    tree = ast.parse((ROOT / file).read_text(encoding="utf-8"))
    nodes = [
        n for n in tree.body
        if isinstance(n, ast.FunctionDef) and n.name == name
    ]
    assert len(nodes) == 1, f"{file} 缺失函数 {name}"
    ns = dict(namespace)
    exec(compile(ast.Module(body=nodes, type_ignores=[]), file, "exec"), ns)  # noqa: S102
    return ns[name]


def test_full_close_adjust_allowed_handles_precision_and_min_limits():
    import numpy as np

    fn = _load_function("strategies/GridBotBase.py", "pure_full_close_adjust_allowed", {"np": np})

    # 数量精度对齐，整笔平仓可走负仓位调整
    assert fn(100, 10, 5, 100, 0.001, 5) is True
    # 精度截断后剩余价值 1 USDT < min_exit_stake 5，freqtrade 会拒绝 -> 应走 custom_exit
    assert fn(100, 10, 5, 99.9, 0.001, 5) is False
    # 剩余价值 >= min_exit_stake 可先部分成交，再清理余量
    assert fn(100, 10, 5, 99, 0.001, 5) is True
    # 整笔数量低于最小数量
    assert fn(0.00001, 10, 5, 0.00001, 0.001, 0) is False
    # 整笔名义价值低于最小名义价值
    assert fn(1, 1, 0, 1, 0.001, 5) is False
    # 非法/零数量
    assert fn(0, 10, 5, 0, 0, 0) is False


def test_scanner_http_error_maps_upstream_network_errors():
    class RequestTimeout(Exception):
        pass

    class RateLimitExceeded(Exception):
        pass

    class NetworkError(Exception):
        pass

    class BaseError(Exception):
        pass

    class HTTPException(Exception):
        def __init__(self, status_code, detail):
            super().__init__(detail)
            self.status_code = status_code
            self.detail = detail

    fake_ccxt = SimpleNamespace(
        RequestTimeout=RequestTimeout,
        RateLimitExceeded=RateLimitExceeded,
        NetworkError=NetworkError,
        BaseError=BaseError,
    )
    fn = _load_function(
        "backend/app/api/scanner.py",
        "_scanner_http_error",
        {
            "ccxt": fake_ccxt,
            "HTTPException": HTTPException,
            "logger": SimpleNamespace(warning=lambda *a, **k: None),
        },
    )

    timeout = fn(RequestTimeout("timed out"))
    assert timeout.status_code == 502
    assert "超时" in timeout.detail

    rate = fn(RateLimitExceeded("429"))
    assert rate.status_code == 502
    assert "频繁" in rate.detail

    network = fn(NetworkError("connect failed"))
    assert network.status_code == 502
    assert "失败" in network.detail

    other = fn(BaseError("unknown"))
    assert other.status_code == 502
    assert "失败" in other.detail


def test_scanner_exchange_sets_connect_timeout(monkeypatch):
    pytest.importorskip("ccxt")
    from app.services import grid_scanner

    monkeypatch.setenv("GRID_SCANNER_TIMEOUT_MS", "12345")
    scanner = grid_scanner.GridScanner()
    assert scanner.exchange.timeout == 12345
