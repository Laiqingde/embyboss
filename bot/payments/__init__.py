"""
付费注册/续期的支付层。
- pricing：与网关无关的金额计算和天数校验（P1）
- base：网关接口 PaymentGateway、CreateResult / QueryResult、异常（P2）
- epay_gateway：易支付 V1 签名/验签、下单、查单（P2）
- qr：二维码 PNG 渲染（P2）
- service：订单服务 start_order / handle_paid / confirm_by_query 与开通钩子注册表（P3）；到账私聊通知（P4）
- reconcile：定时对账与订单过期（P4，调度注册见 bot/scheduler/pay_reconcile.py）
"""
