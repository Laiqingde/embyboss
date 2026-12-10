"""
用 Emby 自带的启动向导 API 无交互初始化一次性测试 Emby：设置管理员 → 完成向导 → 管理员登录 → 创建 API key。
只用标准库，在测试网络内的任意 python 容器里运行。成功时在 stdout 最后一行输出 EMBY_API_KEY=<key>（由运行脚本读取，不写进仓库）。

用法：EMBY_ADMIN_PASSWORD=<管理员密码> python emby_init.py http://pay-e2e-emby:8096 <管理员用户名>
（密码走环境变量而不是命令行参数：命令行参数在宿主机进程列表里可见）
"""
import json
import os
import sys
import time
import urllib.error
import urllib.request

AUTH = 'Emby UserId="", Client="pay-e2e", Device="pay-e2e", DeviceId="pay-e2e-init", Version="1.0.0"'


def call(base: str, method: str, path: str, body=None, token: str = None, form: bool = False):
    headers = {"X-Emby-Authorization": AUTH, "Accept": "application/json"}
    if token:
        headers["X-Emby-Token"] = token
    data = None
    if body is not None:
        if form:
            data = "&".join(f"{k}={urllib.request.quote(str(v))}" for k, v in body.items()).encode()
            headers["Content-Type"] = "application/x-www-form-urlencoded"
        else:
            data = json.dumps(body).encode()
            headers["Content-Type"] = "application/json"
    req = urllib.request.Request(base + path, data=data, method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            text = resp.read().decode() or "null"
            return resp.status, json.loads(text) if text.strip().startswith(("{", "[")) else text
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode()[:200]


def wait_ready(base: str, seconds: int = 180) -> dict:
    deadline = time.time() + seconds
    while time.time() < deadline:
        try:
            status, info = call(base, "GET", "/emby/System/Info/Public")
            if status == 200 and isinstance(info, dict):
                return info
        except Exception:  # noqa: BLE001  启动中连接被拒
            pass
        time.sleep(3)
    raise SystemExit("Emby 未在规定时间内就绪")


def main():
    base, admin, password = sys.argv[1].rstrip("/"), sys.argv[2], os.environ["EMBY_ADMIN_PASSWORD"]
    info = wait_ready(base)
    print(f"Emby 版本 {info.get('Version')}")
    steps = [
        ("POST", "/emby/Startup/Configuration",
         {"UICulture": "en-us", "MetadataCountryCode": "US", "PreferredMetadataLanguage": "en"}),
        ("POST", "/emby/Startup/User", {"Name": admin, "Password": password}),
        ("POST", "/emby/Startup/RemoteAccess", {"EnableRemoteAccess": True, "EnableAutomaticPortMapping": False}),
        ("POST", "/emby/Startup/Complete", None),
    ]
    for method, path, body in steps:
        status, resp = call(base, method, path, body if body is not None else {})
        print(f"{method} {path} -> {status}")
        if status not in (200, 204):
            raise SystemExit(f"向导步骤失败 {path}: {status} {resp}")
    status, auth = call(base, "POST", "/emby/Users/AuthenticateByName", {"Username": admin, "Pw": password})
    if status != 200 or not isinstance(auth, dict) or not auth.get("AccessToken"):
        raise SystemExit(f"管理员登录失败: {status}")
    token = auth["AccessToken"]
    print(f"管理员登录成功 IsAdministrator={auth.get('User', {}).get('Policy', {}).get('IsAdministrator')}")
    status, _ = call(base, "POST", "/emby/Auth/Keys?App=pay-e2e", {}, token=token)
    print(f"POST /emby/Auth/Keys -> {status}")
    status, keys = call(base, "GET", "/emby/Auth/Keys", token=token)
    items = keys.get("Items", []) if isinstance(keys, dict) else []
    key = next((k.get("AccessToken") for k in items if k.get("AppName") == "pay-e2e"), None)
    if not key:
        raise SystemExit(f"没有拿到 API key: {status}")
    status, users = call(base, "GET", "/emby/Users", token=key)
    print(f"用 API key 列用户 -> {status}，用户数 {len(users) if isinstance(users, list) else '?'}")
    if status != 200:
        raise SystemExit("API key 不可用")
    print(f"EMBY_API_KEY={key}")


if __name__ == "__main__":
    main()
