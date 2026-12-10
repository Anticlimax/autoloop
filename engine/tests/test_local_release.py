import hashlib
import json
import os
import plistlib
import shutil
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier
from types import SimpleNamespace

import pytest


@pytest.fixture
def t3_release(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()

    def git(*args, input=None):
        return subprocess.check_output(
            ["git", "-C", repo, *args],
            input=input,
            text=True,
        ).strip()

    def write(relative, content):
        path = repo / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content)
        return path

    def commit(message):
        git("add", "-A")
        git("commit", "-qm", message)
        return git("rev-parse", "HEAD")

    git("init", "-q")
    git("config", "user.name", "Release test")
    git("config", "user.email", "release@example.invalid")
    git("config", "core.autocrlf", "false")
    write("package.json", '{"engines": {"node": "26.13.1"}}\n')
    write("apps/server/src/bin.ts", "baseline\n")
    write("apps/server/src/removed/dead.ts", "delete me\n")
    write("apps/web/src/index.ts", "web source\n")
    base = commit("formal baseline")
    git("update-ref", "refs/heads/autoloop/integration", base)
    releases = tmp_path / "formal"
    baseline = releases / base
    baseline.mkdir(parents=True)
    with subprocess.Popen(
        ["git", "-C", repo, "archive", base], stdout=subprocess.PIPE
    ) as archive:
        subprocess.run(
            ["tar", "-xf", "-", "-C", baseline], stdin=archive.stdout, check=True
        )
        assert archive.wait() == 0
    (baseline / "AUTOOLOOP_RELEASE").write_text(base + "\n")
    (baseline / "apps/web/dist").mkdir()
    (baseline / "apps/web/dist/index.html").write_text("built web\n")
    (baseline / "node_modules").mkdir()
    (baseline / "node_modules/kept.js").write_text("installed dependency\n")
    (baseline / "apps/server/node_modules").mkdir()
    (baseline / "apps/server/node_modules/kept.js").symlink_to(
        "../../../node_modules/kept.js"
    )
    agent = tmp_path / "formal.plist"

    def activate(release, *, node="node", entrypoint="apps/server/src/bin.ts"):
        agent.write_bytes(
            plistlib.dumps(
                {
                    "WorkingDirectory": str(release),
                    "ProgramArguments": [
                        str(node),
                        str(release / entrypoint),
                    ],
                }
            )
        )

    activate(baseline)
    stage = tmp_path / "stage"
    cli = [
        sys.executable,
        "-m",
        "autoloop_engine.release.t3_server",
        "--repo",
        repo,
        "--releases-dir",
        releases,
        "--launch-agent",
        agent,
    ]
    source_dir = Path(__file__).resolve().parents[1] / "src"

    def run(operation, *args):
        return subprocess.run(
            [*cli, operation, *args],
            env={**os.environ, "PYTHONPATH": str(source_dir)},
            text=True,
            capture_output=True,
            check=False,
        )

    def call(operation, *args, code=0):
        result = run(operation, *args)
        assert result.returncode == code, (result.stdout, result.stderr)
        return json.loads(result.stdout)

    def prewarm(*, code=0):
        return call("prewarm", "--staging-dir", stage, code=code)

    def prepare(candidate, *, prewarmed=None, code=0):
        source = (
            ("--staging-dir", stage) if prewarmed is None else ("--prewarmed", prewarmed)
        )
        return call("prepare", "--candidate", candidate, *source, code=code)

    def integrate(source):
        merged = git(
            "commit-tree",
            f"{source}^{{tree}}",
            "-p",
            base,
            "-p",
            source,
            input="formal merge\n",
        )
        git("update-ref", "refs/heads/autoloop/integration", merged)
        return merged

    def finalize(tip, package, *, code=0):
        return call(
            "finalize", "--integrated-tip", tip, "--package", package, code=code
        )

    return SimpleNamespace(**locals())


