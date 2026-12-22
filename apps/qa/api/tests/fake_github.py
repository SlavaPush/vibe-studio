import fcntl
import json
import os
import signal
import subprocess
from contextlib import contextmanager
from pathlib import Path

from app import github

FIELDS = ("number", "branch", "base", "head", "state", "draft", "merged")
GIT_ENV = {
    "PATH": os.environ.get("PATH", "/usr/bin:/bin"), "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull,
    "GIT_TERMINAL_PROMPT": "0", "LC_ALL": "C", "GIT_AUTHOR_NAME": "Owner", "GIT_AUTHOR_EMAIL": "owner@example.invalid",
    "GIT_COMMITTER_NAME": "Owner", "GIT_COMMITTER_EMAIL": "owner@example.invalid",
}


class Crash(BaseException):
    pass


def git(directory, *args, data=None):
    return subprocess.run(["git", "-C", str(directory), "-c", "core.hooksPath=" + os.devnull, *args], input=data,
                          env=GIT_ENV, capture_output=True, check=False)


class FakeGitHub:
    def __init__(self, root):
        self.root = Path(root)
        self.origin = self.root / "origin.git"
        self.file = self.root / "state.json"

    @classmethod
    def create(cls, root, source):
        root.mkdir(parents=True)
        done = git(root, "clone", "--quiet", "--bare", "--no-hardlinks", str(source), str(root / "origin.git"))
        assert done.returncode == 0, done.stderr
        hub = cls(root)
        hub.file.write_text(json.dumps({"pulls": [], "faults": {}, "calls": [], "ci": {}}))
        return hub

    @contextmanager
    def state(self):
        with open(self.root / "state.lock", "a+") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            data = json.loads(self.file.read_text())
            yield data
            self.file.write_text(json.dumps(data))

    def begin(self, method, *args):
        with self.state() as data:
            data["calls"].append([method, *args])
            queue = data["faults"].get(method, [])
            fault = queue.pop(0) if queue else None
        if fault == "unavailable":
            raise github.Unavailable()
        if fault == "rejected":
            raise github.Rejected(422)
        if fault == "kill_before":
            os.kill(os.getpid(), signal.SIGKILL)
        return fault

    @staticmethod
    def after(fault):
        if fault == "lost":
            raise github.Unavailable()
        if fault == "crash":
            raise Crash()
        if fault == "kill":
            os.kill(os.getpid(), signal.SIGKILL)

    def tip(self, name):
        done = git(self.origin, "rev-parse", "--verify", "--quiet", f"refs/heads/{name}^{{commit}}")
        return done.stdout.decode().strip() or None

    def on_main(self, sha):
        self.after(fault := self.begin("on_main", sha))
        return git(self.origin, "merge-base", "--is-ancestor", sha, "refs/heads/main").returncode == 0

    def branch(self, name):
        self.after(fault := self.begin("branch", name))
        return self.tip(name)

    def push(self, source, commit, branch):
        fault = self.begin("push", commit, branch)
        done = git(source, "push", "--porcelain", f"--force-with-lease=refs/heads/{branch}:", str(self.origin),
                   f"{commit}:refs/heads/{branch}")
        if done.returncode != 0:
            raise github.Rejected(422)
        self.after(fault)

    def pulls(self, branch):
        self.after(fault := self.begin("pulls", branch))
        with self.state() as data:
            return [github.Pull(**{key: item[key] for key in FIELDS}) for item in data["pulls"] if item["branch"] == branch]

    def create_pull(self, branch, base, title, body):
        fault = self.begin("create_pull", branch, base)
        head = self.tip(branch)
        with self.state() as data:
            if head is None or base != github.MAIN or any(
                    item["branch"] == branch and item["state"] == "open" for item in data["pulls"]):
                refused = True
            else:
                refused = False
                item = {"number": len(data["pulls"]) + 1, "branch": branch, "base": base, "head": head,
                        "state": "open", "draft": True, "merged": False, "title": title, "body": body}
                data["pulls"].append(item)
        if refused:
            raise github.Rejected(422)
        self.after(fault)
        return github.Pull(**{key: item[key] for key in FIELDS})

    def pull(self, number):
        self.after(fault := self.begin("pull", number))
        with self.state() as data:
            items = [item for item in data["pulls"] if item["number"] == number]
        if not items:
            raise github.Rejected(404)
        return github.Pull(**{key: items[0][key] for key in FIELDS})

    def ci(self, sha):
        self.after(fault := self.begin("ci", sha))
        with self.state() as data:
            return data["ci"].get(sha, "pending")

    def fault(self, method, *actions):
        with self.state() as data:
            data["faults"].setdefault(method, []).extend(actions)

    def calls(self, method=None):
        with self.state() as data:
            return [call for call in data["calls"] if method is None or call[0] == method]

    def stored(self):
        with self.state() as data:
            return data["pulls"]

    def change(self, number, **fields):
        with self.state() as data:
            for item in data["pulls"]:
                if item["number"] == number:
                    item.update(fields)

    def add_pull(self, branch, head, base=github.MAIN):
        with self.state() as data:
            data["pulls"].append({"number": len(data["pulls"]) + 1, "branch": branch, "base": base, "head": head,
                                  "state": "open", "draft": False, "merged": False, "title": "Чужой PR", "body": ""})

    def set_ci(self, sha, value):
        with self.state() as data:
            data["ci"][sha] = value

    def commit(self, parent, message):
        tree = git(self.origin, "rev-parse", f"{parent}^{{tree}}").stdout.decode().strip()
        done = git(self.origin, "commit-tree", tree, "-p", parent, "-m", message)
        assert done.returncode == 0, done.stderr
        return done.stdout.decode().strip()

    def set_branch(self, name, sha):
        if sha is None:
            assert git(self.origin, "update-ref", "-d", f"refs/heads/{name}").returncode == 0
        else:
            assert git(self.origin, "update-ref", f"refs/heads/{name}", sha).returncode == 0
        with self.state() as data:
            for item in data["pulls"]:
                if item["branch"] == name and item["state"] == "open" and sha:
                    item["head"] = sha
