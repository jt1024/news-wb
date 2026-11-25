"""AI 运行期配置（后台可填写）测试。"""
import os
import tempfile
import unittest
from pathlib import Path

# 测试进程强制用临时库（须在 import app 之前，db.py 会读这个环境变量）
tmp = tempfile.mkdtemp(prefix="ai-settings-test-")
os.environ["NEWS_TEST_DB"] = str(Path(tmp) / "test.db")

from app.ai import settings  # noqa: E402
from app.ai.client import AIQuotaError, chat  # noqa: E402
from app.crawler.base import Fetcher  # noqa: E402  (确保引擎初始化一致)


class AiSettingsTests(unittest.TestCase):
    def setUp(self):
        settings.clear_settings(list(settings.EDITABLE_KEYS))

    def tearDown(self):
        settings.clear_settings(list(settings.EDITABLE_KEYS))

    def test_save_and_get_override(self):
        settings.save_settings({"AI_PROVIDER": "deepseek", "AI_MODEL": "deepseek-chat"})
        self.assertEqual(settings.get_setting("AI_PROVIDER"), "deepseek")
        self.assertEqual(settings.model(), "deepseek-chat")

    def test_empty_value_does_not_override(self):
        # 空字符串跳过：保留原值/回退 .env
        settings.save_settings({"AI_MODEL": "custom-x"})
        settings.save_settings({"AI_MODEL": ""})
        self.assertEqual(settings.get_setting("AI_MODEL"), "custom-x")

    def test_mask_api_key(self):
        k = "sk-abcdefghijklmnopqrstuvwxyz"
        masked = settings.mask(k)
        self.assertTrue(masked.startswith("sk-abc"))
        self.assertTrue(masked.endswith("wxyz"))
        self.assertNotIn("ghijklmnop", masked)
        self.assertEqual(settings.mask(""), "")

    def test_public_config_masks_both_keys(self):
        settings.save_settings({"AI_API_KEY": "sk-1234567890abcdef",
                                "AI_FALLBACK_API_KEY": "sk-fedcba0987654321"})
        pub = settings.public_config()
        self.assertNotIn("1234567890abcdef", pub["AI_API_KEY"])
        self.assertNotIn("fedcba0987654321", pub["AI_FALLBACK_API_KEY"])

    def test_clear_reverts_to_env(self):
        env_val = settings.DEFAULTS["AI_MODEL"][0]  # .env 静态值
        settings.save_settings({"AI_MODEL": "override-model"})
        self.assertEqual(settings.model(), "override-model")
        settings.clear_settings(["AI_MODEL"])
        self.assertEqual(settings.get_setting("AI_MODEL"), env_val)

    def test_custom_base_url(self):
        settings.save_settings({"AI_PROVIDER": "openai-compatible",
                                "AI_BASE_URL": "https://custom.example/v1"})
        self.assertEqual(settings.base_url(), "https://custom.example/v1")

    def test_fallback_enabled_requires_all(self):
        settings.save_settings({"AI_FALLBACK_PROVIDER": "qwen",
                                "AI_FALLBACK_API_KEY": "sk-x"})
        self.assertTrue(settings.fallback_enabled())
        settings.clear_settings(["AI_FALLBACK_API_KEY"])
        self.assertFalse(settings.fallback_enabled())

    def test_unknown_key_rejected(self):
        with self.assertRaises(KeyError):
            settings.get_setting("NOT_A_KEY")
        self.assertEqual(settings.save_settings({"NOT_A_KEY": "x"}), [])

    def test_chat_uses_runtime_model(self):
        """chat() 读取运行期配置的模型名（通过 mock HTTP 验证）。"""
        from unittest.mock import patch
        settings.save_settings({"AI_PROVIDER": "deepseek", "AI_API_KEY": "sk-test",
                                "AI_MODEL": "runtime-model"})
        sent = {}

        def fake_post(base, key, model, messages, temperature, max_tokens):
            sent.update(base=base, key=key, model=model)
            return "OK"

        with patch("app.ai.client._post_chat", side_effect=fake_post):
            meta = {}
            result = chat([{"role": "user", "content": "hi"}], meta=meta)
        self.assertEqual(result, "OK")
        self.assertEqual(sent["model"], "runtime-model")
        self.assertEqual(sent["key"], "sk-test")
        self.assertEqual(meta["model"], "runtime-model")

    def test_chat_falls_back_on_402(self):
        from unittest.mock import patch
        settings.save_settings({"AI_PROVIDER": "minimax", "AI_API_KEY": "sk-primary",
                                "AI_MODEL": "primary-model",
                                "AI_FALLBACK_PROVIDER": "qwen",
                                "AI_FALLBACK_API_KEY": "sk-backup",
                                "AI_FALLBACK_MODEL": "backup-model"})
        calls = []

        def fake_post(base, key, model, messages, temperature, max_tokens):
            calls.append((key, model))
            if key == "sk-primary":
                raise AIQuotaError("402")
            return "OK from backup"

        with patch("app.ai.client._post_chat", side_effect=fake_post):
            meta = {}
            result = chat([{"role": "user", "content": "hi"}], meta=meta)
        self.assertEqual(result, "OK from backup")
        self.assertEqual(calls, [("sk-primary", "primary-model"),
                                 ("sk-backup", "backup-model")])
        self.assertEqual(meta["model"], "backup-model")


if __name__ == "__main__":
    unittest.main()
