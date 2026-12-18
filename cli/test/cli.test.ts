import test from 'node:test';
import assert from 'node:assert/strict';
import http from 'node:http';
import { spawn } from 'node:child_process';
import { AddressInfo } from 'node:net';
import { fileURLToPath } from 'node:url';
import { dirname, join } from 'node:path';

import { FLAGS } from '../src/config.ts';
import { stripAnsi } from './helpers.ts';

const cliPath = join(dirname(fileURLToPath(import.meta.url)), '..', 'src', 'cli.tsx');

interface RunResult {
  code: number | null;
  stderr: string;
  stdout: string;
}

// Runs the CLI entry point as a child process. Only startup error paths are
// exercised here — they exit before render(), so no TTY is required.
function runCli(args: string[], timeoutMs = 15000): Promise<RunResult> {
  return new Promise((resolve, reject) => {
    const child = spawn('node', ['--import', 'tsx', cliPath, ...args], {
      stdio: ['ignore', 'pipe', 'pipe'],
      env: { ...process.env },
    });
    let stdout = '';
    let stderr = '';
    child.stdout.on('data', (d) => (stdout += d.toString()));
    child.stderr.on('data', (d) => (stderr += d.toString()));
    const timer = setTimeout(() => {
      child.kill('SIGKILL');
      reject(new Error('cli did not exit in time (likely reached render())'));
    }, timeoutMs);
    child.on('exit', (code) => {
      clearTimeout(timer);
      resolve({ code, stderr, stdout });
    });
    child.on('error', reject);
  });
}

async function withServer(
  handler: http.RequestListener,
  fn: (baseUrl: string) => Promise<void>,
): Promise<void> {
  const server = http.createServer(handler);
  await new Promise<void>((resolve) => server.listen(0, '127.0.0.1', resolve));
  const { port } = server.address() as AddressInfo;
  try {
    await fn(`http://127.0.0.1:${port}`);
  } finally {
    await new Promise<void>((resolve) => server.close(() => resolve()));
  }
}

test('exits 1 with a message when the API is unreachable', async () => {
  const result = await runCli(['--base-url', 'http://127.0.0.1:1']);
  assert.equal(result.code, 1);
  assert.match(result.stderr, /not reachable/);
});

test('exits 1 when resuming a conversation that does not exist', async () => {
  await withServer(
    (req, res) => {
      const url = new URL(req.url ?? '/', 'http://localhost');
      if (url.pathname === '/health') {
        res.writeHead(200, { 'Content-Type': 'application/json' });
        return res.end(JSON.stringify({ status: 'ok' }));
      }
      // GET /conversation/99 -> 404
      res.writeHead(404, { 'Content-Type': 'application/json' });
      res.end(JSON.stringify({ detail: 'not found' }));
    },
    async (baseUrl) => {
      const result = await runCli(['--base-url', baseUrl, '--resume', '99']);
      assert.equal(result.code, 1);
      assert.match(result.stderr, /No conversation with short_id=99/);
    },
  );
});

test('exits 1 with a usage error on an invalid --resume value', async () => {
  // A non-integer resume fails config validation before any request is made.
  const result = await runCli(['--base-url', 'http://127.0.0.1:8000', '--resume', 'abc']);
  assert.equal(result.code, 1);
  assert.match(result.stderr, /[Ii]nvalid configuration/);
});

test('--list-sessions prints the sessions and exits 0 without creating one', async () => {
  const requests: string[] = [];
  await withServer(
    (req, res) => {
      requests.push(`${req.method} ${req.url}`);
      res.writeHead(200, { 'Content-Type': 'application/json' });
      const body =
        req.url === '/sessions'
          ? [{ short_id: 1, title: 'scan\nthe h...' }, { short_id: 12, title: 'undefined' }]
          : { status: 'ok' };
      res.end(JSON.stringify(body));
    },
    async (baseUrl) => {
      const result = await runCli(['--base-url', baseUrl, '--list-sessions']);
      assert.equal(result.code, 0, result.stderr);
      assert.equal(stripAnsi(result.stdout), '#1   scan the h...\n#12  undefined\n');
      assert.deepEqual(requests, ['GET /health', 'GET /sessions']);
    },
  );
});

test('--list-sessions reports when there are no sessions', async () => {
  await withServer(
    (req, res) => {
      res.writeHead(200, { 'Content-Type': 'application/json' });
      res.end(JSON.stringify(req.url === '/sessions' ? [] : { status: 'ok' }));
    },
    async (baseUrl) => {
      const result = await runCli(['--base-url', baseUrl, '--list-sessions']);
      assert.equal(result.code, 0, result.stderr);
      assert.match(result.stdout, /No sessions found/);
    },
  );
});

test('--list-sessions exits 1 when the request fails', async () => {
  await withServer(
    (req, res) => {
      res.writeHead(req.url === '/health' ? 200 : 500, { 'Content-Type': 'application/json' });
      res.end('{}');
    },
    async (baseUrl) => {
      const result = await runCli(['--base-url', baseUrl, '--list-sessions']);
      assert.equal(result.code, 1);
      assert.match(result.stderr, /Failed to list sessions/);
    },
  );
});

for (const flag of ['--help', '-h']) {
  test(`${flag} prints every flag and exits 0 without a valid configuration`, async () => {
    const result = await runCli([flag, '--base-url', 'not-a-url']);
    assert.equal(result.code, 0, result.stderr);
    for (const name of Object.keys(FLAGS)) {
      assert.ok(result.stdout.includes(`--${name}`), `missing --${name}`);
    }
  });
}
