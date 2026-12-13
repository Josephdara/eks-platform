# eks-platform

I built a rebuildable EKS platform on AWS with Terraform and Argo CD. One command creates the network, the cluster and everything Argo CD manages from Git. Another tears it all down and proves nothing was left behind. The platform will run an event-driven media pipeline (S3, EventBridge, SQS, DynamoDB, KEDA and Karpenter), and this repository is where its infrastructure lives.

If you want to run it yourself, start with the [runbook](docs/RUNBOOK.md).

## Results

| Check | Result |
|---|---|
| Rebuild from nothing, from approving the plan to every Argo CD Application `Synced` and `Healthy` | **848 s** (about 14 minutes) |
| ...of which Terraform, until both nodes were `Ready` | 772 s |
| ...of which installing Argo CD and syncing its Applications | 76 s |
| Bootstrap on a cluster that already existed | 79 s |
| Disposable resources created and destroyed per cycle | 32 and 32 |
| Teardowns with the orphan check | 2 of 2 clean, on all 13 resource checks |
| Drift after the rebuild (`terraform plan`) | None |
| Retained resources through the rebuild | 29, unchanged, same identifiers |
| Add-ons restored from Git by Argo CD | Argo CD itself and metrics-server, at a recorded Git revision |

Each teardown took about 10 minutes. The scripts don't record teardown time, so it isn't in the table.

Raw results for each bootstrap run (timings, Kubernetes version, Git revision and every Application's status) are in my private evidence bucket:

- `s3://eks-platform-evidence-<account-id>-us-east-1/bootstrap/bootstrap-20261212T192216Z.json` (bootstrap on an existing cluster)
- `s3://eks-platform-evidence-<account-id>-us-east-1/bootstrap/bootstrap-20261212T195403Z.json` (rebuild from nothing)

## What I built

- **Three Terraform roots, split by lifetime.** `bootstrap/` holds the state bucket. `retained/` holds what survives between sessions: a KMS key, ECR repositories, a Route 53 zone, an evidence bucket and a CUR 2.0 cost export queried with Athena. `platform/` holds the VPC, NAT gateway and EKS cluster, and is destroyed after every session.
- **Remote state** in S3 with native locking, versioning and encryption. No account IDs or bucket names in Git.
- **An EKS 1.37 cluster** on the standard support price, with access entries instead of the `aws-auth` ConfigMap, a public endpoint limited to one IP, IMDSv2 with a hop limit of 1 on every node, and pinned managed add-ons.
- **GitOps from the first minute.** A script installs Argo CD once, and Argo CD then manages its own upgrades and every add-on from `gitops/apps/`.
- **Ordered teardown and an orphan check** that looks for leftover instances, load balancers, network interfaces, security groups, volumes, launch templates, instance profiles, NAT gateways, Elastic IPs, VPCs, log groups and DNS records.
- **Cost controls:** a $50 budget alert created before anything else, short log retention, ECR lifecycle rules, an Athena scan limit, and tags that feed per-resource and per-pod cost reports.

The running platform costs about $0.35 per hour. While it's down, the retained resources cost about $1.50 per month.

## Problems I diagnosed and solved

**The Argo CD install stalled.** `helm upgrade --install` with Helm 4.2.1 sat silent well past its 10-minute timeout. The cluster's audit log showed Helm's last request was the cleanup step before the chart's pre-install hook, with nothing after it. I changed the bootstrap to render the chart with `helm template` and apply it with server-side apply, and let Argo CD adopt the objects. The bootstrap no longer depends on Helm's hook handling, and there is no Helm release left in the cluster to go stale.

**One availability zone had none of the node types.** `use1-az3` offers none of the m7i, m6i or t3 large instance types. Subnets are now pinned by zone ID to `use1-az1` and `use1-az2`, which also avoids the trap that zone names map to different physical zones in every account.

**Cost allocation tags were inactive.** The `project`, `env` and `repo` tags were on resources but not active for billing, so cost reports could not group by them. Terraform now activates them, so a fresh account gets them automatically.

**The EKS console showed no Kubernetes objects.** The cluster only grants access through explicit access entries, and the root user has none. Console work now goes through the `bootstrap` IAM user and a role switch to `terraform-admin`, the same identity Terraform uses, and the runbook covers it.

## Repository

| Path | What it holds |
|---|---|
| [`architecture.md`](architecture.md) | How the platform fits together, and the design decisions |
| [`docs/RUNBOOK.md`](docs/RUNBOOK.md) | Setup, start, stop and troubleshooting |
| [`docs/GUIDE.md`](docs/GUIDE.md) | What each component does and why it's configured that way |
| `bootstrap/`, `retained/`, `platform/` | Terraform roots |
| `gitops/` | Argo CD bootstrap and Applications |
| `scripts/` | `up.sh`, `down.sh`, `check-orphans.sh` |

## Scope

This covers the foundation: infrastructure, cluster, GitOps bootstrap, teardown and cost reporting. The media workload's storage and queues, the public API with authentication, Spot scaling, signed releases and observability come next. The EKS Pod Identity agent add-on doesn't set resource requests yet, so split cost allocation leaves its pods out. Full results are in the bootstrap files listed above.
