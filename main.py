import html, json, logging, os, re, sys, time
from concurrent.futures import ThreadPoolExecutor, wait
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import feedparser, requests, trafilatura
from google import genai
from google.genai import types

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
log = logging.getLogger(__name__)

PRIMARY_MODEL = os.environ.get("PRIMARY_MODEL", "").strip() or "gemini-3.8-flash"
FALLBACK_MODEL = os.environ.get("FALLBACK_MODEL", "").strip() or "gemini-4-hydrogen"
HISTORY_FILE, TECH_TREE_FILE = Path("history.json"), Path("tech_tree.json")
MAX_HISTORY, RECENT_DEDUP, TG_LIMIT = 100, 30, 4096
COLLECT_DEADLINE, ENRICH_DEADLINE, MAX_HTML_BYTES = 25.0, 25.0, 512 * 1024
MIN_TEXT_CHARS, MAX_TRIES = 350, 3
HEADERS = {"User-Agent": "Mozilla/5.0 (X11; Linux x86_64) Chrome/131.0.0.0 Safari/537.36"}
YUANBAO_URL = "https://api.wsa.cloud.tencent.com/SearchPro"
LOCAL_TZ = timezone(timedelta(hours=int(os.environ.get("TZ_OFFSET_HOURS", "8"))))

HIGH_SIGNAL_FEEDS = [
    ("HF Daily Papers", "https://raw.githubusercontent.com/huangboming/huggingface-daily-paper-feed/refs/heads/main/feed.xml"),
    ("Google DeepMind", "https://deepmind.google/blog/rss.xml"),
    ("OpenAI News", "https://openai.com/news/rss.xml"),
    ("HuggingFace Blog", "https://huggingface.co/blog/feed.xml"),
    ("Ahead of AI", "https://magazine.sebastianraschka.com/feed"),
    ("Anthropic News", "https://raw.githubusercontent.com/Olshansk/rss-feeds/main/feeds/feed_anthropic_news.xml"),
    ("Anthropic Research", "https://raw.githubusercontent.com/Olshansk/rss-feeds/main/feeds/feed_anthropic_research.xml"),
    ("Anthropic Engineering", "https://raw.githubusercontent.com/Olshansk/rss-feeds/main/feeds/feed_anthropic_engineering.xml"),
]

# 按组织盯新仓库/新模型（国内团队常为新一代模型新建仓库，单仓库 releases.atom 会漏）
GITHUB_ORGS = ["deepseek-ai", "QwenLM", "ByteDance-Seed", "zai-org", "MoonshotAI", "MiniMax-AI",
               "stepfun-ai", "unitreerobotics", "Physical-Intelligence"]
HF_ORGS = ["deepseek-ai", "Qwen", "ByteDance-Seed", "zai-org", "moonshotai", "MiniMaxAI",
           "stepfun-ai", "unitreerobotics", "physical-intelligence",
           "meta-llama", "mistralai"]  # 海外只盯 HF，不盯其 GitHub
ORG_WINDOW_DAYS, ORG_LIMIT = 21, 5
RSS_LIMIT, MAX_ITEMS_PER_TOPIC, TOTAL_TEXT_BUDGET = 8, 4, 12000
NOISE_KEYWORDS = ("融资快讯", "限时优惠", "早报", "大会致辞", "招聘启事", "抽奖")
TOPIC_RE = re.compile(r"(?:(?<![a-z])(?:ai|openai|llm|jepa|vla)(?![a-z])|大模型|机器人|具身|算力|芯片|传感器|灵巧手|世界模型|开源|推理|多模态)", re.I)


BLOCKED_HOSTS = ("mp.weixin.qq.com",)  # 云端抓不到正文的站点，采集时直接丢弃
# 客户案例、企业落地宣传与商业合作通稿：所有 RSS 源在采集层直接丢弃（先过滤再计数）
BLOCKED_PATH_PARTS = ("/business/", "/customers/", "/case-studies/", "/customer-stories/")


def is_promo_link(link: str) -> bool:
    low = (link or "").lower()
    return any(p in low for p in BLOCKED_PATH_PARTS)

_TAG_RE = re.compile(r"<(/?)(b|i|blockquote|a)(\s+[^>]*)?>", re.I)
_HREF_RE = re.compile(r"""href\s*=\s*(['"])(https?://[^'"]+)\1""", re.I)


def clean_text(raw: str, max_len: int = 360) -> str:
    text = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", html.unescape(raw or ""))).strip()
    return text[:max_len].rstrip() + "..." if len(text) > max_len else text


def _bigrams(s: str) -> set[str]:
    norm = re.sub(r"[\W_]+", "", s.lower())
    return {norm[i:i + 2] for i in range(len(norm) - 1)} if len(norm) >= 2 else ({norm} if norm else set())


def is_similar_title(title: str, recent_bg: list[set[str]], threshold: float = 0.45) -> bool:
    bg = _bigrams(title)
    return bool(bg) and any(len(bg & rb) / len(bg | rb) >= threshold for rb in recent_bg if rb)


def load_json(path: Path, default: Any) -> Any:
    if not path.exists():
        return default
    try:
        return json.loads(path.read_text("utf-8"))
    except Exception as exc:
        log.warning("%s 读取失败，使用默认值: %s", path, exc)
        return default


def normalize_tag(raw_tag: str) -> str:
    t = raw_tag.strip().lstrip("#").replace("-", "_").replace(" ", "_")
    t = re.sub(r"[^\w\u4e00-\u9fff]", "", t)
    return f"#{t}" if t else ""


def resolve_pillar_key(raw_key: str, pillars: dict[str, Any], fallback: str = "") -> str:
    k = raw_key.strip()
    if k in pillars:
        return k
    for pk, pv in pillars.items():
        if pv.get("name") == k:
            return pk
    return fallback if fallback in pillars else ""


def _entry_date(entry: Any) -> str:
    tm = entry.get("published_parsed") or entry.get("updated_parsed")
    if tm:
        return f"{tm.tm_year:04d}-{tm.tm_mon:02d}-{tm.tm_mday:02d}"
    return str(entry.get("published") or entry.get("updated") or "")[:10]


def fetch_rss(session: requests.Session, name: str, url: str, filter_noise: bool = False, require_topic: bool = False, limit: int = RSS_LIMIT) -> list[dict[str, str]]:
    try:
        r = session.get(url, headers=HEADERS, timeout=(5.0, 12.0))
        r.raise_for_status()
        out = []
        for e in (getattr(feedparser.parse(r.content), "entries", []) or []):
            link, title = (e.get("link") or "").strip(), clean_text(e.get("title") or "", 200)
            if not link or not title or is_promo_link(link) or (filter_noise and any(k in title for k in NOISE_KEYWORDS)):
                continue
            raw_sum = e.get("summary") or e.get("description") or ""
            summary = clean_text(raw_sum, 320) or title
            if require_topic and not TOPIC_RE.search(f"{title} {summary}"):
                continue
            out.append({
                "source": name, "title": title, "url": link, "published": _entry_date(e),
                "summary": summary, "raw_passage": clean_text(raw_sum, 2500),
            })
            if len(out) >= limit:
                break
        if not out:
            log.warning("RSS [%s] 返回 0 条有效候选（源可能失效或全被过滤）", name)
        return out
    except Exception as exc:
        log.warning("RSS [%s] 跳过: %s", name, exc)
        return []


def _fresh(iso: str) -> bool:
    try:
        return datetime.fromisoformat(iso.replace("Z", "+00:00")) >= datetime.now(timezone.utc) - timedelta(days=ORG_WINDOW_DAYS)
    except ValueError:
        return False


