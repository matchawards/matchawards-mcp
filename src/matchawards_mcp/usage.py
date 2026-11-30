"""Usage stats for --http mode: a SQLite ledger, in-memory Prometheus metrics and the `stats` command.

Never recorded: tool arguments, request bodies (only the JSON-RPC method and clientInfo are read from the first
8 KiB of a request), full client addresses (IPv4 is kept per /24, IPv6 per /48), raw header values, and anything of a
linked account but whether a call ran with one (a token is never seen here; its account id only as a salted hash in
the distinct-caller gauges).
stdio mode imports this module but never opens a ledger or counts anything.
"""

import argparse
import hashlib
import hmac
import ipaddress
import json
import logging
import os
import sqlite3
import sys
import threading
import time
import typing
from collections import Counter, OrderedDict
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path

from . import linking

log = logging.getLogger("matchawards_mcp.usage")

DEFAULT_DB = "/data/usage.db"


def retention_days(raw: str | None) -> int:
    """Days ledger rows are kept: MATCHAWARDS_USAGE_RETENTION_DAYS, default 180. A bad value stops the server at
    startup with a clear message."""
    raw = "180" if raw is None else raw
    if not raw.strip().isdigit() or int(raw) < 1:
        raise SystemExit(f"MATCHAWARDS_USAGE_RETENTION_DAYS must be a whole number >= 1, got {raw!r}")
    return int(raw)


RETENTION_DAYS = retention_days(os.environ.get("MATCHAWARDS_USAGE_RETENTION_DAYS"))
MAX_BUCKETS_PER_CLIENT_DAY = 50
OBSERVE_BYTES = 8192  # an initialize body is well under 2 KiB
OTHER = "_other"

# First match wins, so the more specific names come first (claude-user and claudebot before claude).
FAMILIES = (
    "openai-mcp", "claude-user", "claudebot", "claude", "chatgpt-user", "perplexity", "cursor", "vscode", "codex",
    "matchawards-mcp", "matchawards-cli", "n8n-nodes-matchawards", "matchawards-test",
)
# Words directory, uptime and census tooling puts in its own UA. A bare curl/httpx/node UA has none of them.
PROBER_WORDS = (
    "probe", "healthcheck", "health", "monitor", "indexer", "census", "discovery", "crawler", "liveness",
    "readiness", "oracle", "verifier", "collector", "scout", "registry", "bot-check",
)
NOT_REAL = ("prober", "matchawards-test")  # left out of the distinct-client and "real" numbers


def classify_ua(ua: str) -> str:
    """The agent family of a User-Agent: a FAMILIES name, 'prober', or 'other'. Self-declared, so attribution only."""
    ua = ua.lower()
    return next((f for f in FAMILIES if f in ua), None) or (
        "prober" if any(w in ua for w in PROBER_WORDS) else "other")


def _known_methods() -> frozenset[str]:
    """Every client-to-server method the installed SDK defines, so a caller cannot invent new labels."""
    from mcp import types

    found = set()
    for union in (types.ClientRequest, types.ClientNotification):
        for model in typing.get_args(union):
            field = getattr(model, "model_fields", {}).get("method")
            args = typing.get_args(field.annotation) if field else ()
            if args and isinstance(args[0], str):
                found.add(args[0])
    return frozenset(found)


KNOWN_METHODS = _known_methods()
CLIENT_INFO_META_KEY = "io.modelcontextprotocol/clientInfo"  # 2026-07-28 clients send clientInfo in params._meta


def clean(value, limit: int) -> str:
    """A caller-supplied string made safe to store and print: clamped, control characters replaced."""
    if not isinstance(value, str):
        return ""
    return "".join(c if c.isprintable() else "?" for c in value[:limit])


