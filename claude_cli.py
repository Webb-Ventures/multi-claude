"""Launch Claude through the gateway or explicitly start Remote Control for a profile."""

from contextlib import contextmanager
import importlib.util
import json
import os
from pathlib import Path
import select
import shutil
import signal
import subprocess
import sys
import tempfile

# -I intentionally excludes this directory from sys.path; load only our sibling helper.
_spec = importlib.util.spec_from_file_location("multi_claude_config", Path(__file__).with_name("multi_claude_config.py"))
config = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = config
_spec.loader.exec_module(config)

SUBCOMMANDS = set("agents auth auto-mode config doctor gateway help import install mcp plugin plugins project remote-control rc setup-token status ultrareview update upgrade".split())

# Remote Control detection is shared with claude_code_proxy.py.
_rc_spec = importlib.util.spec_from_file_location("multi_claude_rc", Path(__file__).with_name("multi_claude_rc.py"))
_rc = importlib.util.module_from_spec(_rc_spec)
_rc_spec.loader.exec_module(_rc)
requests_remote_control = _rc.requests_remote_control


def parse_args(argv):
    """Consume wrapper options only before the first Claude argument; retain its argv."""
    args, directory, path = list(argv), None, None
    while args:
        arg = args[0]
        if arg in ("--dir", "-C", "--config"):
            if len(args) < 2 or not args[1]:
                raise ValueError("Wrapper option requires a value.")
            if arg == "--config":
                path = args[1]
            else:
                directory = args[1]
            del args[:2]
        elif arg.startswith("--dir="):
            directory = arg[len("--dir="):]
            if not directory:
                raise ValueError("--dir requires an existing directory.")
            del args[0]
        elif (directory is None and not arg.startswith("-") and arg not in SUBCOMMANDS
              and Path(arg).expanduser().is_dir()):
            directory = args.pop(0)
        else:
            break
    if directory is not None and not Path(directory).expanduser().is_dir():
        raise ValueError("Requested working directory does not exist.")
    return path, directory, args


def gateway_environment(gateway, settings):
    env = os.environ.copy()
    for key in ("ANTHROPIC_API_KEY", "ANTHROPIC_OAUTH_TOKEN", "ANTHROPIC_PROFILE",
                "ANTHROPIC_CUSTOM_HEADERS", "CLAUDE_CODE_OAUTH_TOKEN",
                "CLAUDE_CODE_OAUTH_TOKEN_FILE_DESCRIPTOR", "CLAUDE_CODE_API_KEY_FILE_DESCRIPTOR",
                "CLAUDE_CODE_USE_BEDROCK", "CLAUDE_CODE_USE_VERTEX", "CLAUDE_CODE_USE_FOUNDRY",
                "CLAUDE_CODE_USE_AWS", "CLAUDE_CODE_USE_CLAUDE_PLATFORM_AWS"):
        env.pop(key, None)
    env.update(ANTHROPIC_BASE_URL=gateway.url, ANTHROPIC_AUTH_TOKEN=gateway.token)
    exclusions = []
    for value in (env.get("NO_PROXY", ""), env.get("no_proxy", ""), gateway.parsed.hostname):
        for host in value.split(","):
            if host.strip() and host.strip() not in exclusions:
                exclusions.append(host.strip())
    env["NO_PROXY"] = env["no_proxy"] = ",".join(exclusions)
    if "cli_config_dir" in settings:
        directory = settings["cli_config_dir"]
        if not isinstance(directory, str) or not directory.strip() or any(ord(c) < 32 for c in directory):
            raise ValueError("cli_config_dir must be a nonempty directory path.")
        env["CLAUDE_CONFIG_DIR"] = str(Path(directory).expanduser().absolute())
    for key, value in (("API_TIMEOUT_MS", "600000"), ("MCP_TIMEOUT", "30000"),
                       ("MCP_TOOL_TIMEOUT", "600000"), ("BASH_MAX_TIMEOUT_MS", "600000")):
        env.setdefault(key, value)
    return env


