"""Keep operator examples and reference tables aligned with the shipped schema."""

import ast
import copy
from pathlib import Path
import re
import tomllib

import pytest

from oh_factory import config

ROOT = Path(__file__).resolve().parents[1]
PAGES = [ROOT / "README.md", *sorted((ROOT / "docs").glob("*.md"))]
SNIPPETS = [
    (page.relative_to(ROOT).as_posix(), number, snippet)
    for page in PAGES
    for number, snippet in enumerate(re.findall(r"```toml\n(.*?)```", page.read_text(), re.S))
]


@pytest.mark.parametrize("path", sorted((ROOT / "examples").glob("*.toml")), ids=lambda p: p.name)
def test_complete_configuration_examples(path):
    config.load_config(path)


def _overlay(base, patch):
    for key, value in patch.items():
        if isinstance(value, dict) and isinstance(base.get(key), dict):
            _overlay(base[key], value)
        else:
            base[key] = value


@pytest.mark.parametrize("page,number,snippet", SNIPPETS, ids=[f"{p}:{n}" for p, n, _ in SNIPPETS])
def test_documented_toml_overlays(page, number, snippet):
    raw = tomllib.loads(snippet)
    if page == "docs/fallback-sdk-prerequisites.md":
        # That page explicitly shows fields inside an existing ACP profile.
        config.AcpProfile.model_validate({"kind": "acp", "provider": "codex", **raw})
        return
    base = tomllib.loads((ROOT / "examples/github.toml").read_text())
    # The discovery snippet assumes approved, independent API-key roles.
    base["profiles"]["hunter"] = {"kind": "api", "model": "openai/hunter-test"}
    base["profiles"]["verifier"] = {"kind": "api", "model": "openai/verifier-test"}
    base["projects"]["sandbox"]["roles"].update(hunter="hunter", verifier="verifier")
    # The Jira snippet names two already-configured destination projects.
    for name in ("payments", "ledger"):
        base["projects"][name] = copy.deepcopy(base["projects"]["sandbox"])
        base["projects"][name]["repo"] = f"owner/{name}"
    _overlay(base, raw)
    config.FactoryConfig.model_validate(base)


@pytest.mark.parametrize("model", [config.FactoryConfig, config.ApiProfile, config.AcpProfile,
    config.RoleAssignment, config.Stage, config.Project, config.FeaturePolicy,
    config.FeedbackPolicy, config.AutofixPolicy, config.JiraSite, config.JiraRoute],
    ids=lambda model: model.__name__)
def test_configuration_reference_covers_each_field(model):
    text = (ROOT / "docs/configuration.md").read_text()
    section = next(s for s in text.split("\n## ") if f"(`{model.__name__}`)" in s.splitlines()[0])
    documented = set(re.findall(r"^\| `([^`]+)` \|", section, re.M))
    assert documented == set(model.model_fields)


def test_named_factory_errors_have_recovery_guidance():
    codes = {"Blocked", "ConfigError", "StateReconciliationError", "ReviewFormat", "CheckFailed",
             "PromptRedactionLimit"}
    for path in (ROOT / "src/oh_factory").glob("*.py"):
        for node in ast.walk(ast.parse(path.read_text())):
            if not isinstance(node, ast.Call):
                continue
            name = ast.unparse(node.func).split(".")[-1]
            if name in {"StageBlocked", "ProviderFailure"}:
                value = node.args[1] if len(node.args) > 1 else next(
                    (kw.value for kw in node.keywords if kw.arg == "code"), None)
                if value is not None:
                    codes.update(n.value for n in ast.walk(value) if isinstance(n, ast.Constant)
                                 and isinstance(n.value, str) and re.fullmatch(r"[A-Z][A-Za-z]+", n.value))
            codes.update(kw.value.value for kw in node.keywords if kw.arg == "error_code"
                         and isinstance(kw.value, ast.Constant) and isinstance(kw.value.value, str))
    troubleshooting = (ROOT / "docs/troubleshooting.md").read_text()
    assert not {code for code in codes if f"`{code}`" not in troubleshooting}


def test_local_documentation_links_exist():
    missing = []
    for page in PAGES:
        for target in re.findall(r"\]\(([^\s)]+)\)", page.read_text()):
            if re.match(r"[a-z]+:", target) or target.startswith("#"):
                continue
            path = target.split("#", 1)[0]
            if path and not (page.parent / path).exists():
                missing.append(f"{page.relative_to(ROOT)}: {target}")
    assert not missing
