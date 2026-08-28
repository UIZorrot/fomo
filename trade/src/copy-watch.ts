import 'dotenv/config';
import { spawn } from 'node:child_process';
import { appendFile, readFile, stat, writeFile } from 'node:fs/promises';
import { resolve } from 'node:path';

type RelayRecord = {
  request_id?: string;
  status?: string;
  source_usd?: string | number;
  source_usdc?: string | number;
  destination_chain?: string;
  destination_token?: string;
  destination_token_address?: string;
  detected_at?: string;
  relay_updated_at?: string;
  completed_at?: string;
};

type CopyJob = {
  id: string;
  action: 'queued';
  source: 'jsonl' | 'csv';
  detectedAt: string | null;
  chain: 'base' | 'bsc' | 'robinhood';
  token: string;
  tokenName: string | null;
  sourceUsd: string;
  buyUsd: string;
};

const ROOT = resolve(import.meta.dirname, '..', '..');
const MVP_DIR = resolve(ROOT, 'mvp');
const TRADE_DIR = resolve(ROOT, 'trade');

function configuredPath(name: string, fallback: string): string {
  const value = process.env[name]?.trim();
  return value ? resolve(ROOT, value) : fallback;
}

const JSONL_FILE = configuredPath('COPY_JSONL_PATH', resolve(MVP_DIR, 'relay-v3-new-trades.jsonl'));
const CSV_FILE = configuredPath('COPY_CSV_PATH', resolve(MVP_DIR, 'relay-v3-new-trades.csv'));
const STATE_FILE = configuredPath('COPY_STATE_PATH', resolve(TRADE_DIR, 'copy-watch-state.json'));
const JOB_FILE = configuredPath('COPY_JOB_PATH', resolve(TRADE_DIR, 'copy-jobs.jsonl'));
const EXECUTION_FILE = configuredPath('COPY_EXECUTION_PATH', resolve(TRADE_DIR, 'copy-executions.jsonl'));
const SKIP_FILE = configuredPath('COPY_SKIP_PATH', resolve(TRADE_DIR, 'copy-skips.jsonl'));

function readPositiveEnv(name: string, fallback: number, maximum = Number.POSITIVE_INFINITY): number {
  const raw = process.env[name];
  if (raw === undefined || raw.trim() === '') return fallback;
  const value = Number(raw);
  if (!Number.isFinite(value) || value < 0 || value > maximum) {
    throw new Error(`${name} must be a number from 0 to ${maximum}.`);
  }
  return value;
}

const maxUsd = readPositiveEnv('COPY_MAX_USD', 501);
const maxPercent = readPositiveEnv('COPY_MAX_PERCENT', 50, 100);
const pollMs = readPositiveEnv('COPY_POLL_MS', 250);
if (pollMs < 50) throw new Error('COPY_POLL_MS must be at least 50.');
const sellAfterSeconds = readPositiveEnv('COPY_SELL_AFTER_SECONDS', 0, 7 * 24 * 60 * 60);
if (!Number.isInteger(sellAfterSeconds)) throw new Error('COPY_SELL_AFTER_SECONDS must be a whole number of seconds.');
// Accept the user's COPY_SELL_PRECENT spelling; COPY_SELL_PERCENT is an alias.
const sellPercent = readPositiveEnv(
  process.env.COPY_SELL_PRECENT !== undefined && process.env.COPY_SELL_PRECENT.trim() !== ''
    ? 'COPY_SELL_PRECENT'
    : 'COPY_SELL_PERCENT',
  100,
  100,
);
if (!Number.isInteger(sellPercent) || sellPercent < 1) {
  throw new Error('COPY_SELL_PRECENT/COPY_SELL_PERCENT must be an integer from 1 to 100.');
}
const maxSignalAgeSeconds = readPositiveEnv('COPY_MAX_SIGNAL_AGE_SECONDS', 5, 24 * 60 * 60);
if (!Number.isInteger(maxSignalAgeSeconds)) throw new Error('COPY_MAX_SIGNAL_AGE_SECONDS must be a whole number of seconds.');
const executionEnabled = process.env.COPY_EXECUTION?.trim().toLowerCase() === 'true';
const chainQueues = new Map<CopyJob['chain'], Promise<void>>();

