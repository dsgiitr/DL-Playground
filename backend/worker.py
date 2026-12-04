"""
Reads a JSON TraceRequest from an input file, and writes a JSON TraceResponse to an output file.
"""
import logging
import sys
import json
import base64
import inspect
import tempfile
import os
from pathlib import Path
from typing import Any, Dict, List, Optional, Set

import torch
import torch.nn as nn
import torchlens as tl
from graphviz import Source
from pydantic import BaseModel

def _forward_inputs(model: nn.Module, inputs: List[torch.Tensor]) -> List[torch.Tensor]:
    """Return as many inputs as model.forward accepts positionally."""
    try:
        params = list(inspect.signature(model.forward).parameters.values())
    except (TypeError, ValueError):
        return inputs[:1]
    if any(p.kind == inspect.Parameter.VAR_POSITIONAL for p in params):
        return inputs
    positional = [p for p in params if p.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)]
    return inputs[:max(1, len(positional))]

class MultiInputIdentity(torch.nn.Module):
    def forward(self, *inputs: Any) -> Any: 
        if len(inputs) == 1:
            return inputs[0]
        return inputs

class GraphModel(torch.nn.Module):
    def __init__(self, nodes: List[dict], edges: List[dict]):
        super().__init__()
        self.nodes = nodes
        self.edges = edges
        self.layers = torch.nn.ModuleDict()
        for node in nodes:
            self.layers[node["id"]] = MultiInputIdentity()

        self.topo = self._topological_order(nodes, edges)
        self.incoming: Dict[str, List[str]] = {}
        for e in edges:
            self.incoming.setdefault(e["target"], []).append(e["source"])

    def _topological_order(self, nodes: List[dict], edges: List[dict]) -> List[str]:
        order: List[str] = []
        indegree: Dict[str, int] = {n["id"]: 0 for n in nodes}
        outgoing: Dict[str, Set[str]] = {n["id"]: set() for n in nodes}
        for e in edges:
            if e["target"] in indegree and e["source"] in indegree:
                indegree[e["target"]] += 1
                outgoing[e["source"]].add(e["target"])
        queue: List[str] = [nid for nid, deg in indegree.items() if deg == 0]
        while queue:
            nid = queue.pop(0)
            order.append(nid)
            for nxt in outgoing[nid]:
                indegree[nxt] -= 1
                if indegree[nxt] == 0:
                    queue.append(nxt)
        if len(order) < len(nodes):
            order = [n["id"] for n in nodes]
        return order

    def forward(self, *inputs: Any) -> Any:
        if not inputs:
            raise ValueError("GraphModel.forward requires at least one input tensor")
        outputs: Dict[str, Any] = {}
        remaining_inputs: List[Any] = list(inputs)
        fallback_input = inputs[0]

        for node_id in self.topo:
            incoming_sources = self.incoming.get(node_id, [])
            if not incoming_sources:
                node_input = remaining_inputs.pop(0) if remaining_inputs else fallback_input
            else:
                tensors = [outputs[src] for src in incoming_sources if src in outputs]
                if not tensors:
                    node_input = fallback_input
                elif len(tensors) == 1:
                    node_input = tensors[0]
                else:
                    node_input = tuple(tensors)

            layer = self.layers[node_id]
            if isinstance(node_input, (list, tuple)):
                outputs[node_id] = layer(*node_input)
            else:
                outputs[node_id] = layer(node_input)
        last_node = self.topo[-1] if self.topo else None
        return outputs.get(last_node, fallback_input)

def compile_model_from_code(code: str) -> nn.Module:
    if not code or not code.strip():
        raise ValueError("No code provided to compile.")
    scope: Dict[str, object] = {"torch": torch, "nn": nn}
    try:
        exec(code, scope)  
    except Exception as exc: 
        snippet = "\n".join(code.splitlines()[:20])
        raise ValueError(f"Code compilation failed: {exc}. Snippet:\n{snippet}") from exc
    def is_model_class(val: object) -> bool:
        return isinstance(val, type) and issubclass(val, nn.Module) and val not in {nn.Module, torch.nn.Module}

    candidates = [(name, val) for name, val in scope.items() if is_model_class(val)]
    model_class = scope.get("GeneratedModel")
    if not is_model_class(model_class):
        if len(candidates) == 1:
            model_class = candidates[0][1]
        elif len(candidates) > 1:
            names = ", ".join(name for name, _ in candidates)
            raise ValueError(f"Multiple nn.Module classes found ({names}); expose one as GeneratedModel.")
        else:
            raise ValueError("No nn.Module class found in generated code")
    try:
        return model_class()
    except TypeError as exc:
        raise ValueError(f"Failed to instantiate model '{model_class.__name__}': {exc}") from exc

