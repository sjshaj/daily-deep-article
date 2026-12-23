"""召回层：信源注册表 + 近 N 天增量全量拉取 + 入库前规则过滤 + 台账。"""
import hashlib, html, json, logging, os, re, time
from concurrent.futures import ThreadPoolExecutor, wait
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit, urlunsplit, parse_qsl, urlencode

import feedparser, requests

log = logging.getLogger(__name__)
HEADERS = {"User-Agent": "Mozilla/5.0 (X11; Linux x86_64) Chrome/131.0.0.0 Safari/537.36"}
REGISTRY_FILE = Path("sources.json")
LEDGER_FILE = Path("data/ingest_ledger.jsonl")
LEDGER_KEEP_DAYS = 45
TOPIC_RE = re.compile(r"(?:(?<![a-z])(?:ai|a\.i\.|openai|anthropic|claude|gemini|gpt|llm|llms|deepmind|deepseek|qwen|mistral|llama|nvidia|robot\w*|humanoid|agent\w*|model)(?![a-z])|大模型|机器人|具身)", re.I)
_DATE_TXT_RE = re.compile(r"(January|February|March|April|May|June|July|August|September|October|November|December) (\d{1,2}), (\d{4})")
_MONTHS = {m: i for i, m in enumerate(["January", "February", "March", "April", "May", "June", "July", "August", "September", "October", "November", "December"], 1)}


def load_registry(path: Path = REGISTRY_FILE) -> dict:
    return json.loads(path.read_text("utf-8"))


def clean(raw: str, n: int = 400) -> str:
    t = re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", raw or ""))).strip()
    return t[:n]


def canonical(url: str) -> str:
    try:
        p = urlsplit((url or "").strip())
        q = [(k, v) for k, v in parse_qsl(p.query) if not k.lower().startswith(("utm_", "ref", "cndid", "st", "reflink", "fbclid", "gclid"))]
        host = p.netloc.lower().removeprefix("www.")
        path = re.sub(r"/+$", "", p.path) or "/"
        return urlunsplit(("https", host, path, urlencode(q), ""))
    except Exception:
        return (url or "").strip()


def host_of(url: str) -> str:
    return urlsplit(url or "").netloc.lower().removeprefix("www.")


def is_official(url: str, reg: dict) -> bool:
    h = host_of(url)
    return any(h == d or h.endswith("." + d) for d in reg.get("official_domains", []))


def item_key(src: dict, url: str, title: str, published: str) -> str:
    c = canonical(url)
    if src.get("key_mode") == "entry":  # 滚动更新页：同一 URL 会追加新条目
        return c + "#" + hashlib.sha1(f"{published[:10]}|{title}".encode()).hexdigest()[:10]
    return c


def _dt(tm) -> datetime | None:
    try:
        return datetime(*tm[:6], tzinfo=timezone.utc) if tm else None
    except Exception:
        return None


def _iso(s: str) -> datetime | None:
    try:
        return datetime.fromisoformat(str(s).replace("Z", "+00:00"))
    except Exception:
        return None


def _mk(src, title, url, published: datetime | None, summary, raw="", **kw) -> dict:
    pub = published.isoformat() if published else ""
    d = {"key": item_key(src, url, title, pub), "url": url, "canonical": canonical(url), "source": src["id"], "org": src.get("org", ""),
         "tier": src.get("tier", ""), "title": clean(title, 220), "published": pub, "summary": clean(summary, 400) or clean(title, 220),
         "raw_passage": clean(raw, 2500)}
    d.update(kw)
    return d


# ---------------- fetchers：每个都返回该源的全部条目（不截断），时间窗口在外层统一处理 ----------------

def f_rss(s: requests.Session, src: dict, now: datetime) -> list[dict]:
    r = s.get(src["url"], headers=HEADERS, timeout=(5, 20))
    r.raise_for_status()
    out = []
    for e in feedparser.parse(r.content).entries or []:
        link, title = (e.get("link") or "").strip(), e.get("title") or ""
        if not link or not title:
            continue
        cats = [t.get("term") for t in (e.get("tags") or []) if t.get("term")]
        raw = e.get("summary") or e.get("description") or ""
        if e.get("content"):
            raw = max([raw] + [c.get("value", "") for c in e["content"]], key=len)
        out.append(_mk(src, title, link, _dt(e.get("published_parsed") or e.get("updated_parsed")), raw, raw, categories=cats))
    return out


