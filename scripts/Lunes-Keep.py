#!/usr/bin/env python3
# -*- coding: utf-8 -*-

import os
import sys
import time
import re
import json
import random
import platform
import logging
import subprocess
import requests
from datetime import datetime
from pathlib import Path
from typing import Optional

from seleniumbase import SB
from seleniumbase.common.exceptions import TimeoutException

# ================== 配置 ==================
BETADASH_LOGIN_URL = "https://betadash.lunes.host/login"
OUTPUT_DIR = Path("output/screenshots")
OUTPUT_DIR.mkdir(parents=True, exist_ok=True)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(levelname)s - %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S"
)
logger = logging.getLogger("lunes-keep")

# Windows 控制台/CI 默认编码可能是 cp1252，打印中文和 emoji 会 UnicodeEncodeError
for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass


# ================== 反检测 / CDP 辅助 ==================
def js(sb, script, default=None):
    """在页面执行 JS；兼容 WebDriver.execute_script 与 sb.cdp.evaluate。

    WebDriver 的 execute_script 把脚本当函数体执行，需写成
    'return (function(){...})();' 才能拿到返回值；sb.cdp.evaluate 只接受表达式。
    """
    iife = "(function(){\n" + script + "\n})()"
    try:
        result = sb.execute_script("return " + iife + ";")
        return default if result is None else result
    except Exception:
        try:
            result = sb.cdp.evaluate(iife)
            return default if result is None else result
        except Exception:
            return default


def _cdp_cmd(sb, method, params=None):
    """兼容 UC 模式 (sb.driver) 与 CDP 模式 (sb.cdp) 发送 CDP 命令。"""
    try:
        return sb.driver.execute_cdp_cmd(method, params or {})
    except Exception:
        return sb.execute_cdp_cmd(method, params or {})


def build_stealth_js() -> str:
    """与 CDP Emulation.setUserAgentOverride 保持一致，替换 Xvfb/容器环境的
    SwiftShader WebGL、低硬件并发、1280x1024 屏幕、空音频设备等自动化信号。"""
    return r"""
(function () {
  try {
    Object.defineProperty(Navigator.prototype, 'platform', {
      get: function () { return 'Win32'; }, configurable: true
    });
    Object.defineProperty(Navigator.prototype, 'hardwareConcurrency', {
      get: function () { return 8; }, configurable: true
    });
    Object.defineProperty(Navigator.prototype, 'deviceMemory', {
      get: function () { return 8; }, configurable: true
    });
    try {
      if (window.screen && screen.width < 1600) {
        Object.defineProperty(Screen.prototype, 'width', {get: function () { return 1920; }, configurable: true});
        Object.defineProperty(Screen.prototype, 'height', {get: function () { return 1080; }, configurable: true});
        Object.defineProperty(Screen.prototype, 'availWidth', {get: function () { return 1920; }, configurable: true});
        Object.defineProperty(Screen.prototype, 'availHeight', {get: function () { return 1040; }, configurable: true});
      }
    } catch (e) {}
    try {
      Object.defineProperty(Navigator.prototype, 'languages', {
        get: function () { return ['en-US', 'en']; }, configurable: true
      });
    } catch (e) {}
    var vendor = 'Google Inc. (NVIDIA)';
    var renderer = 'ANGLE (NVIDIA, NVIDIA GeForce GTX 1060 6GB Direct3D11 vs_5_0 ps_5_0, D3D11)';
    function patch(proto) {
      if (!proto || !proto.getParameter) return;
      var orig = proto.getParameter;
      proto.getParameter = function (p) {
        if (p === 37445) return vendor;
        if (p === 37446) return renderer;
        return orig.apply(this, arguments);
      };
    }
    if (window.WebGLRenderingContext) patch(WebGLRenderingContext.prototype);
    if (window.WebGL2RenderingContext) patch(WebGL2RenderingContext.prototype);
    try {
      if (navigator.mediaDevices && navigator.mediaDevices.enumerateDevices) {
        var origEnum = navigator.mediaDevices.enumerateDevices.bind(navigator.mediaDevices);
        var fakeDevs = [
          {deviceId: 'default', kind: 'audioinput', label: '', groupId: 'default'},
          {deviceId: 'communications', kind: 'audioinput', label: '', groupId: 'default'},
          {deviceId: 'default', kind: 'audiooutput', label: '', groupId: 'default'},
          {deviceId: 'communications', kind: 'audiooutput', label: '', groupId: 'default'}
        ];
        navigator.mediaDevices.enumerateDevices = function () {
          return origEnum().then(function (list) {
            return (list && list.length) ? list : fakeDevs;
          }).catch(function () { return fakeDevs; });
        };
      }
    } catch (e) {}
  } catch (e) {}
})();
"""


BROWSER_TIMEZONE = (os.environ.get("BROWSER_TIMEZONE") or "").strip()
# 真实屏幕宽度（DIP）。必须在注入 screen.width 伪装之前读取：
# _gui_click 的 DPI 换算要用真实值，否则 1024 宽的 runner 会被按
# 伪装后的 1920 误算成 0.53 倍，点击坐标偏移到错误位置。
REAL_SCREEN_W = 0


