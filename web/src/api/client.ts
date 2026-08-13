import type { Agent, FileEntry, GridSession, Issue, Milestone, Project, PullRequest, PtyStreamResult, PtySession, RunningWorktree, Snapshot, Worktree } from '../types';

type ProjectList = { active: string; projects: Project[] };

type JsonInit = RequestInit & { json?: unknown };

async function requestJson<T>(path: string, init: JsonInit = {}): Promise<T> {
  const headers = new Headers(init.headers || {});
  let body = init.body;
  if (init.json !== undefined) {
    headers.set('Content-Type', 'application/json');
    body = JSON.stringify(init.json);
  }
  const res = await fetch(path, { ...init, headers, body });
  const text = await res.text();
  let parsed: unknown = null;
  if (text) {
    try {
      parsed = JSON.parse(text);
    } catch {
      parsed = text;
    }
  }
  if (!res.ok) {
    const message = typeof parsed === 'object' && parsed && 'error' in parsed ? String((parsed as { error: unknown }).error) : res.statusText;
    throw new Error(message || `request failed (${res.status})`);
  }
  return parsed as T;
}

async function requestText(path: string): Promise<string> {
  const res = await fetch(path);
  const text = await res.text();
  if (!res.ok) {
    try {
      const parsed = JSON.parse(text) as { error?: string };
      throw new Error(parsed.error || res.statusText);
    } catch {
      throw new Error(text || res.statusText);
    }
  }
  return text;
}

export function fetchProjects() {
  return requestJson<ProjectList>('/api/projects');
}

export function addProject(repoRoot: string, label = '') {
  return requestJson<{ project: Project; projects: ProjectList }>('/api/projects/add', {
    method: 'POST',
    json: { repo_root: repoRoot, label },
  });
}

export function activateProject(projectId: string) {
  return requestJson<{ project: Project; projects: ProjectList }>('/api/projects/activate', {
    method: 'POST',
    json: { project_id: projectId },
  });
}

export async function fetchNotifications(allRead = false, reason = 'owner') {
  const params = new URLSearchParams({ all_read: String(allRead), reason });
  return requestJson<{ notifications: import('../types').GitHubNotification[] }>(
    `/api/notifications?${params}`,
  );
}

export async function fetchSnapshot(): Promise<Snapshot> {
  const [issues, milestones, prs, worktrees, files, ptys, agents] = await Promise.all([
    requestJson<{ issues: Issue[] }>('/api/issues'),
    requestJson<{ milestones: Milestone[] }>('/api/milestones'),
    requestJson<{ prs: PullRequest[] }>('/api/prs'),
    requestJson<{ worktrees: Worktree[]; running?: RunningWorktree[] }>('/api/worktrees'),
    requestJson<{ files: FileEntry[] }>('/api/files'),
    requestJson<{ sessions: PtySession[] }>('/api/pty/list'),
    requestJson<{ agents: Agent[]; default: string; code_mtime: number; code_mtime_path?: string }>('/api/agents'),
  ]);
  const runningNames = new Map(
    (worktrees.running || []).map((item) => [item.worktree, item] as const),
  );
  return {
    issues: issues.issues || [],
    milestones: milestones.milestones || [],
    prs: prs.prs || [],
    worktrees: (worktrees.worktrees || []).map((worktree) => {
      const running = runningNames.get(worktree.name);
      return {
        ...worktree,
        running: !!running?.active,
        issue: running?.issue ? Number(running.issue) : worktree.issue ?? null,
      };
    }),
    running: worktrees.running || [],
    files: files.files || [],
    ptys: ptys.sessions || [],
    agents: agents.agents || [],
    defaultAgent: agents.default || 'codex',
    codeMtime: agents.code_mtime || 0,
    codeMtimePath: agents.code_mtime_path || '',
  };
}

export function fetchIssue(number: number) {
  return requestJson<Issue>(`/api/issue?num=${number}`);
}

export function fetchPr(number: number) {
  return requestJson<PullRequest>(`/api/pr?num=${number}`);
}

export function fetchPrDiff(number: number) {
  return requestJson<{ number: number; diff: string }>(`/api/pr/diff?num=${number}`);
}

