"""Render docs/index.html and docs/feed.xml from alerts.jsonl. Standard library only."""
from __future__ import annotations

import collections
import datetime as dt
import html
import http.client
import json
import pathlib
import re
import shutil
from xml.sax.saxutils import escape

ROOT = pathlib.Path(__file__).parent
ALERTS = ROOT / "alerts.jsonl"
DOCS = ROOT / "docs"
SITE = "https://imal1ice.github.io/admin-feed/"
EXPLORERS = {"ethereum": "https://etherscan.io", "base": "https://basescan.org",
             "arbitrum": "https://arbiscan.io", "optimism": "https://optimistic.etherscan.io"}
SAFE_PREFIXES = {"ethereum": "eth", "base": "base", "arbitrum": "arb1", "optimism": "oeth"}
MAX_PAGE = 500

ICON_TAGS = (
    f'<link rel="icon" type="image/png" sizes="180x180" href="{SITE}favicon.png">'
    f'<link rel="apple-touch-icon" href="{SITE}favicon.png">'
    '<meta name="theme-color" content="#121D30">'
)


def head_extra(og_title: str, og_desc: str, og_url: str) -> str:
    """Favicon + Open Graph / Twitter card tags shared by every page."""
    t = html.escape(og_title, quote=True)
    d = html.escape(og_desc, quote=True)
    return (
        ICON_TAGS +
        '<meta property="og:type" content="website">'
        f'<meta property="og:title" content="{t}">'
        f'<meta property="og:description" content="{d}">'
        f'<meta property="og:url" content="{og_url}">'
        f'<meta property="og:image" content="{SITE}og-image.png">'
        '<meta name="twitter:card" content="summary_large_image">'
    )
MAX_RSS = 100
# On-chain text (proposal descriptions, vote metadata) can hold characters XML 1.0 forbids; one of them breaks the whole feed.
XML_ILLEGAL = re.compile("[^\\t\\n\\r\\x20-\\ud7ff\\ue000-\\ufffd\\U00010000-\\U0010ffff]")


LIDO_EPT = "0xCE0425301C85c5Ea2A0873A2dEe44d78E02D2316"     # Lido's Emergency Protected Timelock (Ethereum)
_UNDECODED_CANCEL = re.compile(r"^ProposalCanceled\(uint256\) in a layout ownerwatch cannot decode .*?indexed: (0x[0-9a-fA-F]{64})")


def relabel(rows: list[dict]) -> None:
    """Correct two labels written by ownerwatch up to 0.16.0, in place. The stored lines are left as they were; guids do
    not depend on source or message, so nothing a reader has already seen changes identity.

    - ProposalExecuted(uint256 indexed) is the same on the wire for Lido's Emergency Protected Timelock and for a
      Governor that indexes the proposal id (Aave Governance V3), and 0.16.0 named them all after the former.
    - ProposalCanceled(uint256 indexed) was raised undecoded; the proposal id is the indexed topic."""
    for r in rows:
        if (r.get("source") == "EmergencyProtectedTimelock" and r.get("event") == "ProposalExecuted"
                and (r.get("contract") or "").lower() != LIDO_EPT.lower()):
            r["source"] = "Governor"
            r["message"] = str(r.get("message", "")).removeprefix("timelock ")
        m = _UNDECODED_CANCEL.match(str(r.get("message", ""))) if r.get("event") == "ProposalCanceled" else None
        if m:
            r["message"] = f"proposal {int(m.group(1), 16)} cancelled"


def load() -> list[dict]:
    if not ALERTS.exists():
        return []
    rows = [json.loads(l) for l in ALERTS.read_text(encoding="utf-8").splitlines() if l.strip()]
    assign_guids(rows)
    relabel(rows)
    rows.sort(key=lambda r: (r.get("ts", ""), r.get("block", 0)), reverse=True)
    return rows


def assign_guids(rows: list[dict]) -> None:
    """Give each alert a stable RSS guid. Alerts carry no log index and one transaction can emit the same event
    on the same contract many times, so repeats get a counter. rows must be in file order: alerts.jsonl only
    grows, so a counter never changes once assigned."""
    seen: collections.Counter = collections.Counter()
    for r in rows:
        base = f"{r.get('chain')}:{(r.get('tx_hash') or '').rsplit('/', 1)[-1]}:{r.get('contract')}:{r.get('event')}:{r.get('block')}"
        seen[base] += 1
        r["guid"] = base if seen[base] == 1 else f"{base}:{seen[base]}"


def xml_text(value: object) -> str:
    return escape(XML_ILLEGAL.sub("", str(value)))


def tx_url(row: dict) -> str:
    """ownerwatch stores a full explorer URL in tx_hash when explorer_url is configured, else a bare hash."""
    tx = row.get("tx_hash") or ""
    if tx.startswith("http"):
        return tx
    if row.get("source") == "Safe" and not row.get("block"):
        # A queued Safe transaction carries a safeTxHash at block 0: it has no on-chain transaction yet.
        prefix = SAFE_PREFIXES.get(row.get("chain", ""))
        return f"https://app.safe.global/transactions/queue?safe={prefix}:{row.get('contract')}" if prefix else ""
    base = EXPLORERS.get(row.get("chain", ""), "")
    return f"{base}/tx/{tx}" if base and tx.startswith("0x") else ""


def tx_link(row: dict) -> str:
    url = tx_url(row)
    h = (row.get("tx_hash") or "-").rsplit("/", 1)[-1]
    if url:
        return f'<a href="{html.escape(url)}">{html.escape(h[:10])}…</a>'
    return html.escape(h or "-")


def addr_link(row: dict) -> str:
    base = EXPLORERS.get(row.get("chain", ""), "")
    a = row.get("contract", "")
    short = f"{a[:6]}…{a[-4:]}" if a.startswith("0x") and len(a) > 12 else a
    return f'<a href="{base}/address/{html.escape(a)}">{html.escape(short)}</a>' if base and a.startswith("0x") else html.escape(a)


def render_html(rows: list[dict]) -> str:
    gen = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    by_day: dict[str, list[dict]] = {}
    for r in rows[:MAX_PAGE]:
        by_day.setdefault(r.get("ts", "")[:10] or "unknown", []).append(r)
    parts = [f"""<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Admin surface changes</title>
<link rel="alternate" type="application/rss+xml" title="admin-feed" href="feed.xml">
{head_extra("admin-feed — DeFi admin surface changes", "Timelock queues, upgrades, role grants and Safe changes on major protocols on Ethereum, Arbitrum, Optimism and Base, via ownerwatch.", SITE)}
<style>
:root{{--bg:#fff;--fg:#1a1a1a;--muted:#666;--line:#e5e5e5;--crit:#b00020;--high:#c2410c;--med:#a16207;--info:#2563eb}}
@media(prefers-color-scheme:dark){{:root{{--bg:#111;--fg:#eee;--muted:#999;--line:#2a2a2a;--crit:#ff6b6b;--high:#fb923c;--med:#facc15;--info:#60a5fa}}}}
body{{background:var(--bg);color:var(--fg);font:15px/1.5 system-ui,sans-serif;max-width:860px;margin:0 auto;padding:24px 16px}}
h1{{font-size:22px;margin:0 0 4px}} p.sub{{color:var(--muted);margin:0 0 24px}}
h2{{font-size:14px;color:var(--muted);font-weight:600;letter-spacing:.04em;text-transform:uppercase;margin:28px 0 8px}}
.a{{border-top:1px solid var(--line);padding:10px 0}} .a:last-child{{border-bottom:1px solid var(--line)}}
.sev{{font-size:11px;font-weight:700;letter-spacing:.06em;padding:1px 6px;border-radius:4px;color:#fff;margin-right:8px;vertical-align:middle}}
.critical{{background:var(--crit)}} .high{{background:var(--high)}} .medium{{background:var(--med)}} .info{{background:var(--info)}}
.meta{{color:var(--muted);font-size:13px}} .msg{{margin:4px 0 0;word-break:break-word}} a{{color:inherit}} code{{font-size:13px}}
footer{{color:var(--muted);font-size:13px;margin-top:32px}}
</style></head><body>
<h1>Admin surface changes</h1>
<p class="sub">Timelock queues, upgrades, role grants, Safe signer changes and queued Safe transactions on major protocols across Ethereum, Arbitrum, Optimism and Base. Polled by <a href="https://github.com/imal1ice/ownerwatch">ownerwatch</a> on a free GitHub Actions runner, on a schedule that GitHub runs when it has capacity: an event can appear here hours after it happens, at times a day, and none is skipped, because each run continues from the last block read. The time of the last run is at the bottom of this page. <a href="report.html">Report: who controls 36 DeFi protocols</a> · <a href="digest/">Monthly digest</a> · <a href="activity.html">Three months of admin activity</a> · <a href="transparency.html">Control surface at a glance</a> · <a href="disclosures.html">Control disclosures</a> · <a href="diamonds.html">Who can upgrade your diamond?</a> · <a href="blog/">Blog</a> · <a href="feed.xml">RSS</a> · <a href="https://github.com/imal1ice/admin-feed">source and config</a> · <a href="work.html">About and contact</a></p>"""]
    if not rows:
        parts.append("<p>No changes recorded yet. The feed started on " + gen + ".</p>")
    for day, items in by_day.items():
        parts.append(f"<h2>{html.escape(day)}</h2>")
        for r in items:
            sev = html.escape(r.get("severity", "info"))
            parts.append(
                f'<div class="a"><span class="sev {sev}">{sev.upper()}</span>'
                f'<strong>{html.escape(r.get("label", ""))}</strong> <span class="meta">{addr_link(r)} · {html.escape(r.get("chain", ""))} · '
                f'{html.escape(r.get("source", ""))}.{html.escape(r.get("event", ""))} · block {r.get("block", "")} · tx {tx_link(r)} · {html.escape(r.get("ts", "")[11:16])} UTC</span>'
                f'<p class="msg">{html.escape(str(r.get("message", "")))}</p></div>')
    parts.append(f"<footer>Generated {gen}. Alerts are produced from public chain data only; nothing here is a judgement about any project. "
                 f"Run it on your own contracts: <code>pip install ownerwatch</code>.</footer></body></html>")
    return "\n".join(parts)


def render_rss(rows: list[dict]) -> str:
    items = []
    for r in rows[:MAX_RSS]:
        ts = r.get("ts", "")
        try:
            pub = dt.datetime.strptime(ts, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=dt.timezone.utc).strftime("%a, %d %b %Y %H:%M:%S +0000")
        except ValueError:
            pub = ""
        title = f"[{r.get('severity', 'info').upper()}] {r.get('label', '')}: {r.get('event', '')}"
        link = tx_url(r) or SITE
        items.append(f"<item><title>{xml_text(title)}</title><link>{xml_text(link)}</link><guid isPermaLink=\"false\">{xml_text(r.get('guid', ''))}</guid>"
                     f"<pubDate>{pub}</pubDate><description>{xml_text(r.get('message', ''))} (block {r.get('block')}, {xml_text(r.get('chain'))})</description></item>")
    return ('<?xml version="1.0" encoding="UTF-8"?><rss version="2.0"><channel><title>Admin surface changes</title>'
            f'<link>{SITE}</link><description>Timelock queues, upgrades, role grants and Safe changes on major protocols on Ethereum, Arbitrum, Optimism and Base, via ownerwatch.</description>'
            + "".join(items) + "</channel></rss>")


CONTROL = ROOT / "control" / "protocols.json"
BLOCKTIMES = ROOT / "control" / "blocktimes.json"
ETH_RPC = "https://mainnet.gateway.tenderly.co"
WINDOW_DAYS = 90
MAX_RECENT = 10
# Events that change who controls a contract or how: owners, roles, implementations, delays, signers.
CONTROL_EVENTS = {
    "OwnershipTransferred", "OwnershipTransferStarted", "RoleGranted", "RoleRevoked", "RoleAdminChanged",
    "Upgraded", "AdminChanged", "BeaconUpgraded", "MinDelayChange", "NewAdmin", "NewPendingAdmin", "NewDelay",
    "VotingDelaySet", "VotingPeriodSet", "ProposalThresholdSet", "QuorumNumeratorUpdated", "TimelockChange",
    "NewImplementation", "SetApp", "SetPermission", "ChangePermissionManager", "PoolUpdated",
    "PoolConfiguratorUpdated", "ACLAdminUpdated", "ACLManagerUpdated", "PriceOracleUpdated", "AddressSetAsProxy",
    "ExecutorSet", "GuardianUpdated", "SetOwner", "SetCurator", "SetGuardian", "SetTimelock", "SetIsAllocator",
    "AddedOwner", "RemovedOwner", "ChangedThreshold", "EnabledModule", "DisabledModule", "ChangedGuard",
    "ChangedFallbackHandler",
    # ownerwatch 0.8.0: Sky, Lido Dual Governance, Rocket Pool, CoW, Gearbox, 0x Settler
    "LogSetOwner", "LogSetAuthority", "PauseDelaySet", "GovernanceSet", "AdminExecutorSet",
    "AfterSubmitDelaySet", "AfterScheduleDelaySet", "EmergencyGovernanceSet", "EmergencyActivationCommitteeSet",
    "EmergencyExecutionCommitteeSet", "EmergencyProtectionEndDateSet", "EmergencyModeDurationSet",
    "EmergencyModeActivated", "EmergencyModeDeactivated", "ProposerRegistered", "ProposerUnregistered",
    "ProposerExecutorSet", "ResealCommitteeSet", "ResealManagerSet", "TiebreakerCommitteeSet",
    "TiebreakerActivationTimeoutSet", "ProposalsCancellerSet", "ConfigProviderSet", "SealableWithdrawalBlockerAdded",
    "SealableWithdrawalBlockerRemoved", "ContractUpgraded", "ContractAdded", "GuardianChanged", "SolverAdded",
    "SolverRemoved", "ManagerChanged", "ProxyImplementationUpdated", "PausableAdminAdded", "PausableAdminRemoved",
    "UnpausableAdminAdded", "UnpausableAdminRemoved", "Deployed", "Removed", "RemovedAll", "Authorized",
}
# A governance decision taking effect. Counted once per transaction: one proposal emits several of these.
EXECUTION_EVENTS = {"CallExecuted", "ExecuteTransaction", "ProposalExecuted", "ExecuteVote", "PayloadExecuted", "SpellExecuted"}


