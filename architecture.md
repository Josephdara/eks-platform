# Architecture

This is the reference for how the platform fits together: what runs where, which resources live for how long, and why. Components marked **Built** exist in this repository today. Components marked **Next** are the agreed design for the work that follows.

## What the platform runs

The workload is an event-driven media pipeline. A user uploads an image or a video, the platform scans it, creates derivatives (thumbnails, video posters, metadata) and reports processing status. Workers scale to zero between bursts, while the API and the cluster controllers stay up.

```mermaid
flowchart LR
  client["Client"] -->|"JWT from Cognito"| alb["ALB + ACM"]
  alb --> api["API pods"]
  api -->|"PENDING record"| ddb[("DynamoDB")]
  api -->|"presigned POST"| client
  client -->|"upload to incoming/"| s3[("S3 asset bucket")]
  s3 -->|"object created"| eb["EventBridge"]
  eb --> sqs[["SQS work queue"]]
  sqs -.->|"queue depth"| keda["KEDA"]
  keda --> workers["Worker pods on Spot"]
  karpenter["Karpenter"] -.->|"launches nodes"| workers
  sqs --> workers
  workers -->|"derivatives to processed/"| s3
  workers -->|"READY / REJECTED / FAILED"| ddb
```

1. The client signs in with Amazon Cognito and calls the API through an ALB with a JWT. **Next**
2. The API creates a `PENDING` asset record in DynamoDB and returns a presigned S3 POST for a unique key under `incoming/`. **Next**
3. S3 sends the object-created event to EventBridge, which routes it to the SQS work queue. **Next**
4. KEDA scales workers on queue depth, and Karpenter launches Spot nodes for pending worker pods. **Next**
5. A worker claims the asset, scans it, writes derivatives under `processed/` and records a terminal state in DynamoDB. **Next**
6. The client reads status and downloads derivatives through the API. **Next**

### Asset states

| State | Meaning |
|---|---|
| `PENDING` | The API issued an upload form and no worker has claimed the asset yet. The record carries a TTL that the first claim removes. |
| `PROCESSING` | A worker holds a lease on the current attempt. If the lease lapses, another worker takes over. |
| `READY` | Derivatives are written and their exact keys are published. Terminal. |
| `REJECTED` | The file failed the type check, a size or pixel limit, or the malware scan. Terminal and never retried. |
| `FAILED` | Retries are exhausted and a reconciliation step confirmed it. A redrive starts a fresh attempt. |

## Three Terraform roots

Resources are split by how long they should live. Each root has its own state file in the same S3 bucket.

| Root | Lifetime | Holds | Status |
|---|---|---|---|
| `bootstrap/` | Permanent | The S3 bucket that stores Terraform state | **Built** (6 resources) |
| `retained/` | Kept between sessions | KMS key, ECR repositories, Route 53 zone, evidence bucket, CUR 2.0 export with Glue and Athena, cost allocation tags | **Built** (29 resources) |
| `retained/` additions | Kept between sessions | Asset bucket, DynamoDB table, SQS work queue and DLQ, EventBridge rule, Cognito user pool | **Next** |
| `platform/` | Created and destroyed every session | VPC, subnets, NAT gateway, gateway endpoints, EKS cluster, system node group, EKS add-ons | **Built** (32 resources) |

Retained resources cost almost nothing while idle, and keeping them preserves asset records, queued events, the token issuer and test users across sessions. The platform root is where the hourly cost is, so it only exists while someone is working.

State uses the S3 backend with native locking (`use_lockfile = true`), versioning and SSE-S3. Bucket names and the account ID never appear in Git: each root reads them from a gitignored `backend.hcl`.

## Network

**Built**

| Item | Value | Why |
|---|---|---|
| VPC | `10.40.0.0/16` | One VPC per session, created and destroyed with the cluster |
| Zones | `use1-az1` and `use1-az2` (zone IDs, not names) | Zone names map to different physical zones in each account. `use1-az3` offers none of the m7i, m6i or t3 large types. |
| Public subnets | `10.40.0.0/24`, `10.40.1.0/24` | NAT gateway now, internet-facing load balancers later |
| Private subnets | `10.40.32.0/19`, `10.40.64.0/19` | Nodes and pods. The VPC CNI gives every pod a VPC IP, so these are large. |
| Internet egress | One NAT gateway in `use1-az1` | Argo CD pulls from GitHub and Helm repositories, add-on images come from public registries, and the API will fetch Cognito signing keys. One gateway is enough for a lab; traffic from the other zone crosses zones to reach it. |
| Gateway endpoints | S3 and DynamoDB on the private route table | Free. They keep S3 traffic (including ECR image layers) and DynamoDB traffic off the NAT gateway. |

### Interface endpoint alternative

A cluster with no NAT gateway would need interface endpoints for `ec2`, `ecr.api`, `ecr.dkr`, `sts`, `eks`, `eks-auth`, `ssm`, `sqs`, `elasticloadbalancing`, `logs`, `aps-workspaces` and `xray`.

Interface endpoints are billed per endpoint in each Availability Zone: $0.01 per hour in `us-east-1`, plus $0.01 per GB processed for the first PB. Twelve endpoints in two zones cost $0.24 per hour, about $175 for a month of 730 hours. The NAT gateway costs $0.045 per hour plus $0.045 per GB, and its Elastic IP $0.005 per hour.

This design still needs internet egress for GitHub, Helm repositories, public image registries and the Cognito signing keys, so the endpoints would add cost without removing the NAT gateway.

Karpenter has two limits in a private cluster:

