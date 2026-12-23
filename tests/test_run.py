import json
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest

ROOT = Path(__file__).resolve().parents[1]
# The gateway lane runs the chat proxy, which needs Node.js and OpenSSL wherever they are installed.
TOOLS = {name: shutil.which(name) for name in ("node", "openssl")}
TOOL_DIRS = list(dict.fromkeys(str(Path(path).parent) for path in TOOLS.values() if path))
TOKEN = "unit-test-credential-not-real"

# A stand-in for `claude -p --input-format stream-json --output-format stream-json`.
FAKE = r'''#!/usr/bin/env python3
import json, os, sys, time
mode = os.environ.get("FAKE_MODE", "success")
with open(os.environ["FAKE_LOG"], "w") as log:
    json.dump({"argv": sys.argv[1:], "cwd": os.getcwd(), "env": dict(os.environ)}, log)
def emit(message):
    print(json.dumps(message), flush=True)
emit({"type": "system", "subtype": "hook_started", "session_id": "sess-1"})
for line in sys.stdin:
    message = json.loads(line)
    request = message.get("request") or {}
    if message.get("type") == "control_request" and request.get("subtype") == "initialize":
        emit({"type": "control_response", "response": {"subtype": "success", "request_id": message["request_id"]}})
    elif message.get("type") == "control_request" and request.get("subtype") == "remote_control":
        assert request == {"subtype": "remote_control", "enabled": True}, request
        if mode in ("rc_refused", "rc_refused_login"):
            error = "Run /login to use Remote Control" if mode == "rc_refused_login" else "Remote Control is not allowed"
            emit({"type": "control_response", "response": {"subtype": "error", "request_id": message["request_id"],
                                                          "error": error}})
        elif mode == "malformed":
            emit({"type": "control_response", "response": ["not", "a", "dict"]})
            emit({"type": "control_response", "response": {"request_id": ["unhashable"]}})
            emit({"type": "control_response", "response": {"subtype": "success", "request_id": message["request_id"],
                                                          "response": "not a dict"}})
        elif mode != "rc_silent":
            emit({"type": "control_response", "response": {"subtype": "success", "request_id": message["request_id"],
                  "response": {"session_url": "https://claude.ai/code/session_test"}}})
    elif message.get("type") == "control_response":
        assert message["response"]["subtype"] == "error", message
        emit({"type": "result", "subtype": "success", "is_error": False, "result": "answered", "num_turns": 1,
              "session_id": "sess-1"})
    elif message.get("type") == "user":
        assert message["message"]["content"][0]["text"] == open(os.environ["FAKE_PROMPT"]).read(), message
        emit({"type": "system", "subtype": "init", "session_id": "sess-1", "model": "test-model"})
        if mode == "crash":
            sys.exit(7)
        if mode == "hang":
            time.sleep(60)
        if mode == "control":
            emit({"type": "control_request", "request_id": "perm-1", "request": {"subtype": "can_use_tool"}})
            continue
        if mode == "limit":
            emit({"type": "rate_limit_event", "rate_limit_info": {"status": "rejected", "resetsAt": 1798000000}})
            emit({"type": "assistant", "error": "rate_limit", "message": {"content": []}})
            emit({"type": "result", "subtype": "success", "is_error": True, "api_error_status": 429,
                  "result": "You've hit your limit", "session_id": "sess-1", "num_turns": 1})
        elif mode == "auth":
            emit({"type": "assistant", "error": "authentication_failed", "message": {"content": []}})
            emit({"type": "result", "subtype": "success", "is_error": True, "api_error_status": 401,
                  "result": "Not logged in", "session_id": "sess-1", "num_turns": 1})
        elif mode == "malformed":
            emit({"type": "rate_limit_event", "rate_limit_info": "rejected"})
            emit({"type": "rate_limit_event", "rate_limit_info": {"status": "rejected", "resetsAt": 10 ** 30}})
            emit({"type": "result", "subtype": "error_during_execution", "is_error": True, "errors": "boom",
                  "result": "You've hit your limit", "session_id": "sess-1"})
        elif mode in ("max_turns", "rc_refused_login", "retried"):
            if mode == "retried":
                emit({"type": "rate_limit_event", "rate_limit_info": {"status": "rejected", "resetsAt": 1798000000}})
                emit({"type": "assistant", "error": "rate_limit", "message": {"content": []}})
                emit({"type": "rate_limit_event", "rate_limit_info": {"status": "allowed"}})
                emit({"type": "assistant", "message": {"content": [{"type": "text", "text": "working"}]}})
            emit({"type": "result", "subtype": "error_max_turns", "is_error": True, "session_id": "sess-1",
                  "num_turns": 3, "errors": ["Reached maximum number of turns (3)"]})
        else:
            emit({"type": "rate_limit_event", "rate_limit_info": {"status": "allowed"}})
            emit({"type": "result", "subtype": "success", "is_error": False, "result": "all done",
                  "session_id": "sess-1", "num_turns": 2, "duration_api_ms": 1234})
emit({"type": "system", "subtype": "after_input_closed"})
'''