@pytest.fixture
def t3_bundle(t3_release, tmp_path, monkeypatch):
    t3 = t3_release
    # Model the installed host toolchain without depending on ambient Node or npm.
    baseline = t3.baseline
    entrypoint = "apps/server/dist/bin.mjs"
    entry = baseline / entrypoint
    entry.parent.mkdir()
    entry.write_text("baseline bundle\n")
    (entry.parent / "chunk.mjs").write_text("baseline chunk\n")
    node = tmp_path / "node-26.13.1"
    node.write_text(
        f"#!{sys.executable}\n"
        "import os, sys\n"
        "if sys.argv[1:] == ['--version']:\n"
        "    print('v26.13.1')\n"
        "else:\n"
        "    os.execv(sys.executable, [sys.executable, *sys.argv[1:]])\n"
    )
    node.chmod(0o755)
    t3.activate(baseline, node=node, entrypoint=entrypoint)

    vp = baseline / "node_modules/vite-plus/bin/vp"
    vp.parent.mkdir(parents=True)
    (vp.parent.parent / "package.json").write_text(
        '{"name": "vite-plus", "version": "1.8.0"}\n'
    )
    vp.write_text(
        "import os, shutil, subprocess, sys\n"
        "from pathlib import Path\n"
        "assert sys.argv[1:] == ['pack']\n"
        "assert Path.cwd().name == 'server'\n"
        f"assert Path(shutil.which('node')).resolve() == Path({str(node)!r})\n"
        "assert subprocess.check_output(['node', '--version'], text=True).strip() == 'v26.13.1'\n"
        "assert 'NODE_OPTIONS' not in os.environ\n"
        "assert Path('../../apps/web/dist/index.html').read_text() == 'built web\\n'\n"
        "assert not Path('dist').exists()\n"
        "Path('dist').mkdir()\n"
        "Path('dist/chunk.mjs').write_bytes(Path('src/bin.ts').read_bytes())\n"
        "Path('dist/bin.mjs').write_text(\"import './chunk.mjs';\\n\")\n"
    )
    untrusted = tmp_path / "shell-tools"
    untrusted.mkdir()
    for command in ("node", "vp"):
        executable = untrusted / command
        executable.write_text("#!/bin/sh\nexit 99\n")
        executable.chmod(0o755)
    monkeypatch.setenv("PATH", str(untrusted) + os.pathsep + os.environ["PATH"])
    monkeypatch.setenv("NODE_OPTIONS", "--require=missing-preload.cjs")
    return SimpleNamespace(t3=t3, node=node, entrypoint=entrypoint, entry=entry, vp=vp)


def test_t3_bundled_prewarm_builds_and_claims_committed_sources(t3_bundle):
    fixture = t3_bundle
    t3 = fixture.t3
    agent = t3.agent.read_bytes()
    warm = t3.prewarm()
    baseline = warm["baseline"]
    assert baseline["commit"] == t3.base
    assert baseline["inode"] == t3.baseline.stat().st_ino
    assert baseline["node"] == str(fixture.node)
    assert baseline["bundle"]["entrypoint"] == fixture.entrypoint
    assert baseline["bundle"]["sha256"] == hashlib.sha256(fixture.entry.read_bytes()).hexdigest()

    source = t3.write("apps/server/src/bin.ts", "committed candidate\n")
    candidate = t3.commit("server candidate")
    source.write_text("dirty checkout\n")
    prepared = t3.prepare(candidate, prewarmed=warm["package"])
    snapshot = Path(prepared["package"]) / "release"
    bundle = prepared["bundle"]
    assert prepared["package"] == warm["package"]
    assert bundle["sha256"] == hashlib.sha256((snapshot / fixture.entrypoint).read_bytes()).hexdigest()
    assert bundle["dist_sha256"] != baseline["bundle"]["dist_sha256"]
    assert (snapshot / "apps/server/dist/chunk.mjs").read_text() == "committed candidate\n"
    assert list(t3.releases.iterdir()) == [t3.baseline]

    integrated = t3.integrate(candidate)
    result = t3.finalize(integrated, prepared["package"])
    release = Path(result["release"])
    assert result["entrypoint"] == str(release / fixture.entrypoint)
    assert result["bundle"] == bundle
    assert (release / "AUTOOLOOP_RELEASE").read_text() == integrated + "\n"
    assert json.loads((release / "AUTOOLOOP_SERVER_BUNDLE.json").read_text()) == {
        "format_version": 1, "tree": prepared["tree"], "bundle": bundle,
    }
    assert (release / "apps/web/dist/index.html").read_text() == "built web\n"
    assert (t3.baseline / "apps/server/src/bin.ts").read_text() == "baseline\n"
    assert fixture.entry.read_text() == "baseline bundle\n"
    assert fixture.entry.with_name("chunk.mjs").read_text() == "baseline chunk\n"
    assert t3.agent.read_bytes() == agent

    # The next release accepts the durable receipt and detects changed chunk bytes.
    t3.activate(release, node=fixture.node, entrypoint=fixture.entrypoint)
    assert t3.prewarm()["baseline"]["bundle"] == bundle
    (release / "apps/server/dist/chunk.mjs").write_text("changed after publication\n")
    assert "release manifest" in t3.prewarm(code=2)["reason"]


