"""Validation of direct LAN and explicitly configured reverse-proxy hosts."""

import re
from ipaddress import ip_address

# URI authority without userinfo, escapes, paths or query parameters. The
# bracket form is IPv6 only; DNS names must be explicitly configured.
_AUTHORITY = re.compile(r"(?:\[([A-Fa-f0-9:.]+)\]|([a-zA-Z0-9.-]+))(?::([0-9]{1,5}))?")
_LABEL = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?")


def authority_host(authority: str) -> str | None:
    match = _AUTHORITY.fullmatch(authority)
    if not match:
        return None
    ipv6, name, port = match.groups()
    if port is not None and not 1 <= int(port) <= 65535:
        return None
    if ipv6:
        try:
            address = ip_address(ipv6)
            return str(address) if address.version == 6 else None
        except ValueError:
            return None
    if len(name) > 253 or not all(_LABEL.fullmatch(label) for label in name.split(".")):
        return None
    return name.lower()


def parse_public_origin(value: str) -> tuple[str, str]:
    """Return the browser-serialized HTTP(S) origin and its Host allowlist entry."""
    origin = re.fullmatch(r"(https?)://([^/?#]+)/?", value, re.IGNORECASE | re.ASCII)
    if not origin or not (host := authority_host(origin[2])):
        raise ValueError("Invalid public origin")
    scheme = origin[1].lower()
    authority = _AUTHORITY.fullmatch(origin[2])
    port = int(authority[3]) if authority[3] else None
    formatted = f"[{host}]" if ":" in host else host
    if port is not None and port != {"http": 80, "https": 443}[scheme]:
        formatted = f"{formatted}:{port}"
    return f"{scheme}://{formatted}", host


def accept_host(headers, allowed_hosts, server, *, wildcard_listener=False):
    if allowed_hosts is None:  # embedded applications can supply their own host policy
        return True
    authorities = headers.getlist("host")
    host = authority_host(authorities[0]) if len(authorities) == 1 else None
    if not host:
        return False
    if host in allowed_hosts:
        return True
    # Binding all interfaces is not a wildcard Host policy. Only trust the
    # numeric destination of this accepted socket, never forwarded headers,
    # client-supplied hostnames or the result of a user-controlled DNS lookup.
    if wildcard_listener and server:
        try:
            local_ip = ip_address(server[0])
            return not local_ip.is_unspecified and ip_address(host) == local_ip
        except ValueError:
            pass
    return False
