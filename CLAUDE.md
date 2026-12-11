# Confetti Traffic — Network End-to-End Connectivity Testing

## Project Overview
A lightweight system for testing end-to-end connectivity between hosts —
"nodes" — on a network. Goes beyond ICMP — validates real TCP connections
(HTTP, SSH, SMB, SMTP, iperf3), packet loss/jitter, path MTU, DNS resolution
and traceroute, and visualizes results on a web dashboard. The hub also
optionally receives syslog from network devices on the path, so a failure in
the matrix can be read next to what those devices logged at the same moment.

The scope of this project is the Hub and the Node only. Router/switch design,
configuration, and deployment belong to a separate project — this system
treats the network between nodes as an opaque path it tests, not something it
configures.

**Companion project: `../confetti-topo`** (separate repo — the topology map (LLDP, BGP and OSPF neighbors), plus
inventory, IPAM, config templates, running-config backup and drift, syslog and alerting; it absorbed the former
confetti-butler on 2026-11-21). It imports `GET /endpoints`
(it reads `hostname`, `ip`, `subnet`, `gateway` and `group_name`; the group becomes the device's
`site`, so a group set on the hub flows into it; `gateway` is drawn as the node's default route), its web UI copies this hub's
look by hand (themes, layouts, the MS-DOS keyboard layer, `confettiBlast`, Shuffle, the right-click menu `ctxmenu.js`), and its syslog receiver
is a port of ours. Keep `/endpoints` a bare array with those keys. The
`confetti-interop-checker` agent (user level) checks both sides.

## Architecture

Diagram: `docs/TOPOLOGY.md`.

### Hub VM (standalone)
- Alpine Linux VM, ~192 MB RAM
- NOT a test participant — purely infrastructure
- Sits on a segment routable from all node subnets and the workstation
- Static IP (helper: `confettictl-set-static-ip <ip/cidr> <gateway> [dns] [hostname]`)
- Runs:
  - Flask API (registry + result collector) served by **waitress**, not the
    Flask dev server (which is single-threaded and would queue the mesh's
    simultaneous pushes)
  - SQLite database (WAL mode) at `/var/lib/confetti/hub.db`
  - Web dashboard on **port 80**
  - UDP syslog receiver on **port 514**, in a daemon thread (see Syslog below)
- Installed to `/opt/confetti-hub/`, started by OpenRC service `confettid-hub`
- Entrypoint is `serve.py` — it reads `HUB_PORT` at runtime. Do not move the
  port into the init script's `command_args`: OpenRC expands that at parse
  time, before `start_pre` sources `hub.env`, so the setting would be ignored.
- API endpoints:
  - `POST /register` — hostname, ip, subnet, group_name (optional: absent,
    null or blank is stored as `Undefined`, `config.DEFAULT_GROUP`)
  - `GET /endpoints` — mesh list (prunes stale endpoints as a side effect);
    `?for=<hostname>` is that node's peer list with mesh-rule exclusions
    applied (see Mesh rules below). Without `for`, always the full list
  - `POST /results` — result batch (runs the retention sweep as a side effect)
  - `GET /api/results?minutes=N`, `GET /api/results/<source>/<target>`
  - `GET /api/path-changes?minutes=N` — detected traceroute path changes
    (see Syslog below); default 10, matching `/api/results`
  - `GET /api/asymmetry?minutes=N` (default 60) — pairs whose forward and reverse
    traceroute differ (hop count, or no shared subnet between 2+ routers each way) or
    that pass a test one way and fail it the other. A hint, not proof: router
    interfaces differ per direction, so addresses are never compared. Hub-side only;
    shown on the pair's traceroute card. Rows: `a`, `b`, `comparable`, `asymmetric`,
    `reasons`, `one_way`, `fwd`/`rev` hops
  - `GET /api/changes?minutes=N&limit=N` (60 / 15) - the dashboard's Recent Changes
    (flips, all-down, path changes) worked out hub-side for the console script
    `confettictl-changes [-o] [-n N] [-m MIN] [-s SEC] [-i]` (follows every 2 s unless `-o`; text answers carry `X-Results-Id`, and `?if_id=` of it gets an empty 304 while nothing new was posted) (`?format=text`, `?ip=1`). The rules
    are a Python copy of `computeRecentChanges` in `hub/app/changes.py`; a change to
    one needs the same change in the other (check R41 covers the Python side)
  - `DELETE /endpoints/<hostname>` (also drops its group override)
  - `POST /api/nodes/<hostname>/group` `{group}` — set a node's group from
    the dashboard (empty clears it). A hub-side override in the
    `group_overrides` table, applied by `GET /endpoints`, so it beats what
    the node registers every 5 min and mesh rules follow it. The node's own
    config and hostname are not changed, unless the body carries
    `rename: true` (the dashboard sends it, unasked, whenever it sets a new group): then, for a managed, recently seen node and a group of
    `A-Za-z0-9._-`, the push-update worker also SSHes in, sets `GROUP_NAME`
    and re-runs `confettictl-setup.sh`, which renames the node to
    `ct-<group>-<NODE_ID>` and has the hub drop the old name (the response
    says `rename: queued` or `skipped` with `rename_reason`). The group goes
    over ssh stdin, never the command line. The rename runs setup with `CONFETTI_HUB_RENAME=1`, which keeps the hub's
    group over a vCenter `guestinfo.confetti.group` until vCenter changes it
    (marker `/etc/confetti/.group-hub`); without that, setup's guestinfo loop
    restored the old group and the node was never renamed. A node with `NODE_HOSTNAME` set in
    its config is not renamed. The old name's results age out; they are not
    carried over. `/endpoints` adds `group_overridden`
    and `group_registered` per element. Unauthenticated, like mesh rules.
  - `POST /lldp` `{source, neighbors:[{local_port, chassis_id, port_id, port_descr,
    sys_name, sys_descr, mgmt_ip}]}` — replaces that node's LLDP neighbors (an empty
    list is valid); `GET /api/lldp` — all nodes' latest neighbors. See LLDP below
  - `GET|POST /targets`, `DELETE /targets/<name>` — static targets
  - `GET|POST /settings` — mesh-wide switches for the opt-in tests (see
    Mesh settings below)
  - `GET|POST /mesh-rules`, `DELETE /mesh-rules?a=&b=` — group pairs
    excluded from the full mesh (see Mesh rules below)
  - `GET /agent/manifest`, `GET /agent/<script>` — agent distribution
  - `GET /node/bundle.tar.gz`, `GET /node/release` — node bundle and its
    commit (see Hub-managed nodes below)
  - `GET /node/hub-key.pub`, `GET /node/mesh-key`, `GET /node/mesh-key.pub`
    — the hub's management public key and the mesh SSH-test keypair
  - `GET /install.sh` — `confettictl-node-install.sh` with this hub's URL filled in
  - `POST /api/nodes/<hostname>/update`, `POST /api/nodes/update` — queue a
    push-update for one node / every eligible node
  - `GET /api/bw` — bandwidth test history (newest first, last 200);
    `POST /api/bw/node` `{source, target, duration, streams}`;
    `POST /api/bw/browser` `{node, duration}` → `{id, url}`, then
    `POST /api/bw/browser/<id>` `{fwd_mbps, rev_mbps, error}` (see
    On-demand bandwidth test below)
  - `GET /api/syslog` — stored messages; `minutes=N` (default 60) *or*
    `from=&to=` for a pinned window, plus `host=`, `severity=N`, `q=`,
    `limit=N` (capped at 2000)
  - `GET /api/syslog/sources` — distinct senders with counts, for the filter
  - `GET /syslog` — syslog viewer page
  - `GET /timeline` — timeline page: incidents and a replay slider, built in
    the browser from the endpoints above (no API of its own)
  - `GET /api/time` — hub clock plus chrony tracking state, for the syslog
    header. Always 200: every failure (no chronyc, daemon down, timeout,
    unparseable output) returns `chrony: null` with a `reason`
  - `GET /api/health` — hub self-health for the dashboard's "Hub Health"
    panel: OpenRC service status (`HUB_HEALTH_SERVICES`, default
    `confettid-hub,chronyd,sshd,open-vm-tools,lldpd`), syslog listener state,
    load average, memory, disk, uptime, build (commit, from the bundle's
    `RELEASE`). Same never-500 discipline as
    `/api/time` — a check that can't run (e.g. `rc-service` missing) reports
    `null`/a reason rather than failing the page

