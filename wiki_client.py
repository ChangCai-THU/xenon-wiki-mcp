# -*- coding: utf-8 -*-
"""XENON wiki (DokuWiki) 客户端：登录、页面树遍历、原始 wikitext 抓取。

只用 Python 标准库（兼容系统自带的 python3.6）。
凭据从 ~/.config/xenon-wiki/credentials 读取（ini 格式，[wiki] user/password）。

注意：本机 CA 证书 bundle 不含 INFN 的 CA，因此关闭了证书校验
（与浏览器里手动接受证书等价，仅限这台机器访问该站点）。
"""
import configparser
import http.cookiejar
import os
import re
import ssl
import time
import urllib.parse
import urllib.request

WIKI_BASE = "https://xe1t-wiki.lngs.infn.it"
CREDENTIALS_PATH = os.path.expanduser("~/.config/xenon-wiki/credentials")

USER_AGENT = "xenon-wiki-mcp/0.1 (index builder)"


def _ssl_context():
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    return ctx


def load_credentials(path=CREDENTIALS_PATH):
    cp = configparser.ConfigParser()
    if not cp.read(path):
        raise RuntimeError("找不到凭据文件: %s" % path)
    return cp["wiki"]["user"], cp["wiki"]["password"]


class WikiClient(object):
    """一个已登录的 DokuWiki 会话。不是线程安全的——每个线程各建一个。"""

    def __init__(self, base=WIKI_BASE, credentials_path=CREDENTIALS_PATH):
        self.base = base.rstrip("/")
        user, password = load_credentials(credentials_path)
        cj = http.cookiejar.CookieJar()
        self._opener = urllib.request.build_opener(
            urllib.request.HTTPCookieProcessor(cj),
            urllib.request.HTTPSHandler(context=_ssl_context()),
        )
        self._opener.addheaders = [("User-Agent", USER_AGENT)]
        self.login(user, password)

    def _post(self, url, params, timeout=30):
        data = urllib.parse.urlencode(params).encode("utf-8")
        req = urllib.request.Request(url, data=data)
        return self._opener.open(req, timeout=timeout).read().decode("utf-8", "replace")

    def _get(self, url, timeout=30):
        return self._opener.open(url, timeout=timeout).read().decode("utf-8", "replace")

    def login(self, user, password):
        html = self._post(self.base + "/doku.php",
                          {"id": "xenon", "do": "login", "u": user, "p": password})
        if "do=logout" not in html and "Logout" not in html:
            raise RuntimeError("wiki 登录失败，请检查 %s 中的用户名密码" % CREDENTIALS_PATH)

    def index_children(self, namespace=""):
        """返回 (子 namespace 列表, 页面 id 列表)。namespace 用冒号分隔。"""
        html = self._post(self.base + "/lib/exe/ajax.php",
                          {"call": "index", "idx": namespace})
        namespaces = re.findall(r'href="/doku\.php\?idx=([^"&]+)"[^>]*class="idx_dir"', html)
        # 页面链接形如 /doku.php?id=xxx（ajax 索引返回里 id 链接不带 idx=）
        pages = re.findall(r'href="/doku\.php\?id=([^"&]+)"', html)
        pages = [urllib.parse.unquote(pid) for pid in pages]
        namespaces = [urllib.parse.unquote(ns) for ns in namespaces]
        return sorted(set(namespaces)), sorted(set(pages))

    def crawl_page_tree(self, progress=None):
        """递归遍历整棵页面树，返回全部页面 id 的列表。"""
        all_pages = []
        seen_ns = set()
        stack = [""]
        while stack:
            ns = stack.pop()
            if ns in seen_ns:
                continue
            seen_ns.add(ns)
            children, pages = _retry(lambda: self.index_children(ns))
            all_pages.extend(pages)
            stack.extend(children)
            if progress:
                progress(len(seen_ns), len(all_pages))
        return sorted(set(all_pages))

    def fetch_raw(self, page_id, timeout=30, retries=2):
        """抓取页面的原始 wikitext。页面不存在时 DokuWiki 返回的是
        "This topic does not exist yet" HTML 提示页（含动态 sectok，内容
        每次请求都变，md5 不稳定），此时归一化为空串，使新建页面的
        base_md5 冲突检测可行。"""
        url = self.base + "/doku.php?" + urllib.parse.urlencode(
            {"id": page_id, "do": "export_raw"})
        last = None
        for attempt in range(retries + 1):
            try:
                text = self._get(url, timeout=timeout)
                if (text.lstrip().lower().startswith("<!doctype html")
                        and "does not exist yet" in text):
                    text = ""
                # 温和限速: 每个请求后短暂停顿, 避免给 wiki 服务器造成压力
                time.sleep(0.15)
                return text
            except Exception as e:  # noqa
                last = e
                time.sleep(1.5 * (attempt + 1))
        raise last

    def get_sectok(self, page_id, timeout=30):
        """从编辑页面提取 CSRF token (sectok)。"""
        url = self.base + "/doku.php?" + urllib.parse.urlencode(
            {"id": page_id, "do": "edit"})
        html = self._get(url, timeout=timeout)
        m = re.search(r'name="sectok"\s+value="([^"]+)"', html)
        if not m:
            raise RuntimeError("拿不到 sectok（编辑表单解析失败）: " + page_id)
        return m.group(1)

    def save_page(self, page_id, text, summary, timeout=60):
        """保存页面并用 export_raw 读回校验。返回 (ok, readback_text)。

        白名单/冲突检测/备份等安全约束在 MCP 层 (mcp_server.py) 强制执行，
        本方法只做 sectok + save + readback。
        """
        sectok = self.get_sectok(page_id)
        self._post(self.base + "/doku.php", {
            "id": page_id, "do": "save", "sectok": sectok,
            "wikitext": text, "summary": summary}, timeout=timeout)
        time.sleep(1)
        back = self.fetch_raw(page_id)
        return back.strip() == text.strip(), back