def parse_body(body: bytes) -> tuple[str, str, str]:
    """(method, client name, client version) from the start of a JSON-RPC body. Total: junk gives ('_other', '', '')."""
    try:
        msg = json.loads(body)
    except (ValueError, UnicodeDecodeError, RecursionError):
        return OTHER, "", ""
    if not isinstance(msg, dict):
        return OTHER, "", ""
    method = msg.get("method") if isinstance(msg.get("method"), str) else None
    params = msg.get("params") if isinstance(msg.get("params"), dict) else {}
    info = params.get("clientInfo") if method == "initialize" else None
    if not isinstance(info, dict) and isinstance(params.get("_meta"), dict):
        info = params["_meta"].get(CLIENT_INFO_META_KEY)
    info = info if isinstance(info, dict) else {}
    return (method if method in KNOWN_METHODS else OTHER,
            clean(info.get("name"), 100), clean(info.get("version"), 100))


def truncate_key(key: str) -> str:
    """A rate-limit client key cut to its IPv4 /24 or IPv6 /48: '203.0.113.7' -> '203.0.113.0/24'."""
    try:
        net = ipaddress.ip_network(key, strict=False)
    except ValueError:
        return "unknown"
    return str(net.supernet(new_prefix=24 if net.version == 4 else 48))


def fingerprint(subject: bytes, salt: bytes | None) -> str | None:
    """16-hex HMAC of an x-openai-subject (from ChatGPT egress only), to count distinct ChatGPT callers. None without
    salt or subject.

    Not x-openai-session: it changes per conversation, so it would count conversations, not callers (the in-memory
    chatgpt_session gauge counts those)."""
    if not salt or not subject:
        return None
    return hmac.new(salt, subject, hashlib.sha256).hexdigest()[:16]


BUCKETS = (0.1, 0.25, 0.5, 1, 2.5, 5, 10, 20, 30)  # seconds; +Inf is implied
ROW_BUCKETS = (0, 1, 5, 10, 25, 50)  # rows a list-returning tool call answered with
PAGE_BUCKETS = (0, 1, 2, 3, 5)  # upstream API requests one tool call made
WINDOWS = (("1h", 3600), ("24h", 86400))
# Lowercase substring of clientInfo.name -> label. First match wins.
CLIENT_BUCKETS = (("chatgpt", "chatgpt"), ("openai", "chatgpt"), ("claude", "claude"), ("cursor", "cursor"),
                  ("visual studio code", "vscode"), ("vscode", "vscode"), ("n8n", "n8n"),
                  ("matchawards", "matchawards"), ("inspector", "mcp-inspector"))


def client_bucket(name: str) -> str:
    """The clientInfo name folded into a fixed label set, so a caller cannot mint new series."""
    low = (name or "").strip().lower()
    if not low:
        return "unknown"
    return next((b for word, b in CLIENT_BUCKETS if word in low), "other")


