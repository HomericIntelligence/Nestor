#!/usr/bin/env python3
"""Behavioral regression tests for required GitHub merge-queue checks."""

from __future__ import annotations

import json
import os
import re
import subprocess
import tempfile
import unittest
from copy import deepcopy
from pathlib import Path
from typing import Any

import yaml


REPO_ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS_DIR = REPO_ROOT / ".github" / "workflows"
POLICY_PATH = REPO_ROOT / "configs" / "github" / "merge-queue-policy.json"
LOCK_PATH = REPO_ROOT / "uv.lock"
BRANCH_PROTECTION_PATH = REPO_ROOT / ".github" / "branch-protection" / "main.json"
DRIFT_SCRIPT_PATH = REPO_ROOT / "scripts" / "verify-branch-protection.sh"
GOVERNANCE_DOCS = (
    REPO_ROOT / "docs" / "governance" / "branch-protection.md",
    REPO_ROOT / "docs" / "governance" / "merge-queue.md",
)

# Every live required-context producer must execute the same real closure for
# pull requests and synthetic merge-group commits.
REQUIRED_WORKFLOW_TRIGGERS = {
    "_required.yml": {
        "push": {"branches": ["main"]},
        "pull_request": {"branches": ["main"]},
        "merge_group": {"types": ["checks_requested"]},
    },
    "build-test.yml": {
        "push": {"branches": ["main"]},
        "pull_request": {"branches": ["main"]},
        "merge_group": {"types": ["checks_requested"]},
    },
    "code-coverage.yml": {
        "push": {"branches": ["main"]},
        "pull_request": {"branches": ["main"]},
        "merge_group": {"types": ["checks_requested"]},
    },
    "docker-publish.yml": {
        # Version tags publish through release.yml (shared Proteus pipeline);
        # this required-context producer keeps PR/main and dispatch triggers.
        "push": {"branches": ["main"]},
        "pull_request": {"branches": ["main"]},
        "merge_group": {"types": ["checks_requested"]},
        "workflow_dispatch": {
            "inputs": {
                "tag": {
                    "description": "Existing version tag to release (e.g. v0.1.0)",
                    "required": True,
                    "type": "string",
                }
            }
        },
    },
    "static-analysis.yml": {
        "push": {"branches": ["main"]},
        "pull_request": {"branches": ["main"]},
        "merge_group": {"types": ["checks_requested"]},
    },
}

EXPECTED_CONCURRENCY_GROUP = (
    "${{ github.workflow }}-${{ github.event_name }}-"
    "${{ github.event.pull_request.number || github.sha }}"
)

ALLOWED_REQUIRED_JOB_CONDITIONS = {
    "test": "always()",
    "All Build/Test Checks": "always()",
    "All Coverage Checks": "always()",
    "All Static Analysis Checks": "always()",
}

GATE_JOB_ID = "required-checks-gate"
INFORMATIONAL_JOB_IDS: frozenset[str] = frozenset()
FORBIDDEN_AGGREGATE_COMMANDS = (
    "actions/checkout",
    "actions/cache",
    "upload-artifact",
    "download-artifact",
    "artifact",
    "ensurepip",
    "pip install",
    "uv sync",
    "uv pip",
    "poetry",
    "npm ",
    "yarn ",
    "pnpm ",
    "apt-get",
    "apk add",
    "curl",
    "wget",
    "requests",
    "urllib",
    "http://",
    "https://",
    "socket",
    "secrets",
    "scripts/",
)

EXPECTED_QUEUE_RULE = {
    "type": "merge_queue",
    "parameters": {
        "check_response_timeout_minutes": 60,
        "grouping_strategy": "HEADGREEN",
        "max_entries_to_build": 2,
        "max_entries_to_merge": 5,
        "merge_method": "SQUASH",
        "min_entries_to_merge": 1,
        "min_entries_to_merge_wait_minutes": 5,
    },
}

EXPECTED_RULESETS = {
    "homeric-main-baseline": {
        "target": "branch",
        "enforcement": "active",
        "source_type": "Repository",
        "source": "HomericIntelligence/Nestor",
        "conditions": {
            "ref_name": {
                "exclude": [],
                "include": ["refs/heads/main"],
            }
        },
    },
    "homeric-main-extras": {
        "target": "branch",
        "enforcement": "active",
        "source_type": "Repository",
        "source": "HomericIntelligence/Nestor",
        "conditions": {
            "ref_name": {
                "exclude": [],
                "include": ["refs/heads/main"],
            }
        },
    },
}


