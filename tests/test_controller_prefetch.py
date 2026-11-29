import unittest
import io
import json
import zipfile
from unittest.mock import patch


class ControllerPrefetchTests(unittest.TestCase):
    def test_parallel_prefetch_caches_archives_and_continues_on_one_failure(self):
        from excel_manager.github import GitHub
        github = GitHub("example/repository")
        calls = []
        def command(args, data=None, binary=False):
            calls.append(args)
            if "/bad/" in args[1]:
                raise RuntimeError("bad attachment")
            return b"zip-bytes"
        github.command = command
        github.prefetch_artifacts([
            {"id": "good", "name": "result-1-1", "size_in_bytes": 10},
            {"id": "bad", "name": "result-2-1", "size_in_bytes": 10},
        ])
        self.assertIn("good", github._archives)
        self.assertNotIn("bad", github._archives)
        self.assertEqual(len(calls), 2)

    def test_binary_artifact_download_is_cached_and_explicitly_allowed(self):
        from excel_manager.github import GitHub
        stream = io.BytesIO()
        with zipfile.ZipFile(stream, "w") as archive:
            archive.writestr("status.json", json.dumps({"slot": 1, "success": True}))
        github = GitHub("example/repository")
        artifact = {"id": 123, "size_in_bytes": len(stream.getvalue())}
        with patch.object(github, "command", return_value=stream.getvalue()) as command:
            self.assertTrue(github.artifact(artifact, "status.json")["success"])
            github.artifact(artifact, "status.json")
        command.assert_called_once()
        self.assertIn("--allow-escape-sequences", command.call_args.args[0])


if __name__ == "__main__":
    unittest.main()