def block_dates(rows: list[dict]) -> dict[int, str]:
    """Block number -> UTC date, read once over JSON-RPC and cached. Alerts carry the time they were seen,
    which can trail the block by up to an hour; dates here are the block's own. A block the RPC will not
    answer this run falls back to the alert's date and is retried on the next build."""
    import time
    import urllib.request
    cache = {int(k): v for k, v in json.loads(BLOCKTIMES.read_text()).items()} if BLOCKTIMES.exists() else {}
    missing = sorted({r["block"] for r in rows if r["block"]} - cache.keys())
    fetched = 0
    for i in range(0, len(missing), 10):
        body = [{"jsonrpc": "2.0", "id": b, "method": "eth_getBlockByNumber", "params": [hex(b), False]} for b in missing[i:i + 10]]
        req = urllib.request.Request(ETH_RPC, json.dumps(body).encode(), {"Content-Type": "application/json"})
        for attempt in range(4):
            try:
                with urllib.request.urlopen(req, timeout=60) as resp:
                    answers = json.loads(resp.read())
                if isinstance(answers, list):   # a rate limit or error answers with a single object
                    break
            except (OSError, ValueError, http.client.HTTPException):
                pass
            time.sleep(2 ** attempt * 2)
        else:
            break
        for ans in answers:
            if isinstance(ans, dict) and ans.get("result"):
                cache[ans["id"]] = dt.datetime.fromtimestamp(int(ans["result"]["timestamp"], 16), dt.timezone.utc).strftime("%Y-%m-%d")
                fetched += 1
        time.sleep(0.5)
    if fetched:
        BLOCKTIMES.write_text(json.dumps({str(k): cache[k] for k in sorted(cache)}, indent=0))
    return {**{r["block"]: r.get("ts", "")[:10] for r in rows}, **cache}


def control_record(system: dict, rows: list[dict], dates: dict[int, str], cutoff: str, today: str) -> dict:
    """One protocol's entry: control changes and executed governance actions on its governance contracts in
    the last WINDOW_DAYS. Counts of events that happened on-chain, with their dates and transactions; no grade."""
    watched = {c["address"].lower() for c in system["contracts"]}
    # a system can name the one execution event that means its decision took effect (Lido: the timelock, not the vote)
    execution_events = set(system.get("execution_events") or EXECUTION_EVENTS)
    mine = [{**r, "date": dates[r["block"]]} for r in rows
            if r.get("chain") == "ethereum" and r.get("contract", "").lower() in watched and r.get("block") in dates
            and dates[r["block"]] >= cutoff and r.get("event") in CONTROL_EVENTS | execution_events]
    mine.sort(key=lambda r: r["block"], reverse=True)
    changes = [r for r in mine if r["event"] in CONTROL_EVENTS]
    executions = {r.get("tx_hash") for r in mine if r["event"] in execution_events}
    if not system.get("executions", True):
        mine = changes
    contracts = []
    for c in system["contracts"]:
        hits = [r for r in mine if r.get("contract", "").lower() == c["address"].lower()]
        contracts.append({**c, "events": len(hits), "last": hits[0]["date"] if hits else None})
    plural = lambda n, word: f"{n} {word}{'s' if n != 1 else ''}"
    if not system.get("decoded", True):
        value = None
    elif system.get("executions", True):
        value = f"{plural(len(changes), 'control change')} · {plural(len(executions), 'governance execution')} in {WINDOW_DAYS} days"
    else:
        value = f"{plural(len(changes), 'control change')} in {WINDOW_DAYS} days"
    return {
        "name": system["name"], "source": system["source"], "value": value, "note": system.get("note"),
        # The counts are over a rolling window, so they hold as of the build, not as of the last event.
        "updatedAt": today, "lastEvent": mine[0]["date"] if mine else None,
        "controlChanges": len(changes), "governanceExecutions": len(executions),
        "window": {"days": WINDOW_DAYS, "from": cutoff},
        "contracts": contracts,
        "recent": [{"date": r["date"], "label": r.get("label", ""), "event": r["event"],
                    "kind": "control change" if r["event"] in CONTROL_EVENTS else "governance execution",
                    "message": str(r.get("message", "")), "tx": tx_url(r)} for r in mine[:MAX_RECENT]],
    }


def render_control(rows: list[dict]) -> tuple[dict, str]:
    cfg = json.loads(CONTROL.read_text(encoding="utf-8"))
    now = dt.datetime.now(dt.timezone.utc)
    cutoff = (now - dt.timedelta(days=WINDOW_DAYS)).strftime("%Y-%m-%d")
    watched = {c["address"].lower() for s in cfg["systems"].values() for c in s["contracts"]}
    dates = block_dates([r for r in rows if r.get("chain") == "ethereum" and r.get("contract", "").lower() in watched])
    systems = {k: control_record(v, rows, dates, cutoff, now.strftime("%Y-%m-%d")) for k, v in cfg["systems"].items()}
    protocols = {}
    for pid, sid in cfg["protocols"].items():
        rec = systems[sid]
        protocols[pid] = {**rec, "system": sid, "url": f"{SITE}control/#{sid}"}
    data = {"generated": now.strftime("%Y-%m-%dT%H:%M:%SZ"), "chain": "ethereum", "methodology": f"{SITE}control/methodology.html",
            "protocols": protocols}
    parts = [f"""<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Admin events by protocol</title>
{head_extra("Admin events by protocol — admin-feed", "Per-protocol timelock, upgrade, role and Safe changes on major DeFi protocols, via ownerwatch.", SITE + "control/")}
<style>
:root{{--bg:#fff;--fg:#1a1a1a;--muted:#666;--line:#e5e5e5}}
@media(prefers-color-scheme:dark){{:root{{--bg:#111;--fg:#eee;--muted:#999;--line:#2a2a2a}}}}
body{{background:var(--bg);color:var(--fg);font:15px/1.5 system-ui,sans-serif;max-width:860px;margin:0 auto;padding:24px 16px}}
h1{{font-size:22px;margin:0 0 4px}} h2{{font-size:18px;margin:32px 0 4px;padding-top:12px;border-top:1px solid var(--line)}}
p.sub,.meta{{color:var(--muted)}} .meta{{font-size:13px}} a{{color:inherit}} code{{font-size:13px}}
table{{border-collapse:collapse;width:100%;font-size:14px}} td,th{{text-align:left;padding:4px 8px 4px 0;border-bottom:1px solid var(--line);vertical-align:top}}
.scroll{{overflow-x:auto}}
</style></head><body>
<h1>Admin events by protocol</h1>
<p class="sub">Admin events (timelock queues and executions, upgrades, ownership and role changes, Safe signer and threshold changes) recorded by <a href="https://github.com/imal1ice/ownerwatch">ownerwatch</a> on each protocol's governance contracts on Ethereum mainnet, over the last {WINDOW_DAYS} days: control changes, and governance executions counted once per transaction. Routine Safe transactions are not counted. Counts of on-chain events, not a rating. <a href="methodology.html">Methodology</a> · <a href="index.json">JSON</a> · <a href="../">live feed</a></p>"""]
    for sid, rec in systems.items():
        parts.append(f'<h2 id="{html.escape(sid)}">{html.escape(rec["name"])}</h2><p><strong>{html.escape(rec["value"] or "Not counted")}</strong></p>'
                     + (f'<p class="meta">{html.escape(rec["note"])}</p>' if rec["note"] else "") +
                     f'<p class="meta">Contracts from <a href="{html.escape(rec["source"])}">the protocol\'s address registry</a>.</p>'
                     '<div class="scroll"><table><tr><th>Contract</th><th>Type</th><th>Events</th><th>Last</th><th>Watched since</th></tr>')
        for c in rec["contracts"]:
            a = c["address"]
            parts.append(f'<tr><td><a href="https://etherscan.io/address/{a}">{html.escape(c["label"])}</a> <code>{a[:6]}…{a[-4:]}</code></td>'
                         f'<td>{html.escape(c["type"])}</td><td>{c["events"]}</td><td>{c["last"] or "–"}</td><td>{c["since"]}</td></tr>')
        parts.append("</table></div>")
        if rec["recent"]:
            parts.append("<ul>" + "".join(
                f'<li>{e["date"]} · {e["kind"]} · {html.escape(e["label"])}: {html.escape(e["message"])}'
                + (f' (<a href="{html.escape(e["tx"])}">tx</a>)' if e["tx"] else "") + "</li>" for e in rec["recent"]) + "</ul>")
    parts.append(f'<footer class="meta">Generated {data["generated"]}. Public chain data only; nothing here is a judgement about any project.</footer></body></html>')
    return data, "\n".join(parts)


TRANS_CORE = [
    ("Uniswap V3 Factory", "ethereum", "timelock-gated governance", "48h", "not read as upgradeable"),
    ("Compound III (USDC Comet)", "ethereum", "timelock-gated governance", "48h", "yes"),
    ("Compound V2 Comptroller", "ethereum", "timelock-gated governance", "48h", "yes"),
    ("Aave V3 Pool", "ethereum", "timelock-gated governance", "24h", "yes"),
    ("Ethena (USDe)", "ethereum", "timelock-gated governance", "24h", "not read as upgradeable"),
    ("Morpho Blue", "ethereum", "a 6-of-10 Safe", "— (immutable core, no upgrades)", "no"),
]
TRANS_GOV = [  # (protocol, governance timelock delay read on-chain, system id in control/protocols.json)
    ("Aave V3", "24h", "aave-governance-v3"),
    ("Compound", "48h", "compound-governance"),
    ("Euler", "96h", "euler-dao"),
    ("Fluid", "24h", "fluid-governance"),
    ("Gearbox", "36h", "gearbox-dao"),
    ("Pendle", "48h", "pendle-governance"),
    ("Uniswap", "48h", "uniswap-governance"),
]
TRANS_ASOF = "2026-11-10"  # date the on-chain facts (delays, upgradeability) were read