### Test types
`http`, `ssh`, `traceroute`, `pmtu`, `dns`, `iperf3`, `smb`, `loss`, `smtp`.
The dashboard labels them H / S / T / M / D / I / B / L / E. `dns` only runs
when `DNS_SERVER` is set; `iperf3` only when `ENABLE_IPERF=true`; `smb` only
when `ENABLE_SMB=true`; `smtp`'s mesh side only when `ENABLE_SMTP=true` (its
static-target arm runs ungated — see below). `loss` is full mesh and always
on, like http/ssh/pmtu — no gate.

`loss` (fping-based packet loss/jitter) is fine-grained-timed like `http`,
**not** coarse like the `date +%s`-timed tests — it is deliberately excluded
from the dashboard's `COARSE_TIMING` map. Its `success` is `true` whenever
at least one probe got a reply (loss < 100%); the loss percentage itself is
data carried in `output`, not a pass/fail gate — some loss is the normal,
real signal this test exists to surface, and treating any nonzero loss as a
hard failure would defeat that (same philosophy `pmtu` already uses for a
partial/bracketed result).

`smtp` catches what `smb` can't: a device that **passes** traffic while
**rewriting** it. An SMTP ALG / ESMTP inspection engine — common on
firewalls and NAT gateways — masks unrecognised capability verbs (e.g.
`STARTTLS`) with runs of `X`, so `250-XXXXXXXX` in the recorded `output`
means an inspection engine is editing the session in flight, not blocking
it. The probe never issues `DATA` — it holds a real envelope conversation
(`EHLO` → `MAIL FROM:<>` → `RCPT TO:<probe@confetti.invalid>` → `RSET` → `QUIT`)
and aborts before any message exists. `success` gates on the banner + `EHLO`
response only, never on `RCPT`: a real relay correctly rejects
`RCPT TO:<probe@confetti.invalid>` with `550`, and that must not paint a healthy
relay red — the response codes are data in `output`, same philosophy as
`loss`/`pmtu`. The static-target arm is deliberately **ungated** (unlike
`smb`'s): registering a target is already an explicit opt-in, and the client
side cannot send mail regardless of `ENABLE_SMTP`, so requiring a local mail
daemon just to probe a real external relay would be pure friction. See
constraint 21 for why this can never become an open relay.

`smb` is SMB-shaped rather than ICMP-shaped on purpose: it is the protocol
most likely to be broken by an inspection policy, an MSS/MTU problem
mid-transfer, or a NAT path that passes short flows but not a sustained one.
Every node runs `smbd` exporting one read-only share and pulls a fixed probe
file from every peer with `smbclient`. Full mesh, like the other tests — not
client-only against static targets.

`http` against a mesh peer fetches the fixed **probe site** every node
serves at `/probe/` (`node/web/probe/`, installed by the node build on
`--update` too): `index.html`, `style.css`, `app.js`, `about.html`,
`report.html` (~57 KB, many segments), in that browser-like order. Each must
answer 200 and match the SHA-256 of the local copy; the first failure stops
the test (so a dead peer costs one timeout) and is named in `output`
(`report.html: content changed (30000 of 57653 bytes)`). This catches a
device that passes web traffic but rewrites or truncates it, like `smtp`
does for mail. The files are LF-pinned in `.gitattributes`: a CRLF copy
would hash differently. A node without its own probe site (confettictl-test-cycle.sh
self-updated ahead of the bundle) falls back to the old status-only check
of `/`, and static targets always use that check. Edit the probe files only
as a mesh-wide change: until every node has the new copy, nodes on
different builds report each other as "content changed".

`pmtu` catches what nothing else here does: it sends with DF set at a real
payload size, which is the only test here that catches a path where peering
is up and small packets pass but large transfers hang. On failure it steps
down through common sizes to bracket where the path breaks.

Every `traceroute` result is diffed hub-side against the previous sample for
that (source, target) pair (`hub/app/pathchange.py`, hooked into
`POST /results`); a detected change is logged as a tagged row in `syslog`
(see below) and surfaced as a marker on the traceroute cell. The rule: **a
hop position only counts when both samples got a real reply.** The test
runs `mtr --report` (per-hop loss and RTT spread in `output`; plain
`traceroute -q 1` is the fallback on a node without mtr), so a single
dropped probe is ordinary noise, not a path change, and comparing only hops both
samples reached makes that automatic rather than a separate check. Path
length alone is never a trigger either — a trace that simply got shorter or
longer produces no positional mismatch by itself; a real reroute always
does.

### Mesh settings
`enable_smb`, `enable_smtp`, `enable_iperf`, set from the dashboard's "Mesh
Settings" panel and stored in the hub's `settings` table. Each is
`true`/`false`/`null`; `null` (the default) means the hub has no opinion and
each node's own `ENABLE_*` config stands, so a lab behaves as before until a
switch is flipped. `confettictl-test-cycle.sh` fetches `GET /settings` each cycle, lets a
set value override its config, and starts/stops the matching server
(`confettid-smbd`, `confettid-smtpd`, `confettid-iperf3`) to follow the flag. A node
with `HUB_SETTINGS=false` ignores the hub. A separate route rather than a
field on `/endpoints`, whose bare-array shape every deployed node parses. Any
fetch failure falls back to local config — it must never fail a cycle, or
self-update would roll the script back.

### Mesh rules
Full mesh is the default; rules **exclude** group pairs from it. A rule is
between two groups, covers every test and both directions, and the same group
twice (`site-a ↔ site-a`) stops a group testing itself. Edited in the
"Mesh Rules" part of the dashboard's "Mesh Settings" panel, stored in the `mesh_rules` table (pair sorted,
so one row per pair). Unauthenticated, like push-update.

Applied hub-side: `confettictl-test-cycle.sh` fetches
`/endpoints?for=<its hostname>` and the hub leaves out peers in excluded
groups, so the rule logic is Python and the node change is one URL. Every
failure mode is the old full mesh: a node without `?for=` (not yet
self-updated), a hub that ignores it, or a hostname the hub doesn't know yet
all get the full list, so rules can never fail a cycle (self-update gate 3).
The response is still the bare array. The dashboard draws an excluded pair as
a muted "excluded" cell and leaves it out of the pass/fail summary and Recent
Changes; the timeline leaves it out of its ribbon and path counts, using the
rules as they stand now, not as they stood at each moment. Static targets are
not affected.

### LLDP neighbors
`lldpd` runs on every node; every `LLDP_INTERVAL` seconds (default 300) the cycle
(`report_lldp` in `confettictl-test-cycle.sh`, so it self-updates) reads
`lldpcli -f json0 show neighbors` and POSTs it to `/lldp`. The hub keeps only the
latest set per node (`lldp_neighbors` table), so a neighbor that went away
disappears; rows go with the node when it is deleted or pruned as stale. Shown in
the dashboard's "LLDP Neighbors" panel (open by default; the viewer's Collapse is remembered). Every failure is silent, and a failed
read posts nothing, so it never wipes the last known neighbors or fails a cycle.
Neighbor text comes from frames anything on the wire can send: render it escaped,
never trust it. Not a test: no result type, never in the matrix.

### Hub reach row
The dashboard matrix's first column, "Hub / node → hub", has one arrow per node row:
green when the hub heard that node (newest result post or registration) in the
last `HUB_FRESH_S` = 180 s, red when older, grey when never. Worked out in the
browser (`newestHeard`, `hubReachCell`); not a test, no result type, and a node
that cannot reach the hub can only show as silent.

### Static targets
Addresses that run no agent — gateways, device loopbacks, outside hosts —
held on the hub in the `targets` table and merged into every node's cycle.
Each declares which tests apply, since a loopback answers traceroute and
PMTU but has no HTTP server. Configured once on the hub rather than per
node. A target is removed from the right-click menu on its column header (with a confirm); a plain click on the header does nothing.

