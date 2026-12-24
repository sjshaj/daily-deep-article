"""回放 12-16..12-23：只跑召回+初筛+复评，不写作不发布。结果写 replay_report.md。"""
import json, logging, os, sys
from datetime import datetime, timedelta, timezone

import recall, screen
from main import call_gemini_json, genai, zhipu_json, batch_scorer, rerank_scorer

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
log = logging.getLogger("replay")
DAYS = [f"2026-12-{d}" for d in range(16, 24)]
WATCH = {"GPT-Ada / Voyager": r"Voyager|GPT-Ada", "Claude Opus/Sonnet 5.6": r"Opus 5\.6|Sonnet 5\.6", "π1": r"\bpi1\b|π\s*1|π₁|Expanding the Horizon",
         "Skydive": r"Skydive", "GPT-Live-1.2": r"GPT-Live-1\.2", "Gemini Live": r"Gemini Live", "GPT-6.2 Cyber": r"GPT.6\.2 Cyber",
         "Claude Conjectures": r"Conjectures", "Gemini Titanium": r"Titanium"}

import re


def main():
    os.makedirs("data", exist_ok=True)
    reg = recall.load_registry()
    for s in reg["sources"]:
        if s["type"] in ("hf_papers", "hn_algolia"):
            s["days_back"] = 16
    end = datetime.fromisoformat(DAYS[-1] + "T01:23:00+00:00")
    raw, health = recall.fetch_all(reg, end, deadline=240)
    log.info("抓取完成：%s", {k: len(v) for k, v in raw.items()})
    hist_all = json.load(open("history.json", encoding="utf-8"))
    history = [h for h in hist_all if h["date"] < DAYS[0]]
    ledger, cache = {}, {}
    client = genai.Client()
    llm = lambda p: call_gemini_json(client, p, temp=0.2, max_tokens=16384, thinking_budget=0)
    rep = ["# 回放报告 2026-12-16 至 12-23", "", "按每天 09:23 北京时间（01:23 UTC）的时点，只用当时已发布的条目重跑召回、初筛和复评；不写作，假定入选方案写作成功。", ""]
    rep += ["## 信源健康（以 12-23 为准）", "", "| 源 | 条数 | 最新 | 告警 |", "|---|---|---|---|"]
    for k, h in sorted(health.items()):
        rep.append(f"| {k} | {h['count']} | {h['newest'][:10]} | {('⚠ ' + (h['error'] or str(h['age_days']) + ' 天未更新')) if h['alert'] else ''} |")
    all_totals = []
    phase = os.environ.get("REPLAY_PHASE", "full")
    score_file = "data/replay_scores.json"
    if phase == "score":
        # 第一阶段：只用智谱给每天的新条目打分并缓存（新颖度对照真实已发历史），不调用 Gemini
        scores, seen_keys = {}, {}
        for d in DAYS:
            now = datetime.fromisoformat(d + "T01:23:00+00:00")
            real_hist = [h for h in hist_all if h["date"] < d]
            seen = {h["url"] for h in real_hist} | {u for h in real_hist for u in h.get("urls", [])}
            fresh, filtered, _ = recall.recall(reg, now, seen_keys, raw=raw, extra_seen=seen)
            for it in filtered:
                seen_keys[it["key"]] = it
            fresh = fresh[: screen.BATCH * screen.MAX_BATCHES]
            screen.fetch_texts(fresh, reg, cache)
            screen.score_batches(fresh, real_hist, now, batch_scorer(), size=screen.BATCH)
            for it in fresh:
                seen_keys[it["key"]] = it
                scores[it["key"]] = {k: it.get(k) for k in ("scores", "total", "category", "reason", "event", "text", "text_fallback", "official_url", "lead_only")}
                if scores[it["key"]]["text"]:
                    scores[it["key"]]["text"] = scores[it["key"]]["text"][:1500]
            log.info("%s：新条目 %d，打分失败 %d", d, len(fresh), sum(1 for i in fresh if not i.get("scores")))
            json.dump(scores, open(score_file, "w", encoding="utf-8"), ensure_ascii=False)
        print(f"智谱打分完成，共 {len(scores)} 条，已缓存 {score_file}")
        return
    if phase == "rerank":
        cached = json.load(open(score_file, encoding="utf-8"))
        def _from_cache(items, history, now, llm, size=0, fallback=None):
            for it in items:
                c = cached.get(it["key"])
                if c:
                    it.update({k: v for k, v in c.items() if v is not None})
                else:
                    it.update(scores=None, total=0.0, reason="未在第一阶段打分")
        screen.score_batches = _from_cache
        def _fetch_from_cache(items, reg, cache=None):
            for it in items:
                c = cached.get(it["key"]) or {}
                it.update(text=c.get("text") or it.get("summary", ""), text_fallback=c.get("text_fallback", True),
                          official_url=c.get("official_url"), lead_only=c.get("lead_only"))
        screen.fetch_texts = _fetch_from_cache
    for d in DAYS:
        now = datetime.fromisoformat(d + "T01:23:00+00:00")
        seen = {h["url"] for h in history} | {u for h in history for u in h.get("urls", [])}
        fresh, filtered, _ = recall.recall(reg, now, ledger, raw=raw, extra_seen=seen)
        out = screen.run(fresh, ledger, history, now, reg, rerank_scorer(llm), text_cache=cache, batch_llm=batch_scorer())
        used = set()
        if out["topics"]:
            t = out["topics"][0]
            used = {m["key"] for m in t["members"]}
            p = t["members"][0]
            history.append({"date": d, "title": p.get("event") or p["title"], "url": p["url"], "urls": [m["url"] for m in t["members"]]})
        screen.finalize(ledger, out.get("fresh", fresh), filtered, out.get("pool", []), used, now, d)
        all_totals += [i.get("total", 0) for i in out.get("fresh", [])]
        rep += ["", f"## {d}", "", f"新条目 {len(fresh)}，规则过滤 {len(filtered)}，正文回退摘要 {sum(1 for i in fresh if i.get('text_fallback'))}；**{out['decision']}**", ""]
        for n, t in enumerate(out["topics"], 1):
            rep.append(f"{n}. （{t['score']}）{t.get('focus', '')}：" + "；".join(f"[{m['title'][:60]}]({m['url']})" for m in t["members"]))
        rep += ["", "复评池（前 12 + 候补）：", "", "| 复评分 | 批次分 | 状态 | 标题 | 来源 |", "|---|---|---|---|---|"]
        for i in sorted(out.get("pool", []), key=lambda i: -float(i.get("final") or 0)):
            rep.append(f"| {i.get('final')} | {i.get('total')} | {ledger.get(i['key'], {}).get('status', '')} | {i['title'][:60]} | {i['source']} |")
        fl = [i for i in filtered]
        if fl:
            rep += ["", "规则过滤：" + "；".join(f"{i['title'][:40]}（{i['reason']}）" for i in fl[:40])]
        open("replay_report.md", "w", encoding="utf-8").write("\n".join(rep) + "\n")  # 每天落盘，中途失败也有前几天结果
    rep += ["", "## 重点事件去向", "", "| 事件 | 来源 | 首次入库 | 批次分 | 复评分 | 最终状态 |", "|---|---|---|---|---|---|"]
    for name, pat in WATCH.items():
        hits = [r for r in ledger.values() if re.search(pat, r["title"], re.I)]
        if not hits:
            rep.append(f"| {name} | 未召回 | | | | |")
        for r in hits[:3]:
            rep.append(f"| {name} | {r['source']} | {r.get('first_seen', '')[:10]} | {r.get('total', '')} | {r.get('final', '')} | {r.get('status')}：{str(r.get('reason', ''))[:50]} |")
    import statistics
    if all_totals:
        q = sorted(all_totals)
        rep += ["", f"批次分分布：{len(q)} 条，中位数 {statistics.median(q):.2f}，90 分位 {q[int(len(q) * .9)]:.2f}，≥3.2 有 {sum(1 for x in q if x >= 3.2)} 条，≥3.8 有 {sum(1 for x in q if x >= 3.8)} 条。"]
    rep += ["", "## 回放入选清单", ""] + [f"- {h['date']} {h['title']} {h['url']}" for h in history if h["date"] >= DAYS[0]]
    open("replay_report.md", "w", encoding="utf-8").write("\n".join(rep) + "\n")
    os.makedirs("data", exist_ok=True)
    recall.save_ledger(ledger, end, path=recall.Path("data/replay_ledger.jsonl"))
    print("\n".join(rep))


if __name__ == "__main__":
    main()