TRANS_TEMPLATE = """<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>DeFi control surface, at a glance</title>
<link rel="icon" type="image/png" href="favicon.png">
<meta name="description" content="A neutral, chain-read reference: for each protocol, what on-chain state says about how its contracts can be changed — timelock, upgradeability, controller, and the last admin change observed live. By ownerwatch.">
<meta property="og:type" content="website">
<meta property="og:title" content="DeFi control surface, at a glance">
<meta property="og:description" content="A neutral, chain-read reference to how DeFi protocols' contracts can be changed: timelock, upgradeability, controller, last change observed. By ownerwatch.">
<meta property="og:url" content="https://imal1ice.github.io/admin-feed/transparency.html">
<meta property="og:image" content="https://imal1ice.github.io/admin-feed/og-image.png">
<meta name="twitter:card" content="summary_large_image">
<style>
:root{--bg:#fff;--fg:#1a1a1a;--muted:#666;--line:#e5e5e5}
@media(prefers-color-scheme:dark){:root{--bg:#111;--fg:#eee;--muted:#999;--line:#2a2a2a}}
body{background:var(--bg);color:var(--fg);font:15px/1.5 system-ui,sans-serif;max-width:860px;margin:0 auto;padding:24px 16px}
h1{font-size:22px;margin:0 0 4px} p.sub{color:var(--muted);margin:0 0 20px}
h2{font-size:14px;color:var(--muted);font-weight:600;letter-spacing:.04em;text-transform:uppercase;margin:28px 0 8px}
a{color:inherit} code{font-size:13px}
blockquote{border-left:3px solid var(--line);margin:16px 0;padding:4px 0 4px 14px;color:var(--muted);font-size:14px}
table{border-collapse:collapse;width:100%;font-size:14px;margin:12px 0} td,th{text-align:left;padding:6px 10px 6px 0;border-bottom:1px solid var(--line);vertical-align:top} th{color:var(--muted);font-weight:600}
footer{color:var(--muted);font-size:13px;margin-top:32px}
</style></head><body>
<h1>DeFi control surface, at a glance</h1>
<p class="sub"><a href="./">admin-feed</a> · a neutral chain-read reference by <a href="https://github.com/imal1ice/ownerwatch">ownerwatch</a></p>

<p>A neutral, chain-read reference: for each protocol, what on-chain state says about <strong>how its contracts can be changed</strong> — whether changes pass through a timelock, whether the contract is upgradeable, what kind of address controls it, and when its admin surface last changed. Generated with <a href="https://github.com/imal1ice/ownerwatch">ownerwatch</a>.</p>

<blockquote><strong>Chain view, not a verdict.</strong> This shows what contract state says, not whether a setup is safe or risky. An address is not how its key is held (an externally-owned account may be a hardware or MPC wallet; a multisig's signers may be one organisation). A blank cell means <em>this read did not resolve that fact from this entry point</em> — never that the fact is absent. This is a neutral public-good reference, not a ranking or a judgment of any team.</blockquote>

<h2>Core contracts</h2>
<table>
<tr><th>Protocol</th><th>Chain</th><th>Controller</th><th>Changes behind a timelock</th><th>Upgradeable (ERC-1967)</th></tr>
%%CORE%%
</table>
<p class="sub">Core-contract facts read at the chain head on %%ASOF%%. More protocols are added only when the probe resolves their full control path from a curated governance entry point (not a token address), so no row implies an absence the read did not actually establish.</p>

<h2>Governance change delay &amp; last change observed</h2>
<p>A second lens: where a protocol's on-chain governance routes changes through a timelock, the delay read at that timelock, and the last admin change <strong>observed live</strong> on its governance contracts by the <a href="./">admin-feed</a>. Entry points are the documented governance contracts in <a href="https://github.com/imal1ice/admin-feed/blob/main/control/protocols.json">admin-feed's control registry</a> (each with a public source). Listed alphabetically — a reference, not a ranking.</p>
<table>
<tr><th>Protocol</th><th>Governance timelock delay</th><th>Last admin change observed</th></tr>
%%GOV%%
</table>
<p class="sub">The last column updates with each poll of the live feed; a dash means no admin event on these contracts since the feed began (30 Jul 2026) — a long quiet period is itself information. Protocols whose changes pass through on-chain voting rather than a single fixed timelock (e.g. Curve, Balancer, Lido's dual governance, Sky) are not one number, so they are omitted here rather than reduced to one.</p>

<h2>Method</h2>
<p>Each core-contract row is <code>ownerwatch probe &lt;governance-entry&gt; --rpc &lt;rpc&gt; --json</code>, walking owners, proxy admins and roles to the controller that can change the contract, and reading any timelock delay on the way. The governance delays are read the same way from the registry's timelock contracts; the last-change column is the latest event on those contracts in the live feed. The generator is <a href="https://github.com/imal1ice/admin-feed/blob/main/transparency_gen.py">transparency_gen.py</a>. Nothing is sent on-chain.</p>

<h2>About</h2>
<p>ownerwatch is free and MIT-licensed; it monitors and audits exactly these control surfaces. If you want your own deployment mapped — every owner, proxy admin, role holder and Safe signer, with a written report and a monitoring config — or a chain-verified <a href="https://github.com/imal1ice/ownerwatch/blob/main/docs/disclosure-quickstart.md">ERC-8241 control disclosure</a> wired into your CI, write to <a href="mailto:imal1ice@proton.me">imal1ice@proton.me</a>. Before anything is paid I share the terms, including where I am based, so you can decide whether you are able to work with me.</p>

<footer><a href="./">← admin-feed</a> · <a href="report.html">Report: who controls 36 DeFi protocols</a> · <a href="https://github.com/imal1ice/admin-feed">source</a> · updated %%GEN%%</footer>
</body></html>"""


def render_transparency(rows: list[dict]) -> str:
    """Neutral control-surface reference: static chain-read facts + a LIVE 'last admin change observed'
    column computed from the feed's alerts (matched by the registry's sourced contract addresses)."""
    sysmap: dict[str, set] = {}
    if CONTROL.exists():
        systems = json.loads(CONTROL.read_text(encoding="utf-8")).get("systems", {})
        for sid, s in systems.items():
            sysmap[sid] = {(c.get("address") or "").lower() for c in s.get("contracts", [])}

    def last_change(sid: str):
        addrs = sysmap.get(sid, set())
        ts = [r.get("ts") for r in rows if (r.get("contract") or "").lower() in addrs and r.get("ts")]
        return max(ts)[:10] if ts else None

    core = "\n".join(
        f"<tr><td>{html.escape(p)}</td><td>{html.escape(ch)}</td><td>{html.escape(ct)}</td><td>{html.escape(tl)}</td><td>{html.escape(up)}</td></tr>"
        for p, ch, ct, tl, up in TRANS_CORE)
    gov = "\n".join(
        f"<tr><td>{html.escape(name)}</td><td>{html.escape(delay)}</td><td>{last_change(sid) or '—'}</td></tr>"
        for name, delay, sid in TRANS_GOV)
    gen = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    return (TRANS_TEMPLATE.replace("%%CORE%%", core).replace("%%GOV%%", gov)
            .replace("%%ASOF%%", TRANS_ASOF).replace("%%GEN%%", gen))


SITEMAP_PAGES = ["", "transparency.html", "disclosures.html", "diamonds.html", "blog/", "digest/", "report.html", "control/", "activity.html", "work.html"]


def render_sitemap(digest_months_: list[str] | None = None) -> str:
    today = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%d")
    pages = SITEMAP_PAGES + [f"blog/{post['slug']}.html" for post in BLOG_POSTS]    # each post, not only the index
    pages += [f"digest/{m}.html" for m in (digest_months_ or [])]
    urls = "".join(f"<url><loc>{SITE}{p}</loc><lastmod>{today}</lastmod></url>" for p in pages)
    return '<?xml version="1.0" encoding="UTF-8"?>\n<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">' + urls + "</urlset>\n"


OW_BLOB = "https://github.com/imal1ice/ownerwatch/blob/main/examples/erc-8241/"
DISCLOSURES = [  # (protocol, what it shows, records verified clean, example file)
    ("Aave V3 (Ethereum core)", "Pool, addresses provider and ACLManager — 24 role holders and two timelocks, replayed from the logs.", "89", "aave-v3-drafted.json"),
    ("Compound III (USDC)", "Comet and Configurator, upgradeable only through a proxy admin owned by the 48-hour Compound Timelock.", "12", "compound-iii-usdc.json"),
    ("Uniswap V3 Factory", "a pure ownership chain resolving to the Uniswap Timelock (48h) — no roles, no proxy.", "8", "uniswap-v3.json"),
    ("Morpho Blue", "an immutable singleton owned by a multisig — no upgrade path at all.", "6", "morpho-blue.json"),
    ("Beanstalk", "an EIP-2535 Diamond whose facets are replaceable via diamondCut — an upgrade path no proxy slot reveals — gated by its owner, a 5-of-9 multisig, with no timelock.", "8", "beanstalk.json"),
]

DISCLOSURES_TEMPLATE = """<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Chain-verified control disclosures (ERC-8241)</title>
<link rel="icon" type="image/png" href="favicon.png">
<meta name="description" content="Machine-checkable ERC-8241 control disclosures for major DeFi protocols, each verified clean against on-chain state with ownerwatch.">
<meta property="og:type" content="website">
<meta property="og:title" content="Chain-verified control disclosures (ERC-8241)">
<meta property="og:description" content="Machine-checkable ERC-8241 control disclosures for major DeFi protocols, each verified clean against the chain with ownerwatch.">
<meta property="og:url" content="https://imal1ice.github.io/admin-feed/disclosures.html">
<meta property="og:image" content="https://imal1ice.github.io/admin-feed/og-image.png">
<meta name="twitter:card" content="summary_large_image">
<style>
:root{--bg:#fff;--fg:#1a1a1a;--muted:#666;--line:#e5e5e5}
@media(prefers-color-scheme:dark){:root{--bg:#111;--fg:#eee;--muted:#999;--line:#2a2a2a}}
body{background:var(--bg);color:var(--fg);font:15px/1.5 system-ui,sans-serif;max-width:860px;margin:0 auto;padding:24px 16px}
h1{font-size:22px;margin:0 0 4px} p.sub{color:var(--muted);margin:0 0 20px}
h2{font-size:14px;color:var(--muted);font-weight:600;letter-spacing:.04em;text-transform:uppercase;margin:28px 0 8px}
a{color:inherit} code{font-size:13px}
table{border-collapse:collapse;width:100%;font-size:14px;margin:12px 0} td,th{text-align:left;padding:6px 10px 6px 0;border-bottom:1px solid var(--line);vertical-align:top} th{color:var(--muted);font-weight:600}
footer{color:var(--muted);font-size:13px;margin-top:32px}
</style></head><body>
<h1>Chain-verified control disclosures</h1>
<p class="sub"><a href="./">admin-feed</a> · ERC-8241 control disclosures by <a href="https://github.com/imal1ice/ownerwatch">ownerwatch</a></p>

<p>A control disclosure states, in a machine-checkable file, exactly <strong>who can change a protocol's contracts</strong> — every owner, proxy admin, role holder, Safe signer and timelock. <a href="https://github.com/imal1ice/ownerwatch">ownerwatch</a> drafts it from the chain and <code>disclosure check</code> verifies every claim against on-chain state, so a reader never has to trust the prose. Here are five, for public protocols, each checking clean at a pinned block.</p>

<table>
<tr><th>Protocol</th><th>What the disclosure shows</th><th>Records verified</th><th>Disclosure</th></tr>
%%ROWS%%
</table>
<p class="sub">“Records verified” is how many claims the checker settled against the chain with zero mismatches and zero undisclosed powers. Each example is pinned to a block; re-draft at the current block to re-verify.</p>

<h2>How it works</h2>
<p>Three commands: <code>disclosure draft</code> writes the file from the chain, <code>disclosure check</code> verifies it (and fails CI on any drift), and the ownerwatch GitHub Action emits a live status badge that goes red the moment on-chain control drifts from the disclosure. The 10-minute walk-through is the <a href="https://github.com/imal1ice/ownerwatch/blob/main/docs/disclosure-quickstart.md">control-disclosure quickstart</a>.</p>

<h2>Want yours?</h2>
<p>If you publish a governance or security page, a machine-checkable disclosure turns “trust our docs” into “check the chain.” I draft it, chain-verify every claim, and wire the CI check and the live badge into your repo. Write to <a href="mailto:imal1ice@proton.me">imal1ice@proton.me</a>. Before anything is paid I share the terms, including where I am based, so you can decide whether you are able to work with me.</p>

<footer><a href="./">← admin-feed</a> · <a href="transparency.html">Control surface at a glance</a> · <a href="https://github.com/imal1ice/ownerwatch">ownerwatch</a></footer>
</body></html>"""


def render_disclosures() -> str:
    rows = "\n".join(
        f'<tr><td>{html.escape(name)}</td><td>{html.escape(what)}</td><td>{html.escape(n)} records ok</td>'
        f'<td><a href="{OW_BLOB}{html.escape(f)}">JSON</a></td></tr>'
        for name, what, n, f in DISCLOSURES)
    return DISCLOSURES_TEMPLATE.replace("%%ROWS%%", rows)


