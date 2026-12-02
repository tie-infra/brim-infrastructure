import unittest
from pathlib import Path

import awg_failover as af


def mk_cc(ip: str, blocked: bool, summary: str = "ok") -> af.CheburcheckResult:
    return af.CheburcheckResult(
        target=ip,
        available=True,
        blocked=blocked,
        list_blocked=blocked,
        probe_ok=0 if blocked else 2,
        probe_blocked=2 if blocked else 0,
        probe_uncertain=0,
        verdicts_summary=summary,
    )


class AwgFailoverTests(unittest.TestCase):
    def test_parse_cheburcheck_sse_lines(self) -> None:
        lines = [
            "event: started\n",
            'data: {"id":"abc","target":"217.144.189.29","online_probes":3}\n',
            "\n",
            "event: result\n",
            'data: {"probe_id":"1","provider":"MTS","verdicts":["tspu_block"]}\n',
            "\n",
            "event: result\n",
            'data: {"probe_id":"2","provider":"Rostelecom","verdicts":["tspu_block","sni_block"]}\n',
            "\n",
            "event: result\n",
            'data: {"probe_id":"3","provider":"Beeline","verdicts":["ok"]}\n',
            "\n",
            "event: done\n",
            'data: {"status":"done","response_count":3,"online_probes":3}\n',
            "\n",
        ]
        ok_c, blk_c, unc_c, summary = af.parse_cheburcheck_sse_lines(lines)
        self.assertEqual((ok_c, blk_c, unc_c), (1, 2, 0))
        self.assertIn("MTS:tspu_block", summary)
        self.assertIn("blocked=2", summary)

        # Real Cheburcheck wire format omits spaces after `event:` / `data:`
        compact = [
            "event:started\n",
            'data:{"id":"x","online_probes":2}\n',
            "\n",
            "event:result\n",
            'data:{"probe_id":"1","provider":"Beeline","verdicts":["ok"]}\n',
            "\n",
            "event:result\n",
            'data:{"probe_id":"2","provider":"MTS","verdicts":["tspu_block"]}\n',
            "\n",
            "event:done\n",
            'data:{"status":"done"}\n',
            "\n",
        ]
        ok2, blk2, unc2, _, details2 = af.parse_cheburcheck_sse_details(compact)
        self.assertEqual((ok2, blk2, unc2), (1, 1, 0))
        self.assertTrue(details2[0].startswith("🔴 MTS:"))

    def test_parse_latest_handshake(self) -> None:
        raw = "peerA\t0\n8dBtOq2tRr89IWmUkH9Tja7iZeCXZStnDIip4L4alVI=\t1795820000\n"
        self.assertIsNone(af.parse_latest_handshake(raw, "peerA"))
        self.assertEqual(
            af.parse_latest_handshake(raw, "8dBtOq2tRr89IWmUkH9Tja7iZeCXZStnDIip4L4alVI="),
            1795820000,
        )

    def test_decide_failover_tspu_ban_switches_to_healthy_candidate(self) -> None:
        active = af.ProbeReport("217.144.189.29", False, None, mk_cc("217.144.189.29", True))
        cand = af.ProbeReport("77.221.155.29", True, 43.2, mk_cc("77.221.155.29", False))
        decision, target, _ = af.decide_failover(active, [cand])
        self.assertEqual(decision, "switch")
        self.assertEqual(target, "77.221.155.29")

    def test_decide_failover_lovit_only_ban_switches_even_if_cheburcheck_clean(self) -> None:
        active = af.ProbeReport("217.144.189.29", False, None, mk_cc("217.144.189.29", False))
        cand = af.ProbeReport("77.221.155.29", True, 44.1, mk_cc("77.221.155.29", False))
        decision, target, _ = af.decide_failover(active, [cand])
        self.assertEqual(decision, "switch")
        self.assertEqual(target, "77.221.155.29")

    def test_decide_failover_home_isp_outage_does_not_switch(self) -> None:
        active = af.ProbeReport("217.144.189.29", False, None, mk_cc("217.144.189.29", False))
        cand = af.ProbeReport("77.221.155.29", False, None, mk_cc("77.221.155.29", False))
        decision, target, _ = af.decide_failover(active, [cand])
        self.assertEqual(decision, "isp_outage")
        self.assertIsNone(target)

    def test_decide_failover_all_blocked_alerts_without_switching(self) -> None:
        active = af.ProbeReport("217.144.189.29", False, None, mk_cc("217.144.189.29", True))
        cand = af.ProbeReport("77.221.155.29", False, None, mk_cc("77.221.155.29", True))
        decision, target, _ = af.decide_failover(active, [cand])
        self.assertEqual(decision, "all_blocked")
        self.assertIsNone(target)

    def test_decide_failover_tunnel_only_issue_does_not_switch(self) -> None:
        active = af.ProbeReport("217.144.189.29", True, 46.5, mk_cc("217.144.189.29", False))
        decision, target, _ = af.decide_failover(active, [])
        self.assertEqual(decision, "tunnel_only")
        self.assertIsNone(target)

    def test_build_nft_snat_script(self) -> None:
        cfg = af.Config(
            interface="awg0",
            wan_interface="eth0",
            gateway="10.0.0.1",
            fw_mark="0x6600",
            route_table=110,
            policy_rule_priority=100,
            candidates=("217.144.189.29", "77.221.155.29"),
            peer_public_key="pub",
            peer_endpoint="broom.brim.su:41763",
            peer_wan_ip="195.170.194.163",
            tunnel_local_ip="10.66.0.1",
            tunnel_peer_ip="10.66.0.2",
            snat_subnet="10.66.0.0/23",
            nft_table="inet vpn-nat",
            nft_chain="postrouting-v4",
            wan_probe_targets=("9.9.9.10",),
            check_interval_seconds=30,
            failure_threshold=3,
            handshake_max_age_seconds=180,
            cooldown_seconds=900,
            recovery_wait_seconds=20,
            cheburcheck_base_url="https://cheburcheck.ru/api/v1",
            cheburcheck_timeout_seconds=35,
            state_file=Path("/tmp/state.json"),
            telegram_bot_token_cred=None,
            telegram_chat_id_cred=None,
            cheburcheck_api_token_cred=None,
        )
        script = af.build_nft_snat_script(cfg, "77.221.155.29")
        self.assertIn("flush chain inet vpn-nat postrouting-v4", script)
        self.assertIn('oifname "eth0" ip saddr 10.66.0.0/23 snat ip to 77.221.155.29', script)

    def test_format_helpers(self) -> None:
        self.assertEqual(af.format_bytes(512), "512 B")
        self.assertEqual(af.format_bytes(2048), "2.0 KiB")
        self.assertEqual(af.format_bytes(1024**3 * 2.5), "2.5 GiB")
        self.assertEqual(af.format_rate(125_000), "1.0 Mbps")
        self.assertEqual(af.format_rate(12_500), "100 Kbps")
        self.assertEqual(af.format_duration(45), "45s")
        self.assertEqual(af.format_duration(3725), "1h 2m")
        self.assertEqual(af.format_duration(90061), "1d 1h 1m")
        self.assertEqual(af.format_bar(50.0, width=10), "█████░░░░░  50%")
        self.assertEqual(af.format_bar(None, width=4), "░░░░   —%")

    def test_awg_and_proc_parsers(self) -> None:
        ep_out = "peerA\t(none)\npeerB\t[2a00:f440:0:614::11]:43821\n"
        self.assertIsNone(af.parse_awg_endpoints(ep_out, "peerA"))
        self.assertEqual(af.parse_awg_endpoints(ep_out, "peerB"), "[2a00:f440:0:614::11]:43821")

        tr_out = "peerB\t123456\t789012\n"
        self.assertEqual(af.parse_awg_transfer(tr_out, "peerB"), (123456, 789012))

        stat_txt = "cpu  100 10 50 800 40 0 0 0 0 0\ncpu0 50 5 25 400 20 0 0 0 0 0\n"
        self.assertEqual(af.parse_proc_stat_cpu(stat_txt), (1000, 840))

        mem_txt = "MemTotal: 2000000 kB\nMemFree: 500000 kB\nMemAvailable: 1500000 kB\nSwapTotal: 100000 kB\nSwapFree: 80000 kB\n"
        self.assertEqual(
            af.parse_proc_meminfo(mem_txt),
            (500000 * 1024, 2000000 * 1024, 20000 * 1024, 100000 * 1024),
        )

        net_txt = "Inter-| Receive\n face |bytes packets\n  lo: 100 1 0 0 0 0 0 0 100 1\n eth0: 1111 2 0 0 0 0 0 0 2222 3\n"
        self.assertEqual(af.parse_proc_net_dev(net_txt, "eth0"), (1111, 2222))
        self.assertIsNone(af.parse_proc_net_dev(net_txt, "wg9"))

    def test_bot_command_parsing_auth_and_target_validation(self) -> None:
        self.assertEqual(af.parse_bot_command("/status"), ("/status", []))
        self.assertEqual(af.parse_bot_command("/status@MyVpnBot"), ("/status", []))
        self.assertEqual(af.parse_bot_command("  /check@MyVpnBot  77.221.155.29 "), ("/check", ["77.221.155.29"]))
        self.assertIsNone(af.parse_bot_command("hello bot"))

        self.assertTrue(af.is_authorized_chat(446726311, "446726311"))
        self.assertFalse(af.is_authorized_chat(999999999, "446726311"))
        self.assertFalse(af.is_authorized_chat(446726311, None))

        self.assertTrue(af.is_valid_check_target("217.144.189.29"))
        self.assertTrue(af.is_valid_check_target("discord.com"))
        self.assertTrue(af.is_valid_check_target("2a01:e5c0:4ce3::2"))
        self.assertFalse(af.is_valid_check_target("bad target"))
        self.assertFalse(af.is_valid_check_target("https://evil.test/foo?bar=1"))

        self.assertEqual(af.redact_secrets("err token=ABC123 secret=XYZ", "ABC123", "XYZ"), "err token=<redacted> secret=<redacted>")

    def test_dashboard_renderers_and_keyboards(self) -> None:
        cfg = af.Config(
            interface="awg0",
            wan_interface="eth0",
            gateway="10.0.0.1",
            fw_mark="0x6600",
            route_table=110,
            policy_rule_priority=100,
            candidates=("217.144.189.29", "77.221.155.29"),
            peer_public_key="pub0",
            peer_endpoint="broom.brim.su:41763",
            peer_wan_ip="195.170.194.163",
            tunnel_local_ip="10.66.0.1",
            tunnel_peer_ip="10.66.0.2",
            snat_subnet="10.66.0.0/23",
            nft_table="inet vpn-nat",
            nft_chain="postrouting-v4",
            wan_probe_targets=("9.9.9.10",),
            check_interval_seconds=30,
            failure_threshold=3,
            handshake_max_age_seconds=180,
            cooldown_seconds=900,
            recovery_wait_seconds=20,
            cheburcheck_base_url="https://cheburcheck.ru/api/v1",
            cheburcheck_timeout_seconds=35,
            state_file=Path("/tmp/state.json"),
            telegram_bot_token_cred=None,
            telegram_chat_id_cred=None,
            cheburcheck_api_token_cred=None,
            extra_tunnels=(
                af.ExtraTunnel("awg1", "Релей brim", "pub1", "10.66.1.1", "10.66.1.2"),
            ),
        )
        state = af.FailoverState(active_ip="217.144.189.29")
        tunnels = [
            af.TunnelSnapshot("awg0", "Дом (awg0)", True, 45.2, 12.0, "195.170.194.163:41763", 1024**3, 2 * 1024**3, 125_000, 250_000),
            af.TunnelSnapshot("awg1", "Релей brim (awg1)", True, 50.1, 8.0, "[2a00:f440:0:614::11]:43821", 512 * 1024**2, 1024**3, 62_500, 125_000),
        ]
        metrics = af.SystemMetrics(
            hostname="bram",
            kernel="6.12.0",
            uptime_sec=100000.0,
            load1=0.05,
            load5=0.08,
            load15=0.10,
            cpu_count=2,
            cpu_percent=15.0,
            mem_used_bytes=400 * 1024**2,
            mem_total_bytes=2000 * 1024**2,
            swap_used_bytes=0,
            swap_total_bytes=0,
            disk_used_bytes=5 * 1024**3,
            disk_total_bytes=20 * 1024**3,
            wan_interface="eth0",
            wan_rx_bytes=10 * 1024**3,
            wan_tx_bytes=12 * 1024**3,
            wan_rx_bps=1_250_000.0,
            wan_tx_bps=2_500_000.0,
            conntrack_count=350,
            conntrack_max=65536,
        )
        status_html = af.render_status_dashboard(cfg, state, tunnels, metrics, True, True)
        self.assertIn("217.144.189.29", status_html)
        self.assertIn("Дом (awg0)", status_html)
        self.assertIn("Релей brim (awg1)", status_html)
        self.assertIn("SSE-пробы ✓", status_html)

        vpn_html = af.render_vpn_view(cfg, state, tunnels, "217.144.189.29", "217.144.189.29", "217.144.189.29", True)
        self.assertIn("1.0 Mbps", vpn_html)
        self.assertIn("Table 110 src", vpn_html)

        srv_html = af.render_server_view(metrics)
        self.assertIn("350 / 65536", srv_html)
        self.assertIn("10.0 Mbps", srv_html)

        kb = af.switch_menu_keyboard(cfg, "217.144.189.29")
        callbacks = [btn["callback_data"] for row in kb["inline_keyboard"] for btn in row]
        self.assertIn("cb:noop", callbacks)
        self.assertIn("cb:switch_do:77.221.155.29", callbacks)

    def test_wol_magic_packet_and_views(self) -> None:
        pkt = af.build_wol_magic_packet("9C:6B:00:CD:6A:B3")
        self.assertEqual(len(pkt), 102)
        self.assertEqual(pkt[:6], b"\xff" * 6)
        self.assertEqual(pkt[6:], bytes.fromhex("9c6b00cd6ab3") * 16)
        self.assertEqual(af.build_wol_magic_packet("9c-6b-00-cd-6a-b3"), pkt)
        with self.assertRaises(ValueError):
            af.build_wol_magic_packet("not-a-mac")

        brim = af.WolTarget("brim", "BrimPC-2", "9C:6B:00:CD:6A:B3", "192.168.1.175")
        waifu = af.WolTarget("waifu", "WAIFU", "18:C0:4D:AA:AF:7F", "192.168.1.125")
        cfg = af.Config(
            interface="awg0",
            wan_interface="eth0",
            gateway="10.0.0.1",
            fw_mark="0x6600",
            route_table=110,
            policy_rule_priority=100,
            candidates=("217.144.189.29",),
            peer_public_key="pub0",
            peer_endpoint="broom.brim.su:41763",
            peer_wan_ip="195.170.194.163",
            tunnel_local_ip="10.66.0.1",
            tunnel_peer_ip="10.66.0.2",
            snat_subnet="10.66.0.0/23",
            nft_table="inet vpn-nat",
            nft_chain="postrouting-v4",
            wan_probe_targets=("9.9.9.10",),
            check_interval_seconds=30,
            failure_threshold=3,
            handshake_max_age_seconds=180,
            cooldown_seconds=900,
            recovery_wait_seconds=20,
            cheburcheck_base_url="https://cheburcheck.ru/api/v1",
            cheburcheck_timeout_seconds=35,
            state_file=Path("/tmp/state.json"),
            telegram_bot_token_cred=None,
            telegram_chat_id_cred=None,
            cheburcheck_api_token_cred=None,
            wol_targets=(brim, waifu),
        )
        self.assertEqual(af.find_wol_target(cfg, "BRIM"), brim)
        self.assertEqual(af.find_wol_target(cfg, "waifu"), waifu)
        self.assertEqual(af.find_wol_target(cfg, "BrimPC-2"), brim)
        self.assertIsNone(af.find_wol_target(cfg, "unknown"))

        cmds = [c["command"] for c in af.build_bot_commands(cfg)]
        self.assertIn("wol", cmds)
        dash_kb = af.dashboard_keyboard("status", has_wol=True)
        dash_cbs = [btn["callback_data"] for row in dash_kb["inline_keyboard"] for btn in row]
        self.assertIn("cb:wol", dash_cbs)

        statuses = [(brim, True, 45.6), (waifu, False, None)]
        wol_html = af.render_wol_view(statuses, waking_ids={"waifu"}, note="⚡ WoL отправлен")
        self.assertIn("BrimPC-2", wol_html)
        self.assertIn("45.6 ms", wol_html)
        self.assertIn("WAIFU", wol_html)
        self.assertIn("жду загрузки", wol_html)
        self.assertIn("⚡ WoL отправлен", wol_html)
        wkb = af.wol_keyboard(statuses, waking_ids={"waifu"})
        wcbs = [btn["callback_data"] for row in wkb["inline_keyboard"] for btn in row]
        self.assertIn("cb:wol_wake:brim", wcbs)
        self.assertIn("cb:wol_wake:waifu", wcbs)
        self.assertIn("cb:wol_wake_all", wcbs)


if __name__ == "__main__":
    unittest.main()
