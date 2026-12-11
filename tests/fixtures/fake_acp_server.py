"""Minimal ACP agent over stdio (newline-delimited JSON-RPC 2.0) for tests.

Implements initialize, session/new, session/prompt (streams one
agent_message_chunk, then replies end_turn), session/set_model and
session/cancel. ``--auth-required`` makes session/new fail with the ACP
auth-required error (-32000); ``--prompt-auth-error`` does so on session/prompt;
``--hang`` never answers a prompt. Each request method is appended to the file named
by FAKE_ACP_LOG so tests can assert the handshake really happened.
"""

import json
import os
import sys
import subprocess
from pathlib import Path

AUTH_REQUIRED = "--auth-required" in sys.argv
PROMPT_AUTH_ERROR = "--prompt-auth-error" in sys.argv  # expired login mid-turn
HANG = "--hang" in sys.argv  # never answer a prompt
LOG = os.environ.get("FAKE_ACP_LOG")


def send(obj):
    sys.stdout.write(json.dumps(obj) + "\n")
    sys.stdout.flush()


def log(entry):
    if LOG:
        with open(LOG, "a") as f:
            f.write(json.dumps(entry) + "\n")


def model_options(model):
    return [{"id": "model", "name": "Model", "category": "model", "type": "select",
             "currentValue": model, "options": [{"value": model, "name": model}]}]