def f_techmeme(s, src, now):
    r = s.get(src["url"], headers=HEADERS, timeout=(5, 20))
    r.raise_for_status()
    out = []
    for e in feedparser.parse(r.content).entries or []:
        hrefs = re.findall(r'href="(https?://[^"]+)"', e.get("summary") or "")
        link = next((h for h in hrefs if "techmeme.com" not in h), e.get("link") or "")
        out.append(_mk(src, e.get("title") or "", html.unescape(link), _dt(e.get("published_parsed")), e.get("summary") or "", "", via=e.get("link", "")))
    return out


def f_html_list(s, src, now):
    r = s.get(src["url"], headers=HEADERS, timeout=(5, 20))
    r.raise_for_status()
    out, seen = [], set()
    for m in re.finditer(r'<a[^>]+href="(%s)"[^>]*>(.*?)</a>' % src["link_pattern"], r.text, flags=re.S | re.I):
        href, inner = m.group(1), clean(m.group(2), 600)
        url = href if href.startswith("http") else src.get("base", "") + href
        if canonical(url) in seen or not inner:
            continue
        dm = _DATE_TXT_RE.search(inner)
        pub = datetime(int(dm.group(3)), _MONTHS[dm.group(1)], int(dm.group(2)), tzinfo=timezone.utc) if dm else None
        title = re.sub(r"^New\s+", "", inner[:dm.start()].strip() if dm else inner)
        desc = inner[dm.end():].strip() if dm else ""
        seen.add(canonical(url))
        out.append(_mk(src, title or url, url, pub, desc or title, desc))
    return out


def f_hf_papers(s, src, now):
    out = []
    for back in range(0, src.get("days_back", 8)):
        day = (now - timedelta(days=back)).strftime("%Y-%m-%d")
        try:
            r = s.get(src["url"], params={"date": day}, headers=HEADERS, timeout=(5, 20))
            r.raise_for_status()
            rows = r.json()
        except Exception as exc:
            log.warning("HF papers %s 失败: %s", day, exc)
            continue
        rows = [x for x in rows if (x.get("paper") or {}).get("upvotes", 0) >= src.get("min_upvotes", 0)]
        rows.sort(key=lambda x: -(x.get("paper") or {}).get("upvotes", 0))
        for x in rows[: src.get("per_day", 10)]:
            p = x.get("paper") or {}
            pid = p.get("id") or ""
            if not pid:
                continue
            pub = _iso(x.get("publishedAt") or p.get("publishedAt")) or datetime.fromisoformat(day + "T00:00:00+00:00")
            out.append(_mk(src, p.get("title") or x.get("title") or pid, f"https://arxiv.org/abs/{pid}", pub,
                           p.get("summary") or "", p.get("summary") or "", upvotes=p.get("upvotes", 0)))
    return out


def f_github_org(s, src, now):
    hdr = {"Accept": "application/vnd.github+json", "User-Agent": "daily-deep-article"}
    if os.environ.get("GITHUB_TOKEN"):
        hdr["Authorization"] = f"Bearer {os.environ['GITHUB_TOKEN']}"
    out = []
    for org in src["orgs"]:
        try:
            r = s.get(f"https://api.github.com/orgs/{org}/repos", params={"sort": "created", "direction": "desc", "per_page": 10}, headers=hdr, timeout=(5, 15))
            r.raise_for_status()
            for repo in r.json():
                if repo.get("fork") or repo.get("archived"):
                    continue
                desc = clean(repo.get("description") or "", 320)
                out.append(_mk(src, f"{org} 新仓库 {repo['name']}" + (f"：{desc[:80]}" if desc else ""), repo["html_url"], _iso(repo.get("created_at")),
                               f"{desc or '（无描述）'}；star {repo.get('stargazers_count', 0)}", "", org=org,
                               readme_url=f"https://raw.githubusercontent.com/{repo['full_name']}/{repo.get('default_branch') or 'main'}/README.md"))
        except Exception as exc:
            log.warning("GitHub 组织 %s 失败: %s", org, exc)
    return out


