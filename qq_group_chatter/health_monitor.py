"""P3 local sampling, transition alerts and recovery. No message sends or model calls."""
from __future__ import annotations

import asyncio
from contextlib import closing
from datetime import datetime
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import time

from . import observability as obs
from .telemetry import Ledger
from .time_utils import LOCAL_TIMEZONE

PATH = Path("logs/observability.sqlite3")

# Return only counters and allowlisted Windows event IDs, never event messages.
WINDOWS = r"""
$ErrorActionPreference="Stop"
$os=Get-CimInstance Win32_OperatingSystem
$cpu=Get-CimInstance Win32_PerfFormattedData_PerfOS_Processor -Filter "Name='_Total'"
$net=Get-CimInstance Win32_PerfFormattedData_Tcpip_NetworkInterface
$events=@(Get-WinEvent -FilterHashtable @{LogName='System';Id=41,6008,1001,18,7,51,129,153;StartTime=(Get-Date).AddMinutes(-15)} -MaxEvents 80 -ErrorAction SilentlyContinue |
 Where-Object {$_.ProviderName -in 'Microsoft-Windows-Kernel-Power','EventLog','Microsoft-Windows-WER-SystemErrorReporting','Microsoft-Windows-WHEA-Logger','disk','storahci','stornvme'} |
 ForEach-Object {@{number=$_.RecordId;code=$_.Id;at=$_.TimeCreated.ToUniversalTime().ToString('o')}})
@{cpu=[int]$cpu.PercentProcessorTime;memory=[math]::Round(100*(1-$os.FreePhysicalMemory/$os.TotalVisibleMemorySize),1);
uptime=[int]((Get-Date)-$os.LastBootUpTime).TotalSeconds;
network_rx_kbps=[int](($net|Measure-Object BytesReceivedPersec -Sum).Sum/1024);
network_tx_kbps=[int](($net|Measure-Object BytesSentPersec -Sum).Sum/1024);
qq=@(Get-Process QQ -ErrorAction SilentlyContinue).Count;
neronet=@(Get-CimInstance Win32_Process -Filter "Name='node.exe'" | Where-Object {$_.ExecutablePath -match 'NeroNet' -or $_.CommandLine -match 'NeroNet'}).Count;
events=$events} | ConvertTo-Json -Compress -Depth 4
"""


def windows_sample():
    raw = subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", WINDOWS],
                         capture_output=True, check=True, timeout=15).stdout
    return json.loads(raw)


def sample(path, mailbox):
    disk = shutil.disk_usage(path.resolve().parent if path.parent.exists() else Path.cwd())
    fields = dict(disk=round(disk.used*100/disk.total, 2))
    if os.name == "nt":
        try:
            fields.update(windows_sample())
        except (ValueError, OSError, subprocess.SubprocessError):
            fields["error_type"] = "WindowsSampleFailed"
    if path.exists():
        try:
            with closing(sqlite3.connect(path.resolve().as_uri()+"?mode=ro", uri=True, timeout=.3)) as db:
                fields["model_errors"] = db.execute(
                    "SELECT count(*) FROM events WHERE event='model_failed' AND t>?", (time.time()-300,)).fetchone()[0]
                last = db.execute("SELECT max(t) FROM events WHERE event='worker_poll'").fetchone()[0]
                if last:
                    fields["worker_age"] = round(time.time()-last)
        except sqlite3.Error:
            fields["error_type"] = "LedgerSampleFailed"
    if mailbox and mailbox.exists():
        try:
            with closing(sqlite3.connect(mailbox.resolve().as_uri()+"?mode=ro", uri=True, timeout=.3)) as db:
                fields["waiting"] = db.execute("SELECT count(*) FROM jobs WHERE result IS NULL").fetchone()[0]
                fields["count"] = db.execute("SELECT count(*) FROM jobs WHERE result IS NULL AND expires>?",
                                              (time.time(),)).fetchone()[0]
        except sqlite3.Error:
            fields["error_type"] = "QueueSampleFailed"
    return fields


class Alerts:
    def __init__(self):
        self.active = set()
        self.counts = {}
        self.seen = set()

    def check(self, code, failed, limit=2):
        if failed is None:
            return
        self.counts[code] = (self.counts.get(code, 0)+1) if failed else 0
        if self.counts[code] >= limit and code not in self.active:
            self.active.add(code)
            obs.log_event("alert", code=code)
        if not failed and code in self.active:
            self.active.remove(code)
            obs.log_event("recovered", code=code)

    def observe(self, fields):
        events = fields.pop("events", [])
        for event in events:
            if event["number"] not in self.seen:
                obs.log_event("windows_event", code="win_"+str(event["code"]), at=event["at"])
        if events:
            self.seen = {ev["number"] for ev in events}
        self.check("transport_offline", not fields["connections"])
        self.check("qq_offline", fields.get("status") == "offline" if fields["connections"] else None)
        self.check("status_unknown", fields.get("status") == "unknown" if fields["connections"] else None)
        self.check("model_errors", fields["model_errors"] >= 3 if "model_errors" in fields else None, 1)
        self.check("sampler_error", bool(fields.get("error_type")))
        self.check("queue_stalled", fields["waiting"] > 0 and not fields["count"]
                   and fields.get("worker_age", 301) > 300 if "count" in fields else None, 5)
        for name, threshold in (("disk", 90), ("cpu", 95), ("memory", 90), ("lag_ms", 2000)):
            self.check(name+"_high", fields[name] >= threshold if name in fields else None)
        obs.log_event("host_sample", **fields)


async def watch(ledger, get_bots, mailbox, transport):
    alerts = Alerts()
    previous = 0
    while True:
        try:
            tick = time.monotonic()
            await asyncio.sleep(1)
            lag = (time.monotonic()-tick-1)*1000
            bots = list(get_bots().values())
            status = "unknown"
            if bots and transport == "onebot":
                try:
                    result = await asyncio.wait_for(bots[0].call_api("get_status"), timeout=5)
                    if isinstance(result.get("online"), bool):
                        status = "online" if result["online"] and result.get("good") is not False else "offline"
                except Exception:
                    pass
            fields = await asyncio.to_thread(sample, ledger.path, mailbox)
            alerts.check("telemetry_loss", ledger.dropped > previous or not ledger.thread.is_alive(), 1)
            previous = ledger.dropped
            fields.update(connections=len(bots), dropped=previous, lag_ms=max(0, round(lag, 1)),
                          status=status if transport == "onebot" else "unsupported")
            alerts.observe(fields)
        except Exception as exc:
            obs.record_error("monitor", exc)
        await asyncio.sleep(59)


async def start(get_bots, application, transport):
    try:
        from .agent.tools import setting
        if setting("OBSERVABILITY_ENABLED", "true").lower() == "false":
            return
        ledger = Ledger(PATH, days=int(setting("OBSERVABILITY_DAYS", "31")))
        try:
            obs._revision = (await asyncio.to_thread(subprocess.check_output, ["git", "rev-parse", "HEAD"],
                                                    timeout=3, stderr=subprocess.DEVNULL)).decode().strip()
        except (OSError, subprocess.SubprocessError):
            obs._revision = None
        delivery = getattr(getattr(application.orchestrator, "live_rsi", None), "delivery", None)
        ledger.thread.start()
        obs._ledger = ledger
        return asyncio.create_task(watch(ledger, get_bots, delivery.queue.path if delivery else None, transport))
    except Exception as exc:
        obs.record_error("monitor_start", exc)


async def stop(task):
    if task:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    ledger, obs._ledger = obs._ledger, None
    if ledger:
        await asyncio.to_thread(ledger.close)
