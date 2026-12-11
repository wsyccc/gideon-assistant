# Server memory pressure: load inventory and options (pending owner decision)

server: 3.7 GB RAM. Measured: 108 MiB free, 3.6 GB swap in use, load 5.4.

## Inventory (resident + dispatched)
- Claude sessions started by dispatch (~300 MB+ each, often several in parallel), full pytest runs (pre-push; queued across sessions but still machine-wide),
  temporary PostgreSQL (leftovers from interrupted tests/pgtmp.py; fixed with a sweeper + watchdog), PM2 / node (feishu-bot etc.), fail2ban, journald, dev-harness jobs.
- Done: pgtmp leftovers (25 instances ≈ 750 MB RSS + several GB in /tmp) fixed at the root; the sweep now alerts on memory / swap and lists the top 5 consumers.

## Options (nothing moved without a decision)
1. Move dispatched sessions + full test runs to the high-memory machine (friday); server keeps only resident services. Cost: friday needs a Gideon clone and .venv.
2. Stay on server but cap concurrency: dispatch runs only one Claude session at a time; pre-push full pytest is already serialized; add a `-n` cap / cgroup (systemd-run --user -p MemoryMax).
3. More swap is not a fix (already thrashing); consider lowering swappiness.
Recommendation: 1 + 2 together, starting with 2 (zero cost).
