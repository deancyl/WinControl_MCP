"""WinControl_MCP v0.4.4 — Cloudflare Tunnel Stale/530 Watchdog & Self-Heal State Machine.

Detects the classic "process alive, public endpoint returns 530" zombie state:
- e.g., cloudflared started while a TUN/Fake-IP proxy (198.18.0.0/15) was active,
  cached stale Fake-IP edge addresses, and later loops forever with:
    * "TLS handshake with edge error: EOF"
    * "there are no free edge addresses left to resolve to"
  without exiting, so a naive PID-existence check never restarts it.

Pure-Python logic with injectable clock and probe function for deterministic unit testing.
"""

from __future__ import annotations

import json
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable


TUNNEL_ERROR_HTTP_CODES = frozenset({530, 502, 503, 504})
NO_FREE_EDGE_MARKER = "there are no free edge addresses left to resolve to"
EDGE_HANDSHAKE_MARKERS = (
    "tls handshake with edge error: eof",
    "unable to establish connection with cloudflare edge",
    "serve tunnel error",
)


def _is_fake_ip(ip_str: str) -> bool:
    """Return True if IPv4 address falls in RFC 2544 / Clash TUN Fake-IP range 198.18.0.0/15."""
    s = str(ip_str or "").strip()
    return s.startswith("198.18.") or s.startswith("198.19.")


