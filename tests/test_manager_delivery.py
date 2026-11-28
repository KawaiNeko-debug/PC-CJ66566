import contextlib
import io
import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from cryptography.hazmat.primitives.asymmetric import ed25519, x25519

from excel_manager.accounts import Account
from excel_manager.github import GitHub
from excel_manager.notifications import Notifications
from excel_manager.protocol import binding, public, seal, unseal, verify
from excel_manager.safe_logs import safe_message
from excel_manager.storage import Store
from excel_manager.worker import Progress, execute, plan_round, prepare


def stalled_child(connection, payload, simulation):
    if payload.get("pending"):
        connection.send(("mutation_pending", {"operation": "draw"}))
        connection.recv()
    time.sleep(30)


class LogTests(unittest.TestCase):
    def test_progress_is_visible_without_credentials_sessions_or_urls(self):
        cleaned = safe_message("第 1 次抽奖: 6金豆 DEMO001A fiction.pass. https://example.invalid/?token=session",
                               "DEMO001A", "fiction.pass.")
        self.assertIn("第 1 次抽奖: 6金豆", cleaned)
        for secret in ("DEMO001A", "fiction.pass.", "example.invalid", "session"):
            self.assertNotIn(secret, cleaned)
        self.assertIn("当前抽奖次数: 3", safe_message("当前抽奖次数: 3"))
        self.assertEqual(safe_message("authorization: Bearer secret-session"), "")
        self.assertNotIn("secret-session", safe_message("打开页面失败: token=secret-session"))
        self.assertNotIn("second-line", safe_message("等待加载\nsecond-line raw diagnostics"))

    def test_failure_reason_and_previous_initial_values_are_preserved(self):
        progress = Progress({"slot": 1, "customer": "DEMO001A", "activity": "LAJH1",
                             "previous": {"initial_points": 8, "initial_chances": 2, "draw_count": 1}})
        progress.handle("result", {"success": False, "detail": "滑块验证未通过 secret-session",
                                   "initial_points": 15, "initial_chances": 0})
        value = progress.snapshot()
        self.assertEqual(value["detail"], "滑块验证未通过")
        self.assertEqual(value["initial_points"], 8)
        self.assertEqual(value["initial_chances"], 2)
        self.assertTrue(value["retryable"])

    def test_generic_login_timeout_is_not_reported_as_bad_credentials(self):
        from excel_manager.safe_logs import failure_reason
        self.assertEqual(failure_reason("等待 Passport 登录完成超时"), "页面或接口等待超时")
        self.assertEqual(failure_reason("账号或密码错误"), "登录页明确拒绝了账号或密码")


class DeliveryTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.store = Store(self.root / "state.sqlite3")
        self.addCleanup(self.store.close)
        self.batch = self.store.reserve("LAJH1", "source.xlsx", "example/repository", "a" * 40,
                                        [Account("DEMO001A", "fiction.pass.", [2], True)], 1, b"key", "pub")
        self.store.apply(self.batch, 1, 2, {"success": True, "draw_count": 1, "prizes": [{"title": "6金豆", "draw_index": 1}]})
        self.store.finish(self.batch)
        self.path = self.root / "report.xlsx"
        self.path.write_bytes(b"fictional spreadsheet without credentials")
        self.delivery = Notifications(self.store)

    def test_local_partial_delivery_retries_only_missing_component(self):
        with patch.object(self.delivery, "credentials", return_value=("fiction.token", "fiction.chat")), \
             patch("report.send_telegram_message", return_value=True) as message, \
             patch("report.send_telegram_document", side_effect=[False, True]) as document:
            state, _ = self.delivery.sync(self.batch, self.path)
            self.assertEqual(state, "pending")
            self.delivery.update(self.batch, next_retry=0)
            self.assertEqual(self.delivery.sync(self.batch, self.path)[0], "sent")
            self.assertEqual(self.delivery.sync(self.batch, self.path)[0], "sent")
        self.assertEqual(message.call_count, 1)
        self.assertEqual(document.call_count, 2)
        self.assertEqual(message.call_args.kwargs["credentials"], ("fiction.token", "fiction.chat"))
        self.assertEqual(self.store.db.execute("SELECT reported FROM batches").fetchone()[0], 1)

    def test_local_failure_is_visible_and_can_be_reset(self):
        with patch.object(self.delivery, "credentials", return_value=("fiction.token", "fiction.chat")), \
             patch("report.send_telegram_message", return_value=False), \
             patch("report.send_telegram_document", return_value=False):
            for expected in ("pending", "pending", "failed"):
                self.delivery.update(self.batch, next_retry=0) if self.delivery.status(self.batch) else None
                self.assertEqual(self.delivery.sync(self.batch, self.path)[0], expected)
            self.assertEqual(self.delivery.sync(self.batch, self.path)[0], "failed")
            self.delivery.reset(self.batch)
            self.assertEqual(self.delivery.sync(self.batch, self.path)[0], "pending")
        self.assertEqual(self.store.state("LAJH1", "DEMO001A"), "已使用")

    def test_hosted_report_uses_existing_secrets_and_encrypted_report(self):
        sha = "b" * 40  # A historical batch can use the current report workflow.
        key = x25519.X25519PrivateKey.generate()
        context = binding(self.batch, 456, sha, 0, 1)
        ticket = {"context": context, "expires_at": time.time() + 600,
                  "encryption_key": public(key), "verification_key": public(ed25519.Ed25519PrivateKey.generate())}
        with patch.object(self.delivery, "credentials", return_value=("", "")), \
             patch("excel_manager.notifications.GitHub") as factory:
            github = factory.return_value
            github.preflight.return_value = ("main", sha)
            self.assertEqual(self.delivery.sync(self.batch, self.path)[0], "pending")
            github.dispatch_notification.assert_called_once_with(self.batch, 1, "main")
            github.discover_notification.return_value = {"id": 456}
            github.run.return_value = {"head_sha": sha, "event": "workflow_dispatch", "status": "in_progress"}
            github.artifacts.return_value = [{"name": "report-ticket"}]
            github.artifact.return_value = ticket
            self.delivery.sync(self.batch, self.path)
            envelope = github.upload_input.call_args.args[2]
            payload = unseal(key, envelope, context)
            self.assertIn("总体统计", payload["summary"])
            self.assertNotIn("document", json.dumps(envelope))
            self.assertNotIn("fiction.pass", json.dumps(payload))
            github.artifacts.return_value = [{"name": "notification-status"}]
            github.artifact.return_value = {"message_sent": True, "document_sent": True, "state": "sent"}
            self.assertEqual(self.delivery.sync(self.batch, self.path)[0], "sent")
            self.assertEqual(self.store.db.execute("SELECT COUNT(*) FROM notification_runs").fetchone()[0], 1)

    def test_remote_failed_send_advances_round_and_keeps_partial_receipt(self):
        self.store.db.execute("INSERT INTO notifications(batch,run,sha,round,dispatch_started) VALUES(?,?,?,?,1)",
                              (self.batch, "456", "a" * 40, 1))
        self.store.db.commit()
        with patch.object(self.delivery, "credentials", return_value=("", "")), \
             patch("excel_manager.notifications.GitHub") as factory:
            github = factory.return_value
            github.run.return_value = {"head_sha": "a" * 40, "event": "workflow_dispatch", "status": "completed"}
            github.artifacts.return_value = [{"name": "notification-status"}]
            github.artifact.return_value = {"message_sent": True, "document_sent": False, "state": "failed"}
            self.assertEqual(self.delivery.sync(self.batch, self.path)[0], "pending")
            row = self.delivery.status(self.batch)
            self.assertEqual(row["round"], 2)
            self.assertEqual(row["message_sent"], 1)
            self.assertFalse(row["dispatch_started"])

    def test_missing_remote_config_can_be_corrected_without_redrawing(self):
        self.store.db.execute("INSERT INTO notifications(batch,run,sha,round,dispatch_started) VALUES(?,?,?,?,1)",
                              (self.batch, "456", "a" * 40, 1))
        self.store.db.commit()
        with patch.object(self.delivery, "credentials", return_value=("", "")), \
             patch("excel_manager.notifications.GitHub") as factory:
            github = factory.return_value
            github.run.return_value = {"head_sha": "a" * 40, "event": "workflow_dispatch", "status": "completed"}
            github.artifacts.return_value = [{"name": "notification-status"}]
            github.artifact.return_value = {"state": "unconfigured"}
            self.assertEqual(self.delivery.sync(self.batch, self.path)[0], "unconfigured")
            self.delivery.reset(self.batch)
            self.assertIsNone(self.delivery.status(self.batch)["run"])
            github.preflight.return_value = ("main", "b" * 40)
            self.assertEqual(self.delivery.sync(self.batch, self.path)[0], "pending")
            github.dispatch_notification.assert_called_once()
        self.assertEqual(self.store.state("LAJH1", "DEMO001A"), "已使用")

    def test_dispatch_contains_only_batch_identifier(self):
        github = GitHub("example/repository")
        with patch.object(github, "api") as api:
            github.dispatch_notification(self.batch, 2, "main")
        inputs = api.call_args.args[2]["inputs"]
        self.assertEqual(set(inputs), {"batch_id", "delivery_round"})

    def test_report_delivery_refuses_mismatched_run_commit(self):
        self.store.db.execute("INSERT INTO notifications(batch,run,sha,round) VALUES(?,?,?,1)",
                              (self.batch, "456", "a" * 40))
        self.store.db.commit()
        with patch.object(self.delivery, "credentials", return_value=("", "")), \
             patch("excel_manager.notifications.GitHub") as factory:
            factory.return_value.run.return_value = {"head_sha": "wrong-sha", "event": "workflow_dispatch"}
            with self.assertRaisesRegex(ValueError, "提交不匹配"):
                self.delivery.sync(self.batch, self.path)


