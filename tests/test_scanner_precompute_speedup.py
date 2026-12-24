"""阶段4 扫描预计算等价性：签名缓存不改变内容哈希；增量落盘结构不变。

不启动多进程池、不加载全市场数据，仅验证签名缓存的正确性
（文件变化必重算、内容一致哈希一致）与 selection store 往返一致。
"""
from pathlib import Path

import hashlib

from app.services.backtest_scanner import (
    _FILE_SIG_CACHE,
    _file_content_signature,
    _load_selection_store,
    _save_selection_store,
    _selection_store_path,
)


def _reset_sig_cache():
    _FILE_SIG_CACHE.clear()


def test_file_signature_stable_and_detects_change(tmp_path: Path):
    _reset_sig_cache()
    p = tmp_path / "BTC_USDT_USDT-4h-futures.feather"
    payload = b"col\x00data-1" * 10
    p.write_bytes(payload)
    expected = hashlib.sha256(payload).hexdigest()
    sig1 = _file_content_signature(p)
    assert sig1 == [p.name, len(payload), expected]
    sig2 = _file_content_signature(p)
    assert sig2 == sig1
    # 同尺寸不同内容（写文件 size 相同但内容不同）哈希必须变化
    payload2 = b"col\x00data-2" * 10
    assert len(payload2) == len(payload)
    p.write_bytes(payload2)
    sig3 = _file_content_signature(p)
    assert sig3[2] == hashlib.sha256(payload2).hexdigest()
    assert sig3[2] != sig1[2]
    # 缺失文件
    assert _file_content_signature(tmp_path / "none.feather") == ["none.feather", None, None]
    _reset_sig_cache()


def test_selection_store_roundtrip(tmp_path: Path):
    _reset_sig_cache()
    identity = {"version": 6, "side": "long", "test": True}
    path = tmp_path / "selections.json"
    cutoffs = {
        "2024-01-01T00:00:00+00:00": ["BTC/USDT:USDT"],
        "2024-01-01T04:00:00+00:00": {"ETH/USDT:USDT": 72.5},
    }
    _save_selection_store(path, identity, cutoffs)
    loaded = _load_selection_store(path, identity)
    assert loaded == cutoffs
    # 身份不匹配时整体失效（原行为）
    assert _load_selection_store(path, {"version": 6, "side": "short"}) == {}
    # 路径确定性：同 identity 同路径
    assert _selection_store_path(identity) == _selection_store_path(dict(identity))
