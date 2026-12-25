"""统一排版：Telegram HTML -> 文档结构 -> 各平台格式。

所有同步平台都只从 parse() 的结构出发渲染，不再各自用正则硬转。
新增平台时只写一个 to_xxx 渲染器，并在 test_render.py 里加一条校验。
"""
import html as _h
import re

TG = "https://t.me/guji_ai_daily"
_TAGS_RE = re.compile(r"((?:\s*#[\w\u4e00-\u9fff]+)+)\s*$")
_GRADE_RE = re.compile(r"^\[[A-Z]\]\s*")  # 内部信源等级，如 [S]，读者不需要


def _inline(frag: str) -> list:
    """一段内联 HTML -> [(kind, text, extra)]，kind 为 text/bold/italic/link。"""
    segs, pos = [], 0
    pat = re.compile(r'<a [^>]*href="([^"]+)"[^>]*>(.*?)</a>|<b>(.*?)</b>|<i>(.*?)</i>', re.S)
    clean = lambda t: _h.unescape(re.sub(r"<[^>]+>", "", t))
    for m in pat.finditer(frag):
        if m.start() > pos:
            segs.append(("text", clean(frag[pos:m.start()]), None))
        if m.group(1) is not None:
            segs.append(("link", clean(m.group(2)), _h.unescape(m.group(1))))
        elif m.group(3) is not None:
            segs.append(("bold", clean(m.group(3)), None))
        else:
            segs.append(("italic", clean(m.group(4)), None))
        pos = m.end()
    if pos < len(frag):
        segs.append(("text", clean(frag[pos:]), None))
    return [s for s in segs if s[1]]


def parse(html_text: str) -> dict:
    """返回 {"blocks": [...], "tags": [...]}。
    block: {"type": "item", "segs", "tags", "notes"} 编号快讯条目
           {"type": "para", "segs"} 普通段落
           {"type": "quote", "segs"} 引用
    """
    s = re.sub(r"^\s*<b>[^<]*</b>\s*", "", html_text.strip())  # 标题已作为文章标题，不重复
    doc_tags = []
    tm = _TAGS_RE.search(s)
    if tm and "\n" in s[: tm.start()] and not re.search(r"^\d+\.", s.splitlines()[-1].strip()):
        doc_tags = tm.group(1).split()
        s = s[: tm.start()]
    blocks = []
    parts = re.split(r"(<blockquote[^>]*>.*?</blockquote>)", s, flags=re.S)
    for part in parts:
        qm = re.match(r"<blockquote[^>]*>(.*?)</blockquote>$", part, flags=re.S)
        if qm:
            blocks.append({"type": "quote", "segs": _inline(qm.group(1).strip())})
            continue
        para_buf = []
        def flush():
            if para_buf:
                txt = "\n".join(para_buf).strip()
                if txt:
                    blocks.append({"type": "para", "segs": _inline(txt)})
                para_buf.clear()
        for raw in part.split("\n"):
            line = raw.strip()
            if not line:
                flush()
                continue
            m = re.match(r"^(\d+)\.\s*(.*)$", line)
            if m:
                flush()
                body = _GRADE_RE.sub("", m.group(2))
                it = _TAGS_RE.search(body)
                tags = it.group(1).split() if it else []
                body = body[: it.start()] if it else body
                blocks.append({"type": "item", "segs": _inline(body.strip()), "tags": tags, "notes": []})
                continue
            nm = re.match(r"^<i>(.*)</i>$", line, flags=re.S)
            if nm and not para_buf and blocks and blocks[-1]["type"] == "item":
                blocks[-1]["notes"].append(_h.unescape(re.sub(r"<[^>]+>", "", nm.group(1))).strip())
                continue
            para_buf.append(line)
        flush()
    return {"blocks": blocks, "tags": doc_tags}


# ---------- 渲染器 ----------

def _md_inline(segs) -> str:
    out = []
    for k, t, x in segs:
        t2 = t.replace("*", "\\*").replace("[", "\\[").replace("]", "\\]")
        out.append(f"[{t2}]({x})" if k == "link" else f"**{t2}**" if k == "bold" else f"*{t2}*" if k == "italic" else t2)
    return "".join(out)


