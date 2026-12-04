'use strict';
/**
 * agent-killswitch daemon (Node) — local control server for the kill switch.
 *
 * Same API as the Python daemon (default http://127.0.0.1:8734):
 *   GET  /          web dashboard
 *   GET  /status    JSON state
 *   POST /stop      write the STOP file (now) + audit event
 *   POST /resume    delete the STOP file + audit event
 *   GET  /audit     JSON audit events, newest first (max 200)
 *   GET  /healthz   {"status":"ok"}
 *
 * Remote mode: KILLSWITCH_REMOTE_URL is polled every
 * KILLSWITCH_POLL_SECONDS; a newer timestamp writes the STOP file with a
 * "remote_stop" audit event. The daemon never auto-resumes.
 *
 * Config via environment (a .env at the repo root is loaded if present,
 * without overriding real env vars): KILLSWITCH_HOST, KILLSWITCH_PORT,
 * KILLSWITCH_STATE_DIR, KILLSWITCH_FILE, KILLSWITCH_REMOTE_URL,
 * KILLSWITCH_POLL_SECONDS, KILLSWITCH_WEB_DIR.
 *
 * No authentication — bind to localhost only (the default).
 * No npm dependencies — Node built-ins only.
 */

const fs = require('fs');
const http = require('http');
const https = require('https');
const os = require('os');
const path = require('path');

const { parseTimestamp, isoformat } = require('./index');

const AUDIT_LIMIT = 200;
const FALLBACK_DASHBOARD =
  '<!DOCTYPE html><html><head><meta charset="utf-8"><title>agent-killswitch</title></head>' +
  '<body><h1>agent-killswitch</h1><p>Dashboard file not found; use the JSON API: ' +
  'GET /status, POST /stop, POST /resume, GET /audit.</p></body></html>';

function redactUrl(url) {
  if (!url) return url;
  return String(url).split('?')[0].split('#')[0];
}

function loadDotenv(file) {
  let lines;
  try {
    lines = fs.readFileSync(file, 'utf8').split(/\r?\n/);
  } catch (e) {
    return;
  }
  for (const raw of lines) {
    const line = raw.trim();
    if (!line || line.startsWith('#') || !line.includes('=')) continue;
    const idx = line.indexOf('=');
    const key = line.slice(0, idx).trim();
    const value = line.slice(idx + 1).trim().replace(/^["']|["']$/g, '');
    if (key && !(key in process.env)) process.env[key] = value;
  }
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
      { headers: { 'User-Agent': 'agent-killswitch-daemon/1.0' }, timeout: timeoutMs },
      (res) => {
        if (res.statusCode < 200 || res.statusCode >= 300) {
          res.resume();
          reject(new Error('HTTP ' + res.statusCode));
          return;
        }
        let body = '';
        res.setEncoding('utf8');
        res.on('data', (c) => {
          body += c;
          if (body.length > 65536) req.destroy(new Error('response too large'));
        });
        res.on('end', () => resolve(body));
      }
    );
    req.on('timeout', () => req.destroy(new Error('timeout')));
    req.on('error', reject);
  });
}

class KillSwitchDaemon {
  constructor(options = {}) {
    const env = options.env || process.env;
    this.startedAt = Date.now() / 1000;
    this.stateDir =
      options.stateDir || env.KILLSWITCH_STATE_DIR || path.join(os.homedir(), '.agent-killswitch');
    fs.mkdirSync(this.stateDir, { recursive: true });
    this.stopFile =
      options.stopFile || env.KILLSWITCH_FILE || path.join(this.stateDir, 'STOP');
    this.auditFile = path.join(this.stateDir, 'audit.jsonl');
    this.webDir =
      options.webDir || env.KILLSWITCH_WEB_DIR || path.join(__dirname, '..', 'web');
    this.remoteUrl =
      options.remoteUrl !== undefined ? options.remoteUrl : env.KILLSWITCH_REMOTE_URL || null;
    const ps =
      options.pollSeconds !== undefined ? options.pollSeconds : env.KILLSWITCH_POLL_SECONDS;
    const parsed = ps === undefined || ps === '' ? 5 : Number(ps);
    this.pollSeconds = Number.isFinite(parsed) ? parsed : 5;
    this._lastRemoteTs = 0;
    this._lastPolledAt = null;
    this._poller = null;
  }

  audit(event, source, detail = '') {
    const entry = { ts: isoformat(Date.now() / 1000), event, source, detail };
    fs.appendFileSync(this.auditFile, JSON.stringify(entry) + '\n', 'utf8');
    return entry;
  }

  readAudit(limit = AUDIT_LIMIT) {
    const events = [];
    try {
      for (const line of fs.readFileSync(this.auditFile, 'utf8').split(/\r?\n/)) {
        const s = line.trim();
        if (!s) continue;
        try {
          events.push(JSON.parse(s));
        } catch (e) {
          /* skip corrupt line */
        }
      }
    } catch (e) {
      /* no audit file yet */
    }
    events.reverse();
    return events.slice(0, limit);
  }

  stoppedAt() {
    if (!fs.existsSync(this.stopFile)) return null;
    let ts = null;
    try {
      ts = parseTimestamp(fs.readFileSync(this.stopFile, 'utf8').slice(0, 4096));
    } catch (e) {
      ts = null;
    }
    if (ts === null) {
      try {
        ts = fs.statSync(this.stopFile).mtimeMs / 1000;
      } catch (e) {
        return null;
      }
    }
    return ts;
  }

