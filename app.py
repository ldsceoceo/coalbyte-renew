#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""CoalByte 免费服务器自动续期（5 天一续）—— GET 预检 + 浏览器过 Turnstile 续期。

基座：eooce/Auto-Renew-HidenCloud（代理/TG/time.txt/三态 exit 码）

录制结论（AS 录制 2026-11-29 + 2026-11-26 bundle 46d8e6b4）：
  GET  /api/pelican/server?id=<serverId>&email=<email>
       -> server.renewal{expiresAt,remainingSeconds,canRenew,exempt}
       站点升级后该 GET 已无续期副作用，返回真实到期时间，可安全用于窗口预检。
  POST /api/pelican/renew  {"serverId","email","serverType","turnstileToken"}
       -> {success,expiresAt,renewalDays,message}
       站点升级后 turnstileToken 必填，纯 HTTP 裸调用一律 403（"Automated renewals
       via scripts are prohibited."），因此续期动作改由 headful 浏览器渲染 Turnstile
       widget、拿到 token 后在页面内同源 fetch 完成。
 两个接口均无 Authorization / Cookie 依赖（auth_classification: none）。

流程：
  1) curl_cffi GET 预检：未到窗口 -> 静默跳过（不启动浏览器、不发 TG、退出 0）。
  2) 到窗口时才启动一次 headful 浏览器，逐台渲染 Turnstile -> in-page POST 续期。
  3) 成功写回 renew_state.json（workflow 自动提交），推 TG；失败退出 1。
