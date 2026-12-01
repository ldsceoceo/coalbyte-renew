#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
CoalByte 服务器续期脚本 (Python)

流程:
  1. 读取登录态 (Supabase access/refresh token)
  2. refresh_token 换新 access_token (Supabase 会轮换 refresh, 需回写)
  3. GET /api/pelican/server 预检剩余时间
  4. 过 Cloudflare Turnstile 拿 token (浏览器模式 / 打码平台模式 / 手动传入)
  5. POST /api/pelican/renew
  6. 输出报告, 可选 TG 通知

用法:
  # 浏览器过盾 (推荐, 需 playwright install chromium)
  python renew.py --state session.json

  # 打码平台过盾
  CAPSOLVER_KEY=xxx python renew.py --state session.json --solver capsolver

  # 手动/外部已拿到 token
  python renew.py --state session.json --turnstile-token 0.xxx

  # 只看预检不续期
  python renew.py --state session.json --dry-run

环境变量:
  COAL_STATE          登录态文件 (同 --state)
  COAL_SERVER_ID      服务器 id, 默认 d87e701c
  COAL_EMAIL          账号邮箱, 默认取登录态里的
  MIN_REMAIN_HOURS    剩余低于该小时数才续期, 默认 24; 0 表示总是续
  HEADLESS            true/false, 浏览器模式是否无头, 默认 false(无头过不了盾)
  BROWSER_CHANNEL     浏览器渠道, 默认 chrome(回退内置 chromium)
  CAPSOLVER_KEY       CapSolver 打码 Key
  TG_BOT_TOKEN/TG_CHAT_ID  可选 TG 通知
  IS_PROXY/PROXY_SERVER    可选代理, 如 http://127.0.0.1:1080
