#!/usr/bin/env node
/**
 * Thin Node SDK bridge for hermes-unkernel-plugin.
 *
 * Drives `unkernel` through its JavaScript SDK (`createKernel`, `vm.exec`, `vm.spawn`, `NetStack`)
 * over newline-delimited JSON-RPC on stdin/stdout (all diagnostics go to stderr).
 *
 * Benefits over scraping the CLI console:
 * - Structured `vm.exec()` (no tty echo, no prompt-without-newline, no kernel log noise, concurrent).
 * - Long-lived `vm.spawn()` processes with real stdin/stdout/stderr streams.
 * - Custom `NetBackend` wrapping `directBackend()` to block host loopback (127.0.0.0/8, 10.0.2.2),
 *   link-local/metadata (169.254.0.0/16), RFC1918 private nets, and enforce an optional host
 *   egress allowlist.
 */

import { existsSync, realpathSync, statSync } from "node:fs";
import path from "node:path";
import readline from "node:readline";
import { pathToFileURL } from "node:url";

const MAX_OUTPUT_BYTES = 8 * 1024 * 1024;

function log(msg) {
  process.stderr.write(`[sdk-bridge] ${msg}\n`);
}

function send(obj) {
  process.stdout.write(`${JSON.stringify(obj)}\n`);
}

async function loadUnkernelSdk() {
  const dirs = (process.env.PATH || "").split(path.delimiter).filter(Boolean);
  for (const dir of dirs) {
    // npx -p unkernel@<ver> puts .../node_modules/.bin on PATH
    const sibling = path.resolve(dir, "..", "unkernel", "dist", "node.mjs");
    if (existsSync(sibling)) {
      return import(pathToFileURL(sibling).href);
    }
    // Global install: follow symlink of `unkernel` binary to its package dist/
    const bin = path.join(dir, "unkernel");
    if (existsSync(bin)) {
      try {
        const real = realpathSync(bin);
        const cand = path.join(path.dirname(real), "node.mjs");
        if (existsSync(cand)) {
          return import(pathToFileURL(cand).href);
        }
      } catch {
        // continue searching
      }
    }
  }
  return import("unkernel");
}

function parseIpv4(ip) {
  if (typeof ip !== "string") return null;
  const parts = ip.split(".");
  if (parts.length !== 4) return null;
  const octets = parts.map((p) => (/^\d+$/.test(p) ? Number(p) : -1));
  if (octets.some((n) => n < 0 || n > 255)) return null;
  return octets;
}

function isBlockedIpv4(ip, { allowHostLoopback, allowPrivateNet }) {
  const o = parseIpv4(ip);
  if (!o) return true; // non-IPv4 literal: fail closed
  const [a, b] = o;
  // Unspecified (0.0.0.0/8) and link-local / cloud metadata (169.254.0.0/16) always blocked
  if (a === 0 || (a === 169 && b === 254)) return true;
  // Loopback (127.0.0.0/8)
  if (a === 127) return !allowHostLoopback;
  // RFC1918 + CGNAT (100.64.0.0/10) + multicast/reserved (224.0.0.0/4+)
  if (a >= 224) return true;
  if (!allowPrivateNet) {
    if (a === 10) return true;
    if (a === 172 && b >= 16 && b <= 31) return true;
    if (a === 192 && b === 168) return true;
    if (a === 100 && b >= 64 && b <= 127) return true;
  }
  return false;
}

function normalizeAllowedHosts(raw) {
  if (!raw) return [];
  const items = Array.isArray(raw) ? raw : String(raw).split(/[\s,]+/);
  return items.map((s) => s.trim().toLowerCase()).filter(Boolean);
}

function hostMatchesAllowlist(hostname, patterns) {
  if (!patterns.length) return true;
  const host = String(hostname || "").trim().toLowerCase().replace(/\.$/, "");
  if (!host) return false;
  for (const pat of patterns) {
    if (pat.startsWith("*.")) {
      const suffix = pat.slice(2);
      if (host === suffix || host.endsWith(`.${suffix}`)) return true;
    } else if (host === pat) {
      return true;
    }
  }
  return false;
}