class HostedNotificationTests(unittest.TestCase):
    def test_missing_secrets_publishes_visible_status_without_waiting_for_client(self):
        from excel_manager.notify_worker import execute as notify
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            env = {"BATCH_ID": "a" * 32, "GITHUB_RUN_ID": "456", "GITHUB_SHA": "b" * 40, "SLOT": "0", "ATTEMPT": "1"}
            with patch.dict(os.environ, env):
                prepare(root, root / "key.json")
                with patch("excel_manager.notify_worker.github_input") as receive, \
                     patch("report.telegram_credentials", return_value=("", "")):
                    notify(root, root / "key.json")
                receive.assert_not_called()
                self.assertEqual(json.loads((root / "notification.json").read_text())["state"], "unconfigured")

    def test_notifier_delivers_both_parts_and_publishes_only_receipt(self):
        from excel_manager.notify_worker import execute as notify
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            env = {"BATCH_ID": "a" * 32, "GITHUB_RUN_ID": "456", "GITHUB_SHA": "b" * 40, "SLOT": "0", "ATTEMPT": "1"}
            with patch.dict(os.environ, env):
                prepare(root, root / "key.json")
                ticket = json.loads((root / "ticket.json").read_text())
                envelope = seal(ticket["encryption_key"], {"summary": "fictional summary", "document": "eGxzeA=="}, ticket["context"])
                with patch("excel_manager.notify_worker.github_input", return_value=envelope), \
                     patch("report.telegram_credentials", return_value=("token", "chat")), \
                     patch("report.send_telegram_message", return_value=True) as message, \
                     patch("report.send_telegram_document", return_value=True) as document:
                    notify(root, root / "key.json")
                self.assertTrue(message.called and document.called)
                self.assertEqual(json.loads((root / "notification.json").read_text())["state"], "sent")
                self.assertFalse((root / "lottery-summary.xlsx").exists())
                self.assertFalse((root / "key.json").exists())


class TimeoutRetryTests(unittest.TestCase):
    def test_stalled_worker_retries_only_when_no_mutation_is_pending(self):
        for pending in (False, True):
            with self.subTest(pending=pending), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                recipient = x25519.X25519PrivateKey.generate()
                env = {"BATCH_ID": "a" * 32, "GITHUB_RUN_ID": "123", "GITHUB_SHA": "b" * 40,
                       "SLOT": "1", "ATTEMPT": "1", "RESULT_PUBLIC_KEY": public(recipient),
                       "ACTIVITY_CODE": "LAJH1", "DEPENDENCIES_OUTCOME": "success"}
                with patch.dict(os.environ, env):
                    prepare(root, root / "key.json")
                    ticket = json.loads((root / "ticket.json").read_text())
                    payload = {"slot": 1, "customer": "DEMO001A", "password": "fiction.pass.", "activity": "LAJH1", "pending": pending}
                    with patch("excel_manager.worker.github_input", return_value=seal(ticket["encryption_key"], payload, ticket["context"])), \
                         patch("excel_manager.worker.child_execute", stalled_child), contextlib.redirect_stdout(io.StringIO()):
                        execute(root, root / "key.json", seconds=2)
                result = unseal(recipient, verify(json.loads((root / "result.enc.json").read_text()), ticket["verification_key"]), ticket["context"])
                self.assertEqual(result["uncertain"], pending)
                self.assertEqual(result["retryable"], not pending)
                self.assertEqual(bool(plan_round(root, 1, 2)["include"]), not pending)


if __name__ == "__main__":
    unittest.main()
