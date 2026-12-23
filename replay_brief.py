"""回放每日快讯：12-16 至 12-23，每天 09:23 北京时间的时点重跑召回、硬过滤、分档和成稿，输出每天的快讯成品。"""
import json, logging, os
from datetime import datetime
import recall, screen, brief
from main import hollow_json

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
log = logging.getLogger("replay_brief")
DAYS = [f"2026-12-{d}" for d in range(16, 24)]


def main():
    os.makedirs("data", exist_ok=True)
    reg = recall.load_registry()
    for s in reg["sources"]:
        if s["type"] in ("hf_papers", "hn_algolia"):
            s["days_back"] = 16
    end = datetime.fromisoformat(DAYS[-1] + "T01:23:00+00:00")
    raw, health = recall.fetch_all(reg, end, deadline=240)
    hist_all = json.load(open("history.json", encoding="utf-8"))
    history = [{"date": h["date"], "line": h["title"]} for h in hist_all if h["date"] < DAYS[0]]
    seen = {h["url"] for h in hist_all if h["date"] < DAYS[0]} | {u for h in hist_all if h["date"] < DAYS[0] for u in h.get("urls", [])}
    ledger, cache, tot = {}, {}, {"new": 0, "filtered": 0, "S": 0, "A": 0, "X": 0, "?": 0, "out": 0}
    rep = ["# 每日快讯回放 2026-12-16 至 12-23", "", "每天 09:23 北京时间时点；模型 Hollow gpt-6.2-sol；分档 S/A/X，每天最多 8 条。", ""]
    for k, h in sorted(health.items()):
        if h["alert"]:
            rep.append(f"信源告警：{k} {h['error'] or str(h['age_days']) + ' 天未更新'}")
    for d in DAYS:
        now = datetime.fromisoformat(d + "T01:23:00+00:00")
        fresh, filtered, _ = recall.recall(reg, now, ledger, raw=raw, extra_seen=seen)
        screen.fetch_texts(fresh, reg, cache)
        brief.grade_batches(fresh, history, now, hollow_json)
        cands = [i for i in fresh if i["grade"] in ("S", "A") and i["line"]]
        try:
            out = brief.compose(cands, history, now, hollow_json)
        except Exception as exc:
            log.warning("%s 成稿失败：%s", d, exc)
            out = []
        used = {k for b in out for k in b["keys"]}
        for it in filtered:
            ledger[it["key"]] = {**{k: v for k, v in it.items() if k != "text"}, "status": "filtered"}
        for it in fresh:
            st = "brief" if it["key"] in used else ("dropped" if it["grade"] in ("S", "A") else "rejected")
            ledger[it["key"]] = {**{k: v for k, v in it.items() if k != "text"}, "status": st}
            tot[it["grade"] if it["grade"] in tot else "?"] += 1
        history += [{"date": d, "line": b["line"]} for b in out]
        tot["new"] += len(fresh); tot["filtered"] += len(filtered); tot["out"] += len(out)
        cnt = {g: sum(1 for i in fresh if i["grade"] == g) for g in "SAX?"}
        rep += ["", f"## {d}", f"新条目 {len(fresh)}，硬过滤 {len(filtered)}；分档 S {cnt['S']} / A {cnt['A']} / 淘汰 {cnt['X']}" + (f" / 未返回 {cnt['?']}" if cnt['?'] else "") + f"；快讯 {len(out)} 条", "", brief.render_md(d, out)]
        drop = [i for i in fresh if i["grade"] in ("S", "A") and i["key"] not in used]
        if drop:
            rep.append("S/A 未上榜：" + "；".join(f"[{i['grade']}] {i['title'][:50]}" for i in drop[:12]))
        open("replay_brief.md", "w", encoding="utf-8").write("\n".join(rep) + "\n")
    rep += ["", f"## 合计", f"新条目 {tot['new']}，硬过滤 {tot['filtered']}，S {tot['S']}，A {tot['A']}，淘汰 {tot['X']}，未返回 {tot['?']}；快讯共 {tot['out']} 条，总淘汰（硬过滤+X档+S/A未上榜）{tot['new'] + tot['filtered'] - tot['out']} 条。"]
    open("replay_brief.md", "w", encoding="utf-8").write("\n".join(rep) + "\n")
    recall.save_ledger(ledger, end, path=recall.Path("data/replay_brief_ledger.jsonl"))
    print("\n".join(rep))


if __name__ == "__main__":
    main()
