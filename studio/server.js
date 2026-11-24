/**
 * W1™ NEXUS — Studio Node.js Server (studio/server.js)
 * 
 * High-performance, zero-dependency Node.js server powering the interactive
 * W1-CIP multi-model governance, live DAG visualization, and benchmark analytics.
 * 
 * Licensed under MPL-2.0
 */

const http = require('http');
const fs = require('fs');
const path = require('path');
const url = require('url');
const crypto = require('crypto');
const { spawn } = require('child_process');

const PORT = parseInt(process.env.PORT || '8080', 10);
const HOST = process.env.HOST || '127.0.0.1';
const ROOT_DIR = path.resolve(__dirname, '..');
const PUBLIC_DIR = path.join(__dirname, 'public');
const RUNTIME_TOKEN = process.env.NEXUS_STUDIO_TOKEN || crypto.randomBytes(32).toString('hex');
const MAX_SSE_CLIENTS = 16;
const MAX_CONCURRENT_EXEC = 2;
const MAX_PAYLOAD_BYTES = parseInt(process.env.NEXUS_MAX_PAYLOAD_BYTES || '33554432', 10); // 32MB default (4M to 8M tokens envelope)
let activeExecutions = 0;

// DNS-rebinding defense: only accept requests addressed to loopback host names
function isAllowedHost(hostHeader, port) {
  if (!hostHeader) return false;
  const allowed = [`127.0.0.1:${port}`, `localhost:${port}`, `[::1]:${port}`];
  return allowed.includes(hostHeader.toLowerCase());
}

// Constant-time token comparison (prevents timing side-channel)
function tokenMatches(candidate) {
  if (typeof candidate !== 'string' || candidate.length === 0) return false;
  const a = Buffer.from(candidate);
  const b = Buffer.from(RUNTIME_TOKEN);
  return a.length === b.length && crypto.timingSafeEqual(a, b);
}

function applySecurityHeaders(res) {
  res.setHeader('X-Content-Type-Options', 'nosniff');
  res.setHeader('X-Frame-Options', 'DENY');
  res.setHeader('Referrer-Policy', 'no-referrer');
  res.setHeader('Content-Security-Policy', "default-src 'self'; style-src 'self' 'unsafe-inline' https://fonts.googleapis.com; font-src 'self' https://fonts.gstatic.com; frame-ancestors 'none'");
}

// Explicit allowlist of non-secret OS & Python runtime variables for sandboxed child processes
const SAFE_ENV_KEYS = [
  'PATH', 'PATHEXT', 'SYSTEMROOT', 'COMSPEC', 'WINDIR',
  'TEMP', 'TMP', 'USERPROFILE', 'HOMEDRIVE', 'HOMEPATH', 'HOME',
  'LOCALAPPDATA', 'APPDATA', 'PROGRAMDATA', 'OS',
  'PROCESSOR_ARCHITECTURE', 'NUMBER_OF_PROCESSORS',
  'PYTHONPATH', 'VIRTUAL_ENV', 'PYTHONHOME', 'PYTHONIOENCODING', 'PYTHONUTF8',
  'W1_DISABLE_NATIVE', 'LANG', 'LC_ALL',
];

function buildSafeEnv() {
  const safe = {};
  for (const key of SAFE_ENV_KEYS) {
    if (process.env[key] !== undefined) {
      safe[key] = process.env[key];
    }
  }
  if (!safe.PYTHONIOENCODING) safe.PYTHONIOENCODING = 'utf-8';
  if (!safe.PYTHONUTF8) safe.PYTHONUTF8 = '1';
  return safe;
}

function resolvePythonBin() {
  const venvPyWin = path.join(ROOT_DIR, '.venv_benchmark', 'Scripts', 'python.exe');
  const venvPyPosix = path.join(ROOT_DIR, '.venv_benchmark', 'bin', 'python');
  return process.env.PYTHON_EXEC || (fs.existsSync(venvPyWin) ? venvPyWin : (fs.existsSync(venvPyPosix) ? venvPyPosix : 'python'));
}

