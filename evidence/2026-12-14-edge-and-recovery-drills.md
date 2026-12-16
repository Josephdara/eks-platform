# Edge, sign-in and recovery drills, 14 December 2026

Eight drills on the live cluster against real AWS services. Each has a client file, written by the script that drove it, and a server-side file with the log times, record states and checksums behind each verdict. Drill switches in the worker's config, set through Git, made a worker pause, hold a job or treat the scanner as down. Steps done by hand are named in each server file.

## Results

| Drill | Result | Verdicts | Files |
|---|---|---|---|
| 1. HTTPS and sign-in | Self-service sign-up refused. 6 of 6 bad tokens got 401: none, an ID token, another app client's, another user pool's, an altered signature and a malformed token. Each of two users saw and downloaded only their own asset, and got 404 for the other's status and thumbnail. | 23 PASS | [client](raw/recovery/drill1-20261214T183439Z.txt), [server](raw/recovery/drill1-server-20261214T183439Z.txt) |
| 2. Stale attempt | Worker A paused 240 s after writing its outputs. Worker B claimed the asset 120 s after A and published `READY`. A woke, found it had lost its lease and did not publish. A replay of the original event was discarded. The API served the object at B's prefix. | 5 PASS | [client](raw/recovery/drill2-20261214T184420Z.txt), [server](raw/recovery/drill2-server-20261214T184420Z.txt) |
| 3. Duplicate during a long job | One job held for 480 s under one lease renewed by heartbeats. The duplicate event was deleted by the other worker without a claim. One attempt, the pending TTL attribute gone after the claim and at `READY`, nothing in the DLQ. | 7 PASS | [client](raw/recovery/drill3-20261214T190204Z.txt), [server](raw/recovery/drill3-server-20261214T190204Z.txt) |
| 4a. Malware | The EICAR test file uploaded as an image was `REJECTED` with reason `malware` 0.25 s after the claim, with no outputs and the upload tagged for cleanup. A replay left it `REJECTED`. | 11 PASS across 4a and 4b | [client](raw/recovery/drill4-malware-20261214T191239Z.txt), [server](raw/recovery/drill4-server-20261214.txt) |
| 4b. Scanner outage | 5 receives, 30, 60, 120 and 240 s apart, then the DLQ. The reconciler set `FAILED` and the API reported it. With the scanner restored, the redriven message reached `READY` 0.5 s after its claim. A stale copy sent to the DLQ afterwards was reconciled as terminal and discarded on redrive, and `READY` held. | (above) | [client](raw/recovery/drill4-outage-20261214T191914Z.txt), status [before](raw/recovery/drill4-status-20261214T202103Z.txt), [`FAILED`](raw/recovery/drill4-status-20261214T202204Z.txt) and [after](raw/recovery/drill4-status-20261214T202545Z.txt) redrive |
| 5. Oversized uploads | 10,485,761 bytes, one over the image limit. S3 refused the form upload with `400 EntityTooLarge`. The same size written directly to `incoming/` with admin credentials was `REJECTED` with reason `size` 65 ms after the claim. | 10 PASS | [client](raw/recovery/drill5-20261214T202931Z.txt), [server](raw/recovery/drill5-server-20261214T202931Z.txt) |
| 6. Scale in during a job | Workers scaled from 2 to 1 through Git during a 240 s job. The busy pod got `SIGTERM`, published `READY` and exited 3 min 41 s later, inside its 300 s grace period. One claim, and nothing logged for the asset by the other pod. | 5 PASS | [client](raw/recovery/drill6-20261214T203625Z.txt), [server](raw/recovery/drill6-server-20261214T203625Z.txt) |
| 7. Database writes denied | Each of two messages failed its claim 5 times, 300 s apart, and reached the DLQ with its record still `PENDING`. With the deny removed, a paused reconciler run set one asset `FAILED`, bound its version and removed its TTL. A worker claimed the other asset during the 120 s pause: the claim was kept, and the reconciler reported `changed-meanwhile` with a `not-ready` verdict. A second run gave `ready`, and after redrive both assets were `READY`. | 7 PASS | [upload](raw/recovery/drill7-upload-20261214T204923Z.txt), [server](raw/recovery/drill7-server-20261214.txt), [status](raw/recovery/drill7-status-20261214T212325Z.txt) |
| 8. Teardown | See the [platform report](2026-12-12-platform-rebuild-and-teardown.md). | 9 PASS | [file](raw/recovery/drill8-teardown-20261214T215500Z.txt) |

No drill recorded a failed verdict.

## Steps done by hand

- Drill 6: a `pod-deletion-cost` annotation so the busy pod was the one removed, and an Argo CD refresh so the change in Git was picked up at once.
- Drill 7: an inline IAM policy denying the worker's DynamoDB writes, deleted afterwards, and a reconciler Job with a 120 s pause before its update.
- Drills 4 and 7: the redrive, with SQS `start-message-move-task`.

## Problem diagnosed and solved

Requests to the load balancer and the Kubernetes API timed out before drill 1. Both admitted a single `/32`, and the admin's public IP had changed. Updating `admin_cidr` and applying `platform/` changed 2 resources in 1 min 15 s, and `/healthz` answered 200 again. The [runbook](../docs/RUNBOOK.md) covers updating `admin_cidr` when the address changes.

## What each drill could not observe

The server files record these limits:

- Drill 2: the stale attempt's unpublished thumbnail is byte-identical to the published one, because the input and processing are the same. The record pointing at B's key is the evidence of which attempt was published.
- Drill 3: the record outliving its original expiry was not observed over time. It was checked as the TTL attribute being removed at the claim and absent at `READY`.
- Drill 5: "rejected before download" rests on the code order and the absence of scan and decode log lines. S3 data-event logging was not on.
- Drill 6: the scan ran before `SIGTERM`, so the run does not show the clamd sidecar staying available during a drain.

## Scope

These drills ran with a fixed number of workers on the On-Demand system nodes and a 300 s grace period. Spot interruption with the 90 s grace period is in the [Spot scaling and interruption report](2026-12-15-spot-scaling-and-interruption.md). Three earlier runs that are not evidence are listed in the [index](README.md).