def f_hf_org(s, src, now):
    out = []
    for org in src["orgs"]:
        try:
            r = s.get("https://huggingface.co/api/models", params={"author": org, "sort": "createdAt", "direction": -1, "limit": 10, "full": "true"}, headers=HEADERS, timeout=(5, 15))
            r.raise_for_status()
            for m in r.json():
                mid = m.get("id") or ""
                if not mid:
                    continue
                tags = [t for t in (m.get("tags") or []) if not t.startswith(("region:", "endpoints", "deploy:"))][:8]
                out.append(_mk(src, f"{org} 新模型 {mid.split('/', 1)[-1]}", f"https://huggingface.co/{mid}", _iso(m.get("createdAt")),
                               f"任务 {m.get('pipeline_tag') or '未标注'}；标签 {', '.join(tags) or '无'}", "", org=org,
                               readme_url=f"https://huggingface.co/{mid}/raw/main/README.md"))
        except Exception as exc:
            log.warning("HF 组织 %s 失败: %s", org, exc)
    return out


def f_hn(s, src, now):
    out, seen = [], set()
    lo = int((now - timedelta(days=src.get("days_back", 8))).timestamp())
    hi = int(now.timestamp())
    for q in src["queries"]:
        try:
            r = s.get("https://hn.algolia.com/api/v1/search", params={"query": q, "tags": "story", "hitsPerPage": 50,
                      "numericFilters": f"points>={src.get('min_points', 200)},created_at_i>={lo},created_at_i<={hi}"}, timeout=(5, 15))
            r.raise_for_status()
            for h in r.json().get("hits", []):
                url = h.get("url") or f"https://news.ycombinator.com/item?id={h.get('objectID')}"
                if h.get("objectID") in seen or not TOPIC_RE.search(h.get("title") or ""):
                    continue
                seen.add(h.get("objectID"))
                out.append(_mk(src, h.get("title") or "", url, _iso(h.get("created_at")), f"HN {h.get('points')} points, {h.get('num_comments')} comments", "",
                               points=h.get("points", 0), via=f"https://news.ycombinator.com/item?id={h.get('objectID')}"))
        except Exception as exc:
            log.warning("HN 查询 %s 失败: %s", q, exc)
    return out


def f_hn_site(s, src, now):
    """无 RSS 且挡爬虫的官网：用 HN 按 URL 域名检索被提交过的页面（不设分数门槛），拿到真实 URL 与日期。"""
    lo = int((now - timedelta(days=src.get("days_back", 8))).timestamp())
    r = s.get("https://hn.algolia.com/api/v1/search_by_date", params={"query": src["domain"], "restrictSearchableAttributes": "url", "tags": "story",
              "hitsPerPage": 50, "numericFilters": f"created_at_i>={lo},created_at_i<={int(now.timestamp())}"}, timeout=(5, 15))
    r.raise_for_status()
    out, seen = [], set()
    for h in sorted(r.json().get("hits", []), key=lambda h: h.get("created_at_i", 0)):
        url = h.get("url") or ""
        if src["domain"] not in host_of(url) or canonical(url) in seen:
            continue
        seen.add(canonical(url))
        out.append(_mk(src, h.get("title") or url, url, _iso(h.get("created_at")), h.get("title") or "", ""))
    return out


FETCHERS = {"hn_site": f_hn_site, "rss": f_rss, "techmeme": f_techmeme, "html_list": f_html_list, "hf_papers": f_hf_papers,
            "github_org": f_github_org, "hf_org": f_hf_org, "hn_algolia": f_hn}


