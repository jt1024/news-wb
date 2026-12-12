"""抓取超时与流水线解耦的回归测试。

背景（2026-12-12 事故）：
  个别站点持续返回 502，每站 httpx 超时 + curl fallback 要 15~20 秒；
  599 个源串行抓取，整轮跑了 17 小时，把串在其后的解读阶段彻底饿死，
  后续定时轮次又因「占着 round.lock」被 APScheduler 全部跳过
  （maximum number of running instances reached）。

这里锁住三条不变量：
  1. run_fetch 有整轮时间预算，触顶后立即收尾而不是继续跑；
  2. 单个源超时会被跳过并计入熔断，不会拖垮整轮；
  3. 流水线里抓取与解读各自有独立超时，不会因为一个阶段卡死而饿死另一个。
"""
import ast
import inspect
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))


class FetchBudgetConfigTests(unittest.TestCase):
    """配置项必须存在且有合理默认值。"""

    def test_budget_config_exists(self):
        from app import config
        self.assertGreater(config.FETCH_ROUND_BUDGET_SECONDS, 0,
                           "整轮抓取时间预算必须为正")
        self.assertGreater(config.FETCH_SOURCE_TIMEOUT_SECONDS, 0,
                           "单源超时必须为正")
        self.assertGreater(config.PIPELINE_FETCH_TIMEOUT_SECONDS, 0)
        self.assertGreater(config.PIPELINE_INTERPRET_TIMEOUT_SECONDS, 0)

    def test_source_timeout_shorter_than_round_budget(self):
        """单源超时必须短于整轮预算，否则单源保护形同虚设。"""
        from app import config
        self.assertLess(config.FETCH_SOURCE_TIMEOUT_SECONDS,
                        config.FETCH_ROUND_BUDGET_SECONDS)


class RunFetchBudgetTests(unittest.TestCase):
    """run_fetch 必须在预算耗尽时优雅收尾。"""

    def test_run_fetch_accepts_budget_seconds(self):
        from app.crawler import runner
        sig = inspect.signature(runner.run_fetch)
        self.assertIn("budget_seconds", sig.parameters,
                      "run_fetch 需要 budget_seconds 参数以支持整轮时间预算")

    def test_budget_exhausted_stops_loop(self):
        """预算耗尽时应停止遍历并把剩余源记入 timed_out。"""
        import asyncio

        from app.crawler import runner

        class _FakeSource:
            def __init__(self, i):
                self.id = i
                self.name = f"源{i}"
                self.consecutive_fail = 0
                self.last_fetch_at = None
                self.selector_config = None

        class _FakeLog:
            status = "ok"
            found = 0
            inserted = 0
            duplicated = 0
            error = ""

        async def fake_fetch_source(source, db, **kwargs):
            # 每个源睡 0.2 秒，预算 0.05 秒 → 第一轮后即应触发预算耗尽
            await asyncio.sleep(0.2)
            return _FakeLog()

        from app.db import SessionLocal  # noqa: F401  确保隔离环境已生效

        orig_sources = runner.SessionLocal
        orig_fetch = runner.fetch_source

        class _FakeDB:
            def execute(self, *a, **kw):
                class _R:
                    def scalars(self_inner):
                        return self_inner

                    def all(self_inner):
                        return [_FakeSource(i) for i in range(10)]

                return _R()

            def close(self):
                pass

        runner.SessionLocal = lambda: _FakeDB()
        runner.fetch_source = fake_fetch_source
        try:
            res = asyncio.run(runner.run_fetch(budget_seconds=0.05))
        finally:
            runner.SessionLocal = orig_sources
            runner.fetch_source = orig_fetch

        self.assertLess(len(res["results"]), 10,
                        "预算耗尽后必须停止遍历剩余源")
        self.assertTrue(res["timed_out"], "未抓的源应记入 timed_out")
        self.assertEqual(len(res["results"]) + len(res["timed_out"]), 10,
                         "已抓 + 未抓 应等于源总数")


class PipelineIsolationTests(unittest.TestCase):
    """流水线里抓取与解读必须各自独立超时。"""

    def test_pipeline_source_has_wait_for_on_fetch(self):
        src = (ROOT / "app" / "scheduler.py").read_text(encoding="utf-8")
        tree = ast.parse(src)
        fn = next(n for n in ast.walk(tree)
                  if isinstance(n, ast.AsyncFunctionDef) and n.name == "_run_pipeline")
        body = ast.get_source_segment(src, fn)
        self.assertIn("asyncio.wait_for", body,
                      "流水线需用 asyncio.wait_for 给抓取/解读加超时")
        self.assertIn("PIPELINE_FETCH_TIMEOUT_SECONDS", body)
        self.assertIn("PIPELINE_INTERPRET_TIMEOUT_SECONDS", body)

    def test_interpret_daemon_exists_and_is_locking(self):
        """解读守护必须是独立脚本，且带单实例锁。"""
        p = ROOT / "scripts" / "interpret_daemon.py"
        self.assertTrue(p.exists(), "缺少 scripts/interpret_daemon.py")
        src = p.read_text(encoding="utf-8")
        self.assertIn("fcntl", src, "解读守护需用 flock 保证单实例")
        self.assertIn("LOCK_EX", src)


class InterpretDaemonConfigTests(unittest.TestCase):
    def test_daemon_config_exists(self):
        from app import config
        self.assertGreater(config.INTERPRET_DAEMON_WORKERS, 0)
        self.assertGreater(config.INTERPRET_DAEMON_IDLE_SECONDS, 0)
        self.assertGreater(config.INTERPRET_DAEMON_BATCH, 0)


if __name__ == "__main__":
    unittest.main()
