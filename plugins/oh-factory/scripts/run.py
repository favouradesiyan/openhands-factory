"""Dispatch an OpenHands Automation run to the installed factory CLI."""

from contextlib import closing
from http.client import HTTPConnection, HTTPException, HTTPSConnection
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import tomllib
from urllib.parse import urlsplit


REQUIRED = {"mode", "cli_path", "config_path", "project", "state_db", "workspace", "repo", "ready_label"}
BASE_ENV = {
    "PATH", "HOME", "USER", "LOGNAME", "SHELL", "LANG", "LC_ALL", "LC_CTYPE", "TMPDIR", "TZ",
    "SSL_CERT_FILE", "SSL_CERT_DIR", "CODEX_PATH", "CODEX_HOME",
}
CONTROL_ENV = {
    "SESSION_API_KEY", "LOCAL_BACKEND_API_KEY", "OPENHANDS_AUTOMATION_API_KEY", "OPENHANDS_API_KEY",
    "AGENT_SERVER_URL", "SANDBOX_ID", "OPENHANDS_CLOUD_API_URL", "OPENHANDS_CLOUD_API_KEY",
}
NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
STATUS_LINE = re.compile(r"(.+):issue-([1-9][0-9]*) ([a-z][a-z-]*)")
GATE = (
    'unattended write-enabled execution is gated until issue #26 runtime teardown evidence '
    'and the pinned pilot are accepted; set publication = "dry-run" or use the trusted manual CLI'
)


class InvalidSettings(ValueError):
    """A fixed, safe diagnostic for invalid installation or event data."""


def is_control(name):
    return name in CONTROL_ENV or name.startswith(("AUTOMATION_", "OH_SESSION_"))


def env_name(name):
    return isinstance(name, str) and NAME.fullmatch(name) and not is_control(name)


def absolute_path(value, message):
    if not isinstance(value, str) or "\0" in value or not Path(value).is_absolute():
        raise InvalidSettings(message)
    return Path(value)


def trusted_file(value, message, *, executable=False):
    path = absolute_path(value, message)
    try:
        mode = path.stat().st_mode
    except OSError:
        raise InvalidSettings(message) from None
    if not stat.S_ISREG(mode) or mode & 0o022 or (executable and not os.access(path, os.X_OK)):
        raise InvalidSettings(message)


def read_settings():
    try:
        path = absolute_path(os.environ.get("AUTOMATION_CONFIG_PATH"), "missing absolute automation config path")
        settings = json.loads(path.read_text())
    except InvalidSettings:
        raise
    except (OSError, ValueError):
        raise InvalidSettings("cannot read automation config JSON") from None
    if (not isinstance(settings, dict) or REQUIRED - settings.keys()
            or settings.keys() - REQUIRED - {"pass_env"}
            or any(not isinstance(settings[k], str) or not settings[k].strip() for k in REQUIRED)):
        raise InvalidSettings("invalid automation config fields")
    if settings["mode"] not in ("poll", "github-issue"):
        raise InvalidSettings("invalid automation mode")
    if settings["project"].startswith("-") or not settings["project"].isprintable():
        raise InvalidSettings("invalid project name")
    names = settings.get("pass_env", [])
    if not isinstance(names, list) or not all(env_name(name) for name in names):
        raise InvalidSettings("pass_env contains an invalid or reserved name")
    trusted_file(settings["cli_path"], "CLI must be a trusted absolute executable file", executable=True)
    trusted_file(settings["config_path"], "factory config must be a trusted absolute file")
    return settings


def validate_project(settings):
    try:
        raw = tomllib.loads(Path(settings["config_path"]).read_text())
    except (OSError, ValueError):
        raise InvalidSettings("cannot read factory TOML") from None
    projects = raw.get("projects")
    project = projects.get(settings["project"]) if isinstance(projects, dict) else None
    if not isinstance(project, dict) or project.get("scm") != "github":
        raise InvalidSettings("configured project must use scm = github")
    if (settings["repo"] != project.get("repo")
            or settings["ready_label"] != project.get("ready_label", "factory:ready")):
        raise InvalidSettings("factory repo or ready label differs from the installation")
    for field, configured in (("state_db", raw.get("state_db")), ("workspace", project.get("workspace"))):
        message = f"factory and automation must share the same absolute {field}"
        installed = absolute_path(settings[field], message)
        actual = absolute_path(configured, message)
        try:
            same_path = installed.resolve() == actual.resolve()
        except (OSError, RuntimeError):
            raise InvalidSettings(message) from None
        if not same_path:
            raise InvalidSettings(message)
        if field == "state_db" and (not actual.parent.is_dir()
                or (actual.exists() or actual.is_symlink()) and not actual.is_file()):
            raise InvalidSettings("state_db needs an existing parent and a regular database file if present")
    if not env_name(project.get("token_env")):
        raise InvalidSettings("factory token_env must name a non-reserved environment variable")
    return project


