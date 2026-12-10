"""
把网关返回的 qrcode 文本（如 weixin://...）或 payurl 渲染成 PNG，供面板发图。
"""
import io

import qrcode


# 把文本编码成二维码 PNG，返回图片字节。
def render_qrcode_png(text: str) -> bytes:
    if not isinstance(text, str) or not text:
        raise ValueError("二维码内容不能为空")
    qr = qrcode.QRCode(error_correction=qrcode.constants.ERROR_CORRECT_M, box_size=8, border=2)
    qr.add_data(text)
    qr.make(fit=True)
    buf = io.BytesIO()
    qr.make_image(fill_color="black", back_color="white").save(buf, format="PNG")
    return buf.getvalue()
