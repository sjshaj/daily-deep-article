"""初筛：全文评估 + 三项打分（影响力/新颖度/耐久度）+ 全局复评 + 高分候补。"""
import html, json, logging, re, time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from typing import Any, Callable

import requests, trafilatura

import recall

log = logging.getLogger(__name__)
BATCH, RERANK_N, MAX_BATCHES = 20, 12, 12   # 批量打分走 Zro 免费 DeepSeek V4.1 Flash，智谱 GLM-4.7-Flash 兜底；复评与写作走 Gemini（免费层每模型每天 20 次）
GEMINI_BATCH, GEMINI_MAX_BATCHES = 40, 4   # 没有智谱时退回 Gemini 打分，用大批次省额度
TEXT_CHARS, MIN_FULLTEXT = 1000, 400
THRESHOLD, DEFER_AT = 3.2, 3.8
W = {"impact": 0.45, "novelty": 0.30, "durability": 0.25}
CATEGORIES = ["新模型发布", "架构/训练/推理突破", "重要开源", "定价/配额/API变更", "产品与Agent能力", "安全与行业大事", "高价值论文", "其他"]

RUBRIC = (
    "【评分标准，每项 0-5 分，可给 0.5 分】\n"
    "影响力：改变行业、开发者或普通用户认知与做法的程度。\n"
    "  5 分例：头部实验室发布新一代旗舰或新系列模型（如 OpenAI 推出 GPT-6.3 Astra、Anthropic 推出 Claude Opus 新版本、Physical Intelligence 发布 π1 把机器人连续任务时长从 39 秒提到近 7 分钟）；主流 API 大幅降价或配额规则大改；重大安全事件。\n"
    "  3 分例：有真机数据或公开代码的扎实论文；中型开源模型；头部厂商的单项产品功能更新。\n"
    "  1 分例：客户案例、营销活动、节日活动、开设办公室、无数据的观点文章、小版本修补。\n"
    "新颖度：对照【近 30 天已发文章】判断。\n"
    "  5 分例：近 30 天完全没写过的新事件。3 分例：同一主题有实质性新进展（新版本、新数据、新的第三方实测）。1 分例：与已发文章讲的是同一件事，没有新信息。\n"
    "耐久度：一周后、半年后是否仍值得读。\n"
    "  5 分例：新架构、新训练方法、改变路线的模型代际更替。3 分例：有参考价值的工程经验或评测。1 分例：时效性新闻、一次性活动。\n"
    "【注意】只有摘要没有正文的条目（fulltext=false），按标题和摘要已有信息判断，不得因为正文缺失而压低分数。聚合源条目（tier=aggregator）只是线索，按事件本身评分。\n"
)


SHARE_RE = re.compile(r"/intent/|/share|sharer|sharearticle|/submit\?|mailto:|/login|/signup|/subscribe", re.I)


def primary_source(it: dict, page: str, reg: dict) -> tuple[str, bool]:
    """一手原文判定：官方域名或非媒体域名的链接本身就是原文；媒体/聚合页则在页面里找原文外链，找不到才算线索（lead_only）。"""
    url = it.get("url", "")
    if recall.is_official(url, reg):
        return (url, False)
    host = recall.host_of(url)
    media_doms = reg.get("media_domains", [])
    is_media = any(host == d or host.endswith("." + d) for d in media_doms)
    if not is_media:
        return (url, False)
    if page:
        hrefs = re.findall(r"""href=["'](https?://[^"']+)["']""", page, re.I)
        hrefs = [h for h in hrefs if not SHARE_RE.search(h)]
        for h in hrefs:
            if recall.is_official(h, reg) and len(recall.urlsplit(h).path) > 8:
                return (h, False)
        ignore_doms = reg.get("ignore_link_domains", [])
        for h in hrefs:
            h_host = recall.host_of(h)
            if h_host == host or any(h_host == d or h_host.endswith("." + d) for d in media_doms):
                continue
            if any(h_host == d or h_host.endswith("." + d) for d in ignore_doms):
                continue
            if len(recall.urlsplit(h).path) > 8:
                return (h, False)
    return ("", True)


