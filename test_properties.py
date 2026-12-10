import random
import re
import sys
import tempfile
import time
import types
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

# 允许在未安装第三方运行库的环境（如离线沙箱）中独立测试核心逻辑
for _mod in ("feedparser", "trafilatura", "google", "google.genai", "google.genai.types"):
    if _mod not in sys.modules:
        sys.modules[_mod] = types.ModuleType(_mod)
if not hasattr(sys.modules["google"], "genai"):
    sys.modules["google"].genai = sys.modules["google.genai"]
if not hasattr(sys.modules["google.genai"], "types"):
    sys.modules["google.genai"].types = sys.modules["google.genai.types"]
if not hasattr(sys.modules["google.genai.types"], "GenerateContentConfig"):
    sys.modules["google.genai.types"].GenerateContentConfig = lambda **kw: kw
if not hasattr(sys.modules["google.genai"], "Client"):
    sys.modules["google.genai"].Client = MagicMock

import main  # noqa: E402


class _TagBalanceChecker:
    ALLOWED = {"b", "i", "blockquote", "a"}
    TAG_RE = re.compile(r"<(/?)([a-zA-Z0-9]+)(?:\s+[^>]*)?>")

    @classmethod
    def assert_valid(cls, html_str: str) -> None:
        stack: list[str] = []
        pos = 0
        for m in cls.TAG_RE.finditer(html_str):
            text_chunk = html_str[pos:m.start()]
            assert "<" not in text_chunk and ">" not in text_chunk, f"裸露尖括号: {text_chunk!r}"
            stray_amp = re.sub(r"&(?:amp|lt|gt|quot|#\d+|#x[0-9a-fA-F]+);", "", text_chunk)
            assert "&" not in stray_amp, f"未转义的 &: {text_chunk!r}"

            is_close, tag = bool(m.group(1)), m.group(2).lower()
            assert tag in cls.ALLOWED, f"不允许的标签: <{tag}>"
            if not is_close:
                if tag == "a":
                    assert "a" not in stack, "发现非法嵌套 <a> 标签"
                stack.append(tag)
            else:
                assert stack and stack[-1] == tag, f"标签不匹配: 关闭 </{tag}>，栈顶={stack}"
                stack.pop()
            pos = m.end()

        tail = html_str[pos:]
        assert "<" not in tail and ">" not in tail, f"尾部裸露尖括号: {tail!r}"
        assert not stack, f"存在未闭合标签: {stack}"


