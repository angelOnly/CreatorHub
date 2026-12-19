"""账号浏览器和远程窗口共用的平台域名。"""
from urllib.parse import urlsplit

PLATFORM_HOSTS = {
    "douyin": ("douyin.com",), "xhs": ("xiaohongshu.com",), "rednote": ("rednote.com",),
    "toutiao": ("toutiao.com",), "sohu": ("sohu.com",), "qq_content": ("om.qq.com",),
    "wechat_mp": ("mp.weixin.qq.com",), "shipinhao": ("weixin.qq.com",),
    "kuaishou": ("kuaishou.com",), "tiktok": ("tiktok.com",), "bilibili": ("bilibili.com",),
    "instagram": ("instagram.com",), "twitter": ("x.com", "twitter.com"),
    "facebook": ("facebook.com", "fb.watch", "fb.me", "fb.com"),
    "youtube": ("youtube.com", "youtu.be"), "weibo": ("weibo.com", "weibo.cn"),
}

# 官方登录可能跳转到独立认证站点，不作为手动打开任意地址的入口。
_AUTH_HOSTS = {
    "youtube": ("accounts.google.com", "consent.google.com"),
    "qq_content": ("xui.ptlogin2.qq.com", "graph.qq.com", "ssl.ptlogin2.qq.com"),
    "weibo": ("login.sina.com.cn", "passport.sina.cn"),
}


def platform_url_allowed(platform: str, value: str, *, remote: bool = False) -> bool:
    try:
        url = urlsplit(value)
        host = url.hostname or ""
    except (TypeError, ValueError):
        return False
    if remote:
        if url.scheme != "https":
            return False
        if host in _AUTH_HOSTS.get(platform, ()):
            return True
    return url.scheme in {"http", "https"} and any(
        host == domain or host.endswith("." + domain)
        for domain in PLATFORM_HOSTS.get(platform, ())
    )
