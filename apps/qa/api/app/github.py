from dataclasses import dataclass
from pathlib import Path
from typing import Literal, Protocol

MAIN = "main"
CHECKS = ("pending", "passed", "failed")


class Rejected(Exception):
    def __init__(self, status: int):
        super().__init__(f"HTTP {status}")
        self.status = status


class Unavailable(Exception):
    pass


@dataclass(frozen=True)
class Pull:
    number: int
    branch: str
    base: str
    head: str
    state: Literal["open", "closed"]
    draft: bool
    merged: bool

    @property
    def status(self) -> str:
        if self.merged:
            return "merged"
        if self.state == "closed":
            return "closed"
        return "draft" if self.draft else "open"


class Remote(Protocol):
    def on_main(self, sha: str) -> bool: ...

    def branch(self, name: str) -> str | None: ...

    def push(self, source: Path, commit: str, branch: str) -> None: ...

    def pulls(self, branch: str) -> list[Pull]: ...

    def create_pull(self, branch: str, base: str, title: str, body: str) -> Pull: ...

    def pull(self, number: int) -> Pull: ...

    def ci(self, sha: str) -> Literal["pending", "passed", "failed"]: ...
