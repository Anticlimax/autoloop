"""The supervisor builds srt policy from verified paths and local runner settings."""

import json
import os
import re
import shutil
import socket
import subprocess
import sys
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory, TemporaryFile

from .macos import (
    _DEVICES,
    _SYSTEM_READ,
    LoopbackGateway,
    MacSandbox,
    SandboxError,
    _codex_system_paths,
    _overlap,
    _resolve,
)

# This release supports literal filesystem entries, the exact-port proxy
# allowlist, and displacement of the policy fd before the worker starts.
SRT_VERSION = "0.0.83"
_LINUX_GATEWAY_PORT = 1080  # srt 0.0.83's second in-namespace TCP listener.
_SRT_TOOL_DIRS = ("/opt/homebrew/bin", "/usr/local/bin", "/usr/bin", "/bin")
_MACOS_SYSTEM_READ = (
    *_SYSTEM_READ,
    "/private/var/select/sh",
    "/private/etc/ssl/openssl.cnf",
    "/private/etc/ssl/cert.pem",
)
_LINUX_SYSTEM_READ = (
    "/bin",
    "/usr/bin",
    "/lib",
    "/lib64",
    "/usr/lib",
    "/usr/lib64",
    "/usr/share/locale",
    "/usr/share/zoneinfo",
    "/etc/ssl/certs",
    "/etc/pki/tls/certs",
)
_SHARED_SCRATCH = ("/tmp/claude", "/private/tmp/claude")
_PRIVATE_ADDRESSES = (
    "0.0.0.0/8",
    "10.0.0.0/8",
    "100.64.0.0/10",
    "172.16.0.0/12",
    "192.168.0.0/16",
    "fc00::/7",
)
_LABEL = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
_DOMAIN = re.compile(rf"(?:{_LABEL}\.)+[a-z](?:[a-z0-9-]{{0,61}}[a-z0-9])?")


class SandboxUnavailable(SandboxError):
    """Backend selection failed before launching the worker."""


def _domains(values: object) -> tuple[str, ...]:
    if not isinstance(values, (list, tuple)):
        raise ValueError("sandbox allowed_domains must be a list of DNS names")
    domains = set()
    for value in values:
        if not isinstance(value, str) or not value.isascii():
            raise ValueError("sandbox allowed_domains requires exact DNS names")
        domain = value.lower().removesuffix(".")
        if (
            len(domain) > 253
            or not _DOMAIN.fullmatch(domain)
            or domain.endswith((".localhost", ".local"))
        ):
            raise ValueError("sandbox allowed_domains requires exact DNS names")
        domains.add(domain)
    return tuple(sorted(domains))


def _tool_path(sandbox: MacSandbox) -> str:
    # Search only supervisor-registered tool directories and system paths.
    return os.pathsep.join(map(str, (*sandbox.executable_dirs, *_SRT_TOOL_DIRS)))


def _find_srt(sandbox: MacSandbox) -> Path | None:
    path = shutil.which("srt", path=_tool_path(sandbox))
    return Path(path).resolve(strict=True) if path else None


def _literal_paths(paths: Iterable[Path | str]) -> list[dict[str, str | bool]]:
    return [{"path": path, "literal": True} for path in sorted({str(p) for p in paths})]


@dataclass(frozen=True, slots=True)
class _LinuxGateway(LoopbackGateway):
    host_port: int


