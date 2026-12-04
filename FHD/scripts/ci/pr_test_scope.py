"""Bind affected tests to actual PR merges or push events; unknown paths fail closed."""

from __future__ import annotations

import argparse
import fnmatch
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
from collections.abc import Sequence
from pathlib import Path

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

CATALOG = "FHD/config/ci_test_scopes.json"
FLOOR = "FHD/config/business_contract_floor.json"
CONTRACTS = "FHD/config/business_contracts.json"
MODSTORE = "成都修茈科技有限公司/MODstore_deploy"
EVIDENCE_SOURCE = [
    "scripts/dev/change_classifier.py",
    "FHD/scripts/ci/pr_test_scope.py",
    "FHD/scripts/ci/backend_shard*.py",
    "FHD/scripts/ci/trusted_backend_controls.py",
    "FHD/scripts/ci/frontend_shard*.mjs",
    "FHD/scripts/dev/check_business_contract_evidence.py",
    "FHD/.github/workflows/ci-cd.yml",
    "FHD/.github/workflows/ci-mobile-flutter.yml",
    ".github/workflows/fhd-ci-cd.yml",
    ".github/workflows/fhd-ci-mobile-flutter.yml",
    ".github/workflows/modstore-ci-backend-python.yml",
    f"{MODSTORE}/.github/workflows/ci-backend-python.yml",
]


def git(root: Path, *args: str) -> bytes:
    return subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True).stdout


def fingerprint(value: object) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def matches(name: str, patterns: list[str]) -> bool:
    return any(fnmatch.fnmatchcase(name, pattern) for pattern in patterns)


def scope_required() -> bool:
    event = os.environ.get("GITHUB_EVENT_NAME")
    return event == "pull_request" or (
        event == "push" and not os.environ.get("GITHUB_REF", "").startswith("refs/tags/")
    )


def push_identity(root: Path, source: str) -> dict:
    """Use the delivered before/after facts, never a caller-selected narrower base."""
    event_file = os.environ.get("GITHUB_EVENT_PATH", "")
    if not event_file or not Path(event_file).is_file() or Path(event_file).is_symlink():
        raise ValueError("push scope requires the original GitHub event file")
    event = json.loads(Path(event_file).read_text())
    before, after, ref = (event.get(key, "") for key in ("before", "after", "ref"))
    if any(
        not isinstance(value, str)
        or not re.fullmatch(r"[0-9a-f]{40}", value)
        or int(value, 16) == 0
        for value in (before, after)
    ):
        raise ValueError("push scope requires nonzero original before/after commits")
    if any(event.get(key) is not False for key in ("created", "deleted", "forced")):
        raise ValueError("push scope requires an existing branch and a non-forced update")
    if after != source or os.environ.get("GITHUB_SHA") != source:
        raise ValueError("push after differs from the tested source")
    if (
        not isinstance(ref, str)
        or not ref.startswith("refs/heads/")
        or ref != os.environ.get("GITHUB_REF")
    ):
        raise ValueError("push ref differs from the delivered branch")
    repository = event.get("repository", {}).get("full_name")
    if not repository or repository != os.environ.get("GITHUB_REPOSITORY"):
        raise ValueError("push repository differs from the delivered repository")
    try:
        git(root, "cat-file", "-e", f"{before}^{{commit}}")
        git(root, "merge-base", "--is-ancestor", before, source)
    except subprocess.CalledProcessError as exc:
        raise ValueError(
            "push before is missing or is not an ancestor of the tested source"
        ) from exc
    return {"before": before, "after": after, "ref": ref, "repository": repository}


