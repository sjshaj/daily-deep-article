import html, json, logging, os, random, re, time
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import feedparser, requests, trafilatura
import urllib3.util.connection as _u3conn
_u3conn.HAS_IPV6 = False  # Actions runner 偶发 IPv6 不通
import site_builder
from google import genai
from google.genai import types

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
log = logging.getLogger(__name__)

PRIMARY_MODEL, FALLBACK_MODEL = "gemini-4-hydrogen", "gemini-3.8-flash"
HISTORY_FILE, MAX_HISTORY, RECENT_DEDUP, TG_LIMIT = Path("history.json"), 100, 30, 4096
HEADERS = {"User-Agent": "Mozilla/5.0 (X11; Linux x86_64) Chrome/131.0.0.0 Safari/537.36"}
BOT_HEADERS = {"User-Agent": "daily-deep-article/1.0 (RSS reader; +https://guji.dpdns.org/)"}
YUANBAO_URL = "https://api.wsa.cloud.tencent.com/SearchPro"
COLLECT_DEADLINE_SEC, FETCH_DEADLINE_SEC, MAX_HTML_BYTES = 8.0, 8.0, 512 * 1024

RSS_FEEDS = [
    # 一手文书与监管
    ("SEC Press Releases", "https://www.sec.gov/news/pressreleases.rss"),
    ("FTC Press Releases", "https://www.ftc.gov/feeds/press-release.xml"),
    ("DOJ Press Releases", "https://www.justice.gov/news/rss?type=press_release&m=1"),
    ("GAO Reports", "https://www.gao.gov/rss/reports.xml"),
    ("SCOTUSblog", "https://www.scotusblog.com/feed/"),
    ("Courthouse News", "https://www.courthousenews.com/feed/"),
    # 调查与深度
    ("ProPublica", "https://www.propublica.org/feeds/propublica/main"),
    ("The Marshall Project", "https://www.themarshallproject.org/rss/recent.rss"),
    ("OCCRP", "https://www.occrp.org/en/feed"),
    ("Bellingcat", "https://www.bellingcat.com/feed/"),
    # 科技、医疗、环境、学术
    ("Rest of World", "https://restofworld.org/feed/"),
    ("404 Media", "https://www.404media.co/rss/"),
    ("KFF Health News", "https://kffhealthnews.org/feed/"),
    ("Grist", "https://grist.org/feed/"),
    ("Retraction Watch", "https://retractionwatch.com/feed/"),
    # 社会与族群
    ("NPR Code Switch", "https://feeds.npr.org/510312/podcast.xml"),
]
RSS_MAX_AGE_DAYS = 30  # 能解析出发布时间且超过 30 天的条目直接丢弃
CN_TZ = timezone(timedelta(hours=8))


def realtime_query() -> str:
    now = datetime.now(CN_TZ)
    return f"{now.year}年{now.month}月 财报 OR 判决 OR 监管通报 OR 调查"


_TAG_RE = re.compile(r"<(/?)(b|i|blockquote|a)(\s+[^>]*)?>", re.I)
_HREF_RE = re.compile(r"""href\s*=\s*(['"])(https?://[^'"]+)\1""", re.I)


def clean_text(raw: str, max_len: int = 450) -> str:
    text = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", html.unescape(raw or ""))).strip()
    return text[:max_len].rstrip() + "..." if len(text) > max_len else text


def _bigrams(s: str) -> set[str]:
    norm = re.sub(r"[\W_]+", "", s.lower())
    return {norm[i:i + 2] for i in range(len(norm) - 1)} if len(norm) >= 2 else ({norm} if norm else set())


def is_similar_title(title: str, recent_bigrams: list[set[str]], threshold: float = 0.45) -> bool:
    bg = _bigrams(title)
    if not bg:
        return False
    return any(len(bg & rb) / len(bg | rb) >= threshold for rb in recent_bigrams if rb)


def load_history(path: Path = HISTORY_FILE) -> list[dict[str, str]]:
    if not path.exists():
        return []
    try:
        data = json.loads(path.read_text("utf-8"))
        return [x for x in data if isinstance(x, dict) and x.get("url")] if isinstance(data, list) else []
    except Exception as exc:
        log.warning("history.json 读取失败，按空处理: %s", exc)
        return []


def _entry_date(e: Any) -> datetime | None:
    for k in ("published_parsed", "updated_parsed"):
        t = e.get(k)
        if t:
            try:
                return datetime(*t[:6], tzinfo=timezone.utc)
            except Exception:
                pass
    return None