class Distinct:
    """Distinct callers seen in the last hour and day. In memory only (a restart resets it), keyed by a salted hash.

    At most MAX_KEYS per kind: past that the least recently seen key is dropped and counted as an eviction. Once
    there are evictions (mcp_distinct_evictions_total > 0) the counts are a lower bound: a caller rotating subjects or
    networks can push others out."""

    MAX_KEYS = 100_000
    # chatgpt_session: x-openai-session (a ChatGPT conversation); account: a linked account's id (linking on)
    KINDS = ("client", "chatgpt_subject", "chatgpt_session", "account")

    def __init__(self):
        self.salt = os.urandom(16)  # per process: the hashes cannot be matched across restarts or to the ledger
        self.seen = {k: OrderedDict() for k in self.KINDS}  # kind -> {hash: last seen (monotonic)}, least recent first
        self.evicted = {k: 0 for k in self.KINDS}
        self.lock = threading.Lock()

    def see(self, kind: str, key: str | bytes) -> None:
        """Count `key` now. Bytes are hashed as given (a subject, the same bytes the rate limiter hashes)."""
        raw = key if isinstance(key, bytes) else key.encode()
        h = hashlib.blake2s(raw, key=self.salt, digest_size=8).hexdigest()
        now = time.monotonic()
        with self.lock:
            seen = self.seen[kind]
            seen[h] = now
            seen.move_to_end(h)
            self._prune(seen, now)
            while len(seen) > self.MAX_KEYS:  # all still in the window: dropped for room, not age
                seen.popitem(last=False)
                self.evicted[kind] += 1

    def counts(self, kind: str) -> tuple[dict[str, int], int]:
        """({window: distinct keys seen in it}, evictions so far), from one locked pass that also drops expired keys.

        Newest first, stopping at the first key older than the shorter windows: the longest is what is left."""
        now = time.monotonic()
        with self.lock:
            seen = self.seen[kind]
            self._prune(seen, now)
            out = {name: 0 for name, _ in WINDOWS[:-1]}
            for t in reversed(seen.values()):
                if t < now - WINDOWS[-2][1]:
                    break
                for name, s in WINDOWS[:-1]:
                    out[name] += t >= now - s
            out[WINDOWS[-1][0]] = len(seen)
            return out, self.evicted[kind]

    @staticmethod
    def _prune(seen: OrderedDict, now: float) -> None:
        cutoff = now - WINDOWS[-1][1]
        while seen and next(iter(seen.values())) < cutoff:
            seen.popitem(last=False)


distinct = Distinct()


def _labels(pairs) -> str:
    """Label pairs in the text format: backslash, double quote and newline escaped."""
    esc = lambda v: v.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")  # noqa: E731
    return ",".join(f'{k}="{esc(v)}"' for k, v in pairs)


