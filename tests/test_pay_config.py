import json
from decimal import Decimal

import pytest
from pydantic import ValidationError

from bot.schemas.schemas import Config, Pay

SECRET = "s3cr3t-merchant-key"


def minimal_config(**extra):
    """只含 Config 必填字段、不含 pay 段的最小配置（模拟旧 config.json）。"""
    data = {
        "bot_name": "b", "bot_token": "t", "owner_api": 1, "owner_hash": "h", "owner": 1,
        "group": [-1001], "main_group": "g", "chanel": "c", "bot_photo": "p",
        "open": {"stat": False, "all_user": 1, "checkin": True, "exchange": True, "whitelist": True,
                 "invite": False, "leave_ban": True},
        "money": "m", "emby_api": "a", "emby_url": "u", "emby_line": "l",
        "db_host": "h", "db_user": "u", "db_pwd": "p", "db_name": "n",
        "ranks": {}, "schedall": {},
    }
    data.update(extra)
    return data


def test_missing_pay_section_uses_defaults():
    cfg = Config(**minimal_config())
    p = cfg.pay
    assert p.status is False
    assert p.gateway_url is None and p.pid is None and p.key is None and p.notify_domain is None
    assert p.unit_price == Decimal("1.00")
    assert (p.min_days, p.max_days, p.order_expire_minutes) == (30, 3650, 15)


def test_key_hidden_in_repr_and_str():
    p = Pay(pid="1001", key=SECRET)
    cfg = Config(**minimal_config(pay={"key": SECRET}))
    for text in (repr(p), str(p), f"{p}", repr(cfg), str(cfg), repr(p.key), str(p.key)):
        assert SECRET not in text
    assert p.key.get_secret_value() == SECRET


def test_empty_key_is_none():
    assert Pay(key="").key is None


@pytest.mark.parametrize("raw,expected", [
    ("0.33", Decimal("0.33")),
    (0.1, Decimal("0.10")),     # json 里写成数字也不能带出 0.1000000000000000055...
    (0.33, Decimal("0.33")),
    (2, Decimal("2.00")),
    ("1.5", Decimal("1.50")),
])
def test_unit_price_parsing(raw, expected):
    price = Pay(unit_price=raw).unit_price
    assert price == expected
    assert str(price) == str(expected)


@pytest.mark.parametrize("kwargs", [
    {"unit_price": "0"}, {"unit_price": "-1"}, {"unit_price": "0.333"}, {"unit_price": "NaN"},
    {"unit_price": "100000000"},
    {"min_days": 0}, {"min_days": 30, "max_days": 29}, {"order_expire_minutes": 0},
])
def test_invalid_pay_rejected(kwargs):
    with pytest.raises(ValidationError):
        Pay(**kwargs)


def test_min_equals_max_allowed():
    assert Pay(min_days=30, max_days=30).max_days == 30


def test_save_and_reload_roundtrip(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    pay = {"status": True, "gateway_url": "https://pay.example/", "pid": "1001", "key": SECRET,
           "notify_domain": "https://bot.example", "unit_price": 0.33, "min_days": 30, "max_days": 365}
    (tmp_path / "config.json").write_text(json.dumps(minimal_config(pay=pay)), encoding="utf-8")

    cfg = Config.load_config()
    cfg.save_config()
    saved = json.loads((tmp_path / "config.json").read_text(encoding="utf-8"))

    assert saved["pay"]["unit_price"] == "0.33"  # 字符串，不是 float
    assert saved["pay"]["key"] == SECRET  # 写回明文，不能变成 **********
    assert saved["pay"]["max_days"] == 365

    again = Config.load_config()
    assert again.pay.unit_price == Decimal("0.33")
    assert again.pay.key.get_secret_value() == SECRET
    assert again.pay == cfg.pay


def test_save_old_config_adds_default_pay(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "config.json").write_text(json.dumps(minimal_config()), encoding="utf-8")
    Config.load_config().save_config()
    saved = json.loads((tmp_path / "config.json").read_text(encoding="utf-8"))
    assert saved["pay"]["status"] is False
    assert saved["pay"]["key"] is None
    assert saved["pay"]["unit_price"] == "1.00"


def test_config_example_pay_section_valid():
    from conftest import ROOT
    text = (ROOT / "config_example.json").read_text(encoding="utf-8")
    # config_example.json 其他字段用 xxxxxxx 占位，整体不是合法 JSON，只截取 pay 段校验
    start = text.index('"pay"')
    pay_json = "{" + text[start:text.rindex("}")].strip() + "}"
    p = Pay(**json.loads(pay_json)["pay"])
    assert p.status is False and p.key is None and p.unit_price == Decimal("1.00")