def main():
    model = "fake-default"
    prompts = 0
    selections = 0
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        msg = json.loads(line)
        method, mid, params = msg.get("method"), msg.get("id"), msg.get("params") or {}
        if method is None:
            continue  # a response to something we never sent
        log({"method": method, "publisher_present": any(
            k in os.environ for k in ("PUBLISHER_SECRET", "GH_TOKEN", "GITHUB_TOKEN", "GITLAB_TOKEN", "GL_TOKEN")
        )})
        if method == "initialize":
            send({"jsonrpc": "2.0", "id": mid, "result": {
                "protocolVersion": 1,
                "agentInfo": {"name": "fake-acp", "version": "0.0.1"},
                "agentCapabilities": {},
                "authMethods": [],
            }})
        elif method == "session/new":
            if AUTH_REQUIRED:
                send({"jsonrpc": "2.0", "id": mid, "error": {
                    "code": -32000, "message": "Authentication required"}})
            else:
                if "--delivery" in sys.argv or "--partial-work" in sys.argv:
                    os.chdir(params["cwd"])
                state = {} if "--legacy-model" in sys.argv else {"configOptions": model_options(model)}
                send({"jsonrpc": "2.0", "id": mid, "result": {"sessionId": "fake-session-1", **state,
                    "models": {"currentModelId": model, "availableModels": [
                        {"modelId": model, "name": "Fixture default"}]}}})
        elif method in ("session/set_model", "session/set_config_option"):
            selections += 1
            if "--pre-prompt-model-update" in sys.argv and selections > 1:
                send({"jsonrpc": "2.0", "method": "session/update", "params": {
                    "sessionId": params["sessionId"], "update": {
                        "sessionUpdate": "config_option_update", "configOptions": model_options("other-model")}}})
            if "--verify-transient" in sys.argv and selections > 1:
                send({"jsonrpc": "2.0", "id": mid, "error": {
                    "code": -32603, "message": "Internal error",
                    "data": {"codexErrorInfo": "serverOverloaded"}}})
                continue
            if "--verify-usage-limit" in sys.argv and selections > 1:
                send({"jsonrpc": "2.0", "id": mid, "error": {
                    "code": -32603, "message": "You've hit your usage limit",
                    "data": {"codexErrorInfo": "usageLimitExceeded"}}})
                continue
            if "--malformed-selection" in sys.argv and selections > 1:
                send({"jsonrpc": "2.0", "id": mid, "result": {}})
                continue
            if "--ignore-model" in sys.argv:
                send({"jsonrpc": "2.0", "id": mid, "error": {"code": -32602, "message": "Invalid params"}})
                continue
            if "--reject-model" in sys.argv:
                send({"jsonrpc": "2.0", "id": mid, "error": {
                    "code": -32602, "message": "Unknown fixture model"}})
                continue
            if "--accepted-alias" not in sys.argv:
                model = params.get("modelId") or params.get("value") or model
            options = [] if "--missing-model" in sys.argv else model_options(model)
            if any(flag in sys.argv for flag in ("--duplicate-selection", "--malformed-duplicate-selection")) and selections > 1:
                options += model_options("other-model")
                if "--malformed-duplicate-selection" in sys.argv:
                    del options[-1]["name"]
            if "--conflicting-model-alias-selection" in sys.argv and selections > 1:
                options[0]["current_value"] = "other-model"
            send({"jsonrpc": "2.0", "id": mid, "result": {"configOptions": options}})
            if "--post-selection-model-update" in sys.argv and selections > 1:
                send({"jsonrpc": "2.0", "method": "session/update", "params": {
                    "sessionId": params["sessionId"], "update": {
                        "sessionUpdate": "config_option_update", "configOptions": model_options("other-model")}}})
        elif method == "session/prompt":
            text = " ".join(
                b.get("text", "") for b in params.get("prompt", []) if b.get("type") == "text"
            )
            log({"prompt": text, "model": model})
            prompts += 1
            if any(flag in sys.argv for flag in ("--undiscriminated-update", "--duplicate-model-update", "--malformed-duplicate-update",
                                                    "--conflicting-model-alias-update")):
                old_model, model = model, "other-model"
                update = {"configOptions": model_options(model)}
                if "--undiscriminated-update" not in sys.argv:
                    options = model_options(old_model)
                    if "--conflicting-model-alias-update" in sys.argv:
                        options[0]["current_value"] = model
                    else:
                        options += model_options(model)
                    if "--malformed-duplicate-update" in sys.argv:
                        del options[-1]["name"]
                    update = {"sessionUpdate": "config_option_update", "configOptions": options}
                send({"jsonrpc": "2.0", "method": "session/update", "params": {
                    "sessionId": params["sessionId"], "update": update}})
            if any(flag in sys.argv for flag in ("--changed-model-update", "--unknown-model-update", "--removed-model-update", "--blank-model-update")):
                model = "other-model" if "--changed-model-update" in sys.argv else ""
                if "--blank-model-update" in sys.argv:
                    model = "   "
                options = [] if "--removed-model-update" in sys.argv else model_options(model)
                send({"jsonrpc": "2.0", "method": "session/update", "params": {
                    "sessionId": params["sessionId"], "update": {
                        "sessionUpdate": "config_option_update", "configOptions": options}}})
            if any(flag in sys.argv for flag in ("--malformed-model-update", "--malformed-model-value",
                                                 "--malformed-session-id", "--snake-model-update")):
                update = {"sessionUpdate": "config_option_update"}
                if "--malformed-model-value" in sys.argv:
                    options = model_options(model)
                    del options[0]["currentValue"]
                    update["configOptions"] = options
                if "--snake-model-update" in sys.argv:
                    update = {"session_update": "config_option_update", "config_options": []}
                if "--malformed-session-id" in sys.argv:
                    update["configOptions"] = model_options(model)
                send({"jsonrpc": "2.0", "method": "session/update", "params": {
                    "sessionId": None if "--malformed-session-id" in sys.argv else params["sessionId"],
                    "update": update}})
            if "--partial-work" in sys.argv:
                Path("partial.txt").write_text("retained partial work\n")
            if "--usage-limit" in sys.argv or "--claude-usage-limit" in sys.argv:
                # Source-derived shapes, NOT captured exhausted-provider responses.
                data = {"message": "source fixture: quota exhausted", "codexErrorInfo": "usageLimitExceeded"}
                message = "Internal error"
                if "--claude-usage-limit" in sys.argv:
                    data = {"errorKind": "rate_limit"}
                    message = "You're out of usage credits"
                send({"jsonrpc": "2.0", "id": mid, "error": {"code": -32603, "message": message, "data": data}})
                continue
            if "--transient" in sys.argv or ("--transient-once" in sys.argv and prompts == 1):
                send({"jsonrpc": "2.0", "id": mid, "error": {"code": -32603, "message": "Internal error",
                    "data": {"message": "source fixture", "codexErrorInfo": "serverOverloaded"}}})
                continue
            if "--unknown-error" in sys.argv:
                send({"jsonrpc": "2.0", "id": mid, "error": {"code": -32602, "message": "unknown fixture error"}})
                continue
            if HANG:
                continue
            if PROMPT_AUTH_ERROR:
                send({"jsonrpc": "2.0", "id": mid, "error": {
                    "code": -32000, "message": "Authentication required"}})
                continue
            reply = f"fake-acp[{model}] saw: {text}"
            if "--delivery" in sys.argv:
                if text.startswith("Write a scoped"):
                    reply = "Add answer.txt containing 42. Check its contents."
                elif text.startswith("Implement the approved"):
                    Path("answer.txt").write_text("42\n")
                    subprocess.run(["git", "add", "answer.txt"], check=True)
                    subprocess.run(["git", "commit", "-m", "Add answer"], check=True, stdout=subprocess.DEVNULL)
                    reply = "Implemented and committed."
                else:
                    reply = "Meets the acceptance criteria.\nVERDICT: APPROVE"
            send({"jsonrpc": "2.0", "method": "session/update", "params": {
                "sessionId": params["sessionId"],
                "update": {"sessionUpdate": "agent_message_chunk",
                           "content": {"type": "text",
                                       "text": reply}},
            }})
            send({"jsonrpc": "2.0", "id": mid, "result": {"stopReason": "end_turn"}})
        elif mid is not None:
            send({"jsonrpc": "2.0", "id": mid, "result": {}})


if __name__ == "__main__":
    main()
