#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
CoalByte 免费服务器自动续期

基座：eooce/katabump-renew（SeleniumBase uc 模式 + Cloudflare/Turnstile 过盾 + xdotool）
差异：coalbyte 的续期入口是详情页 "Renew Server" → 弹窗内 Turnstile 人机验证
      → "Confirm Renewal"；页面还有 "Platform Under Active Development" 公告弹窗需要先关掉。
"""

import json
import os
import re
import sys
import time
import subprocess
from datetime import datetime

import requests

# Windows 控制台默认 GBK，emoji 会抛 UnicodeEncodeError，统一降级为替换而不是崩
for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(errors="replace")
    except Exception:
        pass

# 从环境变量获取账号密码和 TG 配置
EMAIL        = (os.environ.get("COAL_EMAIL") or os.environ.get("EMAIL") or "").strip()
PASSWORD     = (os.environ.get("COAL_PASSWORD") or os.environ.get("PASSWORD") or "").strip()
TG_CHAT_ID   = (os.environ.get("TG_CHAT_ID") or "").strip()
TG_BOT_TOKEN = (os.environ.get("TG_BOT_TOKEN") or "").strip()

BASE_URL  = (os.environ.get("COAL_BASE_URL") or "https://coalbyte.com").rstrip("/")
LOGIN_URL = f"{BASE_URL}/en/login"

# 服务器详情页：优先 COAL_SERVER_URL，其次由 COAL_SERVER_ID 拼装
SERVER_URL = (os.environ.get("COAL_SERVER_URL") or "").strip()
if not SERVER_URL:
    _sid = (os.environ.get("COAL_SERVER_ID") or os.environ.get("SERVER_IDS") or "").split(",")[0].strip()
    SERVER_URL = (
        f"{BASE_URL}/en/dashboard/server?id={_sid}" if _sid
        else f"{BASE_URL}/en/dashboard"
    )


#  Telegram 推送模块
def send_tg_message(status_icon, status_text, time_left=""):
    if not TG_BOT_TOKEN or not TG_CHAT_ID:
        print("ℹ️ 未配置 TG_BOT_TOKEN 或 TG_CHAT_ID，跳过 Telegram 推送。")
        return

    local_time = time.gmtime(time.time() + 8 * 3600)
    current_time_str = time.strftime("%Y-%m-%d %H:%M:%S", local_time)

    if '@' in EMAIL:
        name, domain = EMAIL.split('@', 1)
        if len(name) > 4:
            masked_email = f"{name[:2]}****{name[-2:]}@{domain}"
        else:
            masked_email = f"{name}@{domain}"
    else:
        masked_email = (EMAIL[:2] + '****') if EMAIL else "未知"

    text = (
        f"🪨 coalbyte 续期通知\n\n"
        f"{status_icon} {status_text}\n"
        f"👤 续期账户: {masked_email}\n"
        f"⏱️ 续期时间: {current_time_str}"
    )
    if time_left:
        text += f"\n📄 页面提示: {time_left}"

    url = f"https://api.telegram.org/bot{TG_BOT_TOKEN}/sendMessage"
    payload = {"chat_id": TG_CHAT_ID, "text": text}

    try:
        r = requests.post(url, json=payload, timeout=10)
        if r.status_code == 200:
            print("📩 Telegram 通知发送成功！")
        else:
            print(f"⚠️ Telegram 通知发送失败: {r.text}")
    except Exception as e:
        print(f"⚠️ Telegram 通知发送异常: {e}")


#  页面注入脚本
_EXPAND_JS = """
(function() {
    var ts = document.querySelector('input[name="cf-turnstile-response"]');
    if (!ts) return 'no-turnstile';
    var el = ts;
    for (var i = 0; i < 20; i++) {
        el = el.parentElement;
        if (!el) break;
        var s = window.getComputedStyle(el);
        if (s.overflow === 'hidden' || s.overflowX === 'hidden' || s.overflowY === 'hidden')
            el.style.overflow = 'visible';
        el.style.minWidth = 'max-content';
    }
    document.querySelectorAll('iframe').forEach(function(f){
        if (f.src && f.src.includes('challenges.cloudflare.com')) {
            f.style.width = '300px'; f.style.height = '65px';
            f.style.minWidth = '300px';
            f.style.visibility = 'visible'; f.style.opacity = '1';
        }
    });
    return 'done';
})()
"""

_EXISTS_JS = """
(function(){
    return document.querySelector('input[name="cf-turnstile-response"]') !== null;
})()
"""

_SOLVED_JS = """
(function(){
    var i = document.querySelector('input[name="cf-turnstile-response"]');
    return !!(i && i.value && i.value.length > 20);
})()
"""

# 关掉 CoalByte 的 "Platform Under Active Development" 公告弹窗
_DISMISS_NOTICE_JS = """
(function(){
    var buttons = document.querySelectorAll('button');
    for (var i = 0; i < buttons.length; i++) {
        var t = (buttons[i].innerText || '').trim().toUpperCase();
        if (t === 'GOT IT, CONTINUE') { buttons[i].click(); return 'clicked'; }
    }
    var divs = document.querySelectorAll('div');
    for (var j = 0; j < divs.length; j++) {
        if ((divs[j].innerText || '').indexOf('Under Active Development') >= 0) {
            var b = divs[j].querySelector('button');
            if (b) { b.click(); return 'clicked-x'; }
        }
    }
    return 'none';
})()
"""

# 点击 Renew Server / Confirm Renewal 的通用弹药
_CLICK_BY_TEXT_JS = """
(function(label){
    var btns = document.querySelectorAll('button,a');
    for (var i = 0; i < btns.length; i++) {
        var t = (btns[i].innerText || '').trim();
        if (t.indexOf(label) >= 0) {
            btns[i].scrollIntoView({block:'center'});
            btns[i].click();
            return 'clicked:' + t;
        }
    }
    return 'notfound:' + label;
})('%s')
"""

# 读取页面提示（Bootstrap alert / toast）
_PAGE_MSG_JS = """
(function(){
    var out = [];
    var sels = ['div.alert', '[role="alert"]', '.toast', '.swal2-html-container'];
    for (var i = 0; i < sels.length; i++) {
        var els = document.querySelectorAll(sels[i]);
        for (var j = 0; j < els.length; j++) {
            var t = (els[j].innerText || '').trim();
            if (t) out.push(t);
        }
    }
    return out.join(' | ').slice(0, 500);
})()
"""


#  底层输入工具
def js_fill_input(sb, selector: str, text: str):
    safe_text = text.replace('\\', '\\\\').replace('"', '\\"')
    sb.execute_script(f"""
    (function(){{
        var el = document.querySelector('{selector}');
        if (!el) return;
        var nativeInputValueSetter = Object.getOwnPropertyDescriptor(window.HTMLInputElement.prototype, "value").set;
        if (nativeInputValueSetter) {{
            nativeInputValueSetter.call(el, "{safe_text}");
        }} else {{
            el.value = "{safe_text}";
        }}
        el.dispatchEvent(new Event('input', {{ bubbles: true }}));
        el.dispatchEvent(new Event('change', {{ bubbles: true }}));
    }})()
    """)


def _activate_window():
    for cls in ["chrome", "chromium", "Chromium", "Chrome", "google-chrome"]:
        try:
            r = subprocess.run(["xdotool", "search", "--onlyvisible", "--class", cls], capture_output=True, text=True, timeout=3)
            wids = [w for w in r.stdout.strip().split("\n") if w.strip()]
            if wids:
                subprocess.run(["xdotool", "windowactivate", "--sync", wids[0]], timeout=3, stderr=subprocess.DEVNULL)
                time.sleep(0.2)
                return
        except Exception:
            pass
    try:
        subprocess.run(["xdotool", "getactivewindow", "windowactivate"], timeout=3, stderr=subprocess.DEVNULL)
    except Exception:
        pass


#  人机验证处理（使用 SeleniumBase 内置 uc_gui_click_captcha）
def handle_turnstile(sb) -> bool:
    print("🔍 处理 Cloudflare Turnstile 验证...")
    time.sleep(2)
    _install_ad_guard(sb)

    if sb.execute_script(_SOLVED_JS):
        print("✅ 已静默通过")
        return True

    for _ in range(3):
        try: sb.execute_script(_EXPAND_JS)
        except Exception: pass
        time.sleep(0.5)

    for attempt in range(6):
        _install_ad_guard(sb)
        if sb.execute_script(_SOLVED_JS):
            print(f"✅ Turnstile 通过（第 {attempt} 次尝试）")
            return True

        # 真实鼠标点击前，先确认落点没有被广告层接收
        try:
            info = sb.execute_script(_TURNSTILE_POINT_JS) or {}
        except Exception as e:
            info = {"ok": False, "reason": f"point-check-error:{e}"}
        if not info.get("ok"):
            reason = str(info.get("reason") or "")
            if reason == "no-turnstile":
                print("🧹 未定位到 Turnstile 框，清理广告覆盖层")
                try:
                    print(f"   清理结果: {sb.execute_script(_CLEAR_OVERLAY_JS)}")
                except Exception as e:
                    print(f"   ⚠️ 清理失败: {e}")
            else:
                print(f"🧹 验证框被遮挡: {reason}")
                try:
                    res = sb.execute_script(
                        _UNBLOCK_TURNSTILE_JS % (int(info.get("x") or 0), int(info.get("y") or 0))
                    )
                    print(f"   清理结果: {res}")
                except Exception as e:
                    print(f"   ⚠️ 清理失败: {e}")
                time.sleep(0.6)
                try:
                    again = sb.execute_script(_TURNSTILE_POINT_JS) or {}
                    print(f"   复查: ok={again.get('ok')} {again.get('reason', '')}")
                except Exception:
                    pass

        print(f"🖱️ 第 {attempt + 1} 次调用 uc_gui_click_captcha...")
        try:
            _activate_window()
            sb.uc_gui_click_captcha()
        except Exception as e:
            print(f"⚠️ uc_gui_click_captcha 调用异常: {e}")

        _close_extra_pages(sb)

        for _ in range(16):
            time.sleep(0.5)
            if sb.execute_script(_SOLVED_JS):
                print(f"✅ Turnstile 通过（第 {attempt + 1} 次尝试）")
                return True

        print(f"⚠️ 第 {attempt + 1} 次未通过，重试...")

    print("❌ Turnstile 6 次均失败")
    return False


#  账户登录
def login(sb) -> bool:
    print(f"🌐 打开登录页面: {LOGIN_URL}")
    sb.uc_open_with_reconnect(LOGIN_URL, reconnect_time=8)
    time.sleep(8)

    print("⏳ 等待 Cloudflare 验证通过...")
    cf_passed = False
    for i in range(30):
        page_src = (sb.get_page_source() or "").lower()
        if 'type="email"' in page_src or "type='email'" in page_src:
            cf_passed = True
            print(f"✅ Cloudflare 验证已通过（{i+1}s）")
            break
        time.sleep(1)
    if not cf_passed:
        print("⚠️ Cloudflare 验证可能未通过，继续尝试...")

    try:
        sb.wait_for_element('input[type="email"]', timeout=15)
    except Exception:
        print("❌ 页面未加载出登录表单")
        print(f"  当前 URL: {sb.get_current_url()}")
        print(f"  当前标题: {sb.get_title() or ''}")
        sb.save_screenshot("login_load_fail.png")
        return False

    try:
        sb.execute_script(_DISMISS_NOTICE_JS)
        time.sleep(1)
    except Exception:
        pass

    print("📧 填写邮箱...")
    js_fill_input(sb, 'input[type="email"]', EMAIL)
    time.sleep(1)

    print("🔑 填写密码...")
    js_fill_input(sb, 'input[type="password"]', PASSWORD)
    time.sleep(3)

    print("⏳ 等待 Turnstile 验证框出现...")
    ts_found = False
    for i in range(10):
        if sb.execute_script(_EXISTS_JS):
            ts_found = True
            print(f"✅ 检测到 Turnstile（{i+1}s）")
            break
        time.sleep(1)

    if ts_found:
        if not handle_turnstile(sb):
            print("❌ 登录界面的 Turnstile 验证失败")
            sb.save_screenshot("login_turnstile_fail.png")
            return False
    else:
        print("ℹ️ 未检测到 Turnstile")

    print("🖱️ 提交登录表单...")
    try:
        sb.execute_script("""
            (function(){
                var b = document.querySelector('button[type="submit"]')
                     || document.querySelector('form button');
                if (b) { b.click(); return; }
            })()
        """)
    except Exception:
        pass
    try:
        sb.press_keys('input[type="password"]', '\n')
    except Exception:
        pass

    print("⏳ 等待登录跳转...")
    for _ in range(15):
        time.sleep(1)
        cur_url = sb.get_current_url().split('?')[0].lower()
        if "/dashboard" in cur_url and "/login" not in cur_url:
            break

    cur_url = sb.get_current_url().split('?')[0].lower()
    if "/dashboard" in cur_url and "/login" not in cur_url:
        print(f"✅ 登录成功！(URL: {sb.get_current_url()})")
        return True

    print(f"❌ 登录失败，页面未跳转到 dashboard。(URL: {sb.get_current_url()}, Title: {sb.get_title() or ''})")
    sb.save_screenshot("login_failed.png")
    return False


# ===== 自动续期流程 =====

def _dismiss_notice(sb):
    try:
        res = sb.execute_script(_DISMISS_NOTICE_JS)
        if res == "none":
            print("ℹ️ 未发现公告弹窗")
        else:
            print("🪧 已关闭公告弹窗")
            time.sleep(1.5)
            sb.execute_script(_DISMISS_NOTICE_JS)
    except Exception as e:
        print(f"⚠️ 关闭公告弹窗失败: {e}")


_RENEW_PRESENT_JS = """
(function(){
    var bs = document.querySelectorAll('button');
    for (var i = 0; i < bs.length; i++) {
        if (((bs[i].innerText || '') + (bs[i].getAttribute('aria-label') || '')).indexOf('Renew Server') >= 0)
            return true;
    }
    return false;
})()
"""


def _has_renew_button(sb) -> bool:
    try:
        return bool(sb.execute_script(_RENEW_PRESENT_JS))
    except Exception:
        return False


def _prepare_page(sb, url: str) -> bool:
    sb.uc_open_with_reconnect(url, reconnect_time=6)
    time.sleep(6)
    if "/login" in (sb.get_current_url() or "").lower():
        print("❌ 会话失效，被踢回登录页")
        sb.save_screenshot("server_page_login_redirect.png")
        return False
    _dismiss_notice(sb)
    try:
        sb.execute_script(_NO_POPUP_JS)
    except Exception:
        pass
    for _ in range(2):
        _close_extra_pages(sb)
        try:
            removed = sb.execute_script(_PURGE_ADS_JS) or 0
        except Exception:
            removed = 0
        if removed:
            print(f"🧹 首屏清理：移除 {removed} 个广告遮挡")
        time.sleep(1)
    print(f"📄 当前页面: {sb.get_current_url()}")
    return True


def _goto_server_page(sb) -> bool:
    sid = _server_id()
    candidates = [SERVER_URL]
    if sid:
        for tab in ("overview", "general", "info"):
            u = f"{BASE_URL}/en/dashboard/server?id={sid}&tab={tab}"
            if u not in candidates:
                candidates.append(u)
    if sid:
        candidates.append(f"{BASE_URL}/en/dashboard")

    for idx, url in enumerate(candidates, 1):
        print(f"🖥️  第 {idx}/{len(candidates)} 次尝试打开: {url}")
        if not _prepare_page(sb, url):
            return False

        if _has_renew_button(sb):
            print("✅ 页面上找到 Renew Server 按钮")
            return True

        if _switch_to_overview(sb).startswith("clicked") and _has_renew_button(sb):
            print("✅ 切换标签后找到 Renew Server 按钮")
            return True

        if url.endswith("/en/dashboard"):
            # 从服务器列表进详情页
            try:
                res = sb.execute_script("""
                (function(){
                    var a = document.querySelector('a[href*="/dashboard/server?id="]');
                    if (!a) return 'no-link';
                    a.scrollIntoView({block:'center'});
                    a.click();
                    return 'clicked:' + a.getAttribute('href');
                })()
                """)
                print(f"🖱️ 列表页点击服务器: {res}")
                time.sleep(6)
                if _has_renew_button(sb):
                    print("✅ 从列表进入详情页后找到 Renew Server 按钮")
                    return True
            except Exception as e:
                print(f"⚠️ 列表页点击失败: {e}")

        _dump_buttons(sb, f"第{idx}次尝试")

    print("❌ 所有入口尝试完毕，仍未找到 Renew Server 按钮")
    sb.save_screenshot("server_page_no_renew.png")
    return False


_NO_POPUP_JS = """
(function(){
    try {
        window.open = function(){ return null; };
        document.addEventListener('click', function(e){
            var a = e.target && e.target.closest ? e.target.closest('a[target="_blank"]') : null;
            if (a && a.href && !/coalbyte\\.com/.test(a.href)) { e.preventDefault(); }
        }, true);
    } catch (err) {}
    return 'ok';
})()
"""

_MODAL_CONFIRM_JS = """
(function(){
    var modal = document.querySelector('div.fixed.inset-0');
    var scope = modal || document;
    var btns = scope.querySelectorAll('button');
    var best = null;
    for (var i = 0; i < btns.length; i++) {
        var t = (btns[i].innerText || '').trim();
        if (t.toLowerCase().indexOf('confirm') >= 0) { best = btns[i]; }
    }
    if (!best && modal) {
        var arr = modal.querySelectorAll('button');
        if (arr.length) best = arr[arr.length - 1];
    }
    if (!best) return 'notfound';
    if (best.disabled) return 'disabled';
    best.scrollIntoView({block:'center'});
    best.click();
    return 'clicked:' + ((best.innerText || '').trim().slice(0, 30));
})()
"""

_FETCH_RENEWAL_JS = """
(function(){
    var sid = %s, email = %s;
    try {
        var xhr = new XMLHttpRequest();
        xhr.open('GET', '/api/pelican/server?id=' + encodeURIComponent(sid) +
                        '&email=' + encodeURIComponent(email), false);
        xhr.send(null);
        if (xhr.status < 200 || xhr.status >= 300) return 'ERR:HTTP' + xhr.status;
        var d = JSON.parse(xhr.responseText);
        var r = d && d.renewal ? d.renewal : d;
        return 'OK:' + JSON.stringify(r);
    } catch (e) {
        return 'ERR:' + e;
    }
})()"""


_PURGE_ADS_JS = """
(function(){
    var vw = innerWidth, vh = innerHeight;
    var keep = /confirm|renew server|renewal|human verification/i;
    var ads = [];

    document.querySelectorAll('iframe').forEach(function(f){
        var s = (f.src || '').toLowerCase();
        if (!s || s.indexOf('about:blank') === 0) return;
        if (/coalbyte\\.com|challenges\\.cloudflare\\.com|supabase|recaptcha|turnstile/.test(s)) return;
        ads.push(f);
    });

    var nodes = document.querySelectorAll('div,section,aside,inset');
    for (var i = 0; i < nodes.length; i++) {
        var el = nodes[i];
        if (!el.parentNode) continue;
        var r = el.getBoundingClientRect();
        var area = Math.max(0, r.width) * Math.max(0, r.height);
        if (area < vw * vh * 0.45) continue;
        var cs = getComputedStyle(el);
        if (cs.position !== 'fixed' && cs.position !== 'absolute') continue;
        if (keep.test(el.innerText || '')) continue;
        if (el.querySelector('main') || el.querySelector('button')) continue;
        if (el.id === '__next' || el.id === '__next-root') continue;
        ads.push(el);
    }

    var removed = 0;
    for (var j = 0; j < ads.length; j++) {
        try {
            if (ads[j].parentNode) { ads[j].parentNode.removeChild(ads[j]); removed++; }
        } catch (e) {}
    }

    document.querySelectorAll('div').forEach(function(el){
        var r = el.getBoundingClientRect();
        if (r.width * r.height < vw * vh * 0.85) return;
        var cs = getComputedStyle(el);
        if (cs.position !== 'fixed') return;
        if (keep.test(el.innerText || '')) return;
        el.style.pointerEvents = 'none';
        el.style.zIndex = '-1';
    });
    document.documentElement.style.overflow = '';
    document.body.style.overflow = '';
    return removed;
})()
"""

# 广告外链清扫：防止 <a href="广告"> 吞掉真实鼠标点击
_AD_GUARD_JS = """
(function(){
    var host = location.hostname;
    function isExternal(a){
        var h = a.getAttribute('href') || '';
        if (!h) return false;
        if (h.charAt(0) === '#') return false;
        if (h.indexOf('javascript:') === 0) return false;
        if (h.indexOf(host) >= 0) return false;
        return /^https?:/i.test(h) || h.indexOf('//') === 0;
    }
    function sweep(){
        var n = 0;
        document.querySelectorAll('a[href]').forEach(function(a){
            if (isExternal(a)) {
                a.removeAttribute('href');
                a.style.pointerEvents = 'none';
                n++;
            }
        });
        return n;
    }
    if (!window.__adGuardClick) {
        window.__adGuardClick = true;
        sweep();
        document.addEventListener('click', function(e){
            var a = e.target && e.target.closest ? e.target.closest('a[href]') : null;
            if (a && isExternal(a)) {
                e.preventDefault();
                e.stopPropagation();
            }
        }, true);
    }
    if (!window.__adGuardTimer) {
        window.__adGuardTimer = setInterval(sweep, 400);
    }
    if (!window.__adGuardObserver) {
        try {
            window.__adGuardObserver = new MutationObserver(sweep);
            window.__adGuardObserver.observe(document.documentElement, {childList: true, subtree: true});
        } catch (e) {}
    }
    return 'guard-ok';
})()
"""


# 找不到 Turnstile iframe 时的兜底：关掉广告覆盖层的指针事件
_CLEAR_OVERLAY_JS = """
(function(){
    var host = location.hostname;
    var keep = /confirm|renew server|renewal|human verification|turnstile/i;
    var cleared = [];
    function isExternal(a){
        var h = a.getAttribute('href') || '';
        if (!h) return false;
        if (h.charAt(0) === '#' || h.indexOf('javascript:') === 0) return false;
        if (h.indexOf(host) >= 0) return false;
        return /^https?:/i.test(h) || h.indexOf('//') === 0;
    }
    var nodes = document.querySelectorAll('a,div,inset,section,aside');
    for (var i = 0; i < nodes.length; i++) {
        var el = nodes[i];
        if (!el.parentNode) continue;
        var cs = getComputedStyle(el);
        if (cs.position !== 'fixed' && cs.position !== 'absolute') continue;
        if (cs.pointerEvents === 'none') continue;
        if (parseFloat(cs.opacity) === 0) continue;
        var ext = (el.tagName === 'A') && isExternal(el);
        var cls = String(el.className || '') + ' ' + String(el.id || '');
        if (!ext && !/ad|banner|overlay|popup|popunder|sponsor/i.test(cls)) continue;
        if (keep.test(el.innerText || '')) continue;
        try {
            el.style.pointerEvents = 'none';
            el.style.zIndex = '-1';
        } catch (e) {}
        cleared.push(el.tagName + '.' + String(el.className || '').slice(0, 30));
    }
    return cleared.slice(0, 8).join(',') || 'none';
})()
"""


def _install_ad_guard(sb):
    try:
        sb.execute_script(_AD_GUARD_JS)
    except Exception as e:
        print(f"⚠️ 广告拦截注入失败: {e}")


_POINT_CHECK_JS = """
(function(label){
    var btns = document.querySelectorAll('button');
    var b = null;
    for (var i = 0; i < btns.length; i++) {
        var t = (btns[i].innerText || '').trim();
        if (t && t.indexOf(label) >= 0) { b = btns[i]; break; }
    }
    if (!b) return {ok: false, reason: 'button-not-found'};
    try { b.scrollIntoView({block: 'center', inline: 'center'}); } catch (e) {}
    var r = b.getBoundingClientRect();
    if (r.width <= 0 || r.height <= 0) return {ok: false, reason: 'zero-size'};
    var x = Math.round(r.left + r.width / 2);
    var y = Math.round(r.top + r.height / 2);
    if (x < 0 || y < 0 || x > innerWidth || y > innerHeight)
        return {ok: false, reason: 'out-of-viewport', x: x, y: y};
    var top = document.elementFromPoint(x, y);
    if (!top) return {ok: false, reason: 'nothing-at-point', x: x, y: y};
    var ok = (top === b) || b.contains(top) ||
             (top.closest && top.closest('button') === b);
    if (ok) return {ok: true, x: x, y: y};
    var desc = top.tagName + '.' + String(top.className || '').slice(0, 50);
    return {ok: false, reason: 'blocked-by:' + desc, x: x, y: y};
})('%s')
"""

_CLICK_AT_POINT_JS = """
(function(){
    var x = %d, y = %d;
    var el = document.elementFromPoint(x, y);
    if (!el) return 'no-element';
    var btn = el.closest ? el.closest('button') : null;
    if (!btn) return 'no-button-at-point';
    // 按钮可能被 <a href="广告"> 包住，click 会冒泡触发导航
    var cur = btn;
    for (var i = 0; i < 8 && cur; i++) {
        if (cur.tagName === 'A') {
            cur.removeAttribute('href');
            cur.style.pointerEvents = 'none';
        }
        cur = cur.parentElement;
    }
    btn.click();
    return 'clicked:' + ((btn.innerText || '').trim().slice(0, 30));
})()"""


_REMOVE_BLOCKER_JS = """
(function(){
    var x = %d, y = %d;
    var el = document.elementFromPoint(x, y);
    if (!el) return 'none';
    var cur = el, target = null;
    for (var i = 0; i < 8 && cur; i++) {
        var cs = getComputedStyle(cur);
        if (cs.position === 'fixed' || cs.position === 'absolute') { target = cur; break; }
        cur = cur.parentElement;
    }
    if (!target) target = el;
    var txt = target.innerText || '';
    if (/confirm|renew server|renewal|human verification/i.test(txt)) return 'protected';
    var desc = target.tagName + '.' + String(target.className || '').slice(0, 40);
    try {
        if (target.parentNode) { target.parentNode.removeChild(target); return 'removed:' + desc; }
    } catch (e) {}
    return 'fail';
})()"""


# Turnstile 落点检测：iframe 中心点被谁接收
_TURNSTILE_POINT_JS = """
(function(){
    function visible(el){
        if (!el) return false;
        var cs = getComputedStyle(el);
        if (cs.display === 'none' || cs.visibility === 'hidden' || parseFloat(cs.opacity) === 0) return false;
        var r = el.getBoundingClientRect();
        return r.width >= 5 && r.height >= 5;
    }
    var target = null, kind = '';
    var frames = document.querySelectorAll('iframe');
    for (var i = 0; i < frames.length; i++) {
        var s = (frames[i].src || '').toLowerCase();
        if (s.indexOf('challenges.cloudflare.com') >= 0 ||
            s.indexOf('turnstile') >= 0 || s.indexOf('recaptcha') >= 0) {
            if (visible(frames[i])) { target = frames[i]; kind = 'iframe'; break; }
        }
    }
    if (!target) {
        var inp = document.querySelector('input[name="cf-turnstile-response"]');
        if (inp) {
            var box = inp.closest('form') || inp.parentElement;
            if (visible(box)) { target = box; kind = 'field-container'; }
        }
    }
    if (!target) return {ok: false, reason: 'no-turnstile'};
    var r = target.getBoundingClientRect();
    var cx = Math.round(r.left + r.width / 2);
    var cy = Math.round(r.top + r.height / 2);
    var top = document.elementFromPoint(cx, cy);
    if (!top) return {ok: false, reason: 'nothing-at-point', x: cx, y: cy, kind: kind};
    if (top === target || target.contains(top)) return {ok: true, x: cx, y: cy, kind: kind};
    var desc = top.tagName + '.' + String(top.className || '').slice(0, 40);
    return {ok: false, reason: 'blocked-by:' + desc, x: cx, y: cy, kind: kind};
})()
"""


# 按落点清理覆盖层：只禁用指针事件、不删节点，并把 Turnstile 抬到最上层
_UNBLOCK_TURNSTILE_JS = """
(function(){
    var x = %d, y = %d;
    var top = document.elementFromPoint(x, y);
    if (!top) return 'none';

    var link = null, overlay = null, el = top;
    for (var i = 0; i < 10 && el && el !== document.body; i++) {
        if (el.tagName === 'A') link = el;
        var cs = getComputedStyle(el);
        if (!overlay && (cs.position === 'fixed' || cs.position === 'absolute')) overlay = el;
        el = el.parentElement;
    }
    var desc = top.tagName + '.' + String(top.className || '').slice(0, 40);
    if (overlay) {
        overlay.style.pointerEvents = 'none';
        overlay.style.zIndex = '-1';
        desc = 'overlay:' + overlay.tagName + '.' + String(overlay.className || '').slice(0, 30);
    } else {
        top.style.pointerEvents = 'none';
    }
    if (link) {
        link.removeAttribute('href');
        link.style.pointerEvents = 'none';
    }

    var frames = document.querySelectorAll('iframe');
    for (var j = 0; j < frames.length; j++) {
        var s = (frames[j].src || '').toLowerCase();
        if (s.indexOf('challenges.cloudflare.com') >= 0 ||
            s.indexOf('turnstile') >= 0 || s.indexOf('recaptcha') >= 0) {
            frames[j].style.position = 'relative';
            frames[j].style.zIndex = '2147483646';
            frames[j].style.pointerEvents = 'auto';
            frames[j].style.visibility = 'visible';
            frames[j].style.opacity = '1';
        }
    }
    return 'cleared:' + desc;
})()
"""


_SWITCH_OVERVIEW_JS = """
(function(){
    var labels = ['overview', 'general', 'summary'];
    var nodes = document.querySelectorAll('a,button,[role="tab"]');
    for (var i = 0; i < nodes.length; i++) {
        var t = (nodes[i].innerText || '').trim().toLowerCase();
        if (!t || t.length > 24) continue;
        for (var j = 0; j < labels.length; j++) {
            if (t.indexOf(labels[j]) >= 0) {
                nodes[i].scrollIntoView({block: 'center'});
                nodes[i].click();
                return 'clicked:' + t;
            }
        }
    }
    return 'no-tab';
})()
"""


def _switch_to_overview(sb) -> str:
    try:
        res = sb.execute_script(_SWITCH_OVERVIEW_JS)
        print(f"🗂️ 切换标签: {res}")
        if isinstance(res, str) and res.startswith("clicked"):
            time.sleep(3)
        return res
    except Exception as e:
        print(f"⚠️ 切换标签失败: {e}")
        return "error"


def _dump_buttons(sb, tag=""):
    try:
        info = sb.execute_script("""
        (function(){
            var bs = document.querySelectorAll('button');
            var texts = [];
            for (var i = 0; i < bs.length && i < 40; i++)
                texts.push((bs[i].innerText || '').trim().replace(/\\s+/g, ' ').slice(0, 30));
            var body = (document.body.innerText || '').replace(/\\s+/g, ' ');
            return {
                url: location.href,
                buttons: bs.length,
                texts: texts,
                has_renew: body.indexOf('Renew') >= 0,
                snippet: body.slice(0, 300),
                scrollY: Math.round(window.scrollY),
                docH: document.body.scrollHeight
            };
        })()
        """) or {}
        print(f"🔍 诊断[{tag}] url={info.get('url')} buttons={info.get('buttons')} "
              f"scrollY={info.get('scrollY')}/{info.get('docH')} 含Renew={info.get('has_renew')}")
        print(f"   正文: {str(info.get('snippet'))[:220]}")
        print(f"   按钮: {info.get('texts')}")
    except Exception as e:
        print(f"⚠️ 诊断失败: {e}")


def _ensure_clickable(sb, label: str, tries: int = 20) -> bool:
    """反复清广告遮挡，直到元素中心点 elementFromPoint 命中该按钮本身"""
    last = {}
    missing = 0
    for i in range(tries):
        _close_extra_pages(sb)
        _install_ad_guard(sb)
        try:
            removed = sb.execute_script(_PURGE_ADS_JS) or 0
        except Exception as e:
            removed = 0
            print(f"⚠️ 清理遮挡异常: {e}")
        if removed:
            print(f"🧹 第 {i+1} 轮：移除 {removed} 个广告遮挡")
        try:
            last = sb.execute_script(_POINT_CHECK_JS % label) or {}
        except Exception as e:
            last = {"ok": False, "reason": f"point-check-error:{e}"}
        if last.get("ok"):
            print(f"✅ 已确认「{label}」中心点无遮挡、可点击 (x={last.get('x')}, y={last.get('y')})")
            return True
        reason = str(last.get("reason") or "")
        print(f"⏳ 第 {i+1} 轮：「{label}」仍不可点 —— {reason}")
        if reason == "button-not-found":
            missing += 1
            if missing >= 4:
                print(f"❌ 连续 {missing} 轮页面上没有「{label}」按钮，提前退出")
                return False
        else:
            missing = 0
        if reason.startswith("blocked-by") and last.get("x") is not None:
            try:
                res = sb.execute_script(
                    _REMOVE_BLOCKER_JS % (int(last.get("x")), int(last.get("y")))
                )
                print(f"🧨 定点清除遮挡: {res}")
            except Exception as e:
                print(f"⚠️ 定点清除失败: {e}")
        time.sleep(1.5)
    safe = re.sub(r"[^0-9A-Za-z]+", "_", label)
    sb.save_screenshot(f"blocked_{safe}.png")
    print(f"❌ {tries} 轮清理后「{label}」仍被遮挡，已截图 blocked_{safe}.png")
    return False


def _server_id() -> str:
    m = re.search(r"[?&]id=([0-9a-zA-Z_-]+)", SERVER_URL or "")
    if m:
        return m.group(1)
    return (os.environ.get("COAL_SERVER_ID") or "").split(",")[0].strip()


def _normalize_renewal(data):
    """接口返回 {"success":true,"server":{...}}：摊平一层并统一字段名"""
    if not isinstance(data, dict):
        return data
    src = data.get("server") if isinstance(data.get("server"), dict) else data
    out = dict(src)
    # 顶层字段优先，嵌套的 renewal 只补缺
    for raw_key, norm_key in (
        ("can_renew", "canRenew"),
        ("expires_at", "expiresAt"),
        ("expires", "expiresAt"),
        ("due_at", "expiresAt"),
    ):
        if norm_key not in out and raw_key in out:
            out[norm_key] = out[raw_key]
    inner = src.get("renewal")
    if isinstance(inner, dict):
        normalized = {}
        for raw_key, norm_key in (
            ("can_renew", "canRenew"),
            ("expires_at", "expiresAt"),
            ("expires", "expiresAt"),
            ("due_at", "expiresAt"),
        ):
            if norm_key in inner:
                normalized[norm_key] = inner[norm_key]
            elif raw_key in inner:
                normalized[norm_key] = inner[raw_key]
        for k, v in list(inner.items()) + list(normalized.items()):
            out.setdefault(k, v)
    return out


def _fetch_renewal(sb):
    """同源 fetch /api/pelican/server 拿 renewal 字段（免鉴权，用于硬校验）"""
    sid = _server_id()
    if not sid:
        return None
    raw = None
    for attempt in range(3):
        try:
            script = _FETCH_RENEWAL_JS % (json.dumps(sid), json.dumps(EMAIL or ""))
            raw = sb.execute_script(script)
            break
        except Exception as e:
            print(f"⚠️ 读取 renewal 失败（第 {attempt+1} 次）: {e}")
            time.sleep(2)
    if not raw:
        return None
    raw = str(raw)
    if not raw.startswith("OK:"):
        print(f"⚠️ 读取 renewal 失败: {raw[:200]}")
        return None
    print(f"🔎 renewal 原始返回: {raw[3:][:300]}")
    try:
        return _normalize_renewal(json.loads(raw[3:]))
    except Exception as e:
        print(f"⚠️ 解析 renewal 失败: {e}")
        return None


def _close_extra_pages(sb) -> int:
    """Renew 按钮会带出 popunder 广告页（uplcm.com / ay267.com 等），关掉并切回主窗口"""
    closed = 0
    try:
        handles = sb.driver.window_handles
    except Exception:
        return 0
    if len(handles) <= 1:
        return 0
    main = handles[0]
    for h in handles[1:]:
        try:
            sb.driver.switch_to.window(h)
            sb.driver.close()
            closed += 1
        except Exception:
            pass
    try:
        sb.driver.switch_to.window(main)
    except Exception:
        pass
    if closed:
        print(f"🧹 已关闭 {closed} 个广告弹窗标签页")
    return closed


def _click_verified(sb, label: str, tries: int = 8) -> bool:
    """先清遮挡并确认 elementFromPoint 命中按钮，再按坐标直点（绕过任何覆盖层）"""
    for _ in range(3):
        if not _ensure_clickable(sb, label, tries=tries):
            time.sleep(2)
            continue
        try:
            info = sb.execute_script(_POINT_CHECK_JS % label) or {}
            res = sb.execute_script(
                _CLICK_AT_POINT_JS % (int(info.get("x") or 0), int(info.get("y") or 0))
            )
            print(f"🖱️ 坐标点击结果: {res}")
            if isinstance(res, str) and res.startswith("clicked"):
                return True
        except Exception as e:
            print(f"⚠️ 坐标点击异常: {e}")
        time.sleep(2)
    return False


def _open_renew_modal(sb):
    """点 Renew Server (5 Days)：可能弹确认框，也可能直接触发页面内 Turnstile。
    返回 'modal' / 'direct' / None"""
    print("\n🔄 查找 Renew Server 按钮...")
    try:
        sb.execute_script(_NO_POPUP_JS)
        sb.execute_script("window.scrollTo(0, 0);")
    except Exception:
        pass
    time.sleep(2)

    if not _click_verified(sb, "Renew Server"):
        _dump_buttons(sb, "首轮未找到")
        print("🔄 回退：切换标签 / 重新加载详情页后重试")
        try:
            _switch_to_overview(sb)
            if not _click_verified(sb, "Renew Server", tries=4):
                sb.uc_open_with_reconnect(SERVER_URL, reconnect_time=6)
                time.sleep(6)
                _dismiss_notice(sb)
                sb.execute_script(_NO_POPUP_JS)
                sb.execute_script("window.scrollTo(0, 0);")
                time.sleep(2)
                _switch_to_overview(sb)
        except Exception as e:
            print(f"⚠️ 回退重试失败: {e}")
        if not _click_verified(sb, "Renew Server"):
            _dump_buttons(sb, "回退后仍未找到")
            print("❌ Renew Server 按钮始终被遮挡或点不动")
            sb.save_screenshot("renew_button_fail.png")
            return None
    print("🖱️ 已点击 Renew Server")

    time.sleep(3)
    _close_extra_pages(sb)

    print("⏳ 等待确认框或页面内 Turnstile...")
    deadline = time.time() + 30
    while time.time() < deadline:
        _close_extra_pages(sb)
        src = (sb.get_page_source() or "").upper()
        if "HUMAN VERIFICATION" in src or "RENEWAL CONFIRMATION" in src or "CONFIRM RENEWAL" in src:
            print("✅ 续期确认框已弹出")
            return "modal"
        try:
            if sb.execute_script(
                "(function(){var m=document.querySelector('div.fixed.inset-0');"
                "return !!(m && /confirm/i.test(m.innerText||''));})()"
            ):
                print("✅ 检测到 div.fixed.inset-0 确认框")
                return "modal"
        except Exception:
            pass
        try:
            if sb.execute_script(_EXISTS_JS):
                print("✅ 页面内出现 Turnstile（无确认框，判定为直接提交）")
                return "direct"
        except Exception:
            pass
        time.sleep(2)

    print("⚠️ 未检测到确认框，也未检测到 Turnstile，按已提交处理")
    sb.save_screenshot("renew_modal_fail.png")
    return "direct"


def _confirm_renewal(sb) -> bool:
    print("\n🔐 检查确认框内人机验证...")
    time.sleep(1)
    has_ts = False
    try:
        has_ts = bool(sb.execute_script(_EXISTS_JS))
    except Exception:
        pass

    if has_ts:
        try:
            sb.execute_script(_EXPAND_JS)
        except Exception:
            pass
        if not sb.execute_script(_SOLVED_JS):
            print("🛡️ 检测到 Turnstile，开始过盾...")
            if not handle_turnstile(sb):
                print("⚠️ 人机验证未明确通过，仍尝试点击 Confirm Renewal...")
        else:
            print("✅ Turnstile 已通过")
    else:
        print("ℹ️ 确认框中无 Turnstile，直接点击 Confirm Renewal")

    print("🖱️ 点击 Confirm Renewal...")
    for label in ("Confirm Renewal", "Confirm"):
        if _click_verified(sb, label, tries=10):
            print(f"✅ 已确认并点击「{label}」")
            time.sleep(8)
            _close_extra_pages(sb)
            return True
        print(f"⚠️「{label}」点位校验失败，尝试下一个文案...")

    try:
        res = sb.execute_script(_MODAL_CONFIRM_JS)
        if isinstance(res, str) and res.startswith("clicked"):
            print(f"🖱️ 弹窗兜底点击成功: {res.split(':', 1)[1]}")
            time.sleep(8)
            _close_extra_pages(sb)
            return True
    except Exception:
        pass

    print("❌ 未找到可用的 Confirm Renewal 按钮（已确认遮挡清理失败）")
    sb.save_screenshot("confirm_renewal_fail.png")
    return False


def _expiry_of(renewal):
    if not isinstance(renewal, dict):
        return None
    for k in ("expiresAt", "expires_at", "expires"):
        if renewal.get(k):
            return str(renewal[k])
    return None


def _check_renew_result(sb, before=None):
    print("\n📋 检查续期结果...")
    body = ""
    try:
        sb.save_screenshot("after_confirm.png")
        body = sb.execute_script(
            "(function(){return ((document.body.innerText||'').replace(/\\s+/g,' ')).slice(0,1200);})()"
        ) or ""
        print(f"📄 页面正文: {body[:500]}")
    except Exception as e:
        print(f"⚠️ 抓取页面正文失败: {e}")

    remain = re.search(r"(\d+\s*days?\s*:\s*\d+\s*hr\s*:\s*\d+\s*min\s*:\s*\d+\s*sec)", body, re.I)
    renewed = re.search(r"renewed[^.。!]{0,40}", body, re.I)
    remain_txt = remain.group(1) if remain else ""

    msg = ""
    for _ in range(3):
        try:
            msg = sb.execute_script(_PAGE_MSG_JS) or ""
        except Exception:
            msg = ""
        if msg:
            break
        time.sleep(2)

    after_renewal = _fetch_renewal(sb)
    after = _expiry_of(after_renewal)
    can_renew = after_renewal.get("canRenew") if isinstance(after_renewal, dict) else None
    print(f"🗓️  到期时间: 续期前={before} 续期后={after} canRenew={can_renew}")

    extra_parts = []
    if before and after and before != after:
        extra_parts.append(f"到期 {before} → {after}")
    if remain_txt:
        extra_parts.append(f"剩余 {remain_txt}")
    if renewed:
        extra_parts.append(renewed.group(0).strip())
    elif msg:
        extra_parts.append(msg)
    extra = " | ".join(extra_parts)

    if renewed or (before and after and before != after):
        send_tg_message("✅", "续期成功", extra)
        return
    if can_renew is False:
        send_tg_message("✅", "续期成功（canRenew 已置 false）", extra)
        return
    if can_renew is True:
        send_tg_message("⚠️", "续期未生效（canRenew 仍为 true）", extra)
        return
    if msg:
        low = msg.lower()
        if any(kw in low for kw in ("can't renew", "cannot renew", "unable", "too early", "not yet")):
            send_tg_message("⏳", "未到续期时间", extra)
            return
        if any(kw in low for kw in ("fail", "error", "invalid", "验证失败")):
            send_tg_message("❌", "续期失败", extra)
            return

    print("ℹ️ 未捕获到成功文案，且 API 无法确认结果")
    print(f"  当前 URL: {sb.get_current_url()}")
    sb.save_screenshot("renew_result_unknown.png")
    send_tg_message("ℹ️", "续期操作已执行", extra or "未检测到明确提示")


def renew_server(sb):
    if not _goto_server_page(sb):
        return

    before_renewal = _fetch_renewal(sb)
    before = _expiry_of(before_renewal)
    print(f"🗓️  续期前到期时间: {before or '未知'}")
    if isinstance(before_renewal, dict) and before_renewal.get("canRenew") is False:
        print("ℹ️ canRenew=false，平台判定当前不可续期")
        send_tg_message("⏳", "未到续期时间", f"canRenew=false，到期 {before}")
        return

    state = _open_renew_modal(sb)
    if state is None:
        send_tg_message("⚠️", "未找到续期入口", "Renew Server 按钮未出现")
        return

    if state == "modal":
        if not _confirm_renewal(sb):
            send_tg_message("❌", "续期提交失败", "Confirm Renewal 未成功点击")
            return
    else:
        # 无确认框：点击即提交，页面内 Turnstile 若出现则补一次过盾
        try:
            if sb.execute_script(_EXISTS_JS) and not sb.execute_script(_SOLVED_JS):
                print("🔐 页面内 Turnstile 未通过，尝试过盾...")
                handle_turnstile(sb)
                time.sleep(3)
        except Exception:
            pass

    _check_renew_result(sb, before=before)


#  巡检预检（免登录、不开浏览器）
def _parse_iso(ts):
    """解析 2026-12-07T04:14:41.110Z 这类时间，返回 UTC 时间戳；失败返回 None"""
    if not ts:
        return None
    s = str(ts).strip()
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(s)
    except Exception:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=datetime.now().astimezone().tzinfo).timestamp()
    return dt.timestamp()


def _threshold_seconds() -> float:
    """续期阈值（小时），环境变量 RENEW_THRESHOLD_HOURS 可调，默认 24"""
    raw = (os.environ.get("RENEW_THRESHOLD_HOURS") or "").strip()
    try:
        hours = float(raw) if raw else 24.0
    except ValueError:
        print(f"⚠️ RENEW_THRESHOLD_HOURS={raw!r} 不是数字，回退 24h")
        hours = 24.0
    if hours <= 0:
        print(f"⚠️ RENEW_THRESHOLD_HOURS={hours:g} 非法，回退 24h")
        hours = 24.0
    return hours * 3600


def probe_renewal():
    """纯 requests 预检 /api/pelican/server（该接口免登录）。
    返回 (剩余秒数, 归一化数据)；查不到返回 (None, None)"""
    sid = _server_id()
    if not sid:
        print("⚠️ 未配置 COAL_SERVER_ID，无法预检")
        return None, None
    try:
        resp = requests.get(
            f"{BASE_URL}/api/pelican/server",
            params={"id": sid, "email": EMAIL or ""},
            headers={
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)",
                "Accept": "application/json, text/plain, */*",
                "X-Requested-With": "XMLHttpRequest",
            },
            timeout=25,
        )
    except Exception as e:
        print(f"⚠️ 预检请求失败: {e}")
        return None, None
    if resp.status_code != 200:
        print(f"⚠️ 预检 HTTP {resp.status_code}")
        return None, None
    try:
        data = _normalize_renewal(resp.json())
    except Exception as e:
        print(f"⚠️ 预检返回解析失败: {e}")
        return None, None
    if not isinstance(data, dict):
        print("⚠️ 预检返回结构异常")
        return None, None
    remain = data.get("remainingSeconds", data.get("remaining_seconds"))
    try:
        remain = float(remain)
    except (TypeError, ValueError):
        ts = _parse_iso(data.get("expiresAt") or data.get("expires_at"))
        remain = (ts - time.time()) if ts else None
    if remain is None:
        print("⚠️ 预检返回里没有 expiresAt / remainingSeconds")
        return None, None
    return remain, data


def check_due() -> bool:
    """巡检闸门：剩余时间大于阈值则返回 False（不续期、不开浏览器、不发通知）"""
    remain, data = probe_renewal()
    if remain is None:
        print("ℹ️ 预检不可用，降级走浏览器续期")
        return True
    threshold = _threshold_seconds()
    hours, thr_h = remain / 3600, threshold / 3600
    expires = (data or {}).get("expiresAt") or (data or {}).get("expires_at") or "未知"
    print(
        f"🔎 预检: 到期 {expires} | 剩余 {hours:.1f}h | "
        f"阈值 {thr_h:g}h | canRenew={(data or {}).get('canRenew')}"
    )
    if remain > threshold:
        print(f"⏭️ 未到续期窗口（剩余 {hours:.1f}h > {thr_h:g}h），本次跳过：不启动浏览器、不发送通知")
        return False
    print(f"⏰ 已进入续期窗口（剩余 {hours:.1f}h ≤ {thr_h:g}h），开始续期")
    return True


def _probe_main() -> int:
    """--probe：只巡检，不续期。给 GitHub Actions 输出 due=true/false"""
    due = check_due()
    line = f"due={'true' if due else 'false'}\n"
    output = (os.environ.get("GITHUB_OUTPUT") or "").strip()
    if output:
        try:
            with open(output, "a", encoding="utf-8") as f:
                f.write(line)
        except Exception as e:
            print(f"⚠️ 写 GITHUB_OUTPUT 失败: {e}")
    print(line.strip())
    return 0


#  脚本执行入口 (可选代理)
def main():
    print("#" * 25)
    print("   coalbyte 自动登录续期")
    print("#" * 25)

    if not EMAIL or not PASSWORD:
        print("❌ 缺少 COAL_EMAIL / COAL_PASSWORD，无法登录")
        send_tg_message("❌", "登录失败", "缺少账号密码环境变量")
        return

    if not check_due():
        return

    from seleniumbase import SB

    IS_PROXY = os.environ.get("IS_PROXY", "false").lower() == "true"
    proxy_str = os.environ.get("PROXY_SERVER", "").strip() or "http://127.0.0.1:1081"
    sb_kwargs = {"uc": True, "headless": False}

    if IS_PROXY:
        print(f"🔗 挂载代理: {proxy_str}")
        sb_kwargs["proxy"] = proxy_str
    else:
        print("🌐 未使用代理，直连访问")

    print("🚀 启动浏览器...")
    with SB(**sb_kwargs) as sb:
        try:
            sb.open("https://api.ip.sb/ip")
            print(f"📍  当前出口IP: {sb.get_text('body')}")
        except Exception:
            pass

        if login(sb):
            renew_server(sb)
        else:
            print("\n❌ 登录失败，终止后续续期操作。")
            send_tg_message("❌", "登录失败", "未知")


if __name__ == "__main__":
    if "--probe" in sys.argv:
        sys.exit(_probe_main())
    main()