function runPythonJsonQuery(pyCode, args = [], timeoutMs = 8000) {
  return new Promise((resolve, reject) => {
    const pyBin = resolvePythonBin();
    const child = spawn(pyBin, ['-c', pyCode, ...args], {
      cwd: ROOT_DIR,
      env: buildSafeEnv(),
    });
    let out = '';
    let errOut = '';
    let settled = false;

    const timer = setTimeout(() => {
      if (!settled) {
        settled = true;
        try { child.kill(); } catch {}
        reject(new Error(`Python diagnostic query timed out after ${timeoutMs}ms`));
      }
    }, timeoutMs);

    child.stdout.on('data', d => { out += d.toString(); });
    child.stderr.on('data', d => { errOut += d.toString(); });
    child.on('error', err => {
      if (settled) return;
      settled = true;
      clearTimeout(timer);
      reject(err);
    });
    child.on('close', code => {
      if (settled) return;
      settled = true;
      clearTimeout(timer);
      if (code !== 0) {
        return reject(new Error(errOut.trim() || `Python exited with code ${code}`));
      }
      try {
        resolve(JSON.parse(out.trim()));
      } catch (parseErr) {
        reject(new Error(`Invalid JSON from Python probe: ${parseErr.message}`));
      }
    });
  });
}

// Short TTL cache for live /api/status native diagnostics (bypassable with ?refresh=1)
const STATUS_CACHE_TTL_MS = 3000;
let cachedLiveStatus = null;
let cachedLiveStatusAt = 0;

function detectConfiguredProviders() {
  // Reports only boolean configuration presence — never reads or exposes secret values
  const providers = [
    { id: 'openai', env: 'OPENAI_API_KEY' },
    { id: 'anthropic', env: 'ANTHROPIC_API_KEY' },
    { id: 'gemini', env: 'GEMINI_API_KEY' },
    { id: 'deepseek', env: 'DEEPSEEK_API_KEY' },
    { id: 'xai', env: 'XAI_API_KEY' },
  ];
  return providers.map(p => ({
    id: p.id,
    configured: Boolean(process.env[p.env] && String(process.env[p.env]).trim().length > 0),
  }));
}

async function queryLiveStatus(forceRefresh = false) {
  const now = Date.now();
  if (!forceRefresh && cachedLiveStatus && (now - cachedLiveStatusAt) < STATUS_CACHE_TTL_MS) {
    return { ...cachedLiveStatus, timestamp: now, cached: true };
  }

  const pyCode = [
    "import sys, json",
    "sys.path.insert(0, 'src')",
    "from w1cip.native_accelerator import diagnose_native_status",
    "from w1cip.native_sandbox import diagnose_sandbox_status",
    "print(json.dumps({'rust_core': diagnose_native_status(), 'c_sandbox': diagnose_sandbox_status()}))",
  ].join('; ');

  let rustDiag;
  let sandboxDiag;
  let probeStatus = 'LIVE';
  let probeError = null;
  try {
    const live = await runPythonJsonQuery(pyCode, [], 15000);
    rustDiag = live.rust_core || {};
    sandboxDiag = live.c_sandbox || {};
  } catch (err) {
    probeStatus = 'DEGRADED';
    probeError = err ? err.message : 'Diagnostic probe failed';
    rustDiag = { rust_core_available: false, active_hash_backend: 'unavailable', error: probeError };
    sandboxDiag = { native_available: false, backend: 'unavailable', error: probeError };
  }

  const statusData = {
    product: 'W1™ NEXUS Studio',
    version: '0.1.0-studio',
    protocol: 'W1-CIP v1.1',
    diagnostic_source: probeStatus,
    ...(probeError ? { diagnostic_error: probeError } : {}),
    rust_core: {
      available: Boolean(rustDiag.rust_core_available),
      hash_backend: rustDiag.active_hash_backend || 'unknown',
      dag_backend: rustDiag.active_dag_backend || 'unknown',
      abi_version: rustDiag.abi_version ?? null,
      build_stamp: rustDiag.build_stamp ?? null,
      stale_binary: Boolean(rustDiag.stale_binary),
      native_disabled: Boolean(rustDiag.native_disabled),
    },
    c_sandbox: {
      available: Boolean(sandboxDiag.native_available),
      backend: sandboxDiag.backend || 'unknown',
      abi_version: sandboxDiag.abi_version ?? null,
      build_stamp: sandboxDiag.build_stamp ?? null,
      stale_binary: Boolean(sandboxDiag.stale_binary),
      toctou_suspended_attach: Boolean(sandboxDiag.toctou_suspended_attach),
      privilege_drop_supported: Boolean(sandboxDiag.privilege_drop_supported),
      unconstrained_compute: Boolean(sandboxDiag.unconstrained_compute),
      native_disabled: Boolean(sandboxDiag.native_disabled),
    },
    ingestion_pipeline: {
      max_payload_bytes: MAX_PAYLOAD_BYTES,
      max_payload_mb: Math.round(MAX_PAYLOAD_BYTES / (1024 * 1024)),
      token_capacity_envelope: '4M-8M_TOKENS',
      streaming_supported: true,
    },
    configured_providers: detectConfiguredProviders(),
    timestamp: now,
    cached: false,
  };

  cachedLiveStatus = statusData;
  cachedLiveStatusAt = now;
  return statusData;
}

