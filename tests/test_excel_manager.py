import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from cryptography.exceptions import InvalidSignature, InvalidTag
from cryptography.hazmat.primitives.asymmetric import ed25519, x25519
from openpyxl import Workbook, load_workbook

from excel_manager.accounts import Account, read_accounts
from excel_manager.controller import Controller
from excel_manager.github import GitHub
from excel_manager.gui import export_batch
from excel_manager.protocol import binding, public, seal, signed, unseal, validate_ticket, verify
from excel_manager.storage import Store, protect
from excel_manager.worker import Progress, execute, plan_round, prepare


class WorkspaceTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.store = Store(self.root / "state.sqlite3")
        self.addCleanup(self.store.close)
        self.accounts = [Account("A001", "fiction.pass.", [2], True), Account("A002", "second.pass.", [3], True)]

    def book(self, rows, headers=None):
        path = self.root / "source.xlsx"
        workbook = Workbook()
        sheet = workbook.active
        sheet.title = "签到汇总"
        sheet.append(headers or ["客编", "密码", "签到情况"])
        for row in rows:
            sheet.append(row)
        decoy = workbook.create_sheet("其他表")
        decoy.append(["A999", "should-not-read", "签到成功"])
        workbook.save(path)
        workbook.close()
        return path

    def reserve(self, accounts=None):
        return self.store.reserve("LAJH1", "source.xlsx", "example/repository", "a" * 40,
                                  accounts or self.accounts, 1, b"protected", "public")


class ImportTests(WorkspaceTest):
    def test_wide_signin_summary_layout_with_blank_rows(self):
        """The supplied export keeps credentials in D/E/I among many columns."""
        path = self.root / "wide-source.xlsx"
        workbook = Workbook()
        sheet = workbook.active
        sheet.title = "签到汇总"
        headers = [f"字段{i}" for i in range(1, 99)]
        headers[3], headers[4], headers[8] = "客编", "密码", "签到情况"
        sheet.append(headers)
        row = [None] * 98
        row[0], row[1], row[3], row[4], row[8] = 189, 2510, "DEMO001A", "fiction.pass.", "签到成功"
        sheet.append(row)
        sheet.append([None] * 98)
        workbook.create_sheet("Sheet2")
        workbook.save(path)
        workbook.close()

        accounts = read_accounts(path)
        self.assertEqual(len(accounts), 1)
        self.assertTrue(accounts[0].eligible)
        self.assertEqual(accounts[0].customer, "DEMO001A")
        self.assertEqual(accounts[0].password, "fiction.pass.")

    def test_only_target_sheet_exact_status_and_password_punctuation(self):
        path = self.book([
            ["签到成功", " one.pass. ", "A001"],
            [" 签到成功 ", "two.", "A002"],
            ["签到成功但异常", "three.", "A003"],
            ["签到风控", "four.", "A004"],
            ["签到成功", "", "A005"],
        ], ["签到情况", "密码", "客编"])
        before = path.read_bytes()
        accounts = read_accounts(path)
        self.assertEqual([a.customer for a in accounts if a.eligible], ["A001", "A002"])
        self.assertEqual(accounts[0].password, " one.pass. ")
        self.assertNotIn("one.pass", repr(accounts[0]))
        self.assertEqual(before, path.read_bytes())

    def test_conflicting_duplicates_are_excluded(self):
        accounts = read_accounts(self.book([
            ["A001", "same.", "签到成功"], ["A001", "same.", "签到风控"],
            ["A002", "one.", "签到成功"], ["A002", "two.", "签到成功"],
            ["A003", "same.", "签到成功"], ["A003", "same.", "签到成功"],
        ]))
        self.assertEqual([a.customer for a in accounts if a.eligible], ["A003"])
        self.assertEqual(accounts[0].rows, [2, 3])

    def test_missing_sheet_headers_and_formulas(self):
        path = self.book([["A001", '=CONCAT("pass", ".")', "签到成功"]])
        self.assertFalse(read_accounts(path)[0].eligible)
        with self.assertRaises(ValueError):
            read_accounts(self.book([], ["客编", "签到情况"]))
        workbook = Workbook()
        workbook.save(path)
        with self.assertRaisesRegex(ValueError, "签到汇总"):
            read_accounts(path)