@contextmanager
def chat_proxy(gateway):
    """Give the proxy its credentials over a pipe. Only Claude receives its private address."""
    tools = {"PATH": os.environ.get("PATH", os.defpath)}
    with tempfile.TemporaryDirectory(prefix="multi-claude-rc-") as folder:
        cert, key = Path(folder) / "api.pem", Path(folder) / "key.pem"
        # A single-host leaf trusted only by this launch. Never install a CA.
        result = subprocess.run([
            "openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "30",
            "-subj", "/CN=api.anthropic.com", "-addext", "subjectAltName=DNS:api.anthropic.com",
            "-addext", "basicConstraints=critical,CA:FALSE", "-keyout", key, "-out", cert,
        ], env=tools, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        if result.returncode:
            raise ValueError("Cannot create a temporary TLS certificate.")
        payload = {"gateway": {"url": gateway.url, "token": gateway.token},
                   "cert": cert.read_text(), "key": key.read_text()}
        key.unlink()
        with subprocess.Popen(["node", Path(__file__).with_name("rc_gateway.cjs")],
                              stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                              start_new_session=True, text=True, env=tools) as proxy:
            try:
                proxy.stdin.write(json.dumps(payload) + "\n")
                proxy.stdin.flush()
                if not select.select([proxy.stdout], [], [], 10)[0]:
                    raise ValueError("Proxy startup timed out.")
                address = proxy.stdout.readline().strip()
                if not address:
                    raise ValueError("Proxy startup failed.")
                yield proxy, address, cert
            finally:
                proxy.terminate()


def run_gateway_rc(argv, env, settings):
    """Keep the selected profile on the RC server and route its chat over a private proxy."""
    if not settings.get("gateway_urls"):
        raise ValueError("Remote Control requires a gateway.")
    if settings.get("remote_control", {}).get("forward_proxy_url"):
        print("multi-claude: --rc=<account> cannot chain remote_control.forward_proxy_url.", file=sys.stderr)
        return 1
    gateway = config.select_gateway([config.Gateway(url, settings["gateway_token"])
                                     for url in settings["gateway_urls"]])
    for name in list(env):
        if name.startswith("MULTI_CLAUDE_GATEWAY") or name in (
            "ANTHROPIC_OAUTH_TOKEN", "ANTHROPIC_PROFILE", "CLAUDE_CODE_OAUTH_TOKEN_FILE_DESCRIPTOR",
            "CLAUDE_CODE_API_KEY_FILE_DESCRIPTOR", "ANTHROPIC_UNIX_SOCKET",
        ):
            env.pop(name)
    with chat_proxy(gateway) as (proxy, address, cert):
        env["HTTPS_PROXY"] = env["https_proxy"] = address
        env["NO_PROXY"] = env["no_proxy"] = "localhost,127.0.0.1,::1"
        env["NODE_EXTRA_CA_CERTS"] = str(cert)
        # First-party Claude may gzip requests that an Anthropic-compatible gateway expects as JSON.
        env["CLAUDE_CODE_GZIP_REQUEST_BODIES"] = "0"
        print("multi-claude: chat via the configured gateway, Remote Control via Claude.", file=sys.stderr)
        with subprocess.Popen(argv, env=env) as server:
            def forward(signum, frame):
                server.send_signal(signum)

            handlers = {sig: signal.signal(sig, forward) for sig in (signal.SIGHUP, signal.SIGTERM)}
            try:
                while proxy.poll() is None:
                    try:
                        return server.wait(timeout=1)
                    except subprocess.TimeoutExpired:
                        continue
                    except KeyboardInterrupt:
                        # The terminal sends Ctrl+C to Claude as well.
                        continue
                print("multi-claude: chat proxy stopped. Stopping Remote Control.", file=sys.stderr)
                server.terminate()
                return 1
            finally:
                for sig, handler in handlers.items():
                    signal.signal(sig, handler)


def launch_remote_control(profile, options, path, directory):
    # Delegate to claude-rc without allowing a profile to act as a wrapper option.
    if not profile or profile.startswith("-"):
        print("multi-claude: use --rc=<account> (for example, --rc=default).", file=sys.stderr)
        return 1
    spec = importlib.util.spec_from_file_location("claude_code_proxy", Path(__file__).with_name("claude_code_proxy.py"))
    proxy = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(proxy)
    if path is not None and not Path(path).expanduser().is_file():
        print("multi-claude: --config requires an existing file.", file=sys.stderr)
        return 1
    try:
        return proxy.rc_command([profile, *options], source=path, directory=directory, run=run_gateway_rc)
    except (OSError, ValueError):
        print("multi-claude: Remote Control launch refused. Check the account with claude-rc --list, "
              "gateway configuration and reachability, Claude, Node.js and OpenSSL.",
              file=sys.stderr)
        return 1


def main(argv=None):
    try:
        path, directory, args = parse_args(sys.argv[1:] if argv is None else argv)
        if args and args[0].startswith("--rc="):
            return launch_remote_control(args[0][len("--rc="):], args[1:], path, directory)
        if requests_remote_control(args):
            print("multi-claude: gateway routing disables RC. Use --rc=<account> before Claude options "
                  "to start Remote Control on that subscription.", file=sys.stderr)
            return 1
        executable = shutil.which("claude")
        if executable is None:
            raise ValueError("Claude CLI was not found on PATH.")
        executable = os.path.abspath(executable)
        settings = config.load_config(path)
        gateway = config.select_gateway([config.Gateway(url, settings["gateway_token"]) for url in settings["gateway_urls"]])
        env = gateway_environment(gateway, settings)
        if directory is not None:
            os.chdir(Path(directory).expanduser())
        os.execvpe(executable, [executable, *args], env)
    except (OSError, ValueError):
        # Never print external exceptions: paths, socket errors, and argv can contain secrets.
        print("multi-claude: launch refused; check configuration, gateway reachability, directory, and Claude installation.", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
