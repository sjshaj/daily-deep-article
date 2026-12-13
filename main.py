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


def call_gemini_json(client: genai.Client, prompt: str, temp: float = 0.3, max_tokens: int = 16384) -> dict[str, Any]:
    last_err: Exception | None = None
    for model in (PRIMARY_MODEL, FALLBACK_MODEL, FALLBACK_MODEL):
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


def research(topic: dict[str, str], queries: list[Any]) -> list[dict[str, str]]:
    """立案取证：2-4 条精准搜索词，元宝（中文网页）和 Exa（海外一手材料，免费额度）各搜一遍。"""
    yb_key = os.environ.get("YUANBAO_API_KEY", "").strip()
    exa_key = os.environ.get("EXA_API_KEY", "").strip()
    out: list[dict[str, str]] = []
    qs = [str(q).strip() for q in queries if str(q).strip()][:6]
    if not ((yb_key or exa_key) and qs):
        return out
    seen = {topic["url"]}
    with requests.Session() as session:
        for q in qs:
            hits = [{"title": it["title"], "url": it["url"], "published": it.get("published", "未知"), "content": it.get("raw_passage") or it["summary"]}
                    for it in (fetch_yuanbao(session, q, yb_key)[:5] if yb_key else [])]
            hits += fetch_exa(session, q, exa_key) if exa_key else []
            for h in hits:
                if h["url"] and h["url"] not in seen:
                    seen.add(h["url"])
                    out.append({"query": q, **h})
    log.info("取证 %d 条材料（搜索词：%s）", len(out), qs)
    return out


def build_fact_sheet(client: genai.Client, topic: dict[str, str], material: list[dict[str, str]]) -> tuple[dict[str, Any] | None, list[str]]:
    """先做事实单，不写正文。每条事实带出处与性质；来源互相矛盾的标冲突；不足 5 条硬事实就轮空。"""
    sheet = call_gemini_json(client, (
        "你是事实核查编辑。只从下面材料里抽事实，不写文章，不加判断。\n"
        "每条事实一句话，带：url（必须原样复制材料里的 URL）、kind（一手=当事人原话/官方文件/判决/数据；二手=媒体转述；社媒=社交平台帖子或视频）、"
        "可选 quote（外文原话照抄）。时间、数字、人名、身份要写准。\n"
        "两个来源说法对不上的（日期、数字、谁说的），放进 conflicts，不要挑一个当真。\n"
        "最后写 contradictions：材料里有没有经得起查的矛盾、反常或双重标准？每条要指明靠哪几条事实（用编号）。没有就留空数组，不许硬凑。\n"
        "再写 gaps：还缺什么才能把这件事讲透（背景前因、对方回应、冲突说法的原始出处、最新进展），每条写成一句具体搜索词，主体在海外用英文，最多 6 条；不缺就留空。\n"
        f"主材料：{json.dumps({'title': topic['title'], 'url': topic['url'], 'published': topic.get('published', '未知'), 'content': topic['full_text']}, ensure_ascii=False)}\n"
        f"检索材料：{json.dumps(material, ensure_ascii=False)}\n"
        '严格输出 JSON：{"facts":[{"id":1,"fact":"...","url":"...","kind":"一手|二手|社媒","quote":""}],'
        '"conflicts":["..."],"contradictions":[{"point":"...","fact_ids":[1,2]}],"gaps":["搜索词"]}'
    ), temp=0.1, max_tokens=16384)
    urls = {topic["url"]} | {m.get("url", "") for m in material}
    facts = [f for f in (sheet.get("facts") or []) if isinstance(f, dict) and f.get("url") in urls and str(f.get("fact") or "").strip()]
    contradictions = [c for c in (sheet.get("contradictions") or []) if isinstance(c, dict) and c.get("point")]
    log.info("事实单 %d 条，矛盾点 %d 个，冲突 %d 处", len(facts), len(contradictions), len(sheet.get("conflicts") or []))
    gaps = [str(g).strip() for g in (sheet.get("gaps") or []) if str(g).strip()][:6]
    if len(facts) < 5 or not contradictions:
        return None, gaps
    return {"facts": facts, "conflicts": sheet.get("conflicts") or [], "contradictions": contradictions}, gaps


