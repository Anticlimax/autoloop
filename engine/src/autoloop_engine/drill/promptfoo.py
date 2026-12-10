"""Evaluate paired, sanitized replay observations using offline Promptfoo assertions."""

import hashlib
import json
import os
import shutil
import stat
import subprocess
import sys
from dataclasses import asdict, dataclass, field
from pathlib import Path
from tempfile import TemporaryDirectory

from ..bots.context import unique_fields
from ..bots.storage import replace_asset
from ..memory import Layer, Proposal
from ..memory.policy import asset_digest
from ..sandbox.macos import MacSandbox, SandboxError
from ..sandbox.scanner import PlaintextSecretError, SecretScanner

_CONFIG = "promptfooconfig.yaml"
_OUTPUT = "results.json"
_MAX_CONFIG = 128 * 1024
_MAX_OUTPUT = 8 * 1024 * 1024
_OFFLINE = (
    "AUTOLOOP_IS_DRILL=true",
    "PROMPTFOO_DISABLE_TELEMETRY=1",
    "PROMPTFOO_DISABLE_UPDATE=1",
    "PROMPTFOO_DISABLE_REMOTE_GENERATION=true",
    "PROMPTFOO_DISABLE_SHARING=1",
    "PROMPTFOO_SELF_HOSTED=1",
    "PROMPTFOO_SAFE_MODE=true",
)


@dataclass(frozen=True, slots=True)
class ReplayObservation:
    """One captured call, explicitly associated with the evaluated asset version."""

    asset_sha256: str | None
    output: str = field(repr=False)
    skill_hits: tuple[str, ...] = field(repr=False)
    cost_usd: float
    latency_ms: float


@dataclass(frozen=True, slots=True)
class PromptfooSample:
    """Sanitized observations and identical assertions for an exact historical case."""

    task_id: str
    spec_version: int
    commit: str
    baseline: ReplayObservation
    candidate: ReplayObservation
    required_text: tuple[str, ...] = field(repr=False)
    expected_skills: tuple[str, ...] = field(repr=False)
    max_cost_usd: float
    max_latency_ms: float


@dataclass(frozen=True, slots=True)
class PromptfooReplay:
    proposal_id: str
    samples: tuple[PromptfooSample, ...]


def _number(value: object) -> bool:
    return type(value) in (float, int) and 0 <= value <= sys.float_info.max


def _texts(value: object) -> bool:
    return type(value) is tuple and all(type(text) is str and text for text in value)


def _text(value: str) -> str:
    # Keep cell data opaque to Promptfoo's file:// and template expansion. Delimit
    # every byte so a substring assertion cannot match half a byte by accident.
    return "~" + "".join(f"{byte:02x}~" for byte in value.encode())


def _skill(value: str) -> str:
    return f"|skill:{hashlib.sha256(value.encode()).hexdigest()}|"


def _encoded_observation(observation: ReplayObservation) -> str:
    return _text(observation.output) + "".join(map(_skill, observation.skill_hits))


def _assertions(sample: PromptfooSample) -> list[dict[str, str]]:
    values = (*map(_text, sample.required_text), *map(_skill, sample.expected_skills))
    return [{"type": "contains", "value": value} for value in values]


def _config(
    proposal: Proposal, samples: tuple[PromptfooSample, ...], scanner: SecretScanner
) -> str:
    if not 1 <= len(samples) <= 2:
        raise ValueError("Promptfoo needs one or two paired samples")
    patch = proposal.patch
    scanner.json_bytes(asdict(proposal))
    versions = tuple(patch[key] for key in ("before", "after"))
    if any(value is not None and type(value) is not str for value in versions):
        raise ValueError("invalid proposal asset text")
    digests = tuple(asset_digest(value) for value in versions)
    if digests[0] == digests[1] or digests != (
        patch["before_sha256"],
        patch["after_sha256"],
    ):
        raise ValueError("proposal asset digests do not match the proposed change")

    tests = []
    for sample in samples:
        scanner.json_bytes(asdict(sample))
        if (
            not _texts(sample.required_text)
            or not sample.required_text
            or not _texts(sample.expected_skills)
            or not _number(sample.max_cost_usd)
            or not _number(sample.max_latency_ms)
        ):
            raise ValueError("invalid replay assertions or limits")
        observations = (sample.baseline, sample.candidate)
        for observation, digest in zip(observations, digests, strict=True):
            if (
                observation.asset_sha256 != digest
                or type(observation.output) is not str
                or not _texts(observation.skill_hits)
                or not _number(observation.cost_usd)
                or not _number(observation.latency_ms)
            ):
                raise ValueError("invalid or unpaired replay observation")
        tests.append(
            {
                "vars": dict(
                    zip(
                        ("baseline", "candidate"),
                        map(_encoded_observation, observations),
                        strict=True,
                    )
                ),
                "assert": _assertions(sample),
            }
        )
    if proposal.layer == Layer.SKILL and not any(
        sample.expected_skills for sample in samples
    ):
        raise ValueError("a skill proposal needs an expected skill hit")

    # JSON is a YAML 1.2 subset. Only fixed schema keys and inert cell strings
    # reach the CLI. Proposal text, sample identities and original values stay out.
    serialized = scanner.json_bytes(
        {
            "prompts": ["{{ baseline }}", "{{ candidate }}"],
            "providers": ["echo"],
            "sharing": False,
            "tests": tests,
        }
    )
    if len(serialized) > _MAX_CONFIG:
        raise ValueError("replay configuration exceeds the size limit")
    return serialized.decode()