def fetch_text(s: requests.Session, it: dict, reg: dict) -> None:
    """取正文；失败或过短时回退摘要并标记 text_fallback。聚合源顺链找官方原文。"""
    fb = it.get("raw_passage") or it.get("summary") or ""
    txt, page = "", ""
    try:
        if it.get("readme_url"):
            r = s.get(it["readme_url"], headers=recall.HEADERS, timeout=(5, 15))
            if r.status_code == 200:
                md = re.sub(r"!\[[^\]]*\]\([^)]*\)", "", r.text)
                txt = re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", md))).strip()
        else:
            r = s.get(it["url"], headers=recall.HEADERS, timeout=(5, 15))
            if r.status_code == 200 and "html" in r.headers.get("content-type", "html"):
                page = r.text[:600_000]
                txt = re.sub(r"\s+", " ", trafilatura.extract(page, include_comments=False, include_tables=True) or "").strip()
    except Exception as exc:
        log.warning("正文抓取失败 %s: %s", it["url"], exc)
    if it.get("tier") == "aggregator":
        it["official_url"], it["lead_only"] = primary_source(it, page, reg)
    else:
        it["official_url"], it["lead_only"] = it["url"], False
    if len(txt) >= MIN_FULLTEXT and len(txt) > len(fb):
        it["text"], it["text_fallback"] = txt[:6000], False
    else:
        it["text"], it["text_fallback"] = (fb or txt)[:6000], True
        log.warning("正文过短，回退摘要：%s（正文 %d 字）", it["url"], len(txt))


def fetch_texts(items: list[dict], reg: dict, cache: dict | None = None) -> None:
    todo = [i for i in items if not (cache is not None and i["key"] in cache)]
    with requests.Session() as s, ThreadPoolExecutor(max_workers=16) as pool:
        list(pool.map(lambda i: fetch_text(s, i, reg), todo))
    if cache is not None:
        for i in todo:
            cache[i["key"]] = {k: i.get(k) for k in ("text", "text_fallback", "official_url", "lead_only")}
        for i in items:
            i.update({k: v for k, v in cache[i["key"]].items() if v is not None})


def total(sc: dict) -> float:
    return round(sum(float(sc.get(k) or 0) * w for k, w in W.items()), 2)


def _history_brief(history: list[dict], now: datetime) -> list[str]:
    cut = (now - timedelta(days=30)).strftime("%Y-%m-%d")
    return [f"{h['date']} {h['title']}" for h in history if h.get("date", "") >= cut]


def score_batches(items: list[dict], history: list[dict], now: datetime, llm: Callable[[str], dict], size: int = BATCH, fallback: Callable[[str], dict] | None = None) -> None:
    hist = _history_brief(history, now)
    for b in range(0, len(items), size):
        chunk = items[b:b + size]
        payload = [{"id": f"c{n}", "source": i["source"], "org": i.get("org", ""), "tier": i["tier"], "published": i["published"][:10],
                    "title": i["title"], "fulltext": not i.get("text_fallback"), "content": (i.get("text") or i["summary"])[:TEXT_CHARS]}
                   for n, i in enumerate(chunk)]
        prompt = (f"今天是 {now:%Y-%m-%d}。你是 AI 大模型与机器人（具身智能）方向的主编，正在给候选条目逐条打分。\n{RUBRIC}"
                  f"【分类】从中选一个：{CATEGORIES}\n【近 30 天已发文章】{json.dumps(hist, ensure_ascii=False)}\n"
                  f"【候选】{json.dumps(payload, ensure_ascii=False)}\n"
                  "同一批里要拉开差距：先把整批按重要性排出先后，再给分，不要大部分给同一个分。\n"
                  '严格输出 JSON：{"scores":[{"id":"c0","category":"分类","impact":0,"novelty":0,"durability":0,"reason":"30字内打分理由","event":"20字内一句话说清是什么事"}]}，每个候选都要有一条。')
        got = {}
        for fn in [f for f in (llm, fallback) if f]:
            try:
                res = fn(prompt)
                got = {str(x.get("id")): x for x in (res.get("scores") or []) if isinstance(x, dict)}
                if got:
                    break
            except Exception as exc:
                log.warning("批次打分失败：%s", exc)
        for n, it in enumerate(chunk):
            sc = got.get(f"c{n}")
            if not sc:
                it.update(scores=None, total=0.0, reason="打分失败（未返回）")
                continue
            s = {k: float(sc.get(k) or 0) for k in W}
            it.update(scores=s, total=total(s), category=str(sc.get("category") or "其他"), reason=str(sc.get("reason") or "")[:80],
                      event=str(sc.get("event") or "")[:60])