def page_url(page_id):
    return WIKI_BASE + "/doku.php?" + urllib.parse.urlencode({"id": page_id})


def _retry(fn, attempts=3):
    last = None
    for i in range(attempts):
        try:
            return fn()
        except Exception as e:  # noqa
            last = e
            time.sleep(2 * (i + 1))
    raise last


import threading  # noqa: E402
from concurrent.futures import ThreadPoolExecutor  # noqa: E402

_tls = threading.local()


def thread_client():
    """每个调用线程一个登录会话（WikiClient 不是线程安全的）。"""
    if not hasattr(_tls, "client"):
        _tls.client = WikiClient()
    return _tls.client


def crawl_page_tree_parallel(workers=4, progress=None):
    """多线程递归遍历整棵页面树，返回全部页面 id 列表。

    namespace 之间互相独立，可以并行展开；每个请求约 0.5 s，
    串行全站要十几分钟，并行后约几分钟。
    """
    all_pages = []
    seen_ns = set()
    pending = [""]
    lock = threading.Lock()
    errors = []

    def expand(ns):
        children, pages = _retry(lambda: thread_client().index_children(ns))
        return ns, children, pages

    with ThreadPoolExecutor(max_workers=workers) as ex:
        futures = {}
        while pending or futures:
            while pending:
                ns = pending.pop()
                if ns in seen_ns:
                    continue
                seen_ns.add(ns)
                futures[ex.submit(expand, ns)] = ns
            # 等任意一个完成
            done = []
            for fut in list(futures):
                if fut.done():
                    done.append(fut)
            if not done:
                time.sleep(0.05)
                continue
            for fut in done:
                futures.pop(fut)
                try:
                    ns, children, pages = fut.result()
                    all_pages.extend(pages)
                    pending.extend(children)
                except Exception as e:  # noqa
                    errors.append(str(e))
            if progress:
                progress(len(seen_ns), len(all_pages))
    if errors:
        print("警告: %d 个 namespace 展开失败: %s" % (len(errors), errors[:3]))
    return sorted(set(all_pages))


_HEADING_RE = re.compile(r"^={2,6}\s*(.+?)\s*={2,6}\s*$", re.M)


def extract_title(page_id, wikitext):
    m = _HEADING_RE.search(wikitext or "")
    if m:
        return m.group(1).strip()
    return page_id.split(":")[-1]
