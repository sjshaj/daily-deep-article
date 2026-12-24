"""把已发布文章在各平台上的标题从 OLD 改为 NEW（就地修改，不重发）。"""
import os, requests, logging
logging.basicConfig(level=logging.INFO, format="%(message)s")
log = logging.getLogger()
OLD, NEW = os.environ["OLD"].strip(), os.environ["NEW"].strip()
T = (5.0, 30.0)


def wp():
    tok, site = os.environ.get("WP_TOKEN", ""), os.environ.get("WP_SITE", "")
    if not tok:
        return
    h = {"Authorization": f"Bearer {tok}"}
    posts = requests.get(f"https://public-api.wordpress.com/rest/v1.1/sites/{site}/posts", params={"number": 50, "fields": "ID,title"}, headers=h, timeout=T).json().get("posts", [])
    for p in posts:
        if p["title"].strip() == OLD:
            r = requests.post(f"https://public-api.wordpress.com/rest/v1.1/sites/{site}/posts/{p['ID']}", headers=h, data={"title": NEW}, timeout=T)
            log.info("WordPress %s %d", p["ID"], r.status_code)


def mataroa():
    key = os.environ.get("MATAROA_API_KEY", "")
    if not key:
        return
    h = {"Authorization": f"Bearer {key}"}
    for p in requests.get("https://mataroa.blog/api/posts/", headers=h, timeout=T).json().get("post_list", []):
        if p.get("title", "").strip() == OLD:
            r = requests.patch(f"https://mataroa.blog/api/posts/{p['slug']}/", headers=h, json={"title": NEW}, timeout=T)
            log.info("Mataroa %s %d %s", p["slug"], r.status_code, r.text[:120])


def github():
    tok, repo = os.environ.get("GITHUB_TOKEN", ""), os.environ.get("GITHUB_REPOSITORY", "")
    if not tok:
        return
    o, n = repo.split("/")
    g = lambda q, v: requests.post("https://api.github.com/graphql", headers={"Authorization": f"Bearer {tok}"}, json={"query": q, "variables": v}, timeout=T).json()
    d = g("query($o:String!,$n:String!){repository(owner:$o,name:$n){discussions(first:50){nodes{id number title}}}}", {"o": o, "n": n})
    for x in d["data"]["repository"]["discussions"]["nodes"]:
        if x["title"].strip() == OLD:
            r = g("mutation($i:ID!,$t:String!){updateDiscussion(input:{discussionId:$i,title:$t}){discussion{number}}}", {"i": x["id"], "t": NEW})
            log.info("GitHub #%s %s", x["number"], r.get("errors") or "ok")


def notion():
    tok, parent = os.environ.get("NOTION_TOKEN", ""), os.environ.get("NOTION_PARENT_ID", "")
    if not tok:
        return
    h = {"Authorization": f"Bearer {tok}", "Notion-Version": "2022-06-28"}
    for k in requests.get(f"https://api.notion.com/v1/blocks/{parent}/children?page_size=100", headers=h, timeout=T).json().get("results", []):
        if k.get("type") == "child_page" and k["child_page"]["title"].strip() == OLD:
            r = requests.patch(f"https://api.notion.com/v1/pages/{k['id']}", headers=h, json={"properties": {"title": {"title": [{"text": {"content": NEW}}]}}}, timeout=T)
            log.info("Notion %s %d", k["id"], r.status_code)


def devto():
    key = os.environ.get("DEVTO_API_KEY", "")
    if not key:
        return
    h = {"api-key": key, "Accept": "application/vnd.forem.api-v1+json", "User-Agent": "Mozilla/5.0 guji-sync"}
    for a in requests.get("https://dev.to/api/articles/me/published?per_page=50", headers=h, timeout=T).json():
        if a.get("title", "").strip() == OLD:
            r = requests.put(f"https://dev.to/api/articles/{a['id']}", headers=h, json={"article": {"title": NEW[:128]}}, timeout=T)
            log.info("dev.to %s %d", a["id"], r.status_code)


for f in (wp, mataroa, github, notion, devto):
    try:
        f()
    except Exception as exc:
        log.info("%s 失败 %s", f.__name__, exc)
