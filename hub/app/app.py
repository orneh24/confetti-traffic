"""Confetti Traffic hub — collects registrations and test results, serves dashboard."""

import ipaddress
import sqlite3
import os
import hashlib
import shutil
import subprocess
import sys
import re
from datetime import datetime, timezone
from urllib.parse import urlparse

from flask import Flask, request, jsonify, render_template, g, Response, send_file

from . import config
from . import syslog_core
from . import syslog_pull
from . import syslog_server
from . import pathchange
from . import changes
from . import nodemgmt
from . import bandwidth

app = Flask(__name__, template_folder=os.path.join(os.path.dirname(__file__), "..", "templates"),
            static_folder=os.path.join(os.path.dirname(__file__), "..", "static"))


# ---------------------------------------------------------------------------
# Database helpers
# ---------------------------------------------------------------------------

def get_db():
    """Get a database connection for the current request."""
    if "db" not in g:
        g.db = sqlite3.connect(config.DB_PATH)
        g.db.row_factory = sqlite3.Row
        # busy_timeout first: the syslog listener writes to this same file from
        # its own thread, and journal_mode itself can contend. Setting the
        # timeout after it would leave that one statement unprotected.
        g.db.execute("PRAGMA busy_timeout={:d}".format(config.BUSY_TIMEOUT_MS))
        g.db.execute("PRAGMA journal_mode=WAL")
        g.db.execute("PRAGMA foreign_keys=ON")
    return g.db


def connect_db():
    """A plain connection for a background thread (get_db is per request)."""
    db = sqlite3.connect(config.DB_PATH)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA busy_timeout={:d}".format(config.BUSY_TIMEOUT_MS))
    db.execute("PRAGMA journal_mode=WAL")
    return db


def get_setting(db, key):
    """A value from the settings table, or None."""
    row = db.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
    return row[0] if row else None


def set_setting(db, key, value):
    """Upsert one settings row. The caller commits."""
    db.execute(
        "INSERT INTO settings (key, value, updated) VALUES (?, ?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated = excluded.updated",
        (key, value, sqlite_now()))


@app.teardown_appcontext
def close_db(exc):
    db = g.pop("db", None)
    if db is not None:
        db.close()


def init_db():
    """Create tables if they don't exist, and migrate older databases."""
    db = sqlite3.connect(config.DB_PATH)
    db.execute("PRAGMA busy_timeout={:d}".format(config.BUSY_TIMEOUT_MS))
    db.execute("PRAGMA journal_mode=WAL")
    db.executescript("""
        CREATE TABLE IF NOT EXISTS endpoints (
            hostname   TEXT PRIMARY KEY,
            ip         TEXT NOT NULL,
            subnet     TEXT NOT NULL,
            group_name TEXT NOT NULL,
            last_seen  TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS results (
            id              INTEGER PRIMARY KEY AUTOINCREMENT,
            source          TEXT NOT NULL,
            target_hostname TEXT NOT NULL,
            target_ip       TEXT NOT NULL,
            test_type       TEXT NOT NULL,
            success         INTEGER NOT NULL,
            latency_ms      REAL,
            output          TEXT,
            timestamp       TEXT NOT NULL,
            received_at     TEXT NOT NULL DEFAULT ''
        );
        CREATE TABLE IF NOT EXISTS targets (
            name    TEXT PRIMARY KEY,
            ip      TEXT NOT NULL,
            tests   TEXT NOT NULL,
            note    TEXT DEFAULT '',
            added   TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS syslog (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            received_at TEXT NOT NULL,
            source_ip   TEXT NOT NULL,
            host        TEXT,
            facility    INTEGER,
            severity    INTEGER,
            mnemonic    TEXT,
            device_time TEXT,
            message     TEXT,
            raw         TEXT
        );
        CREATE TABLE IF NOT EXISTS settings (
            key     TEXT PRIMARY KEY,
            value   TEXT NOT NULL,
            updated TEXT NOT NULL
        );
        -- Group pairs excluded from the full mesh. Stored sorted
        -- (group_a <= group_b) so a rule covers both directions.
        CREATE TABLE IF NOT EXISTS mesh_rules (
            group_a TEXT NOT NULL,
            group_b TEXT NOT NULL,
            created TEXT NOT NULL,
            PRIMARY KEY (group_a, group_b)
        );
        -- Group set from the dashboard. Applied on the way out of
        -- /endpoints, so it beats what the node registers, and lives apart
        -- from `endpoints` so it survives the node being pruned as stale.
        CREATE TABLE IF NOT EXISTS group_overrides (
            hostname   TEXT PRIMARY KEY,
            group_name TEXT NOT NULL,
            updated    TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS bwtests (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            started_at  TEXT NOT NULL,
            finished_at TEXT,
            kind        TEXT NOT NULL,
            src         TEXT NOT NULL,
            dst         TEXT NOT NULL,
            duration    INTEGER NOT NULL,
            streams     INTEGER NOT NULL,
            state       TEXT NOT NULL,
            fwd_mbps    REAL,
            rev_mbps    REAL,
            msg         TEXT
        );
        -- Latest LLDP neighbors each node reports; replaced wholesale on every
        -- POST /lldp, so a neighbor that went away disappears.
        CREATE TABLE IF NOT EXISTS lldp_neighbors (
            node       TEXT NOT NULL,
            local_port TEXT NOT NULL,
            chassis_id TEXT NOT NULL,
            port_id    TEXT NOT NULL,
            port_descr TEXT NOT NULL,
            sys_name   TEXT NOT NULL,
            sys_descr  TEXT NOT NULL,
            mgmt_ip    TEXT NOT NULL,
            updated    TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_lldp_node ON lldp_neighbors(node);
        CREATE INDEX IF NOT EXISTS idx_results_received ON results(received_at);
        CREATE INDEX IF NOT EXISTS idx_results_source_target ON results(source, target_hostname);
        CREATE INDEX IF NOT EXISTS idx_results_trace ON results(source, target_hostname, test_type, received_at);
        CREATE INDEX IF NOT EXISTS idx_syslog_received ON syslog(received_at);
        CREATE INDEX IF NOT EXISTS idx_syslog_host ON syslog(host);
    """)

    # syslog.origin / origin_id / msg_hash: the same table in traffic and topo.
    syslog_core.migrate(db)

    # Migration for databases created before received_at existed.
    cols = {r[1] for r in db.execute("PRAGMA table_info(results)").fetchall()}
    if "received_at" not in cols:
        db.execute("ALTER TABLE results ADD COLUMN received_at TEXT NOT NULL DEFAULT ''")
        db.execute("UPDATE results SET received_at = timestamp WHERE received_at = ''")
        db.execute("CREATE INDEX IF NOT EXISTS idx_results_received ON results(received_at)")
        db.commit()

    # Migration for the router-scope removal: the endpoints column was
    # `router`, and two tables existed only to poll router SNMP counters.
    ep_cols = {r[1] for r in db.execute("PRAGMA table_info(endpoints)").fetchall()}
    if "router" in ep_cols and "group_name" not in ep_cols:
        db.execute("ALTER TABLE endpoints RENAME COLUMN router TO group_name")
        db.commit()
    db.execute("DROP TABLE IF EXISTS snmp_metrics")
    db.execute("DROP TABLE IF EXISTS snmp_targets")
    db.commit()

    # Node management columns: what build a node runs, whether the hub may
    # SSH in, and the state of the last push-update. All nullable, so a node
    # that doesn't send them still registers.
    ep_cols = {r[1] for r in db.execute("PRAGMA table_info(endpoints)").fetchall()}
    for col in ("build", "managed", "update_state", "update_msg", "update_at"):
        if col not in ep_cols:
            db.execute("ALTER TABLE endpoints ADD COLUMN {} TEXT".format(col))
    # The node's own chrony state, from register. Nullable like the above:
    # older nodes and nodes without chronyc send nothing.
    # The node's first IPv4 default gateway, also from register (confetti-topo draws it).
    for col, kind in (("clock_synced", "TEXT"), ("clock_offset_s", "REAL"), ("gateway", "TEXT")):
        if col not in ep_cols:
            db.execute("ALTER TABLE endpoints ADD COLUMN {} {}".format(col, kind))
    # The push queue lives in memory; anything it held died with the last
    # process, so don't leave those nodes showing "queued" forever.
    db.execute("""UPDATE endpoints SET update_state = 'failed',
                  update_msg = 'interrupted by a hub restart'
                  WHERE update_state IN ('queued', 'running')""")
    # Same for a bandwidth test the last process was running.
    db.execute("""UPDATE bwtests SET state = 'failed', msg = 'interrupted by a hub restart'
                  WHERE state = 'running'""")
    db.commit()

    db.close()


def sqlite_now():
    """UTC timestamp in SQLite's own comparable format: 'YYYY-MM-DD HH:MM:SS'.

    Nodes send ISO-8601 with a 'T' separator and a 'Z' suffix. Comparing
    those against datetime('now', ...) is a string comparison in which 'T'
    (0x54) sorts above ' ' (0x20), so any same-day row passes any window.
    The hub therefore stamps its own receipt time in this format and filters
    on that, which also makes filtering immune to node clock drift.
    """
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def prune_old_results(db):
    """Delete results older than the configured retention window."""
    db.execute(
        "DELETE FROM results WHERE received_at < datetime('now', ? || ' hours')",
        (f"-{config.RESULT_RETENTION_HOURS}",),
    )


