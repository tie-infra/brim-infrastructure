# Network & VPN Architecture Reference (`brim-infrastructure`)

## End-to-End Topology

```text
[Home LAN 192.168.1.0/24]
            │
            ▼
  broom (OpenWrt, LAN 192.168.1.1, IPv4-only WAN)
   ├─ Direct WAN: local_ips, bypass_ips, @ru_ips, @ru_dns_ips4,
   │              @valve_sdr_ips UDP {3478, 27015-27200}
   └─ Foreign IPv4 + IPv6 (NAT66, mark 0x1 -> table 100)
            │
            ▼  awg0 (AWG 3.1, MTU 1300, 10.66.0.0/30, fd66:66:0::/64)
            │  broom passive responder  <──  bram initiates (outbound-only)
            ▼
  bram (Amsterdam exit VPS, NixOS, Aeza, underlay PMTU 1452B)
   ├─ Active + spare IPv4 and IPv6 (see hosts/bram/networking.nix)
   ├─ Zero inbound VPN ports (initiates both awg0 and awg1 outbound)
   ├─ NAT: inet vpn-nat (MSS clamping + IPv4 SNAT postrouting-v4 + IPv6 SNAT)
   ├─ awg-failover: IPv4 TSPU failover (table 110, fwMark 0x6600) + Telegram bot
   │                (/status, /vpn, /server, /ping, /check, /switch, /wol)
   └─ awg1 (AWG 3.1, MTU 1280, 10.66.1.0/30, fd66:66:1::/64)
            │  bram initiates over IPv6 ──> brim passive responder
            ▼
  brim (Moscow relay & services VPS, NixOS, see hosts/brim/networking.nix)
   ├─ awg0 passive responder (table 100, source-routed from 10.66.1.2 / fd66:66:1::2)
   ├─ sing-box (:8443 UDP Hysteria 2 + :8443 TCP VLESS Vision Reality)
   │    ├─ RU domains / geoip-ru -> direct (Moscow WAN)
   │    └─ Foreign -> bram-awg (bound to awg0 -> table 100 -> bram)
   ├─ happ-sub ([::1]:18000 behind Caddy https://vpn.brim.su:8000/sub/<token>)
   └─ zapret/nfqws (skips awg0 and sing-box user; host services only)
```

## Key Routing & Firewall Details

### `broom` (`hosts/broom/`)
- **`90-vpn-pbr.nft` (`table inet vpn_pbr`, hook `prerouting` priority `mangle`):**
  - Inbound WAN `ct state new` gets `ct mark |= 0x2` so return traffic for WAN→LAN port forwards (declared in `hosts/broom/config.json`) always leaves via WAN.
  - Only `br-lan` traffic is policy-routed; DNS (`53`/`853`) stays local (`dnsmasq-full` + `https-dns-proxy` Quad9 DNS10 DoH).
  - `@ru_ips` / `@ru_ips6` refresh daily via `/etc/vpn-pbr/update-ru-ips.sh` (IPdeny).
  - `@ru_dns_ips4` / `@ru_dns_ips6` are populated dynamically by a single combined `dhcp.ru_dns` `ipset` entry in `hosts/broom/config.json` (generating one `nftset=.../4#...#ru_dns_ips4,6#...#ru_dns_ips6` line).
  - `/etc/init.d/dnsmasq-v4only` runs a loopback-only `dnsmasq --filter-AAAA` helper on `127.0.0.1#5354` (upstream `https-dns-proxy` `127.0.0.1#5053`); main `dnsmasq` forwards all `ru_dns` domains there via `extraconftext` so direct-WAN domains return only IPv4 `A` records while foreign/VPN domains retain full `A + AAAA`.
  - Bypassed/RU IPv6 destinations are rejected immediately (`tcp reset` / `icmpv6 port-unreachable`) because WAN has no IPv6 — prevents 21s Windows TCP failover stalls.
  - `@valve_sdr_ips` bypasses only `udp dport { 3478, 27015-27200 }` to avoid `awg0` 1300B MTU drops on 1328B Valve SDR probes and NAT mismatch on RU P2P game servers (e.g., Enshrouded).
