#!/usr/bin/env python3
"""dev/regress.py - the regression suite, as one script.

Runs every check the regression-tester agent guards (R1-R37, the dynamic
tier and the wire contract) and prints one line per check. Details are
printed only for a failure, so a clean run is short.

    python3 dev/regress.py            # everything, including a live hub
    python3 dev/regress.py --static   # skip the live hub and node cycle
    python3 dev/regress.py -v         # also print details for passes

Exit status: 0 when nothing failed (some checks may be NOT RUN), 1 on any
failure. The live tier runs a scratch hub from a temp copy of hub/ on a
high port and two simulated nodes (dev/shims), then removes all of it.
Nothing is written to the project tree.

Each check says what it guards in one line; the reasoning behind each one is
the matching numbered constraint in CLAUDE.md.
"""
import glob
import importlib.util
import json
import os
import re
import shutil
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request

sys.dont_write_bytecode = True
os.environ["PYTHONDONTWRITEBYTECODE"] = "1"

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
os.chdir(ROOT)

VERBOSE = "-v" in sys.argv
STATIC_ONLY = "--static" in sys.argv

APP = "hub/app/app.py"
SYSLOG = "hub/app/syslog_server.py"
DASH = "hub/templates/dashboard.html"
CYCLE = "node/scripts/confettictl-test-cycle.sh"
REGISTER = "node/scripts/confettictl-register.sh"
SETUP = "node/scripts/confettictl-setup.sh"
NODE_BUILD = "node/confettictl-build-template.sh"
HUB_BUILD = "hub/confettictl-build-template.sh"

TEST_TYPES = {"http", "ssh", "traceroute", "pmtu", "dns", "iperf3", "smb", "loss", "smtp"}
WIRE_FIELDS = {"target_hostname", "target_ip", "test_type", "success",
               "latency_ms", "output", "timestamp"}

results = []   # (status, id, desc, [detail lines])


class Skip(Exception):
    pass


def check(cid, desc):
    """Register and run a check. The function returns a list of problems
    (empty = pass) or raises Skip(reason)."""
    def wrap(fn):
        try:
            problems = fn() or []
            results.append(("FAIL" if problems else "PASS", cid, desc, problems))
        except Skip as e:
            results.append(("NOT RUN", cid, desc, [str(e)]))
        except Exception as e:  # a crashed check is a failure, never a pass
            results.append(("FAIL", cid, desc, ["check crashed: %r" % e]))
        return fn
    return wrap


# ---------------------------------------------------------------- helpers

_cache = {}


def read(path):
    if path not in _cache:
        with open(path, encoding="utf-8") as f:
            _cache[path] = f.read()
    return _cache[path]


def files(pattern, **kw):
    """glob with forward slashes, so paths match on Windows too."""
    return sorted(f.replace("\\", "/") for f in glob.glob(pattern, **kw))


def lines(path):
    return read(path).splitlines()


def grep(pattern, path, flags=0):
    """[(lineno, line)] for lines matching pattern."""
    path = path.replace("\\", "/")
    rx = re.compile(pattern, flags)
    return [(i, l) for i, l in enumerate(lines(path), 1) if rx.search(l)]


def at(path, hits):
    return ["%s:%d: %s" % (path, n, l.strip()) for n, l in hits]


def is_comment(line):
    return line.lstrip().startswith("#")


def git_files(*patterns):
    out = subprocess.run(["git", "ls-files", "-co", "--exclude-standard", "--"] + list(patterns),
                         capture_output=True, text=True, check=True).stdout
    return out.split()


def py_func(path, name):
    """Body of a top-level Python function (or method), up to the next
    line at the same or lower indent."""
    ls = lines(path)
    for i, l in enumerate(ls):
        m = re.match(r"(\s*)def %s\(" % re.escape(name), l)
        if m:
            ind = len(m.group(1))
            body = [l]
            for l2 in ls[i + 1:]:
                if l2.strip() and len(l2) - len(l2.lstrip()) <= ind and not l2.lstrip().startswith(("#", ")")):
                    break
                body.append(l2)
            return "\n".join(body)
    return ""


def enclosing_def(path, lineno):
    for l in reversed(lines(path)[:lineno]):
        m = re.match(r"def (\w+)\(", l)
        if m:
            return m.group(1)
    return None


def sh_func(path, name):
    """Body of a shell function `name() {` up to the closing `}` at column 0."""
    body, inside = [], False
    for l in lines(path):
        if re.match(r"%s\(\)\s*\{" % re.escape(name), l):
            inside = True
        if inside:
            body.append(l)
            if l.startswith("}"):
                break
    return "\n".join(body)


def need(cond, msg, problems):
    if not cond:
        problems.append(msg)


# ============================================================ Tier 1 static

@check("R1", "hostnames unique per clone")
def _():
    p = []
    need(grep(r"hostname +TEXT PRIMARY KEY", APP), "endpoints.hostname is not the PRIMARY KEY", p)
    need(grep(r"confetti-template", NODE_BUILD), "template no longer ships as confetti-template", p)
    need(grep(r"/etc/hostname", SETUP), "confettictl-setup.sh no longer writes /etc/hostname", p)
    return p


@check("R2", "hub filters on received_at; timestamps leave via iso()")
def _():
    p = at(APP, grep(r"WHERE[^)]*\btimestamp\b|timestamp *(>=|<=|<|>) *datetime", APP))
    for n, l in grep(r"datetime\('now'", APP):
        if "received_at" not in l and "last_seen" not in l and not is_comment(l) \
                and not l.strip().startswith(("'", '"', "those")):
            p.append("%s:%d compares datetime('now') against something other than received_at/last_seen: %s"
                     % (APP, n, l.strip()))
    for n, l in grep(r"return jsonify\(\[dict\(r\) for r in rows\]\)", APP):
        if enclosing_def(APP, n) != "api_syslog_sources":
            p.append("%s:%d returns raw rows (no iso()) in %s()" % (APP, n, enclosing_def(APP, n)))
    need('d["received_at"] = iso(' in py_func(APP, "result_row"), "result_row() no longer applies iso()", p)
    for fn in ("api_results", "api_results_pair"):
        need("result_row(" in py_func(APP, fn), "%s() no longer goes through result_row()" % fn, p)
    need(grep(r"function parseTs", DASH), "dashboard parseTs() is gone", p)
    return p


@check("R3", "mesh SSH key comes from the hub, restricted to `echo ok`")
def _():
    p = []
    trust = "node/scripts/confettictl-trust-hub.sh"
    need(grep(r"^\s*rm .*ssh_host_", NODE_BUILD), "cleanup no longer deletes the SSH host keys", p)
    # Every node must hold the same key; a per-build keygen breaks the SSH
    # test between nodes installed separately.
    p += ["node build generates its own mesh key: " + x
          for x in at(NODE_BUILD, [h for h in grep(r"ssh-keygen", NODE_BUILD) if not is_comment(h[1])])]
    # The private key is served over HTTP: only safe with the forced command.
    need(grep(r'command=\\"echo ok\\",no-pty,no-port-forwarding', trust),
         "confettictl-trust-hub.sh no longer restricts the mesh key to command=\"echo ok\"", p)
    need(grep(r"echo ok", CYCLE), "confettictl-test-cycle.sh's SSH test no longer runs `echo ok`", p)
    # The management key must never be served privately.
    p += ["hub serves the private management key: " + x
          for x in at(APP, grep(r'"id_hub"', APP))]
    return p


@check("R3b", "hub management key is pinned on first use, never replaced by cron")
def _():
    p = []
    trust = "node/scripts/confettictl-trust-hub.sh"
    body = read(trust)
    need(re.search(r'MODE" = "auto" \] && \[ -f "\$PIN" \] && \[ "\$\(cat "\$PIN_URL"', body),
         "confettictl-trust-hub.sh --auto no longer keeps an existing pin for the same HUB_URL", p)
    # confettictl-register.sh runs every 5 minutes: it may only warn, or run --auto when
    # nothing is pinned yet.
    for n, l in grep(r"hub_key\.pub", REGISTER):
        if re.search(r">\s*/etc/confetti/hub_key\.pub", l):
            p.append("%s:%d confettictl-register.sh writes the pin: %s" % (REGISTER, n, l.strip()))
    for n, l in grep(r"trust-hub\.sh", REGISTER):
        if not is_comment(l) and "--auto" not in l:
            p.append("%s:%d confettictl-register.sh runs confettictl-trust-hub.sh without --auto: %s" % (REGISTER, n, l.strip()))
    return p


@check("R28", "derived hostname is ct-<group>-<random NODE_ID>, not the IP")
def _():
    p = []
    need(grep(r'DESIRED_HOSTNAME="\$\{HOSTNAME_PREFIX\}-\$\{_slug\}-\$\{NODE_ID\}"', SETUP),
         "confettictl-setup.sh no longer derives <prefix>-<group>-<NODE_ID>", p)
    need(grep(r"tr -dc 'a-z' < /dev/urandom.*head -c 2", SETUP)
         and grep(r"tr -dc '0-9' < /dev/urandom.*head -c 4", SETUP),
         "NODE_ID is no longer 2 random letters + 4 random digits", p)
    p += at(SETUP, [h for h in grep(r"DESIRED_HOSTNAME=.*MY_IP", SETUP) if not is_comment(h[1])])
    return p


@check("R4", "confettictl-setup.sh never copies scripts onto themselves")
def _():
    guard = grep(r'if \[ "\$SRC_DIR" != "\$SCRIPT_DIR" \]', SETUP)
    cps = grep(r'cp -f "\$SRC_DIR/', SETUP)
    if not guard:
        return ["no SRC_DIR != SCRIPT_DIR comparison before the script copy"]
    if not cps or cps[0][0] < guard[0][0]:
        return ["a cp of the scripts runs before the path comparison"]
    return []


@check("R5", "web server is the confettid-httpd OpenRC service")
def _():
    p = []
    hits = []
    for f in git_files("node/"):
        if os.path.isfile(f) and "rc-update add confettid-httpd" in read(f):
            hits.append(f)
    need(hits, "nothing runs rc-update add confettid-httpd", p)
    for f in git_files("node/scripts/"):
        p += at(f, grep(r"^[^#]*busybox httpd|^[^#]*\bhttpd -p", f))
    return p


@check("R6", "confettictl-test-cycle.sh takes a lock")
def _():
    p = []
    mk = grep(r'mkdir "\$LOCK_DIR"', CYCLE)
    trap = grep(r'trap .*LOCK_DIR.*EXIT INT TERM', CYCLE)
    first_test = [n for n, l in grep(r"run_\w+_test ", CYCLE) if not re.match(r"\s*run_\w+_test\(\)", l)]
    need(mk, "no mkdir $LOCK_DIR", p)
    need(trap, "lock not released on EXIT INT TERM", p)
    need(grep(r'LOCK_DIR.*-mmin', CYCLE), "stale lock no longer cleared on an age check", p)
    if mk and first_test and first_test[0] < mk[0][0]:
        p.append("a test runs (line %d) before the lock is taken (line %d)" % (first_test[0], mk[0][0]))
    return p


@check("R7", "empty (skipped) results are never appended")
def _():
    p = []
    body = sh_func(CYCLE, "append_result")
    need(re.search(r'\[ -z "\$1" \].*return', body), "append_result() no longer returns early on empty input", p)
    inside = False
    for n, l in enumerate(lines(CYCLE), 1):
        if re.match(r"append_result\(\)", l):
            inside = True
        elif inside and l.startswith("}"):
            inside = False
            continue
        if not inside and re.search(r'RESULTS="\$\{?RESULTS', l):
            p.append("%s:%d appends outside append_result(): %s" % (CYCLE, n, l.strip()))
    return p


@check("R8", "retention sweeps still fire")
def _():
    p = []
    need("prune_old_results(" in py_func(APP, "push_results"), "POST /results no longer calls prune_old_results", p)
    need("prune_stale_endpoints(" in py_func(APP, "list_endpoints"), "GET /endpoints no longer calls prune_stale_endpoints", p)
    return p


@check("R9", "latency_ms is never string-concatenated")
def _():
    p = []
    for f in files("node/scripts/*.sh"):
        p += at(f, grep(r"printf[^|]*%d0{3}", f))
        p += at(f, [h for h in grep(r"\$\{?[A-Za-z_][A-Za-z_0-9]*\}?0{3}", f) if not is_comment(h[1])])
    for n, l in grep(r"_latency=", CYCLE):
        v = l.split("_latency=", 1)[1].strip()
        if is_comment(l) or v.startswith(("$((", '"$((', "null", '"null"', "$(awk", '$(printf "%s"')):
            continue
        if re.match(r'"?\$\(\s*awk|"?\$\{?_\w+\}?"?$|\$\(printf', v):
            continue
        p.append("%s:%d unusual _latency= producer, check it: %s" % (CYCLE, n, l.strip()))
    return p