def prune_old_syslog(db):
    """Delete syslog rows older than HUB_SYSLOG_RETENTION_HOURS (0 = off).

    The row cap in syslog_server stays the real bound; this only adds an age
    limit. received_at is in SQLite's format (constraint 18), so the
    comparison is valid.
    """
    if config.SYSLOG_RETENTION_HOURS <= 0:
        return
    db.execute(
        "DELETE FROM syslog WHERE received_at < datetime('now', ? || ' hours')",
        (f"-{config.SYSLOG_RETENTION_HOURS}",),
    )


def prune_stale_endpoints(db):
    """Remove endpoints that have not re-registered within the stale window.

    Nodes re-register every 5 minutes, so an endpoint that has been silent
    for hours is gone. Without this, every remaining node keeps testing a dead
    IP forever and the matrix stays red.
    """
    db.execute(
        "DELETE FROM endpoints WHERE last_seen < datetime('now', ? || ' hours')",
        (f"-{config.STALE_ENDPOINT_HOURS}",),
    )
    db.execute("DELETE FROM lldp_neighbors WHERE node NOT IN (SELECT hostname FROM endpoints)")


# ---------------------------------------------------------------------------
# Traceroute path-change detection
#
# A traceroute result already lands in results.output every cycle; nothing
# compared one sample to the next until now. Detection happens here, hub-side,
# inside push_results — logged into the *existing* syslog table (tagged, not a
# new table) so the dashboard's existing ±5 min correlation links work on it
# for free. See pathchange.py for the parsing/diff rules themselves.
#
# A hub-authored syslog row is, honestly, the one row in this table that IS
# trustworthy — and gains no special protection from that: anything on the
# segment can send UDP claiming host=confetti-hub with the matching
# mnemonic, and /api/path-changes would serve it. The tag is a label, not a
# boundary. Blast radius is bounded (a spurious marker + a syslog link; no
# result row is ever altered or lost).
# ---------------------------------------------------------------------------

def _previous_traceroute(db, source, target):
    """The most recent traceroute result stored for this (source, target).

    id DESC breaks ties: every row in one POST /results batch shares the same
    received_at stamp (stamped once per request), so ordering by timestamp
    alone can't order same-batch rows. /api/syslog already breaks ties this
    way for the same reason.
    """
    return db.execute(
        """SELECT output, received_at FROM results
           WHERE source = ? AND target_hostname = ? AND test_type = 'traceroute'
           ORDER BY received_at DESC, id DESC LIMIT 1""",
        (source, target),
    ).fetchone()


def _note_path_change(db, source, target, target_ip, prev_row, cur_output, received):
    """Diff the new traceroute sample against the previous one; log a change.

    Uses the *same* `received` value already computed for this batch (not a
    second sqlite_now() call), so the synthetic row lands dead-centre in the
    dashboard's existing ±5 min pinned window around this sample.
    """
    if prev_row is None:
        return
    prev_hops = pathchange.parse_hops(prev_row["output"])
    cur_hops = pathchange.parse_hops(cur_output)
    detail = pathchange.diff_hops(prev_hops, cur_hops)
    if detail is None:
        return
    message = pathchange.format_message(source, target, target_ip, detail)
    raw = pathchange.format_raw(prev_hops, cur_hops)
    db.execute(
        """INSERT INTO syslog
           (received_at, source_ip, host, facility, severity, mnemonic, device_time, message, raw)
           VALUES (?, ?, ?, ?, ?, ?, NULL, ?, ?)""",
        (received, pathchange.SOURCE_IP, pathchange.HOST, pathchange.FACILITY,
         pathchange.SEVERITY, pathchange.MNEMONIC, message, raw),
    )


# ---------------------------------------------------------------------------
# API endpoints
# ---------------------------------------------------------------------------

@app.route("/register", methods=["POST"])
def register():
    """Register or update a node endpoint."""
    data = request.get_json(force=True)
    required = ("hostname", "ip", "subnet")
    if not isinstance(data, dict) or not all(k in data for k in required):
        return jsonify({"error": "Missing required fields", "required": list(required)}), 400

    # group_name is optional: absent, null or blank all mean "no group" and
    # land in DEFAULT_GROUP. An explicit None check, not .get(k, default),
    # because {"group_name": null} would otherwise reach the NOT NULL column
    # (constraint 19).
    group = data.get("group_name")
    group = str(group).strip() if group is not None else ""
    data["group_name"] = group or config.DEFAULT_GROUP

    # Optional: older nodes don't send these. Stored as text, "true"/"false"
    # for managed; None when absent.
    build = data.get("build")
    build = str(build)[:64] if build is not None else None
    managed = data.get("managed")
    managed = ("true" if managed else "false") if managed is not None else None
    # Clock state: anything but a real bool / number is stored as unknown
    # (None) rather than guessed at — see constraint 19.
    synced = data.get("clock_synced")
    synced = ("true" if synced else "false") if isinstance(synced, bool) else None
    offset = data.get("clock_offset_s")
    offset = float(offset) if isinstance(offset, (int, float)) and not isinstance(offset, bool) else None

    # Gateway: a real IPv4 address or unknown (None); never stored as typed.
    gateway = data.get("gateway")
    try:
        gateway = str(ipaddress.IPv4Address(gateway)) if isinstance(gateway, str) else None
    except ValueError:
        gateway = None

    now = sqlite_now()
    db = get_db()
    db.execute(
        """INSERT INTO endpoints (hostname, ip, subnet, group_name, last_seen, build, managed,
                                  clock_synced, clock_offset_s, gateway)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
           ON CONFLICT(hostname) DO UPDATE SET
               ip=excluded.ip, subnet=excluded.subnet,
               group_name=excluded.group_name, last_seen=excluded.last_seen,
               build=excluded.build, managed=excluded.managed,
               clock_synced=excluded.clock_synced, clock_offset_s=excluded.clock_offset_s,
               gateway=excluded.gateway""",
        (data["hostname"], data["ip"], data["subnet"], data["group_name"], now, build, managed,
         synced, offset, gateway),
    )
    db.commit()
    return jsonify({"status": "ok", "hostname": data["hostname"], "last_seen": iso(now)})


def iso(sqlite_ts):
    """Render a stored 'YYYY-MM-DD HH:MM:SS' UTC value as ISO-8601 with Z.

    Browsers parse a space-separated timestamp as *local* time, which would
    skew the dashboard's staleness display by the viewer's UTC offset.
    """
    return sqlite_ts.replace(" ", "T") + "Z" if sqlite_ts else sqlite_ts


def result_row(r):
    """Render a results row for the API with the hub's own timestamp in ISO.

    `received_at` is stored in SQLite's space-separated format, so it has to
    go through iso() like every other value that leaves the hub. The dashboard
    normalises defensively too (parseTs), but the invariant belongs here —
    /api/results is read directly by other consumers that do not.

    `timestamp` is the client's own record and already ISO-8601, so it is
    passed through untouched.
    """
    d = dict(r)
    d["received_at"] = iso(d["received_at"])
    return d


@app.route("/endpoints", methods=["GET"])
def list_endpoints():
    """Return all registered endpoints, pruning any that have gone stale.

    ?for=<hostname> is the node's own peer list: endpoints whose group pair
    is excluded by a mesh rule are left out. An unknown or missing host gets
    the full list, so every failure mode is the old full mesh.
    """
    db = get_db()
    prune_stale_endpoints(db)
    db.commit()
    # Still a bare array (deployed nodes parse it); the management fields are
    # extra keys per element, which older nodes ignore.
    rows = db.execute(
        """SELECT e.hostname, e.ip, e.subnet,
                  COALESCE(o.group_name, e.group_name) AS group_name,
                  o.group_name IS NOT NULL AS group_overridden,
                  e.group_name AS group_registered, e.last_seen,
                  e.build, e.managed, e.update_state, e.update_msg, e.update_at,
                  e.clock_synced, e.clock_offset_s, e.gateway
           FROM endpoints e LEFT JOIN group_overrides o ON o.hostname = e.hostname
           ORDER BY COALESCE(o.group_name, e.group_name), e.hostname"""
    ).fetchall()
    out = []
    for r in rows:
        d = dict(r)
        d["group_overridden"] = bool(d["group_overridden"])
        d["last_seen"] = iso(d["last_seen"])
        d["update_at"] = iso(d["update_at"])
        d["managed"] = None if d["managed"] is None else d["managed"] == "true"
        d["clock_synced"] = None if d["clock_synced"] is None else d["clock_synced"] == "true"
        out.append(d)

    requester = request.args.get("for")
    own = next((d for d in out if d["hostname"] == requester), None) if requester else None
    if own is not None:
        pairs = excluded_pairs(db)
        if pairs:
            out = [d for d in out if d is own
                   or not is_excluded(pairs, own["group_name"], d["group_name"])]
    return jsonify(out)


@app.route("/endpoints/<hostname>", methods=["DELETE"])
def delete_endpoint(hostname):
    """Remove a stale endpoint."""
    db = get_db()
    cur = db.execute("DELETE FROM endpoints WHERE hostname = ?", (hostname,))
    # A hand-removed node takes its override with it; the stale prune doesn't.
    db.execute("DELETE FROM group_overrides WHERE hostname = ?", (hostname,))
    db.execute("DELETE FROM lldp_neighbors WHERE node = ?", (hostname,))
    db.commit()
    if cur.rowcount == 0:
        return jsonify({"error": "not found"}), 404
    return jsonify({"status": "deleted", "hostname": hostname})


