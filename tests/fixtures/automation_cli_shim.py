"""Use the real CLI and coordinator with fixture roles and a persistent fake SCM."""

from dataclasses import asdict
from functools import partial
import json
import os
from pathlib import Path
import sys

os.environ["LITELLM_LOCAL_MODEL_COST_MAP"] = "true"
os.environ["LITELLM_MODE"] = "PRODUCTION"

from oh_factory import cli
from oh_factory.coordinator import Coordinator
from oh_factory.scm import Draft

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from test_delivery import Agents, FakeSCM


class RecordedSCM(FakeSCM):
    def __init__(self, record):
        super().__init__()
        self.record = record
        if record.is_file():
            state = json.loads(record.read_text())
            self.remote = state["remote"]
            self.pushes = state["pushes"]
            self.creates = state["creates"]
            self.draft = Draft(**state["draft"]) if state["draft"] else None

    def save(self):
        self.record.write_text(json.dumps({
            "pushes": self.pushes, "creates": self.creates, "remote": self.remote,
            "draft": asdict(self.draft) if self.draft else None,
        }))

    def push(self, *args):
        super().push(*args)
        self.save()

    def publish(self, *args, **kwargs):
        draft = super().publish(*args, **kwargs)
        self.save()
        return draft


def main(record, argv):
    fake = RecordedSCM(Path(record))
    cli.Coordinator = partial(Coordinator, executor_factory=Agents().factory, skip_preflight=True,
                              scms={"sandbox": fake})
    return cli.main(argv)
