import os
import sys
import time
import json
import tempfile
import random
import requests
from datetime import datetime
from selenium import webdriver
from selenium.webdriver.common.by import By
from selenium.webdriver import ActionChains
from selenium.webdriver.chrome.options import Options
from selenium.webdriver.support.ui import WebDriverWait
from selenium.webdriver.support import expected_conditions as EC

# ===== Telegram 推送（环境变量名与青龙 sendNotify.py 保持一致）=====
# TG_BOT_TOKEN：机器人 Token；TG_USER_ID：接收人个人数字 ID（不支持群聊，兼容旧名 TG_CHAT_ID）
# 可选：TG_API_HOST（API 反代地址）；TG_PROXY_HOST / TG_PROXY_PORT / TG_PROXY_AUTH（HTTP 代理）
TG_BOT_TOKEN = os.environ.get("TG_BOT_TOKEN", "").strip()
TG_USER_ID = (os.environ.get("TG_USER_ID", "") or os.environ.get("TG_CHAT_ID", "")).strip()
TG_API_HOST = (os.environ.get("TG_API_HOST", "") or "https://api.telegram.org").strip().rstrip("/")
TG_PROXY_HOST = os.environ.get("TG_PROXY_HOST", "").strip()
TG_PROXY_PORT = os.environ.get("TG_PROXY_PORT", "").strip()
TG_PROXY_AUTH = os.environ.get("TG_PROXY_AUTH", "").strip()
TG_MAX_LEN = 3800  # Telegram 单条消息上限 4096，留出余量

# 🏭 嘉立创商城：固定环境变量 OSHW_COOKIE（X-JLC-AccessToken，多账号用逗号或换行分隔）
OSHW_COOKIE = os.environ.get("OSHW_COOKIE", "").strip()
JLC_ASSETS_URL = "https://m.jlc.com/api/appPlatform/center/assets/selectPersonalAssetsInfo"
JLC_SIGN_URL = "https://m.jlc.com/api/activity/sign/signIn?source=3"
JLC_SEVENTH_URL = "https://m.jlc.com/api/activity/sign/receiveVoucher"

def log(msg):
    print(f"[{datetime.now().strftime('%H:%M:%S')}] {msg}", flush=True)

def mask_account(value):
    """账号脱敏：保留前后各 2 位"""
    value = str(value or "")
    return value[:2] + "****" + value[-2:] if len(value) >= 4 else "****"

def parse_oshw_cookie(raw):
    """解析 OSHW_COOKIE：支持逗号 / 换行分隔的多个 AccessToken。
    若某一项是 Cookie 字符串，则尝试提取 X-JLC-AccessToken。
    """
    tokens = []
    text = (raw or "").replace("\r\n", "\n")
    for part in text.replace(",", "\n").split("\n"):
        item = part.strip()
        if not item or item.startswith("#"):
            continue
        lower = item.lower()
        if "x-jlc-accesstoken=" in lower:
            found = None
            for seg in item.split(";"):
                seg = seg.strip()
                if seg.lower().startswith("x-jlc-accesstoken="):
                    found = seg.split("=", 1)[1].strip()
                    break
            if found:
                tokens.append(found)
            else:
                tokens.append(item)
        else:
            tokens.append(item)
    return tokens

def sign_in_mall_with_token(token, account_index=1, retries=3, backoff=10):
    """🏭 嘉立创商城签到（与青龙 LCAutoSign.sign_in_jlc 一致，仅需 X-JLC-AccessToken）"""
    headers = {
        "X-JLC-AccessToken": token,
        "User-Agent": MOBILE_UA,
    }
    who = mask_account(token)
    for attempt in range(1, retries + 1):
        try:
            assets_resp = requests.get(JLC_ASSETS_URL, headers=headers, timeout=15)
            assets_resp.raise_for_status()
            assets = (assets_resp.json().get("data") or {})
            customer_code = assets.get("customerCode") or "未知"
            who = mask_account(customer_code)
            total_before = assets.get("integralVoucher", 0)

            sign_resp = requests.get(JLC_SIGN_URL, headers=headers, timeout=15)
            sign_resp.raise_for_status()
            result = sign_resp.json()
            if not result.get("success"):
                message = result.get("message", "未知错误")
                log(f"ℹ️ [商城账号{who}] {message}")
                if "已签到" in str(message) or "重复" in str(message):
                    return f"账号({who})：今日无新增金豆"
                return f"❌ 账号({who})：{message}"

            data = result.get("data") or {}
            gain = data.get("gainNum")
            if not data.get("status"):
                return f"账号({who})：今日无新增金豆"
            if gain:
                log(f"✅ [商城账号{who}] 获取 {gain} 个金豆")
                return f"✅ 账号({who})：获取{gain}个金豆，当前总数：{total_before + gain}"

            seventh = requests.get(JLC_SEVENTH_URL, headers=headers, timeout=15)
            seventh.raise_for_status()
            if seventh.json().get("success"):
                return f"🎉 账号({who})：第七天签到成功，当前金豆总数：{total_before + 8}"
            return f"账号({who})：今日无新增金豆"
        except requests.RequestException as error:
            log(f"⚠ [商城账号{who}] 第{attempt}次请求失败：{type(error).__name__}")
            if attempt < retries:
                time.sleep(backoff * attempt)
            else:
                return f"❌ 账号({who})：请求失败"
        except Exception as error:
            log(f"❌ [商城账号{who}] {type(error).__name__}: {error}")
            return f"❌ 账号({who})：{error}"
    return f"❌ 账号({who})：签到失败"

def tg_enabled():
    if not TG_BOT_TOKEN or not TG_USER_ID:
        return False
    if TG_USER_ID.startswith("-"):
        log("⚠ TG_USER_ID 看起来是群聊 ID，已跳过（仅支持个人私聊）")
        return False
    return True

