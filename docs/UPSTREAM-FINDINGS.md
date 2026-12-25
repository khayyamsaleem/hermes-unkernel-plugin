# What the probes proved about upstream unkernel

Everything below came out of `tests/bench/edge_cases.py`, `tests/bench/capability_probes.py`, or a test that
caught a real guest misbehaving. Each entry is a minimal, reproducible statement about unkernel
`0.2.0-261127-3b71fa5` on macOS 27.2.1 and Node 25.

Findings 1, 2 and 8 are about the guest console, which the 0.1 series drove by typing commands and
scraping output. Since 0.2 the plugin runs commands through the SDK's `spawn` instead and never
touches the console, so they no longer apply to it; they stay here because they apply to anyone
driving the CLI. Findings 9 to 14 come from the 0.2 rework.

| # | Finding | Class | Status in this plugin |
|---|---|---|---|
| 1 | The shell prompt carries no trailing newline | Console protocol | Handled: the driver reads bytes (`os.read`), never lines |
| 2 | Every input line is echoed when the shell reads it | Console protocol | Handled: the completion marker is assembled from two quoted pieces so the echo cannot contain it |
| 3 | The `--data` disk is root-owned (mode 755), so the guest user cannot write `/data` | Upstream UX bug | Worked around: `/data/user` is chowned at boot |
| 4 | `/dev/vsock` is visible to guest code even with `--no-net` | Sandbox channel | Documented. It is also how commands arrive now (the SDK's `kwtty`), so it stays open |
| 5 | An allocation past `--mem` is OOM-killed inside the guest | Verified, with a caveat | Relied on: `mem_mb` is a cap and the kernel does not panic, though the kill is not always reported as `Killed` (see below) |
| 6 | `--cpus N` really bounds the guest's host CPU use | Verified good | Relied on: the 2-CPU default keeps a runaway bounded |
| 7 | Emulated sha256 and awk output is bit-identical to the host's, the guest clock matches the host to the second, and UTF-8 round-trips (astral plane included) | Verified good | n/a |
| 8 | Input typed before the prompt is up is not lost | Verified good | No longer used (0.2 does not type into the console) |
| 9 | `spawn` carries argv and the environment in one `kwtty` OPEN frame of at most 64 KiB | SDK limit | Worked around: a script over 48 KiB is written to a private file in the guest and run from there |
| 10 | The file block device answers every guest flush with `fdatasync`, and `createImageFromKwsparse` fsyncs, both refused by Node's permission model | SDK vs. Node | Worked around: a preload makes them no-ops in every thread, and the plugin fsyncs the image itself after shutdown |
| 11 | `stop()` does not tell the guest, so unflushed disk writes are lost | Documented upstream | Handled: the host runs `sync` in the guest and the SDK's `sync()` before `stop()` |
| 12 | `fetchDistro` re-reads `distros.json` from GitHub on every boot and trusts it | Supply chain | Handled: images and the npm package are pinned by hash in `assets.py` |
| 13 | The bundled kernel is uniprocessor; SMP needs `smpKernelFromBundle`, exported only from an internal chunk | SDK surface | Used, under an exact version pin, so `cpus` means what it says |
| 14 | The Alpine image has no `bash`, and Debian's `/bin/sh` (dash) rejects `kill -KILL -- -PGID` | Images | Debian is the default (Hermes's shell needs bash); group kills use `kill -9 -PGID` |

## 1. The prompt has no trailing newline

```
$ python3 -c "
import subprocess
p = subprocess.Popen(['npx','-y','unkernel@0.2.0-261127-3b71fa5','--no-net'],
                     stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
for line in p.stdout:            # line-based reader
    if '⇒' in line: break       # never reached
"
# observed: blocks indefinitely; the guest is up and answering commands on stdin
```

A line-based reader parks the prompt in its own buffer, because no `\n` ever follows it, so the caller
waits for a prompt that was already printed. The first version of this plugin did exactly that and
reported a 1.8 s boot as a 120 s timeout. Read with `os.read(fd, n)` and scan the bytes.

## 2. The tty echo makes a completion marker lie

```
cmd: awk 'BEGIN{for(i=0;i<2000000;i++)s+=i; print s}'; echo MARKER
# observed: MARKER appears in the echo ~0.08 s after the line is sent,
#           while the command itself takes 12-14 s in the guest
```

