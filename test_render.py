"""排版回归校验：对 docs/posts 里每一篇，检查各平台渲染结果。任何一条不过，发布前就失败。"""
import glob
import json
import re
import unittest

import render

URL = "https://guji.dpdns.org/p/x.html"


def _posts():
    for p in sorted(glob.glob("docs/posts/*.json")):
        d = json.load(open(p, encoding="utf-8"))
        yield p, d


class RenderTest(unittest.TestCase):
    def test_all_posts(self):
        n = 0
        for path, d in _posts():
            n += 1
            src = d["html"]
            doc = render.parse(src)
            src_links = set(re.findall(r'href="([^"]+)"', src))
            src_items = len(re.findall(r"(?m)^\s*\d+\.\s", src))
            with self.subTest(post=path):
                self.assertTrue(doc["blocks"], "解析为空")
                self.assertEqual(sum(b["type"] == "item" for b in doc["blocks"]), src_items, "条目数不一致")
                md = render.to_markdown(doc, URL)
                html = render.to_html(doc, URL)
                notion = render.to_notion(doc, URL)
                tg = json.dumps(render.to_telegraph(doc, URL), ensure_ascii=False)
                for name, out in (("markdown", md), ("html", html), ("telegraph", tg)):
                    self.assertNotIn("[S]", out, f"{name} 残留信源等级")
                    self.assertNotRegex(out, r"&(amp|lt|gt|quot);(amp|lt|gt);", f"{name} 双重转义")
                    for link in src_links:
                        self.assertIn(link.replace("&amp;", "&"), out.replace("&amp;", "&"), f"{name} 丢了链接 {link}")
                self.assertNotRegex(md, r"<(?!https?:)[a-z/][^>]*>", "markdown 残留 HTML 标签")
                self.assertNotRegex(re.sub(r"<[^>]+>", "", html), r"(?<![\\])\*\S", "html 残留 Markdown 星号")
                self.assertEqual(html.count("<ol>"), html.count("</ol>"))
                self.assertLessEqual(len(notion), 100, "Notion 超过 100 块")
                nj = json.dumps(notion, ensure_ascii=False)
                self.assertNotIn("<", re.sub(r'"url": "[^"]*"', "", nj).replace("\\u003c", ""), "Notion 残留 HTML")
                for blk in notion:
                    for r in blk.get(blk["type"], {}).get("rich_text", []):
                        self.assertLessEqual(len(r["text"]["content"]), 2000)
                if src_items:
                    self.assertTrue(any(b["type"] == "numbered_list_item" for b in notion), "Notion 没有编号列表")
                    self.assertIn("<ol>", html)
                    self.assertRegex(md, r"(?m)^1\. ")
                    for line in md.splitlines():
                        self.assertFalse(re.match(r"^\d+\..*\n\S", line), "")
                plain = render.to_plain(doc)
                self.assertTrue(plain and "<" not in plain and len(plain) <= 280)
        self.assertGreater(n, 0)



class PlurkTest(unittest.TestCase):
    def test_plurk_limits(self):
        for path, d in _posts():
            doc = render.parse(d["html"])
            main, resps = render.to_plurk(doc, d["title"], URL)
            self.assertLessEqual(len(main), 360, path)
            for r in resps:
                self.assertLessEqual(len(r), 360, path)
            self.assertEqual(len(resps), sum(1 for b in doc["blocks"] if b["type"] == "item"), path)

if __name__ == "__main__":
    unittest.main()


class ValidateTest(unittest.TestCase):
    def test_validate_all_posts_clean(self):
        for path, d in _posts():
            with self.subTest(post=path):
                self.assertEqual(render.validate(d["html"]), [])


class SiteTelegramTest(unittest.TestCase):
    def test_site_and_telegram(self):
        for path, d in _posts():
            doc = render.parse(d["html"])
            with self.subTest(post=path):
                site = render.to_site_html(doc)
                tg = render.to_telegram(doc, "T")
                self.assertNotIn("[S]", site + tg)
                self.assertNotRegex(re.sub(r"</?(b|i|a|blockquote)( [^>]*)?>", "", tg), r"<[a-z/]", "Telegram 用了不支持的标签")
                for link in set(re.findall(r'href="([^"]+)"', d["html"])):
                    self.assertIn(link, site)
                    self.assertIn(link, tg)
                if re.search(r"(?m)^\s*\d+\.\s", d["html"]):
                    self.assertIn('<ol class="brief">', site)
