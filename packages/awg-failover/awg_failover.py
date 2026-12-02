#!/usr/bin/env python3
"""Event-driven IPv4 TSPU failover daemon for AmneziaWG on bram."""

from __future__ import annotations

import argparse
import dataclasses
import datetime
import html
import http.client
import json
import os
import re
import signal
import socket
import ssl
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any


BLOCKED_VERDICTS = frozenset({"tspu_block", "cdn_block", "sni_block", "dns_spoofing"})
OK_VERDICTS = frozenset({"ok", "whitelist"})
MSK_TZ = datetime.timezone(datetime.timedelta(hours=3))
CHECK_TARGET_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9.:_-]{0,126}$")


@dataclass(frozen=True)
class ExtraTunnel:
    interface: str
    label: str
    peer_public_key: str
    tunnel_local_ip: str
    tunnel_peer_ip: str


@dataclass(frozen=True)
class WolTarget:
    id: str
    label: str
    mac: str
    ip: str
    broadcast_ip: str = "192.168.1.254"
    port: int = 9


@dataclass(frozen=True)
class Config:
    interface: str
    wan_interface: str
    gateway: str
    fw_mark: str
    route_table: int
    policy_rule_priority: int
    candidates: tuple[str, ...]
    peer_public_key: str
    peer_endpoint: str
    peer_wan_ip: str
    tunnel_local_ip: str
    tunnel_peer_ip: str
    snat_subnet: str
    nft_table: str
    nft_chain: str
    wan_probe_targets: tuple[str, ...]
    check_interval_seconds: int
    failure_threshold: int
    handshake_max_age_seconds: int
    cooldown_seconds: int
    recovery_wait_seconds: int
    cheburcheck_base_url: str
    cheburcheck_timeout_seconds: int
    state_file: Path
    telegram_bot_token_cred: str | None
    telegram_chat_id_cred: str | None
    cheburcheck_api_token_cred: str | None
    extra_tunnels: tuple[ExtraTunnel, ...] = ()
    wol_targets: tuple[WolTarget, ...] = ()
    wol_wake_timeout_seconds: int = 45
    telegram_bot_commands: bool = True


@dataclass(frozen=True)
class CheburcheckResult:
    target: str
    available: bool
    blocked: bool
    list_blocked: bool
    probe_ok: int
    probe_blocked: int
    probe_uncertain: int
    verdicts_summary: str
    error: str | None = None
    geo_summary: str = ""
    provider_details: tuple[str, ...] = ()


@dataclass(frozen=True)
class ProbeReport:
    ip: str
    broom_ping_ok: bool
    broom_rtt_ms: float | None
    cheburcheck: CheburcheckResult


@dataclass(frozen=True)
class TunnelSnapshot:
    interface: str
    label: str
    healthy: bool
    rtt_ms: float | None
    handshake_age_sec: float | None
    endpoint: str | None
    rx_bytes: int | None
    tx_bytes: int | None
    rx_bps: float | None = None
    tx_bps: float | None = None


@dataclass(frozen=True)
class SystemMetrics:
    hostname: str
    kernel: str
    uptime_sec: float
    load1: float
    load5: float
    load15: float
    cpu_count: int
    cpu_percent: float | None
    mem_used_bytes: int
    mem_total_bytes: int
    swap_used_bytes: int
    swap_total_bytes: int
    disk_used_bytes: int
    disk_total_bytes: int
    wan_interface: str
    wan_rx_bytes: int | None
    wan_tx_bytes: int | None
    wan_rx_bps: float | None
    wan_tx_bps: float | None
    conntrack_count: int | None
    conntrack_max: int | None


@dataclass
class FailoverState:
    active_ip: str
    last_switch_ts: float = 0.0
    last_alert_ts: float = 0.0
    last_alert_kind: str = ""


def load_config(path: Path) -> Config:
    raw = json.loads(path.read_text(encoding="utf-8"))
    candidates = tuple(raw["candidates"])
    if not candidates:
        raise ValueError("candidates must be non-empty")
    extra_tunnels = tuple(
        ExtraTunnel(
            interface=str(t["interface"]),
            label=str(t.get("label") or t["interface"]),
            peer_public_key=str(t["peerPublicKey"]),
            tunnel_local_ip=str(t["tunnelLocalIp"]),
            tunnel_peer_ip=str(t["tunnelPeerIp"]),
        )
        for t in raw.get("extraTunnels", [])
    )
    wol_targets = tuple(
        WolTarget(
            id=str(w["id"]).lower(),
            label=str(w.get("label") or w["id"]),
            mac=str(w["mac"]).upper(),
            ip=str(w["ip"]),
            broadcast_ip=str(w.get("broadcastIp", "192.168.1.254")),
            port=int(w.get("port", 9)),
        )
        for w in raw.get("wolTargets", [])
    )
    return Config(
        interface=raw["interface"],
        wan_interface=raw["wanInterface"],
        gateway=raw["gateway"],
        fw_mark=str(raw["fwMark"]),
        route_table=int(raw["routeTable"]),
        policy_rule_priority=int(raw.get("policyRulePriority", 100)),
        candidates=candidates,
        peer_public_key=raw["peerPublicKey"],
        peer_endpoint=raw["peerEndpoint"],
        peer_wan_ip=raw["peerWanIp"],
        tunnel_local_ip=raw["tunnelLocalIp"],
        tunnel_peer_ip=raw["tunnelPeerIp"],
        snat_subnet=raw["snatSubnet"],
        nft_table=raw["nftTable"],
        nft_chain=raw["nftChain"],
        wan_probe_targets=tuple(raw.get("wanProbeTargets", ["9.9.9.10", "1.1.1.1"])),
        check_interval_seconds=int(raw.get("checkIntervalSeconds", 30)),
        failure_threshold=int(raw.get("failureThreshold", 3)),
        handshake_max_age_seconds=int(raw.get("handshakeMaxAgeSeconds", 180)),
        cooldown_seconds=int(raw.get("cooldownSeconds", 900)),
        recovery_wait_seconds=int(raw.get("recoveryWaitSeconds", 20)),
        cheburcheck_base_url=raw.get("cheburcheckBaseUrl", "https://cheburcheck.ru/api/v1").rstrip("/"),
        cheburcheck_timeout_seconds=int(raw.get("cheburcheckTimeoutSeconds", 35)),
        state_file=Path(raw.get("stateFile", "/var/lib/awg-failover/state.json")),
        telegram_bot_token_cred=raw.get("telegramBotTokenCredential"),
        telegram_chat_id_cred=raw.get("telegramChatIdCredential"),
        cheburcheck_api_token_cred=raw.get("cheburcheckApiTokenCredential"),
        extra_tunnels=extra_tunnels,
        wol_targets=wol_targets,
        wol_wake_timeout_seconds=int(raw.get("wolWakeTimeoutSeconds", 45)),
        telegram_bot_commands=bool(raw.get("telegramBotCommands", True)),
    )


def read_optional_credential(cred_dir: Path | None, name: str | None) -> str | None:
    if not cred_dir or not name:
        return None
    p = cred_dir / name
    if not p.exists():
        return None
    val = p.read_text(encoding="utf-8").strip()
    return val or None


def log(msg: str) -> None:
    ts = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    sys.stderr.write(f"[{ts}] {msg}\n")
    sys.stderr.flush()


def load_state(cfg: Config) -> FailoverState:
    if cfg.state_file.exists():
        try:
            data = json.loads(cfg.state_file.read_text(encoding="utf-8"))
            active = str(data.get("active_ip", ""))
            if active in cfg.candidates:
                return FailoverState(
                    active_ip=active,
                    last_switch_ts=float(data.get("last_switch_ts", 0.0)),
                    last_alert_ts=float(data.get("last_alert_ts", 0.0)),
                    last_alert_kind=str(data.get("last_alert_kind", "")),
                )
        except Exception as exc:
            log(f"WARN: could not parse state file {cfg.state_file}: {exc}")
    return FailoverState(active_ip=cfg.candidates[0])


def save_state(cfg: Config, state: FailoverState) -> None:
    cfg.state_file.parent.mkdir(parents=True, exist_ok=True)
    tmp = cfg.state_file.with_suffix(".tmp")
    tmp.write_text(json.dumps(dataclasses.asdict(state), indent=2) + "\n", encoding="utf-8")
    tmp.replace(cfg.state_file)


def run_cmd(args: list[str], stdin_text: str | None = None, timeout: int = 15) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        args,
        input=stdin_text,
        text=True,
        capture_output=True,
        timeout=timeout,
        check=False,
    )


RTT_RE = re.compile(r"rtt min/avg/max/mdev = [0-9.]+/([0-9.]+)/")


def ping_ipv4(target: str, source_ip: str | None = None, count: int = 2, timeout: int = 2) -> tuple[bool, float | None]:
    cmd = ["ping", "-4", "-c", str(count), "-W", str(timeout), "-i", "0.3"]
    if source_ip:
        cmd.extend(["-I", source_ip])
    cmd.append(target)
    res = run_cmd(cmd, timeout=max(5, count * timeout + 3))
    if res.returncode != 0:
        return False, None
    m = RTT_RE.search(res.stdout)
    return True, (float(m.group(1)) if m else None)


def ping_ipv6(target: str, count: int = 2, timeout: int = 2) -> bool:
    cmd = ["ping", "-6", "-c", str(count), "-W", str(timeout), "-i", "0.3", target]
    res = run_cmd(cmd, timeout=max(5, count * timeout + 3))
    return res.returncode == 0


def parse_latest_handshake(awg_output: str, peer_public_key: str) -> int | None:
    for line in awg_output.splitlines():
        parts = line.strip().split()
        if len(parts) >= 2 and parts[0] == peer_public_key:
            try:
                ts = int(parts[1])
                return ts if ts > 0 else None
            except ValueError:
                return None
    return None


def get_handshake_age(cfg: Config, now: float | None = None) -> float | None:
    res = run_cmd(["awg", "show", cfg.interface, "latest-handshakes"], timeout=5)
    if res.returncode != 0:
        return None
    ts = parse_latest_handshake(res.stdout, cfg.peer_public_key)
    if ts is None:
        return None
    cur = time.time() if now is None else now
    return max(0.0, cur - ts)


def check_tunnel_health(cfg: Config) -> tuple[bool, float | None, float | None]:
    ping_ok, rtt = ping_ipv4(cfg.tunnel_peer_ip, source_ip=cfg.tunnel_local_ip, count=2, timeout=2)
    hs_age = get_handshake_age(cfg)
    if ping_ok:
        return True, rtt, hs_age
    return False, None, hs_age


def check_wan_health(cfg: Config, active_ip: str) -> bool:
    for target in cfg.wan_probe_targets:
        ok, _ = ping_ipv4(target, source_ip=active_ip, count=2, timeout=2)
        if ok:
            return True
    # Also try IPv6 Quad9 in case active IPv4 itself is experiencing issues.
    return ping_ipv6("2620:fe::10", count=2, timeout=2)


def normalize_fwmark_int(fw_mark: str) -> int:
    return int(fw_mark, 0)


def build_nft_snat_script(cfg: Config, ip: str) -> str:
    return (
        f"flush chain {cfg.nft_table} {cfg.nft_chain}\n"
        f'add rule {cfg.nft_table} {cfg.nft_chain} oifname "{cfg.wan_interface}" '
        f"ip saddr {cfg.snat_subnet} snat ip to {ip}\n"
    )


def get_live_route_src(table: str | int) -> str | None:
    res = run_cmd(["ip", "-4", "route", "show", "default", "table", str(table)], timeout=5)
    if res.returncode != 0:
        return None
    m = re.search(r"\bsrc\s+([0-9.]+)\b", res.stdout)
    return m.group(1) if m else None


def get_live_nft_snat_ip(cfg: Config) -> str | None:
    table_parts = cfg.nft_table.split()
    res = run_cmd(["nft", "list", "chain", *table_parts, cfg.nft_chain], timeout=5)
    if res.returncode != 0:
        return None
    m = re.search(r"\bsnat ip to ([0-9.]+)\b", res.stdout)
    return m.group(1) if m else None