def build_model_from_graph(graph_ir: dict, code: Optional[str] = None) -> torch.nn.Module:
    if code:
        try:
            return compile_model_from_code(code)
        except Exception as exc: 
            logging.exception("Code compilation failed; falling back to GraphModel stub")
            raise ValueError(str(exc)) from exc

    nodes = graph_ir.get("nodes", [])
    edges = graph_ir.get("edges", [])
    if not nodes:
        try:
            import torchvision
            return torchvision.models.alexnet()
        except Exception:
            pass
    return GraphModel(nodes, edges)

class TraceRequest(BaseModel):
    graph: dict
    inputShapes: List[List[int]]
    code: Optional[str] = None

class TraceEntry(BaseModel):
    id: str
    scope: str
    op: str
    inputShape: Optional[str] = None
    outputShape: Optional[str] = None
    dtype: Optional[str] = None
    nodeIds: Optional[List[str]] = None

class TraceResponse(BaseModel):
    entries: List[TraceEntry]
    warnings: Optional[List[str]] = None
    svgBase64: Optional[str] = None
    summaryText: Optional[str] = None

def run_trace(req: TraceRequest) -> TraceResponse:
    if not req.inputShapes or not isinstance(req.inputShapes, list):
        raise ValueError("inputShapes is required")
    
    model = build_model_from_graph(req.graph, req.code)
    model.eval()
    inputs = [torch.randn(*shape) for shape in req.inputShapes]

    svg_b64: Optional[str] = None
    history = None
    warnings = []

    trace_inputs = _forward_inputs(model, inputs)
    if len(trace_inputs) < len(inputs):
        warnings.append(
            f"{len(inputs)} inputShapes provided but the model's forward takes {len(trace_inputs)}; "
            f"tracing with the first {len(trace_inputs)}."
        )

    with tempfile.TemporaryDirectory() as tmpdir:
        with torch.no_grad():
            history = tl.trace(model, trace_inputs)

        drawing = history.draw(str(Path(tmpdir) / "torchlens_graph"), file_format="svg")
        dot_graph = str(drawing)
        if dot_graph:
            svg_bytes = Source(dot_graph).pipe(format="svg")
            svg_b64 = base64.b64encode(svg_bytes).decode("utf-8")
        if not svg_b64:
            svg_path = next(iter(Path(tmpdir).glob("*.svg")), None)
            if svg_path and svg_path.exists():
                svg_b64 = base64.b64encode(svg_path.read_bytes()).decode("utf-8")

    def shape_str(shape: object) -> Optional[str]:
        return None if shape is None else str(tuple(shape))

    def _extract_entries(history_obj: object) -> List[TraceEntry]:
        extracted = []
        for layer in history_obj.layers:
            if layer.is_input:
                input_shape = shape_str(layer.shape)
            else:
                shapes = [tuple(s) for s in layer.input_shapes if s is not None]
                if len(shapes) == 1:
                    input_shape = str(list(shapes[0]))
                else:
                    input_shape = "[" + ", ".join(str(s) for s in shapes) + "]" if shapes else None
            label = str(layer.label).split(":")[0]
            extracted.append(
                TraceEntry(
                    id=label, scope=label, op=str(layer.type),
                    inputShape=input_shape,
                    outputShape=shape_str(layer.shape),
                    dtype=str(layer.dtype) if layer.dtype is not None else None, nodeIds=[]
                )
            )
        return extracted

    entries: List[TraceEntry] = []
    if history:
        entries = _extract_entries(history)

    if not svg_b64: warnings.append("TorchLens did not return a graph SVG; check DOT generation or vis options.")
    
    summary_text = str(history) if history else None

    if not entries:
        warnings.append("TorchLens returned no layers; check model code or TorchLens config.")
        entries.append(TraceEntry(id="summary", scope="model", op="summary", inputShape=None, outputShape=None, dtype=None, nodeIds=[]))

    return TraceResponse(entries=entries, warnings=warnings, svgBase64=svg_b64, summaryText=summary_text)


if __name__ == "__main__":
    if len(sys.argv) != 3:
        print("Usage: python worker.py <input.json> <output.json>")
        sys.exit(1)

    input_file = sys.argv[1]
    output_file = sys.argv[2]

    try:
        with open(input_file, 'r') as f:
            req_data = json.load(f)
        
        req = TraceRequest(**req_data)
        response = run_trace(req)
        
        with open(output_file, 'w') as f:
            f.write(response.model_dump_json())

    except Exception as e:
        with open(output_file, 'w') as f:
            json.dump({"error": str(e)}, f)
        sys.exit(1)