def _read_output(path: Path) -> bytes:
    with os.fdopen(
        os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb"
    ) as file:
        info = os.fstat(file.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise ValueError("expected a private regular results file")
        data = file.read(_MAX_OUTPUT + 1)
    if len(data) > _MAX_OUTPUT:
        raise ValueError("Promptfoo result exceeds the size limit")
    return data


def _summarize(
    data: bytes, samples: tuple[PromptfooSample, ...], returncode: int
) -> dict:
    rows = json.loads(data, object_pairs_hook=unique_fields)["results"]["results"]
    if type(rows) is not list or len(rows) != 2 * len(samples):
        raise ValueError("incomplete A/B results")
    cells = {}
    for row in rows:
        sample_idx, variant = row["testIdx"], row["promptIdx"]
        if (
            type(sample_idx) is not int
            or not 0 <= sample_idx < len(samples)
            or type(variant) is not int
            or variant not in (0, 1)
            or (sample_idx, variant) in cells
        ):
            raise ValueError("invalid or duplicate replay result identity")
        sample = samples[sample_idx]
        observation = (sample.baseline, sample.candidate)[variant]
        response = row["response"]
        success, failure_reason = row["success"], row["failureReason"]
        grading = row["gradingResult"]
        assertions = grading["componentResults"]
        cost, latency = response["cost"], row["latencyMs"]
        expected = _assertions(sample)
        if (
            type(success) is not bool
            or type(failure_reason) is not int
            or failure_reason != (0 if success else 1)
            or type(response) is not dict
            or response.get("error")
            or row["provider"]["id"] != "echo"
            or response["output"] != _encoded_observation(observation)
            or not _number(cost)
            or not _number(latency)
            or grading["pass"] is not success
            or type(assertions) is not list
            or len(assertions) != len(expected)
            or any(type(assertion["pass"]) is not bool for assertion in assertions)
            or [assertion["assertion"] for assertion in assertions] != expected
            or all(assertion["pass"] for assertion in assertions) != success
        ):
            raise ValueError("incomplete or failed Promptfoo execution")
        cells[sample_idx, variant] = {
            "passed": success,
            "behavior_assertions_passed": all(
                result["pass"] for result in assertions[: len(sample.required_text)]
            ),
            "skill_assertions_passed": (
                all(
                    result["pass"] for result in assertions[len(sample.required_text) :]
                )
                if sample.expected_skills
                else None
            ),
            "cost_usd": observation.cost_usd,
            "latency_ms": observation.latency_ms,
            "echo_cost_usd": cost,
            "echo_latency_ms": latency,
        }

    if returncode != (0 if all(cell["passed"] for cell in cells.values()) else 100):
        raise ValueError("Promptfoo exit status disagrees with results")
    baseline = [cells[idx, 0] for idx in range(len(samples))]
    candidate = [cells[idx, 1] for idx in range(len(samples))]
    metrics = ("cost_usd", "latency_ms", "echo_cost_usd", "echo_latency_ms")
    aggregates = [
        {
            "pass_rate": sum(cell["passed"] for cell in group) / len(group),
            **{key: sum(cell[key] / len(group) for cell in group) for key in metrics},
        }
        for group in (baseline, candidate)
    ]
    before, after = aggregates
    blockers = []
    if after["pass_rate"] < before["pass_rate"]:
        blockers.append("pass_rate_decreased")
    if any(
        cell["cost_usd"] > sample.max_cost_usd
        for cell, sample in zip(candidate, samples, strict=True)
    ):
        blockers.append("cost_limit_exceeded")
    if any(
        cell["latency_ms"] > sample.max_latency_ms
        for cell, sample in zip(candidate, samples, strict=True)
    ):
        blockers.append("latency_limit_exceeded")
    if blockers:
        status = "regressed"
    elif after["pass_rate"] < 1:
        status = "failed"
        blockers.append("candidate_assertions_failed")
    else:
        status = "passed"
    return {
        "mode": "offline_recorded_replay",
        "status": status,
        "blocked": bool(blockers),
        "reasons": blockers,
        "baseline": before,
        "candidate": after,
        "delta": {key: after[key] - before[key] for key in before},
        "samples": [
            {
                "baseline": a,
                "candidate": b,
                "max_cost_usd": sample.max_cost_usd,
                "max_latency_ms": sample.max_latency_ms,
            }
            for a, b, sample in zip(baseline, candidate, samples, strict=True)
        ],
    }


def _blocked(status: str, reason: str) -> dict:
    return {
        "mode": "offline_recorded_replay",
        "status": status,
        "blocked": True,
        "reasons": [reason],
    }


class PromptfooDrillEvaluator:
    """Grade supplied observations locally. Runtime directories are trusted setup.

    For an npm installation, register its node_modules as a read-only runtime
    and the Node binary directory as executable. Promptfoo resolves via PATH.
    Captured call metrics drive the limits. Echo metrics describe the grader.
    """

    def __init__(
        self,
        scanner: SecretScanner,
        *,
        runtime_read: tuple[Path, ...] = (),
        executable_dirs: tuple[Path, ...] = (),
    ) -> None:
        self.scanner = scanner
        self.runtime_read = runtime_read
        self.executable_dirs = executable_dirs

    def evaluate(
        self,
        proposal: Proposal,
        samples: tuple[PromptfooSample, ...],
        *,
        is_drill: bool,
        protected_paths: tuple[Path, ...] = (),
    ) -> dict:
        if is_drill is not True:
            return _blocked("blocked", "drill_required")
        try:
            serialized = _config(proposal, samples, self.scanner)
        except PlaintextSecretError:
            return _blocked("blocked", "secret_detected")
        except (KeyError, TypeError, ValueError):
            return _blocked("blocked", "invalid_replay_input")

        binary = shutil.which("promptfoo")
        if binary is None:
            return _blocked("unavailable", "promptfoo_cli_not_found")
        try:
            executable = Path(binary).resolve(strict=True)
            runtime = (*self.runtime_read, *self.executable_dirs, executable)
            if any(
                path.is_relative_to(protected) or protected.is_relative_to(path)
                for path in (p.resolve(strict=True) for p in runtime)
                for protected in protected_paths
            ):
                return _blocked("blocked", "runtime_overlaps_project")
            with TemporaryDirectory(prefix="autoloop-promptfoo-drill-") as temporary:
                root = Path(temporary).resolve(strict=True)
                worktree = root / "is_drill"
                cache = root / "cache"
                worktree.mkdir(mode=0o700)
                cache.mkdir(mode=0o700)
                sandbox = MacSandbox(
                    worktree,
                    cache,
                    (*self.runtime_read, executable),
                    self.executable_dirs,
                )
                replace_asset(worktree, _CONFIG, serialized + "\n")
                result = sandbox.run(
                    (
                        "/usr/bin/env",
                        *_OFFLINE,
                        str(executable),
                        "eval",
                        "--config",
                        str(worktree / _CONFIG),
                        "--output",
                        str(cache / _OUTPUT),
                        "--no-cache",
                        "--no-share",
                        "--no-table",
                        "--no-progress-bar",
                    )
                )
                # Promptfoo reserves 100 for completed evaluations with failures.
                if result.returncode not in (0, 100):
                    return _blocked("error", "promptfoo_cli_failed")
                return _summarize(
                    _read_output(cache / _OUTPUT), samples, result.returncode
                )
        except (
            KeyError,
            OSError,
            RecursionError,
            TypeError,
            ValueError,
            SandboxError,
            subprocess.SubprocessError,
        ):
            return _blocked("error", "promptfoo_execution_or_evidence_error")
