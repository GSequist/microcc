"""Run one claimed work item through microcc-headless and decide its next step from the typed JSON result."""

import hashlib
import json
import subprocess
import sys
from typing import TypedDict

from micro_cc.cron import db


class Settings(TypedDict):
    lease_s: int                 # claim lease; extended every lease_s / 3 while headless lives
    max_attempts: int            # kills / crashes / model errors before the item is failed
    max_loops: int | None
    loop_resumes: int            # resumes after a loop limit before the item is failed
    skills: list[str] | None     # --skills allowlist; None = every installed skill
    disallowed_tools: list[str]
    no_subagents: bool
    answer_deadline_s: int | None


DEFAULT_SETTINGS = Settings(lease_s=300, max_attempts=3, max_loops=None, loop_resumes=1, skills=None,
                            disallowed_tools=[], no_subagents=False, answer_deadline_s=None)
HEADLESS = [sys.executable, "-m", "micro_cc.start_headless_"]  # same interpreter: micro-cc is installed beside us


class Result(TypedDict):
    status: str
    outcome: str                 # done | needs_input | failed | stopped | unknown
    reason: str
    decided_by: str              # harness | model
    summary: str
    body: str
    question: dict | None


class Next(TypedDict):
    state: db.RunState
    next_mode: db.NextMode
    retry_in_s: int | None
    notify: bool                 # a person should hear about it


class Ran(TypedDict):
    item_key: str
    project_dir: str
    attempt: int
    result: Result
    next: Next
    wait_id: str | None          # set when the run asked a question


def decide(result: Result, attempts: int, settings: Settings) -> Next:
    """The whole policy: a run's typed outcome -> the item's next state, next launch mode, and whether to notify."""
    reason, outcome = result["reason"], result["outcome"]
    exhausted = attempts >= settings["max_attempts"]
    if outcome == "done":
        # STATUS: DONE_QUIET -> reason nothing_to_report: the agent checked and found nothing worth a message.
        return Next(state="done", next_mode="prompt", retry_in_s=None, notify=reason != "nothing_to_report")
    if outcome == "needs_input":
        return Next(state="waiting", next_mode="answer", retry_in_s=None, notify=True)
    if reason == "busy":  # another process holds this conversation: not a failure, try again soon
        return Next(state="pending", next_mode="prompt", retry_in_s=60, notify=False)
    if reason in ("killed", "crashed", "wait_timeout"):  # the work is in the transcript: continue its tail
        return Next(state="failed" if exhausted else "pending", next_mode="resume", retry_in_s=None, notify=exhausted)
    if reason == "loop_limit":
        over = attempts > settings["loop_resumes"]
        return Next(state="failed" if over else "pending", next_mode="resume", retry_in_s=None, notify=over)
    if reason == "model_error":  # provider trouble: back off, don't wake anyone until it keeps failing
        return Next(state="failed" if exhausted else "pending", next_mode="resume",
                    retry_in_s=None if exhausted else 60 * 2 ** attempts, notify=exhausted)
    return Next(state="failed", next_mode="prompt", retry_in_s=None, notify=True)  # model_reported failure, refused, ...


def run_one(conn, job: str, settings: Settings, worker: str, headless: list[str] = HEADLESS) -> Ran | None:
    """Claim one item of job, run headless on it while holding the lease, record the outcome; None when idle."""
    run = db.claim(conn, job, worker, settings["lease_s"])
    if run is None:
        return None
    key = run["item_key"]

    argv = [*headless, run["project_dir"]]
    answers: list[db.Wait] = []
    if run["next_mode"] == "resume":
        argv.append("--resume")
    elif run["next_mode"] == "answer":
        answers = db.open_answers(conn, job, key)
        argv.append("\n\n".join(
            f"Answer from {w['answered_by']} to your question ({w['question'].get('text', '')}):\n"
            f"{w['answer'].get('text', json.dumps(w['answer']))}" for w in answers
        ) or "Continue.")
    else:
        argv.append(run["prompt"])
    argv += ["--output-format", "json", "--run-id", f"{job}:{key}:{run['attempts']}"]
    if settings["max_loops"]:
        argv += ["--max-loops", str(settings["max_loops"])]
    if settings["skills"] is not None:
        argv += ["--skills", ",".join(settings["skills"])]
    if settings["disallowed_tools"]:
        argv += ["--disallowed-tools", ",".join(settings["disallowed_tools"])]
    if settings["no_subagents"]:
        argv.append("--no-subagents")

    # The lease lives exactly as long as the process: a run waiting on subagents for hours keeps its claim,
    # a dead replica stops extending it and another replica resumes the item once it lapses.
    proc = subprocess.Popen(argv, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
    while True:
        try:
            out, _ = proc.communicate(timeout=max(1, settings["lease_s"] // 3))
            break
        except subprocess.TimeoutExpired:
            if not db.extend_lease(conn, job, key, worker, settings["lease_s"]):
                proc.terminate()  # another worker owns the item now; headless ends its transcript on SIGTERM
                proc.communicate()
                return None

    try:
        raw = json.loads(out.strip().splitlines()[-1])
        result = Result(status=raw.get("status", ""), outcome=raw.get("outcome", "unknown"),
                        reason=raw.get("reason", "unknown"), decided_by=raw.get("decided_by", "harness"),
                        summary=raw.get("summary", ""), body=raw.get("body", ""), question=raw.get("question"))
    except (ValueError, IndexError):
        result = Result(status="FAILED", outcome="failed", reason="crashed", decided_by="harness",
                        summary=f"headless exited {proc.returncode} without a result line", body="", question=None)

    nxt = decide(result, run["attempts"], settings)
    if result["reason"] in ("busy", "refused"):  # headless never stored the prompt: keep the mode and the answers
        nxt["next_mode"] = run["next_mode"]
    else:
        db.consume_answers(conn, [str(w["id"]) for w in answers])
    wait_id = None
    if nxt["state"] == "waiting":
        question = result["question"] or {"text": result["summary"]}
        if "text" not in question:  # ask_user_question payload: the first question's text
            question = {"text": (question.get("questions") or [{}])[0].get("question", result["summary"]), **question}
        wait_key = hashlib.sha256(question["text"].encode()).hexdigest()[:16]  # the same question twice is one wait
        wait_id = str(db.open_wait(conn, job, key, wait_key, "question", question, settings["answer_deadline_s"])["id"])
    db.finish(conn, job, key, worker, nxt["state"], nxt["next_mode"], nxt["retry_in_s"],
              {"outcome": result["outcome"], "reason": result["reason"], "summary": result["summary"], "body": result["body"]})
    return Ran(item_key=key, project_dir=run["project_dir"], attempt=run["attempts"], result=result, next=nxt,
               wait_id=wait_id)