def fetch_github_org(session: requests.Session, org: str) -> list[dict[str, str]]:
    hdr = {"Accept": "application/vnd.github+json", "User-Agent": "daily-deep-article"}
    tok = os.environ.get("GITHUB_TOKEN", "").strip()
    if tok:
        hdr["Authorization"] = f"Bearer {tok}"
    try:
        r = session.get(f"https://api.github.com/orgs/{org}/repos", params={"sort": "created", "direction": "desc", "per_page": ORG_LIMIT},
                        headers=hdr, timeout=(5.0, 12.0))
        r.raise_for_status()
        out = []
        for repo in r.json():
            if repo.get("fork") or repo.get("archived") or not _fresh(str(repo.get("created_at") or "")):
                continue
            full, branch = repo["full_name"], repo.get("default_branch") or "main"
            desc = clean_text(repo.get("description") or "", 320)
            out.append({
                "source": f"GitHub {org}", "title": f"{org} 新仓库 {repo['name']}" + (f"：{desc[:80]}" if desc else ""),
                "url": repo["html_url"], "published": str(repo.get("created_at") or "")[:10],
                "summary": f"{desc or '（无描述）'}；语言 {repo.get('language') or '未知'}，star {repo.get('stargazers_count', 0)}",
                "raw_passage": "", "readme_url": f"https://raw.githubusercontent.com/{full}/{branch}/README.md",
            })
        return out
    except Exception as exc:
        log.warning("GitHub 组织 [%s] 跳过: %s", org, exc)
        return []


def fetch_hf_org(session: requests.Session, org: str) -> list[dict[str, str]]:
    try:
        r = session.get("https://huggingface.co/api/models", params={"author": org, "sort": "createdAt", "direction": -1, "limit": ORG_LIMIT, "full": "true"},
                        headers=HEADERS, timeout=(5.0, 12.0))
        r.raise_for_status()
        out = []
        for m in r.json():
            mid = m.get("id") or m.get("modelId") or ""
            if not mid or not _fresh(str(m.get("createdAt") or "")):
                continue
            tags = [t for t in (m.get("tags") or []) if not t.startswith(("region:", "endpoints", "deploy:"))][:8]
            out.append({
                "source": f"HuggingFace {org}", "title": f"{org} 新模型 {mid.split('/', 1)[-1]}",
                "url": f"https://huggingface.co/{mid}", "published": str(m.get("createdAt") or "")[:10],
                "summary": f"任务 {m.get('pipeline_tag') or '未标注'}；标签 {', '.join(tags) or '无'}",
                "raw_passage": "", "readme_url": f"https://huggingface.co/{mid}/raw/main/README.md",
            })
        return out
    except Exception as exc:
        log.warning("HuggingFace 组织 [%s] 跳过: %s", org, exc)
        return []


def _extract_yuanbao_items(payload: Any) -> list[dict[str, Any]]:
    if not isinstance(payload, dict):
        return []
    boxes = [payload] + [payload[k] for k in ("Response", "response", "data", "Data", "result", "Result") if isinstance(payload.get(k), dict)]
    for box in boxes:
        for k in ("Pages", "pages", "Results", "results", "items", "Items", "list"):
            if isinstance(box.get(k), list):
                out = []
                for x in box[k]:
                    if isinstance(x, str):  # SearchPro 的 Pages 是 JSON 字符串列表
                        try:
                            x = json.loads(x)
                        except ValueError:
                            continue
                    if isinstance(x, dict):
                        out.append(x)
                return out
    return []


def fetch_yuanbao(session: requests.Session, query: str, api_key: str) -> list[dict[str, str]]:
    if not api_key:
        return []
    try:
        r = session.post(
            YUANBAO_URL, json={"Query": query}, timeout=(5.0, 12.0),
            headers={"Content-Type": "application/json; charset=utf-8", "Authorization": f"Bearer {api_key}"},
        )
        r.raise_for_status()
        out = []
        for it in _extract_yuanbao_items(r.json()):
            url = str(it.get("Url") or it.get("url") or it.get("Link") or it.get("link") or "").strip()
            title = clean_text(str(it.get("Title") or it.get("title") or ""), 200)
            raw_p = str(it.get("content") or it.get("Passage") or it.get("passage") or it.get("Summary") or it.get("summary") or it.get("Content") or it.get("content") or it.get("Snippet") or it.get("snippet") or "")
            if url and title:
                out.append({
                    "source": f"元宝({query[:10]}..)", "title": title, "url": url, "published": str(it.get("date") or "近期")[:10],
                    "summary": clean_text(raw_p, 320) or title, "raw_passage": clean_text(raw_p, 2500),
                })
        if not out:
            log.warning("元宝 [%s] 返回 0 条，原始返回: %s", query, r.text[:300])
        return out
    except Exception as exc:
        log.warning("元宝 [%s] 跳过: %s", query, exc)
        return []


RADAR_WINDOW_DAYS, RADAR_LIMIT, RADAR_SOURCE = 7, 5, "第三方实测雷达(元宝)"
EVAL_KIND = "第三方实测"
_MODEL_RE = re.compile(
    r"(?<![A-Za-z])(?:GPT|Gemini|Claude|DeepSeek|Qwen|GLM|Kimi|MiniMax|Llama|Mistral|Grok|Step|Seed|Doubao|o\d)"
    r"(?:[-\s]?(?:[A-Za-z]*\d[\w.]*|Opus|Sonnet|Haiku|Astra|Sol|Terra|Neon|Pro|Flash|Ultra|Max|Mini|Turbo|Coder|VL|R\d))*",
)


def extract_model_name(text: str) -> str:
    """从标题中抽出带版本号的模型名（如 GPT-6.3 Astra、DeepSeek-V4.1-Flash）；无版本号的品牌名不算。"""
    t = re.sub(r"[\u2010-\u2015\u2212]", "-", text or "")
    for m in _MODEL_RE.finditer(t):
        name = m.group(0).strip(" -.")
        if re.search(r"\d", name) and len(name) >= 4:
            return name
    return ""


_RELEASE_RE = re.compile(r"\b(?:Introducing|Announcing|Meet|Release[sd]?|Launch(?:es|ed)?)\b|发布|推出|开源", re.I)
_QUANT_SUFFIX_RE = re.compile(r"(?:-(?:FP8|FP4|NVFP4|INT4|INT8|AWQ|GPTQ|GGUF|MLX|Instruct|Base|Chat|\d{4}))+$", re.I)


def clean_model_name(name: str) -> str:
    """去掉量化/指令版/日期后缀，便于搜第三方实测（Qwen4-35B-A3B-FP8 → Qwen4-35B-A3B）。"""
    return _QUANT_SUFFIX_RE.sub("", name).strip(" -.") or name


def pick_radar_model(cands: list[dict[str, str]], recent_titles: list[str], today: str = "") -> str:
    """优先最近 7 天内官方候选里的新模型名，其次 history 最近几条标题里的模型名。"""
    today_d = datetime.fromisoformat(today).date() if today else datetime.now(LOCAL_TZ).date()
    fresh = []
    for c in cands:
        try:
            d = datetime.fromisoformat(str(c.get("published") or "")[:10]).date()
        except ValueError:
            continue
        if 0 <= (today_d - d).days <= RADAR_WINDOW_DAYS:
            fresh.append((d, c))
    # 发布类标题优先（Introducing/发布 等），其次组织新模型/新仓库，最后其他官方文章；同级按日期新→旧
    def rank(c: dict[str, str]) -> int:
        t = c.get("title", "")
        if _RELEASE_RE.search(t):
            return 0
        if " 新模型 " in t or " 新仓库 " in t:
            return 1
        return 2
    for _, c in sorted(fresh, key=lambda x: (-rank(x[1]), x[0]), reverse=True):
        name = extract_model_name(c.get("title", ""))
        if name:
            return clean_model_name(name)
    for t in reversed(recent_titles[-5:]):
        name = extract_model_name(t)
        if name:
            return clean_model_name(name)
    return ""


def fetch_eval_radar(session: requests.Session, model: str, api_key: str) -> list[dict[str, str]]:
    items = fetch_yuanbao(session, f"{model} 实测 盲测 翻车 基准测试", api_key)[:RADAR_LIMIT]
    for it in items:
        it["source"] = f"{RADAR_SOURCE}·{model}"
        it["kind"] = EVAL_KIND
    return items


