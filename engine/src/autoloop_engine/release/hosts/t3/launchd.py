"""Local Engine and T3 release adapter for the independent workspace host."""

import ast
import json
import os
import plistlib
import signal
import sqlite3
import subprocess
import sys
import tempfile
from contextlib import closing
from pathlib import Path
from time import monotonic, sleep
from types import SimpleNamespace
from urllib.parse import urlsplit
from urllib.request import ProxyHandler, build_opener

from ...contracts import FULL_OID, PackagePending
from . import t3_server

_ADDITIVE_ENGINE_MIGRATIONS = {(6, 7), (7, 8)}


def prepare_bounded(plan, ctx, directory, timeout):
    """Give native preparation the same phase budget as a registered command."""
    argv = [sys.executable, "-m", __name__]
    # Build tools may launch helpers. The entire prepare process group owns the budget.
    with subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
                          start_new_session=True) as process:
        try:
            output, _ = process.communicate(json.dumps([plan, ctx, str(directory)]), timeout=min(timeout, 890))
            if process.returncode:
                raise subprocess.CalledProcessError(process.returncode, argv, output)
            result = json.loads(output)
        except BaseException:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            raise
    if result.get("pending"):
        raise PackagePending(result["pending"])
    return result


def _run(*argv, **options):
    return subprocess.run(argv, text=True, capture_output=True, timeout=8, check=True, **options).stdout


def _agents(plan):
    return [Path(file).resolve(strict=True) for file in plan["launchd"]["agents"]]


def _domain():
    return f"gui/{os.getuid()}"


def _launch_info(file):
    config = plistlib.loads(file.read_bytes())
    label = config["Label"]
    output = _run("/bin/launchctl", "print", f"{_domain()}/{label}")
    properties = dict(line.strip().split(" = ", 1) for line in output.splitlines() if " = " in line)
    directory = config["WorkingDirectory"]
    if properties.get("working directory") != directory:
        raise ValueError("loaded service differs from its registered release directory")
    return Path(directory), int(properties["pid"])


def _owns_listener(pid, port):
    listeners = _run("/usr/sbin/lsof", "-nP", "-t", f"-iTCP:{port}", "-sTCP:LISTEN")
    listening = set(listeners.split())
    for listener in listening:
        child = int(listener)
        while child > 1 and child != pid:
            child = int(_run("/bin/ps", "-o", "ppid=", "-p", str(child)).strip())
        if child != pid:
            return False
    return bool(listening)


def health(plan, ctx, _directory):
    settings = plan["launchd"]
    deadline = monotonic() + 10
    while True:
        try:
            info = [_launch_info(file) for file in _agents(plan)]
            directories = {directory for directory, _ in info}
            if len(directories) != 1:
                raise ValueError("release services disagree on the active version")
            directory = directories.pop()
            commit = (directory / t3_server.MARKER).read_text().strip()
            root = Path(settings["releases_dir"]).resolve(strict=True)
            if directory.parent != root or directory not in (root / commit, root / commit[:12]) or not FULL_OID.fullmatch(commit):
                raise ValueError("active service is missing its exact release marker")
            url = settings["health_url"]
            target, probe = urlsplit(ctx["target"]["entrypoint"]), urlsplit(url)
            if (probe.scheme, probe.hostname, probe.port) != (target.scheme, target.hostname, target.port):
                raise ValueError("health readback must use the target service")
            with build_opener(ProxyHandler({})).open(url, timeout=2) as response:
                page = response.read(1_000_001) if settings["component"] == "t3" else response.read(1)
                if response.status != 200 or response.geturl() != url or not page:
                    raise ValueError("target health readback is not ready")
                if settings["component"] == "t3" and page != (directory / "apps/web/dist/index.html").read_bytes():
                    raise ValueError("workbench is not serving the selected web build")
            if not _owns_listener(info[0][1], probe.port):
                raise ValueError("target listener is not owned by its registered service")
            return {"target": ctx["target"], "commit": commit}
        except (OSError, ValueError, KeyError, subprocess.SubprocessError):
            if monotonic() >= deadline:
                raise
            sleep(0.25)