### Syslog
The hub can optionally receive Cisco/RFC3164-style syslog over UDP/514 from
network devices on the path between nodes, and stores it in the `syslog`
table of the same SQLite database, so a failing pair in the matrix can be
read next to what those devices said in that minute. Correlation is the
whole reason it exists; without it the matrix tells you *that* a path broke
and nothing about why. Nothing here requires it — a lab with no devices
configured to log to the hub simply has an empty `/syslog`.

- Receiver is `hub/app/syslog_server.py`, started by `serve.py` in a daemon
  thread. `start()` is idempotent and returns quietly if it cannot bind — the
  hub must keep serving results even with no syslog.
- **Binding 514 needs root.** The OpenRC service runs as root, so this is only
  a constraint for a manual `confettictl-run.sh` or a test run; set `HUB_SYSLOG_PORT` above
  1024 for those.
- Parsing is best-effort and **never** discards. An unrecognised line is stored
  with its raw text and a null host/severity, because the line you cannot parse
  is often the one you most need to see. The parser recognises the Cisco-style
  origin-id and `%FAC-SEV-MNEMONIC` framing many network vendors emit, but
  falls back to storing the raw line unparsed for anything else.
- Severity comes from the PRI header when present, else from the mnemonic's
  middle digit. `severity=N` filters *at or worse than* N (lower is more
  severe), matching how the filter reads on most network devices. Rows with a
  **null severity are always kept**, whatever the filter: the parser is
  written never to discard a line it cannot read, and filtering it away at
  query time would undo that at the only point where anyone would notice.
- Bounded by a **row cap** (`HUB_SYSLOG_MAX_ROWS`, default 300000), enforced
  every 500 inserts by an indexed delete on `id`. Not a time window: a device
  at debug level outpaces any retention period, so rows are what must be
  bounded. An optional age limit sits on top (`HUB_SYSLOG_RETENTION_HOURS`,
  default 0 = off), swept on each `POST /results` beside the results
  retention, not in the listener, so it runs even with the listener off.
- **Not an audit trail.** UDP is lossy and unauthenticated — anything on the
  segment can inject. It is a troubleshooting aid, and stored rows are data to
  be rendered, never trusted or interpreted.
- The listener's connection runs `synchronous=NORMAL`; the Flask side keeps
  the default. One commit per datagram at `FULL` means an fsync before the
  next `recvfrom` on a single-threaded drain, which measured ~500 msg/s — well
  inside what a device at debug level produces, so the listener became the
  bottleneck rather than the network. `NORMAL` is safe under WAL (a crash can
  lose the last transactions, not corrupt the file), and losing the tail of a
  troubleshooting log to a hub crash is an acceptable trade that losing
  *results* would not be.
- A `word:` prefix is only read as an origin-id when a Cisco-style timestamp
  or a `%MNEMONIC` follows it. Otherwise `kernel: out of memory` files itself
  under host `kernel`, which then appears as its own device in the source
  filter and hides real messages behind a name nobody recognises.

**A second writer, hub-authored.** `POST /results` also writes into `syslog`
directly (`hub/app/pathchange.py`'s `_note_path_change`, not the UDP
listener) when it detects a traceroute path change — tagged
`host=confetti-hub`, `mnemonic=%CONFETTI-5-PATHCHANGE`, severity 5
(notice: a path change is not inherently a fault), `source_ip=127.0.0.1`
(literally true — written locally, never received over UDP). This is the one
row in this table the hub itself can vouch for, and it gains no special
protection from that: anything on the segment can send UDP claiming the same
host/mnemonic, and `GET /api/path-changes` would serve it back. The tag is a
**label, not a boundary** — blast radius is bounded (a spurious marker plus a
syslog link; no `results` row is ever altered or lost), same as any other
syslog row's untrusted-by-design status above. Covered by the same
`HUB_SYSLOG_MAX_ROWS` row cap as everything else, with two accepted limits: a
chatty device can evict path-change history before `results`' own retention
does (`results` stays the durable evidence; the syslog row is a signpost),
and with `HUB_SYSLOG_ENABLED=false` the cap's prune counter (which lives in
the UDP listener) never runs, so hub-authored rows accumulate unbounded in
principle — bounded in practice by how often paths actually change, and by
`HUB_SYSLOG_RETENTION_HOURS` when set (its sweep runs on `POST /results`).
Off-switch: `HUB_PATH_CHANGE_ENABLED` (default true).

**Correlation from the dashboard.** The drill-down carries the moment across:
each test card links to `/syslog` pinned to ±5 min around *that sample*, and
the pair header links to the same window plus one link per group behind the
pair. Group links filter on `host`, which is the name the device puts in its
own messages — **not** `guestinfo.confetti.group`. Where those differ the filtered
link comes back empty while the unfiltered window beside it still works, which
is the intended failure: an empty view rather than a wrong one. The hub does
not maintain an IP→device map.

With no pair selected, Test Detail lists the pairs failing now (`renderFailingList`: failing test
letters and how long, from the 1 h history; a row opens the pair; the Modern layout shows the
panel whenever something fails).

A failing pair's drill-down also lists **Related events**: syslog from the
pair's groups (same `host` matching, so same best effort) within ±5 min of
when the pair *started* failing, plus the hub's path-change note (from the
last hour's `/api/path-changes` only, so an older failure shows syslog but no
path change) — the start
of the failure run, not the newest sample, because that is when the cause was
logged. The pair endpoint returns the newest 200 rows, so a longer run says
"was already failing". Each test card's history squares are buttons: one opens that poll's own detail
(`pollHtml`: hub and node timestamps, latency, full output, a syslog link pinned to
that sample) from the 200 rows the pair endpoint returns, and it survives the 30 s refresh.
**Copy summary** puts a plain-text version of the pair
(every test, path change, related syslog, UTC times, links back) on the
clipboard for a ticket. `navigator.clipboard` only exists in a secure context
and the hub serves plain HTTP, so the copy normally goes through a hidden
textarea + `execCommand("copy")`; if the browser refuses both, the text is
shown selected to copy by hand. Both are dashboard-only, on existing APIs.

The admin panels — Static Targets, Mesh Settings, Bandwidth Test — start
folded (`data-default="collapsed"` on their toggle; the viewer's Expand is
remembered in localStorage `confetti-expanded`). Static Targets carries its
verdict in the folded header ("2 targets, 1 path failing") so a failing
target can't hide behind a closed box.

**The clock is shown because the pinning depends on it.** `/api/time` reports
chrony's tracking state in the syslog header. A ±5 min window around a
`received_at` is only meaningful if the hub's clock is disciplined, so an
undisciplined one is surfaced rather than left to silently misalign every
correlation.

Config: `HUB_SYSLOG_ENABLED`, `HUB_SYSLOG_BIND`, `HUB_SYSLOG_PORT`,
`HUB_SYSLOG_MAX_ROWS`, `HUB_SYSLOG_RETENTION_HOURS`, `HUB_BUSY_TIMEOUT_MS`,
`HUB_PATH_CHANGE_ENABLED`.

### Agent self-update
The hub serves `confettictl-test-cycle.sh` and `confettictl-register.sh` from
`/opt/confetti-hub/agent/`; nodes converge on their 5-minute registration run.
Checksums are computed on demand, so editing a file there is the whole
deploy — no rebuild step. Three gates before anything is trusted: sha256
match, `sh -n`, and (for confettictl-test-cycle.sh) a successful real run. The prior
version is kept as `.known-good` and restored if that run fails. Opt a node out
with `AGENT_AUTOUPDATE=false`.

`confettictl-status.sh` and its login-banner hook are **not** in this manifest — the
console-output table they render lives inside `confettictl-test-cycle.sh` and self-updates
with it, but the viewer command itself is a separate new file, same category
as `confettictl-register.sh` (constraint 13): push it deliberately (dashboard
push-update or `confettictl-update`) to nodes built before it existed. New
clones get it from `confettictl-build-template.sh`.

### Hub-managed nodes
By default the hub manages its nodes: it holds everything a node needs, and
can push updates to them over SSH.