def collect_candidates(seen_urls: set[str], recent_titles: list[str], deadline: float = COLLECT_DEADLINE) -> list[dict[str, str]]:
    # 订阅源只有官方博客/论文 RSS 与 GitHub、HF 组织；另按需补 1 条元宝第三方实测雷达（不订阅任何第三方源）
    recent_bg = [_bigrams(t) for t in recent_titles]
    jobs = ([(n, fetch_rss, (n, u, False, False)) for n, u in HIGH_SIGNAL_FEEDS]
            + [(f"GitHub {o}", fetch_github_org, (o,)) for o in GITHUB_ORGS]
            + [(f"HF {o}", fetch_hf_org, (o,)) for o in HF_ORGS])
    pool = ThreadPoolExecutor(max_workers=min(len(jobs), 16))
    with requests.Session() as session:
        names = [n for n, _, _ in jobs]
        futs = [pool.submit(fn, session, *args) for _, fn, args in jobs]
        done, not_done = wait(futs, timeout=deadline)
        for f in not_done:
            f.cancel()
        if not_done:
            log.warning("采集超时（%.0fs）未完成的源: %s", deadline, "、".join(n for n, f in zip(names, futs) if f in not_done))
        pool.shutdown(wait=False)

        batches = [f.result() for f in futs if f in done and not f.cancelled()]
        radar_model = pick_radar_model([x for b in batches for x in b], recent_titles)
        yb_key = os.environ.get("YUANBAO_API_KEY", "").strip()
        if radar_model and yb_key:
            radar = fetch_eval_radar(session, radar_model, yb_key)
            log.info("第三方实测雷达：模型 %s，返回 %d 条", radar_model, len(radar))
            batches.append(radar)
        else:
            log.info("第三方实测雷达：未找到近 %d 天的模型名或无元宝 key，跳过", RADAR_WINDOW_DAYS)

    deduped, local_seen, raw_count = [], set(seen_urls), 0
    for batch in batches:
        raw_count += len(batch)
        for item in batch:
            if any(h in item["url"] for h in BLOCKED_HOSTS) or is_promo_link(item["url"]):
                continue
            if item["url"] not in local_seen and not is_similar_title(item["title"], recent_bg):
                local_seen.add(item["url"])
                deduped.append(item)
    log.info("候选：原始 %d 条 -> 去重后 %d 条", raw_count, len(deduped))
    return deduped


_THINK_FALLBACK: set[str] = set()
_DAY_EXHAUSTED: set[str] = set()  # 当天免费额度用完的模型，本次运行不再尝试  # 不接受 thinking_budget 的模型，改用 thinking_level


def _thinking(model: str, budget: int) -> Any:
    if model in _THINK_FALLBACK:
        return types.ThinkingConfig(thinking_level="minimal" if budget <= 0 else "low" if budget <= 2048 else "medium")
    return types.ThinkingConfig(thinking_budget=budget)


OVERLOAD_ROUND_WAIT = 120.0  # 主备都 503/429 时，等 2 分钟再整轮重试一次


def _is_overload(msg: str) -> bool:
    return "503" in msg or "UNAVAILABLE" in msg or "429" in msg


def call_gemini_json(client: genai.Client, prompt: str, temp: float = 0.3, max_tokens: int = 16384, thinking_budget: int = 1024) -> dict[str, Any]:
    last_err: Exception | None = None
    for round_no in range(2):
        try:
            return _call_gemini_round(client, prompt, temp, max_tokens, thinking_budget)
        except _AllOverloaded as exc:
            last_err = exc.last
            if round_no == 0:
                log.warning("主备模型均过载，%.0fs 后整轮重试一次", OVERLOAD_ROUND_WAIT)
                time.sleep(OVERLOAD_ROUND_WAIT)
    raise RuntimeError(f"主备模型均失败（已整轮重试）: {last_err}")


class _AllOverloaded(Exception):
    def __init__(self, last: Exception | None):
        super().__init__(str(last))
        self.last = last


def _call_gemini_round(client: genai.Client, prompt: str, temp: float, max_tokens: int, thinking_budget: int) -> dict[str, Any]:
    last_err: Exception | None = None
    all_overloaded = True
    models = [m for m in (PRIMARY_MODEL, FALLBACK_MODEL) if m not in _DAY_EXHAUSTED]
    if not models:
        raise RuntimeError("主备模型今日免费额度均已用完（PerDay 429）")
    for model in models:
        attempt, overloaded = 0, 0
        while attempt < 2:
            try:
                log.info("调用 Gemini: %s (attempt %d)", model, attempt + 1)
                t0 = time.time()
                resp = client.models.generate_content(
                    model=model, contents=prompt,
                    config=types.GenerateContentConfig(response_mime_type="application/json", temperature=temp, max_output_tokens=max_tokens,
                                                       thinking_config=_thinking(model, thinking_budget)),
                )
                log.info("Gemini %s 返回，用时 %.0fs", model, time.time() - t0)
                txt = re.sub(r"\s*```$", "", re.sub(r"^```(?:json)?\s*", "", (resp.text or "").strip()))
                if not txt:
                    raise ValueError("模型返回空文本（思考额度耗尽或内容为空）")
                data = json.loads(txt)
                if not isinstance(data, dict):
                    raise ValueError(f"非 JSON 对象: {type(data)}")
                return data
            except Exception as exc:
                msg = str(exc)
                if "thinking" in msg.lower() and ("400" in msg or "INVALID_ARGUMENT" in msg) and model not in _THINK_FALLBACK:
                    log.warning("模型 %s 不接受 thinking_budget，改用 thinking_level 重试", model)
                    _THINK_FALLBACK.add(model)
                    continue  # 不计入重试次数
                if "PerDay" in msg:
                    log.warning("模型 %s 今日免费额度已用完，换下一个模型", model)
                    _DAY_EXHAUSTED.add(model)
                    last_err, all_overloaded = exc, False
                    break
                log.warning("模型 %s 第 %d 次失败: %s", model, attempt + 1, exc)
                last_err = exc
                attempt += 1
                if _is_overload(msg):
                    overloaded += 1
                    time.sleep(5.0 * (3 ** (overloaded - 1)))  # 5s, 15s
                else:
                    all_overloaded = False
                    time.sleep(2.0)
    if all_overloaded:
        raise _AllOverloaded(last_err)
    raise RuntimeError(f"主备模型均失败: {last_err}")


def fetch_full_text(session: requests.Session, cand: dict[str, str]) -> str:
    fb = cand.get("raw_passage") or cand.get("summary") or ""
    if cand.get("readme_url"):
        try:
            r = session.get(cand["readme_url"], headers=HEADERS, timeout=(5.0, 15.0))
            if r.status_code == 200 and r.text.strip():
                md = re.sub(r"!\[[^\]]*\]\([^)]*\)", "", r.text)  # 去图片
                md = re.sub(r"<[^>]+>", " ", re.sub(r"^---\n.*?\n---\n", "", md, flags=re.S))  # 去 front matter 与 HTML
                md = re.sub(r"\s+", " ", html.unescape(md)).strip()
                if len(md) > len(fb):
                    return md[:6000]
        except Exception as exc:
            log.warning("README 抓取失败 (%s): %s", cand["readme_url"], exc)
        return fb[:6000]
    if len(fb) >= 800:
        return fb[:6000]
    try:
        with session.get(cand["url"], headers=HEADERS, timeout=(5.0, 15.0), stream=True) as r:
            r.raise_for_status()
            chunks, total = [], 0
            for chunk in r.iter_content(chunk_size=16384):
                chunks.append(chunk)
                total += len(chunk)
                if total >= MAX_HTML_BYTES:
                    break
            raw_html = b"".join(chunks).decode(r.encoding or "utf-8", errors="replace")
        ext = trafilatura.extract(raw_html, include_comments=False, include_tables=True, no_fallback=False)
        if ext and len(ext.strip()) > len(fb):
            return re.sub(r"\s+", " ", ext).strip()[:6000]
    except Exception as exc:
        log.warning("trafilatura 退回摘要 (%s): %s", cand["url"], exc)
    return fb[:6000]