def lookup_timezone(ip: str, proxy_server: str = "") -> str:
    try:
        proxies = {"http": proxy_server, "https": proxy_server} if proxy_server else None
        r = requests.get(f"http://ip-api.com/json/{ip}?fields=timezone", proxies=proxies, timeout=10)
        return str((r.json() or {}).get("timezone") or "")
    except Exception:
        return ""


def get_current_ip(proxy_server: str = "") -> str:
    try:
        proxies = {"http": proxy_server, "https": proxy_server} if proxy_server else None
        r = requests.get("https://api.ipify.org", proxies=proxies, timeout=15)
        return r.text.strip()
    except Exception:
        return ""


def apply_timezone(sb, tz: str):
    if not tz:
        return
    try:
        _cdp_cmd(sb, "Emulation.setTimezoneOverride", {"timezoneId": tz})
        logger.info(f"🕒 浏览器时区已匹配出口 IP: {tz}")
    except Exception as e:
        logger.warning(f"时区设置失败: {e}")


def apply_page_hooks(sb):
    """每次 uc_open_with_reconnect / 跳转之后注入：CDP UA+客户端提示头一致 + 指纹伪装。
    UC 模式下 execute_cdp_cmd 是临时会话，Page.addScriptToEvaluateOnNewDocument
    不会对后续页面生效，所以必须在每次页面加载完成后直接注入当前文档。"""
    global REAL_SCREEN_W
    try:
        if not REAL_SCREEN_W:
            w = js(sb, "return window.screen ? screen.width : 0;", 0) or 0
            if w:
                REAL_SCREEN_W = int(w)
                logger.info(f"🖥️ 真实屏幕宽度(DIP): {REAL_SCREEN_W}")
    except Exception:
        pass
    try:
        ua = js(sb, "return navigator.userAgent;", "") or ""
        m = re.search(r"Chrome/(\d+)", ua)
        major = m.group(1) if m else "131"
        ver_major = f"{major}.0.0.0"
        _cdp_cmd(sb, "Emulation.setUserAgentOverride", {
            "userAgent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                          f"(KHTML, like Gecko) Chrome/{ver_major} Safari/537.36"),
            "platform": "Win32",
            "acceptLanguage": "en-US,en;q=0.9",
            "userAgentMetadata": {
                "brands": [
                    {"brand": "Not?A_Brand", "version": "24"},
                    {"brand": "Chromium", "version": major},
                    {"brand": "Google Chrome", "version": major},
                ],
                "fullVersionList": [
                    {"brand": "Not?A_Brand", "version": "24.0.0.0"},
                    {"brand": "Chromium", "version": ver_major},
                    {"brand": "Google Chrome", "version": ver_major},
                ],
                "platform": "Windows",
                "platformVersion": "10.0.0",
                "architecture": "x86",
                "model": "",
                "mobile": False,
            },
        })
        js(sb, build_stealth_js(), None)
        apply_timezone(sb, BROWSER_TIMEZONE)
        logger.info(f"🎭 已伪装为 Windows Chrome {major} (CDP UA/头一致 + WebGL=NVIDIA + 1920x1080)")
    except Exception as e:
        logger.warning(f"注入指纹伪装失败: {type(e).__name__}: {str(e)[:120]}")


# ================== 辅助函数 ==================
def is_linux() -> bool:
    return platform.system().lower() == "linux"


def mask_url(url: str) -> str:
    return re.sub(r'/servers/\d+', '/servers/***', url)


def mask_email(email: str) -> str:
    if '@' not in email:
        return email[:1] + "***"
    local, domain = email.split('@', 1)
    masked_local = local[:1] + "***" if local else "***"
    if '.' in domain:
        parts = domain.split('.')
        tld = parts[-1]
        first_char = domain[0]
        masked_domain = f"{first_char}***.{tld}" if len(parts) > 1 else f"{first_char}***"
    else:
        masked_domain = domain[:1] + "***"
    return f"{masked_local}@{masked_domain}"


def mask_server_id(server_id: str) -> str:
    if not server_id or server_id == "Unknown":
        return server_id
    if len(server_id) <= 2:
        return server_id + "***"
    return server_id[:2] + "***"


def setup_display():
    if is_linux() and not os.environ.get("DISPLAY"):
        try:
            from pyvirtualdisplay import Display
            display = Display(visible=False, size=(1920, 1080))
            display.start()
            os.environ["DISPLAY"] = display.new_display_var
            logger.info("虚拟显示已启动")
            return display
        except Exception as e:
            logger.error(f"虚拟显示启动失败: {e}")
            sys.exit(1)
    return None


def screenshot_path(name: str) -> str:
    return str(OUTPUT_DIR / f"{datetime.now().strftime('%H%M%S')}-{name}.png")


def safe_screenshot(sb, path: str):
    try:
        sb.save_screenshot(path)
        logger.info(f"📸 截图 → {Path(path).name}")
    except Exception as e:
        logger.warning(f"截图失败: {e}")