def tg_proxies():
    if not (TG_PROXY_HOST and TG_PROXY_PORT):
        return None
    auth = f"{TG_PROXY_AUTH}@" if TG_PROXY_AUTH else ""
    proxy = f"http://{auth}{TG_PROXY_HOST}:{TG_PROXY_PORT}"
    return {"http": proxy, "https": proxy}

def split_tg_message(text, limit=TG_MAX_LEN):
    """按账号段落分割超长消息；单段仍超长则硬切"""
    if len(text) <= limit:
        return [text]
    chunks, cur = [], ""
    for block in text.split("\n\n"):
        block = block.strip("\n")
        while len(block) > limit:
            if cur:
                chunks.append(cur)
                cur = ""
            chunks.append(block[:limit])
            block = block[limit:]
        candidate = f"{cur}\n\n{block}" if cur else block
        if len(candidate) > limit:
            chunks.append(cur)
            cur = block
        else:
            cur = candidate
    if cur:
        chunks.append(cur)
    return chunks

def tg_send(text):
    """向个人私聊发送 Telegram 消息：超长自动分段，失败重试；返回是否全部发送成功"""
    if not tg_enabled():
        log("未配置 TG_BOT_TOKEN / TG_USER_ID（个人 ID），跳过 Telegram 推送")
        return False
    url = f"{TG_API_HOST}/bot{TG_BOT_TOKEN}/sendMessage"
    all_ok = True
    for index, chunk in enumerate(split_tg_message(text), 1):
        sent = False
        for attempt in range(1, 4):
            try:
                resp = requests.post(
                    url,
                    json={"chat_id": TG_USER_ID, "text": chunk, "disable_web_page_preview": True},
                    timeout=15,
                    proxies=tg_proxies(),
                )
                try:
                    data = resp.json()
                except ValueError:
                    data = {}
                if resp.ok and data.get("ok"):
                    sent = True
                    break
                desc = str(data.get("description", ""))[:200]
                log(f"⚠ TG 第 {index} 段发送失败（第 {attempt} 次）: HTTP {resp.status_code} {desc}")
                if resp.status_code in (400, 401, 403, 404):
                    break  # Token / 用户 ID 等配置问题，重试无意义
            except Exception as e:
                # 只输出异常类型，避免异常信息中的 URL（含 Token）被打印
                log(f"⚠ TG 第 {index} 段发送异常（第 {attempt} 次）: {type(e).__name__}")
            time.sleep(attempt * 3)
        all_ok = all_ok and sent
    return all_ok

def build_oshw_block(username, result):
    """开源平台账号块（与青龙脚本格式一致）"""
    return (f"🌟 立创开源硬件平台\n账号：{mask_account(username)}\n结果：{result}\n"
            f"时间：{datetime.now().strftime('%m-%d %H:%M')}")

def build_notify_text(oshw_blocks, jindou_lines):
    """标题 + 商城汇总 + 各开源平台账号块，块之间空行分隔"""
    notifications = []
    if jindou_lines:
        notifications.append("🏭 嘉立创商城\n" + "\n".join(jindou_lines))
    notifications.extend(oshw_blocks)
    return "嘉立创签到汇总\n\n" + "\n\n".join(notifications)

# 手机版 UA：m.jlc.com 对桌面 UA 会跳转到 www.jlc.com，拿不到 X-JLC-AccessToken
MOBILE_UA = ("Mozilla/5.0 (iPhone; CPU iPhone OS 17_2_1 like Mac OS X) "
             "AppleWebKit/605.1.15 (KHTML, like Gecko) Mobile/15E148 "
             "Html5Plus/1.0 (Immersed/20) JlcMobileApp")
OSHW_SIGN_PAGE = "https://oshwhub.com/sign_in"
OSHW_PROFILE_URL = "https://oshwhub.com/api/users/getSignInProfile"
OSHW_SIGN_URL = "https://oshwhub.com/api/users/signIn"
# 直接进入 passport 登录页（oshwhub 未登录时不一定会自动跳转，尤其是无头模式）
PASSPORT_LOGIN_URL = (
    "https://passport.jlc.com/login?appId=JLC_OSHWHUB"
    "&redirectUrl=https%3A%2F%2Foshwhub.com%2Fsign_in&backCode=1"
)

def oshwhub_sign_via_api(driver, account_index):
    """复用浏览器登录后的 Cookie，直接调用开源平台签到接口（参考 LCAutoSign.py）。
    返回 (状态, 说明)：状态 True=成功/已签到，False=失败，None=无法判断（未登录等）
    """
    try:
        ua = driver.execute_script("return navigator.userAgent;")
        session = requests.Session()
        for c in driver.get_cookies():
            session.cookies.set(c["name"], c["value"], domain=c.get("domain"), path=c.get("path", "/"))
        headers = {
            "User-Agent": ua,
            "Accept": "application/json, text/plain, */*",
            "Accept-Language": "zh-CN,zh;q=0.9",
            "Referer": OSHW_SIGN_PAGE,
        }

        def get_profile():
            resp = session.get(f"{OSHW_PROFILE_URL}?_t={int(time.time() * 1000)}", headers=headers, timeout=20)
            data = resp.json()
            if data.get("code") == 401:
                raise PermissionError("未登录或登录已失效")
            result = data.get("result")
            if not isinstance(result, dict):
                raise ValueError(f"返回数据异常: {data.get('message', data)}")
            return result

        before = get_profile()
        if before.get("isTodaySignIn"):
            msg = f"今日已签到，总积分 {before.get('total_point')}，本周 {before.get('week_signIn_days')} 天"
            log(f"账号 {account_index} - ✅ 开源平台(API) {msg}")
            return True, msg

        resp = session.post(OSHW_SIGN_URL, data={"_t": int(time.time() * 1000)}, headers=headers, timeout=20)
        sign_result = resp.json()
        after = get_profile()
        if after.get("isTodaySignIn") or sign_result.get("success"):
            gained = None
            if before.get("total_point") is not None and after.get("total_point") is not None:
                gained = after["total_point"] - before["total_point"]
            msg = f"签到成功，总积分 {after.get('total_point')}"
            if gained:
                msg += f"（+{gained}）"
            log(f"账号 {account_index} - ✅ 开源平台(API) {msg}")
            return True, msg
        msg = str(sign_result.get("message") or "签到失败")
        log(f"账号 {account_index} - ❌ 开源平台(API) {msg}")
        return False, msg
    except PermissionError as e:
        log(f"账号 {account_index} - ⚠ 开源平台(API) {e}")
        return None, str(e)
    except Exception as e:
        log(f"账号 {account_index} - ⚠ 开源平台(API) 调用异常: {e}")
        return None, str(e)

