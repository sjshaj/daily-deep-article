"""编辑部流程：选题卡 → 命题冻结 → 两路取证 → 证据账本（代码核对原文摘录）→ 成稿 → 机器闸（只删）→ 独立审稿 → 发布或轮空。
立场靠表单和闸门，不靠语气；轮空是默认出口。"""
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
MARK_RE = re.compile(r"\[(F\d+(?:\s*,\s*F?\d+)*|推)\]")
SENT_RE = re.compile(r"[^。！？!?\n]+[。！？!?]?(?:\s*\[[^\]]+\])*")


def parse_marks(sent: str) -> tuple[set[int], bool]:
    ids, infer = set(), False
    for m in MARK_RE.finditer(sent):
        if m.group(1) == "推":
            infer = True
        else:
            ids |= {int(x) for x in re.findall(r"\d+", m.group(1))}
    return ids, infer


def strip_marks(s: str) -> str:
    return re.sub(r"\s*\[(?:F[\d,\sF]+|推)\]", "", s)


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


# ---------- 选题卡 ----------
def selection_card(client: genai.Client, picked: list[dict], cn_cover: dict, today: str) -> tuple[dict, dict] | None:
    cards = M.call_gemini_json(client, (
        f"今天是 {today}。{SELECTION_STANDARD}\n"
        "不要判断“这题好不好”，而是给每个候选填一张选题卡；填不满的字段留空，不许编。\n"
        "每张卡：url（原样复制）；cost_who 谁付了代价；cost_what 付了什么、多大；"
        "claim 说法（当事方原话或正式文件的意思）与 claim_excerpt（从该候选正文逐字照抄的原文，不翻译）；"
        "reality 现实与 reality_excerpt（同样逐字照抄）；comparison 对照（同类情况怎么处理，没有就空）；"
        "thesis 一句话命题；falsifier 什么证据会推翻它；cn_covered 中文网是否已讲透（看下面的中文覆盖）；"
        "target 被批评对象 {name, country, kind: 政府|企业|机构|个人|党派, party}；score 0-10；"
        "support_queries 2-3 条（找当事方原话、文件、数据、时间线）；background_queries 1-2 条（前因与此前关键节点）；"
        "refute_queries 2-3 条（专找推翻：对方解释、例外、统计口径、规则初衷，以及同类对照案例）。主体在海外的搜索词用英文。\n"
        f"候选正文：{json.dumps([{'url': c['url'], 'source': c['source'], 'published': c.get('published', '未知'), 'title': c['title'], 'content': c['full_text'][:6000]} for c in picked], ensure_ascii=False)}\n"
        f"中文网已有报道：{json.dumps(cn_cover, ensure_ascii=False)}\n"
        '严格输出 JSON：{"cards":[{...}]}'
    ), temp=0.2, max_tokens=16384)
    by_url = {c["url"]: c for c in picked}
    best = None
    for card in cards.get("cards") or []:
        if not isinstance(card, dict):
            continue
        cand = by_url.get(str(card.get("url") or "").strip())
        need = ["cost_who", "cost_what", "claim", "reality", "thesis", "falsifier"]
        missing = [k for k in need if not str(card.get(k) or "").strip()]
        if cand is None or missing:
            log.info("选题卡不全，淘汰: %s 缺 %s", card.get("url"), missing)
            continue
        if card.get("cn_covered") is True:
            log.info("中文圈已讲透，淘汰: %s", cand["title"])
            continue
        if not (excerpt_ok(str(card.get("claim_excerpt") or ""), cand["full_text"]) or excerpt_ok(str(card.get("reality_excerpt") or ""), cand["full_text"])):
            log.info("选题卡摘录在原文里对不上，淘汰: %s", cand["title"])
            continue
        if best is None or float(card.get("score") or 0) > float(best[0].get("score") or 0):
            best = (card, cand)
    return best


