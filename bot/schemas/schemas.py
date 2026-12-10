import json
import os
from decimal import Decimal
from pydantic import BaseModel, Field, SecretStr, field_serializer, field_validator, model_validator
from typing import Dict, List, Optional, Union

# 嵌套式的数据设计，规范数据 config.json

MAX_INT_VALUE = 2147483647  # 2^31 - 1
MIN_INT_VALUE = -2147483648  # -2^31

class ExDate(BaseModel):
    mon: int = 30
    sea: int = 90
    half: int = 180
    year: int = 365
    used: int = 0
    unused: int = -1
    code: str = 'code'
    link: str = 'link'


# class UserBuy(BaseModel):
#     stat: StrictBool
#
#     # 转换 字符串为布尔
#     @field_validator('stat', mode='before')
#     def convert_to_bool(cls, v):
#         if isinstance(v, str):
#             return v.lower() == 'y'
#         return v
#
#     text: bool
#     button: List[str]


class Open(BaseModel):
    stat: bool
    open_us: int = 30
    all_user: int
    register_worker_count: int = 5
    register_queue_limit: int = 100
    timing: int = 0
    tem: Optional[int] = 0
    # allow_code: StrictBool
    # @field_validator('allow_code', mode='before')
    # def convert_to_bool(cls, v):
    #     if isinstance(v, str):
    #         return v.lower() == 'y'
    #     return v

    checkin: bool
    checkin_lv: Optional[str] = 'd'
    exchange: bool
    whitelist: bool
    use_whitelist_code: bool = False
    invite: bool
    invite_lv: Optional[str] = 'b'
    leave_ban: bool
    uplays: bool = True
    checkin_reward: Optional[List[int]] = [1, 10]
    exchange_cost: int = 300
    whitelist_cost: int = 9999
    invite_cost: int = 1000
    srank_cost: int = 5

    # 每次创建 Open 对象时被重置为 0
    def __init__(self, **data):
        super().__init__(**data)
        self.timing = 0


class Ranks(BaseModel):
    logo: str = "SAKURA"
    backdrop: bool = False


class Schedall(BaseModel):
    dayrank: bool = True
    weekrank: bool = True
    dayplayrank: bool = False
    weekplayrank: bool = True
    check_ex: bool = True
    low_activity: bool = False
    partition_check: bool = True
    day_ranks_message_id: int = 0
    week_ranks_message_id: int = 0
    restart_chat_id: int = 0
    restart_msg_id: int = 0
    backup_db: bool = True

    def __init__(self, **data):
        super().__init__(**data)
        if self.day_ranks_message_id == 0 or self.week_ranks_message_id == 0:
            if os.path.exists("log/rank.json"):
                with open("log/rank.json", "r") as f:
                    i = json.load(f)
                    self.day_ranks_message_id = i.get("day_ranks_message_id", 0)
                    self.week_ranks_message_id = i.get("week_ranks_message_id", 0)


class Proxy(BaseModel):
    scheme: Optional[str] = ""  # "socks4", "socks5" and "http" are supported
    hostname: Optional[str] = ""
    port: Optional[int] = None
    username: Optional[str] = ""
    password: Optional[str] = ""


class MP(BaseModel):
    status: bool = False
    url: Optional[str] = ""
    username: Optional[str] = ""
    password: Optional[str] = ""
    access_token: Optional[str] = ""
    price: int = 1
    download_log_chatid: Optional[int] = None
    lv: Optional[str] = "b"

class AutoUpdate(BaseModel):
    status: bool = False  # 默认关闭，避免自动拉取覆盖本 fork 的改动
    git_repo: Optional[str] = "Laiqingde/embyboss"  # github仓库名/魔改的请填自己的仓库
    commit_sha: Optional[str] = None  # 最近一次commit
    up_description: Optional[str] = None  # 更新描述


class API(BaseModel):
    status: bool = False  # 默认关闭
    http_url: Optional[str] = "0.0.0.0"
    http_port: Optional[int] = 8838
    allow_origins: Optional[List[Union[str, int]]] = None

    def __init__(self, **data):
        super().__init__(**data)
        if self.allow_origins is None:
            self.allow_origins = ["*"]
            # 如果未设置，默认为 ["*"]，为了安全可以设置成本机ip&反代的域名，列表可包含多个
class RedEnvelope(BaseModel):
    status: bool = True  # 是否开启红包
    allow_private: bool = True # 是否允许专属红包