# 滑块选择器：阿里云验证码（当前登录页使用）
SLIDER_PAIRS = [
    ("#aliyunCaptcha-sliding-slider", "#aliyunCaptcha-sliding-body"),
    (".btn_slide", ".nc_scale"),
]

def _find_slider_here(driver):
    for handle_sel, track_sel in SLIDER_PAIRS:
        handles = driver.find_elements(By.CSS_SELECTOR, handle_sel)
        tracks = driver.find_elements(By.CSS_SELECTOR, track_sel)
        if handles and tracks and handles[0].is_displayed() and tracks[0].is_displayed():
            return handles[0], tracks[0]
    return None

def locate_slider(driver, timeout=20):
    """在主文档和所有 iframe 中查找滑块，找到后停留在该 frame 内返回 (handle, track)"""
    end = time.time() + timeout
    while time.time() < end:
        driver.switch_to.default_content()
        found = _find_slider_here(driver)
        if found:
            return found
        for frame in driver.find_elements(By.TAG_NAME, "iframe"):
            try:
                driver.switch_to.default_content()
                driver.switch_to.frame(frame)
                found = _find_slider_here(driver)
                if found:
                    return found
            except Exception:
                continue
        time.sleep(1)
    driver.switch_to.default_content()
    raise TimeoutError("主页面及所有 iframe 中均未找到 .btn_slide / .nc_scale")

def dump_slider_debug(driver, account_index):
    """滑块失败时导出主页面与各 iframe 的 HTML 及截图，便于定位选择器"""
    try:
        driver.switch_to.default_content()
        driver.save_screenshot(f"slider_debug_account_{account_index}.png")
        with open(f"slider_debug_main_account_{account_index}.html", "w", encoding="utf-8") as f:
            f.write(driver.page_source)
        frames = driver.find_elements(By.TAG_NAME, "iframe")
        log(f"账号 {account_index} - 页面 iframe 数量: {len(frames)}")
        for i in range(len(frames)):
            try:
                driver.switch_to.default_content()
                driver.switch_to.frame(driver.find_elements(By.TAG_NAME, "iframe")[i])
                with open(f"slider_debug_frame{i}_account_{account_index}.html", "w", encoding="utf-8") as f:
                    f.write(driver.page_source)
            except Exception as e:
                log(f"  iframe[{i}] 读取失败: {type(e).__name__}")
        driver.switch_to.default_content()
        log(f"账号 {account_index} - 已导出滑块调试文件 slider_debug_*")
    except Exception as e:
        log(f"账号 {account_index} - 导出滑块调试信息失败: {type(e).__name__}")
    finally:
        try:
            driver.switch_to.default_content()
        except Exception:
            pass

def human_track(distance):
    """拟人轨迹：变速、纵向微抖动、偶尔过冲回拉。返回 [(dx, dy, dt), ...]"""
    total_time = random.uniform(1.4, 2.2)
    n = random.randint(70, 110)
    overshoot = random.choice([0, 0, 3, 5, 7]) if distance > 100 else 0
    target = distance + overshoot
    pts = []
    y_offset = 0.0
    prev_x = 0
    for i in range(1, n + 1):
        t = i / n
        ease = 0.6 * (t * t * (3 - 2 * t)) + 0.4 * (1 - (1 - t) ** 2)
        x = round(target * ease + random.uniform(-0.8, 0.8))
        x = max(prev_x, min(x, target))
        y_offset = max(-4, min(4, y_offset + random.uniform(-0.6, 0.6)))
        pts.append((x, round(y_offset)))
        prev_x = x
    if overshoot:
        for k in range(1, 6):
            pts.append((round(target - (target - distance) * k / 5), round(y_offset)))
    dts = [random.uniform(0.6, 1.4) for _ in pts]
    s = sum(dts)
    return [(x, y, dt * total_time / s) for (x, y), dt in zip(pts, dts)]

def cdp_human_drag(driver, x0, y0, distance):
    """通过 CDP 发送真实鼠标事件拖动滑块（坐标为视口坐标）"""
    driver.execute_cdp_cmd("Input.dispatchMouseEvent", {"type": "mouseMoved", "x": x0 - 6, "y": y0 + 2, "button": "none"})
    time.sleep(random.uniform(0.3, 0.6))
    driver.execute_cdp_cmd("Input.dispatchMouseEvent", {"type": "mouseMoved", "x": x0, "y": y0, "button": "none"})
    time.sleep(random.uniform(0.2, 0.4))
    driver.execute_cdp_cmd("Input.dispatchMouseEvent", {"type": "mousePressed", "x": x0, "y": y0,
                                                        "button": "left", "clickCount": 1, "buttons": 1})
    time.sleep(random.uniform(0.1, 0.2))
    last = 0
    for dx, dy, dt in human_track(distance):
        driver.execute_cdp_cmd("Input.dispatchMouseEvent", {"type": "mouseMoved", "x": x0 + dx, "y": y0 + dy,
                                                            "button": "left", "buttons": 1})
        time.sleep(dt)
        last = dx
    time.sleep(random.uniform(0.15, 0.35))
    driver.execute_cdp_cmd("Input.dispatchMouseEvent", {"type": "mouseReleased", "x": x0 + last, "y": y0,
                                                        "button": "left", "clickCount": 1, "buttons": 0})

