from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

from toposync.runtime.config_store import Pipeline
from toposync.runtime.pipelines import (
    OperatorRegistry,
    PipelineGraphCompiler,
    register_builtin_operators,
)
from toposync.runtime.pipelines.graph_schema_v2 import (
    GraphV2QueuePolicy,
    PipelineGraphV2Edge,
    PipelineGraphV2Node,
    PipelineGraphV2Spec,
)

SITE = Path(__file__).resolve().parents[1] / "docs-site"
GUIDES = (SITE / "docs", SITE / "i18n/pt-BR/docusaurus-plugin-content-docs/current")


@pytest.mark.parametrize("folder", GUIDES, ids=["en", "pt-BR"])
@pytest.mark.parametrize("guide", ["pipelines", "pipelines-v2"])
def test_published_graph_compiles_with_builtin_operators(folder: Path, guide: str) -> None:
    document = (folder / "developers" / f"{guide}.mdx").read_text(encoding="utf-8")
    blocks = re.findall(r"```json\n(.*?)\n```", document, re.DOTALL)
    graph, *fragments = map(json.loads, blocks)
    PipelineGraphV2Spec.model_validate(graph)
    registry = OperatorRegistry()
    register_builtin_operators(registry)
    compiled = PipelineGraphCompiler(registry).compile_pipeline(Pipeline(name="demo", graph=graph))
    assert [node.node_id for node in compiled.nodes] == ["source", "sink"]
    assert len(compiled.edges) == 1
    assert compiled.edges[0].channel_maxsize == 4
    example = Path(__file__).with_name("fixtures") / "pipeline_documentation.json"
    assert graph == json.loads(example.read_text(encoding="utf-8"))
    if guide == "pipelines-v2":
        node, edge, queue, visual, passage = fragments
        PipelineGraphV2Node.model_validate(node)
        PipelineGraphV2Edge.model_validate(edge)
        GraphV2QueuePolicy.model_validate(queue["queue"])
        from toposync_ext_vision.pipelines.operators import register_vision_pipeline_operators

        register_vision_pipeline_operators(registry)
        for config, strategy, policy in (
            (visual, "visual", "window"), (passage, "passage", "improvement")
        ):
            normalized = registry.normalize_config("vision.best_frame", config)
            assert (normalized["strategy"], normalized["policy"]) == (strategy, policy)
    else:
        assert not fragments
