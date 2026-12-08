"""解读守护脚本的探活容错测试。

背景：守护脚本靠 quota_ok() 探活判断额度是否可用，若探活抛未捕获异常，
整个守护进程会直接崩溃退出，剩余待解读新闻无人消化。历史上就因为
探活撞上 429 限流（AIRateLimitError）导致 interpret_now.py 退出码 1。

注意：quota_ok 内部是 `from app.ai.client import chat` —— 在**调用时**才解析，
所以打桩必须覆盖整个调用期，不能在取到函数后就还原 sys.modules。
"""
import ast
import sys
import types
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

GUARD_SCRIPTS = ["scripts/interpret_now.py", "scripts/interpret_until_done.py"]


def _extract_quota_ok(script_path: Path):
    """从脚本源码里抽出 quota_ok 函数（只定义，不调用）。"""
    src = script_path.read_text(encoding="utf-8")
    tree = ast.parse(src)
    fn = next(n for n in tree.body
              if isinstance(n, ast.FunctionDef) and n.name == "quota_ok")
    code = ast.get_source_segment(src, fn)
    assert code, f"{script_path} 里找不到 quota_ok 的源码"
    ns: dict = {}
    exec(code, ns)  # 只定义函数，不调用
    return ns["quota_ok"]


class _StubbedClient:
    """打桩 app.ai.client，让 chat 按预设模式抛出对应异常。"""

    def __init__(self):
        self.mode = "ok"

        class AIQuotaError(RuntimeError):
            pass

        class AIRateLimitError(RuntimeError):
            pass

        self.AIQuotaError = AIQuotaError
        self.AIRateLimitError = AIRateLimitError

        self.module = types.ModuleType("app.ai.client")
        self.module.chat = self._chat
        self.module.AIQuotaError = AIQuotaError
        self.module.AIRateLimitError = AIRateLimitError

    def _chat(self, messages, **kwargs):
        mode = self.mode
        if mode == "402":
            raise self.AIQuotaError("402 额度耗尽")
        if mode == "429":
            raise self.AIRateLimitError("AI 返回 429：请求过于频繁")
        if mode == "network":
            raise ConnectionError("网络抖动")
        if mode == "unexpected":
            raise ValueError("模型返回异常")
        return "OK"

    def call(self, quota_ok, mode):
        """在打桩生效期间调用 quota_ok，返回结果。"""
        self.mode = mode
        saved = {k: sys.modules.get(k) for k in ("app", "app.ai", "app.ai.client")}
        pkg = types.ModuleType("app")
        pkg.__path__ = []
        ai_pkg = types.ModuleType("app.ai")
        ai_pkg.__path__ = []
        sys.modules["app"] = pkg
        sys.modules["app.ai"] = ai_pkg
        sys.modules["app.ai.client"] = self.module
        try:
            return quota_ok()
        finally:
            for k, v in saved.items():
                if v is None:
                    sys.modules.pop(k, None)
                else:
                    sys.modules[k] = v


class InterpretGuardQuotaTests(unittest.TestCase):
    """quota_ok 遇到任何异常都只应返回 False，绝不能向外抛。"""

    CASES = [
        ("ok", True),          # 额度正常
        ("402", False),        # 额度耗尽 → 等下一个窗口
        ("429", False),        # 请求限流 → 等下一个窗口
        ("network", False),    # 网络抖动 → 等下一个窗口
        ("unexpected", False), # 其它异常 → 等下一个窗口
    ]

    def test_quota_ok_survives_all_errors(self):
        stub = _StubbedClient()
        for script_name in GUARD_SCRIPTS:
            quota_ok = _extract_quota_ok(ROOT / script_name)
            for mode, expect in self.CASES:
                with self.subTest(script=script_name, mode=mode):
                    try:
                        got = stub.call(quota_ok, mode)
                    except Exception as exc:  # noqa: BLE001
                        self.fail(f"{script_name} 在 {mode} 下抛异常导致守护崩溃: "
                                  f"{type(exc).__name__}: {exc}")
                    self.assertEqual(got, expect)

    def test_rate_limit_is_not_treated_as_quota_available(self):
        """429 限流必须判为「不可用」，否则会白跑一轮空解读。"""
        stub = _StubbedClient()
        for script_name in GUARD_SCRIPTS:
            quota_ok = _extract_quota_ok(ROOT / script_name)
            with self.subTest(script=script_name):
                self.assertFalse(stub.call(quota_ok, "429"))

    def test_quota_ok_never_touches_network(self):
        """「ok」模式必须完全走打桩——防止测试真的打 API。"""
        stub = _StubbedClient()
        for script_name in GUARD_SCRIPTS:
            quota_ok = _extract_quota_ok(ROOT / script_name)
            with self.subTest(script=script_name):
                self.assertTrue(stub.call(quota_ok, "ok"))


class InterpretConcurrencyTests(unittest.TestCase):
    """默认并发必须为 1，防止多 worker 并发把 MiniMax 打到 429 踩踏。"""

    def test_default_workers_is_one(self):
        from app import config
        self.assertEqual(config.INTERPRET_WORKERS, 1,
                         "默认并发应为 1；多并发会触发 429 踩踏与 StaleDataError")

    def test_both_guard_scripts_use_config_workers(self):
        import re
        for script_name in GUARD_SCRIPTS:
            src = (ROOT / script_name).read_text(encoding="utf-8")
            with self.subTest(script=script_name):
                self.assertIn("WORKERS = config.INTERPRET_WORKERS", src,
                              f"{script_name} 应从 config 读取并发数")
                self.assertNotIn("WORKERS = 5", src,
                                 f"{script_name} 不应再写死 5 并发")


if __name__ == "__main__":
    unittest.main()
