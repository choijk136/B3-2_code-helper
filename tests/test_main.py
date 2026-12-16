import contextlib
import io
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import main


class FakeResponse:
    def __init__(self, content):
        self.content = content

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def read(self):
        return self.content


class GeneratorTests(unittest.TestCase):
    def test_render_rules(self):
        output = main.render("commit", {"title": "a" * 90, "body": ["- main.py 변경"]})
        self.assertEqual(len(output.splitlines()[1]), 72)
        self.assertIn("- main.py 변경", output)
        pr = main.render("pr", {"title": "x" * 90, "why": ["이유"], "what": ["내용"], "how_to_test": ["명령 실행"]})
        self.assertEqual(len(pr.splitlines()[1]), 80)
        for section in ("Why", "What", "How to Test"):
            self.assertIn("## " + section + "\n- ", pr)
        with self.assertRaises(main.ToolError):
            main.render("pr", {"title": "제목", "why": [], "what": ["x"], "how_to_test": ["x"]})

    def test_safe_filter(self):
        diff = ("diff --git a/.env b/.env\n+secret=abc\n"
                "diff --git a/app.py b/app.py\n+email=hello@example.com\n+api_key=abcd\n")
        filtered, omitted = main.filter_diff(diff, 10, 200)
        self.assertTrue(omitted)
        self.assertNotIn(".env", filtered)
        self.assertNotIn("hello@example.com", filtered)
        self.assertNotIn("abcd", filtered)
        self.assertIn("app.py", filtered)

    def test_empty_and_staged_git_changes(self):
        with tempfile.TemporaryDirectory() as tmp:
            previous = Path.cwd()
            try:
                os.chdir(tmp)
                subprocess.run(["git", "init", "-q"], check=True)
                self.assertIsNone(main.collect_changes(False))
                Path("example.py").write_text("print('hello')\n")
                with self.assertRaisesRegex(main.ToolError, "git add"):
                    main.collect_changes(False)
                subprocess.run(["git", "add", "example.py"], check=True)
                changes = main.collect_changes(True)
                self.assertIn("print('hello')", changes.diff)
                self.assertEqual(changes.file_count, 1)
            finally:
                os.chdir(previous)

    def test_one_api_request_and_cli_output(self):
        payload = json.dumps({"choices": [{"message": {"content": json.dumps({
            "title": "fix: 오류 수정", "why": ["오류 발생"], "what": ["수정"], "how_to_test": ["실행 확인"]
        })}}]}).encode()
        change = main.Changes(" M app.py", "diff --git a/app.py b/app.py\n+fix", 1, 2, False)
        calls = []

        def fake_urlopen(request, timeout):
            calls.append(json.loads(request.data))
            return FakeResponse(payload)

        stdout = io.StringIO()
        with patch.object(main, "collect_changes", return_value=change), patch.dict(os.environ, {"AI_API_KEY": "dummy"}), patch.object(main, "urlopen", fake_urlopen), contextlib.redirect_stdout(stdout):
            self.assertEqual(main.main(["pr", "--temperature", "0.4", "--max-tokens", "150"]), 0)
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]["temperature"], 0.4)
        self.assertEqual(calls[0]["max_completion_tokens"], 150)
        self.assertIn("## How to Test", stdout.getvalue())


    def test_all_with_real_diff(self):
        with tempfile.TemporaryDirectory() as tmp:
            previous = Path.cwd()
            self.addCleanup(os.chdir, previous)
            os.chdir(tmp)
            try:
                subprocess.run(["git", "init", "-q"], check=True)
                path = Path("한글 파일.py")
                path.write_text("before\n")
                subprocess.run(["git", "add", "."], check=True)
                subprocess.run(["git", "-c", "user.name=Test", "-c", "user.email=test@example.org",
                                "commit", "-qm", "base"], check=True)
                path.write_text("intermediate\n")
                subprocess.run(["git", "add", "."], check=True)
                path.write_text("after\nAI_API_KEY='sensitive_test_value'\n")
                draft = {"commit": {"title": "수정", "body": ["파일 변경"]},
                         "pr": {"title": "수정 요청", "why": ["목적"], "what": ["내용"],
                                "how_to_test": ["확인"]}}
                response = {"choices": [{"message": {"content": json.dumps(draft)}}]}
                out = io.StringIO()
                with patch.dict(os.environ, AI_API_KEY="dummy"), patch.object(
                    main, "urlopen", return_value=FakeResponse(json.dumps(response).encode())
                ) as api, contextlib.redirect_stdout(out):
                    self.assertEqual(main.main(["all", "-safe-mode"]), 0)
                api.assert_called_once()
                context = json.loads(api.call_args.args[0].data)["messages"][1]["content"]
                for part in ("한글 파일.py", "-before", "+after"):
                    self.assertIn(part, context)
                self.assertNotIn("sensitive_test_value", context)
                self.assertNotIn("intermediate", context)
                for label in ("Commit Message", "PR Title", "## How to Test"):
                    self.assertIn(label, out.getvalue())
            finally:
                os.chdir(previous)

    def test_errors_never_report_success(self):
        change = main.Changes(" M a", "+x", 1, 1, False)
        failures = [
            ({"finish_reason": "length", "message": {"content": "{"}}, "절단"),
            ({"message": {"content": '{"title":"제목","why":[]}'}}, "불릿"),
        ]
        for choice, expected in failures:
            output = io.StringIO()
            response = FakeResponse(json.dumps({"choices": [choice]}).encode())
            with patch.object(main, "collect_changes", return_value=change), patch.dict(
                os.environ, AI_API_KEY="dummy"
            ), patch.object(main, "urlopen", return_value=response), contextlib.redirect_stdout(
                output
            ), contextlib.redirect_stderr(output):
                self.assertEqual(main.main(["pr"]), 1)
            self.assertNotIn("[DONE]", output.getvalue())
            self.assertIn(expected, output.getvalue())

    def test_safe_limits(self):
        raw = "".join(f"diff --git a/{i} b/{i}\n+x\n" for i in range(12))
        self.assertEqual(main.filter_diff(raw, 10, 200)[0].count("diff --git"), 10)
        limited, omitted = main.filter_diff(raw + "+line\n" * 210, None, 200)
        self.assertTrue(omitted)
        self.assertEqual(len(limited.splitlines()), 200)


if __name__ == "__main__":
    unittest.main()