function normalizeChain(value: string | undefined): CopyJob['chain'] | null {
  const chain = value?.trim().toLowerCase();
  if (chain === 'base') return 'base';
  if (chain === 'bnb chain' || chain === 'bsc' || chain === 'binance smart chain') return 'bsc';
  if (chain === 'robinhood chain' || chain === 'robinhood') return 'robinhood';
  return null;
}

function sourceUsd(record: RelayRecord): number | null {
  const value = Number(record.source_usd ?? record.source_usdc);
  return Number.isFinite(value) && value > 0 ? value : null;
}

function cappedBuyUsd(signalUsd: number): number {
  const caps = [signalUsd];
  if (maxPercent > 0) caps.push(signalUsd * (maxPercent / 100));
  if (maxUsd > 0) caps.push(maxUsd);
  return Math.min(...caps);
}

// Known native/bridged stables on the three copy chains. Symbol matching covers
// unnamed wrappers; addresses catch the common venues even when symbols differ.
const STABLE_TOKEN_ADDRESSES = new Set([
  // Base
  '0x833589fcd6edb6e08f4c7c32d4f71b54bda02913', // USDC
  '0xfde4c96c8593536e31f229ea8f37b2ada2699bb2', // USDT
  '0x50c5725949a6f0c72e6c4a641f24049a917db0cb', // DAI
  '0x820c137fa70c40111f16a975d5c7aa9eb83abedc', // USDG
  // BSC
  '0x8ac76a51cc950d9822d68b83fe1ad97b32cd580d', // USDC
  '0x55d398326f99059ff775485246999027b3197955', // USDT
  '0x1af3fda7189fdf57e901fc96279c6e2acddd7c4b', // DAI
  '0xc5f0f7b667101a6909e415fd26add4927cb36ee0', // FDUSD
  '0xe80772eaf6e2e18b651f160ae29577c5f1c9b43d', // USDG (Bridged)
  // Robinhood Chain
  '0x5fc5360d0400a0fd4f2af552add042d716f1d168', // USD quote token in buy.ts
]);

const STABLE_SYMBOL_RE = /^(usd[a-z0-9]{0,4}|dai|frax|pyusd|tusd|busd|usde|usdd|fdusd|rlusd|eurs|eurt)$/i;

function stablecoinSkipReason(token: string, tokenName: string | null): string | null {
  if (STABLE_TOKEN_ADDRESSES.has(token.toLowerCase())) return 'stablecoin_address';
  const symbol = tokenName?.trim();
  if (symbol && STABLE_SYMBOL_RE.test(symbol)) return 'stablecoin_symbol';
  return null;
}

function jobFor(record: RelayRecord, source: CopyJob['source']): CopyJob | null {
  if (record.status?.toLowerCase() !== 'success' || !record.request_id) return null;
  const chain = normalizeChain(record.destination_chain);
  const usd = sourceUsd(record);
  const token = record.destination_token_address?.trim();
  if (!chain || !token || !/^0x[0-9a-fA-F]{40}$/.test(token) || !usd) return null;
  const buyUsd = cappedBuyUsd(usd);
  if (buyUsd <= 0) return null;
  return {
    id: record.request_id,
    action: 'queued',
    source,
    detectedAt: record.detected_at ?? null,
    chain,
    token: token.toLowerCase(),
    tokenName: record.destination_token ?? null,
    sourceUsd: usd.toFixed(6),
    buyUsd: buyUsd.toFixed(6),
  };
}

function signalAgeSeconds(record: RelayRecord): number | null {
  const timestamp = record.relay_updated_at ?? record.completed_at ?? record.detected_at;
  if (!timestamp) return null;
  const milliseconds = Date.parse(timestamp);
  if (!Number.isFinite(milliseconds)) return null;
  return Math.max(0, Math.floor((Date.now() - milliseconds) / 1_000));
}

