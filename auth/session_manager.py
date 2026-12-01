from playwright.sync_api import BrowserContext
import requests


class SessionManager:
    """管理 requests Session 与 Playwright BrowserContext 的 Cookie 同步。"""

    def __init__(self, session: requests.Session | None = None):
        self.session = session or requests.Session()

    def sync_to_playwright(self, context: BrowserContext):
        """将当前 requests Session 的 cookies 写入 Playwright context。"""
        context.clear_cookies()
        for cookie in self.session.cookies:
            # 过滤掉 domain 为空或无效的 cookie
            domain = cookie.domain or cookie.domain_initial_dot
            if not domain:
                continue
            # Playwright 要求 domain 以 . 开头表示泛域名，这里保持原样
            cookie_dict = {
                "name": cookie.name,
                "value": cookie.value,
                "domain": domain,
                "path": cookie.path or "/",
            }
            context.add_cookies([cookie_dict])