def notify_telegram(email: str, ok: bool, msg: str = "", screenshot_file: str = None):
    try:
        token = os.environ.get("TELEGRAM_BOT_TOKEN")
        chat_id = os.environ.get("TELEGRAM_CHAT_ID")
        if not token or not chat_id:
            return

        status = "✅ 保活成功" if ok else "❌ 保活失败"
        lines = [status, "", f"账号：{email}"]
        if msg:
            lines.append(f"信息：{msg}")
        lines.append(f"时间：{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")
        lines.append("")
        lines.append("Lunes Host Auto Keep Alive")
        text = "\n".join(lines)

        if screenshot_file and Path(screenshot_file).exists():
            with open(screenshot_file, "rb") as f:
                requests.post(
                    f"https://api.telegram.org/bot{token}/sendPhoto",
                    data={"chat_id": chat_id, "caption": text},
                    files={"photo": f},
                    timeout=60
                )
        else:
            requests.post(
                f"https://api.telegram.org/bot{token}/sendMessage",
                json={"chat_id": chat_id, "text": text, "disable_web_page_preview": True},
                timeout=30
            )
    except Exception as e:
        logger.warning(f"Telegram 通知失败: {e}")


def check_and_exit_on_rate_limit(sb, email: str) -> None:
    try:
        page_source = sb.get_page_source()
        if "Too Many Requests" in page_source or "20 per 1 hour" in page_source:
            logger.error("⛔ 检测到速率限制: Too Many Requests / 20 per 1 hour")
            sp = screenshot_path("rate-limit")
            safe_screenshot(sb, sp)

            notify_telegram(
                email=email,
                ok=False,
                msg="IP 已被限制（Too Many Requests, 20/h），脚本已停止",
                screenshot_file=sp
            )
            sys.exit(1)
    except Exception:
        pass


def parse_single_account() -> tuple[str, str]:
    raw = os.environ.get("LUNES", "").strip()
    if not raw:
        logger.error("未设置环境变量 LUNES，请设置 LUNES=邮箱-----密码")
        sys.exit(1)

    try:
        parts = raw.split("-----")
        if len(parts) >= 2:
            email = parts[0].strip()
            password = parts[1].strip()
            if email and password:
                logger.info(f"读取到账号: {mask_email(email)}")
                return email, password
            else:
                logger.error("LUNES 中邮箱或密码为空")
                sys.exit(1)
        else:
            logger.error(f"LUNES 格式错误，期望 '邮箱-----密码'，实际: {raw}")
            sys.exit(1)
    except Exception as e:
        logger.error(f"解析 LUNES 失败: {e}")
        sys.exit(1)


# ================== Cloudflare 处理 ==================
def is_cloudflare_interstitial(sb) -> bool:
    try:
        has_login_form = sb.execute_script('''
            return !!(document.querySelector('input#email')
                   || document.querySelector('input[name="email"]')
                   || document.querySelector('form[action*="login"]'));
        ''')
        if has_login_form:
            return False

        has_dashboard = sb.execute_script('''
            return !!(document.querySelector('a.server-card')
                   || document.querySelector('.dashboard')
                   || document.querySelector('.sidebar'));
        ''')
        if has_dashboard:
            return False

        page_source = sb.get_page_source()
        title = sb.get_title().lower() if sb.get_title() else ""

        strong_indicators = [
            "Just a moment",
            "Verify you are human",
            "Checking your browser",
            "Checking if the site connection is secure",
        ]
        for indicator in strong_indicators:
            if indicator in page_source:
                return True

        if "just a moment" in title or "attention required" in title:
            return True

        body_text_len = sb.execute_script('''
            return (document.body && document.body.innerText)
                ? document.body.innerText.trim().length : 0;
        ''')
        if body_text_len < 100 and "challenges.cloudflare.com" in page_source:
            return True

        return False
    except:
        return False


def bypass_cloudflare_interstitial(sb, email: str, max_attempts: int = 3) -> bool:
    logger.info("检测到 Cloudflare 整页挑战，尝试绕过...")
    for attempt in range(max_attempts):
        logger.info(f"CF 绕过尝试 {attempt + 1}/{max_attempts}")
        try:
            click_turnstile(sb)
            time.sleep(6)
            check_and_exit_on_rate_limit(sb, email)
            if not is_cloudflare_interstitial(sb):
                logger.info("✅ Cloudflare 挑战已通过")
                return True
        except Exception as e:
            logger.warning(f"CF 绕过尝试 {attempt + 1} 失败: {e}")
        time.sleep(3)

    logger.info("尝试刷新页面重新加载...")
    try:
        sb.uc_open_with_reconnect(BETADASH_LOGIN_URL, reconnect_time=10)
        time.sleep(5)
        apply_page_hooks(sb)
        check_and_exit_on_rate_limit(sb, email)
        if not is_cloudflare_interstitial(sb):
            logger.info("✅ 刷新后 Cloudflare 挑战已消失")
            return True
    except:
        pass
    return False


# Turnstile token：新版把 iframe 挂在 closed shadow root，页面里既没有
# input[name="cf-turnstile-response"] 也没有 data-state；用官方
# window.turnstile.getResponse() 读取，不修改 Cloudflare 的 API 对象。
TURNSTILE_TOKEN_JS = r"""
try {
  if (window.turnstile && typeof window.turnstile.getResponse === 'function') {
    var t = window.turnstile.getResponse();
    if (t) return t;
  }
} catch (e) {}
var el = document.querySelector('input[name="cf-turnstile-response"]');
return el ? (el.value || '') : '';
"""

