'use strict';
/**
 * Tests for the Node side of agent-killswitch (library + daemon).
 * Run:  node tests/test_node.js   (exit code 0 = all passed)
 */

const assert = require('assert');
const fs = require('fs');
const http = require('http');
const os = require('os');
const path = require('path');

const { createKillSwitch, KillSwitchStopped, isoformat } = require('../node');
const { createServer, KillSwitchDaemon } = require('../node/daemon');

let passed = 0;
let failed = 0;
const failures = [];

async function test(name, fn) {
  try {
    await fn();
    passed += 1;
    console.log(`ok - ${name}`);
  } catch (e) {
    failed += 1;
    failures.push(`${name}: ${e.message}`);
    console.log(`FAIL - ${name}: ${e.message}`);
  }
}

function tmpStopFile() {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'ks-test-'));
  return path.join(dir, 'STOP');
}

function writeStop(file, when) {
  fs.writeFileSync(file, (when || isoformat(Date.now() / 1000)) + '\n', 'utf8');
}

function startStub(body) {
  return new Promise((resolve) => {
    const server = http.createServer((req, res) => {
      res.writeHead(200, { 'Content-Type': 'text/plain' });
      res.end(typeof body === 'function' ? body() : body);
    });
    server.listen(0, '127.0.0.1', () => {
      resolve({ server, url: `http://127.0.0.1:${server.address().port}/STOP` });
    });
  });
}

async function main() {
  await test('stop file halts a loop within one iteration', async () => {
    const file = tmpStopFile();
    const ks = createKillSwitch({ file, env: {} });
    const steps = [];
    let threw = false;
    try {
      for (let i = 0; i < 100; i += 1) {
        await ks.check();
        steps.push(i);
        if (i === 2) writeStop(file);
      }
    } catch (e) {
      threw = e instanceof KillSwitchStopped;
    }
    assert.strictEqual(threw, true);
    assert.deepStrictEqual(steps, [0, 1, 2]);
  });

  await test('resume (deleting the STOP file) clears the stop', async () => {
    const file = tmpStopFile();
    const ks = createKillSwitch({ file, env: {} });
    writeStop(file);
    await assert.rejects(() => ks.check(), KillSwitchStopped);
    fs.unlinkSync(file);
    assert.strictEqual(await ks.check(), true);
  });

  await test('stale stop ignored', async () => {
    const file = tmpStopFile();
    const ks = createKillSwitch({ file, env: {} });
    writeStop(file, isoformat(Date.now() / 1000 - 3600));
    assert.strictEqual(await ks.check(), true);
  });

  await test('env var stop', async () => {
    const ks = createKillSwitch({ file: tmpStopFile(), env: { KILLSWITCH_STOP: '1' } });
    await assert.rejects(() => ks.check(), KillSwitchStopped);
    const st = await ks.status();
    assert.strictEqual(st.source, 'env');
  });

  await test('guard() blocks a wrapped call after stop', async () => {
    const file = tmpStopFile();
    const ks = createKillSwitch({ file, env: {} });
    const calls = [];
    const tool = async (x) => {
      calls.push(x);
      return x * 2;
    };
    assert.strictEqual(await ks.guard(tool, 21), 42);
    writeStop(file);
    await assert.rejects(() => ks.guard(tool, 99), KillSwitchStopped);
    assert.deepStrictEqual(calls, [21]);
  });

  await test('guard() after-check throws when stop lands during the call', async () => {
    const file = tmpStopFile();
    const ks = createKillSwitch({ file, env: {} });
    const tool = async () => {
      writeStop(file);
      return 'done';
    };
    await assert.rejects(() => ks.guard(tool), KillSwitchStopped);
  });

  await test('HTTP stop works (plain timestamp)', async () => {
    // Dynamic body: timestamp generated per request, after ks exists.
    const { server, url } = await startStub(() => isoformat(Date.now() / 1000));
    try {
      const ks = createKillSwitch({ file: tmpStopFile(), url, pollSeconds: 0, env: {} });
      await assert.rejects(() => ks.check(), KillSwitchStopped);
    } finally {
      server.close();
    }
  });

  await test('HTTP stale timestamp ignored', async () => {
    const { server, url } = await startStub(isoformat(Date.now() / 1000 - 3600));
    try {
      const ks = createKillSwitch({ file: tmpStopFile(), url, pollSeconds: 0, env: {} });
      assert.strictEqual(await ks.check(), true);
    } finally {
      server.close();
    }
  });

  await test('HTTP fail-closed by default, fail-open when configured', async () => {
    const closed = createKillSwitch({
      file: tmpStopFile(),
      url: 'http://127.0.0.1:1/STOP',
      pollSeconds: 0,
      env: {},
    });
    await assert.rejects(() => closed.check(), KillSwitchStopped);
    const open = createKillSwitch({
      file: tmpStopFile(),
      url: 'http://127.0.0.1:1/STOP',
      pollSeconds: 0,
      failMode: 'open',
      env: {},
    });
    assert.strictEqual(await open.check(), true);
  });

  await test('Node daemon: stop/resume/status/audit + dashboard', async () => {
    const stateDir = fs.mkdtempSync(path.join(os.tmpdir(), 'ks-daemon-'));
    const daemon = new KillSwitchDaemon({ stateDir, env: {} });
    const { server } = createServer(daemon);
    await new Promise((r) => server.listen(0, '127.0.0.1', r));
    const base = `http://127.0.0.1:${server.address().port}`;
    try {
      const post = async (p, body) => {
        const res = await fetch(base + p, {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify(body || {}),
        });
        return res.json();
      };
      let st = await (await fetch(base + '/status')).json();
      assert.strictEqual(st.stopped, false);

      st = await post('/stop', { source: 'test' });
      assert.strictEqual(st.stopped, true);
      assert.strictEqual(fs.existsSync(daemon.stopFile), true);

      st = await post('/resume', { source: 'test' });
      assert.strictEqual(st.stopped, false);
      assert.strictEqual(fs.existsSync(daemon.stopFile), false);

      const audit = await (await fetch(base + '/audit')).json();
      const kinds = audit.events.map((e) => e.event);
      assert.ok(kinds.includes('stop'), 'audit has stop');
      assert.ok(kinds.includes('resume'), 'audit has resume');
      assert.strictEqual(audit.events[0].event, 'resume'); // newest first

      const html = await (await fetch(base + '/')).text();
      assert.ok(html.includes('agent-killswitch'), 'dashboard served');
      assert.ok(html.includes('btn-stop'), 'dashboard has stop button');

      // Library watching the daemon STOP file halts after POST /stop.
      const ks = createKillSwitch({ file: daemon.stopFile, env: {} });
      assert.strictEqual(await ks.check(), true);
      await post('/stop', {});
      await assert.rejects(() => ks.check(), KillSwitchStopped);
    } finally {
      daemon.shutdown();
      server.close();
    }
  });

  console.log(`\n${passed} passed, ${failed} failed`);
  if (failed) {
    console.log('Failures:\n' + failures.join('\n'));
    process.exit(1);
  }
}

main().catch((e) => {
  console.error(e);
  process.exit(1);
});
