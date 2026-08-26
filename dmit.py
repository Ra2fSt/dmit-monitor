"""DMIT 商品页抓取与库存解析。

本模块集中处理与 DMIT 页面结构相关的所有逻辑：

- 页面结构常量集中定义在本文件顶部，DMIT 页面改版时优先只修改这里；
- 抓取默认使用 requests；当 requests 被 Cloudflare 拦截（HTTP 403 /
  挑战页）时，自动切换到 Windows 自带 curl.exe 的备用通道
  （普通 HTTP 客户端 + 正常浏览器请求头，不做任何挑战破解/规避）；
  网络错误 / HTTP 异常 / 挑战页 / 非正常内容一律抛 FetchError，
  由上层记为 UNKNOWN，绝不误判为有货；
- 解析使用标准库 html.parser，按 div 嵌套层级提取商品卡片，不依赖
  单个大型正则表达式。

解析器自测（基于当前真实页面样本）：
    python dmit.py --selftest
"""

from __future__ import annotations

import argparse
import logging
import os
import shutil
import subprocess
import sys
from html.parser import HTMLParser
from typing import NamedTuple, Optional
from urllib.parse import urlsplit

import requests

log = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# DMIT 页面结构常量 —— 页面改版时优先修改这里
# ---------------------------------------------------------------------------
PRODUCT_BOX_CLASS = "cart-products-box"      # 商品卡片容器
OUT_OF_STOCK_CLASS = "none-stock"            # 缺货卡片上的附加 class
PRODUCT_TITLE_CLASS = "cart-products-title"  # 套餐名称所在 div
PRODUCT_QTY_CLASS = "cart-products-qty"      # 库存文本所在 div（缺货时显示 Out of Stock）
OUT_OF_STOCK_TEXT = "out of stock"           # 缺货文本（大小写不敏感匹配）

# Cloudflare 挑战页特征：命中任意一个即视为本次检查失败。
# 注意：真实商品页会引用 /cdn-cgi/challenge-platform/ 脚本路径，
# 因此不能用 "challenge-platform" 之类的宽泛标记（会误伤正常页面）。
CHALLENGE_MARKERS = (
    "just a moment",              # 挑战页标题（"Just a moment..."）
    "challenges.cloudflare.com",  # 挑战页专属脚本域名
    "checking your browser",      # 部分挑战页文案
)

# 请求默认参数
DEFAULT_TIMEOUT = 20
DEFAULT_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
    "Accept-Encoding": "gzip, deflate, br",
}

STATUS_IN_STOCK = "IN_STOCK"
STATUS_OUT_OF_STOCK = "OUT_OF_STOCK"
STATUS_UNKNOWN = "UNKNOWN"

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
FIXTURE_PATH = os.path.join(BASE_DIR, "fixtures", "cart_sample.html")


class Product(NamedTuple):
    pid: str
    name: str
    status: str


class FetchError(Exception):
    """抓取失败（网络错误 / HTTP 异常 / Cloudflare 挑战等）。

    blocked=True 表示疑似被 Cloudflare 拦截（403 / 挑战页），
    这类失败可以尝试 curl 备用通道。
    """

    def __init__(self, reason: str, blocked: bool = False):
        super().__init__(reason)
        self.reason = reason
        self.blocked = blocked


class ParseError(Exception):
    """解析失败（页面中未找到任何商品卡片，疑似页面结构变化）。"""


