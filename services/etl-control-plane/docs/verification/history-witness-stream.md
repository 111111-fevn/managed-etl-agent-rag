# History witness stream: offline verification

This change addresses #23 observations that expired while the history watcher repeatedly started five Docker exec/Python collectors. It preserves the original observation start timestamp and the two-second admission bound. No Docker environment or L2 Run was started for this work; the evidence below is offline and does not establish L2 readiness or throughput.

## Design and ownership

The watcher owns five read-only NET_ADMIN reader containers, attached to the pinned worker/relay network namespaces. Each reader owns one persistent `docker exec -i` Python process. Startup READY is not evidence. Every round sends a fresh sequence challenge bound to the receipt SHA-256 and namespace; the shared host session validates its nonce, sequence and full binding, permits one inflight request, and rejects EOF, errors, mismatches, duplicates and late responses. `probe(binding)` rereads both `iptables-save` and `ip6tables-save`, then reads the live netns identity for every challenge. It never reuses firewall results.

The shared `history_probe_session` module belongs to the readiness stream. Its `ProbeSession` and kernel-backed `RuntimeWriterLock` are reused here. Both network and worker CLI paths acquire the same stable `history-witness.json.lock` before starting readers. OS release on process exit avoids stale PID locks; the stable lock file is retained.

Each round has three barriers:

1. Full worker/tools-image and relay/upstream identities run concurrently within the before phase; all finish before collection starts.
2. All five firewall challenges and the network inspect run in the data phase; all finish before after begins.
3. Full worker/tools-image and relay/upstream identities run concurrently within the after phase. Any drift rejects the round.

The observer deduplicates shared Doris upstream names within each inspect batch, while rejecting missing, duplicate or unexpected result rows. No image, tools identity or container identity is cached, and no fields were removed from the existing verifier.

`once` retains t0 from before the first identity read, uses the same absolute two-second monotonic deadline for observations, and rejects total elapsed time at or above two seconds immediately before atomic replacement. Wall elapsed time is checked too. A rejected round leaves the previous artifact unchanged and removes the temporary output. `watch` uses fixed start slots (default 0.5 seconds); worker uses 0.2-second slots. Slow rounds skip missed slots rather than publishing catch-up work. Reader startup is before the first t0 and only warms the protocol.

Every normal exit and observation failure closes all five sessions concurrently within the shared one-second process-tree teardown budgets, then removes owned readers. Partial container or child startup also triggers cleanup. Reader removal is one batch with a two-second deadline; failures remain explicit. Docker unavailability can prevent cleanup from succeeding and is not reported as successful removal.

## Red/green evidence

The public `watch`/transport/clock tests first failed because the baseline had no continuous-watch seam. Worker cadence assertions first failed with starts `[0.0, 0.25]`; fixed starts now produce `[0, 0.2, 0.4]` within a 0.5-second duration. A 0.45-second worker round skips to 0.6 and 1.2, with actual waits and no catch-up.

The witness suite exercises six consecutive virtual-clock rounds, verifies the previous artifact stays strictly younger than two seconds until every replacement, and verifies the original t0 sequence. A second virtual-clock case uses 0.8-second rounds against 0.5-second slots and proves starts `[0, 1, 2, 3]` with continuous strict freshness. Exactly two seconds rejects publication and preserves previous bytes. Full before/data/after barriers, every-round tools inspection, worker/upstream/firewall drift and readonly failure rejection are asserted by the external fake transport.

Actual local Python children run the same collector source and shared challenge loop against fake subprocess reads: five namespaces x three sequences x two stack reads. Each namespace has its own read log to avoid cross-process log contention. Separate actual-child timeout/EOF cases verify every started process and I/O thread is reaped and every fake reader is removed. Partial startup and competing-writer cases verify fail-closed resource ownership. These are process/contract checks, not real iptables or Docker measurements.

Final consumer checks passed: 11 witness cases, 6 worker cadence/ownership cases and 7 shared-session cases. Network, relay and deployment fixture scripts all passed with Docker-free evidence. Cleanup coverage additionally requires all five closes to begin together, exactly one bounded batch removal afterwards, and removal of every reader even when session close raises.

An additional broad discovery attempt (`test_history_*stream*.py`) did not run its history-runtime case: the system Python lacks `sqlalchemy` (`ModuleNotFoundError`). It is outside the scoped collector regressions above and is not counted as passed.

Integrated dependencies: integration `ee9e72ef` and shared-session bounded teardown `86af93b06bd9e7518463c0e9213821fbc95fdc08` (including prior short-write fix `70fbbb01423b2f0d7cce0af86619e837bbcb9850`).

Commands (Docker-free):

```powershell
python -m unittest discover -s scripts -p test_history_network_witness.py -v
python -m unittest discover -s scripts -p test_history_watch_duration.py -v
python -m unittest discover -s scripts -p test_history_probe_session.py -v
python scripts/verify_history_network_fixtures.py
python scripts/verify_history_relay_fixtures.py
python scripts/verify_history_deploy_fixtures.py
```

Real environment acceptance still requires continuous runtime freshness measurements with the unchanged strict bound. Successful offline tests cannot claim L2 completion.
