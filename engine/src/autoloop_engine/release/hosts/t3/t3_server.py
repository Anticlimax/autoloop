"""Prepare T3 releases and coordinate the switch on the trusted local host."""

import argparse
import contextlib
import ctypes
import fcntl
import hashlib
import json
import os
import plistlib
import re
import shutil
import sqlite3
import stat
import subprocess
import sys
import tempfile
from pathlib import Path
from time import monotonic

from ....db.ledger import Ledger
from ....merge.worktree import INTEGRATION_REF, _git, _git_argv, _git_env
from ...contracts import FULL_OID
from ...drain import DEFAULT_SECONDS, MAX_SECONDS, release_drain
from ...gc import gc_releases, run_gc
from ...gc_support import release_lock
from .t3_dependencies import (
    DEPENDENCY_REFERENCE,
    PNPM_STORE,
    dependency_provider,
    read_reference,
)

FORMAT_VERSION = 1
MARKER = "AUTOOLOOP_RELEASE"
SERVER_SOURCE = Path("apps/server/src")
WEB_SOURCE = Path("apps/web/src")
SOURCE_ENTRY = SERVER_SOURCE / "bin.ts"
BUNDLE_ENTRY = Path("apps/server/dist/bin.mjs")
BUNDLE_MANIFEST = "AUTOOLOOP_SERVER_BUNDLE.json"
SOURCE_SUFFIXES = {".ts", ".tsx", ".mts", ".cts", ".js", ".jsx", ".mjs", ".cjs"}
MODES = {"100644": 0o644, "100755": 0o755}


class FullBuildRequired(ValueError):
    pass


def _commit(repo, value):
    if not FULL_OID.fullmatch(value):
        raise FullBuildRequired("a full Git commit ID is required")
    resolved = _git(
        repo, "rev-parse", "--verify", "--end-of-options", f"{value}^{{commit}}"
    )
    if resolved.stdout.strip() != value:
        raise FullBuildRequired("the ID must identify a commit")
    return value


def _tree(repo, commit):
    return _git(repo, "rev-parse", f"{commit}^{{tree}}").stdout.strip()


def _regular(path):
    if path.parent.resolve() != path.parent or not stat.S_ISREG(path.lstat().st_mode):
        raise FullBuildRequired(f"expected a regular file: {path}")
    return path


def _sha256(path):
    with _regular(path).open("rb") as file:
        return hashlib.file_digest(file, "sha256").hexdigest()


def _bundle(release):
    entry = release / BUNDLE_ENTRY
    digest = _sha256(entry)
    if entry.stat().st_size == 0:
        raise FullBuildRequired("T3 server bundle entrypoint is empty")
    # bin.mjs loads sibling chunks. Bind their names and bytes as well.
    dist = entry.parent
    files = {}
    for path in sorted(dist.rglob("*")):
        if not path.is_symlink() and path.is_dir():
            continue
        files[path.relative_to(dist).as_posix()] = (
            digest if path == entry else _sha256(path)
        )
    return {
        "entrypoint": BUNDLE_ENTRY.as_posix(),
        "sha256": digest,
        "dist_sha256": hashlib.sha256(json.dumps(files, sort_keys=True).encode()).hexdigest(),
    }


def _bundle_manifest(tree, bundle):
    return {"format_version": FORMAT_VERSION, "tree": tree, "bundle": bundle}


def _launch_node(argv, releases):
    node = Path(argv[0])
    if (
        not node.is_absolute()
        or node.is_relative_to(releases)
        or not re.fullmatch(r"node(?:-[0-9]+\.[0-9]+\.[0-9]+)?", node.name)
    ):
        raise FullBuildRequired("bundled T3 requires an absolute local Node executable")
    identity = _regular(node).stat()
    if (
        identity.st_uid not in {0, os.geteuid()}
        or identity.st_mode & 0o022
        or not os.access(node, os.X_OK)
    ):
        raise FullBuildRequired("bundled T3 Node executable is not trusted")
    return str(node)


