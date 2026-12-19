"""claude-rc --run: one unattended Claude Code session for a named account, with Remote Control on.

The session runs Claude in print mode with stream-json input and output. Claude ignores
--remote-control in print mode, so Remote Control is turned on with the stream-json
`remote_control` control request instead. The run ends when the prompt's turn ends;
the outcome goes to a result file and the exit code. The README documents the contract.
"""

import argparse
import importlib.util
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import queue
import re
import signal
import subprocess
import sys
import threading
import time


# Exit 2 is argparse's: the invocation was refused and nothing ran.
EXIT_CODES = {"finished": 0, "failed": 1, "usage_limit": 3, "not_signed_in": 4}
RESULT_VERSION = 1
# Options this mode sets itself; passing them to Claude as well would break the protocol or the lane.
RESERVED = ("-p", "--print", "--input-format", "--output-format", "--model", "--remote-control", "--rc",
            "--bg", "--background", "--replay-user-messages", "--sdk-url")
# Set by a running Claude session for its own children. A run started from inside one is a new session on
# its own account: inheriting the parent's identity (its bridge owner, for one) makes the API refuse it.
PARENT_SESSION = re.compile(r"CLAUDECODE|CLAUDE_PID|CLAUDE_CODE_(SESSION_|BRIDGE_|MESSAGING_|CHILD_|WORKER_|REMOTE|"
                            r"ENTRYPOINT|ENVIRONMENT_KIND|EXECPATH|STARTER_)\w*")
# Credentials Claude must never see: multi-claude's gateway settings and other ways to hand Claude an account.
CREDENTIALS = re.compile(r"MULTI_CLAUDE_GATEWAY\w*|ANTHROPIC_OAUTH_TOKEN|ANTHROPIC_PROFILE|ANTHROPIC_UNIX_SOCKET|"
                         r"CLAUDE_CODE_OAUTH_TOKEN_FILE_DESCRIPTOR|CLAUDE_CODE_API_KEY_FILE_DESCRIPTOR")
CONTROL_TIMEOUT = 60
EXIT_GRACE = 30
SIGNED_OUT = re.compile(r"not logged in|/login|claude auth login|login expired|session expired|"
                        r"sign-in was not accepted|invalid api key|oauth token has expired", re.I)
# The `error` Claude puts on an assistant message an API error produced.
ACCOUNT_ERRORS = {"authentication_failed", "oauth_org_not_allowed", "billing_error"}
LIMIT_ERRORS = {"rate_limit"}
LIMITED = re.compile(r"hit your (usage |monthly spend )?limit|usage limit|out of usage credits|"
                     r"spend limit|rate limit", re.I)


