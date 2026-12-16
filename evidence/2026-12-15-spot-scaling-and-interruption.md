# Spot scaling and interruption, 15 December 2026

Two bursts from zero, three Spot interruption runs with AWS Fault Injection Service (FIS), and a system node drain. Every run started cold, with no worker pods and no Spot nodes. Two test users uploaded real JPEG and MP4 files through the API with `scripts/burst.py`, which records pods, nodes, queue depth and API health every 2 seconds.

## Bursts from zero

| Check | 3-file smoke run | 50-file burst |
|---|---|---|
| Started (UTC) | 03:58:43 | 04:07:31 |
| Files | 2 images, 1 video | 40 images of 98 to 102 KB, 10 videos of 1.6 to 1.8 MB |
| Peak workers and Spot nodes | 1 on 1 `c7i-flex.large` | 10 on 3: `c7i-flex.large`, `m7i.large`, `m7i.xlarge` |
| Assets `READY` | **3 of 3**, valid JPEG outputs | **50 of 50**, valid JPEG outputs |
| Duplicates, DLQ messages | 0, 0 | 0, 0 |
| Upload to `READY` | p50 62.4 s, max 62.6 s | p50 81.1 s, p95 85.7 s, max 85.9 s |
| API health probes | 222, 0 failures, slowest 121 ms | 229, 0 failures, slowest 161 ms |
| Files | [smoke run](raw/scaling/burst-20261215T035843Z/) | [burst](raw/scaling/burst-20261215T040731Z/) |

Cold start in the 50-file burst, in seconds from the start of the run:

| First upload complete | First worker pod | First Spot node | Node `Ready` | Worker ready, clamd answering | First asset `READY` | Queue empty | Zero worker nodes |
|---|---|---|---|---|---|---|---|
| 2.4 | 21.6 | 44.6 | 55.6 | 75.6 | 76.6 | 114.3 | 347.2 |

Upload to `READY` in a cold run is mostly startup: a new node and clamd loading its signatures. `READY` times come from the record's `updated_at`, which has one-second resolution. Each `summary.json` holds these figures; the other files in each run hold every upload, every asset's final record, the 2-second samples and the health probes.

## Spot interruption

Each run uploaded 20 files (16 images, 4 videos) and sent one FIS Spot interruption notice to a worker node. A drill switch held every job for a fixed time, so jobs were in progress when the notice arrived. Times below come from the Karpenter log in each run's folder.

| Run (UTC start) | Worker setup | Notice to node tainted | Notice to replacement node requested | Assets | Duplicates, DLQ | API probes | Files |
|---|---|---|---|---|---|---|---|
| 04:26:26 | 45 s hold, `do-not-disrupt` on workers, no NodePool drain limit (`eda29b0`) | 27 ms | **2 min 19 s** | 20 of 20 `READY` | 0, 0 | 382, 0 failures | [run](raw/interruption/spot-interruption-20261215T042626Z/) |
| 04:46:46 | 45 s hold, `do-not-disrupt` removed (`207ac22`) | 46 ms | **1.4 s** | 20 of 20 `READY` | 0, 0 | 360, 0 failures | [run](raw/interruption/spot-interruption-20261215T044646Z/) |
| 14:20:38 | 120 s hold, `do-not-disrupt` kept, NodePool `terminationGracePeriod` 90 s (`89a1436`) | 70 ms | **2.2 s** | 20 of 20 `READY` | 0, 0 | 566, 4 failures | [run](raw/interruption/spot-interruption-20261215T142038Z/) |

**Problem diagnosed and solved.** In the first run, Karpenter tainted the interrupted node at once but did not drain it: the busy workers carried `karpenter.sh/do-not-disrupt`, which Karpenter also respects during an interruption drain. The replacement node was only requested 2 min 19 s after the notice, and the instance was terminated at 04:30:31, two minutes after the notice (`interrupted-instance.json`). Removing the annotation made the drain immediate (second run) but left busy workers open to consolidation. The final setup keeps the annotation and caps every drain with a 90 s NodePool `terminationGracePeriod`, equal to the workers' own grace period, so a drain sends `SIGTERM` at once while consolidation still skips busy nodes.

In the third run:

- Karpenter deleted the 3 busy worker pods on the interrupted node at the notice, with deletion deadlines 89 s later (`pods-watch.log`).
- The replacement node was in the other zone.
- The 3 jobs from the interrupted node reached `READY` at 14:26:15, about 184 s after the notice, including the 120 s hold.
- After the last asset reached `READY` at 14:34:17, KEDA removed the workers and Karpenter removed both remaining nodes. The sampler recorded zero worker nodes at 14:38:29.

The stopping workers handed their jobs back at 60 s and the replacement workers claimed them 63 s after the notice. Those two times come from the worker logs read during the run, which were not saved to a file.

## Consolidation with busy workers

While the third run's jobs ran down, Karpenter recorded `DisruptionBlocked` on the two remaining Spot nodes' NodeClaims 8 and 7 times between 14:23 and 14:36, each citing the `do-not-disrupt` annotation on a worker pod, and evicted no worker. These events are in the Kubernetes event dumps, which stay in the private evidence bucket because of their size. At the default log level, the events show Karpenter refusing to disrupt the nodes, not whether it had chosen either one for consolidation.

## API availability

| Check | Result |
|---|---|
| Third run, 1 API replica | 4 of 566 probes failed between 14:31:31 and 14:31:52: three timeouts and one `503` |
| Node drain, 2 API replicas spread across nodes | **598 of 598 probes returned 200** between 15:00:00 and 15:09:59, once a second, median 82 ms, slowest 165 ms |

**Problem diagnosed and solved.** Both system nodes had started in one zone. The node group's activity log ([`system-nodegroup-activities.json`](raw/interruption/spot-interruption-20261215T142038Z/system-nodegroup-activities.json)) shows 13 failed launches of an `m6i.large` with `InsufficientInstanceCapacity` between 14:15:40 and 14:28:11, a successful launch at 14:30:19, and the termination of one of the original nodes at 14:30:27. That node ran the only API pod, and the probe failures followed. AZ rebalancing does not respect PodDisruptionBudgets, so the fix had to survive an unplanned node loss: the API now runs 2 replicas spread across nodes, behind the load balancer's readiness gate, with a pre-stop sleep and a PodDisruptionBudget for planned drains. The drain test afterwards kept every probe at 200. Its folder holds every probe, the PodDisruptionBudgets and the API pod specs: [node drain](raw/interruption/node-drain-20261215T150000Z/).

## Scope

The 50-file burst placed every Spot node in one zone. The first run also logged a second interruption message for another worker node at 04:36:43, after its queue had emptied; the FIS record shows one action, and this report does not attribute that message. The Kubernetes event dumps for the third run and the node drain (3.5 MB together) are in the private evidence bucket only.