The console echoes an input line as soon as the shell reads it, so a marker sitting on the command's
own line gets "found" before the command has run. Any driving loop that does this silently reports
false completions, and a benchmark that does it overstates speed by about 150×. Put `echo MARKER $?`
on its own line, or assemble the marker from two quoted pieces (`echo "__UNK""B<nonce>__"`) so the
echoed text cannot contain it.

## 3. The `--data` disk is root-owned

```
$ npx -y unkernel@0.2.0-261127-3b71fa5 --no-net --data /tmp/kwd.img \
    --input '{8}ls -la /data; touch /data/x; df -h /data\n{2}poweroff\n'
total 28
drwxr-xr-x    4 root     root          4096 .          <- mode 755, owned by root
...
/dev/wdb                  3.9G     96.0K      3.9G   0% /data
touch: /data/x: Permission denied
```

The disk persists correctly, and the overlay root's `upperdir` lives under
`/data/distros/<name>/upper`, but the console user is `user` (uid 1000) and `/data` is not theirs.
That makes the documented persistent disk unusable without `sudo` on every write. The fix upstream
would be to create `/data` owned by the console user, or to mount it with that uid. Until then this
backend runs `sudo -n mkdir -p /data/user && sudo -n chown user /data/user` once per boot and points
the skill at `/data/user`.

## 4. `/dev/vsock` survives `--no-net`

```
$ npx -y unkernel@0.2.0-261127-3b71fa5 --no-net --input '{6}ls -l /dev/vsock; grep -i vsock /proc/net/protocols\n{2}poweroff\n'
crw-------    1 root     root       10, 258 /dev/vsock
AF_VSOCK  1152      0      -1   NI
```

The boot log says `kwvsock: host vsock, guest CID 3`, and the node stays visible with the network
off. Nothing in the base image speaks vsock, so this is not an exploit on its own. It does mean
`--no-net` is not the only channel to the host: any guest code able to open a socket to CID 2 has
one. The CLI's `--no-vsock` closes it.

## There is no service manager, and you cannot add one

`tests/bench/capability_probes.py` checks this per distro instead of repeating the claim:

```
alpine:  systemd binary: none   systemctl: none   unit files: 0    PID 1: init
debian:  systemd binary: none   systemctl: none   unit files: 10   PID 1: kw-init
both:    /sys/fs/cgroup mounted cgroup2 rw, controllers: pids only
         mkdir /sys/fs/cgroup/probe -> Permission denied
```

Three separate walls stand between the guest and systemd. Neither image ships `systemd` or
`systemctl` (Debian has ten stray unit files from other packages, which is why grepping
`/usr/lib/systemd/system` looks promising for a moment). PID 1 is unkernel's own init, so even a
statically built manager would be starting alongside it rather than as it. And cgroup v2, which
systemd needs in order to place anything in a slice, is mounted read-only in practice: only the
`pids` controller is exposed and `mkdir` under `/sys/fs/cgroup` returns `Permission denied`.

`systemd --user` does not get you out of it either, since there is no `systemd` binary to run. If a
task needs services, it needs a different backend. Docker runs systemd fine (with the usual caveats),
and the container and SSH backends are the ones to reach for.

## Foreign-architecture execution is already wired into the image

Not a bug, but it surprised me and it is worth knowing. The guest kernel registers `binfmt_misc`
handlers whose interpreter is unkernel's own `/etc/kw-qemu`, so foreign-binary dispatch exists in the
image even though the user-space emulator itself is not installed:

```
$ cat /proc/sys/fs/binfmt_misc/* | grep -E 'interpreter|magic'
interpreter /etc/kw-qemu       # at least two handlers; the 64-bit magic below is not x86_64's
magic 7f454c4601010100000000000000000002000300
magic 7f454c460201010000000000000000000200f300
```