# ---------- 证据账本 ----------
def build_ledger(client: genai.Client, card: dict, topic: dict, material: list[dict]) -> dict:
    docs = [{"url": topic["url"], "side": "main", "title": topic["title"], "content": topic["full_text"]}] + \
           [{"url": m["url"], "side": m["side"], "title": m["title"], "published": m.get("published", "未知"), "content": m["content"]} for m in material]
    out = M.call_gemini_json(client, (
        f"{EVIDENCE_STANDARD}\n命题已冻结，不许改：{card['thesis']}\n什么会推翻它：{card['falsifier']}\n"
        f"说法：{card['claim']}\n现实：{card['reality']}\n代价：{card['cost_who']}，{card['cost_what']}\n"
        "从下面材料抽事实，每条：id（从1起）、fact（中文一句话，时间数字人名写准）、excerpt（材料原文逐字照抄，至少一句完整的话）、url（原样复制）、kind（一手|二手|社媒）、side（support|refute|background）。\n"
        "再写：claim_ids 撑起“说法”的事实编号；reality_ids 撑起“现实”的事实编号；cost_ids 撑起代价的编号；"
        "rebuttal 最强反驳 {point, fact_ids, answerable（账本里的事实能否正面回应它）, answer}，材料里没有反驳就留空对象；"
        "thesis_holds 命题在账本面前是否还站得住（出现了 falsifier 描述的证据就是 false）；"
        "comparison 对照组 {rule（先定的比较规则）, fact_ids}，同类少于两个就留空；"
        "conflicts 来源打架的地方；gaps 还缺什么才能讲透，写成具体搜索词，最多 6 条。\n"
        f"材料：{json.dumps(docs, ensure_ascii=False)}\n"
        '严格输出 JSON：{"facts":[...],"claim_ids":[],"reality_ids":[],"cost_ids":[],"rebuttal":{},"thesis_holds":true,"comparison":{},"conflicts":[],"gaps":[]}'
    ), temp=0.1, max_tokens=32768)
    content = {d["url"]: d["content"] for d in docs}
    facts, dropped = {}, 0
    for f in out.get("facts") or []:
        try:
            fid = int(f.get("id"))
        except Exception:
            continue
        url = str(f.get("url") or "").strip()
        if url in content and str(f.get("fact") or "").strip() and excerpt_ok(str(f.get("excerpt") or ""), content[url]):
            facts[fid] = {"id": fid, "fact": f["fact"].strip(), "excerpt": f["excerpt"].strip(), "url": url, "domain": domain(url),
                          "kind": f.get("kind") or "二手", "side": f.get("side") or "support"}
        else:
            dropped += 1
    out["facts"] = facts
    log.info("账本 %d 条（摘录对不上丢弃 %d 条），冲突 %d 处", len(facts), dropped, len(out.get("conflicts") or []))
    return out


def _toint(x: Any) -> int | None:
    m = re.search(r"\d+", str(x))
    return int(m.group(0)) if m else None


def ledger_gate(led: dict) -> str | None:
    facts = led["facts"]
    if len(facts) < 5:
        return "账本事实不足 5 条"
    if led.get("thesis_holds") is False:
        return "命题被账本推翻"
    for key, name in (("claim_ids", "说法"), ("reality_ids", "现实"), ("cost_ids", "代价")):
        ids = [i for i in (_toint(x) for x in (led.get(key) or [])) if i in facts]
        if not ids:
            return f"{name}没有账本事实撑"
        if key != "cost_ids":
            first_hand = any(facts[i]["kind"] == "一手" for i in ids)
            independent = len({facts[i]["domain"] for i in ids}) >= 2
            if not (first_hand or independent):
                return f"{name}既无一手来源，也没有两个独立来源"
    rb = led.get("rebuttal") or {}
    if str(rb.get("point") or "").strip() and rb.get("answerable") is False:
        return f"最强反驳回应不了：{rb.get('point')}"
    return None


