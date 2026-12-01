from time import sleep, time
import re
import requests
from urllib.parse import urljoin, urlsplit

from requests.adapters import HTTPAdapter
from requests.exceptions import RequestException
from tenacity import retry, retry_if_exception_type, stop_after_attempt, wait_fixed


class LoginError(RuntimeError):
    pass


def re_search(pattern, text):
    match = re.search(pattern, text)
    return match.group(1) if match else None


def get_timestamp():
    return str(int(time() * 1000))

# 二次验证方式
_2FA_METHODS = {
    '1': ('app', '交我办'),
    '2': ('email', '邮箱'),
    '3': ('sms', '短信'),
}


def get_jalogin_from_authorize(session, client_id, redirect_uri, scope="profile", state="8"):
    """访问 /oauth2/authorize 获取 jalogin URL"""
    authorize_url = "https://jaccount.sjtu.edu.cn/oauth2/authorize"
    params = {
        "response_type": "code",
        "scope": scope,
        "client_id": client_id,
        "state": state,
        "redirect_uri": redirect_uri,
    }
    r = session.get(authorize_url, params=params, allow_redirects=True, timeout=10)

    for resp in (r.history + [r]):
        if "jaccount.sjtu.edu.cn/jaccount/jalogin" in resp.url:
            return resp.url

    m = re_search(r'''(https?://jaccount\.sjtu\.edu\.cn/jaccount/jalogin\?[^\s"'<>]+)''', r.text)
    if m:
        return m

    raise LoginError("未能获取 jalogin URL")


def _create_session():
    session = requests.Session()
    session.headers = {'Referer': 'https://jaccount.sjtu.edu.cn'}
    session.mount('http://', HTTPAdapter(max_retries=3))
    session.mount('https://', HTTPAdapter(max_retries=3))
    return session


@retry(retry=retry_if_exception_type(RequestException), wait=wait_fixed(3),
       stop=stop_after_attempt(3), reraise=True)
def _get_login_page(session, url):
    response = session.get(url, timeout=15)
    response.raise_for_status()
    return response


@retry(retry=retry_if_exception_type(RequestException), wait=wait_fixed(3),
       stop=stop_after_attempt(3), reraise=True)
def _get_captcha(session, captcha_url):
    captcha_jpeg = session.get(captcha_url, timeout=15)
    captcha_jpeg.raise_for_status()
    if not captcha_jpeg.headers.get("Content-Type", "").startswith("image/"):
        raise LoginError("jAccount 没有返回图片验证码")
    return captcha_jpeg.content


def _identify_captcha(image):
    captcha_solver_url = "https://geek.sjtu.edu.cn/captcha-solver/"
    files = {"image": ("captcha.jpg", image, "image/jpeg")}
    response = requests.post(captcha_solver_url, files=files, timeout=10)
    response.raise_for_status()
    try:
        result = response.json().get("result")
    except (ValueError, AttributeError):
        raise LoginError("验证码识别服务返回了无法解析的结果") from None
    if not isinstance(result, str) or not result.strip():
        raise LoginError("验证码识别服务没有返回识别结果")
    return result.strip()


def _is_2fa_page(text):
    """检测是否为二次验证页面"""
    return ("请进行二次验证" in text
            or "2faVerify" in text
            or "2fa/loginVerify" in text)


def _send_2fa_code(session, method):
    """发送二次验证码"""
    url = "https://jaccount.sjtu.edu.cn/jaccount/2fa/loginVerify"
    resp = session.post(url, data={'c': method}, headers={
        'X-Requested-With': 'XMLHttpRequest',
    }, timeout=15)
    resp.raise_for_status()
    result = resp.json()
    if result.get('errno', -1) != 0:
        raise LoginError("二次验证码发送失败")


def _verify_2fa_code(session, username, code):
    """提交二次验证码并返回 errno"""
    url = "https://jaccount.sjtu.edu.cn/jaccount/2faVerify"
    resp = session.post(url, data={
        'account': username,
        'captcha': code,
        'trust': 'true',
    }, headers={'X-Requested-With': 'XMLHttpRequest'}, timeout=15)
    resp.raise_for_status()
    result = resp.json()
    return result.get('errno', -1)


def _handle_2fa(session, response, username, two_fa_cb=None):
    """
    处理异地登录二次验证。
    two_fa_cb 需提供:
      select_method() -> 'app'/'email'/'sms' 或 None(取消)
      get_code() -> 6位验证码 或 'r'(重发) 或 None(取消)
      show_message(msg) -> 显示提示
    """
    if two_fa_cb is None:
        raise LoginError("检测到异地登录需要二次验证，请在界面中操作")

    two_fa_cb['show_message']("检测到异地登录，需要二次验证")

    method = two_fa_cb['select_method']()
    if not method:
        raise LoginError("已取消二次验证")

    _send_2fa_code(session, method)
    two_fa_cb['show_message']("验证码已发送，请查收")

    for attempt in range(5):
        code = two_fa_cb['get_code']()
        if not code:
            raise LoginError("已取消二次验证")

        if code.lower() == 'r':
            _send_2fa_code(session, method)
            two_fa_cb['show_message']("验证码已重新发送")
            continue

        if not code.isdigit() or len(code) != 6:
            two_fa_cb['show_message']("验证码应为6位数字，请重新输入")
            continue

        errno = _verify_2fa_code(session, username, code)
        if errno == 0:
            sleep(1)
            # 重新访问完成登录重定向
            resumed = session.get(response.url, timeout=15)
            resumed.raise_for_status()
            return
        elif errno in (4, 5):
            _send_2fa_code(session, method)
            two_fa_cb['show_message']("验证码已过期，已重新发送")
        else:
            remaining = 4 - attempt
            two_fa_cb['show_message'](f"验证码错误，还可重试 {remaining} 次")

    raise LoginError("二次验证失败: 超过最大尝试次数")


