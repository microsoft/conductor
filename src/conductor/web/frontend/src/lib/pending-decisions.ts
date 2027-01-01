import type { NodeData, SubworkflowContext, WorkflowStatus } from '@/stores/workflow-store';
import { nodeKey } from '@/lib/node-id';

export const PENDING_PROMPT_MAX_LENGTH = 120;

export interface PendingDecisionState {
  workflowStatus: WorkflowStatus;
  nodes: Record<string, NodeData>;
  subworkflowContexts: SubworkflowContext[];
  agents: Array<{ name: string }>;
}

export interface PendingDecision {
  id: string;
  nodeName: string;
  contextPath: number[];
  path: string;
  prompt: string;
  deadline: number | null;
}

export function firstPromptLine(prompt: string | null | undefined): string {
  const line = (prompt ?? '')
    .replace(/\r\n?/g, '\n')
    .split('\n')
    .map((candidate) => candidate.trim())
    .find(Boolean);
  if (!line) return '';

  // Protect inline code before stripping formatting, including literal emphasis and spacing.
  const codeSpans: string[] = [];
  const protectedLine = line.replace(/(?<!`)(`+)(?!`)(.+?)(?<!`)\1(?!`)/g, (_, _ticks: string, code: string) => {
    const index = codeSpans.push(code) - 1;
    return `\u0000${index}\u0000`;
  });
  const plain = protectedLine
    .replace(/!\[([^\]]*)\]\([^)]*\)/g, '$1')
    .replace(/\[([^\]]+)\]\([^)]*\)/g, '$1')
    .replace(/^#{1,6}\s+/, '')
    .replace(/^(?:>\s*)+/, '')
    .replace(/^(?:[-*+]\s+|\d+[.)]\s+)/, '')
    // Paired markers only: names such as release_v2, *.ts and <branch> are content.
    .replace(/(\*\*?|~~)(?=\S)(.+?)(?<=\S)\1/g, '$2')
    .replace(/(?<!\w)(__?)(?=\S)(.+?)(?<=\S)\1(?!\w)/g, '$2')
    .replace(/\s+/g, ' ')
    .trim()
    .replace(/\u0000(\d+)\u0000/g, (token, index: string) => codeSpans[Number(index)] ?? token);

  if (plain.length <= PENDING_PROMPT_MAX_LENGTH) return plain;
  return `${plain.slice(0, PENDING_PROMPT_MAX_LENGTH - 1).trimEnd()}…`;
}

export function pendingDecisions(state: PendingDecisionState): PendingDecision[] {
  if (state.workflowStatus !== 'running') return [];

  const decisions: PendingDecision[] = [];

  const appendPending = (
    node: NodeData | undefined,
    path: number[],
    slotKeys: string[],
  ): void => {
    if (
      node &&
      node.status === 'waiting' &&
      !node.paused &&
      (node.type === 'human_gate' || node.type === 'questions')
    ) {
      decisions.push({
        id: nodeKey(path, node.name),
        nodeName: node.name,
        contextPath: path,
        path: slotKeys.join(' / '),
        prompt: firstPromptLine(node.prompt),
        deadline: node.gate_deadline ?? null,
      });
    }
  };

  const walk = (
    agents: Array<{ name: string }>,
    nodes: Record<string, NodeData>,
    contexts: SubworkflowContext[],
    path: number[],
    slotKeys: string[],
  ): void => {
    const seenNodes = new Set<string>();
    const seenContexts = new Set<number>();
    const newestContexts = new Map<string, number>();
    for (let index = 0; index < contexts.length; index++) {
      const child = contexts[index]!;
      newestContexts.set(child.slotKey, index);
    }
    const visit = (child: SubworkflowContext, index: number) =>
      newestContexts.get(child.slotKey) === index && child.status === 'running';

    for (const agent of agents) {
      appendPending(nodes[agent.name], path, slotKeys);
      seenNodes.add(agent.name);

      for (let index = 0; index < contexts.length; index++) {
        const child = contexts[index]!;
        if (child.parentAgent !== agent.name || !visit(child, index)) continue;
        seenContexts.add(index);
        walk(
          child.agents,
          child.nodes,
          child.children,
          [...path, index],
          [...slotKeys, child.slotKey],
        );
      }
    }

    for (let index = 0; index < contexts.length; index++) {
      if (seenContexts.has(index)) continue;
      const child = contexts[index]!;
      if (!visit(child, index)) continue;
      walk(
        child.agents,
        child.nodes,
        child.children,
        [...path, index],
        [...slotKeys, child.slotKey],
      );
    }

    for (const [name, node] of Object.entries(nodes)) {
      if (!seenNodes.has(name)) appendPending(node, path, slotKeys);
    }
  };

  walk(
    state.agents,
    state.nodes,
    state.subworkflowContexts,
    [],
    [],
  );
  return decisions;
}