# ---------- 成稿 ----------
def write(client: genai.Client, card: dict, led: dict) -> dict:
    facts = [{k: f[k] for k in ("id", "fact", "url", "kind", "side")} for f in led["facts"].values()]
    return M.call_gemini_json(client, (
        f"{WRITING_STANDARD}\n"
        "只许用账本里的东西：数字、日期、人名、引语都不许超出账本。冲突的说法要么不确指，要么写明说法不一。社媒内容要说明是社交平台上的内容。\n"
        "每句话末尾必须挂标记：用了账本事实就挂 [F编号]（多个写 [F1,F3]）；你自己的判断或推理挂 [推]，判断句也要同时挂它依据的事实编号。没挂标记的句子会被程序删掉。\n"
        "不要写链接和出处列表，程序会从账本生成。\n"
        f"{STYLE_NOTE}\n范文：\n{M.STYLE_SAMPLE}\n"
        f"冻结的命题：{card['thesis']}\n说法：{card['claim']}（账本 {led.get('claim_ids')}）\n现实：{card['reality']}（账本 {led.get('reality_ids')}）\n"
        f"代价：{card['cost_who']}，{card['cost_what']}（账本 {led.get('cost_ids')}）\n最强反驳：{json.dumps(led.get('rebuttal') or {}, ensure_ascii=False)}\n"
        f"对照：{json.dumps(led.get('comparison') or {}, ensure_ascii=False)}\n冲突：{json.dumps(led.get('conflicts') or [], ensure_ascii=False)}\n"
        f"账本：{json.dumps(facts, ensure_ascii=False)}\n"
        '严格输出 JSON：{"title":"标题","summary":"两三句导语，同样挂标记","paragraphs":["段落，每句挂标记", "..."]}'
    ), temp=0.6, max_tokens=32768)


def machine_gate(paragraphs: list[str], facts: dict) -> tuple[list[list[str]], int, int, list[str]]:
    """逐句对账，只删不改。返回保留的段落（句子列表）、总句数、删句数、删句原因。"""
    out, total, deleted, why = [], 0, 0, []
    for p in paragraphs:
        kept = []
        for s in [x.strip() for x in SENT_RE.findall(str(p)) if x.strip()]:
            total += 1
            ids, infer = parse_marks(s)
            body = strip_marks(s)
            reason = None
            if not ids and not infer:
                reason = "无标记"
            elif ids - set(facts):
                reason = f"引用了账本外编号 {sorted(ids - set(facts))}"
            elif re.search(r"[“\"「]", body) and not ids:
                reason = "引语没挂账本"
            else:
                src = " ".join(facts[i]["fact"] + " " + facts[i]["excerpt"] for i in ids)
                extra = {n for n in nums(body) if n not in nums(src)} if nums(body) else set()
                if extra:
                    reason = f"数字对不上账本 {sorted(extra)}"
                elif M.style_hits(body):
                    reason = f"禁词/套话 {M.style_hits(body)}"
            if reason:
                deleted += 1
                why.append(f"{reason}：{body[:40]}")
            else:
                kept.append(s)
        if kept and any(parse_marks(s)[0] for s in kept):  # 信息密度：整段没有一条账本事实就删
            out.append(kept)
        elif kept:
            deleted += len(kept)
            why.append(f"整段无账本事实：{strip_marks(''.join(kept))[:40]}")
    return out, total, deleted, why


def overlap_ratio(text: str, sources: list[str], n: int = 12) -> float:
    t = re.sub(r"\s+", "", text)
    grams = {t[i:i + n] for i in range(max(len(t) - n + 1, 0))}
    if not grams:
        return 0.0
    best = 0.0
    for s in sources:
        s2 = re.sub(r"\s+", "", s or "")
        if re.search(r"[\u4e00-\u9fff]", s2):
            best = max(best, sum(1 for g in grams if g in s2) / len(grams))
    return best