- **Keys.** The hub owns two ed25519 keypairs in `/etc/confetti-hub/keys/`,
  made by the `confettid-hub` service's `start_pre` if missing and deleted by
  the hub template's cleanup (so every hub has its own):
  - `id_hub` — management key, full root on nodes. A node pins it **on first
    use** (`node/scripts/confettictl-trust-hub.sh --auto`, run by `confettictl-setup.sh`), and
    re-pins only when `HUB_URL` changes. `confettictl-register.sh` compares the served
    key every 5 min and only **warns** on a mismatch. `confettictl-trust-hub`
    re-pins on purpose. Only the public half is ever served.
  - `id_confetti` — the mesh SSH-test key (constraint 3). Served privately
    over HTTP on purpose: nodes install it as
    `command="echo ok",no-pty,no-port-forwarding,...`, so holding it proves
    reachability and nothing else.
  Both land in `authorized_keys` re-tagged with our own comment
  (`confetti-hub`, `confetti-mesh`) so they can be found and replaced. If the
  hub was down at setup, `confettictl-register.sh` retries `confettictl-trust-hub.sh --auto`.
- **Opt-out:** `HUB_MANAGED=false` in the node config removes the pin; the
  node reports `managed:false` and the dashboard won't push to it.
- **Node bundle.** `hub/confettictl-build-template.sh` packs `node/`, `confettictl-update.sh`,
  `confettictl-install.sh` and a `RELEASE` file (`commit=`) into
  `/opt/confetti-hub/bundle/confetti-node.tar.gz`, top directory `confetti/`,
  on every build and every hub update. The commit comes from confettictl-update.sh
  (`CONFETTI_UPDATE_COMMIT`), else `git rev-parse`, else `unknown`.
- **Install from the hub.** On a plain Alpine VM:
  `wget -O /tmp/i.sh http://<hub>/install.sh && sh /tmp/i.sh [group]`.
  `hub/scripts/confettictl-node-install.sh` downloads the bundle, runs
  `node/confettictl-build-template.sh --update` (install steps, no template cleanup),
  writes `/etc/confetti-release`, then `confettictl-setup.sh` with `HUB_URL` preset. It sets the root password to the lab default (`CONFETTI_ROOT_PASSWORD`, else `confetti`; `CONFETTI_KEEP_PASSWORD=1` keeps the current one), since `--update` itself never touches it. Not
  piped into sh: confettictl-setup.sh's prompts need stdin. Golden templates still come
  from the repo's `confettictl-install.sh`.
- **Build reporting.** `confettictl-register.sh` adds `build` (commit from
  `/etc/confetti-release`, else `unknown`) and `managed` to its POST; both
  optional hub-side, so older nodes still register. The dashboard shows it
  under each hostname (a second line, not a column: the sidebar has no
  room), yellow when it differs from `/node/release`. It also sends
  `clock_synced` and `clock_offset_s` from `chronyc -n tracking` (`null`
  when chronyc is missing), shown on the same line as "clock ok" or, in
  yellow, unsynced / off by more than 1 s. It also sends `gateway` (the first
  IPv4 default route from `ip -4 route show default`, `null` when none); the hub
  keeps it only if it is a real IPv4 address and serves it on `/endpoints` for
  confetti-topo's Default layer. A register change, so it reaches
  nodes only by push-update (constraint 13).
- **Push-update.** Per-row button and "update all" on the dashboard queue
  jobs; one background thread (`hub/app/nodemgmt.py`) runs them one at a
  time: `ssh -i id_hub root@<ip> 'PATH=...; confettictl-update -y'`, host keys
  unchecked like confettictl-test-cycle.sh's SSH test, `HUB_PUSH_TIMEOUT_S` (600) limit.
  Only nodes that report `managed:true` and were seen within
  `HUB_PUSH_SEEN_MINUTES` (10). State goes in `endpoints.update_state` /
  `update_msg` / `update_at`; a hub restart marks queued/running jobs failed.
  **No authentication yet** — anyone who can reach the dashboard can push;
  an admin password is planned. Pushing is manual, so constraint 13 holds.

### On-demand bandwidth test
A "Bandwidth Test" panel on the dashboard, not part of the cycle and not in
the matrix. One test at a time mesh-wide (`hub/app/bandwidth.py` holds an
in-memory slot with an expiry, so a browser that closes mid-test frees it);
each runs both directions for 5–30 s (default 10). History in the `bwtests`
table, last 200 rows; `fwd` is From→To, `rev` To→From.

- **Node ↔ node:** the hub SSHes in with `id_hub` (both nodes must be
  managed), starts a one-off `iperf3 -s -p 5202` on the target under
  `timeout` (5202, not 5201, so it never collides with the scheduled `iperf3`
  test), runs `iperf3 -c ... -P <1-8> -J` on the source, then again with
  `-R`, and kills the server. Mbit/s is `end.sum_received`. The kill uses
  `pkill -f 'iperf3 -s -p [5]202'` and is sent as its **own** SSH command:
  `pkill -f` matches the remote shell's own command line, so a command
  holding both the kill and the start kills itself.
- **Node ↔ browser:** the dashboard's JS talks to the node's
  `/cgi-bin/confettictl-bw` (`node/web/cgi-bin/confettictl-bw`, installed by the node build)
  **directly**, so the path measured is the viewer's; the browser must be able
  to reach the node's IP. Download = a streamed GET of zeros (nothing on
  disk) read for the duration; upload = four parallel loops of 4 MB POSTs
  sent as `text/plain` (a CORS "simple" request: busybox httpd can't answer
  a preflight). One upload tops out ~300 Mbit/s through busybox httpd, four
  measured ~1.8 Gbit/s. An occasional dropped POST (~1–3 % seen) is skipped;
  three in a row fails the test. The hub only hands out the slot and stores
  what the browser reports.
- **No authentication yet**, same as push-update: anyone who can reach the
  dashboard can saturate a path for up to 30 s per direction.

### Code update (`confettictl-update`)
Everything else reaches an installed VM through `confettictl-update.sh` (repo root),
which both builds install as `/usr/local/bin/confettictl-update`. Manual only
(a dashboard push runs it too). The hub downloads the GitHub main tarball;
a node downloads **its hub's** node bundle (`${HUB_URL}/node/bundle.tar.gz`)
and never GitHub. `CONFETTI_UPDATE_URL` overrides both. It then runs the
downloaded `confettictl-update.sh`, so the newest update logic always does the apply.
Run from an unpacked repo, it uses that tree instead.

The apply is `<role>/confettictl-build-template.sh --update`: the build's own install
steps, so there is no second file list to drift. `--update` skips the root
password, `hub.env` (if present) and the node's placeholder identity page,
and **exits before the cleanup section** — that section deletes `hub.db`,
empties `resolv.conf` and removes the node's config, hostname and stamps.
Anything added to a build must go above that exit if it installs code, and
below it if it only prepares a template. Scripts that cron may be running
are installed via temp file + `mv`, never `cp` over the live file (sh reads
a script as it runs).

On a hub, `confettictl-update` first backs up the database (`sqlite3 .backup` into
`/var/lib/confetti/backups`, newest 5 kept) and copies the code to
`/opt/confetti-hub.prev`; after the restart it waits for `/api/health` and, if the
hub never comes up (or the build fails), puts the old code back by itself and exits 1.
`confettictl-update --rollback` does the same by hand. The database is not restored
on a rollback (new versions only add tables and columns); `/etc/confetti-release` is
written only once the hub is healthy. Tested with a fake `rc-service` in an `alpine:3.20` container: good update, unhealthy
start, build failure, `--rollback`, closed stdin; confetti-topo's update script follows the same flow. A node has no database and none of this.

Afterwards the hub restarts; a configured node re-runs `confettictl-setup.sh`. Update
the hub first, then push the nodes: they can only get what the hub's bundle
holds, so a node can't get ahead of its hub.

The hub's login banner shows the installed build, and "New version available" when
`confettictl-check-update.sh` (started in the background by `confettid-hub`'s
`start_post`, once per service start) found a newer `main` commit on GitHub and left it
in `/run/confetti-hub-latest`. Silent without internet; `HUB_UPDATE_CHECK=false` turns it
off. It only tells: updating stays manual.

`/etc/confetti-release` records the commit (written by `confettictl-update` and the
node install, not by a fresh hub build: the banner shows "unknown" until the hub's
first `confettictl-update`), read from the tarball's pax
header (GitHub) or the bundle's `RELEASE` file (hub). An ssh command gets
a minimal PATH, so the push's remote command sets PATH itself.

