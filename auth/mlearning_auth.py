from typing import Optional
from urllib.parse import urlparse, parse_qs

import requests

ML_CLIENT_ID = "pmZTZ9QZEAwXGLGheU99"
ML_REDIRECT_URI = "https://mlearning.sjtu.edu.cn/lms/auth/oauth2/jaccount/callback"
ML_AUTH_API = "https://mlearning.sjtu.edu.cn/lms-auth-sjtu"


def get_canvas_token(session: requests.Session) -> Optional[str]:
    """
    用已登录 jAccount 的 session 走 mlearning OAuth，换取 Canvas_Token。

    Returns:
        Canvas_Token 字符串，失败返回 None
    """
    oauth_url = "https://jaccount.sjtu.edu.cn/oauth2/authorize"
    params = {
        "response_type": "code",
        "scope": "essential",
        "client_id": ML_CLIENT_ID,
        "redirect_uri": ML_REDIRECT_URI,
        "state": "mlearning",
    }

    resp = session.get(oauth_url, params=params, allow_redirects=True, timeout=15)

    parsed = urlparse(resp.url)
    code = parse_qs(parsed.query).get("code", [None])[0]
    if not code:
        print(f"[mlearning] 未能获取 OAuth code, 最终 URL: {resp.url[:120]}")
        return None

    exchange_resp = session.post(
        f"{ML_AUTH_API}/user/jaccountLogin",
        json={"code": code, "redirectUri": ML_REDIRECT_URI},
        timeout=15,
    )
    data = exchange_resp.json()

    if data.get("resultCode") not in ("200", "0", 200, 0):
        print(f"[mlearning] token 换取失败: {data.get('resultMessage', '未知错误')}")
        return None

    body = data.get("body", {})
    token = body.get("canvasToken") or body.get("accessToken") or body.get("token")
    if token:
        return token

    print(f"[mlearning] 响应中未找到 token: {str(body)[:200]}")
    return None