def build_scope(root: Path, source: str, head: str = "") -> dict:
    if git(root, "rev-parse", "HEAD").decode().strip() != source:
        raise ValueError("scope source differs from the tested checkout")
    push = None
    if os.environ.get("GITHUB_EVENT_NAME") == "push":
        if head:
            raise ValueError("push scope must not use a PR head or caller-selected base")
        push = push_identity(root, source)
        base, head = push["before"], source
    else:
        parents = git(root, "show", "-s", "--format=%P", source).decode().split()
        if len(parents) != 2 or parents[1] != head:
            raise ValueError("PR scope requires the actual two-parent merge and original head")
        base = parents[0]
    tracked = set(git(root, "ls-tree", "-rz", "--name-only", source).decode().split("\0")) - {""}
    base_tracked = set(git(root, "ls-tree", "-rz", "--name-only", base).decode().split("\0")) - {""}
    changed = sorted(
        set(
            git(root, "diff", "--name-only", "--no-renames", "-z", base, source)
            .decode()
            .split("\0")
        )
        - {""}
    )
    if CATALOG not in base_tracked:
        raise ValueError(
            f"trusted scope catalog absent from base {base}: {CATALOG}; "
            "independent mainline approval is required"
        )
    catalog_bytes = git(root, "show", f"{base}:{CATALOG}")
    catalog = json.loads(catalog_bytes)
    if catalog.get("schema") != 1 or not changed:
        raise ValueError("invalid scope catalog or empty source change")
    if len({group["name"] for group in catalog["groups"]}) != len(catalog["groups"]):
        raise ValueError("duplicate scope group")
    tests: dict[str, set[str]] = {
        lane: set() for lane in ("backend", "frontend", "mobile", "modstore")
    }
    reasons, uncovered = {}, []
    active_groups = set()
    for name in changed:
        selected = [group for group in catalog["groups"] if matches(name, group["paths"])]
        direct = (
            "backend"
            if name.startswith("FHD/tests/")
            and Path(name).name.startswith("test_")
            and name.endswith(".py")
            else "frontend"
            if name.startswith(("FHD/frontend/src/", "FHD/frontend/tests/"))
            and name.endswith((".test.js", ".test.ts"))
            else "mobile"
            if name.startswith("FHD/mobile-flutter-poc/test/") and name.endswith("_test.dart")
            else "modstore"
            if name.startswith(f"{MODSTORE}/tests/")
            and Path(name).name.startswith("test_")
            and name.endswith(".py")
            else ""
        )
        reasons[name] = [group["name"] for group in selected]
        active_groups.update(reasons[name])
        if direct and name in tracked:
            reasons[name].append("changed-test")
            tests[direct].add(name)
        if not reasons[name]:
            uncovered.append(name)
    if uncovered:
        raise ValueError("unmapped changed paths: " + ", ".join(uncovered))
    for group in catalog["groups"]:
        if group["name"] in active_groups:
            for lane in tests:
                patterns = group.get(lane, [])
                if patterns:
                    required = {path for path in base_tracked if matches(path, patterns)}
                    if missing := sorted(required - tracked):
                        raise ValueError("missing trusted base tests: " + ", ".join(missing))
                    tests[lane].update(required)
                    tests[lane].update(path for path in tracked if matches(path, patterns))
    required_backend_nodes, base_required_nodes = set(), set()
    if tests["backend"]:
        from scripts.dev.check_business_contract_evidence import required_node_ids

        # Neither a PR nor a push can narrow an original required business scenario.
        for revision in (base, source):
            floor = json.loads(git(root, "show", f"{revision}:{FLOOR}"))
            contracts = json.loads(git(root, "show", f"{revision}:{CONTRACTS}"))
            for nodes in required_node_ids(contracts, floor=floor).values():
                for node in nodes:
                    required_backend_nodes.add(node)
                    if revision == base:
                        base_required_nodes.add(node)
                    filename = "FHD/" + node.split("::", 1)[0]
                    if filename not in tracked:
                        raise ValueError("missing required business contract: " + filename)
                    tests["backend"].add(filename)
    lanes = {}
    prefixes = {
        "backend": "FHD/",
        "frontend": "FHD/frontend/",
        "mobile": "FHD/mobile-flutter-poc/",
        "modstore": MODSTORE + "/",
    }
    for lane, prefix in prefixes.items():
        coverage = [
            name
            for name in changed
            if name in tracked
            and (
                name.startswith("FHD/app/") and name.endswith(".py")
                if lane == "backend"
                else name.startswith("FHD/frontend/src/")
                and not name.startswith("FHD/frontend/src/test-stubs/")
                and name not in tests[lane]
                and not name.endswith(".d.ts")
                and name.endswith((".js", ".jsx", ".ts", ".tsx", ".vue"))
                if lane == "frontend"
                else name.startswith((f"{MODSTORE}/modman/", f"{MODSTORE}/modstore_server/"))
                and name.endswith(".py")
                if lane == "modstore"
                else name.startswith("FHD/mobile-flutter-poc/lib/") and name.endswith(".dart")
            )
        ]
        lanes[lane] = {
            "tests": sorted(name.removeprefix(prefix) for name in tests[lane]),
            "coverage": sorted(name.removeprefix(prefix) for name in coverage),
        }
        if coverage and not tests[lane]:
            raise ValueError("changed production source has no tests: " + lane)
    files = {name for names in tests.values() for name in names}
    files.add(CATALOG)
    files.add(FLOOR)
    if tests["backend"]:
        files.add(CONTRACTS)
    files.update(name for name in tracked if matches(name, EVIDENCE_SOURCE))
    files.update("FHD/" + name for name in lanes["backend"]["coverage"])
    files.update("FHD/frontend/" + name for name in lanes["frontend"]["coverage"])
    files.update(prefixes["mobile"] + name for name in lanes["mobile"]["coverage"])
    files.update(prefixes["modstore"] + name for name in lanes["modstore"]["coverage"])
    if tests["modstore"]:
        files.update((f"{MODSTORE}/pyproject.toml", f"{MODSTORE}/tests/conftest.py"))
    files.update(("FHD/pyproject.toml", "FHD/metrics/coverage_ratchet_baseline.json"))
    if tests["frontend"]:
        files.update(
            "FHD/frontend/" + name
            for name in (
                "vitest.config.js",
                "package.json",
                "package-lock.json",
                "vitest.polyfill.cjs",
            )
        )
    if tests["mobile"]:
        files.update(
            name
            for name in tracked
            if name
            in {
                "FHD/mobile-flutter-poc/.flutter-version",
                "FHD/mobile-flutter-poc/pubspec.yaml",
                "FHD/mobile-flutter-poc/pubspec.lock",
            }
        )
    source_files = {
        name: hashlib.sha256(git(root, "show", f"{source}:{name}")).hexdigest()
        for name in sorted(files)
    }
    from scripts.ci.trusted_backend_controls import control_plan

    return {
        "schema": 1,
        "measurement": "push-scope" if push else "pr-scope",
        **({"push": push} if push else {}),
        "source_sha": source,
        "head_sha": head,
        "base_sha": base,
        "source_tree": git(root, "rev-parse", f"{source}^{{tree}}").decode().strip(),
        "base_tree": git(root, "rev-parse", f"{base}^{{tree}}").decode().strip(),
        "catalog_sha256": hashlib.sha256(catalog_bytes).hexdigest(),
        "paths": reasons,
        "lanes": lanes,
        "source_files": source_files,
        "required_backend_nodes": sorted(required_backend_nodes),
        "trusted_backend_controls": control_plan(
            root, base, source, tests["backend"], base_required_nodes, catalog
        ),
        "trusted_postgres_controls": control_plan(
            root, base, source, tests["backend"], set(), catalog, "postgresql"
        ),
    }