**SSH server.** OpenSSH (`sshd` + `openssh-sftp-server`), not Dropbear (switched 2026-10-14: Dropbear has no
SFTP, so scp and Paramiko uploads failed, and it drops large packets). `/etc/ssh/sshd_config.d/10-confetti.conf`
keeps root password login on (`PermitRootLogin yes`; the documented `root` login and the hub, which has no
`authorized_keys`, depend on it) and sets `MaxStartups 100:30:200`, because every node SSHes to every peer on the
same cron tick and the default `10:30:100` would drop connections in a mesh of about 10 nodes or more. Only an
ed25519 host key is generated (`key_types_to_generate` in `/etc/conf.d/sshd`; RSA is slow on a 128 MB clone).
Each build's `switch_ssh_server()` (called last, above the `--update` exit) moves a VM that still has Dropbear
over: converts its ed25519 host key so clients see no change, stops Dropbear, starts sshd, and only then removes
Dropbear and rewrites `dropbear` to `sshd` in hub.env's health list; if sshd does not start Dropbear is started
again. A dashboard push runs the whole update inside a Dropbear session; stopping Dropbear only stops its
listener, so the session survives (confirm exit code 255 does not appear). `confettictl-setup.sh` starts `sshd`.
`confettictl-update --rollback` does not undo it. R40 checks it.

### Node (one per network segment under test)
- Alpine Linux VM, ~128 MB RAM, DHCP on its interface
- Installed to `/usr/local/bin/confetti/`, config at `/etc/confetti/config`
- Servers: sshd (OpenSSH, SFTP included), busybox httpd via OpenRC service **`confettid-httpd`**,
  iperf3, `smbd` via OpenRC service **`confettid-smbd`** (opt-in, `ENABLE_SMB`),
  `smtpd` (OpenSMTPD) via OpenRC service **`confettid-smtpd`** (opt-in, `ENABLE_SMTP`)
- Clients: curl, ssh, mtr (traceroute as fallback), iperf3, smbclient, fping, `nc` (hand-rolled
  SMTP conversation — see below) — driven by cron every 60s
- Cloned from a single golden template, or installed straight from the hub
  (`/install.sh`, see Hub-managed nodes)
- Each cycle's results also render as a compact table (one row per target,
  one column per always-on test — H/S/M/L/T) to `/dev/console`
  (`CONSOLE_OUTPUT`, on by default), the cycle log, a snapshot at
  `/run/confetti/last-cycle.txt`, and on demand via `confettictl-status`
  (`-f` to follow, `-n N` for history) — the hub dashboard stays the source
  of truth, but this lets an operator at the node's own console or over SSH
  see whether *this* node's tests are passing without opening it. Shown
  automatically at interactive login, next to the setup-wizard invite.
  A `~` after an H/S/M/L cell means **flapping**: 5+ pass↔fail flips in the
  last 60 cycles (`flap_note`, history in `/run/confetti/flap/`, tmpfs).
  The dashboard marks the same threshold per cell (dashed outline, diagonal stripes
  and a `~` after the letter) over the
  last hour of results, plus a "Flapping (1 h)" tile in the Modern layout.
- One test on demand: `confettictl-test-cycle.sh --test <type> --target <hostname|IP>`
  (types: http ssh traceroute pmtu loss dns smb smtp iperf3). Prints the result,
  exit 0 pass / 1 fail / 2 bad request. Posts nothing, and leaves the cycle lock,
  snapshot, flap history and traceroute stamp alone. A peer hostname gets the mesh
  probe; a bare IP gets the status-only HTTP check. No arguments = the normal cycle.

### Discovery
- Hub is the registry — single source of truth
- Hub URL comes from guestinfo / config; nodes register on boot and every 5 min
- Nodes pull the endpoint list before each cycle
- Endpoints unseen for `HUB_STALE_ENDPOINT_HOURS` (default 6) are dropped

## Infrastructure
- ESXi + vCenter, `open-vm-tools` on both roles
- Two separate golden templates, each built by its own `confettictl-build-template.sh`
- Default credentials: **root / confetti** (isolated lab only) — override with
  `CONFETTI_ROOT_PASSWORD` when running either `confettictl-build-template.sh`
- `chrony` on all VMs — the hub's clock is the mesh reference, and the hub
  serves it: its build appends `allow all` + `local stratum 10 orphan` to
  `chrony.conf` (a marked block, rewritten on `--update`; the pool line stays
  for a hub with internet). `confettictl-setup.sh` writes each node's
  `chrony.conf` with the host from `HUB_URL` as its only server, so a lab
  with no outside access still shares one time. `HUB_NTP=false` opts a node
  out.
- IP forwarding pinned off on both roles (`/etc/sysctl.d/99-confetti.conf`)
- `lldpd` on both roles, always-on, not gated by any `ENABLE_*` flag — LLDP
  neighbor discovery for troubleshooting (e.g. `lldpcli show neighbors` to
  confirm which switch/port a node actually landed on). Not a test
  participant: it has no result type and never appears in the matrix.

## Per-VM configuration: guestinfo
vCenter does not expose the VM display name to the guest. Instead, custom
keys set on the VM are read in-guest via `vmware-rpctool "info-get <key>"`:

| Key | Example |
|-----|---------|
| `guestinfo.confetti.hub_url` | `http://10.0.0.100` |
| `guestinfo.confetti.group` | `site-a` |
| `guestinfo.confetti.subnet` | `10.1.1.0/24` (optional; derived from the DHCP lease if omitted) |
| `guestinfo.confetti.hostname` | `ct-site-a` (optional) |
| `guestinfo.confetti.dns_server` | `10.0.0.53` (optional; unset skips the DNS test) |
| `guestinfo.confetti.dns_query` | `example.com` (optional) |

Precedence in `confettictl-setup.sh`: **guestinfo → environment → prompt**, except
`hub_url`, which has a fallback before the prompt: `/etc/confetti/template-hub-url`,
written by the node build from `CONFETTI_HUB_URL` (asked by `confettictl-install.sh`
when interactive) and kept out of the cleanup so clones inherit it; and
`subnet`, which has one extra fallback before the prompt: derived from the
interface's own DHCP lease (address + prefix already give you the network).
If hostname is omitted it is derived as `<HOSTNAME_PREFIX>-<group-slug>-<NODE_ID>`
(e.g. `ct-site-a-xd2311`; `ct-xd2311` when there is no group), where `NODE_ID` is two random letters and
four random digits, generated once and stored in the config — so two nodes in one
group never collide (constraint 1), and an IP change never renames a node.
Template cleanup deletes the config, so every clone draws its own.
`group` is optional: a node without one registers as `Undefined` (the hub
does the defaulting, so nodes not yet updated still work). It is an arbitrary operator-chosen label — it clusters nodes on the
dashboard and filters syslog by sender; it carries no network-topology
meaning to the hub.

**Changing a key after the node is built applies at the next reboot.**
`/etc/confetti/config` is written once, so on every later boot
`confettid-firstboot` compares all six keys with it (`_guestinfo_changed`) and
re-runs `confettictl-setup.sh` if a *set* key differs. An unset key never counts, so a
DHCP-derived `subnet` stays put. `confettictl-setup.sh` writes the new values into the
existing config, renames the node if its hostname changes, and after the new
name registers, `DELETE`s the old name from the hub, so the dashboard doesn't
show both. Deliberately not done from `confettictl-register.sh`'s 5-minute run:
constraint 13 keeps confettictl-register.sh minimal. Limit: when `hub_url` changes along
with the name, the delete goes to the new hub, and the old hub's entry ages
out (`HUB_STALE_ENDPOINT_HOURS`).

The table above is read by the nodes. The **hub** has its own, smaller
set, read by `confettid-hub-firstboot` (`hub/services/firstboot.initd`) and
set on the hub's own VM object, not the nodes':

