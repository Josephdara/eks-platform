# Evidence

Reports of what was measured on the platform, each with its results first and links to the raw files behind its figures. The raw files are copies of results kept in a private S3 evidence bucket, with the AWS account ID and a local path replaced. [`raw/MANIFEST.md`](raw/MANIFEST.md) lists each file's bucket key and the SHA-256 of the original and the copy.

| Report | What it covers |
|---|---|
| [Platform rebuild and teardown](2026-12-12-platform-rebuild-and-teardown.md) | Seven bootstrap runs with timings and Application states, and a teardown checked against 14 kinds of leftover resource |
| [Cost pipeline](2026-12-13-cost-pipeline.md) | The CUR 2.0 export, Glue crawler and Athena queries, and how Free Tier credits offset usage |
| [Media pipeline](2026-12-14-media-pipeline.md) | 16 checks on the first image and video through the pipeline, and the memory measurements that sized ClamAV |
| [Edge, sign-in and recovery drills](2026-12-14-edge-and-recovery-drills.md) | HTTPS and Cognito access checks, stale attempts, duplicates, malware, scanner outage, oversized uploads, scale-in and denied database writes |
| [Spot scaling and interruption](2026-12-15-spot-scaling-and-interruption.md) | Bursts from zero with KEDA and Karpenter, three FIS Spot interruptions, consolidation and API availability |

## Raw files

| Folder | Contents |
|---|---|
| [`raw/platform/`](raw/platform/) | One JSON record per bootstrap run |
| [`raw/pipeline/`](raw/pipeline/) | The pipeline checks and the first cluster measurements |
| [`raw/recovery/`](raw/recovery/) | Client and server-side files for each drill |
| [`raw/scaling/`](raw/scaling/) | Two burst runs: uploads, final asset records, 2-second samples, health probes and a summary |
| [`raw/interruption/`](raw/interruption/) | Three Spot interruption runs, with the FIS experiment record and the Karpenter log, and the node drain test |
| [`raw/cost/`](raw/cost/) | Two Athena query outputs |

## Kept in the bucket only

- Three Kubernetes event dumps, 3.5 MB together, from the third Spot interruption run and the node drain test.
- One `profile.json` per burst and interruption run. Each is repeated word for word inside the run's `summary.json`.
- Three drill runs that are not evidence: one ran while its script was being edited, and two ran before the drill switch they were meant to test had been changed.