def _baseline(repo, launch_agent, releases):
    config = plistlib.loads(launch_agent.read_bytes())
    release = Path(config["WorkingDirectory"])
    if release.parent != releases or release.resolve(strict=True) != release:
        raise FullBuildRequired(
            "active T3 release is outside the formal release directory"
        )
    argv = config["ProgramArguments"]
    if (
        not isinstance(argv, list)
        or len(argv) < 2
        or config.get("Program", argv[0]) != argv[0]
        or argv[1] not in (str(release / SOURCE_ENTRY), str(release / BUNDLE_ENTRY))
    ):
        raise FullBuildRequired("active T3 must run a standard release entrypoint")
    _regular(Path(argv[1]))
    commit = _commit(repo, _regular(release / MARKER).read_text().strip())
    if (
        release.name != commit
        or not all(
            (release / name).is_dir()
            for name in ("node_modules", "apps/server/node_modules", "apps/web/dist")
        )
        or not (release / "apps/web/dist/index.html").is_file()
    ):
        raise FullBuildRequired(
            "active T3 release is missing its marker or built assets"
        )
    identity = release.stat()
    baseline = {
        "path": str(release),
        "commit": commit,
        "device": identity.st_dev,
        "inode": identity.st_ino,
    }
    if argv[1] == str(release / BUNDLE_ENTRY):
        baseline["node"] = _launch_node(argv, releases)
        baseline["bundle"] = _bundle(release)
        receipt = release / BUNDLE_MANIFEST
        if (receipt.exists() or receipt.is_symlink()) and json.loads(
            _regular(receipt).read_text()
        ) != _bundle_manifest(_tree(repo, commit), baseline["bundle"]):
            raise FullBuildRequired("active T3 bundle differs from its release manifest")
    return baseline


def _source_changes(repo, base, candidate, *, include_web=False):
    fields = _git(
        repo,
        "diff-tree",
        "-r",
        "--no-commit-id",
        "--no-renames",
        "--no-abbrev",
        "--raw",
        "-z",
        base,
        candidate,
    ).stdout.split("\0")[:-1]
    changes = []
    for entry, name in zip(fields[::2], fields[1::2], strict=True):
        old_mode, new_mode, _, blob, status = entry[1:].split()
        path = Path(name)
        server_source = path.is_relative_to(SERVER_SOURCE) and path.suffix in SOURCE_SUFFIXES
        web_source = (include_web and path.is_relative_to(WEB_SOURCE)
                      and path.suffix in SOURCE_SUFFIXES | {".css", ".json"})
        if (
            not (server_source or web_source)
            or status not in {"A", "M", "D"}
            or old_mode not in MODES.keys() | {"000000"}
            or new_mode not in MODES.keys() | {"000000"}
        ):
            raise FullBuildRequired(f"change requires a full build: {name}")
        changes.append((path, old_mode, new_mode, blob))
    if not changes:
        raise FullBuildRequired("there are no T3 server source changes")
    return changes


def _apply_sources(repo, snapshot, changes):
    # Delete first to handle tracked renames and file/directory transitions.
    for name, old_mode, _, _ in changes:
        if old_mode == "000000":
            continue
        path = snapshot / name
        if path.parent.resolve() != path.parent or not stat.S_ISREG(
            path.lstat().st_mode
        ):
            raise FullBuildRequired(
                f"active release is missing a regular source file: {name}"
            )
        path.unlink()
        for parent in path.parents:
            if parent in (snapshot / SERVER_SOURCE, snapshot / WEB_SOURCE) or any(parent.iterdir()):
                break
            parent.rmdir()

    for name, _, new_mode, blob in changes:
        if new_mode == "000000":
            continue
        path = snapshot / name
        if path.parent.resolve() != path.parent:
            raise FullBuildRequired(f"source parent is a symlink: {name}")
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("xb") as out:
            subprocess.run(
                _git_argv(repo, "cat-file", "blob", blob),
                env=_git_env(),
                stdout=out,
                check=True,
                timeout=60,
            )
        path.chmod(MODES[new_mode])


def _verify_sources(repo, snapshot, candidate, source):
    entries = _git(repo, "ls-tree", "-r", "-z", candidate, "--", str(source))
    expected = set()
    for entry in entries.stdout.split("\0")[:-1]:
        metadata, name = entry.split("\t", 1)
        mode, kind, blob = metadata.split()
        if kind != "blob" or mode not in MODES:
            raise FullBuildRequired(f"unsupported T3 server source: {name}")
        path = _regular(snapshot / name)
        data = path.read_bytes()
        algorithm = "sha1" if len(blob) == 40 else "sha256"
        digest = hashlib.new(algorithm, f"blob {len(data)}\0".encode())
        digest.update(data)
        if digest.hexdigest() != blob or bool(path.stat().st_mode & stat.S_IXUSR) != (
            mode == "100755"
        ):
            raise FullBuildRequired(f"snapshot differs from candidate source: {name}")
        expected.add(path)
    actual = {
        path
        for path in (snapshot / source).rglob("*")
        if path.is_symlink() or not path.is_dir()
    }
    if actual != expected:
        raise FullBuildRequired("snapshot contains unexpected T3 server sources")


