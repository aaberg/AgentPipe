from collections import deque
from pathlib import Path
from typing import Annotated, Any, Mapping

import yaml
from pydantic import BaseModel, ConfigDict, Field, model_validator
from yaml.constructor import ConstructorError
from yaml.nodes import MappingNode


class ExecutionError(Exception):
    """An executor failed, or its result cannot be accepted."""


class Model(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


Name = Annotated[str, Field(pattern=r"^[A-Za-z_][A-Za-z0-9_-]*$")]
Nonempty = Annotated[str, Field(min_length=1)]


class Step(Model):
    action: Nonempty | None = None
    harness: Nonempty | None = None
    instructions: Nonempty | None = None
    workspace: Annotated[str, Field(pattern=r"^[A-Za-z_][A-Za-z0-9_-]*\.workspace$")] | None = None
    max_visits: Annotated[int, Field(strict=True, gt=0)] | None = None
    routes: Annotated[dict[Name, Name], Field(min_length=1)]

    @model_validator(mode="after")
    def executor_contract(self) -> "Step":
        if (self.action is None) == (self.harness is None):
            raise ValueError("a step must have exactly one action or harness")
        if self.harness and (self.instructions is None or self.workspace is None):
            raise ValueError("a harness requires instructions and a workspace")
        if self.action and self.instructions is not None:
            raise ValueError("instructions are only for harness steps")
        return self


class Pipeline(Model):
    name: Nonempty
    start: Name
    steps: dict[Name, Step]

    def validate_graph(
        self, actions: Mapping[str, frozenset[str]], harnesses: set[str]
    ) -> None:
        if "finish" in self.steps or self.start not in self.steps:
            raise ValueError("start must name a step; finish is reserved")
        for name, step in self.steps.items():
            if step.action is not None and step.action not in actions:
                raise ValueError(f"{name}: unknown action {step.action!r}")
            if step.harness is not None and step.harness not in harnesses:
                raise ValueError(f"{name}: unknown harness {step.harness!r}")
            for target in step.routes.values():
                if target != "finish" and target not in self.steps:
                    raise ValueError(f"{name}: unknown route target {target!r}")
            if step.workspace:
                source = step.workspace.split(".", 1)[0]
                producer = self.steps.get(source)
                if producer is None or not (
                    actions.get(producer.action or "", frozenset()) & producer.routes.keys()
                ):
                    raise ValueError(f"{name}: {step.workspace} does not name a workspace output")

        # A reference must already exist on every route to its consumer. Walk the
        # graph with the source's workspace-producing edges removed.
        for name, step in self.steps.items():
            if not step.workspace:
                continue
            source = step.workspace.split(".", 1)[0]
            produces = actions[self.steps[source].action or ""]
            pending = deque([self.start])
            seen = {"finish"}
            while pending:
                node = pending.popleft()
                if node in seen:
                    continue
                if node == name:
                    raise ValueError(f"{name}: a route reaches this step before {step.workspace} exists")
                seen.add(node)
                pending.extend(
                    target for outcome, target in self.steps[node].routes.items()
                    if node != source or outcome not in produces
                )


class Snapshot(Model):
    pipeline: Pipeline
    prompts: dict[str, str]
    task: Nonempty
    repository: Nonempty
    base_commit: Nonempty


class Workspace(Model):
    path: Nonempty
    branch: Nonempty


class Execution(Model):
    run_id: str
    repository: str
    base_commit: str
    task: str
    run_dir: str
    step_name: str
    visit_id: int
    attempt: int
    prompt: str | None
    workspace: Workspace | None
    revision: str | None
    feedback: str | None


class Result(Model):
    outcome: Name
    outputs: dict[str, Any]


class CommitOutput(Model):
    commit: Annotated[str, Field(min_length=1, pattern=r"\S")]


class RejectionOutput(CommitOutput):
    feedback: Annotated[str, Field(min_length=1, pattern=r"\S")]


class PipelineLoader(yaml.SafeLoader):
    def construct_mapping(self, node: MappingNode, deep: bool = False) -> dict:
        mapping = super().construct_mapping(node, deep=deep)
        if len(mapping) != len(node.value):
            raise ConstructorError(None, None, "duplicate YAML key", node.start_mark)
        return mapping


def load_pipeline(
    path: Path, actions: Mapping[str, frozenset[str]], harnesses: set[str]
) -> tuple[Pipeline, dict[str, str]]:
    pipeline = Pipeline.model_validate(yaml.load(path.read_text(encoding="utf-8"), Loader=PipelineLoader))
    pipeline.validate_graph(actions, harnesses)
    files: dict[Path, str] = {}
    prompts: dict[str, str] = {}
    for name, step in pipeline.steps.items():
        if step.instructions is not None:
            instructions = Path(step.instructions)
            if instructions.is_absolute():
                raise ValueError(f"{name}: instructions must be relative to the pipeline file")
            prompt = (path.parent / instructions).resolve()
            if prompt not in files:
                files[prompt] = prompt.read_text(encoding="utf-8")
            if not files[prompt].strip():
                raise ValueError(f"{name}: instructions are empty")
            prompts[name] = files[prompt]
    return pipeline, prompts