"""

import html
import json
import os
import random
import sys
import time
from datetime import datetime, timezone

from curl_cffi import requests as cffi_requests
try:
    from patchright.sync_api import sync_playwright
    USING_PATCHRIGHT = True
except ImportError:
    from playwright.sync_api import sync_playwright
    USING_PATCHRIGHT = False

BASE_URL = os.environ.get("COAL_BASE_URL") or "https://coalbyte.com"
EMAIL = (os.environ.get("EMAIL") or "").strip()
SERVER_IDS = [
    s.strip()
    for s in (os.environ.get("SERVER_IDS") or os.environ.get("SERVER_ID") or "").split(",")
    if s.strip()
]
RENEW_INTERVAL_HOURS = float(os.environ.get("RENEW_INTERVAL_HOURS") or "84")
STATE_FILE = os.environ.get("STATE_FILE") or "renew_state.json"
DRY_RUN = (os.environ.get("DRY_RUN") or "").lower() in ("1", "true", "yes")

TG_BOT_TOKEN = os.environ.get("TG_BOT_TOKEN") or ""
TG_CHAT_ID = os.environ.get("TG_CHAT_ID") or ""

IS_PROXY = (os.environ.get("IS_PROXY") or "false").lower() == "true"
PROXY_SERVER = os.environ.get("PROXY_SERVER") or "http://127.0.0.1:1080"
USE_PROXY = IS_PROXY

PLATFORM = "CoalByte"
SITEKEY = "0x4AAAAAAGUbJl92hTccKCV2"
TURNSTILE_API = "https://challenges.cloudflare.com/turnstile/v0/api.js?render=explicit"
CF_IFRAME_SELECTOR = 'iframe[src*="challenges.cloudflare.com"]'

if sys.platform == "win32":
    DEFAULT_UA = (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    )
else:
    DEFAULT_UA = (
        "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36"
    )

STEALTH_JS = """
// 注意：使用真实 Chrome（channel="chrome"）时不要覆盖 window.chrome，
// 否则会丢失 app/csi/loadTimes 等真实特征，反而更容易被 Cloudflare 识别。
try {
    Object.defineProperty(navigator, 'webdriver', { get: () => undefined });
} catch (e) {}
"""


def log(message):
    print(f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] {message}", flush=True)


def build_proxies():
    if USE_PROXY:
        return {"http": PROXY_SERVER, "https": PROXY_SERVER}
    return None


def open_browser(p):
    """启动浏览器，返回 (browser, page)。优先 patchright（反检测内核），未安装则退回原生 playwright。"""
    proxy_arg = {"server": PROXY_SERVER} if USE_PROXY else None
    launch_args = ["--disable-infobars", "--disable-quic"]
    if USING_PATCHRIGHT:
        browser = p.chromium.launch(
            channel="chrome",
            headless=False,
            args=launch_args,
            proxy=proxy_arg,
        )
        ctx = browser.new_context(viewport=None, proxy=proxy_arg, bypass_csp=True)
        page = ctx.new_page()
        return browser, page
    log("⚠️ 未安装 patchright（建议 pip install patchright），退回原生 playwright，过 Cloudflare 能力较弱")
    browser = p.chromium.launch(
        channel="chrome",
        headless=False,
        args=launch_args + ["--no-sandbox", "--disable-blink-features=AutomationControlled"],
    )
    ctx = browser.new_context(
        viewport={"width": 1920, "height": 1080},
        user_agent=DEFAULT_UA,
        proxy=proxy_arg,
        bypass_csp=True,
    )
    page = ctx.new_page()
    page.add_init_script(STEALTH_JS)
    return browser, page


def now_cn():
    return time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(time.time() + 8 * 3600))


def mask_email(email):
    if not email:
        return "-"
    if "@" not in email:
        return email[:2] + "****"
    name, domain = email.split("@", 1)
    if len(name) > 4:
        return f"{name[:2]}****{name[-2:]}@{domain}"
    return f"{name}@{domain}"


def get_current_ip():
    try:
        resp = cffi_requests.get(
            "https://api.ip.sb/ip", timeout=15,
            impersonate="chrome", proxies=None,
        )
        if resp.status_code == 200 and resp.text.strip():
            return resp.text.strip()
    except Exception as exc:
        log(f"获取出口 IP 失败: {exc}")
    return "获取失败"


def send_tg(status, old_due, new_due, current_ip=None):
    if not TG_BOT_TOKEN or not TG_CHAT_ID:
        log("⚠️ Telegram 未配置，跳过通知")
        return False
    if current_ip is None:
        current_ip = get_current_ip()
    text = (
        f"🎉 {PLATFORM} 续期通知\n\n"
        f"{status}\n"
        f"👤 账号: {mask_email(EMAIL)}\n"
        f"📅 续期前到期：{old_due}\n"
        f"📅 续期后到期：{new_due}\n"
        f"🌐 续期使用IP: {current_ip}\n"
        f"🕒 续期时间：{now_cn()}"
    )
    text = html.escape(text)
    try:
        resp = cffi_requests.post(
            f"https://api.telegram.org/bot{TG_BOT_TOKEN}/sendMessage",
            json={"chat_id": TG_CHAT_ID, "text": text, "parse_mode": "HTML"},
            timeout=15, impersonate="chrome", proxies=None,
        )
        if resp.status_code == 200:
            log("✅ TG 通知发送成功")
            return True
        log(f"❌ TG 通知发送失败: {resp.text[:200]}")
    except Exception as exc:
        log(f"❌ TG 通知发送异常: {exc}")
    return False


def fmt_time(value):
    return str(value).replace("T", " ").replace("Z", " UTC") if value else "-"


def load_state():
    try:
        with open(STATE_FILE, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        if isinstance(data, dict) and isinstance(data.get("servers"), dict):
            return data
    except FileNotFoundError:
        pass
    except Exception as exc:
        log(f"状态文件读取失败（按未续期处理）: {exc}")
    return {"servers": {}}


def save_state(state):
    state["updated_at"] = datetime.now(timezone.utc).isoformat()
    with open(STATE_FILE, "w", encoding="utf-8") as fh:
        json.dump(state, fh, ensure_ascii=False, indent=2)
        fh.write("\n")


def hours_left(iso_text):
    try:
        dt = datetime.fromisoformat(iso_text.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return (dt - datetime.now(timezone.utc)).total_seconds() / 3600
    except Exception:
        return None


def hours_since(iso_text):
    try:
        dt = datetime.fromisoformat(iso_text.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return (datetime.now(timezone.utc) - dt).total_seconds() / 3600
    except Exception:
        return None


def fetch_server(sid, timeout=25):
    """GET 状态查询（已无续期副作用）。代理失败时自动回退直连。返回 (expires, remaining, 通道)。"""
    url = f"{BASE_URL}/api/pelican/server"
    headers = {"Accept": "application/json", "Referer": f"{BASE_URL}/en/dashboard"}
    attempts = [("直连", None)]
    if IS_PROXY:
        attempts.append(("代理", build_proxies()))
    for label, proxies in attempts:
        try:
            resp = cffi_requests.get(
                url, params={"id": sid, "email": EMAIL},
                headers=headers, timeout=timeout,
                impersonate="chrome", proxies=proxies,
            )
            if resp.status_code >= 400:
                raise RuntimeError(f"HTTP {resp.status_code}: {resp.text[:120]}")
            data = resp.json()
            renewal = (data.get("server") or {}).get("renewal") or {}
            return renewal.get("expiresAt"), renewal.get("remainingSeconds"), label
        except Exception as exc:
            log(f"[{sid}] 预检失败（{label}）: {str(exc)[:140]}")
    return None, None, None


def goto_with_retry(page, url, retries=3, timeout=30000):
    """打开页面，失败重试。"""
    last = None
    for i in range(1, retries + 1):
        try:
            page.goto(url, wait_until="domcontentloaded", timeout=timeout)
            return True
        except Exception as exc:
            last = exc
            log(f"页面打开失败（第 {i}/{retries} 次）: {str(exc)[:120]}")
            if i < retries:
                page.wait_for_timeout(3000)
    raise RuntimeError(f"页面打开失败: {last}")


def open_browser_and_goto(p, url):
    """启动浏览器并打开页面；代理通道打不开时自动回退直连重开。"""
    global USE_PROXY
    browser, page = open_browser(p)
    attach_net_log(page)
    try:
        goto_with_retry(page, url, retries=2)
        return browser, page
    except Exception as exc:
        if not USE_PROXY:
            raise
        log(f"代理通道打开页面失败，回退直连: {str(exc)[:140]}")
        try:
            browser.close()
        except Exception:
            pass
        USE_PROXY = False
        browser, page = open_browser(p)
        attach_net_log(page)
        goto_with_retry(page, url, retries=3)
        return browser, page


def _inject_api_js_inline(page):
    """用浏览器上下文直接下载 api.js 并内联注入，绕过脚本标签加载/CSP 限制。"""
    try:
        resp = page.context.request.get(
            "https://challenges.cloudflare.com/turnstile/v0/api.js?render=explicit",
            timeout=25000,
        )
        if not resp.ok:
            log(f"内联注入 api.js 下载失败: HTTP {resp.status}")
            return False
        js = resp.text()
        log(f"内联注入 api.js 成功，{len(js)} 字符")
        page.add_script_tag(content=js)
        page.wait_for_timeout(1500)
        return bool(page.evaluate("() => !!(window.turnstile && typeof window.turnstile.render === 'function')"))
    except Exception as exc:
        log(f"内联注入 api.js 异常: {str(exc)[:140]}")
        return False


def attach_net_log(page):
    """记录 Turnstile 相关请求失败，便于定位网络阻塞。"""
    def _on_fail(req):
        url = req.url or ""
        if "challenges.cloudflare.com" in url or "turnstile" in url:
            log(f"网络失败 {req.failure} {url[:100]}")
    try:
        page.on("requestfailed", _on_fail)
    except Exception:
        pass


def inject_turnstile(page, retries=3):
    """注入 Turnstile api.js，带超时与重试；返回是否成功加载 window.turnstile。"""
    for attempt in range(1, retries + 1):
        try:
            ok = page.evaluate(
                """() => new Promise((resolve) => {
                    const ready = () => !!(window.turnstile && typeof window.turnstile.render === 'function');
                    if (ready()) return resolve(true);
                    const timer = setInterval(() => {
                        if (ready()) { clearInterval(timer); resolve(true); }
                    }, 200);
                    const stop = (v) => { clearInterval(timer); resolve(v); };
                    const s = document.createElement('script');
                    s.src = 'https://challenges.cloudflare.com/turnstile/v0/api.js?render=explicit';
                    s.onerror = () => stop(false);
                    document.head.appendChild(s);
                    setTimeout(() => stop(ready()), 25000);
                })"""
            )
        except Exception as exc:
            log(f"Turnstile 脚本注入异常（第 {attempt} 次）: {exc}")
            ok = False
        if ok:
            return True
        log(f"Turnstile 脚本加载失败（第 {attempt}/{retries} 次），3s 后重试")
        if attempt >= 2 and _inject_api_js_inline(page):
            return True
        page.wait_for_timeout(3000)
    return False


def _get_turnstile_token(page):
    """读取 Turnstile 验证通过后生成的响应 token，未通过时返回 None（照抄基座）。"""
    try:
        return page.evaluate(
            """
            () => {
                try {
                    if (window.turnstile && typeof window.turnstile.getResponse === 'function') {
                        let t = null;
                        try { t = window.turnstile.getResponse(); } catch (e) {}
                        if (t && t.length > 30) return t;
                        for (let i = 0; i < 5; i++) {
                            try { t = window.turnstile.getResponse(String(i)); } catch (e) { t = null; }
                            if (t && t.length > 30) return t;
                        }
                    }
                } catch (e) {}
                const inputs = document.querySelectorAll(
                    'input[name="cf-turnstile-response"], input[id$="_response"]'
                );
                for (const el of inputs) {
                    if (el.value && el.value.length > 30) return el.value;
                }
                return null;
            }
            """
        )
    except Exception:
        return None


def _find_visible_cf_frames(page):
    result = []
    try:
        for handle in page.query_selector_all(CF_IFRAME_SELECTOR):
            try:
                box = handle.bounding_box()
                if box and box["width"] > 10 and box["height"] > 10:
                    result.append(handle)
            except Exception:
                continue
    except Exception:
        pass
    return result


def _cf_checkbox_visible(page):
    for frame in page.frames:
        if "challenges.cloudflare.com" not in (frame.url or ""):
            continue
        try:
            if frame.locator('input[type="checkbox"]:visible').count() > 0:
                return True
        except Exception:
            continue
    return False


def _click_cf_checkbox(page, frame_el=None):
    for frame in page.frames:
        if "challenges.cloudflare.com" not in (frame.url or ""):
            continue
        try:
            frame.locator('input[type="checkbox"]').first.click(timeout=2500)
            return True
        except Exception:
            continue
    if frame_el is None:
        return False
    try:
        box = frame_el.bounding_box()
        if not box:
            return False
        x = box["x"] + random.uniform(18, 34)
        y = box["y"] + box["height"] / 2 + random.uniform(-4, 4)
        page.mouse.move(x - random.uniform(30, 60), y + random.uniform(-8, 8))
        time.sleep(random.uniform(0.15, 0.4))
        page.mouse.move(x, y)
        time.sleep(random.uniform(0.05, 0.2))
        page.mouse.down()
        time.sleep(random.uniform(0.04, 0.1))
        page.mouse.up()
        return True
    except Exception:
        return False


def get_turnstile_token(page, timeout=90):
    """渲染 Turnstile widget，按基座过盾逻辑等待/点击复选框直到拿到 token。"""
    rendered = False
    for i in range(3):
        try:
            rendered = page.evaluate(
                """(sitekey) => {
                    if (!window.turnstile || typeof window.turnstile.render !== 'function') return false;
                    window.__tsToken = null;
                    const old = document.getElementById('renew-ts-widget');
                    if (old) old.remove();
                    const el = document.createElement('div');
                    el.id = 'renew-ts-widget';
                    el.style.cssText = 'position:fixed;left:20px;top:100px;z-index:99999;width:320px;height:80px;background:#fff';
                    document.body.appendChild(el);
                    window.turnstile.render(el, {
                        sitekey: sitekey, theme: 'dark', appearance: 'always',
                        callback: (t) => { window.__tsToken = t; }
                    });
                    return true;
                }""",
                SITEKEY,
            )
        except Exception as exc:
            log(f"渲染 Turnstile widget 失败（第 {i + 1} 次）: {str(exc)[:120]}")
            rendered = False
        if rendered:
            break
        if not inject_turnstile(page):
            log("Turnstile 脚本未就绪，无法渲染 widget")
            return None
        page.wait_for_timeout(1000)
    if not rendered:
        log("Turnstile widget 渲染失败")
        return None
    start = time.time()
    last_click = 0
    clicks = 0
    while time.time() - start < timeout:
        token = window_token(page)
        if token:
            return token
        frames = _find_visible_cf_frames(page)
        if frames:
            if clicks > 0 and time.time() - last_click > 4 and not _cf_checkbox_visible(page):
                time.sleep(2)
                if not _cf_checkbox_visible(page):
                    token = window_token(page)
                    if token:
                        return token
            if time.time() - last_click > 6 and _cf_checkbox_visible(page):
                if _click_cf_checkbox(page, frames[-1]):
                    clicks += 1
                    last_click = time.time()
                    time.sleep(random.uniform(3, 5))
                    continue
            if clicks == 0 and time.time() - start > 20 and time.time() - last_click > 6:
                if _click_cf_checkbox(page, frames[-1]):
                    clicks += 1
                    last_click = time.time()
                    time.sleep(random.uniform(3, 5))
                    continue
        time.sleep(1)
    return window_token(page)


def window_token(page):
    token = _get_turnstile_token(page)
    if token and len(token) > 30:
        return token
    try:
        t = page.evaluate("() => window.__tsToken")
        if t and len(t) > 30:
            return t
    except Exception:
        pass
    return None


def renew_in_page(page, sid, token, old_due):
    """同源 in-page POST，token 与请求同一 IP/会话。"""
    res = page.evaluate(
        """async ({sid, email, token}) => {
            const r = await fetch('/api/pelican/renew', {
                method: 'POST',
                headers: {'Content-Type': 'application/json'},
                body: JSON.stringify({
                    serverId: sid, email: email, serverType: 'generic', turnstileToken: token
                })
            });
            let d = null;
            try { d = await r.json(); } catch (e) {}
            return {status: r.status, data: d};
        }""",
        {"sid": sid, "email": EMAIL, "token": token},
    )
    status = res.get("status")
    data = res.get("data") or {}
    if status and status >= 400 or not data.get("success"):
        msg = data.get("error_en") or data.get("error") or data.get("message") or f"HTTP {status}"
        raise RuntimeError(msg)
    return data.get("expiresAt"), data.get("renewalDays")


def main():
    if not EMAIL or not SERVER_IDS:
        log("缺少 EMAIL 或 SERVER_IDS，无法继续")
        send_tg("❌ 续期失败：缺少 EMAIL 或 SERVER_IDS", "-", "-")
        return 1

    log(f"账号 {mask_email(EMAIL)} / 服务器 {','.join(SERVER_IDS)} / 间隔 {RENEW_INTERVAL_HOURS}h")
    state = load_state()
    servers = state["servers"]

    if IS_PROXY:
        log(f"浏览器使用代理 {PROXY_SERVER}（HTTP 预检走直连）")

    due = []
    for sid in SERVER_IDS:
        old_due, remaining, channel = fetch_server(sid)
        left_h = hours_left(old_due) if old_due else None
        if left_h is not None:
            log(f"[{sid}] 到期 {fmt_time(old_due)}，剩余 {left_h:.1f}h")
        else:
            log(f"[{sid}] 未取到到期时间（remaining={remaining}），按状态文件门控")

        record = servers.get(sid) or {}
        last = record.get("last_renew_at")
        since = hours_since(last) if last else None
        if since is not None and since < RENEW_INTERVAL_HOURS and (left_h is None or left_h > 24):
            log(f"[{sid}] 距上次续期 {since:.1f}h < {RENEW_INTERVAL_HOURS}h，本轮跳过")
            continue
        if left_h is not None and left_h <= 24:
            log(f"[{sid}] 距到期仅 {left_h:.1f}h，强制进入续期")
        else:
            log(f"[{sid}] 上次续期 {last or '无记录'}，进入续期")
        due.append((sid, old_due))

    if not due:
        log("未到续期窗口，静默退出（不启动浏览器、不发 TG）")
        return 0

    if DRY_RUN:
        log(f"DRY_RUN：将对 {[s for s, _ in due]} 发起续期（不启动浏览器、不发 TG）")
        return 0

    results = []
    with sync_playwright() as p:
        log(f"🚀 启动反检测内核浏览器（{'patchright' if USING_PATCHRIGHT else 'playwright'}）...")
        if USE_PROXY:
            log(f"浏览器使用代理 {PROXY_SERVER}")
        else:
            log("浏览器使用直连")
        browser, page = open_browser_and_goto(p, f"{BASE_URL}/en/login")
        if USE_PROXY:
            log(f"页面已加载（代理通道 {PROXY_SERVER}）")
        else:
            log("页面已加载（直连通道）")
        if not inject_turnstile(page):
            log("Turnstile 脚本加载失败，无法渲染验证组件")
            browser.close()
            send_tg("❌ 续期失败：Turnstile 脚本加载失败", "-", "-")
            return 1

        for sid, old_due in due:
            token = get_turnstile_token(page)
            if not token:
                log(f"[{sid}] 未能在超时内取得 Turnstile token")
                results.append(("fail", sid, old_due, "Turnstile token 获取失败"))
                continue
            log(f"[{sid}] Turnstile token 已取得（{len(token)} 字符）")
            try:
                new_due, days = renew_in_page(page, sid, token, old_due)
                servers[sid] = {
                    "last_renew_at": datetime.now(timezone.utc).isoformat(),
                    "expires_at": new_due,
                    "renewal_days": days,
                }
                results.append(("ok", sid, old_due, new_due))
                log(f"[{sid}] 续期成功，{days} 天，到期 {fmt_time(new_due)}")
            except Exception as exc:
                results.append(("fail", sid, old_due, str(exc)))
                log(f"[{sid}] 续期失败: {exc}")
        browser.close()

    if any(r[0] == "ok" for r in results):
        try:
            save_state(state)
        except Exception as exc:
            log(f"状态文件写入失败（下轮可能重复续期）: {exc}")

    ok = [r for r in results if r[0] == "ok"]
    fail = [r for r in results if r[0] == "fail"]
    if not fail:
        status = "✅ 续期成功"
    elif ok:
        status = f"❌ 部分续期失败（成功 {len(ok)} / 失败 {len(fail)}）"
    else:
        status = "❌ 续期失败"

    first = ok[0] if ok else (fail[0] if fail else None)
    old_due = first[2] if first else "-"
    new_due = first[3] if first else "-"
    send_tg(status, fmt_time(old_due), fmt_time(new_due))

    return 1 if fail else 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as exc:
        log(f"执行异常: {exc}")
        send_tg(f"❌ 续期失败：{exc}", "-", "-")
        sys.exit(1)