function createFilteredBackend(direct, { allowHostLoopback, allowPrivateNet, allowedHosts }) {
  const patterns = normalizeAllowedHosts(allowedHosts);
  const allowedIps = new Set(patterns.filter((p) => parseIpv4(p) !== null));

  const rejectedConnection = (ev, reason) => {
    queueMicrotask(() => ev.onClose(new Error(reason)));
    return {
      write() {},
      end() {},
      destroy() {},
      pause() {},
      resume() {},
      get buffered() {
        return 0;
      },
    };
  };

  return {
    connect({ host, port }, ev) {
      if (isBlockedIpv4(host, { allowHostLoopback, allowPrivateNet })) {
        log(`blocked egress connect to ${host}:${port} (policy)`);
        return rejectedConnection(ev, `egress to ${host}:${port} blocked by policy`);
      }
      if (patterns.length && !allowedIps.has(host)) {
        log(`blocked egress connect to ${host}:${port} (not in allowed_hosts)`);
        return rejectedConnection(ev, `egress to ${host}:${port} not in allowed_hosts`);
      }
      return direct.connect({ host, port }, ev);
    },
    async lookup(name) {
      const lower = String(name || "").trim().toLowerCase().replace(/\.$/, "");
      if (!allowHostLoopback && (lower === "localhost" || lower.endsWith(".localhost"))) {
        throw Object.assign(new Error(`DNS lookup blocked for ${name}`), { code: "EACCES" });
      }
      if (patterns.length && !hostMatchesAllowlist(lower, patterns)) {
        log(`blocked DNS lookup for ${name} (not in allowed_hosts)`);
        throw Object.assign(new Error(`DNS lookup blocked for ${name} (not in allowed_hosts)`), {
          code: "EACCES",
        });
      }
      const addrs = await direct.lookup(name);
      const safe = addrs.filter((ip) => !isBlockedIpv4(ip, { allowHostLoopback, allowPrivateNet }));
      if (!safe.length) {
        log(`blocked DNS result for ${name}: all resolved IPs disallowed (${addrs.join(",")})`);
        throw Object.assign(new Error(`All resolved IPs for ${name} blocked by egress policy`), {
          code: "EACCES",
        });
      }
      if (patterns.length) {
        for (const ip of safe) allowedIps.add(ip);
      }
      return safe;
    },
    close() {
      direct.close();
    },
  };
}

let sdk = null;
let vm = null;
let netStack = null;
let openDisks = [];
const spawned = new Map(); // name -> { proc, writer, closed }

