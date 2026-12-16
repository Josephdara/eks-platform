# Media pipeline, 13 and 14 December 2026

The first image and video through the pipeline, the checks around them, and the memory measurements that sized ClamAV.

## Results

**16 of 16 checks passed** on the cluster on 2026-12-14, at Git revision `5538dc2`. File: [pipeline-checks-20261214T031316Z.json](raw/pipeline/pipeline-checks-20261214T031316Z.json)

| Check | Result |
|---|---|
| Pod Security | Namespace `media` enforces `restricted`, and both pods were admitted |
| Images | Running image IDs equal the digests pinned in Git for the API, clamd and the worker |
| Workload identity | Pod Identity credentials injected into the API and worker pods |
| Startup order | The clamd sidecar started first, and the worker started after clamd's startup probe passed |
| Restarts | 0 |
| Image upload | Upload to `READY` in 2 s. A 512x288 thumbnail and metadata for the 1920x1080 JPEG, downloaded through the API from the published keys. |
| Video upload | Upload to `READY` in 1 s. A 512x288 poster and metadata for the 5 s 1280x720 H.264 MP4. |
| Asset list | Both assets `READY`, with the same outputs as their status |
| Upload form, other key | Refused by S3 with 403: the form's `eq` condition on the key |
| Upload form reused for two files | One version bound. The worker claimed and scanned that version, and the published thumbnail and metadata came from it. Both versions were tagged for cleanup. |
| 50 MiB + 1 byte written straight to `incoming/` | `REJECTED`, reason `size`, from the `HeadObject` check |
| `.jpg` sent as `image/jpeg` whose bytes are not an image | `REJECTED`, reason `type` |
| Worker writing to `incoming/` | `AccessDenied` for the worker's role, 0 objects created |
| Cleanup tags | On the source version of every `READY` and `REJECTED` asset |
| Lifecycle | Tagged `incoming/` versions expire after 1 day, backed by a 30-day prefix rule and a delete-marker rule |
| Outputs create no work | 8 uploads, 8 rule matches, 8 deliveries, 0 failed, 8 queue messages. The 10 objects the worker wrote to `processed/` created no messages. |

## Memory and sizing

| Measurement | clamd | Worker | API |
|---|---|---|---|
| After startup | 964 MiB peak | 57 MiB peak | 62 MiB |
| After the largest accepted inputs | 1,245 MiB peak | 208 MiB peak | 68 MiB peak |
| Limit at the time | 1,280 MiB | 1,024 MiB | 256 MiB |

Measured per container from cgroup `memory.peak`. The largest accepted inputs were a 39.99-megapixel PNG (3,869,113 bytes, `READY` 2.7 s after upload) and a 60 s 1920x1080 H.264 MP4 (49,441,051 bytes, `READY` 5.8 s after upload).

**Problem diagnosed and solved.** The first sizing, on 2026-12-13, used scans of random 50 MiB files: clamd peaked at 1,015 MiB, and peak plus 25 percent gave a 1,280 MiB limit. On the cluster, the real inputs reached 1,245 MiB, 97 percent of that limit. Measured one at a time on a fresh pod, the PNG set the peak (1,236 MiB), not the video (1,009 MiB). The limit was raised to 1,600 MiB in Git (`20f6d0c`), Argo CD rolled it out, and the pod came back 2/2 ready with 0 restarts.

## First cluster measurements, 13 December

File: [measurements-20261213T214311Z.json](raw/pipeline/measurements-20261213T214311Z.json)

| Check | Result |
|---|---|
| clamd scans in the cluster | A clean file `OK`, EICAR found, a 52,428,800-byte file `OK`, and one byte more reported as `Heuristics.Limits.Exceeded.MaxFileSize` |
| Pod Identity | The API and worker each ran as their own role. The worker could write to `processed/` (stored with KMS and a bucket key) and was denied on `incoming/`. The API was denied on `processed/`. |
| Pod Identity agent | Requests 10m CPU and 32 MiB, measured use 1m and 8 MiB per pod |
| Worker image | 377 MiB compressed, pulled in 5.9 s |

These probes ran as temporary pods applied with `kubectl` and deleted afterwards, not through Git.

## Scope

These checks ran before sign-in existed, with every request acting as one test owner. Uploads with real users are in the [edge and recovery drills](2026-12-14-edge-and-recovery-drills.md).
