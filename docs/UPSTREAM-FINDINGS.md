# What the probes proved about upstream unkernel

These came out of `bench/edge_cases.py` (and the two failures the unit tests caught). Each is a
minimal, reproducible statement about unkernel `0.2.0-261127-3b71fa5` on macOS 27.2.1 / Node 25.

| # | Finding | Class | Status in this plugin |
|---|---|---|---|
| 1 | The shell prompt carries no trailing newline | Console protocol | Handled: the driver reads bytes (`os.read`), never lines |
| 2 | Every input line is echoed when the shell reads it | Console protocol | Handled: the completion marker is assembled from two quoted pieces so the echo cannot contain it |
| 3 | `--data` disk is root-owned (mode 755): the guest user cannot write `/data` | Upstream UX bug | Worked around: `/data/user` is chowned at boot |
| 4 | `/dev/vsock` is visible to guest code even with `--no-net` | Sandbox channel | Documented; `--no-vsock` exists upstream (not used by default here) |
| 5 | Allocation past `--mem` is OOM-killed inside the guest | Verified good | Relied on: `mem_mb` is a real cap |
| 6 | `--cpus N` really bounds the guest's host CPU use | Verified good | Relied on: 2-CPU default keeps a runaway bounded |
| 7 | Emulated sha256/awk output is bit-identical to the host's; the guest clock matches the host to the second; UTF-8 (incl. astral plane) round-trips | Verified good | — |
| 8 | Input typed before the prompt is up is *not* lost | Verified good | The driver still waits for the prompt before the first command |

## 1. The prompt has no trailing newline (and why it matters)

```
$ python3 -c "
import subprocess
p = subprocess.Popen(['npx','-y','unkernel@0.2.0-261127-3b71fa5','--no-net'],
                     stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
for line in p.stdout:            # line-based reader
    if '⇒' in line: break       # never reached
"
# observed: blocks indefinitely; the guest is up and answers commands on stdin
```

`readline()`/`for line in stdout` parks the prompt in its own buffer because no `\n` ever follows it,
so the caller waits for a prompt that was already printed. This plugin's first version did exactly
that and reported a 1.8 s boot as a 120 s timeout. **Fix:** read with `os.read(fd, n)` and scan.

## 2. The tty echo makes a completion marker lie

```
cmd: awk 'BEGIN{for(i=0;i<2000000;i++)s+=i; print s}'; echo MARKER
# observed: MARKER appears in the echo ~0.08 s after the line is sent,
#           while the command itself takes 12–14 s in the guest
```

The console echoes an input line when the shell reads it, so a marker on the command's own line is
"found" before the command has run — a silent false completion for any driving loop (and a 150×
timing error in benchmarks). **Fix:** put `echo MARKER $?` on its own line, or assemble the marker
from two quoted pieces (`echo "__UNK""B<nonce>__"`) so the echoed text cannot contain it.

## 3. `--data` disk is root-owned: the guest user cannot write `/data`

```
$ npx -y unkernel@0.2.0-261127-3b71fa5 --no-net --data /tmp/kwd.img \
    --input '{8}ls -la /data; touch /data/x; df -h /data\n{2}poweroff\n'
total 28
drwxr-xr-x    4 root     root          4096 .          ← mode 755, owned by root
...
/dev/wdb                  3.9G     96.0K      3.9G   0% /data
touch: /data/x: Permission denied
```

The disk itself persists correctly (and the overlay root's `upperdir` lives under
`/data/distros/<name>/upper`), but the console user is `user` (uid 1000) and `/data` is not theirs,
so the documented persistent disk is unusable without `sudo` on every write. Suggested upstream fix:
create `/data` owned by the console user, or mount with the user's uid. **Workaround here:** the
backend runs `sudo -n mkdir -p /data/user && sudo -n chown user /data/user` once per boot and points
the skill at `/data/user`.

## 4. `/dev/vsock` survives `--no-net`

```
$ npx -y unkernel@0.2.0-261127-3b71fa5 --no-net --input '{6}ls -l /dev/vsock; grep -i vsock /proc/net/protocols\n{2}poweroff\n'
crw-------    1 root     root       10, 258 /dev/vsock
AF_VSOCK  1152      0      -1   NI
```

The boot log says `kwvsock: host vsock, guest CID 3`, and the node stays visible with the network
off. Nothing in the base image speaks vsock, so this is not an exploit — but `--no-net` is not the
only channel to the host, and any guest code that can open a socket to CID 2 has one. The CLI has
`--no-vsock` to close it; this backend does not use it (the SDK's `vm.connect()` needs it).

## Verified-good behaviours worth relying on

- `--mem N` is a hard cap: `awk 'BEGIN{for(i=0;i<40000000;i++) a[i]=i}'` in a 256 MiB guest is
  OOM-killed (`Killed`), the guest stays alive, and the host's load average barely moves.
- `--cpus 2` bounds host CPU: an infinite loop inside the guest keeps the guest process at that
  budget, and `cleanup()` ends it immediately.
- Emulation is faithful where it matters: `awk ... | sha256sum` over 100k values matched the host
  byte-for-byte, `date +%s` matched to the second, and UTF-8 including an astral-plane character
  round-tripped intact.
- A `read` in a command does **not** consume the next line when the driver gives the command
  `/dev/null` for stdin — without that, one interactive command desynchronises the console forever.