def has_fwmark_rule(cfg: Config) -> bool:
    res = run_cmd(["ip", "-4", "rule", "show"], timeout=5)
    if res.returncode != 0:
        return False
    mark_int = normalize_fwmark_int(cfg.fw_mark)
    mark_hex = hex(mark_int)
    pattern = re.compile(
        rf"^{cfg.policy_rule_priority}:\s+.*\bfwmark\s+(?:{re.escape(mark_hex)}|{mark_int})\b.*\blookup\s+{cfg.route_table}\b"
    )
    return any(pattern.search(line.strip()) for line in res.stdout.splitlines())


def apply_active_ip(cfg: Config, ip: str, reset_peer_endpoint: bool = True) -> None:
    if not has_fwmark_rule(cfg):
        res = run_cmd(
            [
                "ip",
                "-4",
                "rule",
                "add",
                "priority",
                str(cfg.policy_rule_priority),
                "fwmark",
                cfg.fw_mark,
                "lookup",
                str(cfg.route_table),
            ]
        )
        if res.returncode != 0:
            raise RuntimeError(f"ip rule add failed: {res.stderr.strip()}")

    for route_args in (
        [
            "ip",
            "-4",
            "route",
            "replace",
            "default",
            "via",
            cfg.gateway,
            "dev",
            cfg.wan_interface,
            "onlink",
            "src",
            ip,
            "table",
            str(cfg.route_table),
        ],
        [
            "ip",
            "-4",
            "route",
            "replace",
            "default",
            "via",
            cfg.gateway,
            "dev",
            cfg.wan_interface,
            "onlink",
            "src",
            ip,
        ],
    ):
        res = run_cmd(route_args)
        if res.returncode != 0:
            raise RuntimeError(f"{' '.join(route_args)} failed: {res.stderr.strip()}")

    nft_script = build_nft_snat_script(cfg, ip)
    res = run_cmd(["nft", "-f", "-"], stdin_text=nft_script)
    if res.returncode != 0:
        raise RuntimeError(f"nft SNAT update failed: {res.stderr.strip()}")

    if reset_peer_endpoint:
        # Re-setting the peer endpoint clears WireGuard/AmneziaWG's cached
        # peer->endpoint.src4 so the next datagram immediately uses the new
        # source IP from table 110 without restarting the interface.
        res = run_cmd(
            [
                "awg",
                "set",
                cfg.interface,
                "peer",
                cfg.peer_public_key,
                "endpoint",
                cfg.peer_endpoint,
            ]
        )
        if res.returncode != 0:
            raise RuntimeError(f"awg set endpoint failed: {res.stderr.strip()}")


def reconcile_active_ip(cfg: Config, active_ip: str) -> bool:
    table_src = get_live_route_src(cfg.route_table)
    main_src = get_live_route_src("main")
    nft_ip = get_live_nft_snat_ip(cfg)
    rule_ok = has_fwmark_rule(cfg)
    if table_src == active_ip and main_src == active_ip and nft_ip == active_ip and rule_ok:
        return False
    log(
        f"Reconciling routing/SNAT to {active_ip} "
        f"(table={table_src}, main={main_src}, nft={nft_ip}, rule={rule_ok})"
    )
    apply_active_ip(cfg, active_ip, reset_peer_endpoint=(table_src != active_ip))
    return True


def _https_connect_prefer_ipv6(host: str, port: int, timeout: int) -> http.client.HTTPSConnection:
    """Open an HTTPSConnection preferring IPv6 so a banned active IPv4 does not block API calls."""
    ctx = ssl.create_default_context()
    last_exc: Exception | None = None
    for family in (socket.AF_INET6, socket.AF_INET):
        try:
            infos = socket.getaddrinfo(host, port, family, socket.SOCK_STREAM)
        except OSError as exc:
            last_exc = exc
            continue
        for af, socktype, proto, _canon, sockaddr in infos:
            sock: socket.socket | None = None
            try:
                sock = socket.socket(af, socktype, proto)
                sock.settimeout(timeout)
                sock.connect(sockaddr)
                tls_sock = ctx.wrap_socket(sock, server_hostname=host)
                conn = http.client.HTTPSConnection(host, port, timeout=timeout, context=ctx)
                conn.sock = tls_sock
                return conn
            except OSError as exc:
                last_exc = exc
                if sock is not None:
                    try:
                        sock.close()
                    except OSError:
                        pass
    raise OSError(f"Could not connect to {host}:{port}: {last_exc}")


def redact_secrets(text: str, *secrets: str | None) -> str:
    out = text
    for sec in secrets:
        if sec:
            out = out.replace(sec, "<redacted>")
    return out


def parse_cheburcheck_sse_details(lines: list[str]) -> tuple[int, int, int, str, tuple[str, ...]]:
    """Parse Cheburcheck /api/v1/probe/<id> SSE lines into (ok, blocked, uncertain, summary, details)."""
    event_name: str | None = None
    data_lines: list[str] = []
    ok_count = 0
    blocked_count = 0
    uncertain_count = 0
    non_ok_details: list[str] = []
    all_details: list[str] = []

    def flush() -> bool:
        nonlocal event_name, data_lines, ok_count, blocked_count, uncertain_count
        if not event_name and not data_lines:
            return False
        raw_data = "\n".join(data_lines).strip()
        ev = event_name or "message"
        event_name = None
        data_lines = []
        if ev == "done":
            return True
        if ev != "result" or not raw_data:
            return False
        try:
            payload = json.loads(raw_data)
        except json.JSONDecodeError:
            return False
        verdicts = set(payload.get("verdicts") or [])
        provider = payload.get("provider") or payload.get("region") or f"probe#{payload.get('probe_id', '?')}"
        verdict_str = ",".join(sorted(verdicts)) if verdicts else "unknown"
        if verdicts & BLOCKED_VERDICTS:
            blocked_count += 1
            non_ok_details.append(f"{provider}:{verdict_str}")
            all_details.append(f"🔴 {provider}: {verdict_str}")
        elif verdicts & OK_VERDICTS:
            ok_count += 1
            all_details.append(f"🟢 {provider}: {verdict_str}")
        else:
            uncertain_count += 1
            if verdicts:
                non_ok_details.append(f"{provider}:{verdict_str}")
            all_details.append(f"🟡 {provider}: {verdict_str}")
        return False

    for raw_line in lines:
        line = raw_line.rstrip("\r\n")
        if line == "":
            if flush():
                break
            continue
        if line.startswith(":"):
            continue
        if line.startswith("event:"):
            event_name = line[6:].strip()
        elif line.startswith("data:"):
            data_lines.append(line[5:].lstrip())
    else:
        flush()

    summary = f"probes ok={ok_count}, blocked={blocked_count}, uncertain={uncertain_count}"
    if non_ok_details:
        summary += f" ({'; '.join(non_ok_details[:4])})"
    priority = {"🔴": 0, "🟡": 1, "🟢": 2}
    ordered_details = tuple(sorted(all_details, key=lambda d: priority.get(d[:1], 3)))
    return ok_count, blocked_count, uncertain_count, summary, ordered_details


def parse_cheburcheck_sse_lines(lines: list[str]) -> tuple[int, int, int, str]:
    """Parse Cheburcheck /api/v1/probe/<id> SSE stream lines into (ok, blocked, uncertain, summary)."""
    ok_c, blk_c, unc_c, summary, _ = parse_cheburcheck_sse_details(lines)
    return ok_c, blk_c, unc_c, summary


def query_cheburcheck(cfg: Config, target_ip: str, api_token: str | None) -> CheburcheckResult:
    parsed = urllib.parse.urlsplit(cfg.cheburcheck_base_url)
    host = parsed.hostname or "cheburcheck.ru"
    port = parsed.port or 443
    base_path = parsed.path.rstrip("/")
    headers = {"User-Agent": "awg-failover/0.2", "Accept": "application/json"}

    try:
        conn = _https_connect_prefer_ipv6(host, port, timeout=10)
        try:
            check_path = f"{base_path}/check?target={urllib.parse.quote(target_ip, safe='')}"
            conn.request("GET", check_path, headers=headers)
            resp = conn.getresponse()
            body = resp.read().decode("utf-8", errors="replace")
            if resp.status != 200:
                return CheburcheckResult(
                    target=target_ip,
                    available=False,
                    blocked=False,
                    list_blocked=False,
                    probe_ok=0,
                    probe_blocked=0,
                    probe_uncertain=0,
                    verdicts_summary=f"HTTP {resp.status}",
                    error=f"check HTTP {resp.status}",
                )
            check_data = json.loads(body)
        finally:
            conn.close()
    except Exception as exc:
        return CheburcheckResult(
            target=target_ip,
            available=False,
            blocked=False,
            list_blocked=False,
            probe_ok=0,
            probe_blocked=0,
            probe_uncertain=0,
            verdicts_summary="unavailable",
            error=redact_secrets(str(exc), api_token),
        )

    list_blocked = bool(check_data.get("blocked", False))
    check_id = check_data.get("id")
    geo = check_data.get("geo") if isinstance(check_data.get("geo"), dict) else {}
    geo_parts = [p for p in (geo.get("country_code"), geo.get("asn"), geo.get("organisation")) if p]
    geo_summary = " · ".join(str(p) for p in geo_parts)

    ok_c = 0
    blocked_c = 0
    uncertain_c = 0
    provider_details: tuple[str, ...] = ()
    summary = f"list_blocked={list_blocked}"

    if api_token and isinstance(check_id, str) and check_id:
        try:
            conn = _https_connect_prefer_ipv6(host, port, timeout=cfg.cheburcheck_timeout_seconds)
            try:
                probe_path = f"{base_path}/probe/{urllib.parse.quote(check_id, safe='')}"
                probe_headers = {
                    "User-Agent": "awg-failover/0.2",
                    "Accept": "text/event-stream",
                    "Authorization": f"Bearer {api_token}",
                }
                conn.request("GET", probe_path, headers=probe_headers)
                resp = conn.getresponse()
                if resp.status == 200:
                    sse_lines: list[str] = []
                    deadline = time.monotonic() + cfg.cheburcheck_timeout_seconds
                    while time.monotonic() < deadline:
                        raw_line = resp.readline()
                        if not raw_line:
                            break
                        decoded = raw_line.decode("utf-8", errors="replace")
                        sse_lines.append(decoded)
                        stripped = decoded.strip()
                        if stripped.startswith("event:") and stripped[6:].strip() == "done":
                            # Read remaining data line(s) for done event.
                            for _ in range(3):
                                extra = resp.readline()
                                if not extra:
                                    break
                                d_extra = extra.decode("utf-8", errors="replace")
                                sse_lines.append(d_extra)
                                if d_extra.strip() == "":
                                    break
                            break
                    ok_c, blocked_c, uncertain_c, probe_sum, provider_details = parse_cheburcheck_sse_details(
                        sse_lines
                    )
                    summary = f"list_blocked={list_blocked}; {probe_sum}"
                else:
                    summary = f"list_blocked={list_blocked}; probe HTTP {resp.status}"
            finally:
                conn.close()
        except Exception as exc:
            summary = f"list_blocked={list_blocked}; probe error: {redact_secrets(str(exc), api_token)}"

    probes_say_blocked = (blocked_c > 0) and (blocked_c >= ok_c)
    return CheburcheckResult(
        target=target_ip,
        available=True,
        blocked=(list_blocked or probes_say_blocked),
        list_blocked=list_blocked,
        probe_ok=ok_c,
        probe_blocked=blocked_c,
        probe_uncertain=uncertain_c,
        verdicts_summary=summary,
        geo_summary=geo_summary,
        provider_details=provider_details,
    )


