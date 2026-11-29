import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.asymmetric import ed25519, x25519
from openpyxl import Workbook

from excel_manager.bulk import bulk_context, collect, receive, result_history, secret_name
from excel_manager.controller import Controller
from excel_manager.github import GitHub
from excel_manager.protocol import binding, encoded, private, public, seal, signed, unseal
from excel_manager.storage import Store
from excel_manager.worker import atomic, execute, prepare


class BulkTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.batch = "a" * 32
        self.sha = "b" * 40
        self.key = x25519.X25519PrivateKey.generate()
        self.context = binding(self.batch, 123, self.sha, 1, 1)

    def prior(self, attempt, result):
        signer = ed25519.Ed25519PrivateKey.generate()
        context = dict(self.context, attempt=attempt)
        atomic(self.root / f"ticket-1-{attempt}" / "ticket.json",
               {"context": context, "verification_key": public(signer)})
        atomic(self.root / f"result-1-{attempt}" / "result.enc.json",
               signed(seal(public(self.key), result, context), signer))

    def test_single_upload_contains_only_selected_accounts_and_survives_source_removal(self):
        source = self.root / "source.xlsx"
        workbook = Workbook()
        sheet = workbook.active
        sheet.title = "签到汇总"
        sheet.append(["客编", "密码", "签到情况"])
        sheet.append(["DEMO001A", "fiction.pass.", "签到成功"])
        sheet.append(["DEMO002A", "excluded.pass.", "签到风控"])
        workbook.save(source)
        store = Store(self.root / "state.sqlite3")
        self.addCleanup(store.close)
        controller = Controller(store, protect_key=lambda data, **kwargs: data)
        with patch("excel_manager.controller.GitHub") as factory:
            github = factory.return_value
            github.preflight.return_value = ("main", self.sha)
            github.discover.return_value = None
            batch = controller.create(source, 1, "example/repository", "LAJH1")
            source.unlink()
            controller.sync(batch)
            controller.sync(batch)
        github.set_batch_key.assert_called_once()
        github.upload_input.assert_called_once()
        github.dispatch.assert_called_once()
        self.assertTrue(github.dispatch.call_args.kwargs["bulk"])
        self.assertEqual(github.upload_input.call_args.args[1], "batch-input.json")
        key = x25519.X25519PrivateKey.from_private_bytes(store.db.execute("SELECT key FROM batches").fetchone()[0])
        envelope = github.upload_input.call_args.args[2]
        package = unseal(key, envelope, bulk_context(batch, self.sha))
        self.assertEqual(list(package["accounts"]), ["1"])
        self.assertEqual(package["accounts"]["1"]["customer"], "DEMO001A")
        self.assertEqual(package["accounts"]["1"]["password"], "fiction.pass.")
        text = json.dumps(envelope)
        self.assertNotIn("fiction.pass.", text)
        self.assertNotIn("DEMO001A", text)
        self.assertNotIn("excluded.pass.", (self.root / "state.sqlite3").read_bytes().decode(errors="ignore"))

    def test_worker_can_read_retry_payload_without_desktop_or_new_upload(self):
        self.prior(1, {"success": False, "retryable": True, "uncertain": False,
                       "draw_count": 1, "exchange_succeeded": 1, "customer_code": "DEMO001A"})
        package = {"accounts": {"1": {"slot": 1, "customer": "DEMO001A", "password": "fiction.pass.", "activity": "LAJH1"}}}
        envelope = seal(public(self.key), package, bulk_context(self.batch, self.sha))
        with patch("excel_manager.worker.github_input", return_value=envelope) as download:
            result = receive(dict(self.context, attempt=2), encoded(private(self.key)), self.root)
        self.assertEqual(result["previous"]["draw_count"], 1)
        self.assertEqual(result["password"], "fiction.pass.")
        self.assertEqual(download.call_args.kwargs["asset_name"], "batch-input.json")

    def test_unknown_success_or_unverifiable_prior_never_retries(self):
        for status in (dict(success=True, retryable=False), dict(uncertain=True, retryable=False)):
            self.prior(1, status)
            with self.assertRaises(ValueError):
                result_history(self.root, self.key, dict(self.context, attempt=2))
        with self.assertRaises(ValueError):
            result_history(self.root, self.key, dict(self.context, attempt=3))
        (self.root / "result-1-1" / "result.enc.json").write_text("{}")
        with self.assertRaises((KeyError, ValueError)):
            result_history(self.root, self.key, dict(self.context, attempt=2))

    def test_wrong_batch_key_or_commit_refuses_bundle(self):
        envelope = seal(public(self.key), {"accounts": {}}, bulk_context(self.batch, self.sha))
        with patch("excel_manager.worker.github_input", return_value=envelope):
            with self.assertRaises(InvalidTag):
                receive(self.context, encoded(private(x25519.X25519PrivateKey.generate())))
            with self.assertRaises(ValueError):
                receive(dict(self.context, sha="wrong-sha"), encoded(private(self.key)))

    def test_report_uses_cumulative_count_and_marks_missing_latest_uncertain(self):
        self.prior(1, {"account_index": 1, "draw_count": 1, "success": False})
        self.prior(2, {"account_index": 1, "draw_count": 3, "success": True})
        rows = collect(self.root, self.key, self.batch, 123, self.sha, 1, 1)
        self.assertEqual(rows[0]["draw_count"], 3)
        self.assertEqual(rows[0]["retry_count"], 1)
        atomic(self.root / "result-1-3" / "status.json", {"slot": 1})
        rows = collect(self.root, self.key, self.batch, 123, self.sha, 1, 1)
        self.assertTrue(rows[0]["uncertain"])
        self.assertFalse(rows[0]["success"])
        self.assertEqual(rows[0]["draw_count"], 3)

    def test_hosted_report_automatically_retries_only_unsent_component(self):
        from excel_manager.bulk import report
        self.prior(1, {"account_index": 1, "draw_count": 1, "success": True,
                       "customer_code": "DEMO001A", "prizes": [{"title": "6金豆", "draw_index": 1}]})
        env = {"BATCH_ID": self.batch, "GITHUB_RUN_ID": "123", "GITHUB_SHA": self.sha,
               "SLOT_START": "1", "ACCOUNT_COUNT": "1", "BATCH_TRANSPORT_KEY": encoded(private(self.key)),
               "SIMULATION": "false"}
        output = self.root / "report"
        with patch.dict(os.environ, env), \
             patch("report.send_telegram_message", return_value=True) as message, \
             patch("report.send_telegram_document", side_effect=[False, True]) as document, \
             patch("excel_manager.bulk.time.sleep"):
            report(self.root, output)
        message.assert_called_once()
        self.assertEqual(document.call_count, 2)
        receipt = json.loads((output / "notification.json").read_text(encoding="utf-8"))
        self.assertEqual(receipt["state"], "sent")
        self.assertNotIn("fiction.pass.", message.call_args.args[0])
        self.assertFalse((output / "lottery-summary.xlsx").exists())

    def test_simulation_report_never_sends_telegram(self):
        from excel_manager.bulk import report
        self.prior(1, {"account_index": 1, "draw_count": 0, "success": True})
        env = {"BATCH_ID": self.batch, "GITHUB_RUN_ID": "123", "GITHUB_SHA": self.sha,
               "SLOT_START": "1", "ACCOUNT_COUNT": "1", "BATCH_TRANSPORT_KEY": encoded(private(self.key)),
               "SIMULATION": "true"}
        with patch.dict(os.environ, env), patch("report.send_telegram_message") as send:
            report(self.root, self.root / "report")
        send.assert_not_called()

    def test_batch_key_uses_stdin_not_command_arguments(self):
        github = GitHub("example/repository")
        with patch.object(github, "command") as command:
            github.set_batch_key(self.batch, "fictional-private-key")
        self.assertNotIn("fictional-private-key", json.dumps(command.call_args.args))
        self.assertEqual(command.call_args.kwargs["data"], b"fictional-private-key")
        self.assertEqual(secret_name(self.batch), "BATCH_TRANSPORT_" + self.batch.upper())

    def test_real_spawned_simulation_uses_bulk_without_desktop(self):
        env = {"BATCH_ID": self.batch, "GITHUB_RUN_ID": "123", "GITHUB_SHA": self.sha,
               "SLOT": "1", "ATTEMPT": "3", "RESULT_PUBLIC_KEY": public(self.key),
               "BULK_UPLOAD": "true", "BATCH_TRANSPORT_KEY": encoded(private(self.key)),
               "ACTIVITY_CODE": "LAJH1", "DEPENDENCIES_OUTCOME": "success"}
        payload = {"slot": 1, "customer": "DEMO001A", "password": "fiction.pass.", "activity": "LAJH1"}
        with patch.dict(os.environ, env):
            prepare(self.root / "exchange", self.root / "key.json")
            with patch("excel_manager.bulk.receive", return_value=payload) as read_bundle, \
                 patch("excel_manager.worker.github_input") as handshake:
                execute(self.root / "exchange", self.root / "key.json", simulation=True, seconds=15)
            read_bundle.assert_called_once()
            handshake.assert_not_called()
            self.assertNotIn("BATCH_TRANSPORT_KEY", os.environ)
        status = json.loads((self.root / "exchange/status.json").read_text(encoding="utf-8"))
        self.assertTrue(status["success"])

    def test_workflow_carries_batch_key_and_automatic_report(self):
        root = Path(__file__).resolve().parents[1] / ".github/workflows"
        entry = (root / "excel-lottery.yml").read_text(encoding="utf-8")
        rounds = (root / "excel-round.yml").read_text(encoding="utf-8")
        self.assertEqual(entry.count("bulk_upload: ${{ inputs.bulk_upload }}"), 4)
        self.assertIn("python -m excel_manager.bulk", entry)
        self.assertIn("BATCH_TRANSPORT_KEY: ${{ secrets.BATCH_TRANSPORT_KEY }}", rounds)
        self.assertIn("pattern: result-${{ matrix.slot }}-*", rounds)
        self.assertNotIn("secrets.ACCOUNTS", entry + rounds)


if __name__ == "__main__":
    unittest.main()