def load_workflow(filename: str) -> dict[str, Any]:
    data = yaml.safe_load((WORKFLOWS_DIR / filename).read_text())
    if not isinstance(data, dict):
        raise AssertionError(f"{filename} must contain a workflow mapping")
    return data


def on_block(workflow: dict[str, Any]) -> dict[str, Any]:
    """Return the trigger block despite PyYAML's YAML 1.1 `on` coercion."""
    value = workflow.get(True, workflow.get("on"))
    if not isinstance(value, dict):
        raise AssertionError("workflow `on` block must be a mapping")
    return value


def load_policy() -> dict[str, Any]:
    data = json.loads(POLICY_PATH.read_text())
    if not isinstance(data, dict):
        raise AssertionError("merge-queue policy must be a JSON object")
    return data


def named_step(workflow: dict[str, Any], job_id: str, step_name: str) -> dict[str, Any]:
    steps = workflow["jobs"][job_id]["steps"]
    return next(step for step in steps if step.get("name") == step_name)


def workflow_job_names(filename: str) -> list[str]:
    jobs = load_workflow(filename)["jobs"]
    return [job.get("name", job_id) for job_id, job in jobs.items()]


def workflow_paths() -> list[Path]:
    """Return every workflow file GitHub recognizes, in stable order."""
    return sorted(
        path for path in WORKFLOWS_DIR.iterdir() if path.suffix in {".yml", ".yaml"}
    )