@check("R10", "traceroute stays rationed")
def _():
    p = []
    need(grep(r"traceroute -n -q 1 ", CYCLE), "traceroute fallback no longer runs -q 1", p)
    need(grep(r"mtr -n --report .*-c \"\$\{MTR_COUNT:-5\}\" .*-m \"\$\{TRACEROUTE_MAX_HOPS:-10\}\"", CYCLE),
         "mtr no longer runs with a probe count and the max-hops cap", p)
    need(grep(r"TRACEROUTE_MAX_HOPS:-10", CYCLE), "max hops no longer defaults to 10", p)
    need(grep(r"TRACEROUTE_INTERVAL:-300", CYCLE), "interval no longer defaults to 300", p)
    need(grep(r'TRACE_THIS_CYCLE" = "yes" \] \|\| \[ "\$_failed_now" = "yes"', CYCLE),
         "on-demand traceroute no longer gated on schedule-or-just-failed", p)
    return p


@check("R11", "confettictl-register.sh does not exit 0 after registering")
def _():
    f, p = False, []
    for n, l in enumerate(lines(REGISTER), 1):
        if "Registration successful" in l:
            f = True
        if 'update_script "confettictl-test-cycle.sh"' in l:
            f = False
        if f and re.match(r"exit ", l):
            p.append("%s:%d unconditional exit before self-update: %s" % (REGISTER, n, l.strip()))
    return p


@check("R12", "confettictl-setup.sh merges root's crontab, never replaces it")
def _():
    body = read(SETUP)
    s = body[body.find("# Install crontab"):]
    p = []
    need(s and "crontab -l" in s, "crontab -l no longer read first", p)
    need("grep -v '^# confetti'" in s, "prior confetti block no longer stripped", p)
    need('cat >> "$TMP_CRON"' in s, "new entries no longer appended to the merged copy", p)
    need("run-parts" in s, "surviving run-parts count no longer logged", p)
    if s and "crontab -l" in s and 'crontab "$TMP_CRON"' in s:
        need(s.find("crontab -l") < s.find('crontab "$TMP_CRON"'), "crontab installed before the old one is read", p)
    return p


@check("R13", "only confettictl-test-cycle.sh auto-updates (release-blocking)")
def _():
    calls = [(n, l) for n, l in grep(r'update_script "', REGISTER) if not is_comment(l)]
    names = [re.search(r'update_script "([^"]+)"', l).group(1) for _, l in calls]
    if names != ["confettictl-test-cycle.sh"]:
        return ["update_script calls: %s (want exactly confettictl-test-cycle.sh)" % names] + at(REGISTER, calls)
    return []


@check("R14", "Alpine package selection")
def _():
    p = []
    body = read(NODE_BUILD)
    m = re.search(r"apk add --no-cache[^\n]*\\\n((?:[^\n]*\\\n)*[^\n]*)", body)
    pkgs = set(re.findall(r"[a-z0-9][a-z0-9._-]+", re.sub(r"#[^\n]*", "", m.group(0)))) if m else set()
    for want in ("iputils-ping", "openssh-client", "samba-server", "samba-client", "opensmtpd"):
        need(want in pkgs, "package %s missing from apk add" % want, p)
    for want in ("openssh-server", "openssh-sftp-server"):
        need(want in pkgs, "package %s missing from apk add" % want, p)
    for bad in ("dropbear", "dropbear-ssh", "iputils", "samba", "opensmtpd-openrc"):
        need(bad not in pkgs, "package %s must not be installed" % bad, p)
    # The hub needs an ssh client (and ssh-keygen, which it pulls in) for
    # push-update and its keypairs. sshpass went with the password-based
    # push script.
    hm = re.search(r"apk add --no-cache[^\n]*\\\n((?:[^\n]*\\\n)*[^\n]*)", read(HUB_BUILD))
    hub_pkgs = set(re.findall(r"[a-z0-9][a-z0-9._-]+", hm.group(0))) if hm else set()
    need("openssh-client" in hub_pkgs, "hub: package openssh-client missing from apk add", p)
    need("sshpass" not in hub_pkgs, "hub: sshpass is back in apk add", p)
    need("openssh-server" in hub_pkgs and "openssh-sftp-server" in hub_pkgs, "hub: openssh-server / openssh-sftp-server missing from apk add", p)
    need("dropbear" not in hub_pkgs, "hub: dropbear is back in apk add", p)
    p += at(NODE_BUILD, grep(r"^[^#]*dropbear-ssh", NODE_BUILD))
    p += at(NODE_BUILD, grep(r"^[^#]*opensmtpd-openrc", NODE_BUILD))
    return p


@check("R14b", "SMTP probe server can never send mail (release-blocking)")
def _():
    f = "node/services/smtpd.conf"
    p = at(f, [h for h in grep(r"relay", f) if not is_comment(h[1])])
    p += at(f, [h for h in grep(r"^\s*match\b.*\bfor any\b", f)])
    need(grep(r"^[^#]*relay", NODE_BUILD) or grep(r"grep.*relay", NODE_BUILD),
         "build-time grep for a relay action is gone", p)
    return p


@check("R15", "agent definitions parse")
def _():
    p = []
    models = {"sonnet", "opus", "haiku", "fable", "inherit"}
    for f in sorted(files(".claude/agents/*.md")):
        head = read(f).split("\n---", 1)[0]
        if not read(f).startswith("---"):
            p.append("%s: no front matter" % f)
            continue
        fm = dict(re.findall(r"^(\w+):\s*(.*)$", head, re.M))
        for k in ("name", "description"):
            need(fm.get(k), "%s: no %s" % (f, k), p)
        t = fm.get("tools")
        if t is not None and (t.startswith("[") or t == ""):
            p.append("%s: tools must be a comma-separated string" % f)
        if re.search(r"^tools:\s*$\n\s*-", head, re.M):
            p.append("%s: tools is a YAML list" % f)
        mo = fm.get("model")
        if mo and mo not in models and not mo.startswith("claude-"):
            p.append("%s: unknown model %r" % (f, mo))
    return p


@check("R16", "first boot stands down without guestinfo")
def _():
    f = "node/services/firstboot.initd"
    p = []
    need(grep(r'_guestinfo "confetti\.hub_url"', f), "hub_url not checked", p)
    # The group is optional (hub files a node without one under "Undefined"),
    # so firstboot must NOT stand down for want of it.
    need(not grep(r'_group=\$\(_guestinfo "confetti\.group"\)', f), "group is checked again; it is optional", p)
    for n, l in grep(r'"\$SETUP"', f):
        if "-x" in l or is_comment(l):
            continue
        need("< /dev/null" in l, "%s:%d runs confettictl-setup.sh without stdin from /dev/null" % (f, n), p)
    return p


@check("R17", "busy_timeout on both SQLite connections")
def _():
    p = []
    need("busy_timeout" in py_func(APP, "get_db") and "BUSY_TIMEOUT_MS" in py_func(APP, "get_db"),
         "get_db() no longer sets busy_timeout from config", p)
    need(re.search(r"busy_timeout.*BUSY_TIMEOUT_MS", py_func(SYSLOG, "__init__")),
         "syslog listener connection no longer sets busy_timeout", p)
    need(grep(r"BUSY_TIMEOUT_MS", "hub/app/config.py"), "config.BUSY_TIMEOUT_MS gone", p)
    return p


@check("R18", "syslog timestamps stored in SQLite format")
def _():
    p = []
    for f in (APP, SYSLOG):
        for n, l in grep(r'strftime\("([^"]*)"', f):
            fmt = re.search(r'strftime\("([^"]*)"', l).group(1)
            if "T" in fmt or "Z" in fmt:
                p.append("%s:%d stores ISO format: %s" % (f, n, l.strip()))
    need('"%Y-%m-%d %H:%M:%S"' in py_func(APP, "sqlite_now"), "sqlite_now() format changed", p)
    need('"%Y-%m-%d %H:%M:%S"' in py_func(SYSLOG, "insert"), "_Store.insert() format differs from sqlite_now()", p)
    need("iso(" in py_func(APP, "syslog_row"), "syslog_row() no longer applies iso()", p)
    return p


@check("R19", "explicit null does not discard the batch (static)")
def _():
    p = at(APP, grep(r'\.get\("(target_hostname|target_ip|test_type|output|timestamp)"', APP))
    need(grep(r"^def text\(", APP) or grep(r"^\s+def text\(", APP), "text() None-coercion helper gone", p)
    return p


@check("R20", "syslog listener does not set allow_reuse_address")
def _():
    return at(SYSLOG, [h for h in grep(r"allow_reuse_address", SYSLOG) if not is_comment(h[1])])


@check("R22", "correlation links: pinned window wiring (static)")
def _():
    p = []
    need(len(grep(r"var SYSLOG_PIN_MINUTES *=", DASH)) == 1, "SYSLOG_PIN_MINUTES not defined exactly once", p)
    body = read(DASH)
    m = re.search(r"function syslogUrl[\s\S]*?\n    \}", body)
    fn = m.group(0) if m else ""
    need("from=" in fn and "to=" in fn, "syslogUrl() no longer emits from= and to=", p)
    need("&host=" in body, "group link no longer appends &host=", p)
    need(len(grep(r"received_at \|\| ", DASH)) >= 2, "call sites no longer anchor on received_at || timestamp", p)
    need(re.search(r"var anchor = parseTs\(ts\)", fn), "syslogUrl() anchor no longer goes through parseTs()", p)
    need("sqlite_ts_arg(" in py_func(APP, "api_syslog"), "api_syslog no longer routes from/to through sqlite_ts_arg", p)
    return p


@check("R23", "login hook triple-guarded, both roles")
def _():
    p = []
    for f in ("node/services/confettictl-login-setup.sh", "hub/services/confettictl-login-setup.sh"):
        for pat, what in ((r'case "\$-" in', 'case "$-"'), (r"\[ -t 0 \]", "[ -t 0 ]"), (r"\.setup-done", ".setup-done")):
            n = len(grep(pat, f))
            need(n == 1, "%s: %s guard appears %d times (want 1)" % (f, what, n), p)
        need(grep(r"\*i\*\)", f), "%s: interactive guard not *i*)-anchored" % f, p)
    return p


@check("R24", "every interactive read is EOF-guarded")
def _():
    p = []
    for f in (SETUP, "node/scripts/confettictl-node-setup.sh", "hub/scripts/confettictl-hub-setup.sh",
              "node/scripts/confettictl-trust-hub.sh", "confettictl-update.sh"):
        for n, l in grep(r"\bread -r\b", f):
            if is_comment(l):
                continue
            if re.search(r'read -r (\w+)\s*\|\|\s*\1=""', l) or re.search(r"if ! read -r \w+", l):
                continue
            p.append("%s:%d bare read: %s" % (f, n, l.strip()))
    return p


@check("R25", "golden-image cleanup clears the login stamp, both roles")
def _():
    p = []
    need(grep(r"^\s*rm -f .*/etc/confetti-hub/\.setup-done", HUB_BUILD), "hub cleanup no longer removes .setup-done", p)
    body = read(NODE_BUILD)
    m = re.search(r"rm -f /etc/confetti/config[^\n]*\\\n[^\n]*", body)
    need(m and ".setup-done" in m.group(0), "node cleanup no longer removes .setup-done", p)
    need(m and "config.bak-*" in m.group(0), "node cleanup no longer removes config.bak-*", p)
    return p


@check("R36", "group rename: group travels on stdin, never in the ssh command line")
def _():
    p = []
    body = read("hub/app/nodemgmt.py")
    m = re.search(r"REMOTE_RENAME_CMD = \((.*?)\n\)", body, re.S)
    need(m, "REMOTE_RENAME_CMD not found", p)
    if m:
        need("read -r G" in m.group(1), "rename command no longer reads the group from stdin", p)
        need(".format" not in m.group(1) and "%s\" %" not in m.group(1),
             "rename command is built from a value, not constant", p)
    need("input=(group" in body, "group no longer passed as ssh stdin", p)
    return p


@check("R35", "template hub URL: written by the build, survives cleanup, read by setup")
def _():
    p = []
    body = read(NODE_BUILD)
    need("template-hub-url" in body and "CONFETTI_HUB_URL" in body,
         "node build no longer writes the template hub URL", p)
    m = re.search(r"rm -f /etc/confetti/config[^\n]*\\\n[^\n]*", body)
    need(m and "template-hub-url" not in m.group(0), "node cleanup removes template-hub-url", p)
    need(grep(r"template-hub-url", SETUP), "confettictl-setup.sh no longer reads template-hub-url", p)
    return p


@check("R40", "SSH server is OpenSSH on hub and node: sshd installed, root password login on, switched from Dropbear last, health list says sshd")
def _():
    # Dropbear has no SFTP server and drops large packets (found 2026-10-14). Each build
    # installs sshd and, on a VM that still has Dropbear, switches only after sshd runs.
    # The switch must sit above the --update exit, or deployed VMs would never get it, and
    # confettictl-setup.sh (re-run by every update) must not turn Dropbear back on.
    p = []
    for f, done in ((HUB_BUILD, "=== Hub files updated ==="), (NODE_BUILD, "=== Node files updated ===")):
        body = read(f)
        need(re.search(r"^switch_ssh_server\(\) \{", body, re.M), "%s lost switch_ssh_server()" % f, p)
        need("openssh-server openssh-sftp-server" in body, "%s: the switch must install openssh-server and openssh-sftp-server" % f, p)
        need("PermitRootLogin yes" in body, "%s: sshd drop-in must keep root password login on" % f, p)
        call = [m.start() for m in re.finditer(r"^switch_ssh_server$", body, re.M)]
        need(call and 0 <= body.find(done) and call[0] < body.find(done),
             "%s: switch_ssh_server must be called before the --update exit" % f, p)
        need(body.find("rc-update del dropbear") > body.find("rc-service sshd start") > 0,
             "%s: Dropbear must only be removed after sshd was started" % f, p)
        need(not re.search(r"^[^#\n]*rc-update add dropbear", body, re.M), "%s enables dropbear again" % f, p)
    need(re.search(r"HEALTH_SERVICES=[^\n]*\bsshd\b", read(HUB_BUILD)), "hub.env health list must name sshd", p)
    need("dropbear" not in read("hub/app/config.py").split("HEALTH_SERVICES")[1].split(")")[0],
         "hub config.py health default still lists dropbear", p)
    setup = read("node/scripts/confettictl-setup.sh")
    need("rc-update add sshd" in setup and not re.search(r"^[^#\n]*(rc-update add|rc-service) dropbear", setup, re.M),
         "confettictl-setup.sh must start sshd, not dropbear", p)
    return p


