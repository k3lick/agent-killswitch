'use strict';
/**
 * DEMO agent loop — clearly labelled example, not a real agent.
 *
 * Runs a fake "tool call" once a second, checking the kill switch before
 * every step. Stop it any of these ways:
 *
 *   * touch the STOP file:   echo "$(date -u +%FT%TZ)" > STOP
 *   * with the daemon up:    curl -X POST http://127.0.0.1:8734/stop
 *   * from the dashboard:    http://127.0.0.1:8734/  -> STOP button
 *
 * Usage:
 *   node examples/demo_agent.js
 *   KILLSWITCH_URL=http://127.0.0.1:8734/status node examples/demo_agent.js
 */

const { createKillSwitch, KillSwitchStopped } = require('../node');

const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

async function fakeToolCall(step) {
  console.log(`  [demo] tool call #${step}: pretend-work done`);
}

async function main() {
  const ks = createKillSwitch();
  console.log(`[demo] agent started. Kill switch file: ${ks.file}`);
  if (ks.url) console.log(`[demo] also polling: ${ks.url}`);
  console.log('[demo] press the STOP button / create the STOP file to halt me.');
  let step = 0;
  try {
    for (;;) {
      step += 1;
      await ks.guard(fakeToolCall, step);
      await sleep(1000);
    }
  } catch (e) {
    if (e instanceof KillSwitchStopped) {
      console.log(`[demo] HALTED by kill switch: ${e.reason}`);
      process.exit(0);
    }
    throw e;
  }
}

main();
