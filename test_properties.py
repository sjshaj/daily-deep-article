import json
import random
import re
import sys
import time
import types
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

for _mod in ("feedparser", "trafilatura", "google", "google.genai", "google.genai.types"):
    if _mod not in sys.modules:
        sys.modules[_mod] = types.ModuleType(_mod)
if not hasattr(sys.modules["google"], "genai"):
    sys.modules["google"].genai = sys.modules["google.genai"]
if not hasattr(sys.modules["google.genai"], "types"):
    sys.modules["google.genai"].types = sys.modules["google.genai.types"]
if not hasattr(sys.modules["google.genai.types"], "GenerateContentConfig"):
    sys.modules["google.genai.types"].GenerateContentConfig = lambda **kw: kw
if not hasattr(sys.modules["google.genai.types"], "ThinkingConfig"):
    sys.modules["google.genai.types"].ThinkingConfig = lambda **kw: kw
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
            assert "<" not in text_chunk and ">" not in text_chunk
            stray_amp = re.sub(r"&(?:amp|lt|gt|quot|#\d+|#x[0-9a-fA-F]+);", "", text_chunk)
            assert "&" not in stray_amp
            is_close, tag = bool(m.group(1)), m.group(2).lower()
            assert tag in cls.ALLOWED
            if not is_close:
                if tag == "a":
                    assert "a" not in stack
                stack.append(tag)
            else:
                assert stack and stack[-1] == tag
                stack.pop()
            pos = m.end()
        tail = html_str[pos:]
        assert "<" not in tail and ">" not in tail and not stack


class CognitiveEngineTests(unittest.TestCase):
    def test_tech_tree_json_valid_structure(self) -> None:
        data = json.loads(Path("tech_tree.json").read_text("utf-8"))
        self.assertEqual(len(data["pillars"]), 5)
        self.assertIsInstance(data["learned_concepts"], list)
        self.assertTrue(all(t.startswith("#") and " " not in t and "-" not in t for t in data["known_tags"]))

    def test_topic_regex_word_boundary_rejects_false_positives(self) -> None:
        """属性测试：36氪领域过滤不能被 email / said / Xiaomi 中的 'ai' 子串误触发。"""
        self.assertIsNone(main.TOPIC_RE.search("Xiaomi 宣布新款手机降价，said email"))
        self.assertIsNotNone(main.TOPIC_RE.search("Meta 发布全新 AI 世界模型架构"))
        self.assertIsNotNone(main.TOPIC_RE.search("宇树机器人灵巧手量产实测"))

    def test_url_whitelist_strips_hallucinated_links(self) -> None:
        """属性测试：不在材料白名单里的 <a href> 必须被剥离，保留纯文本，杜绝假链接。"""
        allowed = {"https://real.com/paper"}
        raw = '参考 <a href="https://real.com/paper">真论文</a> 和 <a href="https://fake.com/404">编造链接</a>。'
        cleaned = main.sanitize_telegram_html(raw, allowed_urls=allowed)
        _TagBalanceChecker.assert_valid(cleaned)
        self.assertIn('href="https://real.com/paper"', cleaned)
        self.assertNotIn("https://fake.com/404", cleaned)
        self.assertIn("编造链接", cleaned)

    def test_hashtag_normalization_prevents_telegram_truncation(self) -> None:
        self.assertEqual(main.normalize_tag("Boston-Dynamics"), "#Boston_Dynamics")
        self.assertEqual(main.normalize_tag("#Physical Intelligence"), "#Physical_Intelligence")
        self.assertEqual(main.normalize_tag("灵巧手!"), "#灵巧手")

    def test_telegram_html_sanitizer_1000_random_inputs(self) -> None:
        rng = random.Random(42)
        tokens = [
            "<b>", "</b>", "<i>", "</i>", "<blockquote>", "</blockquote>",
            '<a href="https://example.com/a?x=1&y=2">', '<a href="javascript:alert(1)">', "</a>",
            "<script>", "</script>", "<p>", "</p>", "<br/>", "AT&T", "x < y", "a > b", "&amp;", "正常中文", "\n\n",
        ]
        for _ in range(1000):
            raw = "".join(rng.choices(tokens, k=rng.randint(1, 300)))
            cleaned = main.sanitize_telegram_html(raw)
            self.assertLessEqual(len(cleaned), main.TG_LIMIT)
            _TagBalanceChecker.assert_valid(cleaned)

    def test_deeply_nested_tags_and_nested_anchor_counterexamples(self) -> None:
        cleaned1 = main.sanitize_telegram_html("<blockquote>" * 500 + "A" * 5000)
        self.assertLessEqual(len(cleaned1), main.TG_LIMIT)
        _TagBalanceChecker.assert_valid(cleaned1)

        cleaned2 = main.sanitize_telegram_html('<a href="https://a.com">外 <a href="https://b.com">内</a></a>')
        _TagBalanceChecker.assert_valid(cleaned2)
        self.assertEqual(cleaned2.count("<a "), 1)

    def test_model_fallback_on_empty_thinking_budget(self) -> None:
        mock_client = MagicMock()
        empty_resp, ok_resp = MagicMock(), MagicMock()
        empty_resp.text = ""
        ok_resp.text = '```json\n{"skip": true, "reason": "no news"}\n```'
        mock_client.models.generate_content.side_effect = [empty_resp, RuntimeError("503"), ok_resp]
        res = main.call_gemini_json(mock_client, "test")
        self.assertEqual(res, {"skip": True, "reason": "no news"})

    def test_same_day_idempotent_skip(self) -> None:
        """属性测试：当日已推送过且未传 FORCE_RUN 时，必须直接跳过不调用 Gemini。"""
        today = main.datetime.now(main.LOCAL_TZ).strftime("%Y-%m-%d")
        with patch.dict("os.environ", {"GEMINI_API_KEY": "k", "FORCE_RUN": "false"}), \
             patch.object(main, "load_json", return_value=[{"date": today, "title": "T", "url": "https://u"}]), \
             patch.object(main, "collect_candidates") as mock_collect:
            main.main()
            mock_collect.assert_not_called()