@check("R26", "confettictl-build-template.sh --update exits before cleanup (release-blocking)")
def _():
    p = []
    for f in (HUB_BUILD, NODE_BUILD):
        ls = lines(f)
        cleanup = [n for n, l in enumerate(ls, 1) if "Clean up for template conversion" in l]
        exit_at = None
        for n, l in enumerate(ls, 1):
            if re.search(r'UPDATE_MODE" = "yes" \]; then', l):
                for k in range(n, min(n + 3, len(ls))):
                    if re.match(r"    exit 0", ls[k]):
                        exit_at = k + 1
        if not cleanup:
            p.append("%s: cleanup header not found" % f)
        elif not exit_at or exit_at > cleanup[0]:
            p.append("%s: no UPDATE_MODE exit 0 before cleanup (line %s)" % (f, cleanup[0]))

        def guarded(pat):
            for n, l in enumerate(ls, 1):
                if re.search(pat, l) and not is_comment(l):
                    return any("UPDATE_MODE" in x for x in ls[max(0, n - 7):n])
            return False
        need(guarded(r"chpasswd"), "%s: chpasswd not guarded by UPDATE_MODE" % f, p)
    hb = lines(HUB_BUILD)
    env = [n for n, l in enumerate(hb, 1) if re.match(r'cat > "\$HUB_INSTALL_DIR/hub\.env"', l)]
    need(env and any("UPDATE_MODE" in x for x in hb[max(0, env[0] - 7):env[0]]),
         "hub.env heredoc not guarded by UPDATE_MODE", p)
    nb = lines(NODE_BUILD)
    idx = [n for n, l in enumerate(nb, 1) if "index.html" in l and not is_comment(l)]
    need(idx and any("UPDATE_MODE" in x for x in nb[max(0, idx[0] - 10):idx[0]]),
         "node placeholder index.html not guarded by UPDATE_MODE", p)
    p += at(NODE_BUILD, [h for h in grep(r'^[^#]*\bcp\b.*\$\{?INSTALL_DIR\}?/[\w-]+\.sh', NODE_BUILD)])
    for f in ("node/services/crontab", SETUP):
        p += ["confettictl-update scheduled (constraint 13): " + x
              for x in at(f, [h for h in grep(r"update\.sh|confettictl-update", f) if not is_comment(h[1])])]
    return p


@check("R27", "terminal output is plain ASCII; apk --no-progress")
def _():
    p = []
    for f in git_files("*.sh"):
        for n, l in grep(r"\bapk (add|update|upgrade|del)\b", f):
            if "--no-progress" not in l and not is_comment(l) \
                    and not re.match(r"\s*(echo|printf|log)\b", l):
                p.append("%s:%d apk without --no-progress" % (f, n))
    out = re.compile(r"^\s*(log|echo|printf|einfo|ewarn|eerror|ebegin|eend|die|sys\.stderr\.write|print)\b"
                     r"|^\s*[|+].*[|+]\s*$")
    for f in git_files("confettictl-install.sh", "confettictl-update.sh", "hub", "node"):
        if re.search(r"(\.sh|\.initd|\.py)$", f):
            for n, l in enumerate(lines(f), 1):
                if out.search(l) and any(ord(c) > 127 for c in l):
                    p.append("%s:%d non-ASCII terminal output" % (f, n))
    return p


@check("R31", "shared blocks match across dashboard, syslog, timeline and config pages")
def _():
    # CLAUDE.md: themes, the theme picker, confettiBlast, the header confetti
    # and the footer buttons live inline in all three pages, so a change made
    # in one page only is easy to miss. Page-specific CSS (variable sets,
    # Rainbow box selectors) is deliberately not compared.
    p = []
    pages = ["hub/templates/%s.html" % n for n in ("dashboard", "syslog", "timeline", "config")]
    base = pages[0]

    # 1. The head <script> (themes list, picker, shuffle, confettiBlast).
    #    Comment wording may differ; code may not.
    def head_script(f):
        m = re.search(r"<head>.*?<script>\n(.*?)</script>", read(f), re.S)
        return [l.rstrip() for l in (m.group(1) if m else "").splitlines()
                if l.strip() and not l.lstrip().startswith("//")]
    ref = head_script(base)
    need(ref, "%s: no head <script> found" % base, p)
    for f in pages[1:]:
        cur = head_script(f)
        if cur != ref:
            n = next((i for i, (a, b) in enumerate(zip(ref, cur)) if a != b), min(len(ref), len(cur)))
            p.append("%s: head <script> differs from %s (first at code line %d)" % (f, base, n + 1))

    # 2. Every theme has a block in every page, with the same core colours.
    #    --gray is excluded on purpose: a fill on the dashboard, a text grey
    #    on the other two.
    core = ("--bg", "--bg-card", "--bg-hover", "--border", "--text", "--text-dim",
            "--yellow", "--red", "--green", "--blue", "--cyan",
            "--green-bg", "--red-bg", "--yellow-bg")
    def theme_blocks(f):
        out = {}
        for m in re.finditer(r'^:root(?:\[data-theme="([\w-]+)"\])? \{\n(.*?)^\}', read(f), re.M | re.S):
            out.setdefault(m.group(1) or "dark", dict(re.findall(r"(--[\w-]+):\s*([^;]+);", m.group(2))))
        return out
    blocks = {f: theme_blocks(f) for f in pages}
    names = ["dark"] + re.findall(r"\['([\w-]+)', '", read(base).split("var THEMES", 1)[-1].split("];", 1)[0])
    for name in dict.fromkeys(names):
        for f in pages:
            need(name in blocks[f], "%s: no :root block for theme '%s'" % (f, name), p)
        for v in core:
            vals = {f: blocks[f].get(name, {}).get(v) for f in pages}
            if len(set(vals.values())) > 1:
                p.append("theme '%s' %s differs: %s" % (name, v, ", ".join(
                    "%s=%s" % (f.rsplit("/", 1)[-1], vals[f]) for f in pages)))

    # 3. The header confetti mask: one shared rule (selector is .header on
    #    the dashboard, header on the others).
    def confetti_rule(f):
        m = re.search(r'^:root:not\(\[data-theme="rainbow"\]\) \.?header::before \{\n(.*?)^\}', read(f), re.M | re.S)
        return m.group(1) if m else None
    ref = confetti_rule(base)
    need(ref, "%s: header confetti rule not found" % base, p)
    for f in pages[1:]:
        need(confetti_rule(f) == ref, "%s: header confetti rule differs from %s" % (f, base), p)

    # 4. The footer buttons.
    for f in pages:
        m = re.search(r'<div class="page-footer">(.*?)</div>', read(f), re.S)
        foot = m.group(1) if m else ""
        need("https://isitdns.com/" in foot, "%s: footer has no 'Is it DNS..?' link" % f, p)
        need("confettiBlast(this)" in foot, "%s: footer has no Make it rain! button" % f, p)
    return p


# ============================================================ Tier 2 static

@check("T2-sh", "sh -n on every shell script and initd")
def _():
    targets = (["confettictl-install.sh", "confettictl-update.sh", HUB_BUILD, NODE_BUILD, "hub/confettictl-run.sh",
              "node/services/confettictl-login-setup.sh", "hub/services/confettictl-login-setup.sh"]
             + files("node/scripts/*.sh") + files("hub/scripts/*.sh")
             + files("node/services/*.initd") + files("hub/services/*.initd"))
    p = []
    for f in targets:
        r = subprocess.run(["sh", "-n", f], capture_output=True, text=True)
        if r.returncode:
            p.append("%s: %s" % (f, r.stderr.strip()))
    return p


@check("T2-bash", "no bashisms in node scripts")
def _():
    p = []
    for f in files("node/scripts/*.sh"):
        p += at(f, [h for h in grep(r"\[\[|^\s*local\s|<\(|\$RANDOM|\$\{[A-Za-z_]+,,", f) if not is_comment(h[1])])
    return p


@check("T2-sc", "ShellCheck (POSIX sh), known false positives allowlisted")
def _():
    sc = shutil.which("shellcheck") or next(iter(files(os.path.expanduser(
        "~/AppData/Local/Microsoft/WinGet/Packages/koalaman.shellcheck_*/shellcheck.exe"))), None)
    if not sc:
        raise Skip("shellcheck not found")
    targets = git_files("*.sh", "*.initd", "dev/shims/*")
    out = subprocess.run([sc, "-s", "sh", "-S", "warning", "-f", "gcc"] + targets,
                         capture_output=True, text=True).stdout.replace("\r", "")
    p = []
    for row in out.splitlines():
        m = re.match(r"(.+?):(\d+):\d+: \w+: (.*) \[(SC\d+)\]$", row)
        if not m:
            continue
        f, l, msg, code = m.group(1).replace("\\", "/"), int(m.group(2)), m.group(3), m.group(4)
        if code == "SC2034" and re.search(r"/services/.*\.initd$", f):
            continue
        if code in ("SC1113", "SC2096") and re.search(r"/services/confettictl-login-.*\.sh$", f):
            continue
        if code == "SC2163" and f == "hub/confettictl-run.sh":
            continue
        if code == "SC1010" and "-M do" in lines(f)[l - 1]:
            continue
        p.append("%s:%d %s %s" % (f, l, code, msg))
    return p


@check("T2-crlf", "no CRLF on disk in LF-pinned files")
def _():
    fs = git_files("*.sh", "*.initd", "*.py", "dev/shims/*", "node/services/crontab",
                   "node/services/*.conf", "node/config.sample", "hub/requirements.txt")
    return ["CRLF " + f for f in fs if b"\r" in open(f, "rb").read()]


# ============================================================ Tier 3

@check("T3-fields", "wire contract: fields emitted = fields consumed")
def _():
    emitted = set(re.findall(r'"([a-z_]+)":', read(CYCLE))) & (WIRE_FIELDS | {"source", "results"})
    emitted -= {"source", "results"}
    consumed = set(re.findall(r'r\.get\("([a-z_]+)"|text\(r, "([a-z_]+)"', read(APP)) and
                   [a or b for a, b in re.findall(r'r\.get\("([a-z_]+)"|text\(r, "([a-z_]+)"', read(APP))])
    p = []
    if emitted != WIRE_FIELDS:
        p.append("emitted fields differ: missing %s" % sorted(WIRE_FIELDS - emitted))
    if not WIRE_FIELDS <= consumed:
        p.append("hub no longer reads %s (if the access form changed, read push_results)"
                 % sorted(WIRE_FIELDS - consumed))
    return p


@check("T3-types", "test types agree: emitter, VALID_TESTS, TYPE_LABELS")
def _():
    p = []
    emitted = set(re.findall(r'"test_type":"([a-z0-9]+)"', read(CYCLE)))
    valid = set(re.findall(r'"(\w+)"', grep(r"^VALID_TESTS", APP)[0][1]))
    dash = read(DASH)
    labels = set(re.findall(r"(\w+):", re.search(r"var TYPE_LABELS = \{([\s\S]*?)\}", dash).group(1)))
    coarse = set(re.findall(r"(\w+):", re.search(r"var COARSE_TIMING = \{([^}]*)\}", dash).group(1)))
    pair = set(re.findall(r'"(\w+)"', re.search(r"var PAIR_TEST_TYPES = \[([^\]]*)\]", dash).group(1)))
    for name, s in (("confettictl-test-cycle.sh", emitted), ("VALID_TESTS", valid), ("TYPE_LABELS", labels)):
        if s != TEST_TYPES:
            p.append("%s: %s (want %s)" % (name, sorted(s), sorted(TEST_TYPES)))
    need("loss" not in coarse, "loss must not be in COARSE_TIMING", p)
    need("smtp" in coarse, "smtp must be in COARSE_TIMING", p)
    need("dns" not in pair, "PAIR_TEST_TYPES must omit dns", p)
    need(grep(r"Built from TYPE_LABELS", DASH), "legend no longer generated from TYPE_LABELS", p)
    return p


def py_text_between(text, start, end):
    i = text.find(start)
    j = text.find(end, i + 1) if i >= 0 else -1
    return text[i:j] if i >= 0 and j > i else ""


