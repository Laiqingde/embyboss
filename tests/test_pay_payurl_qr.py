"""
payurl（支付页面链接）也发二维码：payment_message 同时给出链接和二维码内容；member_panel._send_payment 发二维码图片，
图片下带「🔗 前往支付」和「❌ 取消订单」；按钮被拒时去掉链接按钮、把链接写进说明重发；二维码发不出去时退回文字链接。
限流复用旧订单（sql_order 保存的 pay_kind/pay_value）走同一路径。
"""
import ast
import asyncio
import logging
from datetime import datetime
from decimal import Decimal

from bot.payments import renew_flow, service
from bot.payments.epay_gateway import CreateResult
from bot.payments.qr import render_qrcode_png
from conftest import ROOT

PAYURL = "https://y1yun.net/pay/submit/abc123/"


def _started(kind="payurl", value=PAYURL, reused=False):
    return service.StartedOrder(out_trade_no="20261210000000abcdef", amount=Decimal("30.00"),
                                result=CreateResult(trade_no="T1", kind=kind, value=value), days=30,
                                pay_type="alipay", expire_at=datetime(2026, 12, 10, 12, 15), reused=reused)


def test_payurl_message_has_qr_and_link_both_kinds():
    for kind in ("renew", "register"):
        m = renew_flow.payment_message(_started(), kind=kind)
        assert m.url == PAYURL and m.qr_content == PAYURL
        assert "扫描二维码" in m.text and "前往支付" in m.text
        assert render_qrcode_png(m.qr_content).startswith(b"\x89PNG")


def test_reused_payurl_order_also_has_qr():
    m = renew_flow.payment_message(_started(reused=True))
    assert m.url == PAYURL and m.qr_content == PAYURL and "已有一笔待支付" in m.text


class _User:
    id = 42


class _Call:
    from_user = _User()


class _Bot:
    def __init__(self, fail_times=0):
        self.fail_times = fail_times
        self.photos = []

    async def send_photo(self, chat_id, photo, caption, reply_markup):
        if self.fail_times:
            self.fail_times -= 1
            raise RuntimeError("BUTTON_URL_INVALID")
        self.photos.append((chat_id, photo.getvalue(), caption, reply_markup))


def _send_payment_fn(fake_bot, edits, deletes, edit_result=True, render=render_qrcode_png):
    """member_panel.py 整体导入要真实 Pyrogram Client 和数据库；用 ast 只取出真实的 _send_payment 在桩命名空间里执行。"""
    from io import BytesIO
    tree = ast.parse((ROOT / "bot/modules/panel/member_panel.py").read_text(encoding="utf-8"))
    fn = next(n for n in tree.body if isinstance(n, ast.AsyncFunctionDef) and n.name == "_send_payment")

    async def edit_message(call, text, buttons=None):
        edits.append((text, buttons))
        return edit_result

    async def delete_message(call):
        deletes.append(call)

    ns = {"renew_flow": renew_flow, "render_qrcode_png": render, "BytesIO": BytesIO, "bot": fake_bot,
          "ikb": lambda rows: rows, "editMessage": edit_message, "deleteMessage": delete_message,
          "LOGGER": logging.getLogger("bot-test")}
    exec(compile(ast.Module(body=[fn], type_ignores=[]), "member_panel.py", "exec"), ns)
    return ns["_send_payment"]


CANCEL_ROW = [("❌ 取消订单", "paycancel-20261210000000abcdef")]


def _run(send, pm):
    asyncio.run(send(_Call(), pm, "付费续期", "20261210000000abcdef"))


def test_send_payurl_sends_qr_photo_with_link_and_cancel_buttons():
    fake, edits, deletes = _Bot(), [], []
    pm = renew_flow.payment_message(_started())
    _run(_send_payment_fn(fake, edits, deletes), pm)
    assert len(fake.photos) == 1 and not edits and len(deletes) == 1
    chat_id, png, caption, markup = fake.photos[0]
    assert chat_id == 42 and png.startswith(b"\x89PNG") and caption == pm.text
    assert markup == [[("🔗 前往支付", PAYURL, "url")], CANCEL_ROW]


def test_send_payurl_button_rejected_resends_photo_with_link_in_caption():
    fake, edits, deletes = _Bot(fail_times=1), [], []
    pm = renew_flow.payment_message(_started())
    _run(_send_payment_fn(fake, edits, deletes), pm)
    assert len(fake.photos) == 1 and not edits
    _, _, caption, markup = fake.photos[0]
    assert PAYURL in caption and markup == [CANCEL_ROW]


def test_send_payurl_photo_fails_falls_back_to_link_message():
    fake, edits, deletes = _Bot(fail_times=2), [], []
    pm = renew_flow.payment_message(_started())
    _run(_send_payment_fn(fake, edits, deletes), pm)
    assert not fake.photos and not deletes
    assert edits == [(pm.text, [[("🔗 前往支付", PAYURL, "url")], CANCEL_ROW])]


def test_send_payurl_render_fails_and_button_rejected_gives_plain_link():
    def broken(_):
        raise ValueError("boom")

    fake, edits, deletes = _Bot(), [], []
    pm = renew_flow.payment_message(_started())
    _run(_send_payment_fn(fake, edits, deletes, edit_result=False, render=broken), pm)
    assert not fake.photos and len(edits) == 2
    assert PAYURL in edits[1][0] and edits[1][1] == [CANCEL_ROW]


def test_send_qrcode_kind_unchanged():
    fake, edits, deletes = _Bot(), [], []
    pm = renew_flow.payment_message(_started("qrcode", "weixin://wxpay/x"))
    _run(_send_payment_fn(fake, edits, deletes), pm)
    assert len(fake.photos) == 1 and fake.photos[0][3] == [CANCEL_ROW]

    fake, edits, deletes = _Bot(fail_times=1), [], []
    _run(_send_payment_fn(fake, edits, deletes), pm)
    assert not fake.photos and "weixin://wxpay/x" in edits[0][0] and edits[0][1] == [CANCEL_ROW]