async function handleBoot(msg) {
  sdk = await loadUnkernelSdk();
  const {
    createKernel,
    fetchDistro,
    nodeFs,
    openDisk,
    createImageFromKwsparse,
    bundledBoot,
    bundledKernelUrl,
    directBackend,
    NetStack,
  } = sdk;

  const distroName = msg.distro || "alpine";
  let distro;
  if (distroName && distroName !== "none") {
    if (/^https?:\/\//.test(distroName) || existsSync(distroName)) {
      distro = distroName;
    } else {
      distro = await fetchDistro(distroName);
    }
  }

  const network = Boolean(msg.network);
  const allowHostLoopback = Boolean(msg.allow_host_loopback);
  const allowPrivateNet = Boolean(msg.allow_private_net);
  const allowedHosts = normalizeAllowedHosts(msg.allowed_hosts);
  const needsCustomNet = network && (!allowPrivateNet || allowedHosts.length > 0);
  // Custom JS NetBackend functions cannot cross worker threads; run in-thread when filtering.
  const requestedCpus = Math.max(1, Number(msg.cpus) || 1);
  const cpus = needsCustomNet ? 1 : requestedCpus;
  const worker = cpus > 1;

  const disks = [];
  const diskSpecs = [];
  if (msg.persistent_disk && msg.data_path) {
    if (!existsSync(msg.data_path)) {
      const { readFileSync } = await import("node:fs");
      const { fileURLToPath } = await import("node:url");
      const mod = await WebAssembly.compile(readFileSync(fileURLToPath(bundledKernelUrl)));
      const bundled = bundledBoot(mod);
      if (!bundled.datadisk) {
        throw new Error("bundled kernel does not include a datadisk template");
      }
      await createImageFromKwsparse(msg.data_path, bundled.datadisk);
    }
    if (worker) {
      diskSpecs.push({ kind: "file", path: msg.data_path, snapshot: false, readOnly: false });
    } else {
      const d = await openDisk(msg.data_path, { snapshot: false, readOnly: false });
      openDisks.push(d);
      disks.push(d);
    }
  }

  let net;
  let netSpec;
  if (network) {
    if (worker) {
      netSpec = {
        kind: "net",
        backend: { kind: "direct" },
        hostLoopback: allowHostLoopback,
      };
    } else {
      const backend = createFilteredBackend(directBackend(), {
        allowHostLoopback,
        allowPrivateNet,
        allowedHosts,
      });
      netStack = new NetStack({ backend, hostLoopback: allowHostLoopback, log });
      net = netStack;
    }
  }

  const mounts = {};
  if (msg.mount_workspace && msg.workspace && existsSync(msg.workspace) && statSync(msg.workspace).isDirectory()) {
    mounts[msg.guest_workspace || "/work"] = {
      fs: nodeFs(path.resolve(msg.workspace)),
      readOnly: !msg.workspace_writable,
    };
  }

  const opts = {
    distro,
    memoryMiB: Number(msg.mem_mb) || 1024,
    cpus,
    mounts,
    vsock: true,
    log,
    ...(worker ? { worker: true, disks: diskSpecs, net: netSpec } : { disks, net }),
  };

  vm = await createKernel(opts);

  // Wait until kwtty is answering exec() (proves guest init + mounts are ready).
  const ready = await vm.exec("/bin/sh", ["-c", "true"], { timeout: 60000 });
  if (ready.exitCode !== 0) {
    throw new Error(`guest readiness check exited ${ready.exitCode}: ${ready.stderr || ready.stdout}`);
  }
  if (msg.mount_workspace && msg.workspace) {
    const gw = msg.guest_workspace || "/work";
    await vm.exec("/bin/sh", [
      "-c",
      `i=0; while [ ! -d "${gw}" ] && [ $i -lt 50 ]; do sleep 0.1; i=$((i+1)); done`,
    ]);
  }
  if (msg.persistent_disk) {
    await vm.exec("/bin/sh", ["-c", "sudo -n mkdir -p /data/user && sudo -n chown user /data/user"]);
  }

  return { cpus, worker, network, allow_host_loopback: allowHostLoopback };
}

async function handleExec(msg) {
  if (!vm) throw new Error("guest not booted");
  const timeoutMs = Math.max(1000, Number(msg.timeout_ms) || 120000);
  const ac = new AbortController();
  const timer = setTimeout(() => ac.abort(), timeoutMs);
  try {
    const res = await vm.exec("/bin/sh", ["-c", String(msg.command || "")], {
      cwd: msg.cwd || undefined,
      env: msg.env || undefined,
      user: msg.user || undefined,
      encoding: "buffer",
      signal: ac.signal,
    });
    const outBuf = Buffer.isBuffer(res.stdout) ? res.stdout : Buffer.from(res.stdout || "");
    const errBuf = Buffer.isBuffer(res.stderr) ? res.stderr : Buffer.from(res.stderr || "");
    let combined = errBuf.length ? Buffer.concat([outBuf, errBuf]) : outBuf;
    let truncated = false;
    if (combined.length > MAX_OUTPUT_BYTES) {
      combined = combined.subarray(0, MAX_OUTPUT_BYTES);
      truncated = true;
    }
    return {
      output: combined.toString("utf8"),
      exit_code: typeof res.exitCode === "number" ? res.exitCode : (res.signal ? 128 : 0),
      signal: res.signal || null,
      truncated,
    };
  } catch (err) {
    if (ac.signal.aborted || err?.code === "ABORTED") {
      return {
        output: "[command exceeded its timeout]",
        exit_code: 124,
        signal: "SIGKILL",
        truncated: false,
      };
    }
    throw err;
  } finally {
    clearTimeout(timer);
  }
}

async function pumpStream(readable, name, streamName) {
  const reader = readable.getReader();
  try {
    for (;;) {
      const { done, value } = await reader.read();
      if (done) break;
      if (value && value.length) {
        send({
          event: "proc_data",
          name,
          stream: streamName,
          data_b64: Buffer.from(value).toString("base64"),
        });
      }
    }
  } catch {
    // stream closed/aborted
  }
}