class Metrics:
    """Counters and a histogram for the Prometheus text format, plus the distinct-caller gauges at render time.
    Every label value comes from a fixed set."""

    HELP = {
        "mcp_tool_calls_total": "Tool calls by tool, outcome and User-Agent family.",
        "mcp_requests_total": "Requests served on /mcp by JSON-RPC method.",
        "mcp_rejected_total": "Requests rejected before the MCP layer, by reason.",
        "mcp_agent_requests_total": "Requests served on /mcp by User-Agent family.",
        "mcp_clients_total": "initialize requests by client (clientInfo.name folded into a fixed set).",
        "mcp_ledger_errors_total": "Usage ledger writes that failed (the request itself was served).",
        "mcp_chatgpt_subjects_new_total": "Tool calls from a ChatGPT user (x-openai-subject fingerprint) with no "
                                          "earlier row in the usage ledger.",
        "mcp_link_challenges_total": "Account-linking challenges (HTTP 401/403, or ChatGPT's tool result), by host "
                                     "(chatgpt, claude, other) and error.",
        "mcp_linked_calls_total": "Tool calls that ran with a linked account, by tool.",
        "mcp_plugin_pointer_total": "Search answers whose note offered ChatGPT the plugin with sign-in, by tool "
                                    "(the note asks for once per conversation; the user may not see every one).",
    }
    HISTOGRAMS = {  # name -> (help, buckets)
        "mcp_tool_duration_seconds": ("Tool call latency in seconds, by tool.", BUCKETS),
        "mcp_tool_result_rows": ("Rows a successful call of a list-returning tool answered with, by tool.",
                                 ROW_BUCKETS),
        "mcp_tool_api_pages": ("MatchAwards API requests one tool call made, by tool.", PAGE_BUCKETS),
        "mcp_api_duration_seconds": ("MatchAwards API request latency in seconds, by endpoint and outcome (ok, "
                                     "client_error, error, timeout).", BUCKETS),
    }
    # Rendered only with account linking on, like the distinct "account" kind: off, /metrics is what it was without.
    LINK_ONLY = ("mcp_link_challenges_total", "mcp_linked_calls_total")
    # Rendered only where ChatGPT's connection has no sign-in (linking.CHATGPT_SIGNIN off): the only place it can count.
    SIGNIN_OFF_ONLY = ("mcp_plugin_pointer_total",)
    UNLABELLED = ("mcp_ledger_errors_total", "mcp_chatgpt_subjects_new_total")  # rendered as 0 before the first

    def __init__(self):
        self.counts: Counter = Counter()
        self.histograms: dict = {}  # (name, labels) -> [count per bucket (not cumulative)..., +Inf, sum]
        self.lock = threading.Lock()  # ledger errors are counted from the writer threads

    def inc(self, name: str, **labels: str) -> None:
        with self.lock:
            self.counts[(name, tuple(sorted(labels.items())))] += 1

    def observe(self, name: str, value: float, **labels: str) -> None:
        buckets = self.HISTOGRAMS[name][1]
        i = next((i for i, b in enumerate(buckets) if value <= b), len(buckets))
        with self.lock:
            h = self.histograms.setdefault((name, tuple(sorted(labels.items()))), [0] * (len(buckets) + 1) + [0.0])
            h[i] += 1
            h[-1] += value

    def render(self) -> str:
        with self.lock:
            counts = dict(self.counts)
            histograms = {k: list(v) for k, v in self.histograms.items()}
        lines, linked = [], linking.enabled()
        for name, text in self.HELP.items():
            if (name in self.LINK_ONLY and not linked) or (name in self.SIGNIN_OFF_ONLY and linking.CHATGPT_SIGNIN):
                continue
            lines += [f"# HELP {name} {text}", f"# TYPE {name} counter"]
            series = sorted((labels, n) for (metric, labels), n in counts.items() if metric == name)
            if not series and name in self.UNLABELLED:
                series = [((), 0)]
            for labels, n in series:
                body = _labels(labels)
                lines.append(f"{name}{{{body}}} {n}" if body else f"{name} {n}")
        for name, (text, buckets) in self.HISTOGRAMS.items():
            lines += [f"# HELP {name} {text}", f"# TYPE {name} histogram"]
            for labels, h in sorted((labels, h) for (metric, labels), h in histograms.items() if metric == name):
                total = 0
                for le, n in zip((*map(str, buckets), "+Inf"), h[:-1]):
                    total += n
                    lines.append(f"{name}_bucket{{{_labels((*labels, ('le', le)))}}} {total}")
                lines += [f"{name}_sum{{{_labels(labels)}}} {round(h[-1], 6)}",
                          f"{name}_count{{{_labels(labels)}}} {total}"]
        lines += ["# HELP mcp_distinct_callers Distinct callers in the window: client = /24 or /48 without probers "
                  "or own tests, chatgpt_subject = x-openai-subject from ChatGPT egress, chatgpt_session = "
                  "x-openai-session (conversations) from ChatGPT egress"
                  + (", account = linked accounts" if linked else "") + ". Reset on restart.",
                  "# TYPE mcp_distinct_callers gauge"]
        snapshot = {kind: distinct.counts(kind) for kind in Distinct.KINDS if linked or kind != "account"}
        for kind, (windows, _) in snapshot.items():
            lines += [f'mcp_distinct_callers{{kind="{kind}",window="{w}"}} {n}' for w, n in windows.items()]
        lines += ["# HELP mcp_distinct_evictions_total Distinct-caller keys dropped to stay under the cap, by kind.",
                  "# TYPE mcp_distinct_evictions_total counter"]
        lines += [f'mcp_distinct_evictions_total{{kind="{kind}"}} {ev}' for kind, (_, ev) in snapshot.items()]
        return "\n".join(lines) + "\n"


metrics = Metrics()


def observe_api(endpoint: str, outcome: str, seconds: float) -> None:
    """api.on_request in --http mode: one upstream request (endpoint and outcome are api.send's fixed labels)."""
    metrics.observe("mcp_api_duration_seconds", seconds, endpoint=endpoint, outcome=outcome)