def decide_failover(
    active_report: ProbeReport,
    candidate_reports: list[ProbeReport],
) -> tuple[str, str | None, str]:
    """Decide failover action from active and candidate probe reports.

    Returns (decision, target_ip, reason) where decision is one of:
    - "switch": switch active IP to target_ip
    - "isp_outage": broom appears offline across all IPs; keep current IP
    - "all_blocked": active IP is blocked/unreachable and no healthy candidate exists
    - "tunnel_only": active IP still pings broom and is not blocked (e.g. remote awg issue)
    """
    active_bad = active_report.cheburcheck.blocked or (not active_report.broom_ping_ok)
    if not active_bad:
        return (
            "tunnel_only",
            None,
            f"Active IP {active_report.ip} still pings broom and is not flagged blocked",
        )

    healthy_candidates = [
        r for r in candidate_reports if r.broom_ping_ok and (not r.cheburcheck.blocked)
    ]
    if healthy_candidates:
        chosen = healthy_candidates[0]
        cause = "Cheburcheck confirmed block" if active_report.cheburcheck.blocked else "active IP cannot reach broom while candidate can"
        return ("switch", chosen.ip, f"{cause}; switching {active_report.ip} -> {chosen.ip}")

    if active_report.cheburcheck.blocked:
        return (
            "all_blocked",
            None,
            f"Active IP {active_report.ip} is blocked and no healthy candidate is reachable",
        )

    return (
        "isp_outage",
        None,
        "broom is unreachable from all bram IPv4 addresses (likely home ISP outage)",
    )


# ---------------------------------------------------------------------------
# Telegram Bot API helpers
# ---------------------------------------------------------------------------

BOT_COMMANDS = [
    {"command": "status", "description": "📊 Главный дашборд (VPN + сервер)"},
    {"command": "vpn", "description": "🌐 Туннели, скорость и маршрутизация"},
    {"command": "server", "description": "🖥 CPU, RAM, диск, сеть и conntrack"},
    {"command": "ping", "description": "📡 Проверка пингов до broom, brim и WAN"},
    {"command": "check", "description": "🛡 Проверка IP через Cheburcheck"},
    {"command": "switch", "description": "🔀 Ручное переключение IPv4"},
    {"command": "help", "description": "❓ Список команд"},
]


def build_bot_commands(cfg: Config) -> list[dict[str, str]]:
    cmds = list(BOT_COMMANDS)
    if cfg.wol_targets:
        cmds.insert(-1, {"command": "wol", "description": "🔌 Включить ПК дома (Wake-on-LAN)"})
    return cmds


def telegram_api_call(
    bot_token: str | None,
    method: str,
    payload: dict[str, Any] | None = None,
    timeout: int = 15,
    quiet_not_modified: bool = False,
) -> dict[str, Any] | None:
    if not bot_token:
        return None
    body_bytes = json.dumps(payload or {}).encode("utf-8")
    try:
        conn = _https_connect_prefer_ipv6("api.telegram.org", 443, timeout=timeout)
        try:
            conn.request(
                "POST",
                f"/bot{bot_token}/{method}",
                body=body_bytes,
                headers={"Content-Type": "application/json", "User-Agent": "awg-failover/0.2"},
            )
            resp = conn.getresponse()
            raw = resp.read().decode("utf-8", errors="replace")
            try:
                data = json.loads(raw)
            except json.JSONDecodeError:
                data = None
            if resp.status == 200 and isinstance(data, dict) and data.get("ok"):
                return data
            desc = data.get("description", "") if isinstance(data, dict) else ""
            if quiet_not_modified and "message is not modified" in desc.lower():
                return {"ok": True, "not_modified": True}
            log(f"ERROR: Telegram {method} returned HTTP {resp.status}: {redact_secrets(desc, bot_token)}")
            return None
        finally:
            conn.close()
    except Exception as exc:
        log(f"ERROR: Telegram {method} failed: {redact_secrets(str(exc), bot_token)}")
        return None


def send_telegram(
    bot_token: str | None,
    chat_id: str | None,
    text: str,
    parse_mode: str | None = None,
    reply_markup: dict[str, Any] | None = None,
) -> int | None:
    if not bot_token or not chat_id:
        log("Telegram notification skipped (credentials not configured)")
        return None
    payload: dict[str, Any] = {
        "chat_id": chat_id,
        "text": text,
        "disable_web_page_preview": True,
    }
    if parse_mode:
        payload["parse_mode"] = parse_mode
    if reply_markup is not None:
        payload["reply_markup"] = reply_markup
    res = telegram_api_call(bot_token, "sendMessage", payload, timeout=15)
    if res and res.get("ok"):
        result = res.get("result")
        if isinstance(result, dict) and isinstance(result.get("message_id"), int):
            return result["message_id"]
        return 1
    return None


def edit_telegram_message(
    bot_token: str | None,
    chat_id: str | None,
    message_id: int,
    text: str,
    parse_mode: str | None = "HTML",
    reply_markup: dict[str, Any] | None = None,
) -> bool:
    if not bot_token or not chat_id:
        return False
    payload: dict[str, Any] = {
        "chat_id": chat_id,
        "message_id": message_id,
        "text": text,
        "disable_web_page_preview": True,
    }
    if parse_mode:
        payload["parse_mode"] = parse_mode
    if reply_markup is not None:
        payload["reply_markup"] = reply_markup
    res = telegram_api_call(bot_token, "editMessageText", payload, timeout=15, quiet_not_modified=True)
    return bool(res and res.get("ok"))


def answer_callback_query(bot_token: str | None, callback_query_id: str, text: str | None = None) -> None:
    if not bot_token or not callback_query_id:
        return
    payload: dict[str, Any] = {"callback_query_id": callback_query_id}
    if text:
        payload["text"] = text
    telegram_api_call(bot_token, "answerCallbackQuery", payload, timeout=10)


def register_bot_commands(bot_token: str | None, cfg: Config | None = None) -> bool:
    if not bot_token:
        return False
    cmds = build_bot_commands(cfg) if cfg is not None else BOT_COMMANDS
    res = telegram_api_call(bot_token, "setMyCommands", {"commands": cmds}, timeout=15)
    return bool(res and res.get("ok"))


# ---------------------------------------------------------------------------
# Wake-on-LAN helpers
# ---------------------------------------------------------------------------


def build_wol_magic_packet(mac: str) -> bytes:
    cleaned = mac.strip().replace(":", "").replace("-", "")
    if len(cleaned) != 12 or not all(ch in "0123456789abcdefABCDEF" for ch in cleaned):
        raise ValueError(f"invalid MAC address: {mac!r}")
    mac_bytes = bytes.fromhex(cleaned)
    return (b"\xff" * 6) + (mac_bytes * 16)


def send_wol_packet(target: WolTarget, source_ip: str, repeat: int = 3) -> None:
    packet = build_wol_magic_packet(target.mac)
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.bind((source_ip, 0))
        for i in range(max(1, repeat)):
            sock.sendto(packet, (target.broadcast_ip, target.port))
            if i + 1 < repeat:
                time.sleep(0.1)
    finally:
        sock.close()


def find_wol_target(cfg: Config, query: str) -> WolTarget | None:
    q = query.strip().lower()
    for t in cfg.wol_targets:
        if t.id.lower() == q or t.label.lower() == q:
            return t
    return None


def wait_for_wol_boot(target: WolTarget, source_ip: str, timeout_sec: int) -> tuple[bool, float | None, float]:
    t0 = time.monotonic()
    deadline = t0 + timeout_sec
    while time.monotonic() < deadline:
        ok, rtt = ping_ipv4(target.ip, source_ip=source_ip, count=1, timeout=1)
        if ok:
            return True, rtt, time.monotonic() - t0
        remaining = deadline - time.monotonic()
        if remaining > 0:
            time.sleep(min(3.0, remaining))
    return False, None, time.monotonic() - t0


# ---------------------------------------------------------------------------
# Formatting & non-secret telemetry collectors
# ---------------------------------------------------------------------------


def esc(val: Any) -> str:
    return html.escape(str(val), quote=False)


def format_bytes(num_bytes: int | float | None) -> str:
    if num_bytes is None or num_bytes < 0:
        return "—"
    value = float(num_bytes)
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if value < 1024.0 or unit == "TiB":
            return f"{value:.0f} {unit}" if unit == "B" else f"{value:.1f} {unit}"
        value /= 1024.0
    return f"{value:.1f} TiB"


def format_rate(bytes_per_sec: float | None) -> str:
    if bytes_per_sec is None or bytes_per_sec < 0:
        return "—"
    bits_per_sec = bytes_per_sec * 8.0
    if bits_per_sec >= 1_000_000_000:
        return f"{bits_per_sec / 1_000_000_000:.2f} Gbps"
    if bits_per_sec >= 1_000_000:
        return f"{bits_per_sec / 1_000_000:.1f} Mbps"
    if bits_per_sec >= 1_000:
        return f"{bits_per_sec / 1_000:.0f} Kbps"
    return f"{bits_per_sec:.0f} bps"


def format_duration(seconds: float | None) -> str:
    if seconds is None or seconds < 0:
        return "—"
    total = int(seconds)
    days, rem = divmod(total, 86400)
    hours, rem = divmod(rem, 3600)
    minutes, secs = divmod(rem, 60)
    if days > 0:
        return f"{days}d {hours}h {minutes}m"
    if hours > 0:
        return f"{hours}h {minutes}m"
    if minutes > 0:
        return f"{minutes}m {secs}s"
    return f"{secs}s"


def format_bar(pct: float | None, width: int = 10) -> str:
    if pct is None:
        return "░" * width + "   —%"
    clamped = max(0.0, min(100.0, pct))
    filled = int(round((clamped / 100.0) * width))
    return f"{'█' * filled}{'░' * (width - filled)} {clamped:3.0f}%"


def now_msk_str() -> str:
    return datetime.datetime.now(MSK_TZ).strftime("%H:%M:%S МСК")


def parse_awg_endpoints(awg_output: str, peer_public_key: str) -> str | None:
    for line in awg_output.splitlines():
        parts = line.strip().split()
        if len(parts) >= 2 and parts[0] == peer_public_key:
            return None if parts[1] == "(none)" else parts[1]
    return None


def parse_awg_transfer(awg_output: str, peer_public_key: str) -> tuple[int, int] | None:
    for line in awg_output.splitlines():
        parts = line.strip().split()
        if len(parts) >= 3 and parts[0] == peer_public_key:
            try:
                return int(parts[1]), int(parts[2])
            except ValueError:
                return None
    return None


def get_awg_peer_details(interface: str, peer_public_key: str) -> tuple[float | None, str | None, int | None, int | None]:
    """Read non-secret peer metrics via `awg show` subcommands (never reads keys)."""
    hs_age: float | None = None
    endpoint: str | None = None
    rx_bytes: int | None = None
    tx_bytes: int | None = None

    res_hs = run_cmd(["awg", "show", interface, "latest-handshakes"], timeout=5)
    if res_hs.returncode == 0:
        ts = parse_latest_handshake(res_hs.stdout, peer_public_key)
        if ts is not None:
            hs_age = max(0.0, time.time() - ts)

    res_ep = run_cmd(["awg", "show", interface, "endpoints"], timeout=5)
    if res_ep.returncode == 0:
        endpoint = parse_awg_endpoints(res_ep.stdout, peer_public_key)

    res_tr = run_cmd(["awg", "show", interface, "transfer"], timeout=5)
    if res_tr.returncode == 0:
        tr = parse_awg_transfer(res_tr.stdout, peer_public_key)
        if tr is not None:
            rx_bytes, tx_bytes = tr

    return hs_age, endpoint, rx_bytes, tx_bytes


def parse_proc_stat_cpu(text: str) -> tuple[int, int] | None:
    for line in text.splitlines():
        if line.startswith("cpu "):
            parts = line.split()[1:]
            try:
                nums = [int(x) for x in parts]
            except ValueError:
                return None
            if len(nums) < 4:
                return None
            idle = nums[3] + (nums[4] if len(nums) > 4 else 0)
            return sum(nums), idle
    return None


def parse_proc_meminfo(text: str) -> tuple[int, int, int, int]:
    vals: dict[str, int] = {}
    for line in text.splitlines():
        if ":" not in line:
            continue
        k, rest = line.split(":", 1)
        tokens = rest.strip().split()
        if not tokens:
            continue
        try:
            vals[k.strip()] = int(tokens[0]) * 1024
        except ValueError:
            continue
    mem_total = vals.get("MemTotal", 0)
    mem_avail = vals.get("MemAvailable", vals.get("MemFree", 0))
    mem_used = max(0, mem_total - mem_avail)
    swap_total = vals.get("SwapTotal", 0)
    swap_free = vals.get("SwapFree", 0)
    swap_used = max(0, swap_total - swap_free)
    return mem_used, mem_total, swap_used, swap_total


