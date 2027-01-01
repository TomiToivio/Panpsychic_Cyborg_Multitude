"""Cold-start budgets with synthetic clients only."""
import asyncio
import sys
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from multitude.integrations.hermes import ollama_readiness, task_worker
from multitude.integrations.hermes.model_routes import NoModelAvailable

MODEL = "gemma4:e4b"
GRANTS = frozenset({("demo", "public", "rag", MODEL)})


class ReadinessTimeoutTests(unittest.IsolatedAsyncioTestCase):
    def test_socket_budget_and_exact_grant(self):
        for budget in (0, -1, 60, float("nan")):
            with self.assertRaises(ValueError):
                ollama_readiness.OllamaReadiness(GRANTS, socket_timeout=budget)
        for kwargs, expected in (({}, 5), ({"socket_timeout": 34}, 34)):
            check = ollama_readiness.OllamaReadiness(GRANTS, **kwargs)
            with patch.object(ollama_readiness, "HTTPConnection") as conn:
                with self.assertRaises(NoModelAvailable):
                    check.select("demo", "other", "rag")
                conn.assert_not_called()
                conn.return_value.request.side_effect = TimeoutError
                with self.assertRaises(NoModelAvailable):
                    check.select("demo", "public", "rag")
                conn.assert_called_once_with("127.0.0.1", 11434, timeout=expected)
                conn.return_value.close.assert_called_once()

    async def test_invalid_budget_before_claim(self):
        client = AsyncMock()
        for budget in (0, 40, float("inf")):
            with self.assertRaises(ValueError):
                await task_worker.work_once(client, "demo", "public", {},
                                            readiness=Mock(), readiness_timeout=budget)
        client.call.assert_not_called()

    async def test_selection_timeout_releases_without_execution(self):
        for kwargs, expected in (({}, 25), ({"readiness_timeout": 38}, 38)):
            client = AsyncMock()
            client.call.side_effect = [None, {"id": "one", "lease": "lease", "kind": "rag"}, None]
            run = AsyncMock()

            async def expire(coro, timeout):
                coro.close()
                self.assertEqual(timeout, expected)
                raise TimeoutError

            with patch.object(asyncio, "wait_for", expire):
                with self.assertRaises(NoModelAvailable):
                    await task_worker.work_once(client, "demo", "public",
                                               {"rag": task_worker.Skill("1", run)},
                                               readiness=Mock(), **kwargs)
            run.assert_not_called()
            client.call.assert_called_with("release", task_id="one", lease="lease", reason="no_model")

    async def test_continuous_worker_passes_budget(self):
        with patch.object(task_worker, "work_once", side_effect=asyncio.CancelledError) as step:
            with self.assertRaises(asyncio.CancelledError):
                await task_worker.run_worker(Mock(), [("demo", "public")], {"rag": Mock()},
                                             readiness=Mock(), readiness_timeout=38)
            self.assertEqual(step.await_args.kwargs["readiness_timeout"], 38)
