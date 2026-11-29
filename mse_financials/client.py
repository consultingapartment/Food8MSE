"""HTTP клиент: дахин оролдлого, backoff, ойлгомжтой алдаа."""
from __future__ import annotations

import logging
import time
import warnings
from urllib.parse import urljoin, urlparse

import requests
from requests.adapters import HTTPAdapter
from urllib3.exceptions import InsecureRequestWarning
from urllib3.util.retry import Retry

from .config import BASE_URL, INSECURE_FALLBACK_DOMAINS, USER_AGENT

log = logging.getLogger(__name__)

_BROWSER_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,image/apng,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9,mn;q=0.8",
    "DNT": "1",
    "sec-ch-ua": '"Chromium";v="131", "Not.A/Brand";v="24", "Google Chrome";v="131"',
    "sec-ch-ua-mobile": "?0",
    "sec-ch-ua-platform": '"Windows"',
}

_CORS_HEADERS = {
    "Accept": "*/*",
    "Sec-Fetch-Dest": "empty",
    "Sec-Fetch-Mode": "cors",
    "Sec-Fetch-Site": "same-origin",
}


class FetchError(RuntimeError):
    """Хуудас/файл татаж чадаагүй."""


class Client:
    def __init__(self, base_url: str = BASE_URL, timeout: float = 60, retries: int = 3,
                 delay: float = 0.5, session: requests.Session | None = None,
                 strict_ssl: bool = False, insecure_domains: tuple[str, ...] = INSECURE_FALLBACK_DOMAINS):
        self.base_url = base_url.rstrip("/")
        self.strict_ssl = strict_ssl
        self.insecure_domains = insecure_domains
        self._unverified_hosts: set[str] = set()   # гэрчилгээний алдаатай, баталгаажуулалтгүй татдаг хостууд
        self._warmed_hosts: set[str] = set()       # 403 үед браузерын header/cookie шинэчилсэн хостууд
        self._session_tokens: dict[str, str] = {}  # хост -> open.mse.mn x-session-token
        self.timeout = timeout
        self.delay = delay
        self.session = session or requests.Session()
        self.session.headers.setdefault("User-Agent", USER_AGENT)
        self.session.headers.setdefault("Accept", _BROWSER_HEADERS["Accept"])
        self.session.headers.setdefault("Accept-Language", _BROWSER_HEADERS["Accept-Language"])
        retry = Retry(total=retries, backoff_factor=1.0, status_forcelist=(429, 500, 502, 503, 504),
                      allowed_methods=("GET",), raise_on_status=False)
        adapter = HTTPAdapter(max_retries=retry)
        self.session.mount("https://", adapter)
        self.session.mount("http://", adapter)

    def _url(self, path_or_url: str) -> str:
        return path_or_url if path_or_url.startswith("http") else self.base_url + path_or_url

    def _may_skip_verify(self, host: str) -> bool:
        """Зөвхөн жагсаасан домэйн (болон дэд домэйн) дээр, `strict_ssl` унтраалттай үед л зөвшөөрнө."""
        return not self.strict_ssl and any(host == d or host.endswith("." + d) for d in self.insecure_domains)

    def _send_unverified(self, method: str, url: str, hops: int = 5,
                         headers: dict[str, str] | None = None,
                         data: bytes | None = None, json: dict | None = None) -> requests.Response:
        """verify=False хүсэлт. Redirect-ийг гараар дагаж, зөвшөөрсөн домэйнээс гарвал зогсооно."""
        for _ in range(hops):
            with warnings.catch_warnings():
                warnings.simplefilter("ignore", InsecureRequestWarning)
                resp = self.session.request(method, url, timeout=self.timeout, verify=False,
                                            allow_redirects=False, headers=headers, data=data, json=json)
            if not resp.is_redirect:
                return resp
            url = urljoin(url, resp.headers.get("Location", ""))
            method, data, json = "GET", None, None
            if not self._may_skip_verify(urlparse(url).hostname or ""):
                raise FetchError(f"{url}: баталгаажаагүй холболтоор өөр домэйн руу шилжүүлэх гэсэн тул зогсоолоо")
        raise FetchError(f"{url}: хэт олон redirect")

    def _request(self, url: str, host: str, headers: dict[str, str] | None = None,
                 method: str = "GET", data: bytes | None = None, json: dict | None = None) -> requests.Response:
        if host in self._unverified_hosts:
            return self._send_unverified(method, url, headers=headers, data=data, json=json)
        try:
            return self.session.request(method, url, timeout=self.timeout, headers=headers, data=data, json=json)
        except requests.exceptions.SSLError:
            if not self._may_skip_verify(host):
                raise
            log.warning("%s: SSL гэрчилгээний гинж дутуу — энэ хост дээр баталгаажуулалтгүйгээр татна "
                        "(--strict-ssl өгвөл болиулна)", host)
            self._unverified_hosts.add(host)
            return self._send_unverified(method, url, headers=headers, data=data, json=json)

    @staticmethod
    def _referer_for(url: str) -> str:
        """`/securities/90/tab/tradeinfo?...` мэт дэд таб руу хандах үед эцэг хуудсыг Referer болгоно."""
        parsed = urlparse(url)
        root = f"{parsed.scheme}://{parsed.netloc}"
        if "/tab/" in parsed.path:
            return root + parsed.path.split("/tab/", 1)[0]
        return root + "/"

    def _acquire_session_token(self, url: str, host: str) -> str | None:
        """`SESSION_REQUIRED` үед эцэг хуудаснаас cookie авч `/api/auth/session-token`-оос токен үүсгэнэ."""
        parsed = urlparse(url)
        root = f"{parsed.scheme}://{parsed.netloc}"
        referer = self._referer_for(url)
        self.session.headers.update(_BROWSER_HEADERS)
        nav_headers = {
            **_BROWSER_HEADERS,
            "Cache-Control": "max-age=0",
            "Sec-Fetch-Dest": "document",
            "Sec-Fetch-Mode": "navigate",
            "Sec-Fetch-Site": "none",
            "Sec-Fetch-User": "?1",
            "Upgrade-Insecure-Requests": "1",
        }
        try:
            self._request(referer, host, headers=nav_headers)
            log.debug("%s: авсан cookie-үүд: %s", referer, sorted(self.session.cookies.keys()))
        except requests.RequestException as exc:
            log.debug("%s: эцэг хуудас ачаалахад алдаа: %s", referer, exc)

        # Chrome-ийн бодит хүсэлттэй яг ижил: Content-Type ба X-XSRF-TOKEN-гүй, Content-Length: 0
        base_post_headers = {
            **_BROWSER_HEADERS,
            **_CORS_HEADERS,
            "Origin": root,
            "Referer": referer,
        }
        token_url = f"{root}/api/auth/session-token"
        attempts = [
            ("chrome-empty", {**base_post_headers, "Content-Length": "0"}, {"data": b""}),
            ("json-empty", {**base_post_headers, "Content-Type": "application/json"}, {"json": {}}),
        ]
        resp = None
        for name, hdrs, payload in attempts:
            try:
                resp = self._request(token_url, host, headers=hdrs, method="POST", **payload)
            except requests.RequestException as exc:
                log.debug("%s (%s): session-token авахад алдаа: %s", token_url, name, exc)
                resp = None
                continue
            if resp.ok:
                break
            snippet = " ".join((resp.text or "").split())[:300]
            log.debug("%s (%s): хариу %s | %s", token_url, name, self._error_detail(resp), snippet)

        if resp is None or not resp.ok:
            return None

        token = None
        try:
            data = resp.json()
            if isinstance(data, dict):
                token = data.get("token")
        except ValueError:
            pass
        if not token:
            token = resp.cookies.get("mseSessionToken") or self.session.cookies.get("mseSessionToken")
        if token:
            self._session_tokens[host] = token
            self.session.cookies.set("mseSessionToken", token, domain=host, path="/")
            log.debug("%s: session-token амжилттай авлаа", host)
        return token

    def _build_headers(self, url: str, host: str, headers: dict[str, str] | None = None) -> dict[str, str] | None:
        token = self._session_tokens.get(host)
        if not token and not headers:
            return None
        merged: dict[str, str] = {}
        if token:
            merged.update(_BROWSER_HEADERS)
            merged.update(_CORS_HEADERS)
            merged["Referer"] = self._referer_for(url)
            merged["x-session-token"] = token
        if headers:
            merged.update(headers)
        return merged

    def _retry_403(self, url: str, host: str, resp: requests.Response,
                   headers: dict[str, str] | None = None) -> requests.Response:
        """HTTP 403 үед SESSION_REQUIRED бол токен шинэчилнэ, бусад үед браузерын толгой/cookie шинэчлээд дахин оролдоно."""
        referer = self._referer_for(url)
        body = resp.text or ""
        if "SESSION_REQUIRED" in body:
            token = self._acquire_session_token(url, host)
            merged = {**_BROWSER_HEADERS, **_CORS_HEADERS, "Referer": referer}
            if token:
                merged["x-session-token"] = token
            if headers:
                merged.update(headers)
            return self._request(url, host, headers=merged)

        merged = {**_BROWSER_HEADERS, "Referer": referer}
        if headers:
            merged.update(headers)
        if host not in self._warmed_hosts:
            self._warmed_hosts.add(host)
            self.session.headers.update(_BROWSER_HEADERS)
            try:
                self._request(referer, host, headers=_BROWSER_HEADERS)
            except requests.RequestException:
                pass
        return self._request(url, host, headers=merged)

    @staticmethod
    def _error_detail(resp: requests.Response) -> str:
        parts = [f"HTTP {resp.status_code}"]
        for hdr in ("server", "cf-mitigated", "cf-ray"):
            val = resp.headers.get(hdr)
            if val:
                parts.append(f"{hdr}={val}")
        return ", ".join(parts)

    def get(self, path_or_url: str, headers: dict[str, str] | None = None) -> requests.Response:
        url = self._url(path_or_url)
        host = urlparse(url).hostname or ""
        req_headers = self._build_headers(url, host, headers)
        try:
            resp = self._request(url, host, headers=req_headers)
            if resp.status_code == 403:
                log.debug("%s: анхны хүсэлт %s — session/толгой шинэчлээд дахин оролдоно",
                          url, self._error_detail(resp))
                resp = self._retry_403(url, host, resp, headers=headers)
        except requests.RequestException as exc:
            raise FetchError(f"{url}: {exc}") from exc
        if not resp.ok:
            detail = self._error_detail(resp)
            snippet = " ".join((resp.text or "").split())[:200]
            log.debug("%s: хариу %s | %s", url, detail, snippet)
            raise FetchError(f"{url}: {detail}")
        return resp

    def text(self, path_or_url: str, headers: dict[str, str] | None = None) -> str:
        return self.get(path_or_url, headers=headers).text

    def sleep(self) -> None:
        if self.delay:
            time.sleep(self.delay)
