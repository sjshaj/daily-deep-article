import html, json, logging, os, random, re
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import feedparser, requests, trafilatura
import site_builder
from google import genai
from google.genai import types

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
log = logging.getLogger(__name__)

PRIMARY_MODEL, FALLBACK_MODEL = "gemini-4-hydrogen", "gemini-3.8-flash"
HISTORY_FILE, MAX_HISTORY, RECENT_DEDUP, TG_LIMIT = Path("history.json"), 100, 30, 4096
HEADERS = {"User-Agent": "Mozilla/5.0 (X11; Linux x86_64) Chrome/131.0.0.0 Safari/537.36"}
YUANBAO_URL = "https://api.wsa.cloud.tencent.com/SearchPro"
COLLECT_DEADLINE_SEC, FETCH_DEADLINE_SEC, MAX_HTML_BYTES = 8.0, 8.0, 512 * 1024

RSS_FEEDS = [
    ("ProPublica", "https://www.propublica.org/feeds/propublica/main"),
    ("Works in Progress", "https://www.worksinprogress.news/feed"),
    ("Asimov Press", "https://www.asimov.press/feed"),
    ("Nature", "https://www.nature.com/nature.rss"),
    ("Rest of World", "https://restofworld.org/feed/"),
    ("Quanta Magazine", "https://www.quantamagazine.org/feed/"),
]

EXPLORATION_QUERIES = [
    "AI 商业化 真实营收 算力成本 财报 调查", "平台算法 定价机制 抽成 博弈 监管文件",
    "冷门行业 隐形冠军 供应链 反直觉 利润率", "临床试验 论文 颠覆 机制 生物医药 突破",
    "反垄断 判决书 判例 法律漏洞 商业诉讼", "宏观经济 统计口径 财政数据 地方债务 结构变化",
    "能源电网 储能 算力中心 用电 物理瓶颈", "半导体 封装 材料 卡脖子 良率 工艺细节",
    "社交媒体 流量分发 推荐系统 舆论操控 研究", "航运 保险 精算 地下经济 灰色产业链 调查",
    "农业育种 粮食贸易 化肥 期货 全球供应链", "城市规划 交通信号 公共政策 意外后果 实证研究",
]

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