class _ProductBoxParser(HTMLParser):
    """按 div 嵌套层级提取商品卡片（PRODUCT_BOX_CLASS）。"""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._div_depth = 0
        self._box: Optional[dict] = None          # 当前商品卡片上下文
        self._title_depth: Optional[int] = None   # 标题 div 的进入深度
        self._qty_depth: Optional[int] = None     # 库存文本 div 的进入深度
        self._products: list[Product] = []

    def products(self) -> list[Product]:
        return self._products

    @staticmethod
    def _get_attr(attrs, name):
        for key, value in attrs:
            if key.lower() == name:
                return value
        return ""

    @classmethod
    def _get_classes(cls, attrs):
        return cls._get_attr(attrs, "class").split()

    def _close_box(self) -> None:
        box = self._box
        if box is None:
            return
        classes = box["classes"]
        title = box["title"].strip()
        qty = box["qty"].strip()
        # 双重检测：none-stock class 或 Out of Stock 文本，任一命中即判缺货
        if OUT_OF_STOCK_CLASS in classes or OUT_OF_STOCK_TEXT in qty.lower():
            status = STATUS_OUT_OF_STOCK
        else:
            status = STATUS_IN_STOCK
        self._products.append(Product(pid=box["pid"], name=title, status=status))
        self._box = None
        self._title_depth = None
        self._qty_depth = None

    def handle_starttag(self, tag, attrs):
        if tag != "div":
            return
        self._div_depth += 1
        classes = self._get_classes(attrs)
        if PRODUCT_BOX_CLASS in classes:
            self._close_box()  # 防御性处理（正常页面中卡片不会嵌套）
            self._box = {
                "pid": self._get_attr(attrs, "pid"),
                "classes": classes,
                "depth": self._div_depth,
                "title": "",
                "qty": "",
            }
        elif self._box is not None:
            if PRODUCT_TITLE_CLASS in classes:
                self._title_depth = self._div_depth
            elif PRODUCT_QTY_CLASS in classes:
                self._qty_depth = self._div_depth

    def handle_endtag(self, tag):
        if tag != "div":
            return
        if self._box is not None and self._div_depth == self._box["depth"]:
            self._close_box()
        else:
            if self._title_depth is not None and self._div_depth <= self._title_depth:
                self._title_depth = None
            if self._qty_depth is not None and self._div_depth <= self._qty_depth:
                self._qty_depth = None
        self._div_depth -= 1

    def handle_startendtag(self, tag, attrs):
        if tag != "div":
            return
        self.handle_starttag(tag, attrs)
        self.handle_endtag(tag)

    def handle_data(self, data):
        if self._box is None:
            return
        if self._title_depth is not None:
            self._box["title"] += data
        if self._qty_depth is not None:
            self._box["qty"] += data


def parse_products(html: str) -> list[Product]:
    """解析 HTML，返回商品卡片列表；一个商品都没找到时抛 ParseError。"""
    parser = _ProductBoxParser()
    parser.feed(html)
    parser.close()
    products = parser.products()
    if not products:
        raise ParseError("页面中未解析到任何商品卡片（页面结构可能已变化）")
    return products


def find_product(products, keyword: str) -> Optional[Product]:
    """按关键词（大小写不敏感）在商品列表中查找套餐；找不到返回 None。"""
    kw = keyword.strip().casefold()
    if not kw:
        return None
    for product in products:
        if product.name.strip().casefold() == kw:
            return product
    for product in products:
        if kw in product.name.strip().casefold():
            return product
    return None


def build_buy_url(page_url: str, pid: str) -> str:
    """根据列表页 URL 和动态解析出的 pid 生成购买链接（不硬编码 pid）。"""
    parts = urlsplit(page_url)
    return f"{parts.scheme}://{parts.netloc}/cart.php?a=add&pid={pid}"


def _check_challenge(html: str) -> None:
    """内容命中 Cloudflare 挑战页特征时抛 FetchError（blocked=True）。"""
    lowered = html.lower()
    for marker in CHALLENGE_MARKERS:
        if marker in lowered:
            raise FetchError(f"检测到 Cloudflare 挑战页（{marker!r}）", blocked=True)


def _fetch_via_requests(url: str, timeout: int, headers: dict) -> str:
    """默认抓取通道：requests。"""
    try:
        resp = requests.get(url, headers=headers, timeout=timeout)
    except requests.exceptions.Timeout as exc:
        raise FetchError(f"请求超时（>{timeout}s）") from exc
    except requests.exceptions.ConnectionError as exc:
        raise FetchError(f"网络连接失败（{exc.__class__.__name__}）") from exc
    except requests.exceptions.RequestException as exc:
        raise FetchError(f"请求异常（{exc.__class__.__name__}）") from exc

    if resp.status_code == 403:
        raise FetchError("HTTP 403（可能被 Cloudflare 拦截）", blocked=True)
    if resp.status_code != 200:
        raise FetchError(f"HTTP {resp.status_code}")

    html = resp.text
    if not html or len(html.strip()) < 500:
        raise FetchError("响应内容为空或过短")
    _check_challenge(html)
    return html


