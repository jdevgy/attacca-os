"""Browser/network boundary for Attacca's explicitly login-free local mode.

Local access is not authentication. These checks prevent a web page on another
origin from using a local server through CSRF or DNS rebinding. They do not
distinguish users or programs already able to connect to the trusted machine.
Forwarded headers are deliberately never a source of local authority.

DNS rebinding needs an attacker-controlled host *name*, so a Host header that
is an IP literal (any port) cannot be a rebinding attack; neither can the
exact name ``localhost``, which browsers never resolve through DNS. Any other
host name must be explicitly allowed by the operator (``serve --allow-host``).

First-run authority (setup and account creation) comes from a direct local
request or the server's setup token. A request only counts as direct and
local when its TCP peer is loopback, its Host names a loopback address, and
it carries no proxy forwarding headers: a same-machine forwarder or reverse
proxy (socat, ``ssh -L 0.0.0.0:...``, Caddy) would otherwise give every
remote visitor loopback rights.
"""

import hmac
import ipaddress
import urllib.parse

SETUP_TOKEN_HEADER = "X-Attacca-Setup-Token"
FORWARDING_HEADERS = ("Forwarded", "X-Forwarded-For", "X-Forwarded-Host",
                      "X-Forwarded-Proto", "X-Real-IP")


class LocalAccessError(ValueError):
    """The request cannot safely use a login-free local endpoint."""


def _ip_address(value):
    try:
        address = ipaddress.ip_address(str(value))
    except ValueError:
        return None
    if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped:
        return address.ipv4_mapped
    return address


def is_loopback_address(value):
    address = _ip_address(value)
    return bool(address is not None and address.is_loopback)


def network_exposed(server_address):
    """Wildcard, LAN and unknown binds are exposed; only loopback is local."""
    return not is_loopback_address(server_address[0])


def setup_token_valid(handler):
    """Whether the request carries this server process's setup token.

    The token is generated per server process, written 0600 beside the
    database and printed only in the startup banner, so presenting it proves
    access to the server machine's console or files (like a loopback peer).
    """
    expected = getattr(getattr(handler, "server", None), "setup_token", None)
    if not isinstance(expected, str) or len(expected) < 16:
        return False
    try:
        values = handler.headers.get_all(SETUP_TOKEN_HEADER) or []
    except AttributeError:
        return False
    if len(values) != 1 or not isinstance(values[0], str):
        return False
    return hmac.compare_digest(values[0].strip().encode("utf-8"),
                               expected.encode("utf-8"))


def _loopback_host_header(handler):
    try:
        values = handler.headers.get_all("Host") or []
    except AttributeError:
        return False
    if len(values) != 1 or not isinstance(values[0], str):
        return False
    try:
        name, _ = _authority(values[0])
    except LocalAccessError:
        return False
    return name == "localhost" or is_loopback_address(name.strip("[]"))


def direct_loopback_request(handler):
    """A request sent on this machine straight to the server.

    The TCP peer must be loopback, the browser (or tool) must have addressed
    a loopback Host, and no proxy forwarding header may be present. A LAN
    browser reaching a loopback-bound server through a same-machine
    forwarder or reverse proxy addresses the LAN IP or a host name instead,
    so it needs the setup token like any other remote device.
    """
    try:
        if not is_loopback_address(handler.client_address[0]):
            return False
        if any(handler.headers.get_all(name) for name in FORWARDING_HEADERS):
            return False
    except (AttributeError, IndexError, TypeError):
        return False
    return _loopback_host_header(handler)


def setup_allowed(handler):
    """First-run authority: a direct loopback request or the setup token.

    HTTP forwarding headers never grant this authority; their presence
    withdraws the loopback path.
    """
    return direct_loopback_request(handler) or setup_token_valid(handler)


def normalize_allowed_hosts(values):
    """Lower-case, validated host names from --allow-host/env/config."""
    hosts = []
    for value in values or ():
        for item in str(value or "").split(","):
            name = item.strip().lower().rstrip(".")
            if not name:
                continue
            if any(char.isspace() or char in "\\/@?#%,:[]" for char in name):
                continue
            if name not in hosts:
                hosts.append(name)
    return tuple(hosts)


def _one_header(headers, name, required=False):
    values = headers.get_all(name) or []
    if len(values) > 1 or (required and len(values) != 1):
        raise LocalAccessError("local_access_denied: exactly one %s header is required" % name)
    if not values:
        return None
    value = values[0]
    if not value or any(char.isspace() or ord(char) < 32 or ord(char) == 127
                        for char in value):
        raise LocalAccessError("local_access_denied: invalid %s header" % name)
    return value


def _authority(value):
    if any(char in value for char in "\\/@?#%,"):
        raise LocalAccessError("local_access_denied: invalid HTTP authority")
    if value.startswith("["):
        close = value.find("]")
        suffix = value[close + 1:] if close >= 0 else "invalid"
        if close < 0 or (suffix and not (suffix.startswith(":") and suffix[1:].isdigit())):
            raise LocalAccessError("local_access_denied: invalid IPv6 authority")
    elif "[" in value or "]" in value:
        raise LocalAccessError("local_access_denied: invalid HTTP authority")
    try:
        parsed = urllib.parse.urlsplit("//" + value)
        host = parsed.hostname
        port = parsed.port
    except ValueError:
        raise LocalAccessError("local_access_denied: invalid HTTP authority") from None
    if not host or parsed.username is not None or parsed.password is not None \
            or parsed.path or parsed.query or parsed.fragment:
        raise LocalAccessError("local_access_denied: invalid HTTP authority")
    # A missing port is meaningful: HTTP's default is 80, not this process's
    # arbitrary listen port. This also rejects an empty explicit ':'.
    if value.endswith(":") or (port is not None and not 1 <= port <= 65535):
        raise LocalAccessError("local_access_denied: invalid HTTP port")
    return host.lower(), 80 if port is None else port


