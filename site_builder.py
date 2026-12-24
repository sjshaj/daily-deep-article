"""把每日成稿写成 GitHub Pages 静态站点（docs/）。"""
import html, json, re
from urllib.parse import quote
from pathlib import Path

DOCS = Path("docs")
SITE = "盲区通信"
BASE = "https://guji.dpdns.org/"
DESC = "无关热搜，每天只寄出一则认知盲区"
TG_URL = "https://t.me/guji_ai_daily"
KIT_FORM_ACTION = "https://app.kit.com/forms/10378076/subscriptions"  # Kit 免费版邮件订阅表单
INDEXNOW_KEY = "37cc9103d1eb5e680c48c08055acfee1"  # 公开验证用，不是密钥；文件在 docs/<key>.txt
CSS = """:root{--bg:#f6f3ec;--text:#18181b;--muted:#6b6860;--accent:#b8741e;--border:rgba(24,24,27,.12);--hover:rgba(184,116,30,.05)}
@media(prefers-color-scheme:dark){:root{--bg:#0e0f12;--text:#ece7dc;--muted:#8c887f;--accent:#d99b38;--border:rgba(236,231,220,.12);--hover:rgba(217,155,56,.06)}}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--text);font-family:-apple-system,BlinkMacSystemFont,"PingFang SC","Noto Sans CJK SC",sans-serif;line-height:1.75;-webkit-font-smoothing:antialiased}
.c{max-width:640px;margin:0 auto;padding:56px 24px 80px}
.serif{font-family:"Songti SC","STSong","Noto Serif CJK SC",Georgia,serif}.mono{font-family:ui-monospace,SFMono-Regular,Menlo,monospace}
.mh{padding-bottom:24px;margin-bottom:32px;border-bottom:1px solid var(--border)}
.eb{font-size:11px;letter-spacing:.14em;text-transform:uppercase;color:var(--accent);margin-bottom:10px}
.av{display:block;width:64px;height:64px;border-radius:50%;margin-bottom:16px}
.mh h1{margin:0 0 8px;font-size:30px;font-weight:700;letter-spacing:.04em}.tl{margin:0;font-size:14px;color:var(--muted)}
.il{list-style:none;padding:0;margin:0}.ii{border-bottom:1px solid var(--border)}
.lk{display:block;padding:20px 8px;margin:0 -8px;text-decoration:none;color:inherit;border-radius:6px;transition:background .15s ease}
.lk:hover,.lk:active{background:var(--hover)}.lk:hover .it,.lk:active .it{color:var(--accent)}
.dt{display:block;font-size:12px;color:var(--muted);margin-bottom:6px;letter-spacing:.04em}
.it{display:block;font-size:19px;font-weight:600;line-height:1.45;color:var(--text)}
.empty{color:var(--muted)}
.sub{color:var(--accent);text-decoration:none}.sub:hover{text-decoration:underline}
.back{display:inline-block;font-size:13px;color:var(--muted);text-decoration:none;margin-bottom:36px}.back:hover{color:var(--accent)}
.ah{padding-bottom:20px;margin-bottom:28px;border-bottom:1px solid var(--border)}
.ah h1{margin:6px 0 0;font-size:26px;font-weight:700;line-height:1.45;letter-spacing:.02em}
article{line-height:1.8;font-size:17px}article p{margin:0 0 1.25em}
article a,.src a{color:var(--accent);text-decoration:underline;text-decoration-thickness:1px;text-underline-offset:3px;word-break:break-all}
blockquote{margin:1.4em 0;padding-left:1em;border-left:2px solid var(--accent);color:var(--muted)}
.tags{margin:28px 0 0;display:flex;flex-wrap:wrap;gap:8px}.tag{font-size:13px;color:var(--accent);text-decoration:none;border:1px solid var(--border);border-radius:999px;padding:2px 10px}.tag:hover{background:var(--hover)}
ol.brief{padding-left:1.4em;margin:0}ol.brief li{margin:0 0 1.1em;padding-left:.2em}ol.brief li::marker{color:var(--accent);font-weight:600}.note{display:block;margin-top:.3em;font-size:14px;color:var(--muted);font-style:italic}
.sf{display:flex;gap:8px;margin:14px 0 0;flex-wrap:wrap}.sf input{flex:1;min-width:180px;padding:9px 12px;font-size:15px;border:1px solid var(--border);border-radius:8px;background:transparent;color:var(--text)}.sf button{padding:9px 16px;font-size:15px;border:0;border-radius:8px;background:var(--accent);color:#fff;cursor:pointer}.sfh{font-size:13px;color:var(--muted);margin:6px 0 0}
.src{margin-top:36px;padding-top:16px;border-top:1px solid var(--border);font-size:13px;color:var(--muted)}"""