def aliyun_popup_visible(driver):
    """主文档中阿里云滑块弹窗是否仍可见"""
    try:
        driver.switch_to.default_content()
        return bool(driver.execute_script(
            "var e=document.querySelector('#aliyunCaptcha-sliding-slider');"
            "return !!e && e.getBoundingClientRect().width > 0;"))
    except Exception:
        return False

def solve_aliyun_slider(driver, account_index, max_attempts=3):
    """处理阿里云滑块：定位滑块 → 真实鼠标拟人拖动 → 检查弹窗是否消失，失败则重试。
    返回 True 表示验证通过（或无需验证），False 表示未通过。
    """
    for attempt in range(1, max_attempts + 1):
        try:
            handle, track = locate_slider(driver, timeout=20)
        except TimeoutError:
            if not aliyun_popup_visible(driver):
                log(f"账号 {account_index} - 未出现滑块验证，继续")
                return True
            raise
        rect = driver.execute_script(
            "var h=arguments[0].getBoundingClientRect(), t=arguments[1].getBoundingClientRect();"
            "return {x: h.x + h.width / 2, y: h.y + h.height / 2, d: (t.x + t.width) - (h.x + h.width)};",
            handle, track)
        driver.switch_to.default_content()
        log(f"账号 {account_index} - 检测到滑块验证码（第 {attempt} 次），拖动距离: {round(rect['d'])}px")
        cdp_human_drag(driver, rect["x"], rect["y"], rect["d"])
        time.sleep(4)
        if not aliyun_popup_visible(driver):
            log(f"账号 {account_index} - ✅ 滑块验证通过")
            return True
        log(f"账号 {account_index} - ⚠ 第 {attempt} 次滑块未通过，准备重试")
        time.sleep(random.uniform(2, 4))
    dump_slider_debug(driver, account_index)
    return False

def extract_token_from_cookies(driver):
    """从浏览器 Cookie 中尝试获取 X-JLC-AccessToken"""
    try:
        for c in driver.get_cookies():
            if c.get("name", "").lower() == "x-jlc-accesstoken" and c.get("value"):
                log(f"✅ 从 Cookie 提取到 token: {c['value'][:30]}...")
                return c["value"]
    except Exception as e:
        log(f"❌ 从 Cookie 提取 token 失败: {e}")
    return None

def extract_token_from_local_storage(driver):
    """直接从 localStorage 提取 X-JLC-AccessToken"""
    try:
        token = driver.execute_script("return window.localStorage.getItem('X-JLC-AccessToken');")
        if token:
            log(f"✅ 成功从 localStorage 提取 token: {token[:30]}...")
            return token
        else:
            log("❌ localStorage 中未找到 X-JLC-AccessToken")
            # 尝试其他可能的键名
            alternative_keys = [
                "x-jlc-accesstoken",
                "accessToken", 
                "token",
                "jlc-token"
            ]
            for key in alternative_keys:
                token = driver.execute_script(f"return window.localStorage.getItem('{key}');")
                if token:
                    log(f"✅ 从 localStorage 的 {key} 提取到 token: {token[:30]}...")
                    return token
    except Exception as e:
        log(f"❌ 从 localStorage 提取 token 失败: {e}")
    
    return None

def extract_secretkey_from_devtools(driver):
    """使用 DevTools 从网络请求中提取 secretkey"""
    secretkey = None
    
    try:
        # 获取性能日志
        logs = driver.get_log('performance')
        
        for entry in logs:
            try:
                message = json.loads(entry['message'])
                message_type = message.get('message', {}).get('method', '')
                
                # 检查网络请求
                if message_type == 'Network.requestWillBeSent':
                    request = message.get('message', {}).get('params', {}).get('request', {})
                    url = request.get('url', '')
                    
                    # 检查所有 m.jlc.com 的请求
                    if 'm.jlc.com' in url:
                        headers = request.get('headers', {})
                        # 尝试多种可能的键名
                        secretkey = (
                            headers.get('secretkey') or 
                            headers.get('SecretKey') or
                            headers.get('secretKey') or
                            headers.get('SECRETKEY')
                        )
                        
                        if secretkey:
                            log(f"✅ 从请求中提取到 secretkey: {secretkey[:20]}... (URL: {url.split('/')[-1]}...)")
                            break
                
                # 检查网络响应
                elif message_type == 'Network.responseReceived':
                    response = message.get('message', {}).get('params', {}).get('response', {})
                    url = response.get('url', '')
                    
                    if 'm.jlc.com' in url:
                        headers = response.get('requestHeaders', {})
                        secretkey = (
                            headers.get('secretkey') or 
                            headers.get('SecretKey') or
                            headers.get('secretKey') or
                            headers.get('SECRETKEY')
                        )
                        
                        if secretkey:
                            log(f"✅ 从响应中提取到 secretkey: {secretkey[:20]}... (URL: {url.split('/')[-1]}...)")
                            break
                            
            except Exception as e:
                continue
                
    except Exception as e:
        log(f"❌ DevTools 提取 secretkey 出错: {e}")
    
    return secretkey

def _fmt_num(value):
    try:
        f = float(value)
        return str(int(f)) if f.is_integer() else str(f)
    except (TypeError, ValueError):
        return str(value)