def read_scope(root: Path) -> dict | None:
    filename = os.environ.get("CI_TEST_SCOPE", "")
    if not filename:
        if scope_required():
            raise ValueError("affected test scope is required; full-suite fallback is forbidden")
        return None
    path = Path(filename)
    if path.is_symlink():
        raise ValueError("indirect test scope")
    data = json.loads(path.read_text())
    expected = build_scope(
        root,
        data["source_sha"],
        "" if data.get("measurement") == "push-scope" else data["head_sha"],
    )
    if data != expected:
        raise ValueError("test scope differs from the actual source/base mapping")
    for name, expected_hash in data["source_files"].items():
        if os.environ.get("CI_TRUSTED_BACKEND_CONTROLS") in {"1", "postgresql"}:
            from scripts.ci.trusted_backend_controls import is_control_support

            if is_control_support(name):
                continue
        source = root / name
        if source.is_symlink() or hashlib.sha256(source.read_bytes()).hexdigest() != expected_hash:
            raise ValueError("scope source file changed: " + name)
    if os.environ.get("CI_TRUSTED_BACKEND_CONTROLS") in {"1", "postgresql"}:
        from scripts.ci.trusted_backend_controls import active_controls, validate_control_sources

        validate_control_sources(root, active_controls(data))
    return data