def write_article(client: genai.Client, topic: dict[str, str], facts: dict[str, Any]) -> dict[str, Any]:
    return call_gemini_json(client, (
        "你是跑过现场的老记者，在跟朋友复盘一件事。下面是查实过的事实单。先从 contradictions 里挑一个最站得住的点当切口，写进 angle；再写一篇中文短文。\n"
        "只能用事实单里的东西：数字、时间、人名、引语都不许超出事实单。conflicts 里有冲突的说法，要么不确指，要么写明“说法不一”。"
        "kind 为社媒的，行文里要说明是社交平台上流传的内容。你自己的推断要写明是推断。\n"
        "观点靠事实的排列带出来，少下评语。站普通人常识，不用学术词和黑话。篇幅看材料，不注水。\n"
        "文风纪律（最高优先级）：1) 不写对偶、排比、对比句（一边……一边、一个在……一个在、前者/后者、一方面/另一方面、不是……而是、再……的……再……的）；"
        "2) 不用比喻，尤其评论腔比喻（手术刀、遮羞布、挡箭牌、照妖镜、回旋镖之类），直接用大白话说；"
        "3) 不用过渡套话（然而、与此同时、值得注意的是、说白了、更讽刺的是、总而言之、综上所述），段落靠事实和时间往前走；"
        "4) 结尾不升华、不喊口号、不讲道理，停在一个具体事实、一个反问或当事人的处境上；"
        "5) 段落长短不齐，可以一两句话一段，多用口语短句；6) 标题也照这些规矩，说清是什么事，不要金句。\n"
        f"语气范文（只学语气和节奏，不得引用其中任何事实）：\n{STYLE_SAMPLE}\n"
        "格式：Telegram HTML（仅 <b> <i> <a href> <blockquote>），不要【】、列表、小标题；信源用 <a href=\"事实单里的URL\">自然锚文本</a> 嵌在句子里。\n"
        f"主材料 URL：{topic['url']}\n事实单：{json.dumps(facts, ensure_ascii=False)}\n"
        '严格输出 JSON：{"skip":true,"reason":"..."} 或 {"skip":false,"angle":"...","title":"标题","source_url":"主材料 URL","article_html":"<b>标题</b>\\n\\n正文..."}'
    ), temp=0.6, max_tokens=32768)


TRANSITION_WORDS = ["值得注意的是，", "值得注意的是", "与此同时，", "与此同时", "然而，", "然而", "说白了，", "说白了", "更讽刺的是，", "更讽刺的是",
                    "讽刺的是，", "总而言之，", "总而言之", "综上所述，", "综上所述"]