def review(client: genai.Client, title: str, sections: list[list[tuple[str, str]]], card: dict, led: dict) -> dict:
    facts = [{k: f[k] for k in ("id", "fact", "kind", "side")} for f in led["facts"].values()]
    numbered = [[{"sid": sid, "text": s} for sid, s in sec] for sec in sections]
    return M.call_gemini_json(client, (
        f"你是独立审稿人，没看过写作过程。{SELECTION_STANDARD}\n{REVIEW_RUBRIC}\n"
        "按节审，每节都要逐句看，不要一眼带过。句子末尾的 [F编号] 是它依据的账本事实，[推] 是作者判断。\n"
        f"命题：{card['thesis']}\n最强反驳：{json.dumps(led.get('rebuttal') or {}, ensure_ascii=False)}\n账本：{json.dumps(facts, ensure_ascii=False)}\n"
        f"标题：{title}\n正文（按节）：{json.dumps(numbered, ensure_ascii=False)}\n"
        '严格输出 JSON：{"hard":{"cost_concrete":true,"both_ends_sourced":true,"rebuttal_addressed":true,"no_motive":true,"swap_test":true},"overreach":["S3"],"notes":"..."}'
    ), temp=0.1, max_tokens=8192, models=(M.FALLBACK_MODEL, M.FALLBACK_MODEL))