# 不依赖 CDP 的定位方式：登录页里 Turnstile 挂载容器是 light DOM 的
# <div style="display:flex; min-height:65px; justify-content:center">，
# 300x65 的 iframe 在其中水平居中、顶部对齐。
TS_BOX_JS = r"""
var c = document.querySelector('form div[style*="min-height: 65px"]');
if (!c) {
  var all = document.querySelectorAll('div[style*="min-height: 65px"]');
  for (var i = 0; i < all.length; i++) {
    var rr = all[i].getBoundingClientRect();
    if (rr.width > 50 && rr.height > 30) { c = all[i]; break; }
  }
}
if (!c) return null;
var r = c.getBoundingClientRect();
if (r.width < 50 || r.height < 20) return null;
var w = Math.min(300, Math.round(r.width));
var h = 65;
var left = r.left + Math.max(0, (r.width - w) / 2);
var top = r.top;
return {
  x: Math.round(left), y: Math.round(top), w: w, h: h,
  cx: Math.round(left + 24), cy: Math.round(top + h / 2),
  widgetId: ''
};
"""


def turnstile_token(sb) -> str:
    token = js(sb, TURNSTILE_TOKEN_JS, "")
    return token if isinstance(token, str) else ""


def turnstile_exists(sb) -> bool:
    return bool(js(sb, r"""
        return document.querySelector(
            'input[name="cf-turnstile-response"], iframe[src*="challenges.cloudflare.com"], '
            + 'iframe[id^="cf-chl-widget-"], .cf-turnstile'
        ) !== null;
    """, False))


def turnstile_box(sb):
    box = js(sb, TS_BOX_JS, None)
    if box:
        return box
    try:
        return turnstile_box_cdp(sb)
    except Exception:
        return None


def turnstile_box_cdp(sb):
    """CDP DOM.getDocument(pierce=True) 穿透 closed shadow root 找 iframe。"""
    doc = _cdp_cmd(sb, "DOM.getDocument", {"depth": -1, "pierce": True})
    root = (doc or {}).get("root")
    if not root:
        return None
    found = [None]

    def walk(node):
        if found[0]:
            return
        attrs = {}
        kv = node.get("attributes") or []
        for i in range(0, len(kv) - 1, 2):
            attrs[str(kv[i]).lower()] = kv[i + 1]
        name = str(node.get("nodeName") or "").lower()
        src = attrs.get("src", "")
        wid = attrs.get("id", "") + " " + attrs.get("name", "")
        if name == "iframe" and ("challenges.cloudflare.com" in src or "cf-chl-widget-" in wid):
            found[0] = {"nodeId": node["nodeId"], "id": attrs.get("id", ""), "name": attrs.get("name", "")}
            return
        for child in node.get("children") or []:
            walk(child)
        for sh in node.get("shadowRoots") or []:
            walk(sh)
        cd = node.get("contentDocument")
        if isinstance(cd, dict):
            walk(cd)

    walk(root)
    if not found[0]:
        return None
    box = _cdp_cmd(sb, "DOM.getBoxModel", {"nodeId": found[0]["nodeId"]})
    model = (box or {}).get("model") or {}
    quad = model.get("content") or model.get("border")
    if not quad or len(quad) < 8:
        return None
    xs, ys = quad[0::2], quad[1::2]
    left, top = min(xs), min(ys)
    w, h = max(xs) - left, max(ys) - top
    if w < 50 or h < 20:
        return None
    return {
        "x": round(left), "y": round(top), "w": round(w), "h": round(h),
        "cx": round(left + min(24, w * 0.08)), "cy": round(top + h / 2),
        "widgetId": found[0]["id"] or found[0]["name"] or "",
    }


def viewport_to_screen(sb, vx, vy):
    """把视口 CSS 坐标换算成屏幕坐标（用于 PyAutoGUI 系统级鼠标）。"""
    info = js(sb, r"""
        return {
          sx: (window.screenX || 0), sy: (window.screenY || 0),
          ow: window.outerWidth || 0, oh: window.outerHeight || 0,
          iw: window.innerWidth || 0, ih: window.innerHeight || 0
        };
    """, {}) or {}
    sx = float(info.get("sx") or 0)
    sy = float(info.get("sy") or 0)
    ow = float(info.get("ow") or 0)
    oh = float(info.get("oh") or 0)
    iw = float(info.get("iw") or 0)
    ih = float(info.get("ih") or 0)
    left_border = max(0.0, (ow - iw) / 2.0)
    top_bar = max(0.0, oh - ih)
    return int(round(vx + sx + left_border)), int(round(vy + sy + top_bar))


