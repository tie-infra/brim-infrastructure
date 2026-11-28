#!/bin/sh
set -eu

URL_V4="https://www.ipdeny.com/ipblocks/data/aggregated/ru-aggregated.zone"
URL_V6="https://www.ipdeny.com/ipv6/ipaddresses/aggregated/ru-aggregated.zone"
DEST_V4="/etc/vpn-pbr/ru_ips.nft"
DEST_V6="/etc/vpn-pbr/ru_ips6.nft"

TMP_ZONE="/tmp/ru-aggregated.zone.tmp"
TMP_ELEMS="/tmp/ru_ips.nft.tmp"
TMP_RELOAD="/tmp/ru_ips_reload.nft.tmp"

trap 'rm -f "$TMP_ZONE" "$TMP_ELEMS" "$TMP_RELOAD"' EXIT

mkdir -p /etc/vpn-pbr

update_family() {
	url="$1"
	dest="$2"
	set_name="$3"
	pattern="$4"
	min_count="$5"
	label="$6"

	curl -fsSL --max-time 30 "$url" -o "$TMP_ZONE"

	count=$(grep -Ec "$pattern" "$TMP_ZONE" || true)
	if [ "${count:-0}" -lt "$min_count" ]; then
		logger -t vpn-pbr "Refusing to update $set_name: only ${count:-0} valid $label CIDRs fetched"
		exit 1
	fi

	{
		printf 'elements = {\n'
		grep -E "$pattern" "$TMP_ZONE" | sed 's/^/  /; s/$/,/'
		printf '}\n'
	} > "$TMP_ELEMS"

	if nft list set inet vpn_pbr "$set_name" >/dev/null 2>&1; then
		{
			printf 'flush set inet vpn_pbr %s\n' "$set_name"
			printf 'add element inet vpn_pbr %s {\n' "$set_name"
			grep -E "$pattern" "$TMP_ZONE" | sed 's/^/  /; s/$/,/'
			printf '}\n'
		} > "$TMP_RELOAD"
		nft -c -f "$TMP_RELOAD"
		nft -f "$TMP_RELOAD"
	fi

	if [ ! -f "$dest" ] || ! cmp -s "$TMP_ELEMS" "$dest"; then
		cp "$TMP_ELEMS" "$dest"
		logger -t vpn-pbr "Updated $dest with $count Russian $label CIDRs"
	fi

	echo "Loaded $count Russian $label CIDRs"
}

update_family "$URL_V4" "$DEST_V4" "ru_ips" '^[0-9]+\.[0-9]+\.[0-9]+\.[0-9]+/[0-9]+$' 4000 "IPv4"
update_family "$URL_V6" "$DEST_V6" "ru_ips6" '^[0-9a-fA-F:]+/[0-9]+$' 1000 "IPv6"