class StoreTests(WorkspaceTest):
    def test_reservation_and_reordering_do_not_reselect_used_accounts(self):
        batch = self.reserve()
        self.assertEqual(self.store.state("LAJH1", "A001"), "已预留")
        second = Store(self.root / "state.sqlite3")
        try:
            with self.assertRaises(ValueError):
                second.reserve("LAJH1", "other.xlsx", "example/repository", "sha", self.accounts[:1], 1, b"key", "pub")
        finally:
            second.close()
        self.store.apply(batch, 1, 1, {"draw_count": 1, "success": True, "activity_code": "LAJH1"})
        self.assertEqual(self.store.state("LAJH1", "A001"), "已使用")
        self.assertEqual(self.store.state("OTHER", "A001"), "未使用")
        self.assertNotIn("fiction.pass", (self.root / "state.sqlite3").read_bytes().decode(errors="ignore"))

    def test_unknown_result_is_not_released_as_unused(self):
        batch = self.reserve()
        self.store.apply(batch, 1, 1, {"draw_count": 0, "success": False, "uncertain": True})
        self.store.finish(batch)
        self.assertEqual(self.store.state("LAJH1", "A001"), "结果待确认")
        with self.assertRaises(ValueError):
            self.store.manual_used("LAJH1", "A001")

    def test_manual_mark_and_no_draw_completion(self):
        self.store.manual_used("LAJH1", "A002")
        self.assertEqual(self.store.db.execute("SELECT COUNT(*) FROM events").fetchone()[0], 1)
        batch = self.reserve()
        self.store.apply(batch, 1, 1, {"success": True, "draw_count": 0})
        self.assertEqual(self.store.state("LAJH1", "A001"), "已排除")

    def test_insufficient_count_rolls_back_and_partial_success_stays_used(self):
        with self.assertRaises(ValueError):
            self.store.reserve("LAJH1", "source", "example/repository", "sha", self.accounts, 3, b"key", "pub")
        self.assertEqual(self.store.state("LAJH1", "A001"), "未使用")
        batch = self.reserve()
        self.store.apply(batch, 1, 1, {"success": False, "draw_count": 2, "remaining_chances": 1})
        self.store.apply(batch, 1, 2, {"success": False, "draw_count": 0, "uncertain": True})
        row = json.loads(self.store.db.execute("SELECT result FROM slots WHERE batch=?", (batch,)).fetchone()[0])
        self.assertEqual(row["draw_count"], 2)
        self.assertTrue(row["uncertain"])

    @unittest.skipUnless(os.name == "nt", "DPAPI is Windows-only")
    def test_dpapi_round_trip(self):
        value = b"private-key-material"
        encrypted = protect(value)
        self.assertNotIn(value, encrypted)
        self.assertEqual(protect(encrypted, decrypt=True), value)


class CryptoTests(unittest.TestCase):
    def test_context_and_signature_and_tampering(self):
        key = x25519.X25519PrivateKey.generate()
        signer = ed25519.Ed25519PrivateKey.generate()
        context = binding("batch", 123, "sha", 1, 2)
        envelope = seal(public(key), {"password": "fiction.pass."}, context)
        self.assertNotIn("fiction.pass", json.dumps(envelope))
        packet = signed(envelope, signer)
        self.assertEqual(unseal(key, verify(packet, public(signer)), context)["password"], "fiction.pass.")
        for field, value in (("slot", 2), ("run", "456"), ("attempt", 3), ("batch", "other")):
            with self.assertRaises(ValueError):
                unseal(key, envelope, dict(context, **{field: value}))
        with self.assertRaises(InvalidTag):
            unseal(x25519.X25519PrivateKey.generate(), envelope, context)
        packet["envelope"]["ciphertext"] = packet["envelope"]["ciphertext"][:-4] + "AAAA"
        with self.assertRaises(InvalidSignature):
            verify(packet, public(signer))

    def test_ticket_expiration(self):
        context = binding("batch", 1, "sha", 1, 1)
        ticket = {"context": context, "expires_at": 1000, "encryption_key": public(x25519.X25519PrivateKey.generate()),
                  "verification_key": public(ed25519.Ed25519PrivateKey.generate())}
        validate_ticket(ticket, context, 900)
        with self.assertRaises(ValueError):
            validate_ticket(ticket, context, 1001)