# ---------- 主流程 ----------
def run(client: genai.Client, history: list[dict], candidates: list[dict], today: str) -> dict | None:
    week_ago = (datetime.now(M.CN_TZ) - timedelta(days=6)).strftime("%Y-%m-%d")
    import os
    if os.environ.get("DRY_RUN", "").lower() != "true" and sum(1 for x in history if x.get("date", "") >= week_ago) >= WEEKLY_MAX:
        log.info("最近 7 天已发 %d 篇，到每周上限，轮空。", WEEKLY_MAX)
        return None
    recent = history[-12:]
    recent_titles = [x.get("title", "") for x in history[-M.RECENT_DEDUP:] if x.get("title")]
    compact = [{"id": i, "source": c["source"], "published": c.get("published", "未知"), "title": c["title"], "url": c["url"], "summary": c["summary"]} for i, c in enumerate(candidates)]
    screen = M.call_gemini_json(client, (
        f"今天是 {today}。{SELECTION_STANDARD}\n"
        "这是粗筛：从候选里挑出最可能填满选题卡的 1-3 个（新鲜：事件在最近 7-14 天，或 30 天内刚出的一手调查、判决、文件、数据）。"
        "剔除历史回顾、娱乐八卦、体育快讯、常规通稿、鸡汤。领域要轮换，最近写过的题材这次让一让。\n"
        f"最近发过：{json.dumps([{'title': x.get('title'), 'target': x.get('target')} for x in recent], ensure_ascii=False)}\n"
        f"避开近期题目：{json.dumps(recent_titles, ensure_ascii=False)}\n"
        f"候选：{json.dumps(compact, ensure_ascii=False)}\n"
        '为每个入选的写一条中文搜索词（中文译名+事件关键词），用来查中文网是否已讲透。严格输出 JSON：{"skip":true,"reason":"..."} 或 {"skip":false,"selected":[{"url":"原样复制","cn_query":"..."}]}'
    ), temp=0.2, max_tokens=16384)
    if screen.get("skip") is True:
        log.info("粗筛轮空: %s", screen.get("reason"))
        return None
    url_map = {c["url"]: c for c in candidates}
    sel = [x for x in (screen.get("selected") or []) if isinstance(x, dict) and str(x.get("url") or "").strip() in url_map][:3]
    picked = list({x["url"].strip(): url_map[x["url"].strip()] for x in sel}.values())
    if not picked:
        log.info("粗筛无有效候选，轮空。")
        return None
    M.fetch_top_texts(picked)
    cn_cover = M.chinese_coverage({x["url"].strip(): str(x.get("cn_query") or "").strip() for x in sel})

    best = selection_card(client, picked, cn_cover, today)
    if best is None:
        log.info("没有一张选题卡填得满，轮空。")
        return None
    card, topic = best
    log.info("选题: %s | 命题（已冻结）: %s", topic["title"], card["thesis"])

    seen = {topic["url"]}
    material = search(card.get("support_queries") or [], "support", seen) + search(card.get("background_queries") or [], "background", seen)
    material += search(card.get("refute_queries") or [], "refute", seen)
    led = build_ledger(client, card, topic, material)
    if led.get("gaps") and (ledger_gate(led) or len(led["facts"]) < 12):
        extra = search(led["gaps"], "support", seen)
        if extra:
            led = build_ledger(client, card, topic, material + extra)
    why = ledger_gate(led)
    if why:
        log.info("证据闸不过，轮空：%s", why)
        return None

    draft = write(client, card, led)
    title = M.style_hits(str(draft.get("title") or "")) and "" or str(draft.get("title") or "").strip()
    if not title:
        log.info("标题缺失或含套话，轮空。")
        return None
    paras, total, deleted, why_del = machine_gate(draft.get("paragraphs") or [], led["facts"])
    summ, _, _, _ = machine_gate([str(draft.get("summary") or "")], led["facts"])
    for w in why_del:
        log.info("机器闸删句：%s", w)
    if not paras or total == 0 or deleted / total > 0.3:
        log.info("机器闸删掉 %d/%d 句，超过三成，轮空。", deleted, total)
        return None
    plain = "".join(strip_marks(s) for p in paras for s in p)
    ov = overlap_ratio(plain, [m["content"] for m in material] + [topic["full_text"]])
    if ov > 0.2:
        log.info("与中文原文重合 %.0f%%，疑似洗稿，轮空。", ov * 100)
        return None

    sections, sid, chunk = [], 0, []
    for p in paras:
        sec = []
        for s in p:
            sid += 1
            sec.append((f"S{sid}", s))
        chunk.append(sec)
    for i in range(0, len(chunk), 3):
        sections.append([x for sec in chunk[i:i + 3] for x in sec])
    rv = review(client, title, sections, card, led)
    hard = rv.get("hard") or {}
    failed = [k for k in ("cost_concrete", "both_ends_sourced", "rebuttal_addressed", "no_motive", "swap_test") if hard.get(k) is not True]
    if failed:
        log.info("独立审稿硬项不过，轮空：%s（%s）", failed, rv.get("notes"))
        return None
    over = {str(x) for x in (rv.get("overreach") or [])}
    if len(over) > max(2, sid // 5):
        log.info("判断越界 %d 句，太多，轮空。", len(over))
        return None
    n, final = 0, []
    for p in paras:
        keep = []
        for s in p:
            n += 1
            if f"S{n}" in over:
                log.info("审稿删越界句：%s", strip_marks(s)[:40])
            else:
                keep.append(s)
        if keep:
            final.append(keep)

    # 锁定文本：去标记，出处由账本生成
    cited = []
    for p in final:
        for s in p:
            for i in sorted(parse_marks(s)[0]):
                if led["facts"][i]["url"] not in cited:
                    cited.append(led["facts"][i]["url"])
    body = "\n\n".join(html.escape("".join(strip_marks(s) for s in p)) for p in final)
    srcs = "\n".join(f'<a href="{html.escape(u, quote=True)}">{html.escape(domain(u))}</a>' for u in cited)
    article = f"<b>{html.escape(title)}</b>\n\n{body}\n\n<i>出处</i>\n{srcs}"
    summary = html.escape("".join(strip_marks(s) for p in summ for s in p)) or html.escape(strip_marks("".join(final[0])))
    return {"title": title, "article_html": article, "summary": summary, "source_url": topic["url"],
            "target": card.get("target") or {}, "thesis": card["thesis"]}