def parse_proc_net_dev(text: str, interface: str) -> tuple[int, int] | None:
    for line in text.splitlines():
        if ":" not in line:
            continue
        iface_part, stats_part = line.split(":", 1)
        if iface_part.strip() != interface:
            continue
        fields = stats_part.split()
        if len(fields) >= 9:
            try:
                return int(fields[0]), int(fields[8])
            except ValueError:
                return None
    return None


def _read_text_safe(path: str) -> str:
    try:
        return Path(path).read_text(encoding="utf-8")
    except OSError:
        return ""


def collect_tunnel_snapshot(
    interface: str,
    label: str,
    peer_public_key: str,
    tunnel_local_ip: str,
    tunnel_peer_ip: str,
    sample_rate_sec: float = 0.0,
) -> TunnelSnapshot:
    hs_age, endpoint, rx1, tx1 = get_awg_peer_details(interface, peer_public_key)
    t1 = time.monotonic()
    ping_ok, rtt = ping_ipv4(tunnel_peer_ip, source_ip=tunnel_local_ip, count=2, timeout=2)

    rx_bps: float | None = None
    tx_bps: float | None = None
    rx_final, tx_final = rx1, tx1
    if sample_rate_sec > 0.0 and rx1 is not None and tx1 is not None:
        elapsed_so_far = time.monotonic() - t1
        if elapsed_so_far < sample_rate_sec:
            time.sleep(sample_rate_sec - elapsed_so_far)
        dt = time.monotonic() - t1
        res_tr2 = run_cmd(["awg", "show", interface, "transfer"], timeout=5)
        if res_tr2.returncode == 0 and dt > 0.05:
            tr2 = parse_awg_transfer(res_tr2.stdout, peer_public_key)
            if tr2 is not None:
                rx_final, tx_final = tr2
                rx_bps = max(0.0, (tr2[0] - rx1) / dt)
                tx_bps = max(0.0, (tr2[1] - tx1) / dt)

    return TunnelSnapshot(
        interface=interface,
        label=label,
        healthy=ping_ok,
        rtt_ms=rtt,
        handshake_age_sec=hs_age,
        endpoint=endpoint,
        rx_bytes=rx_final,
        tx_bytes=tx_final,
        rx_bps=rx_bps,
        tx_bps=tx_bps,
    )


def collect_all_tunnels(cfg: Config, sample_rate_sec: float = 0.0) -> list[TunnelSnapshot]:
    snaps = [
        collect_tunnel_snapshot(
            interface=cfg.interface,
            label=f"Дом ({cfg.interface})",
            peer_public_key=cfg.peer_public_key,
            tunnel_local_ip=cfg.tunnel_local_ip,
            tunnel_peer_ip=cfg.tunnel_peer_ip,
            sample_rate_sec=sample_rate_sec,
        )
    ]
    for extra in cfg.extra_tunnels:
        snaps.append(
            collect_tunnel_snapshot(
                interface=extra.interface,
                label=f"{extra.label} ({extra.interface})",
                peer_public_key=extra.peer_public_key,
                tunnel_local_ip=extra.tunnel_local_ip,
                tunnel_peer_ip=extra.tunnel_peer_ip,
                sample_rate_sec=sample_rate_sec,
            )
        )
    return snaps


def collect_system_metrics(wan_interface: str, sample_sec: float = 0.4) -> SystemMetrics:
    cpu1 = parse_proc_stat_cpu(_read_text_safe("/proc/stat"))
    net1 = parse_proc_net_dev(_read_text_safe("/proc/net/dev"), wan_interface)
    t1 = time.monotonic()
    if sample_sec > 0.0:
        time.sleep(sample_sec)
    dt = max(0.05, time.monotonic() - t1)
    cpu2 = parse_proc_stat_cpu(_read_text_safe("/proc/stat"))
    net2 = parse_proc_net_dev(_read_text_safe("/proc/net/dev"), wan_interface)

    cpu_pct: float | None = None
    if cpu1 and cpu2 and cpu2[0] > cpu1[0]:
        total_delta = cpu2[0] - cpu1[0]
        idle_delta = max(0, cpu2[1] - cpu1[1])
        cpu_pct = max(0.0, min(100.0, 100.0 * (1.0 - idle_delta / total_delta)))

    wan_rx_bytes = net2[0] if net2 else (net1[0] if net1 else None)
    wan_tx_bytes = net2[1] if net2 else (net1[1] if net1 else None)
    wan_rx_bps = max(0.0, (net2[0] - net1[0]) / dt) if (net1 and net2) else None
    wan_tx_bps = max(0.0, (net2[1] - net1[1]) / dt) if (net1 and net2) else None

    uptime_raw = _read_text_safe("/proc/uptime").split()
    uptime_sec = float(uptime_raw[0]) if uptime_raw else 0.0

    load_raw = _read_text_safe("/proc/loadavg").split()
    load1 = float(load_raw[0]) if len(load_raw) >= 1 else 0.0
    load5 = float(load_raw[1]) if len(load_raw) >= 2 else 0.0
    load15 = float(load_raw[2]) if len(load_raw) >= 3 else 0.0

    mem_used, mem_total, swap_used, swap_total = parse_proc_meminfo(_read_text_safe("/proc/meminfo"))

    disk_used = 0
    disk_total = 0
    try:
        st = os.statvfs("/")
        disk_total = st.f_blocks * st.f_frsize
        disk_used = max(0, disk_total - (st.f_bavail * st.f_frsize))
    except OSError:
        pass

    ct_count_raw = _read_text_safe("/proc/sys/net/netfilter/nf_conntrack_count").strip()
    ct_max_raw = _read_text_safe("/proc/sys/net/netfilter/nf_conntrack_max").strip()
    ct_count = int(ct_count_raw) if ct_count_raw.isdigit() else None
    ct_max = int(ct_max_raw) if ct_max_raw.isdigit() else None

    uname = os.uname() if hasattr(os, "uname") else None
    hostname = uname.nodename if uname else socket.gethostname()
    kernel = uname.release if uname else "linux"

    return SystemMetrics(
        hostname=hostname,
        kernel=kernel,
        uptime_sec=uptime_sec,
        load1=load1,
        load5=load5,
        load15=load15,
        cpu_count=os.cpu_count() or 1,
        cpu_percent=cpu_pct,
        mem_used_bytes=mem_used,
        mem_total_bytes=mem_total,
        swap_used_bytes=swap_used,
        swap_total_bytes=swap_total,
        disk_used_bytes=disk_used,
        disk_total_bytes=disk_total,
        wan_interface=wan_interface,
        wan_rx_bytes=wan_rx_bytes,
        wan_tx_bytes=wan_tx_bytes,
        wan_rx_bps=wan_rx_bps,
        wan_tx_bps=wan_tx_bps,
        conntrack_count=ct_count,
        conntrack_max=ct_max,
    )


# ---------------------------------------------------------------------------
# Telegram dashboard views & inline keyboards
# ---------------------------------------------------------------------------


def dashboard_keyboard(active_view: str = "status", has_wol: bool = False) -> dict[str, Any]:
    if active_view == "status":
        row1 = [
            {"text": "🔄 Обновить", "callback_data": "cb:status"},
            {"text": "🌐 VPN", "callback_data": "cb:vpn"},
            {"text": "🖥 Сервер", "callback_data": "cb:server"},
        ]
    elif active_view == "vpn":
        row1 = [
            {"text": "🔄 Обновить", "callback_data": "cb:vpn"},
            {"text": "📊 Дашборд", "callback_data": "cb:status"},
            {"text": "🖥 Сервер", "callback_data": "cb:server"},
        ]
    else:
        row1 = [
            {"text": "🔄 Обновить", "callback_data": f"cb:{active_view}"},
            {"text": "📊 Дашборд", "callback_data": "cb:status"},
            {"text": "🌐 VPN", "callback_data": "cb:vpn"},
        ]
    row2 = [
        {"text": "📡 Пинги", "callback_data": "cb:ping"},
        {"text": "🛡 Cheburcheck", "callback_data": "cb:check"},
        {"text": "🔀 Сменить IP", "callback_data": "cb:switch_menu"},
    ]
    rows = [row1, row2]
    if has_wol:
        rows.append([{"text": "🔌 Включить ПК (WoL)", "callback_data": "cb:wol"}])
    return {"inline_keyboard": rows}


def wol_keyboard(
    statuses: list[tuple[WolTarget, bool, float | None]],
    waking_ids: set[str] | frozenset[str] = frozenset(),
) -> dict[str, Any]:
    rows: list[list[dict[str, str]]] = []
    offline_count = 0
    for target, online, _rtt in statuses:
        if online:
            text = f"🟢 {target.label} (онлайн) · послать WoL"
        elif target.id in waking_ids:
            offline_count += 1
            text = f"⏳ {target.label} включается… · повторить"
        else:
            offline_count += 1
            text = f"⚡ Включить {target.label}"
        rows.append([{"text": text, "callback_data": f"cb:wol_wake:{target.id}"}])
    if len(statuses) >= 2 and offline_count >= 1:
        rows.append([{"text": "⚡ Включить все выключенные", "callback_data": "cb:wol_wake_all"}])
    rows.append(
        [
            {"text": "🔄 Обновить", "callback_data": "cb:wol"},
            {"text": "📊 Дашборд", "callback_data": "cb:status"},
        ]
    )
    return {"inline_keyboard": rows}


def render_wol_view(
    statuses: list[tuple[WolTarget, bool, float | None]],
    waking_ids: set[str] | frozenset[str] = frozenset(),
    note: str | None = None,
) -> str:
    if not statuses:
        return "🔌 <b>Wake-on-LAN</b>\n\nЦели не настроены."
    lines = ["🔌 <b>Домашние ПК · Wake-on-LAN</b>", ""]
    for target, online, rtt in statuses:
        if online:
            rtt_s = f" (<code>{rtt:.1f} ms</code>)" if rtt is not None else ""
            lines.append(f"🟢 <b>{esc(target.label)}</b> — онлайн{rtt_s}")
        elif target.id in waking_ids:
            lines.append(f"⏳ <b>{esc(target.label)}</b> — отправлен WoL, жду загрузки…")
        else:
            lines.append(f"⚫ <b>{esc(target.label)}</b> — выключен")
        lines.append(f"  <code>{esc(target.ip)}</code> · <code>{esc(target.mac)}</code>")
    if note:
        lines.extend(["", note])
    lines.extend(["", f"<i>Обновлено: {esc(now_msk_str())}</i>"])
    return "\n".join(lines)


def switch_menu_keyboard(cfg: Config, active_ip: str) -> dict[str, Any]:
    rows: list[list[dict[str, str]]] = []
    for ip in cfg.candidates:
        if ip == active_ip:
            rows.append([{"text": f"✓ {ip} (активный)", "callback_data": "cb:noop"}])
        else:
            rows.append([{"text": f"🔀 Переключить на {ip}", "callback_data": f"cb:switch_do:{ip}"}])
    rows.append([{"text": "⬅️ Назад к дашборду", "callback_data": "cb:status"}])
    return {"inline_keyboard": rows}


