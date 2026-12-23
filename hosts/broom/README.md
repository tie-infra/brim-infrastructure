# `broom` (OpenWrt 25.12.6, SNR-CPE-AX2)

Declarative OpenWrt configuration for the home router `broom` (`broom.brim.su`, LAN `192.168.1.1/24`, WAN Lovit IPv4).

## What is managed

- **Files (`hosts/broom/files/`):**
  - `/etc/vpn-pbr/update-ru-ips.sh` — fetches aggregated RU IPv4 CIDRs from IPdeny, validates minimum entry counts, and atomically reloads `inet vpn_pbr ru_ips`.
  - `/usr/share/nftables.d/ruleset-post/90-vpn-pbr.nft` — kernel-space IPv4 split routing (`table inet vpn_pbr`):
    - marks new inbound WAN connections with `ct mark |= 0x2` so return traffic for all 4 WAN→LAN port forwards (`7290`, `47989`, `47984`, `42022`) and reverse-proxied ports always leaves via WAN;
    - keeps local subnets, DNS (`53`/`853`), VPS/DNS bypass IPs, `@ru_ips`, `@ru_dns_ips4`, Valve SDR/STUN UDP (`@valve_sdr_ips` on `3478` and `27015-27200`, avoiding `awg0` 1300B MTU drops and RU ICE NAT mismatch for Steam P2P games like Enshrouded while keeping Steam Store/Community TCP on VPN), and Unreal Engine / EOS P2P UDP (`sport { 7777, 7778 }` and `dport { 3478, 7777, 7778 }`) on WAN;
    - forces `@vpn_dns_ips4` (shared foreign frontends such as Google/Antigravity/YouTube) to mark `0x1` **before** `@ru_dns_ips4` so `.ru` domains hosted on Google Frontend/Firebase cannot poison Google routing;
    - marks remaining foreign LAN IPv4 traffic with `0x1` for policy table `100` (`awg0`).
  - `/etc/crontabs/root` — daily `04:15` refresh of `/etc/vpn-pbr/ru_ips.nft`.
  - `/etc/apk/repositories.d/customfeeds.list` — signed `2Grey/awg-openwrt` feed for AmneziaWG 3.1.
  - `/etc/hotplug.d/iface/90-wol-arp` — installs a permanent L2 broadcast neighbor (`192.168.1.254` → `ff:ff:ff:ff:ff:ff`) on `br-lan` so Wake-on-LAN UDP/9 magic packets forwarded from `bram` (`10.66.0.1`) reach powered-off PCs.
- **UCI (`hosts/broom/config.json`):**
  - `system`: hostname `broom`, UTC timezone, NTP, WAN LED.
  - `network`: IPv4-only `lan` (no LAN IPv6/NAT66), `wan` (Quad9 DNS10, `peerdns=0`), `wan6` disabled, passive `awg0` (AWG 3.1 on `41763/udp`, `10.66.0.2/30`, MTU `1300`), `awg0_bram` peer, IPv4 table `100` default route + source/mark rules.
  - `dhcp`: `dnsmasq-full` (`filter_aaaa=0`, `noresolv=1`), IPv4-only DHCP on `lan` (`dhcpv6=disabled`, `ra=disabled`, `ndp=disabled`), static DHCP leases (including `BrimPC-2` `.175` and `WAIFU` `.125`), `ipset 'ru_dns'` populating `inet vpn_pbr ru_dns_ips4` (Russian TLDs, domestic CDNs, RU-geo-restricted Kodik player domains `kodikplayer.com`, `kodikplay.com`, `kod-api.com`, Pixiv Tokyo media CDN `pximg.net`, Hugging Face model download CDNs `cdn.hf.co`/`xethub.hf.co`/`cdn-lfs*.hf.co`, and SteamPipe game depot downloads `steamcontent.com`; `solodcdn.com`, RKN-blocked `kodikres.com`/`kodik-api.com`/`pixiv.net`, `huggingface.co` web/API, and Steam Store/Community/UI domains remain on `awg0`), and priority `ipset 'vpn_dns'` populating `inet vpn_pbr vpn_dns_ips4` (Google/Antigravity/YouTube domains, evaluated before `@ru_dns_ips4`).
  - `firewall`: `vpn` zone (`awg0`, `masq=1`, `masq6=0`, `mtu_fix=1`), `lan -> vpn` forwarding, `Allow-AWG-Bram` (`41763/udp` restricted to `bram` IPs), `Allow-AWG-Ping` (`10.66.0.1`), narrow `bram` → `lan` Wake-on-LAN (`UDP/9` to `192.168.1.254`) and ICMP status-ping + MASQUERADE rules for `BrimPC-2` and `WAIFU`, and the 4 WAN→LAN port forwards (`PubgWebRadar`, `Moonlight`, `MoonlightHTTPS`, `DMA`).
  - `https-dns-proxy`: Quad9 DNS10 DoH (`https://dns10.quad9.net/dns-query`, `force_dns=1`).
- **Secrets (`secrets/broom.sops.yaml`):**
  - Encrypted with `admin_tie` and `admin_brim` only (`amneziawg.bram.{private-key,header-protection-key,preshared-key}`). Never stored in plaintext in Git or printed in diffs.
- **Unmanaged on purpose:** `wireless` (Wi-Fi SSID/WPA), `dropbear` SSH keys, `br-lan` bridge ports, and hardware MAC/DUID values remain untouched.

## Usage

```sh
# Read-only drift summary (secrets are compared by SHA-256 hash on broom)
task diff:broom

# Strict read-only check (exits non-zero on drift or missing packages)
task check:broom

# Apply changes with backup, fw4 check, and 60-second automatic rollback
task deploy:broom
```

Outside `nix develop` (for example on Windows), run the script directly with Python 3:

```sh
python packages/broom-deploy/broom_deploy.py diff --config hosts/broom/config.json
python packages/broom-deploy/broom_deploy.py deploy --config hosts/broom/config.json
```

### Safety & rollback

`broom-deploy deploy` snapshots `/etc/config` and all managed files to `/tmp/broom-rollback.tar.gz`, runs `fw4 check` before restarting any service (rolling back immediately if validation fails), arms a 60-second automatic rollback watchdog on `broom`, reloads only changed services without tearing down `br-lan`, verifies health over a **fresh** SSH connection (`fw4 check`, `vpn_pbr` table, `awg0`, `dnsmasq`, `https-dns-proxy`), and only then disarms the watchdog.