def fetch_all(reg: dict, now: datetime, deadline: float = 90.0) -> tuple[dict[str, list[dict]], dict[str, dict]]:
    """返回 {source_id: 全部条目}, {source_id: 健康信息}。"""
    srcs = [x for x in reg["sources"] if x.get("enabled", True)]
    raw, health = {}, {}
    with requests.Session() as s, ThreadPoolExecutor(max_workers=12) as pool:
        futs = {pool.submit(FETCHERS[x["type"]], s, x, now): x for x in srcs}
        done, _ = wait(futs, timeout=deadline)
        for f, x in futs.items():
            items, err = [], ""
            if f in done:
                try:
                    items = f.result()
                except Exception as exc:
                    err = str(exc)[:200]
            else:
                err = "timeout"
            raw[x["id"]] = items
            dates = [d for d in (_iso(i["published"]) for i in items) if d and d <= now]
            newest = max(dates) if dates else None
            age = (now - newest).total_seconds() / 86400 if newest else None
            stale = bool(x.get("expect_days")) and (age is None or age > x["expect_days"])
            health[x["id"]] = {"count": len(items), "newest": newest.isoformat() if newest else "", "age_days": round(age, 1) if age is not None else None,
                               "error": err, "alert": bool(err) or stale}
    return raw, health


# ---------------- 规则过滤 ----------------

def rule_filter(item: dict, src: dict, reg: dict) -> str:
    low = item["url"].lower()
    for p in reg.get("global_exclude_paths", []):
        if p in low:
            return f"路径规则 {p}"
    cats = item.get("categories") or []
    bad = set(src.get("exclude_categories") or []) & set(cats)
    if bad:
        return f"分类规则 {','.join(bad)}"
    pat = src.get("exclude_title_if_uncategorized")
    if pat and not cats and re.search(pat, item["title"]):
        return "客户案例标题规则（无分类）"
    if src.get("require_topic") and not TOPIC_RE.search(item["title"] + " " + item["summary"]):
        return "与 AI/机器人无关"
    return ""


def recall(reg: dict, now: datetime, ledger: dict[str, dict], raw: dict | None = None, extra_seen: set | None = None) -> tuple[list[dict], list[dict], dict]:
    """返回 (新条目待评估, 新条目被规则过滤, 健康信息)。已在台账中的 key 不再返回。"""
    health = {}
    if raw is None:
        raw, health = fetch_all(reg, now)
    lo = now - timedelta(days=reg.get("window_days", 7))
    by_id = {x["id"]: x for x in reg["sources"]}
    seen_canon = {r["canonical"] for r in ledger.values()} | {canonical(u) for u in (extra_seen or ())}
    fresh, filtered, batch_seen = [], [], set()
    tier_rank = {"official": 0, "paper": 1, "aggregator": 2}
    allitems = []
    for sid, items in raw.items():
        for it in items:
            d = _iso(it["published"])
            if d is None or d > now or d < lo:
                continue
            allitems.append(it)
    allitems.sort(key=lambda i: tier_rank.get(i["tier"], 3))  # 同一 URL 官方源优先入库
    for it in allitems:
        if it["key"] in ledger or it["key"] in batch_seen:
            continue
        if by_id[it["source"]].get("key_mode") != "entry" and (it["canonical"] in seen_canon):
            continue
        batch_seen.add(it["key"])
        seen_canon.add(it["canonical"])
        why = rule_filter(it, by_id[it["source"]], reg)
        if why:
            it.update(status="filtered", reason=why)
            filtered.append(it)
        else:
            fresh.append(it)
    return fresh, filtered, health


# ---------------- 台账 ----------------

def load_ledger(path: Path = LEDGER_FILE) -> dict[str, dict]:
    out = {}
    if path.exists():
        for line in path.read_text("utf-8").splitlines():
            try:
                r = json.loads(line)
                out[r["key"]] = r
            except Exception:
                continue
    return out


def save_ledger(ledger: dict[str, dict], now: datetime, path: Path = LEDGER_FILE) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    cut = now - timedelta(days=LEDGER_KEEP_DAYS)
    keep = [r for r in ledger.values() if (_iso(r.get("first_seen", "")) or now) >= cut]
    keep.sort(key=lambda r: r.get("first_seen", ""))
    slim = ("raw_passage", "categories")
    path.write_text("".join(json.dumps({k: v for k, v in r.items() if k not in slim}, ensure_ascii=False) + "\n" for r in keep), "utf-8")