@pytest.mark.parametrize("changed", ["baseline", "prewarmed", "entrypoint", "chunk"])
def test_t3_bundled_refuses_changed_fingerprint(t3_bundle, changed):
    t3 = t3_bundle.t3
    warm = Path(t3.prewarm()["package"])
    t3.write("apps/server/src/bin.ts", "candidate\n")
    candidate = t3.commit("server candidate")
    if changed in {"baseline", "prewarmed"}:
        entry = t3_bundle.entry if changed == "baseline" else warm / "release" / t3_bundle.entrypoint
        entry.write_text("changed after prewarm\n")
        assert "baseline" in t3.prepare(candidate, prewarmed=warm, code=2)["reason"]
        assert not (warm / "manifest.json").exists()
    else:
        t3.prepare(candidate, prewarmed=warm)
        entry = warm / "release" / t3_bundle.entrypoint
        path = entry if changed == "entrypoint" else entry.with_name("chunk.mjs")
        path.write_text("changed after preparation\n")
        integrated = t3.integrate(candidate)
        result = t3.finalize(integrated, warm, code=2)
        assert "bundle fingerprint changed" in result["reason"]
        assert not (t3.releases / integrated).exists()
        assert not (warm / "release/AUTOOLOOP_RELEASE").exists()


@pytest.mark.parametrize(
    ("path", "reason"),
    [
        ("apps/server/src/removed/dead.ts", "candidate source"),
        ("node_modules/vite-plus/bin/vp", "formal vite-plus package"),
    ],
)
def test_t3_bundled_refuses_altered_pack_inputs(t3_bundle, path, reason):
    t3 = t3_bundle.t3
    warm = Path(t3.prewarm()["package"])
    (warm / "release" / path).write_text("changed after prewarm\n")
    t3.write("apps/server/src/bin.ts", "candidate\n")
    candidate = t3.commit("server candidate")

    assert reason in t3.prepare(candidate, prewarmed=warm, code=2)["reason"]
    assert not (warm / "manifest.json").exists()


@pytest.mark.parametrize("pack", ["raise SystemExit(3)\n", "pass\n"])
def test_t3_bundled_incomplete_pack_cannot_reuse_old_output(t3_bundle, pack):
    t3 = t3_bundle.t3
    t3_bundle.vp.write_text(pack)
    warm = Path(t3.prewarm()["package"])
    t3.write("apps/server/src/bin.ts", "candidate\n")
    candidate = t3.commit("server candidate")

    assert t3.prepare(candidate, prewarmed=warm, code=2)["status"] == "full_build_required"
    assert not (warm / "manifest.json").exists()
    assert not (warm / "release" / t3_bundle.entrypoint).exists()
    assert t3_bundle.entry.read_text() == "baseline bundle\n"


def test_t3_bundled_refuses_redirected_entrypoint(t3_bundle):
    t3 = t3_bundle.t3
    t3_bundle.entry.unlink()
    t3_bundle.entry.symlink_to(t3.baseline / "apps/server/src/bin.ts")
    assert "regular file" in t3.prewarm(code=2)["reason"]


def test_t3_bundled_change_preserves_legacy_source_manifest(t3_release):
    t3 = t3_release
    warm = t3.prewarm()
    assert warm["baseline"].keys() == {"path", "commit", "device", "inode"}
    t3.write("apps/server/src/bin.ts", "source candidate\n")
    candidate = t3.commit("server candidate")
    prepared = t3.prepare(candidate, prewarmed=warm["package"])
    integrated = t3.integrate(candidate)
    result = t3.finalize(integrated, prepared["package"])
    assert result == {
        "status": "finalized", "release": str(t3.releases / integrated),
        "commit": integrated, "tree": prepared["tree"],
    }
    assert (Path(result["release"]) / "apps/server/src/bin.ts").read_text() == "source candidate\n"