class JLCClient:
    """嘉立创 API 客户端"""
    
    def __init__(self, access_token, secretkey, account_index):
        self.base_url = "https://m.jlc.com"
        self.headers = {
            'user-agent': MOBILE_UA,
            'x-jlc-clienttype': 'WEB',
            'accept': 'application/json, text/plain, */*',
            'x-jlc-accesstoken': access_token,
            'Referer': 'https://m.jlc.com/mapp/pages/my/index',
        }
        # secretkey 提取不到时仅凭 token 尝试（参考脚本只需 X-JLC-AccessToken）
        if secretkey:
            self.headers['secretkey'] = secretkey
        self.account_index = account_index
        self.message = ""
        self.customer_code = None
        self.gain = 0
        self.total = None
        self.already_signed = False
        self.error = ""
        
    def get_random_user_agent(self):
        """获取随机 User-Agent"""
        user_agents = [
            'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36',
            'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36',
            'Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36'
        ]
        return random.choice(user_agents)
    
    def send_request(self, url, method='GET', data=None):
        """发送 API 请求"""
        try:
            if method.upper() == 'GET':
                response = requests.get(url, headers=self.headers, timeout=10)
            else:
                response = requests.post(url, headers=self.headers, json=data, timeout=10)
            
            try:
                return response.json()
            except ValueError:
                # 非 JSON 通常是风控/WAF 拦截页，记录状态与片段便于排查
                snippet = response.text[:150].replace("\n", " ")
                log(f"账号 {self.account_index} - ❌ 非 JSON 响应 HTTP {response.status_code} "
                    f"({response.headers.get('content-type', '')}): {snippet}")
                return None
        except Exception as e:
            log(f"账号 {self.account_index} - ❌ 请求失败 ({url}): {e}")
            return None
    
    def get_user_info(self):
        """获取用户信息"""
        log(f"账号 {self.account_index} - 获取用户信息...")
        url = f"{self.base_url}/api/appPlatform/center/setting/selectPersonalInfo"
        data = self.send_request(url)
        
        if data and data.get('success'):
            customer_code = data.get('data', {}).get('customerCode', '未知')
            log(f"账号 {self.account_index} - 用户编号: {customer_code}")
            self.customer_code = customer_code
            self.message += f"用户编号: {customer_code}\n"
            return True
        else:
            log(f"账号 {self.account_index} - ❌ 获取用户信息失败: {data}")
            self.error = "获取用户信息失败"
            return False
    
    def check_sign_status(self):
        """检查签到状态"""
        log(f"账号 {self.account_index} - 检查签到状态...")
        url = f"{self.base_url}/api/activity/sign/getCurrentUserSignInConfig"
        data = self.send_request(url)
        
        if data and data.get('success'):
            have_sign_in = data.get('data', {}).get('haveSignIn', False)
            if have_sign_in:
                log(f"账号 {self.account_index} - ✅ 今日已签到")
                self.already_signed = True
                self.message += "今日已签到\n"
                return True
            else:
                log(f"账号 {self.account_index} - 今日未签到")
                return False
        else:
            log(f"账号 {self.account_index} - ❌ 检查签到状态失败: {data}")
            self.error = "检查签到状态失败"
            return None
    
    def sign_in(self):
        """执行签到"""
        log(f"账号 {self.account_index} - 执行签到...")
        url = f"{self.base_url}/api/activity/sign/signIn?source=4"
        data = self.send_request(url)
        
        if data and data.get('success'):
            gain_num = data.get('data', {}).get('gainNum')
            if gain_num:
                log(f"账号 {self.account_index} - ✅ 签到成功，金豆+{gain_num}")
                self.gain = gain_num
                self.message += f"签到成功，金豆+{gain_num}\n"
                return True
            else:
                log(f"账号 {self.account_index} - 有奖励可领取，先领取奖励")
                return self.receive_voucher()
        else:
            log(f"账号 {self.account_index} - ❌ 签到失败: {data}")
            self.error = "签到失败"
            return False
    
    def receive_voucher(self):
        """领取奖励"""
        log(f"账号 {self.account_index} - 领取奖励...")
        url = f"{self.base_url}/api/activity/sign/receiveVoucher"
        data = self.send_request(url)
        
        if data and data.get('success'):
            log(f"账号 {self.account_index} - ✅ 领取成功")
            self.message += "领取成功\n"
            # 领取奖励后再次签到
            time.sleep(random.randint(1, 2))
            return self.sign_in()
        else:
            log(f"账号 {self.account_index} - ❌ 领取奖励失败: {data}")
            self.error = "领取奖励失败"
            return False
    
    def get_points(self):
        """获取金豆数量"""
        log(f"账号 {self.account_index} - 获取金豆数量...")
        url = f"{self.base_url}/api/activity/front/getCustomerIntegral"
        data = self.send_request(url)
        
        if data and data.get('success'):
            integral_voucher = data.get('data', {}).get('integralVoucher', 0)
            log(f"账号 {self.account_index} - 当前金豆: {integral_voucher}")
            self.total = integral_voucher
            self.message += f"当前金豆: {integral_voucher}\n\n"
            return integral_voucher
        else:
            log(f"账号 {self.account_index} - ❌ 获取金豆数量失败: {data}")
            return 0
    
    def result_text(self, ok):
        """金豆结果行（与青龙脚本风格一致）"""
        who = mask_account(self.customer_code) if self.customer_code else f"序号{self.account_index}"
        if not ok:
            return f"❌ 账号({who})：{self.error or '金豆签到失败'}"
        total = f"，当前总数：{_fmt_num(self.total)}" if self.total is not None else ""
        if self.gain:
            return f"✅ 账号({who})：获取{_fmt_num(self.gain)}个金豆{total}"
        if self.already_signed:
            return f"账号({who})：今日无新增金豆"
        return f"✅ 账号({who})：签到完成{total}"

    def execute_full_process(self):
        """执行完整的金豆签到流程"""
        log(f"账号 {self.account_index} - 开始完整金豆签到流程")
        
        # 1. 获取用户信息
        if not self.get_user_info():
            return False
        
        time.sleep(random.randint(1, 2))
        
        # 2. 检查签到状态
        sign_status = self.check_sign_status()
        if sign_status is None:
            return False
        
        if not sign_status:
            # 3. 执行签到
            time.sleep(random.randint(2, 3))
            if not self.sign_in():
                return False
        
        time.sleep(random.randint(1, 2))
        
        # 4. 获取金豆数量
        self.get_points()
        
        return True

