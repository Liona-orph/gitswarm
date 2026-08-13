#!/usr/bin/env node
import { spawn, spawnSync } from 'node:child_process';
import { accessSync, constants as fsConstants, existsSync, mkdirSync, readFileSync, writeFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import { basename, dirname, join, resolve } from 'node:path';

const here = dirname(fileURLToPath(import.meta.url));
const dashboardScript = join(here, '..', 'dashboard.py');
const GH_BIN = process.env.GITSWARM_GH_BIN || process.env.GH_BIN || 'gh';

const argv = process.argv.slice(2);
const parsed = parseArgs(argv);

if (parsed.command === 'help' || parsed.command === '--help' || parsed.command === '-h') {
  printHelp();
  process.exit(0);
}

if (parsed.command === 'init') {
  try {
    initRepo(parsed.repo);
  } catch (err) {
    console.error(`gitswarm init: ${err.message}`);
    process.exit(1);
  }
  process.exit(0);
}

if (parsed.command === 'doctor') {
  const code = doctorRepo(parsed.repo);
  process.exit(code);
}

if (parsed.command === 'launch' || parsed.command === 'prompt') {
  try {
    const code = await launchPromptSession(parsed.repo, parsed.forwarded);
    process.exit(code);
  } catch (err) {
    console.error(`gitswarm ${parsed.command}: ${err.message}`);
    process.exit(1);
  }
}

launchDashboard(parsed.repo, parsed.forwarded);

function parseArgs(args) {
  let repo = process.env.GITSWARM_REPO || process.cwd();
  let repoFromFlag = false;
  const filtered = [];

  for (let i = 0; i < args.length; i += 1) {
    const arg = args[i];
    if (arg === '--repo' && args[i + 1]) {
      repo = args[i + 1];
      repoFromFlag = true;
      i += 1;
      continue;
    }
    if (arg.startsWith('--repo=')) {
      repo = arg.slice('--repo='.length);
      repoFromFlag = true;
      continue;
    }
    if (arg === '-C' && args[i + 1]) {
      repo = args[i + 1];
      repoFromFlag = true;
      i += 1;
      continue;
    }
    if (arg.startsWith('-C=')) {
      repo = arg.slice('-C='.length);
      repoFromFlag = true;
      continue;
    }
    filtered.push(arg);
  }

  const command = filtered[0] && isCommand(filtered[0]) ? filtered[0] : 'dashboard';
  const forwarded = command === 'dashboard' ? filtered : filtered.slice(1);
  let repoArg = repo;

  if (!repoFromFlag && (command === 'init' || command === 'doctor') && forwarded[0] && !forwarded[0].startsWith('-')) {
    repoArg = forwarded.shift();
  }

  return { repo: resolve(repoArg), command, forwarded };
}

function isCommand(arg) {
  return ['dashboard', 'init', 'doctor', 'launch', 'prompt', 'help', '--help', '-h'].includes(arg);
}

function printHelp() {
  console.log(`gitswarm

Usage:
  gitswarm [--repo PATH] [dashboard [PORT]]
  gitswarm init [--repo PATH]
  gitswarm doctor [--repo PATH]
  gitswarm launch [options] "prompt text"

Commands:
  dashboard   launch the localhost dashboard (default)
  init        write .gitswarm/config.json and local scaffolding
  doctor      check git + gh + repo connectivity
  launch      launch a fresh agent PTY with a prompt and leave it running
  prompt      alias for launch

Examples:
  gitswarm --repo /path/to/repo
  gitswarm init --repo /path/to/repo
  gitswarm doctor --repo /path/to/repo
  gitswarm launch --agent codex --model gpt-5.4-mini "summarize the first 5 open issues"
  gitswarm launch --issue 14 "tell me what to do next"`);
}

function runGit(repoRoot, args, allowFail = false) {
  const result = spawnSync('git', ['-C', repoRoot, ...args], {
    encoding: 'utf8',
  });
  if (result.status !== 0 && !allowFail) {
    const stderr = (result.stderr || result.stdout || '').trim();
    throw new Error(stderr || `git ${args.join(' ')} failed`);
  }
  return result;
}

function readJson(file) {
  try {
    return JSON.parse(readFileSync(file, 'utf8'));
  } catch {
    return null;
  }
}

function configPath(repoRoot) {
  return join(repoRoot, '.gitswarm', 'config.json');
}

function loadConfig(repoRoot) {
  const file = configPath(repoRoot);
  return existsSync(file) ? readJson(file) : null;
}

function writeConfig(repoRoot, config) {
  const dir = join(repoRoot, '.gitswarm');
  mkdirSync(join(dir, 'state'), { recursive: true });
  mkdirSync(join(repoRoot, '.agent-worktrees'), { recursive: true });
  writeFileSync(configPath(repoRoot), `${JSON.stringify(config, null, 2)}\n`);
}

function detectGithubRemote(repoRoot) {
  const remote = runGit(repoRoot, ['remote', 'get-url', 'origin'], true);
  if (remote.status !== 0) return null;
  const url = (remote.stdout || '').trim();
  if (!url) return null;
  const match = url.match(/github\.com[:/](.+?)(?:\.git)?$/);
  return match ? { url, slug: match[1] } : { url, slug: null };
}

function initRepo(repoRoot) {
  const top = resolveRepoRoot(repoRoot);
  const github = detectGithubRemote(top);
  const config = {
    version: 1,
    repo_root: top,
    repo_name: basename(top),
    dashboard_port: 7777,
    state_dir: '.gitswarm/state',
    worktree_dir: '.agent-worktrees',
    created_at: new Date().toISOString(),
  };
  if (github) {
    config.github = github;
  }
  writeConfig(top, config);
  console.log(`gitswarm init: wrote ${configPath(top)}`);
  if (github?.slug) console.log(`gitswarm init: github repo ${github.slug}`);
  console.log(`gitswarm init: next -> gitswarm --repo ${top}`);
}

function doctorRepo(repoRoot) {
  let ok = true;
  let top;
  try {
    top = resolveRepoRoot(repoRoot);
  } catch (err) {
    console.error(`FAIL repo: ${(err?.message || err).toString()}`);
    return 1;
  }

  const critical = (name, passed, detail, fix) => {
    const suffix = detail ? ` (${detail})` : '';
    if (passed) console.log(`✓ ${name.padEnd(18)} ok${suffix}`);
    else {
      ok = false;
      console.log(`FAIL ${name.padEnd(14)} ${detail || 'failed'} — ${fix}`);
    }
  };
  const informational = (name, passed, detail, fix) => {
    const suffix = detail ? ` (${detail})` : '';
    if (passed) console.log(`✓ ${name.padEnd(18)} ok${suffix}`);
    else console.log(`WARN ${name.padEnd(13)} MISSING — ${fix}`);
  };
  const runCheck = (args) => spawnSync(GH_BIN, args, { cwd: top, encoding: 'utf8' });
  const outputError = (result) => (result.stderr || result.stdout || '').trim() || 'unknown error';
  const parseJsonCheck = (name, args, fallback, fix) => {
    const result = runCheck(args);
    if (result.status !== 0) {
      critical(name, false, outputError(result), fix);
      return null;
    }
    try {
      const parsed = JSON.parse(result.stdout || fallback);
      critical(name, true, 'response valid', '');
      return parsed;
    } catch {
      critical(name, false, 'invalid JSON response', fix);
      return null;
    }
  };

  console.log(`repo: ${top}`);
  const config = loadConfig(top);
  informational(
    'config',
    !!config,
    config ? `present (${configPath(top)})` : '',
    'run `gitswarm init` to create repo defaults',
  );

  const remote = runGit(top, ['remote', 'get-url', 'origin'], true);
  critical(
    'git remote',
    remote.status === 0 && !!remote.stdout.trim(),
    remote.status === 0 ? remote.stdout.trim() : outputError(remote),
    'add a GitHub `origin` remote',
  );

  const auth = runCheck(['auth', 'status']);
  critical('gh auth', auth.status === 0, auth.status === 0 ? 'token valid' : outputError(auth), 'run `gh auth login`');

  const repoView = parseJsonCheck(
    'gh repo',
    ['repo', 'view', '--json', 'nameWithOwner,url,defaultBranchRef'],
    '{}',
    'check the GitHub remote and repository permissions',
  );
  if (repoView) {
    const branch = repoView.defaultBranchRef?.name ? ` · default ${repoView.defaultBranchRef.name}` : '';
    console.log(`  ${' '.repeat(18)}${repoView.nameWithOwner || 'unknown'}${branch}`);
  }

  const issues = parseJsonCheck(
    'gh issues',
    ['issue', 'list', '--state', 'open', '--limit', '1', '--json', 'number'],
    '[]',
    'check issue read access with `gh auth status`',
  );
  if (issues) console.log(`  ${' '.repeat(18)}${issues.length} sample row${issues.length === 1 ? '' : 's'}`);

  const prs = parseJsonCheck(
    'gh prs',
    ['pr', 'list', '--limit', '1', '--json', 'number'],
    '[]',
    'check pull request read access with `gh auth status`',
  );
  if (prs) console.log(`  ${' '.repeat(18)}${prs.length} sample row${prs.length === 1 ? '' : 's'}`);

  const labels = parseJsonCheck(
    'labels',
    ['label', 'list', '--limit', '100', '--json', 'name'],
    '[]',
    'run `gitswarm labels --sync`',
  );
  if (labels) console.log(`  ${' '.repeat(18)}${labels.length} labels found`);

  for (const [name, path] of [
    ['state dir', join(top, '.gitswarm', 'state')],
    ['worktree dir', join(top, '.agent-worktrees')],
  ]) {
    let writable = false;
    try {
      accessSync(path, fsConstants.W_OK);
      writable = true;
    } catch {
      writable = false;
    }
    critical(name, writable, writable ? path : `${path} is missing or not writable`, `run gitswarm init --repo ${top}`);
  }

  for (const [name, binary, fix] of [
    ['codex binary', process.env.CODEX_BIN || 'codex', 'install Codex or set CODEX_BIN'],
    ['claude binary', process.env.CLAUDE_BIN || 'claude', 'install Claude or set CLAUDE_BIN'],
  ]) {
    const command = process.platform === 'win32' ? 'where' : 'which';
    const result = spawnSync(command, [binary], { encoding: 'utf8' });
    informational(name, result.status === 0, result.status === 0 ? result.stdout.trim() : '', fix);
  }

  return ok ? 0 : 1;
}

function resolveRepoRoot(repoPath) {
  const top = runGit(resolve(repoPath), ['rev-parse', '--show-toplevel']);
  return resolve((top.stdout || '').trim());
}

function launchDashboard(repoRoot, forwarded) {
  const config = loadConfig(repoRoot);
  const args = forwarded.length ? forwarded : [String(config?.dashboard_port || 7777)];
  const child = spawn('python3', [dashboardScript, ...args], {
    stdio: 'inherit',
    env: process.env,
    cwd: repoRoot,
  });

  for (const sig of ['SIGINT', 'SIGTERM']) {
    process.on(sig, () => {
      if (!child.killed) child.kill(sig);
    });
  }

  child.on('exit', (code, signal) => {
    if (signal) {
      process.kill(process.pid, signal);
      return;
    }
    process.exit(code ?? 1);
  });
}

function parseLaunchArgs(args) {
  let agent = process.env.GITSWARM_AGENT || 'codex';
  let model = '';
  let cwd = '';
  let port = '';
  let label = '';
  let issue = '';
  let prompt = '';

  const rest = [];
  for (let i = 0; i < args.length; i += 1) {
    const arg = args[i];
    if (arg === '--agent' && args[i + 1]) { agent = args[++i]; continue; }
    if (arg.startsWith('--agent=')) { agent = arg.slice('--agent='.length); continue; }
    if (arg === '--model' && args[i + 1]) { model = args[++i]; continue; }
    if (arg.startsWith('--model=')) { model = arg.slice('--model='.length); continue; }
    if (arg === '--cwd' && args[i + 1]) { cwd = args[++i]; continue; }
    if (arg.startsWith('--cwd=')) { cwd = arg.slice('--cwd='.length); continue; }
    if (arg === '--port' && args[i + 1]) { port = args[++i]; continue; }
    if (arg.startsWith('--port=')) { port = arg.slice('--port='.length); continue; }
    if (arg === '--label' && args[i + 1]) { label = args[++i]; continue; }
    if (arg.startsWith('--label=')) { label = arg.slice('--label='.length); continue; }
    if (arg === '--issue' && args[i + 1]) { issue = args[++i]; continue; }
    if (arg.startsWith('--issue=')) { issue = arg.slice('--issue='.length); continue; }
    if (arg === '--') {
      rest.push(...args.slice(i + 1));
      break;
    }
    rest.push(arg);
  }
  prompt = rest.join(' ').trim();
  return { agent, model, cwd, port, label, issue, prompt };
}

async function ensureDashboardRunning(repoRoot, port) {
  const config = loadConfig(repoRoot);
  const resolvedPort = String(port || config?.dashboard_port || 7777);
  const url = `http://127.0.0.1:${resolvedPort}`;
  try {
    const res = await fetch(`${url}/api/agents`, { method: 'GET' });
    if (res.ok) return resolvedPort;
  } catch {
    // fall through and start a background dashboard
  }

  const logDir = join(repoRoot, '.gitswarm');
  mkdirSync(logDir, { recursive: true });
  const child = spawn('python3', [dashboardScript, resolvedPort], {
    cwd: repoRoot,
    detached: true,
    stdio: 'ignore',
    env: process.env,
  });
  child.unref();

  for (let attempt = 0; attempt < 30; attempt += 1) {
    try {
      const res = await fetch(`${url}/api/agents`, { method: 'GET' });
      if (res.ok) return resolvedPort;
    } catch {
      // retry
    }
    await new Promise((rs) => setTimeout(rs, 200));
  }
  throw new Error(`dashboard did not start on ${url}`);
}

async function launchPromptSession(repoRoot, forwarded) {
  const opts = parseLaunchArgs(forwarded);
  if (!opts.prompt) {
    throw new Error('usage: gitswarm launch [--agent codex] [--model MODEL] [--cwd PATH] [--port PORT] "prompt text"');
  }

  const port = await ensureDashboardRunning(repoRoot, opts.port);
  const url = `http://127.0.0.1:${port}`;
  const body = {
    kind: 'agent-prompt',
    agent: opts.agent,
    model: opts.model || undefined,
    cwd: opts.cwd || undefined,
    issue: opts.issue ? Number(opts.issue) : undefined,
    label: opts.label || opts.prompt,
    prompt: opts.prompt,
    rows: 30,
    cols: 120,
  };
  const res = await fetch(`${url}/api/pty/new`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(body),
  });
  const data = await res.json().catch(() => ({}));
  if (!res.ok || data.error) {
    throw new Error(data.error || `launch failed (${res.status})`);
  }
  console.log(`gitswarm launch: started ${data.agent || opts.agent} · ${data.label || data.sid}`);
  console.log(`gitswarm launch: dashboard ${url}`);
  console.log(`gitswarm launch: sid ${data.sid}`);
  return 0;
}