def scoped_coverage(root: Path, data: dict, lane: str, report: Path) -> dict:
    """Check the existing numeric floors, without claiming or recording global coverage."""
    files = data["lanes"][lane]["coverage"]
    result = {
        "measurement": data["measurement"],
        "scope_sha256": fingerprint(data),
        "source_sha": data["source_sha"],
        "files": files,
        "global_coverage": False,
    }
    if not files:
        return {**result, "status": "not_applicable", "reason": "no changed executable source"}
    baseline = json.loads((root / "FHD/metrics/coverage_ratchet_baseline.json").read_text())
    raw = json.loads(report.read_text())
    if lane == "backend":
        import tomllib

        configuration = tomllib.loads((root / "FHD/pyproject.toml").read_text())
        floors = {
            "lines": max(
                configuration["tool"]["coverage"]["report"]["fail_under"],
                baseline["behavior_floors"]["lines"],
            ),
            "branches": max(
                baseline["backend_branch_floor"], baseline["behavior_floors"]["branches"]
            ),
        }
        if not set(files) <= set(raw["files"]):
            raise ValueError("changed backend source missing from coverage")
        summaries = [raw["files"][name]["summary"] for name in files]
        counts = {
            "lines": (
                sum(x["covered_lines"] for x in summaries),
                sum(x["num_statements"] for x in summaries),
            ),
            "branches": (
                sum(x["covered_branches"] for x in summaries),
                sum(x["num_branches"] for x in summaries),
            ),
        }
    elif lane == "modstore":
        import tomllib

        configurations = [
            tomllib.loads(git(root, "show", f"{revision}:{MODSTORE}/pyproject.toml").decode())
            for revision in (data["base_sha"], data["source_sha"])
        ]
        floors = {
            "total": max(
                config["tool"]["coverage"]["report"]["fail_under"] for config in configurations
            )
        }
        if not raw.get("meta", {}).get("branch_coverage") or not set(files) <= set(raw["files"]):
            raise ValueError("changed MODstore source missing from branch coverage")
        summaries = [raw["files"][name]["summary"] for name in files]
        counts = {
            "total": (
                sum(x["covered_lines"] + x["covered_branches"] for x in summaries),
                sum(x["num_statements"] + x["num_branches"] for x in summaries),
            )
        }
    else:
        floors = baseline["frontend_floors"]
        normalized = {
            Path(name).relative_to(root / "FHD/frontend").as_posix()
            if Path(name).is_absolute()
            else name: value
            for name, value in raw.items()
            if name != "total"
        }
        if not set(files) <= set(normalized):
            raise ValueError("changed frontend source missing from coverage")
        counts = {
            key: (
                sum(normalized[name][key]["covered"] for name in files),
                sum(normalized[name][key]["total"] for name in files),
            )
            for key in floors
        }
    measured = {}
    for key, (covered, total) in counts.items():
        measured[key] = 100.0 * covered / total if total else None
        if total and measured[key] < floors[key]:
            raise ValueError(f"scope {lane} {key} coverage {measured[key]:.2f} < {floors[key]}")
    return {**result, "status": "passed", "floors": floors, "measured": measured}


