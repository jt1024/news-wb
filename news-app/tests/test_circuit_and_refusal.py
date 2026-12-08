"""熔断冷却恢复与 422 内容拒答降级的回归测试。

两处都是「不再永久卡死」的保障：
1. 熔断源在冷却期过后自动放行重试——历史上源一旦累计到阈值就被永久跳过，
   站点恢复后再也不会被尝试（318 个源被锁死的根因）。
2. 422（内容被模型安全策略拒绝）触发降级片段重试，而不是直接标终态。
"""
import ast
import sys
import types
import unittest
from datetime import datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def _extract(path: Path, func_name: str):
    """从源码里抽出指定函数（只定义，不执行）。"""
    src = path.read_text(encoding="utf-8")
    tree = ast.parse(src)
    fn = next(n for n in tree.body
              if isinstance(n, ast.FunctionDef) and n.name == func_name)
    code = ast.get_source_segment(src, fn)
    assert code, f"{path} 里找不到 {func_name}"
    return code


class _FakeConfig:
    CIRCUIT_FAIL_THRESHOLD = 3
    CIRCUIT_COOLDOWN_MINUTES = 60


class _FakeSource:
    def __init__(self, consecutive_fail=0, last_fetch_at=None):
        self.consecutive_fail = consecutive_fail
        self.last_fetch_at = last_fetch_at


class CircuitCooldownTests(unittest.TestCase):
    """熔断冷却：到期放行，未到期跳过。"""

    def _cooldown_elapsed(self):
        code = _extract(ROOT / "app/crawler/runner.py", "_circuit_cooldown_elapsed")
        ns = {
            "config": _FakeConfig,
            "datetime": datetime,
            "timedelta": timedelta,
            "Source": _FakeSource,
        }
        exec(code, ns)
        return ns["_circuit_cooldown_elapsed"]

    def test_not_circuited_source_always_runs(self):
        f = self._cooldown_elapsed()
        now = datetime.now()
        self.assertTrue(f(_FakeSource(0, now)))
        self.assertTrue(f(_FakeSource(2, now)))

    def test_circuit_open_within_cooldown_is_skipped(self):
        f = self._cooldown_elapsed()
        recent = datetime.now() - timedelta(minutes=10)
        self.assertFalse(f(_FakeSource(3, recent)))

    def test_circuit_open_after_cooldown_is_released(self):
        """核心保障：冷却期一过就放行重试，源不会永久锁死。"""
        f = self._cooldown_elapsed()
        old = datetime.now() - timedelta(hours=2)
        self.assertTrue(f(_FakeSource(3, old)))

    def test_circuit_open_never_attempted_is_released(self):
        f = self._cooldown_elapsed()
        self.assertTrue(f(_FakeSource(3, None)))


class _StubbedAIClient:
    """打桩 app.ai.client，让 chat 按内容返回 200 或 422。"""

    def __init__(self):
        self.refuse_all = False
        self.calls: list[str] = []

        class AIRefusedError(RuntimeError):
            pass

        class AIQuotaError(RuntimeError):
            pass

        class AIRateLimitError(RuntimeError):
            pass

        self.AIRefusedError = AIRefusedError
        self.AIQuotaError = AIQuotaError
        self.AIRateLimitError = AIRateLimitError

        self.module = types.ModuleType("app.ai.client")
        self.module.chat = self._chat
        self.module.AIRefusedError = AIRefusedError
        self.module.AIQuotaError = AIQuotaError
        self.module.AIRateLimitError = AIRateLimitError

    def _chat(self, messages, **kwargs):
        body = messages[-1]["content"]
        self.calls.append(body)
        if self.refuse_all:
            raise self.AIRefusedError("422 内容被拒")
        return '{"summary": "ok", "key_points": ["a"], "analysis": "b", "confidence": 0.9, "tags": ["x"], "content_type": "news"}'

    def install(self):
        saved = {k: sys.modules.get(k) for k in ("app", "app.ai", "app.ai.client")}
        pkg = types.ModuleType("app")
        pkg.__path__ = []
        ai_pkg = types.ModuleType("app.ai")
        ai_pkg.__path__ = []
        sys.modules["app"] = pkg
        sys.modules["app.ai"] = ai_pkg
        sys.modules["app.ai.client"] = self.module
        return saved

    @staticmethod
    def restore(saved):
        for k, v in saved.items():
            if v is None:
                sys.modules.pop(k, None)
            else:
                sys.modules[k] = v


class RefusalFallbackBodyTests(unittest.TestCase):
    """降级正文候选：先给后半段，再逐块试探。"""

    def _fallback_bodies(self):
        code = _extract(ROOT / "app/ai/pipeline.py", "fallback_bodies")
        ns = {"News": object}
        exec(code, ns)
        return ns["fallback_bodies"]

    def test_fallback_bodies_prefers_tail_then_chunks(self):
        f = self._fallback_bodies()

        class N:
            content_text = "A" * 2000 + "B" * 2000

        cands = f(N())
        self.assertTrue(cands, "长正文应产出降级候选")
        # 第一个候选应是后半段（含 B）
        self.assertIn("B", cands[0])
        self.assertNotIn("A", cands[0])
        # 后续是逐块候选，长度受限
        self.assertTrue(all(len(c) <= 700 for c in cands[1:]))

    def test_fallback_bodies_empty_for_empty_body(self):
        f = self._fallback_bodies()

        class N:
            content_text = ""

        self.assertEqual(f(N()), [])

    def test_fallback_bodies_skips_tiny_chunks(self):
        f = self._fallback_bodies()

        class N:
            content_text = "x" * 100

        # 正文太短时不该产出碎片候选
        self.assertEqual(f(N()), [])


class RefusedErrorMappingTests(unittest.TestCase):
    """422 必须映射成 AIRefusedError，而不是裸的 HTTPStatusError。"""

    def test_422_raises_refused_error(self):
        code = _extract(ROOT / "app/ai/client.py", "_post_chat")

        class AIRefusedError(RuntimeError):
            pass

        class AIQuotaError(RuntimeError):
            pass

        class AIRateLimitError(RuntimeError):
            pass

        class Resp:
            status_code = 422

            def raise_for_status(self):
                pass

            def json(self):
                return {}

        httpx_stub = types.ModuleType("httpx")
        httpx_stub.post = lambda *a, **k: Resp()
        saved_httpx = sys.modules.get("httpx")
        sys.modules["httpx"] = httpx_stub
        try:
            ns = {
                "httpx": httpx_stub,
                "AIRefusedError": AIRefusedError,
                "AIQuotaError": AIQuotaError,
                "AIRateLimitError": AIRateLimitError,
            }
            exec(code, ns)
            with self.assertRaises(AIRefusedError):
                ns["_post_chat"]("http://x", "k", "m",
                                 [{"role": "user", "content": "c"}], 0.3, 100)
        finally:
            if saved_httpx is None:
                sys.modules.pop("httpx", None)
            else:
                sys.modules["httpx"] = saved_httpx


if __name__ == "__main__":
    unittest.main()