@app.route("/api/nodes/<hostname>/group", methods=["POST"])
def set_node_group(hostname):
    """Set a node's group from the dashboard; an empty group clears it.

    Stored as an override applied by GET /endpoints, so it wins over what
    the node registers every 5 min. Unauthenticated, like mesh rules.
    """
    data = request.get_json(force=True, silent=True)
    if not isinstance(data, dict):
        return jsonify({"error": "JSON object required"}), 400
    group = data.get("group")
    group = group.strip() if isinstance(group, str) else ""
    if len(group) > 64 or any(ord(c) < 32 or ord(c) == 127 for c in group):
        return jsonify({"error": "group must be 1-64 printable characters"}), 400
    db = get_db()
    if not db.execute("SELECT 1 FROM endpoints WHERE hostname = ?", (hostname,)).fetchone():
        return jsonify({"error": "not found"}), 404
    if group:
        db.execute(
            """INSERT INTO group_overrides (hostname, group_name, updated) VALUES (?, ?, ?)
               ON CONFLICT(hostname) DO UPDATE SET group_name=excluded.group_name,
                                                   updated=excluded.updated""",
            (hostname, group, sqlite_now()),
        )
    else:
        db.execute("DELETE FROM group_overrides WHERE hostname = ?", (hostname,))
    db.commit()
    resp = {"status": "ok", "hostname": hostname, "group": group or None}
    if data.get("rename") is True:
        # Also rename the node over SSH. The override above already applies,
        # so a refused rename still leaves the group changed on the dashboard.
        reason = None
        if not group:
            reason = "an empty group cannot name a node"
        elif not re.fullmatch(r"[A-Za-z0-9._-]{1,64}", group):
            reason = "rename needs a group of letters, digits, . _ - only"
        else:
            reason = nodemgmt.eligible(_push_candidates(db, hostname)[0])
            if reason is None:
                nodemgmt.enqueue(db, hostname, group)
        resp["rename"] = "queued" if reason is None else "skipped"
        if reason:
            resp["rename_reason"] = reason
    return jsonify(resp)


