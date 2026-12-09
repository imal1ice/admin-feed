"""Run with: python -m unittest discover tests"""
import io
import json
import pathlib
import sys
import tempfile
import unittest
import unittest.mock as mock
import xml.etree.ElementTree as ET

sys.path.insert(0, str(pathlib.Path(__file__).parent.parent))
import build


def alert(**kw):
    row = {"ts": "2026-11-01T00:00:00Z", "chain": "ethereum", "contract": "0x" + "ab" * 20, "label": "Gov", "event": "CallScheduled",
           "source": "OZ", "severity": "high", "message": "m", "block": 5, "tx_hash": "0x" + "cd" * 32}
    return {**row, **kw}


class Relabel(unittest.TestCase):
    def test_an_indexed_governor_execution_is_not_named_after_lidos_timelock(self):
        aave = alert(event="ProposalExecuted", source="EmergencyProtectedTimelock", message="timelock proposal 537 executed",
                     contract="0x9AEE0B04504CeF83A65AC3f0e838D0593BCb2BC7")
        lido = alert(event="ProposalExecuted", source="EmergencyProtectedTimelock", message="timelock proposal 7 executed",
                     contract=build.LIDO_EPT)
        rows = [aave, lido]
        build.assign_guids(rows)
        guids = [r["guid"] for r in rows]
        build.relabel(rows)
        self.assertEqual((aave["source"], aave["message"]), ("Governor", "proposal 537 executed"))
        self.assertEqual((lido["source"], lido["message"]), ("EmergencyProtectedTimelock", "timelock proposal 7 executed"))
        self.assertEqual([r["guid"] for r in rows], guids)

    def test_an_undecoded_cancellation_gets_its_proposal_number(self):
        raw = ("ProposalCanceled(uint256) in a layout ownerwatch cannot decode (LogTopicError); indexed: 0x" + "0" * 61 + "222; data: 0x")
        r = alert(event="ProposalCanceled", source="Governor", message=raw)
        other = alert(event="ProposalCanceled", source="Governor", message="proposal 12 cancelled")
        build.relabel([r, other])
        self.assertEqual(r["message"], "proposal 546 cancelled")
        self.assertEqual(other["message"], "proposal 12 cancelled")