def iso(moment):
    return moment.astimezone(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def parse(argv):
    parser = argparse.ArgumentParser(
        prog="claude-rc --run", allow_abbrev=False,
        description="Run one Claude Code session for PROFILE from a prompt file, with Remote Control on, "
                    "and write its outcome to a result file. Exit codes: 0 finished, 1 failed, "
                    "2 invalid invocation (nothing ran), 3 usage limit reached, 4 not signed in.")
    parser.add_argument("profile", help='account: "default" (~/.claude), NAME (~/.claude-NAME) or a configured profile')
    parser.add_argument("--prompt-file", required=True, type=Path, help="UTF-8 file holding the prompt")
    parser.add_argument("--result", required=True, type=Path, help="JSON result file to write (replaced atomically)")
    parser.add_argument("--dir", "-C", dest="directory", type=Path, help="working directory (default: current)")
    parser.add_argument("--model", help="run on the gateway lane with this model; without it, the account's "
                                        "subscription serves inference")
    parser.add_argument("--config", type=Path, help="multi-claude config file (default: the usual lookup)")
    parser.epilog = "Claude options go after --, for example: -- --permission-mode auto --max-turns 50"
    argv = list(argv)
    split = argv.index("--") if "--" in argv else len(argv)
    args = parser.parse_args(argv[:split])
    args.claude_args = argv[split + 1:]
    for option in args.claude_args:
        if option.split("=", 1)[0] in RESERVED:
            parser.error(f"{option.split('=', 1)[0]} is set by the run mode; it cannot be passed to Claude")
    if args.model is not None and (not args.model or args.model.startswith("-")):
        parser.error("--model needs a model name")
    if not args.prompt_file.expanduser().is_file():
        parser.error("--prompt-file must be an existing file")
    try:
        args.prompt = args.prompt_file.expanduser().read_text(encoding="utf-8")
    except (OSError, UnicodeError):
        parser.error("--prompt-file must be readable UTF-8 text")
    if not args.prompt.strip():
        parser.error("--prompt-file is empty")
    args.result = args.result.expanduser().absolute()
    if not args.result.parent.is_dir() or not os.access(args.result.parent, os.W_OK | os.X_OK):
        parser.error("--result must be in an existing folder you can write to")
    if args.result.is_dir():
        parser.error("--result names a folder; give a file path")
    args.directory = (args.directory or Path.cwd()).expanduser().absolute()
    if not args.directory.is_dir():
        parser.error("--dir must be an existing folder")
    return args, parser


def write_result(path, result):
    temporary = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    with open(temporary, "w", encoding="utf-8") as file:
        file.write(json.dumps(result, indent=2) + "\n")
        file.flush()
        os.fsync(file.fileno())
    os.replace(temporary, path)


def classify(outcome):
    """The run's status from what Claude reported. Only a failed turn is ever classified as a limit or sign-in."""
    final = outcome.get("final")
    if final is not None and not final.get("is_error") and final.get("subtype") == "success":
        return "finished"
    errors = (final or {}).get("errors")
    text = " ".join(str(part) for part in ((final or {}).get("result"), *(errors if isinstance(errors, list) else []))
                    if part)
    status = (final or {}).get("api_error_status")
    api_error = outcome.get("api_error")
    if status == 401 or api_error in ACCOUNT_ERRORS or SIGNED_OUT.search(text):
        return "not_signed_in"
    if outcome.get("limit_rejected") or status == 429 or api_error in LIMIT_ERRORS or LIMITED.search(text):
        return "usage_limit"
    return "failed"


class Session:
    """One Claude print-mode process spoken to in stream-json."""

    def __init__(self, argv, env, cwd, output):
        self.output = output
        self.process = subprocess.Popen(argv, env=env, cwd=cwd, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                        text=True, encoding="utf-8", errors="replace", bufsize=1)
        self.lines = queue.Queue()
        threading.Thread(target=self._read, daemon=True).start()

    def _read(self):
        for line in self.process.stdout:
            self.lines.put(line)
        self.lines.put(None)

    def echo(self, line):
        if self.output is None:
            return
        try:
            self.output.write(line)
            self.output.flush()
        except (OSError, ValueError):
            # Nobody is reading stdout any more; the run carries on. Point it at /dev/null so Python's final
            # flush of what is still buffered cannot fail and change the exit code.
            try:
                os.dup2(os.open(os.devnull, os.O_WRONLY), self.output.fileno())
            except (OSError, ValueError, AttributeError):
                pass
            self.output = None

    def send(self, message):
        try:
            self.process.stdin.write(json.dumps(message) + "\n")
            self.process.stdin.flush()
            return True
        except (OSError, ValueError):
            return False

    def next(self, timeout):
        """The next parsed message, {} for a line that is not JSON, or None once stdout closed."""
        try:
            line = self.lines.get(timeout=timeout)
        except queue.Empty:
            return {}
        if line is None:
            return None
        self.echo(line)
        try:
            message = json.loads(line)
        except ValueError:
            return {}
        return message if isinstance(message, dict) else {}

    def close(self):
        """Close Claude's input so it exits, then pass on what it still printed."""
        try:
            self.process.stdin.close()
        except OSError:
            pass
        try:
            code = self.process.wait(timeout=EXIT_GRACE)
        except subprocess.TimeoutExpired:
            self.process.terminate()
            try:
                code = self.process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                self.process.kill()
                code = self.process.wait()
        # A child Claude started may still hold stdout open, so wait only briefly for the rest.
        deadline = time.monotonic() + 5
        try:
            while (line := self.lines.get(timeout=max(0.1, deadline - time.monotonic()))) is not None:
                self.echo(line)
                if time.monotonic() > deadline:
                    break
        except queue.Empty:
            pass
        return code


def drive(session, prompt, outcome, stopped, alive=lambda: True):
    """Turn Remote Control on, send the prompt and follow the session until its turn's result."""
    pending = {"multi-claude-initialize": "initialize", "multi-claude-remote-control": "remote_control"}
    session.send({"type": "control_request", "request_id": "multi-claude-initialize",
                  "request": {"subtype": "initialize"}})
    session.send({"type": "control_request", "request_id": "multi-claude-remote-control",
                  "request": {"subtype": "remote_control", "enabled": True}})
    prompted = False
    deadline = time.monotonic() + CONTROL_TIMEOUT
    while True:
        if stopped():
            outcome["error"] = f"stopped by {stopped()}"
            return
        if not alive():
            outcome["error"] = "the gateway proxy stopped"
            return
        if not prompted and (not pending or time.monotonic() > deadline):
            if pending:
                outcome["rc_error"] = "Claude did not answer the Remote Control request in time"
            prompted = session.send({"type": "user", "parent_tool_use_id": None,
                                     "message": {"role": "user", "content": [{"type": "text", "text": prompt}]}})
            if not prompted:
                outcome["error"] = "Claude closed its input before the prompt was sent"
                return
        message = session.next(timeout=1)
        if message is None:
            outcome["error"] = f"stopped by {stopped()}" if stopped() else "Claude exited before the run finished"
            return
        kind = message.get("type")
        if isinstance(message.get("session_id"), str) and not outcome.get("session_id"):
            outcome["session_id"] = message["session_id"]
        if kind == "assistant":
            # The latest reply decides: an error Claude retried past does not count against the turn.
            outcome["api_error"] = message.get("error") if isinstance(message.get("error"), str) else None
        if kind == "system" and message.get("subtype") == "init":
            outcome["model"] = message.get("model") if isinstance(message.get("model"), str) else None
        elif kind == "rate_limit_event":
            info = mapping(message.get("rate_limit_info"))
            outcome["limit_rejected"] = info.get("status") == "rejected"
            if outcome["limit_rejected"]:
                outcome["resets_at"] = info.get("resetsAt")
        elif kind == "control_response":
            response = mapping(message.get("response"))
            request_id = response.get("request_id")
            name = pending.pop(request_id, None) if isinstance(request_id, str) else None
            if name == "remote_control":
                if response.get("subtype") == "success":
                    url = mapping(response.get("response")).get("session_url")
                    outcome["rc_url"] = url if isinstance(url, str) else None
                    outcome.pop("rc_error", None)
                else:
                    error = response.get("error")
                    outcome["rc_error"] = error if isinstance(error, str) and error else "Remote Control was refused"
        elif kind == "control_request":
            # This mode answers no tool permission or hook callbacks; refusing keeps Claude from waiting forever.
            session.send({"type": "control_response", "response": {
                "subtype": "error", "request_id": message.get("request_id"),
                "error": "claude-rc --run does not answer control requests"}})
        elif kind == "result" and prompted:
            if not isinstance(message.get("errors", []), list):
                message["errors"] = [message["errors"]]
            outcome["final"] = message
            return


def mapping(value):
    return value if isinstance(value, dict) else {}


def resets_at(value):
    """ISO 8601 from the epoch seconds (or milliseconds) Claude reports; None for anything else."""
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        try:
            return iso(datetime.fromtimestamp(value / 1000 if value > 1e11 else value, timezone.utc))
        except (OverflowError, OSError, ValueError):
            return None
    return value if isinstance(value, str) else None


def main(argv, proxy, output=None):
    """Run claude-rc --run. ``proxy`` is the claude_code_proxy module, which owns profiles and environments."""
    output = output or sys.stdout
    args, parser = parse(argv)
    settings = {}
    try:
        settings = proxy.rc_settings(args.config)
        profiles = proxy.profile_dirs(settings)
    except ValueError as error:
        parser.error(str(error))
    if args.profile not in profiles:
        parser.error(f"unknown profile {args.profile!r}; available: {', '.join(profiles)}")
    config_dir = profiles[args.profile]
    if config_dir is not None and not config_dir.is_dir():
        parser.error(f"profile {args.profile!r} points at {config_dir}, which does not exist")

    started = datetime.now(timezone.utc)
    clock = time.monotonic()
    outcome = {}
    stop = {}

    def stopping(signum, frame):
        stop.setdefault("signal", signal.Signals(signum).name)

    # Installed before anything slow, so a stop at any point still leaves a result file.
    handlers = {sig: signal.signal(sig, stopping) for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP)}
    try:
        return attempt(args, proxy, settings, config_dir, output, started, clock, outcome, stop)
    finally:
        for sig, handler in handlers.items():
            signal.signal(sig, handler)


