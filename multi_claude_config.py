"""Shared, standard-library-only gateway configuration. Configuration is data, never code."""

from dataclasses import dataclass, field
import ipaddress
import json
import os
from pathlib import Path
import re
import socket
import urllib.error
from urllib.parse import SplitResult, quote, urlsplit
import urllib.request


@dataclass(frozen=True)
class Gateway:
    url: str
    token: str = field(repr=False)

    def __post_init__(self):
        try:
            if not isinstance(self.url, str) or any(
                c.isspace() or ord(c) < 32 or ord(c) == 127 or c == "\\" for c in self.url
            ):
                raise ValueError
            parsed = urlsplit(self.url)
            host = parsed.hostname
            if (parsed.scheme not in ("http", "https") or not host
                    or parsed.username is not None or parsed.password is not None
                    or "?" in self.url or "#" in self.url or "%" in host
                    or parsed.port == 0 or parsed.netloc.endswith(":")):
                raise ValueError
            try:
                loopback = ipaddress.ip_address(host).is_loopback
            except ValueError:
                loopback = host == "localhost"
            if parsed.scheme == "http" and not (loopback or host.endswith(".ts.net")):
                raise ValueError
        except (ValueError, TypeError):
            raise ValueError("Invalid gateway URL; use HTTPS, loopback HTTP, or .ts.net HTTP.") from None
        object.__setattr__(self, "url", self.url.rstrip("/") + "/")

    @property
    def parsed(self) -> SplitResult:
        return urlsplit(self.url)

    @property
    def port(self) -> int:
        return self.parsed.port or (443 if self.parsed.scheme == "https" else 80)


def default_config_path() -> Path:
    if "MULTI_CLAUDE_CONFIG" in os.environ:
        return Path(os.environ["MULTI_CLAUDE_CONFIG"]).expanduser()
    local = Path(__file__).resolve().parent / "config.local.json"
    return local if local.is_file() else Path.home() / ".config/multi-claude/config.json"


def read_token_file(path, key=None) -> str:
    """Read the gateway token from a file as data; the file is never sourced or executed.

    Without a key, the whole file (minus surrounding whitespace) is the token.
    With a key, the file holds KEY=value lines and the last line for that key wins, as when
    the file is sourced.
    Errors never include file contents.
    """
    if not isinstance(path, str) or not path:
        raise ValueError("gateway_token_file must be a file path.")
    if key is not None and (not isinstance(key, str) or not key or "=" in key
                            or any(c.isspace() or ord(c) < 32 for c in key)):
        raise ValueError("gateway_token_key must be a single name without spaces or '='.")
    file = Path(path).expanduser()
    if not file.is_absolute():
        raise ValueError("gateway_token_file must be an absolute path or start with ~.")
    try:
        text = file.read_text(encoding="utf-8")
    except (OSError, UnicodeError):
        raise ValueError(f"Cannot read gateway_token_file {file}.") from None
    if key is None:
        return text.strip()
    found = None
    for line in text.splitlines():
        line = line.strip()
        if line.startswith("export "):
            line = line[len("export "):].lstrip()
        name, sep, value = line.partition("=")
        if sep and name.strip() == key:
            value = value.strip()
            if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
                value = value[1:-1]
            found = value
    if found is None:
        raise ValueError(f"gateway_token_key {key} was not found in {file}.")
    return found


OPENBAO_NAME = re.compile(r"[A-Za-z0-9_.-]+(/[A-Za-z0-9_.-]+)*")
OPENBAO_RESERVED_MOUNTS = {"sys", "auth", "identity", "cubbyhole"}


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None  # Never resend an OpenBao token or AppRole secret to another address.


def _openbao_name(label, value):
    if not isinstance(value, str) or not OPENBAO_NAME.fullmatch(value) or ".." in value.split("/"):
        raise ValueError(f"OpenBao {label} must be a plain name")
    return value


def _openbao_call(address, path, token=None, body=None, timeout=5):
    """One OpenBao API call, straight to the server: no proxy, no redirects. Returns (status, JSON or None)."""
    headers = {"Accept": "application/json", "User-Agent": "multi-claude"}
    data = None
    if token:
        headers["X-Vault-Token"] = token
    if body is not None:
        headers["Content-Type"] = "application/json"
        data = json.dumps(body).encode()
    request = urllib.request.Request(address + "/v1/" + path, data=data, headers=headers,
                                     method="POST" if body is not None else "GET")
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect)
    try:
        with opener.open(request, timeout=timeout) as reply:
            return reply.status, json.load(reply)
    except urllib.error.HTTPError as error:
        error.close()
        return error.code, None
    except (urllib.error.URLError, OSError, ValueError):
        raise ValueError(f"cannot reach OpenBao at {address}") from None