@check("R38", "hub-started rename beats a guestinfo group (setup keeps the hub's group)")
def _():
    # Without this, confettictl-setup.sh's guestinfo loop writes the vCenter
    # group straight back over the one the dashboard just set, so the node is
    # never renamed and nothing says why.
    p = []
    need(grep(r"CONFETTI_HUB_RENAME=1", "hub/app/nodemgmt.py"),
         "nodemgmt's rename command must set CONFETTI_HUB_RENAME=1", p)
    need(grep(r'CONFETTI_HUB_RENAME:-\}" = "1"', "node/scripts/confettictl-setup.sh"),
         "setup must read CONFETTI_HUB_RENAME", p)
    need(grep(r"\.group-hub", "node/scripts/confettictl-setup.sh"),
         "setup must keep the hub's group (.group-hub marker) over guestinfo", p)
    return p


@check("R39", "asymmetry compare: mirrored path is quiet, different path is flagged, never raises")
def _():
    import importlib.util
    spec = importlib.util.spec_from_file_location("pc", "hub/app/pathchange.py")
    pc = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(pc)
    tr = lambda *a: "".join(" %d  %s  1 ms" % (i + 1, x) + chr(10) for i, x in enumerate(a))
    p = []
    # A-R1-R2-B: the shared link subnet appears both ways, only interfaces differ.
    fwd = tr("10.1.1.1", "10.0.12.2", "10.2.1.10")
    rev = tr("10.2.1.1", "10.0.12.1", "10.1.1.10")
    c = pc.compare_paths(fwd, "10.2.1.10", rev, "10.1.1.10")
    need(c.get("comparable") and not c.get("asymmetric"), "mirrored path flagged: %s" % c, p)
    c = pc.compare_paths(tr("10.1.1.1", "10.2.1.10"), "10.2.1.10", tr("10.2.1.1", "10.1.1.10"), "10.1.1.10")
    need(c.get("comparable") and not c.get("asymmetric"), "single router each way flagged: %s" % c, p)
    c = pc.compare_paths(fwd, "10.2.1.10", tr("10.2.1.1", "10.9.9.1", "10.8.8.1", "10.1.1.10"), "10.1.1.10")
    need(c.get("asymmetric") and len(c["reasons"]) == 2, "different path not flagged: %s" % c, p)
    c = pc.compare_paths(fwd, "10.2.1.10", tr("10.2.1.1", "*"), "10.1.1.10")
    need(c.get("comparable") is False, "unreached trace was compared", p)
    need(pc.compare_paths(None, None, 5, "x").get("comparable") is False, "bad input did not degrade", p)
    need(grep(r'"/api/asymmetry"', APP), "/api/asymmetry route missing", p)
    return p


@check("R42", "right-click menus: pages load ctxmenu.js, destructive actions confirm, data-* values are quote-safe, a click on a target header does not delete")
def _():
    # hub/static/ctxmenu.js is one file for the three pages. Every DELETE, push-update or
    # rule-removal call needs a confirm() just above it, so the row button and the menu item
    # both ask. A syslog line can hold a quote and esc() does not escape it: attributes on
    # data-ctx rows are filled with ctxMenu.attr(). Removing a static target is a menu item;
    # the old click-to-delete on the header must not come back.
    p = []
    for f in ("hub/static/ctxmenu.js", "hub/static/ctxmenu.css"):
        need(os.path.exists(f), "%s is missing" % f, p)
    for name in ("dashboard", "syslog", "timeline", "config"):
        f = "hub/templates/%s.html" % name
        src = read(f)
        need('href="/static/ctxmenu.css"' in src, "%s does not link /static/ctxmenu.css" % f, p)
        js_at = src.find('src="/static/ctxmenu.js"')
        need(js_at >= 0, "%s does not load /static/ctxmenu.js" % f, p)
        reg_at = src.find("ctxMenu.register(")
        need(reg_at < 0 or 0 <= js_at < reg_at, "%s: ctxmenu.js must load before the page calls ctxMenu.register" % f, p)
        used = set(re.findall(r"data-ctx=['\"](\w+)", src))
        reg = set(re.findall(r"ctxMenu\.register\([\"'](\w+)", src))
        for kind in sorted(used - reg):
            p.append("%s: data-ctx '%s' has no ctxMenu.register" % (f, kind))
        for kind in sorted(reg - used):
            p.append("%s: ctxMenu.register('%s') has no data-ctx row" % (f, kind))
        rows = src.splitlines()
        for n, line in enumerate(rows, 1):
            if "data-ctx" in line or (n > 1 and "data-ctx" in rows[n - 2]):
                if re.search(r"data-(?!src\b|dst\b)[\w-]+='\" \+ esc\(", line):
                    p.append("%s:%d data-* attribute filled with esc(), use ctxMenu.attr()" % (f, n))
            if re.search(r"method: ?\"DELETE\"|sendRule\(\"DELETE\"|/update\", ?\{method", line):
                if not any("confirm(" in rows[k] for k in range(max(0, n - 12), n)):
                    p.append("%s:%d deletes or pushes without a confirm() in the lines above it" % (f, n))
    dash = read("hub/templates/dashboard.html")
    need('closest("th[data-target]")' not in dash, "a click on a static target header deletes again", p)
    return p


@check("R43", "header shortcuts to the other Confetti projects: shared script, every page has the span and the Settings link, script never builds HTML")
def _():
    # hub/static/confetti-links.js is one file for traffic and topo. The URLs are link targets only:
    # validated on write (R43-live), set as href in the browser, never built into HTML, fetched only by the syslog pull.
    p = []
    js = read("hub/static/confetti-links.js")
    need("innerHTML" not in js and "document.write" not in js, "confetti-links.js must not build HTML from the URL", p)
    need("noopener" in js and "_blank" in js and "https?" in js, "confetti-links.js must open in a new tab with noopener and re-check http(s)", p)
    topo = "../confetti-topo/topo/static/confetti-links.js"
    if os.path.exists(topo):
        need(read(topo) == js, "confetti-links.js differs from confetti-topo's copy: keep the two identical", p)
    for name in ("dashboard", "syslog", "timeline", "config"):
        f = "hub/templates/%s.html" % name
        src = read(f)
        need('<span id="confetti-links"></span>' in src, "%s has no header span for the shortcut buttons" % f, p)
        need('src="/static/confetti-links.js"' in src, "%s does not load /static/confetti-links.js" % f, p)
        need('href="/config"' in src or name == "config", "%s has no Settings link" % f, p)
    dash = read("hub/templates/dashboard.html")
    need(dash.count('href="/config"') >= 5, "dashboard: Settings link missing from the header, side nav, Start menu, taskbar or Go menu (%d of 5)" % dash.count('href="/config"'), p)
    need(re.search(r'<a href="/config" data-key="(\w)">', dash) is not None, "dashboard: Go menu Settings item has no hotkey", p)
    need('<form id="links-form"' in read("hub/templates/config.html") and "/api/settings/links" in read("hub/templates/config.html"), "config page has no links form", p)
    need("requests" not in read(APP) and "urlopen" not in read(APP), "app.py must not fetch the project URLs itself (only syslog_pull.py may, opt-in)", p)
    return p


@check("R41", "Recent Changes console copy (hub/app/changes.py): flips, all-down collapse, exclusions, path rows")
def _():
    import importlib.util
    spec = importlib.util.spec_from_file_location("ch", "hub/app/changes.py")
    ch = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(ch)
    t = lambda m: "2026-10-14 10:%02d:00" % m
    row = lambda m, typ, ok, s="a", d="b": {"source": s, "target": d, "test_type": typ, "success": ok, "received_at": t(m)}
    p = []
    # ssh: pass -> fail -> pass; http stays up. Two flips, newest first.
    rows = [row(1, "ssh", 1), row(1, "http", 1), row(2, "ssh", 0), row(2, "http", 1), row(3, "ssh", 1), row(3, "http", 1)]
    c = ch.compute(rows, [], {}, set())
    need([(x["kind"], x.get("to")) for x in c] == [("flip", True), ("flip", False)], "ssh flips wrong: %s" % c, p)
    need(ch.text(c[1]) == "SSH: PASS -> FAIL" and ch.text(c[0]) == "SSH: FAIL -> PASS", "flip text wrong", p)
    # every type that ran fails in one batch: one all-down row; a lone type is an ordinary flip
    rows = [row(1, "ssh", 1), row(1, "http", 1), row(2, "ssh", 0), row(2, "http", 0)]
    c = ch.compute(rows, [], {}, set())
    need(len(c) == 1 and c[0]["kind"] == "all-down" and c[0]["count"] == 2, "all-down not collapsed: %s" % c, p)
    c = ch.compute([row(1, "pmtu", 1), row(2, "pmtu", 0)], [], {}, set())
    need(len(c) == 1 and c[0]["kind"] == "flip", "single-type batch was collapsed: %s" % c, p)
    # 4+ tests recovering in one batch collapse to one all-up row; 3 stay separate
    types = ["http", "ssh", "pmtu", "loss"]
    rows = [row(1, x, 0) for x in types] + [row(2, x, 1) for x in types]
    c = ch.compute(rows, [], {}, set())
    need(len(c) == 1 and c[0]["kind"] == "all-up" and c[0]["count"] == 4, "all-up not collapsed: %s" % c, p)
    rows = [row(1, x, 0) for x in types[:3]] + [row(2, x, 1) for x in types[:3]]
    need(len(ch.compute(rows, [], {}, set())) == 3, "3 recoveries were collapsed", p)
    # an excluded group pair is dropped; a path row is kept; the limit applies
    rows = [row(1, "ssh", 1), row(2, "ssh", 0)]
    path = [{"source": "a", "target": "b", "received_at": t(5), "detail": "hop 2: x -> y"}]
    need(ch.compute(rows, path, {"a": "g1", "b": "g2"}, {("g1", "g2")}) == [], "excluded pair was reported", p)
    c = ch.compute(rows, path, {"a": "g1", "b": "g2"}, set())
    need([x["kind"] for x in c] == ["path", "flip"], "path row missing or misordered: %s" % c, p)
    need(len(ch.compute(rows, path, {}, set(), 1)) == 1, "limit ignored", p)
    need(ch.compute(None, None, None, None) == [], "bad input did not degrade", p)
    need(grep(r'"/api/changes"', APP), "/api/changes route missing", p)
    need(grep(r"changes\.py", DASH), "dashboard no longer points at its Python copy", p)
    return p


@check("R37", "hub pages: every inline script parses")
def _():
    # One raw line break inside a JS string (a lost escape) kills the whole
    # script, so the matrix never renders. Needs node; nothing else parses JS.
    import shutil, subprocess, tempfile
    node = shutil.which("node")
    if not node:
        raise Skip("node not found")
    p = []
    for n in ("dashboard", "syslog", "timeline", "config"):
        f = "hub/templates/%s.html" % n
        for i, m in enumerate(re.finditer(r"<script>(.*?)</script>", read(f), re.S)):
            with tempfile.NamedTemporaryFile("w", suffix=".js", delete=False, encoding="utf-8") as t:
                t.write(m.group(1))
            r = subprocess.run([node, "--check", t.name], capture_output=True, text=True)
            os.unlink(t.name)
            if r.returncode:
                p.append("%s script #%d: %s" % (f, i, (r.stderr.strip().splitlines() or ["syntax error"])[-1]))
    return p


@check("R46", "Shuffle picks layouts fairly: on the timer and on a page load after the pick ran out, every layout can come up (the viewer's own too) and never the last one again")
def _():
    import shutil, subprocess, tempfile
    node = shutil.which("node")
    if not node:
        raise Skip("node not found")
    dash = read(DASH)
    head = re.search(r"<head>.*?<script>\n(.*?)</script>", dash, re.S)
    late = [s for s in re.findall(r"<script>(.*?)</script>", dash, re.S) if "function shuffleLayout" in s]
    if not head or len(late) != 1:
        return ["dashboard.html: the head script or the shuffleLayout script was not found"]
    script = "const head = %s;\nconst late = %s;\n" % (json.dumps(head.group(1)), json.dumps(late[0])) + r"""
const vm = require('vm');
const bad = [];
let now = 1e12;
const KEY = 'confetti-theme-shuffle';
function openPage(store, layouts) {
  const attrs = {};
  let timer = null;
  const quiet = () => {};
  const el = { getAttribute: (k) => (k in attrs ? attrs[k] : null), setAttribute: (k, v) => { attrs[k] = v; },
               removeAttribute: (k) => { delete attrs[k]; } };
  const ctx = {
    document: { documentElement: el, getElementById: () => null, querySelector: () => null, querySelectorAll: () => [],
                addEventListener: quiet, dispatchEvent: quiet, body: null, readyState: 'loading' },
    localStorage: { getItem: (k) => (k in store ? store[k] : null), setItem: (k, v) => { store[k] = String(v); },
                    removeItem: (k) => { delete store[k]; } },
    matchMedia: () => ({ matches: false, addEventListener: quiet }),
    setTimeout: (fn) => { timer = fn; return 1; }, clearTimeout: quiet, setInterval: quiet, Event: function () {},
    Date: { now: () => now }, Math, JSON, console, fetch: () => new Promise(quiet), addEventListener: quiet,
    location: {}, navigator: {},
  };
  ctx.window = ctx;
  vm.createContext(ctx);
  vm.runInContext(head, ctx);
  if (layouts && late) { vm.runInContext(late, ctx); }
  return { layout: () => attrs['data-layout'] || 'classic', fire: () => { const f = timer; timer = null; f(); } };
}
const expire = (store) => { now = JSON.parse(store[KEY]).until + 1; };
function judge(name, seen, repeats) {
  ['classic', 'retro95', 'msdos'].forEach((l) => { if (!seen[l]) { bad.push(name + ': ' + l + ' is never picked'); } });
  if (repeats) { bad.push(name + ': the same layout twice in a row, ' + repeats + ' times'); }
}
function run(name, own, step) {
  const store = { 'confetti-theme': 'shuffle', 'confetti-layout': own };
  let page = openPage(store, true), was = page.layout(), repeats = 0;
  const seen = {};
  for (let i = 0; i < 600; i++) {
    page = step(store, page);
    const shown = page.layout();
    seen[shown] = true;
    if (shown === was) { repeats++; }
    was = shown;
  }
  judge(name, seen, repeats);
}
run('timer', 'classic', (store, page) => { expire(store); page.fire(); return page; });
for (const own of ['classic', 'msdos']) {
  run('page load, own layout ' + own, own, (store) => { expire(store); return openPage(store, true); });
  // two picks are made on pages that show no layouts, then a page that does is opened
  run('pick made on a page without layouts, own layout ' + own, own,
      (store) => { expire(store); openPage(store, false); expire(store); openPage(store, false); return openPage(store, true); });
}
console.log(JSON.stringify(bad));
"""
    with tempfile.NamedTemporaryFile("w", suffix=".js", delete=False, encoding="utf-8") as t:
        t.write(script)
    try:
        r = subprocess.run([node, t.name], capture_output=True, text=True, timeout=120)
    finally:
        os.unlink(t.name)
    if r.returncode:
        return ["the dashboard's theme scripts did not run: " + r.stderr.strip()[:300]]
    return json.loads(r.stdout.strip().splitlines()[-1])