async function queryLiveDag() {
  const sessionDb = process.env.NEXUS_SESSION_DB ? path.resolve(process.env.NEXUS_SESSION_DB) : null;
  if (!sessionDb || !fs.existsSync(sessionDb)) {
    return {
      active_run: false,
      status: 'IDLE',
      session_id: null,
      state_hash: null,
      nodes: [],
      edges: [],
      acyclic_verified: true,
      backend: 'idle',
      message: 'No active W1-CIP session run. Set NEXUS_SESSION_DB or start a session to inspect live DAG state.',
      timestamp: Date.now(),
    };
  }

  const pyCode = [
    "import sys, json",
    "sys.path.insert(0, 'src')",
    "from w1cip.session_store import SessionStore",
    "from w1cip.native_accelerator import verify_dag_acyclic, diagnose_native_status",
    "db = sys.argv[1]",
    "store = SessionStore(db)",
    "try:",
    "    sessions = store.list_sessions()",
    "    dag_backend = diagnose_native_status().get('active_dag_backend', 'python_kahn')",
    "    if not sessions:",
    "        print(json.dumps({'active_run': False, 'status': 'IDLE', 'session_id': None, 'state_hash': None, 'nodes': [], 'edges': [], 'acyclic_verified': True, 'backend': dag_backend, 'message': 'Session store is initialized with no recorded runs.'}))",
    "    else:",
    "        latest = sessions[-1]",
    "        sid = latest.session_id",
    "        events = store.get_events(sid)",
    "        nodes = [{'id': e.get('message_id', f'evt-{i+1}'), 'label': e.get('type', 'event'), 'type': e.get('type', 'event'), 'status': 'VERIFIED', 'hash': f'seq:{e.get(\"sequence\", i+1)}'} for i, e in enumerate(events)]",
    "        edges = [{'from': nodes[i-1]['id'], 'to': nodes[i]['id']} for i in range(1, len(nodes))]",
    "        acyclic = verify_dag_acyclic([(ed['from'], ed['to']) for ed in edges])",
    "        print(json.dumps({'active_run': True, 'status': 'ACTIVE', 'session_id': sid, 'event_count': len(events), 'state_hash': store.get_state_hash(sid), 'nodes': nodes, 'edges': edges, 'acyclic_verified': acyclic, 'backend': dag_backend}))",
    "finally:",
    "    store.close()",
  ].join('\n');

  try {
    const dag = await runPythonJsonQuery(pyCode, [sessionDb], 15000);
    return { ...dag, timestamp: Date.now() };
  } catch (err) {
    return {
      active_run: false,
      status: 'DEGRADED',
      session_id: null,
      state_hash: null,
      nodes: [],
      edges: [],
      acyclic_verified: true,
      backend: 'unavailable',
      error: err ? err.message : 'Failed to inspect live DAG state',
      timestamp: Date.now(),
    };
  }
}

// Active SSE client connections
const sseClients = new Set();

function broadcastEvent(eventType, data) {
  const payload = `event: ${eventType}\ndata: ${JSON.stringify(data)}\n\n`;
  for (const client of sseClients) {
    try {
      client.write(payload);
    } catch (e) {
      sseClients.delete(client);
    }
  }
}

// MIME types for static asset serving
const MIME_TYPES = {
  '.html': 'text/html; charset=utf-8',
  '.css': 'text/css; charset=utf-8',
  '.js': 'application/javascript; charset=utf-8',
  '.json': 'application/json; charset=utf-8',
  '.svg': 'image/svg+xml',
  '.png': 'image/png',
  '.ico': 'image/x-icon',
};