def rerank(pool: list[dict], history: list[dict], now: datetime, llm: Callable[[str], dict]) -> dict:
    hist = _history_brief(history, now)
    payload = [{"id": f"r{n}", "source": i["source"], "org": i.get("org", ""), "tier": i["tier"], "published": i["published"][:10],
                "title": i["title"], "category": i.get("category"), "batch_scores": i.get("scores"), "batch_total": i.get("total"),
                "waiting_days": i.get("waiting_days", 0), "lead_only": bool(i.get("lead_only")), "fulltext": not i.get("text_fallback"),
                "content": (i.get("text") or i["summary"])[:1200]} for n, i in enumerate(pool)]
    prompt = (f"今天是 {now:%Y-%m-%d}。下面是各批初筛的最高分候选，分批打分会有尺度偏差，请把它们放在一起横向复评，统一尺度后重新给分，并决定今天写什么。\n{RUBRIC}"
              f"【近 30 天已发文章】{json.dumps(hist, ensure_ascii=False)}\n"
              "【规则】总分 = 0.45×影响力 + 0.30×新颖度 + 0.25×耐久度。写作方案按总分从高到低给出最多 3 个；每个方案讲一件事，可把讲同一事件的多条候选放在一起（例如官方发布 + 技术报告 + 第三方实测），primary 放最权威的官方材料；lead_only=true 的条目不能作为 primary。"
              "waiting_days 表示该条目昨天起已在候补，不因等待而加分或减分。\n"
              f"【候选】{json.dumps(payload, ensure_ascii=False)}\n"
              '严格输出 JSON：{"scores":[{"id":"r0","impact":0,"novelty":0,"durability":0,"reason":"30字内"}],'
              '"topics":[{"primary":"r0","items":["r0","r3"],"focus":"30字内本篇聚焦问题","target_pillar":"板块英文key","verify_queries":["词1","词2"],"model_name":"带版本号的模型名或空字符串"}]}')
    res = llm(prompt)
    got = {str(x.get("id")): x for x in (res.get("scores") or []) if isinstance(x, dict)}
    for n, it in enumerate(pool):
        sc = got.get(f"r{n}")
        if sc:
            s = {k: float(sc.get(k) or 0) for k in W}
            it.update(rerank_scores=s, final=total(s), reason=str(sc.get("reason") or it.get("reason", ""))[:80])
        else:
            it["final"] = it.get("total", 0.0)
    topics = []
    for t in res.get("topics") or []:
        ids = [x for x in ([t.get("primary")] + list(t.get("items") or [])) if isinstance(x, str) and x.startswith("r")]
        seen, members = set(), []
        for x in ids:
            k = int(x[1:]) if x[1:].isdigit() else -1
            if 0 <= k < len(pool) and k not in seen:
                seen.add(k)
                members.append(pool[k])
        members = [m for m in members if not m.get("lead_only")] + [m for m in members if m.get("lead_only")]
        if members and not members[0].get("lead_only"):
            t["members"] = members[:4]
            t["score"] = members[0]["final"]
            topics.append(t)
    topics.sort(key=lambda t: -t["score"])
    return {"topics": topics[:3]}


def run(fresh: list[dict], ledger: dict[str, dict], history: list[dict], now: datetime, reg: dict, llm: Callable[[str], dict],
        text_cache: dict | None = None, batch_llm: Callable[[str], dict] | None = None) -> dict:
    """对新条目打分、合并候补、全局复评。返回 {'topics': [...], 'pool': [...], 'decision': str}。台账状态由调用方在写作结果出来后定稿。"""
    lo = now - timedelta(days=reg.get("window_days", 7))
    deferred = [r for r in ledger.values() if r.get("status") == "deferred"]
    for r in deferred:
        if (recall._iso(r.get("published", "")) or now) < lo:
            r.update(status="expired", reason=f"候补超过 {reg.get('window_days', 7)} 天窗口未入选（最高 {r.get('final', r.get('total'))}）")
    deferred = [r for r in deferred if r.get("status") == "deferred"]
    for r in deferred:
        r["waiting_days"] = r.get("waiting_days", 0) + 1
    tier_rank = {"official": 0, "paper": 1, "aggregator": 2}
    fresh.sort(key=lambda i: (tier_rank.get(i["tier"], 3), i["published"]), reverse=False)
    size, nb = (BATCH, MAX_BATCHES) if batch_llm else (GEMINI_BATCH, GEMINI_MAX_BATCHES)
    cap = size * nb
    if len(fresh) > cap:
        log.warning("新条目 %d 条超过单次评估上限 %d，其余 %d 条不入台账，留待下次", len(fresh), cap, len(fresh) - cap)
        fresh[:] = fresh[:cap]
    fetch_texts(fresh, reg, text_cache)
    if batch_llm:
        score_batches(fresh, history, now, batch_llm, size=size)  # 智谱失败的批次不退回 Gemini，免得吃掉写作额度
    else:
        score_batches(fresh, history, now, llm, size=size)
    for it in fresh:
        it["first_seen"] = now.isoformat()
    ranked = sorted(fresh, key=lambda i: -i.get("total", 0))
    pool = ranked[:RERANK_N]
    pool_keys = {i["key"] for i in pool}
    pool += [r for r in sorted(deferred, key=lambda r: -float(r.get("final") or r.get("total") or 0)) if r["key"] not in pool_keys][:6]
    for r in pool:
        if r in deferred and not r.get("text"):
            r["text"] = r.get("excerpt") or r.get("summary", "")
    if not pool:
        return {"topics": [], "pool": [], "fresh": fresh, "decision": "无候选"}
    try:
        out = rerank(pool, history, now, llm)
    except Exception as exc:
        log.warning("复评失败，今日轮空：%s", exc)
        for it in pool:
            it.setdefault("final", it.get("total", 0.0))
        return {"topics": [], "pool": pool, "fresh": fresh, "decision": f"复评失败：{str(exc)[:80]}"}
    best = out["topics"][0]["score"] if out["topics"] else 0
    if best < THRESHOLD:
        out["topics"] = []
        out["decision"] = f"轮空：复评最高分 {best} 低于 {THRESHOLD}"
    else:
        out["decision"] = f"入选：{out['topics'][0]['members'][0]['title']}（{best}）"
    out.update(pool=pool, fresh=fresh)
    return out