def _parse_iso_utc(ts_str: str) -> float | None:
    s = str(ts_str or "").strip()
    if not s:
        return None
    try:
        if s.endswith("Z"):
            s = s[:-1] + "+00:00"
        dt = datetime.fromisoformat(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except Exception:
        return None


@dataclass(frozen=True)
class LogHealthReport:
    log_suspect: bool = False
    reason: str = ""
    fake_ip_detected: bool = False
    no_free_edge_count: int = 0
    tls_eof_count: int = 0
    recent_registered: bool = False
    last_registered_ts: float | None = None


@dataclass(frozen=True)
class PublicHealthResult:
    ok: bool
    status_code: int = 0
    is_tunnel_error: bool = False
    error_detail: str = ""


@dataclass(frozen=True)
class WatchdogDecision:
    action: str = "none"  # "none" | "start_tunnel" | "restart_tunnel"
    reason: str = ""
    summary_cn: str = ""
    degraded: bool = False
    degraded_label: str = ""
    cooldown_remaining_sec: float = 0.0


def inspect_cloudflared_log(
    log_path: Path,
    now_utc: float | None = None,
    window_sec: float = 180.0,
    tail_bytes: int = 24576,
) -> LogHealthReport:
    """Inspect the tail of cloudflared.log for stale-edge / Fake-IP reconnect loops."""
    if not log_path or not log_path.is_file():
        return LogHealthReport()

    now_ts = float(now_utc) if now_utc is not None else time.time()
    cutoff_ts = now_ts - max(30.0, float(window_sec))

    try:
        with log_path.open("rb") as fp:
            fp.seek(0, 2)
            size = fp.tell()
            start = max(0, size - max(4096, int(tail_bytes)))
            fp.seek(start)
            raw = fp.read()
    except Exception:
        return LogHealthReport()

    lines = raw.decode("utf-8", errors="ignore").splitlines()
    # If we started mid-line, drop the partial first line
    if start > 0 and lines:
        lines = lines[1:]

    parsed: list[tuple[float | None, dict]] = []
    for line in lines:
        s = line.strip()
        if not s.startswith("{"):
            continue
        try:
            obj = json.loads(s)
        except Exception:
            continue
        if isinstance(obj, dict):
            parsed.append((_parse_iso_utc(str(obj.get("time", ""))), obj))

    if not parsed:
        return LogHealthReport()

    # Find the last successful tunnel registration in the tail
    last_reg_idx = -1
    last_reg_ts: float | None = None
    for idx, (ts, obj) in enumerate(parsed):
        msg = str(obj.get("message", "")).lower()
        if "registered tunnel connection" in msg:
            last_reg_idx = idx
            last_reg_ts = ts

    recent_registered = bool(last_reg_ts is not None and last_reg_ts >= cutoff_ts)

    # Only examine error entries strictly AFTER the last successful registration
    tail_slice = parsed[last_reg_idx + 1 :] if last_reg_idx >= 0 else parsed

    no_free_edge_count = 0
    tls_eof_count = 0
    fake_ip_hits = 0

    for ts, obj in tail_slice:
        if ts is not None and ts < cutoff_ts:
            continue
        lvl = str(obj.get("level", "")).lower()
        if lvl != "error":
            continue
        err_txt = str(obj.get("error", "")).lower()
        msg_txt = str(obj.get("message", "")).lower()
        combined = f"{err_txt} {msg_txt}"
        ip_str = str(obj.get("ip", ""))

        matched = False
        if NO_FREE_EDGE_MARKER in combined:
            no_free_edge_count += 1
            matched = True
        elif any(m in combined for m in EDGE_HANDSHAKE_MARKERS):
            tls_eof_count += 1
            matched = True

        if matched and _is_fake_ip(ip_str):
            fake_ip_hits += 1

    fake_ip_detected = fake_ip_hits > 0
    log_suspect = False
    reason = ""

    if no_free_edge_count >= 2:
        log_suspect = True
        reason = "stale_fake_ip_edge_loop" if fake_ip_detected else "no_free_edge_addresses"
    elif tls_eof_count >= 4 and not recent_registered:
        log_suspect = True
        reason = "stale_fake_ip_tls_eof" if fake_ip_detected else "edge_handshake_loop"

    return LogHealthReport(
        log_suspect=log_suspect,
        reason=reason,
        fake_ip_detected=fake_ip_detected,
        no_free_edge_count=no_free_edge_count,
        tls_eof_count=tls_eof_count,
        recent_registered=recent_registered,
        last_registered_ts=last_reg_ts,
    )


def probe_public_health(public_url: str, timeout_sec: float = 6.0) -> PublicHealthResult:
    """Probe the configured public tunnel URL /health endpoint."""
    base = str(public_url or "").strip().rstrip("/")
    if not (base.startswith("http://") or base.startswith("https://")):
        return PublicHealthResult(ok=False, status_code=0, is_tunnel_error=False, error_detail="invalid_public_url")

    url = f"{base}/health"
    req = urllib.request.Request(
        url,
        headers={"User-Agent": "WinControl-TunnelWatchdog/0.4.4", "Accept": "application/json"},
        method="GET",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout_sec) as resp:
            code = int(getattr(resp, "status", 200) or 200)
            body = resp.read(2048).decode("utf-8", errors="ignore")
            if code == 200:
                try:
                    data = json.loads(body)
                    if isinstance(data, dict) and data.get("status") == "ok":
                        return PublicHealthResult(ok=True, status_code=200, is_tunnel_error=False)
                except Exception:
                    pass
                return PublicHealthResult(ok=True, status_code=200, is_tunnel_error=False)
            return PublicHealthResult(
                ok=False,
                status_code=code,
                is_tunnel_error=code in TUNNEL_ERROR_HTTP_CODES,
                error_detail=f"http_{code}",
            )
    except urllib.error.HTTPError as he:
        code = int(getattr(he, "code", 0) or 0)
        return PublicHealthResult(
            ok=False,
            status_code=code,
            is_tunnel_error=code in TUNNEL_ERROR_HTTP_CODES,
            error_detail=f"http_{code}",
        )
    except Exception as exc:
        return PublicHealthResult(
            ok=False,
            status_code=0,
            is_tunnel_error=False,
            error_detail=str(exc)[:160],
        )


class TunnelWatchdog:
    """Rate-limited, exponential-backoff watchdog for Cloudflare Tunnel process & zombie states."""

    def __init__(
        self,
        probe_interval_sec: float = 90.0,
        suspect_confirm_interval_sec: float = 15.0,
        process_heal_cooldown_sec: float = 60.0,
        base_cooldown_sec: float = 90.0,
        max_cooldown_sec: float = 600.0,
        public_fail_threshold: int = 2,
        log_window_sec: float = 180.0,
    ) -> None:
        self.probe_interval_sec = float(probe_interval_sec)
        self.suspect_confirm_interval_sec = float(suspect_confirm_interval_sec)
        self.process_heal_cooldown_sec = float(process_heal_cooldown_sec)
        self.base_cooldown_sec = float(base_cooldown_sec)
        self.max_cooldown_sec = float(max_cooldown_sec)
        self.public_fail_threshold = max(1, int(public_fail_threshold))
        self.log_window_sec = float(log_window_sec)

        self._last_probe_mono: float = 0.0
        self._last_heal_mono: float = 0.0
        self._consecutive_heals: int = 0
        self._public_tunnel_fail_streak: int = 0
        self._last_public_code: int = 0
        self._last_reason: str = ""
        self._degraded: bool = False
        self._degraded_label: str = ""

    def current_restart_cooldown(self) -> float:
        if self._consecutive_heals <= 0:
            return self.base_cooldown_sec
        return min(self.base_cooldown_sec * (2 ** (self._consecutive_heals - 1)), self.max_cooldown_sec)

    def reset_backoff(self) -> None:
        self._consecutive_heals = 0
        self._public_tunnel_fail_streak = 0
        self._last_public_code = 0
        self._last_reason = ""
        self._degraded = False
        self._degraded_label = ""

    def _clear_degraded(self) -> None:
        self._degraded = False
        self._degraded_label = ""
        self._last_reason = ""

    def evaluate(
        self,
        *,
        mcp_ok: bool,
        cf_ok: bool,
        cf_token_configured: bool,
        public_url: str,
        log_path: Path,
        enabled: bool = True,
        user_stopped: bool = False,
        healing: bool = False,
        now_mono: float | None = None,
        now_utc: float | None = None,
        probe_fn: Callable[[str], PublicHealthResult] | None = None,
    ) -> WatchdogDecision:
        now_m = float(now_mono) if now_mono is not None else time.monotonic()
        now_u = float(now_utc) if now_utc is not None else time.time()
        pub_url = str(public_url or "").strip()
        has_pub_url = pub_url.startswith("http://") or pub_url.startswith("https://")
        do_probe = probe_fn or probe_public_health

        # Never interfere if user stopped services, MCP itself is down, or tunnel is not configured
        if user_stopped or not mcp_ok or not cf_token_configured:
            self._clear_degraded()
            return WatchdogDecision(action="none")

        # Case 1: cloudflared process exited unexpectedly (existing v0.3.x behavior)
        if not cf_ok:
            self._clear_degraded()
            if healing:
                return WatchdogDecision(action="none", degraded=True, degraded_label="自愈拉起中...")
            elapsed = now_m - self._last_heal_mono if self._last_heal_mono > 0 else self.process_heal_cooldown_sec
            if elapsed >= self.process_heal_cooldown_sec:
                self._last_heal_mono = now_m
                return WatchdogDecision(
                    action="start_tunnel",
                    reason="process_exited",
                    summary_cn="检测到 cloudflared 进程意外退出，正在自动拉起隧道...",
                    degraded=True,
                    degraded_label="自愈拉起中...",
                )
            return WatchdogDecision(
                action="none",
                cooldown_remaining_sec=max(0.0, self.process_heal_cooldown_sec - elapsed),
            )

        # Case 2: cloudflared process is alive — check for zombie / 530 stale state if watchdog enabled
        if not enabled:
            self._clear_degraded()
            return WatchdogDecision(action="none")

        if healing:
            return WatchdogDecision(
                action="none",
                degraded=True,
                degraded_label="假死自愈中...",
            )

        log_rep = inspect_cloudflared_log(log_path, now_utc=now_u, window_sec=self.log_window_sec)

        # Decide whether to run public /health probe this tick
        since_probe = (now_m - self._last_probe_mono) if self._last_probe_mono > 0 else self.probe_interval_sec
        should_probe = False
        if has_pub_url:
            if since_probe >= self.probe_interval_sec:
                should_probe = True
            elif log_rep.log_suspect and since_probe >= self.suspect_confirm_interval_sec:
                should_probe = True

        pub_res: PublicHealthResult | None = None
        if should_probe:
            self._last_probe_mono = now_m
            pub_res = do_probe(pub_url)
            if pub_res.ok:
                self.reset_backoff()
                return WatchdogDecision(action="none", degraded=False)
            if pub_res.is_tunnel_error:
                self._public_tunnel_fail_streak += 1
                self._last_public_code = pub_res.status_code
            elif not log_rep.log_suspect:
                # Local transient network hiccup without tunnel 530 or log error: do not increment 530 streak
                pass

        # If logs show a brand-new registration after previous failure and no current suspect, recover cleanly
        if log_rep.recent_registered and not log_rep.log_suspect and self._public_tunnel_fail_streak == 0:
            self.reset_backoff()
            return WatchdogDecision(action="none", degraded=False)

        # Evaluate zombie restart triggers
        trigger_reason = ""
        trigger_summary = ""
        degraded_label = ""

        # Trigger A: Log suspect + public tunnel 530/5xx confirmed (0 false positives)
        if log_rep.log_suspect and (
            (pub_res is not None and pub_res.is_tunnel_error) or self._public_tunnel_fail_streak >= 1
        ):
            code = (pub_res.status_code if (pub_res and pub_res.is_tunnel_error) else self._last_public_code) or 530
            if log_rep.fake_ip_detected:
                trigger_reason = f"stale_fake_ip_http_{code}"
                trigger_summary = f"检测到隧道假死（Fake-IP 边缘缓存失效 + 公网 {code}），正在自动重启 cloudflared..."
                degraded_label = f"异常({code}·Fake-IP)"
            else:
                trigger_reason = f"{log_rep.reason}_http_{code}"
                trigger_summary = f"检测到隧道假死（边缘握手持续失败 + 公网 {code}），正在自动重启 cloudflared..."
                degraded_label = f"异常({code})"

        # Trigger B: Public endpoint returned 530/5xx consecutively (even if log rotated/silent)
        elif self._public_tunnel_fail_streak >= self.public_fail_threshold:
            code = self._last_public_code or 530
            trigger_reason = f"public_http_{code}_streak_{self._public_tunnel_fail_streak}"
            trigger_summary = f"检测到公网隧道连续 {self._public_tunnel_fail_streak} 次返回 {code}，正在自动重启 cloudflared..."
            degraded_label = f"异常({code})"

        # Trigger C: Severe Fake-IP / no-free-edge loop when public_url is missing or unreachable
        elif log_rep.log_suspect and (not has_pub_url or (log_rep.fake_ip_detected and log_rep.no_free_edge_count >= 3)):
            trigger_reason = log_rep.reason or "stale_edge_loop"
            if log_rep.fake_ip_detected:
                trigger_summary = "检测到隧道持续命中失效 Fake-IP 且无可用边缘节点，正在自动重启 cloudflared..."
                degraded_label = "异常(Fake-IP断连)"
            else:
                trigger_summary = "检测到隧道边缘地址耗尽/持续断连，正在自动重启 cloudflared..."
                degraded_label = "异常(边缘断连)"

        if not trigger_reason:
            # Soft degraded indicator when 1 public 530 or log suspect observed (waiting for confirmation)
            if self._public_tunnel_fail_streak >= 1:
                self._degraded = True
                self._degraded_label = f"波动({self._last_public_code or 530})"
                return WatchdogDecision(action="none", degraded=True, degraded_label=self._degraded_label)
            if log_rep.log_suspect:
                self._degraded = True
                self._degraded_label = "重连波动中"
                return WatchdogDecision(action="none", degraded=True, degraded_label=self._degraded_label)
            self._clear_degraded()
            return WatchdogDecision(action="none", degraded=False)

        # Enforce exponential backoff cooldown before restarting
        cooldown = self.current_restart_cooldown()
        elapsed = (now_m - self._last_heal_mono) if self._last_heal_mono > 0 else cooldown
        if elapsed < cooldown:
            rem = max(0.0, cooldown - elapsed)
            self._degraded = True
            self._degraded_label = degraded_label
            return WatchdogDecision(
                action="none",
                reason=trigger_reason,
                degraded=True,
                degraded_label=f"{degraded_label} · {int(rem)}s后重试",
                cooldown_remaining_sec=rem,
            )

        # Fire self-heal restart
        self._last_heal_mono = now_m
        self._consecutive_heals += 1
        self._public_tunnel_fail_streak = 0
        self._last_reason = trigger_reason
        self._degraded = True
        self._degraded_label = "假死自愈中..."
        return WatchdogDecision(
            action="restart_tunnel",
            reason=trigger_reason,
            summary_cn=trigger_summary,
            degraded=True,
            degraded_label="假死自愈中...",
        )