def _post_login_request(session, login_page, username, password, captcha_code, referer):
    data = {
        'user': username, 'pass': password, 'captcha': captcha_code,
        'lt': 'p',
    }
    for key in ('sid', 'returl', 'se', 'client', 'uuid', 'v'):
        value = re_search(rf'\b{key}\s*:\s*"([^"]*)"', login_page)
        if key == 'uuid' and not value:
            value = re_search(r'captcha\?uuid=([^&\s\x27"]+)', login_page)
        if value is None and key != 'v':
            raise LoginError("无法识别 jAccount 登录表单")
        data[key] = value or ''

    res = session.post(
        'https://jaccount.sjtu.edu.cn/jaccount/ulogin', data=data, timeout=15,
        headers={
            'Referer': referer,
            'Origin': 'https://jaccount.sjtu.edu.cn',
            'Accept': 'application/json, text/javascript, */*; q=0.01',
            'X-Requested-With': 'XMLHttpRequest',
        },
    )
    return res


def login(username, password, two_fa_cb=None, *, entry_url=None, captcha_cb=None):
    session = _create_session()
    try:
        _login(session, username, password, two_fa_cb, entry_url, captcha_cb)
    except BaseException:
        session.close()
        raise
    return session


def _login(session, username, password, two_fa_cb, entry_url, captcha_cb):
    url = entry_url or get_jalogin_from_authorize(
        session,
        client_id="9mqzULSXYgUYj5fPOpyL",
        redirect_uri="https://pe.sjtu.edu.cn/oauth2Login"
    )

    login_resp = _login_request("打开 jAccount 登录页", lambda: _get_login_page(session, url))
    if urlsplit(login_resp.url).hostname != 'jaccount.sjtu.edu.cn':
        raise LoginError("未进入 jAccount 登录页")

    # 如果直接进入2FA页面
    if _is_2fa_page(login_resp.text) or _is_2fa_page(login_resp.url):
        _login_request("二次验证", lambda: _handle_2fa(session, login_resp, username, two_fa_cb))
        return

    login_page = login_resp.text

    captcha_path = re_search(r"""['"](captcha\?uuid=[^'"]+)['"]""", login_page)
    if not captcha_path:
        raise LoginError("无法识别 jAccount 验证码")
    captcha_url = urljoin(login_resp.url, captcha_path)
    if captcha_url.endswith('='):
        captcha_url += get_timestamp()
    image = _login_request("下载 jAccount 验证码", lambda: _get_captcha(session, captcha_url))
    if captcha_cb is None:
        captcha_code = _login_request("自动识别验证码", lambda: _identify_captcha(image))
    else:
        captcha_code = captcha_cb(image)
    if not captcha_code:
        raise LoginError("验证码为空")

    sleep(1)

    res = _login_request(
        "提交 jAccount 登录表单",
        lambda: _post_login_request(session, login_page, username, password, captcha_code, login_resp.url),
    )
    if 'json' in res.headers.get('Content-Type', '').lower():
        result = res.json()
        errno = result.get('errno')
        if errno != 0 or not result.get('url'):
            detail = f"（错误码 {errno}）" if isinstance(errno, int) else ""
            raise LoginError(f"jAccount 拒绝登录{detail}，请检查账号、密码和验证码")
        callback = urljoin(res.url, result['url'])
        target = urlsplit(callback)
        if target.scheme != 'https' or not (target.hostname or '').endswith('.sjtu.edu.cn'):
            raise LoginError("jAccount 返回了未知的登录跳转")
        res = _login_request("完成教务系统登录跳转", lambda: session.get(callback, timeout=15))

    # 检查是否触发了二次验证
    if _is_2fa_page(res.text) or _is_2fa_page(res.url):
        _login_request("二次验证", lambda: _handle_2fa(session, res, username, two_fa_cb))
        return

    # 检查登录结果
    cookie_names = {c.name for c in session.cookies}
    if 'JAAuthCookie' in cookie_names:
        return

    raise LoginError("jAccount 登录后未收到会话 Cookie")


def _login_request(stage, operation):
    try:
        result = operation()
        if isinstance(result, requests.Response):
            result.raise_for_status()
        return result
    except RequestException as exc:
        status = exc.response.status_code if exc.response is not None else None
        detail = f"HTTP {status}" if status is not None else type(exc).__name__
        raise LoginError(f"{stage}失败（{detail}）") from None