def _subform() -> str:
    return (f'<form class="sf" action="{KIT_FORM_ACTION}" method="post" target="_blank">'
            '<input type="email" name="email_address" placeholder="你的邮箱" aria-label="邮箱" required>'
            '<button type="submit">邮件订阅</button></form><p class="sfh">每天一封快讯，随时可退订。</p>')


def _page(title: str, inner: str, path: str = "", desc: str = DESC, ld: dict = None) -> str:
    return (f'<!doctype html><html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">'
            f'<meta name="google-site-verification" content="obnjoAHvD_1hBw6oSc_TMYyZsF5TaL0fxFXZeg011oI">'
            f'<link rel="canonical" href="{BASE}{path}"><link rel="alternate" type="application/rss+xml" title="{SITE}" href="{BASE}feed.xml"><meta name="description" content="{html.escape(desc)}">'
            f'<meta name="theme-color" content="#f6f3ec" media="(prefers-color-scheme: light)"><meta name="theme-color" content="#0e0f12" media="(prefers-color-scheme: dark)">'
            f'<link rel="icon" href="{BASE}favicon.ico" sizes="any"><link rel="icon" type="image/png" href="{BASE}avatar.png"><link rel="apple-touch-icon" href="{BASE}apple-touch-icon.png">'
            f'<meta property="og:image" content="{BASE}avatar.png"><meta name="twitter:card" content="summary">'
            f'<meta property="og:site_name" content="{SITE}"><meta property="og:title" content="{html.escape(title)}"><meta property="og:url" content="{BASE}{path}">'
            + (f'<script type="application/ld+json">{json.dumps({"@context": "https://schema.org", "@type": "WebSite", "name": SITE, "alternateName": "BLINDSPOT DISPATCH", "url": BASE, "image": BASE + "avatar.png"}, ensure_ascii=False)}</script>' if not path else '')
            + ('<script type="application/ld+json">' + json.dumps(ld, ensure_ascii=False).replace("</", "<\\/") + '</script>' if ld else '')
            + f'<title>{html.escape(title)}</title><style>{CSS}</style></head><body><main class="c">{inner}</main></body></html>\n')


_TAGLINE = re.compile(r"(?:#[\w\u4e00-\u9fff]+\s*)+")


def _tags(p: dict) -> list:
    tags = p.get("tags") or re.findall(r"#[\w\u4e00-\u9fff]+", next((x for x in reversed(re.split(r"\n{2,}", p.get("html", ""))) if _TAGLINE.fullmatch(x.strip())), ""))
    return [t for t in dict.fromkeys(tags) if t.startswith("#") and len(t) > 1]


def _tag_file(t: str) -> str:
    return re.sub(r"[^\w\u4e00-\u9fff]", "", t.lstrip("#"))


def _chips(tags: list, prefix: str) -> str:
    if not tags:
        return ""
    return '<div class="tags">' + "".join(f'<a class="tag mono" href="{prefix}t/{quote(_tag_file(t))}.html">{html.escape(t)}</a>' for t in tags) + "</div>"


def _body(tg_html: str) -> str:
    # 统一走 render：快讯渲染为有序列表，长文为段落；标签在页面底部单独显示
    import render
    return render.to_site_html(render.parse(tg_html))


def _desc(p: dict) -> str:
    t = re.sub(r"<[^>]+>", "", p.get("html", ""))
    t = re.sub(r"\s+", " ", html.unescape(t)).strip()
    if t.startswith(p.get("title", "")):
        t = t[len(p.get("title", "")):].strip()
    return t[:110]


def publish(post: dict) -> str:
    """post: date, title, source_url, html（已净化）。同日重复发布会覆盖。"""
    (DOCS / "posts").mkdir(parents=True, exist_ok=True)
    (DOCS / "p").mkdir(parents=True, exist_ok=True)
    (DOCS / ".nojekyll").write_text("")
    if 'slug' not in post and (DOCS / "posts" / f"{post['date']}.json").exists():
        n = 2
        while (DOCS / "posts" / f"{post['date']}-{n}.json").exists():
            n += 1
        post['slug'] = f"{post['date']}-{n}"
    (DOCS / "posts" / f"{post.get('slug', post['date'])}.json").write_text(json.dumps(post, ensure_ascii=False, indent=1) + "\n", "utf-8")
    rebuild()
    return post.get('slug', post['date'])


