# AtScale XMLA Concurrency Test Report

## Overview

- **AtScale endpoint:** https://<host>/engine/xmla/<token>
- **API base:** 
- **Model:** 
- **Run window:** 2026-12-07T09:30:00Z -> 2026-12-07T09:30:16Z
- **Client/server correlation:** exact `queryId` join (results.jtl's atscale_query_id column)

| Stage | Users | Throughput (achieved / target QPM) | P50 | P95 | P99 | Error rate | SLO | Pass/Fail |
|---|---|---|---|---|---|---|---|---|
| loadtest-10u | 10 | 168.0 / 0-0 | 599 ms | 940 ms | 1,130 ms | 0.0% | 15000 ms (pass-through) | PASS |
| loadtest-30u | 30 | 0.0 / 0-0 | n/a | n/a | n/a | n/a | 15000 ms (pass-through) | FAIL |
| loadtest-50u | 50 | 0.0 / 0-0 | n/a | n/a | n/a | n/a | 15000 ms (pass-through) | FAIL |
| loadtest | 100 | 0.0 / 0-0 | n/a | n/a | n/a | n/a | 15000 ms (pass-through) | FAIL |

**Verdict:** Held through all 1 stage(s) run: every one met its latency SLO with zero errors.

## Duration breakdown

| Stage | Inbound (avg/P95) | Planning (avg/P95) | Outbound (avg/P95) | Result Proc (avg/P95) | Total avg/P95 (AtScale) | Warehouse/cache wait (avg/P95) | Cache hit rate |
|---|---|---|---|---|---|---|---|
| loadtest-10u | n/a / n/a | n/a / n/a | n/a / n/a | n/a / n/a | n/a / n/a | n/a / n/a | n/a |
| loadtest-30u | n/a / n/a | n/a / n/a | n/a / n/a | n/a / n/a | n/a / n/a | n/a / n/a | n/a |
| loadtest-50u | n/a / n/a | n/a / n/a | n/a / n/a | n/a / n/a | n/a / n/a | n/a / n/a | n/a |
| loadtest | n/a / n/a | n/a / n/a | n/a / n/a | n/a / n/a | n/a / n/a | n/a / n/a | n/a |

### Client vs. AtScale-reported latency gap (network/gateway overhead)

| Stage | Client P95 (JMeter) | AtScale P95 (duration) | Gap |
|---|---|---|---|
| loadtest-10u | 940 ms | n/a | n/a |
| loadtest-30u | n/a | n/a | n/a |
| loadtest-50u | n/a | n/a | n/a |
| loadtest | n/a | n/a | n/a |

*The gap is time spent outside AtScale entirely: network, load balancer/gateway, and JMeter's own overhead. It is not attributable to the engine or the warehouse.*

### Which phase grows fastest under concurrency

Not enough stage data with AtScale diagnostics to compare phase growth across concurrency.

*"Warehouse/cache wait" (from the Query Monitor Data endpoint's `subqueriesFirstWaitDuration`) is AtScale's own measurement of queueing time before a subquery started executing -- a real contention signal, including for cache hits under concurrency (a cache hit still queues if the cache layer itself is contended). It's a per-query wait time as AtScale observed it, not the warehouse's own internal queue depth or autoscaling state -- the warehouse's native console/metrics are still worth checking manually alongside this report for that.*
