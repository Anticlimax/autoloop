from ipaddress import ip_address
from re import fullmatch
from urllib.parse import SplitResult, urlsplit


def dns_name(host: str) -> str | None:
    """Accept concrete ASCII DNS names, with no wildcard or implicit suffix match."""
    name = host.lower().removesuffix(".")
    labels = name.split(".")
    if len(labels) < 2 or len(name) > 253 or not labels[-1][0:1].isalpha():
        return None
    if all(
        fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", label) for label in labels
    ):
        return name
    return None


def parse_http_url(url: str) -> SplitResult | None:
    if not url or "\\" in url or any(char.isspace() or ord(char) < 32 for char in url):
        return None
    try:
        parsed = urlsplit(url)
        port = parsed.port
        if (
            parsed.scheme in {"http", "https"}
            and parsed.hostname
            and parsed.username is None
            and not parsed.netloc.endswith(":")
            and port != 0
        ):
            return parsed
    except ValueError:
        return None
    return None


def official_host(url: str) -> str | None:
    parsed = parse_http_url(url)
    if parsed and parsed.scheme == "https" and parsed.port in (None, 443):
        return dns_name(parsed.hostname or "")
    return None


def model_host(url: str) -> str | None:
    parsed = parse_http_url(url)
    if not parsed:
        return None
    host = (parsed.hostname or "").removesuffix(".")
    if host == "localhost" or host.endswith(".localhost"):
        return None
    try:
        address = ip_address(host)
    except ValueError:
        return dns_name(host)
    address = getattr(address, "ipv4_mapped", None) or address
    return None if address.is_loopback or address.is_unspecified else host
