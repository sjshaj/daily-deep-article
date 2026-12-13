"""挑新闻 → 搜事实 → 写 → 发。"""
import json, logging, re, html
from datetime import datetime, timedelta
from urllib.parse import urlparse
from typing import Any

import requests
from google import genai

import main as M
import site_builder

log = logging.getLogger(__name__)
WEEKLY_MAX = 4

# ---------- 总纲，按环节拆成四份 ----------
SELECTION_STANDARD = (
    "选题标准：站在为规则买单的普通人一边。只要“漂亮说法/精致规则”和“冰冷现实/双重标准”之间有反差的题。"
    "必须说清谁付出了什么具体代价（钱、时间、工作、健康、隐私、自由、选择权、风险，能量化就量化）。"
    "“说法”要有当事方原话或正式文件，“现实”要有可查的事实，两端都要有出处。"
    "批评不分党派国别，同一把尺子量所有人，包括看着顺眼的一方。中文圈已讲透的、单方说法、数字无法核实的，不选。"
)
EVIDENCE_STANDARD = (
    "证据标准：只记材料里原文写着的东西，每条事实附原文摘录（逐字照抄，不翻译、不改写）。"
    "一手=当事人原话、官方文件、判决、数据、公告；二手=媒体转述；社媒=社交平台内容。"
    "来源打架就标冲突，不自己裁决。专门留意推翻命题的材料：对方的解释、例外、统计口径差异、规则初衷。"
)
WRITING_STANDARD = (
    "评论立场是普通人的立场：没权没势、要上班交账单的人在乎什么——这事落到谁头上，谁吃亏，亏多少，凭什么。用这个立场决定写什么、重点放哪、判断怎么下。"
    "这是作者自己的视角，不是引用普通人：不要写“普通人会问”“对普通人来说”“老百姓”这类话，不要为了凑视角去引街头采访。不替官方或公司找补，不分哪国哪党。"
    "写作规范：你是复盘者，不是现场记者，不写第一人称亲历。"
    "先交代矛盾：把“他们怎么说”和“实际怎么做”两条带出处的事实并排摆出来，反差只能摆，不能造；不加因果，不猜动机。"
    "写清谁付了什么代价。判断只判事实撑得住的部分，判断句要直接，有脾气，不端水。"
    "只有一个来源的说法写“据某某”。用一句话正面回应最强的那条反驳。有对照组就用，没有就只说个案，不写“普遍”“总是”。"
    "篇幅由证据决定：命题要的事实写完就停，不补背景凑长，也不为短砍证据。大白话，不用学术词和黑话。"
    "文风纪律：不写对偶排比和“不是……而是”“一边……一边”“前者/后者”“一方面/另一方面”；不用比喻；不用过渡套话（然而、与此同时、值得注意的是、说白了、讽刺的是、总而言之、综上所述）；"
    "结尾不升华不喊口号，停在具体事实或当事人处境上；段落长短不齐；标题说清是什么事，不要金句。"
)
REVIEW_RUBRIC = (
    "审稿评分表（硬项，任一不过即不发）：cost_concrete 代价具体（谁、付了什么）；both_ends_sourced 说法和现实两端各有出处；"
    "rebuttal_addressed 最强反驳有正面回应（若账本没有反驳则为 true）；no_motive 没有猜动机；"
    "swap_test 换位测试：把当事方换成立场相反的一方，同样的事实是否会同样写（会=true）。"
    "另外逐节检查：判断是否超出它所挂的账本事实，超出的句子编号放进 overreach。"
)
STYLE_NOTE = "范文只示范语气和节奏，不示范长度，不得引用其中任何事实。"


def norm(s: str) -> str:
    s = html.unescape(s or "").lower()
    s = s.translate(str.maketrans({"’": "'", "‘": "'", "“": '"', "”": '"', "—": "-", "–": "-", "\u00a0": " "}))
    return re.sub(r"\s+", " ", s).strip()


def excerpt_ok(excerpt: str, content: str) -> bool:
    e, c = norm(excerpt), norm(content)
    if len(e) < 12:
        return False
    if e in c:
        return True
    head = e[:60]
    return len(head) >= 20 and head in c


def domain(url: str) -> str:
    d = urlparse(url).netloc.lower()
    return d[4:] if d.startswith("www.") else d


DIGITS_RE = re.compile(r"\d+(?:[.,]\d+)*")
MARK_RE = re.compile(r"[\[【［]([^\]】］]*?(?:F\d+|推)[^\]】］]*)[\]】］]")
SENT_RE = re.compile(r"[^。！？!?\n]+[。！？!?]?(?:\s*\[[^\]]+\])*")


def parse_marks(sent: str) -> tuple[set[int], bool]:
    ids, infer = set(), False
    for m in MARK_RE.finditer(sent):
        inner = m.group(1)
        if "推" in inner:
            infer = True
        ids |= {int(x) for x in re.findall(r"F?\s*(\d+)", inner)}
    return ids, infer


