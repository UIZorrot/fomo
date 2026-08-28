import 'dotenv/config';
import { spawn, type ChildProcess } from 'node:child_process';
import { createServer, type ServerResponse } from 'node:http';
import { appendFile, mkdir, open, readFile, stat, writeFile } from 'node:fs/promises';
import { basename, extname, resolve } from 'node:path';

const ROOT = resolve(import.meta.dirname, '..', '..');
const MVP_DIR = resolve(ROOT, 'mvp');
const TRADE_DIR = resolve(ROOT, 'trade');
const PUBLIC_DIR = resolve(TRADE_DIR, 'public');
const port = positiveInteger(process.env.UNIFIED_SERVICE_PORT, 8787, 65_535);
const host = process.env.UNIFIED_SERVICE_HOST?.trim() || '127.0.0.1';
const python = process.env.UPSTREAM_PYTHON?.trim() || 'C:\\Python314\\python.exe';
const serviceHealthFile = resolve(TRADE_DIR, 'unified-service-health.json');
const downstreamHealthFile = resolve(TRADE_DIR, 'copy-watch-health.json');
const upstreamHealthFile = resolve(MVP_DIR, 'relay-v3-monitor-health.json');
const serviceLogFile = resolve(TRADE_DIR, 'unified-service.log');

type UnitName = 'upstream' | 'downstream';
type UnitState = {
  name: UnitName;
  child: ChildProcess | null;
  startedAt: string | null;
  lastOutputAt: string | null;
  lastExitAt: string | null;
  lastExitCode: number | null;
  lastError: string | null;
  restartCount: number;
  consecutiveFailures: number;
  stopping: boolean;
  restartTimer: NodeJS.Timeout | null;
  output: string[];
};

function positiveInteger(raw: string | undefined, fallback: number, maximum: number): number {
  const parsed = Number(raw);
  return Number.isInteger(parsed) && parsed > 0 && parsed <= maximum ? parsed : fallback;
}

const units: Record<UnitName, UnitState> = {
  upstream: newUnit('upstream'),
  downstream: newUnit('downstream'),
};
const sseClients = new Set<ServerResponse>();
const startedAt = new Date().toISOString();

function childEnvironment(): NodeJS.ProcessEnv {
  const proxy = process.env.OKX_HTTPS_PROXY?.trim();
  return proxy ? { ...process.env, HTTPS_PROXY: proxy, HTTP_PROXY: proxy } : process.env;
}

function newUnit(name: UnitName): UnitState {
  return {
    name, child: null, startedAt: null, lastOutputAt: null, lastExitAt: null,
    lastExitCode: null, lastError: null, restartCount: 0, consecutiveFailures: 0,
    stopping: false, restartTimer: null, output: [],
  };
}

function isRunning(unit: UnitState): boolean {
  return Boolean(unit.child && unit.child.exitCode === null && !unit.child.killed);
}

function retainOutput(unit: UnitState, source: 'stdout' | 'stderr', value: string) {
  const lines = value.split(/\r?\n/).map((line) => line.trim()).filter(Boolean);
  if (!lines.length) return;
  const timestamp = new Date().toISOString();
  unit.lastOutputAt = timestamp;
  for (const line of lines) unit.output.push(`${timestamp} ${source}: ${line}`.slice(0, 2_000));
  if (unit.output.length > 100) unit.output.splice(0, unit.output.length - 100);
  void appendFile(serviceLogFile, lines.map((line) => `${timestamp} ${unit.name} ${source}: ${line}\n`).join(''), 'utf8');
}

function childCommand(name: UnitName): { file: string; args: string[]; cwd: string } {
  if (name === 'upstream') {
    return {
      file: python,
      args: [
        resolve(MVP_DIR, 'relay_v3_batch_monitor.py'),
        '--watchlist', resolve(MVP_DIR, 'watchlist.json'),
        '--dotenv', resolve(ROOT, '.env'),
        '--health', upstreamHealthFile,
        '--interval', '1',
      ],
      cwd: ROOT,
    };
  }
  return {
    file: process.execPath,
    args: ['--import', 'tsx', resolve(TRADE_DIR, 'src', 'copy-watch.ts')],
    cwd: TRADE_DIR,
  };
}

