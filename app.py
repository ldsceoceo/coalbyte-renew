#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
CoalByte 免费服务器自动续期

基座：eooce/Auto-Renew-HidenCloud（同一套 patchright + Cloudflare/Turnstile 过盾逻辑）
差异：coalbyte 的续期是 POST /api/pelican/renew（必须携带 turnstileToken），
      所以「过盾拿 token」沿用基座，「提交续期」改为同源 in-page fetch。
"""

import json
import os
import random
import re
import subprocess
import sys
import time

import requests

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

try:
    from patchright.sync_api import sync_playwright
    USING_PATCHRIGHT = True
except ImportError:
    from playwright.sync_api import sync_playwright
    USING_PATCHRIGHT = False

# --- 环境变量 ---
EMAIL = (os.environ.get("EMAIL") or "").strip()
PASSWORD = (os.environ.get("PASSWORD") or "").strip()
SERVER_IDS = [
    s.strip()
    for s in (os.environ.get("SERVER_IDS") or os.environ.get("SERVER_ID") or "").split(",")
    if s.strip()
]
RENEW_INTERVAL_HOURS = float(os.environ.get("RENEW_INTERVAL_HOURS") or "84")
STATE_FILE = os.environ.get("STATE_FILE") or "renew_state.json"
DRY_RUN = (os.environ.get("DRY_RUN") or "").lower() in ("1", "true", "yes")

TG_CHAT_ID = os.environ.get("TG_CHAT_ID") or ""
TG_BOT_TOKEN = os.environ.get("TG_BOT_TOKEN") or ""

BASE_URL = (os.environ.get("COAL_BASE_URL") or "https://coalbyte.com").rstrip("/")
LOGIN_URL = f"{BASE_URL}/en/login"
STATUS_API = "/api/pelican/server"
RENEW_API = "/api/pelican/renew"
SITEKEY = os.environ.get("TURNSTILE_SITEKEY") or "0x4AAAAAAGUbJl92hTccKCV2"
PLATFORM = "CoalByte"

SUPABASE_REF = os.environ.get("COAL_SUPABASE_REF") or "qkizsksiasriyrifkimk"
COOKIE_VALUE = (os.environ.get("COOKIE_VALUE") or "").strip()
SUPABASE_URL = (
    os.environ.get("COAL_SUPABASE_URL") or f"https://{SUPABASE_REF}.supabase.co"
).rstrip("/")
AUTH_AT = None
AUTH_RT = None
AUTH_SESSION = None
SERVER_PAGE = f"{BASE_URL}/en/dashboard/server?id={{sid}}"
LOGGED_IN = False

# --- 代理配置（由工作流 shell 脚本写入 $GITHUB_ENV）---
IS_PROXY = os.environ.get("IS_PROXY", "false").lower() == "true"
PROXY_SERVER = os.environ.get("PROXY_SERVER") or "http://127.0.0.1:1080"

# Cloudflare 整页挑战 / Turnstile 组件共用的 iframe 选择器
CF_IFRAME_SELECTOR = 'iframe[src*="challenges.cloudflare.com"]'
TURNSTILE_API = "https://challenges.cloudflare.com/turnstile/v0/api.js?render=explicit"

# 按运行平台选择 UA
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


# 日志
def log(message):
    print(f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] {message}", flush=True)


STEALTH_JS = """
// 注意：使用真实 Chrome（channel="chrome"）时不要覆盖 window.chrome，
// 否则会丢失 app/csi/loadTimes 等真实特征，反而更容易被 Cloudflare 识别。
try {
    Object.defineProperty(navigator, 'webdriver', { get: () => undefined });
} catch (e) {}
"""


def mask_email(email):
    if not email:
        return "-"
    if "@" in email:
        name, domain = email.split("@", 1)
        if len(name) > 4:
            return f"{name[:2]}****{name[-2:]}@{domain}"
        return f"{name}@{domain}"
    return email[:2] + "****"


def get_current_ip():
    """获取当前出口IP（直连，不走代理）"""
    try:
        resp = requests.get(
            "https://api.ip.sb/ip",
            timeout=15,
            headers={"User-Agent": DEFAULT_UA},
        )
        if resp.status_code == 200:
            return resp.text.strip()
        return "获取失败"
    except Exception as e:
        log(f"❌ 获取出口IP失败: {e}")
        return "获取失败"


def send_telegram_notification(status, old_due="-", new_due="-", current_ip="未知"):
    """发送 Telegram 通知（eooce 风格）"""
    if not TG_BOT_TOKEN or not TG_CHAT_ID:
        log("⚠️ Telegram 未配置，跳过通知")
        return False

    now = time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(time.time() + 8 * 3600))
    text = (
        f"🎉 {PLATFORM} 续期通知\n\n"
        f"{status}\n"
        f"👤 账号: {mask_email(EMAIL)}\n"
        f"📅 续期前到期：{old_due}\n"
        f"📅 续期后到期：{new_due}\n"
        f"🌐 续期使用IP: {current_ip}\n"
        f"🕒 续期时间：{now}"
    )
    try:
        resp = requests.post(
            f"https://api.telegram.org/bot{TG_BOT_TOKEN}/sendMessage",
            json={"chat_id": TG_CHAT_ID, "text": text, "parse_mode": "HTML"},
            timeout=15,
        )
        if resp.status_code == 200:
            log("✅ Telegram 通知发送成功")
            return True
        log(f"❌ Telegram 通知失败: {resp.text[:200]}")
    except Exception as e:
        log(f"❌ Telegram 通知异常: {e}")
    return False


def _get_turnstile_token(page):
    """读取 Turnstile 验证通过后生成的响应 token，未通过时返回 None"""
    try:
        return page.evaluate(
            """
            () => {
                try {
                    if (window.turnstile && typeof window.turnstile.getResponse === 'function') {
                        let t = null;
                        try { t = window.turnstile.getResponse(); } catch (e) {}
                        if (t && t.length > 30) return t;
                        try { t = window.turnstile.getResponse(window.__tsWidgetId); } catch (e) {}
                        if (t && t.length > 30) return t;
                        for (let i = 0; i < 5; i++) {
                            try { t = window.turnstile.getResponse(String(i)); } catch (e) { t = null; }
                            if (t && t.length > 30) return t;
                        }
                    }
                } catch (e) {}
                try {
                    if (window.__tsToken && window.__tsToken.length > 30) return window.__tsToken;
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
    if token:
        return token
    # 兜底：token 可能落在嵌套 frame 或站点自定义命名的隐藏域里，逐 frame 扫描
    try:
        for frame in page.frames:
            if frame is page.main_frame:
                continue
            try:
                t = frame.evaluate(
                    """() => {
                        for (const el of document.querySelectorAll(
                            'input[name*="turnstile" i], input[id*="turnstile" i]'
                        )) {
                            if (el.value && el.value.length > 30) return el.value;
                        }
                        return null;
                    }"""
                )
            except Exception:
                continue
            if t:
                return t
    except Exception:
        pass
    return None


def _find_visible_cf_frames(page):
    """返回当前可见且有实际尺寸的 Cloudflare 挑战/Turnstile iframe（后出现的排最后）"""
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
    """任意 Cloudflare 框架内（含嵌套 iframe）当前是否可见复选框"""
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
    """点击 Cloudflare/Turnstile 复选框：先试框架内元素（含嵌套 iframe），失败退化为坐标点击"""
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
        try:
            frame_el.scroll_into_view_if_needed(timeout=3000)
        except Exception:
            pass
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


SECURITY_TITLE_HINTS = (
    "security verification",
    "just a moment",
    "attention required",
    "checking your browser",
    "请稍候",
    "please wait",
    "one more step",
)


def _is_security_check_page(page):
    try:
        title = (page.title() or "").lower()
        if any(h in title for h in SECURITY_TITLE_HINTS):
            return True
    except Exception:
        return True
    try:
        return page.evaluate(
            """
            () => {
                const t = document.body ? document.body.innerText.slice(0, 5000).toLowerCase() : '';
                return t.includes('verify you are human') || t.includes('checking your browser')
                    || t.includes('security verification');
            }
            """
        )
    except Exception:
        return True


def _has_interstitial_iframe(page):
    """是否存在整页挑战 iframe（排除弹窗内 /turnstile/ 组件 iframe）"""
    try:
        for handle in page.query_selector_all(CF_IFRAME_SELECTOR):
            if "/turnstile/" not in (handle.get_attribute("src") or ""):
                return True
    except Exception:
        pass
    return False


def _click_security_submit(page):
    """安全验证页 token 已生成但仍停在验证页时，尝试点击确认/继续按钮"""
    for text in ("Verify", "Continue", "Submit", "Proceed", "验证"):
        try:
            btn = page.locator(f'button:has-text("{text}"):visible, input[type="submit"]:visible').first
            if btn.count() > 0:
                btn.click(timeout=3000)
                log(f"🖱️ 已点击安全验证页的确认按钮（{text}）...")
                return True
        except Exception:
            continue
    return False


def _dump_security_page(page):
    """调试：采集安全验证页的关键结构，便于排查"""
    try:
        page.screenshot(path="security_page.png")
        page.evaluate(
            "() => Array.from(document.querySelectorAll('iframe')).map(f => f.src).filter(Boolean)"
        )
        page.evaluate("() => document.body ? document.body.innerText.slice(0, 200) : ''")
    except Exception as e:
        log(f"🔍 验证页信息采集失败: {e}")


def handle_cloudflare(page, timeout=240):
    """处理 Cloudflare 整页挑战（基座逻辑）"""

    def challenge_active():
        return _has_interstitial_iframe(page) or _is_security_check_page(page)

    if not challenge_active():
        for _ in range(3):
            time.sleep(1)
            if challenge_active():
                break
        else:
            return True

    log("🔒 检测到 Cloudflare 安全验证...")
    time.sleep(5)
    _dump_security_page(page)

    effective_timeout = timeout + (180 if timeout > 60 else 0)
    manual_hinted = False
    start_time = time.time()
    last_click = 0
    clear_rounds = 0
    while time.time() - start_time < effective_timeout:
        if not challenge_active():
            clear_rounds += 1
            if clear_rounds >= 2:
                return True
            time.sleep(1)
            continue
        clear_rounds = 0
        if not manual_hinted and timeout > 60 and time.time() - start_time > timeout - 30:
            log("🤝 自动点击未能通过验证，脚本会继续等待...")
            manual_hinted = True
        if time.time() - last_click > 6:
            frames = _find_visible_cf_frames(page)
            if frames:
                log("🖱️ 点击 Turnstile 验证......")
                if _click_cf_checkbox(page, frames[-1]):
                    last_click = time.time()
                    time.sleep(random.uniform(3, 5))
                    continue
            elif _get_turnstile_token(page) and _is_security_check_page(page):
                if _click_security_submit(page):
                    last_click = time.time()
                    time.sleep(random.uniform(2, 4))
                    continue
        time.sleep(1)
    log("❌ 验证超时。")
    try:
        page.screenshot(path="security_timeout.png")
    except Exception:
        pass
    return False






def open_browser(p, proxy_server=None):
    """启动浏览器，返回 (browser, page)。优先 patchright（反检测内核），未安装则退回原生 playwright。"""
    proxy_arg = {"server": proxy_server} if proxy_server else None
    if USING_PATCHRIGHT:
        browser = p.chromium.launch(
            channel="chrome",
            headless=False,
            args=["--disable-infobars", "--disable-quic"],
            proxy=proxy_arg,
        )
        ctx = browser.new_context(viewport=None, proxy=proxy_arg, bypass_csp=True)
        page = ctx.new_page()
        return browser, page
    log("⚠️ 未安装 patchright（建议 pip install patchright），退回原生 playwright，过 Cloudflare 能力较弱")
    browser = p.chromium.launch(
        channel="chrome",
        headless=False,
        args=[
            "--no-sandbox",
            "--disable-blink-features=AutomationControlled",
            "--disable-infobars",
            "--disable-quic",
        ],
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


def attach_net_log(page):
    """记录 Turnstile 相关请求失败与控制台报错，便于定位"""

    def _on_fail(req):
        url = req.url or ""
        if "challenges.cloudflare.com" in url or "turnstile" in url:
            log(f"🌐 网络失败 {req.failure} {url[:100]}")

    def _on_console(msg):
        try:
            text = msg.text or ""
            if any(k in text for k in ("turnstile", "Turnstile", "CSP", "Content Security", "TrustedHTML", "Refused")):
                log(f"🖥️ console[{msg.type}] {text[:160]}")
        except Exception:
            pass

    def _on_pageerror(err):
        log(f"🖥️ pageerror {str(err)[:160]}")

    try:
        page.on("requestfailed", _on_fail)
        page.on("console", _on_console)
        page.on("pageerror", _on_pageerror)
    except Exception:
        pass


def _turnstile_ready(page):
    try:
        return bool(
            page.evaluate(
                "() => !!(window.turnstile && typeof window.turnstile.render === 'function')"
            )
        )
    except Exception:
        return False


def proxy_candidates():
    if not IS_PROXY:
        return [None]
    return [PROXY_SERVER]


def _wait_turnstile(page, timeout):
    deadline = time.time() + max(1, timeout)
    while time.time() < deadline:
        if _turnstile_ready(page):
            return True
        time.sleep(1)
    return _turnstile_ready(page)


def _ts_debug(page):
    """Turnstile 当前状态摘要（错误码 / 组件 / 帧数），用于诊断 token 取不到的原因"""
    try:
        info = page.evaluate(
            """() => ({
                err: window.__tsError || null,
                token: (window.__tsToken || '').length,
                widget: window.__tsWidgetId === undefined ? 'none' : String(window.__tsWidgetId),
                ts: typeof window.turnstile
            })"""
        )
    except Exception as e:
        info = {"eval_error": str(e)[:80]}
    try:
        info["frames"] = len([f for f in page.frames if "challenges.cloudflare.com" in (f.url or "")])
    except Exception:
        pass
    return info


def _turnstile_state(page):
    try:
        return page.evaluate(
            """() => ({
                ts: typeof window.turnstile,
                err: window.__tsError || null,
                scripts: Array.from(document.scripts)
                    .map(s => s.src).filter(Boolean).slice(-3)
            })"""
        )
    except Exception as e:
        return f"读取状态失败: {e}"


def _download_turnstile_api(page):
    """返回 (脚本内容, 重定向后的最终 URL)；api.js 会 302 到 /turnstile/v0/g/<hash>/api.js"""
    try:
        resp = page.context.request.get(TURNSTILE_API, timeout=30000)
        if resp.ok:
            return resp.text(), (resp.url or TURNSTILE_API)
        log(f"⚠️ 下载 api.js 失败: HTTP {resp.status}")
    except Exception as e:
        log(f"⚠️ 下载 api.js 异常: {e}")
    return None, None


def load_turnstile_api(page, timeout=20):
    """加载 Turnstile api.js：脚本标签 → 同源转发 → currentScript 垫片内联执行"""
    if _turnstile_ready(page):
        return True

    log("📥 尝试 1/3：脚本标签加载 api.js ...")
    try:
        page.evaluate(
            """() => new Promise((resolve) => {
                if (window.turnstile && window.turnstile.render) return resolve(true);
                const s = document.createElement('script');
                s.src = 'https://challenges.cloudflare.com/turnstile/v0/api.js?render=explicit';
                s.onload = () => resolve(true);
                s.onerror = () => resolve(false);
                document.head.appendChild(s);
                setTimeout(() => resolve(false), 12000);
            })"""
        )
    except Exception as e:
        log(f"⚠️ 脚本标签注入异常: {e}")
    if _wait_turnstile(page, timeout):
        log("✅ Turnstile api.js 就绪（脚本标签）")
        return True

    log("📥 尝试 2/3：同源转发注入 api.js ...")
    js, final_url = _download_turnstile_api(page)
    if js:
        try:
            page.route(
                "**/__turnstile_api.js",
                lambda route: route.fulfill(
                    status=200, content_type="application/javascript", body=js
                ),
            )
            page.evaluate(
                """() => new Promise((resolve) => {
                    const s = document.createElement('script');
                    s.src = '/__turnstile_api.js';
                    s.onload = () => resolve(true);
                    s.onerror = () => resolve(false);
                    document.head.appendChild(s);
                    setTimeout(() => resolve(false), 8000);
                })"""
            )
        except Exception as e:
            log(f"⚠️ 同源转发注入异常: {e}")
        if _wait_turnstile(page, 12):
            log("✅ Turnstile api.js 就绪（同源转发）")
            return True
        log(f"⚠️ 同源转发未生效: {_turnstile_state(page)}")

        log("📥 尝试 3/3：currentScript 垫片内联执行 ...")
        try:
            page.evaluate(
                """({js, scriptUrl}) => {
                    try {
                        const fake = { src: scriptUrl };
                        Object.defineProperty(document, 'currentScript', {
                            configurable: true, get: () => fake
                        });
                        (0, eval)(js);
                    } finally {
                        try { delete document.currentScript; } catch (e) {}
                    }
                    return typeof window.turnstile;
                }""",
                {"js": js, "scriptUrl": final_url or TURNSTILE_API},
            )
        except Exception as e:
            log(f"⚠️ 垫片内联执行异常: {e}")
        if _wait_turnstile(page, 10):
            log("✅ Turnstile api.js 就绪（垫片内联）")
            return True
        log(f"⚠️ 垫片内联未生效: {_turnstile_state(page)}")
    else:
        log("⚠️ 下载 api.js 失败，跳过后续注入")

    return False


def render_turnstile_widget(page):
    """在 coalbyte 页面内渲染一个显式 Turnstile 组件（页面本身无验证码）"""
    for attempt in range(1, 4):
        try:
            ok = page.evaluate(
                """(sitekey) => {
                    if (!window.turnstile || typeof window.turnstile.render !== 'function') return false;
                    try {
                        if (window.__tsWidgetId !== undefined && window.__tsWidgetId !== null) {
                            window.turnstile.remove(window.__tsWidgetId);
                        }
                    } catch (e) {}
                    window.__tsToken = null;
                    window.__tsWidgetId = null;
                    const old = document.getElementById('renew-ts-widget');
                    if (old) old.remove();
                    const el = document.createElement('div');
                    el.id = 'renew-ts-widget';
                    el.style.cssText = 'position:fixed;left:20px;top:100px;z-index:2147483647;' +
                        'width:320px;height:80px;background:#fff';
                    document.body.appendChild(el);
                    window.__tsWidgetId = window.turnstile.render(el, {
                        sitekey: sitekey,
                        theme: 'light',
                        appearance: 'always',
                        callback: (t) => { window.__tsToken = t; },
                        'error-callback': (e) => { log_ts_error(e); }
                    });
                    function log_ts_error(e) { try { window.__tsError = String(e); } catch (x) {} }
                    return true;
                }""",
                SITEKEY,
            )
        except Exception as e:
            log(f"⚠️ 渲染 Turnstile 组件异常（第 {attempt} 次）: {e}")
            ok = False
        if ok:
            log("🧩 Turnstile 组件已渲染")
            page.wait_for_timeout(2000)
            return True
        if not load_turnstile_api(page):
            return False
    return False


def api_precheck(sid):
    """GET /api/pelican/server 获取到期信息（无续期副作用）"""
    try:
        resp = requests.get(
            f"{BASE_URL}{STATUS_API}",
            params={"id": sid, "email": EMAIL},
            headers={
                "Accept": "application/json",
                "Referer": f"{BASE_URL}/en/dashboard",
                "User-Agent": DEFAULT_UA,
            },
            timeout=30,
        )
        if resp.status_code >= 400:
            log(f"⚠️ [{sid}] 状态查询失败: HTTP {resp.status_code} {resp.text[:120]}")
            return None, None
        data = resp.json() or {}
        renewal = (data.get("server") or {}).get("renewal") or {}
        return renewal.get("expiresAt"), renewal.get("remainingSeconds")
    except Exception as e:
        log(f"⚠️ [{sid}] 状态查询异常: {e}")
        return None, None


def supabase_conf():
    """Supabase url + anon key：环境变量优先，其次 .coal_meta.json"""
    key = os.environ.get("COAL_SUPABASE_ANON_KEY") or ""
    if not key:
        try:
            with open(".coal_meta.json", "r", encoding="utf-8") as f:
                key = (json.load(f) or {}).get("supabase_anon_key") or ""
        except Exception:
            key = ""
    return SUPABASE_URL, key


def supabase_refresh(refresh_token):
    """refresh_token 换 access_token；Supabase 会轮换 refresh，需回写"""
    url, key = supabase_conf()
    if not key:
        log("⚠️ 缺少 Supabase anon key，免登录不可用（配 COAL_SUPABASE_ANON_KEY 或补 .coal_meta.json）")
        return None
    try:
        resp = requests.post(
            f"{url}/auth/v1/token",
            params={"grant_type": "refresh_token"},
            headers={"apikey": key, "Content-Type": "application/json"},
            json={"refresh_token": refresh_token},
            timeout=30,
        )
    except Exception as exc:
        log(f"⚠️ Supabase 刷新异常: {exc}")
        return None
    if resp.status_code != 200:
        log(f"⚠️ Supabase 刷新失败 {resp.status_code}: {resp.text[:150]}")
        return None
    data = resp.json() or {}
    rotated = data.get("refresh_token") and data.get("refresh_token") != refresh_token
    log(f"🔑 Supabase 会话已刷新（refresh 轮换: {'是' if rotated else '否'}）")
    return data


def inject_supabase(page, session):
    """把 Supabase 会话写进 localStorage，免账密登录"""
    try:
        page.goto(f"{BASE_URL}/en/login", wait_until="domcontentloaded", timeout=60000)
        handle_cloudflare(page, timeout=120)
        page.evaluate(
            "([k, v]) => { try { localStorage.setItem(k, v); } catch (e) {} }",
            [f"sb-{SUPABASE_REF}-auth-token", json.dumps(session)],
        )
        page.goto(
            SERVER_PAGE.format(sid=SERVER_IDS[0]),
            wait_until="domcontentloaded",
            timeout=60000,
        )
        page.wait_for_timeout(2500)
        if "/en/login" in page.url:
            log(f"⚠️ 注入会话后仍停在登录页: {page.url}")
            return False
        log(f"🍪 Supabase 会话生效，已进入 {page.url[:80]}")
        return True
    except Exception as exc:
        log(f"⚠️ 注入 Supabase 会话失败: {exc}")
        return False


def api_renew(sid, token, access_token=None):
    """直接 POST /api/pelican/renew（不点弹窗）"""
    headers = {
        "Accept": "application/json",
        "Content-Type": "application/json",
        "Origin": BASE_URL,
        "Referer": f"{BASE_URL}/en/dashboard/server?id={sid}",
        "User-Agent": DEFAULT_UA,
    }
    if access_token:
        headers["Authorization"] = f"Bearer {access_token}"
    try:
        resp = requests.post(
            f"{BASE_URL}{RENEW_API}",
            headers=headers,
            json={
                "serverId": sid,
                "email": EMAIL,
                "serverType": "generic",
                "turnstileToken": token,
            },
            timeout=60,
        )
    except Exception as exc:
        return None, {"error": f"请求异常: {exc}"}
    try:
        data = resp.json()
    except Exception:
        data = {"error": resp.text[:200]}
    return resp.status_code, data or {}


def renew_via_api(page, sid, old_due=None):
    """API 快路径：拿 Turnstile token 后直接提交，绕开 Renew 弹窗"""
    try:
        page.goto(SERVER_PAGE.format(sid=sid), wait_until="domcontentloaded", timeout=60000)
        handle_cloudflare(page, timeout=120)
        _dismiss_announcement(page)
        if not load_turnstile_api(page):
            return False, "Turnstile api.js 加载失败"
        msg = "未知错误"
        for attempt in range(1, 3):
            if not render_turnstile_widget(page):
                return False, "Turnstile 组件渲染失败"
            if not solve_turnstile_os(page, timeout=150):
                return False, f"Turnstile 验证超时（{_ts_debug(page)}）"
            token = _wait_token(page, 20)
            if not token:
                msg = "Turnstile token 读取失败"
                log(f"⚠️ {msg}，重新渲染（{_ts_debug(page)}）")
                continue
            log(f"🔑 API 直调：token {len(token)} 字符，提交续期...")
            status, data = api_renew(sid, token, AUTH_AT)
            if status and status < 400 and data.get("success"):
                new_due = data.get("expiresAt") or old_due
                return True, {
                    "expiresAt": new_due,
                    "renewalDays": data.get("renewalDays"),
                }
            msg = (
                data.get("error_en")
                or data.get("error")
                or data.get("message")
                or f"HTTP {status}"
            )
            log(f"⚠️ API 直调第 {attempt} 次失败: {msg}")
            time.sleep(3)
        return False, msg
    except Exception as exc:
        return False, f"API 直调异常: {exc}"


def api_can_renew(sid):
    """读取 renewal.canRenew；None 表示取不到（不参与门控）"""
    try:
        resp = requests.get(
            f"{BASE_URL}{STATUS_API}",
            params={"id": sid, "email": EMAIL},
            headers={
                "Accept": "application/json",
                "Referer": f"{BASE_URL}/en/dashboard",
                "User-Agent": DEFAULT_UA,
            },
            timeout=30,
        )
        if resp.status_code >= 400:
            return None
        renewal = ((resp.json() or {}).get("server") or {}).get("renewal") or {}
        return renewal.get("canRenew")
    except Exception:
        return None


def renew_in_page(page, sid, token):
    """同源 in-page POST，token 与请求同一 IP / 同一会话"""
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
    return res.get("status"), (res.get("data") or {})


def _wait_token(page, timeout=20):
    """轮询等待 Turnstile token 生成"""
    deadline = time.time() + max(1, timeout)
    while time.time() < deadline:
        token = _get_turnstile_token(page)
        if token:
            return token
        time.sleep(1)
    return _get_turnstile_token(page)


def login_with_password(page, retries=2):
    """账密登录（与 eooce 基座同一骨架）。"""
    for attempt in range(1, retries + 1):
        try:
            page.goto(LOGIN_URL, wait_until="domcontentloaded", timeout=60000)
            handle_cloudflare(page, timeout=240)
            page.wait_for_timeout(5000)
            user_input = page.locator(
                'input[name="email"], input[type="email"], input[name="username"]'
            ).first
            pwd_input = page.locator('input[name="password"], input[type="password"]').first
            try:
                user_input.wait_for(state="visible", timeout=30000)
            except Exception:
                handle_cloudflare(page, timeout=120)
                user_input.wait_for(state="visible", timeout=30000)
            user_input.fill(EMAIL, timeout=10000)
            pwd_input.fill(PASSWORD, timeout=10000)
            page.wait_for_timeout(800)
            try:
                page.click('button[type="submit"]', timeout=10000)
            except Exception:
                page.locator(
                    'button:has-text("Sign in"), button:has-text("Log in"), button:has-text("登录")'
                ).first.click(timeout=10000)
            start = time.time()
            while time.time() - start < 90:
                if "/en/login" not in page.url:
                    log(f"✅ 登录后已跳转: {page.url}")
                    return True
                try:
                    if _is_security_check_page(page) or _has_interstitial_iframe(page):
                        handle_cloudflare(page, timeout=60)
                except Exception:
                    pass
                page.wait_for_timeout(1000)
            log(f"⚠️ 登录尝试（第 {attempt} 次）未能离开登录页")
        except Exception as exc:
            log(f"⚠️ 登录异常（第 {attempt} 次）: {exc}")
        if attempt < retries:
            page.wait_for_timeout(3000)
    return False


def _clear_overlays(page):
    try:
        res = page.evaluate(
            """() => {
                const btn = Array.from(document.querySelectorAll('button'))
                    .find(x => (x.innerText || '').includes('Renew Server'));
                if (!btn) return 'no-button';
                btn.scrollIntoView({block: 'center'});
                const r = btn.getBoundingClientRect();
                const target = document.elementFromPoint(
                    r.left + r.width / 2, r.top + r.height / 2
                );
                if (!target || target === btn || btn.contains(target)) return 'clear';
                let node = target;
                let removed = 0;
                while (node && node !== document.body) {
                    const cs = getComputedStyle(node);
                    if (cs.position === 'fixed' || cs.position === 'sticky') {
                        node.remove();
                        removed += 1;
                        break;
                    }
                    node = node.parentElement;
                }
                const name = (target.tagName || '?') + '.' + String(target.className || '').slice(0, 60);
                return 'blocked:' + name + ' removed:' + removed;
            }"""
        )
        if res == "clear":
            log("🗺️ 续期按钮上方无遮挡")
        elif res == "no-button":
            log("❓ 页面上未找到续期按钮")
        else:
            name = res.split("blocked:")[1].split(" removed:")[0] if "blocked:" in res else "?"
            removed = res.split("removed:")[-1] if "removed:" in res else "0"
            if removed != "0":
                log(f"🧹 已移除按钮遮挡（{name}），共 {removed} 层")
            else:
                log(f"⚠️ 续期按钮被遮挡且未能移除（{name}），将改用 JS/强制点击")
    except Exception as exc:
        log(f"⚠️ 按钮遮挡检测失败: {str(exc)[:100]}")


def _click_renew_button(page, mode="normal", timeout=20):
    deadline = time.time() + timeout
    logged = False
    while time.time() < deadline:
        loc = page.locator('button:has-text("Renew Server")')
        try:
            count = loc.count()
        except Exception:
            count = 0
        if count:
            btn = loc.first
            if not logged:
                _clear_overlays(page)
                page.wait_for_timeout(800)
            if not logged:
                try:
                    log(
                        "🔎 续期按钮状态: 数量=%s 可见=%s 可点=%s aria=%s 模式=%s"
                        % (
                            count,
                            btn.is_visible(),
                            btn.is_enabled(),
                            btn.get_attribute("aria-disabled"),
                            mode,
                        )
                    )
                except Exception:
                    pass
                logged = True
            try:
                btn.scroll_into_view_if_needed(timeout=3000)
            except Exception:
                pass
            try:
                if mode == "normal":
                    btn.click(timeout=4000)
                elif mode == "js":
                    page.evaluate(
                        """() => {
                            const b = Array.from(document.querySelectorAll('button'))
                                .find(x => (x.innerText || '').includes('Renew Server'));
                            if (b) b.click();
                        }"""
                    )
                else:
                    btn.click(timeout=4000, force=True)
                log(f"🖱️ 已点击续期按钮（{mode}）")
                return True
            except Exception as exc:
                log(f"⚠️ 续期按钮点击（{mode}）失败: {str(exc)[:110]}")
        page.wait_for_timeout(1500)
    return False


def _page_diag(page):
    try:
        info = page.evaluate(
            """(key) => ({
                url: location.href,
                title: document.title,
                has_login: !!document.querySelector('input[type=password]'),
                has_session: !!localStorage.getItem(key),
                buttons: Array.from(document.querySelectorAll('button')).slice(0, 25)
                    .map(b => ((b.innerText || '').trim().slice(0, 40)) + (b.disabled ? '[disabled]' : '')),
                body: (document.body.innerText || '').replace(/\\s+/g, ' ').slice(0, 260),
            })""",
            f"sb-{SUPABASE_REF}-auth-token",
        )
        log(f"🔍 页面诊断: {json.dumps(info, ensure_ascii=False)[:900]}")
    except Exception as exc:
        log(f"⚠️ 页面诊断失败: {exc}")


def _dismiss_announcement(page):
    """关闭 CoalByte 的 Platform Under Active Development 公告弹窗，
    否则它会盖住一切，后续所有点击和弹窗判定全部失效。"""
    try:
        res = page.evaluate(
            """() => {
                const texts = ['GOT IT, CONTINUE', 'Got it, continue'];
                for (const btn of document.querySelectorAll('button')) {
                    const t = (btn.innerText || '').trim();
                    if (texts.some(x => t.toUpperCase() === x.toUpperCase())) {
                        btn.click();
                        return 'clicked';
                    }
                }
                const dlg = Array.from(document.querySelectorAll('div'))
                    .find(d => (d.innerText || '').includes('Under Active Development')
                               && d.querySelector('button'));
                if (dlg) {
                    const close = dlg.querySelector('button[aria-label*="lose"], button svg');
                    if (close) {
                        (close.closest('button') || close).click();
                        return 'closed-x';
                    }
                }
                return 'none';
            }"""
        )
        if res == "none":
            log("ℹ️ 未发现公告弹窗")
        else:
            log("🪧 已关闭公告弹窗")
            page.wait_for_timeout(1500)
            # 关掉后若还在（重新渲染），再补一次
            if page.evaluate(
                """() => !!Array.from(document.querySelectorAll('div'))
                    .find(d => (d.innerText || '').includes('Under Active Development')
                               && d.offsetHeight > 0)"""
            ):
                page.evaluate(
                    """() => {
                        for (const btn of document.querySelectorAll('button')) {
                            if ((btn.innerText || '').trim().toUpperCase() === 'GOT IT, CONTINUE') {
                                btn.click();
                                break;
                            }
                        }
                    }"""
                )
                page.wait_for_timeout(1000)
    except Exception as exc:
        log(f"⚠️ 关闭公告弹窗失败: {exc}")


def _modal_ready(page, timeout=30):
    deadline = time.time() + timeout
    while time.time() < deadline:
        for text in ("HUMAN VERIFICATION", "RENEWAL CONFIRMATION", "Confirm Renewal"):
            try:
                loc = page.get_by_text(text, exact=False).first
                if loc.count() > 0 and loc.is_visible():
                    return True
            except Exception:
                pass
        page.wait_for_timeout(500)
    return False


def _modal_verified(page):
    for text in ("Verification passed", "验证通过", "验证成功"):
        try:
            if page.get_by_text(text, exact=False).count() > 0:
                return True
        except Exception:
            pass
    return False


def _click_confirm_renewal(page, timeout=45):
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            btn = page.locator('button:has-text("Confirm Renewal")').first
            if btn.count() and btn.is_visible():
                disabled = btn.get_attribute("disabled")
                aria = (btn.get_attribute("aria-disabled") or "").lower()
                if disabled is None and aria != "true":
                    btn.click(timeout=5000)
                    log("🖱️ 已点击 Confirm Renewal")
                    return True
        except Exception:
            pass
        page.wait_for_timeout(1000)
    return False


def _close_extra_pages(page):
    """关闭隐形广告层点击带出的 popunder 标签页。"""
    closed = 0
    try:
        for other in list(page.context.pages):
            if other is not page:
                try:
                    other.close()
                    closed += 1
                except Exception:
                    pass
    except Exception:
        pass
    if closed:
        log(f"🚪 已关闭 {closed} 个广告弹窗标签页")


def _unblock_point(page, x, y, tries=6):
    """清理压在点击坐标上的可疑隐形广告层；正常内容与弹窗本体一律不动。"""
    removed = 0
    for _ in range(tries):
        info = page.evaluate(
            """(pt) => {
                const el = document.elementFromPoint(pt[0], pt[1]);
                if (!el) return {done: true};
                if (el.tagName === 'IFRAME' || el.closest('iframe')) return {done: true};
                // 元素内部包含 CF 挑战 iframe，或位于弹窗内：过盾本体，绝不能动
                if (el.querySelector('iframe[src*="challenges.cloudflare.com"]')) return {done: true};
                if (el.closest('[role="dialog"], .modal, [aria-modal="true"]')) {
                    return {done: true, safe: 'modal'};
                }
                const cs = getComputedStyle(el);
                // 只有 fixed/absolute 且高 z-index 或透明的元素才算可疑广告层
                const suspicious =
                    (cs.position === 'fixed' || cs.position === 'absolute') &&
                    (parseInt(cs.zIndex) >= 1000 || cs.opacity === '0' ||
                     cs.visibility === 'hidden');
                if (!suspicious) {
                    return {done: true,
                            safe: el.tagName + '.' + String(el.className || '').slice(0, 40)};
                }
                return {
                    done: false,
                    tag: el.tagName,
                    cls: String(el.className || '').slice(0, 40),
                    z: cs.zIndex,
                    pos: cs.position,
                };
            }""",
            [x, y],
        )
        if not info or info.get("done"):
            if removed:
                log(f"🧹 已清除 {removed} 层广告遮挡，点击坐标畅通")
            elif info and info.get("safe") and info.get("safe") != "modal":
                log(f"🗺️ 坐标覆盖为正常内容（{info['safe']}），跳过清理")
            return True
        log(f"🧹 清除广告遮挡层: {info.get('tag')}.{info.get('cls')} z={info.get('z')}")
        page.evaluate(
            """(pt) => {
                const el = document.elementFromPoint(pt[0], pt[1]);
                if (!el) return;
                el.style.setProperty('pointer-events', 'none', 'important');
                el.style.setProperty('display', 'none', 'important');
            }""",
            [x, y],
        )
        removed += 1
        page.wait_for_timeout(300)
    return False






def _expand_turnstile(page):
    """展开 Turnstile iframe 的裁剪容器（katabump 篇 _EXPAND_JS 思路）：
    向上遍历祖先把 overflow:hidden 改 visible，iframe 太小则强制 300x65。
    否则坐标算对了也点在可视区外，静默失败。"""
    try:
        info = page.evaluate(
            """() => {
                function find(root) {
                    const els = root.querySelectorAll('iframe[src*="challenges.cloudflare.com"]');
                    for (const el of els) {
                        const r = el.getBoundingClientRect();
                        if (r.width > 10 && r.height > 10) return el;
                    }
                    for (const el of root.querySelectorAll('*')) {
                        if (el.shadowRoot) {
                            const f = find(el.shadowRoot);
                            if (f) return f;
                        }
                    }
                    return null;
                }
                const el = find(document);
                if (!el) return {found: false};
                let node = el.parentElement, fixed = 0;
                for (let i = 0; node && i < 20; i++, node = node.parentElement) {
                    const cs = getComputedStyle(node);
                    if (['hidden', 'clip', 'scroll', 'auto'].includes(cs.overflow)) {
                        node.style.overflow = 'visible';
                        fixed++;
                    }
                    if (['hidden', 'clip'].includes(cs.overflowX)) {
                        node.style.overflowX = 'visible';
                        fixed++;
                    }
                    if (['hidden', 'clip'].includes(cs.overflowY)) {
                        node.style.overflowY = 'visible';
                        fixed++;
                    }
                }
                const r = el.getBoundingClientRect();
                if (r.width < 300 || r.height < 65) {
                    el.style.width = '300px';
                    el.style.height = '65px';
                    el.style.minWidth = '300px';
                    el.style.minHeight = '65px';
                }
                const r2 = el.getBoundingClientRect();
                return {
                    found: true, fixed,
                    before: {w: Math.round(r.width), h: Math.round(r.height)},
                    after: {w: Math.round(r2.width), h: Math.round(r2.height)},
                };
            }"""
        )
        if not info.get("found"):
            log("📐 页面内未找到 Turnstile iframe（展开跳过）")
        else:
            log(
                "📐 展开 Turnstile 容器: 展开 %s 处裁剪, iframe %sx%s → %sx%s"
                % (info.get("fixed", 0),
                   info["before"]["w"], info["before"]["h"],
                   info["after"]["w"], info["after"]["h"])
            )
    except Exception as exc:
        log(f"📐 展开 Turnstile 容器失败: {exc}")


def _ts_coords(page):
    try:
        coords = page.evaluate(
        """() => {
            function findWidget(root) {
                const els = root.querySelectorAll(
                    'iframe[src*="challenges.cloudflare.com"], .cf-turnstile, [id*="cf-chl"]');
                for (const el of els) {
                    const r = el.getBoundingClientRect();
                    if (r.width > 50 && r.height > 20) return el;
                }
                for (const el of root.querySelectorAll('*')) {
                    if (el.shadowRoot) {
                        const f = findWidget(el.shadowRoot);
                        if (f) return f;
                    }
                }
                return null;
            }
            const hit = findWidget(document);
            if (!hit) return null;
            const r = hit.getBoundingClientRect();
            return {cx: Math.round(r.x + 30), cy: Math.round(r.y + r.height / 2)};
        }"""
        )
    except Exception as exc:
        log(f"📐 页面内定位验证组件失败: {exc}")
        coords = None
    if coords:
        return coords
    try:
        for frame in page.frames:
            if "challenges.cloudflare.com" not in (frame.url or ""):
                continue
            el = frame.frame_element()
            box = el.bounding_box()
            if box and box["width"] > 50 and box["height"] > 20:
                log(f"📐 通过 iframe 边框定位验证组件 ({(frame.url or '')[:60]})")
                return {
                    "cx": int(box["x"] + random.uniform(18, 34)),
                    "cy": int(box["y"] + box["height"] / 2 + random.uniform(-4, 4)),
                }
    except Exception as exc:
        log(f"📐 iframe 定位验证组件失败: {exc}")
    return None


def _human_click(page, cx, cy):
    """人形化点击（eooce 时序）：预移到目标外 → 停顿 → 移入 → 按住后松开。
    page.mouse 走 CDP，是 trusted 事件；失败再退化 OS 级点击。"""
    try:
        ox = cx + random.uniform(30, 60) * random.choice((-1, 1))
        oy = cy + random.uniform(30, 60) * random.choice((-1, 1))
        page.mouse.move(ox, oy)
        time.sleep(random.uniform(0.15, 0.4))
        page.mouse.move(
            cx + random.uniform(-2, 2), cy + random.uniform(-2, 2),
            steps=random.randint(6, 12),
        )
        time.sleep(random.uniform(0.05, 0.2))
        page.mouse.down()
        time.sleep(random.uniform(0.04, 0.1))
        page.mouse.up()
        log(f"🖱️ 人形化点击 ({cx},{cy})")
        return True
    except Exception as exc:
        log(f"🖱️ 人形化点击失败，退化 OS 级点击: {exc}")
        return _screen_click(page, cx, cy)


def _activate_window():
    if os.name == "nt":
        return
    for cls in ("chrome", "chromium", "Chrome", "Chromium", "google-chrome"):
        try:
            res = subprocess.run(
                ["xdotool", "search", "--onlyvisible", "--class", cls],
                capture_output=True, text=True, timeout=3,
            )
            wids = [w for w in (res.stdout or "").strip().splitlines() if w.strip()]
            if wids:
                subprocess.run(
                    ["xdotool", "windowactivate", "--sync", wids[0]],
                    timeout=3, stderr=subprocess.DEVNULL,
                )
                time.sleep(0.2)
                return
        except Exception:
            pass


def _screen_click(page, cx, cy):
    metrics = page.evaluate(
        "() => ({sx: window.screenX || 0, sy: window.screenY || 0,"
        " oh: window.outerHeight || 0, ih: window.innerHeight || 0})"
    )
    ax = cx + int(metrics.get("sx") or 0)
    ay = cy + int(metrics.get("sy") or 0) + (int(metrics.get("oh") or 0) - int(metrics.get("ih") or 0))
    if os.name == "nt":
        log("🖱️ Windows 环境无 xdotool，跳过 OS 级点击")
        return False
    _activate_window()
    try:
        moved = subprocess.run(
            ["xdotool", "mousemove", "--sync", str(ax), str(ay)],
            timeout=3, stderr=subprocess.DEVNULL,
        )
        if moved.returncode != 0:
            raise RuntimeError("mousemove --sync 失败")
    except Exception:
        # --sync 在窗口焦点被广告弹窗抢走时会阻塞超时，退化为不带同步的移动
        try:
            subprocess.run(["xdotool", "mousemove", str(ax), str(ay)],
                           timeout=3, stderr=subprocess.DEVNULL)
            time.sleep(0.3)
        except Exception as exc:
            log(f"🖱️ xdotool 移动鼠标失败: {exc}")
            return False
    try:
        subprocess.run(["xdotool", "click", "1"], timeout=3, stderr=subprocess.DEVNULL)
        log(f"🖱️ OS 级点击 ({ax},{ay})")
        return True
    except Exception as exc:
        log(f"🖱️ xdotool 点击失败: {exc}")
        return False


def solve_turnstile_os(page, timeout=150, first_wait=8):
    if _get_turnstile_token(page):
        return True
    deadline = time.time() + timeout
    next_click = time.time() + first_wait
    clicks = 0
    while time.time() < deadline:
        if _get_turnstile_token(page):
            log("✅ 已取得 Turnstile token")
            return True
        if time.time() >= next_click:
            clicks += 1
            coords = None
            try:
                coords = _ts_coords(page)
            except Exception as exc:
                log(f"📐 定位验证组件异常: {exc}")
            if coords:
                _expand_turnstile(page)
                _unblock_point(page, coords["cx"], coords["cy"])
                _human_click(page, coords["cx"], coords["cy"])
                log(f"🖱️ 第 {clicks} 次点击 Turnstile")
                try:
                    page.wait_for_timeout(800)
                    page.screenshot(path=f"turnstile_click_{clicks:02d}.png")
                    log(f"📸 已保存点击后截图: turnstile_click_{clicks:02d}.png")
                except Exception as exc:
                    log(f"📸 截图失败: {exc}")
            else:
                log(f"👁️ 暂未定位到 Turnstile 组件（第 {clicks} 次探测）")
                if clicks == 1:
                    try:
                        for fr in page.frames:
                            log(f"🪟 当前 frame: {(fr.url or '')[:90]}")
                    except Exception:
                        pass
            next_click = time.time() + 10 + random.uniform(0, 3)
        time.sleep(2)
    return bool(_get_turnstile_token(page))


def renew_via_ui(page, sid, old_due=None):
    """走站点弹窗续期：点 Renew Server → 过交互 Turnstile → 确认 → 验收 expiresAt。"""
    last_exc = None
    for attempt in range(1, 4):
        try:
            page.goto(SERVER_PAGE.format(sid=sid), wait_until="domcontentloaded", timeout=60000)
            last_exc = None
            break
        except Exception as exc:
            last_exc = exc
            log(f"⚠️ 服务器页打开失败（{attempt}/3）: {str(exc)[:120]}")
            if attempt < 3:
                page.wait_for_timeout(3000)
    if last_exc is not None:
        return False, f"服务器页无法访问: {last_exc}"
    handle_cloudflare(page, timeout=120)
    page.wait_for_timeout(3000)
    _dismiss_announcement(page)
    _close_extra_pages(page)
    modal_ok = False
    for mode in ("normal", "js", "force"):
        if not _click_renew_button(page, mode=mode):
            continue
        _close_extra_pages(page)
        if _modal_ready(page, timeout=40):
            modal_ok = True
            break
        log(f"⚠️ 点击（{mode}）后弹窗未出现，重试")
        page.wait_for_timeout(2000)
    if not modal_ok:
        _page_diag(page)
        return False, "Renewal modal did not appear"
    page.wait_for_timeout(3000)
    for _ in range(10):
        try:
            if page.query_selector(CF_IFRAME_SELECTOR):
                break
        except Exception:
            pass
        page.wait_for_timeout(2000)
    _close_extra_pages(page)
    if not solve_turnstile_os(page, timeout=150):
        log(f"⚠️ Turnstile 未通过（{_ts_debug(page)}）")
    _close_extra_pages(page)
    if not _click_confirm_renewal(page):
        return False, "Confirm Renewal 按钮始终为禁用状态"
    for _ in range(20):
        page.wait_for_timeout(3000)
        new_due, _remaining = api_precheck(sid)
        if new_due and new_due != old_due:
            return True, {"expiresAt": new_due}
    return False, "已点击确认但到期时间未变化"


def renew_service(page, sid, old_due=None):
    """完成 Turnstile 验证并提交续期，返回 (是否成功, 数据或错误信息)"""
    msg = "未知错误"
    if AUTH_AT:
        ok, detail = renew_via_api(page, sid, old_due)
        if ok:
            return True, detail
        log(f"⚠️ API 直调失败（{detail}），回退网页流程")
    if LOGGED_IN:
        try:
            ok, detail = renew_via_ui(page, sid, old_due)
            if ok:
                return True, detail
            log(f"⚠️ 弹窗续期路径失败: {detail}")
            return False, detail
        except Exception as exc:
            log(f"⚠️ 弹窗续期路径异常: {exc}")
            return False, str(exc)
    try:
        if not load_turnstile_api(page):
            return False, "Turnstile api.js 加载失败"
        if not render_turnstile_widget(page):
            return False, "Turnstile 组件渲染失败"

        if not solve_turnstile_os(page, timeout=150):
            return False, f"Turnstile 验证超时（{_ts_debug(page)}）"

        token = _wait_token(page, 20)
        for attempt in range(1, 3):
            if not token:
                log(f"⚠️ 未读取到 token，重新渲染并再做一次验证（{_ts_debug(page)}）")
                render_turnstile_widget(page)
                solve_turnstile_os(page, timeout=90)
                token = _wait_token(page, 20)
            if not token:
                return False, f"Turnstile token 读取失败（{_ts_debug(page)}）"

            log(f"🔑 已取得 Turnstile token（{len(token)} 字符），提交续期...")
            status, data = renew_in_page(page, sid, token)
            if status and status < 400 and data.get("success"):
                return True, data

            msg = (
                data.get("error_en")
                or data.get("error")
                or data.get("message")
                or f"HTTP {status}"
            )
            log(f"⚠️ 第 {attempt} 次提交失败: {msg}")
            if attempt < 2:
                time.sleep(3)
                render_turnstile_widget(page)
                solve_turnstile_os(page, timeout=90)
        return False, msg
    except Exception as e:
        log(f"❌ 续期异常: {e}")
        try:
            page.screenshot(path="renew_error.png")
        except Exception:
            pass
        return False, str(e)


def fmt_time(value):
    return str(value).replace("T", " ").replace("Z", " UTC") if value else "-"


def _parse_iso(value):
    if not value:
        return None
    try:
        text = str(value).replace("Z", "+00:00")
        from datetime import datetime

        return datetime.fromisoformat(text)
    except Exception:
        return None


def hours_left(iso_text):
    from datetime import datetime, timezone

    dt = _parse_iso(iso_text)
    if not dt:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return (dt - datetime.now(timezone.utc)).total_seconds() / 3600


def hours_since(iso_text):
    from datetime import datetime, timezone

    dt = _parse_iso(iso_text)
    if not dt:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return (datetime.now(timezone.utc) - dt).total_seconds() / 3600


def load_state():
    try:
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data, dict):
            raise ValueError("状态文件格式错误")
        data.setdefault("servers", {})
        return data
    except Exception:
        return {"servers": {}, "updated_at": None}


def save_state(state):
    from datetime import datetime, timezone

    state["updated_at"] = datetime.now(timezone.utc).isoformat()
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=2)


def run_renewals(p, proxy, due, servers):
    """在指定通道上执行续期；返回 (是否成功加载 Turnstile 环境, results)"""
    label = proxy or "直连"
    log(f"🚀 启动反检测内核浏览器（{label}）...")
    results = []
    browser = None
    try:
        browser, page = open_browser(p, proxy)
        attach_net_log(page)
        global LOGGED_IN
        LOGGED_IN = False
        if AUTH_SESSION and inject_supabase(page, AUTH_SESSION):
            LOGGED_IN = True
            log(f"✅ 通道 {label} 已就绪（Supabase 会话注入）")
        elif PASSWORD:
            if not login_with_password(page):
                log(f"⚠️ 通道 {label} 账号密码登录失败，切换下一个通道")
                return False, results
            LOGGED_IN = True
            log(f"✅ 通道 {label} 已就绪（账密登录）")
        else:
            log("⚠️ 未配置 PASSWORD，退回匿名 widget 取 token 模式")
            log("🌐 打开 coalbyte 页面...")
            page.goto(LOGIN_URL, wait_until="domcontentloaded", timeout=60000)
            handle_cloudflare(page, timeout=120)
            if not load_turnstile_api(page):
                log(f"⚠️ 通道 {label} 无法加载 Turnstile，切换下一个通道")
                return False, results
            log(f"✅ 通道 {label} 已就绪")
        for sid, old_due in due:
            ok, detail = renew_service(page, sid, old_due)
            if ok:
                new_due = detail.get("expiresAt")
                days = detail.get("renewalDays")
                servers[sid] = {
                    "last_renew_at": _now_iso(),
                    "expires_at": new_due,
                    "renewal_days": days,
                }
                results.append(("ok", sid, old_due, new_due))
                log(f"🎉 [{sid}] 续期成功，{days} 天，到期 {fmt_time(new_due)}")
            else:
                results.append(("fail", sid, old_due, detail))
                log(f"❌ [{sid}] 续期失败: {detail}")
        return any(r[0] == "ok" for r in results), results
    except Exception as e:
        log(f"❌ 通道 {label} 执行异常: {e}")
        return False, results
    finally:
        if browser:
            try:
                browser.close()
            except Exception:
                pass


def main():
    global AUTH_AT, AUTH_RT, AUTH_SESSION, EMAIL
    log(
        f"🔍 凭证检测: EMAIL={'已配置' if EMAIL else '未配置'}, "
        f"PASSWORD={'已配置' if PASSWORD else '未配置'}, "
        f"SERVER_IDS={','.join(SERVER_IDS) or '未配置'}, 间隔={RENEW_INTERVAL_HOURS}h"
    )
    if not EMAIL or not SERVER_IDS:
        log("❌ 缺少 EMAIL 或 SERVER_IDS")
        send_telegram_notification("❌ 续期失败：缺少 EMAIL 或 SERVER_IDS")
        return 1

    state = load_state()
    servers = state["servers"]

    if COOKIE_VALUE:
        AUTH_SESSION = supabase_refresh(COOKIE_VALUE)
        if AUTH_SESSION:
            AUTH_AT = AUTH_SESSION.get("access_token")
            AUTH_RT = AUTH_SESSION.get("refresh_token")
            if not EMAIL:
                EMAIL = (AUTH_SESSION.get("user") or {}).get("email") or ""
                if EMAIL:
                    log(f"📧 由 Supabase 会话取到邮箱: {mask_email(EMAIL)}")
    if not EMAIL:
        log("⚠️ 未配置 EMAIL，且 Supabase 会话取不到邮箱，API 预检将不可用")

    if IS_PROXY:
        log(f"⚙️ 浏览器使用代理: {PROXY_SERVER}")
    else:
        log("🌐 直连模式（未使用代理）")
    current_ip = get_current_ip()
    log(f"🎯 当前出口IP: {current_ip}")

    due = []
    for sid in SERVER_IDS:
        old_due, remaining = api_precheck(sid)
        left_h = hours_left(old_due)
        if left_h is not None:
            log(f"📆 [{sid}] 到期 {fmt_time(old_due)}，剩余 {left_h:.1f}h")
        else:
            log(f"📆 [{sid}] 未取到到期时间（remaining={remaining}），按状态文件门控")

        if api_can_renew(sid) is False and not DRY_RUN:
            log(f"⏭️ [{sid}] 平台未开放续期（canRenew=false），本轮跳过")
            continue

        record = servers.get(sid) or {}
        since = hours_since(record.get("last_renew_at"))
        if since is not None and since < RENEW_INTERVAL_HOURS and (left_h is None or left_h > 24):
            log(f"⏭️ [{sid}] 距上次续期 {since:.1f}h < {RENEW_INTERVAL_HOURS}h，本轮跳过")
            continue
        if left_h is not None and left_h <= 24:
            log(f"🔥 [{sid}] 距到期仅 {left_h:.1f}h，强制进入续期")
        else:
            log(f"➡️ [{sid}] 上次续期 {record.get('last_renew_at') or '无记录'}，进入续期")
        due.append((sid, old_due))

    if not due:
        log("⏳ 未到续期窗口，静默退出（不启动浏览器、不发 TG）")
        return 0

    if DRY_RUN:
        log(f"🧪 DRY_RUN：将对 {[s for s, _ in due]} 发起续期（不启动浏览器、不发 TG）")
        return 0

    results = []
    with sync_playwright() as p:
        for proxy in proxy_candidates():
            got_env, channel_results = run_renewals(p, proxy, due, servers)
            results.extend(channel_results)
            if got_env:
                break
    if not results:
        log("❌ 所有通道均未能加载 Turnstile")
        results.append(("fail", "-", "-", "所有通道均未能加载 Turnstile"))

    ok_list = [r for r in results if r[0] == "ok"]
    fail_list = [r for r in results if r[0] == "fail"]

    if AUTH_RT and AUTH_RT != COOKIE_VALUE:
        state["cookie_value"] = AUTH_RT
        log("🔁 refresh_token 已轮换并写入状态文件（请同步更新 COOKIE_VALUE secret）")

    if ok_list:
        try:
            save_state(state)
        except Exception as e:
            log(f"⚠️ 状态文件写入失败（下轮可能重复续期）: {e}")

    if not fail_list:
        status = "✅ 续期成功"
    elif ok_list:
        status = f"❌ 部分续期失败（成功 {len(ok_list)} / 失败 {len(fail_list)}）"
    else:
        status = "❌ 续期失败"

    first = results[0] if results else ("-", "-", "-", "-")
    old_due_s = fmt_time(first[2]) if first[2] not in ("-", None) else "-"
    new_due_s = fmt_time(first[3]) if first[0] == "ok" else "-"

    send_telegram_notification(status, old_due_s, new_due_s, current_ip)

    return 0 if not fail_list else 1


def _now_iso():
    from datetime import datetime, timezone

    return datetime.now(timezone.utc).isoformat()


if __name__ == "__main__":
    sys.exit(main())