function parseCsvRow(row: string): string[] | null {
  const values: string[] = [];
  let value = '';
  let quoted = false;
  for (let index = 0; index < row.length; index += 1) {
    const char = row[index];
    if (char === '"') {
      if (quoted && row[index + 1] === '"') { value += '"'; index += 1; }
      else quoted = !quoted;
    } else if (char === ',' && !quoted) {
      values.push(value);
      value = '';
    } else value += char;
  }
  if (quoted) return null; // writer may still be in the middle of an atomic append
  values.push(value);
  return values;
}

function parseCsv(text: string): RelayRecord[] {
  const lines = text.split(/\r?\n/).filter(Boolean);
  if (lines.length < 2) return [];
  const headers = parseCsvRow(lines[0]);
  if (!headers) return [];
  return lines.slice(1).flatMap((line) => {
    const columns = parseCsvRow(line);
    if (!columns || columns.length !== headers.length) return [];
    return [Object.fromEntries(headers.map((header, index) => [header, columns[index]]))];
  });
}

async function loadSeen(): Promise<Set<string>> {
  try {
    const state = JSON.parse(await readFile(STATE_FILE, 'utf8')) as { seen?: string[] };
    return new Set(state.seen ?? []);
  } catch {
    return new Set();
  }
}

async function saveSeen(seen: Set<string>) {
  await writeFile(STATE_FILE, JSON.stringify({ seen: [...seen].sort() }), 'utf8');
}

async function readRecords(path: string, source: CopyJob['source']): Promise<RelayRecord[]> {
  try {
    const text = await readFile(path, 'utf8');
    if (source === 'jsonl') {
      return text.split(/\r?\n/).flatMap((line) => {
        try { return line.trim() ? [JSON.parse(line) as RelayRecord] : []; } catch { return []; }
      });
    }
    return parseCsv(text);
  } catch {
    return [];
  }
}

async function currentSignature(path: string): Promise<string> {
  try {
    const info = await stat(path);
    return `${info.size}:${info.mtimeMs}`;
  } catch {
    return 'missing';
  }
}

type ChildResult = { code: number | null; output: string; error?: string };

function nodeSupportsUseEnvProxy(): boolean {
  // --use-env-proxy exists on Node 22.13+ / 23+; this host runs Node 20.
  const [major, minor = 0] = process.versions.node.split('.').map(Number);
  return major > 22 || (major === 22 && minor >= 13);
}

function runBuyer(args: string[]): Promise<ChildResult> {
  return new Promise((resolvePromise) => {
    const nodeArgs = [
      ...(nodeSupportsUseEnvProxy() ? ['--use-env-proxy'] : []),
      '--import',
      'tsx',
      resolve(TRADE_DIR, 'src', 'buy.ts'),
      ...args,
    ];
    const child = spawn(process.execPath, nodeArgs, {
      cwd: TRADE_DIR, env: process.env, windowsHide: true,
    });
    let output = '';
    let settled = false;
    const appendOutput = (data: Buffer) => { output = `${output}${data.toString('utf8')}`.slice(-6000); };
    child.stdout.on('data', appendOutput);
    child.stderr.on('data', appendOutput);
    child.on('error', (error) => {
      if (settled) return;
      settled = true;
      resolvePromise({ code: null, output, error: error.message });
    });
    child.on('close', (code) => {
      if (settled) return;
      settled = true;
      resolvePromise({ code, output });
    });
  });
}

