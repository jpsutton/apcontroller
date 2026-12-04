# shellcheck shell=sh disable=SC2034  # sourced; its variables are used by the build scripts
# Controller firmware image definition. Sourced by imagebuilder-build.sh (in
# the Dockerfile's firmware stage) and by build.sh; the CI workflow reads
# OPENWRT_RELEASE/OPENWRT_TARGET from here for the Dockerfile build args.

# OpenWrt release and ImageBuilder target (dash-separated, as in the
# openwrt/imagebuilder:<target>-<release> Docker tag).
OPENWRT_RELEASE=25.12.4
OPENWRT_TARGET=ramips-mt7621

# ImageBuilder profiles (boards) to build for this target.
PROFILES="tplink_eap613-v1"

# Keep only what a controller-managed AP needs. On top of the ImageBuilder
# defaults that stay (kernel, base-files, procd, netifd, uci, fstools, mtd for
# sysupgrade, dropbear for the controller's SSH, logd for the log script,
# urngd/urandom-seed for WPA key entropy, LED and reset-button drivers,
# procd-ujail which sandboxes hostapd, and the radio firmware):
#   hostapd-mbedtls  full hostapd (802.11v/WNM for steering); an AP needs no
#                    wpa_supplicant, so not wpad-*
#   usteer           band/client steering daemon
#   iw               station dump used by the status agent
#   apctl-dhcpsnoop  our DHCP snooping daemon (firmware/packages/), which
#                    gives the agent client IP addresses and host names
# Removed: router services (dnsmasq, odhcpd, odhcp6c, firewall4/nftables,
# PPPoE), the package manager and its HTTPS stack (images are replaced whole
# by sysupgrade), and the unused EIP-93 crypto offload driver. No LuCI.
PACKAGES="hostapd-mbedtls usteer iw apctl-dhcpsnoop \
	tc kmod-sched-core kmod-sched-flower kmod-ifb kmod-sched-act-police \
	-wpad-basic-mbedtls \
	-dnsmasq -odhcpd-ipv6only -odhcp6c \
	-firewall4 -nftables -kmod-nft-offload \
	-ppp -ppp-mod-pppoe \
	-apk-mbedtls -ca-bundle -libustream-mbedtls -uclient-fetch \
	-kmod-crypto-hw-eip93"
