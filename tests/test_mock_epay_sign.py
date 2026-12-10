"""模拟易支付网关（scripts/mock_epay/app.py）独立实现的签名与被测代码 bot/payments/epay_gateway.sign 交叉验证。"""
import importlib.util
import os
from pathlib import Path

import pytest

from bot.payments.epay_gateway import sign, verify

APP = Path(__file__).resolve().parents[1] / "scripts" / "mock_epay" / "app.py"
KEY = "TEST_KEY_abc123"


@pytest.fixture(scope="module")
def mock_app():
    os.environ.setdefault("MOCK_PID", "1001")
    os.environ.setdefault("MOCK_KEY", KEY)
    spec = importlib.util.spec_from_file_location("mock_epay_app", APP)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize("params", [
    {"pid": "1001", "type": "alipay", "out_trade_no": "A1", "notify_url": "https://x/pay/notify", "name": "Emby 续期 2 天",
     "money": "1.00", "clientip": "127.0.0.1", "sign_type": "MD5", "return_url": ""},
    {"pid": "1001", "trade_no": "T9", "out_trade_no": "B2", "type": "wxpay", "name": "名字 带空格&符号=",
     "money": "0.50", "trade_status": "TRADE_SUCCESS", "param": None},
    {"pid": 1001, "money": "12.30", "out_trade_no": "C3", "sign": "should-be-ignored"},
])
def test_mock_sign_matches_bot_sign(mock_app, params):
    assert mock_app.md5_sign(params, KEY) == sign(params, KEY)
    signed = dict(params, sign=mock_app.md5_sign(params, KEY))
    assert verify(signed, KEY)
