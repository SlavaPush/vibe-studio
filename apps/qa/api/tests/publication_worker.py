import asyncio
import os
import signal
from pathlib import Path

from apps.qa.changes.reader import CHAT, TESTS, Repositories
from app import planner, publisher
from fake_github import FakeGitHub


async def main():
    planner.CHECK_SECONDS = 0.5
    publisher.REFRESH_SECONDS = 0
    repositories = Repositories({CHAT: os.environ["QA_CHAT_REPOSITORY"], TESTS: os.environ["QA_TESTS_REPOSITORY"]})
    publishing = publisher.Publishing(os.environ["QA_ORIGIN"], os.environ["VIBE_CHAT_E2E_URL"])
    context = planner.Context(os.environ["DATABASE_URL"], repositories, None, None, publishing,
                              FakeGitHub(Path(os.environ["QA_FAKE_GITHUB"])))
    stop = asyncio.Event()
    asyncio.get_running_loop().add_signal_handler(signal.SIGTERM, stop.set)
    await planner.serve(context, stop)


if __name__ == "__main__":
    asyncio.run(main())