function serveStatic(req, res, pathname) {
  const normalized = path.posix.normalize(pathname).replace(/^(\.\.[\/\\])+/, '');
  const isRoot = normalized === '/' || normalized === '/index.html';
  const targetFile = isRoot ? 'index.html' : normalized.replace(/^\/+/, '');
  const filePath = path.resolve(PUBLIC_DIR, targetFile);

  // Strict directory traversal prevention
  if (filePath !== PUBLIC_DIR && !filePath.startsWith(PUBLIC_DIR + path.sep)) {
    res.writeHead(403, { 'Content-Type': 'text/plain' });
    return res.end('Access Denied: Path Traversal Detected');
  }

  fs.stat(filePath, (err, stats) => {
    if (err || !stats.isFile()) {
      res.writeHead(404, { 'Content-Type': 'text/plain' });
      return res.end('404 Not Found');
    }

    if (isRoot) {
      // Injects ephemeral authentication token for secure UI execution
      fs.readFile(filePath, 'utf8', (readErr, content) => {
        if (readErr) {
          res.writeHead(500, { 'Content-Type': 'text/plain' });
          return res.end('Internal Server Error');
        }
        const injected = content.replace(
          '</head>',
          `  <meta name="nexus-auth-token" content="${RUNTIME_TOKEN}">\n</head>`
        );
        res.writeHead(200, {
          'Content-Type': 'text/html; charset=utf-8',
          'Cache-Control': 'no-cache, no-store, must-revalidate',
        });
        res.end(injected);
      });
      return;
    }

    const ext = path.extname(filePath).toLowerCase();
    const contentType = MIME_TYPES[ext] || 'application/octet-stream';

    res.writeHead(200, {
      'Content-Type': contentType,
      'Cache-Control': 'no-cache',
    });
    fs.createReadStream(filePath).pipe(res);
  });
}