def fetch_rss(session: requests.Session, name: str, url: str, limit: int = 8) -> list[dict[str, str]]:
    try:
        r = session.get(url, headers=BOT_HEADERS, timeout=(3.0, 6.0))
        r.raise_for_status()
        out = []
        for e in (getattr(feedparser.parse(r.content), "entries", []) or []):
            link, title = (e.get("link") or "").strip(), clean_text(e.get("title") or "", 200)
            raw_sum = e.get("summary") or e.get("description") or ""
            dt = _entry_date(e)
            if dt and datetime.now(timezone.utc) - dt > timedelta(days=RSS_MAX_AGE_DAYS):
                continue
            if link and title:
                out.append({"source": name, "title": title, "url": link, "published": dt.astimezone(CN_TZ).strftime("%Y-%m-%d") if dt else "未知",
                            "summary": clean_text(raw_sum, 320) or title, "raw_passage": clean_text(raw_sum, 2500)})
            if len(out) >= limit:
                break
        return out
    except Exception as exc:
        log.warning("RSS [%s] 跳过: %s", name, exc)
        return []


def _extract_yuanbao_items(payload: Any) -> list[dict[str, Any]]:
    if not isinstance(payload, dict):
        return []
    boxes = [payload] + [payload[k] for k in ("Response", "response", "data", "Data", "result", "Result") if isinstance(payload.get(k), dict)]
    for box in boxes:
        for k in ("Pages", "pages", "Results", "results", "items", "Items", "list"):
            if isinstance(box.get(k), list):
                items = []
                for x in box[k]:
                    if isinstance(x, str):  # 官方 SearchPro 的 Pages 元素是 JSON 字符串
                        try:
                            x = json.loads(x)
                        except Exception:
                            continue
                    if isinstance(x, dict):
                        items.append(x)
                return items
    return []


def fetch_yuanbao(session: requests.Session, query: str, api_key: str) -> list[dict[str, str]]:
    try:
        r = session.post(YUANBAO_URL, json={"Query": query}, timeout=(3.0, 7.0),
                         headers={"Content-Type": "application/json; charset=utf-8", "Authorization": f"Bearer {api_key}"})
        r.raise_for_status()
        out = []
        for it in _extract_yuanbao_items(r.json()):
            url = str(it.get("Url") or it.get("url") or it.get("Link") or it.get("link") or "").strip()
            title = clean_text(str(it.get("Title") or it.get("title") or ""), 200)
            raw_p = str(it.get("Passage") or it.get("passage") or it.get("Summary") or it.get("summary") or it.get("Content") or it.get("content") or it.get("Snippet") or it.get("snippet") or "")
            if url and title:
                pub = str(it.get("Date") or it.get("date") or it.get("Time") or it.get("time") or it.get("PublishTime") or "")[:10] or "未知"
                out.append({"source": f"元宝({query[:8]}..)", "title": title, "url": url, "published": pub,
                            "summary": clean_text(raw_p, 320) or title, "raw_passage": clean_text(raw_p, 2500)})
        return out
    except Exception as exc:
        log.warning("元宝 [%s] 跳过: %s", query, exc)
        return []


def collect_candidates(seen_urls: set[str], recent_titles: list[str] | None = None, deadline: float = COLLECT_DEADLINE_SEC) -> list[dict[str, str]]:
    yb_key = os.environ.get("YUANBAO_API_KEY", "").strip()
    queries = [realtime_query()] if yb_key else []
    recent_bg = [_bigrams(t) for t in (recent_titles or [])]

    pool = ThreadPoolExecutor(max_workers=len(RSS_FEEDS) + max(len(queries), 1))
    with requests.Session() as session:
        futs = [pool.submit(fetch_rss, session, n, u) for n, u in RSS_FEEDS] + [pool.submit(fetch_yuanbao, session, q, yb_key) for q in queries]
        done, not_done = wait(futs, timeout=deadline)
        if not_done:
            log.warning("%d 个采集源超时 (%.1fs)，已快速截断放行。", len(not_done), deadline)
            for f in not_done:
                f.cancel()
        pool.shutdown(wait=False)

    deduped, local_seen = [], set(seen_urls)
    for f in futs:
        if f in done and not f.cancelled():
            for item in f.result():
                if item["url"] not in local_seen and not is_similar_title(item["title"], recent_bg):
                    local_seen.add(item["url"])
                    deduped.append(item)
    from collections import Counter
    log.info("候选来源分布: %s", dict(Counter(i["source"] for i in deduped)))
    return deduped