def fetch_rss(session: requests.Session, name: str, url: str, limit: int = 5) -> list[dict[str, str]]:
    try:
        r = session.get(url, headers=HEADERS, timeout=(3.0, 6.0))
        r.raise_for_status()
        out = []
        for e in (getattr(feedparser.parse(r.content), "entries", []) or []):
            link, title = (e.get("link") or "").strip(), clean_text(e.get("title") or "", 200)
            raw_sum = e.get("summary") or e.get("description") or ""
            if link and title:
                out.append({"source": name, "title": title, "url": link,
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
                out.append({"source": f"元宝({query[:8]}..)", "title": title, "url": url,
                            "summary": clean_text(raw_p, 320) or title, "raw_passage": clean_text(raw_p, 2500)})
        return out
    except Exception as exc:
        log.warning("元宝 [%s] 跳过: %s", query, exc)
        return []


def collect_candidates(seen_urls: set[str], recent_titles: list[str] | None = None, deadline: float = COLLECT_DEADLINE_SEC) -> list[dict[str, str]]:
    yb_key = os.environ.get("YUANBAO_API_KEY", "").strip()
    queries = random.sample(EXPLORATION_QUERIES, k=random.choice([2, 3])) if yb_key else []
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
    return deduped


def call_gemini_json(client: genai.Client, prompt: str, temp: float = 0.3, max_tokens: int = 4096) -> dict[str, Any]:
    last_err: Exception | None = None
    for model in (PRIMARY_MODEL, FALLBACK_MODEL):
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
    if len(fb) >= 800:  # RSS 全文或元宝长段落已足够，免去冗余 HTTP 抓取
        return fb[:6000]
    try:
        with session.get(cand["url"], headers=HEADERS, timeout=(3.0, 6.0), stream=True) as r:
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
            return re.sub(r"\s+", " ", ext).strip()[:6000]
    except Exception as exc:
        log.warning("trafilatura 退回摘要 (%s): %s", cand["url"], exc)
    return fb[:6000]


def fetch_top_texts(picked: list[dict[str, str]], deadline: float = FETCH_DEADLINE_SEC) -> None:
    pool = ThreadPoolExecutor(max_workers=max(len(picked), 1))
    with requests.Session() as session:
        fut_map = {pool.submit(fetch_full_text, session, c): c for c in picked}
        done, not_done = wait(fut_map.keys(), timeout=deadline)
        for f in not_done:
            f.cancel()
        pool.shutdown(wait=False)
    for f, c in fut_map.items():
        c["full_text"] = f.result() if f in done and not f.cancelled() else (c.get("raw_passage") or c.get("summary") or "")[:6000]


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


def fetch_exa(session: requests.Session, query: str, api_key: str, n: int = 4) -> list[dict[str, str]]:
    try:
        r = session.post("https://api.exa.ai/search", timeout=(3.0, 12.0), headers={"x-api-key": api_key, "Content-Type": "application/json"},
                         json={"query": query, "numResults": n, "contents": {"text": {"maxCharacters": 2000}}})
        r.raise_for_status()
        return [{"title": clean_text(str(x.get("title") or ""), 200), "url": str(x.get("url") or ""), "content": clean_text(str(x.get("text") or ""), 2000)}
                for x in r.json().get("results", []) if x.get("url")]
    except Exception as exc:
        log.warning("Exa [%s] 跳过: %s", query, exc)
        return []


def fetch_zhipu(session: requests.Session, query: str, api_key: str, n: int = 4) -> list[dict[str, str]]:
    try:
        r = session.post("https://open.bigmodel.cn/api/paas/v4/web_search", timeout=(3.0, 15.0),
                         headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
                         json={"search_query": query, "search_engine": "search_pro", "count": n})
        r.raise_for_status()
        return [{"title": clean_text(str(x.get("title") or ""), 200), "url": str(x.get("link") or ""),
                 "content": clean_text(f"{x.get('publish_date') or ''} {x.get('content') or ''}", 2000)}
                for x in r.json().get("search_result", []) if x.get("link")]
    except Exception as exc:
        log.warning("智谱搜索 [%s] 跳过: %s", query, exc)
        return []


def mirror_lookup(client: genai.Client, picked: list[dict[str, str]]) -> list[dict[str, str]]:
    """镜像对照联网检索：让模型给出 0-2 条检索词（材料中主体过往在类似事件/另一群体面前的表态做法），用元宝、智谱、Exa 联网检索取回真实材料。失败静默返回空。"""
    yb_key = os.environ.get("YUANBAO_API_KEY", "").strip()
    exa_key = os.environ.get("EXA_API_KEY", "").strip()
    zp_key = os.environ.get("ZHIPU_API_KEY", "").strip()
    if not (yb_key or exa_key or zp_key):
        return []
    try:
        plan = call_gemini_json(client, (
            "下面是今天备选的 1-3 份材料。若材料涉及平台、机构、监管或公众人物的反应，给出最多 2 条检索词（涉及海外主体时用英文），"
            "用于查找这些主体过往在类似事件或另一群体面前的表态与做法，以便做镜像对照；不涉及则返回空数组。\n"
            f"材料：{json.dumps([{'title': c['title'], 'content': c['full_text'][:1500]} for c in picked], ensure_ascii=False)}\n"
            '严格输出 JSON：{"queries":["..."]}'
        ), temp=0.2, max_tokens=512)
        queries = [str(q).strip() for q in (plan.get("queries") or []) if str(q).strip()][:2]
        out: list[dict[str, str]] = []
        with requests.Session() as session:
            seen: set[str] = set()
            for q in queries:
                hits = [{"title": it["title"], "url": it["url"], "content": it.get("raw_passage") or it["summary"]}
                        for it in (fetch_yuanbao(session, q, yb_key)[:4] if yb_key else [])]
                hits += fetch_zhipu(session, q, zp_key) if zp_key else []
                hits += fetch_exa(session, q, exa_key) if exa_key else []
                for h in hits:
                    if h["url"] not in seen:
                        seen.add(h["url"])
                        out.append({"query": q, **h})
        log.info("镜像对照检索 %d 条结果（检索词：%s）", len(out), queries)
        return out
    except Exception as exc:
        log.warning("镜像对照检索跳过: %s", exc)
        return []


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
        r = requests.post(
            f"https://api.telegram.org/bot{token}/sendMessage",
            json={"chat_id": chat_id, "text": html_text, "parse_mode": "HTML", "link_preview_options": {"is_disabled": False}},
            timeout=(3.0, 10.0),
        )
        if r.status_code != 200 or not r.json().get("ok"):
            errors.append(f"{chat_id[-4:]}: {r.status_code} {r.text[:200]}")
    if len(errors) == len(chats):
        raise RuntimeError(f"Telegram API 全部失败: {errors}")
    for e in errors:
        log.warning("Telegram 部分失败: %s", e)


def main() -> None:
    if not os.environ.get("GEMINI_API_KEY", "").strip():
        raise RuntimeError("缺少 GEMINI_API_KEY")
    history = load_history()
    today_cn = datetime.now(timezone(timedelta(hours=8))).strftime("%Y-%m-%d")
    if any(x.get("date") == today_cn for x in history):
        return log.info("今天(%s)已发过，跳过。", today_cn)
    recent_titles = [x.get("title", "") for x in history[-RECENT_DEDUP:] if x.get("title")]
    candidates = collect_candidates({x["url"].strip() for x in history if x.get("url")}, recent_titles)
    if not candidates:
        return log.info("无新增候选，静默结束。")

    client = genai.Client()
    compact = [{"id": i, "source": c["source"], "title": c["title"], "url": c["url"], "summary": c["summary"]} for i, c in enumerate(candidates)]
    screen = call_gemini_json(client, (
        f"你是追求极致信息差与认知差的主编。领域不设限（AI商业化、平台算法、政治媒体、科学、法律、冷门行业、经济数据皆可）。"
        f"剔除热搜通稿、鸡汤与冷知识，避开近期历史：{json.dumps(recent_titles, ensure_ascii=False)}。\n"
        f"候选：{json.dumps(compact, ensure_ascii=False)}\n"
        f'严格输出 JSON：{{"skip":true,"reason":"..."}} 或 {{"skip":false,"selected_urls":["url1","url2","url3"]}}（最多3个，必须原样复制url）。'
    ), temp=0.2, max_tokens=2048)
    if screen.get("skip") is True:
        return log.info("初筛轮空: %s", screen.get("reason"))

    url_map = {c["url"]: c for c in candidates}
    picked = list({str(u).strip(): url_map[str(u).strip()] for u in (screen.get("selected_urls") or []) if str(u).strip() in url_map}.values())[:3]
    if not picked:
        return log.info("初筛未匹配有效 URL，轮空。")

    fetch_top_texts(picked)
    mirror = mirror_lookup(client, picked)
    res = call_gemini_json(client, (
        "你是一位有鲜明脾气和个人风格的锐评专栏作者。从以下 1-3 份材料中选最佳 1 个选题，写 500-800 字中文锐评专栏。\n"
        "红线：只引用材料（及对照检索结果）中真实的数字、时间与主体，绝不编造；推演或讽刺性联想须在行文中自然点明是推演，不得破坏事实准确性。\n"
        "文风：1) 拒绝温吞端水的 AI 腔，严禁“一方面…另一方面…”“值得关注”“引发热议”等和稀泥套话，敢于直接下判断，点破现象背后的利益算计、双标或机制的荒诞感。"
        "2) 善用镜像对照：材料涉及平台、机构、监管或公众人物的反应时，主动对比他们过往在类似事件或另一群体面前的表态与做法，把反差直接剖开写；对照所用的过往事实只能来自材料或下面的“对照检索”结果，并把出处以 <a href> 嵌在句中；检索结果不可靠或无关就不写对照。"
        "3) 涉及社会、族裔或公共争议事件时，重点剖析政客、媒体叙事、司法制度或平台规则中的双重标准与利益算计，对准权力与机制发力，不回避尖锐判断。"
        "4) 节奏紧凑：开篇直接抛冲突或反常事实，中段多用短句、递进和有力反问推进，结尾给出冷峻利落的定性。保持自然流畅的散文体，严禁【】标签、填空模板、条目清单或要点列表。\n"
        "格式：用 Telegram HTML（仅 <b> <i> <a href> <blockquote>），将核心信源以 <a href=\"URL\">锚文本</a> 嵌在句中。\n"
        f"材料：{json.dumps([{'source': c['source'], 'title': c['title'], 'url': c['url'], 'content': c['full_text']} for c in picked], ensure_ascii=False)}\n"
        f"对照检索（联网检索结果，仅供镜像对照使用）：{json.dumps(mirror, ensure_ascii=False)}\n"
        '严格输出 JSON：{"skip":true,"reason":"..."} 或 {"skip":false,"title":"标题","source_url":"核心URL","article_html":"<b>标题</b>\\n\\n正文..."}'
    ), temp=0.7, max_tokens=8192)
    if res.get("skip") is True:
        return log.info("精写轮空: %s", res.get("reason"))

    title, src_url, raw_html = str(res.get("title") or "").strip(), str(res.get("source_url") or "").strip(), str(res.get("article_html") or "").strip()
    if not (title and src_url and raw_html):
        raise RuntimeError(f"成稿字段缺失: {res}")

    tg_html = sanitize_telegram_html(raw_html)
    now = datetime.now(timezone(timedelta(hours=8)))
    today = now.strftime("%Y-%m-%d")
    send_telegram(tg_html)
    try:  # 网站失败不影响已推送的 Telegram
        site_builder.publish({"date": today, "time": now.isoformat(timespec="minutes"), "title": title,
                              "source_url": src_url, "html": sanitize_telegram_html(raw_html, max_len=20000)})
    except Exception as exc:
        log.warning("网站生成失败: %s", exc)
    HISTORY_FILE.write_text(json.dumps((history + [{"date": today, "title": title, "url": src_url}])[-MAX_HISTORY:], ensure_ascii=False, indent=2) + "\n", "utf-8")
    log.info("推送成功并已更新 history.json。")


if __name__ == "__main__":
    main()
