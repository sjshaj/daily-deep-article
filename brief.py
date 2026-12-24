"""每日快讯（极简版，用户 2026-12-23 定稿）：S/A/淘汰三档，每天最多 8 条，每条一句大白话事实 + 官方原文链接，备注选填。"""
from __future__ import annotations

import html
import json
import logging
import re
from datetime import datetime, timedelta
from typing import Callable

log = logging.getLogger(__name__)
BATCH, TEXT_CHARS, MAX_ITEMS = 20, 1200, 8

GRADES = (
    "【分档】只分三档：\n"
    "S：重大模型或版本发布、架构/训练/推理的重大突破、重要开源（权重或关键代码）、定价或 API 的大改、重大安全事件或行业拐点。\n"
    "A：有实质信息增量、值得知道的硬核论文或重要进展。\n"
    "X（淘汰）：营销、客户案例、招聘、活动、常规小更新、没有实质新变化的内容、和近 30 天已发快讯是同一件事且没有新信息的。\n"
)
STYLE = (
    "【写法】line 只写一句中文大白话事实，40 到 90 字：谁、干了什么、最硬的 1 到 2 个数字或变化，数字后用括号注明口径（官方自测 / 论文实验 / 官方公告）。"
    "只用正文里出现的事实和数字，没有数字就不写数字，不猜不补。禁止营销形容词（重磅、颠覆、里程碑、全面领先、炸裂、震撼等），"
    "禁止比喻，禁止“不是……而是……”，禁止“值得关注”“仍待观察”“可能对……构成压力”“意味着”这类空话。\n"
    "note 默认留空字符串。只有两种情况才写一句人话（30 字内）：原文里有明显的关键限制或猫腻（如只开放给部分用户、基准是自测、对比对象过时）；"
    "或和近 30 天已发快讯里某条有强关联（写明是哪件事）。没有就留空，不许凑。\n"
    "tags 给 1 到 3 个话题标签，不带 #，不含空格和标点，用机构名、模型名或方向（如 OpenAI、Claude、具身智能、开源模型、AI安全、论文）。\n"
)


def _tags(raw) -> list[str]:
    out = []
    for t in (raw if isinstance(raw, list) else str(raw or "").split()):
        t = re.sub(r"[\s#＃，,。.、:：;；!！?？()（）\[\]【】\"'“”/\\-]+", "", str(t))[:20]
        if t and t not in out:
            out.append(t)
    return out[:3]


def _recent(history: list[dict], now: datetime) -> list[str]:
    cut = (now - timedelta(days=30)).strftime("%Y-%m-%d")
    return [f"{h['date']} {h['line']}" for h in history if h.get("date", "") >= cut][-120:]


def grade_batches(items: list[dict], history: list[dict], now: datetime, llm: Callable[[str], dict], size: int = BATCH) -> None:
    recent = _recent(history, now)
    for b in range(0, len(items), size):
        chunk = items[b:b + size]
        payload = [{"id": f"c{n}", "org": i.get("org", ""), "source": i["source"], "published": i["published"][:10], "title": i["title"],
                    "content": (i.get("text") or i.get("summary") or "")[:TEXT_CHARS]} for n, i in enumerate(chunk)]
        prompt = (f"今天是 {now:%Y-%m-%d}。你是 AI 大模型与机器人（具身智能）快讯编辑，给候选逐条分档，并给 S/A 档写快讯。\n{GRADES}{STYLE}"
                  f"【近 30 天已发快讯】{json.dumps(recent, ensure_ascii=False)}\n【候选】{json.dumps(payload, ensure_ascii=False)}\n"
                  '严格输出 JSON：{"items":[{"id":"c0","grade":"S|A|X","event":"15字内这是什么事","line":"S/A 才写","note":"","tags":["OpenAI"],"why":"20字内分档理由"}]}，每个候选都要有一条。')
        got = {}
        try:
            got = {str(x.get("id")): x for x in (llm(prompt).get("items") or []) if isinstance(x, dict)}
        except Exception as exc:
            log.warning("分档失败：%s", exc)
        for n, it in enumerate(chunk):
            g = got.get(f"c{n}") or {}
            grade = str(g.get("grade") or "").upper()[:1]
            it.update(grade=grade if grade in "SAX" and grade else "?", event=str(g.get("event") or "")[:40],
                      line=str(g.get("line") or "").strip(), note=str(g.get("note") or "").strip(), tags=_tags(g.get("tags")), why=str(g.get("why") or "")[:60])