async function runBuy(job: CopyJob): Promise<void> {
  const buy = await runBuyer(['--chain', job.chain, '--token', job.token, '--amount-usd', job.buyUsd]);
  await appendFile(EXECUTION_FILE, `${JSON.stringify({
    id: job.id, action: 'buy', chain: job.chain, token: job.token, buyUsd: job.buyUsd,
    status: buy.code === 0 ? 'completed' : 'failed', exitCode: buy.code, error: buy.error, output: buy.output,
  })}\n`, 'utf8');
  if (buy.code !== 0 || sellAfterSeconds === 0) return;

  await new Promise((resolvePromise) => setTimeout(resolvePromise, sellAfterSeconds * 1_000));
  const sell = await runBuyer([
    '--chain', job.chain, '--token', job.token, '--sell-percent', String(sellPercent),
  ]);
  await appendFile(EXECUTION_FILE, `${JSON.stringify({
    id: job.id, action: 'sell', chain: job.chain, token: job.token, sellAfterSeconds, sellPercent,
    status: sell.code === 0 ? 'completed' : 'failed', exitCode: sell.code, error: sell.error, output: sell.output,
  })}\n`, 'utf8');
}

function enqueueBuy(job: CopyJob) {
  if (!executionEnabled) return;
  const previous = chainQueues.get(job.chain) ?? Promise.resolve();
  const next = previous.then(() => runBuy(job)).catch(async (error: unknown) => {
    await appendFile(EXECUTION_FILE, `${JSON.stringify({ id: job.id, status: 'queue_failed', error: String(error) })}\n`, 'utf8');
  });
  chainQueues.set(job.chain, next);
}

async function main() {
  const seen = await loadSeen();
  let jsonlSignature = await currentSignature(JSONL_FILE);
  let csvSignature = await currentSignature(CSV_FILE);
  const existing = [
    ...(await readRecords(JSONL_FILE, 'jsonl')),
    ...(await readRecords(CSV_FILE, 'csv')),
  ];
  for (const record of existing) if (record.request_id) seen.add(record.request_id);
  await saveSeen(seen);
  console.log(JSON.stringify({
    status: 'watching', pollMs, maxUsd, maxPercent, executionEnabled, sellAfterSeconds, sellPercent, maxSignalAgeSeconds, baselineRecords: seen.size,
  }));

  for (;;) {
    await new Promise((resolvePromise) => setTimeout(resolvePromise, pollMs));
    const sources: Array<[string, CopyJob['source'], string]> = [
      [JSONL_FILE, 'jsonl', jsonlSignature],
      [CSV_FILE, 'csv', csvSignature],
    ];
    for (const [path, source, previous] of sources) {
      const next = await currentSignature(path);
      if (next === previous) continue;
      if (source === 'jsonl') jsonlSignature = next; else csvSignature = next;
      for (const record of await readRecords(path, source)) {
        const job = jobFor(record, source);
        if (!job || seen.has(job.id)) continue;
        const stableReason = stablecoinSkipReason(job.token, job.tokenName);
        if (stableReason) {
          seen.add(job.id);
          const skipped = {
            id: job.id, action: 'skipped', reason: stableReason,
            chain: job.chain, token: job.token, tokenName: job.tokenName, source,
          };
          await appendFile(SKIP_FILE, `${JSON.stringify(skipped)}\n`, 'utf8');
          console.log(JSON.stringify(skipped));
          continue;
        }
        const ageSeconds = signalAgeSeconds(record);
        if (maxSignalAgeSeconds > 0 && ageSeconds !== null && ageSeconds > maxSignalAgeSeconds) {
          seen.add(job.id);
          const skipped = { id: job.id, action: 'skipped', reason: 'stale_signal', ageSeconds, maxSignalAgeSeconds, source };
          await appendFile(SKIP_FILE, `${JSON.stringify(skipped)}\n`, 'utf8');
          console.log(JSON.stringify(skipped));
          continue;
        }
        seen.add(job.id);
        await appendFile(JOB_FILE, `${JSON.stringify(job)}\n`, 'utf8');
        console.log(JSON.stringify(job));
        enqueueBuy(job);
      }
      await saveSeen(seen);
    }
  }
}

main().catch((error) => {
  console.error(JSON.stringify({ status: 'failed', error: error instanceof Error ? error.message : String(error) }));
  process.exitCode = 1;
});