  status() {
    const ts = this.stoppedAt();
    return {
      stopped: ts !== null,
      stopped_at: ts ? isoformat(ts) : null,
      stop_file: this.stopFile,
      state_dir: this.stateDir,
      daemon_started_at: isoformat(this.startedAt),
      uptime_seconds: Math.round((Date.now() / 1000 - this.startedAt) * 10) / 10,
      remote: {
        configured: Boolean(this.remoteUrl),
        url: redactUrl(this.remoteUrl),
        poll_seconds: this.pollSeconds,
        last_polled_at: this._lastPolledAt ? isoformat(this._lastPolledAt) : null,
        last_remote_ts: this._lastRemoteTs ? isoformat(this._lastRemoteTs) : null,
      },
    };
  }

  stop(source = 'http', detail = '', when) {
    const ts = when !== undefined ? Number(when) : Date.now() / 1000;
    fs.mkdirSync(path.dirname(this.stopFile), { recursive: true });
    fs.writeFileSync(this.stopFile, isoformat(ts) + '\n', 'utf8');
    this.audit('stop', source, detail);
    return this.status();
  }

  resume(source = 'http', detail = '') {
    try {
      fs.unlinkSync(this.stopFile);
    } catch (e) {
      if (e.code !== 'ENOENT') throw e;
    }
    this.audit('resume', source, detail);
    return this.status();
  }

  async _pollOnce() {
    this._lastPolledAt = Date.now() / 1000;
    let body;
    try {
      body = await fetchText(this.remoteUrl, 5000);
    } catch (e) {
      return; // unreachable remote: keep polling, never auto-resume
    }
    const text = String(body || '').trim();
    let ts = null;
    if (text.toUpperCase() === 'STOP') ts = Date.now() / 1000;
    else ts = parseTimestamp(text);
    if (ts !== null && ts > this._lastRemoteTs) {
      this._lastRemoteTs = ts;
      this.stop('remote', `remote stop via ${redactUrl(this.remoteUrl)}`, ts);
    }
  }

  startPoller() {
    if (this.remoteUrl && !this._poller) {
      this._poller = setInterval(() => {
        this._pollOnce().catch(() => {});
      }, this.pollSeconds * 1000);
      if (this._poller.unref) this._poller.unref();
    }
  }

  shutdown() {
    if (this._poller) clearInterval(this._poller);
    this._poller = null;
  }
}

function createServer(daemon) {
  const d = daemon || new KillSwitchDaemon();
  const server = http.createServer((req, res) => {
    const urlPath = (req.url || '/').split('?')[0];
    const send = (code, body, contentType = 'application/json') => {
      const data = typeof body === 'string' ? body : JSON.stringify(body);
      res.writeHead(code, {
        'Content-Type': contentType,
        'Content-Length': Buffer.byteLength(data),
        'Cache-Control': 'no-store',
      });
      res.end(data);
    };
    const readJsonBody = () =>
      new Promise((resolve) => {
        let raw = '';
        req.on('data', (c) => {
          raw += c;
          if (raw.length > 65536) req.destroy();
        });
        req.on('end', () => {
          try {
            const data = JSON.parse(raw || '{}');
            resolve(data && typeof data === 'object' ? data : {});
          } catch (e) {
            resolve({});
          }
        });
        req.on('error', () => resolve({}));
      });

    (async () => {
      try {
        if (req.method === 'GET' && (urlPath === '/' || urlPath === '/index.html')) {
          let html;
          try {
            html = fs.readFileSync(path.join(d.webDir, 'index.html'), 'utf8');
          } catch (e) {
            html = FALLBACK_DASHBOARD;
          }
          send(200, html, 'text/html; charset=utf-8');
        } else if (req.method === 'GET' && urlPath === '/status') {
          send(200, d.status());
        } else if (req.method === 'GET' && urlPath === '/audit') {
          send(200, { events: d.readAudit() });
        } else if (req.method === 'GET' && urlPath === '/healthz') {
          send(200, { status: 'ok' });
        } else if (req.method === 'POST' && urlPath === '/stop') {
          const body = await readJsonBody();
          const source = String(body.source || 'http').slice(0, 64);
          send(200, d.stop(source, `from ${req.socket.remoteAddress || ''}`));
        } else if (req.method === 'POST' && urlPath === '/resume') {
          const body = await readJsonBody();
          const source = String(body.source || 'http').slice(0, 64);
          send(200, d.resume(source, `from ${req.socket.remoteAddress || ''}`));
        } else {
          send(404, { error: 'not found' });
        }
      } catch (e) {
        send(500, { error: 'internal error' });
      }
    })();
  });
  return { server, daemon: d };
}

function main() {
  loadDotenv(path.join(__dirname, '..', '.env'));
  const host = process.env.KILLSWITCH_HOST || '127.0.0.1';
  const port = Number(process.env.KILLSWITCH_PORT || 8734) || 8734;
  const { server, daemon } = createServer();
  daemon.audit('daemon_start', 'daemon', `listening on ${host}:${port}`);
  daemon.startPoller();
  server.listen(port, host, () => {
    console.log(`agent-killswitch daemon on http://${host}:${port} (state: ${daemon.stateDir})`);
  });
  const bye = () => {
    daemon.shutdown();
    server.close(() => process.exit(0));
  };
  process.on('SIGINT', bye);
  process.on('SIGTERM', bye);
}

if (require.main === module) main();

module.exports = { KillSwitchDaemon, createServer, main };