def event_issue(settings):
    try:
        envelope = json.loads(os.environ.get("AUTOMATION_EVENT_PAYLOAD", ""))
    except ValueError:
        raise InvalidSettings("invalid automation event envelope") from None
    if not isinstance(envelope, dict):
        raise InvalidSettings("invalid automation event envelope")
    if settings["mode"] == "poll":
        if envelope.get("trigger") != "cron" or "event" in envelope:
            raise InvalidSettings("poll requires a cron envelope without an event")
        return None
    trigger = envelope.get("trigger_payload")
    event = envelope.get("event")
    if (envelope.get("trigger") != "event" or not isinstance(trigger, dict)
            or trigger.get("source") != "github"
            or not isinstance(event, dict) or event.get("action") != "labeled"):
        raise InvalidSettings("expected a labeled GitHub issue event")
    repo, issue = event.get("repository"), event.get("issue")
    if not isinstance(repo, dict) or repo.get("full_name") != settings["repo"]:
        raise InvalidSettings("event repository does not match the installation")
    if not isinstance(issue, dict) or type(issue.get("number")) is not int or issue["number"] < 1:
        raise InvalidSettings("expected a positive integer issue number")
    labels = issue.get("labels")
    if not isinstance(labels, list) or not any(
        isinstance(label, dict) and label.get("name") == settings["ready_label"] for label in labels
    ):
        raise InvalidSettings("event issue is missing the configured ready label")
    return issue["number"]


def child_environment(settings, project):
    allowed = BASE_ENV | {project["token_env"], *settings.get("pass_env", [])}
    denied_values = {value for name, value in os.environ.items() if is_control(name)}
    return {name: value for name, value in os.environ.items()
            if name in allowed and not is_control(name) and value not in denied_values}


def dispatch(settings, project, issue):
    mode, name = settings["mode"], settings["project"]
    argv = [settings["cli_path"], "tick" if issue is None else "submit",
            "-c", settings["config_path"], "--project", name]
    if issue is not None:
        argv.extend(("--issue", str(issue)))
    result = subprocess.run(
        argv, shell=False, stdin=subprocess.DEVNULL, env=child_environment(settings, project),
        capture_output=True, encoding="utf-8", errors="replace",
    )
    lines = result.stdout.splitlines()
    no_claims = lines.count("No eligible unclaimed issue")
    matches = [match for line in lines if (match := STATUS_LINE.fullmatch(line))]
    if result.returncode == 0 and no_claims == 1 and not matches:
        if mode == "poll":
            return 0, "idle", None
        return 1, "busy: issue could not be claimed; retry after lease expiry", None
    if not no_claims and len(matches) == 1:
        project_name, number, status = matches[0].groups()
        if project_name == name and (issue is None or number == str(issue)):
            job_id = f"{name}:issue-{number}"
            if status == "dry-run" and result.returncode == 0:
                return 0, "dry-run", job_id
            if status == "published":
                return 1, "publication gate violated", job_id
            if status in {"waiting", "pending", "feedback", "repairing", "blocked"}:
                return 1, f"{status}; inspect oh-factory status --job-id", job_id
    return 1, "CLI failed or returned an unexpected delivery result", None


def callback(outcome, error):
    url = os.environ.get("AUTOMATION_CALLBACK_URL")
    if not url:
        return
    body = {"status": outcome, "run_id": os.environ.get("AUTOMATION_RUN_ID", "")}
    if error:
        body["error"] = error
    try:
        target = urlsplit(url)
        if target.scheme not in ("http", "https") or not target.hostname:
            return
        connection = HTTPSConnection if target.scheme == "https" else HTTPConnection
        path = (target.path or "/") + (f"?{target.query}" if target.query else "")
        # Use one POST without redirects so credentials stay at the callback origin.
        with closing(connection(target.hostname, target.port, timeout=10)) as conn:
            conn.request("POST", path, body=json.dumps(body), headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {os.environ.get('AUTOMATION_CALLBACK_API_KEY', '')}",
            })
            with conn.getresponse():
                pass
    except (OSError, HTTPException, ValueError):
        # The Automation watchdog uses the same terminal decision from the exit status.
        pass


def main():
    settings, issue, job_id = {}, None, None
    try:
        settings = read_settings()
        project = validate_project(settings)
        publication = project.get("publication", "dry-run")
        if publication == "enabled":
            code, message = 3, GATE
        elif publication != "dry-run":
            raise InvalidSettings("invalid factory publication setting")
        else:
            issue = event_issue(settings)
            code, message, job_id = dispatch(settings, project, issue)
    except InvalidSettings as exc:
        code, message = 2, str(exc)
    except (OSError, RuntimeError, ValueError):
        code, message = 1, "could not run the factory CLI"
    outcome = "COMPLETED" if code == 0 else "FAILED"
    print(f"oh-factory plugin: {outcome} mode={settings.get('mode', '-')} "
          f"project={json.dumps(settings.get('project'))} issue={issue or '-'} "
          f"job={json.dumps(job_id)} {message}", flush=True)
    callback(outcome, message if code else None)
    return code


if __name__ == "__main__":
    raise SystemExit(main())
