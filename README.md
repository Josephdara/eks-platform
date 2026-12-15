# eks-platform

I built a rebuildable EKS platform on AWS with Terraform and Argo CD, and it runs an event-driven media pipeline. One command creates the network, the cluster and everything Argo CD manages from Git. Another tears it all down and proves nothing was left behind. Users sign in with Amazon Cognito and reach the API over HTTPS through an Application Load Balancer. Uploads go straight to S3, EventBridge routes each one to an SQS queue, and a worker scans it with ClamAV, makes a thumbnail or video poster, and records the result in DynamoDB. Workers run on Spot instances: KEDA scales them from zero on queue depth, and Karpenter launches a node only when a worker needs one, then removes it once the queue is empty. Interrupted work is recovered through leases, a dead-letter queue and a reconciler, and I tested each recovery path on the running cluster, including a real Spot interruption.

If you want to run it yourself, start with the [runbook](docs/RUNBOOK.md).

## Results

### Platform

| Check | Result |
|---|---|
| Rebuild from nothing with 4 Argo CD Applications, from approving the plan to every Application `Synced` and `Healthy` | **898 s** (about 15 minutes) |
| ...of which Terraform, until both nodes were `Ready` | 806 s |
| ...of which installing Argo CD and syncing its Applications, including the media workload | 92 s |
| Rebuild from nothing with 6 Applications, adding the AWS Load Balancer Controller and ExternalDNS | **1,289 s**: 983 s Terraform, 306 s Argo CD |
| Rebuild from nothing with 9 Applications, adding Karpenter, KEDA and the Spot NodePool | **987 s**: 881 s Terraform, 106 s Argo CD |
| Latest rebuild from nothing, 9 Applications | **830 s**: 717 s Terraform, 113 s Argo CD. No Spot node started at bootstrap. |
| Bootstrap on a cluster that already existed | 79 s |
| Disposable resources created and destroyed per cycle | 57 and 57 |
| Latest teardown with the orphan check | Clean on all 14 resource checks, no Spot instances, launch templates or instance profiles left |
| Retained resources through each rebuild | 76, and `terraform plan` reports no changes |
| Cost pipeline: CUR 2.0 export to Glue crawler to Athena | Working. The crawler built one 33-column table in 40 s, and both test queries succeeded, scanning 2,658 and 4,034 bytes. |

The scripts don't record teardown time. Each teardown took about 10 minutes. The 9-Application rebuild finished sooner than the 6-Application one: Terraform took 102 s less and Argo CD 200 s less.

### Scaling on Spot

Every run started cold: no worker pods and no Spot nodes. Two test users uploaded real JPEG and MP4 files through the API, and a sampler recorded pods, nodes, queue depth and API health every 2 seconds.

| Check | Result |
|---|---|
| Smoke run, 3 files | Scaled from 0 to 1 worker on one `c7i-flex.large` Spot node. All 3 `READY` with valid thumbnails, 62 s from upload to `READY`. Back to zero nodes 340 s after the start. |
| Burst, 50 files from 2 users | Scaled from 0 to 10 workers on 3 Spot nodes (`c7i-flex.large`, `m7i.large`, `m7i.xlarge`), then back to 0. **50 of 50 `READY`**, every thumbnail a valid JPEG, 0 duplicates, 0 messages in the DLQ. |
| ...upload to `READY` | p50 81.1 s, p95 85.7 s, max 85.9 s |
| ...cold start | First worker pod created at 21.6 s, first Spot node at 44.6 s, `Ready` at 55.6 s, worker ready with clamd answering at 75.6 s, first asset `READY` at 76.6 s |
| ...drain and scale-in | Queue empty at 114 s. Zero worker nodes at 347 s. |
| API during the burst | 229 health probes, 0 failures, slowest 161 ms. The API runs on the On-Demand system nodes, apart from the Spot workers. |
| Spot nodes | Encrypted 40 GiB gp3 volume, IMDSv2 required with a hop limit of 1, cost tags applied, pinned AL2023 AMI |

