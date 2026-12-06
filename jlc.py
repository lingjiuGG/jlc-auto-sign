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

# Telegram 个人私聊通知（不发群）：TG_BOT_TOKEN + TG_USER_ID
# TG_USER_ID 为个人数字 ID（正数）；兼容旧名 TG_CHAT_ID
TG_BOT_TOKEN = os.environ.get("TG_BOT_TOKEN", "").strip()
TG_USER_ID = (
    os.environ.get("TG_USER_ID", "").strip()
    or os.environ.get("TG_CHAT_ID", "").strip()
)

def log(msg):
    print(f"[{datetime.now().strftime('%H:%M:%S')}] {msg}", flush=True)

def tg_send(text):
    """仅向个人私聊发送 Telegram 消息；未配置或配置为群 ID 时跳过"""
    if not TG_BOT_TOKEN or not TG_USER_ID:
        return False
    # 群/超级群 chat_id 一般为负数或 -100 开头，拒绝发送
    if TG_USER_ID.startswith("-"):
        log("⚠ TG_USER_ID 看起来是群聊 ID，已跳过（仅支持个人私聊）")
        return False
    try:
        url = f"https://api.telegram.org/bot{TG_BOT_TOKEN}/sendMessage"
        resp = requests.post(
            url,
            json={
                "chat_id": TG_USER_ID,
                "text": text,
                "disable_web_page_preview": True,
            },
            timeout=15,
        )
        if resp.ok and resp.json().get("ok"):
            return True
        log(f"⚠ TG 发送失败: {resp.text[:200]}")
        return False
    except Exception as e:
        log(f"⚠ TG 发送异常: {e}")
        return False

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