class RunModeTests(unittest.TestCase):
    """claude-rc --run, through the installed shim, against a fake Claude."""

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.home = Path(directory.name).resolve()
        for name, signed_in in (("default", True), ("wv-2", True), ("unsigned", False)):
            folder = self.home / (".claude" if name == "default" else ".claude-" + name)
            folder.mkdir()
            if signed_in:
                (folder / ".credentials.json").write_text("{}")
        self.bin = self.home / "bin"
        self.bin.mkdir()
        (self.bin / "claude").write_text(FAKE)
        (self.bin / "claude").chmod(0o700)
        self.project = self.home / "my project"
        self.project.mkdir()
        self.prompt = self.home / "prompt.md"
        self.prompt.write_text("Fix the thing.\nQuoted: \"rc\" --model x\n")
        self.result = self.home / "out" / "result.json"
        self.result.parent.mkdir()
        self.log = self.home / "fake.json"
        self.config = self.home / "config.json"
        self.env = {
            "HOME": str(self.home), "PATH": ":".join([str(self.bin), str(Path(sys.executable).parent),
                                                      *TOOL_DIRS, "/usr/bin", "/bin"]),
            "MULTI_CLAUDE_CONFIG": str(self.config), "FAKE_LOG": str(self.log), "FAKE_PROMPT": str(self.prompt),
            "CLAUDE_CONFIG_DIR": "/wrong", "ANTHROPIC_BASE_URL": "https://gw.example",
            "ANTHROPIC_AUTH_TOKEN": TOKEN, "CLAUDECODE": "1", "CLAUDE_CODE_SESSION_ID": "parent",
            "CLAUDE_CODE_BRIDGE_OWNER_ORG_UUID": "parent-org", "CLAUDE_CODE_MAX_TOOL_USE_CONCURRENCY": "3",
        }

    def args(self, profile="wv-2", *extra):
        return [str(ROOT / "claude-rc"), "--run", profile, "--prompt-file", str(self.prompt),
                "--result", str(self.result), "--dir", str(self.project), *extra]

    def run_mode(self, *argv, mode="success", **env):
        return subprocess.run(argv or self.args(), env={**self.env, "FAKE_MODE": mode, **env}, cwd=self.home,
                              capture_output=True, text=True, timeout=60)

    def outcome(self):
        return json.loads(self.result.read_text())

    def fake(self):
        return json.loads(self.log.read_text())

    def test_finished_run_writes_the_result_and_passes_events_through(self):
        run = self.run_mode(*self.args("wv-2", "--", "--permission-mode", "auto", "--max-turns", "5"))
        self.assertEqual(run.returncode, 0, run.stderr)
        result = self.outcome()
        self.assertEqual({key: result[key] for key in (
            "version", "status", "exit_code", "profile", "lane", "model", "directory", "session_id",
            "remote_control", "final_message", "error", "usage_limit_resets_at", "num_turns", "api_duration_ms",
            "claude_exit_code")}, {
            "version": 1, "status": "finished", "exit_code": 0, "profile": "wv-2", "lane": "subscription",
            "model": "test-model", "directory": str(self.project), "session_id": "sess-1",
            "remote_control": {"enabled": True, "session_url": "https://claude.ai/code/session_test", "error": None},
            "final_message": "all done", "error": None, "usage_limit_resets_at": None, "num_turns": 2,
            "api_duration_ms": 1234, "claude_exit_code": 0})
        self.assertLessEqual(result["started_at"], result["finished_at"])
        self.assertIsInstance(result["duration_ms"], int)
        events = [json.loads(line) for line in run.stdout.splitlines()]
        self.assertEqual(events[-1], {"type": "system", "subtype": "after_input_closed"})
        self.assertIn({"type": "result", "subtype": "success", "is_error": False, "result": "all done",
                       "session_id": "sess-1", "num_turns": 2, "duration_api_ms": 1234}, events)
        fake = self.fake()
        self.assertEqual(fake["argv"], ["-p", "--input-format", "stream-json", "--output-format", "stream-json",
                                        "--verbose", "--permission-mode", "auto", "--max-turns", "5"])
        self.assertEqual(fake["cwd"], str(self.project))
        self.assertEqual(fake["env"]["CLAUDE_CONFIG_DIR"], str(self.home / ".claude-wv-2"))
        self.assertEqual(fake["env"]["CLAUDE_CODE_MAX_TOOL_USE_CONCURRENCY"], "3")
        for name in ("ANTHROPIC_BASE_URL", "ANTHROPIC_AUTH_TOKEN", "CLAUDECODE", "CLAUDE_CODE_SESSION_ID",
                     "CLAUDE_CODE_BRIDGE_OWNER_ORG_UUID", "HTTPS_PROXY"):
            self.assertNotIn(name, fake["env"])
        self.assertNotIn(TOKEN, run.stderr + run.stdout)
        self.assertIn("claude-rc --run: wv-2", run.stderr)

    def test_default_profile_uses_claude_codes_own_folder(self):
        self.assertEqual(self.run_mode(*self.args("default")).returncode, 0)
        self.assertNotIn("CLAUDE_CONFIG_DIR", self.fake()["env"])

    def test_usage_limit(self):
        run = self.run_mode(mode="limit")
        self.assertEqual(run.returncode, 3, run.stderr)
        result = self.outcome()
        self.assertEqual((result["status"], result["exit_code"]), ("usage_limit", 3))
        self.assertEqual(result["usage_limit_resets_at"], "2026-12-23T04:26:40.000Z")
        self.assertEqual((result["final_message"], result["error"]), (None, "You've hit your limit"))

    def test_signed_out_during_the_run(self):
        run = self.run_mode(mode="auth")
        self.assertEqual(run.returncode, 4, run.stderr)
        self.assertEqual(self.outcome()["status"], "not_signed_in")

    def test_profile_without_a_sign_in_never_starts_claude(self):
        run = self.run_mode(*self.args("unsigned"))
        self.assertEqual(run.returncode, 4)
        result = self.outcome()
        self.assertEqual((result["status"], result["session_id"], result["claude_exit_code"]),
                         ("not_signed_in", None, None))
        self.assertIn(f"CLAUDE_CONFIG_DIR={self.home / '.claude-unsigned'} claude", result["error"])
        self.assertFalse(self.log.exists())

    def test_failures(self):
        for mode, error in (("crash", "Claude exited before the run finished"),
                            ("max_turns", "Reached maximum number of turns (3)")):
            with self.subTest(mode=mode):
                run = self.run_mode(mode=mode)
                self.assertEqual(run.returncode, 1, run.stderr)
                result = self.outcome()
                self.assertEqual((result["status"], result["error"], result["final_message"]),
                                 ("failed", error, None))
        self.assertEqual(self.outcome()["claude_exit_code"], 0)

    def test_only_the_failed_turn_decides_a_limit_or_sign_in(self):
        # A limit Claude retried past, or a Remote Control refusal that mentions /login, is not the turn's failure.
        for mode in ("retried", "rc_refused_login"):
            with self.subTest(mode=mode):
                run = self.run_mode(mode=mode)
                self.assertEqual(run.returncode, 1, run.stderr)
                self.assertEqual(self.outcome()["status"], "failed")

    def test_malformed_messages_from_claude_still_leave_a_result(self):
        run = self.run_mode(mode="malformed")
        self.assertEqual(run.returncode, 3, run.stderr)
        result = self.outcome()
        self.assertEqual((result["status"], result["usage_limit_resets_at"]), ("usage_limit", None))
        self.assertEqual(result["remote_control"]["enabled"], False)

    def test_a_closed_stdout_does_not_change_the_exit_code(self):
        process = subprocess.Popen(self.args(), env={**self.env, "FAKE_MODE": "success"}, cwd=self.home,
                                   stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        process.stdout.close()
        _, stderr = process.communicate(timeout=60)
        self.assertEqual(process.returncode, 0, stderr)
        self.assertEqual(self.outcome()["status"], "finished")

    def test_remote_control_refusal_is_reported_and_the_run_goes_on(self):
        run = self.run_mode(mode="rc_refused")
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertEqual(self.outcome()["remote_control"],
                         {"enabled": False, "session_url": None, "error": "Remote Control is not allowed"})
        self.assertIn("Remote Control is off for this run", run.stderr)

    def test_control_requests_from_claude_are_refused_not_left_waiting(self):
        run = self.run_mode(mode="control")
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertEqual(self.outcome()["final_message"], "answered")

    def test_stop_signal_ends_the_run_as_failed(self):
        process = subprocess.Popen(self.args(), env={**self.env, "FAKE_MODE": "hang"}, cwd=self.home,
                                   stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        for _ in range(100):
            if self.log.exists():
                break
            time.sleep(0.1)
        time.sleep(1)
        process.send_signal(signal.SIGTERM)
        _, stderr = process.communicate(timeout=60)
        self.assertEqual(process.returncode, 1, stderr)
        result = self.outcome()
        self.assertEqual((result["status"], result["error"]), ("failed", "stopped by SIGTERM"))

    def test_invalid_invocations_exit_2_and_write_nothing(self):
        empty = self.home / "empty.md"
        empty.write_text("  \n")
        cases = {
            "missing prompt": self.args()[:4] + [str(self.home / "nope.md")] + self.args()[5:],
            "empty prompt": self.args()[:4] + [str(empty)] + self.args()[5:],
            "unknown profile": self.args("nope"),
            "result folder": self.args()[:6] + [str(self.home / "no/result.json")] + self.args()[7:],
            "missing dir": self.args()[:8] + [str(self.home / "nope")],
            "result is a folder": self.args()[:6] + [str(self.result.parent)] + self.args()[7:],
            "abbreviated option": [str(ROOT / "claude-rc"), "--run", "wv-2", "--prompt", str(self.prompt),
                                   "--result", str(self.result)],
            "reserved option": self.args("wv-2", "--", "--model", "x"),
            "reserved print": self.args("wv-2", "--", "-p"),
            "options before --": self.args("wv-2", "--permission-mode", "auto"),
            "no result": self.args()[:5],
        }
        for name, argv in cases.items():
            with self.subTest(name):
                run = self.run_mode(*argv)
                self.assertEqual(run.returncode, 2, run.stderr)
                self.assertIn("claude-rc --run", run.stderr)
                self.assertFalse(self.result.exists())
                self.assertFalse(self.log.exists())

    def test_gateway_lane_needs_a_gateway(self):
        run = self.run_mode(*self.args("wv-2", "--model", "gpt-test"))
        self.assertEqual(run.returncode, 1)
        result = self.outcome()
        self.assertEqual((result["status"], result["lane"], result["model"]), ("failed", "gateway", "gpt-test"))
        self.assertIn("--model needs a gateway", result["error"])
        self.config.write_text(json.dumps({"gateway_urls": ["http://127.0.0.1:9/"], "gateway_token": TOKEN,
                                           "remote_control": {"forward_proxy_url": "http://127.0.0.1:9"}}))
        run = self.run_mode(*self.args("wv-2", "--model", "gpt-test"))
        self.assertEqual(run.returncode, 1)
        self.assertIn("forward proxy is unreachable", self.outcome()["error"])
        self.assertFalse(self.log.exists())

    @unittest.skipUnless(shutil.which("node") and shutil.which("openssl"), "needs Node.js and OpenSSL")
    @unittest.skipUnless(all(TOOLS.values()), "needs Node.js and OpenSSL")
    def test_gateway_lane_routes_chat_through_the_private_proxy(self):
        import http.server
        import threading

        class Gateway(http.server.BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

        with http.server.ThreadingHTTPServer(("127.0.0.1", 0), Gateway) as gateway:
            threading.Thread(target=gateway.serve_forever, daemon=True).start()
            self.addCleanup(gateway.shutdown)
            # The token comes from the environment, as a supervisor may give it; Claude must not inherit it.
            run = self.run_mode(*self.args("wv-2", "--model", "gpt-test", "--", "--max-turns", "2"),
                                MULTI_CLAUDE_GATEWAY_URL=f"http://127.0.0.1:{gateway.server_port}/",
                                MULTI_CLAUDE_GATEWAY_TOKEN=TOKEN, CLAUDE_CODE_OAUTH_TOKEN_FILE_DESCRIPTOR="9")
        self.assertEqual(run.returncode, 0, run.stderr)
        result = self.outcome()
        self.assertEqual((result["status"], result["lane"], result["model"]), ("finished", "gateway", "test-model"))
        fake = self.fake()
        self.assertEqual(fake["argv"][-4:], ["--model", "gpt-test", "--max-turns", "2"])
        env = fake["env"]
        self.assertTrue(env["HTTPS_PROXY"].startswith("http://rc:"))
        self.assertTrue(Path(env["NODE_EXTRA_CA_CERTS"]).name == "api.pem")
        self.assertEqual(env["CLAUDE_CONFIG_DIR"], str(self.home / ".claude-wv-2"))
        self.assertNotIn("ANTHROPIC_BASE_URL", env)
        self.assertFalse([name for name in env if name.startswith("MULTI_CLAUDE_GATEWAY")])
        self.assertNotIn("CLAUDE_CODE_OAUTH_TOKEN_FILE_DESCRIPTOR", env)
        self.assertNotIn(TOKEN, json.dumps(env) + run.stdout + run.stderr + self.result.read_text())
        self.assertIn("gateway lane (gpt-test)", run.stderr)


class ListJsonTests(unittest.TestCase):
    def test_list_json(self):
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory).resolve()
            (home / ".claude").mkdir()
            (home / ".claude/.credentials.json").write_text("{}")
            (home / ".claude.json").write_text(json.dumps({"oauthAccount": {"emailAddress": "me@example.com"}}))
            (home / ".claude-wv-2").mkdir()
            env = {"HOME": str(home), "PATH": f"{Path(sys.executable).parent}:/usr/bin:/bin",
                   "MULTI_CLAUDE_CONFIG": str(home / "none.json")}
            run = subprocess.run([ROOT / "claude-rc", "--list", "--json"], env=env, capture_output=True,
                                 text=True, timeout=20)
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertEqual(json.loads(run.stdout), [
            {"name": "default", "config_dir": str(home / ".claude"), "email": "me@example.com", "signed_in": True},
            {"name": "wv-2", "config_dir": str(home / ".claude-wv-2"), "email": None, "signed_in": False},
        ])


if __name__ == "__main__":
    unittest.main()