def check_and_clean(client: genai.Client, facts: dict[str, Any], res: dict[str, Any], allowed_urls: set[str]) -> tuple[str, str] | None:
    """一次调用：逐句对事实单核查，顺带清掉禁词、套话、对称句和比喻。不多轮打回。之后代码兜底删过渡词、剥事实单外链接。"""
    title, body = str(res.get("title") or "").strip(), str(res.get("article_html") or "").strip()
    hits = style_hits(title + "\n" + body)
    out = call_gemini_json(client, (
        "你是终审编辑，一遍改完，只删改，不新增事实，不加评语，保留原文的口吻和锋利。\n"
        "1) 事实核查：正文里每一句事实陈述（数字、时间、人名、身份、引语、因果）对照事实单。找不到依据的删掉；作者推断改成明确的推断口吻；"
        "冲突说法被写成确定的，改成不确指或写明说法不一；社交平台内容要说明来源性质。链接只能指向事实单里的 URL。\n"
        "2) 文风清理：删掉过渡套话（然而、与此同时、值得注意的是、说白了、更讽刺的是、总而言之、综上所述等）；对偶、排比、“不是……而是”、“一边……一边”、前者/后者这类对比句拆成平实叙述；"
        "评论腔比喻（手术刀、遮羞布、挡箭牌、照妖镜、回旋镖等）换成大白话；结尾如果在升华或喊口号，删到停在具体事实或当事人处境上。标题同样处理。\n"
        f"代码扫到的命中：{json.dumps(hits, ensure_ascii=False)}\n"
        f"事实单：{json.dumps(facts, ensure_ascii=False)}\n标题：{title}\n正文：{body}\n"
        '严格输出 JSON：{"unsupported":["被删或改的事实句"],"title":"...","article_html":"改后的完整正文"}'
    ), temp=0.1, max_tokens=32768)
    title = str(out.get("title") or title).strip()
    fixed = str(out.get("article_html") or "").strip()
    bad = out.get("unsupported") or []
    log.info("核查删改 %d 处", len(bad))
    if not fixed or len(bad) > 6:
        return None
    for w in TRANSITION_WORDS:
        fixed = fixed.replace(w, "")
    for m in list(_HREF_RE.finditer(fixed)):
        if m.group(2).strip() not in allowed_urls:
            log.warning("剥离事实单外链接: %s", m.group(2))
            fixed = fixed.replace(m.group(0), "")
    left = style_hits(title + "\n" + fixed)
    if left:
        log.warning("终审后仍有文风命中（不打回，照发）: %s", left)
    return title, fixed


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
    compact = [{"id": i, "source": c["source"], "published": c.get("published", "未知"), "title": c["title"], "url": c["url"], "summary": c["summary"]} for i, c in enumerate(candidates)]
    screen = call_gemini_json(client, (
        f"今天是 {today_str}。你是追求信息差与反差的新闻主编，只要“当下正在发生的新事件”。\n"
        "硬性要求：核心事件必须发生在最近 7-14 天内；或是最近 30 天内刚发布的一手调查、新论文、新财报、新判决。"
        "坚决剔除：纯历史回顾/随笔、娱乐八卦、体育快讯、常规通稿、鸡汤与冷知识。发布日期未知时根据标题和摘要判断是否新鲜，拿不准就不选。\n"
        f"避开近期已写过的题目：{json.dumps(recent_titles, ensure_ascii=False)}\n"
        "领域要轮换：如果最近三篇集中在同一类题材（例如族裔与犯罪），这次优先选别的领域（司法、监管、科技、医疗、环境、学术、国际调查等），除非别的领域确实没有好题。\n"
        "门槛卡严，宁缺毋滥：只选同时满足三条的候选——①中文圈可能少见（不是国内已大量转载的国际大新闻）；②有真实反差（同一主体说一套做一套、官方说法与证据相反、制度承诺与结果相反）；③证据链扎实（有文件、判决、数据、当事人原话，不是单一匿名信源）。"
        "从中选出 1-3 个候选，并为每个写一条中文搜索词（人名机构的中文译名 + 事件关键词），用来查中文网是否已有报道。全部不合格就 skip。\n"
        f"候选：{json.dumps(compact, ensure_ascii=False)}\n"
        '严格输出 JSON：{"skip":true,"reason":"..."} 或 {"skip":false,"selected":[{"url":"原样复制的url","cn_query":"中文搜索词"}]}（最多3个）。'
    ), temp=0.2, max_tokens=16384)
    if screen.get("skip") is True:
        return log.info("初筛轮空: %s", screen.get("reason"))

    url_map = {c["url"]: c for c in candidates}
    sel = [x for x in (screen.get("selected") or []) if isinstance(x, dict) and str(x.get("url") or "").strip() in url_map][:3]
    picked = list({str(x["url"]).strip(): url_map[str(x["url"]).strip()] for x in sel}.values())
    if not picked:
        return log.info("初筛未匹配有效 URL，轮空。")

    fetch_top_texts(picked)
    cn_cover = chinese_coverage({str(x["url"]).strip(): str(x.get("cn_query") or "").strip() for x in sel})
    choice = call_gemini_json(client, (
        f"今天是 {today_str}。下面是 {len(picked)} 个候选新闻的完整正文。先确定今日唯一选题："
        "必须同时满足三条：①中文圈少见——看下面每个候选的“中文网已有报道”，如果已有多篇中文报道把来龙去脉讲清楚（不只是一两条快讯转述），就不选；②有真实反差；③证据链扎实。任一条不过就不选，全部不过就 skip，宁缺毋滥。\n"
        "选定后写 4-6 条精准搜索词：至少 2 条查背景（这件事的前因、此前的关键节点，让不了解的中文读者看得懂分量），其余查关键缺口：当事人或机构的原话与文件、准确时间线、同一主体过去相反的说法或做法、最新进展。"
        "搜索词要具体到人名机构和事件关键词，主体在海外时用英文。\n"
        f"候选：{json.dumps([{'url': c['url'], 'source': c['source'], 'published': c.get('published', '未知'), 'title': c['title'], 'content': c['full_text'][:5000]} for c in picked], ensure_ascii=False)}\n"
        f"中文网已有报道（元宝搜索，按候选 url 分组）：{json.dumps(cn_cover, ensure_ascii=False)}\n"
        '严格输出 JSON：{"skip":true,"reason":"..."} 或 {"skip":false,"url":"原样复制的url","reason":"分别说明三条门槛为何都过","queries":["q1","q2"]}'
    ), temp=0.2, max_tokens=8192)
    if choice.get("skip") is True:
        return log.info("定题轮空: %s", choice.get("reason"))
    topic = next((c for c in picked if c["url"] == str(choice.get("url") or "").strip()), None)
    if topic is None:
        return log.info("定题未匹配有效 URL，轮空。")
    log.info("今日选题: %s | %s", topic["title"], choice.get("reason"))

    material = research(topic, choice.get("queries") or [])
    facts, gaps = build_fact_sheet(client, topic, material)
    if gaps:  # 第二轮补搜：搜索不限次数，只为补缺口
        seen = {m["url"] for m in material}
        extra = [m for m in research(topic, gaps) if m["url"] not in seen]
        if extra:
            material += extra
            facts, _ = build_fact_sheet(client, topic, material)
    if facts is None:
        return log.info("事实单不足，轮空。")
    res = write_article(client, topic, facts)
    if res.get("skip") is True:
        return log.info("精写轮空: %s", res.get("reason"))
    log.info("切口: %s", res.get("angle"))
    allowed = {topic["url"]} | {f.get("url", "") for f in facts["facts"]}
    checked = check_and_clean(client, facts, res, allowed)
    if checked is None:
        return log.info("核查不过，轮空。")
    res["title"], res["article_html"] = checked

    title, src_url, raw_html = str(res.get("title") or "").strip(), str(res.get("source_url") or "").strip(), str(res.get("article_html") or "").strip()
    if not (title and src_url and raw_html):
        raise RuntimeError(f"成稿字段缺失: {res}")

    tg_html = sanitize_telegram_html(raw_html)
    now = datetime.now(CN_TZ)
    today = now.strftime("%Y-%m-%d")
    tg_err = None
    try:
        send_telegram(tg_html)
    except Exception as exc:  # Telegram 失败也先保住网站和 history
        tg_err = exc
        log.error("Telegram 推送失败: %s", exc)
    try:  # 网站失败不影响已推送的 Telegram
        site_builder.publish({"date": today, "time": now.isoformat(timespec="minutes"), "title": title,
                              "source_url": src_url, "html": sanitize_telegram_html(raw_html, max_len=20000)})
    except Exception as exc:
        log.warning("网站生成失败: %s", exc)
    HISTORY_FILE.write_text(json.dumps((history + [{"date": today, "title": title, "url": src_url}])[-MAX_HISTORY:], ensure_ascii=False, indent=2) + "\n", "utf-8")
    if tg_err:
        raise RuntimeError(f"网站已发布，但 Telegram 失败: {tg_err}")
    log.info("推送成功并已更新 history.json。")


if __name__ == "__main__":
    main()
