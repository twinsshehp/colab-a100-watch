#!/usr/bin/env python3
"""Ban-safe Google Colab A100 off-peak sniper & continuous keepalive daemon.

Standalone version (zero third-party Python dependencies; requires `google-colab-cli`).

Key safety & reliability features:
1. Forces `COLAB_CLI_ASSIGN_RETRIES=0` so every probe sends exactly 1 clean POST request
   (the CLI defaults to 3 retries = 4 rapid POSTs per failed call, which can trigger
   Google's anti-abuse `outcome: 5 / DENYLISTED` lockouts on paid accounts).
2. Waits for an off-peak local time window (e.g., `--start-after 07:00` Beijing time).
3. Alternates `--gpu A100 --high-mem` and standard `--gpu A100` with polite randomized
   intervals (default 6--10 min).
4. Immediately aborts (circuit breaker) on any anti-abuse / denial signal (`403`,
   `outcome: 5`, `DENYLISTED`, `abuse`, `suspended`).
5. Once A100 is acquired, maintains lightweight kernel heartbeats via `colab exec -f`
   (catching `TimeoutExpired` when your GPU is busy running heavy jobs so the daemon
   never crashes or kills an active run), and separates `STOP` (stop daemon, keep A100)
   from `RELEASE` (stop daemon and run `colab stop`).
"""
from __future__ import annotations

import argparse
import json
import os
import platform
import random
import re
import shutil
import signal
import subprocess
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

BAN_PATTERNS = (
    '"outcome":5',
    "outcome: 5",
    "outcome:5",
    "denylisted",
    "403 forbidden",
    "account suspended",
    "suspected abusive",
    "abuse",
)


def log(msg: str) -> None:
    ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    print(f"[{ts}] [a100-watch] {msg}", flush=True)


def notify_desktop(title: str, message: str) -> None:
    """Best-effort desktop notification on macOS (osascript) or Linux (notify-send)."""
    try:
        sys_name = platform.system()
        if sys_name == "Darwin":
            st = title.replace('"', "'")
            sm = message.replace('"', "'")
            subprocess.run(
                ["osascript", "-e", f'display notification "{sm}" with title "{st}"'],
                check=False,
                timeout=10,
            )
        elif sys_name == "Linux" and shutil.which("notify-send"):
            subprocess.run(["notify-send", title, message], check=False, timeout=10)
    except Exception:
        pass


def resolve_colab_bin(explicit: str | None = None) -> str:
    if explicit:
        return explicit
    env_bin = os.environ.get("COLAB_BIN", "").strip()
    if env_bin:
        return env_bin
    found = shutil.which("colab")
    if found:
        return found
    fallback = Path.home() / ".local" / "bin" / "colab"
    if fallback.is_file():
        return str(fallback)
    return "colab"


def compute_wait_until(hhmm: str, now: datetime | None = None) -> datetime:
    cur = now or datetime.now()
    parts = hhmm.strip().split(":")
    if len(parts) != 2:
        raise ValueError(f"Invalid --start-after '{hhmm}', expected HH:MM (e.g. 07:00)")
    h, m = int(parts[0]), int(parts[1])
    if not (0 <= h <= 23 and 0 <= m <= 59):
        raise ValueError(f"Invalid hour/minute in '{hhmm}'")
    target = cur.replace(hour=h, minute=m, second=0, microsecond=0)
    if target <= cur:
        target += timedelta(days=1)
    return target


def looks_like_abuse_signal(text: str) -> bool:
    low = (text or "").lower()
    return any(p in low for p in BAN_PATTERNS)


def parse_usage(text: str) -> dict[str, Any]:
    data: dict[str, Any] = {}
    for line in (text or "").splitlines():
        if line.startswith("Current balance:"):
            raw = line.split(":", 1)[1].strip()
            data["balance_text"] = raw
            m = re.search(r"([0-9]+(?:\.[0-9]+)?)", raw)
            if m:
                data["balance"] = float(m.group(1))
        elif line.startswith("Usage rate:"):
            data["usage_rate"] = line.split(":", 1)[1].strip()
        elif line.startswith("Active assignments:"):
            raw = line.split(":", 1)[1].strip()
            try:
                data["active_assignments"] = int(raw)
            except ValueError:
                data["active_assignments"] = raw
    return data