@check("R32", "flapping: same threshold on dashboard and node, flap_note never fails a cycle")
def _():
    p = []
    dash = re.search(r"var FLAP_MIN_FLIPS = (\d+)", read(DASH))
    node = re.search(r"^FLAP_MIN_FLIPS=(\d+)", read(CYCLE), re.M)
    need(dash and node and dash.group(1) == node.group(1),
         "FLAP_MIN_FLIPS differs: dashboard %s, node %s" % (dash and dash.group(1), node and node.group(1)), p)
    for fn in ("flap_note", "result_cell"):
        need(re.search(r"return 0\s*\n\}", sh_func(CYCLE, fn)),
             "%s must end with 'return 0' (a cycle must never fail on the console table)" % fn, p)
    calls = re.findall(r'result_cell "\$\w+" (?:bool|loss)(?: "[^"]+")?\)', read(CYCLE))
    need(len(calls) == 8 and all('"' in c.split(" ", 3)[-1] for c in calls),
         "all 8 console cells (4 mesh, 4 static) must pass a flap key to result_cell; found %d calls" % len(calls), p)
    need(grep(r"case \"\$ROWS\" in", CYCLE) and grep(r"= flapping", CYCLE),
         "console footer note for ~ is gone", p)
    need(grep(r"flapLookup\[src", DASH), "renderIndicators no longer reads flapLookup", p)
    need("ruleFor(" in py_text_between(read(DASH), "function flapMap", "function changeText"),
         "flapMap no longer skips excluded pairs", p)
    return p


@check("R32-run", "flap_note: flags the 5th flip, stays quiet when steady, history capped at 60")
def _():
    if not shutil.which("sh") or not shutil.which("jq"):
        raise Skip("needs sh and jq on PATH")
    tmp = tempfile.mkdtemp(prefix="confetti-flap-").replace("\\", "/")
    try:
        script = ("FLAP_DIR=%s\nFLAP_MIN_FLIPS=%s\n%s\n"
                  "for s in true false true false true false; do flap_note flip \"{\\\"success\\\":$s}\"; echo '|'; done\n"
                  "for i in 1 2 3 4 5 6 7 8; do flap_note steady '{\"success\":true}'; echo '|'; done\n"
                  "i=0; while [ $i -lt 70 ]; do flap_note cap \"{\\\"success\\\":$((i %% 2 == 0))}\" >/dev/null; i=$((i+1)); done\n"
                  % (tmp, re.search(r"^FLAP_MIN_FLIPS=(\d+)", read(CYCLE), re.M).group(1), sh_func(CYCLE, "flap_note")))
        out = subprocess.run(["sh", "-c", script], capture_output=True, text=True, timeout=60)
        marks = [m.strip() for m in out.stdout.split("|")][:-1]
        p = []
        need(out.returncode == 0, "flap_note script exited %d: %s" % (out.returncode, out.stderr[:200]), p)
        need(marks[:6] == ["", "", "", "", "", "~"], "alternating samples gave %s, want ~ only on the 6th" % marks[:6], p)
        need(set(marks[6:]) == {""}, "steady passes were flagged: %s" % marks[6:], p)
        cap = open(tmp + "/cap").read().strip() if os.path.exists(tmp + "/cap") else ""
        need(len(cap) == 60, "history is %d long, want 60" % len(cap), p)
        return p
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


# ============================================================ live tier

def http(method, url, body=None, raw=None):
    data = raw if raw is not None else (json.dumps(body).encode() if body is not None else None)
    req = urllib.request.Request(url, data=data, method=method,
                                 headers={"Content-Type": "application/json"} if data else {})
    try:
        with urllib.request.urlopen(req, timeout=15) as r:
            return r.status, r.read().decode()
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode()


def free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


SYSLOG_CORE = "hub/app/syslog_core.py"
SYSLOG_CASES = "dev/samples/syslog_cases.json"
SYSLOG_PULL = "hub/app/syslog_pull.py"
# The other two repos: (repo directory, the directory in it that holds syslog_core.py)
SYSLOG_SIBLINGS = (("../confetti-topo", "topo/app"),)


def _syslog_core():
    spec = importlib.util.spec_from_file_location("syslog_core", SYSLOG_CORE)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@check("R44", "syslog_core: every fixture line parses as expected, a copy pulled from another server is stored once, two local repeats are both kept")
def _():
    # syslog_core.py is the SAME file in confetti-traffic and here. It imports no
    # app code, so this check needs no app packages.
    p = []
    sc = _syslog_core()
    cases = json.loads(read(SYSLOG_CASES))["cases"]
    need(len(cases) >= 9, "dev/samples/syslog_cases.json lost cases", p)
    for c in cases:
        got = sc.parse(c["raw"], c["source_ip"])
        need(got["raw"] == c["raw"] and got["source_ip"] == c["source_ip"], "%s: raw or source_ip changed" % c["name"], p)
        for k, v in c["expect"].items():
            need(got[k] == v, "%s: %s expected %r, got %r" % (c["name"], k, v, got[k]), p)
    for raw in ("", " ", "<>", "<999>x", "<1>1 2026-01-01T00:00:00Z"):
        try:
            sc.parse(raw, "192.0.2.1")
        except Exception as e:
            p.append("parse(%r) raised %r; it must never raise" % (raw, e))

    db = sqlite3.connect(":memory:")
    db.execute("CREATE TABLE syslog (id INTEGER PRIMARY KEY AUTOINCREMENT, received_at TEXT NOT NULL, "
               "source_ip TEXT NOT NULL, host TEXT, facility INTEGER, severity INTEGER, mnemonic TEXT, "
               "device_time TEXT, message TEXT, raw TEXT)")
    sc.migrate(db)
    sc.migrate(db)          # twice: must be harmless
    cols = [r[1] for r in db.execute("PRAGMA table_info(syslog)")]
    need({"origin", "origin_id", "msg_hash"} <= set(cols), "migrate() did not add the extra columns: %r" % cols, p)
    rec = sc.parse("<189>Nov 18 10:15:02 R1 %LINK-3-UPDOWN: Interface Gi1, changed state to down", "192.0.2.1")
    t0 = "2026-11-18 10:00:00"
    a = sc.insert(db, rec, t0)
    b = sc.insert(db, rec, "2026-11-18 10:00:02")
    need(a and b, "two identical messages this server received itself must both be kept (a real repeat)", p)
    pulled = dict(rec, received_at="2026-11-18T10:00:01Z")
    need(sc.insert(db, pulled, t0, origin="topo", origin_id=7) is None,
         "a copy pulled from another server within the window must not be stored again", p)
    later = dict(rec, received_at="2026-11-18T10:05:00Z")
    need(sc.insert(db, later, t0, origin="topo", origin_id=8) is not None,
         "the same text five minutes later is a new message and must be stored", p)
    need(sc.insert(db, later, t0, origin="topo", origin_id=8) is None,
         "the same (origin, origin_id) twice must store once", p)
    other = sc.parse(rec["raw"], "192.0.2.2")
    need(sc.insert(db, dict(other, received_at="2026-11-18T10:05:01Z"), t0, origin="traffic", origin_id=1) is not None,
         "the same line from a different source IP is a different message", p)
    first_pull = sc.insert(db, dict(rec, received_at="2026-11-18T11:00:00Z"), t0, origin="topo", origin_id=9)
    need(first_pull is not None and sc.insert(db, rec, "2026-11-18 11:00:03") is None,
         "a local copy arriving just after a pulled copy must not be stored again", p)
    need(sc.insert(db, dict(rec, received_at="2026-11-18T11:00:02Z"), t0, origin="traffic", origin_id=3) is None,
         "a copy pulled from a second server must not duplicate one pulled from the first", p)
    n = db.execute("SELECT COUNT(*) FROM syslog").fetchone()[0]
    db.rollback()
    need(db.execute("SELECT COUNT(*) FROM syslog").fetchone()[0] == 0 and n > 0,
         "insert() must not commit (the caller does)", p)
    need(".commit(" not in read(SYSLOG_CORE), "syslog_core.py must never call commit (the caller does)", p)
    need("syslog_core.insert" in read("hub/app/syslog_server.py"), "syslog_server.py must store through syslog_core.insert", p)
    need("syslog_core.migrate" in read("hub/app/app.py"), "init_db must call syslog_core.migrate", p)
    return p


def _lf_bytes(path):
    with open(path, "rb") as f:
        return f.read().replace(b"\r\n", b"\n")


@check("R44-sync", "syslog_core.py, syslog_pull.py and syslog_cases.json are byte-identical in confetti-traffic and confetti-topo")
def _():
    p = []
    for repo, appdir in SYSLOG_SIBLINGS:
        if not os.path.isdir(repo):
            raise Skip("%s is not next to this repo, cannot compare" % repo)
        for mine, theirs in ((SYSLOG_CORE, os.path.join(repo, appdir, "syslog_core.py")),
                             (SYSLOG_PULL, os.path.join(repo, appdir, "syslog_pull.py")),
                             (SYSLOG_CASES, os.path.join(repo, "dev/samples/syslog_cases.json"))):
            if not os.path.exists(theirs):
                p.append("%s does not exist" % theirs)
                continue
            need(_lf_bytes(mine) == _lf_bytes(theirs), "%s differs from %s" % (mine, theirs), p)
    return p