Upload to `READY` in a cold run is mostly startup. A warm worker processes a file in a few seconds, as the pipeline table below shows.

### Spot interruption drill

AWS Fault Injection Service sent a real Spot interruption notice to one worker node during a 20-file burst. A drill switch held each job for 120 s, longer than the 60 s a stopping worker keeps a job, so the jobs on that node had to be handed to other workers.

| Check | Result |
|---|---|
| Notice to node tainted | 70 ms. Karpenter read the notice from its interruption queue and stopped new pods landing on the node. |
| Busy workers told to stop | At the notice. Workers carry `karpenter.sh/do-not-disrupt`, and the NodePool's 90 s `terminationGracePeriod` overrides it: Karpenter deleted the 3 busy pods at once, granting each 89 s of its 90 s grace period. |
| Notice to replacement node requested | **2.2 s**, a Spot node in the other zone |
| Jobs handed back | Each stopping worker released its job at 60 s. Workers on the replacement node claimed all 3 assets 63 s after the notice, and they were `READY` about 184 s after it, including the 120 s hold. |
| Records against S3 | Each record publishes the new attempt's keys. Two evicted workers had written outputs under their own attempt prefix after giving up the lease, and no record references them. |
| Assets | **20 of 20 `READY`**, valid thumbnails, 0 duplicates, 0 messages in the DLQ |

An earlier run held each job for 45 s, so the busy workers finished their own jobs 25 to 27 s after the notice. The replacement node was requested 1.4 s after the notice, and 360 API probes all succeeded. Upload to `READY` in the drill runs is not comparable with the burst, because each job was held on purpose.

### Consolidation with workers running

While the drill's jobs ran down, Karpenter recorded `DisruptionBlocked` on the two remaining Spot nodes 8 and 7 times over 12 minutes, each citing the `do-not-disrupt` annotation on a worker pod. It evicted no worker. KEDA removed the workers once the queue was empty, and Karpenter then removed both nodes as `Empty`. The last node was gone 4 min 18 s after the final asset reached `READY`. The events show Karpenter refusing to disrupt nodes with workers on them; at the default log level they do not show whether it had chosen either one for consolidation.

### API availability

| Check | Result |
|---|---|
| During the drill burst, with 1 API replica | 4 of 566 health probes failed over 21 s: three timeouts and one `503`. The node group's AZ rebalancing replaced the system node running the API. See the problem entry below. |
| Draining a system node, with 2 API replicas spread across nodes | **598 of 598 probes returned `200`** over 10 minutes, once a second, covering the drain, the API pod moving and the uncordon. Median 82 ms, slowest 165 ms. |

The drain is the closest test I can run on demand. AZ rebalancing itself ignores PodDisruptionBudgets, so the protection there is the second replica on another node.

The experiment can only interrupt instances tagged with the worker NodePool. The IAM policy simulator confirmed its role is denied on an untagged instance, on an instance from another pool, and for `TerminateInstances`.

### Edge and sign-in

| Check | Result |
|---|---|
| HTTPS | Every drill request went to `https://api.eks.josephdara.com` with curl's certificate and hostname checks on. The load balancer listens on 443 only, with a TLS 1.3 and 1.2 policy, and its security group allows one admin address. |
| Self-service sign-up | Refused by Cognito with `NotAuthorizedException` |
| Tokens the API must refuse | **6 of 6 got 401**: no token, an ID token, an access token from another app client, one from another user pool, one with an altered signature, and a malformed token |
| Two test users | Each uploaded an image, saw only their own asset in the list, and downloaded their own thumbnail (200, a valid JPEG) |
| Cross-user access | **4 of 4 got 404**: each user asking for the other's status and thumbnail |
| Ownership in the data | Each record's owner is the user's Cognito `sub`, the upload key sits under that `sub`, and each downloaded thumbnail's SHA-256 matched the object in S3 |

### Recovery drills

Each drill ran on the live cluster against real AWS services. Drill switches in the worker's config, set through Git, made a worker pause, hold a job longer or treat the scanner as down. Steps done by hand are named in the table.

