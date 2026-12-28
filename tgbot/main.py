"""盲区通信 Telegram 指令机器人（跑在 Wispbyte 上，长轮询）。

只响应 OWNER_ID 一个人。指令：
  /今日 或 /today        今天（或 /今日 2026-12-27）快讯的标题与链接
  /重跑 或 /rerun        强制重跑今日快讯（daily_article.yml, force=true）
  /补发 或 /repost  [日期] [平台]   补发某天到各平台（crosspost_one.yml，默认今天、platforms=all）
  /搜 或 /search 关键词   在已发快讯里按关键词找
  /状态 或 /status       最近几次 GitHub 运行结果
环境变量：TELEGRAM_BOT_TOKEN, OWNER_ID, GH_PAT（可选 REPO，默认 sjshaj/daily-deep-article）
"""
import json, os, sys, time, re, datetime, urllib.request, urllib.parse, urllib.error

TOKEN = os.environ["TELEGRAM_BOT_TOKEN"].strip()
OWNER = {s.strip() for s in os.environ.get("OWNER_ID", "").split(",") if s.strip()}
GH_PAT = os.environ.get("GH_PAT", "").strip()
REPO = os.environ.get("REPO", "sjshaj/daily-deep-article")
SITE = "https://sjshaj.github.io/daily-deep-article"
TG = f"https://api.telegram.org/bot{TOKEN}/"
CST = datetime.timezone(datetime.timedelta(hours=8))