DIAMONDS_TEMPLATE = """<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Who can upgrade your EIP-2535 diamond?</title>
<link rel="icon" type="image/png" href="favicon.png">
<meta name="description" content="A diamond has no ERC-1967 implementation slot, so most monitors miss diamondCut. Check who can replace your facets in one command, proven by simulation, with ownerwatch.">
<meta property="og:type" content="website">
<meta property="og:title" content="Who can upgrade your EIP-2535 diamond?">
<meta property="og:description" content="Most admin monitors read a diamond as immutable and never watch diamondCut. Find out who can swap your facets in one command.">
<meta property="og:url" content="https://imal1ice.github.io/admin-feed/diamonds.html">
<meta property="og:image" content="https://imal1ice.github.io/admin-feed/og-image.png">
<meta name="twitter:card" content="summary_large_image">
<style>
:root{--bg:#fff;--fg:#1a1a1a;--muted:#666;--line:#e5e5e5}
@media(prefers-color-scheme:dark){:root{--bg:#111;--fg:#eee;--muted:#999;--line:#2a2a2a}}
body{background:var(--bg);color:var(--fg);font:15px/1.5 system-ui,sans-serif;max-width:860px;margin:0 auto;padding:24px 16px}
h1{font-size:22px;margin:0 0 4px} p.sub{color:var(--muted);margin:0 0 20px}
h2{font-size:14px;color:var(--muted);font-weight:600;letter-spacing:.04em;text-transform:uppercase;margin:28px 0 8px}
a{color:inherit} code{font-size:13px}
pre{background:var(--line);padding:12px;border-radius:6px;overflow-x:auto;font-size:13px}
ul{padding-left:20px} li{margin:6px 0}
footer{color:var(--muted);font-size:13px;margin-top:32px}
</style></head><body>
<h1>Who can upgrade your EIP-2535 diamond?</h1>
<p class="sub"><a href="./">admin-feed</a> &middot; a control-surface note by <a href="https://github.com/imal1ice/ownerwatch">ownerwatch</a></p>

<p>A <strong>diamond</strong> (EIP-2535) splits a contract into <em>facets</em> whose code is replaced through <code>diamondCut</code>. That is its strength &mdash; and its blind spot. A diamond has <strong>no ERC-1967 implementation slot</strong>, so most admin-monitoring tools read it as a fixed, non-upgradeable contract and never watch <code>diamondCut</code> at all. The path that can replace any facet&rsquo;s code is, by default, <strong>unseen</strong> by the monitors a protocol&rsquo;s users rely on.</p>
<p>So the first question &mdash; for your own diamond, or one you depend on &mdash; is simply: <strong>who can call <code>diamondCut</code>, and with what delay?</strong></p>

<h2>Check it in one command</h2>
<pre>pip install ownerwatch
ownerwatch probe --prove --markdown --rpc https://ethereum-rpc.publicnode.com &lt;yourDiamond&gt;</pre>
<p><a href="https://github.com/imal1ice/ownerwatch">ownerwatch</a> resolves a diamond&rsquo;s <code>diamondCut</code> gate and <strong>proves it by simulation</strong> &mdash; an empty <code>diamondCut</code> that <em>succeeds from the gate and reverts from a stranger</em> shows who really holds the upgrade power. It reports the full facet set and walks the control graph above the gate (owner &rarr; Safe &rarr; timelock &rarr; signers), the same for a diamond as for any proxy. Read-only; nothing is sent on-chain.</p>

<h2>How to read the result</h2>
<ul>
<li><strong>A single EOA on the gate</strong> &mdash; one key can replace any facet&rsquo;s code (and often pause or change roles) immediately, with no delay. The chain shows an address, not how the key is held; an MPC or hardware setup looks the same, so confirm custody.</li>
<li><strong>A Safe with no timelock</strong> &mdash; a multisig can swap facets in one transaction, no on-chain delay to watch.</li>
<li><strong>A timelock in front</strong> &mdash; facet changes are queued and visible for the delay before they execute. The strongest shape.</li>
<li><strong>No <code>diamondCut</code> exposed</strong> &mdash; the diamond may be effectively immutable, or use a non-standard gate; read the facets to be sure.</li>
</ul>
<p>This is a <strong>chain view, not a verdict</strong>: it shows who <em>can</em> upgrade, not whether the team is trustworthy. The absence of a finding is not proof of safety &mdash; only that this read did not surface one.</p>

<h2>Watch it after the check</h2>
<p>A one-off check is a snapshot. To hear about a facet swap, a Safe signer change or a new role grant the moment it happens, ownerwatch emits a ready-to-run monitoring config for the diamond and the gate above it &mdash; it watches <code>DiamondCut</code>, Safe signer and threshold changes, and every queued timelock call. Free and self-hosted, as a CLI, a <a href="https://github.com/imal1ice/ownerwatch-action">GitHub Action</a>, or an MCP server.</p>

<h2>Want it done for you</h2>
<p>ownerwatch is free and MIT-licensed; the self-check above is yours to run. If you&rsquo;d rather have the full picture written up &mdash; every privileged power on your diamond proven from chain state at a pinned block, the gaps between your docs and the chain, and a ready monitoring config &mdash; or have the monitor run for you, write to <a href="mailto:imal1ice@proton.me">imal1ice@proton.me</a>. Before anything is paid I share the terms, including where I am based, so you can decide whether you are able to work with me.</p>

<footer><a href="./">&larr; admin-feed</a> &middot; <a href="transparency.html">Control surface at a glance</a> &middot; <a href="disclosures.html">Control disclosures</a> &middot; <a href="https://github.com/imal1ice/ownerwatch">ownerwatch</a> &middot; updated %%GEN%%</footer>
</body></html>"""


def render_diamonds() -> str:
    gen = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    return DIAMONDS_TEMPLATE.replace("%%GEN%%", gen)


# ---- monthly digest (a citeable, self-updating record: one page and one JSON file per complete month) ----
DIGEST_FIRST = "2026-08"     # the first full calendar month the feed covers (it starts 2026-07-30)
# The digest is published as pages and an RSS feed. A machine-readable JSON form of the feed was declined (D35, 2026-11-08),
# so the per-month JSON files stay off until that changes (D73); the data structure is still what the pages are rendered from.
DIGEST_JSON = False
WATCHLIST = ROOT / "ownerwatch.yaml"
MONTHS = ["January", "February", "March", "April", "May", "June", "July", "August", "September", "October", "November", "December"]
# What each count means, by event name. One proposal can appear in several classes over its life (created, queued,
# executed), so these count events, not proposals.
MODULE_CHANGE_EVENTS = ("EnabledModule", "DisabledModule", "ChangedGuard")
DIGEST_CLASSES = {
    "signerChanges": ("owner or threshold events on multisigs", {"AddedOwner", "RemovedOwner", "ChangedThreshold"}),
    "executed": ("privileged actions executed", {"ExecuteTransaction", "CallExecuted", "PayloadExecuted", "ProposalExecuted", "ExecuteVote",
                                                 "SpellExecuted", "ExecutionFromModuleSuccess", "ExecutionSuccess"}),
    "queuedOrProposed": ("queued or proposed, visible before they ran",
                         {"QueueTransaction", "CallScheduled", "PayloadCreated", "PayloadQueued", "ProposalCreated", "ProposalQueued",
                          "ProposalAdded", "ProposalSubmitted", "ProposalScheduled", "StartVote", "SpellPlotted", "SafeTxProposed",
                          "UpgradePending"}),
    "cancelled": ("cancelled before they ran", {"ProposalCanceled", "CancelTransaction", "ProposalDestroyed", "Cancelled"}),
}


def month_name(m: str) -> str:
    return f"{MONTHS[int(m[5:7]) - 1]} {m[:4]}"


def watched_addresses() -> int:
    """Watched contracts and Safes: distinct (chain, address) pairs in the watch list. The same address on two chains is
    two deployments; a Safe listed both for its events and for its queue is one. Read line by line: standard library only."""
    if not WATCHLIST.exists():
        return 0
    chain, pairs = "", set()
    for line in WATCHLIST.read_text(encoding="utf-8").splitlines():
        m = re.search(r'chain_name:\s*"?([\w-]+)', line)
        if m:
            chain = m.group(1)
        m = re.search(r'address:\s*"?(0x[0-9a-fA-F]{40})', line)
        if m:
            pairs.add((chain, m.group(1).lower()))
    return len(pairs)


SAFESTATE = ROOT / "control" / "safestate.json"
SIGNER_EVENTS = {"AddedOwner", "RemovedOwner", "ChangedThreshold"}


def chain_rpcs() -> dict[str, str]:
    """chain name -> RPC URL, from the watch list (the endpoints the poller itself reads)."""
    out, chain = {}, ""
    if WATCHLIST.exists():
        for line in WATCHLIST.read_text(encoding="utf-8").splitlines():
            m = re.search(r'chain_name:\s*"?([\w-]+)', line)
            if m:
                chain = m.group(1)
            m = re.match(r'\s*rpc_url:\s*"?([^"\s]+)', line)
            if m and chain:
                out.setdefault(chain, m.group(1))
    return out


def safe_states(rows: list[dict]) -> dict[str, dict]:
    """For every signer change, the Safe's threshold and owner count just before the block and at its end, so a line
    can say "5 of 9 before and after". Keyed "chain:address:block". Read once over JSON-RPC (archive state) and cached;
    a read the RPC will not answer this run is left out and retried on the next build. The digest renders without it."""
    import time
    import urllib.request
    cache = json.loads(SAFESTATE.read_text()) if SAFESTATE.exists() else {}
    rpcs = chain_rpcs()
    want = sorted({(r.get("chain", ""), r.get("contract", ""), r.get("block", 0)) for r in rows
                   if r.get("event") in SIGNER_EVENTS and r.get("block")})
    fetched = 0
    for chain, addr, block in want:
        key = f"{chain}:{addr}:{block}"
        if key in cache or chain not in rpcs:
            continue
        # getThreshold() and getOwners(), each at the block before and at the block itself
        calls = [(sel, blk) for blk in (block - 1, block) for sel in ("0xe75235b8", "0xa0e67e2b")]
        body = [{"jsonrpc": "2.0", "id": i, "method": "eth_call", "params": [{"to": addr, "data": sel}, hex(blk)]}
                for i, (sel, blk) in enumerate(calls)]
        req = urllib.request.Request(rpcs[chain], json.dumps(body).encode(), {"Content-Type": "application/json"})
        for attempt in range(3):        # a public gateway rate-limits bursts: pace the reads and try again
            try:
                with urllib.request.urlopen(req, timeout=60) as resp:
                    answers = json.loads(resp.read())
                res = {a["id"]: a["result"] for a in answers if isinstance(a, dict) and isinstance(a.get("result"), str)}
                if len(res) == 4:
                    thr = lambda x: int(x, 16)                              # noqa: E731
                    count = lambda x: int(x[2 + 64:2 + 128], 16)            # noqa: E731  (the array's length word)
                    cache[key] = {"before": [thr(res[0]), count(res[1])], "after": [thr(res[2]), count(res[3])]}
                    fetched += 1
                    break
            except (OSError, ValueError, KeyError, TypeError, http.client.HTTPException):
                pass
            time.sleep(2 ** attempt * 2)
        time.sleep(0.5)
    if fetched:
        SAFESTATE.write_text(json.dumps({k: cache[k] for k in sorted(cache)}, indent=0))
    return cache