@app.route("/results", methods=["POST"])
def push_results():
    """Accept test results from a node.

    Missing and explicitly-null fields are both coerced to empty strings. This
    matters more than it looks: `.get(k, default)` returns the default only
    when the key is *absent*, so a payload carrying `"target_ip": null` used to
    put None into a NOT NULL column, raise IntegrityError, and — because the
    commit never ran — discard every other row in the same batch. That is the
    whole-batch loss of constraint 9 arriving by a different route, and it
    would show as a 500 with no clue which record caused it.
    """
    data = request.get_json(force=True, silent=True)
    if not isinstance(data, dict):
        return jsonify({"error": "Body must be a JSON object"}), 400

    source = data.get("source")
    results_list = data.get("results") or []
    if not source or not results_list:
        return jsonify({"error": "Missing source or results"}), 400
    if not isinstance(results_list, list):
        return jsonify({"error": "results must be a list"}), 400

    def text(record, key, default=""):
        """A NOT NULL column's value: absent, null and non-string all become text."""
        value = record.get(key)
        return default if value is None else str(value)

    received = sqlite_now()
    db = get_db()
    for index, r in enumerate(results_list):
        if not isinstance(r, dict):
            return jsonify({"error": "result must be an object", "index": index}), 400
        latency = r.get("latency_ms")
        if latency is not None and not isinstance(latency, (int, float)):
            # Keep the row rather than reject the batch: a bad latency is worth
            # less than the pass/fail beside it.
            latency = None

        target_hostname = text(r, "target_hostname")
        target_ip = text(r, "target_ip")
        test_type = text(r, "test_type")
        output = text(r, "output")

        # Path-change detection: look up the previous traceroute for this pair
        # on the *same* connection (so an earlier row in this same batch is
        # visible) before inserting the new one. Swallowed on any failure —
        # this is a derived convenience, and a detection bug must never cost
        # a node its results. A mid-transaction exception here doesn't roll
        # back statements already executed, so nothing already written is lost.
        prev_trace = None
        if test_type == "traceroute" and config.PATH_CHANGE_ENABLED:
            try:
                prev_trace = _previous_traceroute(db, str(source), target_hostname)
            except Exception as exc:
                prev_trace = None
                sys.stderr.write("[pathchange] lookup failed: {}\n".format(exc))

        db.execute(
            """INSERT INTO results
               (source, target_hostname, target_ip, test_type, success,
                latency_ms, output, timestamp, received_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                str(source),
                target_hostname,
                target_ip,
                test_type,
                1 if r.get("success") else 0,
                latency,
                output,
                text(r, "timestamp", iso(received)),
                received,
            ),
        )

        if test_type == "traceroute" and config.PATH_CHANGE_ENABLED:
            try:
                _note_path_change(db, str(source), target_hostname, target_ip,
                                   prev_trace, output, received)
            except Exception as exc:
                sys.stderr.write("[pathchange] detection failed: {}\n".format(exc))

    # Opportunistic retention sweep — avoids needing a separate cron job on
    # the hub. One indexed DELETE per push is cheap at this scale.
    prune_old_results(db)
    prune_old_syslog(db)
    db.commit()
    return jsonify({"status": "ok", "accepted": len(results_list)})


@app.route("/api/results", methods=["GET"])
def api_results():
    """Return recent results as JSON. ?minutes=N (default 10)."""
    minutes = request.args.get("minutes", "10")
    try:
        minutes = int(minutes)
    except ValueError:
        minutes = 10
    # A negative value would build '--5 minutes', which SQLite evaluates to
    # NULL — every comparison then fails and the dashboard shows an empty
    # matrix with a 200, indistinguishable from a dead lab.
    minutes = abs(minutes)

    db = get_db()
    rows = db.execute(
        """SELECT source, target_hostname, target_ip, test_type, success,
                  latency_ms, output, timestamp, received_at
           FROM results
           WHERE received_at >= datetime('now', ? || ' minutes')
           ORDER BY received_at DESC""",
        (f"-{minutes}",),
    ).fetchall()
    return jsonify([result_row(r) for r in rows])


@app.route("/api/results/<source>/<target>", methods=["GET"])
def api_results_pair(source, target):
    """Detailed history between two endpoints."""
    db = get_db()
    rows = db.execute(
        """SELECT source, target_hostname, target_ip, test_type, success,
                  latency_ms, output, timestamp, received_at
           FROM results
           WHERE source = ? AND target_hostname = ?
           ORDER BY received_at DESC
           LIMIT 200""",
        (source, target),
    ).fetchall()
    return jsonify([result_row(r) for r in rows])


@app.route("/api/path-changes", methods=["GET"])
def api_path_changes():
    """Detected traceroute path changes, newest first. ?minutes=N (default 10).

    Reads the syslog rows _note_path_change() writes, filtered by the tag
    (host + mnemonic) that marks them as hub-authored rather than
    device-sourced. A dedicated endpoint — rather than the dashboard filtering
    /api/syslog itself — keeps the message format's only reader next to its
    only writer (pathchange.split_message), and keeps dashboard.html consuming
    structured JSON like every other route instead of becoming a second place
    that parses syslog text.

    Same default window as /api/results, so a marker can never outlive the
    cell it annotates.
    """
    minutes = request.args.get("minutes", "10")
    try:
        minutes = int(minutes)
    except ValueError:
        minutes = 10
    minutes = abs(minutes)

    out = path_change_rows(get_db(), minutes)
    for c in out:
        c["received_at"] = iso(c["received_at"])
    return jsonify(out)


def path_change_rows(db, minutes):
    """Path-change notes from the last N minutes, newest first; received_at
    stays in SQLite's format. Shared by /api/path-changes and /api/changes."""
    rows = db.execute(
        """SELECT received_at, message FROM syslog
           WHERE host = ? AND mnemonic = ?
             AND received_at >= datetime('now', ? || ' minutes')
           ORDER BY received_at DESC""",
        (pathchange.HOST, pathchange.MNEMONIC, f"-{minutes}"),
    ).fetchall()

    out = []
    for r in rows:
        parsed = pathchange.split_message(r["message"])
        if not parsed:
            continue
        out.append({
            "source": parsed["source"],
            "target": parsed["target"],
            "received_at": r["received_at"],
            "detail": parsed["detail"],
        })
    return out


@app.route("/api/changes", methods=["GET"])
def api_changes():
    """Recent Changes as the dashboard panel works them out (see changes.py).

    ?minutes=N (default 60), ?limit=N (default 15, max 200). JSON is newest
    first. ?format=text is plain text, oldest first, one line per change, for
    the console script; ?ip=1 shows IP addresses instead of host names (a name
    with no known IP stays as the name). Text answers carry X-Results-Id (the
    newest result id); ?if_id=<that value> gets an empty 304 while nothing new
    has been posted, so the script can poll every couple of seconds for free.
    """
    def num(key, default, top):
        try:
            return min(abs(int(request.args.get(key, default))), top)
        except ValueError:
            return default
    minutes, limit = num("minutes", 60, 1440), num("limit", 15, 200)

    db = get_db()
    # Read first: a post landing during the queries below is seen on the next poll.
    newest = db.execute("SELECT COALESCE(MAX(id), 0) FROM results").fetchone()[0]
    if request.args.get("if_id") == str(newest):
        return Response(status=304, headers={"X-Results-Id": str(newest)})
    rows = db.execute(
        """SELECT source, target_hostname AS target, test_type, success, received_at
           FROM results WHERE received_at >= datetime('now', ? || ' minutes')
           ORDER BY received_at, id""",
        (f"-{minutes}",),
    ).fetchall()
    ends = db.execute(
        """SELECT e.hostname, e.ip, COALESCE(o.group_name, e.group_name) AS group_name
           FROM endpoints e LEFT JOIN group_overrides o ON o.hostname = e.hostname"""
    ).fetchall()
    group_of = {e["hostname"]: e["group_name"] for e in ends}
    ip_of = {e["hostname"]: e["ip"] for e in ends}
    for t in db.execute("SELECT name, ip FROM targets"):
        ip_of.setdefault(t["name"], t["ip"])

    out = changes.compute([dict(r) for r in rows], path_change_rows(db, minutes),
                          group_of, excluded_pairs(db), limit)
    use_ip = request.args.get("ip") in ("1", "true", "yes")

    def shown(name):
        return (ip_of.get(name) or name) if use_ip else name

    if request.args.get("format") == "text":
        lines = ["%sZ  %s -> %s  %s" % (c["received_at"], shown(c["source"]), shown(c["target"]),
                                        changes.text(c)) for c in reversed(out)]
        return Response("".join(l + "\n" for l in lines), mimetype="text/plain",
                        headers={"X-Results-Id": str(newest)})
    for c in out:
        c["text"] = changes.text(c)
        c["source_ip"] = ip_of.get(c["source"], "")
        c["target_ip"] = ip_of.get(c["target"], "")
        c["received_at"] = iso(c["received_at"])
    return jsonify(out)


@app.route("/api/asymmetry", methods=["GET"])
def api_asymmetry():
    """Pairs whose forward and reverse traceroute differ. ?minutes=N (default 60).

    Hub-side only: it compares the latest traceroute each way (see
    pathchange.compare_paths, a hint and not proof) and notes any test that
    passes one way and fails the other (a one-way failure, which a stateful
    device that sees only half a flow produces). One row per pair, a < b.
    """
    try:
        minutes = abs(int(request.args.get("minutes", "60")))
    except ValueError:
        minutes = 60
    db = get_db()
    rows = db.execute(
        """SELECT r.source, r.target_hostname, r.target_ip, r.test_type, r.success, r.output
           FROM results r JOIN (
               SELECT MAX(id) AS mid FROM results
               WHERE received_at >= datetime('now', ? || ' minutes')
               GROUP BY source, target_hostname, test_type) m ON r.id = m.mid""",
        (f"-{minutes}",),
    ).fetchall()
    trace, ok = {}, {}
    for r in rows:
        key = (r["source"], r["target_hostname"])
        if r["test_type"] == "traceroute":
            trace[key] = (r["output"], r["target_ip"])
        ok.setdefault(key, {})[r["test_type"]] = bool(r["success"])
    out = []
    for (a, b) in sorted(set(k for k in list(trace) + list(ok) if k[0] < k[1])):
        fwd, rev = ok.get((a, b), {}), ok.get((b, a), {})
        one_way = sorted(t for t in fwd if t != "traceroute" and t in rev and fwd[t] != rev[t])
        cmp = {"comparable": False, "reason": "no traceroute both ways"}
        if (a, b) in trace and (b, a) in trace:
            cmp = pathchange.compare_paths(trace[(a, b)][0], trace[(a, b)][1],
                                           trace[(b, a)][0], trace[(b, a)][1])
        if cmp.get("asymmetric") or one_way:
            out.append(dict(cmp, a=a, b=b, one_way=one_way))
    return jsonify(out)


# ---------------------------------------------------------------------------
# LLDP neighbors
#
# Each node runs `lldpcli` every few minutes and posts what it sees. The hub
# keeps only the latest set per node (a neighbor that went away must
# disappear), so this is a "which switch port am I on" view, not history. The
# values come from frames anything on the wire can send: data to display,
# never to trust.
# ---------------------------------------------------------------------------

LLDP_FIELDS = ("local_port", "chassis_id", "port_id", "port_descr",
               "sys_name", "sys_descr", "mgmt_ip")
LLDP_MAX_NEIGHBORS = 64


@app.route("/lldp", methods=["POST"])
def push_lldp():
    """Replace one node's neighbor list. An empty list is valid (none seen)."""
    data = request.get_json(force=True, silent=True)
    if not isinstance(data, dict) or not data.get("source")             or not isinstance(data.get("neighbors"), list):
        return jsonify({"error": "source and neighbors list required"}), 400
    rows = []
    for n in data["neighbors"][:LLDP_MAX_NEIGHBORS]:
        if not isinstance(n, dict):
            return jsonify({"error": "each neighbor must be an object"}), 400
        # A missing key and an explicit null are different (constraint 19).
        rows.append([("" if n.get(k) is None else str(n.get(k)))[:512] for k in LLDP_FIELDS])
    db = get_db()
    now = sqlite_now()
    db.execute("DELETE FROM lldp_neighbors WHERE node = ?", (data["source"],))
    db.executemany(
        "INSERT INTO lldp_neighbors (node, local_port, chassis_id, port_id, port_descr,"
        " sys_name, sys_descr, mgmt_ip, updated) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        [[data["source"]] + r + [now] for r in rows],
    )
    db.commit()
    return jsonify({"status": "ok", "neighbors": len(rows)})


@app.route("/api/lldp", methods=["GET"])
def api_lldp():
    """Latest LLDP neighbors of every node, ordered by node and port."""
    rows = get_db().execute(
        "SELECT node, local_port, chassis_id, port_id, port_descr, sys_name,"
        " sys_descr, mgmt_ip, updated FROM lldp_neighbors ORDER BY node, local_port, chassis_id"
    ).fetchall()
    out = []
    for r in rows:
        d = dict(r)
        d["updated"] = iso(d["updated"])
        out.append(d)
    return jsonify(out)


# ---------------------------------------------------------------------------
# Static targets
#
# Beyond the node mesh, a lab usually wants reachability checked against
# fixed addresses that run no agent at all — a gateway, an outside host, a
# device loopback. These live on the hub so they are configured once rather
# than on every node, and each declares which tests apply to it (a loopback
# answers traceroute and a PMTU probe but has no HTTP server).
# ---------------------------------------------------------------------------

VALID_TESTS = ("http", "ssh", "traceroute", "iperf3", "pmtu", "dns", "smb", "loss", "smtp")


@app.route("/targets", methods=["GET"])
def list_targets():
    """Static targets for nodes to include in each cycle."""
    db = get_db()
    rows = db.execute(
        "SELECT name, ip, tests, note FROM targets ORDER BY name"
    ).fetchall()
    out = []
    for r in rows:
        d = dict(r)
        d["tests"] = [t for t in d["tests"].split(",") if t]
        out.append(d)
    return jsonify(out)


@app.route("/targets", methods=["POST"])
def add_target():
    """Add or update a static target."""
    data = request.get_json(force=True)
    name = data.get("name")
    ip = data.get("ip")
    if not name or not ip:
        return jsonify({"error": "name and ip are required"}), 400

    tests = data.get("tests") or ["traceroute", "pmtu"]
    if isinstance(tests, str):
        tests = [t.strip() for t in tests.split(",")]

    unknown = [t for t in tests if t not in VALID_TESTS]
    if unknown:
        return jsonify({"error": "unknown test types",
                        "unknown": unknown,
                        "valid": list(VALID_TESTS)}), 400

    db = get_db()
    db.execute(
        """INSERT INTO targets (name, ip, tests, note, added)
           VALUES (?, ?, ?, ?, ?)
           ON CONFLICT(name) DO UPDATE SET
               ip=excluded.ip, tests=excluded.tests, note=excluded.note""",
        (name, ip, ",".join(tests), data.get("note", ""), sqlite_now()),
    )
    db.commit()
    return jsonify({"status": "ok", "name": name, "tests": tests})


@app.route("/targets/<name>", methods=["DELETE"])
def delete_target(name):
    db = get_db()
    cur = db.execute("DELETE FROM targets WHERE name = ?", (name,))
    db.commit()
    if cur.rowcount == 0:
        return jsonify({"error": "not found"}), 404
    return jsonify({"status": "deleted", "name": name})


# ---------------------------------------------------------------------------
# Mesh-wide settings
#
# Switches for the opt-in tests, set from the dashboard and pulled by every
# node's confettictl-test-cycle.sh. Mesh-wide on purpose: smb/smtp/iperf3 each need a
# server on every peer, so enabling one on only some nodes just paints the
# others red.
#
# Each key is true, false or null. null (never set, or cleared) means the hub
# has no opinion and each node keeps its own /etc/confetti/config value — so
# an existing lab behaves exactly as before until someone flips a switch.
# A separate route rather than a field on /endpoints: that response is a bare
# array every deployed node parses, and changing its shape would break them.
# ---------------------------------------------------------------------------

SETTING_KEYS = ("enable_smb", "enable_smtp", "enable_iperf")


def read_settings(db):
    out = dict.fromkeys(SETTING_KEYS)
    for key, value in db.execute("SELECT key, value FROM settings").fetchall():
        if key in out:
            out[key] = value == "true"
    return out


@app.route("/settings", methods=["GET"])
def get_settings():
    return jsonify(read_settings(get_db()))


@app.route("/settings", methods=["POST"])
def update_settings():
    """Partial update: only keys present in the body change; null clears one."""
    data = request.get_json(force=True, silent=True)
    if not isinstance(data, dict) or not data:
        return jsonify({"error": "Body must be a non-empty JSON object"}), 400
    unknown = [k for k in data if k not in SETTING_KEYS]
    if unknown:
        return jsonify({"error": "unknown settings", "unknown": unknown,
                        "valid": list(SETTING_KEYS)}), 400
    # bool only: "false" as a string or 0 would otherwise read as a value the
    # caller didn't mean, and this switches servers on and off on every node.
    bad = [k for k, v in data.items() if v is not None and not isinstance(v, bool)]
    if bad:
        return jsonify({"error": "values must be true, false or null", "invalid": bad}), 400

    db = get_db()
    now = sqlite_now()
    for key, value in data.items():
        if value is None:
            db.execute("DELETE FROM settings WHERE key = ?", (key,))
        else:
            db.execute(
                """INSERT INTO settings (key, value, updated) VALUES (?, ?, ?)
                   ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated=excluded.updated""",
                (key, "true" if value else "false", now),
            )
    db.commit()
    return jsonify(read_settings(db))


# ---------------------------------------------------------------------------
# Mesh rules: group pairs excluded from the full mesh. No rules = full mesh.
# Applied hub-side through GET /endpoints?for=<hostname>, so the node only
# changes one URL and an old node or old hub simply keeps the full mesh.
# ---------------------------------------------------------------------------

MAX_GROUP_LEN = 64


def excluded_pairs(db):
    return {(a, b) for a, b in db.execute("SELECT group_a, group_b FROM mesh_rules")}


def is_excluded(pairs, g1, g2):
    return tuple(sorted((g1 or "", g2 or ""))) in pairs


def _rule_pair(a, b):
    """Validated, sorted pair, or None. Names are plain strings, 1-64 chars."""
    if not isinstance(a, str) or not isinstance(b, str):
        return None
    a, b = a.strip(), b.strip()
    if not a or not b or len(a) > MAX_GROUP_LEN or len(b) > MAX_GROUP_LEN:
        return None
    return tuple(sorted((a, b)))


def read_mesh_rules(db):
    rows = db.execute("SELECT group_a, group_b, created FROM mesh_rules "
                      "ORDER BY group_a, group_b").fetchall()
    return [{"group_a": r[0], "group_b": r[1], "created": iso(r[2])} for r in rows]


@app.route("/mesh-rules", methods=["GET"])
def get_mesh_rules():
    return jsonify(read_mesh_rules(get_db()))


@app.route("/mesh-rules", methods=["POST"])
def add_mesh_rule():
    data = request.get_json(force=True, silent=True)
    if not isinstance(data, dict):
        return jsonify({"error": "Body must be a JSON object"}), 400
    pair = _rule_pair(data.get("group_a"), data.get("group_b"))
    if pair is None:
        return jsonify({"error": "group_a and group_b must be non-empty strings "
                                 "of at most {} characters".format(MAX_GROUP_LEN)}), 400
    db = get_db()
    db.execute("INSERT OR IGNORE INTO mesh_rules (group_a, group_b, created) VALUES (?, ?, ?)",
               (pair[0], pair[1], sqlite_now()))
    db.commit()
    return jsonify(read_mesh_rules(db))


@app.route("/mesh-rules", methods=["DELETE"])
def delete_mesh_rule():
    # Query parameters, not path segments: a group label may contain "/".
    pair = _rule_pair(request.args.get("a"), request.args.get("b"))
    if pair is None:
        return jsonify({"error": "a and b query parameters are required"}), 400
    db = get_db()
    cur = db.execute("DELETE FROM mesh_rules WHERE group_a = ? AND group_b = ?", pair)
    db.commit()
    if cur.rowcount == 0:
        return jsonify({"error": "no such rule"}), 404
    return jsonify(read_mesh_rules(db))


# ---------------------------------------------------------------------------
# Syslog
#
# The receiver itself is syslog_server.py, started by serve.py in a daemon
# thread. These routes only read what it stored. Correlation is the point:
# a failing pair in the matrix means much more next to what the network
# devices between the nodes logged in that minute.
#
# Rows here are attacker-controlled in the sense that anything on the segment
# can send UDP/514 with no authentication — so they are rendered as text by
# the page and never interpreted. Treat the content as data.
# ---------------------------------------------------------------------------

SYSLOG_MAX_LIMIT = 2000


def sqlite_ts_arg(value):
    """Normalise an ISO-8601 or SQLite timestamp argument for comparison.

    Everything in this database is stored in SQLite's 'YYYY-MM-DD HH:MM:SS'
    form so that datetime() comparisons work (see sqlite_now). A caller — or a
    dashboard drill-down link — may hand us the ISO form we emit, so accept
    both and normalise inward rather than string-comparing mixed formats,
    which is the trap described in sqlite_now's docstring.

    Returns None for anything that is not a timestamp, so the caller drops the
    bound rather than comparing against garbage. A numeric UTC offset is
    *converted*, never truncated: chopping "+02:00" off the end would shift the
    window silently by the offset, which is the mixed-format bug this exists to
    prevent.
    """
    if not value:
        return None
    v = value.strip()
    if v.endswith("Z"):
        v = v[:-1]
    try:
        parsed = datetime.fromisoformat(v.replace(" ", "T"))
    except ValueError:
        return None
    if parsed.tzinfo is not None:
        parsed = parsed.astimezone(timezone.utc).replace(tzinfo=None)
    return parsed.strftime("%Y-%m-%d %H:%M:%S")


def like_arg(value):
    r"""Wrap a substring search for LIKE, escaping its wildcards.

    Without this a search for "100%" or "GigabitEthernet0_1" silently matches
    far more than the user typed.
    """
    escaped = value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return "%{}%".format(escaped)


SYSLOG_PULL_LIMIT = 500


def syslog_row(r, pulling):
    """Render a syslog row, with received_at in ISO-8601 like every other route."""
    d = dict(r)
    d["received_at"] = iso(d["received_at"])
    if not pulling:
        d.pop("raw", None)
        d.pop("msg_hash", None)
    return d


@app.route("/api/syslog", methods=["GET"])
def api_syslog():
    """Stored syslog messages, newest first.

    ?minutes=N (default 60), or ?from=&to= for a pinned window — from/to win
    when either is present, because a pinned window is an explicit request and
    should not be silently widened by a default. Also ?host= (matches the
    parsed hostname or the source IP), ?severity=N, ?q= substring, ?limit=N.

    For another Confetti server pulling this one: ?after_id=N returns rows with id > N, oldest
    first, at most 500, each with raw and msg_hash, and ignores the time window. ?origin=local
    returns only messages this server received itself, so a pulled row is never passed on. A
    pull never carries the hub's own path-change rows: they are not device syslog.
    """
    args = request.args
    where = []
    params = []

    after_id = None
    if args.get("after_id") not in (None, ""):
        try:
            after_id = max(0, int(args["after_id"]))
        except ValueError:
            return jsonify({"error": "after_id must be a number"}), 400
        where.append("id > ?")
        params.append(after_id)
        where.append("NOT (source_ip = ? AND host = ?)")
        params.extend([pathchange.SOURCE_IP, pathchange.HOST])
    else:
        frm = sqlite_ts_arg(args.get("from"))
        to = sqlite_ts_arg(args.get("to"))
        if frm or to:
            if frm:
                where.append("received_at >= ?")
                params.append(frm)
            if to:
                where.append("received_at <= ?")
                params.append(to)
        else:
            try:
                minutes = int(args.get("minutes", "60"))
            except ValueError:
                minutes = 60
            where.append("received_at >= datetime('now', ? || ' minutes')")
            params.append("-{:d}".format(abs(minutes)))

    if args.get("origin"):
        where.append("origin = ?")
        params.append(args["origin"])

    host = args.get("host")
    if host:
        # A device that never sent a parseable hostname is only addressable by
        # its source IP, and the page offers both in one dropdown.
        where.append("(host = ? OR source_ip = ?)")
        params.extend([host, host])

    severity = args.get("severity")
    if severity not in (None, "", "all"):
        try:
            level = int(severity)
        except ValueError:
            level = None
        # Parse before building the clause: appending the SQL first and then
        # failing to append its parameter leaves a placeholder with nothing to
        # bind, which is a 500 rather than the ignored-filter this intends.
        if level is not None:
            # Lower is more severe, so a chosen level means "this bad or worse"
            # — matching how the same filter reads on a network device. NULL
            # rows are kept: a line the parser could not read has no severity, and
            # dropping it here would hide exactly the line the parser is
            # written never to discard.
            where.append("(severity <= ? OR severity IS NULL)")
            params.append(level)

    q = args.get("q")
    if q:
        where.append("(message LIKE ? ESCAPE '\\' OR mnemonic LIKE ? ESCAPE '\\' "
                     "OR raw LIKE ? ESCAPE '\\')")
        params.extend([like_arg(q)] * 3)

    cap = SYSLOG_PULL_LIMIT if after_id is not None else SYSLOG_MAX_LIMIT
    try:
        limit = int(args.get("limit", cap))
    except ValueError:
        limit = cap
    limit = max(1, min(limit, cap))

    sql = """SELECT id, received_at, source_ip, host, facility, severity,
                    mnemonic, device_time, message, origin, raw, msg_hash
             FROM syslog"""
    if where:
        sql += " WHERE " + " AND ".join(where)
    # id breaks ties: received_at has one-second resolution and a device can
    # emit a whole interface flap inside one second, which must stay in order.
    if after_id is not None:
        sql += " ORDER BY id ASC LIMIT ?"
    else:
        sql += " ORDER BY received_at DESC, id DESC LIMIT ?"
    params.append(limit)

    db = get_db()
    rows = db.execute(sql, params).fetchall()
    resp = jsonify([syslog_row(r, after_id is not None) for r in rows])
    # A server pulling from this one reads this to notice that this database was reset.
    resp.headers["X-Syslog-Max-Id"] = str(db.execute("SELECT COALESCE(MAX(id), 0) FROM syslog").fetchone()[0])
    return resp


@app.route("/api/syslog/sources", methods=["GET"])
def api_syslog_sources():
    """Distinct senders with message counts, for the page's filter dropdown.

    Falls back to source_ip where nothing parseable was sent, so a device is
    always selectable by something.

    Bounded to a window (?minutes=, default 1440) so it stays an indexed range
    rather than a full scan of the row cap on every page load. A sender silent
    for longer than the window is not a filter anyone needs offered.
    """
    try:
        minutes = abs(int(request.args.get("minutes", "1440")))
    except ValueError:
        minutes = 1440

    db = get_db()
    rows = db.execute(
        """SELECT COALESCE(NULLIF(host, ''), source_ip) AS name, COUNT(*) AS count
           FROM syslog
           WHERE received_at >= datetime('now', ? || ' minutes')
           GROUP BY name
           ORDER BY count DESC, name""",
        ("-{:d}".format(minutes),),
    ).fetchall()
    return jsonify([dict(r) for r in rows])


@app.route("/syslog")
def syslog_page():
    """Serve the syslog viewer."""
    return render_template("syslog.html")


@app.route("/timeline")
def timeline_page():
    """Serve the timeline page (incidents and replay, built client-side
    from the existing /api endpoints)."""
    return render_template("timeline.html")


@app.route("/config")
def config_page():
    """Serve the Settings page (URLs of the other Confetti projects). Not /settings: that is the JSON the nodes pull."""
    return render_template("config.html")


# The layout every browser starts with, Standard or Modern (Settings page). Retro 95 and Terminal are still a per-browser
# choice in the dashboard's header and win over it. Reaches the page as <html data-base-layout> so the first paint is right.
BASE_LAYOUT_KEY = "ui_base_layout"
BASE_LAYOUTS = ("standard", "modern")


def base_layout(db):
    try:
        v = get_setting(db, BASE_LAYOUT_KEY)
    except Exception:
        return "standard"          # a page must never break on this
    return v if v in BASE_LAYOUTS else "standard"


@app.context_processor
def _base_layout():
    return {"base_layout": base_layout(get_db())}


@app.route("/api/settings/base-layout", methods=["GET"])
def api_get_base_layout():
    return jsonify({"layout": base_layout(get_db()), "choices": list(BASE_LAYOUTS)})


@app.route("/api/settings/base-layout", methods=["PUT"])
def api_put_base_layout():
    """Body {"layout": "standard"|"modern"}; anything else is a 400 and changes nothing."""
    data = request.get_json(force=True, silent=True)
    v = data.get("layout") if isinstance(data, dict) else None
    if v not in BASE_LAYOUTS:
        return jsonify({"error": "layout must be one of: " + ", ".join(BASE_LAYOUTS)}), 400
    db = get_db()
    set_setting(db, BASE_LAYOUT_KEY, v)
    db.commit()
    return jsonify({"layout": v, "choices": list(BASE_LAYOUTS)})


# The other Confetti projects: a header shortcut each (static/confetti-links.js). Only a link target in the browser,
# the hub fetches one only for the syslog pull (syslog_pull.py), opt-in. This app keeps the other one, so there is no url_traffic here.
LINK_KEYS = {"topo": "url_topo"}


def clean_link(value):
    """A link target for the header shortcut. Returns the URL without a trailing slash, "" for "clear", or raises
    ValueError with the reason: http or https with a host, no user:password, no whitespace or markup characters."""
    if not isinstance(value, str):
        raise ValueError("must be text")
    value = value.strip()
    if not value:
        return ""
    if len(value) > 200 or any(c.isspace() or c in "<>\"'\\" for c in value):
        raise ValueError("not a URL")
    try:
        u = urlparse(value)
        u.port
    except ValueError:
        raise ValueError("not a URL")
    if u.scheme not in ("http", "https") or not u.hostname:
        raise ValueError("must start with http:// or https:// and have a host name")
    if u.username or u.password:
        raise ValueError("must not contain a user name or password")
    return value.rstrip("/")


def links_state(db):
    state = {}
    for field, key in LINK_KEYS.items():
        row = db.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
        state[field] = (row[0] or "") if row else ""
    return state


@app.route("/api/settings/links", methods=["GET"])
def api_get_links():
    """URLs of the other Confetti projects, "" when not set. Not secrets."""
    return jsonify(links_state(get_db()))


@app.route("/api/settings/links", methods=["PUT"])
def api_put_links():
    """Partial update: body {"topo": url}; "" clears it. All or nothing: a bad value changes nothing."""
    data = request.get_json(force=True, silent=True)
    if not isinstance(data, dict):
        return jsonify({"error": "Body must be a JSON object"}), 400
    fields = [k for k in LINK_KEYS if k in data]
    if not fields:
        return jsonify({"error": "no fields in body", "fields": list(LINK_KEYS)}), 400
    clean = {}
    for k in fields:
        try:
            clean[k] = clean_link(data[k])
        except ValueError as e:
            return jsonify({"error": "%s: %s" % (k, e)}), 400
    db = get_db()
    now = sqlite_now()
    for k, url in clean.items():
        if url != (get_setting(db, LINK_KEYS[k]) or ""):
            db.execute("DELETE FROM settings WHERE key = ?", ("syslog_cursor_" + k,))   # start from now again
        if url:
            db.execute(
                "INSERT INTO settings (key, value, updated) VALUES (?, ?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated = excluded.updated",
                (LINK_KEYS[k], url, now),
            )
        else:
            db.execute("DELETE FROM settings WHERE key = ?", (LINK_KEYS[k],))
    db.commit()
    return jsonify(links_state(db))


# Pull syslog from the other Confetti servers (syslog_pull.py, constraint 24). Off per server until switched on; a server
# needs its URL set above first. A topo token is only needed if confetti-topo has TOPO_AUTH_TOKEN set; it is write-only.
def clean_token(value):
    if not isinstance(value, str) or len(value) > 200 or any(c.isspace() or ord(c) < 32 for c in value):
        raise ValueError("not a usable token")
    return value


def syslog_pull_state(db):
    servers = {}
    for name in LINK_KEYS:
        st = syslog_pull.status.get(name, {})
        cursor = get_setting(db, "syslog_cursor_" + name)
        servers[name] = {
            "url": get_setting(db, LINK_KEYS[name]) or "",
            "pull": get_setting(db, "syslog_pull_" + name) == "1",
            "cursor": int(cursor) if cursor and cursor.isdigit() else None,
            "token_set": bool(get_setting(db, "syslog_token_" + name)),
            "last_ok": st.get("last_ok", ""), "last_error": st.get("last_error", ""), "stored": st.get("stored", 0),
        }
    return {"servers": servers, "running": syslog_pull.is_running(), "interval_s": config.SYSLOG_PULL_INTERVAL_S}


@app.route("/api/settings/syslog-pull", methods=["GET"])
def api_get_syslog_pull():
    """Per other server: its URL, whether pulling is on, the cursor and the last result. Never a token."""
    return jsonify(syslog_pull_state(get_db()))


@app.route("/api/settings/syslog-pull", methods=["PUT"])
def api_put_syslog_pull():
    """Body {"topo": {"pull": true, "token": "..."}}; optional, "token": "" clears.
    All or nothing. Switching a server on needs its URL set (Settings > other projects) and starts from its newest
    message; switching it off forgets the cursor."""
    data = request.get_json(force=True, silent=True)
    if not isinstance(data, dict) or not data:
        return jsonify({"error": "Body must be a JSON object like {\"topo\": {\"pull\": true}}"}), 400
    db = get_db()
    for name, body in data.items():
        if name not in LINK_KEYS:
            return jsonify({"error": "unknown server %r" % name, "servers": list(LINK_KEYS)}), 400
        if not isinstance(body, dict) or not body or not set(body) <= {"pull", "token"}:
            return jsonify({"error": "%s: body must have pull (true or false) and/or token" % name}), 400
        if "pull" in body and not isinstance(body["pull"], bool):
            return jsonify({"error": "%s: pull must be true or false" % name}), 400
        if "token" in body:
            if name != "topo":
                return jsonify({"error": "%s has no access token" % name}), 400
            try:
                clean_token(body["token"])
            except ValueError as e:
                return jsonify({"error": "%s: %s" % (name, e)}), 400
        if body.get("pull") and not get_setting(db, LINK_KEYS[name]):
            return jsonify({"error": "%s: set its URL first" % name}), 400
    for name, body in data.items():
        if "token" in body:
            if body["token"]:
                set_setting(db, "syslog_token_" + name, body["token"])
            else:
                db.execute("DELETE FROM settings WHERE key = ?", ("syslog_token_" + name,))
        if body.get("pull") is True:
            if get_setting(db, "syslog_pull_" + name) != "1":
                set_setting(db, "syslog_pull_" + name, "1")
        elif body.get("pull") is False:
            db.execute("DELETE FROM settings WHERE key IN (?, ?)", ("syslog_pull_" + name, "syslog_cursor_" + name))
    db.commit()
    return jsonify(syslog_pull_state(db))


# ---------------------------------------------------------------------------
# Hub clock
#
# The hub stamps received_at on everything and the syslog page pins windows
# around it, so every correlation on that page is only as good as this clock.
# A ±5 min window around a test failure means nothing if the hub's own idea of
# "now" has drifted — so the state is shown in the header rather than buried.
# ---------------------------------------------------------------------------

CHRONY_TIMEOUT_S = 3
# chrony's local reference ID: it is disciplining nothing and serving its own
# clock (the `local stratum 10` fallback), which looks synchronised but is not
# traceable to real time.
LOCAL_REFID_PREFIX = "7F7F"


def parse_chrony_tracking(text):
    """Parse `chronyc tracking` output into the shape the syslog header wants.

    Returns None if the output does not look like tracking output at all,
    rather than a half-filled dict that would render as a confident wrong
    answer.
    """
    fields = {}
    for line in text.splitlines():
        key, sep, value = line.partition(":")
        if sep:
            fields[key.strip().lower()] = value.strip()

    if "stratum" not in fields and "reference id" not in fields:
        return None

    try:
        stratum = int(fields.get("stratum", ""))
    except ValueError:
        stratum = None

    # "0.000000012 seconds fast of NTP time" — fast is ahead, slow is behind.
    offset = None
    system_time = fields.get("system time", "")
    parts = system_time.split()
    if parts:
        try:
            offset = float(parts[0])
            if "slow" in system_time:
                offset = -offset
        except ValueError:
            offset = None

    refid = fields.get("reference id", "")
    source = None
    if "(" in refid and ")" in refid:
        source = refid[refid.index("(") + 1:refid.rindex(")")].strip() or None
    if not source:
        source = refid.split()[0] if refid.split() else None

    return {
        "stratum": stratum,
        "system_offset_s": offset,
        # "Normal" is the only leap status that means disciplined; "Not
        # synchronised" is what an isolated lab hub reports.
        "synced": fields.get("leap status", "").lower() == "normal",
        "local_only": refid.upper().startswith(LOCAL_REFID_PREFIX),
        "source": source,
    }


@app.route("/api/time", methods=["GET"])
def api_time():
    """The hub's clock, and whether chrony has it disciplined.

    Never 500s and never blocks the page: every failure mode — no chronyc, no
    daemon, a hung query — returns 200 with `chrony: null` and a reason, and
    the header renders that as a warning rather than losing the whole page.
    """
    out = {"utc": iso(sqlite_now()), "chrony": None}

    if shutil.which("chronyc") is None:
        out["reason"] = "chronyc not installed"
        return jsonify(out)

    try:
        proc = subprocess.run(
            ["chronyc", "-n", "tracking"],
            capture_output=True, text=True, timeout=CHRONY_TIMEOUT_S,
        )
    except subprocess.TimeoutExpired:
        out["reason"] = "chronyc timed out"
        return jsonify(out)
    except OSError as exc:
        out["reason"] = "chronyc failed: {}".format(exc.__class__.__name__)
        return jsonify(out)

    if proc.returncode != 0:
        # chronyd down, or the socket is not readable by this user.
        out["reason"] = (proc.stderr or proc.stdout or "chronyd not responding").strip()[:120]
        return jsonify(out)

    tracking = parse_chrony_tracking(proc.stdout)
    if tracking is None:
        out["reason"] = "unrecognised chronyc output"
        return jsonify(out)

    out["chrony"] = tracking
    return jsonify(out)


# ---------------------------------------------------------------------------
# Hub self-health
#
# The hub is infrastructure, not a test participant, but it can still fail
# quietly: a full disk stops both the sweep and the syslog cap from helping,
# and a dead service (chronyd, sshd, the syslog listener) degrades
# correlation or access without ever showing up in the matrix. This is a
# separate concern from /api/time, which is specifically about clock
# discipline for syslog pinning; this endpoint is the general "is the box
# itself OK" check.
#
# Same failure-tolerance rule as /api/time: never 500. Each metric and each
# service check is independently guarded, so one missing binary or unreadable
# /proc file degrades that one field to null/"unknown" rather than blanking
# the whole response — this is meant to be useful on a flaky node, not just a
# healthy one, and it is routinely run on non-Alpine dev boxes where
# rc-service does not exist at all.
# ---------------------------------------------------------------------------

def _service_status(name):
    """Query one OpenRC service via `rc-service <name> status`.

    Returns {"status": "up"|"down"|None, "detail": str}. None status means the
    check itself could not be performed (no rc-service binary, timeout,
    unexpected error) — that is different from a service that responded and
    is stopped, so the two are not folded together.
    """
    if shutil.which("rc-service") is None:
        return {"status": None, "detail": "rc-service not installed"}
    try:
        proc = subprocess.run(
            ["rc-service", name, "status"],
            capture_output=True, text=True, timeout=config.HEALTH_SERVICE_TIMEOUT_S,
        )
    except subprocess.TimeoutExpired:
        return {"status": None, "detail": "rc-service timed out"}
    except OSError as exc:
        return {"status": None, "detail": "rc-service failed: {}".format(exc.__class__.__name__)}

    out = (proc.stdout or proc.stderr or "").strip()
    # OpenRC's `status` exits 0 for started, non-zero for stopped/crashed —
    # same shape as chronyc's returncode check in api_time.
    if proc.returncode == 0:
        return {"status": "up", "detail": out[:120] or "started"}
    return {"status": "down", "detail": out[:120] or "not running"}


def _load_avg():
    try:
        one, five, fifteen = os.getloadavg()
        return {"1m": one, "5m": five, "15m": fifteen}
    except (OSError, AttributeError):
        # AttributeError: not available on Windows, which is where this is
        # routinely exercised in development.
        return None


def _memory_info():
    """Parse /proc/meminfo rather than shelling out to `free`.

    MemAvailable (not MemFree) is what accounts for reclaimable cache, so it
    is the number that matches what an operator means by "how much is free".
    """
    try:
        fields = {}
        with open("/proc/meminfo", "r") as fh:
            for line in fh:
                key, _, rest = line.partition(":")
                rest = rest.strip()
                if rest.endswith("kB"):
                    rest = rest[:-2].strip()
                try:
                    fields[key] = int(rest)
                except ValueError:
                    pass
        total = fields.get("MemTotal")
        available = fields.get("MemAvailable")
        if total is None or available is None:
            return None
        used = total - available
        pct = round(used / total * 100, 1) if total else None
        return {
            "total_kb": total,
            "available_kb": available,
            "used_kb": used,
            "used_pct": pct,
        }
    except OSError:
        return None


def _disk_info():
    """Usage of the filesystem holding the SQLite DB.

    The DB and the syslog table both grow (retention sweep and row cap are
    both about bounding this), so this is the filesystem an operator actually
    cares about, not the root filesystem in general.
    """
    try:
        directory = os.path.dirname(os.path.abspath(config.DB_PATH)) or "."
        usage = shutil.disk_usage(directory)
        pct = round(usage.used / usage.total * 100, 1) if usage.total else None
        return {
            "path": directory,
            "total_bytes": usage.total,
            "used_bytes": usage.used,
            "free_bytes": usage.free,
            "used_pct": pct,
        }
    except OSError:
        return None


def _uptime_s():
    try:
        with open("/proc/uptime", "r") as fh:
            return float(fh.read().split()[0])
    except (OSError, ValueError, IndexError):
        return None


@app.route("/api/health", methods=["GET"])
def api_health():
    """Hub self-health: services, load, memory, disk, uptime.

    Always 200, matching /api/time — a health check that itself 500s on a
    flaky node would defeat the point. Every field degrades independently.
    """
    services = {}
    for name in config.HEALTH_SERVICES:
        try:
            services[name] = _service_status(name)
        except Exception as exc:  # belt and braces: one bad service must not blank the rest
            services[name] = {"status": None, "detail": "check failed: {}".format(exc.__class__.__name__)}

    return jsonify({
        "checked_at": iso(sqlite_now()),
        "services": services,
        "syslog_listening": syslog_server.is_listening(),
        "load_avg": _load_avg(),
        "memory": _memory_info(),
        "disk": _disk_info(),
        "uptime_s": _uptime_s(),
        "build": _health_build(),
    })


def _health_build():
    # The bundle's RELEASE is rewritten on every hub build and update, so
    # it is the hub's own commit too. None when it can't be read.
    try:
        return bundle_commit()
    except Exception:
        return None


# ---------------------------------------------------------------------------
# Agent distribution
#
# The hub is the single place agent scripts are edited; nodes pull updates
# on their 5-minute registration run. Checksums are published so a node can
# verify a download before trusting it — see confettictl-register.sh, which additionally
# syntax-checks and keeps a known-good copy before swapping anything in.
# ---------------------------------------------------------------------------

AGENT_DIR = os.path.join(os.path.dirname(__file__), "..", "agent")
AGENT_SCRIPTS = ("confettictl-test-cycle.sh", "confettictl-register.sh")


def _agent_path(name):
    """Resolve an agent script path, refusing anything outside AGENT_DIR."""
    if name not in AGENT_SCRIPTS:
        return None
    path = os.path.abspath(os.path.join(AGENT_DIR, name))
    if not path.startswith(os.path.abspath(AGENT_DIR) + os.sep):
        return None
    return path if os.path.isfile(path) else None


@app.route("/agent/manifest", methods=["GET"])
def agent_manifest():
    """Checksums and sizes for the agent scripts the hub is serving."""
    scripts = {}
    for name in AGENT_SCRIPTS:
        path = _agent_path(name)
        if not path:
            continue
        with open(path, "rb") as fh:
            body = fh.read()
        scripts[name] = {
            "sha256": hashlib.sha256(body).hexdigest(),
            "size": len(body),
        }
    return jsonify({"scripts": scripts})


@app.route("/agent/<name>", methods=["GET"])
def agent_script(name):
    """Serve one agent script as plain text."""
    path = _agent_path(name)
    if not path:
        return jsonify({"error": "not found"}), 404
    with open(path, "r") as fh:
        return Response(fh.read(), mimetype="text/plain")


# ---------------------------------------------------------------------------
# Node management
#
# Everything a node needs from its hub: the node bundle (install and
# update), the build it carries, and the two SSH public keys plus the mesh
# private key. Served over plain HTTP like everything else here; see
# node/scripts/confettictl-trust-hub.sh for why each key is safe to fetch that way.
# ---------------------------------------------------------------------------

def _hub_file(directory, name):
    path = os.path.join(directory, name)
    return path if os.path.isfile(path) else None


def _text_file(path):
    if not path:
        return jsonify({"error": "not found"}), 404
    with open(path, "r") as fh:
        return Response(fh.read(), mimetype="text/plain")


def bundle_commit():
    path = _hub_file(config.BUNDLE_DIR, "RELEASE")
    if not path:
        return None
    with open(path, "r") as fh:
        for line in fh:
            if line.startswith("commit="):
                return line.strip()[len("commit="):] or None
    return None


@app.route("/node/bundle.tar.gz", methods=["GET"])
def node_bundle():
    path = _hub_file(config.BUNDLE_DIR, "confetti-node.tar.gz")
    if not path:
        return jsonify({"error": "no node bundle on this hub"}), 404
    return send_file(os.path.abspath(path), mimetype="application/gzip")


@app.route("/node/release", methods=["GET"])
def node_release():
    """The build nodes get from this hub; the dashboard flags nodes that differ."""
    return jsonify({"commit": bundle_commit()})


@app.route("/node/hub-key.pub", methods=["GET"])
def node_hub_key():
    return _text_file(_hub_file(config.KEY_DIR, "id_hub.pub"))


@app.route("/node/mesh-key.pub", methods=["GET"])
def node_mesh_key_pub():
    return _text_file(_hub_file(config.KEY_DIR, "id_confetti.pub"))


@app.route("/node/mesh-key", methods=["GET"])
def node_mesh_key():
    # A private key over HTTP, on purpose: nodes only accept it with a forced
    # `echo ok` command (confettictl-trust-hub.sh), so it proves reachability and nothing
    # else. Never serve id_hub this way.
    return _text_file(_hub_file(config.KEY_DIR, "id_confetti"))


@app.route("/install.sh", methods=["GET"])
def node_install_script():
    """confettictl-node-install.sh with this hub's URL filled in.

    The URL comes from the request's Host header -- the address the operator
    just used to reach the hub, which is the one the node should use too.
    Restricted to host[:port] characters, since it lands in a shell script.
    """
    here = os.path.dirname(__file__)
    path = (_hub_file(os.path.join(here, ".."), "confettictl-node-install.sh")
            or _hub_file(os.path.join(here, "..", "scripts"), "confettictl-node-install.sh"))
    if not path:
        return jsonify({"error": "not found"}), 404
    host = request.host
    if not re.fullmatch(r"[A-Za-z0-9.\-:\[\]]+", host or ""):
        return jsonify({"error": "unusable Host header"}), 400
    with open(path, "r") as fh:
        body = fh.read().replace("@HUB_URL@", "{}://{}".format(request.scheme, host))
    return Response(body, mimetype="text/plain")


def _push_candidates(db, hostname=None):
    sql = """SELECT hostname, managed, update_state,
                    last_seen >= datetime('now', ? || ' minutes') AS recent
             FROM endpoints"""
    args = [f"-{config.PUSH_SEEN_MINUTES}"]
    if hostname is not None:
        sql += " WHERE hostname = ?"
        args.append(hostname)
    return db.execute(sql + " ORDER BY group_name, hostname", args).fetchall()


@app.route("/api/nodes/<hostname>/update", methods=["POST"])
def push_update_one(hostname):
    """Queue a push-update for one node (runs confettictl-update on it over SSH)."""
    db = get_db()
    rows = _push_candidates(db, hostname)
    if not rows:
        return jsonify({"error": "not found"}), 404
    reason = nodemgmt.eligible(rows[0])
    if reason:
        return jsonify({"error": reason, "hostname": hostname}), 409
    nodemgmt.enqueue(db, hostname)
    return jsonify({"status": "queued", "hostname": hostname}), 202


# ---------------------------------------------------------------------------
# On-demand bandwidth tests (see bandwidth.py). One at a time mesh-wide.
# ---------------------------------------------------------------------------

def _bw_params(data):
    """(duration, streams) clamped to the allowed range, or None if not ints."""
    try:
        duration = int(data.get("duration", 10))
        streams = int(data.get("streams", 1))
    except (TypeError, ValueError):
        return None
    return (max(1, min(duration, bandwidth.MAX_DURATION)),
            max(1, min(streams, bandwidth.MAX_STREAMS)))


def _bw_row(r):
    d = dict(r)
    d["started_at"] = iso(d["started_at"])
    d["finished_at"] = iso(d["finished_at"])
    return d


@app.route("/api/bw", methods=["GET"])
def bw_list():
    """Recent bandwidth tests, newest first; the dashboard polls this."""
    rows = get_db().execute(
        "SELECT * FROM bwtests ORDER BY id DESC LIMIT ?", (bandwidth.HISTORY_ROWS,)).fetchall()
    return jsonify([_bw_row(r) for r in rows])


@app.route("/api/bw/node", methods=["POST"])
def bw_node():
    """Start a node-to-node test: {source, target, duration, streams}."""
    data = request.get_json(force=True, silent=True)
    if not isinstance(data, dict):
        return jsonify({"error": "JSON object required"}), 400
    params = _bw_params(data)
    if params is None:
        return jsonify({"error": "duration and streams must be integers"}), 400
    duration, streams = params
    src, dst = data.get("source"), data.get("target")
    if not src or not dst or src == dst:
        return jsonify({"error": "pick two different nodes"}), 400
    db = get_db()
    ips = {}
    for host in (src, dst):
        row = db.execute("SELECT ip, managed FROM endpoints WHERE hostname = ?", (host,)).fetchone()
        if row is None:
            return jsonify({"error": "unknown node: " + host}), 404
        if row["managed"] != "true":
            return jsonify({"error": host + " is not managed by the hub (needed to start iperf3 on it)"}), 409
        ips[host] = row["ip"]
    test_id = bandwidth.claim(db, "node", src, dst, duration, streams)
    if test_id is None:
        return jsonify({"error": "another bandwidth test is running"}), 409
    bandwidth.start_node_test(test_id, ips[src], ips[dst], duration, streams)
    return jsonify({"id": test_id}), 202


@app.route("/api/bw/browser", methods=["POST"])
def bw_browser_start():
    """Claim the slot for a browser test: {node, duration}.

    Returns the node URL the browser measures against. The browser does the
    transfer itself and reports back to /api/bw/browser/<id>.
    """
    data = request.get_json(force=True, silent=True)
    if not isinstance(data, dict):
        return jsonify({"error": "JSON object required"}), 400
    params = _bw_params(data)
    if params is None:
        return jsonify({"error": "duration must be an integer"}), 400
    duration = params[0]
    db = get_db()
    row = db.execute("SELECT ip FROM endpoints WHERE hostname = ?", (data.get("node") or "",)).fetchone()
    if row is None:
        return jsonify({"error": "unknown node"}), 404
    client = "browser " + (request.remote_addr or "?")
    test_id = bandwidth.claim(db, "browser", data["node"], client, duration, 1)
    if test_id is None:
        return jsonify({"error": "another bandwidth test is running"}), 409
    return jsonify({"id": test_id, "url": "http://{}/cgi-bin/confettictl-bw".format(row["ip"]),
                    "duration": duration})


@app.route("/api/bw/browser/<int:test_id>", methods=["POST"])
def bw_browser_result(test_id):
    """The browser's result: {fwd_mbps, rev_mbps, error}."""
    if not bandwidth.is_active(test_id):
        return jsonify({"error": "no such running test (it may have timed out)"}), 409
    data = request.get_json(force=True, silent=True)
    if not isinstance(data, dict):
        return jsonify({"error": "JSON object required"}), 400

    def mbps(key):
        try:
            v = float(data.get(key))
        except (TypeError, ValueError):
            return None
        return round(v, 1) if 0 <= v < 1e6 else None

    fwd, rev = mbps("fwd_mbps"), mbps("rev_mbps")
    err = str(data.get("error") or "")
    bandwidth.finish(get_db(), test_id, "failed" if err or fwd is None else "ok", fwd, rev, err)
    return jsonify({"status": "ok"})


@app.route("/api/nodes/update", methods=["POST"])
def push_update_all():
    """Queue a push-update for every eligible node; report the rest."""
    db = get_db()
    queued, skipped = [], []
    for row in _push_candidates(db):
        reason = nodemgmt.eligible(row)
        if reason:
            skipped.append({"hostname": row["hostname"], "reason": reason})
        else:
            nodemgmt.enqueue(db, row["hostname"])
            queued.append(row["hostname"])
    return jsonify({"queued": queued, "skipped": skipped}), 202


@app.route("/favicon.ico")
def favicon():
    """Inline favicon.

    Browsers request this unconditionally; without it every page load logged
    a 404 and put an error in the console, which is noise to scroll past when
    something is actually wrong.
    """
    svg = (
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 16 16">'
        '<rect width="16" height="16" rx="3" fill="#0d1117"/>'
        '<circle cx="5" cy="5" r="2" fill="#3fb950"/>'
        '<circle cx="11" cy="5" r="2" fill="#3fb950"/>'
        '<circle cx="5" cy="11" r="2" fill="#3fb950"/>'
        '<circle cx="11" cy="11" r="2" fill="#f85149"/>'
        "</svg>"
    )
    return Response(svg, mimetype="image/svg+xml")


@app.route("/")
def dashboard():
    """Serve the dashboard page."""
    return render_template("dashboard.html")


# ---------------------------------------------------------------------------
# Startup
# ---------------------------------------------------------------------------

init_db()