class TestPromoLinkFilter(unittest.TestCase):
    def test_blocked_paths(self):
        for u in ("https://openai.com/business/customer-stories/meesho-code-review-codex",
                  "https://x.com/customers/acme", "https://a.ai/case-studies/x",
                  "https://b.ai/customer-stories/y", "https://C.ai/Business/z"):
            self.assertTrue(main.is_promo_link(u), u)

    def test_allowed(self):
        for u in ("https://openai.com/index/introducing-gpt-6-3-astra",
                  "https://huggingface.co/blog/x", "https://arxiv.org/abs/2612.1"):
            self.assertFalse(main.is_promo_link(u), u)


class TestEvalRadar(unittest.TestCase):
    def test_extract_model_name(self):
        self.assertEqual(main.extract_model_name("Introducing GPT\u20116.3 Astra"), "GPT-6.3 Astra")
        self.assertEqual(main.extract_model_name("给 Agent 装上多线程大脑：DeepSeek-V4.1-Flash 的实战升级"), "DeepSeek-V4.1-Flash")
        self.assertEqual(main.extract_model_name("Claude Opus 5.5 refused"), "Claude Opus 5.5")
        self.assertEqual(main.extract_model_name("Qwen 新模型 Qwen3.5-Coder-32B"), "Qwen3.5-Coder-32B")
        self.assertEqual(main.extract_model_name("宇树开源 G1 解耦全身遥操作框架"), "")
        self.assertEqual(main.extract_model_name("ChatGPT Wallet"), "")

    def test_pick_radar_model_window(self):
        cands = [
            {"title": "Introducing GPT-6.3 Astra", "published": "2026-12-11"},
            {"title": "Introducing GPT-6.0 Old", "published": "2026-11-01"},
            {"title": "宇树新仓库", "published": "2026-12-15"},
        ]
        self.assertEqual(main.pick_radar_model(cands, [], today="2026-12-16"), "GPT-6.3 Astra")
        self.assertEqual(main.pick_radar_model(cands[1:], ["DeepSeek-V4.1-Flash 实战"], today="2026-12-16"), "DeepSeek-V4.1-Flash")
        self.assertEqual(main.pick_radar_model(cands[1:], ["机械臂"], today="2026-12-16"), "")
        mixed = [{"title": "How Gemini 4 is helping scientists", "published": "2026-12-15"},
                 {"title": "nvidia 新模型 Qwen4-35B-A3B-NVFP4", "published": "2026-12-14"},
                 {"title": "Introducing GPT-6.3 Astra", "published": "2026-12-11"}]
        self.assertEqual(main.pick_radar_model(mixed, [], today="2026-12-16"), "GPT-6.3 Astra")
        self.assertEqual(main.pick_radar_model(mixed[:2], [], today="2026-12-16"), "Qwen4-35B-A3B")
        self.assertEqual(main.clean_model_name("DeepSeek-V4.1-Flash-1214"), "DeepSeek-V4.1-Flash")

    def test_enrich_eval_query_marked(self):
        calls = []

        def fake_yb(session, q, key):
            calls.append(q)
            return [{"source": "元宝", "title": q, "url": f"https://e.com/{len(calls)}", "summary": "s", "raw_passage": "s"}]
        with patch.dict(main.os.environ, {"YUANBAO_API_KEY": "k"}), \
             patch.object(main, "fetch_yuanbao", side_effect=fake_yb), \
             patch.object(main, "fetch_full_text", return_value="x" * 500):
            texts, extra = main.enrich_selected([{"url": "https://a.com", "title": "t"}], ["核查词"], model_name="GPT-6.3 Astra")
        self.assertEqual(len(calls), 2)
        self.assertTrue(any("GPT-6.3 Astra" in q and "实测" in q for q in calls))
        kinds = {x["title"]: x.get("kind") for x in extra}
        self.assertEqual([k for t, k in kinds.items() if "GPT-6.3" in t], [main.EVAL_KIND])
        self.assertTrue(all(k is None for t, k in kinds.items() if "GPT-6.3" not in t))


