"""每日快讯（极简版，用户 2026-12-23 定稿）：S/A/淘汰三档，每天最多 5 条，每条一句大白话事实 + 官方原文链接，备注选填。"""
from __future__ import annotations

import html
import json
import logging
import re
from datetime import datetime, timedelta
from typing import Callable

log = logging.getLogger(__name__)
BATCH, TEXT_CHARS, MAX_ITEMS = 20, 1200, 5

ROBOT_RE = re.compile(r"机器人|具身|人形|humanoid|robot|Optimus|Figure|Unitree|宇树|Boston Dynamics|1X|Agility|lerobot|VLA", re.I)

GRADES = (
    "【分档】栏目只收两条线：AI 大模型（模型、训练推理、开源权重、API 与价格、模型安全事件）和物理机器人/具身智能（机器人模型、真机能力、量产与部署、关键硬件）。与这两条线无关的（AI 商业融资八卦、金融市场、人物特写、政策评论、泛 AI 应用）一律 X。只分三档：\n"
    "S：头部实验室（OpenAI、Anthropic、Google/DeepMind、Meta、xAI、Mistral、DeepSeek、Qwen、智谱、Kimi、MiniMax、字节 Seed、阶跃、NVIDIA）发布新模型、新版本或新代号一律 S；架构/训练/推理重大突破；重要开源权重；定价或 API 大改；影响大量用户的模型安全漏洞或事故；机器人领域的新一代机器人模型、真机能力代际提升、大规模量产或部署。\n"
    "A：必须有硬证据之一：开源权重或代码、真机数据或演示视频、独立第三方评测、官方公告中的具体数字。只有观点、只有增量改进的普通论文、没有数据的演示，一律 X。\n"
    "X（淘汰）：营销、客户案例、招聘、活动、常规小更新、没有实质新变化的内容、和近 30 天已发快讯是同一件事且没有新信息的。\n"
)
STYLE = (
    "【写法】line 只写一句中文大白话事实，40 到 90 字：谁、干了什么、最硬的 1 到 2 个数字或变化，数字后用括号注明口径（官方自测 / 论文实验 / 官方公告）。"
    "只用正文里出现的事实和数字，没有数字就不写数字，不猜不补。禁止营销形容词（重磅、颠覆、里程碑、全面领先、炸裂、震撼等），"
    "禁止比喻，禁止“不是……而是……”，禁止“值得关注”“仍待观察”“可能对……构成压力”“意味着”这类空话。\n"
    "explain 每条 S/A 都必须写，60 到 120 字大白话，给没听过这件事的读者看：先一句说清这是什么（公司、产品、模型或项目是干什么的），"
    "再说具体发生了什么、怎么做到的或有什么用；只用正文里的事实，不重复 line 的原句，同样禁止空话和营销词。\n"
    "note 默认留空字符串。只有两种情况才写一句人话（30 字内）：原文里有明显的关键限制或猫腻（如只开放给部分用户、基准是自测、对比对象过时）；"
    "或和近 30 天已发快讯里某条有强关联（写明是哪件事）。没有就留空，不许凑。\n"
    "tags 给 1 到 3 个话题标签，不带 #，不含空格和标点，用机构名、模型名或方向（如 OpenAI、Claude、具身智能、开源模型、AI安全、论文）。\n"
)


def track_of(it: dict) -> str:
    text = " ".join([str(it.get("title") or ""), str(it.get("event") or "")] + (it.get("tags") or []))
    return "robot" if ROBOT_RE.search(text) else "llm"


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
                  '严格输出 JSON：{"items":[{"id":"c0","grade":"S|A|X","event":"15字内这是什么事","line":"S/A 才写","explain":"S/A 才写","note":"","tags":["OpenAI"],"why":"20字内分档理由"}]}，每个候选都要有一条。')
        got = {}
        try:
            got = {str(x.get("id")): x for x in (llm(prompt).get("items") or []) if isinstance(x, dict)}
        except Exception as exc:
            log.warning("分档失败：%s", exc)
        for n, it in enumerate(chunk):
            g = got.get(f"c{n}") or {}
            grade = str(g.get("grade") or "").upper()[:1]
            it.update(grade=grade if grade in "SAX" and grade else "?", event=str(g.get("event") or "")[:40],
                      line=str(g.get("line") or "").strip(), explain=str(g.get("explain") or "").strip(), note=str(g.get("note") or "").strip(), tags=_tags(g.get("tags")), why=str(g.get("why") or "")[:60])