def _syslog_pull_engine(sc, sp, conn, get, put, peer, p, token=None):
    """The pull rules (the syslog pull constraint), against a fake peer server on 127.0.0.1. The same helper is in
    all three regress.py files; the caller passes its own settings get/put and the peer's name."""
    import http.server
    import threading

    state = {"rows": [], "max": 0, "mode": "ok", "seen": []}

    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            state["seen"].append((self.path, self.headers.get("Authorization")))
            if state["mode"] == "500":
                self.send_response(500)
                self.end_headers()
                return
            if state["mode"] == "redirect":
                self.send_response(302)
                self.send_header("Location", "http://127.0.0.1:%d/followed" % self.server.server_address[1])
                self.end_headers()
                return
            after = int(re.search(r"after_id=(\d+)", self.path).group(1))
            def newer(r):
                return not (isinstance(r, dict) and isinstance(r.get("id"), int)) or r["id"] > after
            body = json.dumps([r for r in state["rows"] if newer(r)]).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            if state["mode"] != "nomax":
                self.send_header("X-Syslog-Max-Id", str(state["max"]))
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    url = "http://127.0.0.1:%d" % server.server_address[1]
    sp.status.clear()

    def row(i, text, ip="192.0.2.1", at="2026-11-18T10:00:00Z"):
        r = sc.parse("<189>Nov 18 10:00:00 R1 %LINK-3-UPDOWN: " + text, ip)
        r.update(id=i, received_at=at, origin="local")
        return r

    def stored():
        return conn.execute("SELECT COUNT(*) FROM syslog WHERE origin = ?", (peer,)).fetchone()[0]

    def pull():
        return sp.pull_server(conn, peer, get, put, dedup_s=10)
    try:
        put(conn, "url_" + peer, url)
        if token:
            put(conn, "syslog_token_" + peer, token)
        conn.commit()
        need(pull() is None and state["seen"] == [], "a server that is not switched on was contacted", p)

        put(conn, "syslog_pull_" + peer, "1")
        conn.commit()
        state["rows"] = [row(i, "old %d" % i) for i in range(1, 6)]
        state["max"] = 5
        need(pull() == 0 and stored() == 0 and get(conn, "syslog_cursor_" + peer) == "5",
             "switching on must start from the newest message and copy no history (cursor %r)" % get(conn, "syslog_cursor_" + peer), p)

        state["rows"] += [row(i, "new %d" % i) for i in (6, 7, 8)]
        state["max"] = 8
        need(pull() == 3 and stored() == 3 and get(conn, "syslog_cursor_" + peer) == "8",
             "the next pull must store the 3 new rows and move the cursor to 8 (stored %d)" % stored(), p)
        path, auth = state["seen"][-1]
        need(path.startswith("/api/syslog?after_id=5&origin=local"), "the pull must ask for after_id=N&origin=local only: %s" % path, p)
        if token:
            need(auth == "Bearer " + token and token not in path, "the token must travel in the Authorization header, never in the URL", p)
        else:
            need(auth is None, "no token is set, but an Authorization header was sent", p)
        got = conn.execute("SELECT origin_id, origin, host, mnemonic FROM syslog WHERE origin = ? ORDER BY origin_id", (peer,)).fetchall()
        need([tuple(g)[:2] for g in got] == [(6, peer), (7, peer), (8, peer)] and got[0][2] == "R1" and got[0][3] == "%LINK-3-UPDOWN",
             "pulled rows must keep origin, origin_id and the parsed fields: %r" % ([tuple(g) for g in got],), p)

        # the same device line, received here and also pulled: stored once
        sc.insert(conn, sc.parse("<189>Nov 18 10:00:00 R1 %LINK-3-UPDOWN: dup", "192.0.2.5"), "2026-11-18 10:00:00")
        conn.commit()
        state["rows"].append(row(9, "dup", ip="192.0.2.5", at="2026-11-18T10:00:03Z"))
        state["max"] = 9
        need(pull() == 0 and stored() == 3 and get(conn, "syslog_cursor_" + peer) == "9",
             "a message this server already has must not be stored again, but the cursor moves on", p)

        # the other server was reset: its newest id is below our cursor
        state["rows"] = [row(1, "after the reset")]
        state["max"] = 1
        need(pull() == 1 and get(conn, "syslog_cursor_" + peer) == "1", "a reset peer must restart the cursor at 0 and pull again", p)

        # a failing peer: nothing stored, cursor kept, the error is shown, other servers are not affected.
        # It has a new row, so a client that did not refuse the answer would store it.
        state["rows"] = [row(1, "after the reset"), row(2, "while failing", at="2026-11-18T10:03:00Z")]
        state["max"] = 2
        for mode in ("500", "nomax", "redirect"):
            state["mode"] = mode
            before = (stored(), get(conn, "syslog_cursor_" + peer))
            sp.status.clear()
            pull()
            need((stored(), get(conn, "syslog_cursor_" + peer)) == before, "mode %s changed the stored rows or the cursor" % mode, p)
            need(sp.status.get(peer, {}).get("last_error"), "mode %s: the error was not recorded" % mode, p)
        state["mode"] = "ok"
        seen_before = len(state["seen"])
        for q in state["seen"]:
            need("/followed" not in q[0], "a redirect was followed", p)

        # junk rows are skipped, a good row after them is stored
        state["rows"] = ["junk", {"id": "7"}, {"id": 10, "source_ip": "192.0.2.1"}, row(11, "good", at="2026-11-18T10:05:00Z")]
        state["max"] = 11
        need(pull() == 1 and get(conn, "syslog_cursor_" + peer) == "11", "rows that are not usable must be skipped, not stop the pull", p)
        need(len(state["seen"]) > seen_before, "the fake peer was not asked", p)

        for bad in ("file:///etc/passwd", "ftp://127.0.0.1/", "http://user:pw@127.0.0.1/", "127.0.0.1"):
            try:
                sc.fetch(bad, 0)
                p.append("fetch() accepted %r; only http(s) addresses without a user name may be fetched" % bad)
            except ValueError:
                pass
    finally:
        server.shutdown()
        server.server_close()


def run_live():
    tmp = tempfile.mkdtemp(prefix="confetti-regress-")
    hub_dir = os.path.join(tmp, "hub")
    shutil.copytree("hub", hub_dir, ignore=shutil.ignore_patterns("__pycache__", "agent", "*.db*"))
    os.makedirs(os.path.join(hub_dir, "agent"))
    for s in (REGISTER, CYCLE):
        shutil.copy(s, os.path.join(hub_dir, "agent"))
    port, sport = free_port(), free_port()
    db = os.path.join(tmp, "hub.db")
    env = dict(os.environ, HUB_DB_PATH=db, HUB_PORT=str(port), HUB_SYSLOG_PORT=str(sport),
               PYTHONDONTWRITEBYTECODE="1")
    log = open(os.path.join(tmp, "hub.log"), "w")
    proc = subprocess.Popen([sys.executable, "serve.py"], cwd=hub_dir, env=env, stdout=log, stderr=log)
    base = "http://127.0.0.1:%d" % port
    try:
        for _ in range(50):
            try:
                if http("GET", base + "/api/time")[0] == 200:
                    break
            except Exception:
                time.sleep(0.2)
        else:
            for cid, desc in LIVE:
                results.append(("NOT RUN", cid, desc, ["scratch hub did not start; see its log"]))
            return
        live_checks(base, db, tmp)
    finally:
        proc.kill()
        proc.wait()
        log.close()
        shutil.rmtree(tmp, ignore_errors=True)


LIVE = [("T2-live", "real node cycle posts to a live hub"),
        ("R2-live", "timestamps leave the hub as ISO-8601 Z"),
        ("R9-live", "hub still rejects latency_ms 0000"),
        ("R33-live", "group override beats register, drives mesh rules, dies with the endpoint"),
        ("R34-live", "/endpoints stays a bare array with the keys confetti-topo imports"),
        ("R18-live", "syslog window and filter input"),
        ("R19-live", "null row keeps the batch; bad bodies get 400"),
        ("R21", "/api/time answers 200 on every chrony failure"),
        ("R45", "syslog pull: off until switched on, starts from now, one request shape, skips duplicates, survives a bad or reset peer, never follows redirects or non-http URLs, token only in a header and never returned, serves only its own device rows"),
        ("R22-live", "correlation window round trip"),
        ("R41-live", "/api/changes answers JSON and plain text"),
        ("R29-live", "every hub page answers 200 and links to the others"),
        ("R43-live", "other Confetti project's URL: http(s) only, refused values change nothing, empty clears, nodes' /settings unchanged")]