def navigate_and_interact_m_jlc(driver, account_index):
    """在 m.jlc.com 进行导航和交互以触发网络请求"""
    log(f"账号 {account_index} - 在 m.jlc.com 进行交互操作...")
    
    try:
        # 等待页面加载
        WebDriverWait(driver, 15).until(
            EC.presence_of_element_located((By.TAG_NAME, "body"))
        )
        
        # 滚动页面
        driver.execute_script("window.scrollTo(0, 300);")
        time.sleep(2)
        
        # 尝试点击可能的导航元素
        nav_selectors = [
            "//div[contains(text(), '我的')]",
            "//div[contains(text(), '个人中心')]",
            "//div[contains(text(), '用户中心')]",
            "//a[contains(@href, 'user')]",
            "//a[contains(@href, 'center')]",
            "//div[@class='tabbar']//div[contains(text(), '我的')]",
            "//div[@class='footer']//div[contains(text(), '我的')]"
        ]
        
        for selector in nav_selectors:
            try:
                element = WebDriverWait(driver, 5).until(
                    EC.element_to_be_clickable((By.XPATH, selector))
                )
                element.click()
                log(f"账号 {account_index} - 点击导航元素: {selector}")
                time.sleep(3)
                break
            except:
                continue
        
        # 再次滚动
        driver.execute_script("window.scrollTo(0, 500);")
        time.sleep(2)
        
        # 尝试刷新页面
        driver.refresh()
        time.sleep(5)
        
    except Exception as e:
        log(f"账号 {account_index} - 交互操作出错: {e}")