@pytest.mark.parametrize("warm", [False, True], ids=["legacy", "prewarmed"])
def test_t3_server_warm_and_legacy_prepare_and_claim_same_tree(t3_release, warm):
    t3 = t3_release
    agent_before = t3.agent.read_bytes()
    prewarmed = None
    if warm:
        assert t3.git("rev-list", "--all", "--count") == "1"
        result = t3.prewarm()
        assert result["status"] == "prewarmed"
        assert "candidate" not in result
        assert result["baseline"]["commit"] == t3.base
        prewarmed = Path(result["package"])
        assert prewarmed.is_relative_to(t3.stage)
        assert list(t3.releases.iterdir()) == [t3.baseline]
        assert t3.agent.read_bytes() == agent_before
        assert not (prewarmed / "manifest.json").exists()
        assert (prewarmed / "release/apps/server/src/bin.ts").read_text() == "baseline\n"
        warmed_dependency = (prewarmed / "release/node_modules/kept.js").stat()

    tracked = t3.write("apps/server/src/bin.ts", "committed\n")
    added = t3.write("apps/server/src/new/added.ts", "new source\n")
    added.chmod(0o755)
    (t3.repo / "apps/server/src/removed/dead.ts").unlink()
    candidate = t3.commit("server source candidate")
    tracked.write_text("dirty checkout\n")
    prepared = t3.prepare(candidate, prewarmed=prewarmed)
    assert prepared["status"] == "prepared"
    assert prepared["format_version"] == 1
    package = Path(prepared["package"])
    assert package.is_relative_to(t3.stage)
    if warm:
        assert package == prewarmed
        assert list(t3.stage.iterdir()) == [package]
    assert list(t3.releases.iterdir()) == [t3.baseline]
    assert t3.agent.read_bytes() == agent_before
    assert t3.git("rev-parse", "refs/heads/autoloop/integration") == t3.base
    assert (t3.baseline / "apps/server/src/bin.ts").read_text() == "baseline\n"
    assert (t3.baseline / "apps/server/src/removed/dead.ts").is_file()
    assert not (package / "release/AUTOOLOOP_RELEASE").exists()
    assert t3.finalize(candidate, package, code=2)["status"] == "full_build_required"

    merged = t3.integrate(candidate)
    assert merged != candidate
    result = t3.finalize(merged, package)
    release = Path(result["release"])
    assert result == {
        "status": "finalized",
        "release": str(t3.releases / merged),
        "commit": merged,
        "tree": prepared["tree"],
    }
    assert not (package / "release").exists()
    assert (release / "AUTOOLOOP_RELEASE").read_text() == merged + "\n"
    assert (release / "apps/server/src/bin.ts").read_text() == "committed\n"
    assert (release / "apps/server/src/new/added.ts").stat().st_mode & 0o777 == 0o755
    assert not (release / "apps/server/src/removed").exists()
    assert (release / "apps/web/dist/index.html").read_text() == "built web\n"
    dependency = release / "apps/server/node_modules/kept.js"
    assert (
        dependency.is_symlink() and dependency.read_text() == "installed dependency\n"
    )
    assert (release / "node_modules/kept.js").stat().st_ino != (
        t3.baseline / "node_modules/kept.js"
    ).stat().st_ino
    if warm:
        claimed_dependency = (release / "node_modules/kept.js").stat()
        assert (claimed_dependency.st_dev, claimed_dependency.st_ino) == (
            warmed_dependency.st_dev,
            warmed_dependency.st_ino,
        )
        repeated = t3.prepare(candidate, prewarmed=prewarmed, code=2)
        assert "already consumed" in repeated["reason"]
    assert t3.agent.read_bytes() == agent_before


def test_t3_server_warm_rejects_a_new_formal_baseline(t3_release):
    t3 = t3_release
    prewarmed = Path(t3.prewarm()["package"])
    t3.write("apps/server/src/bin.ts", "new baseline\n")
    new_base = t3.commit("next formal baseline")
    prepared = t3.prepare(new_base)
    merged = t3.integrate(new_base)
    new_release = Path(t3.finalize(merged, prepared["package"])["release"])
    t3.activate(new_release)
    t3.write("apps/server/src/bin.ts", "next candidate\n")
    candidate = t3.commit("next server candidate")

    result = t3.prepare(candidate, prewarmed=prewarmed, code=2)
    assert result["status"] == "full_build_required"
    assert "prewarmed baseline" in result["reason"]
    assert (prewarmed / "release/apps/server/src/bin.ts").read_text() == "baseline\n"
    assert not (prewarmed / "manifest.json").exists()
    assert (new_release / "apps/server/src/bin.ts").read_text() == "new baseline\n"
    assert t3.prepare(candidate)["baseline"]["commit"] == merged


