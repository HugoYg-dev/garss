import feedparser
import time
import calendar
import email.utils
import os
import re
import pytz
from datetime import datetime
import yagmail
import json
import html
import shutil
from collections import OrderedDict
from urllib.parse import urlparse
import urllib.request
from multiprocessing import Pool, Manager

try:
    from curl_cffi import requests
except ImportError:
    import requests

DEFAULT_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
    "Accept": "application/rss+xml, application/atom+xml, application/xml;q=0.9, text/xml;q=0.8, text/html;q=0.7, */*;q=0.5",
    "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
    "Cache-Control": "no-cache"
}

NON_RETRYABLE_CODES = {401, 403, 404, 410}

def parse_feed_bytes(raw_bytes, content_type=""):
    """
    安全解析 RSS/Atom 原始字节流。
    当源站存在截断的多字节字符（如 UTF-8/GBK 按字节截断）时，feedparser 严格解码会失败并错误回退到 MacRoman / Windows-1252 等单字节编码，
    此处检测编码回退异常或声明编码与实际解析编码不符的情况，使用声明编码/UTF-8/GB18030 进行容错解码后重新解析。
    """
    feed = feedparser.parse(raw_bytes)
    bozo_exc = feed.get("bozo_exception")

    m_ct = re.search(r'charset=["\']?([^\s;"\']+)', content_type or "", re.I)
    http_enc = m_ct.group(1).strip() if m_ct else ""

    head_bytes = raw_bytes.lstrip(b"\xef\xbb\xbf")[:512]
    m_xml = re.match(rb'^\s*<\?xml[^>]*encoding=["\']([^"\']+)["\']', head_bytes, re.I)
    xml_enc = m_xml.group(1).decode("ascii", errors="ignore").strip() if m_xml else ""

    def normalize_enc(enc):
        low = enc.lower().replace("_", "-")
        if low in ("gb2312", "gbk", "cp936", "gb18030"):
            return "gb18030"
        if low == "utf8":
            return "utf-8"
        return low

    single_byte_fallbacks = {"iso-8859-1", "latin1", "latin-1", "ascii", "us-ascii", "windows-1252", "macroman", "iso-8859-2"}
    actual_enc = normalize_enc(feed.get("encoding") or "")
    declared_enc = normalize_enc(xml_enc or http_enc or "")

    needs_fallback = (
        isinstance(bozo_exc, (feedparser.CharacterEncodingOverride, feedparser.CharacterEncodingUnknown))
        or (declared_enc and declared_enc not in single_byte_fallbacks and actual_enc != declared_enc)
        or (not declared_enc and actual_enc in {"macroman", "windows-1252", "iso-8859-2"})
    )
    if not needs_fallback:
        return feed

    candidates = []
    deferred = []
    for raw_enc in (xml_enc, http_enc):
        if not raw_enc:
            continue
        enc = normalize_enc(raw_enc)
        if enc in single_byte_fallbacks:
            if enc not in deferred:
                deferred.append(enc)
        elif enc not in candidates:
            candidates.append(enc)

    for default_enc in ("utf-8", "gb18030"):
        if default_enc not in candidates:
            candidates.append(default_enc)
    for enc in deferred:
        if enc not in candidates:
            candidates.append(enc)

    best_text = None
    best_bad = None
    for idx, enc in enumerate(candidates):
        try:
            decoded = raw_bytes.decode(enc, errors="replace")
        except LookupError:
            continue
        bad = decoded.count("\ufffd")
        if bad == 0:
            best_text = decoded
            break
        if best_bad is None or bad < best_bad:
            best_bad = bad
            best_text = decoded
        # 若优先候选编码仅存在极少量损坏字符（如摘要按字节截断），直接采用
        if idx == 0 and enc not in single_byte_fallbacks and bad <= max(5, len(decoded) // 100):
            break

    if best_text is None:
        return feed

    cleaned = best_text.lstrip("\ufeff").replace("\ufffd", "")
    # 剔除 XML 1.0 非法控制字符，保留 \t \n \r
    cleaned = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", "", cleaned)
    cleaned = re.sub(
        r'^(\s*<\?xml[^>]*encoding=["\'])([^"\']+)(["\'])',
        r"\1utf-8\3",
        cleaned,
        count=1,
        flags=re.I,
    )
    return feedparser.parse(cleaned.encode("utf-8"))

def parse_entry_date(entrie):
    """多级容错解析 RSS 条目发布时间与北京时间日期"""
    pub_parsed = entrie.get("published_parsed") or entrie.get("updated_parsed") or entrie.get("created_parsed")
    if pub_parsed:
        try:
            ts = float(calendar.timegm(pub_parsed))
            beijing_tz = pytz.timezone('Asia/Shanghai')
            date_str = datetime.fromtimestamp(ts, beijing_tz).strftime("%Y-%m-%d")
            return ts, date_str, True
        except Exception:
            pass

    # 兜底：feedparser 未能解析时尝试原始字符串解析
    raw_date = entrie.get("published") or entrie.get("updated") or entrie.get("pubDate")
    if raw_date and isinstance(raw_date, str):
        try:
            dt = email.utils.parsedate_to_datetime(raw_date)
            ts = float(dt.timestamp())
            beijing_tz = pytz.timezone('Asia/Shanghai')
            date_str = datetime.fromtimestamp(ts, beijing_tz).strftime("%Y-%m-%d")
            return ts, date_str, True
        except Exception:
            pass

    return 0.0, "", False

def fetch_linux_do_fallback(feed_url="https://linux.do/latest.rss"):
    """
    针对 linux.do 在 GitHub Actions 等数据中心机房 IP 下遭遇 Cloudflare 429 频控/盾拦截的专用兜底抓取方案。
    使用 Jina Reader 渲染引擎进行无头提取，免配置 API Key 且具备高信誉出口网络。
    """
    results = []
    jina_url = f"https://r.jina.ai/{feed_url}"
    headers = {
        "User-Agent": "Mozilla/5.0",
        "X-Return-Format": "html",
        "Cache-Control": "no-cache",
    }

    # 策略 1：HTML 格式化解析（最精确直接）
    try:
        req = urllib.request.Request(jina_url, headers=headers)
        with urllib.request.urlopen(req, timeout=15) as resp:
            if resp.status == 200:
                html_text = resp.read().decode("utf-8", errors="ignore")
                pattern = r"<h3><a\s+href=[\"\x27]([^\"\x27]+)[\"\x27]>([\s\S]*?)</a></h3>[\s\S]*?<time>([\s\S]*?)</time>"
                matches = re.findall(pattern, html_text)
                beijing_tz = pytz.timezone("Asia/Shanghai")
                for link, title, raw_date in matches:
                    clean_title = html.unescape(title).strip().replace("\n", "").replace("\r", "")
                    clean_link = html.unescape(link).strip()
                    clean_date = html.unescape(raw_date).strip()
                    ts = 0.0
                    date_str = ""
                    has_date = False
                    try:
                        dt = email.utils.parsedate_to_datetime(clean_date)
                        ts = float(dt.timestamp())
                        date_str = datetime.fromtimestamp(ts, beijing_tz).strftime("%Y-%m-%d")
                        has_date = True
                    except Exception:
                        pass
                    results.append({
                        "title": clean_title,
                        "link": clean_link,
                        "date": date_str,
                        "timestamp": ts,
                        "has_explicit_date": has_date
                    })
    except Exception as e:
        print(f"[linux.do 兜底] Jina HTML 提取失败: {e}")

    # 策略 2：JSON 格式化兜底解析
    if not results:
        try:
            req = urllib.request.Request(jina_url, headers={"Accept": "application/json", "User-Agent": "Mozilla/5.0"})
            with urllib.request.urlopen(req, timeout=15) as resp:
                if resp.status == 200:
                    payload = json.loads(resp.read().decode("utf-8", errors="ignore"))
                    content = payload.get("data", {}).get("content", "")
                    pattern = r"###\s*\[(.*?)\]\((https://linux\.do/t/topic/\d+)\)[\s\S]*?([A-Za-z]+,\s*\d+\s+[A-Za-z]+\s+\d+\s+\d+:\d+:\d+\s+[+-]\d+)"
                    matches = re.findall(pattern, content)
                    beijing_tz = pytz.timezone("Asia/Shanghai")
                    for title, link, raw_date in matches:
                        clean_title = title.strip().replace("\n", "").replace("\r", "")
                        clean_link = link.strip()
                        ts = 0.0
                        date_str = ""
                        has_date = False
                        try:
                            dt = email.utils.parsedate_to_datetime(raw_date.strip())
                            ts = float(dt.timestamp())
                            date_str = datetime.fromtimestamp(ts, beijing_tz).strftime("%Y-%m-%d")
                            has_date = True
                        except Exception:
                            pass
                        results.append({
                            "title": clean_title,
                            "link": clean_link,
                            "date": date_str,
                            "timestamp": ts,
                            "has_explicit_date": has_date
                        })
        except Exception as e:
            print(f"[linux.do 兜底] Jina JSON 提取失败: {e}")

    return results[:10]

def fetch_v2ex_fallback(feed_url="https://www.v2ex.com/index.xml"):
    """
    针对 v2ex.com 在 Cloudflare 盾/质询拦截（返回 HTTP 403 / cf-mitigated: challenge）时的专用兜底抓取方案。
    多级高可用降级策略：
      策略 1: 官方公开 JSON API (https://www.v2ex.com/api/topics/latest.json)，用标准 urllib 请求（不携带浏览器特征，不触发 TLS 指纹校验）。
      策略 2: 原生 urllib 请求官方 index.xml（使用 Python 原生 TLS 栈，避免 curl_cffi Chrome 伪装指纹冲突）。
      策略 3: 公开 RSSHub 镜像 (https://rsshub.rss.tips/v2ex/topics/latest 等)。
    """
    results = []
    beijing_tz = pytz.timezone("Asia/Shanghai")
    headers = {"User-Agent": "Mozilla/5.0"}

    proxies = {}
    proxy_url = os.environ.get("RSS_PROXY") or os.environ.get("HTTPS_PROXY")
    if not proxy_url:
        sys_proxies = urllib.request.getproxies()
        proxy_url = sys_proxies.get("https") or sys_proxies.get("http")
    if proxy_url:
        proxies = {"http": proxy_url, "https": proxy_url}

    handler = urllib.request.ProxyHandler(proxies) if proxies else None
    opener = urllib.request.build_opener(handler) if handler else urllib.request.build_opener()

    # 策略 1：官方公开 API topics/latest.json (最稳定、结构标准、秒级时间戳)
    try:
        api_url = "https://www.v2ex.com/api/topics/latest.json"
        req = urllib.request.Request(api_url, headers=headers)
        with opener.open(req, timeout=12) as resp:
            if resp.status == 200:
                topics = json.loads(resp.read().decode("utf-8", errors="ignore"))
                for t in topics:
                    node_title = t.get("node", {}).get("title", "")
                    title_prefix = f"[{node_title}] " if node_title else ""
                    raw_title = t.get("title", "").replace("\n", "").replace("\r", "")
                    full_title = f"{title_prefix}{raw_title}"
                    topic_id = t.get("id")
                    replies = t.get("replies", 0)
                    link = f"https://www.v2ex.com/t/{topic_id}#reply{replies}"
                    ts = float(t.get("created", 0))
                    date_str = ""
                    has_date = False
                    if ts > 0:
                        date_str = datetime.fromtimestamp(ts, beijing_tz).strftime("%Y-%m-%d")
                        has_date = True
                    results.append({
                        "title": full_title,
                        "link": link,
                        "date": date_str,
                        "timestamp": ts,
                        "has_explicit_date": has_date
                    })
                if results:
                    print(f"[v2ex 兜底] 策略 1 (官方 JSON API) 成功获取 {len(results)} 条帖子。")
    except Exception as e:
        print(f"[v2ex 兜底] 策略 1 (官方 JSON API) 失败: {e}")

    # 策略 2：原生 urllib 抓取 index.xml
    if not results:
        try:
            req = urllib.request.Request(feed_url, headers=headers)
            with opener.open(req, timeout=12) as resp:
                if resp.status == 200:
                    feed = parse_feed_bytes(resp.read(), resp.headers.get("Content-Type", ""))
                    for entrie in feed.get("entries", []):
                        title = entrie.get("title", "").replace("\n", "").replace("\r", "")
                        link = entrie.get("link", "")
                        ts, date_str, has_date = parse_entry_date(entrie)
                        results.append({
                            "title": title,
                            "link": link,
                            "date": date_str,
                            "timestamp": ts,
                            "has_explicit_date": has_date
                        })
                    if results:
                        print(f"[v2ex 兜底] 策略 2 (原生 urllib index.xml) 成功获取 {len(results)} 条帖子。")
        except Exception as e:
            print(f"[v2ex 兜底] 策略 2 (原生 urllib index.xml) 失败: {e}")

    # 策略 3：高可用公开 RSSHub 镜像
    if not results:
        rsshub_candidates = [
            "https://rsshub.rss.tips/v2ex/topics/latest",
            f"{os.environ.get('RSSHUB_BASE_URL', 'https://rsshub.app')}/v2ex/topics/latest"
        ]
        for mirror_url in rsshub_candidates:
            try:
                req = urllib.request.Request(mirror_url, headers=headers)
                with opener.open(req, timeout=12) as resp:
                    if resp.status == 200:
                        feed = parse_feed_bytes(resp.read(), resp.headers.get("Content-Type", ""))
                        for entrie in feed.get("entries", []):
                            title = entrie.get("title", "").replace("\n", "").replace("\r", "")
                            link = entrie.get("link", "")
                            ts, date_str, has_date = parse_entry_date(entrie)
                            results.append({
                                "title": title,
                                "link": link,
                                "date": date_str,
                                "timestamp": ts,
                                "has_explicit_date": has_date
                            })
                        if results:
                            print(f"[v2ex 兜底] 策略 3 ({mirror_url}) 成功获取 {len(results)} 条帖子。")
                            break
            except Exception as e:
                print(f"[v2ex 兜底] 策略 3 ({mirror_url}) 失败: {e}")

    return results[:10]

def get_rss_info(feed_url, index, rss_info_list):
    result = {"result": []}
    
    # 智能修正已下线的私有 RSSHub 域名，自动映射复活 17 个关键源
    actual_url = feed_url
    rsshub_mirror = os.environ.get("RSSHUB_BASE_URL", "https://rsshub.app")
    if "rsshub.v2fy.com" in actual_url:
        actual_url = actual_url.replace("https://rsshub.v2fy.com", rsshub_mirror)

    # 代理配置探测
    proxies = {}
    proxy_url = os.environ.get("RSS_PROXY") or os.environ.get("HTTPS_PROXY")
    if not proxy_url:
        sys_proxies = urllib.request.getproxies()
        proxy_url = sys_proxies.get("https") or sys_proxies.get("http")
    if proxy_url:
        proxies = {"http": proxy_url, "https": proxy_url}

    for i in range(3):
        try:
            timeout_sec = (i + 1) * 8
            req_kwargs = {"headers": DEFAULT_HEADERS, "timeout": timeout_sec}
            if proxies:
                req_kwargs["proxies"] = proxies

            try:
                # 使用较新的 Chrome 浏览器指纹绕过 Cloudflare 防火墙
                resp = requests.get(actual_url, impersonate="chrome124", **req_kwargs)
            except TypeError:
                # 若降级为原生 requests，无 impersonate 参数
                resp = requests.get(actual_url, **req_kwargs)

            # 针对 linux.do 与 v2ex.com 遇到 429/403 频控/拦截，立刻切换至专用兜底服务，不进行无谓重试
            if "linux.do" in actual_url and resp.status_code in {403, 429}:
                print(f"[{index}] {feed_url} 遭遇 Cloudflare 频控/拦截 (HTTP {resp.status_code})，切换至专用兜底抓取...")
                fallback_entries = fetch_linux_do_fallback(actual_url)
                if fallback_entries:
                    result["result"] = fallback_entries
                    print(f"[{index}] {feed_url} 专属兜底抓取成功，获取到 {len(fallback_entries)} 条帖子。")
                    break

            if "v2ex.com" in actual_url and resp.status_code in {403, 429}:
                print(f"[{index}] {feed_url} 遭遇 Cloudflare 频控/拦截 (HTTP {resp.status_code})，切换至专用兜底抓取...")
                fallback_entries = fetch_v2ex_fallback(actual_url)
                if fallback_entries:
                    result["result"] = fallback_entries
                    print(f"[{index}] {feed_url} 专属兜底抓取成功，获取到 {len(fallback_entries)} 条帖子。")
                    break

            # 遇到明确拒绝或不存在的状态码，立即快速熔断，绝不无效重试
            if resp.status_code in NON_RETRYABLE_CODES:
                print(f"[{index}] {feed_url} 返回不可恢复状态码 HTTP {resp.status_code}，快速熔断。")
                break

            resp.raise_for_status()

            # 解析 RSS 响应
            content_type = resp.headers.get("content-type", "") if hasattr(resp, "headers") else ""
            feed = parse_feed_bytes(resp.content, content_type)
            feed_entries = feed.get("entries", [])
            
            # 若内容不是标准 RSS（如部分防火墙质询的 HTML 页面）
            if not feed_entries and feed.get("bozo", 0) == 1:
                print(f"[{index}] {feed_url} 响应内容非有效 XML/RSS 数据流。")
                break

            entries_to_process = feed_entries[:10] if len(feed_entries) > 10 else feed_entries
            for entrie in entries_to_process:
                title = entrie.get("title", "").replace("\n", "").replace("\r", "")
                link = entrie.get("link", "")
                ts, date_str, has_date = parse_entry_date(entrie)

                result["result"].append({
                    "title": title,
                    "link": link,
                    "date": date_str,
                    "timestamp": ts,
                    "has_explicit_date": has_date
                })
            break
        except Exception as e:
            print(f"[{index}] {feed_url} 第 {i+1} 次请求出错==>>", e)
            if "linux.do" in actual_url and ("429" in str(e) or "403" in str(e)):
                print(f"[{index}] {feed_url} 遭遇异常阻断，切换至专用兜底抓取...")
                fallback_entries = fetch_linux_do_fallback(actual_url)
                if fallback_entries:
                    result["result"] = fallback_entries
                    print(f"[{index}] {feed_url} 专属兜底抓取成功，获取到 {len(fallback_entries)} 条帖子。")
                    break
            if "v2ex.com" in actual_url and ("429" in str(e) or "403" in str(e)):
                print(f"[{index}] {feed_url} 遭遇异常阻断，切换至专用兜底抓取...")
                fallback_entries = fetch_v2ex_fallback(actual_url)
                if fallback_entries:
                    result["result"] = fallback_entries
                    print(f"[{index}] {feed_url} 专属兜底抓取成功，获取到 {len(fallback_entries)} 条帖子。")
                    break
            if i < 2:
                time.sleep(1)

    # 兜底守卫：若常规循环结束后 linux.do / v2ex 仍未获取到数据，最后执行一次兜底
    if not result["result"] and "linux.do" in actual_url:
        print(f"[{index}] {feed_url} 主流程未获取到数据，触发最终兜底抓取...")
        fallback_entries = fetch_linux_do_fallback(actual_url)
        if fallback_entries:
            result["result"] = fallback_entries
            print(f"[{index}] {feed_url} 最终兜底抓取成功，获取到 {len(fallback_entries)} 条帖子。")

    if not result["result"] and "v2ex.com" in actual_url:
        print(f"[{index}] {feed_url} 主流程未获取到数据，触发最终兜底抓取...")
        fallback_entries = fetch_v2ex_fallback(actual_url)
        if fallback_entries:
            result["result"] = fallback_entries
            print(f"[{index}] {feed_url} 最终兜底抓取成功，获取到 {len(fallback_entries)} 条帖子。")

    rss_info_list[index] = result["result"]
    print("本次爬取==》》", feed_url, "<<<===", index, len(result["result"]))
    # 剩余数量
    remaining_amount = 0
    for tmp_rss_info_atom in rss_info_list:
        if isinstance(tmp_rss_info_atom, int):
            remaining_amount = remaining_amount + 1
            
    print("当前进度 | 剩余数量", remaining_amount, "已完成==>>", len(rss_info_list) - remaining_amount)
    return result["result"]
    


def send_mail(email, title, contents):
    # 判断secret.json是否存在
    user = ""
    password = ""
    host = ""
    try:
        if(os.environ["MAIL_USER"]):
            user = os.environ["MAIL_USER"]
        if(os.environ["MAIL_PASSWORD"]):
            password = os.environ["MAIL_PASSWORD"]
        if(os.environ["MAIL_HOST"]):
            host = os.environ["MAIL_HOST"]
    except KeyError:
        print("无法获取github的secrets配置信息,开始使用本地变量")
        if(os.path.exists(os.path.join(os.getcwd(),"secret.json"))):
            with open(os.path.join(os.getcwd(),"secret.json"),'r') as load_f:
                load_dict = json.load(load_f)
                user = load_dict["user"]
                password = load_dict["password"]
                host = load_dict["host"]
                # print(load_dict)
        else:
            print("无法获取发件人信息")
    
    # 连接邮箱服务器
    # yag = yagmail.SMTP(user=user, password=password, host=host)
    yag = yagmail.SMTP(user = user, password = password, host=host)
    # 发送邮件
    yag.send(email, title, contents)

def format_item_link(item, is_new):
    """安全格式化 Markdown 表格行超链接，根除尾部悬挂管道符问题"""
    title = item.get("title", "").replace("|", r"\|").replace("[", r"\[").replace("]", r"\]")
    date_str = item.get("date", "")
    link = item.get("link", "")
    if is_new:
        suffix = f" 🌈 {date_str}" if date_str else " 🌈"
    else:
        suffix = f" | {date_str}" if date_str else ""
    return f"[{title}{suffix}]({link})"

def get_last_run_timestamp(readme_path="README.md"):
    try:
        target = os.path.join(os.getcwd(), readme_path)
        if os.path.exists(target):
            with open(target, "r", encoding="utf-8") as f:
                content = f.read()
            m = re.search(r"生产时间\s+(\d{4}-\d{2}-\d{2}\s+\d{2}:\d{2}:\d{2})", content)
            if m:
                beijing_tz = pytz.timezone('Asia/Shanghai')
                dt = datetime.strptime(m.group(1), "%Y-%m-%d %H:%M:%S")
                dt = beijing_tz.localize(dt)
                return dt.timestamp()
    except Exception:
        pass
    return None

CATEGORY_ICONS = {
    "软件工具": "🛠️",
    "活着的个人独立博客": "✍️",
    "数码": "📱",
    "IT团队博客": "💻",
    "公司官方新闻": "🏢",
    "互联网类": "🌐",
    "金融类": "📈",
    "科技类": "🔬",
    "学习类": "📚",
    "学术类": "🎓",
    "生活类": "☕",
    "内容平台": "📰",
    "影视资源": "🎬",
    "资源类": "📦",
    "Telegram优质频道RSS订阅": "✈️"
}

def parse_readme_categories_and_feeds(content):
    """
    解析 EditREADME.md 内容，提取所有分类与关联的 RSS 源信息，保持原始出现顺序
    返回:
      categories: OrderedDict[cat_name -> {'id': cat_id, 'feeds': [feed_dict]}]
      all_feeds: list[feed_dict]
    """
    categories = OrderedDict()
    all_feeds = []
    current_cat_name = "未分类"
    current_cat_id = "未分类"

    for line in content.splitlines(True):
        m_cat = re.search(r'<h2 id=[\"\x27]?([^\"\x27>]+)[\"\x27]?>([\s\S]*?)</h2>', line)
        if m_cat and '|' in line:
            current_cat_id = m_cat.group(1).strip()
            current_cat_name = m_cat.group(2).strip()
            if current_cat_name not in categories:
                categories[current_cat_name] = {'id': current_cat_id, 'feeds': []}
            continue

        if '{{latest_content}}' in line and '[订阅地址]' in line:
            m_link = re.findall(r'\[订阅地址\]\((.*?)\)', line)
            m_cols = re.match(r'\|\s*(.*?)\s*\|\s*(.*?)\s*\|\s*(.*?)\s*\|\s*(.*?)\s*\|\s*.*?\[订阅地址\]\((.*?)\).*?\|', line)
            feed_name = m_cols.group(2).strip() if m_cols else ''
            link = m_link[0].strip() if m_link else ''

            feed_item = {
                'index': len(all_feeds),
                'category': current_cat_name,
                'category_id': current_cat_id,
                'name': feed_name,
                'link': link,
                'line': line
            }
            all_feeds.append(feed_item)
            if current_cat_name in categories:
                categories[current_cat_name]['feeds'].append(feed_item)

    return categories, all_feeds

def render_categorized_news(categorized_news, total_new_count):
    """渲染具有分类结构、导航速览及源站标注的邮件/README 新闻索引 HTML"""
    if not categorized_news or total_new_count == 0:
        return '<div style="padding: 16px; color: #8C7B75; font-size: 14px;">今日暂无新出炉的小蛋糕~</div>'

    html_parts = []

    # 1. 顶部分类速览卡片（提供分类汇总与锚点跳转导航）
    nav_items = []
    for cat_name, cat_data in categorized_news.items():
        articles = cat_data.get('articles', [])
        if not articles:
            continue
        cat_id = cat_data.get('id', cat_name)
        icon = CATEGORY_ICONS.get(cat_name, '📂')
        nav_items.append(
            f'<a href="#cat-{html.escape(cat_id, quote=True)}" style="color: #584D49; text-decoration: none; border-bottom: 1px dashed #A69992; margin-right: 12px; display: inline-block;">'
            f'{icon} {html.escape(cat_name)} <span style="font-size: 12px; color: #8C7B75;">({len(articles)})</span></a>'
        )

    if nav_items:
        nav_html = (
            '<div style="margin: 14px 0 22px 0; padding: 12px 14px; background-color: #F7F5F0; border: 1px solid #E8E2D9; border-radius: 6px; font-size: 13px; line-height: 2; color: #584D49;">'
            '<div style="font-weight: bold; margin-bottom: 4px;">📑 今日分类速览：</div>'
            + ''.join(nav_items)
            + '</div>'
        )
        html_parts.append(nav_html)

    # 2. 循环各分类及分类下文章
    for cat_name, cat_data in categorized_news.items():
        articles = cat_data.get('articles', [])
        if not articles:
            continue
        cat_id = cat_data.get('id', cat_name)
        icon = CATEGORY_ICONS.get(cat_name, '📂')

        # 分类标题栏
        cat_header_html = (
            f'<div id="cat-{html.escape(cat_id, quote=True)}" style="margin-top: 24px; margin-bottom: 8px; padding: 7px 12px; background-color: #584D49; color: #FAF6EA; border-radius: 4px; font-size: 15px; font-weight: bold;">'
            f'{icon} {html.escape(cat_name)} <span style="font-size: 12px; font-weight: normal; color: #DCD0C7;">（共 {len(articles)} 篇）</span>'
            '</div>'
        )
        html_parts.append(cat_header_html)

        # 分类内文章列表
        for idx, art in enumerate(articles):
            atom_link = art['link']
            title = art['title']
            source_name = art.get('feed_name', '').strip()
            global_num = art['global_num']

            source_tag = f'【{html.escape(source_name)}】 ' if source_name else ''
            link_content = f'🌈 ‣ {source_tag}{html.escape(title)} | 第{global_num}篇'

            bg_style = "background-color:#FAF6EA;" if (idx % 2 == 0) else ""
            row_html = (
                f'<div style="line-height:3;{bg_style}">'
                f'<a href="{html.escape(atom_link, quote=True)}" style="line-height:2;text-decoration:none;display:block;color:#584D49;">'
                f'{link_content}'
                f'</a></div>'
            )
            html_parts.append(row_html)

    return ''.join(html_parts)

def replace_readme():
    new_edit_readme_md = ["", ""]

    # 读取EditREADME.md
    print("replace_readme")
    with open(os.path.join(os.getcwd(),"EditREADME.md"),'r', encoding="utf-8") as load_f:
        edit_readme_md = load_f.read()

    new_edit_readme_md[0] = edit_readme_md

    # 解析所有分类与 feed 对应关系
    categories, all_feeds = parse_readme_categories_and_feeds(edit_readme_md)
    total_feeds_count = len(all_feeds)

    # 填充统计RSS数量
    new_edit_readme_md[0] = new_edit_readme_md[0].replace("{{rss_num}}", str(total_feeds_count))
    # 填充统计时间
    ga_rss_datetime = datetime.fromtimestamp(int(time.time()),pytz.timezone('Asia/Shanghai')).strftime('%Y-%m-%d %H:%M:%S')
    new_edit_readme_md[0] = new_edit_readme_md[0].replace("{{ga_rss_datetime}}", str(ga_rss_datetime))

    # 使用进程池进行数据获取，获得rss_info_list
    rss_info_list = Manager().list(range(total_feeds_count))
    print('初始化完毕==》', rss_info_list)

    # 创建一个最多开启8进程的进程池
    po = Pool(8)

    for feed_item in all_feeds:
        po.apply_async(get_rss_info, (feed_item["link"], feed_item["index"], rss_info_list))

    # 关闭进程池,不再接收新的任务,开始执行任务
    po.close()

    # 主进程等待所有子进程结束
    po.join()
    print("----结束----", rss_info_list)

    # 固定 24 小时自然滑动窗口：判定距今 24 小时内发布的文章为新文章（与邮件标题声明的“保质期 24 小时”严格对齐）
    TIME_WINDOW_SECONDS = 24 * 3600
    FUTURE_TOLERANCE_SECONDS = 3600
    now_ts = time.time()
    window_start_ts = now_ts - TIME_WINDOW_SECONDS

    def is_new_entry(item):
        try:
            ts = float(item.get("timestamp", 0))
        except (ValueError, TypeError):
            ts = 0.0
        if ts > 0:
            return window_start_ts <= ts <= (now_ts + FUTURE_TOLERANCE_SECONDS)
        # 无有效时间戳的文章坚决不标记为新，根除幽灵文章每日重复推送
        return False

    seen_links = set()

    def normalize_link(url):
        if not url:
            return ""
        p = urlparse(url.strip())
        path = p.path.rstrip("/")
        return f"{p.scheme.lower()}://{p.netloc.lower()}{path}" + (f"?{p.query}" if p.query else "")

    # 初始化分类文章收集器，保持分类出现顺序
    categorized_news = OrderedDict()
    for cat_name, cat_data in categories.items():
        categorized_news[cat_name] = {
            "id": cat_data["id"],
            "articles": []
        }

    global_new_num = 0

    for feed_item in all_feeds:
        index = feed_item["index"]
        cat_name = feed_item["category"]
        feed_name = feed_item["name"]
        link = feed_item["link"]
        raw_line = feed_item["line"]

        rss_info = rss_info_list[index]
        if not isinstance(rss_info, list):
            rss_info = []

        latest_content = ""
        parse_result = urlparse(link)
        scheme_netloc_url = str(parse_result.scheme) + "://" + str(parse_result.netloc)
        latest_content = f"[暂无法通过爬虫获取信息, 点击进入源网站主页]({scheme_netloc_url})"

        # 加入到分类索引
        try:
            for rss_info_atom in rss_info:
                if is_new_entry(rss_info_atom):
                    atom_link = rss_info_atom.get("link", "").strip()
                    norm_link = normalize_link(atom_link)
                    if not norm_link or norm_link in seen_links:
                        continue
                    seen_links.add(norm_link)
                    global_new_num += 1

                    article_data = {
                        "link": atom_link,
                        "title": rss_info_atom.get("title", ""),
                        "feed_name": feed_name,
                        "date": rss_info_atom.get("date", ""),
                        "global_num": global_new_num,
                    }
                    categorized_news[cat_name]["articles"].append(article_data)

        except Exception as e:
            print("An exception occurred in news index:", e)

        if len(rss_info) > 0:
            latest_content = format_item_link(rss_info[0], is_new_entry(rss_info[0]))

        if len(rss_info) > 1:
            latest_content = latest_content + "<br/>" + format_item_link(rss_info[1], is_new_entry(rss_info[1]))

        # 生成更新后的表格行并替换
        new_line = raw_line.replace("{{latest_content}}", latest_content, 1)
        new_edit_readme_md[0] = new_edit_readme_md[0].replace(raw_line, new_line, 1)

    # 渲染分类新闻索引 HTML
    news_html = render_categorized_news(categorized_news, global_new_num)

    # 替换 EditREADME 中的索引
    new_edit_readme_md[0] = new_edit_readme_md[0].replace("{{news}}", news_html)
    # 替换 EditREADME 中的新文章数量索引
    new_edit_readme_md[0] = new_edit_readme_md[0].replace("{{new_num}}", str(global_new_num))
    # 添加 CDN
    new_edit_readme_md[0] = new_edit_readme_md[0].replace("./_media", "https://cdn.jsdelivr.net/gh/zhaoolee/garss/_media")

    # 将新内容写入 README.md
    with open(os.path.join(os.getcwd(),"README.md"),'w', encoding="utf-8") as load_f:
        load_f.write(new_edit_readme_md[0])

    mail_re = r'邮件内容区开始>([.\S\s]*)<邮件内容区结束'
    reResult = re.findall(mail_re, new_edit_readme_md[0])
    new_edit_readme_md[1] = reResult

    return new_edit_readme_md

# 将README.md复制到docs中

def cp_readme_md_to_docs():
    shutil.copyfile(os.path.join(os.getcwd(),"README.md"), os.path.join(os.getcwd(), "docs","README.md"))
    
def cp_media_to_docs():
    if os.path.exists(os.path.join(os.getcwd(), "docs","_media")):
        shutil.rmtree(os.path.join(os.getcwd(), "docs","_media"))	
    shutil.copytree(os.path.join(os.getcwd(),"_media"), os.path.join(os.getcwd(), "docs","_media"))

def get_email_list():
    email_list = []
    with open(os.path.join(os.getcwd(),"tasks.json"),'r') as load_f:
        load_dic = json.load(load_f)
        for task in load_dic["tasks"]:
            email_list.append(task["email"])
    return email_list

# 创建opml订阅文件

def create_opml():

    result = "";
    result_v1 = "";

    # <outline text="CNET News.com" description="Tech news and business reports by CNET News.com. Focused on information technology, core topics include computers, hardware, software, networking, and Internet media." htmlUrl="http://news.com.com/" language="unknown" title="CNET News.com" type="rss" version="RSS2" xmlUrl="http://news.com.com/2547-1_3-0-5.xml"/>

    with open(os.path.join(os.getcwd(),"EditREADME.md"),'r') as load_f:
        edit_readme_md = load_f.read();

        ## 将信息填充到opml_info_list
        opml_info_text_list =  re.findall(r'.*\{\{latest_content\}\}.*\[订阅地址\]\(.*\).*' ,edit_readme_md);

        for opml_info_text in opml_info_text_list:


            # print('==', opml_info_text)

            opml_info_text_format_data = re.match(r'\|(.*)\|(.*)\|(.*)\|(.*)\|.*\[订阅地址\]\((.*)\).*\|',opml_info_text)

            # print("data==>>", opml_info_text_format_data)

            # print("总信息", opml_info_text_format_data[0].strip())
            # print("编号==>>", opml_info_text_format_data[1].strip())
            # print("text==>>", opml_info_text_format_data[2].strip())
            # print("description==>>", opml_info_text_format_data[3].strip())
            # print("data004==>>", opml_info_text_format_data[4].strip())
            print('##',opml_info_text_format_data[2].strip())
            print(opml_info_text_format_data[3].strip())
            print(opml_info_text_format_data[5].strip())
            

            opml_info = {}
            opml_info["text"] = opml_info_text_format_data[2].strip()
            opml_info["description"] = opml_info_text_format_data[3].strip()
            opml_info["htmlUrl"] = opml_info_text_format_data[5].strip()
            opml_info["title"] = opml_info_text_format_data[2].strip()
            opml_info["xmlUrl"] = opml_info_text_format_data[5].strip()

            # print('opml_info==>>', opml_info);
            


            opml_info_text = '<outline  text="{text}" description="{description}" htmlUrl="{htmlUrl}" language="unknown" title="{title}" type="rss" version="RSS2" xmlUrl="{xmlUrl}"/>'

            opml_info_text_v1 = '      <outline text="{title}" title="{title}" type="rss"  \n            xmlUrl="{xmlUrl}" htmlUrl="{htmlUrl}"/>'

            opml_info_text =  opml_info_text.format(
                text=opml_info["text"], 
                description=opml_info["description"], 
                htmlUrl = opml_info["htmlUrl"],
                title=opml_info["title"],
                xmlUrl=opml_info["xmlUrl"]
            )

            opml_info_text_v1 =  opml_info_text_v1.format(
                htmlUrl = opml_info["htmlUrl"],
                title=opml_info["title"],
                xmlUrl=opml_info["xmlUrl"]
            )

            result = result + opml_info_text + "\n"

            result_v1 = result_v1 + opml_info_text_v1 + "\n"
    
    zhaoolee_github_garss_subscription_list = "";
    with open(os.path.join(os.getcwd(),"rss-template-v2.txt"),'r') as load_f:
        zhaoolee_github_garss_subscription_list_template = load_f.read();
        GMT_FORMAT = '%a, %d %b %Y %H:%M:%S GMT'
        date_created = datetime.utcnow().strftime(GMT_FORMAT);
        date_modified = datetime.utcnow().strftime(GMT_FORMAT);
        zhaoolee_github_garss_subscription_list = zhaoolee_github_garss_subscription_list_template.format(result=result, date_created=date_created, date_modified=date_modified);
        # print(zhaoolee_github_garss_subscription_list);

    # 将内容写入
    with open(os.path.join(os.getcwd(),"zhaoolee_github_garss_subscription_list_v2.opml"),'w') as load_f:
        load_f.write(zhaoolee_github_garss_subscription_list)

    zhaoolee_github_garss_subscription_list_v1 = ""
    with open(os.path.join(os.getcwd(),"rss-template-v1.txt"),'r') as load_f:
        zhaoolee_github_garss_subscription_list_template = load_f.read();
        zhaoolee_github_garss_subscription_list_v1 = zhaoolee_github_garss_subscription_list_template.format(result=result_v1);
        # print(zhaoolee_github_garss_subscription_list_v1);

    # 将内容写入
    with open(os.path.join(os.getcwd(),"zhaoolee_github_garss_subscription_list_v1.opml"),'w') as load_f:
        load_f.write(zhaoolee_github_garss_subscription_list_v1)




        
    # print(result)

def create_json():
    result = {"garssInfo": []}
    with open(os.path.join(os.getcwd(),"EditREADME.md"),'r') as load_f:
        edit_readme_md = load_f.read();
        ## 将信息填充到opml_info_list
        opml_info_text_list =  re.findall(r'.*\{\{latest_content\}\}.*\[订阅地址\]\(.*\).*' ,edit_readme_md);
        for opml_info_text in opml_info_text_list:
            opml_info_text_format_data = re.match(r'\|(.*)\|(.*)\|(.*)\|(.*)\|.*\[订阅地址\]\((.*)\).*\|',opml_info_text)
            opml_info = {}
            opml_info["description"] = opml_info_text_format_data[3].strip()
            opml_info["title"] = opml_info_text_format_data[2].strip()
            opml_info["xmlUrl"] = opml_info_text_format_data[5].strip()
            result["garssInfo"].append(opml_info)
    with open("./garssInfo.json","w", encoding="utf-8") as f:
        json.dump(result, f, ensure_ascii=False, indent=4)

def main():
    create_json()
    create_opml()
    readme_md = replace_readme()
    cp_readme_md_to_docs()
    cp_media_to_docs()
    email_list = get_email_list()

    mail_re = r'邮件内容区开始>([.\S\s]*)<邮件内容区结束'
    reResult = re.findall(mail_re, readme_md[0])

    try:
        send_mail(email_list, "嘎!RSS订阅", reResult)
    except Exception as e:
        print("==邮件设信息置错误===》》", e)


if __name__ == "__main__":
    main()