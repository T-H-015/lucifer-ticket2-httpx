from urllib.parse import urlencode, urljoin, urlparse

import httpx

# 転送をたどってよいドメイン。これ以外（カードの本人認証など）はブラウザに渡す
_FOLLOW_HOSTS = ("tiget.net", "queue-it.net")
_MAX_REDIRECTS = 10

_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 "
    "Safari/537.36"
)


def _cookies_from_driver(driver):
    cookies = httpx.Cookies()
    for cookie in driver.get_cookies():
        domain = cookie.get("domain") or ""
        if domain.startswith("."):
            domain = domain[1:]
        cookies.set(
            cookie["name"],
            cookie["value"],
            domain=domain or None,
            path=cookie.get("path") or "/",
        )
    return cookies


def is_follow_host(url):
    host = (urlparse(url).hostname or "").lower()
    return any(host == base or host.endswith("." + base) for base in _FOLLOW_HOSTS)


class HttpxClient:
    def __init__(self, driver=None):
        cookies = None
        user_agent = _USER_AGENT
        if driver is not None:
            cookies = _cookies_from_driver(driver)
            user_agent = driver.execute_script("return navigator.userAgent;")
        self.client = httpx.Client(
            cookies=cookies,
            headers={
                "User-Agent": user_agent,
                "Accept": (
                    "text/html,application/xhtml+xml,application/xml;"
                    "q=0.9,*/*;q=0.8"
                ),
                "Accept-Language": "ja,en-US;q=0.9,en;q=0.8",
            },
            follow_redirects=True,
            timeout=30.0,
        )

    def sync_cookies_from_driver(self, driver):
        for cookie in driver.get_cookies():
            domain = cookie.get("domain") or ""
            if domain.startswith("."):
                domain = domain[1:]
            self.client.cookies.set(
                cookie["name"],
                cookie["value"],
                domain=domain or None,
                path=cookie.get("path") or "/",
            )

    def get(self, url: str, **kwargs):
        return self.get_response(url, **kwargs).text

    def get_response(self, url: str, **kwargs):
        response = self.client.get(url, **kwargs)
        if not response.is_success:
            body_preview = " ".join(response.text.split())[:500]
            raise Exception(
                f"HTTP status code: {response.status_code} url={url}\n"
                f"body: {body_preview!r}"
            )
        return response

    def post_form(self, url: str, pairs, headers=None):
        """application/x-www-form-urlencoded で POST する。失敗でも response を返す。"""
        header_map = {
            "Content-Type": "application/x-www-form-urlencoded",
        }
        if headers:
            header_map.update(headers)
        # httpx は list をフォームとみなさないので、同じ name を残したまま自前で符号化する
        body = urlencode(pairs, doseq=True).encode("utf-8")
        response = self.client.post(
            url, content=body, headers=header_map, follow_redirects=False)
        return self._follow_internal_redirects(response)

    def _follow_internal_redirects(self, response):
        """tiget 内の転送だけたどる。外部への転送はその応答のまま返す。"""
        for _ in range(_MAX_REDIRECTS):
            if not response.is_redirect:
                return response
            location = urljoin(
                str(response.url), response.headers.get("location") or "")
            if not is_follow_host(location):
                return response
            response = self.client.get(location, follow_redirects=False)
        return response

    def copy_cookies_to_driver(self, driver):
        """httpx の tiget の Cookie をブラウザに戻す。ブラウザは tiget のページを開いている必要がある"""
        for cookie in self.client.cookies.jar:
            if not cookie.domain.lstrip(".").endswith("tiget.net"):
                continue
            entry = {
                "name": cookie.name,
                "value": cookie.value,
                "path": cookie.path or "/",
                "secure": bool(cookie.secure),
            }
            try:
                driver.add_cookie(entry)
            except Exception as error:
                print(f"Cookie をブラウザに戻せませんでした {cookie.name}: {error}")

    def close(self):
        self.client.close()

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_value, traceback):
        self.close()