@dataclass(frozen=True, slots=True, kw_only=True)
class SrtSandboxBackend(MacSandbox):
    """Keep the runner and one-shot secret interfaces used by the Seatbelt backend."""

    executable: Path
    client_scope: str
    allowed_domains: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        MacSandbox.__post_init__(self)
        executable = _resolve(self.executable)
        if (
            not executable.is_file()
            or not os.access(executable, os.X_OK)
            or any(_overlap(executable, p) for p in (self.worktree, self.cache))
        ):
            raise SandboxUnavailable("srt_executable_untrusted")
        if not isinstance(self.client_scope, str) or not self.client_scope.strip():
            raise ValueError("sandbox requires the verified client scope")
        object.__setattr__(self, "executable", executable)
        object.__setattr__(self, "allowed_domains", _domains(self.allowed_domains))
        if (
            sys.platform == "linux"
            and self.gateway
            and not isinstance(self.gateway, _LinuxGateway)
        ):
            gateway = self.gateway
            # Adapters use gateway.port in both environment and CLI overrides.
            object.__setattr__(
                self,
                "gateway",
                _LinuxGateway(
                    gateway.provider, gateway.account, _LINUX_GATEWAY_PORT, gateway.port
                ),
            )

    def settings(
        self,
        *,
        worktree_write: bool = False,
        private_input: bool = False,
        codex_startup: bool = False,
    ) -> dict:
        if private_input and (
            self.gateway or self.allowed_domains or worktree_write or codex_startup
        ):
            raise SandboxError(
                "private input requires a read-only worktree and no network"
            )
        domains = [f"{domain}:443" for domain in self.allowed_domains]
        network = {
            "allowedDomains": sorted(domains),
            "deniedDomains": [] if domains else ["*"],
            "strictAllowlist": True,
            "allowLocalBinding": False,
            "allowAllUnixSockets": False,
            "deniedResolvedAddresses": list(_PRIVATE_ADDRESSES),
        }
        if self.gateway is not None:
            # The second bridge forwards bytes to one registered HTTP listener.
            # General HTTP proxy traffic stays on srt's filtered first bridge.
            network["socksProxyPort"] = (
                self.gateway.host_port
                if isinstance(self.gateway, _LinuxGateway)
                else self.gateway.port
            )
        system = _MACOS_SYSTEM_READ if sys.platform == "darwin" else _LINUX_SYSTEM_READ
        extras = ()
        if sys.platform == "darwin" and codex_startup:
            extras = _codex_system_paths()
            network["allowMachLookup"] = ["com.apple.system.opendirectoryd.libinfo"]
        reads = (
            self.worktree,
            self.cache,
            *self.runtime_read,
            *self.executable_dirs,
            *system,
            *_DEVICES,
            *extras,
        )
        writes = [] if private_input else [self.cache]
        if worktree_write:
            writes.append(self.worktree)
        denied_writes = [*_SHARED_SCRATCH, self.worktree / ".git"]
        if private_input:
            # srt adds npm/Claude log paths beneath HOME by default.
            denied_writes.append(self.cache)
        allowed_reads = _literal_paths(reads)
        if sys.platform == "darwin" and codex_startup:
            alias = Path("/etc")
            if not alias.is_symlink() or alias.resolve(strict=True) != Path(
                "/private/etc"
            ):
                raise SandboxError("unexpected macOS system configuration alias")
            # A literal srt entry resolves to the entire /private/etc directory.
            # Match only the /etc symlink so absent Codex config returns ENOENT.
            allowed_reads.append("/et[c]")
        return {
            "network": network,
            "filesystem": {
                "denyRead": ["/"],
                "allowRead": allowed_reads,
                "allowWrite": _literal_paths(writes),
                "denyWrite": _literal_paths(denied_writes),
            },
        }

    @contextmanager
    def open(
        self,
        argv: tuple[str, ...],
        *,
        worktree_write: bool = False,
        provider_endpoint_var: str | None = None,
        private_input: bool = False,
        codex_startup: bool = False,
    ) -> Iterator[subprocess.Popen[bytes]]:
        if sys.platform not in {"darwin", "linux"}:
            raise SandboxUnavailable("srt_platform_unsupported")
        settings = self.settings(
            worktree_write=worktree_write,
            private_input=private_input,
            codex_startup=codex_startup,
        )
        env = self._environment(
            argv,
            worktree_write=worktree_write,
            provider_endpoint_var=provider_endpoint_var,
            private_input=private_input,
            codex_startup=codex_startup,
        )
        env["PATH"] = _tool_path(self)
        # Srt excludes loopback from the HTTP proxy, so the provider reaches the
        # dedicated listener with ordinary HTTP, through the relay on Linux.
        if self.gateway is not None:
            if isinstance(self.gateway, _LinuxGateway):
                # The host side of the pinned srt bridge dials "localhost".
                # Keep it on the same IPv4 loopback used by the registered gateway.
                try:
                    addresses = socket.getaddrinfo(
                        "localhost",
                        self.gateway.host_port,
                        family=socket.AF_INET,
                        type=socket.SOCK_STREAM,
                    )
                except OSError:
                    raise SandboxUnavailable(
                        "srt_gateway_loopback_unavailable"
                    ) from None
                if {address[4][0] for address in addresses} != {"127.0.0.1"}:
                    raise SandboxUnavailable("srt_gateway_loopback_unavailable")
                env["SOCAT_PREFERRED_RESOLVE_IP"] = "4"
            argv = (
                "/usr/bin/env",
                "-u",
                "FTP_PROXY",
                "-u",
                "ftp_proxy",
                "-u",
                "RSYNC_PROXY",
                "-u",
                "GIT_SSH_COMMAND",
                "-u",
                "SRT_SSH_PROXY_COMMAND",
                *argv,
            )
        # A nameless file needs no crash sweep. The fd is only inherited by srt;
        # --control-fd replaces that slot with /dev/null in the sandboxed child.
        # Unix socket names must fit even when the worker checkout is deep.
        # The sandboxed child still gets its own runtime TMPDIR via srt.
        with (
            TemporaryDirectory(prefix="autoloop-srt-", dir="/tmp") as proxy_dir,
            TemporaryFile(dir=self.cache.parent) as policy,
        ):
            env["TMPDIR"] = proxy_dir
            policy.write(json.dumps(settings, sort_keys=True).encode())
            # Linux reopens /proc/self/fd with an independent file offset.
            policy.seek(0, os.SEEK_SET if sys.platform == "darwin" else os.SEEK_END)
            fd = policy.fileno()
            prefix = "/dev/fd" if sys.platform == "darwin" else "/proc/self/fd"
            command = (
                str(self.executable),
                "--settings",
                f"{prefix}/{fd}",
                "--control-fd",
                str(fd),
                "--",
                *argv,
            )
            with self._open_process(
                command, env, pass_fds=(fd,), cleanup_grace=2
            ) as process:
                policy.close()
                yield process


