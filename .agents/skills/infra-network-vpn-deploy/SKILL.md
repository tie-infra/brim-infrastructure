---
name: infra-network-vpn-deploy
description: >-
  Runbook for modifying network routing, VPN tunnels, client VPN subscriptions,
  Telegram failover/WoL bot, and deploying brim, bram, and broom in
  brim-infrastructure. Use whenever changing split routing, firewall rules,
  AmneziaWG, sing-box, happ-sub, awg-failover, SOPS secrets, or deploying hosts.
---

# Network, VPN & Deployment Runbook (`brim-infrastructure`)

For full topology, routing/firewall mechanics, and validation checklists, read
[network-vpn-reference.md](./references/network-vpn-reference.md).

## Where Configuration Lives

| Host / Scope | Role & Access | Configuration Files | Secrets (`.sops.yaml`) |
| :--- | :--- | :--- | :--- |
| **`broom`** | Home OpenWrt router (`hosts/broom/config.json` `host`, LAN `192.168.1.0/24`, IPv4-only WAN) | `hosts/broom/config.json` (UCI), `hosts/broom/files/` (`90-vpn-pbr.nft`, `update-ru-ips.sh`, `90-wol-arp`, `dnsmasq-v4only`, crontab), `hosts/broom/README.md`, `packages/broom-deploy/` | `secrets/broom.sops.yaml` (`admin_tie`, `admin_brim` only) |
| **`bram`** | Amsterdam exit VPS, NixOS (`nixos@bram-spare.brim.su`, active + spare IPv4 + IPv6 in `hosts/bram/networking.nix`) | `hosts/bram/{configuration,networking,amneziawg,awg-failover}.nix`, `modules/{amneziawg,awg-failover}.nix`, `packages/awg-failover/` | `secrets/bram.sops.yaml` (`admin_tie`, `admin_brim`, `server_bram`) |
| **`brim`** | Moscow relay & services VPS, NixOS (`nixos@join.brim.su`, IPs in `hosts/brim/networking.nix`) | `hosts/brim/{configuration,networking,amneziawg,sing-box,caddy,caddy-routes}.nix`, `modules/{amneziawg,happ-sub,zapret/}.nix`, `packages/happ-sub/` | `secrets/brim.sops.yaml` (`admin_tie`, `admin_brim`, `server_brim`) |
| **Composition** | Host assembly, overlays, CI & tasks | `configurations.nix`, `nixos-system.nix`, `nixpkgs.nix`, `Taskfile.yml`, `.github/workflows/deploy.yaml` | `.sops.yaml` |

## Changing Network & VPN Configuration

### 1. Home Router Split Routing & Firewall (`broom`)
1. **IP/port bypasses & PBR rules:** edit `hosts/broom/files/usr/share/nftables.d/ruleset-post/90-vpn-pbr.nft` (`table inet vpn_pbr`).
2. **Domain-based direct-WAN bypasses (`ru_dns`), static DHCP leases, firewall rules, AWG UCI:** edit `hosts/broom/config.json` and update `hosts/broom/README.md`.
3. **Preview & deploy (LAN only):**
   - Inside `nix develop`: `task diff:broom`, `task check:broom`, `task deploy:broom`.
   - From Windows without Nix:
     ```powershell
     python packages/broom-deploy/broom_deploy.py diff --config hosts/broom/config.json --identity "$env:USERPROFILE\.ssh\<key>"
     python packages/broom-deploy/broom_deploy.py deploy --config hosts/broom/config.json --identity "$env:USERPROFILE\.ssh\<key>"
     ```
4. **Verify:** `broom-deploy deploy` runs `fw4 check`, snapshots `/etc/config` + managed files, arms a 60s rollback watchdog, verifies health over a fresh SSH session (`fw4 check`, `vpn_pbr`, `awg0`, `dnsmasq`, `https-dns-proxy`), and disarms rollback. Confirm zero drift with `check`.

### 2. Adding or Updating a Client VPN Subscription (`brim`)
1. Add the username to `vpnUsers` in `hosts/brim/sing-box.nix`.
2. Add `sing-box.users.<user>.hy2-password` and `sing-box.users.<user>.vless-uuid` to `secrets/brim.sops.yaml` via SOPS (preserving `.sops.yaml` recipient rules).
3. Validate Nix evaluation/checks and deploy `brim`.
4. Mint the Happ subscription URL (never commit tokens or URLs to Git):
   ```sh
   happ-sub token <user> --sops secrets/brim.sops.yaml
   # Or directly via Python:
   python packages/happ-sub/happ_sub.py token <user> --sops secrets/brim.sops.yaml
   ```
5. Verify the subscription endpoint returns HTTP 200.