| Drill | What I did | Result |
|---|---|---|
| Stale attempt | Paused worker A for 240 s after it wrote its outputs and before it published | Worker B claimed the asset 120 s after A (the 90 s lease plus a 30 s margin) and published `READY`. A woke, found it had lost its lease and did not publish. A replay of the original event was discarded. The API served the exact object B published. |
| Duplicate during a long job | Held one job for 480 s, more than five lease periods, and sent a duplicate event | Heartbeats kept one lease for the whole job. The other worker deleted the duplicate without claiming. One attempt, `READY`, the pending TTL gone after the claim and at `READY`, nothing in the DLQ. |
| Malware | Uploaded the EICAR test file as an image | `REJECTED` with reason `malware` 0.25 s after the claim, no outputs, upload tagged for cleanup. A replay left it `REJECTED`. |
| Scanner outage | Marked the scanner as down | 5 receives with backoff of 30, 60, 120 and 240 s, then the DLQ. The reconciler set `FAILED` and the API reported `FAILED` before redrive. With the scanner back, a worker claimed the redriven message and reached `READY` 0.5 s later. A stale copy sent to the DLQ afterwards was reconciled as `terminal` and discarded on redrive, so `READY` held. |
| Oversized uploads | Sent 10,485,761 bytes, one over the image limit, through the upload form and directly to `incoming/` with admin credentials | S3 refused the form upload with `400 EntityTooLarge`. The direct write was `REJECTED` with reason `size` by the `HeadObject` check 65 ms after the claim, with no scan or decode logged. |
| Scale in during a job | Scaled the worker from 2 to 1 replica through Git during a 240 s job. By hand: a deletion-cost annotation so the busy pod was the one removed. | The pod got `SIGTERM`, finished and published `READY` 3 min 39 s later, and exited at 3 min 41 s, inside the 300 s grace period. One claim; the other pod logged nothing for the asset. |
| Database writes denied | By hand: an IAM deny on the worker's DynamoDB writes, then two uploads | Each message failed its claim 5 times, 300 s apart, and reached the DLQ with the record still `PENDING`. With the deny removed, the reconciler set one asset `FAILED`, bound its upload version and removed its TTL. During a 120 s reconciler pause, a worker claimed the other asset: the claim was kept, and the reconciler reported `changed-meanwhile` and refused to give a `ready` verdict. A second run gave `ready`. After redrive both assets were `READY`. |
| Teardown | Ran `down.sh` after the drills | 40 resources destroyed, clean on all 14 orphan checks, no DNS records left by ExternalDNS, the certificate kept, the `retained/` plan unchanged, every queue empty |

These drills ran before the workers moved to Spot, with a 300 s grace period. The grace period is now 90 s, so shutdown fits inside the 2-minute Spot warning; the interruption drill above tested it.

### Media pipeline on the cluster

| Check | Result |
|---|---|
| Checks on the running cluster | **16 of 16 passed** |
| Pods | Admitted under Pod Security `restricted`, running the exact image digests pinned in Git, 0 restarts |
| Workload identity | Both pods got AWS credentials from EKS Pod Identity. The worker's role was refused when it tried to write to `incoming/`. |
| Image upload to `READY` | 2 s for a 1080p JPEG; 2.7 s for a 40-megapixel PNG |
| Video upload to `READY` | 1 s for a 5 s 720p MP4; 5.8 s for a 60 s 1080p MP4 of 47 MiB |
| Upload forms | Refused for any other key (403). A form reused for two files bound exactly one version, and the worker processed that version. |
| Bad input | A file over the size limit was rejected before download. A file with the wrong bytes was rejected by type. |
| Event routing | 8 uploads, 8 rule matches, 8 queue messages, 0 failed deliveries. The 10 output objects the worker wrote created no work. All queues and dead-letter queues ended empty. |
| Memory, measured per container | clamd 1,245 MiB peak, worker 208 MiB, API 68 MiB |

These checks ran before sign-in existed, with every request acting as one test owner.