def digest_months(rows: list[dict], today: str | None = None) -> list[str]:
    """Complete calendar months with data, oldest first: from DIGEST_FIRST up to the month before the current one."""
    current = (today or dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%d"))[:7]
    return sorted({r.get("ts", "")[:7] for r in rows} & {m for m in {r.get("ts", "")[:7] for r in rows} if DIGEST_FIRST <= m < current})


def digest_data(rows: list[dict], month: str, states: dict | None = None) -> dict:
    """Every figure of one month's digest, as data. The page is rendered from this and nothing else, so the JSON and
    the HTML cannot disagree. `states` (from safe_states) adds each Safe's threshold and owner count before and after."""
    rs = sorted((r for r in rows if r.get("ts", "").startswith(month)), key=lambda r: (r.get("ts", ""), r.get("block", 0)))
    classed = {e: k for k, (_, events) in DIGEST_CLASSES.items() for e in events}
    totals = {"events": len(rs), **{k: 0 for k in DIGEST_CLASSES}, "other": 0}
    for r in rs:
        totals[classed.get(r.get("event"), "other")] += 1
    # signer changes, one entry per Safe per transaction: a rotation is one decision, however many owner events it emits
    changes: dict[tuple, dict] = {}
    for r in rs:
        if r.get("event") not in DIGEST_CLASSES["signerChanges"][1]:
            continue
        c = changes.setdefault((r.get("contract"), r.get("tx_hash")), {
            "date": r["ts"][:10], "label": r.get("label", ""), "chain": r.get("chain", ""), "address": r.get("contract", ""),
            "block": r.get("block", 0), "added": 0, "removed": 0, "thresholdChanged": False, "tx": tx_url(r)})
        if r["event"] == "AddedOwner":
            c["added"] += 1
        elif r["event"] == "RemovedOwner":
            c["removed"] += 1
        else:
            c["thresholdChanged"] = True
    for c in changes.values():
        st = (states or {}).get(f"{c['chain']}:{c['address']}:{c['block']}")
        if st:      # read from archive state at the block before and at the block itself
            c["before"] = {"threshold": st["before"][0], "owners": st["before"][1]}
            c["after"] = {"threshold": st["after"][0], "owners": st["after"][1]}
    by_contract = collections.Counter((r.get("label", ""), r.get("chain", ""), r.get("contract", "")) for r in rs)
    # what ran on a Safe without its signers, and any change to what can: a module's executions, and modules or guards
    # enabled, disabled or replaced. The executions are also inside totals["executed"]; this says how many of them.
    by_module = [r for r in rs if r.get("event") == "ExecutionFromModuleSuccess"]
    return {
        "month": month, "title": f"DeFi admin activity: {month_name(month)}", "url": f"{SITE}digest/{month}.html",
        "source": SITE, "watchedAddresses": watched_addresses(),
        "totals": totals,
        "safesWithSignerChanges": len({(c["chain"], c["address"]) for c in changes.values()}),
        "signerChangeTransactions": len(changes),
        "signerChanges": list(changes.values()),
        "moduleExecutions": len(by_module),
        "moduleExecutionSafes": len({(r.get("chain", ""), r.get("contract", "")) for r in by_module}),
        "moduleFailures": sum(1 for r in rs if r.get("event") == "ExecutionFromModuleFailure"),
        "moduleChanges": [{"date": r["ts"][:10], "label": r.get("label", ""), "chain": r.get("chain", ""), "event": r.get("event", ""),
                           "tx": tx_url(r)} for r in rs if r.get("event") in MODULE_CHANGE_EVENTS],
        "cancelled": [{"date": r["ts"][:10], "label": r.get("label", ""), "chain": r.get("chain", ""), "event": r.get("event", ""),
                       "tx": tx_url(r)} for r in rs if r.get("event") in DIGEST_CLASSES["cancelled"][1]],
        "byChain": dict(collections.Counter(r.get("chain", "") for r in rs).most_common()),
        "bySeverity": dict(collections.Counter(r.get("severity", "") for r in rs).most_common()),
        "byContract": [{"label": l, "chain": c, "address": a, "events": n} for (l, c, a), n in by_contract.most_common()],
        "otherEvents": dict(collections.Counter(r.get("event", "") for r in rs if r.get("event") not in classed).most_common()),
        "definitions": {k: {"meaning": meaning, "events": sorted(events)} for k, (meaning, events) in DIGEST_CLASSES.items()},
    }


_DIGEST_STYLE = """<style>
:root{--bg:#fff;--fg:#1a1a1a;--muted:#666;--line:#e5e5e5;--accent:#b00020}
@media(prefers-color-scheme:dark){:root{--bg:#111;--fg:#eee;--muted:#999;--line:#2a2a2a;--accent:#ff6b6b}}
body{background:var(--bg);color:var(--fg);font:16px/1.6 system-ui,sans-serif;max-width:720px;margin:0 auto;padding:24px 16px}
h1{font-size:26px;line-height:1.25;margin:0 0 6px} p.sub{color:var(--muted);margin:0 0 28px}
h2{font-size:18px;margin:32px 0 8px}
.stats{display:grid;grid-template-columns:repeat(auto-fit,minmax(150px,1fr));gap:12px;margin:24px 0}
.stat{border:1px solid var(--line);border-radius:8px;padding:12px}
.stat b{display:block;font-size:28px;line-height:1.1;color:var(--accent)} .stat span{font-size:14px;color:var(--muted)}
table{border-collapse:collapse;width:100%;font-size:15px} td,th{text-align:left;padding:6px 8px;border-bottom:1px solid var(--line)}
td.n,th.n{text-align:right;font-variant-numeric:tabular-nums}
ul{padding-left:20px} li{margin:6px 0} a{color:inherit} code{font-size:14px}
pre{background:var(--line);padding:12px;border-radius:6px;overflow-x:auto;font-size:13px}
footer{color:var(--muted);font-size:14px;margin-top:40px;border-top:1px solid var(--line);padding-top:12px}
</style>"""


def _plural(n: int, word: str) -> str:
    return f"{n} {word}" + ("" if n == 1 else "s")


def digest_desc(d: dict) -> str:
    """One sentence with the month's headline figures: the page's description and its feed entry."""
    t = d["totals"]
    return (f"{t['events']} admin-surface events on {d['watchedAddresses']} watched control contracts and Safes in {month_name(d['month'])}: "
            f"{_plural(d['safesWithSignerChanges'], 'Safe')} changed signers, {t['executed']} privileged "
            f"actions executed, {t['queuedOrProposed']} queued or proposed. Each one links to its transaction.")


def render_digest(d: dict, prev: dict | None, nxt: str | None) -> str:
    e = html.escape
    t, month = d["totals"], d["month"]
    desc = digest_desc(d)
    out = [f'<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">'
           f'<title>{e(d["title"])}</title><meta name="description" content="{e(desc, quote=True)}">'
           + (f'<link rel="alternate" type="application/json" href="{month}.json">' if DIGEST_JSON else "") +
           f'<link rel="alternate" type="application/rss+xml" title="admin-feed monthly digest" href="rss.xml">'
           f'{head_extra(d["title"], desc, d["url"])}{_DIGEST_STYLE}</head><body>',
           f'<h1>{e(d["title"])}</h1>',
           f'<p class="sub">Monthly digest of the <a href="../">admin-feed</a> &middot; <a href="./">all months</a>'
           + (f' &middot; <a href="{month}.json">this month as JSON</a>' if DIGEST_JSON else "") + "</p>",
           f'<p>The <a href="../">admin-feed</a> watches the control contracts of major DeFi protocols &mdash; timelocks, governors, treasuries '
           f'and owner multisigs, {d["watchedAddresses"]} contracts and Safes on Ethereum, Arbitrum, Optimism and Base &mdash; and records every '
           f'admin-surface event they emit. This is what it recorded in {month_name(month)}. Every figure is a count of on-chain events, '
           f'each one linked to its transaction. It is a record, not a judgement about any project.</p>',
           '<div class="stats">',
           f'<div class="stat"><b>{t["events"]}</b><span>admin-surface events recorded</span></div>']
    out.append(f'<div class="stat"><b>{d["safesWithSignerChanges"]}</b><span>multisigs that changed signers or threshold</span></div>')
    for k in ("executed", "queuedOrProposed", "cancelled"):
        out.append(f'<div class="stat"><b>{t[k]}</b><span>{e(DIGEST_CLASSES[k][0])}</span></div>')
    out.append("</div>")
    if prev:
        p = prev["totals"]
        out.append(f'<p>For comparison, {month_name(prev["month"])}: {p["events"]} events, {_plural(prev["safesWithSignerChanges"], "multisig")} '
                   f'changed signers or threshold, {p["executed"]} executed, {p["queuedOrProposed"]} queued or proposed, {p["cancelled"]} cancelled.</p>')

    out.append("<h2>Who changed their keys</h2>")
    if d["signerChanges"]:
        out.append(f'<p>A change to who holds a multisig\'s keys is one of the sharpest control events. In {month_name(month)}, '
                   f'{_plural(d["safesWithSignerChanges"], "watched Safe")} changed signers or threshold, in '
                   f'{_plural(d["signerChangeTransactions"], "transaction")} ({t["signerChanges"]} owner or threshold events in all). '
                   f'One line per Safe per transaction:</p><ul>')
        for c in d["signerChanges"]:
            what = ", ".join(x for x in (_plural(c["added"], "signer") + " added" if c["added"] else "",
                                         _plural(c["removed"], "signer") + " removed" if c["removed"] else "",
                                         "threshold changed" if c["thresholdChanged"] else "") if x)
            if c.get("before") and c.get("after"):
                b, a = (f'{c[k]["threshold"]} of {c[k]["owners"]}' for k in ("before", "after"))
                what += f"; {b} before and after" if a == b else f"; {b} before, {a} after"
            link = f' (<a href="{e(c["tx"])}">transaction</a>)' if c["tx"] else ""
            out.append(f'<li>{e(c["date"])} &middot; <b>{e(c["label"])}</b> ({e(c["chain"])}): {what}{link}</li>')
        out.append("</ul><p>These are ordinary Safe <code>AddedOwner</code>, <code>RemovedOwner</code> and <code>ChangedThreshold</code> events, "
                   "public the moment they land. Listing one is not a comment on it: signers change for ordinary reasons. The point of "
                   "listing them is that someone reads them. A line without &ldquo;threshold changed&rdquo; means that transaction "
                   "emitted no <code>ChangedThreshold</code> event. &ldquo;5 of 9&rdquo; is the Safe's threshold and number of owners, "
                   "read from chain state at the block before the change and at the block of the change.</p>")
    else:
        out.append(f"<p>None of the watched Safes changed a signer or its threshold in {month_name(month)}.</p>")

    out.append("<h2>What ran without the signers</h2>")
    n, k = d["moduleExecutions"], d["moduleExecutionSafes"]
    before = f' ({month_name(prev["month"])}: {prev["moduleExecutions"]}.)' if prev else ""
    if n:
        out.append(f'<p>A module enabled on a Safe executes without collecting signatures: the threshold does not apply to it. '
                   f'In {month_name(month)}, {n} of the {t["executed"]} executed actions counted above were carried out by a module '
                   f'(<code>ExecutionFromModuleSuccess</code>), on {_plural(k, "watched Safe")}.{before}'
                   + (f' {_plural(d["moduleFailures"], "module call")} failed (<code>ExecutionFromModuleFailure</code>).' if d["moduleFailures"] else "")
                   + "</p>")
    else:
        out.append(f"<p>No module executed on a watched Safe in {month_name(month)}: every executed action counted above went through "
                   f"signers, a timelock or a vote.{before}</p>")
    if d["moduleChanges"]:
        out.append("<p>Changes to what can act without the signers, or stop them:</p><ul>")
        for c in d["moduleChanges"]:
            link = f' (<a href="{e(c["tx"])}">transaction</a>)' if c["tx"] else ""
            out.append(f'<li>{e(c["date"])} &middot; <b>{e(c["label"])}</b> ({e(c["chain"])}): <code>{e(c["event"])}</code>{link}</li>')
        out.append("</ul>")
    else:
        out.append(f"<p>No watched Safe enabled or disabled a module, or changed its transaction guard, in {month_name(month)} "
                   "(<code>EnabledModule</code>, <code>DisabledModule</code>, <code>ChangedGuard</code>).</p>")
    out.append('<p>A module acting is ordinary: it is how automation on a Safe works. It is counted here because &ldquo;N of M&rdquo; '
               'does not describe it. More in <a href="../blog/safe-modules-beside-the-threshold.html">the door beside the threshold</a>.</p>')

    out.append("<h2>Cancelled before it ran</h2>")
    if d["cancelled"]:
        out.append("<ul>")
        for c in d["cancelled"]:
            link = f' (<a href="{e(c["tx"])}">transaction</a>)' if c["tx"] else ""
            out.append(f'<li>{e(c["date"])} &middot; <b>{e(c["label"])}</b> ({e(c["chain"])}): <code>{e(c["event"])}</code>{link}</li>')
        out.append("</ul>")
    else:
        out.append(f"<p>No watched timelock or governor recorded a cancellation in {month_name(month)}.</p>")

    out.append('<h2>Where the activity was</h2><table><tr><th>Control contract</th><th>Chain</th><th class="n">Events</th></tr>')
    for c in d["byContract"][:12]:
        base = EXPLORERS.get(c["chain"], "")
        name = f'<a href="{base}/address/{e(c["address"])}">{e(c["label"])}</a>' if base and c["address"].startswith("0x") else e(c["label"])
        out.append(f'<tr><td>{name}</td><td>{e(c["chain"])}</td><td class="n">{c["events"]}</td></tr>')
    quiet = len(d["byContract"]) - 12
    out.append("</table>" + (f"<p>{_plural(quiet, 'more contract')} had events this month"
                             + ("; the full list is in the JSON" if DIGEST_JSON else "") + ".</p>" if quiet > 0 else ""))
    out.append("<p>By chain: " + ", ".join(f"{e(k)} {v}" for k, v in d["byChain"].items()) + ".</p>")

    out.append("<h2>How to read these numbers</h2><ul>")
    for k, (meaning, events) in DIGEST_CLASSES.items():
        out.append(f"<li><b>{e(meaning[0].upper() + meaning[1:])}</b>: " + ", ".join(f"<code>{e(x)}</code>" for x in sorted(events)) + ".</li>")
    if d["otherEvents"]:
        out.append(f'<li><b>Everything else</b> ({t["other"]}): ' + ", ".join(f"<code>{e(k)}</code> {v}" for k, v in d["otherEvents"].items()) + ".</li>")
    out.append("</ul><p>These count events, not proposals: one proposal can appear as created, queued and executed. The counts cover the "
               "watch list and nothing else, so they describe these contracts, not DeFi as a whole. A contract with no events emitted "
               "none; that says nothing about what happened off-chain. Events are decoded from public chain state with "
               '<a href="https://github.com/imal1ice/ownerwatch">ownerwatch</a>; the watch list and the poller are in the '
               '<a href="https://github.com/imal1ice/admin-feed">repository</a>, and the catalog of what is decoded is in the '
               '<a href="../control/methodology.html">methodology</a>.</p>')
    out.append("<h2>Cite</h2><p>"
               + (f'The same figures are in <a href="{month}.json">{month}.json</a>, generated from the same data as this page. ' if DIGEST_JSON else "")
               + f'To cite: <em>imal1ice, &ldquo;{e(d["title"])}&rdquo;, admin-feed monthly digest, {e(d["url"])}</em>.</p>')
    nav = [f'<a href="{prev["month"]}.html">&larr; {month_name(prev["month"])}</a>' if prev else "",
           f'<a href="{nxt}.html">{month_name(nxt)} &rarr;</a>' if nxt else ""]
    out.append("<footer>" + " &middot; ".join(x for x in (*nav, '<a href="./">All months</a>', '<a href="rss.xml">Digest RSS</a>',
                                                          '<a href="../">Live feed</a>', '<a href="../blog/">Blog</a>') if x)
               + ". Read from the chain with <a href=\"https://github.com/imal1ice/ownerwatch\">ownerwatch</a>.</footer></body></html>")
    return "\n".join(out)


def render_digests(rows: list[dict], today: str | None = None, states: dict | None = None) -> dict:
    """{path: text} for every complete month: digest/<month>.html, digest/<month>.json, the index and latest.json.
    A new month appears by itself on the first build after it ends."""
    months = digest_months(rows, today)
    data = [digest_data(rows, m, states) for m in months]
    out = {}
    for i, d in enumerate(data):
        out[f"digest/{d['month']}.html"] = render_digest(d, data[i - 1] if i else None, months[i + 1] if i + 1 < len(months) else None)
        if DIGEST_JSON:
            out[f"digest/{d['month']}.json"] = json.dumps(d, indent=1)
    title = "DeFi admin activity, month by month"
    desc = "A monthly record of admin-surface events on major DeFi control contracts: multisig signer changes, executed and queued privileged actions, cancellations. Each figure links to its transactions."
    idx = [f'<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">'
           f'<title>{title}</title><meta name="description" content="{html.escape(desc, quote=True)}">'
           '<link rel="alternate" type="application/rss+xml" title="admin-feed monthly digest" href="rss.xml">'
           f'{head_extra(title, desc, SITE + "digest/")}{_DIGEST_STYLE}</head><body>',
           f"<h1>{title}</h1>",
           '<p class="sub">Monthly digest of the <a href="../">admin-feed</a>'
           + (' &middot; <a href="latest.json">latest month as JSON</a>' if DIGEST_JSON else "")
           + ' &middot; <a href="rss.xml">RSS (one entry a month)</a></p>',
           "<p>What the admin-feed recorded on the control contracts it watches, one page per complete month. Counts of on-chain events, "
           "each linked to its transaction; a record, not a judgement about any project.</p>",
           '<table><tr><th>Month</th><th class="n">Events</th><th class="n">Multisigs that changed signers</th><th class="n">Executed</th>'
           '<th class="n">Queued or proposed</th><th class="n">Cancelled</th></tr>']
    for d in reversed(data):
        t = d["totals"]
        idx.append(f'<tr><td><a href="{d["month"]}.html">{month_name(d["month"])}</a></td><td class="n">{t["events"]}</td>'
                   f'<td class="n">{d["safesWithSignerChanges"]}</td><td class="n">{t["executed"]}</td>'
                   f'<td class="n">{t["queuedOrProposed"]}</td><td class="n">{t["cancelled"]}</td></tr>')
    idx.append("</table><p>Months before November 2026 were read from chain history when the watch list was assembled in late October 2026; "
               "later months are recorded by the poller as it runs. Queued Safe transactions come from the Safe Transaction Service and are only seen live, "
               "so they are absent from the months read from history.</p>"
               '<footer><a href="../">Live feed</a> &middot; <a href="rss.xml">Digest RSS</a> &middot; <a href="../blog/">Blog</a>. '
               'Read from the chain with <a href="https://github.com/imal1ice/ownerwatch">ownerwatch</a>.</footer></body></html>')
    out["digest/index.html"] = "\n".join(idx)
    if data and DIGEST_JSON:
        out["digest/latest.json"] = json.dumps(data[-1], indent=1)
    # one feed entry per month, dated the first day after the month ends, so a reader can follow the series with no account
    items = []
    for d in reversed(data):
        y, m = int(d["month"][:4]), int(d["month"][5:7])
        pub = dt.datetime(y + (m == 12), m % 12 + 1, 1, tzinfo=dt.timezone.utc).strftime("%a, %d %b %Y %H:%M:%S +0000")
        items.append(f"<item><title>{xml_text(d['title'])}</title><link>{d['url']}</link><guid>{d['url']}</guid>"
                     f"<pubDate>{pub}</pubDate><description>{xml_text(digest_desc(d))}</description></item>")
    out["digest/rss.xml"] = ('<?xml version="1.0" encoding="UTF-8"?>\n<rss version="2.0"><channel>'
                             "<title>admin-feed monthly digest</title>"
                             f"<link>{SITE}digest/</link>"
                             "<description>DeFi admin activity, month by month: multisig signer changes, executed and queued "
                             "privileged actions, cancellations, counted from on-chain events. Each entry is dated the first day "
                             "after the month it covers.</description>"
                             + "".join(items) + "</channel></rss>")
    return out


# ---- blog (reputation funnel; posts are hand-authored HTML bodies) ----
BLOG_POSTS = [
    {
        "slug": "safe-modules-beside-the-threshold",
        "title": "The door beside the threshold: what a Safe module can do without the signers",
        "date": "2026-12-08",
        "desc": "Five of the 24 multisigs I watch have a module enabled: an address the Safe takes orders from without asking its signers. What a module is, what a guard is, four questions to ask, and how to check any Safe yourself.",
        "body": """
<p>&ldquo;5 of 9&rdquo; is the number everyone quotes about a multisig. It says how many signers must agree before the Safe does anything. It is true for one door.</p>
<p>A Safe has a second door. A <strong>module</strong> is an address the Safe has agreed to take orders from, in practice a contract. When an enabled module calls <code>execTransactionFromModule</code>, the Safe executes that call without collecting a single signature. The threshold is not consulted. The source of Safe 1.3.0 describes the function in one line: it &ldquo;allows a Module to execute a Safe transaction without any further confirmations&rdquo;.</p>
<p>That is a feature, not a flaw. Spending limits, role-based permissions and recovery paths are built as modules. But it means the threshold describes a Safe only as far as its modules allow. The <a href="reading-a-signer-rotation.html">last note</a> was about who holds the keys. This one is about what can act without them.</p>

<h2>What I see on the Safes I watch</h2>
<p>I watch 24 multisigs that sit in the control path of DeFi protocols, on Ethereum, Arbitrum and Base. Read from chain state on 8 December 2026:</p>
<ul>
<li><strong>5 of the 24</strong> have at least one module enabled. One has three, one has two, three have one.</li>
<li>That is eight enabled modules and seven distinct contracts: one is enabled on two Safes. <strong>That shared one is an upgradeable proxy</strong>, so the code that can act without the signers can itself be replaced by whoever controls the proxy.</li>
<li>None of the eight is a plain key.</li>
<li><strong>1 of the 24</strong> has a transaction guard: code that runs on each transaction the signers approve and can refuse it.</li>
</ul>
<p>I am not naming them, and none of this is a finding. A module can be narrow and well reviewed. The point is only that for five of these 24, &ldquo;N of M&rdquo; is not the whole answer to &ldquo;who can move this Safe?&rdquo;.</p>

<h2>Four questions to ask about any Safe</h2>
<p><strong>1. Is any module enabled?</strong> The Safe will tell you. An empty list means the threshold really is the only door.</p>
<p><strong>2. What is the module?</strong> A contract with fixed code is one thing. A proxy is another: then the question moves to who can upgrade it. If the module has an owner, that owner is now part of the Safe's control path.</p>
<p><strong>3. What can it do?</strong> On the Safe versions I read for this note (1.3.0 and 1.4.1; all five Safes above run 1.3.0), the Safe checks one thing about a module call: that the caller is an enabled module. Any other limit is in the module's code. A module that can only pay one address a capped amount is very different from one that forwards any call, and only its code says which it is.</p>
<p><strong>4. Is there a guard?</strong> A guard does the opposite of a module: it cannot act, but it can stop a transaction the signers approved. Whoever chose the guard's code chose what the signers are allowed to do.</p>

<h2>Check one yourself</h2>
<p>The module list is one call. The first argument is the list's fixed starting point, the second is how many to return:</p>
<pre>cast call &lt;safe&gt; "getModulesPaginated(address,uint256)(address[],address)" 0x0000000000000000000000000000000000000001 10 --rpc-url &lt;rpc&gt;</pre>
<p>A Safe with no module answers <code>[]</code>. To read the modules, the guard, the threshold and the signers together, and follow each module to whoever controls it:</p>
<pre>pip install ownerwatch
ownerwatch probe --rpc &lt;rpc&gt; &lt;safe&gt;</pre>
<p>On one of the five Safes above it prints this (addresses and the threshold removed):</p>
<pre>0x&hellip;: safe  safe N-of-M  modules=0x&hellip;
    ! Safe module 0x&hellip; (contract) can execute without the signers</pre>
<p>Where a guard is set, it adds a line saying the guard runs on every Safe transaction and can revert any of them. The lines after that are the module itself: its owner if it has one, and its implementation if it is a proxy.</p>

<h2>Watching for a change</h2>
<p>On a Safe that already exists, enabling a module takes a Safe transaction, so the signers agreed to it once. (A module can also be put in place when the Safe is created.) The Safe logs each step: <code>EnabledModule</code>, <code>DisabledModule</code>, <code>ChangedGuard</code>. After that, every action a module takes is logged as <code>ExecutionFromModuleSuccess</code>, or <code>ExecutionFromModuleFailure</code> when the call it made failed.</p>
<p>Those events are worth an alert on any Safe you depend on. A threshold that never changes can sit beside a module list that does.</p>

<h2>If you want the full map</h2>
<p>The tool is free and MIT-licensed, and everything above can be reproduced with it. If you would rather have the whole control surface of a deployment read for you &mdash; every owner, admin, role holder, Safe signer, module and timelock role, each privileged power proven by simulation at a pinned block &mdash; <a href="https://github.com/imal1ice/ownerwatch/blob/main/docs/one-time-review.md">that is the review I do</a>.</p>
"""
    },
    {
        "slug": "reading-a-signer-rotation",
        "title": "Six multisigs changed their signers in November. Here is how to read that.",
        "date": "2026-12-03",
        "desc": "In November, six of the 24 multisigs I watch changed who holds their keys; none changed its threshold. What a signer change tells you, what it leaves out, and how to check any Safe yourself.",
        "body": """
<p>In November, six of the 24 multisigs I watch changed who holds their keys. None of them changed its threshold. I am not naming them here; the <a href="../digest/2026-11.html">November digest</a> lists each one with its transaction. This note is about how to read a signer change when you see one, because the event tells you less than it seems to.</p>

<h2>What the chain actually records</h2>
<p>A Safe emits <code>AddedOwner</code>, <code>RemovedOwner</code> and <code>ChangedThreshold</code>. That is all. It does not say why, who the new signer is, or whether the old key was lost, rotated or retired. Everything beyond those three events is context you have to find elsewhere: a governance post, an announcement, or nothing.</p>

<h2>Three questions the events do answer</h2>
<p><strong>1. Did the threshold move?</strong> In all seven transactions it did not. A swap that keeps &ldquo;5 of 9&rdquo; at &ldquo;5 of 9&rdquo; changes who can sign, not how many must agree.</p>
<p><strong>2. Did the number of owners move while the threshold stayed?</strong> This is the one that is easy to miss. Adding owners without raising the threshold lowers the share of signers needed: 3 of 5 is more than half, 3 of 7 is less. Removing owners without lowering it raises the share. In four of the seven transactions the owner count ended where it started; in three it did not. Neither direction is wrong. It is a change in the security model that no <code>ChangedThreshold</code> event announces, so you only see it if you compare the counts before and after.</p>
<p><strong>3. How many seats changed at once?</strong> One seat is a rotation. Most of the seats in one transaction is a different event: afterwards, the group that can sign is largely a new group. November's changes ranged from a single seat to more than half the seats in one transaction. Again, not a judgement: a committee can be replaced for ordinary reasons. But &ldquo;the multisig you reviewed&rdquo; and &ldquo;the multisig that exists now&rdquo; can stop being the same thing in one block.</p>

<h2>How to check a Safe yourself</h2>
<p>The current threshold and owners, by hand:</p>
<pre>cast call &lt;safe&gt; "getThreshold()(uint256)" --rpc-url &lt;rpc&gt;
cast call &lt;safe&gt; "getOwners()(address[])" --rpc-url &lt;rpc&gt;</pre>
<p>Or in one line, with its modules and guard:</p>
<pre>pip install ownerwatch
ownerwatch probe --rpc &lt;rpc&gt; &lt;safe&gt;</pre>
<p>To look back over a block range for the three events, write a watch config for the Safe and replay it:</p>
<pre>ownerwatch probe --yaml --rpc &lt;rpc&gt; &lt;safe&gt; &gt; config.yaml
ownerwatch backfill --config config.yaml --from-block &lt;first&gt; --to-block &lt;last&gt;</pre>
<p>A signer change prints like this, one entry per event:</p>
<pre>[CRITICAL] Protocol Safe (0x&hellip;) on ethereum
Safe.RemovedOwner: Safe owner removed 0x&hellip;
block &hellip; tx 0x&hellip;
[CRITICAL] Protocol Safe (0x&hellip;) on ethereum
Safe.AddedOwner: Safe owner added 0x&hellip;
block &hellip; tx 0x&hellip;</pre>
<p>The replay needs an RPC that serves logs over the range you ask for. The same config, run continuously with <code>ownerwatch run --config config.yaml</code>, tells you the next time it happens.</p>
<p>While you are there, read the modules line. A module enabled on a Safe executes without the signers, so a threshold that looks right says little if one is attached that you have not looked at.</p>

<h2>What I take from it</h2>
<p>A threshold is a ratio, and half of the ratio can change without the event named after it. If a multisig guards something you depend on, the number to watch is not only &ldquo;5&rdquo;. It is &ldquo;5 of what, held by whom, since when&rdquo;.</p>
<p>The digest is published every month, each figure linked to its transactions, so anyone can check them: <a href="../digest/">month by month</a>, with an <a href="../digest/rss.xml">RSS feed</a>.</p>

<h2>If you want the full map</h2>
<p>The tool is free and MIT-licensed, and everything above can be reproduced with it. If you would rather have the whole control surface of a deployment read for you &mdash; every owner, admin, role holder, Safe signer, module and timelock role, each privileged power proven by simulation at a pinned block &mdash; <a href="https://github.com/imal1ice/ownerwatch/blob/main/docs/one-time-review.md">that is the review I do</a>.</p>
"""
    },
    {
        "slug": "who-can-cancel-the-timelock",
        "title": "A timelock is only as good as who can cancel it",
        "date": "2026-12-01",
        "desc": "A control disclosure can match the chain on every record and still say nothing about who can schedule, execute and cancel on the timelock guarding every upgrade. An outside test of my own checker showed exactly that. What the gap is, how to read it on any timelock, and what I changed.",
        "body": """
<p>A 24-hour timelock sounds like a guarantee: any upgrade sits on-chain, visible to everyone, for a day before it can run. It is a guarantee of exactly one thing &mdash; that the change cannot run <em>early</em>. Whether anyone can <em>stop</em> it is a separate question, with a separate answer on-chain that almost nobody reads.</p>
<p>I found out how easy that question is to skip from my own tool.</p>

<h2>A disclosure that passed, and what it left out</h2>
<p>I maintain <a href="https://github.com/imal1ice/ownerwatch">ownerwatch</a>, which drafts and checks <a href="../disclosures.html">control disclosures</a>: a machine-checkable file stating who can change a protocol's contracts, verified record by record against the chain. Recently someone I don't know ran it against a live token and published the files and the exact commands (they are credited in the <a href="https://github.com/imal1ice/ownerwatch/blob/main/CHANGELOG.md">changelog</a>). I am not naming the token; the shape is what matters.</p>
<p>The disclosure my tool drafted checked clean: <strong>13 records verified, 0 mismatches, 0 undisclosed powers</strong>. It said, correctly, that upgrades and ownership sit behind two timelocks with a 24-hour delay each.</p>
<p>What it did not say: <strong>one address was the only proposer, the only executor and the only canceller on both timelocks.</strong> I replayed the role logs myself and it held. Within the 24-hour window, the only address that could cancel a queued operation was the address that queued it.</p>
<p>Nothing in the file was false. It passed because of what &ldquo;complete&rdquo; meant: my checker looked for undeclared control on the <em>declared components</em>, and a timelock appeared in the file as a controller with a delay &mdash; not as a component with roles of its own. The file told the truth and left out the part that decides what the delay is worth.</p>

<h2>What a timelock's roles actually decide</h2>
<p>In OpenZeppelin's <code>TimelockController</code>, the one many protocols deploy, three roles do the work:</p>
<ul>
<li><strong>PROPOSER_ROLE</strong> schedules an operation. It starts the clock.</li>
<li><strong>EXECUTOR_ROLE</strong> runs it once the delay has passed. Granted to the zero address, it is open: anyone can execute a matured operation.</li>
<li><strong>CANCELLER_ROLE</strong> cancels a pending operation before it runs.</li>
</ul>
<p>Two details in the contract matter more than they look. First, the constructor grants the canceller role to <em>every proposer</em> by default. Unless a team adds a separate canceller, the only parties who can stop a queued operation are parties who can queue one. Second, the timelock administers its own roles, but the constructor accepts an optional outside admin that can grant and revoke roles <em>with no delay</em>. OpenZeppelin's own comment says that admin should be renounced after setup. Whether it was is a fact you can read.</p>
<p>So ask what your options are during the delay if a bad operation is queued. If an independent party holds the canceller role, or the executor is a separate party that can decline to run it, a bad operation can be stopped on-chain. If the same address schedules, cancels and executes, the delay is an exit window and nothing more: you can leave, you cannot stop it. That is still worth having &mdash; I am not saying such a timelock is useless. But &ldquo;24-hour timelock&rdquo; and &ldquo;24-hour timelock that only its proposer can cancel&rdquo; are different guarantees, and the first phrase does not tell you which one you have.</p>
<p>One caution on reading it: the chain shows an address, not how its key is held. One address holding all three roles may be a laptop or a custody setup with its own approvals. The chain cannot tell you which. It only shows that nothing <em>on-chain</em> separates scheduling from cancelling.</p>

<h2>Read it on any timelock</h2>
<p>Point a read-only tool at the contract you depend on. It walks up to the timelocks above it and replays their role grants, so you see every holder, not only the ones someone named:</p>
<pre>pip install ownerwatch
ownerwatch probe --roles-from-logs --rpc https://ethereum-rpc.publicnode.com &lt;contract&gt;</pre>
<p>Or by hand, with <code>cast</code>, for an address you already suspect:</p>
<pre>cast call &lt;timelock&gt; "getMinDelay()(uint256)" --rpc-url &lt;rpc&gt;
cast call &lt;timelock&gt; "hasRole(bytes32,address)(bool)" $(cast keccak "CANCELLER_ROLE") &lt;address&gt; --rpc-url &lt;rpc&gt;</pre>
<p><code>hasRole</code> only answers for an address you ask about. Listing every holder takes the <code>RoleGranted</code> and <code>RoleRevoked</code> logs, which is what the replay does.</p>
<p>Four questions to answer from the output:</p>
<ul>
<li>Who can cancel &mdash; and is it anyone other than who can schedule?</li>
<li>Is the proposer a multisig, or a single address?</li>
<li>Is the executor open, a multisig, or the proposer again?</li>
<li>Does any address other than the timelock itself hold its admin role?</li>
</ul>

<h2>What I changed</h2>
<p>A checker that passes this silently is not doing its job, so I fixed it the day I read the report:</p>
<ul>
<li><code>disclosure draft</code> now declares every timelock in the control graph as a component of its own, with whoever can schedule, execute and cancel on it written into the file. On the same token the draft now checks 23 records instead of 13, and the address holding all three roles is in the disclosure.</li>
<li><code>disclosure check</code> no longer passes the old shape without comment. A timelock that appears only as a controller is listed as out of scope, with what the chain shows on it:</li>
</ul>
<pre>ok 13 &middot; mismatch 0 &middot; unverifiable 0 &middot; undisclosed 0 &middot; out of scope 2

OUT OF SCOPE timelock 0x&hellip; (delay 86400s) is a node, not a declared component: who can schedule,
execute and cancel on it is not part of this disclosure. On-chain: DEFAULT_ADMIN_ROLE 0x&hellip; (TIMELOCK);
PROPOSER_ROLE 0x&hellip; (EOA); CANCELLER_ROLE 0x&hellip; (EOA); EXECUTOR_ROLE 0x&hellip; (EOA)</pre>
<p>It is a note by default, so a disclosure written earlier keeps passing; <code>--strict</code> turns it into a failure. Both changes are on the main branch, ahead of the next release:</p>
<pre>pip install git+https://github.com/imal1ice/ownerwatch.git
ownerwatch disclosure draft &lt;contract&gt; --rpc https://ethereum-rpc.publicnode.com --name "My protocol" &gt; disclosure.json
ownerwatch disclosure check disclosure.json --rpc https://ethereum-rpc.publicnode.com --strict</pre>

<h2>The wider point</h2>
<p>A disclosure is a claim with a scope. &ldquo;Everything in this file matches the chain&rdquo; and &ldquo;this file covers everything that matters&rdquo; are different statements, and a green check only ever proves the first. Any disclosure format &mdash; mine included &mdash; has to say what &ldquo;complete&rdquo; covers, and a reader has to check whether the contract every upgrade passes through is inside that boundary.</p>
<p>It took a stranger running the tool on a real contract to show me where mine stopped. That is the argument for publishing the checker and the files rather than the conclusion.</p>

<h2>If you want the full map</h2>
<p>The tool is free and MIT-licensed, and everything above can be reproduced with it. If you would rather have the whole control surface of a deployment read for you &mdash; every owner, admin, role holder, Safe signer and timelock role, each privileged power proven by simulation at a pinned block &mdash; <a href="https://github.com/imal1ice/ownerwatch/blob/main/docs/one-time-review.md">that is the review I do</a>.</p>
"""
    },
    {
        "slug": "who-controls-36-defi",
        "title": "I read who controls 36 DeFi protocols. Here's the scoreboard.",
        "date": "2026-11-15",
        "desc": "Between 14 and 26 October I read the admin setup of 36 mid-size DeFi protocols from the chain. Ten put a privileged role on a single key; sixteen run a Safe with no timelock; eight were genuinely well run. The numbers, and what they mean.",
        "body": """
<p>In my <a href="control-plane.html">last note</a> I argued that the control plane &mdash; who can upgrade, mint, pause or move funds &mdash; is the attack surface almost nobody maps. Here's the evidence.</p>
<p>Between 14 and 26 October 2026 I read the admin setup of <strong>36 mid-size DeFi protocols</strong> (roughly $10M&ndash;$400M TVL) on Ethereum, Arbitrum, Base and Optimism. For each I asked the same question: who can upgrade the contracts, mint the token, pause, move collateral or change the oracle &mdash; and does anything slow them down? Everything came from public chain state and verified source, read with <a href="https://github.com/imal1ice/ownerwatch">ownerwatch</a>. <strong>No protocol is named</strong> &mdash; several findings aren't fixed yet, and twenty teams got theirs privately first. This is the aggregate scoreboard.</p>

<h2>The scoreboard</h2>
<ul>
<li><strong>10 of 36</strong> put at least one privileged role on a <strong>single externally-owned key</strong> &mdash; one transaction, no second signature, no delay.</li>
<li><strong>16 of 36</strong> rely on a <strong>Safe with no timelock</strong> on at least one admin path.</li>
<li><strong>8 of 36</strong> were <strong>genuinely well run</strong> &mdash; every dangerous power behind a multisig and a real delay.</li>
<li><strong>10+ of 36</strong> publish <strong>documentation that contradicts their own contracts</strong>.</li>
<li><strong>2</strong> couldn't be verified from public information at all.</li>
</ul>

<h2>Three things that stood out</h2>
<p><strong>One key, one transaction.</strong> For those ten protocols, a single hot wallet &mdash; some with thousands of transactions on it &mdash; can upgrade the code, appoint a minter, blacklist holders or move collateral, alone and instantly. Some teams say the key sits behind MPC or a custodian. Maybe so &mdash; but nothing on-chain shows it, and a holder can't check it.</p>
<p><strong>A multisig, but no clock.</strong> The most common shape wasn't a single key; it was a Safe whose <em>code upgrade</em> waits the advertised 24&ndash;48 hours, while the <em>same Safe</em> can change roles, mint limits, oracles or pause state <em>instantly</em>. Thresholds as low as 2-of-3 guarded tens of millions. The delay you were promised often guards only the one door nobody uses.</p>
<p><strong>Supply that didn't come through the minter.</strong> One stablecoin's docs say every token is minted one-for-one against collateral through its minting contract. On-chain, most of the supply ever issued was minted <em>directly by the owner</em>, outside that contract &mdash; twice through a timelock whose delay was <strong>60 seconds</strong>. The tokens may well be backed. The point is the chain doesn't show it, and the docs describe a mechanism most of the supply never used.</p>

<h2>What to take from it</h2>
<p>None of this is a hack, and none of it is an accusation &mdash; most are disclosed design choices. But two thirds of a representative slice of mid-size DeFi have at least one privileged path that is faster, or more concentrated, than their own documentation implies. &ldquo;Trust the multisig&rdquo; is carrying a lot of weight it often hasn't earned.</p>
<p>The anonymized write-up, with the full method, is here: <a href="../report.html">Who controls mid-size DeFi? 36 protocols, read from the chain</a>. You can read any contract's control plane yourself in one command (<a href="control-plane.html">how</a>), and if you want a full, simulation-proven map of your own deployment, <a href="https://github.com/imal1ice/ownerwatch/blob/main/docs/one-time-review.md">that's what I do</a>. The chain is the source of truth; the docs are just a claim.</p>
"""
    },
    {
        "slug": "control-plane",
        "title": "The control plane is the attack surface nobody maps",
        "date": "2026-11-15",
        "desc": "Code gets audited; the owners, proxy admins, Safe signers, timelocks and upgrade gates above it almost never do — and that's the part that can replace the audited code in one transaction. How to read who really controls a protocol.",
        "body": """
<p>Every audit report ends with the same ritual sentence: <em>&ldquo;these findings assume the privileged roles are controlled by a trusted multisig.&rdquo;</em> Then everyone moves on. But that sentence is doing enormous work &mdash; it quietly waves away the single question that decides whether your funds are safe: <strong>who actually holds the keys, and what can they do without asking anyone?</strong></p>
<p>Code gets audited. The <em>control plane</em> &mdash; the owners, proxy upgrade admins, role holders, Safe signers, timelocks and upgrade gates that sit above the code &mdash; almost never does. And it's the part that can replace the audited code with one transaction.</p>
<p>I spend my time mapping that layer on live protocols. Here's what it actually looks like, and how to read it on anything you depend on.</p>

<h2>Four shapes, from &ldquo;sleep soundly&rdquo; to &ldquo;one bad night&rdquo;</h2>
<p>Strip away the branding and almost every protocol's control plane is one of a few shapes:</p>
<p><strong>1. A timelock in front of a multisig.</strong> An upgrade or parameter change is queued on-chain, visible to everyone for a fixed delay (24&ndash;48h is common), then executed by a multisig. This is the good shape: you can <em>see</em> a dangerous change coming and exit before it lands. When people say &ldquo;governed by a multisig,&rdquo; this is what they should mean &mdash; but often don't.</p>
<p><strong>2. A multisig with no timelock.</strong> The same multisig, minus the delay. The threshold still means several keys must agree &mdash; but a change is <em>immediate</em>. No warning, no window. For a protocol holding real money, the missing timelock is the difference between &ldquo;we can respond&rdquo; and &ldquo;we read about it afterward.&rdquo;</p>
<p><strong>3. A single key.</strong> One externally-owned account can upgrade the code, change the roles, or pause the system &mdash; instantly, alone. The chain can't tell you whether that key is one laptop or a serious MPC setup; it only shows you that <em>nothing on-chain stops its holder.</em> You'd be surprised how many live systems resolve, in two hops, to exactly this.</p>
<p><strong>4. The invisible kind &mdash; diamonds, modules, guards.</strong> Some upgrade paths don't show up where tools look. An <a href="../diamonds.html">EIP-2535 diamond</a> has no standard implementation slot, so most monitors read it as <em>immutable</em> even though its code is swappable through <code>diamondCut</code>. A Gnosis Safe <strong>module</strong> can move funds with <em>no owner signature at all</em>, bypassing the threshold you were counting on. A Safe <strong>guard</strong> runs on every transaction and can silently brick the lot. None of these appear in &ldquo;owner&rdquo; or &ldquo;threshold&rdquo; &mdash; you have to know to look.</p>
<p>The uncomfortable part: shapes 2&ndash;4 are common, and they're usually not bugs. They're <em>disclosed design choices</em> buried in a governance doc nobody reads &mdash; or not disclosed at all, just sitting there on-chain.</p>

<h2>How to read it yourself, in one command</h2>
<p>You don't have to take anyone's word for it. The control plane is public state. Point a read-only tool at any contract and resolve the chain of who-controls-whom, proven by simulation rather than by prose:</p>
<pre>pip install ownerwatch
ownerwatch probe --prove --rpc https://ethereum-rpc.publicnode.com &lt;contract&gt;</pre>
<p>It walks owner &rarr; admin &rarr; Safe &rarr; timelock &rarr; signers, reads the diamond facets, the Safe's modules and guard, and every role, and <em>proves</em> a privileged power by simulating it (the call succeeds from the holder, reverts from a stranger). It's free and MIT-licensed. The output is a map of exactly who can do what to the contract you're trusting &mdash; and, just as important, what the read <strong>could not</strong> establish, because an honest map says where it's blind.</p>

<h2>What I keep finding</h2>
<ul>
<li>&ldquo;Governed by a multisig&rdquo; frequently means <em>a multisig with no timelock</em> &mdash; the protection people assume is there, isn't.</li>
<li>The scariest-looking powers are usually the <em>disclosed</em> ones; the genuinely dangerous ones are the <strong>undisclosed</strong> paths &mdash; a module, a diamond facet, a role-admin loop &mdash; that the team itself may have lost track of.</li>
<li>Immutability is oversold. A contract with no proxy can still route its real power through an owner that <em>is</em> upgradeable.</li>
</ul>
<p>None of this is an accusation. It's a reading. A control-plane map isn't a verdict that a team is careless &mdash; it's the thing that lets you decide, with evidence instead of vibes, whether &ldquo;trust the multisig&rdquo; is a sentence you're comfortable resting your money on.</p>

<h2>If you want the full map</h2>
<p>I do this for a living: a written control-surface review of a deployment &mdash; every owner, admin, role holder and Safe signer, each privileged power proven by simulation at a pinned block, the gaps between the docs and the chain, and a ready monitoring config so you hear about a change the moment it happens. The tool is free; <a href="https://github.com/imal1ice/ownerwatch/blob/main/docs/one-time-review.md">the review</a> is for when you want the whole picture, done properly, by someone who looks at this all day.</p>
<p>Either way: next time you read &ldquo;assuming the privileged roles are controlled by a trusted multisig,&rdquo; go check. The chain will tell you the truth the audit skipped.</p>
""",
    },
]

_BLOG_HEAD = """<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>%%TITLE%%</title>
<link rel="icon" type="image/png" href="%%ICON%%">
<meta name="description" content="%%DESC%%">
<meta property="og:type" content="%%OGTYPE%%">
<meta property="og:title" content="%%TITLE%%">
<meta property="og:description" content="%%DESC%%">
<meta property="og:url" content="%%URL%%">
<meta property="og:image" content="https://imal1ice.github.io/admin-feed/og-image.png">
<meta name="twitter:card" content="summary_large_image">
<style>
:root{--bg:#fff;--fg:#1a1a1a;--muted:#666;--line:#e5e5e5}
@media(prefers-color-scheme:dark){:root{--bg:#111;--fg:#eee;--muted:#999;--line:#2a2a2a}}
body{background:var(--bg);color:var(--fg);font:16px/1.65 system-ui,sans-serif;max-width:720px;margin:0 auto;padding:24px 16px}
h1{font-size:25px;line-height:1.25;margin:0 0 6px} p.sub{color:var(--muted);margin:0 0 24px;font-size:14px}
h2{font-size:18px;margin:30px 0 8px}
a{color:inherit} code{font-size:14px}
pre{background:var(--line);padding:12px;border-radius:6px;overflow-x:auto;font-size:13px;line-height:1.5}
ul{padding-left:20px} li{margin:8px 0}
footer{color:var(--muted);font-size:13px;margin-top:36px;border-top:1px solid var(--line);padding-top:16px}
</style></head><body>
"""

POST_TEMPLATE = _BLOG_HEAD + """<p class="sub"><a href="./">imal1ice &mdash; notes on who controls your protocol</a> &middot; %%DATE%%</p>
<h1>%%TITLE%%</h1>
%%BODY%%
<footer>Free, MIT-licensed tooling: <a href="https://github.com/imal1ice/ownerwatch">ownerwatch</a> &middot; <a href="../diamonds.html">Who can upgrade your diamond?</a> &middot; <a href="../transparency.html">Control surface at a glance</a> &middot; <a href="../digest/">Monthly digest</a> &middot; <a href="./">more notes</a><br>&mdash; imal1ice</footer>
</body></html>"""

BLOG_INDEX_TEMPLATE = _BLOG_HEAD + """<h1>imal1ice</h1>
<p class="sub">Notes on who really controls your protocol &mdash; the owners, admins, Safe signers, timelocks and upgrade gates above the code. By the author of <a href="https://github.com/imal1ice/ownerwatch">ownerwatch</a>.</p>
%%LIST%%
<footer><a href="./../">admin-feed</a> &middot; <a href="../diamonds.html">Who can upgrade your diamond?</a> &middot; <a href="../transparency.html">Control surface at a glance</a> &middot; <a href="../digest/">Monthly digest</a> &middot; <a href="rss.xml">RSS</a> &middot; <a href="https://github.com/imal1ice/ownerwatch">ownerwatch</a></footer>
</body></html>"""


def _blog_fill(tpl, title, desc, url, ogtype, icon="../favicon.png"):
    return (tpl.replace("%%TITLE%%", title).replace("%%DESC%%", desc)
            .replace("%%URL%%", url).replace("%%OGTYPE%%", ogtype).replace("%%ICON%%", icon))


def render_blog() -> dict:
    """Returns {path: html} for the blog index + each post."""
    out = {}
    base = "https://imal1ice.github.io/admin-feed/blog/"
    items = []
    for post in BLOG_POSTS:
        url = base + post["slug"] + ".html"
        page = _blog_fill(POST_TEMPLATE, post["title"], post["desc"], url, "article", icon="../favicon.png")
        page = page.replace("%%DATE%%", post["date"]).replace("%%BODY%%", post["body"])
        out["blog/" + post["slug"] + ".html"] = page
        items.append(f'<h2 style="margin-bottom:2px"><a href="{post["slug"]}.html">{html.escape(post["title"])}</a></h2>'
                     f'<p class="sub">{post["date"]} &middot; {html.escape(post["desc"])}</p>')
    idx = _blog_fill(BLOG_INDEX_TEMPLATE, "imal1ice — who controls your protocol",
                     "Notes on who really controls DeFi protocols: owners, proxy admins, Safe signers, timelocks and upgrade gates. By the author of ownerwatch.",
                     base, "website", icon="../favicon.png")
    idx = idx.replace("%%LIST%%", "\n".join(items))
    out["blog/index.html"] = idx
    # blog RSS (subscribe without any social account)
    rss_items = []
    for post in BLOG_POSTS:
        url = base + post["slug"] + ".html"
        try:
            pub = dt.datetime.strptime(post["date"], "%Y-%m-%d").replace(tzinfo=dt.timezone.utc).strftime("%a, %d %b %Y %H:%M:%S +0000")
        except Exception:
            pub = ""
        rss_items.append(f"<item><title>{html.escape(post['title'])}</title><link>{url}</link>"
                         f"<guid>{url}</guid><pubDate>{pub}</pubDate>"
                         f"<description>{html.escape(post['desc'])}</description></item>")
    out["blog/rss.xml"] = ('<?xml version="1.0" encoding="UTF-8"?>\n<rss version="2.0"><channel>'
        '<title>imal1ice \u2014 who controls your protocol</title>'
        f'<link>{base}</link>'
        '<description>Notes on who really controls DeFi protocols: owners, admins, Safe signers, timelocks and upgrade gates.</description>'
        + "".join(rss_items) + '</channel></rss>')
    return out


def main() -> None:
    rows = load()
    DOCS.mkdir(exist_ok=True)
    for asset in ("favicon.png", "og-image.png"):
        src = ROOT / "assets" / asset
        if src.exists():
            shutil.copyfile(src, DOCS / asset)
    (DOCS / "index.html").write_text(render_html(rows), encoding="utf-8")
    (DOCS / "feed.xml").write_text(render_rss(rows), encoding="utf-8")
    if CONTROL.exists():
        (DOCS / "control").mkdir(exist_ok=True)
        data, page = render_control(rows)
        (DOCS / "control" / "index.json").write_text(json.dumps(data, indent=1), encoding="utf-8")
        (DOCS / "control" / "index.html").write_text(page, encoding="utf-8")
    (DOCS / "transparency.html").write_text(render_transparency(rows), encoding="utf-8")
    (DOCS / "disclosures.html").write_text(render_disclosures(), encoding="utf-8")
    (DOCS / "diamonds.html").write_text(render_diamonds(), encoding="utf-8")
    (DOCS / "blog").mkdir(exist_ok=True)
    for _bpath, _bhtml in render_blog().items():
        (DOCS / _bpath).write_text(_bhtml, encoding="utf-8")
    (DOCS / "digest").mkdir(exist_ok=True)
    for _dpath, _dtext in render_digests(rows, states=safe_states(rows)).items():
        (DOCS / _dpath).write_text(_dtext, encoding="utf-8")
    (DOCS / "sitemap.xml").write_text(render_sitemap(digest_months(rows)), encoding="utf-8")
    (DOCS / "robots.txt").write_text(f"User-agent: *\nAllow: /\nSitemap: {SITE}sitemap.xml\n", encoding="utf-8")
    (DOCS / ".nojekyll").write_text("")
    print(f"rendered {len(rows)} alerts")


if __name__ == "__main__":
    main()