class WorkerTests(WorkspaceTest):
    def test_mutation_observer_precedes_network_and_timeout_stays_pending(self):
        import requests
        import lottery
        events = []
        with patch.dict(os.environ, {"LOTTERY_MODE": "campaign"}), \
             patch.object(lottery, "EXECUTION_OBSERVER", lambda stage, data: events.append(stage)):
            client = lottery.CampaignClient(None, lottery.SSOData("A001", "", "", ""), {})
            def failed(*args):
                self.assertEqual(events, ["mutation_pending"])
                raise requests.Timeout()
            with patch.object(client, "_request_page", side_effect=failed):
                with self.assertRaises(requests.Timeout):
                    client.request("POST", lottery.TURN_PATH, {})
            self.assertEqual(events, ["mutation_pending"])

    def test_exchange_unknown_and_wrong_activity_stop_retrying(self):
        payload = {"slot": 1, "customer": "A001", "activity": "LAJH1"}
        progress = Progress(payload)
        with self.assertRaises(ValueError):
            progress.handle("configuration", {"activity_code": "OTHER"})
        progress.handle("mutation_pending", {"operation": "exchange"})
        with self.assertRaises(ValueError):
            progress.handle("mutation_response", {"operation": "exchange", "payload": {"message": "ambiguous"}})
        self.assertTrue(progress.snapshot()["uncertain"])
        self.assertFalse(progress.snapshot()["retryable"])

    def test_confirmed_mutations_and_unknown_request(self):
        payload = {"slot": 1, "customer": "A001", "password": "fiction.pass.", "activity": "LAJH1"}
        progress = Progress(payload)
        progress.handle("mutation_pending", {"operation": "exchange"})
        self.assertTrue(progress.snapshot()["uncertain"])
        progress.handle("mutation_response", {"operation": "exchange", "payload": {"success": True, "code": 200}})
        progress.handle("mutation_pending", {"operation": "draw"})
        progress.handle("mutation_response", {"operation": "draw", "payload": {"success": True, "data": {"prizeList": [{"prizeTitle": "6金豆"}]}}})
        row = progress.snapshot()
        self.assertEqual(row["draw_count"], 1)
        self.assertEqual(row["exchange_succeeded"], 1)
        self.assertFalse(row["uncertain"])
        self.assertNotIn("password", row)
        progress.handle("mutation_pending", {"operation": "draw"})
        progress.handle("result", {"success": False, "detail": "sensitive error"})
        self.assertTrue(progress.snapshot()["uncertain"])
        self.assertNotIn("sensitive", progress.snapshot()["detail"])

    def test_round_planning_respects_success_unknown_and_missing(self):
        for slot, success, unknown in ((201, True, False), (202, False, True), (203, False, False)):
            folder = self.root / str(slot)
            folder.mkdir()
            (folder / "status.json").write_text(json.dumps({"slot": slot, "attempt": 1, "success": success,
                                                            "uncertain": unknown, "retryable": not unknown}))
        self.assertEqual(plan_round(self.root, 4, 2, 201), {"include": [{"slot": 203}]})
        self.assertEqual(len(plan_round(self.root / "absent", 200, 1)["include"]), 200)

    def test_actual_child_transport_simulation_is_encrypted(self):
        recipient = x25519.X25519PrivateKey.generate()
        env = {"BATCH_ID": "a" * 32, "GITHUB_RUN_ID": "123", "GITHUB_SHA": "b" * 40,
               "SLOT": "1", "ATTEMPT": "3", "RESULT_PUBLIC_KEY": public(recipient),
               "ACTIVITY_CODE": "LAJH1", "DEPENDENCIES_OUTCOME": "success"}
        key_path = self.root / "key.json"
        output = self.root / "exchange"
        with patch.dict(os.environ, env):
            prepare(output, key_path)
            ticket = json.loads((output / "ticket.json").read_text())
            payload = {"slot": 1, "customer": "A001", "password": "fiction.pass.", "activity": "LAJH1"}
            with patch("excel_manager.worker.github_input", return_value=seal(ticket["encryption_key"], payload, ticket["context"])):
                execute(output, key_path, simulation=True, seconds=20)
        packet = json.loads((output / "result.enc.json").read_text())
        result = unseal(recipient, verify(packet, ticket["verification_key"]), ticket["context"])
        self.assertTrue(result["success"])
        self.assertFalse(key_path.exists())
        for path in output.iterdir():
            self.assertNotIn("fiction.pass", path.read_text(encoding="utf-8"))
        self.assertEqual(json.loads((output / "status.json").read_text(encoding="utf-8"))["slot"], 1)

    def test_runner_without_input_saves_retryable_encrypted_result(self):
        key = x25519.X25519PrivateKey.generate()
        with patch.dict(os.environ, {"BATCH_ID": "a"*32, "GITHUB_RUN_ID": "123", "GITHUB_SHA": "b"*40,
                                    "SLOT": "1", "ATTEMPT": "1", "RESULT_PUBLIC_KEY": public(key),
                                    "ACTIVITY_CODE": "LAJH1", "DEPENDENCIES_OUTCOME": "failure"}):
            output = self.root / "exchange"
            path = self.root / "key.json"
            prepare(output, path)
            ticket = json.loads((output / "ticket.json").read_text(encoding="utf-8"))
            with patch("excel_manager.worker.github_input", side_effect=TimeoutError):
                execute(output, path, simulation=True)
        value = json.loads((output / "result.enc.json").read_text(encoding="utf-8"))
        result = unseal(key, verify(value, ticket["verification_key"]), ticket["context"])
        self.assertTrue(result["retryable"])
        self.assertFalse(result["uncertain"])