### Raw results

Raw results are in my private evidence bucket. Each bootstrap file holds the run's timings, Kubernetes version, Git revision and every Application's status. The media pipeline file holds every check with its verdict and detail, the pod checks and the memory measurements. Each cost file holds an Athena query's full output. The drill files hold every check with its verdict, and the server-side notes hold the log times, record states and checksums behind them. `VOID-RUNS.txt` names three results files that are not evidence and says why.

- `s3://eks-platform-evidence-<account-id>-us-east-1/bootstrap/bootstrap-20261212T192216Z.json` (bootstrap on an existing cluster)
- `s3://eks-platform-evidence-<account-id>-us-east-1/bootstrap/bootstrap-20261214T031035Z.json` (rebuild from nothing with the media workload)
- `s3://eks-platform-evidence-<account-id>-us-east-1/bootstrap/bootstrap-20261214T181506Z.json` (rebuild from nothing with the load balancer controller and ExternalDNS)
- `s3://eks-platform-evidence-<account-id>-us-east-1/phase2/phase2-checks-20261214T031316Z.json` (media pipeline checks and measurements)
- `s3://eks-platform-evidence-<account-id>-us-east-1/phase3/` (edge, sign-in and recovery drills, one client file and one server-side note per drill)
- `s3://eks-platform-evidence-<account-id>-us-east-1/bootstrap/bootstrap-20261215T033459Z.json` (rebuild from nothing with Karpenter and KEDA)
- `s3://eks-platform-evidence-<account-id>-us-east-1/scaling/` (the smoke run and the 50-file burst: every upload, every asset's final record, the 2-second samples, the health probes and a summary)
- `s3://eks-platform-evidence-<account-id>-us-east-1/drills/` (the Spot interruption runs, with the same files plus the FIS experiment record and the Karpenter log; the 120 s run also holds the Kubernetes events, the pod watch logs and the system node group's scaling activity)
- `s3://eks-platform-evidence-<account-id>-us-east-1/bootstrap/bootstrap-20261215T141856Z.json` (latest rebuild from nothing)
- `s3://eks-platform-evidence-<account-id>-us-east-1/drills/node-drain-20261215T150000Z/` (the drain test: every probe, the events, the PodDisruptionBudgets and the API pod specs)
- `s3://eks-platform-evidence-<account-id>-us-east-1/measurements/measurements-20261213T214311Z.json` (first clamd sizing and Pod Identity check)
- `s3://eks-platform-evidence-<account-id>-us-east-1/cost/cur-by-service-and-project-2026-12-athena-252b468f-4b18-4c12-ac5d-4d748f120a30.csv` (cost by service and `project` tag)
- `s3://eks-platform-evidence-<account-id>-us-east-1/cost/cur-line-item-types-2026-12-athena-dacff04d-f277-4ad4-ba1b-4200e0010173.csv` (usage and credit lines)

## What I built

- **Three Terraform roots, split by lifetime.** `bootstrap/` holds the state bucket. `retained/` holds what survives between sessions: a KMS key, ECR repositories, a Route 53 zone, an evidence bucket, a CUR 2.0 cost export queried with Athena, the media pipeline's data layer, the Cognito user pools, the API's certificate, the workload roles, the Spot node role and the interruption experiment. `platform/` holds the VPC, NAT gateway, EKS cluster, the load balancer's security group, Pod Identity associations, and Karpenter's instance profile and interruption queue, and is destroyed after every session.
- **Remote state** in S3 with native locking, versioning and encryption. The Terraform code holds no account IDs or bucket names.
- **An EKS 1.37 cluster** on the standard support price, with access entries instead of the `aws-auth` ConfigMap, a public endpoint limited to one IP, IMDSv2 with a hop limit of 1 on every node, and pinned managed add-ons.
- **GitOps from the first minute.** A script installs Argo CD once, and Argo CD then manages its own upgrades, every add-on and the media workload from `gitops/`. A release is a Git change to an image digest.
- **A public edge with a narrow door.** The AWS Load Balancer Controller creates an internet-facing ALB for the API Ingress, using an ACM certificate validated through Route 53. ExternalDNS publishes the hostname and removes it when the Ingress goes. The ALB's security group comes from Terraform and admits only the admin address.
- **An API that survives losing a node.** Two replicas, spread across the system nodes per release, behind the load balancer's readiness gate, with a PodDisruptionBudget and a short pre-stop sleep so a stopping pod keeps serving while the load balancer drains it.
- **Sign-in with Amazon Cognito.** Self-service sign-up is off and test users are created by an administrator. The API accepts only access tokens from one app client, checks the signature against the pool's published keys, and checks issuer, `token_use`, `client_id` and expiry. Every record and key is scoped to the token's `sub`, so another user's asset returns 404.
- **An event-driven data layer** that outlives the cluster: an S3 bucket encrypted with the KMS key, a DynamoDB table, an EventBridge rule, an SQS work queue, and dead-letter queues for both the work and the event delivery, with an alarm on failed deliveries.
- **Workers on Spot, scaled from zero.** KEDA reads the work queue's depth with its own read-only role and runs one worker per 5 messages, up to 24, and none when the queue is empty. Karpenter launches Spot nodes from c, m and r instance types of generation 6 or newer, capped at 16 vCPUs, behind a taint only workers tolerate. It reads Spot interruption, rebalance, health and state-change events from an SQS queue, drains a node as soon as its notice arrives, and removes empty nodes after 60 s. Consolidation leaves nodes with workers on them alone, and every drain is capped at 90 s.
- **Recovery for interrupted work.** A claim is one conditional DynamoDB write that sets a 90 s lease. Heartbeats renew it, a lost lease lets another worker take over, and a stale worker cannot publish. A worker finishes its job on `SIGTERM` within a 90 s grace period, inside the 2-minute Spot warning, or hands the message back at 60 s. After 5 failed receives a message lands in the DLQ, and a reconciler marks the asset `FAILED` only where it can prove retries are exhausted, before an operator redrives.
- **Least-privilege workload identity.** Each pod gets its own IAM role through EKS Pod Identity. The roles trust only their own service account in this cluster. S3 permissions are split by prefix, the reconciler cannot delete or redrive messages, and ExternalDNS may only change address and TXT records in one zone.
- **Hardened containers.** Both images are built from digest-pinned bases with hash-locked dependencies, run as a non-root user with a read-only root filesystem, and pass smoke tests before they are pushed. ClamAV runs beside the worker as a native sidecar.
- **A repeatable load test and fault injection.** `scripts/burst.py` uploads a mix of images and videos as two users, records the cluster every 2 seconds and writes a summary. An AWS FIS experiment template sends a real Spot interruption to one worker node, and its role can touch nothing else.
- **Ordered teardown and an orphan check** that deletes the Ingress first and waits for the load balancer, its target groups, security groups and DNS records to go, removes Karpenter's NodePools and waits for their nodes, then looks for leftover instances, load balancers, target groups, network interfaces, security groups, volumes, launch templates, instance profiles, NAT gateways, Elastic IPs, VPCs, log groups and DNS records.
- **Cost controls:** a $50 budget alert created before anything else, short log retention, ECR lifecycle rules, S3 lifecycle rules that expire each upload a day after the worker finishes with it, an Athena scan limit, cost allocation tags, and EKS split cost allocation that divides each node's cost across its pods by their resource requests.

The running platform costs about $0.38 per hour at list prices, of which the load balancer and its public IPv4 addresses add about $0.03. The API runs on the existing nodes. Workers add Spot node hours only while there is queued work: in the 50-file burst, the last Spot node was gone 347 s after the first upload. While the platform is down, the retained resources cost about $1.70 per month.

## Problems I diagnosed and solved

**ClamAV's memory limit was sized from the wrong input.** I first sized clamd from scans of 50 MiB random files, which peaked at 1,015 MiB, and set 1,280 MiB. On the cluster, the largest accepted inputs pushed it to 1,245 MiB, 97 percent of the limit. Measuring each input alone on a fresh pod showed the 40-megapixel PNG set the peak (1,236 MiB), not the 47 MiB video (1,009 MiB). I raised the limit to 1,600 MiB through Git, Argo CD rolled it out, and the run was repeated against the new limit. Sizing now uses the largest accepted file of each type, measured on the cluster.

**The type check hid the malware scanner.** ClamAV only detects the EICAR test file at byte 0, so an EICAR upload was rejected by the type check before the scanner saw it, and the malware path could not be tested end to end. The worker now scans every upload before it checks the type, so nothing reaches a parser unscanned. An EICAR upload through the pipeline was then `REJECTED` with reason `malware`. The image build still runs the real clamd and fails unless EICAR and an over-limit file are both reported.

**The API and the cluster stopped answering partway through testing.** Requests to the load balancer and to the Kubernetes API timed out with no error. Both allow a single `/32`, and my public IP had changed. Updating `admin_cidr` and applying `platform/` changed 2 resources in 1 min 15 s, and both answered again. The drill scripts now check `/healthz` first and stop with a message that names `admin_cidr`, and every request has a timeout, so a changed IP shows up as a clear stop instead of a hang.

**The image library still accepted formats I never meant to support.** libvips' untrusted-loader switch left GIF, TIFF, HEIF and PPM decoding enabled. The worker now blocks every loader and re-enables only JPEG, PNG and WebP, and the image build fails if a GIF is not refused.

**A dependency shipped no binary wheel.** Newer pyvips releases are source-only, and the older wheel lacked the call that blocks loaders. The image now builds pyvips from a hash-pinned source archive with hash-pinned build tools, and every other package must come as a hashed wheel.

**The EKS console showed no Kubernetes objects.** The cluster only grants access through explicit access entries, and the root user has none. Console work now goes through the `bootstrap` IAM user and a role switch to `terraform-admin`, the same identity Terraform uses, and the runbook covers it.

**The Argo CD install stalled.** `helm upgrade --install` with Helm 4.2.1 sat silent well past its 10-minute timeout. The cluster's audit log showed Helm's last request was the cleanup step before the chart's pre-install hook, with nothing after it. I changed the bootstrap to render the chart with `helm template` and apply it with server-side apply, and let Argo CD adopt the objects. The bootstrap no longer depends on Helm's hook handling, and there is no Helm release left in the cluster to go stale.

**One availability zone had none of the node types.** `use1-az3` offers none of the m7i, m6i or t3 large instance types. Subnets are now pinned by zone ID to `use1-az1` and `use1-az2`, which also avoids the trap that zone names map to different physical zones in every account.

**Karpenter could not launch Spot instances.** The first worker node failed with `AuthFailure.ServiceLinkedRoleCreationNotPermitted`. EC2 creates the `AWSServiceRoleForEC2Spot` service-linked role by itself only when Spot is requested from the console, and this account had never done that. Terraform in `retained/` now creates the role, and the next launch succeeded. A fresh account gets it with the rest of the retained resources, and the runbook covers the error.

**A Spot interruption did not drain the busy node.** In the first interruption drill, Karpenter tainted the node within a second of the notice but did not evict the worker, which kept taking new jobs until EC2 reclaimed the instance. The replacement node was requested 2 min 19 s after the notice. The cause was the `karpenter.sh/do-not-disrupt` annotation on the worker pods: Karpenter respects it while draining, and the NodePool set no `terminationGracePeriod` to override it. Removing the annotation fixed the drain, and the repeat drill requested the replacement 1.4 s after the notice, but it also left busy workers open to consolidation. The final fix keeps the annotation and gives the NodePool a 90 s `terminationGracePeriod`. Karpenter deletes a pod at the node's deadline minus the pod's grace period, and both are 90 s, so a drain sends `SIGTERM` at once while consolidation still skips busy nodes. The 120 s drill confirmed both: busy workers stopped at the notice, and consolidation was blocked until no worker was left on the nodes.

**A node replacement took the API down for 21 seconds.** During the 120 s drill, both system nodes had started in one zone. The node group's AZ rebalancing tried three times to launch an `m6i.large` in the other zone, hit `InsufficientInstanceCapacity`, succeeded on the fourth try and then terminated a node to return to two. That node ran the only API pod, and 4 health probes failed. The EKS documentation says PodDisruptionBudgets are not respected during AZ rebalancing, so the fix had to survive an unplanned node loss: the API now runs 2 replicas spread across nodes, behind the load balancer's readiness gate so a new pod takes traffic only once the target group reports it healthy, with a 15 s pre-stop sleep and a PodDisruptionBudget for planned drains. A drain of one system node afterwards kept all 598 probes at `200`.

**The spread rule put both API pods on one node.** The first rollout of the 2-replica API scaled the old release up while starting the new one, and the spread rule counted the old release's pod on the other node, so both new pods landed together. The rule now counts only pods of the same release (`matchLabelKeys: [pod-template-hash]`) and only nodes the API can use (`nodeTaintsPolicy: Honor`), so Spot workers and a cordoned node no longer count as free slots. The next rollout placed one pod on each node, and the drain moved the evicted pod to the other node.

**Every bootstrap briefly launched a Spot node.** Argo CD created the worker Deployment with the default of 1 replica before KEDA took over, so Karpenter started a node for a worker that had no work. The Deployment is now created at 0 replicas, and the media Application ignores the replica count, so a sync never resets what KEDA set. After the change synced to the running cluster, the worker stayed at zero.

**The load test could not reach the API from my laptop.** The python.org build of Python on macOS ships without system certificates, so every HTTPS call failed with `CERTIFICATE_VERIFY_FAILED`. The runbook's commands now set `SSL_CERT_FILE`, and the troubleshooting section names the error.

**Cost allocation tags were inactive.** The `project`, `env` and `repo` tags were on resources but not active for billing, so cost reports could not group by them. Terraform now activates them, so a fresh account gets them automatically.

**Free Tier credits hid the real cost.** My first Athena query showed EC2, EKS, KMS, S3 and VPC usage cancelled out by untagged negative lines. Grouping by line item type showed they were `Credit` lines labelled AWS Free Tier, matching each service's usage to the cent. Cost reports now use `Usage` line items only, so they show what the platform costs without credits, and list credits separately. That keeps figures like cost per 1,000 assets honest after the credits run out.

## Repository

| Path | What it holds |
|---|---|
| [`architecture.md`](architecture.md) | How the platform fits together, and the design decisions |
| [`docs/RUNBOOK.md`](docs/RUNBOOK.md) | Setup, start, stop, building images, signing in, recovery procedures and troubleshooting |
| [`docs/GUIDE.md`](docs/GUIDE.md) | What each component does and why it's configured that way |
| `bootstrap/`, `retained/`, `platform/` | Terraform roots |
| `app/api/`, `app/worker/` | The media API, the worker and reconciler, with their Dockerfiles and locked dependencies |
| `gitops/` | Argo CD bootstrap, Applications and the media workload manifests |
| `scripts/` | `up.sh`, `down.sh`, `check-orphans.sh`, the two image build scripts, and `burst.py` for load tests |

## Scope

This covers the infrastructure, cluster, GitOps bootstrap, teardown, cost reporting, the edge and sign-in, the media pipeline with its recovery paths, and Spot scaling with KEDA and Karpenter. Measured but not yet addressed: the 50-file burst placed every Spot node in one zone, a cold start takes about 76 s to the first `READY` asset, the stale-attempt drill's step of running 2 worker replicas needs reworking now that KEDA sets the count, the system node group still runs 2 `m6i.large` nodes while its pods request 1.57 vCPU and 2.3 GiB, and after a drain both API pods stay on one node until the next rollout. Signed releases, observability, per-pod cost figures, a fallback when one zone lacks node capacity, and cleanup of outputs from attempts that never published come next. The drill notes record what each drill could not observe directly. Full results are in the files listed above.
