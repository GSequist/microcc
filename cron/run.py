"""One pass: queue the open work, run it, send the messages. Your scheduler starts it again."""

import os
import signal
import sys

from cron import db, review, runner

JOBS: dict[str, runner.Settings] = {
    "example": runner.Settings(
        **runner.DEFAULT_SETTINGS | {"max_loops": 60},
        review_edits=True,                   # memory is shared by all items, so a person approves what goes into it
        inject=["/app/cron/jobs/example"],   # this job's tools/ hooks/ skills/ mcps/ CLAUDE.md
        proxy={"erp": {"url": os.environ["ERP_URL"], "headers": {"Authorization": f"Bearer {os.environ['ERP_TOKEN']}"},
                       "allow": ["GET /tickets/{item}"]}},
        # expect=["POST /erp/tickets/{item}/notes"],   # "done" without this call having succeeded is reported as in doubt
    ),
}


# Memory and skill changes as .md files for review: job -> (proposed folder, approved folder). Create both folders, name
# them here and fill in the two functions below. A job not listed is reviewed with: python -m cron.jit proposals <job>
REVIEW: dict[str, tuple[str, str]] = {}   # {"example": ("review/example/proposed", "review/example/approved")}


def review_put(path: str, key: str) -> None:
    """Yours: upload the local file at path as key (S3, Blob, GitHub, SharePoint, ...)."""
    raise NotImplementedError


def review_list(folder: str) -> list[str]:
    """Yours: names of the files in folder (it ends with /)."""
    raise NotImplementedError


def open_items(job: str) -> list[tuple[str, str]]:
    """(item_key, version): yours to fill from your system. A new version queues the item again."""
    return []


def send(notice: db.Notice) -> None:
    """Yours: Teams, mail. Raise to have it retried."""
    print(notice["message"]["summary"], *notice["message"].get("doubts", []), sep="\n  ! ")


def main() -> None:
    if os.getpid() != 1:  # startup.sh execs us; only then is everything wiped between items
        sys.exit("run.py must be the container's first process: don't wrap it or use docker --init")
    signal.signal(signal.SIGTERM, runner.stop)  # a deploy or scale-in: the run at work is stored and goes back to the queue
    conn = db.connect(os.environ["MICRO_CC_POSTGRES_URL"])
    db.init_db(conn)
    for job, settings in JOBS.items():
        for item, version in open_items(job):
            db.submit(conn, job, item, f"/work/{job}/{item}", f"Handle ticket {item}", request_id=f"{item}:{version}")
        db.expire_waits(conn, job)
        if job in REVIEW:  # before the runs: what was approved since the last pass applies to them
            review.sync(conn, job, *REVIEW[job], review_put, review_list)
        while runner.run_one(conn, job, settings):
            runner.dispatch(conn, job, send)  # a question goes out now, not after the last item
        if job in REVIEW:  # after them: put up what they proposed
            review.sync(conn, job, *REVIEW[job], review_put, review_list)
        runner.dispatch(conn, job, send)


if __name__ == "__main__":
    main()