- There is no VPC endpoint for the IAM API, so instance profiles must be created in advance and referenced from the EC2NodeClass.
- There is no VPC endpoint for the Price List Query API, so Karpenter falls back to the static price list shipped with each release.

## Cluster

**Built**

| Setting | Value | Why |
|---|---|---|
| Kubernetes version | 1.37 | In standard support |
| Upgrade policy | `STANDARD` | Extended support raises the control plane price from $0.10 to $0.60 per hour |
| Authentication | Access entries only (`API` mode), no automatic admin for the creator | Access is explicit and lives in Terraform. `terraform-admin` gets `AmazonEKSClusterAdminPolicy`. |
| API endpoint | Private access on, public access limited to one admin CIDR | `kubectl` works from the admin's machine and nowhere else on the internet |
| Control plane logs | `audit` and `authenticator`, 7-day retention | The log group is created before the cluster so EKS never creates one that keeps logs forever |
| Add-ons | `vpc-cni`, `kube-proxy`, `eks-pod-identity-agent` before nodes; `coredns` after | Versions pinned in Terraform. Nodes only become Ready once the CNI and kube-proxy exist. |
| System node group | 2 x `m6i.large`, On-Demand, AL2023, fixed size | Runs controllers, Argo CD and the API. Workers join it until Spot nodes exist. |
| Node hardening | IMDSv2 required, hop limit 1, encrypted 20 GiB gp3 root volume | Pods cannot read the node's instance credentials |

**Next:** a Karpenter Spot NodePool (tainted, several instance types, consolidation, interruption queue), KEDA, the AWS Load Balancer Controller, ExternalDNS with `policy: sync`, and EKS Pod Identity roles per workload.

## Identity

**Built**

- An IAM user, `bootstrap`, with MFA and access keys. It can only assume roles.
- An IAM role, `terraform-admin`, that trusts `bootstrap` only when MFA is present. Terraform, the scripts and the console all work through this role.
- The cluster grants Kubernetes access to `terraform-admin` through an access entry. No other human principal has one.

**Next:** separate Pod Identity roles for the API, the worker, the KEDA operator and the Kyverno admission controller, and a GitHub Actions OIDC role restricted to this repository's main branch.

## GitOps

**Built**

- `scripts/up.sh` renders the Argo CD chart (10.20.9) with `gitops/bootstrap/argocd-values.yaml`, applies it with server-side apply and then applies one root Application.
- The root Application points at `gitops/apps/`. Every file there is an Application that Argo CD manages (the app of apps pattern).
- `gitops/apps/argocd.yaml` describes Argo CD itself, with the same chart version and values file, so Argo CD manages its own upgrades from Git.
- `gitops/apps/metrics-server.yaml` installs metrics-server (chart 3.14.0).
- No Helm release is kept in the cluster. Argo CD renders the chart itself and owns the objects.

**Next:** each controller (Load Balancer Controller, ExternalDNS, KEDA, Karpenter, Kyverno, ADOT) becomes one more file in `gitops/apps/`. Application images are promoted by a Git change after they are signed.

## Teardown order

Controller-created load balancers, Karpenter nodes, launch templates and EBS volumes are outside Terraform state. `scripts/down.sh` removes them first, in this order:

1. Stop Argo CD reconciling so nothing is recreated.
2. Delete Ingresses and LoadBalancer Services, then wait for their load balancers to disappear.
3. Delete PVCs, then wait for their volumes to disappear (requires a StorageClass reclaim policy of `Delete`).
4. Delete Karpenter NodePools and wait for their nodes, then delete EC2NodeClasses while the controller still runs.
5. Run `terraform destroy` on `platform/`.
6. Run `scripts/check-orphans.sh`, which looks for anything left that bills or blocks the next VPC deletion.

## Cost model

| Running platform | Hourly |
|---|---|
| EKS control plane (standard support) | $0.100 |
| 2 x m6i.large On-Demand | $0.192 |
| NAT gateway | $0.045 |
| NAT Elastic IP | $0.005 |
| 2 x 20 GiB gp3 root volumes | $0.004 |
| **Total** | **about $0.35** |

NAT data processing ($0.045 per GB) and CloudWatch Logs ingestion ($0.50 per GB) come on top and depend on usage.

While idle, the retained root costs about $1.50 per month: $1 for the KMS key and $0.50 for the Route 53 zone, plus a few cents of S3 storage. A $50 monthly AWS Budgets alert watches the account.

Cost reporting uses a CUR 2.0 export with hourly granularity, resource IDs and EKS split cost allocation data, queried with Athena. Split cost allocation only covers pods that set CPU and memory requests, so every chart in `gitops/` sets them.

## Decisions

| Decision | Chosen | Instead of | Reason |
|---|---|---|---|
| State backend | S3 with native lock file (`use_lockfile`) | S3 with a DynamoDB lock table | One resource fewer, and the lock lives next to the state |
| Root layout | Three roots by lifetime | One root with targeted destroys | A destroy can never touch the state bucket or retained data |
| Bootstrap budget | Created in the console | Terraform | The alert exists before any Terraform runs |
| Cluster access | Access entries | `aws-auth` ConfigMap | Managed by the EKS API and Terraform; the ConfigMap method is deprecated |
| Argo CD install | Rendered chart plus server-side apply | Helm release, or Terraform's Helm provider | Helm 4.2.1 stalled during the chart's pre-install hook. Terraform's Kubernetes providers are fragile when the cluster is created in the same apply. |
| Egress | One NAT gateway | Interface endpoints | Cheaper here, and internet egress is needed anyway |
| Zones | Pinned by zone ID | Zone names | Names differ per account; one zone lacks the node instance types |