def openbao_address(configured=None) -> str:
    """BAO_ADDR (or VAULT_ADDR) wins over the configured address, as for the bao CLI."""
    address = (os.environ.get("BAO_ADDR", "").strip() or os.environ.get("VAULT_ADDR", "").strip()
               or (configured if isinstance(configured, str) else ""))
    if not address:
        raise ValueError("no OpenBao address (set address in the source, or BAO_ADDR)")
    try:
        Gateway(address, "unused")  # The same rules: HTTPS, loopback HTTP or .ts.net HTTP.
    except ValueError:
        raise ValueError("OpenBao address must be an HTTPS URL") from None
    return address.rstrip("/")


def openbao_login_token(token_file=None) -> str:
    """Your own login: BAO_TOKEN, VAULT_TOKEN, or the file bao login saves (~/.vault-token)."""
    for name in ("BAO_TOKEN", "VAULT_TOKEN"):
        if os.environ.get(name, "").strip():
            return os.environ[name].strip()
    file = Path(token_file or "~/.vault-token").expanduser()
    try:
        token = file.read_text(encoding="utf-8").strip()
    except (OSError, UnicodeError):
        token = ""
    if not token:
        raise ValueError(f"no OpenBao login (set BAO_TOKEN or run bao login, which saves {file})")
    return token


def openbao_approle_token(address, approle) -> str:
    """A machine login: role_id and secret_id read from a KEY=value file, then auth/<path>/login."""
    if not isinstance(approle, dict) or set(approle) - {"file", "role_id_key", "secret_id_key", "path"}:
        raise ValueError("approle needs file, role_id_key and secret_id_key (and optionally path)")
    path = _openbao_name("AppRole path", approle.get("path", "approle"))
    try:
        role_id = read_token_file(approle.get("file"), approle.get("role_id_key"))
        secret_id = read_token_file(approle.get("file"), approle.get("secret_id_key"))
    except ValueError as error:
        raise ValueError(f"no AppRole credentials: {str(error).rstrip('.')}") from None
    if not role_id or not secret_id:
        raise ValueError(f"no AppRole credentials in {approle.get('file')}")
    status, body = _openbao_call(address, f"auth/{path}/login", body={"role_id": role_id, "secret_id": secret_id})
    auth = body.get("auth") if isinstance(body, dict) else None
    token = auth.get("client_token") if isinstance(auth, dict) else None
    if status != 200 or not isinstance(token, str) or not token:
        raise ValueError(f"OpenBao refused the AppRole login (HTTP {status})")
    return token


def read_openbao_secret(spec, timeout=5) -> str:
    """One field of a KV v2 secret: GET <address>/v1/<mount>/data/<secret>, the `value` field by default.

    Logs in with an AppRole when the spec names one, otherwise with your own bao login.
    Errors never include values.
    """
    if not isinstance(spec, dict):
        raise ValueError("openbao must be an object with mount and secret")
    unknown = set(spec) - {"address", "mount", "secret", "field", "token_file", "approle"}
    if unknown:
        raise ValueError(f"unknown OpenBao fields: {', '.join(sorted(unknown))}")
    mount = _openbao_name("mount", spec.get("mount"))
    if mount.split("/")[0] in OPENBAO_RESERVED_MOUNTS:
        raise ValueError(f"OpenBao mount {mount} is reserved")
    secret = _openbao_name("secret", spec.get("secret"))
    field = _openbao_name("field", spec.get("field", "value"))
    address = openbao_address(spec.get("address"))
    if "approle" in spec:
        token = openbao_approle_token(address, spec["approle"])
    else:
        token = openbao_login_token(spec.get("token_file"))
    status, body = _openbao_call(address, quote(mount) + "/data/" + quote(secret), token=token, timeout=timeout)
    if status in (401, 403):
        how = ("check the AppRole's policy" if "approle" in spec
               else f"run: BAO_ADDR={address} bao login")
        raise ValueError(f"OpenBao refused the login (expired, or no read access to {mount}/{secret}); {how}")
    data = body.get("data") if isinstance(body, dict) else None
    data = data.get("data") if isinstance(data, dict) else None
    if status == 404 or (status == 200 and not data):  # No entry, or its latest version is deleted.
        raise ValueError(f"OpenBao has no secret {mount}/{secret}")
    if status != 200:
        raise ValueError(f"OpenBao answered HTTP {status}")
    value = data.get(field)
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"OpenBao secret {mount}/{secret} has no field {field}")
    return value.strip()


def read_token_source(source) -> str:
    """One entry of gateway_token_sources: {"file": ..., "key": ...} or {"openbao": {...}}."""
    if not isinstance(source, dict) or len([k for k in ("file", "openbao") if k in source]) != 1:
        raise ValueError("each gateway_token_sources entry needs either file or openbao")
    if "openbao" in source:
        if set(source) != {"openbao"}:
            raise ValueError("put OpenBao settings inside openbao")
        return read_openbao_secret(source["openbao"])
    unknown = set(source) - {"file", "key"}
    if unknown:
        raise ValueError(f"unknown file source fields: {', '.join(sorted(unknown))}")
    token = read_token_file(source["file"], source.get("key"))
    if not token:
        raise ValueError(f"{source.get('key') or 'the token'} is empty in {source['file']}")
    return token