class Digest(unittest.TestCase):
    def rows(self):
        safe = dict(contract="0x" + "5a" * 20, label="Treasury <Safe>", source="Safe", severity="critical")
        return [
            alert(ts="2026-07-30T10:00:00Z"),                                    # before the first full month
            alert(ts="2026-10-05T10:00:00Z", event="QueueTransaction"),
            alert(ts="2026-11-02T10:00:00Z", event="CallScheduled"),
            alert(ts="2026-11-03T10:00:00Z", event="CallExecuted"),
            alert(ts="2026-11-04T10:00:00Z", event="CancelTransaction"),
            alert(ts="2026-11-05T10:00:00Z", event="SolverAdded"),               # no class: counted as other
            alert(ts="2026-11-06T10:00:00Z", event="AddedOwner", tx_hash="0x" + "01" * 32, **safe),
            alert(ts="2026-11-06T10:00:00Z", event="RemovedOwner", tx_hash="0x" + "01" * 32, **safe),
            alert(ts="2026-11-09T10:00:00Z", event="ChangedThreshold", tx_hash="0x" + "02" * 32, **safe),
            alert(ts="2026-12-01T05:00:00Z"),                                    # the month in progress
        ]

    def test_only_complete_months_get_a_digest(self):
        self.assertEqual(build.digest_months(self.rows(), today="2026-12-01"), ["2026-10", "2026-11"])
        self.assertEqual(build.digest_months(self.rows(), today="2026-11-30"), ["2026-10"])     # November not over yet

    def test_every_event_is_counted_once_and_rotations_are_grouped_per_transaction(self):
        d = build.digest_data(self.rows(), "2026-11")
        t = d["totals"]
        self.assertEqual(t, {"events": 7, "signerChanges": 3, "executed": 1, "queuedOrProposed": 1, "cancelled": 1, "other": 1})
        self.assertEqual(sum(v for k, v in t.items() if k != "events"), t["events"])
        self.assertEqual([(c["added"], c["removed"], c["thresholdChanged"]) for c in d["signerChanges"]], [(1, 1, False), (0, 0, True)])
        self.assertEqual((d["safesWithSignerChanges"], d["signerChangeTransactions"]), (1, 2))
        self.assertEqual(d["otherEvents"], {"SolverAdded": 1})

    def test_page_and_json_agree_and_on_chain_text_is_escaped(self):
        with mock.patch.object(build, "DIGEST_JSON", False):       # as published: pages and RSS, no JSON files
            pages_only = build.render_digests(self.rows(), today="2026-12-01")
        self.assertEqual(sorted(pages_only), ["digest/2026-10.html", "digest/2026-11.html", "digest/index.html", "digest/rss.xml"])
        self.assertNotIn(".json", pages_only["digest/2026-11.html"] + pages_only["digest/index.html"])
        self.assertIn("To cite:", pages_only["digest/2026-11.html"])
        self.enterContext(mock.patch.object(build, "DIGEST_JSON", True))
        out = build.render_digests(self.rows(), today="2026-12-01")
        self.assertEqual(sorted(out), ["digest/2026-10.html", "digest/2026-10.json", "digest/2026-11.html", "digest/2026-11.json",
                                       "digest/index.html", "digest/latest.json", "digest/rss.xml"])
        items = ET.fromstring(out["digest/rss.xml"]).findall("channel/item")
        self.assertEqual([i.find("title").text for i in items], ["DeFi admin activity: November 2026", "DeFi admin activity: October 2026"])
        self.assertEqual(items[0].find("pubDate").text, "Tue, 01 Dec 2026 00:00:00 +0000")       # the day after the month ends
        self.assertEqual(items[0].find("link").text, build.SITE + "digest/2026-11.html")
        self.assertIn("7 admin-surface events", items[0].find("description").text)
        d = json.loads(out["digest/2026-11.json"])
        self.assertEqual(json.loads(out["digest/latest.json"]), d)
        page = out["digest/2026-11.html"]
        self.assertIn("DeFi admin activity: November 2026", page)
        self.assertIn(f'<b>{d["totals"]["events"]}</b><span>admin-surface events recorded</span>', page)
        self.assertIn("1 watched Safe changed signers or threshold, in 2 transactions (3 owner or threshold events in all)", page)
        self.assertIn("<b>1</b><span>multisigs that changed signers or threshold</span>", page)
        self.assertIn("Treasury &lt;Safe&gt;", page)
        self.assertNotIn("Treasury <Safe>", page)
        self.assertIn('href="2026-10.html"', page)                              # previous month linked
        self.assertIn("October 2026: 1 events", page)
        self.assertIn('<a href="2026-11.html">November 2026</a>', out["digest/index.html"])

    def test_what_ran_without_the_signers_is_its_own_line(self):
        """A module executes without the Safe's signers. The digest says how many of the executed actions were module
        executions and on how many Safes, and lists any module or guard that was enabled, disabled or changed."""
        safe = dict(contract="0x" + "5a" * 20, label="Treasury <Safe>", source="Safe", severity="high")
        other = dict(contract="0x" + "6b" * 20, label="Ops Safe", source="Safe", severity="high")
        rows = self.rows() + [
            alert(ts="2026-10-07T10:00:00Z", event="ExecutionFromModuleSuccess", **safe),
            alert(ts="2026-11-10T10:00:00Z", event="ExecutionFromModuleSuccess", **safe),
            alert(ts="2026-11-11T10:00:00Z", event="ExecutionFromModuleSuccess", **safe),
            alert(ts="2026-11-12T10:00:00Z", event="ExecutionFromModuleSuccess", **other),
            alert(ts="2026-11-13T10:00:00Z", event="ExecutionFromModuleFailure", **other),
            alert(ts="2026-11-14T10:00:00Z", event="EnabledModule", tx_hash="0x" + "03" * 32, **other),
        ]
        d = build.digest_data(rows, "2026-11")
        self.assertEqual((d["moduleExecutions"], d["moduleExecutionSafes"], d["moduleFailures"]), (3, 2, 1))
        self.assertEqual([(c["event"], c["label"]) for c in d["moduleChanges"]], [("EnabledModule", "Ops Safe")])
        self.assertEqual(d["totals"]["executed"], 4)                             # the three are inside the executed count
        page = build.render_digests(rows, today="2026-12-01")["digest/2026-11.html"]
        self.assertIn("3 of the 4 executed actions counted above were carried out by a module", page)
        self.assertIn("on 2 watched Safes. (October 2026: 1.) 1 module call failed", page)
        self.assertIn("<b>Ops Safe</b> (ethereum): <code>EnabledModule</code>", page)
        quiet = build.render_digests(self.rows(), today="2026-12-01")["digest/2026-11.html"]
        self.assertIn("No module executed on a watched Safe in November 2026", quiet)
        self.assertIn("No watched Safe enabled or disabled a module, or changed its transaction guard, in November 2026", quiet)

    def test_threshold_and_owner_count_are_shown_when_read_and_left_out_when_not(self):
        rows = self.rows()
        safe, block = "0x" + "5a" * 20, 5
        states = {f"ethereum:{safe}:{block}": {"before": [3, 5], "after": [3, 5]}}
        d = build.digest_data(rows, "2026-11", states)
        self.assertEqual(d["signerChanges"][0]["before"], {"threshold": 3, "owners": 5})
        page = build.render_digests(rows, today="2026-12-01", states=states)["digest/2026-11.html"]
        self.assertIn("1 signer added, 1 signer removed; 3 of 5 before and after", page)
        states[f"ethereum:{safe}:{block}"]["after"] = [4, 6]
        page = build.render_digests(rows, today="2026-12-01", states=states)["digest/2026-11.html"]
        self.assertIn("3 of 5 before, 4 of 6 after", page)
        bare = build.render_digests(rows, today="2026-12-01")["digest/2026-11.html"]      # the RPC did not answer
        self.assertIn("1 signer added, 1 signer removed (", bare)
        self.assertNotIn("before and after", bare)

    def test_rpc_urls_come_from_the_watch_list(self):
        rpcs = build.chain_rpcs()
        self.assertEqual(set(rpcs), {"ethereum", "arbitrum", "optimism", "base"})
        self.assertTrue(all(u.startswith("https://") for u in rpcs.values()))

    def test_sitemap_lists_each_month(self):
        sm = build.render_sitemap(["2026-10", "2026-11"])
        ET.fromstring(sm)
        self.assertIn("digest/2026-11.html", sm)
        self.assertIn(build.SITE + "digest/</loc>", sm)