def compose(cands: list[dict], history: list[dict], now: datetime, llm: Callable[[str], dict]) -> list[dict]:
    """把当天 S/A 候选合并同一事件、按重要度排序、截到 5 条；只改写不合规的句子。"""
    if not cands:
        return []
    payload = [{"id": f"k{n}", "grade": i["grade"], "track": track_of(i), "org": i.get("org", ""), "title": i["title"], "event": i.get("event", ""),
                "line": i["line"], "explain": i.get("explain", ""), "note": i.get("note", ""), "tags": i.get("tags", []), "official": not i.get("lead_only")} for n, i in enumerate(cands)]
    prompt = (f"今天是 {now:%Y-%m-%d}。下面是今天分到 S/A 档的快讯草稿。请：1) 同一件事的多条合并为一条（ids 列出全部）；"
              f"2) 按重要度排序，S 在前；3) 最多保留 {MAX_ITEMS} 条：S 全部保留并排在前；A 只补到 {MAX_ITEMS} 条为止，宁缺毋滥；若当天有机器人方向的 S/A，至少保留 1 条机器人；"
              "4) official 为 false 的条目：S 档保留（line 里写明消息来源，如“据彭博社”）；A 档若没有同事件的 official 条目就删掉；"
              "5) 每条都要保留 tags（1 到 3 个）；每条都要有 explain（草稿里缺的就补写）；line、explain 和 note 只在违反写法时改写，其余原样保留。\n" + STYLE +
              f"【近 30 天已发快讯】{json.dumps(_recent(history, now), ensure_ascii=False)}\n【草稿】{json.dumps(payload, ensure_ascii=False)}\n"
              '严格输出 JSON：{"brief":[{"ids":["k0"],"grade":"S","line":"","explain":"","note":"","tags":["OpenAI"]}]}')
    out = llm(prompt).get("brief") or []
    idx = {f"k{n}": i for n, i in enumerate(cands)}
    res = []
    for b in out[:MAX_ITEMS]:
        mem = [idx[k] for k in (b.get("ids") or []) if k in idx]
        off = [m for m in mem if not m.get("lead_only")]
        if off:
            target = off[0]
        else:
            s_mems = [m for m in mem if m.get("grade") == "S"]
            if not s_mems:
                continue
            target = s_mems[0]
        url = target.get("official_url") or target["url"]
        res.append({"grade": str(b.get("grade") or target["grade"])[:1], "line": str(b.get("line") or target["line"]).strip(),
                    "explain": str(b.get("explain") or target.get("explain") or "").strip(),
                    "note": str(b.get("note") or "").strip(), "url": url,
                    "tags": _tags(b.get("tags")) or target.get("tags") or _tags(target.get("org")) or ["AI"], "org": target.get("org", ""), "keys": [m["key"] for m in mem]})
    return res


def render_md(date: str, brief: list[dict]) -> str:
    if not brief:
        return f"{date} 快讯：今日轮空（没有 S/A 档内容）。"
    L = [f"{date} 快讯（{len(brief)} 条）"]
    for n, b in enumerate(brief, 1):
        L.append(f"{n}. [{b['grade']}] {b['line']} [原文]({b['url']}) " + " ".join("#" + t for t in b.get("tags", [])))
        if b.get("explain"):
            L.append(f"   {b['explain']}")
        if b["note"]:
            L.append(f"   {b['note']}")
    return "\n".join(L)


def render_tg(date: str, brief: list[dict], site_url: str = "") -> str:
    if not brief:
        return f"<b>{date} 快讯</b>\n今日轮空。"
    L = [f"<b>{date} 快讯</b>"]
    for n, b in enumerate(brief, 1):
        L.append(f"{n}. [{b['grade']}] {html.escape(b['line'])} <a href=\"{html.escape(b['url'], quote=True)}\">原文</a> " + " ".join("#" + html.escape(t) for t in b.get("tags", [])))
        if b.get("explain"):
            L.append(f"   <i>{html.escape(b['explain'])}</i>")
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