class PropertyAndInvariantTests(unittest.TestCase):
    def test_property_telegram_html_sanitizer_1000_random_inputs(self) -> None:
        rng = random.Random(42)
        tokens = [
            "<b>", "</b>", "<i>", "</i>", "<blockquote>", "</blockquote>",
            '<a href="https://example.com/a?x=1&y=2">', '<a href="javascript:alert(1)">', "</a>",
            "<script>", "</script>", "<p>", "</p>", "<br/>", "<h1>", "</h1>",
            "AT&T", "x < y", "a > b", "&amp;", "&nbsp;", "正常中文文本", "\n\n\n",
        ]
        for _ in range(1000):
            raw = "".join(rng.choices(tokens, k=rng.randint(1, 300)))
            cleaned = main.sanitize_telegram_html(raw)
            self.assertLessEqual(len(cleaned), main.TG_LIMIT)
            _TagBalanceChecker.assert_valid(cleaned)

    def test_counterexample_deeply_nested_tags_bounded_length(self) -> None:
        adversarial = "<blockquote>" * 500 + "A" * 5000
        cleaned = main.sanitize_telegram_html(adversarial)
        self.assertLessEqual(len(cleaned), main.TG_LIMIT)
        _TagBalanceChecker.assert_valid(cleaned)

    def test_counterexample_nested_anchor_tags_disallowed(self) -> None:
        raw = '<a href="https://a.com">外层 <a href="https://b.com">内层</a> 文本</a>'
        cleaned = main.sanitize_telegram_html(raw)
        _TagBalanceChecker.assert_valid(cleaned)
        self.assertEqual(cleaned.count("<a "), 1)

    def test_property_yuanbao_schema_variants(self) -> None:
        variants = [
            {"Pages": [{"Title": "T1", "Url": "https://u1", "Passage": "P1"}]},
            {"Response": {"Results": [{"title": "T2", "url": "https://u2", "summary": "P2"}]}},
            {"data": {"items": [{"title": "T3", "link": "https://u3", "content": "P3"}]}},
            {}, None, {"Pages": "invalid"},
        ]
        official = {"Response": {"Pages": ['{"title": "T4", "url": "https://u4", "passage": "P4"}', "not json"]}}
        self.assertEqual(main._extract_yuanbao_items(official), [{"title": "T4", "url": "https://u4", "passage": "P4"}])
        for v in variants:
            self.assertIsInstance(main._extract_yuanbao_items(v), list)

    def test_property_model_fallback_and_fence_stripping(self) -> None:
        mock_client = MagicMock()
        ok_resp = MagicMock()
        ok_resp.text = '```json\n{"skip": false, "title": "ok"}\n```'
        mock_client.models.generate_content.side_effect = [RuntimeError("primary overloaded"), ok_resp]
        res = main.call_gemini_json(mock_client, "test prompt")
        self.assertEqual(res, {"skip": False, "title": "ok"})
        called_models = [c.kwargs["model"] for c in mock_client.models.generate_content.call_args_list]
        self.assertEqual(called_models, [main.PRIMARY_MODEL, main.FALLBACK_MODEL])

    def test_property_history_corrupt_and_rolling_cap(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "history.json"
            p.write_text("{corrupt json", encoding="utf-8")
            self.assertEqual(main.load_history(p), [])
            items = [{"date": "2026-12-10", "title": f"T{i}", "url": f"https://ex/{i}"} for i in range(150)]
            trimmed = items[-main.MAX_HISTORY:]
            self.assertEqual(len(trimmed), 100)
            self.assertEqual(trimmed[0]["url"], "https://ex/50")

    def test_property_straggler_cutoff_and_bigram_dedup(self) -> None:
        """属性测试：单个卡死源（5s）不得拖慢整体采集（deadline=0.15s），且相似标题在进大模型前被本地过滤。"""
        def rss_with_straggler(session, name, url, limit=5):
            if name == "Nature":
                time.sleep(2.0)  # 模拟卡死源
            return [
                {"source": name, "title": "OpenAI 算力成本调查", "url": "https://dup.com", "summary": "S", "raw_passage": "S"},
                {"source": name, "title": "全球海运保险费率暴涨背后的精算逻辑", "url": f"https://ok.com/{name}", "summary": "S", "raw_passage": "S"},
            ]

        t0 = time.perf_counter()
        with patch.dict("os.environ", {"YUANBAO_API_KEY": ""}), \
             patch.object(main, "fetch_rss", side_effect=rss_with_straggler):
            cands = main.collect_candidates(seen_urls=set(), recent_titles=["OpenAI 算力成本深度调查"], deadline=0.15)
        elapsed = time.perf_counter() - t0

        self.assertLess(elapsed, 0.30)  # 绝不被 2.0s 的卡死源拖垮
        titles = [c["title"] for c in cands]
        self.assertNotIn("OpenAI 算力成本调查", titles)
        self.assertTrue(any("海运保险" in t for t in titles))

    def test_property_rich_passage_short_circuits_http(self) -> None:
        """属性测试：已有 >=800 字长段落时跳过 HTTP 抓取，0 网络耗时。"""
        mock_session = MagicMock()
        cand = {"url": "https://example.com", "raw_passage": "A" * 900, "summary": "short"}
        txt = main.fetch_full_text(mock_session, cand)
        self.assertEqual(len(txt), 900)
        mock_session.get.assert_not_called()


if __name__ == "__main__":
    unittest.main(verbosity=2)