def enrich_selected(cands: list[dict[str, str]], verify_queries: list[str], deadline: float = ENRICH_DEADLINE, model_name: str = "") -> tuple[list[str], list[dict[str, str]]]:
    """同一选题下的多条主材料并行抓正文，外加元宝核查。每条正文按总预算均分（至少 2500 字）。
    写新模型时额外搜一条该模型的第三方实测，作为“清醒标尺”材料。"""
    yb_key = os.environ.get("YUANBAO_API_KEY", "").strip()
    queries = [q.strip() for q in verify_queries if isinstance(q, str) and q.strip()][:2]
    model_name = (model_name or "").strip()
    eval_q = f"{model_name} 第三方实测 样本 基准测试" if model_name else ""
    if eval_q:
        queries.append(eval_q)
    per_item = max(2500, TOTAL_TEXT_BUDGET // max(len(cands), 1))
    pool = ThreadPoolExecutor(max_workers=len(cands) + len(queries))
    with requests.Session() as session:
        ft_futs = [pool.submit(fetch_full_text, session, c) for c in cands]
        yb_futs = [pool.submit(fetch_yuanbao, session, q, yb_key) for q in queries]
        done, not_done = wait(ft_futs + yb_futs, timeout=deadline)
        for f in not_done:
            f.cancel()
        pool.shutdown(wait=False)

    texts = []
    for c, f in zip(cands, ft_futs):
        t = f.result() if f in done and not f.cancelled() else (c.get("raw_passage") or c.get("summary") or "")
        texts.append(t[:per_item])
    extra: list[dict[str, str]] = []
    for q, f in zip(queries, yb_futs):
        if f in done and not f.cancelled():
            got = f.result()[:3]
            if q == eval_q:
                for x in got:
                    x["kind"] = EVAL_KIND
            extra.extend(got)
    return texts, extra


def _sanitize_once(raw_html: str, allowed_urls: set[str] | None = None) -> str:
    text = re.sub(r"<\s*p\s*>", "", re.sub(r"<\s*/\s*p\s*>", "\n\n", re.sub(r"<\s*br\s*/?\s*>", "\n", raw_html.replace("\r\n", "\n").replace("\r", "\n"), flags=re.I), flags=re.I), flags=re.I)
    norm_allowed = {u.strip().rstrip("/") for u in allowed_urls} if allowed_urls is not None else None
    out, stack, pos = [], [], 0
    for m in _TAG_RE.finditer(text):
        if m.start() > pos:
            out.append(html.escape(html.unescape(text[pos:m.start()]), quote=False))
        is_close, tag, attrs = bool(m.group(1)), m.group(2).lower(), m.group(3) or ""
        if not is_close:
            if tag == "a":
                hm = _HREF_RE.search(attrs)
                if hm and "a" not in stack:
                    raw_url = html.unescape(hm.group(2).strip())
                    if norm_allowed is None or raw_url.rstrip("/") in norm_allowed:
                        out.append(f'<a href="{html.escape(raw_url, quote=True)}">')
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
    joined = "".join(out)
    # 去掉链接与中文之间多余的空格（“评测</a> 显示” → “评测</a>显示”）
    joined = re.sub(r"</a>[ \t\u3000]+(?=[\u4e00-\u9fff\u3000-\u303f\uff00-\uffef])", "</a>", joined)
    joined = re.sub(r"(?<=[\u4e00-\u9fff\u3000-\u303f\uff00-\uffef])[ \t\u3000]+<a ", "<a ", joined)
    return re.sub(r"\n{3,}", "\n\n", joined).strip()


def sanitize_telegram_html(raw_html: str, max_len: int = TG_LIMIT, allowed_urls: set[str] | None = None) -> str:
    orig = _sanitize_once(raw_html, allowed_urls)
    if len(orig) <= max_len:
        return orig
    if max_len <= 3:
        return "." * max_len
    lo, hi, best = 0, len(orig), "..."
    while lo <= hi:
        mid = (lo + hi) // 2
        prefix = re.sub(r"&[a-zA-Z0-9#]*$", "", re.sub(r"<[^>]*$", "", orig[:mid]))
        cand = _sanitize_once(prefix, allowed_urls) + "..."
        if len(cand) <= max_len:
            best, lo = cand, mid + 1
        else:
            hi = mid - 1
    return best


def send_telegram(html_text: str) -> None:
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    chat_ids = [c.strip() for c in os.environ.get("TELEGRAM_CHAT_ID", "").split(",") if c.strip()]
    if not token or not chat_ids:
        raise RuntimeError("缺少 TELEGRAM_BOT_TOKEN 或 TELEGRAM_CHAT_ID")
    url = f"https://api.telegram.org/bot{token}/sendMessage"

    success_count, errors = 0, []
    for chat_id in chat_ids:
        payload = {"chat_id": chat_id, "text": html_text, "parse_mode": "HTML", "disable_web_page_preview": False}
        last_err: Exception | None = None
        for attempt in range(3):
            try:
                r = requests.post(url, json=payload, timeout=(3.0, 10.0))
                if r.status_code == 200 and r.json().get("ok"):
                    last_err = None
                    break
                if r.status_code == 429:
                    try:
                        retry_after = int(r.json().get("parameters", {}).get("retry_after", 3))
                    except Exception:
                        retry_after = 3
                    last_err = RuntimeError(f"Telegram API 429: {r.text}")
                    time.sleep(min(retry_after + 1, 15))
                    continue
                last_err = RuntimeError(f"Telegram API {r.status_code}: {r.text}")
            except Exception as exc:
                last_err = exc
            time.sleep(2.0 * (attempt + 1))
        if last_err:
            errors.append(f"{chat_id}: {last_err}")
            log.warning("Telegram 发送失败 (%s)，继续下一个目标: %s", chat_id, last_err)
        else:
            success_count += 1
    if success_count == 0:
        raise RuntimeError(f"Telegram 全部发送失败: {errors}")
    if errors:
        log.warning("Telegram 部分成功 %d/%d", success_count, len(chat_ids))


def write_article(client: genai.Client, cands: list[dict[str, str]], pick: dict[str, Any], texts: list[str], extra_notes: list[dict[str, str]], tech_tree: dict[str, Any], pillars: dict[str, Any]) -> dict[str, Any]:
    learned = tech_tree.get("learned_concepts", [])[-40:]
    known_tags = tech_tree.get("known_tags", [])
    target_pillar = resolve_pillar_key(str(pick.get("target_pillar") or ""), pillars)
    pillar_info = pillars.get(target_pillar, {})

    return call_gemini_json(client, (
        "你是一位懂行且清醒的工程师朋友，用普通人能听懂的常识和物理直觉，写一篇 500-1000 字的中文短文，帮读者真正看懂这项 AI 或物理机器人进展。\n"
        f"【本篇聚焦问题】{pick.get('focus') or '由你从主材料中定一个具体技术问题'}\n"
        "【范围】全文只讲上面这一个具体技术问题，写窄写深。主材料可能有多条、来自不同机构：只用与该问题直接相关的部分，可以并列交代各家的具体做法和数字差异；与该问题无关的内容一律不写。若某条主材料与该问题关系不大，直接忽略它。\n"
        f"【所属板块】{pillar_info.get('name', target_pillar)}（key: {target_pillar}，上次进展：{pillar_info.get('last_summary', '无')}）\n"
        f"【读者已懂概念（遇到直接跳过入门科普，往深讲）】{json.dumps(learned, ensure_ascii=False)}\n"
        f"【已有标准 #标签 字典（务必优先复用，新公司/概念才新增，禁空格与短横线）】{json.dumps(known_tags, ensure_ascii=False)}\n"
        "【4 步写作结构（流畅散文体，严禁【】标签或要点列表，正文末尾不要自己加 #标签）】\n"
        "1. 第一句直接说清这是谁的什么新进展、解决什么问题（禁止出现“技术坐标”四个字，禁止“这项进展位于……”之类的定位套话）；2. 用生活/物理常识讲清以前卡在哪里；3. 用白话讲透这次到底改了什么底层做法；"
        "4. 清醒标尺（老实交代是仿真/摆拍还是真机泛化/已量产，不吹不黑）。\n"
        "【文风硬约束】禁用任何比喻和修辞（不许写“像……一样”，不许把技术比作手术刀、办事员之类的物件或人）；禁用“不是/没有……而是……”这类转折句；禁用对偶、排比；禁用“然而、与此同时、值得注意的是、说白了、总而言之”等过渡套话；结尾不许抒情、升华或喊口号，事实讲完就停。只用平实陈述句讲事实、工程原理和真实边界。\n"
        "【第三方实测（标注 kind=第三方实测 的材料）】写新模型时，用它们做清醒标尺：正文里必须明确写出是谁测的（机构、作者或账号名）、测了多少样本或题目、怎么测的；材料来自评测汇总站时，必须写出原始测试机构或作者，不得写成“第三方实测机构”之类的泛称，找不到原始测试者就不引用；材料没有写样本数的，正文写明“未公布样本数”；来自社交平台的要写明是社交平台上的个人/机构测试，不能写成官方结果。\n"
        "【事实与链接红线】只引用材料里真实出现的数字/时间/主体，正文里的 <a href=\"真实URL\">自然锚文本</a> 只能使用下方材料中出现过的真实 URL，绝不编造链接；仅用 <b> <i> <a href> <blockquote>。\n"
        f"【主材料（{len(cands)} 条）】{json.dumps([{'source': c['source'], 'title': c['title'], 'url': c['url'], 'kind': c.get('kind', '官方'), 'content': t} for c, t in zip(cands, texts)], ensure_ascii=False)}\n"
        f"【核查补充材料】{json.dumps(extra_notes, ensure_ascii=False)}\n"
        '严格输出 JSON：{"skip":true,"reason":"..."} 或 {"skip":false,"title":"标题","pillar":"板块英文key","article_html":"<b>标题</b>\\n\\n正文...","tags":["#标签1","#标签2"],"new_concepts":["新概念"],"progress_note":"20字内进展摘要"}'
    ), temp=0.5, max_tokens=32768, thinking_budget=4096)



def zhipu_json(prompt: str) -> dict[str, Any]:
    """智谱免费 GLM-4.7-Flash（开思考），用于批量初筛打分，不占 Gemini 每日 20 次额度。访问量过大(1305)时退避重试。"""
    key = os.environ.get("ZHIPU_API_KEY", "").strip()
    if not key:
        raise RuntimeError("缺少 ZHIPU_API_KEY")
    last = ""
    for k in range(6):
        try:
            r = requests.post("https://open.bigmodel.cn/api/paas/v4/chat/completions", headers={"Authorization": f"Bearer {key}"}, timeout=(10, 600),
                              json={"model": os.environ.get("ZHIPU_MODEL", "").strip() or "glm-4.7-flash", "temperature": 0.3, "max_tokens": 30000,
                                    "thinking": {"type": "enabled"}, "response_format": {"type": "json_object"},
                                    "messages": [{"role": "user", "content": prompt}]}).json()
            if "choices" in r:
                txt = re.sub(r"\s*```$", "", re.sub(r"^```(?:json)?\s*", "", (r["choices"][0]["message"].get("content") or "").strip()))
                data = json.loads(txt)
                if isinstance(data, dict):
                    return data
            last = str(r.get("error") or r)[:200]
        except Exception as exc:
            last = str(exc)[:200]
        log.warning("智谱第 %d 次失败: %s", k + 1, last)
        time.sleep(15 * (k + 1))
    raise RuntimeError(f"智谱失败: {last}")


def hollow_json(prompt: str) -> dict[str, Any]:
    """Hollow API 中转（new-api）的免费组 gpt-6.2-sol：批量打分首选。第三方中转随时可能失效，失败即交给 Zro/智谱。"""
    key = os.environ.get("HOLLOW_API_KEY", "").strip()
    if not key:
        raise RuntimeError("缺少 HOLLOW_API_KEY")
    last = ""
    for k in range(4):
        try:
            r = requests.post("https://hollow.kz.ci/v1/chat/completions", headers={"Authorization": f"Bearer {key}", "User-Agent": "Mozilla/5.0"}, timeout=(10, 300),
                              json={"model": os.environ.get("HOLLOW_MODEL", "").strip() or "gpt-6.2-sol", "max_tokens": 16000,
                                    "response_format": {"type": "json_object"}, "messages": [{"role": "user", "content": prompt}]})
            if r.status_code == 200:
                txt = re.sub(r"\s*```$", "", re.sub(r"^```(?:json)?\s*", "", (r.json()["choices"][0]["message"].get("content") or "").strip()))
                data = json.loads(txt)
                if isinstance(data, dict):
                    return data
            last = f"{r.status_code} {r.text[:200]}"
            if r.status_code in (401, 402, 403):
                break
        except Exception as exc:
            last = str(exc)[:200]
        log.warning("Hollow 第 %d 次失败: %s", k + 1, last)
        time.sleep(20 if "429" in last else 10)
    raise RuntimeError(f"Hollow 失败: {last}")


def astra_json(prompt: str) -> dict[str, Any]:
    """Hollow 免费组 gpt-6.3-astra（/v1/responses，每用户 3 RPM、每天 $90 单独额度）：全局复评首选，省下 Gemini 给写作。"""
    key = os.environ.get("HOLLOW_API_KEY", "").strip()
    if not key:
        raise RuntimeError("缺少 HOLLOW_API_KEY")
    last = ""
    for k in range(5):
        try:
            r = requests.post("https://hollow.kz.ci/v1/responses", headers={"Authorization": f"Bearer {key}", "User-Agent": "Mozilla/5.0"}, timeout=(10, 600),
                              json={"model": "gpt-6.3-astra", "max_output_tokens": 16000, "input": prompt + "\n\n只输出 JSON，不要任何其他文字。"})
            d = r.json()
            if r.status_code == 200 and d.get("output"):
                txt = "".join(c.get("text", "") for o in d["output"] for c in (o.get("content") or []) if isinstance(c, dict))
                txt = re.sub(r"\s*```$", "", re.sub(r"^```(?:json)?\s*", "", txt.strip()))
                data = json.loads(txt[txt.find("{"): txt.rfind("}") + 1])
                if isinstance(data, dict):
                    return data
            last = f"{r.status_code} {str(d.get('error') or d)[:200]}"
            if r.status_code in (401, 402, 403):
                break
        except Exception as exc:
            last = str(exc)[:200]
        log.warning("Astra 第 %d 次失败: %s", k + 1, last)
        m = re.search(r"retry in (\d+)s", last)
        time.sleep(min(int(m.group(1)) + 2, 60) if m else 15)
    raise RuntimeError(f"Astra 失败: {last}")


def rerank_scorer(gemini_llm):
    """全局复评：gpt-6.3-astra → gpt-6.2-sol → Gemini。Astra 全站常排队，等不到就降级。"""
    if not os.environ.get("HOLLOW_API_KEY"):
        return gemini_llm
    def run(prompt: str) -> dict[str, Any]:
        for name, fn in (("Astra", astra_json), ("gpt-6.2-sol", hollow_json)):
            try:
                return fn(prompt)
            except Exception as exc:
                log.warning("复评 %s 失败，换下一个：%s", name, exc)
        return gemini_llm(prompt)
    return run


def zro_json(prompt: str) -> dict[str, Any]:
    """Zro（MoonMath）免费 DeepSeek V4.1 Flash：批量初筛首选，快且分数拉得开。失败交给智谱兜底。"""
    key = os.environ.get("ZRO_API_KEY", "").strip()
    if not key:
        raise RuntimeError("缺少 ZRO_API_KEY")
    last = ""
    for k in range(3):
        try:
            r = requests.post("https://zro.moonmath.ai/v1/chat/completions", headers={"Authorization": f"Bearer {key}"}, timeout=(10, 300),
                              json={"model": "deepseek-v4.1-flash", "temperature": 0.3, "max_tokens": 16000, "response_format": {"type": "json_object"},
                                    "messages": [{"role": "user", "content": prompt}]})
            if r.status_code == 200:
                txt = re.sub(r"\s*```$", "", re.sub(r"^```(?:json)?\s*", "", (r.json()["choices"][0]["message"].get("content") or "").strip()))
                data = json.loads(txt)
                if isinstance(data, dict):
                    return data
            last = f"{r.status_code} {r.text[:200]}"
            if r.status_code in (401, 402, 403):
                break
        except Exception as exc:
            last = str(exc)[:200]
        log.warning("Zro 第 %d 次失败: %s", k + 1, last)
        time.sleep(10 * (k + 1))
    raise RuntimeError(f"Zro 失败: {last}")


def batch_scorer():
    """批量打分：Hollow gpt-6.2-sol → Zro DeepSeek → 智谱 GLM，依次兜底；都没配置时返回 None（退回 Gemini 大批次）。"""
    fns = [f for f, k in ((hollow_json, "HOLLOW_API_KEY"), (zro_json, "ZRO_API_KEY"), (zhipu_json, "ZHIPU_API_KEY")) if os.environ.get(k)]
    if not fns:
        return None
    def run(prompt: str) -> dict[str, Any]:
        err = None
        for f in fns:
            try:
                return f(prompt)
            except Exception as exc:
                err = exc
                log.warning("批量打分模型失败，换下一个：%s", exc)
        raise err
    return run


def send_private(text: str) -> None:
    """只发给 TELEGRAM_CHAT_ID 里的私聊（正数 id），不发频道。"""
    tok = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    ids = [x.strip() for x in os.environ.get("TELEGRAM_CHAT_ID", "").split(",") if x.strip().isdigit()]
    for cid in ids:
        try:
            requests.post(f"https://api.telegram.org/bot{tok}/sendMessage", json={"chat_id": cid, "text": text[:4000], "disable_web_page_preview": True}, timeout=15)
        except Exception as exc:
            log.warning("私聊告警发送失败: %s", exc)


def main() -> None:
    if not os.environ.get("GEMINI_API_KEY", "").strip():
        raise RuntimeError("缺少 GEMINI_API_KEY")

    today = datetime.now(LOCAL_TZ).strftime("%Y-%m-%d")
    history = [x for x in load_json(HISTORY_FILE, []) if isinstance(x, dict) and x.get("url")]
    force_run = os.environ.get("FORCE_RUN", "").strip().lower() in ("1", "true", "yes")
    if not force_run and any(x.get("date") == today for x in history):
        return log.info("今日 (%s) 已推送过，自动跳过（避免重复发送）。", today)

    tech_tree = load_json(TECH_TREE_FILE, {"pillars": {}, "learned_concepts": [], "known_tags": []})
    recent_titles = [x.get("title", "") for x in history[-RECENT_DEDUP:] if x.get("title")]

    seen = {x["url"].strip() for x in history if x.get("url")} | {str(u).strip() for x in history for u in (x.get("urls") or [])}
    import recall, screen
    now_utc = datetime.now(timezone.utc)
    reg = recall.load_registry()
    ledger = recall.load_ledger()
    fresh, filtered, health = recall.recall(reg, now_utc, ledger, extra_seen=seen)
    log.info("召回：新条目 %d，规则过滤 %d，台账已有 %d", len(fresh), len(filtered), len(ledger))
    alerts = [f"{k}: {h['error'] or str(h['age_days']) + ' 天未更新'}" for k, h in health.items() if h["alert"]]
    if alerts:
        log.warning("信源告警: %s", "；".join(alerts))
        send_private("盲区通信信源告警\n" + "\n".join(alerts))

    client = genai.Client()
    llm = lambda prompt: call_gemini_json(client, prompt, temp=0.2, max_tokens=16384, thinking_budget=0)
    out = screen.run(fresh, ledger, history, now_utc, reg, rerank_scorer(llm), batch_llm=batch_scorer())
    log.info("初筛：%s", out["decision"])
    pillars = tech_tree.get("pillars", {})
    shortlist = []
    for t in out["topics"]:
        items = []
        for m in t["members"]:
            c = dict(m)
            if c.get("official_url"):
                c["url"] = c["official_url"]
            c["source"] = m.get("org") or m["source"]
            items.append(c)
        shortlist.append((items[:MAX_ITEMS_PER_TOPIC], t))
    for i, (items, pk) in enumerate(shortlist, 1):
        log.info("复评入围 %d（%.2f）: 【%s】%s", i, pk["score"], pk.get("focus") or "", " || ".join(f"{c['title']} | {c['url']}" for c in items))

    def _close(used_keys: set, tag: str) -> None:
        screen.finalize(ledger, out.get("fresh", fresh), filtered, out.get("pool", []), used_keys, now_utc, tag)
        recall.save_ledger(ledger, now_utc)
        Path("audit").mkdir(exist_ok=True)
        Path(f"audit/{today}.md").write_text(screen.audit_md(now_utc, health, filtered, out.get("fresh", fresh), out.get("pool", []), tag, ledger), "utf-8")

    if not shortlist:
        _close(set(), out["decision"])
        return log.info("今日轮空：%s", out["decision"])

    res, used_items, allowed_urls, target_pillar = None, [], set(), ""
    for i, (items, pick) in enumerate(shortlist, 1):
        texts, extra_notes = enrich_selected(items, pick.get("verify_queries") or [], model_name=str(pick.get("model_name") or ""))
        log.info("方案 %d 主材料 %d 条，正文 %s 字，补充材料 %d 条", i, len(items), "/".join(str(len(t)) for t in texts), len(extra_notes))
        good = [(c, t) for c, t in zip(items, texts) if len(t) >= MIN_TEXT_CHARS]
        if not good and not extra_notes:
            log.info("方案 %d 正文均不足 %d 字且无补充材料，换下一个", i, MIN_TEXT_CHARS)
            continue
        if good:
            items, texts = [c for c, _ in good], [t for _, t in good]
        res = write_article(client, items, pick, texts, extra_notes, tech_tree, pillars)
        if res.get("skip") is True:
            log.info("方案 %d 精写轮空: %s", i, res.get("reason"))
            res = None
            continue
        used_items = items
        allowed_urls = {c["url"] for c in items} | {x["url"] for x in extra_notes if x.get("url")}
        target_pillar = resolve_pillar_key(str(pick.get("target_pillar") or ""), pillars)
        break
    if res is None:
        _close(set(), "入围方案写作全部失败，轮空")
        return log.info("入围的 %d 个方案全部失败，今日轮空。", len(shortlist))
    _close({c["key"] for c in used_items if c.get("key")}, f"{today} 入选：{used_items[0]['title']}")
    cand = used_items[0]

    title = str(res.get("title") or "").strip()
    raw_html = re.sub(r"(?:\s*#[\w\u4e00-\u9fff]+)+\s*$", "", str(res.get("article_html") or "").strip())
    if not (title and raw_html):
        raise RuntimeError(f"成稿字段缺失: {res}")

    tags = [t for t in (normalize_tag(str(x)) for x in (res.get("tags") or [])) if t][:4]
    final_html = sanitize_telegram_html(f"{raw_html}\n\n{' '.join(tags)}" if tags else raw_html, max_len=TG_LIMIT - 150, allowed_urls=allowed_urls)

    # 先发网站（与旧版一致），失败不影响 Telegram
    link, check_url = "", ""
    try:
        import site_builder
        now = datetime.now(LOCAL_TZ)
        slug = site_builder.publish({"date": today, "time": now.isoformat(timespec="minutes"), "title": title,
                                     "source_url": cand["url"], "html": final_html, "tags": tags})
        link = f'\n\n<a href="{site_builder.BASE}p/{slug}.html">网页版</a>'
        check_url = f"{PAGES_ORIGIN}p/{slug}.html"
    except Exception as exc:
        log.warning("网站生成失败: %s", exc)
    defer_file = os.environ.get("TG_DEFER_FILE", "").strip()
    if defer_file:
        # 网站要等 workflow 推送 docs 后 Pages 才部署；先把消息存起来，部署完成（github.io 返回 200）后再发
        Path(defer_file).write_text(json.dumps({"html": final_html, "link": link, "check_url": check_url, "title": title, "tags": tags}, ensure_ascii=False), "utf-8")
        log.info("Telegram 消息已暂存，等待网站部署后发送: %s", check_url or "（无网页版）")
    else:
        send_telegram(final_html + link)

    # 强制记录原始候选 URL（绝不用模型输出的 URL），确保次日去重准确
    history.append({"date": today, "title": title, "url": cand["url"], "urls": [c["url"] for c in used_items]})
    HISTORY_FILE.write_text(json.dumps(history[-MAX_HISTORY:], ensure_ascii=False, indent=2) + "\n", "utf-8")

    p_key = resolve_pillar_key(str(res.get("pillar") or ""), pillars, fallback=target_pillar)
    if p_key in pillars:
        pillars[p_key]["last_updated"] = today
        pillars[p_key]["last_summary"] = str(res.get("progress_note") or title)[:120]
    for c in (res.get("new_concepts") or []):
        c_str = str(c).strip()
        if c_str and c_str not in tech_tree["learned_concepts"]:
            tech_tree["learned_concepts"].append(c_str)
    tech_tree["learned_concepts"] = tech_tree["learned_concepts"][-80:]
    for t in tags:
        if t not in tech_tree["known_tags"]:
            tech_tree["known_tags"].append(t)
    TECH_TREE_FILE.write_text(json.dumps(tech_tree, ensure_ascii=False, indent=2) + "\n", "utf-8")
    log.info("推送成功，已更新 history.json 与 tech_tree.json。")


PAGES_ORIGIN = os.environ.get("PAGES_ORIGIN", "https://sjshaj.github.io/daily-deep-article/")
PAGES_WAIT, PAGES_POLL, PAGES_SETTLE = 600.0, 10.0, 2.0


def wait_for_pages(url: str, max_wait: float = PAGES_WAIT, poll: float = PAGES_POLL) -> bool:
    """只轮询 github.io 原站，绝不请求 guji.dpdns.org，避免自己触发 Cloudflare 把 404 缓存下来。"""
    deadline = time.time() + max_wait
    while True:
        try:
            r = requests.get(url, headers=HEADERS, timeout=(5.0, 10.0), params={"_": str(int(time.time()))})
            if r.status_code == 200:
                return True
            log.info("网站未就绪（%d），%.0fs 后重试: %s", r.status_code, poll, url)
        except Exception as exc:
            log.info("网站检查失败（%s），%.0fs 后重试", exc, poll)
        if time.time() + poll > deadline:
            return False
        time.sleep(poll)


def send_pending(path: str) -> None:
    p = Path(path)
    if not p.exists():
        return log.info("没有暂存的 Telegram 消息，跳过。")
    data = json.loads(p.read_text("utf-8"))
    html_text, link, check_url = data.get("html", ""), data.get("link", ""), data.get("check_url", "")
    if check_url:
        if wait_for_pages(check_url):
            log.info("网站已就绪（200）: %s，%.0fs 后发送 Telegram", check_url, PAGES_SETTLE)
            time.sleep(PAGES_SETTLE)
        else:
            log.warning("等待 %.0fs 网站仍未就绪，本次 Telegram 不带网页版链接，避免 404 被缓存", PAGES_WAIT)
            link = ""
    send_telegram(html_text + link)
    p.unlink(missing_ok=True)
    log.info("Telegram 已发送。")
    if link:
        urls = re.findall(r'href="([^"]+)"', link)
        indexnow_ping(urls)
        websub_ping()
        if urls and data.get("title"):
            crosspost(data["title"], html_text, urls[0])


NOSTR_RELAYS = ["wss://relay.damus.io", "wss://nos.lol", "wss://relay.primal.net", "wss://relay.nostr.band"]


def _nostr_event(sk_hex: str, kind: int, content: str, tags: list) -> dict:
    import hashlib, coincurve
    sk = coincurve.PrivateKey(bytes.fromhex(sk_hex))
    pub = sk.public_key_xonly.format().hex()
    ev = {"pubkey": pub, "created_at": int(time.time()), "kind": kind, "tags": tags, "content": content}
    ser = json.dumps([0, pub, ev["created_at"], kind, tags, content], separators=(",", ":"), ensure_ascii=False)
    ev["id"] = hashlib.sha256(ser.encode("utf-8")).hexdigest()
    ev["sig"] = sk.sign_schnorr(bytes.fromhex(ev["id"])).hex()
    return ev


def _nostr_send(ev: dict) -> int:
    import websocket
    ok = 0
    for relay in NOSTR_RELAYS:
        try:
            ws = websocket.create_connection(relay, timeout=10)
            ws.send(json.dumps(["EVENT", ev], ensure_ascii=False))
            resp = ws.recv()
            ws.close()
            ok += '"OK"' in resp and "true" in resp
        except Exception as exc:
            log.info("Nostr 中继 %s 失败: %s", relay, exc)
    return ok


def _nostr_post(title: str, html_text: str, url: str) -> None:
    sk = os.environ.get("NOSTR_SECRET_HEX", "").strip()
    if not sk:
        return
    meta = {"name": "盲区通信", "about": "无关热搜，每天只寄出一则认知盲区 https://guji.dpdns.org/ Telegram：https://t.me/guji_ai_daily", "website": "https://guji.dpdns.org/", "picture": "https://guji.dpdns.org/avatar.png", "bot": True}
    _nostr_send(_nostr_event(sk, 0, json.dumps(meta, ensure_ascii=False), []))  # 资料卡，可替换事件，每次覆盖无害
    ev = _nostr_event(sk, 1, f"{title}\n\n{url}\n\n每日更新：https://t.me/guji_ai_daily", [["r", url], ["t", "ai"], ["t", "robotics"]])
    log.info("Nostr 已发到 %d 个中继", _nostr_send(ev))


def _telegraph_nodes(html_text: str, url: str) -> list:
    import html as _h
    s = re.sub(r"^\s*<b>[^<]*</b>\s*", "", html_text.strip())
    s = re.sub(r"(?:\s*#[\w\u4e00-\u9fff]+)+\s*$", "", s)
    nodes = []
    for para in [x for x in re.split(r"\n{2,}", s) if x.strip()]:
        kids, pos = [], 0
        for m in re.finditer(r'<a [^>]*href="([^"]+)"[^>]*>(.*?)</a>', para, flags=re.S):
            kids.append(_h.unescape(re.sub(r"<[^>]+>", "", para[pos:m.start()])))
            kids.append({"tag": "a", "attrs": {"href": _h.unescape(m.group(1))}, "children": [_h.unescape(re.sub(r"<[^>]+>", "", m.group(2)))]})
            pos = m.end()
        kids.append(_h.unescape(re.sub(r"<[^>]+>", "", para[pos:])))
        kids = [k for k in kids if k]
        if kids:
            nodes.append({"tag": "p", "children": kids})
    nodes.append({"tag": "p", "children": ["原文：", {"tag": "a", "attrs": {"href": url}, "children": [url]}]})
    nodes.append({"tag": "p", "children": ["每日更新：", {"tag": "a", "attrs": {"href": "https://t.me/guji_ai_daily"}, "children": ["Telegram 频道"]}]})
    return nodes


def _telegraph_post(title: str, html_text: str, url: str) -> None:
    tok = os.environ.get("TELEGRAPH_TOKEN", "").strip()
    if not tok:
        return
    r = requests.post("https://api.telegra.ph/createPage", timeout=(5.0, 20.0), data={
        "access_token": tok, "title": title[:256], "author_name": "盲区通信", "author_url": url,
        "content": json.dumps(_telegraph_nodes(html_text, url), ensure_ascii=False)})
    d = r.json()
    log.info("Telegraph 返回 %s %s", d.get("ok"), d.get("result", {}).get("url") if d.get("ok") else d.get("error"))


def _tumblr_post(title: str, html_text: str, url: str) -> None:
    keys = [os.environ.get(k, "").strip() for k in ("TUMBLR_CONSUMER_KEY", "TUMBLR_CONSUMER_SECRET", "TUMBLR_OAUTH_TOKEN", "TUMBLR_OAUTH_SECRET", "TUMBLR_BLOG")]
    if not all(keys):
        return
    from requests_oauthlib import OAuth1
    desc = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", "", re.sub(r"^\s*<b>[^<]*</b>", "", html_text)))[:300]
    r = requests.post(f"https://api.tumblr.com/v2/blog/{keys[4]}/post", timeout=(5.0, 20.0),
                      auth=OAuth1(keys[0], keys[1], keys[2], keys[3]),
                      data={"type": "link", "url": url, "title": title, "description": desc + " ｜ 每日更新：https://t.me/guji_ai_daily", "tags": "AI,机器人,大模型,盲区通信"})
    log.info("Tumblr 返回 %d", r.status_code)


def websub_ping() -> None:
    """通知 WebSub 中转站 feed.xml 更新，订阅了 RSS 的阅读器（Feedly、Inoreader 等）随即收到推送。"""
    import site_builder
    try:
        r = requests.post("https://pubsubhubbub.appspot.com/", timeout=(5.0, 15.0),
                          data={"hub.mode": "publish", "hub.url": f"{site_builder.BASE}feed.xml"})
        log.info("WebSub 通知返回 %d", r.status_code)
    except Exception as exc:
        log.warning("WebSub 通知失败（%s），不影响发布", exc)


def _tg_to_md(html_text: str, title: str) -> str:
    """Telegram HTML（b/i/blockquote/a）转 Markdown，去掉开头重复的标题与末尾标签行。"""
    s = html_text.strip()
    s = re.sub(r"^<b>[^<]*</b>\s*", "", s)
    s = re.sub(r"(?:\s*#[\w\u4e00-\u9fff]+)+\s*$", "", s)
    s = re.sub(r'<a [^>]*href="([^"]+)"[^>]*>(.*?)</a>', r"[\2](\1)", s, flags=re.S)
    s = re.sub(r"</?b>", "**", s)
    s = re.sub(r"</?i>", "*", s)
    s = re.sub(r"<blockquote[^>]*>(.*?)</blockquote>", lambda m: "\n".join("> " + l for l in m.group(1).strip().splitlines()), s, flags=re.S)
    s = re.sub(r"<[^>]+>", "", s)
    import html as _h
    return _h.unescape(s).strip()


def crosspost(title: str, html_text: str, url: str) -> None:
    """同步到 dev.to（canonical 指回原文）和 Bluesky（标题 + 链接卡片）；没配密钥就跳过，失败只记日志。"""
    key = os.environ.get("DEVTO_API_KEY", "").strip()
    if key:
        body = _tg_to_md(html_text, title) + f"\n\n---\n原文：[{url}]({url})\n\n每日更新：[Telegram 频道](https://t.me/guji_ai_daily)"
        try:
            r = requests.post("https://dev.to/api/articles", timeout=(5.0, 30.0),
                              headers={"api-key": key, "Accept": "application/vnd.forem.api-v1+json", "User-Agent": "Mozilla/5.0 guji-sync"},
                              json={"article": {"title": title[:128], "body_markdown": body, "published": True,
                                                "canonical_url": url, "tags": ["ai", "machinelearning", "robotics", "chinese"]}})
            log.info("dev.to 同步返回 %d %s", r.status_code, (r.json().get("url") if r.ok else r.text[:200]))
        except Exception as exc:
            log.warning("dev.to 同步失败（%s），不影响发布", exc)
    mtoken, minst = os.environ.get("MASTODON_TOKEN", "").strip(), os.environ.get("MASTODON_INSTANCE", "https://mastodon.social").strip().rstrip("/")
    if mtoken:
        try:
            r = requests.post(f"{minst}/api/v1/statuses", timeout=(5.0, 20.0),
                              headers={"Authorization": f"Bearer {mtoken}", "Idempotency-Key": url},
                              data={"status": f"{title[:380]}\n\n{url}\n\n每日更新：https://t.me/guji_ai_daily", "language": "zh", "visibility": "public"})
            log.info("Mastodon 发布返回 %d", r.status_code)
        except Exception as exc:
            log.warning("Mastodon 发布失败（%s），不影响发布", exc)
    for fn in (_nostr_post, _telegraph_post, _tumblr_post):
        try:
            fn(title, html_text, url)
        except Exception as exc:
            log.warning("%s 失败（%s），不影响发布", fn.__name__, exc)
    handle, pw = os.environ.get("BSKY_HANDLE", "").strip(), os.environ.get("BSKY_APP_PASSWORD", "").strip()
    if handle and pw:
        try:
            ses = requests.post("https://bsky.social/xrpc/com.atproto.server.createSession", timeout=(5.0, 20.0),
                                json={"identifier": handle, "password": pw}).json()
            tg = "https://t.me/guji_ai_daily"
            t = title if len(title) <= 150 else title[:149] + "…"
            text = f"{t}\n{url}\nTelegram：{tg}"
            start = len(f"{t}\n".encode("utf-8"))
            tg_start = len(text.encode("utf-8")) - len(tg.encode("utf-8"))
            rec = {"$type": "app.bsky.feed.post", "text": text, "langs": ["zh"],
                   "createdAt": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
                   "facets": [{"index": {"byteStart": start, "byteEnd": start + len(url.encode("utf-8"))},
                               "features": [{"$type": "app.bsky.richtext.facet#link", "uri": url}]},
                              {"index": {"byteStart": tg_start, "byteEnd": tg_start + len(tg.encode("utf-8"))},
                               "features": [{"$type": "app.bsky.richtext.facet#link", "uri": tg}]}],
                   "embed": {"$type": "app.bsky.embed.external", "external": {"uri": url, "title": title[:300],
                             "description": re.sub(r"\s+", " ", re.sub(r"<[^>]+>", "", html_text))[:280]}}}
            r = requests.post("https://bsky.social/xrpc/com.atproto.repo.createRecord", timeout=(5.0, 20.0),
                              headers={"Authorization": f"Bearer {ses['accessJwt']}"},
                              json={"repo": ses["did"], "collection": "app.bsky.feed.post", "record": rec})
            log.info("Bluesky 发布返回 %d", r.status_code)
        except Exception as exc:
            log.warning("Bluesky 发布失败（%s），不影响发布", exc)


def indexnow_ping(urls: list) -> None:
    """网站就绪后通知必应等 IndexNow 搜索引擎来抓新文章；失败只记日志。"""
    import site_builder
    urls = [u for u in dict.fromkeys(urls + [site_builder.BASE]) if u.startswith(site_builder.BASE)]
    try:
        r = requests.post("https://api.indexnow.org/indexnow", timeout=(5.0, 15.0), json={
            "host": site_builder.BASE.split("/")[2], "key": site_builder.INDEXNOW_KEY,
            "keyLocation": f"{site_builder.BASE}{site_builder.INDEXNOW_KEY}.txt", "urlList": urls})
        log.info("IndexNow 已提交 %d 个网址，返回 %d", len(urls), r.status_code)
    except Exception as exc:
        log.warning("IndexNow 提交失败（%s），不影响发布", exc)


if __name__ == "__main__":
    if len(sys.argv) >= 3 and sys.argv[1] == "--send-pending":
        send_pending(sys.argv[2])
    else:
        main()
