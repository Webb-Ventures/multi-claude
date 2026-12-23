import base64
import http.client
import http.server
import importlib.util
import io
import json
import os
from pathlib import Path
import shutil
import ssl
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("claude_cli", ROOT / "claude_cli.py")
cli = importlib.util.module_from_spec(spec)
spec.loader.exec_module(cli)
TOKEN = "unit-test-credential-not-real"
SETTINGS = {"gateway_urls": ["http://localhost:8317/"], "gateway_token": TOKEN}


class CliTests(unittest.TestCase):
    def test_folder_and_argv_handling(self):
        with tempfile.TemporaryDirectory() as folder:
            for prefix in (["-C", folder], ["--dir", folder], ["--dir=" + folder], [folder]):
                args = ["--model", "test-model", "prompt with spaces", "--config", "untouched"]
                self.assertEqual(cli.parse_args(["--config", "chosen.json", *prefix, *args]), ("chosen.json", folder, args))
            for args in (["--", folder, "--dir", "untouched"], ["a prompt", "-C", folder]):
                self.assertEqual(cli.parse_args(args), (None, None, args))
        with patch.object(Path, "is_dir", return_value=True):
            for command in cli.SUBCOMMANDS:
                self.assertEqual(cli.parse_args([command, "list"]), (None, None, [command, "list"]))
        for args in (["-C"], ["--config"], ["--dir="], ["--dir", "/nonexistent-test-directory"]):
            with self.assertRaises(ValueError):
                cli.parse_args(args)

    def test_environment_and_config_dir(self):
        inherited = {"ANTHROPIC_API_KEY": "wrong", "ANTHROPIC_BASE_URL": "https://gw.example",
                     "ANTHROPIC_AUTH_TOKEN": "wrong", "MULTI_CLAUDE_GATEWAY_TOKEN": "wrong",
                     "ANTHROPIC_CUSTOM_HEADERS": "wrong", "CLAUDE_CODE_USE_BEDROCK": "1",
                     "CLAUDE_CODE_USE_VERTEX": "1", "CLAUDE_CODE_USE_FOUNDRY": "1",
                     "CLAUDE_CODE_ENABLE_GATEWAY_MODEL_DISCOVERY": "1",
                     "CLAUDE_CODE_OAUTH_TOKEN": "account-login",
                     "CLAUDE_CONFIG_DIR": "/keep-profile", "API_TIMEOUT_MS": "900000"}
        kept = ("CLAUDE_CODE_OAUTH_TOKEN", "CLAUDE_CONFIG_DIR", "API_TIMEOUT_MS")
        with patch.dict(os.environ, inherited, clear=True):
            env = cli.account_environment(SETTINGS)
            self.assertTrue(all(key not in env for key in inherited if key not in kept))
            self.assertEqual(env["CLAUDE_CODE_OAUTH_TOKEN"], "account-login")
            self.assertEqual(env["CLAUDE_CONFIG_DIR"], "/keep-profile")
            self.assertEqual(env["API_TIMEOUT_MS"], "900000")
            self.assertNotIn(TOKEN, json.dumps(env))
            self.assertEqual(cli.account_environment({"cli_config_dir": "/explicit-profile"})["CLAUDE_CONFIG_DIR"], "/explicit-profile")
            self.assertEqual(dict(os.environ), inherited)
            for value in (None, "", 123, "bad\npath"):
                with self.assertRaises(ValueError):
                    cli.account_environment({"cli_config_dir": value})

    def test_non_claude_models_keep_subagents_on_the_gateway_model(self):
        with patch.dict(os.environ, {}, clear=True):
            for args in (["--model", "gpt-5.6-terra"], ["--model=gpt-5.6-terra", "prompt"]):
                env = cli.account_environment(SETTINGS, args)
                self.assertEqual(env["CLAUDE_CODE_SUBAGENT_MODEL"], "gpt-5.6-terra")
                self.assertEqual(env["ENABLE_TOOL_SEARCH"], "false")
            for args in ([], ["--model", "claude-opus-5-5"], ["--model", "opus"], ["--model", "sonnet[1m]"],
                         ["--", "--model", "gpt-5.6-terra"]):
                self.assertNotIn("CLAUDE_CODE_SUBAGENT_MODEL", cli.account_environment(SETTINGS, args))

    def test_git_skips_the_chat_proxy_and_keeps_existing_git_config(self):
        env = {"GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "user.name", "GIT_CONFIG_VALUE_0": "Test"}
        cli.use_chat_proxy(env, "http://rc:secret@127.0.0.1:9", "/test/api.pem")
        self.assertEqual(env["HTTPS_PROXY"], "http://rc:secret@127.0.0.1:9")
        self.assertEqual((env["GIT_CONFIG_COUNT"], env["GIT_CONFIG_KEY_1"], env["GIT_CONFIG_VALUE_1"]),
                         ("2", "http.proxy", ""))
        self.assertEqual(env["GIT_CONFIG_KEY_0"], "user.name")
        git = shutil.which("git")
        if git:
            seen = subprocess.run([git, "config", "--get-regexp", "^(http\\.proxy|user\\.name)$"],
                                  env={"PATH": os.environ.get("PATH", ""), "HOME": tempfile.gettempdir(),
                                       "GIT_CONFIG_NOSYSTEM": "1", **env},
                                  capture_output=True, text=True, check=True).stdout.splitlines()
            self.assertIn("user.name Test", seen)
            self.assertIn("http.proxy ", [line if " " in line else line + " " for line in seen])

    def test_proxy_run_keeps_credentials_out_of_argv(self):
        with tempfile.TemporaryDirectory() as folder, patch.object(cli.shutil, "which", return_value="/test/claude"), patch.object(cli.config, "load_config", return_value=SETTINGS), patch.object(cli.config.socket, "create_connection"), patch.object(cli.os, "chdir") as chdir, patch.object(cli, "run_via_proxy", return_value=3) as run:
            args = ["--print", "literal prompt", "--", "-C", "untouched"]
            self.assertEqual(cli.main(["-C", folder, *args]), 3)
            chdir.assert_called_once_with(Path(folder))
            argv, env, gateway = run.call_args.args
            self.assertEqual(argv, ["/test/claude", *args])
            self.assertNotIn(TOKEN, repr(argv))
            self.assertNotIn(TOKEN, json.dumps(env))
            self.assertNotIn("ANTHROPIC_BASE_URL", env)
            self.assertEqual(gateway.token, TOKEN)

    def test_fail_closed_and_sanitized_error(self):
        with patch.object(cli.shutil, "which", return_value="/test/claude"), patch.object(cli.config, "load_config", return_value=SETTINGS), patch.object(cli.config.socket, "create_connection", side_effect=OSError(TOKEN)), patch.object(cli, "run_via_proxy") as run, patch("sys.stderr", new_callable=io.StringIO) as stderr:
            self.assertEqual(cli.main([]), 1)
            run.assert_not_called()
            self.assertNotIn(TOKEN, stderr.getvalue())
        with patch.object(cli.shutil, "which", return_value=None), patch.object(cli.config, "load_config") as load, patch("sys.stderr", new_callable=io.StringIO):
            self.assertEqual(cli.main([]), 1)
            load.assert_not_called()

    @unittest.skipUnless(shutil.which("node") and shutil.which("openssl"), "needs Node.js and OpenSSL")
    def test_rc_proxy_requires_auth_and_does_not_retry_inference_directly(self):
        with http.server.HTTPServer(("127.0.0.1", 0), http.server.BaseHTTPRequestHandler) as gw:
            gateway = cli.config.Gateway(f"http://127.0.0.1:{gw.server_port}/", TOKEN)
        # Gateway is down after selection.
        with cli.chat_proxy(gateway) as (process, address, cert):
            url = urlsplit(address)
            context = ssl.create_default_context(cafile=str(cert))
            for authorized in (False, True):
                conn = http.client.HTTPSConnection(url.hostname, url.port, context=context, timeout=5)
                auth = base64.b64encode(f"{url.username}:{url.password}".encode()).decode()
                headers = {"Proxy-Authorization": "Basic " + auth} if authorized else {}
                conn.set_tunnel("api.anthropic.com", 443, headers)
                if not authorized:
                    with self.assertRaisesRegex(OSError, "407"):
                        conn.connect()
                else:
                    conn.request("POST", "/v1/messages", b"{}")
                    self.assertEqual(conn.getresponse().status, 502)
                conn.close()
        self.assertFalse(cert.exists())
        self.assertIsNotNone(process.poll())

    @unittest.skipUnless(shutil.which("node") and shutil.which("openssl"), "needs Node.js and OpenSSL")
    def test_rc_account_starts_server_in_requested_folder(self):
        requests = []

        class Gateway(http.server.BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                requests.append((self.path, self.headers, self.rfile.read(int(self.headers["Content-Length"]))))
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.end_headers()
                self.wfile.write(b"data: hello\n\n")

        with tempfile.TemporaryDirectory() as folder, http.server.ThreadingHTTPServer(("127.0.0.1", 0), Gateway) as gw:
            threading.Thread(target=gw.serve_forever, daemon=True).start()
            self.addCleanup(gw.shutdown)
            home = Path(folder).resolve()
            project = home / "my project"
            project.mkdir()
            profile = home / ".claude-work"
            profile.mkdir()
            (profile / ".credentials.json").write_text("{}")
            # Any profile claude-rc --list knows, not only wv and bts: a hyphenated folder name too.
            hyphenated = home / ".claude-wv-2"
            hyphenated.mkdir()
            (hyphenated / ".credentials.json").write_text("{}")
            settings = {**SETTINGS, "profiles": {"client": str(profile)},
                        "gateway_urls": [f"http://127.0.0.1:{gw.server_port}/chat"]}
            (home / "config.json").write_text(json.dumps(settings))
            fake = home / "claude"
            fake.write_text('''#!/usr/bin/env python3
import base64, http.client, os, ssl, sys, urllib.parse
assert not any(os.getenv(k) for k in ("ANTHROPIC_BASE_URL", "ANTHROPIC_AUTH_TOKEN",
                                       "MULTI_CLAUDE_GATEWAY_TOKEN", "CLAUDE_CODE_OAUTH_TOKEN"))
print(os.getcwd(), os.environ["CLAUDE_CONFIG_DIR"], *sys.argv[1:], sep="\\n")
url = urllib.parse.urlsplit(os.environ["HTTPS_PROXY"])
context = ssl.create_default_context(cafile=os.environ["NODE_EXTRA_CA_CERTS"])
proxy = http.client.HTTPSConnection(url.hostname, url.port, context=context, timeout=5)
auth = base64.b64encode((url.username + ":" + url.password).encode()).decode()
proxy.set_tunnel("api.anthropic.com", 443, {"Proxy-Authorization": "Basic " + auth})
proxy.request("POST", "/v1/messages?beta=true", b"{}", {
    "Authorization": "Bearer account", "X-Api-Key": "account", "Cookie": "private",
    "Anthropic-Version": "2023-06-01", "X-Device": "private",
})
reply = proxy.getresponse()
assert reply.status == 200 and reply.read() == b"data: hello\\n\\n"
''')
            fake.chmod(0o700)
            env = {"HOME": str(home), "PATH": f"{home}:{Path(sys.executable).parent}:{os.environ['PATH']}",
                   "CLAUDE_CONFIG_DIR": "/wrong", "ANTHROPIC_BASE_URL": "https://gw.example",
                   "NO_PROXY": "*", "CLAUDE_CODE_OAUTH_TOKEN": "wrong",
                   "ANTHROPIC_AUTH_TOKEN": TOKEN, "MULTI_CLAUDE_CONFIG": str(home / "config.json")}
            for args, account in ((["-C", project.name, "--rc=work"], profile),
                                  (["--config", "config.json", project.name, "--rc=client"], profile),
                                  ([project.name, "--rc=wv-2"], hyphenated)):
                with self.subTest(args=args):
                    result = subprocess.run([ROOT / "start-cc.sh", *args, "--name", "Project server"],
                                            env=env, cwd=home, capture_output=True, text=True, timeout=20)
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertEqual(result.stdout.splitlines(),
                                     [str(project), str(account), "remote-control", "--name", "Project server"])
                    self.assertNotIn(TOKEN, result.stderr)
                    path, headers, body = requests.pop()
                    self.assertEqual((path, body), ("/chat/v1/messages?beta=true", b"{}"))
                    self.assertEqual(headers["Authorization"], "Bearer " + TOKEN)
                    self.assertEqual(headers["Anthropic-Version"], "2023-06-01")
                    for key in ("X-Api-Key", "Cookie", "X-Device", "Proxy-Authorization"):
                        self.assertNotIn(key, headers)
            for args in (["--rc="], ["--rc=--list"], ["--rc=unknown"], ["--config", "missing.json", "--rc=work"]):
                with self.subTest(args=args):
                    result = subprocess.run([ROOT / "start-cc.sh", *args], env=env, cwd=home,
                                            capture_output=True, text=True, timeout=20)
                    self.assertEqual(result.returncode, 1)
                    self.assertEqual(result.stdout, "")
            (home / "config.json").unlink()
            result = subprocess.run([ROOT / "start-cc.sh", "--rc=work"], env=env, cwd=home,
                                    capture_output=True, text=True, timeout=20)
            self.assertEqual(result.returncode, 1)
            self.assertEqual(result.stdout, "")
            self.assertFalse(requests)

    def test_arguments_including_remote_control_are_forwarded_unchanged(self):
        # The base URL stays first-party, so Remote Control works on the default account too.
        cases = (["--rc"], ["--verbose", "--rc=session"], ["--remote-control"], ["rc"], ["remote-control"],
                 ["--model", "test-model", "--verbose", "rc"], ["-p", "--rc=work"],
                 ["-p", "rc"], ["--print", "remote-control"], ["--model=rc", "prompt"],
                 ["--resume", "rc"], ["--verbose", "--", "rc"], ["mcp", "list", "remote-control"],
                 ["--system-prompt", "--rc=work"], ["--", "--rc=work"], ["--unrecognized-option", "rc"])
        gateway = cli.config.Gateway(SETTINGS["gateway_urls"][0], TOKEN)
        with patch.object(cli.shutil, "which", return_value="/test/claude"), \
                patch.object(cli.config, "load_config", return_value=SETTINGS), \
                patch.object(cli.config, "select_gateway", return_value=gateway), \
                patch.object(cli, "run_via_proxy", return_value=0) as run:
            for args in cases:
                with self.subTest(args=args):
                    original = args.copy()
                    run.reset_mock()
                    cli.main(args)
                    run.assert_called_once()
                    self.assertEqual(run.call_args.args[0], ["/test/claude", *original])
                    self.assertEqual(args, original)

    @unittest.skipUnless(shutil.which("node") and shutil.which("openssl"), "needs Node.js and OpenSSL")
    def test_plain_session_sends_only_chat_to_the_gateway(self):
        requests = []

        class Gateway(http.server.BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                requests.append((self.path, self.headers))
                self.rfile.read(int(self.headers["Content-Length"]))
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b"ok")

        with tempfile.TemporaryDirectory() as folder, http.server.ThreadingHTTPServer(("127.0.0.1", 0), Gateway) as gw:
            threading.Thread(target=gw.serve_forever, daemon=True).start()
            self.addCleanup(gw.shutdown)
            home = Path(folder).resolve()
            (home / "config.json").write_text(json.dumps({**SETTINGS, "gateway_urls": [f"http://127.0.0.1:{gw.server_port}/"]}))
            fake = home / "claude"
            fake.write_text('''#!/usr/bin/env python3
import base64, http.client, os, ssl, sys, urllib.parse
assert not any(os.getenv(k) for k in ("ANTHROPIC_BASE_URL", "ANTHROPIC_AUTH_TOKEN", "MULTI_CLAUDE_GATEWAY_TOKEN"))
assert os.environ["CLAUDE_CODE_GZIP_REQUEST_BODIES"] == "0"
url = urllib.parse.urlsplit(os.environ["HTTPS_PROXY"])
context = ssl.create_default_context(cafile=os.environ["NODE_EXTRA_CA_CERTS"])
proxy = http.client.HTTPSConnection(url.hostname, url.port, context=context, timeout=5)
auth = base64.b64encode((url.username + ":" + url.password).encode()).decode()
proxy.set_tunnel("api.anthropic.com", 443, {"Proxy-Authorization": "Basic " + auth})
proxy.request("POST", "/v1/messages", b"{}", {"Authorization": "Bearer account"})
assert proxy.getresponse().read() == b"ok"
print(*sys.argv[1:])
sys.exit(5)
''')
            fake.chmod(0o700)
            env = {"HOME": str(home), "PATH": f"{home}:{Path(sys.executable).parent}:{os.environ['PATH']}",
                   "ANTHROPIC_BASE_URL": "https://gw.example", "ANTHROPIC_AUTH_TOKEN": "inherited",
                   "MULTI_CLAUDE_CONFIG": str(home / "config.json")}
            result = subprocess.run([ROOT / "start-cc.sh", "-p", "hello", "rc"], env=env, cwd=home,
                                    capture_output=True, text=True, timeout=20)
            self.assertEqual(result.returncode, 5, result.stderr)
            self.assertEqual(result.stdout, "-p hello rc\n")
            self.assertNotIn(TOKEN, result.stderr)
            path, headers = requests.pop()
            self.assertEqual((path, headers["Authorization"]), ("/v1/messages", "Bearer " + TOKEN))