Do not read those magics as a promise about which architectures work. A static x86_64 binary executed
directly printed a hint about `/usr/gnemul/qemu-x86_64` and pulled musl, gcompat, libgcc and libstdc++
in on its own in one run, returned exit 0 on the next attempt, and worked first time in the run after
that. Installing `qemu-x86_64` (Alpine community, 11.9 MiB) and invoking it explicitly is the reliable
route, and it runs statically linked x86_64 binaries every time. Dynamically linked ones still need
x86_64 libraries, which the guest does not have. Numbers and exact commands in
[../tests/bench/RESULTS.md](../tests/bench/RESULTS.md).

## Other things that are good to lean on

- `--mem N` is a hard cap in the sense that matters: the guest never grows past it, the kernel does
  not panic, and the host process stays bounded. What varies is the report. `awk
  'BEGIN{for(i=0;i<40000000;i++) a[i]=i}'` inside a 256 MiB guest has come back as a plain `Killed`,
  and also as a timeout (`exit=124`) with the guest still alive and load climbing from 11.8 to 19.2.
  Do not build a probe that waits for the word `Killed`.
- `--cpus 2` bounds host CPU. An infinite loop inside the guest stays within that budget, and
  `cleanup()` ends it immediately.
- Emulation is faithful where it counts. `awk ... | sha256sum` over 100k values matched the host
  byte for byte, `date +%s` matched to the second, and a UTF-8 astral-plane character round-tripped
  intact.
- A `read` in a command does not consume the next input line, provided the driver gives that command
  `/dev/null` for stdin. Without it, one interactive command desynchronises the console permanently.
- A shell background job (`cmd &`) does outlive the command that started it: `nohup sh -c 'sleep 8;
  echo late > /tmp/bg.txt' &` was still there ten seconds later. Hermes'
  `terminal(background=true)` is still a separate matter, since it wants process handles this
  environment cannot hand back.

## 9. `spawn` frames hold 64 KiB

```
>>> env.execute("echo " + "b" * 120_000 + " | wc -c")
unkernel: kwtty: the OPEN frame would be 121141 bytes (at most 65535); pass less environment
```

The SDK sends a process's argv and environment to the guest's `kwtty` in one frame. Hermes runs every
command as `bash -c <script>`, and a model writing a file with a heredoc passes 64 KiB easily, so this
is not a corner case. Docker's own limit is Linux's 128 KiB per argument (`exec: "bash": argument
list too long` at 200 KB). The plugin writes a script over 48 KiB to a mode-600 file under `/tmp` in
one spawn (the script goes over stdin, which has no such limit), then runs `bash <file>`; the file's
first line removes it. A 1 MB heredoc then works.

## 10. The file block device needs `fdatasync`, which Node's permission model refuses

```
$ node --permission --allow-fs-read=$D --allow-fs-write=$D -e "fs.fdatasyncSync(fs.openSync('$D/x','w'))"
Error: fdatasync API is disabled when Permission Model is enabled.      # fsync likewise, whatever the allowlist

# in the guest, with a data disk:
[host] block: wdb op 2 @...: fdatasync API is disabled when Permission Model is enabled.
EXT4-fs (wdb): I/O error while writing superblock
EXT4-fs (wdb): mount failed
```

Node disables fsync and fdatasync outright under `--permission`; no flag grants them. The SDK's file
disk answers each guest flush with `fdatasync`, so ext4 cannot even mount the data disk, and
`createImageFromKwsparse` fsyncs a new image before renaming it into place. Under the permission
model the plugin preloads `nofsync.mjs` (only when a data disk is configured), which turns both into
no-ops in the host and every worker thread. Guest writes still reach the host OS through `write(2)`,
and the plugin, which is not confined, fsyncs the image once the guest has shut down. What is lost is
durability against a host power cut mid-session, not against a crash of the guest, Node or Hermes.
Set `node_permissions: false` if that trade is wrong for you.

A related Node rule, not unkernel's: `fs.symlink` needs unrestricted read and write under the
permission model, so the SDK's 9p server cannot create a symlink in a mounted workspace (the guest
sees `EIO`). Symlinks anywhere else in the guest are unaffected.

## 11. `stop()` loses what the guest has not flushed

The SDK documents it: "There is no clean shutdown: the guest is not told, so unflushed disk writes
are lost." A file written to the data disk just before cleanup was gone in the next environment. The
host now runs `/bin/sync` in the guest, then the SDK's `sync()`, before `stop()`, each with a short
deadline so a wedged guest still goes down.