def attempt(args, proxy, settings, config_dir, output, started, clock, outcome, stop):
    claude_exit = None

    def record(status=None):
        final = outcome.get("final") or {}
        status = status or classify(outcome)
        error = None
        if status != "finished":
            error = outcome.get("error") or (final.get("result") if final.get("is_error") else None) \
                or "; ".join(map(str, final.get("errors") or [])) or final.get("subtype") or "the run failed"
        finished = datetime.now(timezone.utc)
        result = {
            "version": RESULT_VERSION,
            "status": status,
            "exit_code": EXIT_CODES[status],
            "profile": args.profile,
            "lane": "gateway" if args.model else "subscription",
            "model": outcome.get("model") or args.model,
            "directory": str(args.directory),
            "session_id": outcome.get("session_id"),
            "remote_control": {"enabled": bool(outcome.get("rc_url")), "session_url": outcome.get("rc_url"),
                               "error": outcome.get("rc_error")},
            "final_message": final.get("result") if not final.get("is_error") else None,
            "error": error,
            "usage_limit_resets_at": resets_at(outcome.get("resets_at")) if status == "usage_limit" else None,
            "num_turns": final.get("num_turns"),
            "started_at": iso(started),
            "finished_at": iso(finished),
            "duration_ms": round((time.monotonic() - clock) * 1000),
            "api_duration_ms": final.get("duration_api_ms"),
            "claude_exit_code": claude_exit,
        }
        try:
            write_result(args.result, result)
        except OSError:
            print(f"claude-rc --run: cannot write the result file {args.result}", file=sys.stderr)
            return EXIT_CODES["failed"]
        return EXIT_CODES[status]

    signed_in, _ = proxy.profile_account(config_dir)
    if signed_in is False:
        login = (f"CLAUDE_CONFIG_DIR={config_dir} " if config_dir else "") + "claude"
        outcome["error"] = f"profile {args.profile!r} is not signed in; sign in once with: {login}, then /login"
        print(f"claude-rc --run: {outcome['error']}", file=sys.stderr)
        return record("not_signed_in")
    try:
        executable = proxy.find_claude()
        parent = dict(os.environ)
        parent.pop("CLAUDE_CONFIG_DIR", None)  # The profile decides the account, never an exported value.
        for name in [name for name in parent if PARENT_SESSION.fullmatch(name) or CREDENTIALS.fullmatch(name)]:
            parent.pop(name)
        env, forward = proxy.remote_control_environment(parent, settings, use_config_dir=False)
        if args.model and forward:
            raise ValueError("--model cannot chain remote_control.forward_proxy_url")
        if args.model and not settings.get("gateway_urls"):
            raise ValueError("--model needs a gateway; set gateway_urls and a gateway token in the config")
    except ValueError as error:
        outcome["error"] = str(error)
        print(f"claude-rc --run: {error}", file=sys.stderr)
        return record("failed")
    if config_dir is not None:
        env["CLAUDE_CONFIG_DIR"] = str(config_dir)
    command = [str(executable), "-p", "--input-format", "stream-json", "--output-format", "stream-json",
               "--verbose", *(["--model", args.model] if args.model else []), *args.claude_args]

    try:
        def run(environment, alive=lambda: True):
            nonlocal claude_exit
            if stop:
                outcome["error"] = f"stopped by {stop['signal']}"
                return
            session = Session(command, environment, args.directory, output)
            try:
                drive(session, args.prompt, outcome, lambda: stop.get("signal"), alive)
            finally:
                if stop:
                    session.process.terminate()
                claude_exit = session.close()

        if args.model:
            spec = importlib.util.spec_from_file_location("claude_cli", Path(__file__).with_name("claude_cli.py"))
            cli = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(cli)
            gateway = proxy.select_gateway([proxy.Gateway(url, settings["gateway_token"])
                                            for url in settings["gateway_urls"]])
            with cli.chat_proxy(gateway) as (chat, address, cert):
                env["HTTPS_PROXY"] = env["https_proxy"] = address
                env["NO_PROXY"] = env["no_proxy"] = "localhost,127.0.0.1,::1"
                env["NODE_EXTRA_CA_CERTS"] = str(cert)
                env["CLAUDE_CODE_GZIP_REQUEST_BODIES"] = "0"
                print(f"claude-rc --run: {args.profile} on the gateway lane ({args.model}) in {args.directory}",
                      file=sys.stderr, flush=True)
                run(env, alive=lambda: chat.poll() is None)
        else:
            route = f"through the forward proxy {forward}" if forward else "directly to Anthropic"
            print(f"claude-rc --run: {args.profile} in {args.directory}; inference goes {route}.",
                  file=sys.stderr, flush=True)
            run(env)
    except ValueError as error:
        outcome.setdefault("error", str(error))
    except OSError as error:
        # Never record an external exception's text: paths and socket errors can carry secrets.
        outcome.setdefault("error", f"the run could not start ({error.__class__.__name__})")
    if outcome.get("rc_error") and not outcome.get("rc_url"):
        print(f"claude-rc --run: Remote Control is off for this run: {outcome['rc_error']}", file=sys.stderr)
    return record("failed" if stop and not outcome.get("final") else None)