def call_gemini_json(client: genai.Client, prompt: str, temp: float = 0.3, max_tokens: int = 16384, models: tuple[str, ...] | None = None) -> dict[str, Any]:
    last_err: Exception | None = None
    for model in (models or (PRIMARY_MODEL, FALLBACK_MODEL, FALLBACK_MODEL)):
        if last_err is not None and "503" in str(last_err):
            time.sleep(30)
        try:
            log.info("调用 Gemini: %s", model)
            resp = client.models.generate_content(
                model=model, contents=prompt,
                config=types.GenerateContentConfig(response_mime_type="application/json", temperature=temp, max_output_tokens=max_tokens),
            )
            txt = re.sub(r"\s*```$", "", re.sub(r"^```(?:json)?\s*", "", (resp.text or "").strip()))
            data = json.loads(txt)
            if not isinstance(data, dict):
                raise ValueError(f"非 JSON 对象: {type(data)}")
            return data
        except Exception as exc:
            log.warning("模型 %s 失败: %s", model, exc)
            last_err = exc
    raise RuntimeError(f"主备模型均失败: {last_err}")


def fetch_full_text(session: requests.Session, cand: dict[str, str]) -> str:
    fb = cand.get("raw_passage") or cand.get("summary") or ""
    try:
        with session.get(cand["url"], headers=BOT_HEADERS, timeout=(3.0, 6.0), stream=True) as r:
            r.raise_for_status()
            chunks, total = [], 0
            for chunk in r.iter_content(chunk_size=16384):
                chunks.append(chunk)
                total += len(chunk)
                if total >= MAX_HTML_BYTES:
                    break
            raw_html = b"".join(chunks)  # 交给 trafilatura 自行识别编码，避免中文页按 ISO-8859-1 解成乱码
        ext = trafilatura.extract(raw_html, include_comments=False, include_tables=True, no_fallback=False)
        if ext and len(ext.strip()) > len(fb):
            return re.sub(r"\s+", " ", ext).strip()[:10000]
    except Exception as exc:
        log.warning("trafilatura 退回摘要 (%s): %s", cand["url"], exc)
    return fb[:10000]


def fetch_top_texts(picked: list[dict[str, str]], deadline: float = 15.0) -> None:
    pool = ThreadPoolExecutor(max_workers=max(len(picked), 1))
    with requests.Session() as session:
        fut_map = {pool.submit(fetch_full_text, session, c): c for c in picked}
        done, not_done = wait(fut_map.keys(), timeout=deadline)
        for f in not_done:
            f.cancel()
        pool.shutdown(wait=False)
    for f, c in fut_map.items():
        c["full_text"] = f.result() if f in done and not f.cancelled() else (c.get("raw_passage") or c.get("summary") or "")[:10000]


def _sanitize_once(raw_html: str) -> str:
    text = re.sub(r"<\s*p\s*>", "", re.sub(r"<\s*/\s*p\s*>", "\n\n", re.sub(r"<\s*br\s*/?\s*>", "\n", raw_html.replace("\r\n", "\n").replace("\r", "\n"), flags=re.I), flags=re.I), flags=re.I)
    out, stack, pos = [], [], 0
    for m in _TAG_RE.finditer(text):
        if m.start() > pos:
            out.append(html.escape(html.unescape(text[pos:m.start()]), quote=False))
        is_close, tag, attrs = bool(m.group(1)), m.group(2).lower(), m.group(3) or ""
        if not is_close:
            if tag == "a":
                hm = _HREF_RE.search(attrs)
                if hm and "a" not in stack:
                    out.append(f'<a href="{html.escape(hm.group(2).strip(), quote=True)}">')
                    stack.append("a")
            else:
                out.append(f"<{tag}>")
                stack.append(tag)
        elif tag in stack:
            while stack:
                top = stack.pop()
                out.append(f"</{top}>")
                if top == tag:
                    break
        pos = m.end()
    if pos < len(text):
        out.append(html.escape(html.unescape(text[pos:]), quote=False))
    while stack:
        out.append(f"</{stack.pop()}>")
    return re.sub(r"\n{3,}", "\n\n", "".join(out)).strip()