SCHEMA = """
CREATE TABLE IF NOT EXISTS tool_calls (
  ts TEXT NOT NULL, tool TEXT NOT NULL, outcome TEXT NOT NULL, client_key TEXT NOT NULL,
  ua TEXT NOT NULL, family TEXT NOT NULL, caller_fp TEXT, latency_ms INTEGER NOT NULL,
  linked INTEGER NOT NULL DEFAULT 0, rows INTEGER);
CREATE INDEX IF NOT EXISTS tool_calls_ts ON tool_calls (ts);
CREATE INDEX IF NOT EXISTS tool_calls_caller_fp ON tool_calls (caller_fp) WHERE caller_fp IS NOT NULL;
CREATE TABLE IF NOT EXISTS transport_daily (
  day TEXT NOT NULL, client_key TEXT NOT NULL, method TEXT NOT NULL, client_name TEXT NOT NULL,
  client_version TEXT NOT NULL, count INTEGER NOT NULL, last_ua TEXT NOT NULL,
  PRIMARY KEY (day, client_key, method, client_name, client_version));
"""


def _has_column(conn, table: str, column: str) -> bool:
    return any(row[1] == column for row in conn.execute(f"PRAGMA table_info({table})"))


def migrate(conn) -> None:
    """Bring a ledger made by an older version up to SCHEMA: tool_calls.linked (1.1) is added when missing, 0 for
    the rows already there, and tool_calls.rows (1.1), NULL for them."""
    if not _has_column(conn, "tool_calls", "linked"):
        conn.execute("ALTER TABLE tool_calls ADD COLUMN linked INTEGER NOT NULL DEFAULT 0")
    if not _has_column(conn, "tool_calls", "rows"):
        conn.execute("ALTER TABLE tool_calls ADD COLUMN rows INTEGER")


def _now() -> datetime:
    return datetime.now(timezone.utc)