def quiescent(plan, ctx, _directory):
    settings = plan["launchd"]
    ledger = Path(ctx["ledger"]).resolve(strict=True)
    active = None
    if settings["component"] == "t3":
        t3 = Path(settings["sessions_db"]).resolve(strict=True)
        with closing(sqlite3.connect(t3.as_uri() + "?mode=ro", uri=True)) as db:
            active = db.execute("""SELECT 1 FROM orchestration_v2_projection_runs
                WHERE status IN ('preparing','queued','starting','running','waiting') LIMIT 1""").fetchone()
    with closing(sqlite3.connect(ledger.as_uri() + "?mode=ro", uri=True)) as db:
        native = db.execute("""SELECT 1 FROM runs WHERE dispatch_state IN
            ('intent_written','spawned','running','frozen_unreconciled') LIMIT 1""").fetchone()
    return {"idle": not active and not native}


def prepare(plan, ctx, directory):
    settings = plan["launchd"]
    releases = Path(settings["releases_dir"]).resolve(strict=True)
    commit, repo = ctx["commit"], Path(ctx["repo"])
    engine = settings["component"] == "engine"
    destination = releases / (commit[:12] if engine else commit)
    if not destination.exists():
        staging = Path(settings["staging_dir"]).resolve()
        if engine:
            with tempfile.TemporaryDirectory(prefix="engine-release-", dir=releases) as stage:
                payload = Path(stage) / "release"
                payload.mkdir()
                with subprocess.Popen(["git", "-C", str(repo), "archive", commit], stdout=subprocess.PIPE) as archive:
                    subprocess.run(["/usr/bin/tar", "-xf", "-", "-C", str(payload)],
                                   stdin=archive.stdout, check=True, timeout=60)
                    if archive.wait(timeout=5):
                        raise ValueError("Engine release archive failed")
                (payload / t3_server.MARKER).write_text(commit + "\n")
                t3_server._claim_directory(payload, destination)
        else:
            args = SimpleNamespace(repo=repo, candidate=commit, launch_agent=_agents(plan)[0],
                                   staging_dir=staging, prewarmed=None, integrated_tip=commit,
                                   include_web=True, allow_integrated_ancestor=True)
            tree = t3_server._tree(repo, commit)
            package = settings.get("prepared_packages", {}).get(tree)
            if package:
                args.package = Path(package)
                if not (args.package / "manifest.json").is_file():
                    raise PackagePending("waiting for the registered T3 build")
                t3_server.finalize(args, releases)
            else:
                _prepare_t3(plan, ctx, directory, args, releases, destination)
    _validate_release(destination, repo, commit, engine=engine)
    result = {"commit": commit, "release": str(destination)}
    if engine:
        with closing(sqlite3.connect(Path(ctx["ledger"]).as_uri() + "?mode=ro", uri=True)) as db:
            live_schema = db.execute("PRAGMA user_version").fetchone()[0]
        tree = ast.parse((destination / "src/autoloop_engine/db/schema.py").read_text())
        expected = next((ast.literal_eval(node.value) for node in tree.body if isinstance(node, ast.Assign)
                         and any(isinstance(name, ast.Name) and name.id == "SCHEMA_VERSION" for name in node.targets)), None)
        # The task brief and task notes are additive. Keep their data on rollback
        # and restore the previous Engine's schema marker.
        if expected != live_schema and (live_schema, expected) not in _ADDITIVE_ENGINE_MIGRATIONS:
            raise ValueError("Engine schema change has no supported rollback")
        result["schema_before"] = live_schema
        result["schema_after"] = expected
    return result


def _prepare_t3(plan, ctx, directory, args, releases, destination):
    settings = plan["launchd"]
    pointer = directory / "prewarm.json"
    package = settings.get("prewarmed_package") or (
        json.loads(pointer.read_text())["package"] if pointer.exists() else None
    )
    result = None
    if package:
        try:
            args.prewarmed = Path(package)
            result = t3_server.prepare(args, releases)
        except (FileNotFoundError, t3_server.FullBuildRequired):
            args.prewarmed = None
    try:
        result = result or t3_server.prepare(args, releases)
        args.package = Path(result["package"])
        t3_server.finalize(args, releases)
    except t3_server.FullBuildRequired:
        build = settings.get("full_build")
        if not build:
            raise
        staging = t3_server._staging_directory(args.staging_dir, releases)
        with tempfile.TemporaryDirectory(prefix="t3-full-build-", dir=staging) as stage:
            payload = Path(stage) / destination.name
            subprocess.run(build, input=json.dumps({**ctx, "destination": str(payload)}),
                           text=True, cwd=directory, check=True, timeout=850)
            _validate_release(payload, args.repo, ctx["commit"], engine=False)
            t3_server._claim_directory(payload, destination)