def _fetch_via_curl(url: str, timeout: int, headers: dict) -> str:
    """备用抓取通道：Windows 自带 curl.exe（普通 HTTP 客户端，不解挑战）。"""
    curl = shutil.which("curl")
    if not curl:
        raise FetchError("curl 备用通道不可用（未找到 curl 命令）")
    cmd = [
        curl, "-s", "-L", "--max-time", str(timeout), "--compressed",
        "-A", headers.get("User-Agent", DEFAULT_HEADERS["User-Agent"]),
        "-H", f"Accept: {headers.get('Accept', DEFAULT_HEADERS['Accept'])}",
        "-H", f"Accept-Language: {headers.get('Accept-Language', DEFAULT_HEADERS['Accept-Language'])}",
        url,
    ]
    try:
        proc = subprocess.run(cmd, capture_output=True, timeout=timeout + 10)
    except subprocess.TimeoutExpired as exc:
        raise FetchError(f"curl 请求超时（>{timeout}s）") from exc
    except OSError as exc:
        raise FetchError(f"curl 执行失败: {exc}") from exc

    if proc.returncode != 0:
        detail = proc.stderr.decode("utf-8", errors="replace").strip()
        raise FetchError(f"curl 请求失败（exit {proc.returncode}）{('：' + detail[:200]) if detail else ''}")
    html = proc.stdout.decode("utf-8", errors="replace")
    if not html or len(html.strip()) < 500:
        raise FetchError("curl 响应内容为空或过短")
    _check_challenge(html)
    return html


def fetch_page(url: str, timeout: int = DEFAULT_TIMEOUT,
               headers: Optional[dict] = None) -> str:
    """抓取页面并做基本校验；失败时抛 FetchError（原因写入异常消息）。

    requests 为默认通道；被 Cloudflare 拦截（403/挑战页）时自动
    切换到 curl 备用通道。
    """
    req_headers = dict(DEFAULT_HEADERS)
    if headers:
        req_headers.update(headers)
    try:
        return _fetch_via_requests(url, timeout, req_headers)
    except FetchError as exc:
        if not exc.blocked:
            raise
        log.warning("requests 被拦截（%s），切换到 curl 备用通道", exc.reason)
        return _fetch_via_curl(url, timeout, req_headers)


def selftest() -> int:
    """用 fixtures/cart_sample.html（当前真实页面样本）验证解析器。"""
    print(f"解析器自测（样本: {FIXTURE_PATH}）")
    with open(FIXTURE_PATH, encoding="utf-8", errors="replace") as fh:
        html = fh.read()
    products = parse_products(html)
    in_stock = sum(1 for p in products if p.status == STATUS_IN_STOCK)
    out_of_stock = len(products) - in_stock

    def check(desc, actual, expect):
        ok = actual == expect
        print(f"  [{'PASS' if ok else 'FAIL'}] {desc}: {actual}（期望 {expect}）")
        return ok

    all_ok = True
    all_ok &= check("产品总数", len(products), 81)
    all_ok &= check("有货产品数", in_stock, 18)
    all_ok &= check("缺货产品数", out_of_stock, 63)
    for keyword, expect in (
        ("LAX.AS3.Pro.TINY", STATUS_OUT_OF_STOCK),
        ("HKG.AS3.Pro.TINY", STATUS_IN_STOCK),
    ):
        product = find_product(products, keyword)
        got = product.status if product else "NOT_FOUND"
        all_ok &= check(f"{keyword} 库存状态", got, expect)
    if all_ok:
        print("[PASS] 当前真实页面样本测试通过")
        return 0
    print("[FAIL] 解析器自测未通过")
    return 1


def main(argv=None) -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:
        pass
    parser = argparse.ArgumentParser(prog="dmit", description="DMIT 页面抓取与解析模块")
    parser.add_argument("--selftest", action="store_true",
                        help="使用 fixtures/cart_sample.html 自测解析器")
    args = parser.parse_args(argv)
    if args.selftest:
        return selftest()
    parser.print_help()
    return 0


if __name__ == "__main__":
    sys.exit(main())