def sign_in_account(username, password, account_index, total_accounts, mall_token=None):
    """为单个账号执行完整的签到流程。mall_token 来自 OSHW_COOKIE 时，商城签到走固定 Token。"""
    log(f"开始处理账号 {account_index}/{total_accounts}")
    
    chrome_options = Options()
    chrome_options.add_argument("--headless=new")
    chrome_options.add_argument("--no-sandbox")
    chrome_options.add_argument("--disable-dev-shm-usage")
    chrome_options.add_argument("--disable-gpu")
    chrome_options.add_argument("--window-size=1920,1080")
    chrome_options.add_argument(f"--user-data-dir={tempfile.mkdtemp()}")
    chrome_options.add_argument("--disable-blink-features=AutomationControlled")
    chrome_options.add_experimental_option("excludeSwitches", ["enable-automation"])
    chrome_options.add_experimental_option('useAutomationExtension', False)
    # Selenium 4：通过 set_capability 启用性能日志（desired_capabilities 已移除）
    chrome_options.set_capability('goog:loggingPrefs', {'performance': 'ALL'})

    chrome_options.add_argument("--lang=zh-CN")

    driver = webdriver.Chrome(options=chrome_options)
    try:
        # 去掉 UA 中的 Headless 标记，并对所有新页面隐藏 webdriver 特征
        real_ua = driver.execute_script("return navigator.userAgent;")
        driver.execute_cdp_cmd("Network.setUserAgentOverride", {
            "userAgent": real_ua.replace("HeadlessChrome", "Chrome"),
            "acceptLanguage": "zh-CN,zh;q=0.9",
        })
        # 删除 ChromeDriver 注入的 cdc_* 全局变量（阿里云风控据此判定自动化环境，会导致滑块必失败）
        driver.execute_cdp_cmd("Page.addScriptToEvaluateOnNewDocument", {
            "source": (
                "Object.defineProperty(navigator, 'webdriver', {get: () => undefined});"
                "for (const o of [document, window]) { for (const k of Object.getOwnPropertyNames(o)) {"
                "  if (/cdc_/.test(k)) { try { delete o[k]; } catch (e) {} } } }"
            )
        })
    except Exception as e:
        log(f"账号 {account_index} - ⚠ 浏览器伪装设置失败: {e}")
    
    wait = WebDriverWait(driver, 25)
    account_success = False
    jlc_message = ""
    DEFAULT_OSHW = "❌ 未完成"
    DEFAULT_JINDOU = "未执行金豆签到"
    oshw_text = DEFAULT_OSHW
    jindou_text = DEFAULT_JINDOU
    login_hint = ""

    try:
        # 1. 打开签到页
        driver.get("https://oshwhub.com/sign_in")
        log(f"账号 {account_index} - 已打开 JLC 签到页")
        
        # 等待 oshwhub 自动跳转到登录页（最多 20 秒）
        for _ in range(10):
            time.sleep(2)
            if "passport.jlc.com" in driver.current_url:
                break
        current_url = driver.current_url

        # 未自动跳转时（页面只显示“登录”链接），直接进入登录页
        if "passport.jlc.com" not in current_url:
            log(f"账号 {account_index} - 未自动跳转登录页，直接打开登录页")
            driver.get(PASSPORT_LOGIN_URL)
            time.sleep(5)
            current_url = driver.current_url

        # 2. 登录流程
        if "passport.jlc.com" in current_url:
            log(f"账号 {account_index} - 检测到未登录状态，正在执行登录流程...")

            try:
                # 切换到账号登录
                phone_btn = wait.until(
                    EC.element_to_be_clickable((By.XPATH, '//button[contains(text(),"账号登录")]'))
                )
                phone_btn.click()
                log(f"账号 {account_index} - 已切换账号登录")
                time.sleep(3)
            except Exception as e:
                log(f"账号 {account_index} - 账号登录按钮可能已默认选中: {e}")

            # 输入账号密码
            try:
                user_input = wait.until(
                    EC.presence_of_element_located((By.XPATH, '//input[@placeholder="请输入手机号码 / 客户编号 / 邮箱"]'))
                )
                user_input.clear()
                user_input.send_keys(username)

                pwd_input = wait.until(
                    EC.presence_of_element_located((By.XPATH, '//input[@type="password"]'))
                )
                pwd_input.clear()
                pwd_input.send_keys(password)
                log(f"账号 {account_index} - 已输入账号密码")
            except Exception as e:
                log(f"账号 {account_index} - ❌ 登录输入框未找到: {e}")
                oshw_text = "❌ 登录失败：输入框未找到"
                return False, oshw_text, jindou_text

            # 点击登录
            try:
                login_btn = wait.until(
                    EC.element_to_be_clickable((By.CSS_SELECTOR, "button.submit"))
                )
                login_btn.click()
                log(f"账号 {account_index} - 已点击登录按钮")
            except Exception as e:
                log(f"账号 {account_index} - ❌ 登录按钮定位失败: {e}")
                oshw_text = "❌ 登录失败：按钮定位失败"
                return False, oshw_text, jindou_text

            # 处理滑块验证（阿里云验证码，失败自动重试）
            time.sleep(8)
            solve_aliyun_slider(driver, account_index)
            driver.switch_to.default_content()

            # 等待跳转
            log(f"账号 {account_index} - 等待登录跳转...")
            for i in range(25):
                current_url = driver.current_url
                if "oshwhub.com" in current_url and "passport.jlc.com" not in current_url:
                    log(f"账号 {account_index} - 成功跳转回签到页面")
                    break
                time.sleep(2)
            else:
                log(f"账号 {account_index} - ❌ 登录后未跳转，可能是滑块验证未通过或账号密码错误")
                try:
                    driver.save_screenshot(f"login_failed_account_{account_index}.png")
                    err_text = driver.execute_script(
                        "var e=document.querySelector('.el-message, .el-form-item__error, [class*=error]');"
                        "return e ? e.innerText : '';"
                    )
                    if err_text:
                        log(f"账号 {account_index} - 页面提示: {err_text}")
                        login_hint = f"页面提示：{err_text}"
                except Exception:
                    pass
                oshw_text = "❌ 登录失败：未跳转（滑块/密码问题）" + (f"，{login_hint}" if login_hint else "")
                return False, oshw_text, jindou_text

        # 3. 开源平台签到
        log(f"账号 {account_index} - 等待签到页加载...")
        time.sleep(5)

        try:
            driver.refresh()
            time.sleep(4)
        except:
            pass

        # 执行开源平台签到：优先走接口（复用登录 Cookie），失败再点页面按钮
        oshwhub_success = False
        api_ok, api_msg = oshwhub_sign_via_api(driver, account_index)
        if api_ok:
            oshwhub_success = True
            account_success = True
            oshw_text = f"✅ {api_msg}"
        else:
            log(f"账号 {account_index} - 接口签到未成功({api_msg})，尝试点击页面按钮")
            try:
                sign_btn = wait.until(
                    EC.element_to_be_clickable((
                        By.XPATH,
                        '//*[contains(normalize-space(text()),"立即签到") '
                        'or contains(@title,"立即签到")]'
                    ))
                )
                try:
                    sign_btn.click()
                except Exception:
                    driver.execute_script("arguments[0].click();", sign_btn)
                time.sleep(3)
                log(f"账号 {account_index} - ✅ 开源平台签到成功！")
                oshwhub_success = True
                account_success = True
                oshw_text = "✅ 签到成功"
            except Exception as e:
                log(f"账号 {account_index} - ⚠ 开源平台签到按钮: {type(e).__name__}")
                try:
                    driver.find_element(By.XPATH, '//*[contains(text(),"已签到")]')
                    log(f"账号 {account_index} - ✅ 今天已经在开源平台签到过了！")
                    oshwhub_success = True
                    account_success = True
                    oshw_text = "✅ 今日已签到"
                except Exception:
                    log(f"账号 {account_index} - ❌ 开源平台签到失败")
                    oshw_text = f"❌ 签到失败（{api_msg}）"

        time.sleep(3)

        # 4. 金豆 / 商城签到
        if mall_token:
            log(f"账号 {account_index} - 使用 OSHW_COOKIE 固定 Token 进行商城签到")
            jindou_text = sign_in_mall_with_token(mall_token, account_index)
            jlc_message = jindou_text
            log(f"账号 {account_index} - 商城签到结果: {jindou_text}")
        else:
            log(f"账号 {account_index} - 未配置对应 OSHW_COOKIE，尝试从浏览器提取 token...")
            # 跳转到 m.jlc.com（手机 UA，避免被重定向到 www.jlc.com）
            driver.execute_cdp_cmd("Network.setUserAgentOverride", {
                "userAgent": MOBILE_UA,
                "acceptLanguage": "zh-CN,zh;q=0.9",
            })
            driver.get("https://m.jlc.com/")
            log(f"账号 {account_index} - 已访问 m.jlc.com，等待页面加载...")
            time.sleep(15)
            navigate_and_interact_m_jlc(driver, account_index)
            access_token = extract_token_from_local_storage(driver) or extract_token_from_cookies(driver)
            secretkey = extract_secretkey_from_devtools(driver)
            if access_token:
                log(f"账号 {account_index} - ✅ 成功提取 token" + ("和 secretkey" if secretkey else "（无 secretkey）"))
                log(f"  Token: {access_token[:30]}...")
                if secretkey:
                    log(f"  SecretKey: {secretkey[:20]}...")
                jlc_client = JLCClient(access_token, secretkey, account_index)
                jindou_success = jlc_client.execute_full_process()
                jlc_message = jlc_client.message
                if jindou_success:
                    log(f"账号 {account_index} - ✅ 金豆签到流程完成")
                    jindou_text = jlc_client.result_text(True)
                else:
                    log(f"账号 {account_index} - ❌ 金豆签到流程失败")
                    jindou_text = jlc_client.result_text(False)
            else:
                log(f"账号 {account_index} - ❌ 无法提取到 token，跳过金豆签到")
                jindou_text = f"❌ 账号({mask_account(username)})：无法提取 token，已跳过"
                try:
                    storage_keys = driver.execute_script("return Object.keys(window.localStorage);")
                    log(f"账号 {account_index} - 当前地址: {driver.current_url}")
                    log(f"账号 {account_index} - localStorage 键: {storage_keys}")
                    with open(f"debug_page_account_{account_index}.html", "w", encoding="utf-8") as f:
                        f.write(driver.page_source)
                    driver.save_screenshot(f"debug_screenshot_account_{account_index}.png")
                    log(f"账号 {account_index} - 已保存调试信息")
                except Exception as e:
                    log(f"账号 {account_index} - 保存调试信息失败: {e}")

    except Exception as e:
        log(f"账号 {account_index} - ❌ 程序执行错误: {e}")
        if oshw_text == DEFAULT_OSHW:
            oshw_text = f"❌ 程序异常：{type(e).__name__}"
        if jindou_text == DEFAULT_JINDOU:
            jindou_text = f"❌ 程序异常：{type(e).__name__}"
        try:
            driver.save_screenshot(f"error_screenshot_account_{account_index}.png")
        except:
            pass

    finally:
        driver.quit()
        log(f"账号 {account_index} - 浏览器已关闭")
    
    # 输出账号处理结果
    if jlc_message:
        log(f"账号 {account_index} - 金豆签到结果:\n{jlc_message}")

    return account_success, oshw_text, jindou_text