def _pack_tool(release, dependency_store=None):
    modules = release / "node_modules"
    package = (modules / "vite-plus").resolve(strict=True)
    if dependency_store is None and package.is_relative_to(modules):
        relative = package.relative_to(release)
    elif dependency_store is not None and package.is_relative_to(dependency_store):
        relative = Path("node_modules/.pnpm") / package.relative_to(dependency_store)
    else:
        raise FullBuildRequired("vite-plus must be installed inside the release")
    manifest = json.loads(_regular(package / "package.json").read_text())
    if manifest.get("name") != "vite-plus" or not manifest.get("version"):
        raise FullBuildRequired("the installed vite-plus package has no version")
    cli = package / "bin/vp"
    return relative / "bin/vp", manifest["version"], _sha256(cli)


def _build_command(node, snapshot, cli, action, protected):
    command = [node, snapshot / cli, action]
    if protected is not None:
        profile = f'(version 1) (allow default) (deny file-write* (subpath {json.dumps(str(protected))}))'
        command = ["/usr/bin/sandbox-exec", "-p", profile, *command]
    return command


def _pack_server(repo, snapshot, baseline, candidate, dependency_store=None, protected=None):
    if _bundle(snapshot) != baseline["bundle"]:
        raise FullBuildRequired("snapshot bundle differs from the prewarmed baseline")
    _verify_sources(repo, snapshot, candidate, SERVER_SOURCE)
    tool = _pack_tool(snapshot, dependency_store)
    if tool != _pack_tool(Path(baseline["path"]), dependency_store):
        raise FullBuildRequired("snapshot does not use the formal vite-plus package")
    cli, _, _ = tool
    manifest = json.loads(_git(repo, "show", f"{candidate}:package.json").stdout)
    version = manifest["engines"]["node"]
    node = baseline["node"]
    with tempfile.TemporaryDirectory(
        prefix="t3-pack-node-", dir=snapshot.parent
    ) as shim:
        Path(shim, "node").symlink_to(node)
        env = {"PATH": shim + os.pathsep + os.defpath, "HOME": str(Path.home())}
        result = subprocess.run(
            [node, "--version"],
            env=env,
            capture_output=True,
            text=True,
            check=True,
            timeout=10,
        )
        if result.stdout.strip() != f"v{version}":
            raise FullBuildRequired(f"T3 server pack requires Node {version}")
        # Remove the copied output so a failed or incomplete pack cannot pass as fresh.
        shutil.rmtree(snapshot / BUNDLE_ENTRY.parent)
        (snapshot / BUNDLE_MANIFEST).unlink(missing_ok=True)
        subprocess.run(
            _build_command(node, snapshot, cli, "pack", protected),
            cwd=snapshot / SERVER_SOURCE.parent,
            env=env,
            stdout=sys.stderr,
            check=True,
            timeout=180,
        )
    return _bundle(snapshot)


def _build_web(repo, snapshot, baseline, candidate, dependency_store=None, protected=None):
    _verify_sources(repo, snapshot, candidate, WEB_SOURCE)
    tool = _pack_tool(snapshot, dependency_store)
    if tool != _pack_tool(Path(baseline["path"]), dependency_store):
        raise FullBuildRequired("snapshot does not use the formal vite-plus package")
    cli, _, _ = tool
    node = baseline["node"]
    web = snapshot / WEB_SOURCE.parent
    with tempfile.TemporaryDirectory(prefix="t3-web-node-", dir=snapshot.parent) as shim:
        Path(shim, "node").symlink_to(node)
        env = {
            "PATH": shim + os.pathsep + os.defpath,
            "HOME": str(Path.home()),
            "APP_VERSION": json.loads((web / "package.json").read_text())["version"],
            "T3CODE_WEB_SOURCEMAP": "false",
        }
        shutil.rmtree(web / "dist")
        subprocess.run(_build_command(node, snapshot, cli, "build", protected), cwd=web, env=env,
                       stdout=sys.stderr, check=True, timeout=300)
    return _sha256(_regular(web / "dist" / "index.html"))


def _claim_directory(snapshot, destination):
    # The full-build path may publish the same commit concurrently.
    libc = ctypes.CDLL(None, use_errno=True)
    source, target = os.fsencode(snapshot), os.fsencode(destination)
    if sys.platform == "darwin":
        result = libc.renamex_np(source, target, 0x4)  # RENAME_EXCL
    elif sys.platform == "linux" and hasattr(libc, "renameat2"):
        result = libc.renameat2(
            -100, source, -100, target, 1
        )  # AT_FDCWD, RENAME_NOREPLACE
    else:
        raise FullBuildRequired("atomic exclusive directory rename is unavailable")
    if result != 0:
        error = ctypes.get_errno()
        raise OSError(error, os.strerror(error), str(destination))