class Ledger:
    """Best-effort writes on two dedicated threads: a failing write is counted in mcp_ledger_errors_total, never raised."""

    MAX_PENDING = 10_000  # writes queued past this (a stuck disk) are dropped and counted as ledger errors

    def __init__(self, path: str):
        self.path = path
        self.pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="usage-ledger")
        self.pruned_day = ""
        self.warned = False
        self.pending = 0
        self.pending_lock = threading.Lock()

    @classmethod
    def open(cls, path: str) -> "Ledger | None":
        """The ledger at `path`, or None (one warning) when it cannot be created there. Never raises."""
        try:
            if not os.access(os.path.dirname(os.path.abspath(path)), os.W_OK):
                raise OSError("directory missing or not writable")
            with sqlite3.connect(path) as conn:
                conn.execute("PRAGMA journal_mode=WAL")
                conn.executescript(SCHEMA)
                migrate(conn)
            conn.close()
        except (OSError, sqlite3.Error) as e:
            log.warning("usage ledger disabled: cannot use %s (%s)", path, e)
            return None
        return cls(path)

    def submit(self, fn, *args) -> None:
        with self.pending_lock:
            if self.pending >= self.MAX_PENDING:
                metrics.inc("mcp_ledger_errors_total")
                return
            self.pending += 1
        self.pool.submit(self._safe, fn, *args)

    def flush(self) -> None:
        """Wait for queued writes (tests, shutdown)."""
        self.pool.shutdown(wait=True)
        self.pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="usage-ledger")

    def _safe(self, fn, *args) -> None:
        with self.pending_lock:
            self.pending -= 1
        try:
            conn = sqlite3.connect(self.path, timeout=5)
            try:
                with conn:
                    after_commit = fn(conn, *args)
                    self._prune(conn)
                if after_commit is not None:  # committed: a rolled-back write runs nothing
                    after_commit()
            finally:
                conn.close()
        except Exception as e:
            metrics.inc("mcp_ledger_errors_total")
            if not self.warned:
                self.warned = True
                log.warning("usage ledger write failed (counted in mcp_ledger_errors_total from now on): %s", e)

    def _prune(self, conn) -> None:
        now = _now()
        if self.pruned_day == now.date().isoformat():
            return
        cutoff = now - timedelta(days=RETENTION_DAYS)
        conn.execute("DELETE FROM tool_calls WHERE ts < ?", (cutoff.isoformat(timespec="seconds"),))
        conn.execute("DELETE FROM transport_daily WHERE day < ?", (cutoff.date().isoformat(),))
        self.pruned_day = now.date().isoformat()  # set only after the deletes, so a failed prune is retried

    @staticmethod
    def write_call(conn, tool, outcome, client_key, ua, family, caller_fp, latency_ms, linked=False,
                   rows=None):
        """One tool call. linked: it ran with a linked account (which one is never stored). rows: the rows a
        list-returning tool answered with (None for other tools and for calls that failed).

        A ChatGPT fingerprint with no earlier row (within the retention window) is a new subject: checked after the
        insert, in its transaction (writers are serialised, so two first calls of one user on the two writer threads
        find one new subject). Returns the step that counts it in mcp_chatgpt_subjects_new_total, which the caller
        runs only once the transaction has committed (a rolled-back write counts nobody, so the user's next call
        still can), or None."""
        conn.execute("INSERT INTO tool_calls (ts, tool, outcome, client_key, ua, family, caller_fp, latency_ms, "
                     "linked, rows) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                     (_now().isoformat(timespec="seconds"), tool, outcome, client_key, ua, family, caller_fp,
                      latency_ms, int(linked), rows))
        if caller_fp is not None and conn.execute(
                "SELECT 1 FROM tool_calls WHERE caller_fp = ? AND rowid != last_insert_rowid() LIMIT 1",
                (caller_fp,)).fetchone() is None:
            return lambda: metrics.inc("mcp_chatgpt_subjects_new_total")
        return None

    @staticmethod
    def write_transport(conn, client_key, method, name, version, ua) -> None:
        day = _now().date().isoformat()
        key = (day, client_key, method, name, version)
        exists = conn.execute("SELECT 1 FROM transport_daily WHERE day = ? AND client_key = ? AND method = ? "
                              "AND client_name = ? AND client_version = ?", key).fetchone()
        if not exists:
            (n,) = conn.execute("SELECT COUNT(*) FROM transport_daily WHERE day = ? AND client_key = ?",
                                (day, client_key)).fetchone()
            if n >= MAX_BUCKETS_PER_CLIENT_DAY:  # soft cap: concurrent writers can overshoot by one or two
                key = (day, client_key, OTHER, "", "")
        conn.execute("INSERT INTO transport_daily VALUES (?, ?, ?, ?, ?, 1, ?) ON CONFLICT "
                     "(day, client_key, method, client_name, client_version) DO UPDATE SET "
                     "count = count + 1, last_ua = excluded.last_ua", (*key, ua))


# --- matchawards-mcp stats -------------------------------------------------------------------------------


def _table(out, title: str, header: tuple, rows: list) -> None:
    out.append(f"\n{title}")
    if not rows:
        out.append("  (none)")
        return
    rows = [tuple(str(x) for x in r) for r in rows]
    widths = [max(len(x) for x in col) for col in zip(header, *rows)]
    out += ["  " + "  ".join(x.ljust(w) for x, w in zip(r, widths)).rstrip() for r in (header, *rows)]