def finalize(ledger: dict[str, dict], fresh: list[dict], filtered: list[dict], pool: list[dict], used_keys: set[str], now: datetime, run_tag: str) -> None:
    """写作结果确定后，给本轮涉及的条目定状态：published / deferred（≥3.8 候补）/ rejected。"""
    for it in filtered:
        it.setdefault("first_seen", now.isoformat())
        ledger[it["key"]] = {k: v for k, v in it.items() if k not in ("text",)}
    pool_keys = {i["key"] for i in pool}
    for it in fresh + [p for p in pool if p["key"] not in {f["key"] for f in fresh}]:
        score = float(it.get("final") or it.get("total") or 0)
        if it["key"] in used_keys:
            it.update(status="published", reason=f"{run_tag} 入选写作")
        elif score >= DEFER_AT and not it.get("lead_only"):
            it.update(status="deferred", reason=f"高分候补 {score}：{it.get('reason', '')}")
            it["excerpt"] = (it.get("text") or "")[:1500]
        elif it.get("lead_only") and score >= DEFER_AT:
            it.update(status="rejected", reason=f"聚合源线索 {score}，未找到官方原文（信源缺口）")
        elif it["key"] in pool_keys:
            it.update(status="rejected", reason=f"复评 {score} 未入选：{it.get('reason', '')}")
        else:
            it.update(status="rejected", reason=f"批次分 {score} 未进复评：{it.get('reason', '')}")
        it.setdefault("first_seen", now.isoformat())
        it["last_run"] = run_tag
        ledger[it["key"]] = {k: v for k, v in it.items() if k not in ("text",)}


def audit_md(now: datetime, health: dict, filtered: list[dict], fresh: list[dict], pool: list[dict], decision: str, ledger: dict) -> str:
    L = [f"# 初筛审计 {now:%Y-%m-%d %H:%M} UTC", "", f"**结论**：{decision}", "", "## 信源健康", "", "| 源 | 条数 | 最新 | 告警 |", "|---|---|---|---|"]
    for sid, h in sorted(health.items()):
        warn = ("⚠ " + (h["error"] or "%s 天未更新" % h["age_days"])) if h["alert"] else ""
        L.append(f"| {sid} | {h['count']} | {h['newest'][:10]} | {warn} |")
    L += ["", f"## 规则过滤（{len(filtered)}）", ""] + [f"- {i['source']} | {i['title'][:70]} | {i['reason']}" for i in filtered]
    L += ["", f"## 新条目打分（{len(fresh)}，按分排序）", "", "| 总分 | 复评 | 分类 | 标题 | 来源 | 正文 | 理由 |", "|---|---|---|---|---|---|---|"]
    for i in sorted(fresh + [p for p in pool if p not in fresh], key=lambda i: -float(i.get("final") or i.get("total") or 0)):
        L.append(f"| {i.get('total', '')} | {i.get('final', '')} | {i.get('category', '')} | [{i['title'][:60]}]({i['url']}) | {i['source']} | "
                 f"{'摘要' if i.get('text_fallback') else '全文'} | {i.get('status', '')}：{str(i.get('reason', ''))[:60]} |")
    return "\n".join(L) + "\n"
