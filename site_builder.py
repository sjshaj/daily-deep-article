"""把每日成稿写成 GitHub Pages 静态站点（docs/）。"""
import html, json, re
from pathlib import Path

DOCS = Path("docs")
SITE = "盲区通信"
BASE = "https://guji.dpdns.org/"
DESC = "无关热搜，每天只寄出一则认知盲区"
CSS = """:root{color-scheme:light dark}body{margin:0;font:17px/1.8 -apple-system,"PingFang SC","Noto Sans SC",sans-serif;background:#faf8f4;color:#222}
@media(prefers-color-scheme:dark){body{background:#151515;color:#ddd}a{color:#8ab4f8}.m{color:#999}}
main{max-width:680px;margin:0 auto;padding:28px 20px 60px}h1{font-size:1.5em;line-height:1.4}header a{text-decoration:none;color:inherit;font-weight:700}
.m{color:#777;font-size:.85em}ul{padding:0}li{margin:.8em 0;list-style:none}blockquote{margin:1em 0;padding-left:1em;border-left:3px solid #c9a96e;color:#666}"""


def _page(title: str, inner: str, root: str, path: str = "", desc: str = DESC) -> str:
    return (f'<!doctype html><html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">'
            f'<meta name="google-site-verification" content="obnjoAHvD_1hBw6oSc_TMYyZsF5TaL0fxFXZeg011oI">'
            f'<link rel="canonical" href="{BASE}{path}"><meta name="description" content="{html.escape(desc)}">'
            f'<title>{html.escape(title)}</title><style>{CSS}</style></head><body><main><header><a href="{root}">{SITE}</a></header>{inner}</main></body></html>\n')


def _body(tg_html: str) -> str:
    # tg_html 已由 sanitize_telegram_html 净化（仅 b/i/blockquote/a）；外链加 rel，段落化
    s = re.sub(r'<a href="', '<a rel="noopener nofollow" target="_blank" href="', tg_html)
    paras = [p for p in re.split(r"\n{2,}", s) if p.strip()]
    if paras and re.fullmatch(r"<b>[^<]*</b>", paras[0].strip()):
        paras = paras[1:]  # 标题已单独显示
    return "\n".join(f"<p>{p.replace(chr(10), '<br>')}</p>" for p in paras)


def _desc(p: dict) -> str:
    t = re.sub(r"<[^>]+>", "", p.get("html", ""))
    t = re.sub(r"\s+", " ", html.unescape(t)).strip()
    if t.startswith(p.get("title", "")):
        t = t[len(p.get("title", "")):].strip()
    return t[:110]


def publish(post: dict) -> None:
    """post: date, title, source_url, html（已净化）。同日重复发布会覆盖。"""
    (DOCS / "posts").mkdir(parents=True, exist_ok=True)
    (DOCS / "p").mkdir(parents=True, exist_ok=True)
    (DOCS / ".nojekyll").write_text("")
    (DOCS / "posts" / f"{post['date']}.json").write_text(json.dumps(post, ensure_ascii=False, indent=1) + "\n", "utf-8")
    rebuild()


def rebuild() -> None:
    posts = []
    for f in sorted((DOCS / "posts").glob("*.json"), reverse=True):
        try:
            posts.append(json.loads(f.read_text("utf-8")))
        except Exception:
            continue
    for p in posts:
        src = p.get("source_url", "")
        src_html = f'<p class="m">信源：<a rel="noopener nofollow" target="_blank" href="{html.escape(src)}">{html.escape(src)}</a></p>' if src.startswith("http") else ""
        inner = f'<p class="m">{html.escape(p["date"])}</p><h1>{html.escape(p["title"])}</h1>{_body(p["html"])}{src_html}'
        (DOCS / "p" / f"{p['date']}.html").write_text(_page(f"{p['title']} · {SITE}", inner, "../", f"p/{p['date']}.html", _desc(p)), "utf-8")
    items = "".join(f'<li><span class="m">{html.escape(p["date"])}</span><br><a href="p/{html.escape(p["date"])}.html">{html.escape(p["title"])}</a></li>' for p in posts)
    lst = f"<ul>{items}</ul>" if posts else '<p class="m">还没有文章。</p>'
    (DOCS / "index.html").write_text(_page(SITE, f'<h1>{SITE}</h1><p class="m">{DESC}</p>{lst}', "./"), "utf-8")
    urls = [(BASE, posts[0]["date"] if posts else None)] + [(f"{BASE}p/{p['date']}.html", p["date"]) for p in posts]
    sm = "".join(f"<url><loc>{u}</loc>" + (f"<lastmod>{d}</lastmod>" if d else "") + "</url>" for u, d in urls)
    (DOCS / "sitemap.xml").write_text(f'<?xml version="1.0" encoding="UTF-8"?><urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">{sm}</urlset>\n', "utf-8")
    (DOCS / "robots.txt").write_text(f"User-agent: *\nAllow: /\nSitemap: {BASE}sitemap.xml\n", "utf-8")


if __name__ == "__main__":
    DOCS.mkdir(exist_ok=True)
    (DOCS / "posts").mkdir(exist_ok=True)
    (DOCS / ".nojekyll").write_text("")
    rebuild()