def to_markdown(doc: dict, url: str) -> str:
    out, in_list, n = [], False, 0
    for b in doc["blocks"]:
        if b["type"] == "item":
            n += 1
            line = f"{n}. {_md_inline(b['segs'])}"
            if b["tags"]:
                line += "  " + " ".join(f"`{t}`" for t in b["tags"])
            for note in b["notes"]:
                line += f"\n\n    *{note}*"
            out.append(line)
            in_list = True
            continue
        if in_list:
            in_list = False
        if b["type"] == "quote":
            out.append("\n".join("> " + l for l in _md_inline(b["segs"]).splitlines()))
        else:
            out.append(_md_inline(b["segs"]))
    body = "\n\n".join(out)
    if doc["tags"]:
        body += "\n\n" + " ".join(f"`{t}`" for t in doc["tags"])
    return body + f"\n\n---\n\n原文：[{url}]({url})　·　每日更新：[Telegram 频道]({TG})"


def _plurk_inline(segs) -> str:
    out = []
    for k, t, x in segs:
        if k == "link":
            out.append(f" {x} ({t}) ")
        elif k == "bold":
            out.append(f"**{t}**")
        else:
            out.append(t)
    return re.sub(r"[ \t]+", " ", "".join(out)).strip()


def to_plurk(doc: dict, title: str, url: str, limit: int = 360) -> tuple:
    """Plurk：主噗＝粗体标题+网页链接；每条快讯一条回应（编号、原文链接、话题、备注），各自 ≤360 字。"""
    main = f"**{title}**\n{url} (网页版)  每日更新：{TG} (Telegram)"
    if len(main) > limit:
        main = f"**{title[:limit - len(url) - 20]}**\n{url} (网页版)"
    resps, n = [], 0
    for b in doc["blocks"]:
        if b["type"] != "item":
            continue
        n += 1
        tail = (" " + " ".join("#" + t.lstrip("#") for t in b["tags"])) if b["tags"] else ""
        notes = "".join(f"\n（{note}）" for note in b["notes"])
        body = f"{n}. {_plurk_inline(b['segs'])}"
        extra = tail + notes
        if len(body) + len(extra) > limit:
            extra = tail if len(body) + len(tail) <= limit else ""
            if len(body) + len(extra) > limit:
                body = body[: limit - len(extra) - 1] + "…"
        resps.append("\n".join(l.rstrip() for l in (body + extra).splitlines()).strip())
    return main, resps


def _html_inline(segs) -> str:
    e = lambda t: _h.escape(t, quote=False).replace("\n", "<br>")
    out = []
    for k, t, x in segs:
        if k == "link":
            out.append(f'<a href="{_h.escape(x)}">{e(t)}</a>')
        elif k == "bold":
            out.append(f"<strong>{e(t)}</strong>")
        elif k == "italic":
            out.append(f"<em>{e(t)}</em>")
        else:
            out.append(e(t))
    return "".join(out)


def to_html(doc: dict, url: str) -> str:
    out, ol = [], []
    def close_ol():
        if ol:
            out.append("<ol>" + "".join(ol) + "</ol>")
            ol.clear()
    for b in doc["blocks"]:
        if b["type"] == "item":
            li = _html_inline(b["segs"])
            if b["tags"]:
                li += ' <small style="color:#888">' + _h.escape(" ".join(b["tags"])) + "</small>"
            for note in b["notes"]:
                li += f'<br><em style="color:#666">{_h.escape(note)}</em>'
            ol.append(f"<li>{li}</li>")
            continue
        close_ol()
        tag = "blockquote" if b["type"] == "quote" else "p"
        out.append(f"<{tag}>{_html_inline(b['segs'])}</{tag}>")
    close_ol()
    if doc["tags"]:
        out.append('<p><small style="color:#888">' + _h.escape(" ".join(doc["tags"])) + "</small></p>")
    out.append(f'<hr><p>原文：<a href="{_h.escape(url)}">{_h.escape(url)}</a>　·　每日更新：<a href="{TG}">Telegram 频道</a></p>')
    return "".join(out)


