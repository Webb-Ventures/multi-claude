import dataclasses
import importlib.util
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import MagicMock, call, patch

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("multi_claude_config", ROOT / "multi_claude_config.py")
cfg = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = cfg
spec.loader.exec_module(cfg)
TOKEN = "unit-test-credential-not-real"


class ConfigTests(unittest.TestCase):
    def setUp(self):
        self.env = patch.dict(os.environ, {}, clear=True)
        self.env.start()
        self.addCleanup(self.env.stop)
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / "config.json"

    def write(self, data):
        self.path.write_text(json.dumps(data))
        return self.path

    def test_gateway_and_redaction(self):
        for url, port in (("https://gateway.invalid/base", 443), ("http://localhost:8317", 8317),
                          ("http://[::1]", 80), ("http://127.0.0.2", 80), ("http://node.ts.net", 80)):
            gateway = cfg.Gateway(url, TOKEN)
            self.assertEqual((gateway.url, gateway.port), (url + "/", port))
            self.assertEqual(gateway.parsed.scheme, url.split(":")[0])
            self.assertNotIn(TOKEN, repr(gateway))
            with self.assertRaises(dataclasses.FrozenInstanceError):
                gateway.url = "https://other.invalid/"

    def test_reject_urls_without_disclosing_credentials(self):
        for url in (f"https://user:{TOKEN}@gateway.invalid", f"https://gateway.invalid/?{TOKEN}",
                    "http://public.invalid", "http://ts.net", "http://node.ts.net.evil.invalid",
                    "https://host/#", "https://host/?", "https://host/\n", "https://host:99999",
                    "https://host:0", "https://host:", "https://host\\evil", "file:///tmp/a", None):
            with self.subTest(url=url), self.assertRaises(ValueError) as error:
                cfg.Gateway(url, TOKEN)
            self.assertNotIn(TOKEN, str(error.exception))

    def test_loading_overrides_and_default_precedence(self):
        self.write({"gateway_urls": ["https://first.invalid", "https://second.invalid"], "gateway_token": TOKEN})
        self.assertEqual(len(cfg.load_gateways(self.path)), 2)
        with patch.object(Path, "is_file", return_value=True):
            self.assertEqual(cfg.default_config_path(), ROOT / "config.local.json")
        with patch.object(Path, "is_file", return_value=False):
            self.assertEqual(cfg.default_config_path(), Path.home() / ".config/multi-claude/config.json")
        os.environ.update(MULTI_CLAUDE_CONFIG=str(self.path), MULTI_CLAUDE_GATEWAY_URL="http://localhost:8317", MULTI_CLAUDE_GATEWAY_TOKEN="env-test-credential")
        self.assertEqual(cfg.default_config_path(), self.path)
        self.assertEqual(cfg.load_gateways()[0], cfg.Gateway("http://localhost:8317/", "env-test-credential"))
        self.path.unlink()
        self.assertEqual(len(cfg.load_gateways()), 1)  # Environment-only configuration.

    def test_malformed_and_placeholder_config(self):
        for data in ([], {}, {"gateway_token": TOKEN, "gateway_urls": "https://host"},
                     {"gateway_token": TOKEN, "gateway_urls": []},
                     *({"gateway_urls": ["http://localhost:8317"], "gateway_token": t}
                       for t in (None, "", "REPLACE_WITH_YOUR_GATEWAY_TOKEN", "placeholder", "a\nb"))):
            with self.subTest(data=data), self.assertRaises(ValueError):
                cfg.load_config(self.write(data))
        self.path.write_text('{"gateway_token": "' + TOKEN)
        with self.assertRaises(ValueError) as error:
            cfg.load_config(self.path)
        self.assertNotIn(TOKEN, str(error.exception))
        self.path.unlink()
        with self.assertRaises(ValueError):
            cfg.load_gateways(self.path)

    def test_token_file_plain_and_keyed(self):
        url = "http://localhost:8317"
        plain = Path(self.temp.name) / "token"
        plain.write_text(TOKEN + "\n")
        self.write({"gateway_urls": [url], "gateway_token_file": str(plain)})
        self.assertEqual(cfg.load_config(self.path)["gateway_token"], TOKEN)
        keyed = Path(self.temp.name) / "secrets.env"
        keyed.write_text(f"# comment\nother=value\nmy_token=first\nexport my_token=\"{TOKEN}\"\n")
        self.write({"gateway_urls": [url], "gateway_token_file": str(keyed), "gateway_token_key": "my_token"})
        self.assertEqual(cfg.load_gateways(self.path)[0].token, TOKEN)
        with patch.dict(os.environ, HOME=self.temp.name):
            self.write({"gateway_urls": [url], "gateway_token_file": "~/token"})
            self.assertEqual(cfg.load_config(self.path)["gateway_token"], TOKEN)

    def test_token_file_environment_precedence(self):
        url = "http://localhost:8317"
        keyed = Path(self.temp.name) / "secrets.env"
        keyed.write_text(f"my_token={TOKEN}\n")
        self.write({"gateway_urls": [url], "gateway_token": "config-test-credential"})
        os.environ.update(MULTI_CLAUDE_GATEWAY_TOKEN_FILE=str(keyed), MULTI_CLAUDE_GATEWAY_TOKEN_KEY="my_token")
        self.assertEqual(cfg.load_config(self.path)["gateway_token"], TOKEN)
        os.environ["MULTI_CLAUDE_GATEWAY_TOKEN"] = "env-test-credential"
        self.assertEqual(cfg.load_config(self.path)["gateway_token"], "env-test-credential")

    def test_token_file_errors_do_not_disclose_contents(self):
        url = "http://localhost:8317"
        keyed = Path(self.temp.name) / "secrets.env"
        keyed.write_text(f"other={TOKEN}\n")
        for data in ({"gateway_token_file": str(keyed), "gateway_token_key": "missing"},
                     {"gateway_token_file": str(Path(self.temp.name) / "absent")},
                     {"gateway_token_file": "relative/token"},
                     {"gateway_token_file": ""},
                     {"gateway_token_file": str(keyed), "gateway_token_key": "bad key"},
                     {"gateway_token_file": str(keyed), "gateway_token": TOKEN},
                     {"gateway_token_key": "other"}):
            with self.subTest(data=data), self.assertRaises(ValueError) as error:
                cfg.load_config(self.write({"gateway_urls": [url], **data}))
            self.assertNotIn(TOKEN, str(error.exception))
        empty = Path(self.temp.name) / "empty"
        empty.write_text("\n")
        with self.assertRaises(ValueError):
            cfg.load_config(self.write({"gateway_urls": [url], "gateway_token_file": str(empty)}))

    def fake_openbao(self, secrets, login="bao-test-login", approle=("role-test", "secret-id-test")):
        """A loopback OpenBao: KV v2 reads with X-Vault-Token, and an AppRole login at auth/approle."""
        import http.server
        import threading
        seen = []

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def reply(self, status, body=None):
                data = json.dumps(body).encode() if body is not None else b""
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                seen.append((self.path, sorted(body)))
                if self.path == "/v1/auth/approle/login" and (body["role_id"], body["secret_id"]) == approle:
                    return self.reply(200, {"auth": {"client_token": "approle-test-login"}})
                self.reply(400, {"errors": ["invalid role or secret ID"]})

            def do_GET(self):
                seen.append((self.path, self.headers.get("X-Vault-Token")))
                if self.headers.get("X-Vault-Token") not in (login, "approle-test-login"):
                    return self.reply(403, {"errors": ["permission denied"]})
                if self.path == "/v1/redirect/data/x":
                    self.send_response(302)
                    self.send_header("Location", "http://127.0.0.1:9/steal")
                    self.end_headers()
                    return
                if self.path == "/v1/secret/data/deleted":
                    return self.reply(200, {"data": {"data": None, "metadata": {"deletion_time": "x"}}})
                value = secrets.get(self.path)
                if value is None:
                    return self.reply(404, {"errors": []})
                self.reply(200, {"data": {"data": value, "metadata": {"version": 1}}})

        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return f"http://127.0.0.1:{server.server_port}", seen

    def test_token_file_last_line_wins_as_when_sourced(self):
        env = Path(self.temp.name) / "secrets.env"
        env.write_text(f"GATEWAY_TOKEN=old\n# >>> block >>>\nGATEWAY_TOKEN={TOKEN}\n")
        self.assertEqual(cfg.read_token_file(str(env), "GATEWAY_TOKEN"), TOKEN)

    def test_token_sources_try_a_file_then_openbao(self):
        url = "http://localhost:8317"
        address, seen = self.fake_openbao({"/v1/secret/data/multi-claude/gateway": {"value": TOKEN}})
        login = Path(self.temp.name) / "vault-token"
        login.write_text("bao-test-login\n")
        secrets = Path(self.temp.name) / "secrets.env"
        openbao = {"openbao": {"address": address, "mount": "secret", "secret": "multi-claude/gateway",
                               "token_file": str(login)}}
        file = {"file": str(secrets), "key": "GATEWAY_TOKEN"}
        # The file has it: OpenBao is never asked.
        secrets.write_text("GATEWAY_TOKEN=file-test-credential\n")
        self.write({"gateway_urls": [url], "gateway_token_sources": [file, openbao]})
        self.assertEqual(cfg.load_config(self.path)["gateway_token"], "file-test-credential")
        self.assertEqual(seen, [])
        # Missing, empty or unreadable: OpenBao supplies it with your own login.
        for text in ("OTHER=1\n", "GATEWAY_TOKEN=\n", None):
            if text is None:
                secrets.unlink()
            else:
                secrets.write_text(text)
            self.assertEqual(cfg.load_config(self.path)["gateway_token"], TOKEN)
        self.assertEqual(seen[-1], ("/v1/secret/data/multi-claude/gateway", "bao-test-login"))
        # OpenBao first; BAO_TOKEN wins over the token file, then VAULT_TOKEN.
        self.write({"gateway_urls": [url], "gateway_token_sources": [openbao, file]})
        with patch.dict(os.environ, BAO_TOKEN="wrong-login"), self.assertRaises(ValueError) as error:
            cfg.load_config(self.path)
        message = str(error.exception)
        self.assertIn("1. OpenBao secret/multi-claude/gateway: OpenBao refused the login", message)
        self.assertIn(f"run: BAO_ADDR={address} bao login", message)
        self.assertIn(f"2. {secrets} (GATEWAY_TOKEN): Cannot read", message)
        self.assertNotIn("wrong-login", message)
        login.unlink()
        with patch.dict(os.environ, VAULT_TOKEN="bao-test-login"):
            self.assertEqual(cfg.load_config(self.path)["gateway_token"], TOKEN)

    def test_openbao_approle_login_and_address_from_the_environment(self):
        address, seen = self.fake_openbao({"/v1/secret/data/gateway": {"value": TOKEN}})
        creds = Path(self.temp.name) / "machine.env"
        creds.write_text("ROLE=role-test\nSECRET_ID=secret-id-test\n")
        approle = {"file": str(creds), "role_id_key": "ROLE", "secret_id_key": "SECRET_ID"}
        spec = {"mount": "secret", "secret": "gateway", "approle": approle}
        # No address in the source: BAO_ADDR supplies it. BAO_TOKEN is ignored when an AppRole is named.
        with patch.dict(os.environ, BAO_ADDR=address, BAO_TOKEN="ignored"):
            self.assertEqual(cfg.read_openbao_secret(spec), TOKEN)
        self.assertEqual(seen, [("/v1/auth/approle/login", ["role_id", "secret_id"]),
                                ("/v1/secret/data/gateway", "approle-test-login")])
        # BAO_ADDR wins over the configured address, as for the bao CLI.
        with patch.dict(os.environ, BAO_ADDR=address):
            self.assertEqual(cfg.read_openbao_secret({**spec, "address": "https://elsewhere.invalid"}), TOKEN)
        creds.write_text("ROLE=role-test\nSECRET_ID=wrong\n")
        with self.assertRaisesRegex(ValueError, r"refused the AppRole login \(HTTP 400\)") as error:
            cfg.read_openbao_secret({**spec, "address": address})
        self.assertNotIn("wrong", str(error.exception))
        for bad, message in (({**approle, "secret_id_key": "MISSING"}, "no AppRole credentials"),
                             ({**approle, "path": "../x"}, "AppRole path must be a plain name"),
                             ({**approle, "extra": 1}, "approle needs file")):
            with self.subTest(approle=bad), self.assertRaisesRegex(ValueError, message):
                cfg.read_openbao_secret({**spec, "address": address, "approle": bad})

    def test_openbao_errors_and_safety(self):
        address, seen = self.fake_openbao({"/v1/secret/data/blank": {"value": " "},
                                           "/v1/secret/data/other_field": {"other": TOKEN}})
        login = Path(self.temp.name) / "vault-token"
        login.write_text("bao-test-login")

        def read(mount, secret, **extra):
            return cfg.read_openbao_secret({"address": address, "mount": mount, "secret": secret,
                                            "token_file": str(login), **extra})

        for (mount, secret), message in {
                ("secret", "missing"): "has no secret secret/missing",
                ("secret", "deleted"): "has no secret secret/deleted",
                ("secret", "blank"): "has no field value",
                ("secret", "other_field"): "has no field value",
                ("redirect", "x"): "OpenBao answered HTTP 302",
                ("secret", "../sys"): "secret must be a plain name",
                ("se cret", "x"): "mount must be a plain name",
                ("sys", "x"): "mount sys is reserved"}.items():
            with self.subTest(mount=mount, secret=secret), self.assertRaises(ValueError) as error:
                read(mount, secret)
            self.assertIn(message, str(error.exception))
            self.assertNotIn(TOKEN, str(error.exception))
            self.assertNotIn("bao-test-login", str(error.exception))
        self.assertEqual(read("secret", "other_field", field="other"), TOKEN)
        self.assertNotIn("/steal", [path for path, _ in seen])
        for bad in ("http://secrets.example", "ftp://x", None):
            with self.subTest(address=bad), self.assertRaisesRegex(ValueError, "OpenBao address"):
                cfg.read_openbao_secret({"address": bad, "mount": "secret", "secret": "x",
                                         "token_file": str(login)})
        with self.assertRaisesRegex(ValueError, "no OpenBao login"):
            read("secret", "x", token_file=str(Path(self.temp.name) / "none"))
        with self.assertRaisesRegex(ValueError, "unknown OpenBao fields: extra"):
            read("secret", "x", extra=1)
        with self.assertRaisesRegex(ValueError, "cannot reach OpenBao at http://127.0.0.1:9"):
            cfg.read_openbao_secret({"address": "http://127.0.0.1:9", "mount": "secret", "secret": "x",
                                     "token_file": str(login)})
        # A proxy in the environment is ignored: OpenBao is always asked directly.
        with patch.dict(os.environ, HTTP_PROXY="http://127.0.0.1:9", http_proxy="http://127.0.0.1:9"):
            address, _ = self.fake_openbao({"/v1/secret/data/t": {"value": TOKEN}})
            self.assertEqual(read("secret", "t"), TOKEN)

    def test_token_sources_config_errors(self):
        url = "http://localhost:8317"
        for data in ({"gateway_token_sources": []}, {"gateway_token_sources": "x"},
                     {"gateway_token_sources": [{"file": "/x", "openbao": {}}]},
                     {"gateway_token_sources": [{"file": "/x", "extra": 1}]},
                     {"gateway_token_sources": [{"openbao": {"mount": "m", "secret": "s"}, "mount": "m"}]},
                     {"gateway_token_sources": [{"openbao": "https://flat.invalid"}]},
                     {"gateway_token_sources": [{}]},
                     {"gateway_token_sources": [{"file": "/x"}], "gateway_token": TOKEN},
                     {"gateway_token_sources": [{"file": "/x"}], "gateway_token_file": "/x"}):
            with self.subTest(data=data), self.assertRaises(ValueError) as error:
                cfg.load_config(self.write({"gateway_urls": [url], **data}))
            self.assertNotIn(TOKEN, str(error.exception))
        # The environment token or token file replaces the sources.
        self.write({"gateway_urls": [url], "gateway_token_sources": [{"file": "/absent"}]})
        with patch.dict(os.environ, MULTI_CLAUDE_GATEWAY_TOKEN="env-test-credential"):
            self.assertEqual(cfg.load_config(self.path)["gateway_token"], "env-test-credential")
        plain = Path(self.temp.name) / "token"
        plain.write_text(TOKEN)
        with patch.dict(os.environ, MULTI_CLAUDE_GATEWAY_TOKEN_FILE=str(plain)):
            self.assertEqual(cfg.load_config(self.path)["gateway_token"], TOKEN)

    def test_tcp_fallback_and_fail_closed(self):
        gateways = [cfg.Gateway("https://first.invalid", TOKEN), cfg.Gateway("https://second.invalid", TOKEN)]
        with patch.object(cfg.socket, "create_connection", side_effect=[OSError(TOKEN), MagicMock()]) as probe:
            self.assertIs(cfg.select_gateway(gateways), gateways[1])
            self.assertEqual(probe.call_args_list, [call(("first.invalid", 443), timeout=3), call(("second.invalid", 443), timeout=3)])
        with patch.object(cfg.socket, "create_connection", side_effect=OSError(TOKEN)):
            for candidates in (gateways, []):
                with self.assertRaisesRegex(ValueError, "No direct fallback") as error:
                    cfg.select_gateway(candidates)
                self.assertNotIn(TOKEN, str(error.exception))
