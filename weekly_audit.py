"""每周漏报审计：拿 HN / Techmeme 上一周 AI 头部讨论对照台账，区分源没抓到 / 规则误过滤 / 初筛淘汰，重要漏报开 GitHub Issue 并私聊通知。"""
import json, logging, os, re
from datetime import datetime, timedelta, timezone

import requests

import recall
from main import call_gemini_json, genai, send_private, _bigrams

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
log = logging.getLogger("weekly_audit")
REPO = os.environ.get("GITHUB_REPOSITORY", "sjshaj/daily-deep-article")


def similar(a: str, b: str) -> float:
    x, y = _bigrams(a.lower()), _bigrams(b.lower())
    return len(x & y) / max(1, min(len(x), len(y)))


def main():
    now = datetime.now(timezone.utc)
    reg = recall.load_registry()
    ledger = recall.load_ledger()
    hist = json.load(open("history.json", encoding="utf-8"))
    ext_srcs = [dict(s, days_back=7, min_points=max(300, s.get("min_points", 0))) for s in reg["sources"] if s["tier"] == "aggregator"]
    raw, _ = recall.fetch_all({"sources": ext_srcs}, now)
    ext = [i for v in raw.values() for i in v if (recall._iso(i["published"]) or now) >= now - timedelta(days=7)]
    ext.sort(key=lambda i: -(i.get("points") or 0))
    by_canon = {r["canonical"]: r for r in ledger.values()}
    rows = []
    for e in ext[:60]:
        r = by_canon.get(e["canonical"])
        if not r:
            best = max(ledger.values(), key=lambda x: similar(x["title"], e["title"]), default=None)
            r = best if best and similar(best["title"], e["title"]) >= 0.6 else None
        if r and r.get("status") in ("published", "deferred"):
            continue
        kind = "源没抓到" if not r else {"filtered": "规则误过滤", "rejected": "初筛淘汰", "expired": "候补过期"}.get(r.get("status"), r.get("status"))
        rows.append({"title": e["title"], "url": e["url"], "points": e.get("points"), "kind": kind, "ledger_reason": (r or {}).get("reason", ""),
                     "ledger_source": (r or {}).get("source", "")})
    if not rows:
        return log.info("本周无漏报候选")
    client = genai.Client()
    res = call_gemini_json(client, (
        "你在审计一个每天只写一篇 AI/机器人深度短文的栏目。下面是过去一周外部头部讨论里、栏目台账没有写也没有列为候补的条目，以及它在台账里的去向。"
        "请判断哪些是栏目本应覆盖的重大进展（新模型发布、架构/训练/推理突破、重要开源、定价/API 重大变更、关键 Agent 能力、重大安全或行业事件、高价值论文），"
        "对每个重大漏报给出修正建议：若是“源没抓到”，给出应加入注册表的官方信源（机构、页面或 RSS 地址）；若是“规则误过滤”，指出要放宽哪条规则；若是“初筛淘汰”，说明评分哪里偏了。"
        f"栏目近 30 天已发：{json.dumps([h['title'] for h in hist[-30:]], ensure_ascii=False)}\n候选：{json.dumps(rows, ensure_ascii=False)}\n"
        '严格输出 JSON：{"misses":[{"title":"","url":"","kind":"源没抓到/规则误过滤/初筛淘汰/候补过期","why_important":"","fix":""}]}，不重要的不要列。'),
        temp=0.2, max_tokens=8192, thinking_budget=0)
    misses = [m for m in (res.get("misses") or []) if isinstance(m, dict)]
    os.makedirs("audit", exist_ok=True)
    md = [f"# 每周漏报审计 {now:%Y-%m-%d}", "", f"外部头部讨论 {len(ext)} 条，未覆盖 {len(rows)} 条，判定重大漏报 {len(misses)} 条。", ""]
    md += [f"- 【{m.get('kind')}】[{m.get('title')}]({m.get('url')})：{m.get('why_important')}。修正：{m.get('fix')}" for m in misses]
    md += ["", "## 全部未覆盖", ""] + [f"- {r['kind']} | {r['title']} | {r['points']} | {r['ledger_reason']}" for r in rows]
    path = f"audit/weekly-{now:%Y-%m-%d}.md"
    open(path, "w", encoding="utf-8").write("\n".join(md) + "\n")
    if misses:
        tok = os.environ.get("GITHUB_TOKEN", "")
        body = "\n".join(md[:len(misses) + 4]) + f"\n\n完整报告：{path}"
        try:
            r = requests.post(f"https://api.github.com/repos/{REPO}/issues", headers={"Authorization": f"Bearer {tok}", "Accept": "application/vnd.github+json"},
                              json={"title": f"漏报审计 {now:%Y-%m-%d}：{len(misses)} 条待修正", "body": body, "labels": ["audit"]}, timeout=20)
            log.info("Issue: %s %s", r.status_code, r.json().get("html_url", ""))
            link = r.json().get("html_url", "")
        except Exception as exc:
            link = ""
            log.warning("开 Issue 失败: %s", exc)
        send_private(f"盲区通信每周漏报审计：{len(misses)} 条重大漏报\n" + "\n".join(f"· {m.get('kind')}：{m.get('title')}" for m in misses[:8]) + (f"\n{link}" if link else ""))


if __name__ == "__main__":
    main()