def test_t3_server_warm_allows_only_one_concurrent_consumer(t3_release):
    t3 = t3_release
    package = Path(t3.prewarm()["package"])
    candidates = []
    for content in ("first\n", "second\n"):
        t3.write("apps/server/src/bin.ts", content)
        candidates.append(t3.commit(content.strip()))

    ready = Barrier(len(candidates))

    def prepare(candidate):
        ready.wait(timeout=10)
        return t3.run("prepare", "--candidate", candidate, "--prewarmed", package)

    with ThreadPoolExecutor(max_workers=len(candidates)) as pool:
        results = list(pool.map(prepare, candidates))
    winner, loser = sorted(results, key=lambda result: result.returncode)
    assert (winner.returncode, loser.returncode) == (0, 2), results
    prepared = json.loads(winner.stdout)
    assert "already consumed" in json.loads(loser.stdout)["reason"]

    merged = t3.integrate(prepared["candidate"])
    claimed = Path(t3.finalize(merged, package)["release"])
    expected = t3.git("show", f"{merged}:apps/server/src/bin.ts")
    assert (claimed / "apps/server/src/bin.ts").read_text() == expected + "\n"


@pytest.mark.parametrize(
    ("change", "warm"),
    [
        pytest.param("tree", False, id="tree"),
        pytest.param("baseline", False, id="baseline"),
        pytest.param("destination", False, id="destination"),
        pytest.param("tree", True, id="t3_server_warm_tree"),
    ],
)
def test_t3_server_release_refuses_stale_package(t3_release, change, warm):
    t3 = t3_release
    prewarmed = Path(t3.prewarm()["package"]) if warm else None
    t3.write("apps/server/src/bin.ts", "candidate\n")
    candidate = t3.commit("server source candidate")
    package = Path(t3.prepare(candidate, prewarmed=prewarmed)["package"])
    integrated = candidate
    if change == "tree":
        t3.write("apps/web/src/index.ts", "other web source\n")
        integrated = t3.commit("different complete tree")
    merged = t3.integrate(integrated)
    if change == "baseline":
        # Replace the baseline directory under its original commit path.
        former = t3.baseline.rename(t3.stage / "former-baseline")
        shutil.copytree(former, t3.baseline, symlinks=True)
    destination = t3.releases / merged
    if change == "destination":
        destination.mkdir()
    result = t3.finalize(merged, package, code=2)
    assert result["status"] == "full_build_required"
    assert {
        "tree": "tree differs",
        "baseline": "baseline",
        "destination": "already exists",
    }[change] in result["reason"]
    assert destination.exists() == (change == "destination")
    assert (package / "release/apps/server/src/bin.ts").read_text() == "candidate\n"
    assert not (package / "release/AUTOOLOOP_RELEASE").exists()


@pytest.mark.parametrize(
    ("change", "warm"),
    [
        pytest.param("web", False, id="web"),
        pytest.param("symlink", False, id="symlink"),
        pytest.param("non_source", False, id="non_source"),
        pytest.param("web", True, id="t3_server_warm_web"),
    ],
)
def test_t3_server_release_other_changes_require_full_build(t3_release, change, warm):
    t3 = t3_release
    prewarmed = Path(t3.prewarm()["package"]) if warm else None
    if change == "web":
        t3.write("apps/web/src/index.ts", "new web\n")
    elif change == "symlink":
        (t3.repo / "apps/server/src/link.ts").symlink_to("bin.ts")
    else:
        t3.write("apps/server/src/new.json", "{}\n")
    result = t3.prepare(
        t3.commit("outside source-only scope"), prewarmed=prewarmed, code=2
    )
    assert result["status"] == "full_build_required"
    assert "change requires a full build" in result["reason"]
    if warm:
        assert not (prewarmed / "consumed").exists()
        assert not (prewarmed / "manifest.json").exists()
    else:
        assert not t3.stage.exists()
    assert list(t3.releases.iterdir()) == [t3.baseline]
