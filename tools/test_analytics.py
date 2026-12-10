"""Pruebas públicas del histórico: cursor, reintentos, filtros, API y recuperación."""
import contextlib
import datetime as dt
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "lib"))
import analytics as a
import dashboard
import outbound_spam as m
import runtime

BASE, _ = runtime.validate_config(b"notify=false\nmonitor_local=false\nrouting_mode=static\nlocal_domains=(local.test)\n", ROOT, m.Config.from_bytes)


def line(at, service, qid, text):
    return "%s host postfix/%s[123]: %s: %s\n" % (dt.datetime.fromtimestamp(at, dt.timezone.utc).isoformat(), service, qid, text)


def message(at, qid="ABC123", account="user@local.test", destination="remote.test", status="sent"):
    return [line(at, "smtpd", qid, "client=host[192.0.2.1], sasl_username=" + account),
            line(at, "qmgr", qid, "from=<sender@local.test>, size=100, nrcpt=1 (queue active)"),
            line(at, "smtp" if destination != "local.test" else "lmtp", qid,
                 "to=<one@%s>, relay=mx[192.0.2.2], status=%s (ok)" % (destination, status)),
            line(at, "qmgr", qid, "removed")]


class AnalyticsTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(dir="/tmp/opencode")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.now = int(time.time() // 60) * 60 - 120
        self.config = m.Config(dict(BASE.v, state_dir=str(self.root), ignore=["ignored@local.test"], custom_limits={}))
        self.store = m.Store(self.root / "state.sqlite3")
        self.addCleanup(self.store.db.close)
        self.capture = self.store.analytics = a.Capture(self.store, self.config)
        self.history = a.History(self.root / "analytics.sqlite3")
        self.addCleanup(self.history.db.close)

    def ingest(self, lines, commit=True):
        parser = m.Parser(self.store, self.config, self.now + 600)
        self.store.db.execute("BEGIN")
        for text in lines:
            parser.feed(text)
        self.capture.finish(self.now + 30)
        if commit:
            self.store.db.commit()
            a.drain(self.root, self.history)
        else:
            self.store.db.rollback()

    def overview(self, **params):
        query = {"from": [str(self.now - 60)], "to": [str(self.now + 180)]}
        query.update({k: v if isinstance(v, list) else [str(v)] for k, v in params.items()})
        return dashboard.overview(self.history.db, dashboard.Filters(query))

    def test_ignored_captured_but_not_monitored_and_filterable(self):
        self.ingest(message(self.now, account="ignored@local.test") + message(self.now, "DEF456"))
        self.assertEqual(self.store.db.execute("SELECT COUNT(*) FROM messages").fetchone()[0], 1)
        self.assertEqual(self.overview()["totals"]["recipients"], 2)
        self.assertEqual(self.overview(ignored="only")["totals"]["recipients"], 1)
        self.assertEqual(self.overview(ignored="exclude")["totals"]["recipients"], 1)
        self.assertEqual(self.overview(user=["ignored@local.test"])["totals"]["messages"], 1)

    def test_cursor_rollback_does_not_publish_events(self):
        self.ingest(message(self.now), commit=False)
        self.assertEqual(a.drain(self.root, self.history), 0)
        self.assertEqual(self.history.db.execute("SELECT COUNT(*) FROM messages").fetchone()[0], 0)
        self.ingest(message(self.now))
        self.assertEqual(self.overview()["totals"]["messages"], 1)

    def test_applied_before_ack_and_log_replay_are_idempotent(self):
        parser = m.Parser(self.store, self.config, self.now)
        with self.store.db:
            for text in message(self.now):
                parser.feed(text)
            self.capture.finish(self.now)
        row = self.store.db.execute("SELECT * FROM stats_outbox").fetchone()
        self.assertTrue(self.history.apply(row["token"], row["payload"]))
        self.assertFalse(self.history.apply(row["token"], row["payload"]))
        a.drain(self.root, self.history)
        self.ingest(message(self.now))
        self.assertEqual(self.overview()["totals"]["recipients"], 1)
        self.assertEqual(sum(r["n"] for r in self.overview()["event_graph"] if r["kind"] == "sent"), 1)

    def test_deferred_then_sent_does_not_add_another_acceptance(self):
        self.ingest(message(self.now, status="deferred")[:-1])
        self.assertEqual(self.overview()["totals"]["deferred"], 1)
        self.ingest([line(self.now + 60, "qmgr", "ABC123", "from=<sender@local.test>, size=100, nrcpt=1 (queue active)"),
                     line(self.now + 60, "smtp", "ABC123", "to=<one@remote.test>, status=sent (ok)")])
        totals = self.overview()["totals"]
        self.assertEqual((totals["messages"], totals["recipients"], totals["sent"], totals["deferred"]), (1, 1, 1, 0))

    def test_queue_reuse_and_mixed_recipients_have_distinct_counts(self):
        lines = message(self.now)
        lines.insert(-1, line(self.now, "lmtp", "ABC123", "to=<two@local.test>, status=sent (ok)"))
        self.ingest(lines + message(self.now + 60))
        totals = self.overview()["totals"]
        self.assertEqual((totals["messages"], totals["recipients"]), (2, 3))
        self.assertEqual(self.overview(destination="local")["totals"]["messages"], 1)
        self.assertEqual(self.overview(destination="remote")["totals"]["messages"], 2)

    def test_local_users_and_rejects_are_recorded(self):
        self.ingest([line(self.now, "pickup", "PHP123", "uid=65000 from=<web@local.test>"),
                     line(self.now, "qmgr", "PHP123", "from=<web@local.test>, size=100, nrcpt=1 (queue active)"),
                     line(self.now, "lmtp", "PHP123", "to=<one@local.test>, status=sent (ok)"),
                     line(self.now, "smtpd", "NOQUEUE", "reject: RCPT from host: 451 blocked; from=<x@local.test> to=<x@remote.test>, sasl_username=user@local.test")])
        self.assertEqual(self.overview(origin="local")["totals"]["messages"], 1)
        self.assertEqual(self.overview()["totals"]["rejected"], 1)

    def test_users_are_not_limited_to_selected_period_and_search_is_literal(self):
        self.ingest(message(self.now - 86400))
        result = dashboard.query(self.root, "users", {"search": ["user@"]})
        self.assertEqual(len(result["users"]), 1)
        self.assertEqual(self.overview()["totals"]["messages"], 0)
        self.assertEqual(dashboard.query(self.root, "users", {"search": ["' OR 1=1 --"]})["users"], [])

    def test_pending_envelope_completes_without_delivery(self):
        self.ingest([message(self.now)[0]])
        with self.store.db:
            self.capture.add(["seed", self.now, "ABC123", self.now, "user@local.test", "sender@local.test"])
            self.capture.add(["recipient", self.now, "ABC123", self.now, self.now, "user@local.test", "one@remote.test", 1])
            self.capture.finish(self.now)
        a.drain(self.root, self.history)
        totals = self.overview()["totals"]
        self.assertEqual((totals["recipients"], totals["sent"]), (1, 0))

    def test_retention_backup_and_explicit_restore(self):
        self.ingest(message(self.now))
        self.history.backup(time.time())
        backup = next(self.root.glob("analytics-backup-*.sqlite3"))
        self.history.db.close()
        quarantine = a.restore(self.root, backup)
        self.assertTrue(Path(quarantine, "analytics.sqlite3").exists())
        restored = a.History(self.root / "analytics.sqlite3")
        self.addCleanup(restored.db.close)
        self.assertIsNotNone(a.value(restored.db, "restored_at"))
        restored.maintain(time.time() + 61 * 86400)
        self.assertEqual(restored.db.execute("SELECT COUNT(*) FROM messages").fetchone()[0], 0)
        self.assertEqual(restored.db.execute("PRAGMA quick_check").fetchone()[0], "ok")

    def test_uncommitted_killed_writer_preserves_integrity(self):
        self.ingest(message(self.now))
        script = "import sqlite3,os; d=sqlite3.connect(%r); d.execute('BEGIN'); d.execute('DELETE FROM buckets'); os._exit(9)" % str(self.history.path)
        self.assertEqual(subprocess.run([sys.executable, "-c", script]).returncode, 9)
        self.assertEqual(self.overview()["totals"]["recipients"], 1)
        self.assertEqual(self.history.db.execute("PRAGMA quick_check").fetchone()[0], "ok")

    def test_corruption_automatically_restores_backup_without_affecting_monitor(self):
        self.ingest(message(self.now))
        self.history.backup(time.time())
        self.history.db.close()
        (self.root / "analytics.sqlite3").write_bytes(b"not a database" * 100)
        recovered = a.open_history(self.root / "analytics.sqlite3")
        self.addCleanup(recovered.db.close)
        self.assertIsNotNone(a.value(recovered.db, "recovery")["backup"])
        self.history = recovered
        self.ingest(message(self.now + 60, "NEW123"))
        self.assertEqual(self.store.db.execute("SELECT COUNT(*) FROM messages").fetchone()[0], 2)
        self.assertEqual(self.overview()["totals"]["messages"], 2)

    def test_corruption_without_valid_backup_starts_new_history_and_monitor_continues(self):
        self.ingest(message(self.now))
        self.history.db.close()
        (self.root / "analytics.sqlite3").write_bytes(b"damaged sqlite" * 100)
        recovered = a.open_history(self.root / "analytics.sqlite3")
        self.addCleanup(recovered.db.close)
        self.assertIsNone(a.value(recovered.db, "recovery")["backup"])
        self.history = recovered
        self.ingest(message(self.now + 60, "NEW123"))
        self.assertEqual(self.store.db.execute("SELECT COUNT(*) FROM messages").fetchone()[0], 2)
        self.assertEqual(self.overview()["totals"]["messages"], 1)

    def test_confirmation_cannot_erase_a_newer_change(self):
        self.ingest(message(self.now, status="deferred")[:-1])
        with self.store.db:
            self.capture.dirty.add(1)
            self.capture.finish(self.now)
        pending = self.history.sync(self.store.path)
        self.assertEqual(len(pending), 1)
        with self.store.db:
            self.capture.dirty.add(1)
            self.capture.finish(self.now + 1)
            self.store.db.executemany("DELETE FROM stats_dirty WHERE mid=? AND revision=?", pending)
        self.assertEqual(self.store.db.execute("SELECT COUNT(*) FROM stats_dirty").fetchone()[0], 1)

    def test_late_auth_timestamp_adjustment_keeps_one_generation(self):
        self.ingest(message(self.now))
        with self.store.db:
            self.store.db.execute("UPDATE messages SET created=created+1 WHERE id=1")
            self.capture.dirty.add(1)
            self.capture.finish(self.now)
        a.drain(self.root, self.history)
        self.assertEqual(self.overview()["totals"]["messages"], 1)
        self.assertEqual(self.overview()["totals"]["recipients"], 1)

    def test_bad_latest_backup_falls_back_to_verified_older_backup(self):
        self.ingest(message(self.now))
        self.history.backup(time.time() - 60)
        broken = self.root / ("analytics-backup-%d.sqlite3" % time.time())
        broken.write_bytes(b"bad backup" * 100)
        broken.chmod(0o600)
        self.history.db.close()
        (self.root / "analytics.sqlite3").write_bytes(b"damaged" * 100)
        recovered = a.open_history(self.root / "analytics.sqlite3")
        self.addCleanup(recovered.db.close)
        self.assertNotEqual(a.value(recovered.db, "recovery")["backup"], broken.name)
        self.assertEqual(recovered.db.execute("SELECT COUNT(*) FROM messages").fetchone()[0], 1)

    def test_range_and_query_budget_validation(self):
        for params in ({"from": ["nan"]}, {"bucket": ["invalid"]}, {"from": [str(self.now - 30 * 86400)], "bucket": ["minute"]}, {"user": [str(i) for i in range(201)]}):
            with self.assertRaises(ValueError):
                dashboard.Filters(params)

    def test_activity_paginates_accounts_with_all_their_destinations(self):
        for i in range(101):
            account = "account%03d@example.test" % i
            self.history.user(account, self.now)
            for dest in ("remote", "local"):
                self.history.db.execute("INSERT INTO buckets VALUES (?,?,?,?,?,?,?,?)",
                                        (self.now, account, dest, 1, 1, 1, 0, 0))
        first, second = self.overview(), self.overview(offset=100)
        self.assertTrue(first["has_more"])
        self.assertEqual(len(first["table"]), 100)
        self.assertEqual(len(second["table"]), 1)
        self.assertFalse(second["has_more"])
        for row in first["table"] + second["table"]:
            self.assertEqual(set(row["destinations"]), {"remote", "local"})

    def test_activity_includes_rejections_by_destination_without_changing_delivery_states(self):
        account = "user@local.test"
        def rejected(at, recipient, user=account):
            return line(at, "smtpd", "NOQUEUE", f"reject: RCPT from peer[192.0.2.1]: 550 spam; "
                        f"to=<{recipient}>, sasl_username={user}")

        self.ingest([
            rejected(self.now - 61, "old@remote.test"),
            *message(self.now),
            *message(self.now, "LOCAL11", destination="local.test", status="bounced"),
            rejected(self.now + 1, "other@remote.test"),
            rejected(self.now + 1, "two@local.test"),
            rejected(self.now + 1, "three@remote.test", "ignored@local.test"),
            *message(self.now + 2, "REJECT1")[:1],
            line(self.now + 3, "cleanup", "REJECT1", "milter-reject: END-OF-MESSAGE from peer[192.0.2.1]: 550 spam; to=<x@test>"),
        ])
        result = self.overview()
        self.assertEqual(result["totals"]["rejected"], 4)
        main, reject_only = result["table"]
        self.assertEqual(main["account"], account)
        self.assertEqual(main["destinations"], {
            "remote": {"messages": 1, "recipients": 1, "sent": 1, "deferred": 0, "bounced": 0, "rejected": 1},
            "local": {"messages": 1, "recipients": 1, "sent": 0, "deferred": 0, "bounced": 1, "rejected": 1},
            "unknown": {"messages": 0, "recipients": 0, "sent": 0, "deferred": 0, "bounced": 0, "rejected": 1},
        })
        self.assertEqual(reject_only["account"], "ignored@local.test")
        self.assertEqual(reject_only["destinations"]["remote"]["recipients"], 0)
        self.assertEqual(reject_only["destinations"]["remote"]["rejected"], 1)
        unknown = self.overview(destination="unknown")
        self.assertEqual([row["account"] for row in unknown["table"]], [account])
        self.assertEqual(unknown["table"][0]["destinations"], {"unknown": main["destinations"]["unknown"]})
        self.assertEqual(self.overview(ignored="only")["table"], [reject_only])

    def test_rejection_enrichment_uses_original_queue_generation(self):
        account = "user@local.test"
        detail = "milter-reject: END-OF-MESSAGE from unknown[192.0.2.1]: 5.7.1 Spam message rejected; from=<s@test> to=<r@test>"
        self.ingest(message(self.now)[:1] + [
            line(self.now + 1, "cleanup", "ABC123", "info: header Subject: December updates from host[192.0.2.1]; from=<s@test>"),
            line(self.now + 2, "cleanup", "ABC123", detail),
        ] + message(self.now + 3)[:1] + [
            line(self.now + 4, "cleanup", "ABC123", "info: header Subject: Different message from host[192.0.2.1]; from=<s@test>"),
        ])
        result = dashboard.query(self.root, "overview", {})
        event = next(e for e in result["events"] if e["kind"] == "rejected")
        self.assertEqual(event["rejection"], {"reason": "SPAM REJECTED", "sender": "s@test",
                                              "recipient": "r@test", "subject": "December updates",
                                              "ip": "192.0.2.1", "country": None})
        with self.history.db:
            self.history.db.execute("DROP TABLE rejection_envelopes")
        # Los asuntos que aún están en el estado operativo sirven también para el resumen.
        summary = dashboard.query(self.root, "rejection-summary", {})
        self.assertEqual(summary["rows"][0]["subjects"], 1)
        with self.store.db:
            self.store.db.execute("DELETE FROM rejections")
        # Un histórico anterior al upgrade sigue siendo legible antes de que arranque el trabajador.
        with self.history.db:
            self.history.db.execute("DROP TABLE rejection_clients")
        result = dashboard.query(self.root, "overview", {})
        rejection = next(e for e in result["events"] if e["kind"] == "rejected")["rejection"]
        self.assertIsNone(rejection["subject"])
        self.assertEqual(rejection["ip"], "192.0.2.1")

    def test_rejection_queue_ip_survives_after_operational_state_expires(self):
        detail = "milter-reject: END-OF-MESSAGE from unknown: 550 blocked by [198.51.100.40]; from=<s@test> to=<r@test>"
        self.ingest(message(self.now)[:1] + [
            line(self.now + 1, "cleanup", "ABC123", detail),
            line(self.now + 2, "smtpd", "ABC123", "client=host[192.0.2.50], sasl_username=user@local.test"),
            line(self.now + 3, "smtpd", "DEF456", "client=host[2001:0db8::23], sasl_username=ignored@local.test"),
            line(self.now + 4, "cleanup", "DEF456", detail),
        ])
        with self.history.db:
            self.history.db.execute("DELETE FROM rejection_clients WHERE ip='192.0.2.1'")
        result = dashboard.query(self.root, "overview", {})
        self.assertEqual(next(e for e in result["events"] if e["qid"] == "ABC123")["rejection"]["ip"], "192.0.2.1")
        self.ingest(message(self.now + 10, qid="BCA456")[:1] + [
            line(self.now + 11, "cleanup", "BCA456", detail),
        ])
        with self.store.db:
            self.store.db.execute("DELETE FROM rejections")
            self.store.db.execute("DELETE FROM messages")
        result = dashboard.query(self.root, "overview", {})
        ips = {e["qid"]: e["rejection"]["ip"] for e in result["events"] if e["kind"] == "rejected"}
        self.assertEqual(ips, {"ABC123": None, "BCA456": "192.0.2.1", "DEF456": "2001:db8::23"})

    def test_noqueue_client_ip_and_optional_country(self):
        self.ingest([
            line(self.now, "smtpd", "NOQUEUE", "reject: RCPT from unknown[::ffff:8.8.8.8]: 550 blocked; "
                 "from=<s@test> to=<r@test>, sasl_username=user@local.test"),
        ])
        def rejection():
            return dashboard.query(self.root, "overview", {})["events"][0]["rejection"]

        with patch.dict(sys.modules, {"maxminddb": None}):
            result = rejection()
            self.assertEqual((result["ip"], result["country"]), ("::ffff:808:808", None))
        for error in (FileNotFoundError(), PermissionError(), ValueError("invalid MMDB")):
            module = SimpleNamespace(MODE_MEMORY=8, open_database=Mock(side_effect=error))
            with patch.dict(sys.modules, {"maxminddb": module}):
                self.assertIsNone(rejection()["country"])
        reader = SimpleNamespace(get=Mock(return_value={"country": {"names": {"es": "Estados Unidos", "en": "United States"}}}))
        module = SimpleNamespace(MODE_MEMORY=8, open_database=Mock(return_value=contextlib.nullcontext(reader)))
        with patch.dict(sys.modules, {"maxminddb": module}):
            self.assertEqual(rejection()["country"], "Estados Unidos")
            module.open_database.assert_called_once_with(dashboard.GEOIP_COUNTRY_DB, mode=module.MODE_MEMORY)
            reader.get.assert_called_once_with("8.8.8.8")
            reader.get.return_value = {"country": {"names": {"en": "United States"}}}
            self.assertEqual(rejection()["country"], "United States")
            reader.get.return_value = None
            self.assertIsNone(rejection()["country"])

    def test_rejection_summary_counts_full_period_and_distinct_delivered_messages(self):
        account = "user@local.test"
        lines = message(self.now - 61)[:2] + [
            line(self.now + 1, "smtp", "ABC123", "to=<a@remote.test>, status=sent (ok)"),
            line(self.now + 2, "lmtp", "ABC123", "to=<b@local.test>, status=sent (ok)"),
            line(self.now + 3, "qmgr", "ABC123", "removed"),
        ]
        lines += message(self.now + 4, "MAIL22")
        lines += message(self.now + 5, "LATER1", status="deferred")[:-1]
        lines += message(self.now + 6, "ONLYOK", account="only-delivery@local.test")
        for i, (qid, subject, ip, recipient) in enumerate((
                ("REJECT1", "Alpha", "8.8.8.8", "one@REMOTE.TEST"),
                ("REJECT2", "Alpha", "8.8.4.4", "one@remote.test"),
                ("REJECT3", "Beta", "1.1.1.1", "two@remote.test"))):
            at = self.now + 10 + i * 2
            lines += message(at, qid)[:1] + [
                line(at, "cleanup", qid, f"info: header Subject: {subject} from peer[{ip}]; from=<s@test>"),
                line(at + 1, "cleanup", qid, f"milter-reject: END-OF-MESSAGE from peer[{ip}]: 550 {'spam' * 150}; to=<{recipient}>"),
            ]
        lines += message(self.now + 17, "IGNORED", account="ignored@local.test")[:1] + [
            line(self.now + 17, "cleanup", "IGNORED", "info: header Subject: Ignored subject from host[192.0.2.1]"),
            line(self.now + 18, "cleanup", "IGNORED", "reject: DATA from unknown[192.0.2.1]: 550 spam; to=<r@test>"),
        ]
        lines += [line(self.now + 20, "smtpd", "NOQUEUE", "reject: RCPT from peer[8.8.8.8]: 550 spam; "
                       f"to=<one@remote.test> helo=<peer{i}>, sasl_username={account}") for i in range(110)]
        lines += [line(self.now + 61, "smtp", "LATER1", "to=<later@remote.test>, status=sent (ok)")]
        self.ingest(lines)
        with self.store.db:
            self.store.db.execute("DELETE FROM rejections")
            self.store.db.execute("DELETE FROM messages")
        reader = SimpleNamespace(get=lambda ip: {
            "country": {"iso_code": "AU" if ip == "1.1.1.1" else "US", "names": {"en": ip}}
        })
        module = SimpleNamespace(MODE_MEMORY=8, open_database=Mock(return_value=contextlib.nullcontext(reader)))
        params = {"from": [str(self.now)], "to": [str(self.now + 60)]}
        with patch.dict(sys.modules, {"maxminddb": module}):
            summary = dashboard.query(self.root, "rejection-summary", params)
            remote = dashboard.query(self.root, "rejection-summary", dict(params, destination=["remote"]))
            local = dashboard.query(self.root, "rejection-summary", dict(params, destination=["local"]))
        self.assertEqual(summary["rows"], [
            {"account": account, "label": account, "ignored": 0, "rejected": 113, "subjects": 2,
             "recipients": 2, "countries": 2, "delivered": 2},
            {"account": "ignored@local.test", "label": "ignored@local.test", "ignored": 1, "rejected": 1, "subjects": 1,
             "recipients": 1, "countries": 0, "delivered": 0},
        ])
        self.assertEqual((remote["rows"][0]["rejected"], remote["rows"][0]["delivered"]), (110, 2))
        self.assertEqual(local["rows"], [])
        self.assertFalse(summary["has_more"])

    def test_event_detail_page_sizes_and_totals_with_local_user_filters(self):
        account = "user@local.test"
        self.ingest([
            line(self.now, "smtpd", "NOQUEUE", f"reject: RCPT from peer[192.0.2.1]: 550 spam; "
                 f"to=<r{i}@remote.test>, sasl_username={account}")
            for i in range(103)
        ] + [line(self.now, "smtpd", "NOQUEUE", "reject: RCPT from peer[192.0.2.1]: 550 spam; "
                  f"to=<other@remote.test>, sasl_username={other}")
             for other in ("other@local.test", "other@local.test.extra")])
        with self.history.db:
            self.history.event("hold", self.now, "other@local.test", "held")
        params = {"user": [account]}
        default = dashboard.query(self.root, "overview", dict(params, offset=["100"]))
        self.assertEqual((default["events_limit"], len(default["events"]), default["events_total"]), (25, 25, 103))
        first = dashboard.query(self.root, "events", dict(params, event_limit=["50"]))
        second = dashboard.query(self.root, "events", dict(params, event_limit=["50"], event_offset=["50"]))
        last = dashboard.query(self.root, "events", dict(params, event_limit=["50"], event_offset=["150"]))
        self.assertEqual([len(page["events"]) for page in (first, second, last)], [50, 50, 3])
        self.assertEqual([page["events_has_more"] for page in (first, second, last)], [True, True, False])
        self.assertEqual(last["events_offset"], 100)
        self.assertEqual([e["rejection"]["recipient"] for page in (first, second, last) for e in page["events"]],
                         [f"r{i}@remote.test" for i in reversed(range(103))])
        largest = dashboard.query(self.root, "events", dict(params, event_limit=["100"]))
        self.assertEqual(len(largest["events"]), 100)
        self.assertEqual(dashboard.query(self.root, "rejection-summary", params)["rows"][0]["rejected"], 103)
        filtered = {"event_user": ["OTHER@local"], "event_offset": ["25"]}
        overview = dashboard.query(self.root, "overview", filtered)
        self.assertEqual((overview["events_offset"], overview["events_total"], overview["events_rejected"]), (0, 3, 2))
        self.assertEqual(overview["totals"]["rejected"], 105)
        exact = dict(filtered, event_account=["other@local.test"])
        detail = dashboard.query(self.root, "events", exact)
        self.assertEqual((detail["events_total"], detail["events_rejected"]), (2, 1))
        self.assertEqual({e["account"] for e in detail["events"]}, {"other@local.test"})
        self.assertEqual(len(dashboard.query(self.root, "rejection-summary", exact)["rows"]), 3)
        self.assertFalse(dashboard.query(self.root, "events", dict(exact, user=[account]))["events"])
        self.assertFalse(dashboard.query(self.root, "events", {"event_user": ["%"]})["events"])
        with self.assertRaises(ValueError):
            dashboard.query(self.root, "events", {"event_limit": ["26"]})

    def test_admin_requires_proxy_identity_and_confirmation_and_revalidates(self):
        account, token = "user@local.test", "a" * 64
        self.ingest(message(self.now))
        m.admin_incident(self.store, self.config, account, self.now)
        m.atomic_write(self.root / "dashboard-admin.token", token + "\n")
        server, thread = runtime.start_status_http(dict(self.config.v, status_http_port=0), self.root,
                                                   ["test-command"])
        self.addCleanup(lambda: (server.shutdown(), server.server_close(), thread.join()))
        url = "http://127.0.0.1:%d/dashboard/api/" % server.server_port
        proxy = {"X-Outbound-Spam-Admin": token, "X-Outbound-Spam-Operator": "admin"}
        with urlopen(url + "overview") as response:
            self.assertEqual(json.load(response)["problems"][0]["actions"], [])
        with urlopen(Request(url + "overview", headers=proxy)) as response:
            row = json.load(response)["problems"][0]
            self.assertIn("ack", row["actions"])
        payload = json.dumps({"account": account, "action": "ack", "revision": row["revision"]}).encode()
        confirmed = {"X-Outbound-Spam-Confirm": "yes"}
        def action(headers):
            return urlopen(Request(url + "action", data=payload, headers={"Content-Type": "application/json", **headers}))
        with patch.object(dashboard.subprocess, "run", return_value=SimpleNamespace(returncode=0, stdout="hecho")) as run:
            with patch.dict(os.environ, {"OUTBOUND_SPAM_LOG": str(self.root / "audit.log")}):
                for headers, status in ((confirmed, 403), (proxy, 400)):
                    with self.assertRaises(HTTPError) as error:
                        action(headers)
                    self.assertEqual(error.exception.code, status)
                run.assert_not_called()
                with action({**proxy, **confirmed}) as response:
                    self.assertEqual(json.load(response)["message"], "hecho")
                self.assertEqual(run.call_args.args[0], ["test-command", "--ack=" + account,
                                                        "--dashboard-state=" + row["revision"]])
        args = SimpleNamespace(ack=account, list_held=None, release_held=None, delete_held=None, unblock=None,
                               dashboard_state=row["revision"])
        with self.store.db:
            self.store.db.execute("UPDATE incidents SET acked=?", (self.now,))
        with self.assertRaisesRegex(m.MonitorError, "estado de la cuenta cambió"):
            m.manage(self.store, self.config, None, args, self.now)

    def test_http_resources_api_and_existing_root(self):
        self.ingest(message(self.now))
        m.atomic_write(self.root / "status.json", json.dumps({"code": 0, "last_success": time.time(), "stale_after": 180}))
        config = dict(self.config.v, status_http_port=0)
        server, thread = runtime.start_status_http(config, self.root)
        self.addCleanup(lambda: (server.shutdown(), server.server_close(), thread.join()))
        url = "http://127.0.0.1:%d" % server.server_port
        with urlopen(url + "/") as response:
            self.assertEqual(json.load(response)["code"], 0)
        for path, content in (("/dashboard/", b"assets/app.js"), ("/dashboard/assets/app.js", b'"api/"')):
            with urlopen(url + path) as response:
                self.assertIn(content, response.read())
                self.assertIn("default-src 'self'", response.headers["Content-Security-Policy"])
        with urlopen(url + "/dashboard/api/users") as response:
            self.assertEqual(len(json.load(response)["users"]), 1)
        with self.assertRaises(HTTPError) as error:
            urlopen(url + "/dashboard/assets/../../VERSION")
        self.assertEqual(error.exception.code, 404)

    def test_worker_retains_last_active_batch_metrics_during_idle_cycles(self):
        parser = m.Parser(self.store, self.config, self.now + 600)
        with self.store.db:
            for text in message(self.now):
                parser.feed(text)
            self.capture.finish(self.now)
        self.history.db.close()
        process = subprocess.Popen([sys.executable, str(ROOT / "lib/analytics.py"), str(self.root)],
                                   env=dict(os.environ, OUTBOUND_SPAM_LOG=str(self.root / "audit.log")),
                                   stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        try:
            status_path = self.root / "analytics-status.json"
            deadline = time.monotonic() + 15
            active = idle = None
            while time.monotonic() < deadline:
                self.assertIsNone(process.poll(), "El trabajador ha terminado inesperadamente")
                if status_path.exists():
                    status = json.loads(status_path.read_text())
                    self.assertTrue(status["ok"], status)
                    if status["processed_items"] > 0:
                        active = status
                    elif active:
                        idle = status
                        break
                time.sleep(0.1)
            self.assertIsNotNone(active, "No se observó el lote con cambios pendientes")
            self.assertIsNotNone(idle, "No se observó el sondeo posterior sin cambios")
            self.assertGreaterEqual(active["last_work_duration_seconds"], 0)
            self.assertGreaterEqual(active["last_work_cpu_seconds"], 0)
            self.assertEqual(active["processed_items"], active["last_work_items"])
            for key in ("last_work_at", "last_work_duration_seconds", "last_work_cpu_seconds", "last_work_items"):
                self.assertEqual(idle[key], active[key], key)
        finally:
            process.terminate()
            process.communicate(timeout=10)


if __name__ == "__main__":
    unittest.main()
