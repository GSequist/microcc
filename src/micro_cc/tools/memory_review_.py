"""After a checkpoint fold, the model reviews long-term memory against the new summary (bounded tool rounds)."""

from micro_cc.models import model_call
from micro_cc.models.schema import function_to_schema
from micro_cc.tools.memory_tool_ import memory_
from micro_cc.tools.search_history_tool_ import search_history_
from micro_cc.utils import memory_store_, tool_hooks_
from micro_cc.utils.msg_store_ import store_memory_review_recap
from micro_cc.utils.tokenization_simple import save_token_stats, token_stats

# Projects with a memory review in flight; a second one is skipped.
_reviewing: set[str] = set()
_MEMORY_REVIEW_MAX_ROUNDS = 12  # model turns one review may take


async def review_memory(new_summary: str, model: str, project_dir: str) -> None:
    """After a real fold, let the model add/edit/delete memory entries from the new summary (bounded rounds, own task, swallows errors)."""
    if project_dir in _reviewing:
        return
    _reviewing.add(project_dir)
    try:
        manifest_parts = []
        global_items = memory_store_.list_memories()
        if global_items:
            manifest_parts.append(
                "Global (all projects):\n"
                + "\n".join(f"- {it['key']} — {it['description']}" for it in global_items)
            )
        project_items = memory_store_.list_memories(project_dir=project_dir)
        if project_items:
            manifest_parts.append(
                "Project (this project_dir only):\n"
                + "\n".join(f"- {it['key']} — {it['description']}" for it in project_items)
            )
        manifest = "\n\n".join(manifest_parts) if manifest_parts else "(empty — no entries in either scope yet)"

        instructions = (
            "A chunk of conversation was just folded into a checkpoint summary "
            "(below). Review it against your existing memory manifest (also "
            "below) and decide: add a new durable entry, edit an existing one "
            "that's now stale or incomplete, delete one now contradicted, or do "
            "nothing if there's nothing here worth keeping long-term. Use the "
            "memory_ tool for any of those — scope='global' for facts that hold "
            "regardless of project, scope='project' for facts specific to this "
            "codebase. Call memory_(action='get', ...) first if you need an "
            "existing entry's full content before editing it — you can call "
            "memory_ several times in the same turn (e.g. get two different "
            "keys at once) rather than one call per turn. "
            "The summary is a paraphrase — before adding or editing an entry, verify "
            "the fact with search_history_ (exact words, not paraphrase) and fix or "
            "delete entries the history contradicts. End each entry's content with "
            "'evidence: #<msg index>' from the search hit. "
            "When you're done (including doing nothing), reply with a short "
            "confirmation and no further tool calls.\n\n"
            f"<memory-manifest>\n{manifest}\n</memory-manifest>\n\n"
            f"<newly-folded-summary>\n{new_summary}\n</newly-folded-summary>"
        )

        input_msgs = [{"role": "user", "content": instructions}]
        tools = [function_to_schema(memory_), function_to_schema(search_history_)]

        TOOLS = {"memory_": memory_, "search_history_": search_history_}

        # '+ key' / '~ key' / '- key' per applied add/edit/delete, kept across rounds.
        change_log: list[str] = []
        APPLIED_PREFIX = {
            "add": ("+", "Added memory entry"),
            "edit": ("~", "Updated memory entry"),
            "delete": ("-", "Deleted memory entry"),
        }

        for _ in range(_MEMORY_REVIEW_MAX_ROUNDS):
            resp = await model_call(input_msgs, model, max_tokens=1024, tools=tools)
            if not resp:
                break
            in_tok, out_tok = resp.usage.get("input", 0), resp.usage.get("output", 0)
            if in_tok or out_tok:
                token_stats["total_input"] += in_tok
                token_stats["output"] += out_tok
                save_token_stats(project_dir)
            if not resp.content:
                break
            tool_blocks = [b for b in resp.content if getattr(b, "type", None) == "tool_use"]
            if not tool_blocks:
                break

            input_msgs.append({
                "role": "assistant",
                "content": [{"type": "tool_use", "id": b.id, "name": b.name, "input": b.input} for b in tool_blocks],
            })

            tool_result_blocks = []
            for b in tool_blocks:
                fn = TOOLS.get(b.name)
                if fn is None:
                    result = f"Error: unexpected tool '{b.name}' in memory review."
                else:
                    # The same hooks as in the loop: a policy on memory_ holds here too. Nobody can approve a parked call here.
                    args, instead = await tool_hooks_.before(b.name, b.input, project_dir)
                    if isinstance(instead, dict):
                        instead = f"Not run: it needs a person's approval ({instead['key']})."
                    result = instead if instead is not None else await fn(**args, project_dir=project_dir)

                    # TUI recap: applied memory_ writes only
                    if b.name == "memory_":
                        marker = APPLIED_PREFIX.get(b.input.get("action"))
                        key = (b.input.get("key") or "").strip()
                        if marker and key and result.startswith(marker[1]):
                            trimmed = key if len(key) <= 50 else key[:49] + "…"
                            change_log.append(f"{marker[0]} {trimmed}")
                tool_result_blocks.append({
                    "type": "tool_result", "tool_use_id": b.id, "content": str(result),
                })
            input_msgs.append({"role": "user", "content": tool_result_blocks})

        if change_log:
            store_memory_review_recap(project_dir, "; ".join(change_log))
    except Exception:  # a review never breaks the session, but it must never fail silently again
        import datetime
        import os
        import traceback
        log = os.path.expanduser("~/.micro-cc/memory_review_errors.log")
        try:
            os.makedirs(os.path.dirname(log), exist_ok=True)
            with open(log, "a") as f:
                f.write(f"--- {datetime.datetime.now().isoformat(timespec='seconds')} {project_dir}\n{traceback.format_exc()}\n")
        except OSError:
            pass
        return
    finally:
        _reviewing.discard(project_dir)
