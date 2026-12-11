# AP Controller

A controller for OpenWrt access points: a FastAPI service and a React web UI, packaged as a normal Linux app or an OCI container. It manages APs over SSH: it polls their status and clients, deploys Wi‑Fi and VLAN configuration to groups of APs, and can flash them with a stripped-down OpenWrt image built for the job.

## Credits

AP Controller began as a standalone port of **[apcontroller](https://github.com/obsy/apcontroller)** by **Cezary Jackiewicz** (`cezary@eko.one.pl`), an OpenWrt/LuCI application for monitoring access points and deploying Wi‑Fi configuration without installing extra packages on them.

It has since grown well beyond a port: its own web UI and API, band steering, client names and addresses from DHCP snooping, a single-process status collector, VLAN provisioning with automatic rollback, and its own AP firmware image. Its foundations still come from Cezary's project, and we are grateful for them:

- the model of managing APs over plain SSH, and of grouping APs and Wi‑Fi definitions for deploys;
- the on-AP scripts `apcontroller-agent-setconfig` (extended here) and the default device scripts;
- `apcontroller-agent`, still used for APs that cannot run the new collector;
- the UCI configuration schema this app can import.

If you want a controller that runs **on** OpenWrt itself, use Cezary’s original packages (`apcontroller` and `luci-app-apcontroller`) from [obsy/apcontroller](https://github.com/obsy/apcontroller).

AP Controller is released under the same **GNU GPLv3** license as the original.

## Features

- REST API under `/api/v1/*` (OpenAPI: [openapi.json](openapi.json), live `/docs` when the server runs).
- JSON config file (no UCI on the controller): hosts, Wi‑Fi definitions, AP groups, global interval/path/columns, additional shell script text.
- Scheduled polling over SSH with a single-process status collector; see [Status collection](#status-collection).
- Deploy to groups (same JSON + `apcontroller-agent-setconfig` flow as `apcontroller-sendconfig`).
- Config diff: an AP's running Wi‑Fi/network config next to what a group would deploy, side by side.
- Per-device ping, activity log, and script execution.
- Optional per-SSID band steering (usteer + 802.11k/v); see [Band steering](#band-steering).
- Radio management: country, channel width and power for every AP, automatic
  channel planning so that APs which hear each other use different channels,
  optional transmit power control, 802.11k neighbour reports and optional
  802.11r fast roaming; see [Radio management](#radio-management).
- Time for the APs from the controller (an NTP relay by default), so APs need no internet route; see [Time (NTP)](#time-ntp).
- Client IP addresses and host names from DHCP snooping on the APs, and the
  vendor from each client's MAC address; see [Client names and addresses](#client-names-and-addresses).
- Stripped-down OpenWrt image for managed APs, built in CI, with sysupgrade from the UI. **Built for the author's particular AP hardware only**; see [Controller firmware image](#controller-firmware-image).

## Quick start (development)

1. **Backend** (from `backend/`):

   ```bash
   pipenv install --dev
   mkdir -p ../data
   APCTRL_CONFIG_PATH=../data/config.json pipenv run uvicorn apctl.main:app --reload --port 8080
   ```

2. **Frontend** (from `frontend/`):

   ```bash
   npm install
   npm run dev
   ```

   Vite proxies `/api` and `/health` to `http://127.0.0.1:8080`.

3. **API key / exposure.** By default the server binds `127.0.0.1` and needs no
   key for local use. Binding a non-loopback interface **requires** an API key
   (see [Security](#security)):

   ```bash
   export APCTRL_API_KEY=$(openssl rand -hex 32)
   export APCTRL_HOST=0.0.0.0   # only behind a TLS reverse proxy
   ```

   When a key is set, send header `X-API-Key: <key>` on every `/api/v1/*`
   request. The SPA itself sends no key: serve it same-origin on loopback, or
   put a reverse proxy in front that supplies auth (and injects `X-API-Key`).
   There is no `VITE_API_KEY` — a key must never be baked into the browser bundle.

## Single-process demo (API + built UI)

```bash
cd frontend && npm install && npm run build && cd ..
cd backend && pipenv install
APCTRL_STATIC_DIR=../frontend/dist APCTRL_CONFIG_PATH=../data/config.json pipenv run uvicorn apctl.main:app --port 8080
```

Open `http://127.0.0.1:8080/`.

## Container

From the repository root:

```bash
docker compose build
docker compose up
```

Mount a volume on `/data` for persistent `config.json`. Mount host SSH keys if you use key-based login and set each device’s **Key file** path to the in-container mount (for example `/ssh/id_ed25519`).

## Deploy from the published image (GHCR)

CI builds a multi-arch image (`linux/amd64`, `linux/arm64`) and publishes it to the
GitHub Container Registry with each release (see [Branches, CI and
releases](#branches-ci-and-releases)). You don't need to build locally — just
pull and run.

**Image:** `ghcr.io/jpsutton/apcontroller`

| Tag | Points at |
|-----|-----------|
| `latest` | the newest release |
| `X.Y.Z`, `X.Y`, `X` | a release (`1.2.3`, from git tag `v1.2.3`) |

For production, pin to a version tag or a digest (`ghcr.io/jpsutton/apcontroller@sha256:…`)
rather than `latest`.

### Pull

The package is **private by default**. Either make it public (GitHub → repo →
*Packages* → the package → *Package settings* → *Change visibility*), after which
no auth is needed to pull:

```bash
docker pull ghcr.io/jpsutton/apcontroller:latest
```

…or, to keep it private, log in first with a token that has the `read:packages`
scope:

```bash
echo "$GHCR_TOKEN" | docker login ghcr.io -u <your-github-username> --password-stdin
docker pull ghcr.io/jpsutton/apcontroller:latest
```

### Run

The image **fails closed**: it refuses to start on a non-loopback bind unless
`APCTRL_API_KEY` is set (see [Security](#security)). Set a key for any exposed
deployment:

```bash
docker run -d --name apcontroller \
  -p 8080:8080 \
  -p 123:123/udp \
  -v apctrl-data:/data \
  -e APCTRL_API_KEY="$(openssl rand -hex 32)" \
  ghcr.io/jpsutton/apcontroller:latest
```

- `/data` holds the persistent `config.json` — keep it on a named volume or bind mount.
- Send `X-API-Key` on every `/api/v1/*` request (see
  [Environment variables](#environment-variables)); put the app behind a TLS
  reverse proxy for anything beyond localhost.
- To use SSH key-based device login, mount your key read-only and set each
  device's **Key file** path accordingly:
  `-v $HOME/.ssh:/ssh:ro` then use `/ssh/id_ed25519` in the UI.

Or with Compose, swap `build: .` for the published image:

```yaml
services:
  apcontroller:
    image: ghcr.io/jpsutton/apcontroller:latest   # or :vX.Y.Z
    # Published on host loopback only. To expose on the LAN, set APCTRL_API_KEY
    # and map "0.0.0.0:8084:8080" (then drop APCTRL_ALLOW_INSECURE_BIND).
    ports:
      - "127.0.0.1:8084:8080"
    volumes:
      - apctrl-data:/data
    environment:
      APCTRL_API_KEY: ${APCTRL_API_KEY:-}
      APCTRL_ALLOW_INSECURE_BIND: ${APCTRL_ALLOW_INSECURE_BIND:-1}
volumes:
  apctrl-data:
```

### Branches, CI and releases

`staging` is the default branch. It collects feature and fix branches through
pull requests; `main` only takes pull requests from `staging`, and every merge
into `main` is a release.

| Workflow | Runs on | Does |
|----------|---------|------|
| `checks.yml` | every pull request (into `staging` or `main`) | shellcheck, a Python syntax check and actionlint, in seconds. No installs, no builds. For pull requests into `main`, also checks that the head is `staging` and that its version isn't released yet. |
| `build.yml` | pull requests into `main` | backend tests, frontend typecheck and build, the firmware and the multi-arch image. Nothing is pushed: the image (an OCI archive) and the firmware files are uploaded as artifacts. |
| `release.yml` | merges into `main` | publishes that pull request's build without rebuilding: pushes the image as `X.Y.Z`, `X.Y`, `X` and `latest`, tags `vX.Y.Z` and creates the GitHub Release with the firmware files. |

`scripts/ci/check.sh` runs the same fast checks locally (needs `shellcheck`).

To cut a release:

1. On a branch into `staging`, bump the version in both
   `backend/apctl/__init__.py` (`__version__`) and `frontend/package.json`
   (`npm version X.Y.Z --no-git-tag-version`), and regenerate `openapi.json`.
2. Open a pull request from `staging` into `main` and wait for `build.yml`.
3. Merge it with **Create a merge commit**. `release.yml` finds the build by
   the merge commit's second parent, so squash or rebase merges won't release.

Build artifacts are kept for 14 days, so merge within that window or re-run
the build. To check a build without publishing, run `release.yml` by hand
(workflow_dispatch): it fetches and verifies the artifacts only.

## Security

This controller holds AP SSH credentials and Wi-Fi PSKs and can run scripts as
root on every managed AP, so treat it as sensitive infrastructure.

- **Fail-closed bind.** Default bind is `127.0.0.1`. Binding a non-loopback
  interface (e.g. `APCTRL_HOST=0.0.0.0`) with **no** `APCTRL_API_KEY` set is
  refused at startup. Set a strong key, or set `APCTRL_ALLOW_INSECURE_BIND=1`
  only when exposure is controlled externally (e.g. a host-loopback container
  port map).
- **Transport.** The app speaks plain HTTP. For any non-loopback access put it
  behind a TLS-terminating reverse proxy — otherwise the API key and all
  secrets (`GET /api/v1/config`, `GET /api/v1/status?include_secrets=true`
  return plaintext passwords/PSKs) travel the network in the clear. Example
  **Caddy**:

  ```caddy
  apcontroller.example.com {
      reverse_proxy 127.0.0.1:8080
      # Optionally add auth here and inject the key upstream:
      # reverse_proxy 127.0.0.1:8080 { header_up X-API-Key {env.APCTRL_API_KEY} }
  }
  ```

- **CORS** is off by default (the SPA is served same-origin). Set
  `APCTRL_CORS_ORIGINS` to explicit origins only if you serve the UI
  cross-origin; a wildcard is never combined with credentials.
- **SSH host keys** are pinned on first contact (`accept-new` TOFU) in
  `<state_dir>/known_hosts`; a later key change is refused. Override with
  `APCTRL_SSH_STRICT` (`yes` = strict, `no` = disabled, lab only). If an AP is
  reflashed, remove its line from `known_hosts`.
- **Input validation.** Host/Wi-Fi/VLAN config fields are validated (IP/hostname,
  identifier, and length/charset rules) so a config value cannot be turned into
  an SSH/ping argument or path-traversal payload.
- Config and on-disk artifacts are written `0600`; run the service as an
  unprivileged user (the container and systemd unit already do).

## Band steering

Tick **Band steering** on a Wi‑Fi definition to steer its clients between
bands (and between APs) with OpenWrt's `usteer` daemon. Put the SSID on both
`2g` and `5g`. Steering needs `usteer` and a full hostapd build with 802.11v
(`hostapd-*` or `wpad-*`, not the stock `wpad-basic-*`). The
[controller firmware image](#controller-firmware-image) ships both, which is
the intended setup for APs without internet access.

On deploy, the agent does the following on each AP:

1. If any SSID in the group has steering on and `usteer` or 802.11v support
   is missing, it tries to install them. This only happens when the AP has a
   package manager and a default route. It swaps `wpad-basic-*` for the full
   variant, downloading every package first, so an unreachable feed leaves the
   basic `wpad` in place. The swap restarts Wi‑Fi on that AP. Otherwise it
   reports what is missing and suggests flashing the controller image.
2. It sets `ieee80211k '1'` on the SSID, and `bss_transition '1'` only when the
   running hostapd supports 802.11v (stock `wpad-basic` refuses the option and
   leaves the radio down). It clears both options when steering is off.
3. It adds the SSID to `ssid_list` in `/etc/config/usteer`, marks that config
   `apctl_managed`, and enables and restarts `usteer`. When the last managed
   SSID is removed, it stops and disables `usteer`. A `usteer` config that
   the controller did not create is only ever extended, never emptied.

Caveats:

- A sysupgrade to a stock OpenWrt image puts `wpad-basic` back. Redeploy the
  group afterwards so the agent drops `bss_transition`. Upgrading with the
  controller image keeps steering working.
- Clients make the final roaming decision. Steering only nudges them.
- Agent messages (package installs, missing packages) appear under each host
  in the deploy output.

## Radio management

APs that broadcast the same SSIDs should not share a channel when they can
hear each other: on a common channel they take turns, as if they were one AP.
Clients roam between channels without trouble. The **Radio & channels** page
and `/api/v1/rf` manage this.

**Settings deployed with each group** (**Radio & channels → Per band**, and the
per-AP pins in the radio table). Each value is only written when it differs, so
an unchanged radio is not restarted:

- **Country** (default `US`). It sets the legal channels and power. An AP
  without one runs in the world domain, where 5 GHz channels 149–165 cannot
  be used at all.
- **Width** per band. *Keep AP's* leaves each AP's own. The htmode family
  (HT/VHT/HE/EHT) is kept, so an AP is never asked for a mode it lacks.
  Narrower channels leave more of them to separate APs: two 80 MHz APs fit
  into the two non-DFS 80 MHz blocks of the US plan, while 40 MHz gives
  four.
- **Fixed channel** and **fixed power** per band, or per AP. The planner
  leaves a fixed (pinned) radio alone.
- **Radio on/off** per band, or per AP (for example, to turn off a 2.4 GHz
  radio that only adds interference).

**Channel planning.** Modes: `auto` (default), `recommend` and `off`.

1. **Scan.** Each AP runs `share/apcontroller/apctl-rfscan.uc` over SSH, one
   AP at a time. It reports the channels the radio may use (with their DFS
   flags), the networks it heard and how busy each channel is. A real scan
   takes each radio off its channel for a few tens of milliseconds per channel
   scanned. Clients stay connected, so scans only run in the maintenance window
   (default 03:00–05:00, controller local time; set `TZ` in a container) or
   with **Scan now**. **Refresh** reads the same data without scanning.
   A radio on a DFS channel cannot scan: outside ETSI countries Linux does
   not let it leave the channel it must watch for radar. Its last scan from
   another channel is kept (for up to 14 days) and shown with its age, and
   "Who hears whom" marks pairs nobody could measure. The planner treats an
   unmeasured pair as if the two APs hear each other.
2. **Plan** (`backend/apctl/channel_plan.py`). The controller recognises its
   own APs in the other APs' scans by their BSSIDs. Two radios on overlapping
   channels cost more the louder they hear each other (relative to the
   −82 dBm clear-channel threshold). Foreign networks and busy channels add
   to a channel's cost. A foreign access point that broadcasts several SSIDs
   counts once: BSSIDs on the same channel, at the same level and with
   related MAC addresses are merged into one radio. Moving a radio also costs a little, more with clients
   on it. Starting from the current channels and from several greedy orders,
   the planner improves the assignment one radio at a time and keeps the
   cheapest. Each band is planned and judged on its own: a band's moves are
   applied only when they lower that band's cost by at least the threshold
   (default 20%), or when a radio sits on a channel it may not use.
   2.4 GHz uses only 1, 6 and 11 by default. DFS channels are off by default.
3. **Apply** (`share/apcontroller/apctl-radio`). Each radio moves in turn. The
   new channel is written to `/etc/config/wireless` and then switched live
   with hostapd's `switch_chan` (a channel switch announcement), so most
   clients follow without reconnecting. If that fails, or the target is a DFS
   channel, the radio restarts (`wifi reload`). Each move is logged as a
   `channel_changed` event; a failed one as `channel_change_failed`, which
   alerts by default. A deploy never undoes a planned channel, because the
   planner's choices are not part of the group's configuration.

In mode `auto` the window runs scan, plan and apply once a day. In
`recommend` it scans and plans, and **Apply plan** moves the radios.

**Radar.** When a radio on a DFS channel detects radar, hostapd on the AP must
leave within seconds, before the controller can act, so the controller decides
in advance where it goes:

- **Fallback channels.** For every radio on a DFS channel the plan picks a
  channel that needs no radar check (so the move causes no outage), keeping
  APs that the same radar may hit apart. It is saved as the radio's
  `channels` list in `/etc/config/wireless` (hostapd `chanlist`), the only
  channels hostapd falls back to. Without it hostapd picks one at random.
  A move onto a DFS channel saves the list with the move. Otherwise applying
  the plan saves it without a restart, and it takes effect the next time the
  radio restarts (a deploy that changes the radio, a reboot, a move that
  needs a restart). The Radio page shows each radio's fallback and whether it
  is saved and active.
- **Reaction.** About a minute after a radio leaves its DFS channel the
  controller logs `radar_fallback` (an alert rule, on by default), avoids that
  channel on that AP for 24 hours and plans the band again with DFS channels
  left out. Mode `auto` applies that plan (live channel switches only); mode
  `recommend` keeps it for **Apply plan**. A radio the plan does not move has
  its current channel saved on the AP, so a later restart does not take it
  back to the channel radar was found on.

**Transmit power control** (off by default). It lowers a radio's power until
its third-loudest managed neighbour hears it at the target level (default
−70 dBm). A radio with fewer than three neighbours goes back to full power.
Changes smaller than 3 dB are skipped. The power changes live (`iw ... set
txpower`) and is saved in UCI.

**802.11k neighbour reports** (on by default). Clients that support 802.11k
ask the AP which other APs carry the SSID. usteer keeps those lists for
steered SSIDs. For every other SSID, the controller enables 802.11k on deploy
and keeps the lists in step itself (`rrm_nr_set` over the status SSH
connection). Each BSS lists all other BSSes of the SSID: the other APs, and
this AP's other bands.

**802.11r fast roaming** (per SSID, off by default). Clients move between APs
without a full WPA handshake. Every AP gets the same mobility domain, derived
from the SSID; OpenWrt derives the key holders. Some older clients cannot
join an SSID that offers 802.11r, so test before you turn it on for every
SSID.

## Controller firmware image

> [!WARNING]
> **The published firmware is built for the author's particular hardware
> only:** a TP-Link EAP610(US) Ver:3.6, which OpenWrt supports as
> `tplink_eap613-v1` (`ramips/mt7621`). It has been tested on nothing else.
> Do not flash it on any other model or hardware revision. A wrong image can
> brick an access point. The controller refuses to flash an image whose
> supported board names do not include the AP's board name, but that check is
> not a substitute for knowing your hardware.
>
> Images for other boards can be added on request (open an issue). Anyone who
> asks for one accepts the risk of running an image the author cannot test.

The image is a stripped-down OpenWrt build with only what a managed AP needs:
no LuCI, no router services (DHCP/DNS server, firewall, PPPoE) and no package
manager. It adds `hostapd-mbedtls`, `usteer`, `iw` and our own
`apctl-dhcpsnoop` (see [Client names and addresses](#client-names-and-addresses)).
`firmware/config.sh` defines the OpenWrt release, target, board profiles and
package list, with a reason for every package choice. Our own packages live in
`firmware/packages/` and are compiled with the matching OpenWrt SDK in the
`firmware-packages` stage of the `Dockerfile`.

**Releases.** The GitHub workflow builds the firmware with the OpenWrt
ImageBuilder in the `firmware` stage of the `Dockerfile` (`build.yml`). Every controller
image on GHCR ships the sysupgrade images and their `manifest.json` in
`/app/firmware` (`APCTRL_FIRMWARE_DIR` points there). Each release also
attaches every build output to the GitHub Release, including the
`-factory.bin` for a first install over vendor firmware. Nothing built outside
the workflow is published. Each image's version is
`<openwrt-release>-apctl.<git-sha>`.

**Local builds** (testing only; needs Docker with buildx) use the same
Dockerfile stage:

```bash
firmware/build.sh            # output: firmware/out/<version>/, firmware/out/latest
```

Then set `APCTRL_FIRMWARE_DIR=firmware/out/latest` for a non-Docker run.

**Flashing.** Each image carries `/etc/apctl-image` with its version. When
`APCTRL_FIRMWARE_DIR` is set, each device gets a **Firmware** button. It shows
the board and whether the AP runs stock OpenWrt or a controller image, and can
flash the controller image. Flashing:

1. checks the image against `manifest.json` (sha256) and the AP's board name;
2. uploads it to `/tmp` on the AP and checks the sha256 there;
3. runs `sysupgrade -T`, then a detached `sysupgrade` that keeps settings.

Any failed check leaves the AP untouched. Flashing needs an AP already running
OpenWrt. For a unit on TP-Link stock firmware, install the release's
`-factory.bin` through the vendor web UI first (enable SSH, run
`cliclientd stopcs`, and shorten the file name to under 63 characters).

Because the image has no `dnsmasq`, `odhcpd` or `firewall4`, the per-host
**dumb AP** setting has no effect on it: the AP is always a pure bridge.

## Status collection

The controller keeps **one SSH session open per AP**. It uploads the
collector (and the NTP setup script) to `/tmp` on the AP, then runs
`ucode /tmp/apctl-collect.uc stream N`, which sends a snapshot every N seconds
(**Settings → Status updates**, default 30) as one JSON document per line:

- **Liveness:** an AP counts as unreachable as soon as its session breaks, or
  when no snapshot arrives for 3 × N + 30 seconds. `ServerAliveInterval`
  notices a vanished AP (power cut, cable) within about 45 seconds even
  between snapshots.
- **Reconnects:** 2 seconds after a clean end (the collector restarts itself
  daily to pick up a new version), otherwise with backoff from 5 seconds to 5
  minutes.
- **Shared connection:** the session is an OpenSSH shared connection
  (`ControlMaster`, socket in `<state dir>/ssh/`). Deploys, firmware flashes,
  scripts and NTP changes run over it in milliseconds instead of logging in
  again (about 0.3 s per login on an EAP613). Only the stream may open a shared
  connection; other commands connect on their own when there is none. Unix
  socket paths are short, so sharing is off when the state directory path is
  longer than 48 characters (it is `/data` in the container).
- **On the AP:** the collector ends at once when the session closes (its next
  write fails), and on `SIGHUP` or `SIGTERM`.
- **Poll now** (`POST /api/v1/poll`) still runs an immediate one-off
  collection on every AP.

APs that cannot stream are polled instead, every **Poll interval** minutes for
the legacy agent. Each poll runs the first of these that works:

1. `share/apcontroller/apctl-collect.uc`, a `ucode` script (OpenWrt's own
   scripting language, already on every current image for its Wi-Fi scripts).
   In one process it dumps the raw `nl80211` interface, station and channel
   survey data, the `ubus` replies of `system`, `network.wireless`,
   `hostapd.*` (client capabilities) and `usteer`, and a few files (ARP
   table, DHCP snooping table, leases, interface counters) as one JSON
   document. It does no per-client work on the AP and strips credentials (SSID
   keys) before output. On the author's EAP613s it takes about 160 ms with 18
   clients, against about 2 s for the shell agent.
2. `apcontroller-agent`, the original shell agent, for APs without `ucode` or
   its `nl80211`/`ubus`/`fs` modules.

The controller parses the raw document (`backend/apctl/collect.py`). Every
section carries the AP's monotonic time and the document pairs it with the AP's
wall clock, so all AP times are converted with that AP's own clock and the
moment the output arrived: APs without NTP can be hours apart. For each client
this gives `inactive` (ms since the AP last heard it) and `last_seen`
(controller time).

After a client roams or is steered, the AP or band it left keeps listing it
until its inactivity timer runs out (5 minutes by default). The status page
therefore shows each client MAC once, from the AP and band with the most recent
`last_seen`.

The last raw document per AP is kept next to the status cache
(`<ip>-<id>.raw.json`, mode 0600) for diagnostics.
`backend/tests/fixtures/anonymize.py` turns such documents into test fixtures
(consistent fake MACs, addresses, SSIDs and host names, no credentials).

## Client names and addresses

The Clients page shows each wireless client's IP address, host name and vendor.

**DHCP snooping (controller firmware).** In a dumb-AP setup the APs serve no
DHCP, so they cannot know their clients' addresses or names. On the controller
image, `apctl-dhcpsnoop` watches the DHCP traffic the AP bridges between its
wireless clients and the network's DHCP server:

- It taps each wireless interface itself (an `ETH_P_ALL` packet socket per
  interface). That covers every SSID and VLAN without an IP address on any of
  them, and sees both the client's requests and the server's unicast replies,
  which the AP's bridge forwards without passing up the stack. Interfaces are
  rescanned every 5 seconds, since `wifi reload` recreates them.
- An in-kernel BPF filter passes only IPv4 UDP ports 67/68 to it, so the
  daemon wakes for a few packets per client per lease renewal. The kernel
  runs that short filter for every frame on the wireless interfaces and
  clones each transmitted frame once to do so, as it does for `tcpdump`.
- It runs as `nobody`, keeping only `CAP_NET_RAW` to open taps for new
  interfaces.
- It records each client's address and lease from the server's ACK, and the
  host name the client sends (DHCP option 12, or 81). Names are reduced to
  letters, digits, `.`, `_` and `-`.

Every poll reports the table, and the controller merges the tables of all APs
(newest observation wins, per field). A client that roams to
another AP without a new DHCP exchange keeps its name and address.

A client that was already connected when the daemon started appears at its
next DHCP exchange: a reconnect, or a lease renewal at half the lease time.
Clients with static addresses never use DHCP and are not found this way; the
AP's ARP table fills in those that talk to the AP itself.

The daemon's source and tests are in `firmware/packages/apctl-dhcpsnoop/`:
`make -C firmware/packages/apctl-dhcpsnoop/test check` runs the parser unit
tests, and `unshare -rn sh firmware/packages/apctl-dhcpsnoop/test/bridge-test.sh`
runs it end to end on a bridge, with the client and DHCP server in their own
network namespaces. CI runs both.

**Vendor.** The controller looks up each MAC address in the IEEE OUI registry
(MA-L, MA-M and MA-S blocks). Addresses with the locally administered bit set
that are not registered show as **Randomized MAC**: phones and laptops use
these per network for privacy. The table ships in
`backend/apctl/resources/oui.tsv.gz`; `scripts/update-oui.sh` regenerates it
from Wireshark's weekly export of the registry. Builds never download it.

The Vendor column is on by default. Configs saved before it existed show it
once; hide it under **Settings**.

## Time (NTP)

APs often have no route to the internet, so they cannot reach public time
servers, and their clocks drift (the author's two APs were 8 hours apart).
The controller fixes that without assuming anything about its host: **Settings
→ Time** offers four modes.

- **Relay** (default): the controller runs `chronyd` (included in the
  container image), which syncs to the upstream servers (`pool.ntp.org` by
  default) and serves that time to the APs. It runs with `-x`, so it never
  touches the host's clock and needs no privileges; it does not matter whether
  the host itself is synchronised. Until it has synchronised it answers as
  unsynchronised, and APs ignore it.
- **Controller clock**: serves the host's clock at stratum 10, with no
  upstream, for sites without internet whose host has its own time source.
- **External servers**: APs use servers you list (e.g. the LAN router); the
  controller serves nothing.
- **Off**: APs are left alone. An AP the controller configured before goes
  back to OpenWrt's default servers once.

`chronyd` answers only the configured APs (their IP addresses) plus any extra
networks you list, rate-limits clients, and has no network command port. NTP
replies are never larger than requests.

**Reaching it.** The container listens on UDP 123; `docker-compose.yml`
publishes `123:123/udp`, and the host firewall must let UDP 123 in from the APs.
If the host's port 123 is taken, publish another host port (for example
`1123:123/udp`) and set **Port the APs use** to it; the listen port inside the
container is configurable too. APs are told the controller address they see as
their SSH client, which with Docker's port publishing is the host's address;
set **Address the APs use** when that is wrong (e.g. behind NAT, where you may
also need to add the NAT network under **Also answer these networks**).

**On the APs.** After a successful poll, the controller runs
`share/apcontroller/apctl-ntp-setup` on the AP when the plan changed, after the
AP was unreachable, and hourly; after a failed attempt it retries every 10
minutes. The script:

1. queries the new server once without setting the clock, and changes nothing
   unless it answers with a synchronised time;
2. for port 123, sets `system.ntp.server` and restarts OpenWrt's `sysntpd`;
3. for any other port, disables `sysntpd` and runs busybox `ntpd` from its own
   service (`/etc/init.d/apctl-ntp`), because `sysntpd` rejects `host:port`
   entries and would then not start at all;
4. reports `changed`, `unchanged` or `unreachable`, which the device panel shows
   under **Time sync**, next to the AP's current **Clock** offset from the
   controller.

`GET /api/v1/ntp` returns the relay's state: whether it runs, synchronisation,
stratum, offset and sources, and the last lines of its log.

## Migrating from UCI (`uci export apcontroller`)

On the OpenWrt box that currently holds config:

```sh
uci export apcontroller
```

Pipe the output into the API:

```bash
curl -sS -X POST http://127.0.0.1:8080/api/v1/import/uci \
  -H 'Content-Type: application/json' \
  -H "X-API-Key: $APCTRL_API_KEY" \
  -d "{\"uci_text\": $(jq -Rs . < uci-export.txt)}"
```

Or convert offline:

```bash
cd backend && pipenv run python -m apctl.uci_import < uci-export.txt > ../data/config.json
```

(`uci_import` prints JSON to stdout.)

## systemd

See [deploy/apcontroller-standalone.service](deploy/apcontroller-standalone.service). For the NTP relay, install `chrony` (only `chronyd` and `chronyc` are used; disable its own service) and let the unit bind the listen port (Settings → Time). Adjust `User`, paths, and use `pipenv run uvicorn` from the checked-out `backend` tree, or install into a venv and point `ExecStart` at that `uvicorn`.

## Environment variables

| Variable | Meaning |
|----------|---------|
| `APCTRL_CONFIG_PATH` | JSON config file (default `./data/config.json` in dev) |
| `APCTRL_STATE_DIR` | Status cache / activity logs / SSH `known_hosts` (default: config dir) |
| `APCTRL_BUNDLE_PATH` | Directory with `apcontroller-agent`, `apcontroller-agent-setconfig`, `scripts/` |
| `APCTRL_STATIC_DIR` | Built SPA directory (`frontend/dist`) |
| `APCTRL_FIRMWARE_DIR` | Output of `firmware/build.sh` (for example `firmware/out/latest`); enables the firmware flash endpoints |
| `APCTRL_HOST` | Bind address (default `127.0.0.1`) |
| `APCTRL_PORT` | Bind port (default `8080`) |
| `APCTRL_API_KEY` | If set, required `X-API-Key` on `/api/v1/*`. Required to bind non-loopback |
| `APCTRL_ALLOW_INSECURE_BIND` | Set `1` to permit a non-loopback bind with no key (exposure controlled externally) |
| `APCTRL_SSH_STRICT` | SSH host-key policy: `accept-new` (default), `yes`, or `no` |
| `APCTRL_CORS_ORIGINS` | Comma-separated origins (empty = none). Wildcard allowed only without credentials |

## Regenerating OpenAPI JSON

```bash
cd backend && pipenv run python -c "import json; from apctl.main import create_app; print(json.dumps(create_app().openapi(), indent=2))" > ../openapi.json
```

## License

Copyright (C) Cezary Jackiewicz and contributors of [obsy/apcontroller](https://github.com/obsy/apcontroller).  
Copyright (C) Jared Sutton for this standalone port.

This program is free software: you can redistribute it and/or modify it under the terms of the GNU General Public License as published by the Free Software Foundation, either version 3 of the License, or (at your option) any later version. See [LICENSE](LICENSE).