- **Wake-on-LAN bridge (`bram` → `broom` → LAN):**
  - `hosts/broom/files/etc/hotplug.d/iface/90-wol-arp` installs permanent ARP `192.168.1.254 -> ff:ff:ff:ff:ff:ff` on `br-lan`.
  - `Allow-Bram-WoL` forwards UDP/9 from `10.66.0.1` (`vpn` zone) to `192.168.1.254` (`lan` zone).
  - `Allow-Bram-LAN-Ping` + per-target `SNAT-Bram-Ping-*` MASQUERADE rules allow `bram` to probe LAN hosts via ICMP even when Windows Firewall blocks non-LAN ICMP.
- **Intentionally unmanaged on `broom`:** `wireless` (Wi-Fi SSID/WPA), `dropbear` SSH keys, `br-lan` bridge ports, hardware MAC/DUID.

### `bram` (`hosts/bram/` & `packages/awg-failover/`)
- **IPv4 failover:** `services.awg-failover` monitors `awg0` reachability/TSPU blocking and atomically swaps table `110` source routing + `inet vpn-nat` `postrouting-v4` SNAT between active and spare IPv4s without restarting `awg0`.
- **Cheburcheck API:** configured via `cheburcheckApiTokenFile` (`secrets/bram.sops.yaml` key `awg-failover/cheburcheck-api-token`). Note: Cheburcheck SSE may omit the space after `event:` (e.g. `event:done`).
- **Bot & WoL architecture:** all command and inline-callback handlers run in daemon threads; `/wol` sends 3 UDP/9 Magic Packets immediately and runs parallel 45s ping watchers so multiple PCs can be woken concurrently (including `⚡ Включить все выключенные` / `/wol all`).

### `brim` (`hosts/brim/` & `packages/happ-sub/`)
- **Ports:** Caddy owns `:443` TCP/UDP; `sing-box` owns `:8443` UDP (Hysteria 2 + salamander obfs + Cloudflare DNS-01 ACME) and `:8443` TCP (VLESS XTLS-Vision Reality handshaking against local Caddy `127.0.0.1:443`).
- **Reverse-path filtering:** `hosts/brim/amneziawg.nix` adds `extraReversePathFilterRules` for `iifname "awg0"` because `awg0` routes live in policy table `100` (keeping the main routing table untouched for host services).
- **Subscriptions:** Caddy proxies `https://vpn.brim.su:8000/sub/*` to `happ-sub` on `[::1]:18000`. Tokens are Marzban-compatible HMAC tokens minted with `happ-sub/marzban-jwt-secret`.

## Validation & Deployment Checklists

### Before Pushing Nix Changes (`brim` / `bram`)
1. Stage new files: `git add <path>` (Git-backed flake omits untracked files).
2. Format changed `.nix` files: `nix fmt ./path/to/file.nix`.
3. Run Python unit tests if touching `packages/*`:
   - `python -m unittest discover -s packages/awg-failover -p "test_*.py"`
   - `python -m unittest discover -s packages/broom-deploy -p "test_*.py"`
   - `python -m unittest discover -s packages/happ-sub -p "test_*.py"`
4. Check whitespace: `git diff --check`.
5. Run Nix checks (locally or via SSH on `bram`/`brim` from Windows):
   - `nix flake check --all-systems`
   - `nix eval --raw .#nixosConfigurations.<host>.config.system.build.toplevel.drvPath`
   - `nix build --no-link .#nixosConfigurations.<host>.pkgs.<package>` (when changing a package)

### Deploying & Verifying
- **`brim` / `bram`:** push to `main` (monitor GitHub Actions `Deploy` workflow) or run `task switch:brim` / `task switch:bram`. Verify `systemctl status` and `journalctl -u <service>` on the target host.
- **`broom`:** run `broom-deploy diff` -> `broom-deploy deploy` -> `broom-deploy check`. Verify live rules (`nft list table inet vpn_pbr`) and logs (`logread`) over SSH.