export interface CiCheck { name: string; status: string }
export interface CiStatusResult { number: number; checks: CiCheck[] }

export function fetchPrCiStatus(number: number) {
  return requestJson<CiStatusResult>(`/api/pr/ci-status?num=${number}`);
}

export function fetchFile(name: string, offset = 0) {
  return requestText(`/api/file?name=${encodeURIComponent(name)}&offset=${offset}`);
}

export function sendIssueLaunch(issue: number, agent: string, kind = 'issue-shell') {
  return requestJson('/api/pty/new', { method: 'POST', json: { kind, issue, agent } });
}

export function sendPromptLaunch(kind: string, payload: Record<string, unknown>) {
  return requestJson('/api/pty/new', { method: 'POST', json: { kind, ...payload } });
}

export function sendShellLaunch(agent: string, cwd = '') {
  return requestJson('/api/pty/new', { method: 'POST', json: { kind: 'agent-shell', agent, cwd } });
}

export function launchShell(cwd = '') {
  return requestJson('/api/pty/new', { method: 'POST', json: { kind: 'shell', cwd } });
}

export function updateIssue(issue: number, title?: string, body?: string) {
  return requestJson('/api/issue/update', { method: 'POST', json: { issue, title, body } });
}

export function addIssueLabel(issue: number, label: string) {
  return requestJson<{ added: boolean; issue: number; label: string }>('/api/issue/label', {
    method: 'POST',
    json: { issue, label },
  });
}

export function createIssue(title: string, body = '') {
  return requestJson('/api/issue/create', { method: 'POST', json: { title, body } });
}

export function deleteIssue(issue: number) {
  return requestJson('/api/issue/delete', { method: 'POST', json: { issue } });
}

export function closeMilestone(number: number) {
  return requestJson('/api/milestone/close', { method: 'POST', json: { number } });
}

export function issueCleanup(staleDays = 7, dryRun = false) {
  return requestJson('/api/state/cleanup', { method: 'POST', json: { stale_days: staleDays, dry_run: dryRun } });
}

export function closePty(sid: string) {
  return requestJson('/api/pty/close', { method: 'POST', json: { sid } });
}

export function deletePty(sid: string) {
  return requestJson('/api/pty/delete', { method: 'POST', json: { sid } });
}

export function ptyInput(sid: string, data: string) {
  return requestJson('/api/pty/input', { method: 'POST', json: { sid, data } });
}

export function ptyResize(sid: string, rows: number, cols: number) {
  return requestJson('/api/pty/resize', { method: 'POST', json: { sid, rows, cols } });
}

export function ptyRename(sid: string, label: string) {
  return requestJson('/api/pty/rename', { method: 'POST', json: { sid, label } });
}

export function removeWorktree(name: string) {
  return requestJson('/api/worktree/remove', { method: 'POST', json: { name } });
}

export async function readPtyStream(sid: string, offset: number, timeout = 15): Promise<PtyStreamResult> {
  const res = await fetch(`/api/pty/stream?sid=${encodeURIComponent(sid)}&offset=${offset}&timeout=${timeout}`);
  const text = await res.text();
  if (!res.ok) {
    try {
      const parsed = JSON.parse(text) as { error?: string };
      throw new Error(parsed.error || res.statusText);
    } catch {
      throw new Error(text || res.statusText);
    }
  }
  const nextOffset = Number(res.headers.get('X-Offset') || `${offset}`);
  return {
    text,
    offset: Number.isFinite(nextOffset) ? nextOffset : offset,
    alive: res.headers.get('X-Alive') === '1',
    drop: Number(res.headers.get('X-Drop') || '0'),
    reset: res.headers.get('X-Reset') === '1',
  };
}

export async function launchAgentGrid(agent: string, issueNumbers: number[], cols: number, rows: number) {
  return requestJson('/api/agent-grid/launch', {
    method: 'POST',
    json: { agent, issueNumbers, cols, rows },
  });
}

export async function fetchAgentGridStatus() {
  return requestJson<{
    active: boolean;
    sessions: PtySession[];
    gridSessions: GridSession[];
    agent: string;
  }>('/api/agent-grid/status');
}

export async function closeAgentGrid() {
  return requestJson('/api/agent-grid/close', { method: 'POST' });
}
