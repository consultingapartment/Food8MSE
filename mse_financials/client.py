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
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "mn-MN,mn;q=0.9,en-US;q=0.8,en;q=0.7",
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

    def _get_unverified(self, url: str, hops: int = 5, headers: dict[str, str] | None = None) -> requests.Response:
        """verify=False таталт. Redirect-ийг гараар дагаж, зөвшөөрсөн домэйнээс гарвал зогсооно."""
        for _ in range(hops):
            with warnings.catch_warnings():
                warnings.simplefilter("ignore", InsecureRequestWarning)
                resp = self.session.get(url, timeout=self.timeout, verify=False, allow_redirects=False, headers=headers)
            if not resp.is_redirect:
                return resp
            url = urljoin(url, resp.headers.get("Location", ""))
            if not self._may_skip_verify(urlparse(url).hostname or ""):
                raise FetchError(f"{url}: баталгаажаагүй холболтоор өөр домэйн руу шилжүүлэх гэсэн тул зогсоолоо")
        raise FetchError(f"{url}: хэт олон redirect")

    def _request(self, url: str, host: str, headers: dict[str, str] | None = None) -> requests.Response:
        if host in self._unverified_hosts:
            return self._get_unverified(url, headers=headers)
        try:
            return self.session.get(url, timeout=self.timeout, headers=headers)
        except requests.exceptions.SSLError:
            if not self._may_skip_verify(host):
                raise
            log.warning("%s: SSL гэрчилгээний гинж дутуу — энэ хост дээр баталгаажуулалтгүйгээр татна "
                        "(--strict-ssl өгвөл болиулна)", host)
            self._unverified_hosts.add(host)
            return self._get_unverified(url, headers=headers)

    def _referer_for(self, url: str) -> str:
        """`/securities/90/tab/tradeinfo?...` мэт дэд таб руу хандах үед эцэг хуудсыг Referer болгоно."""
        parsed = urlparse(url)
        root = f"{parsed.scheme}://{parsed.netloc}"
        if "/tab/" in parsed.path:
            return root + parsed.path.split("/tab/", 1)[0]
        return root + "/"

    def _retry_403(self, url: str, host: str, headers: dict[str, str] | None = None) -> requests.Response:
        """HTTP 403 үед браузерын толгой + Referer + эцэг хуудасны cookie авч нэг удаа дахин оролдоно."""
        referer = self._referer_for(url)
        merged = dict(_BROWSER_HEADERS)
        merged["Referer"] = referer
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
        try:
            resp = self._request(url, host, headers=headers)
            if resp.status_code == 403:
                log.debug("%s: анхны хүсэлт %s — браузерын толгой/Referer-тэй дахин оролдоно",
                          url, self._error_detail(resp))
                resp = self._retry_403(url, host, headers=headers)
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