def stats(conn, days: int) -> str:
    since = _now() - timedelta(days=days)
    ts, day = since.isoformat(timespec="seconds"), since.date().isoformat()
    q = lambda sql, *a: conn.execute(sql, a).fetchall()  # noqa: E731
    not_real = ",".join("?" * len(NOT_REAL))
    out = [f"MatchAwards MCP usage, last {days} day(s), since {ts}"]
    _table(out, "Tool calls by tool and outcome", ("tool", "outcome", "calls"), q(
        "SELECT tool, outcome, COUNT(*) FROM tool_calls WHERE ts >= ? GROUP BY 1, 2 ORDER BY 3 DESC, 1, 2", ts))
    _table(out, "Tool calls by client family", ("family", "calls", "client keys"), q(
        "SELECT family, COUNT(*), COUNT(DISTINCT client_key) FROM tool_calls WHERE ts >= ? GROUP BY 1 "
        "ORDER BY 2 DESC, 1", ts))
    [(real, real_keys)] = q(f"SELECT COUNT(*), COUNT(DISTINCT client_key) FROM tool_calls WHERE ts >= ? "
                            f"AND family NOT IN ({not_real})", ts, *NOT_REAL)
    [(probers,)] = q("SELECT COUNT(*) FROM tool_calls WHERE ts >= ? AND family = 'prober'", ts)
    [(own,)] = q("SELECT COUNT(*) FROM tool_calls WHERE ts >= ? AND family = 'matchawards-test'", ts)
    [(fps,)] = q("SELECT COUNT(DISTINCT caller_fp) FROM tool_calls WHERE ts >= ? AND family = 'openai-mcp'", ts)
    transport = q("SELECT method, client_name, client_version, count, last_ua FROM transport_daily WHERE day >= ?",
                  day)
    t_family = Counter()
    for r in transport:
        t_family[classify_ua(r[4])] += r[3]
    t_prober, t_own = t_family["prober"], t_family["matchawards-test"]
    _table(out, "Real vs probers", ("", "real", "probers", "own tests"), [
        ("tool calls", real, probers, own),
        ("transport requests (by last UA)", sum(t_family.values()) - t_prober - t_own, t_prober, t_own),
    ])
    out.append(f"\nDistinct client keys with tool calls (/24 or /48, no probers or own tests): {real_keys}")
    out.append(f"Distinct ChatGPT callers (x-openai-subject fingerprints): {fps}")
    if _has_column(conn, "tool_calls", "linked"):  # a ledger no 1.1 server has opened yet has none
        [(linked,)] = q("SELECT COUNT(*) FROM tool_calls WHERE ts >= ? AND linked = 1", ts)
        out.append(f"Tool calls with a linked account: {linked}")
    if _has_column(conn, "tool_calls", "rows"):
        _table(out, "Empty results by tool (list tools, successful calls)", ("tool", "calls", "empty", "empty rate"), [
            (tool, n, empty, f"{100 * empty / n:.1f}%") for tool, n, empty in q(
                "SELECT tool, COUNT(*), SUM(rows = 0) FROM tool_calls WHERE ts >= ? AND rows IS NOT NULL "
                "GROUP BY 1 ORDER BY 1", ts)])
    by_method, by_client = Counter(), Counter()
    for method, name, version, count, _ in transport:
        by_method[method] += count
        if name:
            by_client[(name, version)] += count
    _table(out, "Transport requests by method", ("method", "requests"), by_method.most_common())
    _table(out, "Top clientInfo (initialize / _meta)", ("name", "version", "requests"),
           [(n, v, c) for (n, v), c in by_client.most_common(15)])
    return "\n".join(out)


def stats_main(argv: list[str]) -> None:
    parser = argparse.ArgumentParser(prog="matchawards-mcp stats", description="Print hosted-mode usage stats.")
    parser.add_argument("--days", type=int, default=7, help="window in days (default 7)")
    parser.add_argument("--db", default=os.environ.get("MATCHAWARDS_USAGE_DB", DEFAULT_DB),
                        help=f"ledger path (default $MATCHAWARDS_USAGE_DB or {DEFAULT_DB})")
    args = parser.parse_args(argv)
    if args.days < 1:
        parser.error("--days must be 1 or more")
    if not os.path.exists(args.db):
        sys.exit(f"no usage database at {args.db}")
    conn = sqlite3.connect(Path(args.db).absolute().as_uri() + "?mode=ro", uri=True)
    try:
        print(stats(conn, args.days))
    finally:
        conn.close()
