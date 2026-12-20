import json
from dataclasses import dataclass
from pathlib import Path

import yaml

from app.branch_check import run_git

PR_EVENTS = ("pull_request", "pull_request_target")


@dataclass(frozen=True)
class RequiredCheck:
    name: str
    workflow: str
    pr_event: str
    push_event: str | None


def _events(workflow: dict) -> list[str]:
    triggers = workflow.get("on", workflow.get(True))
    if isinstance(triggers, str):
        return [triggers]
    return list(triggers or [])


def load_required_checks(root: Path, ref: str = "refs/heads/main") -> list[RequiredCheck]:
    sha = run_git("rev-parse", "--verify", f"{ref}^{{commit}}", cwd=root).decode().strip()
    ruleset = json.loads(run_git("cat-file", "blob", f"{sha}:.github/rulesets/main.json", cwd=root))
    names = [
        check["context"]
        for rule in ruleset["rules"]
        if rule["type"] == "required_status_checks"
        for check in rule["parameters"]["required_status_checks"]
    ]
    if not all(isinstance(name, str) and name.strip() for name in names) or len(names) != len(set(names)):
        raise ValueError("Некорректный список обязательных проверок main.")
    jobs: dict[str, RequiredCheck] = {}
    files = run_git("ls-tree", "-z", "--name-only", f"{sha}:.github/workflows", cwd=root)
    for filename in files.decode().split("\0"):
        if not filename.endswith((".yml", ".yaml")):
            continue
        path = f".github/workflows/{filename}"
        workflow = yaml.safe_load(run_git("cat-file", "blob", f"{sha}:{path}", cwd=root))
        events = _events(workflow)
        pr_event = next((event for event in PR_EVENTS if event in events), None)
        if pr_event is None:
            continue
        push_event = "push" if "push" in events else None
        for job_id, job in workflow.get("jobs", {}).items():
            name = job.get("name", job_id)
            if name in names and name in jobs:
                raise ValueError("Обязательная проверка определена в нескольких заданиях.")
            jobs[name] = RequiredCheck(name, path, pr_event, push_event)
    missing = [name for name in names if name not in jobs]
    if missing or not names:
        raise ValueError(f"Обязательные проверки без workflow pull request: {', '.join(missing) or 'список пуст'}")
    if "factory-paths" not in names or jobs["factory-paths"].pr_event != "pull_request_target":
        raise ValueError("Для main отсутствует обязательная проверка factory-paths на pull_request_target.")
    if not any(jobs[name].push_event for name in names):
        raise ValueError("Для main отсутствуют обязательные проверки при push.")
    return [jobs[name] for name in names]