class Rss(unittest.TestCase):
    def test_on_chain_control_characters_do_not_break_the_feed(self):
        rows = [alert(message="title\x00\x08\x1b\x7f ￾<b>&", label="a\x0bb")]
        build.assign_guids(rows)
        desc = ET.fromstring(build.render_rss(rows)).find("channel/item/description").text
        self.assertIn("title", desc)
        self.assertIn("<b>&", desc)
        self.assertNotIn("\x00", desc)

    def test_guids_are_unique_and_earlier_ones_never_change(self):
        rows = [alert(message="a"), alert(message="b"), alert(message="a"), alert(block=6)]
        build.assign_guids(rows)
        guids = [r["guid"] for r in rows]
        self.assertEqual(len(set(guids)), 4)
        self.assertFalse(guids[0].endswith(":2"))
        later = rows + [alert(message="c")]
        build.assign_guids(later)
        self.assertEqual([r["guid"] for r in later[:4]], guids)


class Links(unittest.TestCase):
    def test_safe_queue_alert_links_to_the_queue_not_a_transaction(self):
        row = alert(source="Safe", event="SafeTxProposed", block=0, tx_hash="0x" + "11" * 32)
        self.assertEqual(build.tx_url(row), f"https://app.safe.global/transactions/queue?safe=eth:{row['contract']}")
        self.assertIn(">0x11111111…<", build.tx_link(row))

    def test_on_chain_safe_event_links_to_its_transaction(self):
        row = alert(source="Safe", event="AddedOwner", block=7)
        self.assertEqual(build.tx_url(row), f"https://etherscan.io/tx/{row['tx_hash']}")


class Answer(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


class BlockDates(unittest.TestCase):
    def run_with(self, *answers):
        with tempfile.TemporaryDirectory() as d, mock.patch.object(build, "BLOCKTIMES", pathlib.Path(d) / "b.json"), \
                mock.patch("time.sleep"), mock.patch("urllib.request.urlopen", side_effect=list(answers)):
            return build.block_dates([alert(block=5, ts="2026-11-01T00:00:00Z")])

    def test_rpc_error_object_falls_back_to_the_alert_date(self):
        err = Answer(json.dumps({"error": {"code": -32005, "message": "rate limited"}}).encode())
        self.assertEqual(self.run_with(*[err] * 4), {5: "2026-11-01"})

    def test_garbage_and_dropped_connections_fall_back(self):
        import http.client
        self.assertEqual(self.run_with(Answer(b"<html>"), http.client.RemoteDisconnected("x"), ConnectionResetError(), TimeoutError()),
                         {5: "2026-11-01"})

    def test_retry_after_bad_answer_succeeds(self):
        good = Answer(json.dumps([{"id": 5, "result": {"timestamp": hex(86400)}}]).encode())
        self.assertEqual(self.run_with(Answer(b"{}"), good), {5: "1970-01-02"})

    def test_block_zero_is_never_fetched(self):
        with mock.patch("urllib.request.urlopen") as call, tempfile.TemporaryDirectory() as d, \
                mock.patch.object(build, "BLOCKTIMES", pathlib.Path(d) / "b.json"):
            build.block_dates([alert(block=0)])
        call.assert_not_called()


if __name__ == "__main__":
    unittest.main()