class Pay(BaseModel):
    """付费注册/续期（易支付 V1 协议）配置。注册与续期共用 unit_price（元/天）。"""
    status: bool = False  # 总开关，默认关闭
    gateway_url: Optional[str] = None  # 易支付站点根地址，如 https://xxx/ ，下单拼 mapi.php，查单拼 api.php
    pid: Optional[str] = None  # 商户 ID
    key: Optional[SecretStr] = None  # 商户密钥；SecretStr 保证 repr/str/日志里显示为 **********
    notify_domain: Optional[str] = None  # 公网 HTTPS 回调域名，用于拼 notify_url
    unit_price: Decimal = Decimal("1.00")  # 元/天
    min_days: int = 30
    max_days: int = 3650
    order_expire_minutes: int = 15

    @field_validator("key", mode="before")
    @classmethod
    def _empty_key_to_none(cls, v):
        # config.json 里留空的 "" 视为未配置
        if isinstance(v, str) and v == "":
            return None
        return v

    @field_validator("unit_price", mode="before")
    @classmethod
    def _price_from_float(cls, v):
        # json 里若写成数字 0.33，json.load 得到 float；用 str 中转避免二进制浮点误差
        if isinstance(v, float):
            return Decimal(str(v))
        return v

    @field_validator("unit_price")
    @classmethod
    def _check_price(cls, v: Decimal):
        if not v.is_finite() or v <= 0:
            raise ValueError("unit_price 必须大于 0")
        if v >= Decimal("100000000"):  # 订单表 unit_price 为 Numeric(10,2)
            raise ValueError("unit_price 过大")
        if v != v.quantize(Decimal("0.01")):
            raise ValueError("unit_price 最多保留 2 位小数")
        return v.quantize(Decimal("0.01"))

    @model_validator(mode="after")
    def _check_days(self):
        if self.min_days < 1:
            raise ValueError("min_days 必须 >= 1")
        if self.max_days < self.min_days:
            raise ValueError("max_days 必须 >= min_days")
        if self.order_expire_minutes < 1:
            raise ValueError("order_expire_minutes 必须 >= 1")
        return self

    # 写回 config.json（model_dump(mode="json")）时：key 还原为明文，否则会被写成 ********** 导致密钥丢失；
    # unit_price 写成字符串 "1.00"，避免变成 float 丢精度。
    @field_serializer("key", when_used="json")
    def _dump_key(self, v: Optional[SecretStr]):
        return v.get_secret_value() if v is not None else None

    @field_serializer("unit_price", when_used="json")
    def _dump_price(self, v: Decimal):
        return str(v)


class Config(BaseModel):
    bot_name: str
    bot_token: str
    owner_api: int
    owner_hash: str
    owner: int
    group: List[int]
    main_group: str
    chanel: str
    bot_photo: str
    open: Open
    admins: Optional[List[int]] = []
    money: str
    emby_api: str
    emby_url: str
    emby_block: Optional[List[str]] = []
    emby_line: str
    extra_emby_libs: Optional[List[str]] = []
    db_host: str
    db_user: str
    db_pwd: str
    db_name: str
    db_port: int = 3306
    tz_ad: Optional[str] = None
    tz_api: Optional[str] = None
    tz_id: Optional[List[Union[int, str]]] = []  # int for Nezha, str (UUID) for Komari
    tz_version: Optional[str] = "v0"  # "v0" for Nezha V0, "v1" for Nezha V1, "komari" for Komari
    tz_username: Optional[str] = None  # V1 API only
    tz_password: Optional[str] = None  # V1 API only
    ranks: Ranks
    schedall: Schedall
    db_is_docker: bool = False
    db_docker_name: str = "mysql"
    db_backup_dir: str = "./db_backup"
    db_backup_maxcount: int = 7
    # another_line: Optional[List[str]] = []
    # 如果使用的是 Python 3.10+ ，|运算符能用
    # w_anti_channel_ids: Optional[List[str | int]] = []
    w_anti_channel_ids: Optional[List[Union[str, int]]] = []
    proxy: Optional[Proxy] = Proxy()
    # kk指令中赠送资格的天数
    kk_gift_days: int = 30
    # 是否狙杀皮套人
    fuxx_pitao: bool = True
    # 活跃检测天数，默认21天
    activity_check_days: int = 21
    # 封存账号天数，默认5天
    freeze_days: int = 5
    # 白名单用户专属的emby线路
    emby_whitelist_line: Optional[str] = None
    # 客户端过滤总开关
    client_filter_enabled: bool = False
    # 被拦截的user-agent模式列表
    blocked_clients: Optional[List[str]] = None
    # 客户端过滤模式：blacklist=命中黑名单拦截，whitelist=未命中白名单拦截
    client_filter_mode: str = "blacklist"
    # 被允许的user-agent模式列表，仅client_filter_mode为whitelist时生效
    allowed_clients: Optional[List[str]] = None
    # 是否在检测到可疑客户端时终止会话
    client_filter_terminate_session: bool = True
    # 是否在检测到可疑客户端时封禁用户
    client_filter_block_user: bool = False
    # 是否在检测到线路权限违规时终止会话
    line_filter_terminate_session: bool = True
    # 是否在检测到线路权限违规时封禁用户
    line_filter_block_user: bool = False
    # 分区名 -> 库名列表
    partition_libs: Dict[str, List[str]] = Field(default_factory=dict)
    moviepilot: MP = Field(default_factory=MP)
    auto_update: AutoUpdate = Field(default_factory=AutoUpdate)
    red_envelope: RedEnvelope = Field(default_factory=RedEnvelope)
    api: API = Field(default_factory=API)
    pay: Pay = Field(default_factory=Pay)

    def __init__(self, **data):
        super().__init__(**data)
        if self.owner in self.admins:
            self.admins.remove(self.owner)

    @classmethod
    def load_config(cls):
        with open("config.json", "r", encoding="utf-8") as f:
            config = json.load(f)
            return cls(**config)

    def save_config(self):
        with open("config.json", "w", encoding="utf-8") as f:
            # mode="json"：Decimal/SecretStr 等非 JSON 原生类型交给各字段的序列化器处理
            json.dump(self.model_dump(mode="json"), f, indent=4, ensure_ascii=False)


class Yulv(BaseModel):
    wh_msg: List[str]
    red_bag: List[str]

    @classmethod
    def load_yulv(cls):
        with open("bot/func_helper/yvlu.json", "r", encoding="utf-8") as f:
            yulv = json.load(f)
            return cls(**yulv)