class JLCClient:
    """嘉立创 API 客户端"""
    
    def __init__(self, access_token, secretkey, account_index):
        self.base_url = "https://m.jlc.com"
        self.headers = {
            'user-agent': self.get_random_user_agent(),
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
            
            return response.json()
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
            self.message += f"用户编号: {customer_code}\n"
            return True
        else:
            log(f"账号 {self.account_index} - ❌ 获取用户信息失败: {data}")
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
                self.message += "今日已签到\n"
                return True
            else:
                log(f"账号 {self.account_index} - 今日未签到")
                return False
        else:
            log(f"账号 {self.account_index} - ❌ 检查签到状态失败: {data}")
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
                self.message += f"签到成功，金豆+{gain_num}\n"
                return True
            else:
                log(f"账号 {self.account_index} - 有奖励可领取，先领取奖励")
                return self.receive_voucher()
        else:
            log(f"账号 {self.account_index} - ❌ 签到失败: {data}")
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
            return False
    
    def get_points(self):
        """获取金豆数量"""
        log(f"账号 {self.account_index} - 获取金豆数量...")
        url = f"{self.base_url}/api/activity/front/getCustomerIntegral"
        data = self.send_request(url)
        
        if data and data.get('success'):
            integral_voucher = data.get('data', {}).get('integralVoucher', 0)
            log(f"账号 {self.account_index} - 当前金豆: {integral_voucher}")
            self.message += f"当前金豆: {integral_voucher}\n\n"
            return integral_voucher
        else:
            log(f"账号 {self.account_index} - ❌ 获取金豆数量失败: {data}")
            return 0
    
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

def sign_in_account(username, password, account_index, total_accounts):
    """为单个账号执行完整的签到流程"""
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
        driver.execute_cdp_cmd("Page.addScriptToEvaluateOnNewDocument", {
            "source": "Object.defineProperty(navigator, 'webdriver', {get: () => undefined});"
        })
    except Exception as e:
        log(f"账号 {account_index} - ⚠ 浏览器伪装设置失败: {e}")
    
    wait = WebDriverWait(driver, 25)
    account_success = False
    jlc_message = ""
    report_lines = [f"【账号 {account_index}】"]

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
                report_lines.append(f"❌ 登录失败: 输入框未找到")
                return False, "\n".join(report_lines)

            # 点击登录
            try:
                login_btn = wait.until(
                    EC.element_to_be_clickable((By.CSS_SELECTOR, "button.submit"))
                )
                login_btn.click()
                log(f"账号 {account_index} - 已点击登录按钮")
            except Exception as e:
                log(f"账号 {account_index} - ❌ 登录按钮定位失败: {e}")
                report_lines.append(f"❌ 登录失败: 按钮定位失败")
                return False, "\n".join(report_lines)

            # 处理滑块验证
            time.sleep(8)
            try:
                slider = wait.until(
                    EC.element_to_be_clickable((By.CSS_SELECTOR, ".btn_slide"))
                )
                
                track = wait.until(
                    EC.presence_of_element_located((By.CSS_SELECTOR, ".nc_scale"))
                )
                
                track_width = track.size['width']
                slider_width = slider.size['width']
                move_distance = track_width - slider_width - 10
                
                log(f"账号 {account_index} - 检测到滑块验证码，滑动距离: {move_distance}px")
                
                actions = ActionChains(driver)
                actions.click_and_hold(slider).perform()
                time.sleep(0.5)
                
                # 分段滑动
                quick_steps = int(move_distance * 0.7)
                for i in range(quick_steps):
                    if i % 10 == 0:
                        time.sleep(0.01)
                    actions.move_by_offset(1, 0).perform()
                
                time.sleep(0.2)
                
                slow_steps = move_distance - quick_steps
                for i in range(slow_steps):
                    if i % 3 == 0:
                        time.sleep(0.02)
                    y_offset = 1 if i % 2 == 0 else -1 if i % 5 == 0 else 0
                    actions.move_by_offset(1, y_offset).perform()
                
                actions.release().perform()
                log(f"账号 {account_index} - 滑块拖动完成")
                time.sleep(5)
                
            except Exception as e:
                log(f"账号 {account_index} - 滑块验证处理: {e}")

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
                        report_lines.append(f"页面提示: {err_text}")
                except Exception:
                    pass
                report_lines.append("❌ 登录失败: 未跳转（滑块/密码问题）")
                return False, "\n".join(report_lines)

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
            report_lines.append(f"✅ 开源平台: {api_msg}")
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
                report_lines.append("✅ 开源平台: 签到成功")
            except Exception as e:
                log(f"账号 {account_index} - ⚠ 开源平台签到按钮: {type(e).__name__}")
                try:
                    driver.find_element(By.XPATH, '//*[contains(text(),"已签到")]')
                    log(f"账号 {account_index} - ✅ 今天已经在开源平台签到过了！")
                    oshwhub_success = True
                    account_success = True
                    report_lines.append("✅ 开源平台: 今日已签到")
                except Exception:
                    log(f"账号 {account_index} - ❌ 开源平台签到失败")
                    report_lines.append(f"❌ 开源平台: 签到失败（{api_msg}）")

        time.sleep(3)

        # 4. 金豆签到流程
        log(f"账号 {account_index} - 开始金豆签到流程...")
        
        # 跳转到 m.jlc.com
        driver.get("https://m.jlc.com/")
        log(f"账号 {account_index} - 已访问 m.jlc.com，等待页面加载...")
        
        # 延长等待时间
        time.sleep(15)
        
        # 进行交互操作以触发网络请求
        navigate_and_interact_m_jlc(driver, account_index)
        
        # 提取 token (从 localStorage)
        access_token = extract_token_from_local_storage(driver) or extract_token_from_cookies(driver)
        
        # 提取 secretkey (从 DevTools)，提取不到也允许仅用 token 尝试
        secretkey = extract_secretkey_from_devtools(driver)
        
        if access_token:
            log(f"账号 {account_index} - ✅ 成功提取 token" + ("和 secretkey" if secretkey else "（无 secretkey）"))
            log(f"  Token: {access_token[:30]}...")
            if secretkey:
                log(f"  SecretKey: {secretkey[:20]}...")
            
            # 创建 JLC 客户端并执行完整流程
            jlc_client = JLCClient(access_token, secretkey, account_index)
            jindou_success = jlc_client.execute_full_process()
            jlc_message = jlc_client.message
            
            if jindou_success:
                account_success = account_success and True
                log(f"账号 {account_index} - ✅ 金豆签到流程完成")
                report_lines.append("✅ 金豆签到: 完成")
            else:
                log(f"账号 {account_index} - ❌ 金豆签到流程失败")
                report_lines.append("❌ 金豆签到: 失败")
            if jlc_message:
                report_lines.append(jlc_message.strip())
        else:
            log(f"账号 {account_index} - ❌ 无法提取到 token，跳过金豆签到")
            report_lines.append("❌ 金豆签到: 无法提取 token")
            
            # 保存页面源码和截图用于调试
            try:
                # 仅输出 localStorage 的键名与当前地址，避免泄露密钥/刷屏
                storage_keys = driver.execute_script("return Object.keys(window.localStorage);")
                log(f"账号 {account_index} - 当前地址: {driver.current_url}")
                log(f"账号 {account_index} - localStorage 键: {storage_keys}")
                
                page_source = driver.page_source
                with open(f"debug_page_account_{account_index}.html", "w", encoding="utf-8") as f:
                    f.write(page_source)
                driver.save_screenshot(f"debug_screenshot_account_{account_index}.png")
                log(f"账号 {account_index} - 已保存调试信息")
            except Exception as e:
                log(f"账号 {account_index} - 保存调试信息失败: {e}")

    except Exception as e:
        log(f"账号 {account_index} - ❌ 程序执行错误: {e}")
        report_lines.append(f"❌ 程序异常: {e}")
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

    report = "\n".join(report_lines)
    return account_success, report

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
    
    total_accounts = len(usernames)
    log(f"开始处理 {total_accounts} 个账号的签到任务")
    if TG_BOT_TOKEN and TG_USER_ID and not TG_USER_ID.startswith("-"):
        log("已启用 Telegram 个人私聊推送")
    else:
        log("未配置 TG_BOT_TOKEN / TG_USER_ID（个人 ID），跳过 Telegram 推送")
    
    success_count = 0
    failed_accounts = []
    account_reports = []
    
    for i, (username, password) in enumerate(zip(usernames, passwords), 1):
        log(f"开始处理第 {i} 个账号")
        
        success, report = sign_in_account(username, password, i, total_accounts)
        account_reports.append(report)
        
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

    # 推送 Telegram 汇总日志
    summary_lines = [
        "嘉立创自动签到结果",
        f"时间: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}",
        f"总账号: {total_accounts} | 成功: {success_count} | 失败: {len(failed_accounts)}",
    ]
    if failed_accounts:
        summary_lines.append(f"失败序号: {', '.join(map(str, failed_accounts))}")
    summary_lines.append("")
    summary_lines.extend(account_reports)
    tg_text = "\n".join(summary_lines)
    if tg_send(tg_text):
        log("✅ 已推送 Telegram 日志")

if __name__ == "__main__":
    main()