def describe_source(source) -> str:
    if isinstance(source, dict) and isinstance(source.get("file"), str):
        return source["file"] + (f" ({source['key']})" if isinstance(source.get("key"), str) else "")
    spec = source.get("openbao") if isinstance(source, dict) else None
    if isinstance(spec, dict):
        return f"OpenBao {spec.get('mount')}/{spec.get('secret')}"
    return "an invalid entry"


def read_token_sources(sources) -> str:
    """The token from the first source that has it, in order. Errors list why each one failed."""
    if not isinstance(sources, list) or not sources:
        raise ValueError("gateway_token_sources must be a nonempty list.")
    reasons = []
    for number, source in enumerate(sources, 1):
        try:
            return read_token_source(source)
        except ValueError as error:
            reasons.append(f"{number}. {describe_source(source)}: {str(error).rstrip('.')}")
    raise ValueError("No gateway token source worked:\n  " + "\n  ".join(reasons))


def load_config(path=None) -> dict:
    """Return effective JSON fields with validated, normalized gateway settings.

    A missing file is allowed only when both gateway settings come from the environment.
    Optional standalone CLI fields are left for the CLI to interpret.
    """
    try:
        data = json.loads(Path(path if path is not None else default_config_path()).expanduser().read_text(encoding="utf-8"))
    except FileNotFoundError:
        data = {}
    except (OSError, ValueError, UnicodeError):
        raise ValueError("Cannot read configuration; expected a readable JSON object.") from None
    if not isinstance(data, dict):
        raise ValueError("Configuration must be a JSON object.")
    if "MULTI_CLAUDE_GATEWAY_URL" in os.environ:
        data["gateway_urls"] = [os.environ["MULTI_CLAUDE_GATEWAY_URL"]]
    if "MULTI_CLAUDE_GATEWAY_TOKEN" in os.environ:
        data["gateway_token"] = os.environ["MULTI_CLAUDE_GATEWAY_TOKEN"]
        for name in ("gateway_token_file", "gateway_token_key", "gateway_token_sources"):
            data.pop(name, None)
    elif "MULTI_CLAUDE_GATEWAY_TOKEN_FILE" in os.environ:
        data.pop("gateway_token", None)
        data.pop("gateway_token_sources", None)
        data["gateway_token_file"] = os.environ["MULTI_CLAUDE_GATEWAY_TOKEN_FILE"]
        data.pop("gateway_token_key", None)
    if "MULTI_CLAUDE_GATEWAY_TOKEN_KEY" in os.environ and "gateway_token_file" in data:
        data["gateway_token_key"] = os.environ["MULTI_CLAUDE_GATEWAY_TOKEN_KEY"]
    chosen = [name for name in ("gateway_token", "gateway_token_file", "gateway_token_sources") if name in data]
    if len(chosen) > 1:
        raise ValueError("Set only one of gateway_token, gateway_token_file and gateway_token_sources.")
    if "gateway_token_file" in data:
        data["gateway_token"] = read_token_file(data["gateway_token_file"], data.get("gateway_token_key"))
    elif "gateway_token_key" in data:
        raise ValueError("gateway_token_key needs gateway_token_file.")
    elif "gateway_token_sources" in data:
        data["gateway_token"] = read_token_sources(data["gateway_token_sources"])
    token = data.get("gateway_token")
    if (not isinstance(token, str) or not token or any(c.isspace() or ord(c) < 32 or ord(c) == 127 for c in token)
            or token.lower().replace("_", "").replace("-", "").startswith(
                ("replace", "placeholder", "changeme", "yourtoken", "yourapikey", "yourgatewaytoken", "<")
            )):
        raise ValueError("Set gateway_token to a private gateway API key, not a placeholder.")
    urls = data.get("gateway_urls")
    if not isinstance(urls, list) or not urls:
        raise ValueError("gateway_urls must be a nonempty list of base URLs.")
    data["gateway_urls"] = [Gateway(url, token).url for url in urls]
    return data


def load_gateways(config_path=None) -> list[Gateway]:
    config = load_config(config_path)
    return [Gateway(url, config["gateway_token"]) for url in config["gateway_urls"]]


def select_gateway(gateways) -> Gateway:
    """Try gateways in order with credential-free, three-second TCP probes only."""
    for gateway in gateways:
        try:
            with socket.create_connection((gateway.parsed.hostname, gateway.port), timeout=3):
                return gateway
        except OSError:
            continue
    raise ValueError("No configured gateway is reachable. No direct fallback is permitted.") from None