def run_colab(
    colab_args: list[str],
    *,
    colab_bin: str,
    timeout: int = 60,
    extra_env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    if extra_env:
        env.update(extra_env)
    return subprocess.run(
        [colab_bin, *colab_args],
        env=env,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )


def probe_a100_once(
    session_name: str,
    high_mem: bool,
    *,
    colab_bin: str,
    timeout_sec: int = 75,
) -> tuple[str, str]:
    """Send 1 single clean A100 assign request (`COLAB_CLI_ASSIGN_RETRIES=0`).

    Returns `(status, detail)` where status in `{'ACQUIRED', 'UNAVAILABLE', 'BUSY', 'ABORT_RISK'}`.
    """
    args = ["new", "-s", session_name, "--gpu", "A100"]
    if high_mem:
        args.append("--high-mem")
    extra_env = {
        "COLAB_CLI_ASSIGN_RETRIES": "0",
        "COLAB_CLI_REQUEST_TIMEOUT": "60",
    }

    try:
        p = run_colab(args, colab_bin=colab_bin, timeout=timeout_sec, extra_env=extra_env)
        combined = f"{p.stdout}\n{p.stderr}".strip()
        if p.returncode == 0:
            return "ACQUIRED", combined
        if looks_like_abuse_signal(combined):
            return "ABORT_RISK", combined[:300]
        low = combined.lower()
        if "precondition failed" in low or "too many active sessions" in low:
            return "BUSY", combined[:240]
        return "UNAVAILABLE", combined[:240]
    except subprocess.TimeoutExpired:
        try:
            chk = run_colab(["sessions"], colab_bin=colab_bin, timeout=30)
            if chk.returncode == 0 and session_name in chk.stdout and "A100" in chk.stdout.upper():
                return "ACQUIRED", chk.stdout.strip()
        except subprocess.TimeoutExpired:
            pass
        return "UNAVAILABLE", f"Timed out after {timeout_sec}s"


def _safe_usage(colab_bin: str) -> dict[str, Any]:
    try:
        u = run_colab(["usage"], colab_bin=colab_bin, timeout=25)
        return parse_usage(u.stdout) if u.returncode == 0 else {}
    except subprocess.TimeoutExpired:
        return {}


def _check_vm_still_present(session_name: str, colab_bin: str) -> bool:
    """Non-blocking liveness check when the Jupyter kernel is busy running a user job."""
    try:
        ls_chk = run_colab(["ls", "-s", session_name], colab_bin=colab_bin, timeout=25)
        if ls_chk.returncode == 0:
            return True
    except subprocess.TimeoutExpired:
        pass
    try:
        ses_chk = run_colab(["sessions"], colab_bin=colab_bin, timeout=25)
        if ses_chk.returncode == 0 and session_name in ses_chk.stdout:
            return True
    except subprocess.TimeoutExpired:
        pass
    return False


def keepalive_loop(
    session_name: str,
    heartbeat_sec: int,
    max_hold_hours: float,
    release_on_ceiling: bool,
    state_dir: Path,
    *,
    colab_bin: str,
) -> int:
    """Keep acquired A100 alive until STOP/RELEASE flag or max_hold_hours ceiling."""
    state_dir.mkdir(parents=True, exist_ok=True)
    state_file = state_dir / "state.json"
    stop_flag = state_dir / "STOP"
    release_flag = state_dir / "RELEASE"
    stop_flag.unlink(missing_ok=True)
    release_flag.unlink(missing_ok=True)

    connect_url = ""
    try:
        url_p = run_colab(["url", "-s", session_name], colab_bin=colab_bin, timeout=25)
        if url_p.returncode == 0:
            connect_url = url_p.stdout.strip()
    except subprocess.TimeoutExpired:
        pass

    usage_info = _safe_usage(colab_bin)
    started = time.time()
    max_hold_sec = max_hold_hours * 3600.0 if max_hold_hours > 0 else float("inf")

    state: dict[str, Any] = {
        "status": "HOLDING_A100",
        "session": session_name,
        "connect_url": connect_url,
        "usage": usage_info,
        "acquired_at": datetime.now().isoformat(timespec="seconds"),
        "max_hold_hours": max_hold_hours,
        "stop_flag": str(stop_flag),
        "release_flag": str(release_flag),
    }
    state_file.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")

    log(
        f"A100 ACQUIRED (session={session_name})! "
        f"rate={usage_info.get('usage_rate', '?')} bal={usage_info.get('balance_text', '?')}"
    )
    if connect_url:
        log(f"Browser URL: {connect_url}")
    notify_desktop(
        "Google Colab A100 Acquired!",
        f"session={session_name} rate={usage_info.get('usage_rate', '?')}",
    )

    hb_code = (
        "import subprocess, time, pathlib\n"
        "pathlib.Path('/content/.a100_keepalive').write_text(str(time.time()))\n"
        "out = subprocess.check_output(\n"
        "    ['nvidia-smi', '--query-gpu=name,memory.used,memory.total,utilization.gpu', '--format=csv,noheader'],\n"
        "    text=True,\n"
        ").strip()\n"
        "print('A100_ALIVE', out)\n"
    )
    hb_script = state_dir / "keepalive_heartbeat.py"
    hb_script.write_text(hb_code, encoding="utf-8")

    consecutive_err = 0
    should_release = False
    last_reminder_h = 0.0

    try:
        while True:
            if release_flag.exists():
                log(f"RELEASE flag detected ({release_flag}); stopping A100 and exiting.")
                should_release = True
                break
            if stop_flag.exists():
                log(f"STOP flag detected ({stop_flag}); detaching daemon while keeping A100 alive.")
                break

            held_h = (time.time() - started) / 3600.0
            if (time.time() - started) >= max_hold_sec:
                log(f"Safety ceiling reached ({held_h:.2f}h >= {max_hold_hours}h); ending keepalive.")
                should_release = release_on_ceiling
                break

            exec_ok = False
            exec_out = ""
            exec_err = ""
            try:
                p = run_colab(
                    ["exec", "-s", session_name, "--timeout", "40", "-f", str(hb_script)],
                    colab_bin=colab_bin,
                    timeout=60,
                )
                exec_ok = p.returncode == 0
                exec_out = p.stdout.strip()
                exec_err = (p.stderr or p.stdout).strip()[:180]
            except subprocess.TimeoutExpired:
                exec_ok = False
                exec_err = "colab exec timed out after 60s (kernel likely busy)"

            if exec_ok:
                consecutive_err = 0
                u_info = _safe_usage(colab_bin)
                gpu_line = exec_out.splitlines()[-1] if exec_out else "OK"
                log(
                    f"[alive {held_h:.2f}h] {gpu_line} "
                    f"| bal={u_info.get('balance_text', '?')} rate={u_info.get('usage_rate', '?')}"
                )
                state["last_heartbeat"] = datetime.now().isoformat(timespec="seconds")
                state["held_hours"] = round(held_h, 2)
                state["usage"] = u_info
                state["kernel_state"] = "IDLE_OK"
                state_file.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
            else:
                # Never treat a busy kernel running a heavy GPU job as a dead VM
                if _check_vm_still_present(session_name, colab_bin):
                    consecutive_err = 0
                    u_info = _safe_usage(colab_bin)
                    log(
                        f"[alive {held_h:.2f}h] VM_ALIVE_KERNEL_BUSY ({exec_err}) "
                        f"| bal={u_info.get('balance_text', '?')} rate={u_info.get('usage_rate', '?')}"
                    )
                    state["last_heartbeat"] = datetime.now().isoformat(timespec="seconds")
                    state["held_hours"] = round(held_h, 2)
                    state["usage"] = u_info
                    state["kernel_state"] = "BUSY_ALIVE"
                    state_file.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
                else:
                    consecutive_err += 1
                    log(f"[alive {held_h:.2f}h] Heartbeat err #{consecutive_err} (session missing): {exec_err}")
                    if consecutive_err >= 5:
                        log("Lost A100 runtime after 5 consecutive failures with missing session.")
                        state["status"] = "LOST"
                        state_file.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
                        notify_desktop("Colab A100 Lost", f"session={session_name} disconnected")
                        return 1

            if held_h - last_reminder_h >= 2.0:
                last_reminder_h = held_h
                bal_txt = (state.get("usage") or {}).get("balance_text", "?")
                notify_desktop(
                    f"Colab A100 Running ({held_h:.1f}h)",
                    f"session={session_name} balance={bal_txt}",
                )

            slept = 0
            while slept < heartbeat_sec:
                if stop_flag.exists() or release_flag.exists():
                    break
                time.sleep(min(5, heartbeat_sec - slept))
                slept += 5
    finally:
        if should_release:
            log(f"Releasing A100 session '{session_name}'...")
            try:
                run_colab(["stop", "-s", session_name], colab_bin=colab_bin, timeout=45)
            except subprocess.TimeoutExpired:
                log("Warning: `colab stop` timed out; please verify `colab usage` manually.")
            state["status"] = "RELEASED"
            state["post_usage"] = _safe_usage(colab_bin)
            state["released_at"] = datetime.now().isoformat(timespec="seconds")
            state_file.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
            log(f"Post-release usage: {state['post_usage']}")
        elif state.get("status") == "HOLDING_A100":
            state["status"] = "DETACHED_ALIVE"
            state["detached_at"] = datetime.now().isoformat(timespec="seconds")
            state_file.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
            log(f"Daemon exited cleanly; A100 session '{session_name}' remains RUNNING.")
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description="Ban-safe Google Colab A100 off-peak sniper & keepalive daemon"
    )
    p.add_argument("--session", default="a100-keepalive", help="Colab session name")
    p.add_argument(
        "--start-after",
        default="",
        help="Wait until local HH:MM before probing (e.g., 07:00 Beijing off-peak)",
    )
    p.add_argument("--min-interval-min", type=float, default=6.0, help="Min minutes between probes (default 6)")
    p.add_argument("--max-interval-min", type=float, default=10.0, help="Max minutes between probes (default 10)")
    p.add_argument("--max-attempts", type=int, default=48, help="Max probe attempts before stopping (default 48)")
    p.add_argument("--heartbeat-sec", type=int, default=240, help="Keepalive heartbeat interval in seconds (default 240)")
    p.add_argument(
        "--max-hold-hours",
        type=float,
        default=6.0,
        help="Safety ceiling hours to hold A100 (default 6.0; set 0 for unlimited until RELEASE)",
    )
    p.add_argument(
        "--no-release-on-ceiling",
        action="store_true",
        help="Detach daemon without stopping A100 when max-hold-hours is reached",
    )
    p.add_argument(
        "--state-dir",
        default=str(Path.home() / ".colab-a100-watch"),
        help="Directory for state.json, heartbeat script, and STOP/RELEASE flags",
    )
    p.add_argument("--colab-bin", default="", help="Optional explicit path to `colab` CLI executable")
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    colab_bin = resolve_colab_bin(args.colab_bin or None)
    state_dir = Path(args.state_dir).expanduser()
    state_dir.mkdir(parents=True, exist_ok=True)
    state_file = state_dir / "state.json"
    stop_flag = state_dir / "STOP"
    release_flag = state_dir / "RELEASE"
    stop_flag.unlink(missing_ok=True)
    release_flag.unlink(missing_ok=True)

    def _sig(signum, _frame):
        log(f"Received signal {signum}; exiting cleanly.")
        raise SystemExit(0)

    signal.signal(signal.SIGTERM, _sig)
    signal.signal(signal.SIGINT, _sig)

    log(
        f"Started: session={args.session} interval={args.min_interval_min}-{args.max_interval_min}m "
        f"max_attempts={args.max_attempts} max_hold_hours={args.max_hold_hours} "
        f"release_on_ceiling={not args.no_release_on_ceiling} state_dir={state_dir}"
    )

    if args.start_after:
        target = compute_wait_until(args.start_after)
        log(f"Waiting for off-peak window {target.strftime('%Y-%m-%d %H:%M:%S')}...")
        state_file.write_text(
            json.dumps(
                {
                    "status": "WAITING_WINDOW",
                    "pid": os.getpid(),
                    "start_at": target.isoformat(timespec="seconds"),
                    "session": args.session,
                    "max_attempts": args.max_attempts,
                    "max_hold_hours": args.max_hold_hours,
                    "stop_flag": str(stop_flag),
                    "release_flag": str(release_flag),
                },
                ensure_ascii=False,
                indent=2,
            ),
            encoding="utf-8",
        )
        while datetime.now() < target:
            if stop_flag.exists() or release_flag.exists():
                log("STOP/RELEASE flag set while waiting; exiting.")
                return 0
            time.sleep(min(30, max(1, (target - datetime.now()).total_seconds())))

    for attempt in range(1, args.max_attempts + 1):
        if stop_flag.exists() or release_flag.exists():
            log("STOP/RELEASE flag set; stopping probe loop.")
            return 0

        high_mem = (attempt % 2 == 1)  # Alternate --high-mem and Standard
        shape_label = "High-RAM" if high_mem else "Standard"

        state_file.write_text(
            json.dumps(
                {
                    "status": "PROBING",
                    "pid": os.getpid(),
                    "attempt": attempt,
                    "max_attempts": args.max_attempts,
                    "shape": shape_label,
                    "last_probe_at": datetime.now().isoformat(timespec="seconds"),
                    "stop_flag": str(stop_flag),
                    "release_flag": str(release_flag),
                },
                ensure_ascii=False,
                indent=2,
            ),
            encoding="utf-8",
        )

        # Avoid colliding with an already running GPU session
        u_info = _safe_usage(colab_bin)
        if u_info.get("active_assignments", 0) and int(u_info["active_assignments"]) > 0:
            try:
                ses_chk = run_colab(["sessions"], colab_bin=colab_bin, timeout=25)
                if ses_chk.returncode == 0 and args.session in ses_chk.stdout and "A100" in ses_chk.stdout.upper():
                    log(f"Found existing live A100 session '{args.session}'; resuming keepalive!")
                    return keepalive_loop(
                        session_name=args.session,
                        heartbeat_sec=args.heartbeat_sec,
                        max_hold_hours=args.max_hold_hours,
                        release_on_ceiling=not args.no_release_on_ceiling,
                        state_dir=state_dir,
                        colab_bin=colab_bin,
                    )
            except subprocess.TimeoutExpired:
                pass
            log(f"Attempt {attempt}/{args.max_attempts}: skipping (account already has an active assignment).")
        else:
            log(f"Attempt {attempt}/{args.max_attempts}: probing A100 ({shape_label}) with 1 clean request...")
            st, detail = probe_a100_once(args.session, high_mem=high_mem, colab_bin=colab_bin)
            log(f"  -> {st}: {detail[:180]}")
            if st == "ACQUIRED":
                return keepalive_loop(
                    session_name=args.session,
                    heartbeat_sec=args.heartbeat_sec,
                    max_hold_hours=args.max_hold_hours,
                    release_on_ceiling=not args.no_release_on_ceiling,
                    state_dir=state_dir,
                    colab_bin=colab_bin,
                )
            if st == "ABORT_RISK":
                log("SAFETY ABORT: detected potential anti-abuse/denylist signal; stopping immediately!")
                notify_desktop("Colab A100 Watch Aborted", "Anti-abuse signal detected; stopped to protect account")
                return 2

        if attempt < args.max_attempts:
            wait_s = random.uniform(args.min_interval_min * 60.0, args.max_interval_min * 60.0)
            log(f"Cooling down {wait_s / 60.0:.1f} min before next polite probe...")
            slept = 0.0
            while slept < wait_s:
                if stop_flag.exists() or release_flag.exists():
                    return 0
                step = min(10.0, wait_s - slept)
                time.sleep(step)
                slept += step

    log("Max attempts reached without acquiring A100.")
    state_file.write_text(
        json.dumps(
            {
                "status": "EXHAUSTED",
                "pid": os.getpid(),
                "attempts": args.max_attempts,
                "finished_at": datetime.now().isoformat(timespec="seconds"),
            },
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )
    notify_desktop("Colab A100 Watch Finished", f"Completed {args.max_attempts} off-peak probes")
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