def _iso(p: dict) -> str:
    """把 "Sun 2026-12-20 9:24 AM CST (UTC+08:00)" 之类转成 ISO 8601；认不出就只用日期。"""
    t = str(p.get("time", ""))
    m = re.search(r"(\d{4}-\d{2}-\d{2})[ T](\d{1,2}):(\d{2})(?::\d{2})?\s*(AM|PM)?", t)
    if not m:
        return p["date"]
    h = int(m.group(2)) % 12 + (12 if m.group(4) == "PM" else 0) if m.group(4) else int(m.group(2))
    z = re.search(r"([+-]\d{2}:?\d{2})\)?\s*$", t)
    tz = z.group(1) if z else "+08:00"
    if ":" not in tz:
        tz = tz[:3] + ":" + tz[3:]
    return f"{m.group(1)}T{h:02d}:{m.group(3)}:00{tz}"


def _article_ld(p: dict) -> dict:
    """文章结构化数据：标题、发布时间、作者、信源，方便搜索引擎和 AI 识别。"""
    url = f"{BASE}p/{p.get('slug', p['date'])}.html"
    org = {"@type": "Organization", "name": SITE, "url": BASE, "logo": {"@type": "ImageObject", "url": BASE + "avatar.png"}}
    ld = {"@context": "https://schema.org", "@type": "NewsArticle", "headline": p["title"][:110],
          "datePublished": _iso(p), "dateModified": _iso(p),
          "inLanguage": "zh-CN", "url": url, "mainEntityOfPage": url, "description": _desc(p),
          "author": org, "publisher": org, "isPartOf": {"@type": "WebSite", "name": SITE, "url": BASE}}
    if _tags(p):
        ld["keywords"] = ",".join(t.lstrip("#") for t in _tags(p))
    if str(p.get("source_url", "")).startswith("http"):
        ld["isBasedOn"] = p["source_url"]
    return ld


def _rfc822(p: dict) -> str:
    from datetime import datetime
    iso = _iso(p)
    try:
        d = datetime.fromisoformat(iso if "T" in iso else iso + "T09:00:00+08:00")
    except ValueError:
        return ""
    return d.strftime("%a, %d %b %Y %H:%M:%S %z")


def _feed(posts: list) -> str:
    """RSS 2.0，最近 20 篇，全文。"""
    items = []
    for p in posts[:20]:
        url = f"{BASE}p/{p.get('slug', p['date'])}.html"
        cats = "".join(f"<category>{html.escape(t.lstrip('#'))}</category>" for t in _tags(p))
        body = (_body(p["html"]) + f'<p>原文：<a href="{url}">{url}</a> · 每日更新：<a href="{TG_URL}">Telegram 频道</a></p>').replace("]]>", "]]]]><![CDATA[>")
        items.append(f"<item><title>{html.escape(p['title'])}</title><link>{url}</link><guid isPermaLink=\"true\">{url}</guid>"
                     f"<pubDate>{_rfc822(p)}</pubDate>{cats}<description><![CDATA[{body}]]></description></item>")
    last = _rfc822(posts[0]) if posts else ""
    return (f'<?xml version="1.0" encoding="UTF-8"?><rss version="2.0" xmlns:atom="http://www.w3.org/2005/Atom"><channel>'
            f'<title>{SITE}</title><link>{BASE}</link><description>{html.escape(DESC)}</description><language>zh-CN</language><image><url>{BASE}avatar.png</url><title>{SITE}</title><link>{BASE}</link></image>'
            f'<atom:link href="{BASE}feed.xml" rel="self" type="application/rss+xml"/><atom:link href="https://pubsubhubbub.appspot.com/" rel="hub"/><lastBuildDate>{last}</lastBuildDate>'
            + "".join(items) + "</channel></rss>\n")