async function handleSpawn(msg) {
  if (!vm) throw new Error("guest not booted");
  const name = String(msg.name || "");
  if (!name) throw new Error("spawn requires name");
  if (spawned.has(name)) throw new Error(`process '${name}' already running`);
  const argv = Array.isArray(msg.argv) ? msg.argv.map(String) : [];
  if (!argv.length) throw new Error("spawn requires non-empty argv");

  const proc = await vm.spawn(argv[0], argv.slice(1), {
    pty: false,
    cwd: msg.cwd || undefined,
    env: msg.env || undefined,
    user: msg.user || undefined,
  });
  const writer = proc.stdin.getWriter();
  const entry = { proc, writer, closed: false };
  spawned.set(name, entry);

  const outPump = pumpStream(proc.stdout, name, "stdout");
  const errPump = pumpStream(proc.stderr, name, "stderr");

  Promise.allSettled([outPump, errPump, proc.ended]).then(([, , endedRes]) => {
    entry.closed = true;
    spawned.delete(name);
    const ended = endedRes.status === "fulfilled" ? endedRes.value : {};
    send({
      event: "proc_exit",
      name,
      code: typeof ended?.code === "number" ? ended.code : null,
      signal: ended?.signal || null,
    });
  });

  return { name };
}

async function handleProcStdin(msg) {
  const entry = spawned.get(msg.name);
  if (!entry || entry.closed) return { closed: true };
  if (msg.data_b64) {
    const bytes = Buffer.from(msg.data_b64, "base64");
    await entry.writer.write(new Uint8Array(bytes.buffer, bytes.byteOffset, bytes.byteLength));
  }
  if (msg.eof) {
    await entry.writer.close().catch(() => {});
  }
  return { ok: true };
}

async function handleProcKill(msg) {
  const entry = spawned.get(msg.name);
  if (!entry) return { stopped: false };
  try {
    await entry.proc.kill?.(msg.signal || "SIGTERM");
  } catch {
    // ignore
  }
  try {
    await entry.proc.close?.();
  } catch {
    // ignore
  }
  spawned.delete(msg.name);
  return { stopped: true };
}

async function handleShutdown() {
  for (const [, entry] of spawned) {
    try {
      await entry.proc.kill?.("SIGKILL");
      await entry.proc.close?.();
    } catch {
      // ignore
    }
  }
  spawned.clear();
  if (vm) {
    try {
      await vm.sync?.();
    } catch {
      // ignore
    }
    try {
      vm.stop?.();
    } catch {
      // ignore
    }
    vm = null;
  }
  if (netStack) {
    try {
      netStack.close?.();
    } catch {
      // ignore
    }
    netStack = null;
  }
  for (const d of openDisks) {
    try {
      d.close?.();
    } catch {
      // ignore
    }
  }
  openDisks = [];
  return { stopped: true };
}

const rl = readline.createInterface({ input: process.stdin, crlfDelay: Infinity });
rl.on("line", (line) => {
  if (!line.trim()) return;
  let msg;
  try {
    msg = JSON.parse(line);
  } catch (err) {
    send({ id: null, ok: false, error: `invalid JSON: ${err.message}` });
    return;
  }
  const { id, op } = msg;
  (async () => {
    try {
      let result;
      if (op === "boot") result = await handleBoot(msg);
      else if (op === "exec") result = await handleExec(msg);
      else if (op === "spawn") result = await handleSpawn(msg);
      else if (op === "proc_stdin") result = await handleProcStdin(msg);
      else if (op === "proc_kill") result = await handleProcKill(msg);
      else if (op === "shutdown") {
        result = await handleShutdown();
        send({ id, ok: true, result });
        process.exit(0);
        return;
      } else {
        throw new Error(`unknown op: ${op}`);
      }
      send({ id, ok: true, result });
    } catch (err) {
      send({ id, ok: false, error: err?.message || String(err) });
    }
  })();
});

rl.on("close", () => {
  handleShutdown().finally(() => process.exit(0));
});