def strip_marks(s: str) -> str:
    return MARK_RE.sub("", s).replace(" 。", "。")


def nums(s: str) -> set[str]:
    return {re.sub(r"[,]", "", x) for x in DIGITS_RE.findall(s)}


# ---------- 搜索 ----------
def search(queries: list[str], side: str, seen: set[str]) -> list[dict[str, str]]:
    import os
    yb, exa = os.environ.get("YUANBAO_API_KEY", "").strip(), os.environ.get("EXA_API_KEY", "").strip()
    out = []
    with requests.Session() as s:
        for q in [str(x).strip() for x in queries if str(x).strip()][:6]:
            hits = [{"title": it["title"], "url": it["url"], "published": it.get("published", "未知"), "content": it.get("raw_passage") or it["summary"]}
                    for it in (M.fetch_yuanbao(s, q, yb)[:5] if yb else [])]
            hits += M.fetch_exa(s, q, exa) if exa else []
            for h in hits:
                if h["url"] and h["url"] not in seen and h.get("content"):
                    seen.add(h["url"])
                    out.append({"side": side, "query": q, **h})
    log.info("搜索[%s] %d 条", side, len(out))
    return out


# ---------- 主流程（简版）：挑新闻 → 搜事实 → 写 → 发 ----------
def run(client: genai.Client, history: list[dict], candidates: list[dict], today: str) -> dict | None:
    import os
    week_ago = (datetime.now(M.CN_TZ) - timedelta(days=6)).strftime("%Y-%m-%d")
    if os.environ.get("DRY_RUN", "").lower() != "true" and sum(1 for x in history if x.get("date", "") >= week_ago) >= WEEKLY_MAX:
        log.info("最近 7 天已发 %d 篇，到每周上限。", WEEKLY_MAX)
        return None
    recent_titles = [x.get("title", "") for x in history[-M.RECENT_DEDUP:] if x.get("title")]
    compact = [{"source": c["source"], "published": c.get("published", "未知"), "title": c["title"], "url": c["url"], "summary": c["summary"]} for c in candidates]
    pick = M.call_gemini_json(client, (
        f"今天是 {today}。{SELECTION_STANDARD}\n从候选里挑一个最新、最值得写的新闻事件，避开近期写过的题目。"
        "主体在海外的搜索词用英文。\n"
        f"近期题目：{json.dumps(recent_titles, ensure_ascii=False)}\n候选：{json.dumps(compact, ensure_ascii=False)}\n"
        '严格输出 JSON：{"url":"原样复制","queries":["4-6 条搜索词：当事方原话、文件数据、前因、对方回应"]}'
    ), temp=0.2)
    topic = {c["url"]: c for c in candidates}.get(str(pick.get("url") or "").strip())
    if not topic:
        log.info("没挑出题目。")
        return None
    M.fetch_top_texts([topic])
    material = search(pick.get("queries") or [], "support", {topic["url"]})
    docs = [{"url": topic["url"], "title": topic["title"], "content": topic["full_text"][:8000]}] + \
           [{"url": m["url"], "title": m["title"], "published": m.get("published", "未知"), "content": m["content"][:3000]} for m in material]
    res = M.call_gemini_json(client, (
        f"{WRITING_STANDARD}\n只写材料里有的事实，数字、日期、人名、引语照材料来。判断只说到证据撑得住的程度，撑不住就说轻一点。"
        "只有一个来源的说法写“据某某”。来源说法不一就写明不一。\n"
        f"{STYLE_NOTE}\n范文：\n{M.STYLE_SAMPLE}\n材料：{json.dumps(docs, ensure_ascii=False)}\n"
        '严格输出 JSON：{"title":"标题","summary":"两三句导语","paragraphs":["段落"],"sources":["文中用到的材料 url，原样复制"]}'
    ), temp=0.6, max_tokens=32768)
    title = str(res.get("title") or "").strip()
    paras = [str(x).strip() for x in (res.get("paragraphs") or []) if str(x).strip()]
    if not title or not paras:
        log.info("成稿为空。")
        return None
    ok_urls = {d["url"] for d in docs}
    srcs = [u for u in (res.get("sources") or []) if u in ok_urls] or [topic["url"]]
    body = "\n\n".join(html.escape(p) for p in paras)
    links = "\n".join(f'<a href="{html.escape(u, quote=True)}">{html.escape(domain(u))}</a>' for u in dict.fromkeys(srcs))
    return {"title": title, "article_html": f"<b>{html.escape(title)}</b>\n\n{body}\n\n<i>出处</i>\n{links}",
            "summary": html.escape(str(res.get("summary") or paras[0])), "source_url": topic["url"]}