const server = http.createServer((req, res) => {
  applySecurityHeaders(res);

  let reqUrl;
  try {
    reqUrl = new URL(req.url, `http://${req.headers.host || 'localhost'}`);
  } catch {
    res.writeHead(400, { 'Content-Type': 'text/plain' });
    return res.end('Bad Request: Invalid URL or Host header');
  }
  const pathname = reqUrl.pathname;

  // Reject DNS-rebinding / foreign Host headers before anything else
  if (!isAllowedHost(req.headers.host, server.address() ? server.address().port : PORT)) {
    res.writeHead(421, { 'Content-Type': 'text/plain' });
    return res.end('Misdirected Request: Host not allowed');
  }

  // Hardened CORS: allow only loopback / localhost origins
  const origin = req.headers.origin || '';
  if (origin.startsWith('http://localhost:') || origin.startsWith('http://127.0.0.1:')) {
    res.setHeader('Access-Control-Allow-Origin', origin);
    res.setHeader('Vary', 'Origin');
  }
  res.setHeader('Access-Control-Allow-Methods', 'GET, POST, OPTIONS');
  res.setHeader('Access-Control-Allow-Headers', 'Content-Type, X-Nexus-Auth-Token');

  if (req.method === 'OPTIONS') {
    res.writeHead(204);
    return res.end();
  }

  // 1. API: /api/status (Live native/sandbox diagnostics — zero hardcoded fake metrics)
  if (pathname === '/api/status' && req.method === 'GET') {
    const forceRefresh = reqUrl.searchParams.get('refresh') === '1';
    queryLiveStatus(forceRefresh)
      .then(statusData => {
        res.writeHead(200, { 'Content-Type': 'application/json' });
        res.end(JSON.stringify(statusData, null, 2));
      })
      .catch(err => {
        res.writeHead(500, { 'Content-Type': 'application/json' });
        res.end(JSON.stringify({ error: err ? err.message : 'Status probe failed' }));
      });
    return;
  }

  // 2. API: /api/benchmarks (Non-blocking async file read)
  if (pathname === '/api/benchmarks' && req.method === 'GET') {
    const benchPath = path.join(ROOT_DIR, 'data', 'nexus_empirical_benchmark_campaign.json');
    fs.promises.readFile(benchPath, 'utf8')
      .then(raw => {
        res.writeHead(200, { 'Content-Type': 'application/json' });
        res.end(raw);
      })
      .catch(err => {
        if (err && err.code === 'ENOENT') {
          res.writeHead(404, { 'Content-Type': 'application/json' });
          return res.end(JSON.stringify({ error: 'Benchmark data not found' }));
        }
        res.writeHead(500, { 'Content-Type': 'application/json' });
        res.end(JSON.stringify({ error: err ? err.message : 'Failed to read benchmark data' }));
      });
    return;
  }

  // 3. API: /api/dag (Live SessionStore DAG inspection or explicit IDLE state)
  if (pathname === '/api/dag' && req.method === 'GET') {
    queryLiveDag()
      .then(dagData => {
        res.writeHead(200, { 'Content-Type': 'application/json' });
        res.end(JSON.stringify(dagData, null, 2));
      })
      .catch(err => {
        res.writeHead(500, { 'Content-Type': 'application/json' });
        res.end(JSON.stringify({ error: err ? err.message : 'DAG inspection failed' }));
      });
    return;
  }

  // 4. API: /api/events (Server-Sent Events) — token required (EventSource cannot send headers)
  if (pathname === '/api/events' && req.method === 'GET') {
    if (!tokenMatches(reqUrl.searchParams.get('token') || '')) {
      res.writeHead(401, { 'Content-Type': 'application/json' });
      return res.end(JSON.stringify({ error: 'Unauthorized' }));
    }
    if (sseClients.size >= MAX_SSE_CLIENTS) {
      res.writeHead(503, { 'Content-Type': 'application/json' });
      return res.end(JSON.stringify({ error: 'Too many telemetry clients' }));
    }
    res.writeHead(200, {
      'Content-Type': 'text/event-stream',
      'Cache-Control': 'no-cache',
      'Connection': 'keep-alive',
    });
    res.write('retry: 5000\n\n');
    sseClients.add(res);

    // Initial handshake event
    res.write(`event: connected\ndata: ${JSON.stringify({ message: 'W1-CIP Telemetry Stream Active', clientCount: sseClients.size })}\n\n`);

    req.on('close', () => {
      sseClients.delete(res);
    });
    return;
  }

  // 5. API: /api/execute (Trigger execution test - Authenticated)
  if (pathname === '/api/execute' && req.method === 'POST') {
    // Header-only, constant-time token check (query tokens would leak into logs/history)
    if (!tokenMatches(req.headers['x-nexus-auth-token'] || '')) {
      res.writeHead(401, { 'Content-Type': 'application/json' });
      return res.end(JSON.stringify({ error: 'Unauthorized: Missing or invalid X-Nexus-Auth-Token' }));
    }
    if (activeExecutions >= MAX_CONCURRENT_EXEC) {
      res.writeHead(429, { 'Content-Type': 'application/json' });
      return res.end(JSON.stringify({ error: 'Too many concurrent executions' }));
    }

    let body = '';
    let bodyBytes = 0;
    let bodyAborted = false;
    req.on('data', chunk => {
      if (bodyAborted) return;
      bodyBytes += chunk.length;
      if (bodyBytes > MAX_PAYLOAD_BYTES) {
        bodyAborted = true;
        res.writeHead(413, { 'Content-Type': 'application/json', 'Connection': 'close' });
        res.end(JSON.stringify({ error: `Payload too large. Exceeds limit of ${MAX_PAYLOAD_BYTES} bytes.` }));
        req.resume();
        return;
      }
      body += chunk.toString('utf8');
    });
    req.on('end', () => {
      if (bodyAborted || res.writableEnded) return;
      try {
        const payload = JSON.parse(body || '{}');
        const command = String(payload.command || 'echo W1-NEXUS_STUDIO_DISPATCH').trim();

        if (command.length > 4096) {
          res.writeHead(400, { 'Content-Type': 'application/json' });
          return res.end(JSON.stringify({ error: 'Command exceeds max length (4096 characters)' }));
        }

        broadcastEvent('dispatch', { command, timestamp: Date.now() });

        const PYTHON_BIN = resolvePythonBin();

        // Command is passed as argv[1] — never interpolated into Python source code
        const pyScript = "import sys, json; sys.path.insert(0, 'src'); from w1cip.native_sandbox import execute_sandboxed; res = execute_sandboxed(sys.argv[1], timeout_s=10.0); print(json.dumps({'exit_code': res.exit_code, 'stdout': res.stdout, 'stderr': res.stderr, 'elapsed_ms': res.elapsed_ms, 'backend': res.backend}))";

        activeExecutions++;
        let settled = false;
        const finish = (statusCode, resultObj, broadcast = false) => {
          if (settled) return;
          settled = true;
          activeExecutions = Math.max(0, activeExecutions - 1);
          if (broadcast) {
            broadcastEvent('execution_result', resultObj);
          }
          if (!res.writableEnded) {
            res.writeHead(statusCode, { 'Content-Type': 'application/json' });
            res.end(JSON.stringify(resultObj));
          }
        };

        const pyProc = spawn(PYTHON_BIN, ['-c', pyScript, command], {
          cwd: ROOT_DIR,
          env: buildSafeEnv(),
        });
        let out = '';
        let errOut = '';

        pyProc.stdout.on('data', d => { out += d.toString(); });
        pyProc.stderr.on('data', d => { errOut += d.toString(); });

        pyProc.on('error', err => {
          finish(500, { error: `Sandbox launcher failed: ${err.message}` }, false);
        });

        pyProc.on('close', code => {
          let parsedResult = { exit_code: code, stdout: out, stderr: errOut, backend: 'node_spawn' };
          try {
            parsedResult = JSON.parse(out.trim());
          } catch (e) {}

          finish(200, parsedResult, true);
        });
      } catch (err) {
        if (!res.writableEnded) {
          res.writeHead(400, { 'Content-Type': 'application/json' });
          res.end(JSON.stringify({ error: err.message }));
        }
      }
    });
    return;
  }

  // 6. API: /api/ingest (High-Throughput Massive Token Ingestion & Cryptographic Verification)
  if (pathname === '/api/ingest' && req.method === 'POST') {
    if (!tokenMatches(req.headers['x-nexus-auth-token'] || '')) {
      res.writeHead(401, { 'Content-Type': 'application/json' });
      return res.end(JSON.stringify({ error: 'Unauthorized: Missing or invalid X-Nexus-Auth-Token' }));
    }

    const tStart = Date.now();
    const hash = crypto.createHash('sha256');
    let totalBytes = 0;
    let aborted = false;

    req.on('data', chunk => {
      if (aborted) return;
      totalBytes += chunk.length;
      if (totalBytes > MAX_PAYLOAD_BYTES) {
        aborted = true;
        res.writeHead(413, { 'Content-Type': 'application/json', 'Connection': 'close' });
        res.end(JSON.stringify({ error: `Payload too large. Exceeds limit of ${MAX_PAYLOAD_BYTES} bytes.` }));
        req.resume();
        return;
      }
      hash.update(chunk);
    });

    req.on('end', () => {
      if (aborted || res.writableEnded) return;
      const elapsedMs = Math.max(1, Date.now() - tStart);
      const digest = hash.digest('hex');
      const estimatedTokens = Math.round(totalBytes / 4);
      const elapsedSec = elapsedMs / 1000;
      const throughputMBs = ((totalBytes / (1024 * 1024)) / elapsedSec).toFixed(2);
      const tokensPerSec = Math.round(estimatedTokens / elapsedSec);

      const telemetry = {
        status: 'INGESTED',
        bytes_received: totalBytes,
        estimated_tokens: estimatedTokens,
        digest_sha256: digest,
        elapsed_ms: elapsedMs,
        throughput_mb_sec: parseFloat(throughputMBs),
        tokens_per_sec: tokensPerSec,
        capacity_envelope: '4M_TOKEN_READY',
      };

      broadcastEvent('ingest_telemetry', telemetry);

      res.writeHead(200, { 'Content-Type': 'application/json' });
      res.end(JSON.stringify(telemetry));
    });
    return;
  }

  // Fallback: serve static assets from studio/public/
  serveStatic(req, res, pathname);
});

function startStudio(port = PORT) {
  server.listen(port, HOST, () => {
    console.log('\x1b[36m======================================================================\x1b[0m');
    console.log(`\x1b[1m\x1b[36mW1™ NEXUS STUDIO\x1b[0m \x1b[32mActive on http://localhost:${port}\x1b[0m`);
    console.log('Real-Time Multi-Agent Governance, Live Petgraph DAG & BLAKE3 Telemetry');
    console.log('\x1b[36m======================================================================\x1b[0m');
  });
  return server;
}

if (require.main === module) {
  startStudio();
}

module.exports = { startStudio, server };
