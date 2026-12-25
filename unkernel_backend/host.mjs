// The unkernel host: boots one guest with unkernel's Node SDK and runs programs in it on request.
//
// The plugin starts `node [--permission ...] host.mjs` and talks to it in JSON lines: the first
// line on stdin is the configuration, every later one a request; events go to stdout, logs (and
// nothing else) to stderr. Each program runs on its own pipes over vsock (the SDK's spawn() with
// `pty: false`, served by the guest's kwtty), so a command has its real exit status, its own
// output and its own kill(), and any number run at once. The console is never typed into.
//
// Requests:  {op:"spawn", id, argv, stdin?}   stdin: base64, then EOF (absent: EOF at once)
//            {op:"kill", id}                  SIGKILL to the program and its process group
//            {op:"pause", id} / {op:"resume", id}   flow control for a program's output
//            {op:"shutdown"}
// Events:    {ev:"ready", ms}  {ev:"out", id, data}  {ev:"exit", id, code, signal}
//            {ev:"error", id?, message}  {ev:"down", reason}

import { readFileSync, existsSync } from "node:fs";
import { pathToFileURL } from "node:url";
import path from "node:path";

const log = (msg) => process.stderr.write(`[unkernel-host] ${msg}\n`);

// ---- stdin: the config line, then requests ---------------------------------------------------

let lineBuf = "";
let onLine = null;
const early = [];
process.stdin.on("data", (chunk) => {
	lineBuf += chunk.toString("utf8");
	let nl;
	while ((nl = lineBuf.indexOf("\n")) >= 0) {
		const line = lineBuf.slice(0, nl);
		lineBuf = lineBuf.slice(nl + 1);
		if (!line.trim()) continue;
		if (onLine) onLine(line);
		else early.push(line);
	}
});
// The plugin's end of the pipe closing means the plugin is gone: never outlive it.
process.stdin.on("end", () => shutdown("the plugin closed its pipe"));

const config = JSON.parse(await new Promise((resolve) => {
	onLine = (line) => {
		onLine = null;
		resolve(line);
	};
	if (early.length) onLine(early.shift());
}));

// ---- stdout: events, with backpressure -------------------------------------------------------

let stdoutBlocked = null;
function send(event) {
	const ok = process.stdout.write(JSON.stringify(event) + "\n");
	if (!ok && !stdoutBlocked) {
		stdoutBlocked = new Promise((resolve) => process.stdout.once("drain", () => {
			stdoutBlocked = null;
			resolve();
		}));
	}
	return stdoutBlocked;
}

// ---- boot -------------------------------------------------------------------------------------

const pkg = config.package_dir;
const sdk = await import(pathToFileURL(path.join(pkg, "dist", "node.mjs")).href);

// The newest console output, kept only to explain a boot that fails.
let consoleTail = "";
const consoleDecoder = new TextDecoder();
const onConsole = (bytes) => {
	consoleTail = (consoleTail + consoleDecoder.decode(bytes, { stream: true })).slice(-8192);
};

async function kernelModule() {
	const bytes = readFileSync(path.join(pkg, "dist", "unkernel.wasm"));
	if (config.cpus > 1) {
		// The bundled kernel is uniprocessor; the bundle carries a patch that makes the SMP one. The
		// SDK does not export the helper, the CLI's import chunk does: the package is pinned to one
		// verified tarball, so this internal path is fixed with it. Without it, one CPU.
		try {
			const { smpKernelFromBundle } = await import(pathToFileURL(path.join(pkg, "dist", "_chunks", "cli-imports.mjs")).href);
			const smp = smpKernelFromBundle ? await smpKernelFromBundle(bytes) : null;
			if (smp) return { module: await WebAssembly.compile(smp), bytes };
			log("this kernel has no SMP patch: running on one CPU");
		} catch (e) {
			log(`no SMP kernel (${e?.message ?? e}): running on one CPU`);
		}
	}
	return { module: await WebAssembly.compile(bytes), bytes };
}

async function boot() {
	const { module, bytes } = await kernelModule();
	const disks = [];
	if (config.data_disk) {
		if (!existsSync(config.data_disk)) {
			const template = sdk.bundledBoot(await WebAssembly.compile(bytes)).datadisk;
			if (!template) throw new Error("this kernel has no bundled data disk template");
			await sdk.createImageFromKwsparse(config.data_disk, template);
		}
		disks.push({ kind: "file", path: config.data_disk });
	}
	const mounts = {};
	for (const m of config.mounts ?? []) mounts[m.guest] = { fs: sdk.nodeFs(m.host), readOnly: !!m.read_only };
	// Always in a worker: the kernel then never holds this thread, so kill and output requests are
	// answered while the guest is busy (and the plugin's pipe closing is noticed).
	return sdk.createKernel({
		kernel: module,
		distro: config.distro_image,
		memoryMiB: config.mem_mb,
		cpus: config.cpus,
		worker: true,
		vsock: true,
		disks,
		mounts,
		// Never hostLoopback: a guest that may reach the internet has no business with services that
		// listen only on this machine.
		net: config.network ? { kind: "net", backend: { kind: "direct" }, hostLoopback: false } : undefined,
		onOutput: onConsole,
		log,
	});
}

const started = Date.now();
let vm;
let shuttingDown = false;
try {
	vm = await boot();
} catch (e) {
	send({ ev: "error", message: `boot failed: ${e?.message ?? e}\n${consoleTail.slice(-1500)}` });
	process.exit(1);
}
vm.exited.then((r) => {
	if (!shuttingDown) send({ ev: "down", reason: `the guest kernel exited (${r?.reason ?? r?.code ?? "unknown"})` });
	setTimeout(() => process.exit(0), 50);
});