def compose(cands: list[dict], history: list[dict], now: datetime, llm: Callable[[str], dict]) -> list[dict]:
    """把当天 S/A 候选合并同一事件、按重要度排序、截到 8 条；只改写不合规的句子。"""
    if not cands:
        return []
    payload = [{"id": f"k{n}", "grade": i["grade"], "org": i.get("org", ""), "title": i["title"], "event": i.get("event", ""),
                "line": i["line"], "note": i.get("note", ""), "tags": i.get("tags", []), "official": not i.get("lead_only")} for n, i in enumerate(cands)]
    prompt = (f"今天是 {now:%Y-%m-%d}。下面是今天分到 S/A 档的快讯草稿。请：1) 同一件事的多条合并为一条（ids 列出全部）；"
              f"2) 按重要度排序，S 在前；3) 最多保留 {MAX_ITEMS} 条，A 档只留最强的少量，宁缺毋滥；4) official 为 false 且没有同事件官方条目的，删掉；"
              "5) 每条都要保留 tags（1 到 3 个）；line 和 note 只在违反写法时改写，其余原样保留。\n" + STYLE +
              f"【近 30 天已发快讯】{json.dumps(_recent(history, now), ensure_ascii=False)}\n【草稿】{json.dumps(payload, ensure_ascii=False)}\n"
              '严格输出 JSON：{"brief":[{"ids":["k0"],"grade":"S","line":"","note":"","tags":["OpenAI"]}]}')
    out = llm(prompt).get("brief") or []
    idx = {f"k{n}": i for n, i in enumerate(cands)}
    res = []
    for b in out[:MAX_ITEMS]:
        mem = [idx[k] for k in (b.get("ids") or []) if k in idx]
        off = [m for m in mem if not m.get("lead_only")]
        if not off:
            continue
        url = off[0].get("official_url") or off[0]["url"]
        res.append({"grade": str(b.get("grade") or off[0]["grade"])[:1], "line": str(b.get("line") or off[0]["line"]).strip(),
                    "note": str(b.get("note") or "").strip(), "url": url,
                    "tags": _tags(b.get("tags")) or off[0].get("tags") or _tags(off[0].get("org")) or ["AI"], "org": off[0].get("org", ""), "keys": [m["key"] for m in mem]})
    return res


def render_md(date: str, brief: list[dict]) -> str:
    if not brief:
        return f"{date} 快讯：今日轮空（没有 S/A 档内容）。"
    L = [f"{date} 快讯（{len(brief)} 条）"]
    for n, b in enumerate(brief, 1):
        L.append(f"{n}. [{b['grade']}] {b['line']} [原文]({b['url']}) " + " ".join("#" + t for t in b.get("tags", [])))
        if b["note"]:
            L.append(f"   {b['note']}")
    return "\n".join(L)


def render_tg(date: str, brief: list[dict], site_url: str = "") -> str:
    if not brief:
        return f"<b>{date} 快讯</b>\n今日轮空。"
    L = [f"<b>{date} 快讯</b>"]
    for n, b in enumerate(brief, 1):
        L.append(f"{n}. [{b['grade']}] {html.escape(b['line'])} <a href=\"{html.escape(b['url'], quote=True)}\">原文</a> " + " ".join("#" + html.escape(t) for t in b.get("tags", [])))
        if b["note"]:
            L.append(f"   <i>{html.escape(b['note'])}</i>")
    if site_url:
        L.append(f"\n<a href=\"{site_url}\">网站</a>")
    return "\n".join(L)


def headline(brief: list[dict], llm: Callable[[str], dict] | None = None) -> str:
    """快讯标题：像新闻标题一样点出今天最要紧的一两件事，不是把内容堆成标题。"""
    if not brief:
        return ""
    lines = [b["line"] for b in brief]
    h = ""
    if llm:
        try:
            prompt = ("下面是今天的 AI 快讯条目（按重要度排序）。写一个中文新闻标题，点出最重要的一到两件事，"
                      "22 个汉字以内，不加日期、不写“快讯”、不加句号、不夸张，事实以条目为准。\n"
                      + json.dumps(lines, ensure_ascii=False) + '\n严格输出 JSON：{"headline":""}')
            h = str(llm(prompt).get("headline") or "").strip()
        except Exception as exc:
            log.warning("标题生成失败：%s", exc)
    h = re.sub(r"[。．.!！\s]+$", "", re.sub(r"^\s*(AI\s*)?快讯[:：｜|]?\s*", "", h))
    if not h or len(h) > 30:
        h = ""
    return h