def validate_request(handler, require_loopback=False, allow_setup_token=True,
                     allow_raw_upload=False):
    """Validate Host, browser origin and first-run scope; never authenticate.

    Call for pending/local-mode routes and first-owner bootstrap. Protected
    deployments retain their session/token checks and configured proxy use.

    Host: an IP literal (any port) is accepted because DNS rebinding needs an
    attacker-controlled name; this keeps Docker/devcontainer published ports,
    NAT and port forwarding working. ``localhost`` is accepted on any port
    and socket (local port forwarding, Docker's published ports): browsers
    resolve it to this machine without DNS. Any other name must be in the
    operator's allow-list (``serve --allow-host``).

    First-run scope (``require_loopback``) needs a direct loopback request
    (a browser on the server or through an SSH tunnel), or, when
    ``allow_setup_token`` is true, the server's per-process setup token in
    the X-Attacca-Setup-Token header.
    """
    if require_loopback and not (
            setup_allowed(handler) if allow_setup_token
            else direct_loopback_request(handler)):
        raise LocalAccessError(
            "local_setup_only: open setup on the server's localhost, through a local"
            " tunnel, or with the setup link printed when the server started")

    host = _one_header(handler.headers, "Host", required=True)
    host_name, host_port = _authority(host)
    try:
        destination = handler.connection.getsockname()
        destination_ip = _ip_address(destination[0])
        int(destination[1])
    except (AttributeError, IndexError, TypeError, ValueError, OSError):
        raise LocalAccessError("local_access_denied: socket destination is unavailable") from None
    if destination_ip is None:
        raise LocalAccessError("local_access_denied: socket destination is unavailable")
    host_ip = _ip_address(host_name.strip("[]"))
    localhost = host_name == "localhost"
    allowed = normalize_allowed_hosts(
        getattr(getattr(handler, "server", None), "allowed_hosts", None) or ())
    if host_ip is None and not localhost and host_name.rstrip(".") not in allowed:
        raise LocalAccessError(
            "local_access_denied: use localhost or the server's IP address, or"
            " restart with --allow-host %s to allow this host name" % host_name)

    fetch_site = _one_header(handler.headers, "Sec-Fetch-Site")
    if fetch_site and fetch_site.lower() not in ("same-origin", "same-site", "none"):
        raise LocalAccessError("local_access_denied: cross-site browser access is not allowed")
    origin = _one_header(handler.headers, "Origin")
    if origin is not None:
        try:
            parsed = urllib.parse.urlsplit(origin)
        except ValueError:
            raise LocalAccessError("local_access_denied: invalid browser Origin") from None
        # A TLS-terminating reverse proxy (X-Forwarded-Proto: https) serves
        # the page over https; the Host check above still decides which names
        # are acceptable, so only the Origin's scheme and default port differ.
        proxied_tls = (_one_header(handler.headers, "X-Forwarded-Proto") or "") \
            .strip().lower() == "https"
        if parsed.scheme not in (("http", "https") if proxied_tls else ("http",)) \
                or not parsed.netloc or parsed.path or parsed.query or parsed.fragment:
            raise LocalAccessError("local_access_denied: browser Origin must match this HTTP server")
        origin_name, origin_port = _authority(parsed.netloc)
        if parsed.scheme == "https":
            explicit = parsed.netloc.rsplit("]", 1)[-1]
            host_explicit = host.rsplit("]", 1)[-1]
            if origin_name != host_name or (
                    ":" in explicit and ":" in host_explicit and origin_port != host_port):
                raise LocalAccessError("local_access_denied: browser Origin must match Host")
        elif (origin_name, origin_port) != (host_name, host_port):
            raise LocalAccessError("local_access_denied: browser Origin must match Host")

    if handler.command in ("POST", "PUT", "PATCH", "DELETE"):
        lengths = handler.headers.get_all("Content-Length") or []
        try:
            length = int(lengths[0]) if len(lengths) == 1 else 0
        except ValueError:
            raise LocalAccessError("local_access_denied: invalid Content-Length") from None
        if len(lengths) > 1 or length < 0:
            raise LocalAccessError("local_access_denied: invalid Content-Length")
        if handler.command in ("POST", "PUT", "PATCH") or length:
            media_types = handler.headers.get_all("Content-Type") or []
            # Only the file-upload route can opt into raw bytes. A mandatory
            # non-simple header keeps browser forms/cross-site simple fetches
            # from using text/plain as a JSON-only-write bypass. Host/Origin
            # checks above and normal session CSRF checks still apply.
            if allow_raw_upload and handler.command == "POST" \
                    and _one_header(handler.headers, "X-Attacca-Upload") == "1" \
                    and len(media_types) == 1:
                return
            if len(media_types) != 1 or media_types[0].split(";", 1)[0].strip().lower() \
                    != "application/json":
                raise LocalAccessError("local_access_denied: writes require application/json")
