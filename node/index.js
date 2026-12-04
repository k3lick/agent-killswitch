'use strict';
/**
 * agent-killswitch (Node) — a kill switch for AI agents.
 *
 * Same API and semantics as the Python package:
 *
 *   const { createKillSwitch, KillSwitchStopped } = require('agent-killswitch');
 *   const ks = createKillSwitch();
 *   await ks.check();            // throws KillSwitchStopped when stopped
 *   await ks.guard(toolFn, arg); // check -> run -> check
 *   const st = await ks.status();
 *
 * Stop signals, checked in order: KILLSWITCH_STOP env var, STOP file
 * (KILLSWITCH_FILE, default ./STOP), HTTP endpoint (KILLSWITCH_URL).
 * A stop timestamped at or before this instance's start is stale and
 * ignored. The library never swallows the stop signal and never
 * auto-resumes; clearing a stop is an explicit external act.
 *
 * Fail mode for HTTP errors (when KILLSWITCH_URL is configured):
 * KILLSWITCH_FAIL_MODE=closed (default: unreachable URL = stopped) or
 * =open (unreachable URL = keep running).
 *
 * No npm dependencies — Node built-ins only.
 */

const fs = require('fs');
const http = require('http');
const https = require('https');

const TRUTHY = new Set(['1', 'true', 'yes', 'on']);

class KillSwitchStopped extends Error {
  constructor(reason, source, stoppedAt) {
    super(reason);
    this.name = 'KillSwitchStopped';
    this.reason = reason;
    this.source = source || null;
    this.stoppedAt = stoppedAt || null;
  }
}

/** Parse ISO-8601 or epoch-seconds text -> epoch seconds (float), or null. */
function parseTimestamp(text) {
  if (text === null || text === undefined) return null;
  const s = String(text).trim();
  if (!s) return null;
  const num = Number(s);
  if (!Number.isNaN(num) && /^[-+]?[0-9]*\.?[0-9]+$/.test(s)) return num;
  const ms = Date.parse(s);
  if (Number.isNaN(ms)) return null;
  return ms / 1000;
}

function isoformat(epochSeconds) {
  // Keep millisecond precision: truncating to whole seconds could make a
  // fresh stop look up to 1s old and be wrongly ignored as stale.
  return new Date(epochSeconds * 1000).toISOString();
}

function redactUrl(url) {
  if (!url) return url;
  return String(url).split('?')[0].split('#')[0];
}

function fetchText(url, timeoutMs) {
  return new Promise((resolve, reject) => {
    let u;
    try {
      u = new URL(url);
    } catch (e) {
      reject(e);
      return;
    }
    const lib = u.protocol === 'https:' ? https : http;
    const req = lib.get(
      u,
      { headers: { 'User-Agent': 'agent-killswitch/1.0' }, timeout: timeoutMs },
      (res) => {
        if (res.statusCode < 200 || res.statusCode >= 300) {
          res.resume();
          reject(new Error('HTTP ' + res.statusCode));
          return;
        }
        let body = '';
        res.setEncoding('utf8');
        res.on('data', (chunk) => {
          body += chunk;
          if (body.length > 65536) req.destroy(new Error('response too large'));
        });
        res.on('end', () => resolve(body));
      }
    );
    req.on('timeout', () => req.destroy(new Error('timeout')));
    req.on('error', reject);
  });
}

class KillSwitch {
  constructor(options = {}) {
    const env = options.env || process.env;
    this._env = env;
    this.startedAt =
      options.startedAt !== undefined ? Number(options.startedAt) : Date.now() / 1000;
    this.file = options.file !== undefined ? options.file : env.KILLSWITCH_FILE || 'STOP';
    this.url = options.url !== undefined ? options.url : env.KILLSWITCH_URL || null;
    const ps =
      options.pollSeconds !== undefined ? options.pollSeconds : env.KILLSWITCH_POLL_SECONDS;
    const parsed = ps === undefined || ps === '' ? 5 : Number(ps);
    this.pollSeconds = Number.isFinite(parsed) ? parsed : 5;
    const fm = String(
      options.failMode !== undefined ? options.failMode : env.KILLSWITCH_FAIL_MODE || 'closed'
    ).toLowerCase();
    this.failMode = fm === 'open' || fm === 'closed' ? fm : 'closed';
    this.httpTimeoutMs = options.httpTimeoutMs !== undefined ? Number(options.httpTimeoutMs) : 5000;
    this._httpCache = { fetchedAt: 0, hasResult: false, result: null };
  }