def main():
    if len(sys.argv) < 3:
        print("用法: python script.py 账号1,账号2,账号3... 密码1,密码2,密码3...")
        print("示例: python script.py user1,user2,user3 pwd1,pwd2,pwd3")
        sys.exit(1)
    
    usernames = [u.strip() for u in sys.argv[1].split(',') if u.strip()]
    passwords = [p.strip() for p in sys.argv[2].split(',') if p.strip()]
    
    if len(usernames) != len(passwords):
        log("❌ 错误: 账号和密码数量不匹配!")
        sys.exit(1)
    
    mall_tokens = parse_oshw_cookie(OSHW_COOKIE)
    total_accounts = len(usernames)
    log(f"开始处理 {total_accounts} 个账号的签到任务")
    if mall_tokens:
        log(f"已配置 OSHW_COOKIE，商城签到使用固定 Token（{len(mall_tokens)} 个）")
    else:
        log("未配置 OSHW_COOKIE，商城签到将尝试从浏览器提取 token")
    if TG_BOT_TOKEN and TG_USER_ID and not TG_USER_ID.startswith("-"):
        log("已启用 Telegram 个人私聊推送")
    else:
        log("未配置 TG_BOT_TOKEN / TG_USER_ID（个人 ID），跳过 Telegram 推送")
    
    success_count = 0
    failed_accounts = []
    oshw_blocks = []
    jindou_lines = []
    
    for i, (username, password) in enumerate(zip(usernames, passwords), 1):
        log(f"开始处理第 {i} 个账号")
        
        try:
            mall_token = mall_tokens[i - 1] if i - 1 < len(mall_tokens) else None
            success, oshw_text, jindou_text = sign_in_account(
                username, password, i, total_accounts, mall_token=mall_token)
        except Exception as e:
            log(f"❌ 第 {i} 个账号运行异常: {type(e).__name__}")
            success = False
            oshw_text = f"❌ 运行异常：{type(e).__name__}"
            jindou_text = f"❌ 账号({mask_account(username)})：未执行，{type(e).__name__}"
        oshw_blocks.append(build_oshw_block(username, oshw_text))
        jindou_lines.append(jindou_text)
        
        if success:
            success_count += 1
            log(f"✅ 第 {i} 个账号签到成功")
        else:
            failed_accounts.append(i)
            log(f"❌ 第 {i} 个账号签到失败")
        
        if i < total_accounts:
            wait_time = random.randint(15, 40)
            log(f"等待 {wait_time} 秒后处理下一个账号...")
            time.sleep(wait_time)
    
    # 输出总结
    log("=" * 50)
    log("签到任务完成总结:")
    log(f"总账号数: {total_accounts}")
    log(f"成功数: {success_count}")
    log(f"失败数: {len(failed_accounts)}")
    
    if failed_accounts:
        log(f"失败的账号序号: {', '.join(map(str, failed_accounts))}")
    else:
        log("✅ 所有账号签到成功!")
    log("=" * 50)

    # OSHW_COOKIE 多余的 Token：单独补跑商城签到
    if len(mall_tokens) > total_accounts:
        log(f"OSHW_COOKIE 还有 {len(mall_tokens) - total_accounts} 个多余 Token，单独执行商城签到")
        for extra_i, token in enumerate(mall_tokens[total_accounts:], total_accounts + 1):
            line = sign_in_mall_with_token(token, extra_i)
            jindou_lines.append(line)
            log(f"多余 Token #{extra_i} 结果: {line}")
            time.sleep(random.randint(2, 5))

    # 推送 Telegram 汇总（个人私聊）
    notify_text = build_notify_text(oshw_blocks, jindou_lines)
    log("推送内容:\n" + notify_text)
    if tg_send(notify_text):
        log("✅ 已推送 Telegram 汇总")


if __name__ == "__main__":
    main()
