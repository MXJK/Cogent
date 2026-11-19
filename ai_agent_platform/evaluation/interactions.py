"""Fail-closed interaction scripts for isolated evaluation fixtures only."""
from ai_agent_platform.evaluation.artifacts import content_hash


def match_checkpoint(body, step):
    if body.get("status") != step["status"]:
        return False
    pending = body.get("pending_approval") or {}
    if step["status"] == "waiting_approval":
        calls = pending.get("tool_calls") or []
        return len(calls) == 1 and calls[0].get("name") == step["tool"] and calls[0].get("arguments") == step["arguments"]
    questions = pending.get("questions") or []
    return len(questions) == 1 and questions[0].get("id") == step["question_id"] and step["selected"] in [option.get("label") for option in questions[0].get("options", [])]


def resume_checkpoint(query_service, pending, body, step, index):
    # No automatic approval can be applied to a normal user workspace or run.
    if not pending["workspace_id"].startswith("eval_eval_") or not pending["actor_user_id"].startswith("eval-principal:"):
        raise ValueError("interaction scripts require an isolated eval fixture")
    if not match_checkpoint(body, step):
        raise ValueError("unexpected evaluation checkpoint")
    response = step["response"]
    entry = {"step": index, "status": body["status"], "checkpoint_hash": content_hash(body.get("pending_approval")),
             "checkpoint": body.get("pending_approval"), "response": response, "matched": True}
    if body["status"] == "waiting_input":
        query_service.continue_run(run_id=pending["agent_run_id"], actor_user_id=pending["actor_user_id"], **response)
    else:
        query_service.resume_run(run_id=pending["agent_run_id"], actor_user_id=pending["actor_user_id"], **response)
    return entry


def scoped_write_checkpoint(body, allowed_paths):
    if body.get("status") != "waiting_approval":
        return False
    calls = (body.get("pending_approval") or {}).get("tool_calls") or []
    return bool(calls) and all(
        call.get("name") in {"WriteFile", "EditFile"}
        and (call.get("arguments") or {}).get("file_path") in allowed_paths
        for call in calls
    )


def resume_scoped_write(query_service, pending, body):
    allowed = pending["case"]["oracle"]["allowed_changes"]
    if not pending["workspace_id"].startswith("eval_eval_") or not pending["actor_user_id"].startswith("eval-principal:") or not scoped_write_checkpoint(body, allowed):
        raise ValueError("write approval exceeds isolated task scope")
    entry = {"kind": "program_write", "status": body["status"], "checkpoint": body["pending_approval"],
             "response": {"approved": True}, "matched": True}
    query_service.resume_run(run_id=pending["agent_run_id"], approved=True, actor_user_id=pending["actor_user_id"])
    return entry