  _checkEnv() {
    const val = this._env.KILLSWITCH_STOP;
    if (val !== undefined && TRUTHY.has(String(val).trim().toLowerCase())) {
      return {
        source: 'env',
        stoppedAt: null,
        reason: 'KILLSWITCH_STOP environment variable is set',
      };
    }
    return null;
  }

  _checkFile() {
    const path = this.file;
    if (!path || !fs.existsSync(path)) return null;
    let ts = null;
    try {
      ts = parseTimestamp(fs.readFileSync(path, 'utf8').slice(0, 4096));
    } catch (e) {
      ts = null;
    }
    if (ts === null) {
      try {
        ts = fs.statSync(path).mtimeMs / 1000;
      } catch (e) {
        return null;
      }
    }
    if (ts >= this.startedAt) {
      return {
        source: 'file',
        stoppedAt: isoformat(ts),
        reason: `STOP file ${path} (issued ${isoformat(ts)})`,
      };
    }
    return null; // stale stop: issued before this process started
  }

  async _checkHttp() {
    if (!this.url) return null;
    const now = Date.now() / 1000;
    if (this._httpCache.hasResult && now - this._httpCache.fetchedAt < this.pollSeconds) {
      return this._httpCache.result;
    }
    const result = await this._fetchHttp();
    this._httpCache = { fetchedAt: now, hasResult: true, result };
    return result;
  }

  async _fetchHttp() {
    let body;
    try {
      body = await fetchText(this.url, this.httpTimeoutMs);
    } catch (e) {
      if (this.failMode === 'closed') {
        return {
          source: 'http',
          stoppedAt: null,
          reason: `kill switch URL ${redactUrl(this.url)} unreachable (${e.name || 'Error'}) — fail-closed`,
        };
      }
      return null; // fail-open
    }
    return this._interpretHttpBody(body);
  }

  _interpretHttpBody(body) {
    const text = String(body || '').trim();
    if (!text) return null;
    if (text.startsWith('{')) {
      let data = null;
      try {
        data = JSON.parse(text);
      } catch (e) {
        data = null;
      }
      if (data && typeof data === 'object' && 'stopped' in data) {
        if (!data.stopped) return null;
        const ts = parseTimestamp(data.stopped_at);
        if (ts === null || ts >= this.startedAt) {
          return {
            source: 'http',
            stoppedAt: ts ? isoformat(ts) : null,
            reason: `remote stop via ${redactUrl(this.url)}`,
          };
        }
        return null; // stale
      }
    }
    if (text.toUpperCase() === 'STOP') {
      return {
        source: 'http',
        stoppedAt: null,
        reason: `remote STOP via ${redactUrl(this.url)}`,
      };
    }
    const ts = parseTimestamp(text);
    if (ts !== null && ts >= this.startedAt) {
      return {
        source: 'http',
        stoppedAt: isoformat(ts),
        reason: `remote stop via ${redactUrl(this.url)} (issued ${isoformat(ts)})`,
      };
    }
    return null;
  }

  /** Return a status object. Never throws. */
  async status() {
    const stop = this._checkEnv() || this._checkFile() || (await this._checkHttp());
    const base = {
      startedAt: isoformat(this.startedAt),
      checkedAt: isoformat(Date.now() / 1000),
      file: this.file,
      url: redactUrl(this.url),
      failMode: this.failMode,
    };
    if (stop) {
      return { ...base, stopped: true, source: stop.source, stoppedAt: stop.stoppedAt, reason: stop.reason };
    }
    return { ...base, stopped: false, source: null, stoppedAt: null, reason: null };
  }

  /** Throw KillSwitchStopped if a fresh stop signal exists; else return true. */
  async check() {
    const st = await this.status();
    if (st.stopped) throw new KillSwitchStopped(st.reason, st.source, st.stoppedAt);
    return true;
  }

  /**
   * Run fn(...args) with check() before and after. Works for sync and
   * async functions. If stopped before, fn never runs. If a stop lands
   * while fn runs, the after-check throws and the result is discarded.
   */
  async guard(fn, ...args) {
    await this.check();
    const result = await fn(...args);
    await this.check();
    return result;
  }

  /** Decorator-style wrapper: returns a guarded async function. */
  wrap(fn) {
    const self = this;
    return async function wrapped(...args) {
      return self.guard(fn, ...args);
    };
  }
}

function createKillSwitch(options) {
  return new KillSwitch(options);
}

// Default instance, created at require time (startedAt = require time).
const defaultInstance = new KillSwitch();

module.exports = {
  KillSwitch,
  KillSwitchStopped,
  createKillSwitch,
  parseTimestamp,
  isoformat,
  check: () => defaultInstance.check(),
  guard: (fn, ...args) => defaultInstance.guard(fn, ...args),
  status: () => defaultInstance.status(),
  defaultInstance,
};
