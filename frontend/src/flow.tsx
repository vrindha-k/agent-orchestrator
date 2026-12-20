import {
  Background,
  Controls,
  Handle,
  Position,
  ReactFlow,
  type Node,
  type Edge,
} from "@xyflow/react";
import {
  GitBranch,
  ShieldCheck,
  Workflow as FlowIcon,
  ListChecks,
  FileText,
} from "lucide-react";
import { display, type Event, type Task, type Workflow } from "./api";
import "@xyflow/react/dist/style.css";

export function Status({ value }: { value?: string }) {
  return (
    <span className={"status " + (value || "pending").replaceAll(" ", "_")}>
      <i />
      {display(value)}
    </span>
  );
}
const nodeTypes = { step: Step };
function Step({ data }: { data: Record<string, unknown> }) {
  const kind = String(data.kind);
  const Icon =
    kind === "supervisor"
      ? FlowIcon
      : kind === "approval"
        ? ShieldCheck
        : kind === "validation"
          ? ListChecks
          : kind === "result"
            ? FileText
            : GitBranch;
  return (
    <div className="graph-node">
      {kind !== "supervisor" && (
        <Handle type="target" position={Position.Left} />
      )}
      <span className="node-icon">
        <Icon size={16} />
      </span>
      <div>
        <strong>{String(data.title)}</strong>
        <small>{String(data.subtitle)}</small>
      </div>
      <Status value={String(data.status)} />
      {kind !== "result" && <Handle type="source" position={Position.Right} />}
    </div>
  );
}
export function Graph({
  workflow,
  choose,
}: {
  workflow: Workflow;
  choose: (id: string) => void;
}) {
  const plan = workflow.events?.filter((e) => e.kind === "plan").at(-1);
  const tasks = (plan?.data.tasks ?? []) as Task[];
  const currentEvents = (workflow.events ?? []).filter(
    (e) => e.seq > (plan?.seq ?? 0),
  );
  const events = new Map<string, Event>();
  currentEvents
    .filter((e) => e.kind === "task")
    .forEach((e) => events.set(String(e.data.id), e));
  const gate = currentEvents
    .filter((e) => e.kind === "awaiting_approval")
    .at(-1);
  const dependencies = new Map(tasks.map((t) => [t.id, [...t.dependencies]]));
  if (gate) {
    const before = new Set(
      currentEvents
        .filter((e) => e.kind === "task" && e.seq < gate.seq)
        .map((e) => String(e.data.id)),
    );
    const completedFrontier = tasks.filter(
      (t) =>
        before.has(t.id) &&
        !tasks.some((s) => before.has(s.id) && s.dependencies.includes(t.id)),
    );
    dependencies.set(
      "$approval",
      completedFrontier.map((t) => t.id),
    );
    for (const t of tasks) {
      if (!before.has(t.id) && t.dependencies.every((d) => before.has(d))) {
        dependencies.set(t.id, ["$approval"]);
      }
    }
  }
  const depths = new Map<string, number>();
  function depth(id: string, visited = new Set<string>()): number {
    if (visited.has(id)) return 1;
    const existing = depths.get(id);
    if (existing !== undefined) return existing;
    const level =
      1 +
      Math.max(
        0,
        ...(dependencies.get(id) ?? []).map((dep) =>
          depth(dep, new Set([...visited, id])),
        ),
      );
    depths.set(id, level);
    return level;
  }
  const xGap = 305;
  const widest = new Map<number, number>();
  const center = 82;
  const nodes: Node[] = [
    {
      id: "$supervisor",
      type: "step",
      position: { x: 0, y: center },
      data: {
        title: "Supervisor",
        kind: "supervisor",
        subtitle: "Plan execution",
        status: tasks.length ? "completed" : workflow.status,
      },
    },
  ];
  const edges: Edge[] = [];
  function connect(source: string, target: string) {
    edges.push({
      id: source + ">" + target,
      source,
      target,
      animated: events.get(target)?.data.status === "running",
    });
  }
  for (const t of tasks) {
    const level = depth(t.id);
    const row = widest.get(level) ?? 0;
    widest.set(level, row + 1);
    nodes.push({
      id: t.id,
      type: "step",
      position: { x: xGap * level, y: row * 82 },
      data: {
        kind: t.agent,
        title: t.agent,
        subtitle:
          Number(events.get(t.id)?.data.attempt ?? 0) > 1
            ? t.id + " · attempt " + String(events.get(t.id)?.data.attempt)
            : t.id,
        status: events.get(t.id)?.data.status ?? "pending",
      },
    });
    const incoming = dependencies.get(t.id) ?? [];
    for (const dep of incoming.length ? incoming : ["$supervisor"])
      connect(dep, t.id);
  }
  const terminal = [...dependencies.keys()].filter(
    (id) =>
      ![...dependencies.values()].some((incoming) => incoming.includes(id)),
  );
  if (gate) {
    const decision = currentEvents.find(
      (e) => e.kind === "decision" && e.seq > gate.seq,
    );
    const incoming = dependencies.get("$approval") ?? [];
    nodes.push({
      id: "$approval",
      type: "step",
      position: { x: xGap * depth("$approval"), y: center },
      data: {
        kind: "approval",
        title: "Human review",
        subtitle: "Approval checkpoint",
        status: decision
          ? decision.data.action === "reject"
            ? "cancelled"
            : "completed"
          : workflow.status === "cancelled"
            ? "cancelled"
            : "awaiting_approval",
      },
    });
    for (const id of incoming.length ? incoming : ["$supervisor"])
      connect(id, "$approval");
  }
  const end = 1 + Math.max(0, ...depths.values());
  nodes.push({
    id: "$result",
    type: "step",
    position: { x: xGap * end, y: center },
    data: {
      kind: "result",
      title: "Workflow result",
      subtitle: "Synthesis",
      status: workflow.result ? workflow.status : "pending",
    },
  });
  for (const id of terminal.length ? terminal : ["$supervisor"])
    connect(id, "$result");
  return (
    <div className="flow">
      <ReactFlow
        key={workflow.id + ":" + nodes.length}
        nodes={nodes}
        edges={edges}
        nodeTypes={nodeTypes}
        className="dark"
        fitView
        fitViewOptions={{ padding: 0.2, maxZoom: 1.05 }}
        minZoom={0.22}
        maxZoom={1.8}
        onNodeClick={(_, node) => choose(node.id)}
        nodesDraggable={false}
        nodesConnectable={false}
      >
        <Background color="#30343b" gap={19} />
        <Controls showInteractive={false} />
      </ReactFlow>
    </div>
  );
}