def live_checks(base, db, tmp):
    import sqlite3
    from datetime import datetime, timedelta, timezone

    @check("T2-live", "real node cycle posts to a live hub")
    def _():
        if not shutil.which("sh") or not shutil.which("curl") or not shutil.which("jq"):
            raise Skip("needs sh, curl and jq on PATH")
        p = []
        for name, ip in (("rt-node-a", "10.99.1.11"), ("rt-node-b", "10.99.1.12")):
            nd = os.path.join(tmp, "nodes", name).replace("\\", "/")
            os.makedirs(nd + "/run")
            with open(nd + "/config", "w", newline="\n") as f:
                f.write("HUB_URL=%s\nGROUP_NAME=rt\nSUBNET=10.99.1.0/24\nENABLE_SMB=true\n"
                        "ENABLE_SMTP=true\nDNS_SERVER=10.99.1.53\nDNS_QUERY=example.com\n"
                        "CONSOLE_OUTPUT=false\nAGENT_AUTOUPDATE=false\n" % base)
            # Only the OS-root paths are redirected; script logic is unmodified.
            subs = {REGISTER: [("CONFIG", nd + "/config")],
                    CYCLE: [("CONFIG", nd + "/config"), ("LOCK_DIR", nd + "/run/lock"),
                            ("TRACEROUTE_STAMP", nd + "/run/last-traceroute")]}
            for src, pairs in subs.items():
                text = read(src)
                for var, val in pairs:
                    text, k = re.subn(r'^%s="/[^"]*"' % var, '%s="%s"' % (var, val), text, count=1, flags=re.M)
                    need(k == 1, "%s: could not redirect %s" % (src, var), p)
                with open(nd + "/" + os.path.basename(src), "w", newline="\n") as f:
                    f.write(text)
            env = dict(os.environ, PATH=os.path.join(ROOT, "dev", "shims") + os.pathsep + os.environ["PATH"],
                       DEV_HOSTNAME=name, DEV_IP=ip, SNAPSHOT_FILE=nd + "/run/last-cycle.txt")
            for script in ("confettictl-register.sh", "confettictl-register.sh", "confettictl-test-cycle.sh"):
                r = subprocess.run(["sh", nd + "/" + script], env=env, capture_output=True, text=True, timeout=240)
                if script == "confettictl-test-cycle.sh" and r.returncode:
                    p.append("%s confettictl-test-cycle.sh exit %d: %s" % (name, r.returncode, (r.stdout + r.stderr)[-400:]))
        code, body = http("GET", base + "/api/results?minutes=10")
        rows = json.loads(body) if code == 200 else []
        for name in ("rt-node-a", "rt-node-b"):
            mine = [r for r in rows if r.get("source_hostname") == name or r.get("source") == name]
            need(mine, "no results from %s reached the hub (strict JSON parse or push failed)" % name, p)
        bad = {r.get("test_type") for r in rows} - TEST_TYPES
        need(not bad, "unknown test types stored: %s" % sorted(bad), p)
        return p

    @check("R2-live", "timestamps leave the hub as ISO-8601 Z")
    def _():
        p = []
        rows = json.loads(http("GET", base + "/api/results?minutes=10")[1])
        eps = json.loads(http("GET", base + "/endpoints")[1])
        if not rows or not eps:
            raise Skip("no results/endpoints from the node cycle")
        need(all(r["received_at"].endswith("Z") for r in rows), "/api/results received_at not ISO-Z", p)
        need(all(e["last_seen"].endswith("Z") for e in eps), "/endpoints last_seen not ISO-Z", p)
        r0 = rows[0]
        src = r0.get("source_hostname") or r0.get("source")
        pair = json.loads(http("GET", "%s/api/results/%s/%s" % (base, src, r0["target_hostname"]))[1])
        need(pair and all(r["received_at"].endswith("Z") for r in pair), "pair route received_at not ISO-Z", p)
        return p

    @check("R9-live", "hub still rejects latency_ms 0000")
    def _():
        raw = (b'{"source":"rt9","results":[{"target_hostname":"a","target_ip":"1",'
               b'"test_type":"ssh","success":true,"latency_ms":0000}]}')
        code = http("POST", base + "/results", raw=raw)[0]
        return [] if code == 400 else ["latency_ms:0000 returned %d, want 400" % code]

    @check("R19-live", "null row keeps the batch; bad bodies get 400")
    def _():
        p = []
        batch = {"source": "rt19", "results": [
            {"target_hostname": "a", "target_ip": "1", "test_type": "ssh", "success": True},
            {"target_hostname": None, "target_ip": None, "test_type": "http", "success": False},
            {"target_hostname": "c", "target_ip": "3", "test_type": "pmtu", "success": True}]}
        code = http("POST", base + "/results", batch)[0]
        need(code == 200, "null-row batch returned %d, want 200" % code, p)
        rows = json.loads(http("GET", base + "/api/results?minutes=10")[1])
        n = len([r for r in rows if (r.get("source_hostname") or r.get("source")) == "rt19"])
        need(n == 3, "null-row batch stored %d rows, want 3" % n, p)
        for raw in (b"[]", b'{"results":"nope"}', b"[42]", b"{not json"):
            c = http("POST", base + "/results", raw=raw)[0]
            need(c == 400, "body %r returned %d, want 400" % (raw, c), p)
        return p

    @check("R30-live", "mesh rules filter /endpoints?for= and fail open to full mesh")
    def _():
        p = []
        hosts = (("rt30a", "rt30-g1"), ("rt30b", "rt30-g1"), ("rt30c", "rt30-g2"))
        for h, g in hosts:
            http("POST", base + "/register", {"hostname": h, "ip": "10.30.0.1",
                                              "subnet": "10.30.0.0/24", "group_name": g})

        def names(q):
            code, body = http("GET", base + "/endpoints" + q)
            rows = json.loads(body) if code == 200 else None
            need(isinstance(rows, list), "/endpoints%s is not a bare array" % q, p)
            return {r["hostname"] for r in rows or []} & {"rt30a", "rt30b", "rt30c"}

        code = http("POST", base + "/mesh-rules", {"group_a": "rt30-g2", "group_b": "rt30-g1"})[0]
        need(code == 200, "POST /mesh-rules returned %d" % code, p)
        need(names("?for=rt30a") == {"rt30a", "rt30b"}, "?for=rt30a still lists the excluded group", p)
        need(names("?for=rt30c") == {"rt30c"}, "?for=rt30c lists peers from the excluded group", p)
        need(len(names("")) == 3, "/endpoints without for= is filtered", p)
        need(len(names("?for=nobody-here")) == 3, "unknown for= host is filtered (must be full mesh)", p)
        for raw in (b"[]", b'{"group_a":"","group_b":"x"}', b'{"group_a":1,"group_b":"x"}',
                    json.dumps({"group_a": "x" * 65, "group_b": "y"}).encode(), b"{not json"):
            c = http("POST", base + "/mesh-rules", raw=raw)[0]
            need(c == 400, "POST /mesh-rules %r returned %d, want 400" % (raw[:40], c), p)
        c = http("DELETE", base + "/mesh-rules?a=rt30-g1&b=rt30-g2")[0]
        need(c == 200, "DELETE /mesh-rules returned %d" % c, p)
        need(names("?for=rt30a") == {"rt30a", "rt30b", "rt30c"}, "rule removal did not restore full mesh", p)
        c = http("DELETE", base + "/mesh-rules?a=rt30-g1&b=rt30-g2")[0]
        need(c == 404, "deleting a missing rule returned %d, want 404" % c, p)
        for h, _g in hosts:
            http("DELETE", base + "/endpoints/" + h)
        return p

    @check("R33-live", "group override beats register, drives mesh rules, dies with the endpoint")
    def _():
        p = []
        hosts = ("rt33a", "rt33b")

        def reg(h, g):
            http("POST", base + "/register", {"hostname": h, "ip": "10.33.0.1",
                                              "subnet": "10.33.0.0/24", "group_name": g})

        def row(h):
            rows = json.loads(http("GET", base + "/endpoints")[1])
            return next((r for r in rows if r["hostname"] == h), {})

        def peers(h):
            rows = json.loads(http("GET", base + "/endpoints?for=" + h)[1])
            return {r["hostname"] for r in rows} & set(hosts)

        for h in hosts:
            reg(h, "rt33-g1")
        c = http("POST", base + "/api/nodes/rt33b/group", {"group": "rt33-g2"})[0]
        need(c == 200, "POST group override returned %d" % c, p)
        r = row("rt33b")
        need((r.get("group_name"), r.get("group_overridden"), r.get("group_registered")) ==
             ("rt33-g2", True, "rt33-g1"), "override not applied in /endpoints: %s" % r, p)
        reg("rt33b", "rt33-g1")
        need(row("rt33b").get("group_name") == "rt33-g2", "a re-register overwrote the override", p)
        # Mesh rules read the overridden group: same registered group, so only the override can exclude.
        http("POST", base + "/mesh-rules", {"group_a": "rt33-g1", "group_b": "rt33-g2"})
        need(peers("rt33a") == {"rt33a"}, "mesh rule did not follow the override", p)
        http("DELETE", base + "/mesh-rules?a=rt33-g1&b=rt33-g2")
        for raw in (b"[]", b"{not json", json.dumps({"group": "x" * 65}).encode(),
                    json.dumps({"group": "bad\x07group"}).encode()):
            c = http("POST", base + "/api/nodes/rt33b/group", raw=raw)[0]
            need(c == 400, "bad group body %r returned %d, want 400" % (raw[:30], c), p)
        need(row("rt33b").get("group_name") == "rt33-g2", "a rejected request changed the override", p)
        c = http("POST", base + "/api/nodes/rt33-nobody/group", {"group": "x"})[0]
        need(c == 404, "unknown host returned %d, want 404" % c, p)
        # rename=true: the group still saves, the node is never queued for an
        # unsafe group, an empty one, or a node that doesn't report managed.
        for g in ("rt33 g3", "rt33;id", ""):
            c, b = http("POST", base + "/api/nodes/rt33b/group", {"group": g, "rename": True})
            need(c == 200 and json.loads(b).get("rename") == "skipped",
                 "rename of group %r was not skipped: %d %s" % (g, c, b[:80]), p)
        c, b = http("POST", base + "/api/nodes/rt33b/group", {"group": "rt33-g2", "rename": True})
        need(json.loads(b).get("rename") == "skipped", "rename queued for a node not reporting managed", p)
        http("POST", base + "/api/nodes/rt33b/group", {"group": ""})
        r = row("rt33b")
        need((r.get("group_name"), r.get("group_overridden")) == ("rt33-g1", False),
             "an empty group did not clear the override: %s" % r, p)
        http("POST", base + "/api/nodes/rt33b/group", {"group": "rt33-g2"})
        http("DELETE", base + "/endpoints/rt33b")
        reg("rt33b", "rt33-g1")
        need(row("rt33b").get("group_overridden") is False, "override survived DELETE /endpoints", p)
        for h in hosts:
            http("DELETE", base + "/endpoints/" + h)
        return p

    @check("R34-live", "/endpoints stays a bare array with the keys confetti-topo imports")
    def _():
        # confetti-topo (companion repo) reads hostname, ip and
        # group_name from every element and iterate the body directly; see
        # CLAUDE.md "Companion projects".
        p = []
        http("POST", base + "/register", {"hostname": "rt34a", "ip": "10.34.0.1",
                                          "subnet": "10.34.0.0/24", "group_name": "rt34"})
        rows = json.loads(http("GET", base + "/endpoints")[1])
        need(isinstance(rows, list), "/endpoints is not a bare array", p)
        mine = next((r for r in rows if r.get("hostname") == "rt34a"), None)
        need(mine is not None, "the registered node is missing from /endpoints", p)
        if mine is not None:
            need({"hostname", "ip", "group_name"} <= set(mine),
                 "/endpoints row lost a key topo imports: has %s" % sorted(mine), p)
        # gateway (confetti-topo draws it): a real IPv4 comes back, anything else is null
        gw = {}
        for sent in ("10.34.0.254", "not-an-ip", "10.34.0.999", 7, None):
            http("POST", base + "/register", {"hostname": "rt34a", "ip": "10.34.0.1", "subnet": "10.34.0.0/24",
                                              "group_name": "rt34", "gateway": sent})
            rows = json.loads(http("GET", base + "/endpoints")[1])
            gw[sent] = next(r for r in rows if r["hostname"] == "rt34a").get("gateway", "MISSING")
        need(gw["10.34.0.254"] == "10.34.0.254", "a valid gateway was not returned: %r" % gw, p)
        need(all(gw[k] is None for k in ("not-an-ip", "10.34.0.999", 7, None)), "a bad gateway was stored: %r" % gw, p)
        http("DELETE", base + "/endpoints/rt34a")
        return p

    @check("R18-live", "syslog window and filter input")
    def _():
        p = []
        http("GET", base + "/api/syslog?minutes=5")
        q = "from=1970-01-01T00:00:00Z&to=1970-01-02T00:00:00Z"
        con = sqlite3.connect(db)
        now = datetime.now(timezone.utc)
        con.execute("INSERT INTO syslog (received_at,source_ip,host,message) VALUES (?,?,?,?)",
                    (now.strftime("%Y-%m-%d %H:%M:%S"), "10.0.0.9", "RT18", "now"))
        con.commit()
        con.close()
        rows = json.loads(http("GET", base + "/api/syslog?minutes=5")[1])
        need(rows and rows[0]["received_at"].endswith("Z"), "/api/syslog received_at not ISO-Z", p)
        n = len(json.loads(http("GET", base + "/api/syslog?" + q)[1]))
        need(n == 0, "a 1970 window returned %d rows (format bug)" % n, p)
        for a in ("severity=xyz", "severity=all", "minutes=abc", "limit=abc", "from=garbage"):
            c = http("GET", base + "/api/syslog?" + a)[0]
            need(c == 200, "/api/syslog?%s returned %d" % (a, c), p)
        return p

    @check("R22-live", "correlation window round trip")
    def _():
        pin = int(re.search(r"SYSLOG_PIN_MINUTES *= *(\d+)", read(DASH)).group(1))
        now = datetime.now(timezone.utc)
        con = sqlite3.connect(db)
        con.execute("DELETE FROM syslog")
        con.executemany("INSERT INTO syslog (received_at,source_ip,host,message) VALUES (?,?,?,?)",
                        [(now.strftime("%Y-%m-%d %H:%M:%S"), "10.0.0.1", "SW1", "inside"),
                         ((now - timedelta(minutes=30)).strftime("%Y-%m-%d %H:%M:%S"), "10.0.0.2", "SW2", "outside")])
        con.commit()
        con.close()
        z = lambda t: t.strftime("%Y-%m-%dT%H:%M:%SZ")
        frm, to = z(now - timedelta(minutes=pin)), z(now + timedelta(minutes=pin))
        shifted = now - timedelta(minutes=pin) + timedelta(hours=2)
        offset = urllib.request.quote(shifted.strftime("%Y-%m-%dT%H:%M:%S") + "+02:00")
        n = lambda qs: len(json.loads(http("GET", base + "/api/syslog?" + qs)[1]))
        got = [n("from=%s&to=%s" % (frm, to)), n("from=%s&to=%s&host=SW1" % (frm, to)),
               n("from=%s&to=%s&host=SW2" % (frm, to)), n("from=%s&to=%s" % (z(shifted), to)),
               n("from=%s&to=%s" % (offset, to))]
        return [] if got == [1, 1, 0, 0, 1] else ["counts %s, want [1, 1, 0, 0, 1]" % got]

    @check("R41-live", "/api/changes answers JSON and plain text")
    def _():
        code, body = http("GET", base + "/api/changes?minutes=60")
        code2, text = http("GET", base + "/api/changes?format=text&ip=1")
        p = []
        need(code == 200 and isinstance(json.loads(body), list), "/api/changes JSON: %s" % code, p)
        need(code2 == 200, "/api/changes?format=text: %s" % code2, p)
        # The script polls with if_id: unchanged means an empty 304, new data a full answer.
        with urllib.request.urlopen(base + "/api/changes?format=text", timeout=15) as r:
            rid = r.headers.get("X-Results-Id")
        need(rid is not None, "text answer has no X-Results-Id", p)
        code3, body3 = http("GET", base + "/api/changes?format=text&if_id=" + str(rid))
        need(code3 == 304 and body3 == "", "if_id of the newest result did not give an empty 304: %s" % code3, p)
        code4, _ = http("GET", base + "/api/changes?format=text&if_id=0")
        need(code4 == 200, "if_id of an old id did not give a full answer: %s" % code4, p)
        return p

    @check("R29-live", "every hub page answers 200 and links to the others")
    def _():
        pages = {"/": ("/syslog", "/timeline", "/config"), "/syslog": ("/", "/timeline", "/config"), "/timeline": ("/", "/syslog", "/config"),
                 "/config": ("/", "/syslog", "/timeline")}
        p = []
        for path, links in pages.items():
            code, body = http("GET", base + path)
            if code != 200:
                p.append("%s answered %s" % (path, code))
                continue
            for link in links:
                if 'href="%s"' % link not in body:
                    p.append("%s has no nav link to %s" % (path, link))
        return p

    @check("R43-live", "other Confetti project's URL: http(s) only, refused values change nothing, empty clears, nodes' /settings unchanged")
    def _():
        p = []
        url = base + "/api/settings/links"
        get = lambda: json.loads(http("GET", url)[1])
        nodes_before = http("GET", base + "/settings")[1]
        need(get() == {"topo": ""}, "nothing set yet: %r" % get(), p)
        c, b = http("PUT", url, {"topo": " https://topo.example:8080/ "})
        need(c == 200 and json.loads(b) == {"topo": "https://topo.example:8080"}, "a good URL is trimmed and has no trailing slash: %s %s" % (c, b), p)
        before = get()
        for v in ["javascript:alert(1)", "ftp://x.example", "http://", "x.example", "http://u:p@h.example", "http://a b.example",
                  "http://h.example/\"x", "http://h.example:99999", "http://" + "a" * 300, 123, None, ["http://h.example"]]:
            c, b = http("PUT", url, {"topo": v})
            need(c == 400 and get() == before and "error" in json.loads(b), "%r must be refused (400) and change nothing: %s" % (v, c), p)
        for body in ({}, {"unknown": "http://h.example"}, {"butler": "http://h.example"}, [], "text"):
            c, b = http("PUT", url, body)
            need(c == 400 and get() == before, "body %r must be refused and change nothing" % (body,), p)
        c, b = http("PUT", url, {"topo": ""})
        need(json.loads(b) == {"topo": ""}, "an empty value must clear the field: %s" % b, p)
        need(http("POST", url, {})[0] == 405 and http("DELETE", url)[0] == 405, "only GET and PUT", p)
        need(http("GET", base + "/settings")[1] == nodes_before, "the nodes' GET /settings must not change when links are saved", p)
        need("url_" not in http("GET", base + "/settings")[1], "GET /settings leaks a link key", p)
        http("PUT", url, {"topo": ""})
        return p

    @check("R21", "/api/time answers 200 on every chrony failure")
    def _():
        sys.path.insert(0, os.path.join(tmp, "hub"))
        os.environ.update(HUB_SYSLOG_ENABLED="false", HUB_DB_PATH=os.path.join(tmp, "r21.db"))
        from app.app import app
        import app.app as A

        good = ("Reference ID    : C0A80001 (10.0.0.1)\nStratum         : 3\n"
                "System time     : 0.000000012 seconds fast of NTP time\nLeap status     : Normal\n")
        slow = good.replace("seconds fast", "seconds slow")
        unsync = good.replace(": Normal", ": Not synchronised")

        class P:
            def __init__(s, rc, out="", err=""):
                s.returncode, s.stdout, s.stderr = rc, out, err

        def raiser(e):
            def f(*a, **k):
                raise e
            return f

        def hit(which, run):
            A.shutil.which = lambda n: which
            A.subprocess.run = run
            r = app.test_client().get("/api/time")
            return r.status_code, r.get_json()

        cases = [("absent", None, lambda *a, **k: P(0, good)),
                 ("timeout", "/c", raiser(subprocess.TimeoutExpired("chronyc", 2))),
                 ("unrunnable", "/c", raiser(OSError("nope"))),
                 ("daemon down", "/c", lambda *a, **k: P(1, "", "506 Cannot talk to daemon")),
                 ("unrecognised", "/c", lambda *a, **k: P(0, "hello")),
                 ("disciplined", "/c", lambda *a, **k: P(0, good)),
                 ("slow", "/c", lambda *a, **k: P(0, slow)),
                 ("unsynced", "/c", lambda *a, **k: P(0, unsync))]
        real_which, real_run = A.shutil.which, A.subprocess.run
        p = []
        try:
            for name, which, run in cases:
                code, j = hit(which, run)
                if code != 200:
                    p.append("%s: HTTP %d" % (name, code))
                    continue
                need((j.get("utc") or "").endswith("Z"), "%s: utc not ISO-Z" % name, p)
                need(j.get("chrony") is not None or j.get("reason"), "%s: null chrony, no reason" % name, p)
                need(j.get("chrony") is None or not j.get("reason"), "%s: tracking AND reason" % name, p)
            g = hit("/c", lambda *a, **k: P(0, good))[1]["chrony"]
            s = hit("/c", lambda *a, **k: P(0, slow))[1]["chrony"]
            u = hit("/c", lambda *a, **k: P(0, unsync))[1]["chrony"]
            need(g["stratum"] == 3, "stratum not parsed", p)
            need(g["synced"] is True, "Leap Normal not synced", p)
            need(g["system_offset_s"] > 0, "fast must be positive", p)
            need(s["system_offset_s"] < 0, "slow must be negative", p)
            need(u["synced"] is False, "Not synchronised must not be synced", p)
            need(A.parse_chrony_tracking("hello") is None, "garbage must parse to None", p)
        finally:
            A.shutil.which, A.subprocess.run = real_which, real_run
        return p


    @check("R45", "syslog pull: off until switched on, starts from now, one request shape, skips duplicates, survives a bad or reset peer, never follows redirects or non-http URLs, token only in a header and never returned, serves only its own device rows")
    def _():
        # Constraint 24. Everything another server sends is untrusted text; nothing is stored from a failed request.
        sys.path.insert(0, os.path.join(tmp, "hub"))
        os.environ.update(HUB_SYSLOG_ENABLED="false", HUB_DB_PATH=os.path.join(tmp, "r45.db"))
        import importlib
        import app.app as A
        sp = importlib.import_module("app.syslog_pull")
        sc = _syslog_core()
        p = []

        def fresh(name):
            A.config.DB_PATH = os.path.join(tmp, name)
            A.init_db()
            return A.connect_db()

        conn = fresh("r45a.db")
        _syslog_pull_engine(sc, sp, conn, A.get_setting, A.set_setting, "topo", p, token="s3cret-token")
        conn.close()

        conn = fresh("r45b.db")
        client = A.app.test_client()
        url = "/api/settings/syslog-pull"
        state = client.get(url).get_json()
        need(set(state["servers"]) == {"topo"} and not any(v["pull"] for v in state["servers"].values()),
             "pulling must be off for every server by default: %r" % state, p)
        r = client.put(url, json={"topo": {"pull": True}})
        need(r.status_code == 400 and conn.execute("SELECT COUNT(*) FROM settings").fetchone()[0] == 0,
             "switching a server on without its URL must be a 400 that changes nothing: %s" % r.status_code, p)
        client.put("/api/settings/links", json={"topo": "http://topo.example:8080"})
        r = client.put(url, json={"topo": {"pull": True, "token": "s3cret-token"}})
        need(r.status_code == 200 and r.get_json()["servers"]["topo"]["pull"] is True, "switching on with a URL set failed: %s" % r.status_code, p)
        need("s3cret-token" not in client.get(url).get_data(as_text=True) and r.get_json()["servers"]["topo"]["token_set"] is True
             and "s3cret-token" not in r.get_data(as_text=True), "a token must never be returned, only token_set", p)
        for bad in ({"topo": True}, {"topo": {"pull": "yes"}}, {"nope": {"pull": True}}, {}, {"topo": {"pull": True, "x": 1}},
                    {"topo": {"pull": False}, "nope": {"pull": True}}, {"butler": {"pull": True}}, {"butler": {"token": "x"}}, {"topo": {"token": "a b"}}, [1], "x"):
            r = client.put(url, json=bad)
            need(r.status_code == 400, "%r was accepted (%s)" % (bad, r.status_code), p)
        need(client.get(url).get_json()["servers"]["topo"]["pull"] is True, "a rejected PUT changed something (all or nothing)", p)
        A.set_setting(conn, "syslog_cursor_topo", "42")
        conn.commit()
        client.put("/api/settings/links", json={"topo": "http://other.example:8080"})
        need(A.get_setting(conn, "syslog_cursor_topo") is None, "a different URL is a different server: its cursor must be forgotten", p)
        A.set_setting(conn, "syslog_cursor_topo", "42")
        conn.commit()
        client.put(url, json={"topo": {"pull": False}})
        need(A.get_setting(conn, "syslog_pull_topo") is None and A.get_setting(conn, "syslog_cursor_topo") is None,
             "switching off must delete the switch and the cursor", p)

        # only this hub's own device messages are served to a puller: not a pulled row, not its own path-change rows
        now = A.sqlite_now()
        sc.insert(conn, sc.parse("<189>Nov 18 10:00:00 R1 %LINK-3-UPDOWN: mine", "192.0.2.1"), now)
        sc.insert(conn, dict(sc.parse("<189>Nov 18 10:00:00 R2 %LINK-3-UPDOWN: theirs", "192.0.2.2"), received_at=now),
                  now, origin="topo", origin_id=5)
        sc.insert(conn, dict(sc.parse("<189>Nov 18 10:00:00 confetti-hub %PATH-5-CHANGE: hop changed", "127.0.0.1"), host="confetti-hub"), now)
        conn.commit()
        r = client.get("/api/syslog?after_id=0&origin=local")
        rows = r.get_json()
        need([x["host"] for x in rows] == ["R1"] and "raw" in rows[0],
             "a pull must return only device rows this hub received, with raw: %r" % ([x.get("host") for x in rows],), p)
        need(r.headers.get("X-Syslog-Max-Id", "").isdigit(), "X-Syslog-Max-Id header is missing", p)
        need(client.get("/api/syslog?after_id=x").status_code == 400, "a bad after_id must be a 400", p)
        r = client.get("/api/syslog?minutes=5&q=mine")
        need(r.status_code == 200 and [x["host"] for x in r.get_json()] == ["R1"], "the q filter must work: %s" % r.status_code, p)
        page = client.get("/api/syslog?minutes=5").get_json()
        need(len(page) == 3 and all("raw" not in x and "msg_hash" not in x for x in page) and {x["origin"] for x in page} == {"local", "topo"},
             "the page API must show every row with its origin and without raw or msg_hash", p)
        src = read("hub/app/syslog_core.py")
        need("urlopen(" not in src.replace("opener.open(", "") and "Authorization" in src, "the pull must use the no-redirect opener, with the token in a header", p)
        conn.close()
        return p

    @check("R47", "the base layout is one server setting: Standard by default, Modern only from the Settings page, a bad value is a 400, the dashboard carries it, and the header layout list has no Modern")
    def _():
        sys.path.insert(0, os.path.join(tmp, "hub"))
        os.environ.update(HUB_SYSLOG_ENABLED="false", HUB_DB_PATH=os.path.join(tmp, "r47.db"))
        import app.app as A
        A.config.DB_PATH = os.path.join(tmp, "r47.db")
        A.init_db()
        p = []
        c = A.app.test_client()
        url = "/api/settings/base-layout"
        need(c.get(url).get_json()["layout"] == "standard", "the default base layout is not standard", p)
        need('data-base-layout="standard"' in c.get("/").get_data(as_text=True), "the dashboard does not carry data-base-layout", p)
        for bad in ({"layout": "classic"}, {"layout": "retro95"}, {"layout": ""}, {"layout": 1}, {}, [], "modern"):
            need(c.put(url, json=bad).status_code == 400, "accepted %r" % (bad,), p)
        need(c.get(url).get_json()["layout"] == "standard", "a refused value changed the setting", p)
        need(c.put(url, json={"layout": "modern"}).status_code == 200, "modern was refused", p)
        need('data-base-layout="modern"' in c.get("/").get_data(as_text=True), "the dashboard does not say modern after the setting", p)
        c.put(url, json={"layout": "standard"})
        need("/api/settings/base-layout" in read("hub/templates/config.html"), "the Settings page has no base layout control", p)
        dash = read(DASH)
        late = [x for x in re.findall(r"<script>(.*?)</script>", dash, re.S) if "function shuffleLayout" in x]
        if len(late) != 1:
            return p + ["dashboard.html: the layout script was not found"]
        need("['modern'" not in late[0], "dashboard.html: Modern is back in the header layout list", p)
        import shutil, subprocess
        node = shutil.which("node")
        if not node:
            raise Skip("node not found: applyLayout was not run (the other parts passed)")
        head = re.search(r"<head>.*?<script>\n(.*?)</script>", dash, re.S).group(1)
        script = "const head = %s;\nconst late = %s;\n" % (json.dumps(head), json.dumps(late[0])) + r"""
const vm = require('vm');
const bad = [];
function page(base, saved) {
  const attrs = { 'data-base-layout': base };
  const store = saved ? { 'confetti-layout': saved } : {};
  const quiet = () => {};
  const el = { getAttribute: (k) => (k in attrs ? attrs[k] : null), setAttribute: (k, v) => { attrs[k] = v; },
               removeAttribute: (k) => { delete attrs[k]; } };
  const ctx = { document: { documentElement: el, getElementById: () => null, querySelector: () => null, querySelectorAll: () => [],
                            addEventListener: quiet, dispatchEvent: quiet, body: null, readyState: 'loading' },
    localStorage: { getItem: (k) => (k in store ? store[k] : null), setItem: (k, v) => { store[k] = String(v); }, removeItem: quiet },
    matchMedia: () => ({ matches: false, addEventListener: quiet }), setTimeout: quiet, clearTimeout: quiet, setInterval: quiet,
    Event: function () {}, Date, Math, JSON, console, fetch: () => new Promise(quiet), addEventListener: quiet, location: {}, navigator: {} };
  ctx.window = ctx;
  vm.createContext(ctx);
  vm.runInContext(head, ctx);
  vm.runInContext(late, ctx);
  return { shown: () => attrs['data-layout'] || 'standard', store, run: (x) => vm.runInContext(x, ctx) };
}
if (page('modern', null).shown() !== 'modern') bad.push('no saved layout with base modern must show modern');
if (page('modern', 'classic').shown() !== 'modern') bad.push('Standard picked with base modern must show modern');
if (page('modern', 'modern').shown() !== 'modern') bad.push('an old saved modern with base modern must show modern');
if (page('standard', 'modern').shown() !== 'standard') bad.push('an old saved modern with base standard must show Standard');
if (page('standard', null).shown() !== 'standard') bad.push('base standard must show Standard');
if (page('modern', 'retro95').shown() !== 'retro95') bad.push('Retro 95 must win over base modern');
if (page('modern', 'msdos').shown() !== 'msdos') bad.push('Terminal must win over base modern');
const pg = page('modern', null);
pg.run("setLayout('classic')");
if (pg.store['confetti-layout'] !== 'classic') bad.push('Standard on a modern base must be saved as classic: ' + pg.store['confetti-layout']);
console.log(JSON.stringify(bad));
"""
        with open(os.path.join(tmp, "r47.js"), "w", encoding="utf-8") as fh:
            fh.write(script)
        r = subprocess.run([node, os.path.join(tmp, "r47.js")], capture_output=True, text=True, timeout=60)
        if r.returncode:
            return p + ["the dashboard's layout script did not run: " + r.stderr.strip()[-300:]]
        return p + json.loads(r.stdout.strip().splitlines()[-1])


# ============================================================ run

def tree_state():
    return (sorted(files("**/__pycache__", recursive=True)), os.path.isdir("hub/agent"))


before = tree_state()
if STATIC_ONLY:
    for cid, desc in LIVE:
        results.append(("NOT RUN", cid, desc, ["--static"]))
else:
    try:
        run_live()
    except Exception as e:
        results.append(("FAIL", "live", "live tier", ["crashed: %r" % e]))
after = tree_state()
if after != before:
    results.append(("FAIL", "clean", "run left files in the tree",
                    ["before %s, after %s" % (before, after)]))

fails = [r for r in results if r[0] == "FAIL"]
gaps = [r for r in results if r[0] == "NOT RUN"]
for status, cid, desc, detail in results:
    print("%-8s %-9s %s" % (status, cid, desc))
    if status != "PASS" or VERBOSE:
        for d in detail:
            print("           " + d)
verdict = "BLOCKED" if fails else ("CLEAR WITH GAPS" if gaps else "CLEAR")
print("\n%s - %d checks, %d failed, %d not run" % (verdict, len(results), len(fails), len(gaps)))
sys.exit(1 if fails else 0)