def render_status_dashboard(
    cfg: Config,
    state: FailoverState,
    tunnels: list[TunnelSnapshot],
    metrics: SystemMetrics,
    routing_synced: bool,
    has_chebur_token: bool,
) -> str:
    all_up = all(t.healthy for t in tunnels)
    overall_icon = "🟢" if (all_up and routing_synced) else ("🟡" if any(t.healthy for t in tunnels) else "🔴")
    sync_badge = "синхрон ✓" if routing_synced else "рассинхрон ⚠️"
    spares = [ip for ip in cfg.candidates if ip != state.active_ip]
    spares_str = ", ".join(f"<code>{esc(ip)}</code>" for ip in spares) if spares else "нет"

    lines = [
        f"{overall_icon} <b>{esc(metrics.hostname)} · Панель управления</b>",
        "",
        f"<b>IPv4 выход:</b> <code>{esc(state.active_ip)}</code> ({sync_badge})",
        f"<b>Резерв:</b> {spares_str}",
        "",
        "<b>Туннели:</b>",
    ]
    for t in tunnels:
        icon = "🟢" if t.healthy else "🔴"
        rtt_s = f"{t.rtt_ms:.1f} ms" if t.rtt_ms is not None else ("OK" if t.healthy else "DOWN")
        hs_s = format_duration(t.handshake_age_sec)
        lines.append(f"{icon} <b>{esc(t.label)}</b> · <code>{esc(rtt_s)}</code> · hs <code>{esc(hs_s)}</code>")
        lines.append(f"    RX <code>{esc(format_bytes(t.rx_bytes))}</code> · TX <code>{esc(format_bytes(t.tx_bytes))}</code>")

    mem_pct = (100.0 * metrics.mem_used_bytes / metrics.mem_total_bytes) if metrics.mem_total_bytes > 0 else None
    disk_pct = (100.0 * metrics.disk_used_bytes / metrics.disk_total_bytes) if metrics.disk_total_bytes > 0 else None
    ct_str = (
        f"<code>{metrics.conntrack_count} / {metrics.conntrack_max}</code>"
        if (metrics.conntrack_count is not None and metrics.conntrack_max is not None)
        else "<code>—</code>"
    )
    cc_status = "SSE-пробы ✓" if has_chebur_token else "только списки"
    last_sw = (
        f"{format_duration(max(0.0, time.time() - state.last_switch_ts))} назад"
        if state.last_switch_ts > 0
        else "не было"
    )

    lines.extend(
        [
            "",
            f"<b>Сервер {esc(metrics.hostname)}:</b> ⏱ <code>{esc(format_duration(metrics.uptime_sec))}</code>",
            f"CPU <code>{esc(format_bar(metrics.cpu_percent))}</code> · LA <code>{metrics.load1:.2f}</code>",
            f"RAM <code>{esc(format_bar(mem_pct))}</code> · <code>{esc(format_bytes(metrics.mem_used_bytes))} / {esc(format_bytes(metrics.mem_total_bytes))}</code>",
            f"DSK <code>{esc(format_bar(disk_pct))}</code> · <code>{esc(format_bytes(metrics.disk_used_bytes))} / {esc(format_bytes(metrics.disk_total_bytes))}</code>",
            f"NAT: {ct_str} соединений",
            "",
            f"<b>Failover:</b> Cheburcheck <code>{esc(cc_status)}</code> · смен: <code>{esc(last_sw)}</code>",
            f"<i>Обновлено: {esc(now_msk_str())}</i>",
        ]
    )
    return "\n".join(lines)


def render_vpn_view(
    cfg: Config,
    state: FailoverState,
    tunnels: list[TunnelSnapshot],
    table_src: str | None,
    main_src: str | None,
    nft_ip: str | None,
    rule_ok: bool,
) -> str:
    lines = ["🌐 <b>VPN-туннели и маршрутизация</b>", ""]
    for t in tunnels:
        icon = "🟢" if t.healthy else "🔴"
        rtt_s = f"{t.rtt_ms:.1f} ms" if t.rtt_ms is not None else ("OK" if t.healthy else "DOWN")
        hs_s = format_duration(t.handshake_age_sec)
        ep_s = t.endpoint or "—"
        lines.append(f"{icon} <b>{esc(t.label)}</b>")
        lines.append(f"  Пинг: <code>{esc(rtt_s)}</code> · Handshake: <code>{esc(hs_s)}</code> назад")
        lines.append(f"  Endpoint: <code>{esc(ep_s)}</code>")
        lines.append(f"  Трафик: RX <code>{esc(format_bytes(t.rx_bytes))}</code> · TX <code>{esc(format_bytes(t.tx_bytes))}</code>")
        if t.rx_bps is not None and t.tx_bps is not None:
            lines.append(f"  Сейчас: RX <code>{esc(format_rate(t.rx_bps))}</code> · TX <code>{esc(format_rate(t.tx_bps))}</code>")
        lines.append("")

    def chk(actual: str | None) -> str:
        mark = "✓" if actual == state.active_ip else "⚠️"
        return f"<code>{esc(actual or '—')}</code> {mark}"

    rule_mark = "✓" if rule_ok else "⚠️"
    lines.extend(
        [
            "<b>Маршрутизация и SNAT:</b>",
            f"• State active IP: <code>{esc(state.active_ip)}</code>",
            f"• Table {cfg.route_table} src: {chk(table_src)}",
            f"• Main route src: {chk(main_src)}",
            f"• nftables SNAT: {chk(nft_ip)}",
            f"• fwmark rule: <code>{esc(cfg.fw_mark)} → {cfg.route_table}</code> {rule_mark}",
            "",
            f"<i>Обновлено: {esc(now_msk_str())}</i>",
        ]
    )
    return "\n".join(lines)


def render_server_view(metrics: SystemMetrics) -> str:
    mem_pct = (100.0 * metrics.mem_used_bytes / metrics.mem_total_bytes) if metrics.mem_total_bytes > 0 else None
    disk_pct = (100.0 * metrics.disk_used_bytes / metrics.disk_total_bytes) if metrics.disk_total_bytes > 0 else None
    lines = [
        f"🖥 <b>Сервер {esc(metrics.hostname)}</b>",
        f"Ядро: <code>{esc(metrics.kernel)}</code>",
        f"Аптайм: <code>{esc(format_duration(metrics.uptime_sec))}</code>",
        "",
        f"<b>CPU</b> ({metrics.cpu_count} vCPU): <code>{esc(format_bar(metrics.cpu_percent))}</code>",
        f"Load avg: <code>{metrics.load1:.2f} / {metrics.load5:.2f} / {metrics.load15:.2f}</code>",
        "",
        f"<b>RAM:</b> <code>{esc(format_bar(mem_pct))}</code>",
        f"  <code>{esc(format_bytes(metrics.mem_used_bytes))} / {esc(format_bytes(metrics.mem_total_bytes))}</code>",
    ]
    if metrics.swap_total_bytes > 0:
        swap_pct = 100.0 * metrics.swap_used_bytes / metrics.swap_total_bytes
        lines.append(
            f"<b>Swap:</b> <code>{esc(format_bar(swap_pct))}</code> · "
            f"<code>{esc(format_bytes(metrics.swap_used_bytes))} / {esc(format_bytes(metrics.swap_total_bytes))}</code>"
        )
    lines.extend(
        [
            "",
            f"<b>Диск /:</b> <code>{esc(format_bar(disk_pct))}</code>",
            f"  <code>{esc(format_bytes(metrics.disk_used_bytes))} / {esc(format_bytes(metrics.disk_total_bytes))}</code>",
            "",
            f"<b>Сеть ({esc(metrics.wan_interface)}):</b>",
            f"  Сейчас: ↓ <code>{esc(format_rate(metrics.wan_rx_bps))}</code> · ↑ <code>{esc(format_rate(metrics.wan_tx_bps))}</code>",
            f"  Всего: ↓ <code>{esc(format_bytes(metrics.wan_rx_bytes))}</code> · ↑ <code>{esc(format_bytes(metrics.wan_tx_bytes))}</code>",
        ]
    )
    if metrics.conntrack_count is not None and metrics.conntrack_max:
        ct_pct = 100.0 * metrics.conntrack_count / metrics.conntrack_max
        lines.append(f"<b>NAT conntrack:</b> <code>{metrics.conntrack_count} / {metrics.conntrack_max}</code> ({ct_pct:.1f}%)")
    lines.append("")
    lines.append(f"<i>Обновлено: {esc(now_msk_str())}</i>")
    return "\n".join(lines)


def render_ping_view(
    cfg: Config,
    active_ip: str,
    tunnel_pings: list[tuple[str, bool, float | None]],
    broom_wan_pings: list[tuple[str, bool, float | None]],
    wan_pings: list[tuple[str, bool, float | None]],
    ipv6_ok: bool,
) -> str:
    def fmt_line(label: str, ok: bool, rtt: float | None, badge: str = "") -> str:
        icon = "🟢" if ok else "🔴"
        val = f"{rtt:.1f} ms" if (ok and rtt is not None) else ("OK" if ok else "FAIL")
        suffix = f" {badge}" if badge else ""
        return f"{icon} {esc(label)}{suffix}: <code>{esc(val)}</code>"

    lines = ["📡 <b>Проверка связности</b>", "", "<b>Внутри туннелей:</b>"]
    for lbl, ok, rtt in tunnel_pings:
        lines.append(fmt_line(lbl, ok, rtt))

    lines.extend(["", f"<b>WAN до broom ({esc(cfg.peer_wan_ip)}) с каждого IPv4:</b>"])
    for ip, ok, rtt in broom_wan_pings:
        badge = "★" if ip == active_ip else ""
        lines.append(fmt_line(ip, ok, rtt, badge=badge))

    lines.extend(["", "<b>Внешний интернет с bram:</b>"])
    for target, ok, rtt in wan_pings:
        lines.append(fmt_line(target, ok, rtt))
    lines.append(f"{'🟢' if ipv6_ok else '🔴'} IPv6 (2620:fe::10): <code>{'OK' if ipv6_ok else 'FAIL'}</code>")
    lines.extend(["", f"<i>Проверено: {esc(now_msk_str())}</i>"])
    return "\n".join(lines)


def render_check_view(
    cfg: Config,
    active_ip: str,
    results: list[tuple[str, bool | None, float | None, CheburcheckResult]],
    has_chebur_token: bool,
) -> str:
    mode = "списки + SSE-пробы РФ ✓" if has_chebur_token else "только списки (API-токен не подключён)"
    lines = [
        "🛡 <b>Проверка через Cheburcheck</b>",
        f"Режим: <code>{esc(mode)}</code>",
        "",
    ]
    for target, ping_ok, rtt, cc in results:
        badge = " ★" if target == active_ip else ""
        if not cc.available:
            icon = "⚠️"
            verdict = f"ошибка ({cc.error or cc.verdicts_summary})"
        elif cc.blocked:
            icon = "🔴"
            verdict = "ЗАБЛОКИРОВАН"
        else:
            icon = "🟢"
            verdict = "Чист"
        lines.append(f"{icon} <b><code>{esc(target)}</code>{badge}</b> — <b>{esc(verdict)}</b>")
        if cc.geo_summary:
            lines.append(f"  Geo: <code>{esc(cc.geo_summary)}</code>")
        if ping_ok is not None:
            p_str = f"OK ({rtt:.1f} ms)" if (ping_ok and rtt is not None) else ("OK" if ping_ok else "FAIL")
            lines.append(f"  Ping broom: <code>{esc(p_str)}</code>")
        lines.append(f"  Списки: <code>{'в бане' if cc.list_blocked else 'нет'}</code>")
        if cc.probe_ok or cc.probe_blocked or cc.probe_uncertain:
            lines.append(
                f"  Пробы РФ: 🟢 <code>{cc.probe_ok}</code> · 🔴 <code>{cc.probe_blocked}</code> · 🟡 <code>{cc.probe_uncertain}</code>"
            )
            for det in cc.provider_details[:8]:
                lines.append(f"    {esc(det)}")
        elif has_chebur_token and cc.available and "probe" in cc.verdicts_summary:
            lines.append(f"  Пробы РФ: <code>{esc(cc.verdicts_summary)}</code>")
        lines.append("")

    lines.append(f"<i>Проверено: {esc(now_msk_str())}</i>")
    return "\n".join(lines)