function restartDelay(unit: UnitState): number {
  return Math.min(30_000, 1_000 * (2 ** Math.min(unit.consecutiveFailures, 5)));
}

function startUnit(name: UnitName) {
  const unit = units[name];
  if (isRunning(unit) || unit.stopping) return;
  if (unit.restartTimer) {
    clearTimeout(unit.restartTimer);
    unit.restartTimer = null;
  }
  const command = childCommand(name);
  unit.lastError = null;
  unit.startedAt = new Date().toISOString();
  const child = spawn(command.file, command.args, {
    cwd: command.cwd,
    env: childEnvironment(),
    windowsHide: true,
    stdio: ['ignore', 'pipe', 'pipe'],
  });
  unit.child = child;
  child.stdout?.on('data', (data: Buffer) => retainOutput(unit, 'stdout', data.toString('utf8')));
  child.stderr?.on('data', (data: Buffer) => retainOutput(unit, 'stderr', data.toString('utf8')));
  child.on('error', (error) => scheduleRestart(unit, null, error.message));
  child.on('exit', (code) => scheduleRestart(unit, code, null));
}

function scheduleRestart(unit: UnitState, code: number | null, error: string | null) {
  if (unit.stopping) return;
  if (unit.restartTimer) return;
  unit.child = null;
  unit.lastExitAt = new Date().toISOString();
  unit.lastExitCode = code;
  unit.lastError = error ?? (code === 0 ? 'child process exited unexpectedly' : `child process exited with code ${code}`);
  unit.consecutiveFailures += 1;
  unit.restartCount += 1;
  const delay = restartDelay(unit);
  retainOutput(unit, 'stderr', `supervisor: restarting in ${delay}ms (${unit.lastError})`);
  unit.restartTimer = setTimeout(() => {
    unit.restartTimer = null;
    startUnit(unit.name);
  }, delay);
}

async function readJson(path: string): Promise<unknown | null> {
  try { return JSON.parse(await readFile(path, 'utf8')); } catch { return null; }
}

async function fileAgeSeconds(path: string): Promise<number | null> {
  try { return Math.max(0, Math.round((Date.now() - (await stat(path)).mtimeMs) / 1_000)); } catch { return null; }
}

async function tailJsonl(path: string, limit: number): Promise<unknown[]> {
  try {
    const info = await stat(path);
    const length = Math.min(info.size, 512 * 1024);
    const handle = await open(path, 'r');
    try {
      const buffer = Buffer.alloc(length);
      await handle.read(buffer, 0, length, Math.max(0, info.size - length));
      return buffer.toString('utf8').split(/\r?\n/).filter(Boolean).slice(-limit).reverse().flatMap((line) => {
        try { return [JSON.parse(line)]; } catch { return []; }
      });
    } finally { await handle.close(); }
  } catch { return []; }
}

function publicUnit(unit: UnitState) {
  return {
    running: isRunning(unit), startedAt: unit.startedAt, lastOutputAt: unit.lastOutputAt,
    lastExitAt: unit.lastExitAt, lastExitCode: unit.lastExitCode, lastError: unit.lastError,
    restartCount: unit.restartCount, consecutiveFailures: unit.consecutiveFailures,
    output: unit.output.slice(-20).reverse(),
  };
}

async function statusPayload() {
  const [upstreamHealth, downstreamHealth, upstreamHealthAgeSeconds, downstreamHealthAgeSeconds] = await Promise.all([
    readJson(upstreamHealthFile), readJson(downstreamHealthFile),
    fileAgeSeconds(upstreamHealthFile), fileAgeSeconds(downstreamHealthFile),
  ]);
  return {
    startedAt, pid: process.pid, listening: { host, port },
    upstream: { ...publicUnit(units.upstream), health: upstreamHealth, healthAgeSeconds: upstreamHealthAgeSeconds },
    downstream: { ...publicUnit(units.downstream), health: downstreamHealth, healthAgeSeconds: downstreamHealthAgeSeconds },
  };
}