def _rt(t: str, **ann) -> dict:
    d = {"type": "text", "text": {"content": t[:2000]}}
    if ann:
        d["annotations"] = ann
    return d


def _notion_rich(segs) -> list:
    out = []
    for k, t, x in segs:
        if k == "link":
            out.append({"type": "text", "text": {"content": t[:2000], "link": {"url": x}}})
        elif k == "bold":
            out.append(_rt(t, bold=True))
        elif k == "italic":
            out.append(_rt(t, italic=True))
        else:
            out.append(_rt(t))
    return out[:100]


def to_notion(doc: dict, url: str) -> list:
    blocks = []
    for b in doc["blocks"]:
        if b["type"] == "item":
            rich = _notion_rich(b["segs"])
            if b["tags"]:
                rich.append(_rt("  " + " ".join(b["tags"]), color="gray"))
            blk = {"object": "block", "type": "numbered_list_item", "numbered_list_item": {"rich_text": rich[:100]}}
            if b["notes"]:
                blk["numbered_list_item"]["children"] = [
                    {"object": "block", "type": "paragraph", "paragraph": {"rich_text": [_rt(n, italic=True, color="gray")]}}
                    for n in b["notes"]]
            blocks.append(blk)
        else:
            typ = "quote" if b["type"] == "quote" else "paragraph"
            blocks.append({"object": "block", "type": typ, typ: {"rich_text": _notion_rich(b["segs"])}})
    if doc["tags"]:
        blocks.append({"object": "block", "type": "paragraph", "paragraph": {"rich_text": [_rt(" ".join(doc["tags"]), color="gray")]}})
    blocks.append({"object": "block", "type": "divider", "divider": {}})
    blocks.append({"object": "block", "type": "paragraph", "paragraph": {"rich_text": [
        _rt("原文："), {"type": "text", "text": {"content": url, "link": {"url": url}}},
        _rt("　·　每日更新："), {"type": "text", "text": {"content": "Telegram 频道", "link": {"url": TG}}}]}})
    return blocks[:100]


def _tgraph_inline(segs) -> list:
    out = []
    for k, t, x in segs:
        if k == "link":
            out.append({"tag": "a", "attrs": {"href": x}, "children": [t]})
        elif k == "bold":
            out.append({"tag": "strong", "children": [t]})
        elif k == "italic":
            out.append({"tag": "em", "children": [t]})
        else:
            out.append(t)
    return out


def to_telegraph(doc: dict, url: str) -> list:
    nodes, ol = [], []
    def close_ol():
        if ol:
            nodes.append({"tag": "ol", "children": list(ol)})
            ol.clear()
    for b in doc["blocks"]:
        if b["type"] == "item":
            kids = _tgraph_inline(b["segs"])
            if b["tags"]:
                kids.append(" " + " ".join(b["tags"]))
            for n in b["notes"]:
                kids += [{"tag": "br"}, {"tag": "em", "children": [n]}]
            ol.append({"tag": "li", "children": kids})
            continue
        close_ol()
        nodes.append({"tag": "blockquote" if b["type"] == "quote" else "p", "children": _tgraph_inline(b["segs"])})
    close_ol()
    nodes.append({"tag": "hr"})
    nodes.append({"tag": "p", "children": ["原文：", {"tag": "a", "attrs": {"href": url}, "children": [url]},
                                           "　·　每日更新：", {"tag": "a", "attrs": {"href": TG}, "children": ["Telegram 频道"]}]})
    return nodes


def to_plain(doc: dict, limit: int = 280) -> str:
    """短摘要：快讯取前几条标题式正文，长文取首段。"""
    items = [b for b in doc["blocks"] if b["type"] == "item"]
    if items:
        txt = "；".join("".join(t for k, t, _ in b["segs"] if k != "link").strip("。 ") for b in items[:3])
    else:
        first = next((b for b in doc["blocks"] if b["type"] == "para"), None)
        txt = "".join(t for _, t, _ in first["segs"]) if first else ""
    txt = re.sub(r"\s+", " ", txt).strip()
    return txt if len(txt) <= limit else txt[: limit - 1] + "…"


