"""WinControl_MCP v0.6.1 tests: 3-way concurrency slots, exclusive tab leases, and refcounted temp_pass."""

from __future__ import annotations

import pathlib
import sys
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import delegate_cli  # noqa: E402
import task_bus  # noqa: E402
import worker_executor  # noqa: E402


class TestV061MultitaskConcurrency(unittest.TestCase):
    def test_three_concurrent_slots_and_fourth_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tb = task_bus.TaskBus(pathlib.Path(td))
            proj = str(pathlib.Path(td) / "proj")
            t1 = tb.create_task(prompt="p1", cwd=proj, account_id="acc1", max_concurrent_per_account=3)
            t2 = tb.create_task(prompt="p2", cwd=proj, account_id="acc1", max_concurrent_per_account=3)
            t3 = tb.create_task(prompt="p3", cwd=proj, account_id="acc1", max_concurrent_per_account=3)

            st = tb.get_account_concurrency_state("acc1", max_concurrent=3)
            self.assertEqual(st["active_count"], 3)

            # 4th task on same account MUST be rejected immediately
            with self.assertRaises(task_bus.AccountConcurrencyLimitError) as ctx:
                tb.create_task(prompt="p4", cwd=proj, account_id="acc1", max_concurrent_per_account=3)
            self.assertEqual(ctx.exception.error_code, "account_concurrency_limit")
            self.assertEqual(ctx.exception.active_count, 3)
            self.assertEqual(ctx.exception.max_concurrent, 3)

            # Different account acc2 is isolated and allowed
            t_other = tb.create_task(prompt="p_other", cwd=proj, account_id="acc2", max_concurrent_per_account=3)
            self.assertEqual(tb.get_account_concurrency_state("acc2")["active_count"], 1)

            # Auto-routed task acquires slot via acquire_account_slot; 4th on acc1 rejected
            t_auto = tb.create_task(prompt="p_auto", cwd=proj, account_id="auto")
            ok_s, info_s = tb.acquire_account_slot(t_auto["task_id"], "acc1", max_concurrent=3, wait_timeout_sec=0.0)
            self.assertFalse(ok_s)
            self.assertEqual(info_s["error_code"], "account_concurrency_limit")

            # Complete t1 -> slot opens -> t_auto succeeds
            tb.report_task_done(t1["task_id"], status="completed", summary="done", exit_code=0)
            ok_s2, info_s2 = tb.acquire_account_slot(t_auto["task_id"], "acc1", max_concurrent=3, wait_timeout_sec=0.0)
            self.assertTrue(ok_s2)
            self.assertEqual(info_s2["active_count"], 3)

            # Cleanup
            for tid in (t2["task_id"], t3["task_id"], t_other["task_id"], t_auto["task_id"]):
                tb.report_task_done(tid, status="completed", summary="ok", exit_code=0)
            self.assertEqual(tb.get_account_concurrency_state("acc1")["active_count"], 0)

    def test_configurable_limit_and_wait_queue_wakeup(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tb = task_bus.TaskBus(pathlib.Path(td))
            proj = str(pathlib.Path(td) / "proj")
            t1 = tb.create_task(prompt="p1", cwd=proj, account_id="acc1", max_concurrent_per_account=2)
            t2 = tb.create_task(prompt="p2", cwd=proj, account_id="acc1", max_concurrent_per_account=2)
            t3 = tb.create_task(prompt="p3", cwd=proj, account_id="auto")

            def _release_soon() -> None:
                time.sleep(0.15)
                tb.report_task_done(t1["task_id"], status="completed", summary="done", exit_code=0)

            th = threading.Thread(target=_release_soon, daemon=True)
            th.start()
            t0 = time.monotonic()
            ok_s, info_s = tb.acquire_account_slot(t3["task_id"], "acc1", max_concurrent=2, wait_timeout_sec=2.0)
            elapsed = time.monotonic() - t0
            th.join(timeout=2.0)

            self.assertTrue(ok_s, info_s)
            self.assertGreaterEqual(elapsed, 0.1)
            self.assertLess(elapsed, 1.5)
            tb.report_task_done(t2["task_id"], status="completed", summary="ok", exit_code=0)
            tb.report_task_done(t3["task_id"], status="completed", summary="ok", exit_code=0)

    def test_temp_pass_refcount_never_revokes_sibling_task(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tb = task_bus.TaskBus(pathlib.Path(td))
            proj = pathlib.Path(td) / "SharedRepo"
            proj.mkdir()
            proj_a = str(proj)
            # Same dir with trailing separator (and different case on Windows)
            proj_b = str(proj).lower() + "\\" if sys.platform == "win32" else str(proj) + "/"

            ta = tb.create_task(prompt="a", cwd=proj_a, host_agent="antigravity")
            tb_task = tb.create_task(prompt="b", cwd=proj_b, host_agent="antigravity")
            tc = tb.create_task(prompt="c", cwd=proj_a, host_agent="codex")

            self.assertEqual(tb.get_temp_pass_refcount(proj_a), 3)
            self.assertEqual(tb.get_temp_pass_refcount(proj_a, "antigravity"), 2)
            self.assertEqual(tb.get_temp_pass_refcount(proj_a, "codex"), 1)

            # Task A finishes -> antigravity refcount drops 2 -> 1, MUST stay allowed!
            tb.report_task_done(ta["task_id"], status="completed", summary="done", exit_code=0)
            self.assertEqual(tb.get_temp_pass_refcount(proj_a, "antigravity"), 1)
            entries_after_a = tb.get_active_delegate_temp_pass_entries()
            self.assertTrue(any(h == "antigravity" for h, _ in entries_after_a))
            self.assertTrue(any(h == "codex" for h, _ in entries_after_a))
            self.assertEqual(len(tb.get_active_delegate_cwds()), 1)

            # Task B fails -> antigravity refcount drops 1 -> 0, codex stays active!
            tb.report_task_done(tb_task["task_id"], status="failed", error="boom", exit_code=1)
            self.assertEqual(tb.get_temp_pass_refcount(proj_a, "antigravity"), 0)
            self.assertEqual(tb.get_temp_pass_refcount(proj_a, "codex"), 1)
            entries_after_b = tb.get_active_delegate_temp_pass_entries()
            self.assertFalse(any(h == "antigravity" for h, _ in entries_after_b))
            self.assertTrue(any(h == "codex" for h, _ in entries_after_b))

            # Task C finishes -> refcount 0, completely revoked
            tb.report_task_done(tc["task_id"], status="cancelled", error="cancel", exit_code=1)
            self.assertEqual(tb.get_temp_pass_refcount(proj_a), 0)
            self.assertEqual(tb.get_active_delegate_cwds(), [])
            self.assertEqual(tb.get_active_delegate_temp_pass_entries(), [])

    def test_exclusive_tab_lease_and_worker_isolation(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tb = task_bus.TaskBus(pathlib.Path(td))
            proj = str(pathlib.Path(td) / "proj")
            t1 = tb.create_task(prompt="1", cwd=proj, account_id="acc1")
            t2 = tb.create_task(prompt="2", cwd=proj, account_id="acc1")

            ok1, _ = tb.claim_tab_lease(t1["task_id"], "TAB_A", cdp_port=9223, account_id="acc1")
            self.assertTrue(ok1)

            # t2 cannot claim TAB_A while t1 is active
            ok2_bad, info2 = tb.claim_tab_lease(t2["task_id"], "TAB_A", cdp_port=9223, account_id="acc1")
            self.assertFalse(ok2_bad)
            self.assertEqual(info2["error_code"], "tab_already_leased")
            self.assertEqual(info2["owner_task_id"], t1["task_id"])

            # t2 gets its own TAB_B
            ok2, _ = tb.claim_tab_lease(t2["task_id"], "TAB_B", cdp_port=9223, account_id="acc1")
            self.assertTrue(ok2)
            self.assertEqual(sorted(tb.get_leased_tab_ids(cdp_port=9223)), ["TAB_A", "TAB_B"])
            self.assertEqual(tb.get_leased_tab_ids(cdp_port=9223, exclude_task_id=t1["task_id"]), ["TAB_B"])

            # Completing t1 releases TAB_A immediately
            tb.report_task_done(t1["task_id"], status="completed", summary="ok", exit_code=0)
            self.assertEqual(tb.get_leased_tab_ids(cdp_port=9223), ["TAB_B"])

            # Verify worker_executor._acquire_isolated_tab forces new tab & retries on collision
            t3 = tb.create_task(prompt="3", cwd=proj, account_id="acc1")

            class _FakeGw:
                def claim_tab_lease(self, tid: str, tab_id: str, *, cdp_port: int = 0, account_id: str = ""):
                    return tb.claim_tab_lease(tid, tab_id, cdp_port=cdp_port, account_id=account_id)

            ctx = worker_executor._WorkerRuntime(
                task_id=t3["task_id"],
                acc={"id": "acc1", "cdp_port": 9223},
                acc_id="acc1",
                exec_mode="mcp_duplex",
                port=9223,
                authuser=0,
                bmode="managed_profile",
                effective_cwd=pathlib.Path(proj),
                strategy={},
                live_prog={},
                exec_started_mono=time.monotonic(),
                nonce="n",
                start_tag="<s>",
                end_tag="</s>",
            )
            calls: list[bool] = []
            seq = iter([
                {"id": "TAB_B", "webSocketDebuggerUrl": "ws://127.0.0.1:9223/devtools/page/TAB_B"},
                {"id": "TAB_C", "webSocketDebuggerUrl": "ws://127.0.0.1:9223/devtools/page/TAB_C"},
            ])

            def _open_fn(req_new: bool) -> dict[str, str]:
                calls.append(req_new)
                return next(seq)

            chosen = worker_executor._acquire_isolated_tab(ctx, _FakeGw(), _open_fn, is_resume=False, force_new=False)
            self.assertEqual(calls, [True, True], "Non-resume tasks must always pass force_new=True and retry on collision")
            self.assertEqual(chosen["id"], "TAB_C")

            # Resume turn preserves force_new=False
            resume_calls: list[bool] = []
            worker_executor._acquire_isolated_tab(
                ctx,
                _FakeGw(),
                lambda rn: (resume_calls.append(rn) or {"id": "TAB_R", "webSocketDebuggerUrl": "ws://127.0.0.1:9223/devtools/page/TAB_R"}),
                is_resume=True,
                force_new=False,
            )
            self.assertEqual(resume_calls, [False])

    def test_orphan_reap_releases_slot_tab_and_temp_pass(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tb = task_bus.TaskBus(pathlib.Path(td))
            proj = str(pathlib.Path(td) / "orphan_proj")
            t = tb.create_task(prompt="o", cwd=proj, host_agent="antigravity", account_id="acc1", worker_pid=999999)
            tb.claim_tab_lease(t["task_id"], "TAB_O", cdp_port=9223, account_id="acc1")
            with tb._lock:
                tb._tasks[t["task_id"]]["heartbeat_at"] = time.time() - 60.0
            with mock.patch.object(task_bus, "_pid_alive", return_value=False):
                reaped = tb.reap_orphaned_tasks(force=True)
            self.assertEqual(reaped, [t["task_id"]])
            self.assertEqual(tb.get_account_concurrency_state("acc1")["active_count"], 0)
            self.assertEqual(tb.get_leased_tab_ids(cdp_port=9223), [])
            self.assertEqual(tb.get_temp_pass_refcount(proj), 0)

    def test_parallel_contention_never_exceeds_limit_or_duplicates_tab(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tb = task_bus.TaskBus(pathlib.Path(td))
            proj = str(pathlib.Path(td) / "stress")
            active_now = 0
            peak = 0
            seen_tabs_lock = threading.Lock()
            active_tabs: set[str] = set()
            tab_collision = False
            completed = 0

            def _worker(i: int) -> None:
                nonlocal active_now, peak, tab_collision, completed
                t = tb.create_task(prompt=f"s{i}", cwd=proj, host_agent="antigravity", account_id="auto")
                tid = t["task_id"]
                ok_s, _ = tb.acquire_account_slot(tid, "acc1", max_concurrent=3, wait_timeout_sec=5.0)
                if not ok_s:
                    raise AssertionError(f"Task {i} timed out acquiring slot")
                tab_id = f"TAB_{i}"
                ok_l, _ = tb.claim_tab_lease(tid, tab_id, cdp_port=9223, account_id="acc1")
                if not ok_l:
                    raise AssertionError(f"Task {i} failed claiming unique tab {tab_id}")
                with seen_tabs_lock:
                    active_now += 1
                    peak = max(peak, active_now)
                    if tab_id in active_tabs:
                        tab_collision = True
                    active_tabs.add(tab_id)
                try:
                    time.sleep(0.04)
                finally:
                    with seen_tabs_lock:
                        active_now -= 1
                        active_tabs.discard(tab_id)
                        completed += 1
                    tb.report_task_done(tid, status="completed", summary="ok", exit_code=0)

            with ThreadPoolExecutor(max_workers=12) as pool:
                list(pool.map(_worker, range(12)))

            self.assertEqual(completed, 12)
            self.assertLessEqual(peak, 3)
            self.assertFalse(tab_collision)
            self.assertEqual(tb.get_account_concurrency_state("acc1")["active_count"], 0)
            self.assertEqual(tb.get_leased_tab_ids(cdp_port=9223), [])
            self.assertEqual(tb.get_temp_pass_refcount(proj), 0)

    def test_worker_executor_returns_exit_16_on_concurrency_limit(self) -> None:
        class _LimitedGw:
            def __init__(self) -> None:
                self.done: list[dict] = []

            def get_task(self, tid: str):
                return True, {"task": {"task_id": tid, "requested_mode": "auto", "account_id": "acc1", "cwd": str(ROOT)}}

            def list_cooldowns(self):
                return {}

            def acquire_slot(self, tid: str, acc_id: str, *, max_concurrent: int = 3, wait_timeout_sec: float = 0.0):
                return False, {
                    "ok": False,
                    "error_code": "account_concurrency_limit",
                    "active_count": 3,
                    "max_concurrent": max_concurrent,
                    "message": "limit reached",
                }

            def report_done(self, payload: dict):
                self.done.append(payload)
                return True, {}

        gw = _LimitedGw()
        args = delegate_cli.build_parser().parse_args(["delegate", "--task", "hi", "--cwd", str(ROOT)])
        cfg = {"delegate": {"max_concurrent_per_account": 3, "accounts": [{"id": "acc1", "cdp_port": 9223}]}}
        with mock.patch.object(delegate_cli, "check_tunnel_online", return_value=(True, "")), \
             mock.patch.object(delegate_cli, "select_account_and_mode", return_value=({"id": "acc1", "cdp_port": 9223}, "mcp_duplex", "", "")):
            rc = worker_executor._execute_worker_task(args, "dl_lim_1", cfg, gw)
        self.assertEqual(rc, 16)
        self.assertEqual(gw.done[-1]["error_code"], "account_concurrency_limit")

    def test_report_task_done_persists_canvas_and_dr_fields(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tb = task_bus.TaskBus(pathlib.Path(td))
            t = tb.create_task(prompt="canvas", cwd=td, host_agent="cli")
            arts = [{"path": str(pathlib.Path(td) / "article_v1.html"), "kind": "html", "version": 1}]
            srcs = [{"title": "Ref", "url": "https://example.com"}]
            done = tb.report_task_done(
                t["task_id"],
                status="completed",
                summary="canvas ok",
                tool_requested="canvas",
                tool_used="canvas",
                tool_fallback_reason="",
                artifacts=arts,
                sources=srcs,
                exit_code=0,
            )
            assert done is not None
            rep = tb.build_compact_report(done)
            self.assertEqual(rep["tool_requested"], "canvas")
            self.assertEqual(rep["tool_used"], "canvas")
            self.assertEqual(rep["artifacts"], arts)
            self.assertEqual(rep["sources"], srcs)
            # Also verify _normalize_cli_report backfill
            norm = delegate_cli._normalize_cli_report({"ok": True, "status": "completed"}, done)
            self.assertEqual(norm["tool_requested"], "canvas")
            self.assertEqual(norm["tool_used"], "canvas")
            self.assertEqual(norm["artifacts"], arts)
            self.assertEqual(norm["sources"], srcs)


if __name__ == "__main__":
    unittest.main()