| Key | Example |
|-----|---------|
| `guestinfo.hub.ip` | `10.0.0.100/24` |
| `guestinfo.hub.gateway` | `10.0.0.1` |
| `guestinfo.hub.dns` | `10.0.0.53` (optional; without it the hub resolves nothing and `confettictl-update` can't download) |
| `guestinfo.hub.hostname` | `confetti-hub` (optional; unset keeps the current hostname; re-read every boot) |

On first boot, `dns` and `hostname` are applied only together with `ip` and
`gateway` (all four go to `confettictl-set-static-ip`). After that the network keys are
never read again (a wrong IP applied at boot would cut the hub off), but
`hostname` is re-read on every boot and applied if set and different, so a
hub rename in vCenter takes effect at the next reboot, as it does for nodes.
A set key also overrides a name typed into `confettictl-hub-setup.sh` at the next boot. `confettictl-hub-setup.sh` asks for the same four, with DNS
and hostname optional. It re-asks for the IP until it has a `/prefix`, and
offers the subnet's first address (network + 1) as the gateway default, which
the user can override. `confettictl-setup.sh`'s no-DHCP fallback does the same; both use
an identical `first_host()` helper.
All optional — with ip/gateway absent, the firstboot service stands down
(same reasoning as the nodes: no reliable tty inside an OpenRC `start()`
to prompt from) and `confettictl-hub-setup.sh` prompts interactively at first login
instead (`hub/scripts/confettictl-hub-setup.sh`, invited by `hub/services/confettictl-login-setup.sh`).
Nodes have the same login-prompt fallback: `confettictl-node-setup.sh`, invited by
`node/services/confettictl-login-setup.sh`, asks whether to configure now and delegates
to `confettictl-setup.sh` for the actual values — it collects nothing itself, since
`firstboot.initd` calls only `confettictl-setup.sh` and any value-collecting logic added
to the wizard instead would be invisible on the zero-touch path. A fresh
Alpine base VM starts with `confettictl-install.sh` (repo root), which asks whether the
VM becomes a hub or a node and runs the matching `confettictl-build-template.sh`.

## Project Structure
```
confettictl-install.sh             — repo-root entry point: asks hub or node, runs the
                          matching confettictl-build-template.sh
online-install.sh       — downloads the GitHub tarball to /root/confetti and runs
                          confettictl-install.sh; the documented one-line start
confettictl-update.sh              — updates an installed hub (from GitHub) or node (from
                          its hub); installed as /usr/local/bin/confettictl-update
hub/
  confettictl-build-template.sh   — builds the hub golden template
  serve.py            — production entrypoint (reads HUB_PORT at runtime)
  confettictl-run.sh              — foreground launcher for debugging
  app/                — Flask API (app.py, config.py, pathchange.py, changes.py,
                        syslog_server.py, syslog_core.py = syslog parser and insert (the SAME file as in topo),
                        syslog_pull.py = pulls syslog from the other server (the SAME file as in topo),
                        nodemgmt.py = push-update worker,
                        bandwidth.py = on-demand bandwidth test)
  templates/          — dashboard.html, syslog.html, timeline.html, config.html (the Settings page at `/config`, scaffold copied from syslog.html: the two URL fields; R31 compares it too). Colour themes (Dark, Light,
                        Rainbow; Light is the default and first, Terminal green was removed) are inline in ALL THREE pages: a THEMES list in the
                        head <script> plus one :root[data-theme=NAME] block each, shared
                        localStorage key confetti-theme. A "Shuffle" option (a mode, not a palette) rotates them every 5-10 min; its current pick and next-change time live in a second key, confetti-theme-shuffle, so all pages stay in step. On the dashboard the same state carries a `layout` pick (random, not the current one, not saved as the viewer's layout choice; a hand pick while shuffling updates it): shuffleStep calls window.onShuffleStep(st), which only dashboard.html defines. Each timer-driven change also fires confettiBlast() (rain only; not on page load or a selector pick). Adding or changing a theme means
                        editing all three pages. Each page also has one shared header-confetti rule (an SVG
                        mask over stripes of the theme's --yellow/--red/--green/--blue/--cyan), so every
                        theme but Rainbow (its own strip) gets confetti in its palette with no per-theme CSS.
                        Each page's footer has "Is it DNS..?" and a "Make it rain!" button that calls confettiBlast(),
                        a canvas overlay in the same five colours, fired from a 🎉 cannon that pops in from a random side; its block is identical in all three pages.
                        syslog.html and timeline.html use the smaller
                        variable set (--row-line, and --gray is a text grey there, not a fill).
                        Layouts are dashboard.html ONLY: a LAYOUTS list in a second head <script>
                        (kept out of the first, which R31 requires identical across pages), the
                        choice on :root[data-layout=NAME] (Standard, key `classic`, = no attribute; the picker lists Standard, Retro 95 and Terminal, Modern is the Standard layout's server-wide look from Settings, constraint 26), localStorage key
                        confetti-layout, picker beside the theme picker. A layout is CSS plus a few
                        elements only it shows (.side-nav, .kpi-row, hidden in Standard); same DOM,
                        data and scripts in every layout. Modern follows the theme's colours; it
                        shows Test Detail only once a pair is selected (body.has-detail).
                        Retro 95 (retro95) brings its own colours (third LAYOUTS field = true,
                        which disables the theme picker): its block redefines every theme
                        variable and must stay AFTER all theme rules, since it beats the Rainbow
                        .section:nth-child colours only by coming later. Its .taskbar holds a
                        <details> Start menu with the footer's two buttons (footer hidden there).
                        MS-DOS (msdos: blue screen, the 16 DOS colours as solid blocks that keep their letter) has two colour variants, MS-DOS (blue) and Neon Green, and is shown as "Terminal" in the layout picker (`data-variant="green"` on `:root`, a header dropdown shown only in MS-DOS, saved in `confetti-dos-variant`); it is the own-colours pattern, one shared block driven by --crt-* palettes,
                        with a blue-only override block after it (`:not([data-variant="green"])`). MS-DOS alone (both variants) adds a keyboard layer (.dos-menubar, .dos-fkeys, .dos-help and a matrix cursor; one keydown handler that returns at once in any other layout, reusing onCellClick, refresh(), setCollapsed and the detail-close click). The CRT palettes are one hue, so status must not rest on colour: a pass is a green boxed cell, a fail is an inverted solid block (red, in the matrix), slow is
                        bright + underlined. Local fonts only (a hub may be offline), except VT323 (SIL OFL), bundled in static/fonts/ and loaded by an @font-face in dashboard.html.
  static/             — fonts/, plus ctxmenu.js + ctxmenu.css (`ctxMenu.extend` adds items to every menu; only confetti-topo uses it): right-click menus for the dashboard, syslog, timeline and Settings (/config) pages; each page also has a `page` menu (`data-ctx="page"` on `<html>`, returns null over the header, nav, taskbar and footer) for empty space, and the dashboard's hub-reach cells, Test Detail panel, Hub Health badges and excluded/self matrix cells have their own (outside the head theme block that R31 compares). A row carries data-ctx="<type>" and the page calls ctxMenu.register(type, fn) inside its own function; one document-level listener finds the row. Fill data-* attributes with ctxMenu.attr(), not esc(). Destructive items are last and red and always ask confirm() (a menu item that clicks a row button relies on that button's own confirm). The browser's own menu stays on inputs and selected text. R42 checks it. The SAME ctxmenu.js is in confetti-topo; copy it by hand and keep the two identical
  static/confetti-links.js — the header shortcut buttons to the other Confetti projects (the Topo URL from the Settings page, `GET /api/settings/links`); every page has `<span id="confetti-links"></span>` in its header `.status` and loads it; opens in a new tab; the SAME file as in confetti-topo, copy it by hand and keep the two identical (R43)
  static/dashgrid.js  — the dashboard's movable/resizable boxes (main column only; the sidebar stays fixed): drag a `.section[data-box]` of `.main-grid` by its header, drag the corner grip to resize (width snaps to grid columns, height free; only the direction dragged is saved; a box at the right edge is widened by pushing the corner against the window edge), drag and resize scroll the page near its edges and Escape cancels them, "Reset layout" button (placed under the boxes by `.main-col > .dg-bar { order }`), and a "Lock layout" button (`state.locked`) that stops moving, resizing and Reset until "Unlock layout"; saved per browser in `confetti-dashboard-layout` (`<prefix>-<page>-layout`, `page` defaults to `dashboard`; confetti-topo also uses it on its device page). `.page-footer` must stay outside `.main-grid` (the script appends boxes to the end of their container). Default look = every box full row, Recent Changes + Test Detail half each; zebra shading is by `data-box` id. Injects its own CSS. The SAME file is in confetti-topo; copy it by hand and keep the two identical
  agent/              — scripts served to nodes (created at build time)
  bundle/             — node bundle + RELEASE (created at build time)
  services/           — firstboot.initd, confettictl-login-setup.sh (also prints the installed build)
  scripts/            — confettictl-hub-setup.sh, confettictl-changes.sh (console Recent Changes), confettictl-node-install.sh (served as /confettictl-install.sh),
                        confettictl-check-update.sh (started by confettid-hub's start_post; writes /run/confetti-hub-latest)
node/
  confettictl-build-template.sh   — builds the node golden template
  web/probe/          — fixed site the HTTP test fetches and hashes
  web/cgi-bin/confettictl-bw   — node end of the browser bandwidth test
  scripts/            — confettictl-register.sh, confettictl-test-cycle.sh, confettictl-setup.sh, confettictl-node-setup.sh,
                        confettictl-status.sh (console/SSH results viewer),
                        confettictl-trust-hub.sh (hub keys; confettictl-trust-hub)
  services/           — httpd.initd (confettid-httpd), iperf3.initd (confettid-iperf3),
                        smbd.initd (confettid-smbd), smb.conf,
                        smtpd.initd (confettid-smtpd), smtpd.conf, crontab,
                        confettid-httpd.conf, logrotate.conf,
                        firstboot.initd (confettid-firstboot),
                        confettictl-login-setup.sh, confettictl-login-status.sh
  config.sample
docs/BUILD_GUIDE.md
```

## Design Decisions
- Pull-based/cron: each node tests independently and pushes results
- Hub is standalone: collects and displays, never participates
- Shared registry over HTTP: no NFS, exercises the same stack being tested
- Alpine Linux: ~128 MB RAM, fast boot, good package ecosystem
- **Keep code simplistic to avoid over-engineering.** Shell and Flask that a
  network engineer can read at 2am beats a clever abstraction. Prefer the
  plain approach until something concrete forces otherwise; the numbered
  constraints below are the exceptions that earned their complexity.

## Working style
- Keep output minimalistic and use simple English.
- Do not output large code snippets. Point at `file:line` and say what
  changed; the file itself is the record.
- Do not display code changes in output unless asked to.
- Always restart the dev server when a change needs it to take effect (the hub
  reads templates and Python code only at start), and check that the running
  copy serves the change, before telling the user to look at it.

## Non-obvious constraints — do not regress these
These were live bugs that a review caught; each has a comment at the site.

1. **Hostnames must be unique per clone.** `endpoints.hostname` is the PRIMARY
   KEY, so duplicate names make clones overwrite each other and the mesh
   collapses to one entry — which every node then skips as "self". `confettictl-setup.sh`
   sets the hostname (`ct-<group>-<NODE_ID>`, or `ct-<NODE_ID>` with no group; random, stored in the config);
   the template ships as `confetti-template` and its cleanup deletes the config,
   so no two clones share a `NODE_ID`.
2. **Timestamps: the hub stamps `received_at` and filters on that.** Nodes
   send ISO-8601 (`2026-09-09T08:00:00Z`); SQLite's `datetime('now', ...)`
   yields `2026-09-09 18:04:04`. String-comparing them is wrong because `T`
   (0x54) sorts above space (0x20), so any same-day row passes any window.
   `received_at` is stored in SQLite's format; `iso()` converts on the way out
   so browsers parse it as UTC rather than local time.
3. **The SSH test needs one mesh keypair on every node, from the hub.** It runs
   `BatchMode=yes` (key auth only). Nodes installed straight from the hub share
   no template, so the key can't be generated at build time: the hub owns it
   and every node fetches it (`confettictl-trust-hub.sh`). That means a private key served
   over plain HTTP, which is only safe because nodes trust it solely as
   `command="echo ok",no-pty,no-port-forwarding,...` — exactly what the SSH
   test runs. Never install it unrestricted, and never serve the hub's
   management key (`id_hub`) privately.
4. **`confettictl-setup.sh` must not copy scripts onto themselves.** Source and destination
   both resolve to `/usr/local/bin/confetti/` when run in place; `cp` exits 1
   and `set -e` aborts the script. It compares the paths first.
5. **The web server is an OpenRC service (`confettid-httpd`).** Launching busybox
   httpd by hand does not survive a reboot, which silently breaks every HTTP
   test in the mesh.
6. **`confettictl-test-cycle.sh` takes a lock.** Traceroutes can outrun the 60s cron
   interval; overlapping cycles skew every reported timing.
7. **iperf3 serves one client at a time.** Contention is retried once, then
   reported as skipped rather than failed — and a skipped run emits no JSON,
   so the caller must not append it blindly (trailing comma → invalid JSON).
8. **Retention is not optional.** ~100k result rows/day at 5 nodes. The sweep
   runs opportunistically on each `POST /results`; there is no cron on the hub.
9. **Never build `latency_ms` with `printf '%d000'`.** A sub-second test then
   emits `0000`, and JSON forbids leading zeros in numbers. `jq` accepts it
   but Python's parser does not, so the hub rejects the *entire* batch with a
   400 — and on a healthy lab SSH is always sub-second, so nothing would ever
   be recorded. Use arithmetic: `$(( _elapsed * 1000 ))`.
10. **Traceroute is rationed, deliberately.** `mtr -c 5` (fallback `traceroute -q 1`) with `-m 10`, run on
   `TRACEROUTE_INTERVAL` (default 300s) and on demand when HTTP or SSH to a
   target has just failed. At the old settings (3 probes, 15 hops, 2s wait) a
   black-holed path cost 90s per target and, tested serially, overran the 60s
   cycle — the tool slowed down exactly when the lab broke.
11. **`confettictl-register.sh` must not `exit 0` on successful registration.** Self-update
   and the identity-page refresh run after it; an early exit silently skips
   both.
12. **`confettictl-setup.sh` merges into root's crontab, never replaces it.** `crontab
   FILE` overwrites wholesale, and Alpine's crontab carries the run-parts
   entries that drive `/etc/periodic/*` — including the daily logrotate run.
   Replacing it left log rotation installed but never triggered, so the disk
   still filled. It now strips any prior confetti block, appends, and
   reports how many periodic entries survived.
13. **Only `confettictl-test-cycle.sh` auto-updates.** confettictl-register.sh is the updater; a copy
   of it that parses but fails at runtime would stop registration *and*
   disable the mechanism that would repair it, bricking every node at once.
   There is also no non-circular way to verify it. Push confettictl-register.sh changes
   deliberately — the dashboard's push-update, or `confettictl-update` run by
   hand, is that path. **Never put either on cron or trigger it
   automatically** (e.g. on a build mismatch): that would turn it into
   exactly the unattended confettictl-register.sh update this constraint forbids.
14. **Package selection on Alpine is load-bearing** (verified against the
   Alpine package index, not assumed):
   - `iputils-ping`, not `iputils`. The ping binary lives in the subpackage;
     the metapackage also drags in arping, clockdiff and tracepath. It
     installs to `/bin/ping`, the *same path* BusyBox uses, so this is a
     package replacement rather than a PATH-ordering question. The PMTU
     probe needs its `-M do`, which BusyBox ping does not implement —
     `confettictl-build-template.sh` checks this at build time and warns.
   - `openssh-client` is a virtual provided by `openssh-client-default`,
     which installs `/usr/bin/ssh` and already depends on `openssh-keygen`
     (so that needs no separate entry). `confettictl-test-cycle.sh` passes `-o` flags
     that dropbear's `dbclient` rejects, so OpenSSH is required.
   - Never add the `dropbear-ssh` subpackage. It installs its own
     `/usr/bin/ssh` symlink to `dbclient` and collides with
     `openssh-client-default` at that path. Dropbear is no longer installed:
     the server is `openssh-server` + `openssh-sftp-server` (R14, R40).
   - `samba-server` and `samba-client`, not the `samba` metapackage. The
     metapackage drags in winbind and the AD domain-controller machinery;
     `samba-server` depends on neither (`samba-dc` depends on it, not the
     reverse). Same failure mode as `iputils` above, in a new package.
   - `opensmtpd`, never the `opensmtpd-openrc` subpackage. That subpackage's
     service name is bare `smtpd` — as generic and collision-prone as
     `httpd` was — and would let an operator `rc-update add smtpd` by
     accident, bypassing `ENABLE_SMTP` and every safety guard in our own
     `smtpd.conf`. We ship our own `confettid-smtpd` initd instead. `opensmtpd`
     also claims `/usr/sbin/sendmail`/`mailq`/`newaliases`; harmless alone,
     but a hard collision if `postfix`/`ssmtp`/`msmtp` are ever added later.
15. **Agent definitions use `tools:` as a comma-separated string**, not a
   YAML array — `tools: Read, Grep, Bash`. Per the Claude Code subagent
   docs; only `name` and `description` are required. Project-level
   `.claude/agents/` overrides `~/.claude/agents/` on a name collision.
16. **The first-boot service stands down without guestinfo.** `confettictl-setup.sh`
   prompts interactively, so auto-running it with no keys present would block
   the boot forever waiting on input. It checks for `confetti.hub_url` first
   (the group is optional) and redirects to `/dev/null`. The interactive
   counterpart — `confettictl-hub-setup.sh` / `confettictl-node-setup.sh`, invited at login — has its
   own guard: `case "$-" in *i*)` (interactive shell only) plus `[ -t 0 ]`
   (real tty), so it never fires for `ssh host cmd` or scp/rsync's
   non-interactive shell either. Both hooks nest the stamp check inside the
   tty check; same three layers.
17. **The syslog listener is a second writer, so `busy_timeout` is required.**
   It writes to the same SQLite file as the results API from its own thread.
   WAL permits one writer at a time; without a busy timeout on *both*
   connections, a message burst makes a concurrent `POST /results` fail
   outright with "database is locked" — the mesh losing results exactly when
   the lab is noisy enough to be worth watching. Set via
   `HUB_BUSY_TIMEOUT_MS` (default 5000) in `config.py`, applied in
   `get_db()` and in the listener's own connection.
18. **Syslog timestamps are stored in SQLite's format, like everything else.**
   `syslog_server.insert()` must match `app.sqlite_now()`
   (`YYYY-MM-DD HH:MM:SS`), not ISO-8601. It originally wrote the ISO form,
   which is constraint 2 in a new place: `datetime('now', ...)` window queries
   would compare `T` (0x54) against space (0x20) and let any same-day row pass
   any window. `iso()` converts on the way out, as it does for results.
19. **A missing key and an explicit `null` are not the same thing.**
   `r.get("target_ip", "")` returns the default only when the key is *absent*;
   `{"target_ip": null}` yields `None`, which violates the column's `NOT NULL`
   and raises `IntegrityError`. The commit never runs, so **every other row in
   that batch is discarded too** and the node gets a 500 naming none of them —
   constraint 9's whole-batch loss arriving by a different route. `push_results`
   coerces with an explicit None check, not a `.get` default, and rejects a
   non-object body or record with a 400 rather than an AttributeError 500.
20. **The syslog listener must NOT set `allow_reuse_address`.** `SO_REUSEADDR`
   on a UDP socket does not reliably reject a duplicate bind on Linux: two
   sockets that both set it can hold the same port, and the kernel then hands
   each datagram to only one of them. Running `confettictl-run.sh` while the service is up
   would split incoming device messages between two processes writing to two
   databases — a log with silent holes, which is worse than a listener that
   refuses to start. Leaving it off makes the second bind fail with
   `EADDRINUSE`, which is what `start()` is written to expect.
21. **The SMTP probe server must never be able to send mail.** No `relay`
   action anywhere in `smtpd.conf`, no `match ... for any` — these are
   structural guarantees the daemon has no configured path off the host, not
   policy settings. The Alpine package's default config *does* ship a relay
   action, so the `cp -f` that installs our own config in
   `confettictl-build-template.sh` is load-bearing; a build-time `grep` for a `relay`
   action is the safety net if that copy ever silently fails. This isn't
   theoretical: a node may sit behind NAT with a real default route to the
   internet, so "it's an isolated lab" is not a valid defence for this one.
   The probe client never issues `DATA` either, so even a real external
   relay registered as a static target can't have mail sent through it.
22. **The URLs of the other Confetti projects are only link targets: http(s) with a host, validated on write, fetched only by the syslog pull.** The Settings
   page `/config` (not `/settings`: that is the JSON the nodes pull and must not change) keeps the Topo URL (`settings` key
   `url_topo`, `GET|PUT /api/settings/links`); a value that is not http:// or https:// with a host, or has a user:password,
   whitespace or markup characters, is a 400 and changes nothing (all or nothing); an empty value clears. `static/confetti-links.js` (the same
   file as in confetti-topo) turns them into small header buttons that open in a new tab with `noopener`, re-checks http(s)
   and never builds HTML from the URL. The hub connects to one only for the syslog pull (constraint 24), opt-in per server, and never otherwise. Checked by R43 and R43-live.
23. **Syslog is parsed and stored by one shared file, `hub/app/syslog_core.py`, the same in confetti-traffic and confetti-topo.**
    Copy it by hand and keep the two byte-identical, with `dev/samples/syslog_cases.json` (a line in, the fields out; also identical).
    `parse()` never raises and never drops a line (RFC 3164 and Cisco, plus RFC 5424). `insert()` is the only way a row is stored, and it
    never commits. It skips a message when its `(origin, origin_id)` is already stored, or when a copy was pulled from another server within `dedup_s` (`syslog.origin`, `origin_id`,
    `msg_hash`); two copies this server received itself are both kept (a link that flaps twice is two messages). Pulling from another
    server is constraint 24. Checked by R44 and R44-sync.
24. **Syslog may be pulled from the other Confetti servers, opt-in per server, and only their own device messages.** The Settings page (`GET|PUT /api/settings/syslog-pull`,
    `hub/app/syslog_pull.py`, the same file as in confetti-topo, `HUB_SYSLOG_PULL_INTERVAL_S` 15) has a switch per server (`syslog_pull_<name>`, off by default; it needs
    the URL from constraint 22 first). Switching on starts from the other server's newest message, never its history (`syslog_cursor_<name>`; a different URL or an id that goes
    backwards resets it). The request is `GET <url>/api/syslog?after_id=N&origin=local` only, http(s) only, no redirect followed, a server that does not answer with
    `X-Syslog-Max-Id` is refused, every field is length-limited text and `msg_hash` is recomputed here. `origin=local` is what stops a message travelling around a loop; the hub's own
    path-change rows (`pathchange.SOURCE_IP` + `HOST`) are not device syslog and are never served to a puller. Rows go through `syslog_core.insert` (constraint 23). A failed request stores nothing
    and keeps the cursor; one server failing never stops the other. The topo token (`syslog_token_topo`) is write-only: sent in an `Authorization` header, never in a URL, never
    returned by a GET. Checked by R45.

25. **A Shuffle layout pick avoids the last shuffled layout, never just the one on screen.** During a page load the dashboard shows
    the viewer's own saved layout, so avoiding it meant that layout was never picked and the last one could repeat. Only the dashboard
    picks layouts, but every page picks themes, so `shuffleStep` (the same code in all four pages) keeps the last layout as `last`
    through picks made on the other pages. The same fix is in confetti-topo's `static/theme.js`. Checked by R46.
26. **Modern is one server-wide setting, not a browser choice.** `settings` key `ui_base_layout` (`standard` default, or `modern`;
    `GET|PUT /api/settings/base-layout`, anything else is a 400 and changes nothing) reaches the dashboard as `<html data-base-layout>`
    (`app.base_layout`, a context processor). The layout picker lists Standard (key `classic`, renamed from Classic), Retro 95 and
    Terminal: Standard shows the base look, the other two win per browser. `applyLayout` maps `classic` (and an old saved `modern`) to
    the base and `layoutKey()` maps Modern back to `classic`, so `modern` is never saved as a browser choice or shuffled. The same
    change is in confetti-topo (its constraint 62). Checked by R47.