@dataclass(frozen=True, slots=True)
class SandboxSelection:
    backend: MacSandbox
    level: str
    fallback_reason: str | None = None


def select_sandbox(
    seatbelt: MacSandbox, *, client_scope: str, settings: object
) -> SandboxSelection:
    """Choose from the private launcher route, independently of checkout contents."""
    if not isinstance(settings, dict) or settings.keys() - {
        "backend",
        "strict_network",
        "allowed_domains",
    }:
        raise ValueError("invalid trusted sandbox settings")
    preference = settings.get("backend", "macos-seatbelt")
    strict = settings.get("strict_network", False)
    if preference not in ("macos-seatbelt", "srt") or type(strict) is not bool:
        raise ValueError("invalid trusted sandbox selection")
    domains = _domains(settings.get("allowed_domains", ()))
    fallback = None
    if preference == "srt" or strict or domains:
        if sys.platform not in {"darwin", "linux"}:
            raise SandboxUnavailable("srt_platform_unsupported")
        candidate = _find_srt(seatbelt)
        if candidate is not None:
            backend = SrtSandboxBackend(
                seatbelt.worktree,
                seatbelt.cache,
                seatbelt.runtime_read,
                seatbelt.executable_dirs,
                seatbelt.gateway,
                executable=candidate,
                client_scope=client_scope,
                allowed_domains=domains,
            )
            try:
                receipt = subprocess.run(
                    (str(backend.executable), "--version"),
                    cwd=seatbelt.cache,
                    env={"PATH": _tool_path(seatbelt), "HOME": str(seatbelt.cache)},
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    timeout=5,
                    check=True,
                )
            except (OSError, subprocess.SubprocessError):
                raise SandboxUnavailable("srt_version_probe_failed") from None
            if receipt.stdout.strip() != SRT_VERSION.encode():
                raise SandboxUnavailable("srt_unsupported_version")
            return SandboxSelection(backend, "srt")
        if strict:
            raise SandboxUnavailable("srt_required_but_missing")
        fallback = "srt_missing"
    if sys.platform != "darwin":
        raise SandboxUnavailable("macos_seatbelt_unavailable")
    return SandboxSelection(seatbelt, "macos-seatbelt", fallback)