def _human_pyautogui_click(sx, sy):
    """带曲线轨迹、随机停顿和小幅抖动的 PyAutoGUI 点击，比直线 moveTo 更像真人。"""
    import pyautogui
    for _ in range(random.randint(2, 4)):
        pyautogui.moveTo(random.randint(max(0, sx - 420), sx + 420),
                         random.randint(max(0, sy - 260), sy + 260),
                         random.uniform(0.15, 0.45), pyautogui.easeInOutQuad)
        time.sleep(random.uniform(0.08, 0.25))
    start = pyautogui.position()
    ctrl = (start[0] + random.randint(-160, 160), start[1] + random.randint(-120, 120))
    steps = random.randint(25, 40)
    for i in range(steps + 1):
        t = i / steps
        x = (1 - t) ** 2 * start[0] + 2 * (1 - t) * t * ctrl[0] + t ** 2 * sx
        y = (1 - t) ** 2 * start[1] + 2 * (1 - t) * t * ctrl[1] + t ** 2 * sy
        pyautogui.moveTo(x + random.uniform(-1.2, 1.2), y + random.uniform(-1.2, 1.2))
        time.sleep(random.uniform(0.006, 0.018))
    time.sleep(random.uniform(0.15, 0.4))
    pyautogui.moveTo(sx + random.uniform(-1.5, 1.5), sy + random.uniform(-1.5, 1.5))
    time.sleep(random.uniform(0.05, 0.15))
    pyautogui.click()


def _gui_click(sb, box) -> bool:
    """UC 模式标准做法：断开 chromedriver -> PyAutoGUI 系统级鼠标点击 -> 重连。
    点击期间没有 CDP/WebDriver 连接，Turnstile 不会因检测到自动化连接而报 600010。"""
    sx, sy = viewport_to_screen(sb, box["cx"], box["cy"])
    # Windows 高 DPI 缩放：pyautogui 用物理像素，JS 坐标是 DIP
    try:
        import pyautogui
        # 用注入伪装前记录的真实屏幕宽度，避免被 1920 的伪装值带偏
        screen_w_js = REAL_SCREEN_W or js(sb, "return screen.width;", 0) or 0
        if screen_w_js:
            ratio = pyautogui.size().width / float(screen_w_js)
            logger.info(f"🖥️ 屏幕: pyautogui={pyautogui.size()} 真实DIP宽={screen_w_js} ratio={ratio:.2f}")
            if 0.4 < ratio < 2.6 and abs(ratio - 1.0) > 0.02:
                sx, sy = int(round(sx * ratio)), int(round(sy * ratio))
                logger.info(f"🖥️ 检测到 DPI 缩放 {ratio:.2f}，修正点击坐标 ({sx}, {sy})")
    except Exception:
        pass
    logger.info(f"🖱️ PyAutoGUI 屏幕坐标点击 Turnstile ({sx}, {sy})")
    try:
        import pyautogui
        sw, sh = pyautogui.size()
        if sy > sh - 50 or sx > sw - 10:
            logger.warning(f"⚠️ 点击坐标接近/超出屏幕边缘 (屏幕 {sw}x{sh})，可能点到任务栏或屏幕外")
    except Exception:
        pass
    # 确保 Chrome 窗口在前台（Windows 上若别的窗口有焦点，PyAutoGUI 可能点到别处）
    if os.name == "nt":
        try:
            import ctypes
            from ctypes import wintypes
            user32 = ctypes.windll.user32
            found = []
            Proc = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

            def _cb(hwnd, lparam):
                if not user32.IsWindowVisible(hwnd):
                    return True
                cls = ctypes.create_unicode_buffer(256)
                user32.GetClassNameW(hwnd, cls, 256)
                if cls.value == "Chrome_WidgetWin_1":
                    found.append(hwnd)
                return True

            user32.EnumWindows(Proc(_cb), 0)
            for hwnd in found:
                user32.ShowWindow(hwnd, 9)  # SW_RESTORE
                user32.SetForegroundWindow(hwnd)
        except Exception:
            pass
    disconnected = False
    try:
        try:
            if hasattr(sb.driver, "disconnect"):
                sb.driver.disconnect()
                disconnected = True
                time.sleep(0.4)
        except Exception as e:
            logger.warning(f"断开驱动失败（继续尝试点击）: {type(e).__name__}: {str(e)[:100]}")
        try:
            _human_pyautogui_click(sx, sy)
        except ImportError:
            from seleniumbase.core.browser_launcher import install_pyautogui_if_missing
            install_pyautogui_if_missing(sb.driver)
            _human_pyautogui_click(sx, sy)
        time.sleep(0.5)
        return True
    except Exception as e:
        logger.warning(f"PyAutoGUI 点击失败: {type(e).__name__}: {str(e)[:120]}")
        return False
    finally:
        if disconnected:
            try:
                sb.driver.reconnect(2)
            except Exception as e:
                logger.warning(f"驱动重连失败: {type(e).__name__}: {str(e)[:120]}")