def _require_same_filesystem(directory, releases):
    if directory.stat().st_dev != releases.stat().st_dev:
        raise FullBuildRequired("staging and formal releases must share a filesystem")


def _staging_directory(path, releases):
    staging = path.resolve()
    if staging.is_relative_to(releases):
        raise FullBuildRequired("staging must be outside the formal release directory")
    staging.mkdir(mode=0o700, parents=True, exist_ok=True)
    _require_same_filesystem(staging, releases)
    return staging


def _clone_baseline(baseline, snapshot):
    if sys.platform == "darwin":
        subprocess.run(["/bin/cp", "-cRp", baseline["path"], snapshot], check=True, timeout=180)
    else:
        subprocess.run(["/bin/cp", "-Rp", baseline["path"], snapshot], check=True, timeout=180)


def prewarm(args, releases):
    baseline = _baseline(args.repo, args.launch_agent, releases)
    if (Path(baseline["path"]) / DEPENDENCY_REFERENCE).exists():
        raise FullBuildRequired("registered T3 dependencies already eliminate the cold prewarm")
    staging = _staging_directory(args.staging_dir, releases)
    package = Path(tempfile.mkdtemp(prefix="t3-prewarmed-", dir=staging))
    manifest = {"format_version": FORMAT_VERSION, "baseline": baseline}
    try:
        _clone_baseline(baseline, package / "release")
        if _baseline(args.repo, args.launch_agent, releases) != baseline:
            raise FullBuildRequired("active T3 release changed during prewarm")
        (package / "prewarm.json").write_text(json.dumps(manifest) + "\n")
    except BaseException:
        shutil.rmtree(package)
        raise
    return {"status": "prewarmed", "package": str(package), **manifest}


def _prewarmed_package(path, releases, baseline):
    package = path.resolve(strict=True)
    if package.is_relative_to(releases):
        raise FullBuildRequired(
            "prewarmed package must be outside the formal release directory"
        )
    _require_same_filesystem(package, releases)
    manifest = json.loads((package / "prewarm.json").read_text())
    if manifest.get("format_version") != FORMAT_VERSION:
        raise FullBuildRequired("unsupported prewarmed release format")
    if manifest["baseline"] != baseline:
        raise FullBuildRequired(
            "active T3 release no longer matches the prewarmed baseline"
        )
    return package


def _claim_prewarmed(package):
    try:
        # A failed or interrupted source update must never be retried on this snapshot.
        (package / "consumed").touch(exist_ok=False)
    except FileExistsError as error:
        raise FullBuildRequired("prewarmed package was already consumed") from error
    snapshot = package / "release"
    if not snapshot.is_dir() or snapshot.is_symlink():
        raise FullBuildRequired("prewarmed snapshot is unavailable")


def _browser_baseline_intact(baseline):
    source = Path(baseline["path"])
    identity = source.stat()
    return (source.resolve(strict=True) == source
            and (identity.st_dev, identity.st_ino) == (baseline["device"], baseline["inode"])
            and _regular(source / MARKER).read_text().strip() == baseline["commit"]
            and _bundle(source) == baseline["bundle"])


def _prepare_snapshot(args, releases, package, baseline, candidate, changes, *, browser=False,
                      dependency_store=None, protected=None):
    snapshot = package / "release"
    (snapshot / MARKER).unlink()
    _apply_sources(args.repo, snapshot, changes)
    manifest = {
        "format_version": FORMAT_VERSION,
        "candidate": candidate,
        "tree": _tree(args.repo, candidate),
        "baseline": baseline,
    }
    if "bundle" in baseline:
        if any(name.is_relative_to(SERVER_SOURCE) for name, *_ in changes):
            bundle = _pack_server(args.repo, snapshot, baseline, candidate, dependency_store, protected)
        else:
            bundle = _bundle(snapshot)
            if bundle != baseline["bundle"]:
                raise FullBuildRequired("unchanged server bundle differs from the formal baseline")
        manifest["bundle"] = bundle
        (snapshot / BUNDLE_MANIFEST).unlink(missing_ok=True)
        with (snapshot / BUNDLE_MANIFEST).open("x") as receipt:
            json.dump(_bundle_manifest(manifest["tree"], bundle), receipt)
            receipt.write("\n")
    if any(name.is_relative_to(WEB_SOURCE) for name, *_ in changes):
        if "bundle" not in baseline:
            raise FullBuildRequired("web source release requires the bundled T3 base")
        manifest["web_index"] = _build_web(args.repo, snapshot, baseline, candidate, dependency_store, protected)
    elif "bundle" in baseline:
        manifest["web_index"] = _sha256(_regular(snapshot / "apps/web/dist/index.html"))
    if browser:
        if not _browser_baseline_intact(baseline):
            raise FullBuildRequired("pinned T3 release changed during browser preparation")
    elif _baseline(args.repo, args.launch_agent, releases) != baseline:
        raise FullBuildRequired("active T3 release changed during preparation")
    if protected is not None:
        _, manifest["dependencies"] = dependency_provider(releases, snapshot)
    # A browser snapshot can share installed packages and must never be finalized.
    draft = package / "manifest.tmp"
    draft.write_text(json.dumps(manifest) + "\n")
    draft.rename(package / ("browser-manifest.json" if browser else "manifest.json"))
    return {"status": "prepared", "package": str(package), **manifest}