def mobile_evidence(records: Sequence[object], selected: list[str], root: Path) -> dict:
    """Validate Dart's JSON reporter, including late errors and incomplete tests."""
    if not records or not isinstance(records[0], dict) or not isinstance(records[-1], dict):
        raise ValueError("mobile reporter must start and finish with native events")
    events = []
    for record in records:
        # Flutter's pinned EventPrinter emits a singleton daemon notification
        # alongside Dart reporter objects; it is not a test result or inventory.
        if isinstance(record, list):
            if record != [{"event": "test.startedProcess", "params": {"vmServiceUri": None}}]:
                raise ValueError("unknown mobile daemon notification")
            continue
        if not isinstance(record, dict) or record.get("type") not in (
            "start",
            "allSuites",
            "suite",
            "debug",
            "group",
            "testStart",
            "print",
            "error",
            "testDone",
            "done",
        ):
            raise ValueError("unknown mobile machine event")
        if record["type"] == "start" and record.get("protocolVersion") != "0.1.1":
            raise ValueError("unknown mobile reporter protocol")
        # A Dart print.message remains data, even if its text looks like JSON.
        events.append(record)
    suites, groups, started, finished = {}, {}, {}, {}
    for event in events:
        kind = event.get("type")
        if kind == "error":
            raise ValueError("mobile test emitted an error, including a late/retried error")
        if kind == "suite":
            suite = event["suite"]
            if suite["id"] in suites:
                raise ValueError("duplicate mobile suite identity")
            suites[suite["id"]] = None
            if suite.get("path") is not None:
                path = Path(suite["path"])
                path = path if path.is_absolute() else root / path
                suites[suite["id"]] = path.resolve().relative_to(root.resolve()).as_posix()
        if kind == "group":
            group = event["group"]
            if group["id"] in groups:
                raise ValueError("duplicate mobile group identity")
            groups[group["id"]] = group
        if kind == "testStart":
            test = event["test"]
            if test["id"] in started:
                raise ValueError("duplicate mobile test identity")
            started[test["id"]] = test
        if kind == "testDone":
            if event["testID"] in finished or event["result"] != "success":
                raise ValueError("duplicate or failed mobile test")
            finished[event["testID"]] = event
    if not events or events[-1].get("type") != "done" or events[-1].get("success") is not True:
        raise ValueError("mobile tests did not finish successfully")
    if not started or set(started) != set(finished):
        raise ValueError("incomplete mobile test execution")
    if events[0].get("type") != "start" or [
        e.get("count") for e in events if e.get("type") == "allSuites"
    ] != [len(selected)]:
        raise ValueError("incomplete mobile native suite inventory")
    visible = {key: test for key, test in started.items() if not finished[key].get("hidden")}
    for key, test in visible.items():
        if finished[key].get("skipped") or not test.get("groupIDs"):
            raise ValueError("mobile scoped test was skipped or lacks collection metadata")
        if any(
            group not in groups or groups[group]["suiteID"] != test["suiteID"]
            for group in test["groupIDs"]
        ):
            raise ValueError("mobile test has foreign collection metadata")
    for key, group in groups.items():
        if sum(key in test["groupIDs"] for test in visible.values()) != group["testCount"]:
            raise ValueError("mobile native group did not execute every collected test")
    executed = {suites[test["suiteID"]] for test in visible.values()}
    roots = {suites[group["suiteID"]] for group in groups.values() if group["parentID"] is None}
    if (
        executed != set(selected)
        or roots != set(selected)
        or not set(suites.values()) - {None} <= set(selected)
    ):
        raise ValueError("mobile execution differs from the complete PR test scope")
    return {
        "tests": len(visible),
        "files": sorted(executed),
        "nodes": [
            {
                "id": key,
                "name": test["name"],
                "file": suites[test["suiteID"]],
                "result": finished[key]["result"],
            }
            for key, test in sorted(visible.items())
        ],
    }


def run_mobile(root: Path, scope: dict | None, output: Path) -> dict:
    mobile = root / "FHD/mobile-flutter-poc"
    if scope is None:
        subprocess.run(["flutter", "test", "--no-pub"], cwd=mobile, check=True)
        return {"measurement": "full"}
    selected = scope["lanes"]["mobile"]["tests"]
    if os.environ.get("GITHUB_SHA") != scope["source_sha"] or any(
        not os.environ.get(key, "").isdigit() or int(os.environ[key]) < 1
        for key in ("GITHUB_RUN_ID", "GITHUB_RUN_ATTEMPT")
    ):
        raise ValueError("mobile evidence requires the exact source, run and attempt")
    output.mkdir(parents=True, exist_ok=True)
    (output / "pr-test-scope.json").write_text(json.dumps(scope, sort_keys=True) + "\n")
    result = {
        "measurement": scope["measurement"],
        "scope_sha256": fingerprint(scope),
        "source_sha": scope["source_sha"],
        "run_id": os.environ.get("GITHUB_RUN_ID"),
        "run_attempt": os.environ.get("GITHUB_RUN_ATTEMPT"),
        "status": "not_applicable",
    }
    if selected:
        with (output / "events.jsonl").open("w") as stream:
            subprocess.run(
                ["flutter", "test", "--no-pub", "--machine", *selected],
                cwd=mobile,
                stdout=stream,
                check=True,
            )
        events = [
            json.loads(line) for line in (output / "events.jsonl").read_text().splitlines() if line
        ]
        result.update(
            mobile_evidence(events, selected, mobile),
            status="passed",
            events_sha256=hashlib.sha256((output / "events.jsonl").read_bytes()).hexdigest(),
        )
    (output / "summary.json").write_text(json.dumps(result, indent=2) + "\n")
    return result