class TestRound2Fixes(unittest.TestCase):
    def test_space_after_link_removed(self):
        out = main._sanitize_once('据<a href="https://a.com/x">综合评测</a> 显示，见 <a href="https://a.com/y">这里</a>。', {"https://a.com/x", "https://a.com/y"})
        self.assertIn("</a>显示", out)
        self.assertIn('见<a href="https://a.com/y">', out)
        out2 = main._sanitize_once('<a href="https://a.com/x">Vals AI</a> benchmark', {"https://a.com/x"})
        self.assertIn("</a> benchmark", out2)

    def test_radar_query_no_or(self):
        qs = []
        with patch.object(main, "fetch_yuanbao", side_effect=lambda s, q, k: qs.append(q) or []):
            main.fetch_eval_radar(None, "GPT-6.3 Astra", "k")
        self.assertEqual(qs, ["GPT-6.3 Astra 实测 盲测 翻车 基准测试"])
        self.assertNotIn(" OR ", qs[0])

    def test_prompt_no_tech_coordinate(self):
        src = Path(main.__file__).read_text("utf-8")
        self.assertNotIn("标明所属技术坐标", src)
        self.assertIn("未公布样本数", src)

    def test_gemini_overload_full_round_retry(self):
        calls = []

        def fake_round(*a, **k):
            calls.append(1)
            if len(calls) == 1:
                raise main._AllOverloaded(RuntimeError("503 UNAVAILABLE"))
            return {"ok": True}
        with patch.object(main, "_call_gemini_round", side_effect=fake_round), patch.object(main.time, "sleep") as sl:
            self.assertEqual(main.call_gemini_json(None, "p"), {"ok": True})
        self.assertEqual(len(calls), 2)
        sl.assert_called_once_with(main.OVERLOAD_ROUND_WAIT)

    def test_gemini_overload_twice_raises(self):
        with patch.object(main, "_call_gemini_round", side_effect=main._AllOverloaded(RuntimeError("503"))), patch.object(main.time, "sleep"):
            with self.assertRaises(RuntimeError):
                main.call_gemini_json(None, "p")

    def test_send_pending_polls_origin_only(self):
        import tempfile
        urls, sent = [], []

        class R:
            def __init__(self, c): self.status_code = c
        codes = iter([404, 200])
        with tempfile.TemporaryDirectory() as d:
            f = Path(d) / "tg.json"
            f.write_text(json.dumps({"html": "正文", "link": "\n\n网页版", "check_url": "https://sjshaj.github.io/daily-deep-article/p/x.html"}), "utf-8")
            with patch.object(main.requests, "get", side_effect=lambda u, **k: urls.append(u) or R(next(codes))), \
                 patch.object(main.time, "sleep"), patch.object(main, "send_telegram", side_effect=sent.append):
                main.send_pending(str(f))
            self.assertFalse(f.exists())
        self.assertEqual(len(urls), 2)
        self.assertTrue(all("github.io" in u and "guji" not in u for u in urls))
        self.assertEqual(sent, ["正文\n\n网页版"])

    def test_send_pending_timeout_drops_link(self):
        import tempfile
        sent = []
        with tempfile.TemporaryDirectory() as d:
            f = Path(d) / "tg.json"
            f.write_text(json.dumps({"html": "正文", "link": "\n\n网页版", "check_url": "https://sjshaj.github.io/x"}), "utf-8")
            with patch.object(main, "wait_for_pages", return_value=False), patch.object(main.time, "sleep"), \
                 patch.object(main, "send_telegram", side_effect=sent.append):
                main.send_pending(str(f))
        self.assertEqual(sent, ["正文"])


if __name__ == "__main__":
    unittest.main()