def _validate_release(destination, repo, commit, *, engine):
    if (destination / t3_server.MARKER).read_text().strip() != commit or destination.resolve() != destination:
        raise ValueError("prepared release marker does not match its integrated commit")
    if not engine:
        manifest = json.loads((destination / t3_server.BUNDLE_MANIFEST).read_text())
        bundle = t3_server._bundle(destination)
        if manifest != t3_server._bundle_manifest(t3_server._tree(repo, commit), bundle):
            raise ValueError("prepared T3 bundle differs from its integrated manifest")
        if t3_server.read_reference(destination) is not None:
            t3_server.dependency_provider(destination.parent, destination)
        elif (destination / t3_server.PNPM_STORE).is_symlink():
            raise ValueError("prepared T3 dependency store is not registered")


def _write(path, contents):
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as stream:
        temporary = Path(stream.name)
        try:
            stream.write(contents)
            stream.flush()
            os.fsync(stream.fileno())
            os.replace(temporary, path)
        finally:
            temporary.unlink(missing_ok=True)


def _reload(updates, before_start=None):
    for file, before, _ in reversed(updates):
        label = plistlib.loads(before)["Label"]
        service = f"{_domain()}/{label}"
        running = subprocess.run(["/bin/launchctl", "print", service], capture_output=True, timeout=8)
        if running.returncode == 0:
            _run("/bin/launchctl", "bootout", "--wait", service)
    if before_start:
        before_start()
    for file, _, after in updates:
        _write(file, after)
        _run("/bin/launchctl", "bootstrap", _domain(), str(file))


def activate(plan, ctx, directory):
    if not quiescent(plan, ctx, directory)["idle"]:
        raise ValueError("workbench has a new active session")
    release = Path(ctx["prepared"]["release"])
    if plan["launchd"]["component"] == "t3" and t3_server.read_reference(release) is not None:
        t3_server.dependency_provider(release.parent, release)
    backup = directory / (ctx["attempt"] + ".services")
    backup.mkdir(mode=0o700, exist_ok=True)
    source = ctx["ledger"] if plan["launchd"]["component"] == "engine" else plan["launchd"]["sessions_db"]
    with closing(sqlite3.connect(Path(source).as_uri() + "?mode=ro", uri=True)) as live:
        with closing(sqlite3.connect(backup / "database-before.sqlite3")) as snapshot:
            live.backup(snapshot)
            if snapshot.execute("PRAGMA quick_check").fetchone() != ("ok",):
                raise ValueError("pre-release state backup did not pass integrity check")
    updates = []
    for file in _agents(plan):
        before = file.read_bytes()
        _write(backup / file.name, before)
        config = plistlib.loads(before)
        config["WorkingDirectory"] = str(release)
        argv = config["ProgramArguments"]
        if plan["launchd"]["component"] == "engine":
            argv[argv.index("--with-editable") + 1] = str(release)
        else:
            argv[1] = str(release / t3_server.BUNDLE_ENTRY)
        updates.append((file, before, plistlib.dumps(config)))
    _reload(updates)
    return {"status": "activated"}


def rollback(plan, ctx, directory):
    backup = directory / (ctx["attempt"] + ".services")
    assets = [(file, backup / file.name) for file in _agents(plan)]
    if all(saved.exists() for _, saved in assets):
        def restore_schema():
            prepared = ctx["prepared"]
            before, after = prepared.get("schema_before"), prepared.get("schema_after")
            if (before, after) not in _ADDITIVE_ENGINE_MIGRATIONS:
                return
            with closing(sqlite3.connect(ctx["ledger"])) as db, db:
                version = db.execute("PRAGMA user_version").fetchone()[0]
                if version == after:
                    db.execute(f"PRAGMA user_version = {before}")
                elif version != before:
                    raise ValueError("Engine rollback encountered an unexpected schema version")

        _reload([(file, saved.read_bytes(), saved.read_bytes()) for file, saved in assets], restore_schema)
    return {"status": "restored"}


PHASES = {name: callback for name, callback in (
    ("health", health), ("quiescent", quiescent), ("prepare", prepare), ("activate", activate), ("rollback", rollback)
)}


if __name__ == "__main__":
    plan, context, directory = json.load(sys.stdin)
    try:
        result = prepare(plan, context, Path(directory))
    except PackagePending as error:
        result = {"pending": str(error)}
    print(json.dumps(result))
