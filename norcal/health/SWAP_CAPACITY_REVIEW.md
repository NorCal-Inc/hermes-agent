# Swap capacity review — 4 GB swapfile / zram / helper dedupe

Kanban `t_46314d83` **D4** (Erika adjudication of `t_00082e87`). Status: **REVIEW ONLY — no capacity
change has been made.** Raising swap or adding zram is an Atlas (Codex) systems-review decision, per the
card. This file is the evidence pack for that review.

## 1. What the host looks like (measured 2026-12-15 01:50 CST / 07:50 UTC)

| Item | Value | Source |
|---|---|---|
| RAM | 16,377,016 kB (15.6 GiB) | `/proc/meminfo` |
| Swap | 4,194,300 kB (4.0 GiB) `/swapfile`, in `/etc/fstab` | `swapon --show`, `/etc/fstab` |
| Committed_AS | 15,428,724 kB (14.7 GiB) — *above* CommitLimit 12,382,808 kB | `/proc/meminfo` |
| `vm.overcommit_memory` | `0` (heuristic overcommit) — the CommitLimit comparison is advisory, not a fault | `/proc/sys/vm/overcommit_memory` |
| `vm.swappiness` | `20` | `/proc/sys/vm/swappiness` |
| `vm.min_free_kbytes` | 67,584 | `/proc/sys/vm/min_free_kbytes` |
| `vm.watermark_scale_factor` | `10` | `/proc/sys/vm/watermark_scale_factor` |
| zram | **not available**: no module in the running kernel, `zramctl` present but unused | `lsmod`, `modinfo zram` |
| Swap in use now | 2,058,428 kB (49 %) | `/proc/meminfo` |
| Processes holding swap now | 188, `sum(VmSwap)` 1,840,388 kB | `/proc/*/status` |

At the 2026-12-14 peak recorded on the parent card: swap 2,966,528 kB used, `sum(VmSwap)` 2,888,624 kB →
the unaccounted gap is 77–86 MB (2.6–2.9 %), so this is process **anonymous** memory, not tmpfs
(`/dev/shm` stayed flat at 192 MB). Largest holders at that peak: hermes gateway (1.03 GB of its 2.35 GB
RSS swapped), node 243 MB, hermes 192 MB, python 141/138 MB, plus ~30 node helpers.

## 2. Why 100 % swap is not, by itself, the fault

- PSI `some avg60` stayed 0–2 against the guard's gate of 10; `MemAvailable` never fell below 6.3 GB;
  zero OOM lines in `journalctl -k`. The host was never short of memory while swap filled.
- Under `vm.swappiness=20` the kernel prefers to evict cold anonymous pages rather than drop page cache,
  so a 4 GB swapfile filling with idle pages is expected steady state, not a leak.
- The actual harm came from the **mitigation**, not the occupancy: the old `norcal-swap-guard` ran a
  blocking `swapoff /swapfile && swapon /swapfile` at ≥ 60 % swap whenever the reserve test passed — i.e.
  exactly when there was no pressure. 32 such recycles in the 6 days to 2026-12-15, 7 of them in 96
  minutes on 2026-12-15, each blocking the host 1.5–2.0 min. Two kanban worker runs died with
  "Gateway connection failed" inside those windows (repair `t_8b38dd6b`, verifier `t_b3e17d05`).

That cause is fixed on this card (`norcal/health/scripts/norcal-swap-guard.sh`, D3): no pressure ⇒ never
swapoff; pressure + sufficient reserve ⇒ at most one recycle per hour; pressure + insufficient reserve ⇒
governed escalation. Replay of 1,692 real journal samples through the shipped logic: the old logic would
have recycled 32 times, the new logic recycles 0 and defers 32.

## 3. The real driver: concurrent lifecycle helpers

`t_350824a7` measured the transient shape: **9 concurrent kanban worker sessions**, each spawning its own
`playwright-mcp` chain (`npx` watchdog → `npm exec` → `sh` → `node`, 150–300 MB RSS per chain; 24–44
chains at peak ≈ 1.3–1.9 GB) plus `pyright-langserver` instances (~1.2 GB), for browser/language tools
most tasks never call. Same census today at low concurrency: 9 `npm exec @playw` chains, 23 `node`,
8 `claude`, 31 playwright-related processes, 37 `Xvfb`, 50 `postgres`.