def validate(html_text: str, url: str = "https://guji.dpdns.org/p/x.html") -> list:
    """发布前自检，返回问题列表；空列表表示各平台排版都合格。"""
    import json
    probs = []
    try:
        doc = parse(html_text)
        md, ht, no = to_markdown(doc, url), to_html(doc, url), to_notion(doc, url)
        tg = json.dumps(to_telegraph(doc, url), ensure_ascii=False)
    except Exception as exc:
        return [f"渲染异常 {exc}"]
    if not doc["blocks"]:
        probs.append("解析为空")
    n_src = len(re.findall(r"(?m)^\s*\d+\.\s", html_text))
    if sum(b["type"] == "item" for b in doc["blocks"]) != n_src:
        probs.append("条目数不一致")
    for link in set(re.findall(r'href="([^"]+)"', html_text)):
        link = _h.unescape(link)
        for name, out in (("markdown", md), ("html", _h.unescape(ht)), ("telegraph", tg)):
            if link not in out:
                probs.append(f"{name} 丢链接 {link}")
    for name, out in (("markdown", md), ("html", ht), ("telegraph", tg)):
        if "[S]" in out:
            probs.append(f"{name} 残留信源等级")
    if re.search(r"<(?!https?:)[a-z/][^>]*>", md):
        probs.append("markdown 残留 HTML")
    if re.search(r"(?<!\\)\*\S", re.sub(r"<[^>]+>", "", ht)):
        probs.append("html 残留星号")
    if len(no) > 100:
        probs.append("Notion 超 100 块")
    if n_src and not any(b["type"] == "numbered_list_item" for b in no):
        probs.append("Notion 无编号列表")
    return probs


def _tg_inline(segs) -> str:
    e = lambda t: _h.escape(t, quote=False)
    out = []
    for k, t, x in segs:
        if k == "link":
            out.append(f'<a href="{_h.escape(x)}">{e(t)}</a>')
        elif k == "bold":
            out.append(f"<b>{e(t)}</b>")
        elif k == "italic":
            out.append(f"<i>{e(t)}</i>")
        else:
            out.append(e(t))
    return "".join(out)


def to_telegram(doc: dict, title: str) -> str:
    """Telegram HTML（只用 b/i/a/blockquote）：条目间空一行，备注另起一行斜体，话题标签汇总到末尾一行。"""
    parts, tags, n = [f"<b>{_h.escape(title, quote=False)}</b>"], [], 0
    for b in doc["blocks"]:
        if b["type"] == "item":
            n += 1
            s = f"{n}. {_tg_inline(b['segs'])}"
            for note in b["notes"]:
                s += f"\n<i>{_h.escape(note, quote=False)}</i>"
            parts.append(s)
            tags += b["tags"]
        elif b["type"] == "quote":
            parts.append(f"<blockquote>{_tg_inline(b['segs'])}</blockquote>")
        else:
            parts.append(_tg_inline(b["segs"]))
    tags = list(dict.fromkeys(tags + doc["tags"]))
    if tags:
        parts.append(" ".join(tags))
    return "\n\n".join(parts)


def to_site_html(doc: dict) -> str:
    """网站正文：快讯用有序列表，备注灰色小字另起一行，条目标签不重复显示（页面底部已有标签区）。"""
    out, ol = [], []
    ext = lambda s: s.replace('<a href="', '<a rel="noopener nofollow" target="_blank" href="')
    def close_ol():
        if ol:
            out.append('<ol class="brief">' + "".join(ol) + "</ol>")
            ol.clear()
    for b in doc["blocks"]:
        if b["type"] == "item":
            li = ext(_html_inline(b["segs"]))
            for note in b["notes"]:
                li += f'<span class="note">{_h.escape(note)}</span>'
            ol.append(f"<li>{li}</li>")
            continue
        close_ol()
        tag = "blockquote" if b["type"] == "quote" else "p"
        out.append(f"<{tag}>{ext(_html_inline(b['segs']))}</{tag}>")
    close_ol()
    return "\n".join(out)