def click_turnstile(sb) -> bool:
    """定位 Turnstile（light DOM 容器坐标优先，CDP 穿透兜底）-> 断开驱动 + PyAutoGUI 点击。"""
    # 先把组件滚到视口中间，避免组件在折叠线以下时点击落到屏幕外
    try:
        info = js(sb, r"""
            var c = document.querySelector('form div[style*="min-height: 65px"]')
                 || document.querySelector('div[style*="min-height: 65px"]');
            if (!c) return null;
            c.scrollIntoView({block: 'center'});
            var r = c.getBoundingClientRect();
            var ih = window.innerHeight || document.documentElement.clientHeight;
            if (r.bottom > ih - 5) {
                window.scrollBy(0, r.bottom - ih + 90);
                r = c.getBoundingClientRect();
            }
            return {top: Math.round(r.top), bottom: Math.round(r.bottom), ih: ih};
        """, None)
        if isinstance(info, dict):
            logger.info(f"📐 Turnstile 滚动后位置: top={info.get('top')} bottom={info.get('bottom')} 视口高={info.get('ih')}")
        time.sleep(0.3)
    except Exception as e:
        logger.warning(f"Turnstile 滚动定位失败: {type(e).__name__}: {str(e)[:120]}")
    box = None
    try:
        box = turnstile_box(sb)
    except Exception as e:
        logger.warning(f"定位 Turnstile 失败: {type(e).__name__}: {str(e)[:120]}")
    if box:
        logger.info(f"🎯 已定位 Turnstile: {box}")
        if _gui_click(sb, box):
            return True
    if hasattr(sb, "uc_gui_click_captcha"):
        try:
            logger.info("🖱️ 使用 SeleniumBase uc_gui_click_captcha 点击 Turnstile ...")
            sb.uc_gui_click_captcha(frame="iframe")
            time.sleep(2)
            return True
        except Exception as e:
            logger.warning(f"uc_gui_click_captcha 失败: {type(e).__name__}: {str(e)[:120]}")
    return False


def reset_turnstile(sb):
    """turnstile.reset() 需传挂载容器元素或 widgetId，不带参数不会生效。"""
    js(sb, r"""
      try {
        if (window.turnstile && window.turnstile.reset) {
          var c = document.querySelector('form div[style*="min-height: 65px"]');
          if (c) { window.turnstile.reset(c); }
          else {
            var d = document.querySelector('div[style*="min-height: 65px"]');
            if (d) window.turnstile.reset(d);
          }
        }
      } catch (e) {}
      return true;
    """, True)


def wait_for_turnstile_success(sb, timeout: int = 30) -> bool:
    logger.info("等待 Turnstile 验证...")
    start = time.time()
    while time.time() - start < timeout:
        try:
            if turnstile_token(sb):
                logger.info("✅ Turnstile 验证成功 (token 已生成)")
                return True
        except Exception:
            pass
        time.sleep(1)
    logger.warning("⏰ Turnstile 验证超时")
    return False


# ================== 登录流程 ==================
def clear_browser_state(sb):
    """清除浏览器 Cookie、localStorage、sessionStorage"""
    try:
        sb.execute_script('''
            try { window.localStorage.clear(); } catch(e) {}
            try { window.sessionStorage.clear(); } catch(e) {}
        ''')
    except:
        pass
    try:
        sb.delete_all_cookies()
    except:
        pass
    logger.info("🧹 浏览器状态已清理")


def handle_initial_page(sb, email: str) -> Optional[str]:
    clear_browser_state(sb)

    logger.info("访问登录页...")
    sb.uc_open_with_reconnect(BETADASH_LOGIN_URL, reconnect_time=8)
    time.sleep(4)
    apply_page_hooks(sb)

    check_and_exit_on_rate_limit(sb, email)

    sp = screenshot_path("01-initial")
    safe_screenshot(sb, sp)

    current_url = sb.get_current_url()
    logger.info(f"当前URL: {mask_url(current_url)}")

    if "/login" not in current_url and current_url != BETADASH_LOGIN_URL:
        logger.info("页面未到达登录页，尝试强制导航...")
        clear_browser_state(sb)
        sb.uc_open_with_reconnect(BETADASH_LOGIN_URL, reconnect_time=8)
        time.sleep(4)
        apply_page_hooks(sb)
        check_and_exit_on_rate_limit(sb, email)
        current_url = sb.get_current_url()
        logger.info(f"强制导航后URL: {mask_url(current_url)}")

    if is_cloudflare_interstitial(sb):
        logger.info("检测到 Cloudflare 整页挑战")
        if not bypass_cloudflare_interstitial(sb, email):
            sp = screenshot_path("02-cf-failed")
            safe_screenshot(sb, sp)
            return None
        time.sleep(3)
        current_url = sb.get_current_url()
        if "/login" not in current_url:
            logger.info("✅ CF 通过后已自动登录")
            return "already_logged"

    logger.info("等待登录表单...")
    for wait_round in range(3):
        try:
            sb.wait_for_element_visible('input#email', timeout=10)
            logger.info("✅ 找到登录表单")
            return "need_login"
        except TimeoutException:
            logger.info(f"第 {wait_round + 1} 次等待表单超时，检查页面状态...")
            check_and_exit_on_rate_limit(sb, email)
            if is_cloudflare_interstitial(sb):
                logger.info("表单等待期间出现 CF 挑战")
                bypass_cloudflare_interstitial(sb, email, max_attempts=2)
                time.sleep(3)
            else:
                time.sleep(3)

    sp = screenshot_path("02-no-form")
    safe_screenshot(sb, sp)
    logger.error("未找到登录表单")
    return None


