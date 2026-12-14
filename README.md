# eks-platform

I built a rebuildable EKS platform on AWS with Terraform and Argo CD, and it runs an event-driven media pipeline. One command creates the network, the cluster and everything Argo CD manages from Git. Another tears it all down and proves nothing was left behind. Uploads go straight to S3, EventBridge routes each one to an SQS queue, and a worker scans it with ClamAV, makes a thumbnail or video poster, and records the result in DynamoDB.

If you want to run it yourself, start with the [runbook](docs/RUNBOOK.md).

## Results

### Platform

| Check | Result |
|---|---|
| Rebuild from nothing, from approving the plan to every Argo CD Application `Synced` and `Healthy` | **898 s** (about 15 minutes) |
| ...of which Terraform, until both nodes were `Ready` | 806 s |
| ...of which installing Argo CD and syncing its four Applications, including the media workload | 92 s |
| Bootstrap on a cluster that already existed | 79 s |
| Disposable resources created and destroyed per cycle | 34 and 34 |
| Latest teardown with the orphan check | Clean on all 13 resource checks |
| Retained resources through each rebuild | 50, and `terraform plan` reports no changes |
| Cost pipeline: CUR 2.0 export to Glue crawler to Athena | Working. The crawler built one 33-column table in 40 s, and both test queries succeeded, scanning 2,658 and 4,034 bytes. |

The scripts don't record teardown time. Each teardown took about 10 minutes.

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

Raw results are in my private evidence bucket. Each bootstrap file holds the run's timings, Kubernetes version, Git revision and every Application's status. The media pipeline file holds every check with its verdict and detail, the pod checks and the memory measurements. Each cost file holds an Athena query's full output.

- `s3://eks-platform-evidence-<account-id>-us-east-1/bootstrap/bootstrap-20261212T192216Z.json` (bootstrap on an existing cluster)
- `s3://eks-platform-evidence-<account-id>-us-east-1/bootstrap/bootstrap-20261214T031035Z.json` (rebuild from nothing with the media workload)
- `s3://eks-platform-evidence-<account-id>-us-east-1/phase2/phase2-checks-20261214T031316Z.json` (media pipeline checks and measurements)
- `s3://eks-platform-evidence-<account-id>-us-east-1/measurements/measurements-20261213T214311Z.json` (first clamd sizing and Pod Identity check)
- `s3://eks-platform-evidence-<account-id>-us-east-1/cost/cur-by-service-and-project-2026-12-athena-252b468f-4b18-4c12-ac5d-4d748f120a30.csv` (cost by service and `project` tag)
- `s3://eks-platform-evidence-<account-id>-us-east-1/cost/cur-line-item-types-2026-12-athena-dacff04d-f277-4ad4-ba1b-4200e0010173.csv` (usage and credit lines)

## What I built

- **Three Terraform roots, split by lifetime.** `bootstrap/` holds the state bucket. `retained/` holds what survives between sessions: a KMS key, ECR repositories, a Route 53 zone, an evidence bucket, a CUR 2.0 cost export queried with Athena, and the media pipeline's data layer. `platform/` holds the VPC, NAT gateway, EKS cluster and Pod Identity associations, and is destroyed after every session.
- **Remote state** in S3 with native locking, versioning and encryption. The Terraform code holds no account IDs or bucket names.
- **An EKS 1.37 cluster** on the standard support price, with access entries instead of the `aws-auth` ConfigMap, a public endpoint limited to one IP, IMDSv2 with a hop limit of 1 on every node, and pinned managed add-ons.
- **GitOps from the first minute.** A script installs Argo CD once, and Argo CD then manages its own upgrades, every add-on and the media workload from `gitops/`. A release is a Git change to an image digest.
- **An event-driven data layer** that outlives the cluster: an S3 bucket encrypted with the KMS key, a DynamoDB table, an EventBridge rule, an SQS work queue, and dead-letter queues for both the work and the event delivery, with an alarm on failed deliveries.
- **Least-privilege workload identity.** Each pod gets its own IAM role through EKS Pod Identity. The roles trust only their own service account in this cluster, and S3 permissions are split by prefix: the API signs uploads to `incoming/`, and the worker reads `incoming/` and writes `processed/`.
- **Hardened containers.** Both images are built from digest-pinned bases with hash-locked dependencies, run as a non-root user with a read-only root filesystem, and pass smoke tests before they are pushed. ClamAV runs beside the worker as a native sidecar.
- **Ordered teardown and an orphan check** that looks for leftover instances, load balancers, network interfaces, security groups, volumes, launch templates, instance profiles, NAT gateways, Elastic IPs, VPCs, log groups and DNS records.
- **Cost controls:** a $50 budget alert created before anything else, short log retention, ECR lifecycle rules, S3 lifecycle rules that expire each upload a day after the worker finishes with it, an Athena scan limit, cost allocation tags, and EKS split cost allocation that divides each node's cost across its pods by their resource requests.