"""

import argparse
import json
import os
import re
import sys
import time
import urllib.parse

import requests

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

SITE = "https://coalbyte.com"
API_RENEW = SITE + "/api/pelican/renew"
API_SERVER = SITE + "/api/pelican/server"
UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
DEFAULT_SERVER_ID = os.getenv("COAL_SERVER_ID", "d87e701c")
MIN_REMAIN_HOURS = float(os.getenv("MIN_REMAIN_HOURS", "24"))
HEADLESS = os.getenv("HEADLESS", "false").lower() not in ("0", "false", "no")
BROWSER_CHANNEL = os.getenv("BROWSER_CHANNEL", "chrome")
CLICK_ROUNDS = int(os.getenv("CLICK_ROUNDS", "5"))

STEALTH_JS = """
Object.defineProperty(navigator,'webdriver',{get:()=>undefined});
window.chrome = window.chrome || {runtime:{}};
Object.defineProperty(navigator,'languages',{get:()=>['en-US','en']});
Object.defineProperty(navigator,'plugins',{get:()=>[1,2,3,4,5]});
"""

RENDER_JS = """(sitekey) => new Promise((resolve) => {
    window.__coalTok = null;
    const mount = document.createElement('div');
    mount.id = '__coal_ts';
    document.body.appendChild(mount);
    const boot = () => {
        window.turnstile.render('#__coal_ts', {
            sitekey: sitekey,
            theme: 'light',
            appearance: 'always',
            callback: (t) => { window.__coalTok = t; },
        });
    };
    if (window.turnstile) { boot(); return resolve(true); }
    const s = document.createElement('script');
    s.src = 'https://challenges.cloudflare.com/turnstile/v0/api.js?render=explicit';
    s.async = true; s.defer = true;
    s.onload = () => { boot(); resolve(true); };
    s.onerror = () => resolve(false);
    document.head.appendChild(s);
})"""


def log(msg):
    print(f"[{time.strftime('%H:%M:%S')}] {msg}", flush=True)


def fail(msg, code=1):
    log("ERROR: " + msg)
    sys.exit(code)


# ---------------------------------------------------------------- 网络基础
def build_session():
    s = requests.Session()
    s.headers.update(
        {
            "User-Agent": UA,
            "Accept": "application/json, text/plain, */*",
            "Accept-Language": "en-US,en;q=0.9",
            "Origin": SITE,
            "Referer": SITE + "/en/dashboard/server?id=" + DEFAULT_SERVER_ID,
        }
    )
    proxy = os.getenv("PROXY_SERVER")
    if os.getenv("IS_PROXY") == "true" and proxy:
        s.proxies = {"http": proxy, "https": proxy}
        log(f"使用代理 {proxy}")
    return s


# 站点公开常量(均可从页面 bundle 中看到, 可用环境变量覆盖)
SUPABASE_URL = os.getenv("SUPABASE_URL", "https://qkizsksiasriyrifkimk.supabase.co")
SUPABASE_ANON_KEY = os.getenv("SUPABASE_ANON_KEY", "")
TURNSTILE_SITEKEY = os.getenv("TURNSTILE_SITEKEY", "0x4AAAAAAGUbJl92hTccKCV2")
_META_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".coal_meta.json")


def load_meta():
    """读取 --init 生成的本地点站参数缓存(env 优先级最高)"""
    global SUPABASE_URL, SUPABASE_ANON_KEY, TURNSTILE_SITEKEY
    if not os.path.exists(_META_FILE):
        return False
    try:
        m = json.load(open(_META_FILE, encoding="utf-8"))
    except Exception:
        return False
    SUPABASE_URL = os.getenv("SUPABASE_URL") or m.get("supabase_url") or SUPABASE_URL
    SUPABASE_ANON_KEY = os.getenv("SUPABASE_ANON_KEY") or m.get("supabase_anon_key") or SUPABASE_ANON_KEY
    TURNSTILE_SITEKEY = os.getenv("TURNSTILE_SITEKEY") or m.get("turnstile_sitekey") or TURNSTILE_SITEKEY
    return bool(SUPABASE_ANON_KEY)


def init_meta():
    """一次性抓取站点公开参数(supabase url/anon key + turnstile sitekey)并缓存"""
    from concurrent.futures import ThreadPoolExecutor

    sess = build_session()
    log("抓取站点参数(仅首次需要)...")
    html = sess.get(SITE + "/en/dashboard", timeout=25).text
    try:
        html += sess.get(
            SITE + "/en/dashboard/server?id=" + DEFAULT_SERVER_ID, timeout=25
        ).text
    except Exception:
        pass
    chunks = list(dict.fromkeys(re.findall(r"/_next/static/chunks/[^\"']+?\.js", html)))[:40]

    def get(c):
        try:
            return sess.get(SITE + c, timeout=20).text
        except Exception:
            return ""

    with ThreadPoolExecutor(max_workers=10) as ex:
        texts = list(ex.map(get, chunks))

    meta = {}
    for t in texts:
        if not meta.get("turnstile_sitekey") and "turnstile" in t:
            m = re.search(r"0x4[A-Za-z0-9_-]{15,30}", t)
            if m:
                meta["turnstile_sitekey"] = m.group(0)
        if meta.get("supabase_url") or ".supabase.co" not in t:
            continue
        host = re.search(r"https://([a-z0-9]+)\.supabase\.co", t)
        if not host:
            continue
        for key in re.findall(r"eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{20,}\.[A-Za-z0-9_-]{10,}", t):
            if '"ref":"%s"' % host.group(1) in b64url_decode(key.split(".")[1]):
                meta["supabase_url"], meta["supabase_anon_key"] = host.group(0), key
                break
    if meta:
        json.dump(meta, open(_META_FILE, "w", encoding="utf-8"), indent=1)
        log(f"已写入 {_META_FILE}: {json.dumps({k: (v[:14] + '...' if k.endswith('key') else v) for k, v in meta.items()}, ensure_ascii=False)}")
    else:
        log("未抓到站点参数, 可用环境变量 SUPABASE_URL/SUPABASE_ANON_KEY/TURNSTILE_SITEKEY 指定")
    return meta


def b64url_decode(seg):
    import base64

    try:
        seg += "=" * (-len(seg) % 4)
        return base64.urlsafe_b64decode(seg).decode("utf-8", "ignore")
    except Exception:
        return ""


# ---------------------------------------------------------------- 登录态
def load_auth(path):
    """支持 storageState json 与精简 session.json 两种格式"""
    if not path or not os.path.exists(path):
        fail(f"登录态文件不存在: {path}")
    d = json.load(open(path, encoding="utf-8"))

    if "refresh_token" in d and "access_token" in d:
        return {"kind": "session", "session": d, "cookies": None, "raw": d}

    cookies = {c["name"]: c["value"] for c in d.get("cookies", []) if c.get("name")}
    token = None
    for o in d.get("origins", []):
        for item in o.get("localStorage", []):
            if item.get("name", "").startswith("sb-") and item["name"].endswith("-auth-token"):
                try:
                    token = json.loads(item["value"])
                except Exception:
                    pass
    if not token:
        fail("登录态里找不到 Supabase token (sb-*-auth-token)")
    return {"kind": "storage", "session": token, "cookies": cookies, "raw": d}


def save_auth(auth, new_session):
    path = auth.get("_path")
    if not path:
        return
    if auth["kind"] == "session":
        payload = dict(auth["raw"])
        payload.update(
            {
                "access_token": new_session.get("access_token"),
                "refresh_token": new_session.get("refresh_token"),
                "expires_at": new_session.get("expires_at"),
                "user": new_session.get("user") or payload.get("user"),
            }
        )
    else:
        payload = auth["raw"]
        for o in payload.get("origins", []):
            for item in o.get("localStorage", []):
                if item.get("name", "").startswith("sb-") and item["name"].endswith("-auth-token"):
                    item["value"] = json.dumps(new_session)
    try:
        json.dump(payload, open(path, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
        log(f"登录态已回写: {path}")
    except Exception as e:
        log(f"回写登录态失败(不影响本次结果): {e}")


def refresh_token(sess, rt):
    r = sess.post(
        f"{SUPABASE_URL}/auth/v1/token?grant_type=refresh_token",
        headers={"apikey": SUPABASE_ANON_KEY, "Content-Type": "application/json"},
        json={"refresh_token": rt},
        timeout=45,
    )
    if r.status_code != 200:
        log(f"刷新 token 失败 {r.status_code}: {r.text[:160]}(将沿用旧 access_token)")
        return None
    j = r.json()
    log(f"token 已刷新, 新 refresh 轮换: {j.get('refresh_token') != rt}")
    return j


# ---------------------------------------------------------------- 预检
def get_server_info(sess, server_id, email, at):
    url = f"{API_SERVER}?id={urllib.parse.quote(server_id)}&email={urllib.parse.quote(email)}"
    h = {"Authorization": "Bearer " + at} if at else {}
    r = sess.get(url, headers=h, timeout=45)
    if r.status_code != 200:
        log(f"预检失败 {r.status_code}: {r.text[:200]}")
        return None
    try:
        j = r.json()
    except Exception:
        return None
    return j.get("server") or j


# ---------------------------------------------------------------- 过盾
def turnstile_capsolver(page_url, sitekey):
    key = os.getenv("CAPSOLVER_KEY")
    if not key:
        fail("缺少 CAPSOLVER_KEY")
    log("CapSolver 创建任务...")
    r = requests.post(
        "https://api.capsolver.com/createTask",
        json={
            "clientKey": key,
            "task": {
                "type": "AntiTurnstileTaskProxyLess",
                "websiteURL": page_url,
                "websiteKey": sitekey,
            },
        },
        timeout=45,
    ).json()
    if r.get("errorId"):
        fail(f"CapSolver 创建失败: {r}")
    tid = r["taskId"]
    for _ in range(40):
        time.sleep(3)
        res = requests.post(
            "https://api.capsolver.com/getTaskResult",
            json={"clientKey": key, "taskId": tid},
            timeout=45,
        ).json()
        if res.get("status") == "ready":
            tok = res["solution"]["token"]
            log(f"CapSolver 已出 token: {tok[:20]}...")
            return tok
        if res.get("errorId"):
            fail(f"CapSolver 求解失败: {res}")
    fail("CapSolver 超时")


def turnstile_browser(page_url, sitekey, auth, cookies=None):
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        fail("未安装 playwright: pip install playwright && playwright install chromium")

    at = auth["session"].get("access_token") or ""
    sb_item = None
    for o in (auth["raw"].get("origins") or []):
        for item in o.get("localStorage", []):
            if item.get("name", "").startswith("sb-") and item["name"].endswith("-auth-token"):
                sb_item = (item["name"], item["value"])

    log(f"启动浏览器过盾 (headless={HEADLESS}, channel={BROWSER_CHANNEL or 'bundled'})...")
    token = None
    with sync_playwright() as p:
        kwargs = {"headless": HEADLESS}
        if BROWSER_CHANNEL:
            kwargs["channel"] = BROWSER_CHANNEL
        try:
            b = p.chromium.launch(**kwargs)
        except Exception:
            if not BROWSER_CHANNEL:
                raise
            log(f"启动 {BROWSER_CHANNEL} 失败, 回退内置 Chromium")
            b = p.chromium.launch(headless=HEADLESS)
        ctx = b.new_context(user_agent=UA, locale="en-US", viewport={"width": 1366, "height": 900})
        ctx.add_init_script(STEALTH_JS)
        if cookies:
            ctx.add_cookies(
                [
                    {"name": k, "value": v, "domain": ".coalbyte.com", "path": "/"}
                    for k, v in cookies.items()
                    if not k.startswith("sb-")
                ]
            )
        if sb_item:
            ctx.add_init_script(
                "try{localStorage.setItem(%s,%s)}catch(e){}"
                % (json.dumps(sb_item[0]), json.dumps(sb_item[1]))
            )
        page = ctx.new_page()
        page.goto(page_url, wait_until="domcontentloaded", timeout=60000)
        page.wait_for_timeout(2500)

        page.evaluate(RENDER_JS, sitekey)

        # 先给自动通过留时间, 拿不到就拟人点击勾选框
        try:
            page.wait_for_function("window.__coalTok && window.__coalTok.length > 20", timeout=15000)
        except Exception:
            pass

        for i in range(CLICK_ROUNDS):
            token = page.evaluate("window.__coalTok || null")
            if token:
                break
            try:
                el = page.locator("#__coal_ts")
                el.scroll_into_view_if_needed(timeout=5000)
                box = el.bounding_box() or {"x": 100, "y": 100}
                page.mouse.move(box["x"] + 8, box["y"] + 8, steps=10)
                page.mouse.move(box["x"] + 25, box["y"] + 28, steps=16)
                page.wait_for_timeout(350)
                page.mouse.down()
                page.wait_for_timeout(80)
                page.mouse.up()
            except Exception as e:
                log(f"点击勾选框失败: {e}")
            page.wait_for_timeout(6000)
            log(f"第 {i + 1} 轮勾选完成, 等待 token...")

        token = token or page.evaluate("window.__coalTok || null")
        b.close()

    if not token:
        fail("浏览器过盾失败, 可改用 --turnstile-token 或 --solver capsolver")
    log(f"浏览器已出 token: {token[:20]}...")
    return token


def get_turnstile_token(args, sess, sitekey, auth, cookies):
    if args.turnstile_token:
        log("使用外部传入的 turnstile token")
        return args.turnstile_token
    if not sitekey:
        fail("未拿到 sitekey, 请用 --sitekey 指定")
    page_url = f"{SITE}/en/dashboard/server?id={args.server_id}&tab=console"
    if args.solver == "capsolver":
        return turnstile_capsolver(page_url, sitekey)
    return turnstile_browser(page_url, sitekey, auth, cookies)


# ---------------------------------------------------------------- 续期
def renew(sess, server_id, email, token, at):
    h = {"Content-Type": "application/json"}
    if at:
        h["Authorization"] = "Bearer " + at
    body = {
        "serverId": server_id,
        "email": email,
        "serverType": "generic",
        "turnstileToken": token,
    }
    log("提交续期请求...")
    r = sess.post(API_RENEW, headers=h, json=body, timeout=60)
    log(f"续期响应 {r.status_code}")
    try:
        return r.status_code, r.json()
    except Exception:
        return r.status_code, {"raw": r.text[:500]}


def tg_notify(title, lines):
    token, chat = os.getenv("TG_BOT_TOKEN"), os.getenv("TG_CHAT_ID")
    if not token or not chat:
        return
    text = f"<b>{title}</b>\n" + "\n".join(lines)
    try:
        requests.post(
            f"https://api.telegram.org/bot{token}/sendMessage",
            json={"chat_id": chat, "text": text, "parse_mode": "HTML"},
            timeout=30,
        )
        log("TG 通知已发送")
    except Exception as e:
        log(f"TG 通知失败: {e}")


def mask(email):
    if not email or "@" not in email:
        return email or "-"
    n, d = email.split("@", 1)
    return (n[:2] + "***" + n[-2:] if len(n) > 4 else n[:1] + "***") + "@" + d


def main():
    ap = argparse.ArgumentParser(description="CoalByte 自动续期")
    ap.add_argument("--state", default=os.getenv("COAL_STATE", "session.json"), help="登录态文件")
    ap.add_argument("--server-id", default=DEFAULT_SERVER_ID)
    ap.add_argument("--email", default=os.getenv("COAL_EMAIL"))
    ap.add_argument("--solver", choices=["browser", "capsolver"], default="browser")
    ap.add_argument("--turnstile-token", default=os.getenv("TURNSTILE_TOKEN"))
    ap.add_argument("--sitekey", default=None)
    ap.add_argument("--min-remain-hours", type=float, default=MIN_REMAIN_HOURS)
    ap.add_argument("--dry-run", action="store_true", help="只预检不续期")
    ap.add_argument("--force", action="store_true", help="忽略 canRenew/剩余时间限制, 强制续期")
    ap.add_argument("--no-save", action="store_true", help="不回写登录态")
    ap.add_argument("--init", action="store_true", help="抓取并缓存站点公开参数(supabase/sitekey)后退出")
    args = ap.parse_args()

    if args.init:
        init_meta()
        return
    if not load_meta():
        log("本地无站点参数缓存, 自动抓取一次...")
        init_meta()
        if not load_meta() and not (SUPABASE_ANON_KEY and TURNSTILE_SITEKEY):
            fail("缺少 supabase anon key, 请用环境变量指定或用 --init 重试")

    args.sitekey = args.sitekey or TURNSTILE_SITEKEY
    sess = build_session()
    auth = load_auth(args.state)
    auth["_path"] = None if args.no_save else args.state

    rt = auth["session"].get("refresh_token")
    at = auth["session"].get("access_token")
    email = args.email or (auth["session"].get("user") or {}).get("email")
    if not email:
        fail("无法确定账号邮箱, 请用 --email 指定")
    log(f"账号 {mask(email)} | 服务器 {args.server_id}")

    if rt:
        fresh = refresh_token(sess, rt) or {}
        at = fresh.get("access_token") or at
        if fresh:
            auth["session"].update(fresh)
            auth["session"]["user"] = fresh.get("user") or auth["session"].get("user")
            email = (auth["session"].get("user") or {}).get("email") or email
    elif not at:
        fail("登录态里没有 token")

    info = get_server_info(sess, args.server_id, email, at)
    remain_h = None
    before = None
    can_renew = None
    if info:
        renewal = info.get("renewal") or {}
        before = renewal.get("expiresAt") or renewal.get("expires_at")
        can_renew = renewal.get("canRenew")
        sec = renewal.get("remainingSeconds")
        if sec is None and before:
            try:
                sec = int((parse_iso(before) - time.time()))
            except Exception:
                sec = None
        if sec is not None:
            remain_h = round(sec / 3600, 1)
        log(
            f"剩余 {remain_h}h | 到期 {before} | 状态 {info.get('status') or renewal.get('status')}"
            f" | canRenew={can_renew}"
        )

    if args.dry_run:
        log("dry-run 结束")
        if not args.no_save:
            save_auth(auth, auth["session"])
        return

    if not args.force:
        if can_renew is False:
            log("canRenew=false, 本次跳过")
            save_auth(auth, auth["session"])
            tg_notify(
                "🎰 CoalByte 续期报告",
                [f"⏭ 状态: 跳过(平台未开放续期)", f"📧 账号: {mask(email)}", f"⏱ 到期: {before}"],
            )
            return
        if can_renew is None and remain_h is not None and args.min_remain_hours > 0 and remain_h > args.min_remain_hours:
            log(f"剩余 {remain_h}h > 阈值 {args.min_remain_hours}h, 本次跳过")
            save_auth(auth, auth["session"])
            tg_notify(
                "🎰 CoalByte 续期报告",
                [f"⏭ 状态: 跳过(剩余 {remain_h}h)", f"📧 账号: {mask(email)}", f"⏱ 到期: {before}"],
            )
            return

    sitekey = args.sitekey
    tok = get_turnstile_token(args, sess, sitekey, auth, auth.get("cookies"))

    status, body = renew(sess, args.server_id, email, tok, at)
    ok = status == 200 and body.get("success")

    after = body.get("expiresAt") or before
    if ok:
        log(f"续期成功 -> {after} ({body.get('renewalText') or body.get('message')})")
    else:
        log(f"续期失败: {json.dumps(body, ensure_ascii=False)[:300]}")

    tg_notify(
        "🎰 CoalByte 续期报告",
        [
            f"{'✅' if ok else '❌'} 状态: {'续期成功' if ok else '续期失败'}",
            f"📧 账号: {mask(email)}",
            f"⏱ 续期前到期时间: {before}",
            f"⏱ 续期后到期时间: {after}",
            "" if ok else f"📄 {json.dumps(body, ensure_ascii=False)[:200]}",
        ],
    )
    if not args.no_save:
        save_auth(auth, auth["session"])
    sys.exit(0 if ok else 2)


def parse_iso(s):
    """兼容 2026-12-06T04:25:10.995Z 这类时间"""
    from datetime import datetime

    s = s.strip().replace("Z", "+00:00")
    m = re.match(r"^(.*\.\d{6})\d+(.*)$", s)
    if m:
        s = m.group(1) + m.group(2)
    return datetime.fromisoformat(s).timestamp()


if __name__ == "__main__":
    main()