class ControllerTests(WorkspaceTest):
    def test_bad_slot_attachment_does_not_prevent_other_slot_delivery(self):
        source = self.book([["A001", "fiction.pass.", "签到成功"], ["A002", "fiction.pass.", "签到成功"]])
        controller = Controller(self.store, protect_key=lambda data, **kwargs: data)
        with patch("excel_manager.controller.GitHub") as factory:
            github = factory.return_value
            github.preflight.return_value = ("main", "a" * 40)
            github.discover.return_value = {"id": 123}
            batch = controller.create(source, 2, "example/repository", "LAJH1", bulk=False)
            github.run.return_value = {"head_sha": "a" * 40, "event": "workflow_dispatch", "status": "in_progress"}
            tickets = {}
            for slot in (1, 2):
                key = x25519.X25519PrivateKey.generate()
                tickets[f"ticket-{slot}-1"] = {
                    "context": binding(batch, 123, "a" * 40, slot, 1),
                    "expires_at": __import__('time').time() + 600,
                    "encryption_key": public(key), "verification_key": public(ed25519.Ed25519PrivateKey.generate()),
                }
            github.artifacts.return_value = [{"name": name} for name in tickets]
            def artifact(item, filename):
                if item["name"] == "ticket-1-1":
                    raise RuntimeError("download temporarily failed")
                return tickets[item["name"]]
            github.artifact.side_effect = artifact
            status = controller.sync(batch)
            self.assertIn("1 个槽位", status)
            github.upload_input.assert_called_once()
            self.assertEqual(github.upload_input.call_args.args[1], "in-123-2-1.json")
            self.assertEqual(self.store.db.execute("SELECT COUNT(*) FROM messages WHERE sent=1").fetchone()[0], 1)

    def test_dispatch_pins_batch_tag_instead_of_moving_default_branch(self):
        github = GitHub("example/repository")
        with patch.object(github, "api") as api:
            github.dispatch("b" * 32, 1, 1, "main", "public", "LAJH1", True)
        payload = api.call_args.args[2]
        self.assertEqual(payload["ref"], "transport-" + "b" * 32)
        self.assertNotIn("password", json.dumps(payload))

    def test_sync_round_trip_and_resume_do_not_send_completed_account_again(self):
        source = self.book([["A001", "fiction.pass.", "签到成功"]])
        controller = Controller(self.store, protect_key=lambda data, **kwargs: data)
        with patch("excel_manager.controller.GitHub") as factory:
            github = factory.return_value
            github.preflight.return_value = ("main", "a" * 40)
            github.discover.return_value = None
            batch = controller.create(source, 1, "example/repository", "LAJH1", bulk=False)
            controller.sync(batch)
            github.dispatch.assert_called_once()
            github.discover.return_value = {"id": 123}
            github.run.return_value = {"head_sha": "a" * 40, "event": "workflow_dispatch", "status": "in_progress"}
            worker_key = x25519.X25519PrivateKey.generate()
            signer = ed25519.Ed25519PrivateKey.generate()
            context = binding(batch, 123, "a" * 40, 1, 1)
            ticket = {"context": context, "expires_at": __import__('time').time() + 600,
                      "encryption_key": public(worker_key), "verification_key": public(signer)}
            github.artifacts.return_value = [{"name": "ticket-1-1"}]
            github.artifact.return_value = ticket
            controller.sync(batch)
            github.upload_input.assert_called_once()
            envelope = github.upload_input.call_args.args[2]
            self.assertEqual(unseal(worker_key, envelope, context)["password"], "fiction.pass.")
            result_key = self.store.db.execute("SELECT public_key FROM batches WHERE id=?", (batch,)).fetchone()[0]
            result = {"success": True, "status": "completed", "draw_count": 1,
                      "prizes": [{"draw_index": 1, "title": "6金豆"}], "customer_code": "A001", "activity_code": "LAJH1"}
            packet = signed(seal(result_key, result, context), signer)
            github.artifacts.return_value = [{"name": "ticket-1-1"}, {"name": "result-1-1"}]
            github.artifact.return_value = packet
            github.run.return_value["status"] = "completed"
            # The source can disappear; receiving and validating the result must still work.
            source.unlink()
            controller.sync(batch)
            self.assertEqual(self.store.state("LAJH1", "A001"), "已使用")
            github.upload_input.assert_called_once()
            self.assertEqual(self.store.db.execute("SELECT done FROM batches WHERE id=?", (batch,)).fetchone()[0], 1)

    def test_over_200_chunking_and_lease(self):
        path = self.book([[f"A{i:04}", "fiction.pass.", "签到成功"] for i in range(401)])
        controller = Controller(self.store, protect_key=lambda data, **kwargs: data)
        with patch("excel_manager.controller.GitHub") as github:
            github.return_value.preflight.return_value = ("main", "a" * 40)
            batch = controller.create(path, 401, "example/repository", "LAJH1", True)
        self.assertEqual([tuple(row) for row in self.store.db.execute("SELECT offset,count FROM runs ORDER BY offset")], [(1, 200), (201, 200), (401, 1)])
        controller.lease(batch)
        other = Store(self.root / "state.sqlite3")
        try:
            with self.assertRaises(ValueError):
                Controller(other).lease(batch)
        finally:
            other.close()
        self.assertEqual(self.store.db.execute("SELECT COUNT(*) FROM slots").fetchone()[0], 401)

    def test_export_omits_password_and_adds_usage_ledger(self):
        batch = self.reserve()
        self.store.apply(batch, 1, 1, {"success": True, "draw_count": 1, "prizes": [{"title": "6金豆", "draw_index": 1}]})
        path = export_batch(self.store, batch, self.root / "reports", send=False)
        workbook = load_workbook(path, read_only=True)
        self.assertIn("累计使用记录", workbook.sheetnames)
        for sheet in workbook:
            for row in sheet.values:
                self.assertFalse(any("fiction.pass" in str(value) for value in row))
        workbook.close()


class WorkflowContractTests(unittest.TestCase):
    def test_encrypted_entry_contains_no_account_secrets_or_credentials_env(self):
        root = Path(__file__).resolve().parents[1]
        for name in ("excel-lottery.yml", "excel-round.yml"):
            text = (root / ".github" / "workflows" / name).read_text(encoding="utf-8")
            for forbidden in ("secrets.ACCOUNTS", "ACCOUNT_USERNAME", "ACCOUNT_PASSWORD", "GITHUB_ENV", "cache: pip"):
                self.assertNotIn(forbidden, text)
        entry = (root / ".github/workflows/excel-lottery.yml").read_text(encoding="utf-8")
        self.assertIn("round4:", entry)
        self.assertNotIn("pull_request:", entry)


if __name__ == "__main__":
    unittest.main()