def rebuild() -> None:
    posts = []
    for f in sorted((DOCS / "posts").glob("*.json"), reverse=True):
        try:
            posts.append(json.loads(f.read_text("utf-8")))
        except Exception:
            continue
    for p in posts:
        src = p.get("source_url", "")
        src_html = f'<p class="src">信源：<a rel="noopener nofollow" target="_blank" href="{html.escape(src)}">{html.escape(src)}</a></p>' if src.startswith("http") else ""
        inner = (f'<a class="back mono" href="../">← 返回{SITE}</a>'
                 f'<header class="ah"><time class="dt mono" datetime="{_iso(p)}">{html.escape(p["date"])}</time><h1 class="serif">{html.escape(p["title"])}</h1></header>'
                 f'<article>{_body(p["html"])}</article>{_chips(_tags(p), "../")}{src_html}'
                 f'<p class="src">订阅：<a rel="noopener" target="_blank" href="{TG_URL}">Telegram 频道</a> · <a href="../feed.xml">RSS</a></p>{_subform()}')
        (DOCS / "p" / f"{p.get('slug', p['date'])}.html").write_text(_page(f"{p['title']} · {SITE}", inner, f"p/{p.get('slug', p['date'])}.html", _desc(p), _article_ld(p)), "utf-8")
    items = "".join(f'<li class="ii"><a class="lk" href="p/{html.escape(p.get("slug", p["date"]))}.html"><span class="dt mono">{html.escape(p["date"])}</span><span class="it serif">{html.escape(p["title"])}</span></a></li>' for p in posts)
    lst = f'<ul class="il">{items}</ul>' if posts else '<p class="empty">还没有文章。</p>'
    # 标签页：每个 #标签 一页，列出带这个标签的文章
    tdir = DOCS / "t"
    tdir.mkdir(parents=True, exist_ok=True)
    for f in tdir.glob("*.html"):
        f.unlink()
    by_tag = {}
    for p in posts:
        for t in _tags(p):
            by_tag.setdefault(t, []).append(p)
    for t, ps in by_tag.items():
        li = "".join(f'<li class="ii"><a class="lk" href="../p/{html.escape(x.get("slug", x["date"]))}.html"><span class="dt mono">{html.escape(x["date"])}</span><span class="it serif">{html.escape(x["title"])}</span></a></li>' for x in ps)
        inner = (f'<a class="back mono" href="../">← 返回{SITE}</a><header class="ah"><span class="dt mono">{len(ps)} 篇</span><h1 class="serif">{html.escape(t)}</h1></header><ul class="il">{li}</ul>')
        (tdir / f"{_tag_file(t)}.html").write_text(_page(f"{t} · {SITE}", inner, f"t/{quote(_tag_file(t))}.html", f"{SITE}里标记为 {t} 的文章"), "utf-8")
    head = f'<header class="mh"><img class="av" src="avatar.png" width="64" height="64" alt="{SITE}"><div class="eb mono">BLINDSPOT DISPATCH</div><h1 class="serif">{SITE}</h1><p class="tl">{DESC}</p><p class="tl"><a class="sub" href="{TG_URL}" rel="noopener" target="_blank">Telegram 频道</a> · <a class="sub" href="feed.xml">RSS</a></p>{_subform()}</header>'
    (DOCS / "index.html").write_text(_page(SITE, head + lst), "utf-8")
    urls = [(BASE, posts[0]["date"] if posts else None)] + [(f"{BASE}p/{p.get('slug', p['date'])}.html", p["date"]) for p in posts] + [(f"{BASE}t/{quote(_tag_file(t))}.html", ps[0]["date"]) for t, ps in by_tag.items()]
    sm = "".join(f"<url><loc>{u}</loc>" + (f"<lastmod>{d}</lastmod>" if d else "") + "</url>" for u, d in urls)
    (DOCS / "sitemap.xml").write_text(f'<?xml version="1.0" encoding="UTF-8"?><urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">{sm}</urlset>\n', "utf-8")
    (DOCS / "feed.xml").write_text(_feed(posts), "utf-8")
    (DOCS / f"{INDEXNOW_KEY}.txt").write_text(INDEXNOW_KEY, "utf-8")
    (DOCS / "robots.txt").write_text(f"User-agent: *\nAllow: /\nSitemap: {BASE}sitemap.xml\n", "utf-8")


if __name__ == "__main__":
    DOCS.mkdir(exist_ok=True)
    (DOCS / "posts").mkdir(exist_ok=True)
    (DOCS / ".nojekyll").write_text("")
    rebuild()
