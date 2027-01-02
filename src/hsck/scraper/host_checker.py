import re
from urllib.parse import urljoin, urlparse

from bs4 import BeautifulSoup

from hsck.config import ConfigManager
from hsck.http_client import HttpClient
from hsck.logger import get_logger
from hsck.scraper.captcha import CaptchaSolver

logger = get_logger(__name__)


class HostChecker:
    def __init__(self, client: HttpClient, config: ConfigManager):
        self.client = client
        self.config = config
        self.captcha_solver = CaptchaSolver(client)

        self.current_host: str | None = None
        self.image_host: str | None = None
        self.vod_type_counts: dict[str, dict[str, int]] = {}
        # 主机检查失败时的明细，供消息推送使用
        self.check_details: list[str] = []
        self._last_reason: str = ""

    def _extract_host_info(self, html: str, host: str) -> bool | str:
        soup = BeautifulSoup(html, "lxml")

        if (
            len(html) > 20000
            and soup.find(class_="stui-warp-content") is not None
            and "最近更新" in html
        ):
            self.vod_type_counts = {}
            menu_ul = soup.find("ul", class_="stui-pannel__menu")
            if menu_ul is not None:
                for li in menu_ul.find_all("li"):
                    a = li.find("a", href=True)
                    if a is not None:
                        href = str(a["href"])
                        match = re.match(r"/vodtype/(\d+)\.html", href)
                        if match:
                            vod_type_id = match.group(1)
                            count_span = a.find("span", class_="count pull-right")
                            if count_span is not None:
                                count_match = re.search(r"(\d+)", count_span.text)
                                if count_match:
                                    count = int(count_match.group(1))
                                    self.vod_type_counts[vod_type_id] = {
                                        "num": count,
                                        "page": (count + 39) // 40,
                                    }

            thumb = soup.find(
                "a",
                class_="stui-vodlist__thumb lazyload",
                href=re.compile(r"^/[^/]+/\d+-1-1\.html$"),
                attrs={"data-original": re.compile(r"^https?://[^/]+/(images|video)/")},
            )
            if thumb is None:
                logger.error("无法找到符合条件的缩略图标签")
                self._last_reason = "页面未找到有效缩略图标签（站点结构变化或非目标站点）"
                return False

            parsed_url = urlparse(str(thumb["data-original"]))
            self.image_host = f"{parsed_url.scheme}://{parsed_url.netloc}"
            logger.debug(f"检测到图片主机: {self.image_host}")

            self.current_host = host
            return True

        # 「最新访问地址」临时落地页：按钮 href 指向当前有效主机
        if "最新访问地址" in html or "点击访问临时地址" in html:
            link = soup.find("a", class_="btn", href=True)
            if link is None:
                link = next(
                    (
                        a
                        for a in soup.find_all("a", href=True)
                        if re.search(r"点击访问|临时地址|最新访问", a.get_text())
                    ),
                    None,
                )
            if link is not None:
                href = str(link["href"])
                parsed_url = urlparse(href)
                if parsed_url.scheme in ("http", "https") and parsed_url.netloc:
                    target = f"{parsed_url.scheme}://{parsed_url.netloc}"
                    logger.debug(f"检测到临时地址页，跳转至: {target}")
                    return target
                logger.debug(f"临时地址页链接格式不匹配: {href}")
            else:
                logger.debug("临时地址页未找到跳转链接")

        if "strU=" in html and soup.find(id="hao123") is not None:
            match = re.search(r'strU="(https?://[^"]+)"', html)
            if match and match.end() < len(html) and html[match.end()] == "+":
                redirect_url = f"{match.group(1)}{host}/&p=/"
                logger.debug(f"检测到跳转: {redirect_url}")
                response = self.client.head(redirect_url)
                location = response.headers.get("Location")
                if location:
                    parsed_url = urlparse(location)
                    if parsed_url.scheme in ("http", "https") and parsed_url.netloc:
                        return f"{parsed_url.scheme}://{parsed_url.netloc}"
                    logger.debug(f"Location 格式不匹配: {location}")
                else:
                    logger.debug(f"响应头中无 Location: status={response.status_code}")
            else:
                logger.debug("strU 格式不匹配或非 JS 拼接跳转")

        if "滑动验证" in html:
            script_tag = soup.find("script", src=re.compile(r"/huadong.*js\?id="))
            script_src = script_tag.get("src") if script_tag is not None else None
            if script_src is not None:
                js_url = urljoin(host, str(script_src))
                logger.debug(f"检测到验证码 JS: {js_url}")
                if self.captcha_solver.solve(host, js_url):
                    return host
                logger.error("检测到滑动验证且自动求解失败")
                self._last_reason = "检测到滑动验证且自动求解失败"
                return False

        self._last_reason = "响应内容不匹配（疑似验证码拦截 / 跳转失败 / 非目标站点）"
        return False

    def _check_single_host(self, host: str, visited: set[str] | None = None) -> bool:
        if visited is None:
            visited = set()
        normalized = host.rstrip("/")
        if normalized in visited:
            logger.debug(f"跳过重复主机: {host}")
            self.check_details.append(f"主机 {host} 不可用：跳转形成循环")
            return False
        visited.add(normalized)

        logger.info(f"正在检查主机: {host}")
        html = self.client.get_html(host)
        result = self._extract_host_info(html, host)

        if result is True:
            self.config.save_host(host)
            logger.info(f"找到有效主机: {host}")
            return True
        elif isinstance(result, str):
            return self._check_single_host(result, visited)
        else:
            logger.debug(f"主机 {host} 响应内容:\n{html}")
            logger.error(f"主机 {host} 不可用")
            self.check_details.append(f"主机 {host} 不可用：{self._last_reason}")
            return False

    def check_host(self) -> bool:
        self.check_details = []
        saved_host = self.config.get_saved_host()
        if saved_host is not None and self._check_single_host(saved_host):
            return True

        fallback_host = "http://hsck.us"
        if saved_host == fallback_host:
            return False

        return self._check_single_host(fallback_host)