// ---- programs ---------------------------------------------------------------------------------

const procs = new Map(); // id -> { sub, pid, paused, resume, killed }
const pendingKills = new Set(); // kills that arrived while their program was still starting

async function pump(id, entry) {
	const reader = entry.sub.stdout.getReader();
	try {
		for (;;) {
			if (entry.paused) await new Promise((resolve) => (entry.resume = resolve));
			const { value, done } = await reader.read();
			if (done) break;
			const wait = send({ ev: "out", id, data: Buffer.from(value).toString("base64") });
			if (wait) await wait;
		}
	} catch (e) {
		if (!entry.killed) log(`program ${id}: output read failed: ${e?.message ?? e}`);
	}
}

async function spawn(req) {
	const { id } = req;
	let entry;
	try {
		// stderr is joined to stdout inside the guest, on one descriptor, so the two keep the order
		// the program wrote them in (Hermes wants one merged stream).
		const sub = await vm.spawn("/bin/sh", ["-c", 'exec "$@" 2>&1', "sh", ...req.argv], { pty: false, timeout: 120000 });
		entry = { sub, pid: sub.pid, paused: false, resume: null, killed: false };
		procs.set(id, entry);
		sub.stderr.cancel().catch(() => {});
		const writer = sub.stdin.getWriter();
		(async () => {
			try {
				if (req.stdin) await writer.write(Buffer.from(req.stdin, "base64"));
				await writer.close();
			} catch (e) {
				if (!entry.killed) log(`program ${id}: stdin write failed: ${e?.message ?? e}`);
			}
		})();
		if (pendingKills.delete(id)) kill(id);
		const output = pump(id, entry);
		const end = await sub.ended.catch(() => ({ type: "lost" }));
		await output;
		procs.delete(id);
		if (end.type === "exit") send({ ev: "exit", id, code: end.code, signal: null });
		else if (end.type === "signal") send({ ev: "exit", id, code: null, signal: end.signal });
		else send({ ev: "exit", id, code: null, signal: 9, lost: true });
	} catch (e) {
		procs.delete(id);
		pendingKills.delete(id);
		send({ ev: "error", id, message: `${e?.code ? e.code + ": " : ""}${e?.message ?? e}` });
	}
}

async function kill(id) {
	const entry = procs.get(id);
	if (!entry) {
		pendingKills.add(id);
		return;
	}
	if (entry.killed) return;
	entry.killed = true;
	try {
		entry.sub.kill("SIGKILL");
	} catch {}
	// The program leads its own session and process group: take the rest of the group with it (a
	// foreground `sleep 600` under a killed bash would run on). Hermes starts background jobs in
	// groups of their own (`set -m`), so those are not touched.
	try {
		// `kill -9 -PGID`: the one spelling both guests' /bin/sh take (dash refuses `-KILL -- -PGID`).
		await vm.exec("/bin/sh", ["-c", 'kill -9 "-$1" 2>/dev/null; true', "sh", String(entry.pid)], { timeout: 10000 });
	} catch {}
	if (entry.resume) {
		entry.paused = false;
		entry.resume();
	}
	entry.sub.close().catch(() => {});
}

function handle(req) {
	switch (req.op) {
		case "spawn":
			spawn(req);
			break;
		case "kill":
			kill(req.id);
			break;
		case "pause": {
			const e = procs.get(req.id);
			if (e) e.paused = true;
			break;
		}
		case "resume": {
			const e = procs.get(req.id);
			if (e) {
				e.paused = false;
				if (e.resume) e.resume();
				e.resume = null;
			}
			break;
		}
		case "shutdown":
			shutdown("asked to");
			break;
		default:
			log(`unknown request ${JSON.stringify(req.op)}`);
	}
}

function withTimeout(promise, ms) {
	let timer;
	return Promise.race([promise, new Promise((_, reject) => (timer = setTimeout(() => reject(new Error("timed out")), ms)))])
		.finally(() => clearTimeout(timer));
}

async function shutdown(why) {
	if (shuttingDown) return;
	shuttingDown = true;
	log(`shutting down: ${why}`);
	if (vm) {
		// stop() does not tell the guest, so whatever its page cache holds for the data disk or a
		// writable mount would be lost. sync(2) in the guest returns once that is written back; the
		// SDK's sync() then waits for the disks to confirm. Both are bounded, so a wedged guest
		// still goes down in time (the plugin's own deadline is 10 s).
		if (config.data_disk || (config.mounts ?? []).some((m) => !m.read_only)) {
			await withTimeout(vm.exec("/bin/sync", [], { timeout: 4000 }), 4500).catch(() => {});
			await vm.sync({ timeout: 2000 }).catch(() => {});
		}
		await vm.stop({ code: 0, reason: why }).catch(() => {});
	}
	process.exit(0);
}

// ---- ready ------------------------------------------------------------------------------------

// spawn()/exec() wait for kwtty and the mounts, so a setup that succeeds means the guest is usable.
try {
	const r = await vm.exec("/bin/sh", ["-c", config.setup || "true"], { timeout: 180000 });
	if (r.exitCode !== 0) throw new Error(`setup exited ${r.exitCode}: ${(r.stdout + r.stderr).trim().slice(-1500)}`);
} catch (e) {
	send({ ev: "error", message: `the guest did not come up: ${e?.message ?? e}` });
	await vm.stop().catch(() => {});
	process.exit(1);
}
send({ ev: "ready", ms: Date.now() - started });

onLine = (line) => {
	let req;
	try {
		req = JSON.parse(line);
	} catch {
		log("ignoring a request that is not JSON");
		return;
	}
	handle(req);
};
while (early.length) onLine(early.shift());