def fill_and_submit(sb, email: str, password: str) -> bool:
    """填写登录表单并提交"""
    logger.info("填写登录信息...")

    try:
        sb.clear('input#email')
    except:
        pass
    sb.type('input#email', email)
    time.sleep(0.5)

    try:
        sb.clear('input#password')
    except:
        pass
    sb.type('input#password', password)
    time.sleep(0.5)

    sp = screenshot_path("03-form-filled")
    safe_screenshot(sb, sp)

    logger.info("处理 Turnstile 验证码...")
    already_done = wait_for_turnstile_success(sb, timeout=5)
    if already_done:
        logger.info("Turnstile 已自动完成，直接提交")
    else:
        logger.info("Turnstile 未自动完成，尝试点击...")
        for click_attempt in range(3):
            try:
                click_turnstile(sb)
                logger.info(f"点击验证码第 {click_attempt + 1} 次")
            except Exception as e:
                logger.warning(f"点击验证码异常 (第 {click_attempt + 1} 次): {e}")
            time.sleep(2)
            if wait_for_turnstile_success(sb, timeout=10):
                break
            if click_attempt < 2:
                logger.info("🔄 重置 Turnstile 组件获取新挑战...")
                reset_turnstile(sb)
                time.sleep(2)
        else:
            logger.warning("Turnstile 多次尝试后仍未通过，尝试强制提交...")

    sp = screenshot_path("04-before-submit")
    safe_screenshot(sb, sp)

    logger.info("提交登录...")
    submitted = False
    for selector in ['button.submit-btn', 'button[type="submit"]']:
        try:
            sb.click(selector)
            submitted = True
            logger.info(f"通过 {selector} 提交")
            break
        except:
            continue

    if not submitted:
        try:
            sb.execute_script('document.querySelector("form").submit()')
            submitted = True
            logger.info("通过 JS 提交")
        except:
            logger.error("所有提交方式都失败")
            return False

    logger.info("等待登录结果...")
    time.sleep(6)

    check_and_exit_on_rate_limit(sb, email)

    current_url = sb.get_current_url()
    logger.info(f"登录后URL: {mask_url(current_url)}")

    if "/login" in current_url:
        try:
            error_msg = sb.execute_script('''
                var flash = document.querySelector('.flash-message, .error-message, .alert');
                return flash ? flash.innerText.trim() : '';
            ''')
            if error_msg:
                logger.error(f"登录错误提示: {error_msg}")
        except:
            pass
        sp = screenshot_path("05-login-failed")
        safe_screenshot(sb, sp)
        logger.error("登录失败 - 仍在登录页")
        return False

    logger.info("✅ 登录成功！")
    # 登录成功后已跳到仪表盘/新页面，重新注入 UA + 指纹 + 时区
    apply_page_hooks(sb)
    return True


def _extract_server_id(url: str) -> str:
    match = re.search(r'/servers/(\d+)', url)
    return match.group(1) if match else "Unknown"


def navigate_to_server(sb, email: str) -> tuple[bool, str, Optional[str]]:
    time.sleep(3)

    sp_dash = screenshot_path("06-dashboard")
    safe_screenshot(sb, sp_dash)

    check_and_exit_on_rate_limit(sb, email)

    current_url = sb.get_current_url()
    logger.info(f"仪表盘URL: {mask_url(current_url)}")

    if "/servers/" in current_url:
        logger.info("✅ 已在服务器详情页")
        server_id = _extract_server_id(current_url)
        logger.info(f"服务器卡片 ID: {mask_server_id(server_id)}")
        return True, server_id, sp_dash

    found_selector = None
    primary_selector = 'a.server-card'
    alt_selectors = [
        'a[href*="/servers/"]',
        '.server-card',
        'div.server-card',
        'a[class*="server"]',
    ]

    try:
        sb.wait_for_element_visible(primary_selector, timeout=15)
        found_selector = primary_selector
        logger.info("✅ 找到服务器卡片")
    except TimeoutException:
        for sel in alt_selectors:
            try:
                sb.wait_for_element_visible(sel, timeout=5)
                found_selector = sel
                logger.info(f"✅ 通过备选选择器找到服务器: {sel}")
                break
            except:
                continue

    if found_selector is None:
        sp = screenshot_path("07-no-server")
        safe_screenshot(sb, sp)

        try:
            body_text = sb.execute_script(
                "return document.body ? document.body.innerText.trim() : '';"
            )
            no_server_hints = [
                "no server", "no servers", "没有服务器", "create a server",
                "get started", "deploy", "no instance", "no instances",
            ]
            body_lower = body_text.lower()
            is_no_server = any(hint in body_lower for hint in no_server_hints)

            if is_no_server:
                logger.warning("⚠️  该账号下没有服务器（可能已被删除或未创建）")
                return False, "NO_SERVER", sp
            else:
                logger.error(f"未找到服务器卡片，页面内容片段: {body_text[:200]}")
                return False, "PAGE_ERROR", sp
        except Exception as e:
            logger.error(f"读取页面内容失败: {e}")
            return False, "PAGE_ERROR", sp

    try:
        href = sb.execute_script(f"return document.querySelector('{found_selector}').getAttribute('href') || '';")
        card_id = _extract_server_id(href) if href else "Unknown"
    except:
        card_id = "Unknown"
    logger.info(f"服务器卡片 ID: {mask_server_id(card_id)}")

    logger.info("进入服务器详情页...")
    try:
        sb.click(found_selector)
    except:
        try:
            sb.execute_script(f'''
                var card = document.querySelector('{found_selector}');
                if (card) card.click();
            ''')
        except:
            logger.error("无法点击服务器卡片")
            return False, "CLICK_ERROR", sp_dash

    time.sleep(5)
    current_url = sb.get_current_url()
    logger.info(f"详情页URL: {mask_url(current_url)}")

    sp_detail = screenshot_path("08-server-detail")
    safe_screenshot(sb, sp_detail)

    if "/servers/" in current_url:
        server_id = _extract_server_id(current_url)
        logger.info("✅ 成功进入服务器详情页")
        return True, server_id, sp_detail
    else:
        logger.error("未能进入服务器详情页")
        return False, "NAV_ERROR", sp_detail