### 3. AWG Tunnels, IPv4 Failover, Telegram Bot & WoL (`bram`)
- **Tunnels:** `hosts/bram/amneziawg.nix` (`awg0` -> `broom`, `awg1` -> `brim`) and `hosts/brim/amneziawg.nix` (`awg0` passive responder). Keep AWG 3.1 obfuscation parameters and MTU aligned on both ends.
- **Failover / Telegram dashboard / Cheburcheck / WoL:** configure host options in `hosts/bram/awg-failover.nix` (`modules/awg-failover.nix`) and implementation in `packages/awg-failover/awg_failover.py` (tests in `test_awg_failover.py`).
- **Adding a Wake-on-LAN target** requires updates on both hosts:
  - `broom`: static DHCP lease + `Allow-Bram-LAN-Ping` destination IP + dedicated per-IP `nat` section (`SNAT-Bram-Ping-*`) in `hosts/broom/config.json` (L2 broadcast ARP on `192.168.1.254` is managed by `hosts/broom/files/etc/hotplug.d/iface/90-wol-arp`).
  - `bram`: `/32` entry in `routes` and `allowedIPs` in `hosts/bram/amneziawg.nix`, plus target entry in `services.awg-failover.wolTargets` in `hosts/bram/awg-failover.nix`.

## How Deployment Works

### NixOS Hosts (`brim` and `bram`)
- **Primary path — GitHub Actions (`.github/workflows/deploy.yaml`):**
  - Triggers automatically on push to `main` (ignoring `.github/**`) or manually via `workflow_dispatch`.
  - Runs a matrix for `brim` (`nixos@join.brim.su`) and `bram` (`nixos@bram-spare.brim.su`), uses Cachix (`tie-infra`), enables Cloudflare WARP on the runner for IPv6 reachability, builds `.#brim` / `.#bram`, and runs `nixos-rebuild switch --elevate=sudo`.
- **Manual deploy (from a Nix host):** `task check:brim`, `task switch:brim`, `task check:bram`, `task switch:bram` (`Taskfile.yml`).
- **Validating before push (especially from Windows):**
  - Run `git diff --check` and Python unit tests locally (`python -m unittest discover ...`).
  - Stage new files (`git add <path>`) so Git-backed Nix flakes include them.
  - Run `nix fmt`, `nix flake check --all-systems`, `nix eval`, and `nix build` over SSH on `bram` or `brim` when local `nix` is unavailable.
- **Post-deploy verification:** wait for the `Deploy` workflow to succeed, then verify systemd service health and `journalctl` on the target host.

### OpenWrt Router (`broom`)
- **Never deployed by GitHub Actions.** Always deploy from the home LAN with `broom-deploy`.
- Inspect `git status` before editing and preserve unrelated uncommitted work in `hosts/broom/`.

## Critical Operational Guardrails

- **OpenWrt `dnsmasq` dual-stack `nftset` & `dnsmasq-v4only` sync:** never split IPv4 and IPv6 sets for the same domains into two `config ipset` sections — `dnsmasq` only runs the first matching `nftset=` line. Keep both `ru_dns_ips4` and `ru_dns_ips6` (names ending in `4`/`6` so `S19dnsmasq` infers family even before `S19firewall` starts) in one `config ipset 'ru_dns'` section without `option family`. Also keep `dhcp.@dnsmasq[0].extraconftext` (`server=/.../127.0.0.1#5354` -> `dnsmasq-v4only` `--filter-AAAA`) in sync with `dhcp.ru_dns.domain` so direct-WAN domains never return unreachable `AAAA` records to clients without Happy Eyeballs.
- **Steam & CDN bypasses on `broom`:** never bypass broad UI/shared CDNs (`*.steamstatic.com`, `akamaihd.net`, `store.steampowered.com`, `steamcommunity.com`) — keep Store/Community/UI on VPN. Pure SteamPipe depot downloads (`steamcontent.com`) have no IP overlap with Store/UI and bypass cleanly to direct IPv4 via `ru_dns` + `dnsmasq-v4only`. For Steam P2P/SDR games (e.g., Enshrouded), use narrow IP + UDP port rules (`@valve_sdr_ips`).
- **OpenWrt `fw4` `nat` syntax:** `dest_ip` in `config nat` does not accept a list (`PARSE_LIST`); define one `nat` section per destination IP.
- **Aeza PMTU & AWG 3.1 constraints:** Aeza underlay PMTU is `1452B` — keep `awg0` MTU `1300` and `awg1` MTU `1280`. With `HeaderProtectionKey` + `RandomTrailers`, keep `s1=s2=s3=s4` and `h1..h4 = "1".."4"`.
- **Non-blocking Telegram bot:** dispatch `/wol`, `/check`, `/switch`, and dashboard callbacks in background daemon threads so long waits never block `getUpdates`.
- **Secrets hygiene:** never write plaintext secrets, keys, tokens, or subscription URLs into Git, Nix expressions, or store outputs; edit `secrets/*.sops.yaml` only via SOPS.
