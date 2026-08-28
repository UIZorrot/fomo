import { spawn } from 'node:child_process';
import { appendFile, mkdtemp, readFile, rm, writeFile } from 'node:fs/promises';
import { join, resolve } from 'node:path';
import { tmpdir } from 'node:os';

const TRADE_DIR = resolve(import.meta.dirname, '..');
const header = 'request_id,status,source_usd,destination_chain,destination_token,destination_token_address,detected_at\n';
const startedAt = new Date().toISOString();
const historic = {
  request_id: 'history-request', status: 'success', source_usd: '10', destination_chain: 'BNB Chain',
  destination_token: 'HISTORY', destination_token_address: '0x1111111111111111111111111111111111111111', detected_at: startedAt,
};
const fresh = {
  request_id: 'new-request', status: 'success', source_usd: '20', destination_chain: 'BNB Chain',
  destination_token: 'FRESH', destination_token_address: '0x2222222222222222222222222222222222222222', detected_at: startedAt, relay_updated_at: startedAt,
};
const stale = {
  request_id: 'stale-request', status: 'success', source_usd: '30', destination_chain: 'BNB Chain',
  destination_token: 'STALE', destination_token_address: '0x3333333333333333333333333333333333333333', detected_at: startedAt,
  relay_updated_at: '2020-01-01T00:00:00Z',
};

function csvRow(record: Record<string, string>): string {
  return [record.request_id, record.status, record.source_usd, record.destination_chain, record.destination_token, record.destination_token_address, record.detected_at]
    .map((value) => `"${value.replaceAll('"', '""')}"`).join(',');
}

function waitFor(output: () => string, needle: string, timeoutMs = 5_000): Promise<void> {
  return new Promise((resolvePromise, reject) => {
    const started = Date.now();
    const timer = setInterval(() => {
      if (output().includes(needle)) {
        clearInterval(timer);
        resolvePromise();
      } else if (Date.now() - started > timeoutMs) {
        clearInterval(timer);
        reject(new Error(`Timed out waiting for ${needle}.`));
      }
    }, 20);
  });
}

async function main() {
  const directory = await mkdtemp(join(tmpdir(), 'copy-watch-test-'));
  const jsonl = join(directory, 'relay.jsonl');
  const csv = join(directory, 'relay.csv');
  const state = join(directory, 'state.json');
  const jobs = join(directory, 'jobs.jsonl');
  const executions = join(directory, 'executions.jsonl');
  let child: ReturnType<typeof spawn> | undefined;

  try {
    await writeFile(jsonl, `${JSON.stringify(historic)}\n`, 'utf8');
    await writeFile(csv, `${header}${csvRow(historic)}\n`, 'utf8');
    let output = '';
    child = spawn(process.execPath, ['--import', 'tsx', resolve(TRADE_DIR, 'src', 'copy-watch.ts')], {
      cwd: TRADE_DIR,
      windowsHide: true,
      env: {
        ...process.env,
        COPY_EXECUTION: 'false', COPY_POLL_MS: '50', COPY_MAX_USD: '501', COPY_MAX_PERCENT: '50',
        COPY_JSONL_PATH: jsonl, COPY_CSV_PATH: csv, COPY_STATE_PATH: state, COPY_JOB_PATH: jobs, COPY_EXECUTION_PATH: executions,
      },
    });
    child.stdout?.on('data', (chunk: Buffer) => { output += chunk.toString('utf8'); });
    child.stderr?.on('data', (chunk: Buffer) => { output += chunk.toString('utf8'); });

    await waitFor(() => output, '"status":"watching"');
    await appendFile(jsonl, `${JSON.stringify(fresh)}\n`, 'utf8');
    await waitFor(() => output, '"id":"new-request"');
    await appendFile(csv, `${csvRow(fresh)}\n`, 'utf8');
    await new Promise((resolvePromise) => setTimeout(resolvePromise, 250));
    await appendFile(jsonl, `${JSON.stringify(stale)}\n`, 'utf8');
    await waitFor(() => output, '"reason":"stale_signal"');

    const jobLines = (await readFile(jobs, 'utf8')).trim().split(/\r?\n/).filter(Boolean);
    if (jobLines.length !== 1 || !jobLines[0].includes('"id":"new-request"')) {
      throw new Error(`Expected exactly one new job, got ${JSON.stringify(jobLines)}.`);
    }
    if (output.includes('history-request')) throw new Error('Watcher queued a baseline record.');
    console.log(JSON.stringify({ status: 'passed', baselineIgnored: true, jsonlCsvDeduplicated: true, staleSignalRejected: true, jobs: jobLines.length }));
  } finally {
    child?.kill();
    await rm(directory, { recursive: true, force: true });
  }
}

main().catch((error) => {
  console.error(JSON.stringify({ status: 'failed', error: error instanceof Error ? error.message : String(error) }));
  process.exitCode = 1;
});