def http(url, data=None, headers=None, method=None, timeout=40):
    h = {"User-Agent": "guji-tgbot"}
    h.update(headers or {})
    body = None
    if data is not None:
        body = json.dumps(data).encode()
        h["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=body, headers=h, method=method)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        raw = r.read()
        return r.status, (json.loads(raw) if raw[:1] in (b"{", b"[") else raw.decode("utf-8", "replace"))


def tg(method, **params):
    try:
        return http(TG + method, params, timeout=70)[1]
    except Exception as e:
        print("tg error", method, e, flush=True)
        return {}


def say(chat, text):
    for i in range(0, len(text), 3800):
        tg("sendMessage", chat_id=chat, text=text[i:i + 3800], disable_web_page_preview=True,
           reply_markup=KB)


def gh(path, data=None, method=None):
    if not GH_PAT:
        raise RuntimeError("没有配置 GH_PAT")
    return http(f"https://api.github.com/repos/{REPO}/{path}", data,
                {"Authorization": f"Bearer {GH_PAT}", "Accept": "application/vnd.github+json"}, method)


def today():
    return datetime.datetime.now(CST).strftime("%Y-%m-%d")


def get_post(date):
    try:
        return http(f"{SITE}/posts/{date}.json?t={int(time.time())}")[1]
    except urllib.error.HTTPError:
        return None


def cmd_today(arg):
    d = arg or today()
    p = get_post(d)
    if not isinstance(p, dict):
        return f"{d} 还没有快讯（可能还没跑，或当天轮空）。发 /重跑 可以强制跑一次。"
    return f"{p.get('title')}\n{SITE}/p/{d}.html"


def dispatch(wf, inputs):
    st, _ = gh(f"actions/workflows/{wf}/dispatches", {"ref": "main", "inputs": inputs}, "POST")
    return st == 204


def cmd_rerun(arg):
    ok = dispatch("daily_article.yml", {"force": "true"})
    return "已触发重跑今日快讯，大约 5–15 分钟出结果，可发 /状态 查看。" if ok else "触发失败。"


def cmd_repost(arg):
    parts = arg.split()
    d = next((x for x in parts if re.fullmatch(r"\d{4}-\d{2}-\d{2}", x)), today())
    plat = next((x for x in parts if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", x)), "all")
    if not isinstance(get_post(d), dict):
        return f"{d} 没有已发布的快讯，无法补发。"
    ok = dispatch("crosspost_one.yml", {"slug": d, "platforms": plat})
    return f"已触发补发 {d} → {plat}。" if ok else "触发失败。"


_index = {"t": 0, "items": []}


def load_index():
    if time.time() - _index["t"] < 600 and _index["items"]:
        return _index["items"]
    items = []
    try:
        _, xml = http(f"{SITE}/feed.xml?t={int(time.time())}")
        for m in re.finditer(r"<item>(.*?)</item>", xml, re.S):
            blk = m.group(1)
            t = re.search(r"<title>(.*?)</title>", blk, re.S)
            l = re.search(r"<link>(.*?)</link>", blk, re.S)
            dsc = re.search(r"<description>(.*?)</description>", blk, re.S)
            items.append({"title": re.sub(r"<!\[CDATA\[|\]\]>", "", t.group(1)) if t else "",
                          "link": l.group(1).strip() if l else "",
                          "text": re.sub(r"<[^>]+>|&[a-z#0-9]+;", " ", dsc.group(1)) if dsc else ""})
    except Exception as e:
        print("index error", e, flush=True)
    _index.update(t=time.time(), items=items)
    return items


def cmd_search(arg):
    if not arg:
        return "用法：/搜 关键词"
    keys = arg.lower().split()
    hits = [i for i in load_index() if all(k in (i["title"] + i["text"]).lower() for k in keys)]
    if not hits:
        return f"最近的快讯里没找到「{arg}」。"
    return "\n\n".join(f"{i['title']}\n{i['link']}" for i in hits[:8])


def cmd_status(arg):
    _, r = gh("actions/runs?per_page=5")
    out = []
    for run in r.get("workflow_runs", []):
        t = datetime.datetime.fromisoformat(run["created_at"].replace("Z", "+00:00")).astimezone(CST)
        out.append(f"{t:%m-%d %H:%M} {run['name'][:24]}：{run.get('conclusion') or run['status']}")
    return "\n".join(out) or "没有运行记录。"


BUTTONS = [["今日快讯", "运行状态"], ["重跑今天", "补发今天"], ["搜索旧文", "更新机器人"]]
BTN = {"今日快讯": "今日", "运行状态": "状态", "重跑今天": "重跑", "补发今天": "补发", "搜索旧文": "搜", "更新机器人": "更新"}
KB = {"keyboard": BUTTONS, "resize_keyboard": True, "is_persistent": True}
RAW = f"https://raw.githubusercontent.com/{REPO}/main/tgbot/main.py"


def cmd_update(arg):
    _, code = http(f"{RAW}?t={int(time.time())}")
    if not isinstance(code, str) or "def main()" not in code:
        return "下载新代码失败，没有更新。"
    compile(code, "main.py", "exec")
    open(os.path.abspath(__file__), "w", encoding="utf-8").write(code)
    _restart[0] = True
    return "已拉取最新代码，马上重启。"


_restart = [False]

HELP = ("盲区通信控制台\n/今日 [日期] 看当天快讯\n/重跑 强制重跑今天\n/补发 [日期] [平台] 默认今天、全部平台\n"
        "/搜 关键词 找旧文\n/状态 最近运行\n/更新 拉取最新代码并重启\n也可以直接点下方中文按钮。")
CMDS = {"今日": cmd_today, "today": cmd_today, "重跑": cmd_rerun, "rerun": cmd_rerun,
        "补发": cmd_repost, "repost": cmd_repost, "搜": cmd_search, "search": cmd_search,
        "状态": cmd_status, "status": cmd_status, "更新": cmd_update, "update": cmd_update}


def handle(msg):
    chat = msg["chat"]["id"]
    uid = str(msg.get("from", {}).get("id", ""))
    text = (msg.get("text") or "").strip()
    if not text:
        return
    if uid not in OWNER:
        print("ignored non-owner", uid, flush=True)
        return
    if text in BTN:
        name, arg = BTN[text], ""
    else:
        name, _, arg = text.lstrip("/").partition(" ")
        name = name.split("@")[0]
    fn = CMDS.get(name)
    if name == "搜" and not arg.strip():
        say(chat, "发送「搜 关键词」，例如：搜 宇树")
        return
    try:
        say(chat, fn(arg.strip()) if fn else HELP)
    except Exception as e:
        say(chat, f"出错了：{type(e).__name__} {e}")


def main():
    tg("deleteWebhook")
    tg("setMyCommands", commands=[
        {"command": "today", "description": "今日快讯"}, {"command": "rerun", "description": "重跑今天"},
        {"command": "repost", "description": "补发 [日期] [平台]"}, {"command": "search", "description": "搜旧文"},
        {"command": "status", "description": "最近运行"}, {"command": "update", "description": "更新机器人"}], scope={"type": "all_private_chats"})
    print("bot up, owners:", len(OWNER), flush=True)
    offset = 0
    while True:
        r = tg("getUpdates", offset=offset, timeout=50, allowed_updates=["message"])
        for u in r.get("result", []) if isinstance(r, dict) else []:
            offset = u["update_id"] + 1
            if "message" in u:
                handle(u["message"])
            if _restart[0]:
                tg("getUpdates", offset=offset, timeout=0)
                os.execv(sys.executable, [sys.executable, os.path.abspath(__file__)])
        if not r:
            time.sleep(5)


if __name__ == "__main__":
    main()