def run_modstore(root: Path, scope: dict, output: Path, *, release: bool = False) -> dict:
    """Use the original native Python collector and evidence verifier for this lane."""
    from xml.etree import ElementTree

    if (
        scope is None
        or os.environ.get("GITHUB_SHA") != scope["source_sha"]
        or any(
            not os.environ.get(key, "").isdigit() or int(os.environ[key]) < 1
            for key in ("GITHUB_RUN_ID", "GITHUB_RUN_ATTEMPT")
        )
    ):
        raise ValueError("MODstore scope requires the exact source, run and attempt")
    selected = scope["lanes"]["modstore"]["tests"]
    output.mkdir(parents=True, exist_ok=True)
    result = {
        "measurement": scope["measurement"],
        "global_coverage": False,
        "source_sha": scope["source_sha"],
        "scope_sha256": fingerprint(scope),
        "status": "not_applicable",
        "run_id": os.environ["GITHUB_RUN_ID"],
        "run_attempt": os.environ["GITHUB_RUN_ATTEMPT"],
    }
    if selected:
        workspace = root / MODSTORE
        if release:
            report = output / "release.xml"
            subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "pytest",
                    *selected,
                    "-m",
                    "release_gate",
                    "-q",
                    "--tb=short",
                    f"--junitxml={report}",
                ],
                cwd=workspace,
                check=True,
            )
            suites = ElementTree.parse(report).getroot().iter("testsuite")
            counts = dict.fromkeys(("tests", "failures", "errors", "skipped"), 0)
            for suite in suites:
                for key in counts:
                    counts[key] += int(suite.get(key, "0"))
            if counts["tests"] <= counts["skipped"] or counts["failures"] or counts["errors"]:
                raise ValueError("MODstore release scope has no successful execution")
            result.update(
                status="passed",
                outcomes=counts,
                junit_sha256=hashlib.sha256(report.read_bytes()).hexdigest(),
            )
        else:
            sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
            from scripts.ci.backend_shards import seal, verify, verify_scopes

            directory = output / "shards/shard-1"
            directory.mkdir(parents=True, exist_ok=True)
            env = {
                **os.environ,
                "BACKEND_SHARD_TOTAL": "1",
                "BACKEND_SHARD_INDEX": "1",
                "BACKEND_SOURCE_SHA": scope["source_sha"],
                "PYTHONPATH": os.pathsep.join(
                    (str(root / "FHD"), str(workspace), os.environ.get("PYTHONPATH", ""))
                ),
            }
            env.pop("BACKEND_TIMINGS_FILE", None)
            (directory / "dependency-versions.json").write_bytes(
                subprocess.check_output(
                    [sys.executable, "-m", "pip", "list", "--format=json"], cwd=workspace
                )
            )
            for mode in ("full", "behavior"):
                full = (
                    json.loads((directory / "full.json").read_text())
                    if mode == "behavior"
                    else None
                )
                if full is not None and not full["excluded_ramp"]:
                    shutil.copyfile(directory / "full.xml", directory / "behavior.xml")
                    shutil.copyfile(directory / ".coverage.full", directory / ".coverage.behavior")
                    (directory / "behavior.json").write_text(json.dumps({**full, "mode": mode}))
                    continue
                mode_env = {
                    **env,
                    "BACKEND_SHARD_MODE": mode,
                    "BACKEND_SHARD_MANIFEST": str(directory / f"{mode}.json"),
                }
                arguments = ["-m", "not coverage_ramp"] if mode == "behavior" else []
                subprocess.run(
                    [
                        sys.executable,
                        "-m",
                        "pytest",
                        "tests/",
                        "-q",
                        "-p",
                        "scripts.ci.backend_shards",
                        *arguments,
                        "--cov=modman",
                        "--cov=modstore_server",
                        "--cov-branch",
                        "--cov-report=",
                        "--cov-fail-under=0",
                        f"--junitxml={directory / (mode + '.xml')}",
                    ],
                    cwd=workspace,
                    env=mode_env,
                    check=True,
                )
                shutil.copyfile(workspace / ".coverage", directory / f".coverage.{mode}")
            seal(directory)
            expected = {
                key: env[key]
                for key in (
                    "GITHUB_SHA",
                    "GITHUB_RUN_ID",
                    "GITHUB_RUN_ATTEMPT",
                    "BACKEND_SOURCE_SHA",
                )
            }
            summaries = [
                verify(output / "shards", 1, mode, expected, source_root=workspace)
                for mode in ("full", "behavior")
            ]
            verify_scopes(summaries)
            if not summaries[0]["outcomes"].get("passed"):
                raise ValueError("MODstore scope did not execute any passing test")
            coverages = {}
            for mode in ("full", "behavior"):
                report = output / f"coverage-{mode}.json"
                subprocess.run(
                    [
                        sys.executable,
                        "-m",
                        "coverage",
                        "json",
                        "--fail-under=0",
                        f"--data-file={directory / ('.coverage.' + mode)}",
                        "-o",
                        str(report),
                    ],
                    cwd=workspace,
                    check=True,
                )
                coverages[mode] = scoped_coverage(root, scope, "modstore", report)
            result.update(status="passed", evidence=summaries, coverage=coverages)
    # Revalidate the actual scope and all source hashes after native execution.
    if read_scope(root) != scope:
        raise ValueError("MODstore scope changed during execution")
    (output / "summary.json").write_text(json.dumps(result, indent=2) + "\n")
    return result


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "command",
        choices=(
            "create",
            "read",
            "frontend-plan",
            "coverage",
            "run-mobile",
            "modstore-plan",
            "run-modstore",
            "run-modstore-release",
        ),
    )
    parser.add_argument("--root", type=Path, default=Path(__file__).resolve().parents[3])
    parser.add_argument("--source", default="")
    parser.add_argument("--head", default="")
    parser.add_argument("--output", type=Path)
    parser.add_argument("--lane", choices=("backend", "frontend", "mobile", "modstore"))
    parser.add_argument("--total", type=int, default=4)
    parser.add_argument("--report", type=Path)
    args = parser.parse_args()
    if args.command == "create":
        data = build_scope(args.root, args.source, args.head)
        args.output.write_text(json.dumps(data, sort_keys=True) + "\n")
    else:
        data = read_scope(args.root)
        if args.command == "frontend-plan":
            n = (
                min(args.total, max(1, len(data["lanes"]["frontend"]["tests"])))
                if data
                else args.total
            )
            outputs = {
                "frontend_total": n,
                "frontend_matrix": json.dumps({"shard": list(range(1, n + 1))}),
            }
            if output := os.environ.get("GITHUB_OUTPUT"):
                with Path(output).open("a") as stream:
                    for key, value in outputs.items():
                        stream.write(f"{key}={value}\n")
            data = outputs
        elif args.command == "coverage":
            if data is None:
                raise ValueError("scoped coverage requires a verified test scope")
            data = scoped_coverage(args.root, data, args.lane, args.report)
            if args.output:
                args.output.write_text(json.dumps(data, indent=2) + "\n")
        elif args.command == "run-mobile":
            data = run_mobile(args.root, data, args.output)
        elif args.command == "modstore-plan":
            outputs = {
                "modstore": data is None or bool(data["lanes"]["modstore"]["tests"]),
                "java": data is None
                or any(
                    name.startswith(MODSTORE + "/java_payment_service/") for name in data["paths"]
                ),
                "shared": data is None
                or any(
                    name.startswith(("packages/xcagi_common/", "FHD/mods/_employees/"))
                    for name in data["paths"]
                ),
            }
            if output := os.environ.get("GITHUB_OUTPUT"):
                with Path(output).open("a") as stream:
                    for key, value in outputs.items():
                        stream.write(f"{key}={str(value).lower()}\n")
            data = outputs
        elif args.command in ("run-modstore", "run-modstore-release"):
            data = run_modstore(
                args.root, data, args.output, release=args.command.endswith("-release")
            )
        elif args.lane and data:
            data = {
                **data["lanes"][args.lane],
                "sha256": fingerprint(data),
                "measurement": data["measurement"],
            }
    print(json.dumps(data, sort_keys=True))


if __name__ == "__main__":
    main()