def render_help_view(cfg: Config) -> str:
    lines = [
        "🤖 <b>bram · VPN-бот и дашборд</b>",
        "",
        "/status — 📊 Главный дашборд (IPv4, туннели, ресурсы сервера)",
        "/vpn — 🌐 Подробно про туннели, текущую скорость и маршруты",
        "/server — 🖥 CPU, RAM, диск, сеть <code>eth0</code> и NAT conntrack",
        "/ping — 📡 Пинги туннелей, <code>broom</code> с каждого IPv4 и WAN",
        "/check [ip|домен] — 🛡 Проверка кандидатов (или цели) в Cheburcheck",
        "/switch [ip] — 🔀 Ручное переключение активного IPv4",
    ]
    if cfg.wol_targets:
        ids = ", ".join(f"<code>{esc(t.id)}</code>" for t in cfg.wol_targets)
        lines.append(f"/wol [имя] — 🔌 Включить домашний ПК ({ids})")
    lines.extend(
        [
            "/help — ❓ Эта справка",
            "",
            f"Кандидаты IPv4: {', '.join(f'<code>{esc(ip)}</code>' for ip in cfg.candidates)}",
        ]
    )
    return "\n".join(lines)


def parse_bot_command(text: str) -> tuple[str, list[str]] | None:
    stripped = text.strip()
    if not stripped.startswith("/"):
        return None
    parts = stripped.split()
    cmd = parts[0].split("@", 1)[0].lower()
    return cmd, parts[1:]


def is_authorized_chat(incoming_chat_id: Any, allowed_chat_id: str | None) -> bool:
    if not allowed_chat_id or incoming_chat_id is None:
        return False
    return str(incoming_chat_id).strip() == str(allowed_chat_id).strip()


def is_valid_check_target(target: str) -> bool:
    return bool(CHECK_TARGET_RE.fullmatch(target))


def wait_for_recovery(cfg: Config) -> tuple[bool, float | None]:
    deadline = time.monotonic() + cfg.recovery_wait_seconds
    while time.monotonic() < deadline:
        ok, rtt = ping_ipv4(cfg.tunnel_peer_ip, source_ip=cfg.tunnel_local_ip, count=1, timeout=2)
        if ok:
            return True, rtt
        time.sleep(2)
    return False, None


def format_report_line(r: ProbeReport) -> str:
    ping_str = f"OK ({r.broom_rtt_ms:.1f} ms)" if (r.broom_ping_ok and r.broom_rtt_ms is not None) else ("OK" if r.broom_ping_ok else "FAIL")
    return f"• {r.ip}: ping broom={ping_str} | cheburcheck: {r.cheburcheck.verdicts_summary}"


def handle_incident(
    cfg: Config,
    state: FailoverState,
    state_lock: threading.Lock,
    bot_token: str | None,
    chat_id: str | None,
    chebur_token: str | None,
) -> None:
    now = time.time()
    with state_lock:
        active_ip = state.active_ip
        last_switch_ts = state.last_switch_ts
        last_alert_ts = state.last_alert_ts
        last_alert_kind = state.last_alert_kind

    if now - last_switch_ts < cfg.cooldown_seconds:
        remaining = int(cfg.cooldown_seconds - (now - last_switch_ts))
        log(f"Tunnel unhealthy, but switch cooldown active ({remaining}s remaining)")
        return

    if not check_wan_health(cfg, active_ip):
        log("WARN: bram WAN connectivity check failed; skipping failover")
        return

    log(f"Tunnel {cfg.interface} failed {cfg.failure_threshold} checks; probing active IP {active_ip}")
    active_ping_ok, active_rtt = ping_ipv4(cfg.peer_wan_ip, source_ip=active_ip, count=2, timeout=2)
    active_cc = query_cheburcheck(cfg, active_ip, chebur_token)
    active_report = ProbeReport(
        ip=active_ip,
        broom_ping_ok=active_ping_ok,
        broom_rtt_ms=active_rtt,
        cheburcheck=active_cc,
    )
    log(format_report_line(active_report))

    candidate_reports: list[ProbeReport] = []
    if active_cc.blocked or not active_ping_ok:
        for cand_ip in cfg.candidates:
            if cand_ip == active_ip:
                continue
            c_ping_ok, c_rtt = ping_ipv4(cfg.peer_wan_ip, source_ip=cand_ip, count=2, timeout=2)
            # Only spend a Cheburcheck API call on a candidate if it can actually reach broom
            # (or if Cheburcheck already confirmed active IP was blocked).
            if c_ping_ok or active_cc.blocked:
                c_cc = query_cheburcheck(cfg, cand_ip, chebur_token)
            else:
                c_cc = CheburcheckResult(
                    target=cand_ip,
                    available=True,
                    blocked=False,
                    list_blocked=False,
                    probe_ok=0,
                    probe_blocked=0,
                    probe_uncertain=0,
                    verdicts_summary="skipped (broom unreachable)",
                )
            rep = ProbeReport(ip=cand_ip, broom_ping_ok=c_ping_ok, broom_rtt_ms=c_rtt, cheburcheck=c_cc)
            candidate_reports.append(rep)
            log(format_report_line(rep))

    decision, target_ip, reason = decide_failover(active_report, candidate_reports)
    log(f"Decision: {decision} ({reason})")

    if decision == "switch" and target_ip:
        with state_lock:
            if state.active_ip != active_ip:
                log(f"Active IP already changed concurrently ({active_ip} -> {state.active_ip}); aborting auto-switch")
                return
            old_ip = state.active_ip
            apply_active_ip(cfg, target_ip, reset_peer_endpoint=True)
            state.active_ip = target_ip
            state.last_switch_ts = time.time()
            state.last_alert_ts = state.last_switch_ts
            state.last_alert_kind = "switch"
            save_state(cfg, state)

        recovered, rec_rtt = wait_for_recovery(cfg)
        rec_text = (
            f"восстановлен ({rec_rtt:.1f} ms)" if (recovered and rec_rtt is not None) else (
                "восстановлен" if recovered else "пока не отвечает (ждёт handshake)"
            )
        )
        lines = [
            "🔄 bram awg-failover: смена IPv4",
            f"Старый IP: {old_ip}",
            f"Новый IP: {target_ip}",
            f"Причина: {reason}",
            f"Туннель {cfg.interface}: {rec_text}",
            "",
            "Диагностика:",
            format_report_line(active_report),
            *(format_report_line(r) for r in candidate_reports),
        ]
        send_telegram(bot_token, chat_id, "\n".join(lines), reply_markup=dashboard_keyboard("status"))
        return

    # Rate-limit non-switch alerts (at most once per cooldown window for the same kind).
    if last_alert_kind == decision and (now - last_alert_ts) < cfg.cooldown_seconds:
        return

    with state_lock:
        state.last_alert_ts = now
        state.last_alert_kind = decision
        save_state(cfg, state)

    icon = "🚨" if decision == "all_blocked" else "⚠️"
    title = {
        "isp_outage": "bram awg-failover: похоже на обрыв домашнего интернета (IP не переключён)",
        "all_blocked": "bram awg-failover: активный IP заблокирован, здоровых кандидатов нет",
        "tunnel_only": "bram awg-failover: awg0 недоступен, но IP пингует broom (IP не переключён)",
    }.get(decision, f"bram awg-failover: {decision}")
    lines = [
        f"{icon} {title}",
        f"Активный IP: {active_ip}",
        f"Причина: {reason}",
        "",
        "Диагностика:",
        format_report_line(active_report),
        *(format_report_line(r) for r in candidate_reports),
    ]
    send_telegram(bot_token, chat_id, "\n".join(lines), reply_markup=dashboard_keyboard("status"))