# ================== 主登录函数 ==================
def betadash_login(
    email: str,
    password: str,
    proxy: Optional[str] = None,
    max_retries: int = 1,
) -> dict:
    """执行登录并保活，仅在未触发速率限制时运行一次"""
    result = {"success": False, "message": "", "screenshot": None}

    logger.info("=" * 50)
    logger.info(f"Betadash 保活 | 邮箱: {mask_email(email)}")
    logger.info("=" * 50)

    for attempt in range(max_retries):
        if attempt > 0:
            logger.warning("已进行过一次尝试，不再重试以避免触发速率限制")
            break

        try:
            sb_kwargs = dict(
                uc=True,
                test=True,
                locale_code="en-US",
                headed=not is_linux(),
                user_data_dir=None,
                chromium_arg=",".join([
                    "--disable-blink-features=AutomationControlled",
                    # 软件 WebGL：Xvfb/无 GPU 环境下默认没有 WebGL，是 Turnstile 的明显自动化特征
                    "--enable-unsafe-swiftshader",
                    # 防止 QUIC(UDP) 绕过 socks5 代理直连暴露 runner 真实 IP
                    "--force-webrtc-ip-handling-policy=disable_non_proxied_udp",
                    "--disable-dev-shm-usage",
                    "--disable-quic",
                    # 关键：kiosk 全屏去掉地址栏/标签栏，视口高度从 ~605 变成 768。
                    # 之前 Turnstile 在视口 y=583..648，而 innerHeight 只有 ~605，
                    # 组件被视口底部裁掉、页面又滚不动，点屏幕 y=710 也够不到。
                    "--kiosk",
                ]),
            )
            if proxy:
                sb_kwargs["proxy"] = proxy

            with SB(**sb_kwargs) as sb:
                # 注意：不要在这里 set_window_size —— 会把 --kiosk 全屏退出，
                # 视口又缩回 ~605 高，Turnstile 再次被裁掉。

                init_status = handle_initial_page(sb, email)
                if init_status is None:
                    result["message"] = "Cloudflare 绕过失败或登录表单未找到"
                    result["screenshot"] = screenshot_path("02-cf-failed")
                    logger.warning(result["message"])
                    break

                if init_status == "need_login":
                    login_ok = fill_and_submit(sb, email, password)
                    if not login_ok:
                        result["message"] = "登录失败（凭据错误或提交异常）"
                        result["screenshot"] = screenshot_path("05-login-failed")
                        logger.warning(result["message"])
                        break

                nav_ok, server_id, screenshot = navigate_to_server(sb, email)

                if nav_ok:
                    result.update(
                        success=True,
                        message=f"服务器: {server_id}",
                        screenshot=screenshot,
                    )
                    logger.info("✅ 保活成功！")
                    return result

                if server_id == "NO_SERVER":
                    result.update(
                        success=True,
                        message="登录成功，但该账号下没有服务器（可能已被删除）",
                        screenshot=screenshot,
                    )
                    logger.warning("⚠️  账号保活成功（无服务器），请确认服务器状态")
                    return result
                else:
                    result.update(
                        message=f"导航失败: {server_id}",
                        screenshot=screenshot,
                    )
                    logger.error(f"导航失败 (code={server_id})，不再重试")
                    return result

        except Exception as e:
            logger.exception(f"执行异常: {e}")
            result["message"] = str(e)

    return result


# ================== 主程序 ==================
def main():
    email, password = parse_single_account()
    proxy = os.environ.get("PROXY_SERVER")
    display = setup_display()

    if is_linux():
        logger.warning(
            "⚠️ 检测到 Linux/Xvfb 环境：新版 Turnstile 即使完整伪装也会判 Verification failed，"
            "建议改用 GitHub Actions 的 windows-latest runner（有交互式桌面）。"
        )

    try:
        # 按出口 IP 匹配浏览器时区（Cloudflare 会比对 IP 地理与时区）
        global BROWSER_TIMEZONE
        if not BROWSER_TIMEZONE:
            try:
                ip = get_current_ip(proxy or "")
                if ip:
                    logger.info(f"📍 当前出口 IP: {ip}")
                    BROWSER_TIMEZONE = lookup_timezone(ip, proxy or "")
                    if BROWSER_TIMEZONE:
                        logger.info(f"🕒 按出口 IP 匹配时区: {BROWSER_TIMEZONE}")
            except Exception as e:
                logger.warning(f"获取出口 IP/时区失败: {e}")

        result = betadash_login(email, password, proxy, max_retries=1)

        notify_telegram(
            email=email,
            ok=result["success"],
            msg=result["message"],
            screenshot_file=result["screenshot"],
        )

        if result["success"]:
            logger.info("✅ 保活流程完成")
            sys.exit(0)
        else:
            logger.error("❌ 保活失败")
            sys.exit(1)

    finally:
        if display:
            display.stop()


if __name__ == "__main__":
    main()