The running platform costs about $0.35 per hour at list prices. The media workload runs on the existing nodes, so it adds nothing to that. While the platform is down, the retained resources cost about $1.70 per month.

## Problems I diagnosed and solved

**ClamAV's memory limit was sized from the wrong input.** I first sized clamd from scans of 50 MiB random files, which peaked at 1,015 MiB, and set 1,280 MiB. On the cluster, the largest accepted inputs pushed it to 1,245 MiB, 97 percent of the limit. Measuring each input alone on a fresh pod showed the 40-megapixel PNG set the peak (1,236 MiB), not the 47 MiB video (1,009 MiB). I raised the limit to 1,600 MiB through Git, Argo CD rolled it out, and the run was repeated against the new limit. Sizing now uses the largest accepted file of each type, measured on the cluster.

**The image library still accepted formats I never meant to support.** libvips' untrusted-loader switch left GIF, TIFF, HEIF and PPM decoding enabled. The worker now blocks every loader and re-enables only JPEG, PNG and WebP, and the image build fails if a GIF is not refused.

**A dependency shipped no binary wheel.** Newer pyvips releases are source-only, and the older wheel lacked the call that blocks loaders. The image now builds pyvips from a hash-pinned source archive with hash-pinned build tools, and every other package must come as a hashed wheel.

**The malware path could not be tested through the pipeline.** ClamAV only detects the EICAR test file at byte 0, so an EICAR upload is rejected by the type check before it reaches the scanner. Detection is tested where it can be: the worker image build runs the real clamd and signature set, and fails unless EICAR and an over-limit file are both reported as found.

**The EKS console showed no Kubernetes objects.** The cluster only grants access through explicit access entries, and the root user has none. Console work now goes through the `bootstrap` IAM user and a role switch to `terraform-admin`, the same identity Terraform uses, and the runbook covers it.

**The Argo CD install stalled.** `helm upgrade --install` with Helm 4.2.1 sat silent well past its 10-minute timeout. The cluster's audit log showed Helm's last request was the cleanup step before the chart's pre-install hook, with nothing after it. I changed the bootstrap to render the chart with `helm template` and apply it with server-side apply, and let Argo CD adopt the objects. The bootstrap no longer depends on Helm's hook handling, and there is no Helm release left in the cluster to go stale.

**One availability zone had none of the node types.** `use1-az3` offers none of the m7i, m6i or t3 large instance types. Subnets are now pinned by zone ID to `use1-az1` and `use1-az2`, which also avoids the trap that zone names map to different physical zones in every account.

**Cost allocation tags were inactive.** The `project`, `env` and `repo` tags were on resources but not active for billing, so cost reports could not group by them. Terraform now activates them, so a fresh account gets them automatically.

**Free Tier credits hid the real cost.** My first Athena query showed EC2, EKS, KMS, S3 and VPC usage cancelled out by untagged negative lines. Grouping by line item type showed they were `Credit` lines labelled AWS Free Tier, matching each service's usage to the cent. Cost reports now use `Usage` line items only, so they show what the platform costs without credits, and list credits separately. That keeps figures like cost per 1,000 assets honest after the credits run out.

## Repository

| Path | What it holds |
|---|---|
| [`architecture.md`](architecture.md) | How the platform fits together, and the design decisions |
| [`docs/RUNBOOK.md`](docs/RUNBOOK.md) | Setup, start, stop, building images, trying the API and troubleshooting |
| [`docs/GUIDE.md`](docs/GUIDE.md) | What each component does and why it's configured that way |
| `bootstrap/`, `retained/`, `platform/` | Terraform roots |
| `app/api/`, `app/worker/` | The media API and worker, with their Dockerfiles and locked dependencies |
| `gitops/` | Argo CD bootstrap, Applications and the media workload manifests |
| `scripts/` | `up.sh`, `down.sh`, `check-orphans.sh`, and the two image build scripts |

## Scope

This covers the infrastructure, cluster, GitOps bootstrap, teardown, cost reporting, and the media pipeline's storage, events, identity, API and worker. The worker's lease takeover, heartbeat and retry backoff are built in but were not triggered on the cluster. Authentication with Cognito, the public load balancer, KEDA and Karpenter scaling, signed releases, observability, and per-pod cost figures from split cost allocation come next. Full results are in the files listed above.