class TelegramBotPoller:
    """Interactive Telegram dashboard bot running via long polling in a background thread."""

    def __init__(
        self,
        cfg: Config,
        state: FailoverState,
        state_lock: threading.Lock,
        bot_token: str,
        chat_id: str,
        chebur_token: str | None,
        stop_event: threading.Event,
    ) -> None:
        self.cfg = cfg
        self.state = state
        self.state_lock = state_lock
        self.bot_token = bot_token
        self.chat_id = chat_id
        self.chebur_token = chebur_token
        self.stop_event = stop_event
        self.started_ts = time.time()
        self._bot_lock = threading.Lock()
        self._waking_targets: set[str] = set()
        self._check_running = False
        self._switch_running = False

    def _spawn(self, name: str, fn: Any, *args: Any) -> None:
        def _runner() -> None:
            try:
                fn(*args)
            except Exception as exc:
                log(f"ERROR in bot worker {name}: {redact_secrets(str(exc), self.bot_token, self.chebur_token)}")

        threading.Thread(target=_runner, name=f"bot-{name}", daemon=True).start()

    def _snapshot_waking(self) -> frozenset[str]:
        with self._bot_lock:
            return frozenset(self._waking_targets)

    def _snapshot_state(self) -> FailoverState:
        with self.state_lock:
            return dataclasses.replace(self.state)

    def _dash_kb(self, active_view: str) -> dict[str, Any]:
        return dashboard_keyboard(active_view, has_wol=bool(self.cfg.wol_targets))

    def _build_status(self) -> tuple[str, dict[str, Any]]:
        st = self._snapshot_state()
        tunnels = collect_all_tunnels(self.cfg, sample_rate_sec=0.0)
        metrics = collect_system_metrics(self.cfg.wan_interface, sample_sec=0.35)
        routing_synced = (
            get_live_route_src(self.cfg.route_table) == st.active_ip
            and get_live_route_src("main") == st.active_ip
            and get_live_nft_snat_ip(self.cfg) == st.active_ip
            and has_fwmark_rule(self.cfg)
        )
        text = render_status_dashboard(
            self.cfg, st, tunnels, metrics, routing_synced, bool(self.chebur_token)
        )
        return text, self._dash_kb("status")

    def _build_vpn(self) -> tuple[str, dict[str, Any]]:
        st = self._snapshot_state()
        tunnels = collect_all_tunnels(self.cfg, sample_rate_sec=0.8)
        text = render_vpn_view(
            self.cfg,
            st,
            tunnels,
            get_live_route_src(self.cfg.route_table),
            get_live_route_src("main"),
            get_live_nft_snat_ip(self.cfg),
            has_fwmark_rule(self.cfg),
        )
        return text, self._dash_kb("vpn")

    def _build_server(self) -> tuple[str, dict[str, Any]]:
        metrics = collect_system_metrics(self.cfg.wan_interface, sample_sec=0.8)
        return render_server_view(metrics), self._dash_kb("server")

    def _build_ping(self) -> tuple[str, dict[str, Any]]:
        st = self._snapshot_state()
        tunnel_pings: list[tuple[str, bool, float | None]] = []
        ok0, rtt0 = ping_ipv4(self.cfg.tunnel_peer_ip, source_ip=self.cfg.tunnel_local_ip, count=2, timeout=2)
        tunnel_pings.append((f"Дом ({self.cfg.interface} → {self.cfg.tunnel_peer_ip})", ok0, rtt0))
        for extra in self.cfg.extra_tunnels:
            ok_e, rtt_e = ping_ipv4(extra.tunnel_peer_ip, source_ip=extra.tunnel_local_ip, count=2, timeout=2)
            tunnel_pings.append((f"{extra.label} ({extra.interface} → {extra.tunnel_peer_ip})", ok_e, rtt_e))

        broom_wan_pings: list[tuple[str, bool, float | None]] = []
        for cand in self.cfg.candidates:
            ok_c, rtt_c = ping_ipv4(self.cfg.peer_wan_ip, source_ip=cand, count=2, timeout=2)
            broom_wan_pings.append((cand, ok_c, rtt_c))

        wan_pings: list[tuple[str, bool, float | None]] = []
        for target in self.cfg.wan_probe_targets:
            ok_w, rtt_w = ping_ipv4(target, source_ip=st.active_ip, count=2, timeout=2)
            wan_pings.append((target, ok_w, rtt_w))

        ipv6_ok = ping_ipv6("2620:fe::10", count=2, timeout=2)
        text = render_ping_view(self.cfg, st.active_ip, tunnel_pings, broom_wan_pings, wan_pings, ipv6_ok)
        return text, self._dash_kb("ping")

    def _collect_wol_statuses(self) -> list[tuple[WolTarget, bool, float | None]]:
        out: list[tuple[WolTarget, bool, float | None]] = []
        for t in self.cfg.wol_targets:
            ok, rtt = ping_ipv4(t.ip, source_ip=self.cfg.tunnel_local_ip, count=1, timeout=1)
            out.append((t, ok, rtt))
        return out

    def _build_wol(self, note: str | None = None) -> tuple[str, dict[str, Any]]:
        statuses = self._collect_wol_statuses()
        waking = self._snapshot_waking()
        return render_wol_view(statuses, waking_ids=waking, note=note), wol_keyboard(statuses, waking_ids=waking)

    def _watch_wol_boot(self, target: WolTarget) -> None:
        try:
            booted, boot_rtt, elapsed = wait_for_wol_boot(
                target, source_ip=self.cfg.tunnel_local_ip, timeout_sec=self.cfg.wol_wake_timeout_seconds
            )
        finally:
            with self._bot_lock:
                self._waking_targets.discard(target.id)

        if self.stop_event.is_set():
            return
        if booted:
            rtt_s = f" (<code>{boot_rtt:.1f} ms</code>)" if boot_rtt is not None else ""
            msg = f"🟢 <b>{esc(target.label)} включился!</b> Ответил на пинг за <code>{int(round(elapsed))}с</code>{rtt_s}."
        else:
            msg = (
                f"🟡 <b>{esc(target.label)}</b> не ответил на пинг за <code>{self.cfg.wol_wake_timeout_seconds}с</code>.\n"
                "Возможно, ещё загружается или не включён WoL."
            )
        kb = {"inline_keyboard": [[{"text": "🔌 Статус ПК", "callback_data": "cb:wol"}, {"text": "📊 Дашборд", "callback_data": "cb:status"}]]}
        send_telegram(self.bot_token, self.chat_id, msg, parse_mode="HTML", reply_markup=kb)

    def _run_wol_wake(self, targets: list[WolTarget], message_id: int | None) -> None:
        if not targets:
            text, kb = self._build_wol(note="ℹ️ Все ПК уже онлайн.")
            self._reply_or_edit(message_id, text, kb)
            return

        sent_labels: list[str] = []
        failed_labels: list[str] = []
        to_watch: list[WolTarget] = []

        statuses_before = self._collect_wol_statuses()
        online_map = {t.id: online for t, online, _ in statuses_before}

        for target in targets:
            try:
                send_wol_packet(target, source_ip=self.cfg.tunnel_local_ip, repeat=3)
                log(f"Telegram WoL sent to {target.label} ({target.mac} via {target.broadcast_ip}:{target.port})")
                sent_labels.append(target.label)
                if not online_map.get(target.id, False):
                    with self._bot_lock:
                        if target.id not in self._waking_targets:
                            self._waking_targets.add(target.id)
                            to_watch.append(target)
            except Exception as exc:
                err = redact_secrets(str(exc), self.bot_token, self.chebur_token)
                log(f"ERROR sending WoL to {target.label}: {err}")
                failed_labels.append(f"{target.label} ({err})")

        note_parts: list[str] = []
        if sent_labels:
            names = ", ".join(f"<b>{esc(n)}</b>" for n in sent_labels)
            if to_watch:
                note_parts.append(f"⚡ WoL отправлен: {names}. Сообщу, как только поднимется — можно сразу жать дальше!")
            else:
                note_parts.append(f"⚡ WoL отправлен: {names}.")
        if failed_labels:
            note_parts.append(f"❌ Ошибка: <code>{esc('; '.join(failed_labels))}</code>")

        waking = self._snapshot_waking()
        text = render_wol_view(statuses_before, waking_ids=waking, note="\n".join(note_parts))
        kb = wol_keyboard(statuses_before, waking_ids=waking)
        self._reply_or_edit(message_id, text, kb)

        for target in to_watch:
            self._spawn(f"wol-watch-{target.id}", self._watch_wol_boot, target)

    def _run_check(self, targets: list[str], message_id: int | None) -> None:
        with self._bot_lock:
            if self._check_running:
                send_telegram(self.bot_token, self.chat_id, "⏳ Проверка Cheburcheck уже выполняется, подожди пару секунд.", parse_mode="HTML")
                return
            self._check_running = True
        try:
            st = self._snapshot_state()
            wait_text = (
                f"⏳ <b>Проверяю через Cheburcheck</b> ({', '.join(f'<code>{esc(t)}</code>' for t in targets)})…\n"
                f"<i>Обычно занимает 5–20 секунд. Бот остаётся отзывчивым.</i>"
            )
            if message_id is not None:
                edit_telegram_message(self.bot_token, self.chat_id, message_id, wait_text)
            else:
                message_id = send_telegram(self.bot_token, self.chat_id, wait_text, parse_mode="HTML")

            results: list[tuple[str, bool | None, float | None, CheburcheckResult]] = []
            for target in targets:
                ping_ok: bool | None = None
                rtt: float | None = None
                if target in self.cfg.candidates:
                    ping_ok, rtt = ping_ipv4(self.cfg.peer_wan_ip, source_ip=target, count=2, timeout=2)
                cc = query_cheburcheck(self.cfg, target, self.chebur_token)
                results.append((target, ping_ok, rtt, cc))

            text = render_check_view(self.cfg, st.active_ip, results, bool(self.chebur_token))
            kb = self._dash_kb("check")
            self._reply_or_edit(message_id, text, kb)
        finally:
            with self._bot_lock:
                self._check_running = False

    def _run_switch(self, target_ip: str, message_id: int | None) -> None:
        with self._bot_lock:
            if self._switch_running:
                send_telegram(self.bot_token, self.chat_id, "⏳ Переключение IP уже выполняется.", parse_mode="HTML")
                return
            self._switch_running = True
        try:
            if target_ip not in self.cfg.candidates:
                msg = f"❌ IP <code>{esc(target_ip)}</code> не в списке кандидатов: {', '.join(f'<code>{esc(c)}</code>' for c in self.cfg.candidates)}"
                self._reply_or_edit(message_id, msg, self._dash_kb("status"))
                return

            with self.state_lock:
                old_ip = self.state.active_ip
                if old_ip == target_ip:
                    msg = f"ℹ️ IP <code>{esc(target_ip)}</code> уже активен."
                    self._reply_or_edit(message_id, msg, self._dash_kb("status"))
                    return

            progress = f"⏳ Переключаю активный IPv4: <code>{esc(old_ip)}</code> → <code>{esc(target_ip)}</code>…"
            if message_id is not None:
                edit_telegram_message(self.bot_token, self.chat_id, message_id, progress)
            else:
                message_id = send_telegram(self.bot_token, self.chat_id, progress, parse_mode="HTML")

            try:
                with self.state_lock:
                    old_ip = self.state.active_ip
                    apply_active_ip(self.cfg, target_ip, reset_peer_endpoint=True)
                    self.state.active_ip = target_ip
                    self.state.last_switch_ts = time.time()
                    self.state.last_alert_ts = self.state.last_switch_ts
                    self.state.last_alert_kind = "manual_switch"
                    save_state(self.cfg, self.state)
            except Exception as exc:
                err = redact_secrets(str(exc), self.bot_token, self.chebur_token)
                self._reply_or_edit(message_id, f"❌ Ошибка переключения: <code>{esc(err)}</code>", self._dash_kb("status"))
                return

            log(f"Manual Telegram IPv4 switch: {old_ip} -> {target_ip}")
            recovered, rec_rtt = wait_for_recovery(self.cfg)
            rec_text = (
                f"🟢 восстановлен (<code>{rec_rtt:.1f} ms</code>)"
                if (recovered and rec_rtt is not None)
                else ("🟢 восстановлен" if recovered else "🟡 пока не отвечает (ждёт handshake)")
            )
            msg = "\n".join(
                [
                    "🔀 <b>Ручное переключение IPv4 выполнено</b>",
                    f"Старый IP: <code>{esc(old_ip)}</code>",
                    f"Новый IP: <code>{esc(target_ip)}</code>",
                    f"Туннель {esc(self.cfg.interface)}: {rec_text}",
                    "",
                    f"<i>Выполнено: {esc(now_msk_str())}</i>",
                ]
            )
            self._reply_or_edit(message_id, msg, self._dash_kb("status"))
        finally:
            with self._bot_lock:
                self._switch_running = False

    def _reply_or_edit(self, message_id: int | None, text: str, reply_markup: dict[str, Any] | None = None) -> None:
        if message_id is not None:
            edit_telegram_message(self.bot_token, self.chat_id, message_id, text, reply_markup=reply_markup)
        else:
            send_telegram(self.bot_token, self.chat_id, text, parse_mode="HTML", reply_markup=reply_markup)

    def _handle_command(self, cmd: str, args: list[str]) -> None:
        if cmd in ("/start", "/status", "/dash"):
            self._spawn("cmd-status", lambda: self._reply_or_edit(None, *self._build_status()))
        elif cmd == "/vpn":
            self._spawn("cmd-vpn", lambda: self._reply_or_edit(None, *self._build_vpn()))
        elif cmd == "/server":
            self._spawn("cmd-server", lambda: self._reply_or_edit(None, *self._build_server()))
        elif cmd == "/ping":
            self._spawn("cmd-ping", lambda: self._reply_or_edit(None, *self._build_ping()))
        elif cmd == "/wol":
            if not self.cfg.wol_targets:
                send_telegram(self.bot_token, self.chat_id, "🔌 Wake-on-LAN не настроен.", parse_mode="HTML")
                return
            if args:
                if len(args) == 1 and args[0].strip().lower() in ("all", "все"):
                    self._spawn("cmd-wol-all", self._run_wol_wake, list(self.cfg.wol_targets), None)
                    return
                resolved: list[WolTarget] = []
                unknown: list[str] = []
                for arg in args:
                    t = find_wol_target(self.cfg, arg)
                    if t is None:
                        unknown.append(arg)
                    elif t not in resolved:
                        resolved.append(t)
                if unknown:
                    ids = ", ".join(f"<code>{esc(t.id)}</code>" for t in self.cfg.wol_targets)
                    send_telegram(
                        self.bot_token,
                        self.chat_id,
                        f"❌ Неизвестный ПК: {', '.join(f'<code>{esc(u)}</code>' for u in unknown)}. Доступны: {ids}, <code>all</code>",
                        parse_mode="HTML",
                    )
                    return
                self._spawn("cmd-wol", self._run_wol_wake, resolved, None)
            else:
                self._spawn("cmd-wol-menu", lambda: self._reply_or_edit(None, *self._build_wol()))
        elif cmd == "/check":
            if args:
                target = args[0].strip()
                if not is_valid_check_target(target):
                    send_telegram(
                        self.bot_token,
                        self.chat_id,
                        "❌ Некорректная цель. Пример: <code>/check 217.144.189.29</code> или <code>/check discord.com</code>",
                        parse_mode="HTML",
                    )
                    return
                self._spawn("cmd-check", self._run_check, [target], None)
            else:
                self._spawn("cmd-check", self._run_check, list(self.cfg.candidates), None)
        elif cmd == "/switch":
            if args:
                self._spawn("cmd-switch", self._run_switch, args[0].strip(), None)
            else:
                st = self._snapshot_state()
                text = f"🔀 <b>Переключение активного IPv4</b>\nТекущий: <code>{esc(st.active_ip)}</code>\nВыбери новый адрес:"
                send_telegram(
                    self.bot_token,
                    self.chat_id,
                    text,
                    parse_mode="HTML",
                    reply_markup=switch_menu_keyboard(self.cfg, st.active_ip),
                )
        elif cmd == "/help":
            send_telegram(
                self.bot_token,
                self.chat_id,
                render_help_view(self.cfg),
                parse_mode="HTML",
                reply_markup=self._dash_kb("status"),
            )

    def _handle_callback(self, cb: dict[str, Any]) -> None:
        cb_id = str(cb.get("id", ""))
        data = str(cb.get("data", ""))
        msg = cb.get("message") if isinstance(cb.get("message"), dict) else {}
        chat = msg.get("chat") if isinstance(msg.get("chat"), dict) else {}
        if not is_authorized_chat(chat.get("id"), self.chat_id):
            return
        message_id = msg.get("message_id") if isinstance(msg.get("message_id"), int) else None

        if data == "cb:noop":
            answer_callback_query(self.bot_token, cb_id, "Этот IP уже активен")
            return
        if data == "cb:status":
            answer_callback_query(self.bot_token, cb_id, "Обновляю дашборд…")
            self._spawn("cb-status", lambda: self._reply_or_edit(message_id, *self._build_status()))
        elif data == "cb:vpn":
            answer_callback_query(self.bot_token, cb_id, "Собираю метрики VPN…")
            self._spawn("cb-vpn", lambda: self._reply_or_edit(message_id, *self._build_vpn()))
        elif data == "cb:server":
            answer_callback_query(self.bot_token, cb_id, "Собираю метрики сервера…")
            self._spawn("cb-server", lambda: self._reply_or_edit(message_id, *self._build_server()))
        elif data == "cb:ping":
            answer_callback_query(self.bot_token, cb_id, "Пингую…")
            self._spawn("cb-ping", lambda: self._reply_or_edit(message_id, *self._build_ping()))
        elif data == "cb:wol":
            answer_callback_query(self.bot_token, cb_id, "Проверяю статус ПК…")
            self._spawn("cb-wol", lambda: self._reply_or_edit(message_id, *self._build_wol()))
        elif data == "cb:wol_wake_all":
            answer_callback_query(self.bot_token, cb_id, "Отправляю WoL на все выключенные ПК…")

            def _wake_all_offline() -> None:
                statuses = self._collect_wol_statuses()
                offline = [t for t, online, _ in statuses if not online]
                self._run_wol_wake(offline, message_id)

            self._spawn("cb-wol-all", _wake_all_offline)
        elif data.startswith("cb:wol_wake:"):
            target_id = data[len("cb:wol_wake:") :]
            target = find_wol_target(self.cfg, target_id)
            if target is None:
                answer_callback_query(self.bot_token, cb_id, "ПК не найден")
                return
            answer_callback_query(self.bot_token, cb_id, f"Отправляю WoL на {target.label}…")
            self._spawn(f"cb-wol-{target.id}", self._run_wol_wake, [target], message_id)
        elif data == "cb:check":
            answer_callback_query(self.bot_token, cb_id, "Запускаю Cheburcheck…")
            self._spawn("cb-check", self._run_check, list(self.cfg.candidates), message_id)
        elif data == "cb:switch_menu":
            answer_callback_query(self.bot_token, cb_id)
            st = self._snapshot_state()
            text = f"🔀 <b>Переключение активного IPv4</b>\nТекущий: <code>{esc(st.active_ip)}</code>\nВыбери новый адрес:"
            self._reply_or_edit(message_id, text, switch_menu_keyboard(self.cfg, st.active_ip))
        elif data.startswith("cb:switch_do:"):
            target_ip = data[len("cb:switch_do:") :]
            answer_callback_query(self.bot_token, cb_id, f"Переключаю на {target_ip}…")
            self._spawn("cb-switch", self._run_switch, target_ip, message_id)
        else:
            answer_callback_query(self.bot_token, cb_id)

    def run(self) -> None:
        if register_bot_commands(self.bot_token, self.cfg):
            log("Registered Telegram bot commands via setMyCommands")
        else:
            log("WARN: failed to register Telegram bot commands (will still poll updates)")

        offset = 0
        backoff = 2
        while not self.stop_event.is_set():
            try:
                res = telegram_api_call(
                    self.bot_token,
                    "getUpdates",
                    {
                        "offset": offset,
                        "timeout": 15,
                        "allowed_updates": ["message", "callback_query"],
                    },
                    timeout=25,
                )
                if not res:
                    self.stop_event.wait(backoff)
                    backoff = min(30, backoff * 2)
                    continue
                backoff = 2
                updates = res.get("result")
                if not isinstance(updates, list):
                    continue
                for upd in updates:
                    if not isinstance(upd, dict):
                        continue
                    uid = upd.get("update_id")
                    if isinstance(uid, int) and uid >= offset:
                        offset = uid + 1
                    if "callback_query" in upd and isinstance(upd["callback_query"], dict):
                        self._handle_callback(upd["callback_query"])
                        continue
                    msg = upd.get("message")
                    if not isinstance(msg, dict):
                        continue
                    chat = msg.get("chat") if isinstance(msg.get("chat"), dict) else {}
                    if not is_authorized_chat(chat.get("id"), self.chat_id):
                        continue
                    msg_date = msg.get("date")
                    if isinstance(msg_date, (int, float)) and msg_date < (self.started_ts - 60):
                        continue
                    text = msg.get("text")
                    if not isinstance(text, str):
                        continue
                    parsed = parse_bot_command(text)
                    if parsed is not None:
                        cmd, args = parsed
                        log(f"Telegram command received: {cmd}")
                        self._handle_command(cmd, args)
            except Exception as exc:
                log(f"ERROR in Telegram bot poller: {redact_secrets(str(exc), self.bot_token, self.chebur_token)}")
                self.stop_event.wait(backoff)
                backoff = min(30, backoff * 2)