def green_gate_results(workflow: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """Return one successful result record for every job in the aggregate census."""
    needs = workflow["jobs"][GATE_JOB_ID]["needs"]
    if not isinstance(needs, list):
        raise AssertionError("gate needs must be a list")
    return {job_id: {"result": "success", "outputs": {}} for job_id in needs}


def run_required_gate(
    workflow: dict[str, Any],
    results: object,
    *,
    serialized_results: str | None = None,
) -> subprocess.CompletedProcess[str]:
    """Execute the aggregate's real verdict step with controlled needs data."""
    step = workflow["jobs"][GATE_JOB_ID]["steps"][0]
    if not isinstance(step, dict):
        raise AssertionError("gate step must be a mapping")
    env = os.environ.copy()
    env.update(
        {
            name: str(value)
            for name, value in step.get("env", {}).items()
            if "${{" not in str(value)
        }
    )
    env["NEEDS_JSON"] = (
        json.dumps(results) if serialized_results is None else serialized_results
    )
    return subprocess.run(
        ["bash", "-c", str(step["run"])],
        env=env,
        text=True,
        capture_output=True,
        timeout=5,
        check=False,
    )


def render_concurrency_group(
    workflow: str,
    event_name: str,
    *,
    pull_request_number: int | None = None,
    sha: str,
) -> str:
    """Model the exact workflow concurrency expression for behavior tests."""
    event_identity: int | str = pull_request_number or sha
    return f"{workflow}-{event_name}-{event_identity}"


def policy_contexts_by_authority() -> dict[str, list[str]]:
    split: dict[str, list[str]] = {}
    for required_check in load_policy()["required_checks"]:
        split.setdefault(required_check["authority"], []).append(
            required_check["context"]
        )
    return {authority: sorted(contexts) for authority, contexts in split.items()}


def run_drift_check(
    split: dict[str, list[str]],
    ruleset_overrides: dict[str, dict[str, Any]] | None = None,
    queue_rules: list[dict[str, Any]] | None = None,
) -> subprocess.CompletedProcess[str]:
    policy = load_policy()
    repository = policy["repository"]
    target_branch = policy["target_branch"]
    authorities = sorted(policy_contexts_by_authority())
    ids = {authority: index + 100 for index, authority in enumerate(authorities)}
    ruleset_overrides = ruleset_overrides or {}
    if queue_rules is None:
        queue_rules = [{
            **deepcopy(EXPECTED_QUEUE_RULE),
            "ruleset_source_type": "Repository",
            "ruleset_source": repository,
            "ruleset_id": ids[policy["activation_ruleset"]],
        }]
    responses: dict[str, Any] = {
        f"repos/{repository}/rules/branches/{target_branch}": [
            *queue_rules,
            {
                "type": "pull_request",
                "parameters": {
                    "required_approving_review_count": 0,
                    "required_review_thread_resolution": True,
                },
            },
            *[
                {
                    "type": "required_status_checks",
                    "parameters": {
                        "required_status_checks": [
                            {"context": context} for context in contexts
                        ]
                    },
                }
                for contexts in split.values()
            ],
        ],
        f"repos/{repository}/rulesets?includes_parents=true": [],
    }
    for authority, contexts in split.items():
        contract = deepcopy(EXPECTED_RULESETS[authority])
        contract.update(deepcopy(ruleset_overrides.get(authority, {})))
        responses[f"repos/{repository}/rulesets?includes_parents=true"].append(
            {"id": ids[authority], "name": authority, **contract}
        )
        responses[f"repos/{repository}/rulesets/{ids[authority]}"] = {
            "id": ids[authority],
            "name": authority,
            **contract,
            "rules": [
                {
                    "type": "required_status_checks",
                    "parameters": {
                        "required_status_checks": [
                            {"context": context} for context in contexts
                        ]
                    },
                }
            ],
        }

    with tempfile.TemporaryDirectory() as directory:
        temp = Path(directory)
        responses_path = temp / "responses.json"
        responses_path.write_text(json.dumps(responses))
        gh_path = temp / "gh"
        gh_path.write_text(
            "#!/usr/bin/env python3\n"
            "import json, os, sys\n"
            "if len(sys.argv) != 3 or sys.argv[1] != 'api':\n"
            "    raise SystemExit(f'unexpected gh invocation: {sys.argv[1:]}')\n"
            "responses = json.load(open(os.environ['MOCK_GH_RESPONSES']))\n"
            "key = sys.argv[2]\n"
            "if key not in responses:\n"
            "    raise SystemExit(f'unexpected endpoint: {key}')\n"
            "print(json.dumps(responses[key]))\n"
        )
        gh_path.chmod(0o755)
        env = os.environ.copy()
        env["PATH"] = f"{temp}:{env['PATH']}"
        env["MOCK_GH_RESPONSES"] = str(responses_path)
        return subprocess.run(
            ["bash", str(DRIFT_SCRIPT_PATH)],
            cwd=REPO_ROOT,
            env=env,
            text=True,
            capture_output=True,
            check=False,
        )


class MergeQueueReadinessTests(unittest.TestCase):
    def test_policy_pins_repository_target_and_activation_ruleset(self) -> None:
        policy = load_policy()
        self.assertEqual(policy["repository"], "HomericIntelligence/Nestor")
        self.assertEqual(policy["target_branch"], "main")
        self.assertEqual(policy["activation_ruleset"], "homeric-main-baseline")
        self.assertIn(policy["activation_ruleset"], EXPECTED_RULESETS)

    def test_policy_pins_each_managed_ruleset_contract(self) -> None:
        policy = load_policy()
        self.assertEqual(
            {
                item["name"]: {
                    key: value for key, value in item.items() if key != "name"
                }
                for item in policy["rulesets"]
            },
            EXPECTED_RULESETS,
        )

    def test_policy_contexts_exist_once_in_their_declared_workflows(self) -> None:
        required_checks = load_policy()["required_checks"]
        contexts = [item["context"] for item in required_checks]
        self.assertEqual(
            len(contexts), len(set(contexts)), "policy contexts must be unique"
        )

        workflows = {path.name for path in workflow_paths()}
        emitted_by_workflow = {
            workflow: workflow_job_names(workflow) for workflow in workflows
        }
        for item in required_checks:
            with self.subTest(context=item["context"], workflow=item["workflow"]):
                self.assertIn(item["context"], emitted_by_workflow[item["workflow"]])
                self.assertEqual(
                    emitted_by_workflow[item["workflow"]].count(item["context"]),
                    1,
                )
                owners = [
                    workflow
                    for workflow, emitted in emitted_by_workflow.items()
                    if item["context"] in emitted
                ]
                self.assertEqual(owners, [item["workflow"]])

    def test_legacy_branch_protection_contexts_derive_from_policy(self) -> None:
        branch_protection = json.loads(BRANCH_PROTECTION_PATH.read_text())
        self.assertEqual(
            sorted(branch_protection["required_status_checks"]["contexts"]),
            policy_contexts_by_authority()["homeric-main-extras"],
        )

    def test_policy_pins_exact_queue_rule(self) -> None:
        self.assertEqual(load_policy()["merge_queue_rule"], EXPECTED_QUEUE_RULE)

    def test_drift_preflight_rejects_missing_or_duplicate_queue(self) -> None:
        for rules in ([], [EXPECTED_QUEUE_RULE, EXPECTED_QUEUE_RULE]):
            with self.subTest(rules=rules):
                result = run_drift_check(policy_contexts_by_authority(), queue_rules=rules)
                self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_drift_preflight_rejects_changed_queue_parameters(self) -> None:
        mutations = {
            "check_response_timeout_minutes": 30,
            "grouping_strategy": "ALLGREEN",
            "max_entries_to_build": 10,
            "max_entries_to_merge": 4,
            "merge_method": "REBASE",
            "min_entries_to_merge": 2,
            "min_entries_to_merge_wait_minutes": 10,
        }
        for field, value in mutations.items():
            with self.subTest(field=field):
                changed = deepcopy(EXPECTED_QUEUE_RULE)
                changed["parameters"][field] = value
                result = run_drift_check(
                    policy_contexts_by_authority(), queue_rules=[changed]
                )
                self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_every_required_workflow_has_exact_trigger_contract(self) -> None:
        policy_workflows = {
            item["workflow"] for item in load_policy()["required_checks"]
        }
        self.assertEqual(set(REQUIRED_WORKFLOW_TRIGGERS), policy_workflows)
        for filename, expected in REQUIRED_WORKFLOW_TRIGGERS.items():
            with self.subTest(workflow=filename):
                self.assertEqual(on_block(load_workflow(filename)), expected)

    def test_required_jobs_and_prerequisites_have_no_event_skip(self) -> None:
        for item in load_policy()["required_checks"]:
            jobs = load_workflow(item["workflow"])["jobs"]
            pending = [
                job_id for job_id, job in jobs.items()
                if job.get("name", job_id) == item["context"]
            ]
            self.assertEqual(len(pending), 1)
            visited = set()
            while pending:
                job_id = pending.pop()
                if job_id in visited:
                    continue
                visited.add(job_id)
                with self.subTest(context=item["context"], prerequisite=job_id):
                    job = jobs[job_id]
                    self.assertIn(job.get("if"), (None, "always()"))
                    self.assertNotIn("continue-on-error", job)
                    needs = job.get("needs", [])
                    pending.extend([needs] if isinstance(needs, str) else needs)

    def test_aggregate_shells_reject_every_unsuccessful_dependency(self) -> None:
        aggregates = {
            "_required.yml": "test",
            "build-test.yml": "check-all",
            "code-coverage.yml": "check-all",
            "static-analysis.yml": "check-all",
        }
        expression = re.compile(r"\$\{\{\s*needs\.([\w-]+)\.result\s*\}\}")
        for filename, job_id in aggregates.items():
            job = load_workflow(filename)["jobs"][job_id]
            script = "\n".join(step["run"] for step in job["steps"] if "run" in step)
            self.assertEqual(set(expression.findall(script)), set(job["needs"]))
            outcomes = [{name: "success" for name in job["needs"]}]
            for name in job["needs"]:
                for status in ("failure", "cancelled", "skipped"):
                    outcomes.append({**outcomes[0], name: status})
            for results in outcomes:
                with self.subTest(workflow=filename, results=results):
                    rendered = expression.sub(lambda match: results[match[1]], script)
                    self.assertNotIn("${{", rendered)
                    result = subprocess.run(
                        ["bash", "-c", rendered],
                        capture_output=True,
                        text=True,
                        timeout=5,
                        check=False,
                    )
                    self.assertEqual(
                        result.returncode == 0,
                        all(status == "success" for status in results.values()),
                        result.stdout + result.stderr,
                    )

    def test_required_checks_gate_is_single_fail_closed_aggregate(self) -> None:
        workflow = load_workflow("_required.yml")
        jobs = workflow["jobs"]
        gate_ids = [job_id for job_id in jobs if job_id == GATE_JOB_ID]
        gate_names = [
            job_id
            for job_id, job in jobs.items()
            if isinstance(job, dict) and job.get("name") == GATE_JOB_ID
        ]
        self.assertEqual(gate_ids, [GATE_JOB_ID])
        self.assertEqual(gate_names, [GATE_JOB_ID])

        gate = jobs[GATE_JOB_ID]
        self.assertEqual(gate.get("if"), "${{ always() }}")
        self.assertEqual(gate.get("permissions"), {"contents": "read"})
        timeout = gate.get("timeout-minutes")
        self.assertIsInstance(timeout, int)
        self.assertGreater(timeout, 0)
        self.assertLessEqual(timeout, 5)
        self.assertEqual(
            set(gate),
            {
                "name",
                "if",
                "needs",
                "permissions",
                "runs-on",
                "timeout-minutes",
                "steps",
            },
        )
        self.assertIsInstance(gate["runs-on"], str)
        self.assertNotIn("${{", gate["runs-on"])

        needs = gate["needs"]
        self.assertIsInstance(needs, list)
        self.assertTrue(all(isinstance(job_id, str) and job_id for job_id in needs))
        self.assertEqual(len(needs), len(set(needs)))
        expected_needs = set(jobs) - {GATE_JOB_ID} - set(INFORMATIONAL_JOB_IDS)
        self.assertEqual(set(needs), expected_needs)
        self.assertFalse(set(needs) & set(INFORMATIONAL_JOB_IDS))
        self.assertNotIn(GATE_JOB_ID, needs)

        steps = gate["steps"]
        self.assertIsInstance(steps, list)
        self.assertEqual(len(steps), 1)
        step = steps[0]
        self.assertIsInstance(step, dict)
        self.assertEqual(set(step), {"name", "env", "run"})
        env = step["env"]
        self.assertIsInstance(env, dict)
        self.assertEqual(set(env), {"NEEDS_JSON", "EXPECTED_JOBS"})
        self.assertEqual(env["NEEDS_JSON"], "${{ toJson(needs) }}")
        self.assertEqual(json.loads(env["EXPECTED_JOBS"]), needs)

        run = str(step["run"])
        self.assertIn('json.loads(os.environ["NEEDS_JSON"])', run)
        normalized = run.lower()
        for forbidden in FORBIDDEN_AGGREGATE_COMMANDS:
            with self.subTest(forbidden=forbidden):
                self.assertNotIn(forbidden, normalized)
        gate_text = yaml.safe_dump(gate).lower()
        self.assertNotIn("${{ secrets", gate_text)
        self.assertNotIn("secrets.", gate_text)

    def test_required_gate_accepts_all_success_as_only_green_result(self) -> None:
        workflow = load_workflow("_required.yml")
        result = run_required_gate(workflow, green_gate_results(workflow))
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_required_gate_rejects_every_unsuccessful_result(self) -> None:
        workflow = load_workflow("_required.yml")
        job_id = workflow["jobs"][GATE_JOB_ID]["needs"][0]
        for value in (
            "failure",
            "cancelled",
            "skipped",
            "timed_out",
            "neutral",
            "unknown",
            "SUCCESS",
            "success ",
            "",
            None,
        ):
            with self.subTest(result=value):
                needs = green_gate_results(workflow)
                needs[job_id]["result"] = value
                verdict = run_required_gate(workflow, needs)
                self.assertNotEqual(verdict.returncode, 0)
                self.assertIn(job_id, verdict.stdout + verdict.stderr)

    def test_required_gate_rejects_each_unsuccessful_needed_job(self) -> None:
        workflow = load_workflow("_required.yml")
        for job_id in workflow["jobs"][GATE_JOB_ID]["needs"]:
            with self.subTest(job_id=job_id):
                needs = green_gate_results(workflow)
                needs[job_id]["result"] = "failure"
                verdict = run_required_gate(workflow, needs)
                self.assertNotEqual(verdict.returncode, 0)
                self.assertIn(job_id, verdict.stdout + verdict.stderr)

    def test_required_gate_rejects_missing_dependency_record(self) -> None:
        workflow = load_workflow("_required.yml")
        job_id = workflow["jobs"][GATE_JOB_ID]["needs"][0]
        needs = green_gate_results(workflow)
        del needs[job_id]
        verdict = run_required_gate(workflow, needs)
        self.assertNotEqual(verdict.returncode, 0)
        self.assertIn(job_id, verdict.stdout + verdict.stderr)

    def test_required_gate_rejects_missing_or_invalid_result_field(self) -> None:
        workflow = load_workflow("_required.yml")
        job_id = workflow["jobs"][GATE_JOB_ID]["needs"][0]
        for detail in ({}, {"result": None}, {"result": 1}, [], "success"):
            with self.subTest(detail=detail):
                needs = green_gate_results(workflow)
                needs[job_id] = detail  # type: ignore[assignment]
                verdict = run_required_gate(workflow, needs)
                self.assertNotEqual(verdict.returncode, 0)
                output = verdict.stdout + verdict.stderr
                self.assertIn(job_id, output)
                self.assertIn("missing-or-invalid", output)

    def test_required_gate_rejects_unexpected_dependency_record(self) -> None:
        workflow = load_workflow("_required.yml")
        needs = green_gate_results(workflow)
        needs["unexpected-job"] = {"result": "success", "outputs": {}}
        verdict = run_required_gate(workflow, needs)
        self.assertNotEqual(verdict.returncode, 0)
        self.assertIn("unexpected-job", verdict.stdout + verdict.stderr)

    def test_required_gate_rejects_malformed_needs_payload(self) -> None:
        workflow = load_workflow("_required.yml")
        for serialized, message in (
            ("{not-json", "invalid gate input"),
            ("", "invalid gate input"),
            ("[]", "needs must be an object"),
            ("null", "needs must be an object"),
        ):
            with self.subTest(serialized=serialized):
                verdict = run_required_gate(
                    workflow, {}, serialized_results=serialized
                )
                self.assertNotEqual(verdict.returncode, 0)
                self.assertIn(message, verdict.stdout + verdict.stderr)

    def test_required_contexts_have_equal_pr_and_merge_group_reachability(self) -> None:
        required_checks = load_policy()["required_checks"]
        contexts_by_event: dict[str, set[str]] = {
            "pull_request": set(),
            "merge_group": set(),
        }

        for item in required_checks:
            workflow = load_workflow(item["workflow"])
            job = next(
                candidate
                for candidate in workflow["jobs"].values()
                if candidate.get("name") == item["context"]
            )
            condition = str(job.get("if", ""))
            self.assertEqual(
                condition,
                ALLOWED_REQUIRED_JOB_CONDITIONS.get(item["context"], ""),
            )
            for event_name in contexts_by_event:
                self.assertIn(event_name, on_block(workflow))
                contexts_by_event[event_name].add(item["context"])

        expected = {item["context"] for item in required_checks}
        self.assertEqual(contexts_by_event["pull_request"], expected)
        self.assertEqual(contexts_by_event["merge_group"], expected)

    def test_required_workflow_concurrency_is_event_and_identity_safe(self) -> None:
        for filename in REQUIRED_WORKFLOW_TRIGGERS:
            with self.subTest(workflow=filename):
                concurrency = load_workflow(filename).get("concurrency")
                self.assertIsInstance(concurrency, dict)
                self.assertEqual(concurrency["group"], EXPECTED_CONCURRENCY_GROUP)
                self.assertTrue(concurrency["cancel-in-progress"])

        first = render_concurrency_group(
            "Required Checks",
            "pull_request",
            pull_request_number=101,
            sha="same-head-sha",
        )
        second = render_concurrency_group(
            "Required Checks",
            "pull_request",
            pull_request_number=202,
            sha="same-head-sha",
        )
        stale = render_concurrency_group(
            "Required Checks",
            "pull_request",
            pull_request_number=101,
            sha="new-head-sha",
        )
        queued = render_concurrency_group(
            "Required Checks",
            "merge_group",
            sha="synthetic-sha",
        )
        self.assertNotEqual(first, second, "unrelated fork PRs must not cancel")
        self.assertEqual(first, stale, "new runs of one PR should cancel stale runs")
        self.assertNotEqual(first, queued, "PR and merge-group runs must not cancel")

    def test_smoke_only_merge_queue_carriers_are_absent(self) -> None:
        for path in workflow_paths():
            with self.subTest(workflow=path.name):
                text = path.read_text()
                self.assertNotIn("merge-queue-smoke", text)
                self.assertNotEqual(path.name, "merge-queue-smoke.yml")
                self.assertNotEqual(path.name, "merge-queue-smoke.yaml")

    def test_codeql_schedule_and_security_permissions_remain_unchanged(self) -> None:
        workflow = load_workflow("codeql.yml")
        self.assertEqual(
            on_block(workflow),
            {
                "push": {"branches": ["main"]},
                "pull_request": {"branches": ["main"]},
                "schedule": [{"cron": "23 5 * * 1"}],
            },
        )
        self.assertEqual(
            workflow["permissions"], {"contents": "read", "security-events": "write"}
        )

    def test_drift_preflight_accepts_exact_policy_split(self) -> None:
        result = run_drift_check(policy_contexts_by_authority())
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_drift_preflight_rejects_context_in_wrong_ruleset(self) -> None:
        split = policy_contexts_by_authority()
        authorities = sorted(split)
        moved = split[authorities[0]].pop()
        split[authorities[1]].append(moved)
        result = run_drift_check(split)
        self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_drift_preflight_rejects_missing_context(self) -> None:
        split = policy_contexts_by_authority()
        split[sorted(split)[0]].pop()
        result = run_drift_check(split)
        self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_drift_preflight_rejects_ruleset_target_drift(self) -> None:
        result = run_drift_check(
            policy_contexts_by_authority(),
            {"homeric-main-baseline": {"target": "tag"}},
        )
        self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_drift_preflight_rejects_ruleset_enforcement_drift(self) -> None:
        result = run_drift_check(
            policy_contexts_by_authority(),
            {"homeric-main-baseline": {"enforcement": "disabled"}},
        )
        self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_drift_preflight_rejects_ruleset_source_type_drift(self) -> None:
        result = run_drift_check(
            policy_contexts_by_authority(),
            {"homeric-main-baseline": {"source_type": "Organization"}},
        )
        self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_drift_preflight_rejects_ruleset_source_drift(self) -> None:
        result = run_drift_check(
            policy_contexts_by_authority(),
            {"homeric-main-baseline": {"source": "HomericIntelligence/Other"}},
        )
        self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_drift_preflight_rejects_ruleset_branch_condition_drift(self) -> None:
        result = run_drift_check(
            policy_contexts_by_authority(),
            {
                "homeric-main-baseline": {
                    "conditions": {
                        "ref_name": {
                            "exclude": [],
                            "include": ["refs/heads/develop"],
                        }
                    }
                }
            },
        )
        self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_merge_group_build_never_publishes_or_logs_into_ghcr(self) -> None:
        workflow = load_workflow("docker-publish.yml")
        login = named_step(workflow, "build", "Log in to GHCR")
        publish = named_step(workflow, "build", "Build and (conditionally) push")

        expected_publish_condition = (
            "github.event_name == 'push' || github.event_name == 'workflow_dispatch'"
        )
        self.assertEqual(login["if"], expected_publish_condition)
        self.assertEqual(
            publish["with"]["push"], "${{ " + expected_publish_condition + " }}"
        )
        self.assertEqual(
            workflow["permissions"], {"contents": "read", "packages": "write"}
        )

    def test_required_schema_gate_executes_this_regression_suite(self) -> None:
        workflow = load_workflow("_required.yml")
        schema_step = named_step(
            workflow, "schema-validation", "Validate workflow schemas"
        )
        step = named_step(workflow, "schema-validation", "Test merge-queue readiness")
        # uv.lock records each dependency as a `[[package]]` TOML block; read the
        # PyYAML block's `version` field (the canonical uv pin) rather than parsing
        # wheel-URL filenames, which vary between sdist/wheel entries.
        lock_text = LOCK_PATH.read_text()
        pyyaml_block = re.search(
            r'\[\[package\]\]\nname = "pyyaml"\nversion = "([^"]+)"',
            lock_text,
        )
        locked_versions = {pyyaml_block.group(1)} if pyyaml_block else set()
        self.assertEqual(len(locked_versions), 1)
        locked_version = locked_versions.pop()
        self.assertIn(f"PyYAML=={locked_version}", schema_step["run"])
        # Podman-first: the regression suite runs inside the CI container.
        self.assertIn("python3 test/test_merge_queue.py", step["run"])
        self.assertIn("nestor-ci:local", step["run"])

    def test_governance_relative_links_resolve(self) -> None:
        for document in GOVERNANCE_DOCS:
            for target in re.findall(r"\[[^]]+\]\(([^)]+)\)", document.read_text()):
                if target.startswith(("#", "http://", "https://", "mailto:")):
                    continue
                path = (document.parent / target.split("#", 1)[0]).resolve()
                with self.subTest(document=document.name, target=target):
                    self.assertTrue(path.exists(), f"broken relative link: {target}")


if __name__ == "__main__":
    unittest.main(verbosity=2)