So committed demand scales with **dispatch concurrency**, not with a growing baseline. A burst can commit
~12.4 GB of anon while swap holds 2.9 GB of cold pages; the margin left is small but the *pressure* signal
(PSI, MemAvailable) has stayed flat because the burst pages are mostly file-backed node memory and
short-lived.

## 4. Options, in risk order

### A. Dedupe / lazy-start the lifecycle helpers (no capacity change, no risk) — recommended first
- Start `playwright-mcp` on the **first browser tool call** in a worker session instead of at session
  start; skip it entirely for tasks that never use a browser tool.
- Share one `playwright-mcp` per (profile, browser) instead of one per session, or cap concurrent kanban
  dispatch so the chain count cannot exceed N.
- Same for `pyright-langserver`: start on first language-server need.
- Measured headroom: at 9 chains ≈ 1.3–1.9 GB reclaimable during exactly the bursts that fill swap.
- Owner: this is application code (`tools/`, `agent/`), not the host.

### B. zram as first-tier swap (host change — Atlas review)
- **Current blocker:** no zram module in the running kernel (`lsmod`/`modinfo` both negative); enabling it
  needs the matching `linux-modules-extra-$(uname -r)` (or a kernel with zram built in) and a
  `zramctl`/`systemd-zram-setup@` unit.
- Why it fits this host: the expensive part of swap here is *disk* I/O during reclaim (`/swapfile` on the
  root device), which is what stalled the gateway. zram keeps evicted anon pages compressed in RAM —
  sub-millisecond, no disk — and would absorb the first ~2–4 GB of cold anon without any write stall.
- Caveats: consumes RAM for compression (≈ 25–40 % of the stored bytes at typical node/hermes text
  workloads), does not help if the machine is genuinely out of RAM, and `swapoff` of a zram device is
  cheap (it is RAM) which also removes the recycle hazard entirely.
- Suggested shape (for Atlas to accept/modify, **not yet applied**):
  `zram0` 4 GiB, `zstd`, priority 100; keep the 4 GiB `/swapfile` at priority -2 as the overflow tier;
  `vm.swappiness` stays 20.

### C. 8 GB swapfile (host change — Atlas review, lowest priority)
- Only buys headroom for a burst whose committed anon exceeds RAM *and* swap. Peak measured swap use is
  2.97 GB of 4 GB, i.e. the file has never been the binding constraint; the binding constraint has been
  the guard's own recycle behaviour, now fixed.
- Cost: doubles the worst-case `swapoff` to ~4–6 min of I/O if a recycle ever runs, and disk space. If
  recycling stays pressure-gated this is a rarely-paid cost, but it is strictly worse than zram for the
  stall problem.
- Recommendation: **defer** until either (i) A+B are in place and swap still saturates under pressure, or
  (ii) a real OOM kill appears in `journalctl -k`.

## 5. Ask for Atlas (Codex) systems review

1. Accept/reject **B (zram)**; if accepted, specify module/unit shape, size and priority, and whether the
   4 GB swapfile stays as overflow.
2. Accept/reject **C (8 GB swapfile)** on the evidence in §2/§4C.
3. Confirm **A** is the primary fix and belongs to application code rather than host capacity.

Nothing in this file has been applied to the host. The only host change on `t_46314d83` is the
`norcal-swap-guard` logic (D3), which reduces host disruption and changes no capacity.

## 6. How to re-run this review's measurements

```bash
grep -E 'MemTotal|MemAvailable|SwapTotal|SwapFree|Committed_AS|CommitLimit|AnonPages' /proc/meminfo
cat /proc/sys/vm/overcommit_memory /proc/sys/vm/swappiness /proc/sys/vm/min_free_kbytes
swapon --show; lsmod | grep zram; modinfo zram
ps -eo comm | sort | uniq -c | sort -rn | head -15          # helper census
sudo bash -c 'for p in /proc/[0-9]*; do awk "/^VmSwap:/{print \$2, \$0}" $p/status 2>/dev/null; done' \
  | awk '{s+=$1; if($1>0)n++} END {print "procs_with_swap="n, "sum_vmswap_kb="s}'
sudo journalctl -t norcal-swap-guard --since "24 hours ago" | grep -c 'decision=recycle'
```