def run_daemon(cfg: Config, cred_dir: Path | None) -> int:
    bot_token = read_optional_credential(cred_dir, cfg.telegram_bot_token_cred)
    chat_id = read_optional_credential(cred_dir, cfg.telegram_chat_id_cred)
    chebur_token = read_optional_credential(cred_dir, cfg.cheburcheck_api_token_cred)

    state = load_state(cfg)
    state_lock = threading.Lock()
    with state_lock:
        reconcile_active_ip(cfg, state.active_ip)
        save_state(cfg, state)

    bot_enabled = bool(cfg.telegram_bot_commands and bot_token and chat_id)
    log(
        f"Started awg-failover on {cfg.interface}: active_ip={state.active_ip}, "
        f"candidates={list(cfg.candidates)}, extra_tunnels={[t.interface for t in cfg.extra_tunnels]}, "
        f"wol_targets={[w.id for w in cfg.wol_targets]}, "
        f"telegram={'on' if (bot_token and chat_id) else 'off'}, "
        f"telegram_bot_commands={'on' if bot_enabled else 'off'}, "
        f"cheburcheck_probe_token={'on' if chebur_token else 'off'}"
    )

    stop_event = threading.Event()

    def _stop(_signum: int, _frame: Any) -> None:
        stop_event.set()

    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGINT, _stop)

    if bot_enabled and bot_token and chat_id:
        poller = TelegramBotPoller(
            cfg=cfg,
            state=state,
            state_lock=state_lock,
            bot_token=bot_token,
            chat_id=chat_id,
            chebur_token=chebur_token,
            stop_event=stop_event,
        )
        threading.Thread(target=poller.run, name="telegram-bot", daemon=True).start()

    consecutive_failures = 0
    while not stop_event.is_set():
        try:
            with state_lock:
                current_ip = state.active_ip
                reconcile_active_ip(cfg, current_ip)
            healthy, rtt, hs_age = check_tunnel_health(cfg)
            if healthy:
                if consecutive_failures > 0:
                    rtt_str = f"{rtt:.1f}ms" if rtt is not None else "ok"
                    log(f"Tunnel {cfg.interface} healthy again (rtt={rtt_str}, active_ip={current_ip})")
                consecutive_failures = 0
            else:
                consecutive_failures += 1
                hs_str = f"{int(hs_age)}s" if hs_age is not None else "none"
                log(
                    f"Tunnel {cfg.interface} check failed ({consecutive_failures}/{cfg.failure_threshold}, "
                    f"active_ip={current_ip}, hs_age={hs_str})"
                )
                if consecutive_failures >= cfg.failure_threshold:
                    handle_incident(cfg, state, state_lock, bot_token, chat_id, chebur_token)
                    consecutive_failures = 0
        except Exception as exc:
            log(f"ERROR in failover loop: {redact_secrets(str(exc), bot_token, chebur_token)}")

        stop_event.wait(cfg.check_interval_seconds)

    log("Shutting down awg-failover")
    return 0


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description="AmneziaWG IPv4 TSPU failover daemon")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_daemon = sub.add_parser("daemon")
    p_daemon.add_argument("config", type=Path)

    p_status = sub.add_parser("status")
    p_status.add_argument("config", type=Path)

    p_switch = sub.add_parser("switch")
    p_switch.add_argument("config", type=Path)
    p_switch.add_argument("ip")
    p_switch.add_argument("--notify", action="store_true")

    p_test = sub.add_parser("test-notify")
    p_test.add_argument("config", type=Path)

    p_wol = sub.add_parser("wol")
    p_wol.add_argument("config", type=Path)
    p_wol.add_argument("target")
    p_wol.add_argument("--no-wait", action="store_true")

    args = parser.parse_args(argv[1:])
    cfg = load_config(args.config)
    cred_dir_env = os.environ.get("CREDENTIALS_DIRECTORY")
    cred_dir = Path(cred_dir_env) if cred_dir_env else None

    if args.cmd == "daemon":
        return run_daemon(cfg, cred_dir)

    if args.cmd == "status":
        state = load_state(cfg)
        healthy, rtt, hs_age = check_tunnel_health(cfg)
        out = {
            "state_active_ip": state.active_ip,
            "candidates": list(cfg.candidates),
            "route_table_src": get_live_route_src(cfg.route_table),
            "main_route_src": get_live_route_src("main"),
            "nft_snat_ip": get_live_nft_snat_ip(cfg),
            "fwmark_rule_present": has_fwmark_rule(cfg),
            "tunnel_healthy": healthy,
            "tunnel_rtt_ms": rtt,
            "handshake_age_seconds": round(hs_age, 1) if hs_age is not None else None,
        }
        print(json.dumps(out, indent=2))
        return 0

    if args.cmd == "switch":
        if args.ip not in cfg.candidates:
            sys.stderr.write(f"ERROR: {args.ip} is not in candidates {list(cfg.candidates)}\n")
            return 2
        state = load_state(cfg)
        old_ip = state.active_ip
        apply_active_ip(cfg, args.ip, reset_peer_endpoint=True)
        state.active_ip = args.ip
        state.last_switch_ts = time.time()
        save_state(cfg, state)
        recovered, rtt = wait_for_recovery(cfg)
        print(
            json.dumps(
                {
                    "old_ip": old_ip,
                    "new_ip": args.ip,
                    "recovered": recovered,
                    "rtt_ms": rtt,
                },
                indent=2,
            )
        )
        if args.notify:
            bot_token = read_optional_credential(cred_dir, cfg.telegram_bot_token_cred)
            chat_id = read_optional_credential(cred_dir, cfg.telegram_chat_id_cred)
            rec = f"OK ({rtt:.1f} ms)" if (recovered and rtt is not None) else ("OK" if recovered else "FAIL")
            send_telegram(
                bot_token,
                chat_id,
                f"🔧 bram awg-failover: ручное переключение IPv4\n{old_ip} → {args.ip}\nТуннель {cfg.interface}: {rec}",
            )
        return 0 if recovered else 1

    if args.cmd == "test-notify":
        bot_token = read_optional_credential(cred_dir, cfg.telegram_bot_token_cred)
        chat_id = read_optional_credential(cred_dir, cfg.telegram_chat_id_cred)
        state = load_state(cfg)
        ok = send_telegram(
            bot_token,
            chat_id,
            f"✅ bram awg-failover подключён.\nАктивный IPv4: {state.active_ip}\nКандидаты: {', '.join(cfg.candidates)}",
        )
        return 0 if ok else 1

    if args.cmd == "wol":
        target = find_wol_target(cfg, args.target)
        if target is None:
            sys.stderr.write(f"ERROR: unknown WoL target {args.target!r}; known: {[t.id for t in cfg.wol_targets]}\n")
            return 2
        send_wol_packet(target, source_ip=cfg.tunnel_local_ip, repeat=3)
        if args.no_wait:
            print(json.dumps({"sent": True, "target": target.id, "label": target.label, "mac": target.mac}, indent=2))
            return 0
        online, rtt, elapsed = wait_for_wol_boot(target, source_ip=cfg.tunnel_local_ip, timeout_sec=cfg.wol_wake_timeout_seconds)
        print(
            json.dumps(
                {
                    "sent": True,
                    "target": target.id,
                    "label": target.label,
                    "online": online,
                    "rtt_ms": rtt,
                    "elapsed_sec": round(elapsed, 1),
                },
                indent=2,
            )
        )
        return 0 if online else 1

    return 2


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