def sanitize_telegram_html(raw_html: str, max_len: int = TG_LIMIT) -> str:
    orig = _sanitize_once(raw_html)
    if len(orig) <= max_len:
        return orig
    if max_len <= 3:
        return "." * max_len
    lo, hi, best = 0, len(orig), "..."
    while lo <= hi:
        mid = (lo + hi) // 2
        prefix = re.sub(r"&[a-zA-Z0-9#]*$", "", re.sub(r"<[^>]*$", "", orig[:mid]))
        cand = _sanitize_once(prefix) + "..."
        if len(cand) <= max_len:
            best, lo = cand, mid + 1
        else:
            hi = mid - 1
    return best


def split_telegram(html_text: str, limit: int = 3900) -> list:
    """按段落把全文切成多条 Telegram 消息；单段过长时按句号再切。每条都独立净化。"""
    pieces = []
    for p in _sanitize_once(html_text).split("\n\n"):
        while len(p) > limit:
            cut = max(p.rfind(ch, 0, limit) for ch in "。！？；.!?")
            cut = cut + 1 if cut > limit // 2 else limit
            pieces.append(p[:cut]); p = p[cut:]
        if p.strip():
            pieces.append(p)
    chunks, cur = [], ""
    for p in pieces:
        if cur and len(cur) + len(p) + 2 > limit:
            chunks.append(cur); cur = p
        else:
            cur = f"{cur}\n\n{p}" if cur else p
    if cur:
        chunks.append(cur)
    return [_sanitize_once(c) for c in chunks]


def send_telegram(html_text: str) -> None:
    """TELEGRAM_CHAT_ID 可填多个（逗号分隔，如私聊 id 和频道 @name），全部失败才报错。"""
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    chats = list(dict.fromkeys(c.strip() for c in os.environ.get("TELEGRAM_CHAT_ID", "").split(",") if c.strip()))
    if not token or not chats:
        raise RuntimeError("缺少 TELEGRAM_BOT_TOKEN 或 TELEGRAM_CHAT_ID")
    errors = []
    for chat_id in chats:
        err = ""
        for attempt in range(4):
            try:
                r = requests.post(
                    f"https://api.telegram.org/bot{token}/sendMessage",
                    json={"chat_id": chat_id, "text": html_text, "parse_mode": "HTML", "link_preview_options": {"is_disabled": False}},
                    timeout=(10.0, 30.0),
                )
                if r.status_code == 200 and r.json().get("ok"):
                    err = ""
                    break
                err = f"{r.status_code} {r.text[:200]}"
                if r.status_code < 500 and r.status_code != 429:
                    break
            except requests.RequestException as exc:
                err = f"网络错误: {exc}"[:300]
            time.sleep(10 * (attempt + 1))
        if err:
            errors.append(f"{chat_id[-4:]}: {err}")
    if len(errors) == len(chats):
        raise RuntimeError(f"Telegram API 全部失败: {errors}")
    for e in errors:
        log.warning("Telegram 部分失败: %s", e)


STYLE_SAMPLE = (
    "梁杰财42岁，广东人，在纽约当厨师。那天晚上，他刚上完11个小时的班，坐D线地铁回家。\n\n"
    "三个未成年人在车厢里找上他。他跑下车，被追上，打倒在布鲁克林的站台上。视频里，那个12岁的男孩跳起来朝他头上踩。\n\n"
    "12月4日，他死在医院。\n\n"
    "那个男孩差几天满13岁。按纽约的法律，他最多在少年机构关18个月，法官可以再延长。家属想改这条法。家属律师的原话是：“夺走一个人的命，18个月不够。”\n\n"
    "就这么一个要求。"
)
BANNED_WORDS = ["然而", "与此同时", "值得注意的是", "值得关注", "引发热议", "说白了", "更讽刺的是", "讽刺的是", "总而言之", "综上所述",
                "手术刀", "遮羞布", "装饰画", "挡箭牌", "递台阶", "照妖镜", "回旋镖", "不禁让人", "耐人寻味", "细思极恐", "不言而喻",
                "前者", "后者", "一方面", "另一方面", "【", "】"]
SYMMETRY_RES = [re.compile(p) for p in (r"一边[^。！？\n]{1,20}一边", r"一个在[^。！？\n]{1,20}一个在", r"再[^。！？\n]{1,8}的[^。！？\n]{0,20}再[^。！？\n]{1,8}的",
                                         r"不是[^。！？\n]{1,15}，而是")]


def style_hits(text: str) -> list[str]:
    plain = re.sub(r"<[^>]+>", "", text)
    hits = [w for w in BANNED_WORDS if w in plain]
    for rx in SYMMETRY_RES:
        hits += [m.group(0) for m in rx.finditer(plain)]
    return hits