async function publishHealth() {
  const status = await statusPayload();
  const now = new Date().toISOString();
  const downstream = {
    updated_at: now,
    running: status.downstream.running,
    pid: units.downstream.child?.pid ?? null,
    monitor_started_at: units.downstream.startedAt,
    restart_count: units.downstream.restartCount,
    last_output_at: units.downstream.lastOutputAt,
    last_error: units.downstream.lastError,
  };
  await Promise.all([
    writeFile(serviceHealthFile, JSON.stringify({ updated_at: now, running: true, ...status }, null, 2), 'utf8'),
    writeFile(downstreamHealthFile, JSON.stringify(downstream, null, 2), 'utf8'),
  ]);
  broadcast(status);
}

function sendJson(response: ServerResponse, value: unknown, statusCode = 200) {
  response.writeHead(statusCode, { 'content-type': 'application/json; charset=utf-8', 'cache-control': 'no-store' });
  response.end(JSON.stringify(value));
}

function broadcast(payload: unknown) {
  const message = `event: status\ndata: ${JSON.stringify(payload)}\n\n`;
  for (const client of sseClients) client.write(message);
}

const mimeTypes: Record<string, string> = { '.html': 'text/html; charset=utf-8', '.js': 'application/javascript; charset=utf-8', '.css': 'text/css; charset=utf-8' };

const server = createServer(async (request, response) => {
  const url = new URL(request.url ?? '/', `http://${host}:${port}`);
  if (url.pathname === '/api/status') return sendJson(response, await statusPayload());
  if (url.pathname === '/api/signals') return sendJson(response, await tailJsonl(resolve(MVP_DIR, 'relay-v3-new-trades.jsonl'), 100));
  if (url.pathname === '/api/jobs') return sendJson(response, await tailJsonl(resolve(TRADE_DIR, 'copy-jobs.jsonl'), 100));
  if (url.pathname === '/api/executions') return sendJson(response, await tailJsonl(resolve(TRADE_DIR, 'copy-executions.jsonl'), 100));
  if (url.pathname === '/api/skips') return sendJson(response, await tailJsonl(resolve(TRADE_DIR, 'copy-skips.jsonl'), 100));
  if (url.pathname === '/events') {
    response.writeHead(200, { 'content-type': 'text/event-stream; charset=utf-8', 'cache-control': 'no-cache', connection: 'keep-alive' });
    response.write(': connected\n\n');
    sseClients.add(response);
    request.on('close', () => sseClients.delete(response));
    return;
  }
  if (url.pathname === '/favicon.ico') {
    response.writeHead(204, { 'cache-control': 'no-store' });
    response.end();
    return;
  }
  const requested = url.pathname === '/' ? 'index.html' : basename(url.pathname);
  const file = resolve(PUBLIC_DIR, requested);
  if (!file.startsWith(PUBLIC_DIR)) return sendJson(response, { error: 'not found' }, 404);
  try {
    const content = await readFile(file);
    response.writeHead(200, { 'content-type': mimeTypes[extname(file)] ?? 'application/octet-stream', 'cache-control': 'no-store' });
    response.end(content);
  } catch { sendJson(response, { error: 'not found' }, 404); }
});

process.on('uncaughtException', (error) => retainOutput(units.downstream, 'stderr', `service uncaught exception: ${error.message}`));
process.on('unhandledRejection', (error) => retainOutput(units.downstream, 'stderr', `service unhandled rejection: ${String(error)}`));
process.on('SIGINT', shutdown);
process.on('SIGTERM', shutdown);

async function shutdown() {
  for (const unit of Object.values(units)) {
    unit.stopping = true;
    if (unit.restartTimer) clearTimeout(unit.restartTimer);
    unit.child?.kill();
  }
  for (const client of sseClients) client.end();
  server.close();
  await writeFile(serviceHealthFile, JSON.stringify({ updated_at: new Date().toISOString(), running: false, pid: process.pid }, null, 2), 'utf8');
}

await mkdir(TRADE_DIR, { recursive: true });
server.listen(port, host, () => {
  console.log(`Unified local service listening at http://${host}:${port}`);
  startUnit('upstream');
  startUnit('downstream');
});
setInterval(() => { void publishHealth(); }, 1_000).unref();
void publishHealth();