def prepare(args, releases):
    candidate = _commit(args.repo, args.candidate)
    baseline = _baseline(args.repo, args.launch_agent, releases)
    package = None
    if args.prewarmed is not None:
        package = _prewarmed_package(args.prewarmed, releases, baseline)
    changes = _source_changes(args.repo, baseline["commit"], candidate, include_web=getattr(args, "include_web", False))
    if package is not None:
        _claim_prewarmed(package)
        return _prepare_snapshot(args, releases, package, baseline, candidate, changes)

    staging = _staging_directory(args.staging_dir, releases)
    if getattr(args, "include_web", False) and "bundle" in baseline:
        if not (Path(baseline["path"]) / PNPM_STORE).is_dir():
            raise FullBuildRequired("native T3 preparation requires a published pnpm store")
        return _prepare_retained(args, releases, staging, baseline, candidate, changes)
    package = Path(tempfile.mkdtemp(prefix="t3-prepared-", dir=staging))
    try:
        _clone_baseline(baseline, package / "release")
        return _prepare_snapshot(args, releases, package, baseline, candidate, changes)
    except BaseException:
        shutil.rmtree(package)
        raise


def _prepare_retained(args, releases, staging, baseline, candidate, changes):
    if sys.platform != "darwin":
        raise FullBuildRequired("registered T3 dependencies require macOS build isolation")
    tree = _tree(args.repo, candidate)
    source = Path(baseline["path"])
    store, reference = dependency_provider(releases, source)
    key = hashlib.sha256(json.dumps([baseline, tree, reference], sort_keys=True).encode()).hexdigest()
    package = staging / f"t3-native-{key}"
    package.mkdir(mode=0o700, exist_ok=True)
    if package.resolve(strict=True) != package:
        raise FullBuildRequired("native staging package cannot be redirected")
    fd = os.open(package / "prepare.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "w") as lock:
        # A concurrent prebuild owns the candidate. A later tick can reuse its seal.
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        snapshot = package / "release"
        sealed = package / "manifest.json"
        if sealed.is_file() and snapshot.is_dir():
            try:
                manifest = json.loads(_regular(sealed).read_text())
                if manifest["baseline"] != baseline or manifest["tree"] != tree:
                    raise ValueError("native staging identity changed")
                _verify_prepared(snapshot, releases, manifest)
                if read_reference(snapshot) != reference:
                    raise ValueError("native staging dependency registration changed")
            except (OSError, ValueError, KeyError):
                sealed.unlink()
            else:
                return {"status": "prepared", "package": str(package), **manifest, "reused": True}
        sealed.unlink(missing_ok=True)
        if snapshot.exists():
            # An interrupted build has no seal. Discard only its small local snapshot.
            shutil.rmtree(snapshot)
        started = monotonic()
        _browser_snapshot(source, snapshot, store)
        (snapshot / DEPENDENCY_REFERENCE).write_text(json.dumps(reference) + "\n")
        print(f"native package inputs ready in {monotonic() - started:.2f}s", file=sys.stderr, flush=True)
        result = _prepare_snapshot(args, releases, package, baseline, candidate, changes,
                                   dependency_store=store, protected=releases)
        print(f"native package ready in {monotonic() - started:.2f}s", file=sys.stderr, flush=True)
        return result


def _browser_snapshot(source, snapshot, store=None):
    """Keep workspace links and caches local while borrowing the published pnpm store."""
    local_store = source / PNPM_STORE
    store = local_store if store is None else store
    if store.resolve(strict=True) != store or not store.is_dir():
        raise FullBuildRequired("browser snapshot requires the published pnpm virtual store")
    module_paths = []

    def skip_modules(directory, names):
        if "node_modules" in names:
            module_paths.append(Path(directory).relative_to(source) / "node_modules")
        return {name for name in names if name in ("node_modules", ".git")}

    shutil.copytree(source, snapshot, symlinks=True, ignore=skip_modules)
    for path in module_paths:
        modules = source / path
        if modules.is_symlink() or not modules.is_dir():
            raise FullBuildRequired(f"unsupported published dependency directory: {path}")
        target = snapshot / path
        shutil.copytree(modules, target, symlinks=True, ignore=shutil.ignore_patterns(
            ".pnpm", ".vite*", ".cache", ".tmp",
        ))
        if modules == local_store.parent:
            (target / store.name).symlink_to(store, target_is_directory=True)
    return store


def prepare_browser(args, releases):
    """Prepare a host-only browser package for a pinned candidate or merge tree."""
    candidate = _commit(args.repo, args.candidate)
    baseline = _baseline(args.repo, args.launch_agent, releases)
    if "bundle" not in baseline:
        raise FullBuildRequired("browser preparation requires a bundled T3 base")
    changes = [] if _tree(args.repo, baseline["commit"]) == _tree(args.repo, candidate) else (
        _source_changes(args.repo, baseline["commit"], candidate, include_web=True)
    )
    started = monotonic()
    dependency_store = None
    if args.prewarmed is None:
        staging = _staging_directory(args.staging_dir, releases)
        package = Path(tempfile.mkdtemp(prefix="t3-browser-", dir=staging))
        source = Path(baseline["path"])
        if read_reference(source) is not None:
            dependency_store, _ = dependency_provider(releases, source)
        dependency_store = _browser_snapshot(source, package / "release", dependency_store)
    else:
        package = _prewarmed_package(args.prewarmed, releases, baseline)
        _claim_prewarmed(package)
    print(f"browser package inputs ready in {monotonic() - started:.2f}s", file=sys.stderr, flush=True)
    started = monotonic()
    result = _prepare_snapshot(args, releases, package, baseline, candidate, changes,
                               browser=True, dependency_store=dependency_store)
    print(f"browser package build ready in {monotonic() - started:.2f}s", file=sys.stderr, flush=True)
    return result


@contextlib.contextmanager
def browser_scratch(staging):
    """Stop the isolated services before leaving this scope; remove their files off the check clock."""
    scratch = Path(tempfile.mkdtemp(prefix="t3-browser-check-", dir=staging))
    try:
        yield scratch
    finally:
        try:
            subprocess.Popen(
                [sys.executable, "-c", "import shutil, sys; shutil.rmtree(sys.argv[1])", scratch],
                stdin=subprocess.DEVNULL, stdout=sys.stderr, stderr=sys.stderr, start_new_session=True,
            )
        except OSError as error:
            print(f"browser cleanup could not be queued for {scratch}: {error}", file=sys.stderr, flush=True)
        else:
            print(f"browser cleanup queued for {scratch}", file=sys.stderr, flush=True)


def _verify_prepared(snapshot, releases, manifest):
    if manifest.get("format_version") != FORMAT_VERSION:
        raise FullBuildRequired("unsupported prepared release format")
    if not snapshot.is_dir() or snapshot.is_symlink():
        raise FullBuildRequired("prepared snapshot is unavailable")
    bundle = manifest.get("bundle")
    if "bundle" in manifest["baseline"]:
        receipt = _regular(snapshot / BUNDLE_MANIFEST)
        if bundle is None or json.loads(receipt.read_text()) != _bundle_manifest(
            manifest["tree"], bundle
        ):
            raise FullBuildRequired("prepared T3 bundle manifest is missing or changed")
        if _bundle(snapshot) != bundle:
            raise FullBuildRequired("prepared T3 bundle fingerprint changed")
    elif bundle is not None:
        raise FullBuildRequired("prepared release changes the T3 entrypoint mode")
    if manifest.get("web_index") and _sha256(snapshot / "apps/web/dist/index.html") != manifest["web_index"]:
        raise FullBuildRequired("prepared web index differs from the built artifact")
    reference = read_reference(snapshot)
    if "dependencies" in manifest and manifest["dependencies"] != reference:
        raise FullBuildRequired("prepared T3 dependency registration differs from its seal")
    if reference is not None:
        dependency_provider(releases, snapshot, reference)
    elif (snapshot / PNPM_STORE).is_symlink():
        raise FullBuildRequired("prepared T3 dependency store is not registered")


def finalize(args, releases):
    integrated = _commit(args.repo, args.integrated_tip)

    def admitted():
        tip = _git(args.repo, "rev-parse", "--verify", INTEGRATION_REF).stdout.strip()
        return tip == integrated or (getattr(args, "allow_integrated_ancestor", False)
                                     and _git(args.repo, "merge-base", "--is-ancestor",
                                              integrated, tip, check=False).returncode == 0)

    if not admitted():
        raise FullBuildRequired(
            "the requested commit is not the formal integration tip"
        )
    package = args.package.resolve(strict=True)
    if package.is_relative_to(releases):
        raise FullBuildRequired(
            "prepared package must be outside the formal release directory"
        )
    snapshot = package / "release"
    destination = releases / integrated
    # The provider pin becomes visible at the same atomic rename as the release.
    with release_lock(releases), _regular(package / "manifest.json").open() as file:
        fcntl.flock(file, fcntl.LOCK_EX)
        manifest = json.load(file)
        if manifest.get("format_version") != FORMAT_VERSION:
            raise FullBuildRequired("unsupported prepared release format")
        if _tree(args.repo, integrated) != manifest["tree"]:
            raise FullBuildRequired(
                "integrated Git tree differs from the prepared candidate"
            )
        if destination.exists() or destination.is_symlink():
            raise FullBuildRequired("formal release directory already exists")
        if _baseline(args.repo, args.launch_agent, releases) != manifest["baseline"]:
            raise FullBuildRequired(
                "active T3 release no longer matches the prepared baseline"
            )
        _verify_prepared(snapshot, releases, manifest)
        bundle = manifest.get("bundle")
        # Only the release marker depends on the merge commit identity.
        marker_path = snapshot / MARKER
        fd = os.open(
            marker_path, os.O_CREAT | os.O_WRONLY | os.O_TRUNC | os.O_NOFOLLOW, 0o644
        )
        with os.fdopen(fd, "w") as marker:
            marker.write(integrated + "\n")
        try:
            if not admitted():
                raise FullBuildRequired(
                    "formal integration tip changed during finalization"
                )
            if (
                _baseline(args.repo, args.launch_agent, releases)
                != manifest["baseline"]
            ):
                raise FullBuildRequired("active T3 release changed during finalization")
            _claim_directory(snapshot, destination)
        except BaseException:
            marker_path.unlink(missing_ok=True)
            raise
    result = {
        "status": "finalized",
        "release": str(destination),
        "commit": integrated,
        "tree": manifest["tree"],
    }
    if bundle is not None:
        result.update(entrypoint=str(destination / BUNDLE_ENTRY), bundle=bundle)
    gc_preview = bool(getattr(args, "gc_preview", False))
    gc_apply = bool(getattr(args, "gc_apply", False))
    gc_report_env = os.environ.get("AUTOLOOP_RELEASE_GC_REPORT")
    gc_report = getattr(args, "gc_report", None) or (Path(gc_report_env) if gc_report_env else None)
    if gc_preview or gc_apply or gc_report is not None:
        gc_result = gc_releases(
            releases,
            launch_agents=[args.launch_agent],
            keep=getattr(args, "keep_releases", 3),
            dry_run=not gc_apply,
            repo=args.repo,
            pinned_releases=[destination],
        )
        if gc_report is not None:
            gc_report.parent.mkdir(parents=True, exist_ok=True)
            gc_report.write_text(
                json.dumps(gc_result, ensure_ascii=False, indent=2) + "\n",
                encoding="utf-8",
            )
        if gc_preview or gc_apply:
            result["gc"] = gc_result
    return result


def gc_command(args, releases):
    repos = [{"repo_path": args.repo}] if args.include_worktrees and args.repo else []
    result = run_gc(
        release_targets=[("t3", releases, [args.launch_agent], args.repo)],
        repos=repos,
        ledger_path=args.ledger,
        t3_state_dbs=args.t3_state_db,
        keep=args.keep,
        dry_run=not args.apply,
    )
    if args.report_out is not None:
        args.report_out.parent.mkdir(parents=True, exist_ok=True)
        args.report_out.write_text(
            json.dumps(result, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", type=Path, help="T3 Git repository")
    parser.add_argument(
        "--launch-agent", type=Path, help="active formal T3 plist"
    )
    parser.add_argument(
        "--releases-dir", type=Path, help="formal T3 release parent"
    )
    parser.add_argument("--ledger", type=Path, help="existing Engine ledger")
    commands = parser.add_subparsers(dest="command", required=True)
    warm = commands.add_parser("prewarm", help="snapshot the active T3 release")
    warm.add_argument("--staging-dir", type=Path, required=True)
    prep = commands.add_parser(
        "prepare", help="snapshot a committed T3 server candidate"
    )
    prep.add_argument("--candidate", required=True, help="full candidate commit ID")
    prep.add_argument("--include-web", action="store_true", help="prepare formal Web and Server source changes")
    source = prep.add_mutually_exclusive_group(required=True)
    source.add_argument("--staging-dir", type=Path)
    source.add_argument("--prewarmed", type=Path, help="package returned by prewarm")
    claim = commands.add_parser(
        "finalize", help="claim a package for the merged T3 tip"
    )
    claim.add_argument("--package", type=Path, required=True)
    claim.add_argument(
        "--integrated-tip",
        required=True,
        help="full merged commit ID from the release host",
    )
    claim_gc = claim.add_mutually_exclusive_group()
    claim_gc.add_argument(
        "--gc-preview",
        action="store_true",
        help="emit a dry-run release GC preview report after finalization",
    )
    claim_gc.add_argument(
        "--gc-apply",
        action="store_true",
        help="prune expired releases after finalization while keeping <=3",
    )
    claim.add_argument("--keep-releases", type=int, default=3)
    claim.add_argument("--gc-report", type=Path)
    gc_sub = commands.add_parser(
        "gc", help="preview or prune expired T3 releases and merged worktrees"
    )
    gc_sub.add_argument("--ledger", type=Path, default=argparse.SUPPRESS, help="existing Engine ledger")
    gc_mode = gc_sub.add_mutually_exclusive_group()
    gc_mode.add_argument("--dry-run", action="store_true", default=True)
    gc_mode.add_argument("--apply", action="store_true")
    gc_sub.add_argument("--keep", type=int, default=3)
    gc_sub.add_argument("--t3-state-db", action="append", type=Path, default=[])
    gc_sub.add_argument("--include-worktrees", action="store_true")
    gc_sub.add_argument("--report-out", type=Path)
    drain = commands.add_parser("drain", help="hold new T3 launches during the release switch")
    status = commands.add_parser("drain-status", help="read the release window and existing launch reservations")
    undrain = commands.add_parser("undrain", help="release the window for this target")
    for command in (drain, status, undrain):
        command.add_argument("--ledger", type=Path, default=argparse.SUPPRESS, help="existing Engine ledger")
    for command in (drain, undrain):
        command.add_argument("--commit", required=True, help="full target Git commit ID")
    drain.add_argument("--seconds", type=int, default=DEFAULT_SECONDS,
                       help=f"lease duration in seconds (1..{MAX_SECONDS}, default {DEFAULT_SECONDS})")
    args = parser.parse_args()
    if args.command in ("drain", "drain-status", "undrain"):
        if args.ledger is None:
            parser.error("--ledger is required for " + args.command)
        try:
            if not args.ledger.is_file():
                raise ValueError("an existing ledger file is required")
            result = release_drain(Ledger(args.ledger), args.command, commit=getattr(args, "commit", None),
                                   seconds=getattr(args, "seconds", DEFAULT_SECONDS))
        except (OSError, ValueError, RuntimeError, sqlite3.Error) as error:
            print(json.dumps({"status": "error", "reason": str(error)}))
            return 2
        print(json.dumps(result))
        return 0
    if args.command == "gc":
        if not (args.launch_agent and args.releases_dir):
            parser.error("--launch-agent and --releases-dir are required for gc")
        if args.include_worktrees and not args.repo:
            parser.error("--repo is required when --include-worktrees is set")
        try:
            releases = args.releases_dir.resolve(strict=True)
            result = gc_command(args, releases)
        except (
            OSError,
            ValueError,
            sqlite3.Error,
            subprocess.SubprocessError,
            plistlib.InvalidFileException,
        ) as error:
            print(json.dumps({"status": "error", "reason": str(error)}))
            return 2
        print(json.dumps(result, ensure_ascii=False))
        return 0
    if not (args.repo and args.launch_agent and args.releases_dir):
        parser.error("--repo, --launch-agent and --releases-dir are required for " + args.command)
    try:
        releases = args.releases_dir.resolve(strict=True)
        result = {"prewarm": prewarm, "prepare": prepare, "finalize": finalize}[
            args.command
        ](args, releases)
    except (
        OSError,
        ValueError,
        KeyError,
        TypeError,
        subprocess.SubprocessError,
        plistlib.InvalidFileException,
    ) as error:
        print(json.dumps({"status": "full_build_required", "reason": str(error)}))
        return 2
    print(json.dumps(result))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