def fetch_exa(session: requests.Session, query: str, api_key: str, n: int = 5) -> list[dict[str, str]]:
    try:
        r = session.post("https://api.exa.ai/search", timeout=(3.0, 12.0), headers={"x-api-key": api_key, "Content-Type": "application/json"},
                         json={"query": query, "numResults": n, "contents": {"text": {"maxCharacters": 2000}}})
        r.raise_for_status()
        return [{"title": clean_text(str(x.get("title") or ""), 200), "url": str(x.get("url") or ""), "published": str(x.get("publishedDate") or "未知")[:10],
                 "content": clean_text(str(x.get("text") or ""), 2000)} for x in r.json().get("results", []) if x.get("url")]
    except Exception as exc:
        log.warning("Exa [%s] 跳过: %s", query, exc)
        return []


def chinese_coverage(url_queries: dict[str, str]) -> dict[str, list[dict[str, str]]]:
    """门槛①：拿每个候选的中文搜索词搜一次元宝，看中文网是否已讲透。元宝每月 2000 次，够用。"""
    yb_key = os.environ.get("YUANBAO_API_KEY", "").strip()
    out: dict[str, list[dict[str, str]]] = {}
    if not yb_key:
        return out
    with requests.Session() as session:
        for url, q in url_queries.items():
            if q:
                out[url] = [{"title": it["title"], "url": it["url"], "published": it.get("published", "未知"), "summary": it["summary"]}
                            for it in fetch_yuanbao(session, q, yb_key)[:6]]
    log.info("中文覆盖检查: %s", {u[-40:]: len(v) for u, v in out.items()})
    return out


def main() -> None:
    if not os.environ.get("GEMINI_API_KEY", "").strip():
        raise RuntimeError("缺少 GEMINI_API_KEY")
    history = load_history()
    today_cn = datetime.now(CN_TZ).strftime("%Y-%m-%d")
    force = os.environ.get("FORCE_RUN", "").strip().lower() == "true"
    if not force and any(x.get("date") == today_cn for x in history):
        return log.info("今天(%s)已发过，跳过。", today_cn)
    recent_titles = [x.get("title", "") for x in history[-RECENT_DEDUP:] if x.get("title")]
    candidates = collect_candidates({x["url"].strip() for x in history if x.get("url")}, recent_titles)
    if not candidates:
        return log.info("无新增候选，静默结束。")

    client = genai.Client()
    today_str = datetime.now(CN_TZ).strftime("%Y-%m-%d")
    import pipeline
    res = pipeline.run(client, history, candidates, today_str)
    if res is None:
        return log.info("本次轮空。")
    if os.environ.get("DRY_RUN", "").lower() == "true":
        log.info("试跑不发布。成稿如下：\nTITLE: %s\nSUMMARY: %s\nARTICLE:\n%s", res["title"], res["summary"], res["article_html"])
        return
    now = datetime.now(CN_TZ)
    today = now.strftime("%Y-%m-%d")
    slug = None
    try:  # 先发网站，Telegram 要带全文链接
        slug = site_builder.publish({"date": today, "time": now.isoformat(timespec="minutes"), "title": res["title"],
                                     "source_url": res["source_url"], "html": sanitize_telegram_html(res["article_html"], max_len=60000)})
    except Exception as exc:
        log.warning("网站生成失败: %s", exc)
    link = f'\n\n<a href="{site_builder.BASE}p/{slug}.html">网页版</a>' if slug else ""
    tg_err = None
    try:
        body = sanitize_telegram_html(res["article_html"], max_len=60000)
        for i, chunk in enumerate(split_telegram(f"<b>{html.escape(res['title'])}</b>\n\n{body}{link}")):
            if i:
                time.sleep(1.5)
            send_telegram(chunk)
    except Exception as exc:
        tg_err = exc
        log.error("Telegram 推送失败: %s", exc)
    HISTORY_FILE.write_text(json.dumps((history + [{"date": today, "title": res["title"], "url": res["source_url"], "target": res.get("target"), "thesis": res.get("thesis")}])[-MAX_HISTORY:], ensure_ascii=False, indent=2) + "\n", "utf-8")
    if tg_err:
        raise RuntimeError(f"网站已发布，但 Telegram 失败: {tg_err}")
    log.info("发布成功：%s", res["title"])

if __name__ == "__main__":
    main()
