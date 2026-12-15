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

1. The client signs in with Amazon Cognito and calls the API over HTTPS through an ALB with an access token. The API checks the token and uses its `sub` as the owner. **Built**
2. The API creates a `PENDING` asset record in DynamoDB and returns a presigned S3 POST for a unique key under `incoming/`. **Built**
3. S3 sends the object-created event to EventBridge, which routes it to the SQS work queue. **Built**
4. KEDA scales workers on queue depth, and Karpenter launches Spot nodes for pending worker pods. **Built**
5. A worker claims the asset, scans it, writes derivatives under `processed/` and records a terminal state in DynamoDB. **Built**
6. The client reads status and downloads derivatives through the API. **Built**

### Asset states

| State | Meaning | Status |
|---|---|---|
| `PENDING` | The API issued an upload form and no worker has claimed the asset yet. The record carries a TTL that the first claim removes. | **Built** |
| `PROCESSING` | A worker holds a lease on the current attempt. If the lease lapses, another worker takes over. | **Built** |
| `READY` | Derivatives are written and their exact keys are published. Terminal. | **Built** |
| `REJECTED` | The file failed the size check, the type check, the pixel limit, decoding, or the malware scan. Terminal and never retried. | **Built** |
| `FAILED` | Retries are exhausted and the reconciler confirmed it. A redrive starts a fresh attempt for the bound version. | **Built** |

## Three Terraform roots

Resources are split by how long they should live. Each root has its own state file in the same S3 bucket.

| Root | Lifetime | Holds | Status |
|---|---|---|---|
| `bootstrap/` | Permanent | The S3 bucket that stores Terraform state | **Built** (6 resources) |
| `retained/` | Kept between sessions | KMS key, ECR repositories, Route 53 zone, evidence bucket, CUR 2.0 export with Glue and Athena, cost allocation tags, asset bucket, DynamoDB table, SQS queues, EventBridge rule and alarm, Cognito user pools, the API's ACM certificate, workload IAM roles, the Karpenter node role, the EC2 Spot service-linked role, the FIS role and experiment template | **Built** (76 resources) |
| `platform/` | Created and destroyed every session | VPC, subnets, NAT gateway, gateway endpoints, EKS cluster, system node group, EKS add-ons, the API load balancer's security group, Pod Identity associations, Karpenter's instance profile, node access entry, interruption queue and its EventBridge rules, discovery tags | **Built** (57 resources) |

Retained resources cost almost nothing while idle, and keeping them preserves asset records, queued events, workload roles, the token issuer, test users and the certificate across sessions. The platform root is where the hourly cost is, so it only exists while someone is working.

State uses the S3 backend with native locking (`use_lockfile = true`), versioning and SSE-S3. The Terraform code holds no bucket names or account ID: each root reads them from a gitignored `backend.hcl` or from the caller's identity. The workload config in `gitops/workloads/media/kustomization.yaml` does hold the account ID, the asset bucket name, the queue URL and the ECR registry, because Argo CD reads it from Git. None of them grant access on their own.

## Data path

**Built**

| Resource | Configuration | Why |
|---|---|---|
| Asset bucket | Versioned, SSE-KMS with the platform key and S3 Bucket Keys, public access blocked, TLS only, `prevent_destroy` | Versioning lets the worker bind one exact upload. Bucket Keys cut KMS requests. |
| Prefixes | `incoming/<owner>/<asset_id>` for uploads, `processed/<asset_id>/<attempt_id>/` for outputs | Only `incoming/` triggers work, so outputs never feed back into the queue. Each attempt writes under its own prefix, so a lost attempt cannot overwrite a published one. |
| Lifecycle | Uploads tagged `cleanup=true` expire after 1 day, untagged uploads after 30 days, expired delete markers are removed, incomplete multipart uploads are aborted after 1 day | The worker tags every upload it finishes, so sources disappear soon after processing. The 30-day rule catches uploads that never got a record. |
| EventBridge | Bucket notifications go to the default bus; one rule matches `Object Created` under `incoming/` and targets the work queue | Filtering by prefix in the rule keeps `processed/` writes out of the queue. |
| Event delivery DLQ | On the rule's target, with a CloudWatch alarm on `FailedInvocations` | An event that cannot reach the queue is kept, and the alarm says so. |
| Work queue | 300 s visibility, 20 s long polling, 4-day retention, SSE-SQS, redrive to the work DLQ after 5 receives | Visibility covers the 60 s tool timeout plus the scan. Retention stays below the DLQ's 14 days, because a moved message keeps its original enqueue time. |
| DynamoDB table | On-demand, partition key `owner_id`, sort key `asset_id`, TTL on `expires_at`, deletion protection, `prevent_destroy` | One query lists an owner's assets. TTL removes records for forms that were never used. |

### Upload forms

The API signs a presigned POST for one key, with a size range from 1 byte to the media type's limit: 10 MiB for images, 50 MiB for videos. A form expires after 5 minutes. An owner can hold at most 25 forms that have not expired. Each form takes a slot item (`slot#00` to `slot#24`) in the owner's partition, and the slot and the `PENDING` record are written in one DynamoDB transaction, so the limit holds under concurrent requests.

Asset IDs follow the UUIDv7 layout, so they sort by creation time and the newest assets list first. A `PENDING` record expires 14 days after its form does, which outlives any message waiting in a DLQ.

### Worker

The worker receives one message at a time and sorts it before doing any work:

| Record state | Action |
|---|---|
| No record, or the key is not an asset key | Tag the upload for cleanup and delete the message |
| Bound to a different upload version | Tag this version for cleanup and delete the message. A reused form gets processed once. |
| `READY` or `REJECTED` | Tag the version for cleanup and delete the message |
| `PROCESSING` with a live lease | Delete a duplicate message, or extend the hidden time of the one that started the attempt |
| Anything else | Claim it |

A claim is one conditional DynamoDB update. It binds the upload version, sets `PROCESSING`, records an attempt ID and the message ID, sets a 90 s lease and removes the TTL. A heartbeat renews the lease every 30 s and keeps the message hidden until 30 s after the lease ends, so a crashed worker's message comes back only after its lease has lapsed.

A job checks the size with `HeadObject` before downloading, detects the type from the file's first bytes, scans the file with clamd, then makes the outputs: a 512 px JPEG thumbnail with libvips for images, a 512 px poster frame with ffmpeg for videos, and a `metadata.json` for both. The worker then tags the upload for cleanup, writes the terminal state only if it still holds the lease, and deletes the message last. A transient failure releases the lease and hides the message for `min(30 * 2^(n-1), 300)` seconds, where `n` is the receive count.

### Recovery

- **Lost lease.** If a worker stops renewing its lease, another worker claims the asset with a new attempt once the lease and the 30 s margin pass. The old worker's final update is conditioned on its own attempt and lease, so it cannot publish, and its outputs stay unreferenced under its own attempt prefix.
- **Shutdown.** On `SIGTERM` the worker stops polling and finishes the current job. If the job cannot finish within the 90 s grace period, it clears the lease and makes the message visible again at 60 s. A Spot instance gets a 2-minute warning, so the whole shutdown fits inside it.
- **Dead letters.** After 5 receives a message moves to the work DLQ. The reconciler, a suspended CronJob that an operator runs on demand, reads each DLQ message and sets `FAILED` only where retries are confirmed exhausted: a `PROCESSING` record whose recorded message matches and whose lease has expired, or a `PENDING` record whose key matches and whose upload version exists. Each change is one conditional update, so a worker that claims the asset meanwhile keeps its claim. The reconciler ends with a verdict of `ready`, `not-ready` or `empty`, and the operator redrives only on `ready` or `empty`. Its role cannot delete, send or redrive messages.
- **Redrive.** A redriven message has a new message ID. A worker claims a `FAILED` asset from it with a fresh attempt for the bound version, and discards it if the asset is already `READY` or `REJECTED`.

### Pods

| Pod | Containers | Requests | Limits |
|---|---|---|---|
| `api` | API on port 8080, Service on port 80 | 50m CPU, 128 MiB | 256 MiB |
| `worker` | clamd as a native sidecar, then the worker | clamd 250m and 1,600 MiB; worker 250m and 512 MiB | clamd 1,600 MiB; worker 1 GiB |

The `media` namespace enforces Pod Security `restricted`. Every container runs as uid 1000 with a read-only root filesystem, no privilege escalation and no capabilities. The worker pod shares the clamd socket and a scan folder between its containers through size-limited `emptyDir` volumes. The worker only starts once clamd answers a ping, and clamd stops after the worker, so a job can finish its scan during shutdown. Each worker pod has its own clamd, so the worker Deployment uses a rolling update that starts new pods before stopping old ones (`maxUnavailable: 0`). It is created at 0 replicas, and KEDA sets the count from then on.

Worker pods select the `workload: media-worker` node label and tolerate the matching `NoSchedule` taint, so they run only on Spot nodes from the `workers` NodePool, where only node DaemonSets join them. The API stays on the system nodes.

The API runs 2 replicas, spread one per system node. The spread rule counts only pods of the same release and only nodes the API can schedule on, so the old release's pods, Spot workers and a cordoned node do not skew it. The `media` namespace turns on the AWS Load Balancer Controller's readiness gate, so a new API pod counts as ready only once the target group reports it healthy, and a rollout cannot remove the last serving pod first. A stopping pod sleeps 15 s before shutting down, so it keeps answering while the load balancer stops sending to it. A PodDisruptionBudget allows one API pod down at a time during drains and node group updates.

## Network

**Built**

| Item | Value | Why |
|---|---|---|
| VPC | `10.40.0.0/16` | One VPC per session, created and destroyed with the cluster |
| Zones | `use1-az1` and `use1-az2` (zone IDs, not names) | Zone names map to different physical zones in each account. `use1-az3` offers none of the m7i, m6i or t3 large types. |
| Public subnets | `10.40.0.0/24`, `10.40.1.0/24` | NAT gateway and the API load balancer |
| Private subnets | `10.40.32.0/19`, `10.40.64.0/19` | Nodes and pods. The VPC CNI gives every pod a VPC IP, so these are large. |
| Internet egress | One NAT gateway in `use1-az1` | Argo CD pulls from GitHub and Helm repositories, add-on images come from public registries, and pods reach SQS through it. One gateway is enough for a lab; traffic from the other zone crosses zones to reach it. |
| Gateway endpoints | S3 and DynamoDB on the private route table | Free. They keep S3 traffic (including ECR image layers and the worker's downloads and outputs) and DynamoDB traffic off the NAT gateway. |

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
| System node group | 2 x `m6i.large`, On-Demand, AL2023, fixed size | Runs controllers, Argo CD, Karpenter, KEDA and the API |
| Node hardening | IMDSv2 required, hop limit 1, encrypted 20 GiB gp3 root volume | Pods cannot read the node's instance credentials |

### Worker nodes on Spot

**Built**

| Setting | Value | Why |
|---|---|---|
| Karpenter | Chart 1.15.4 in `kube-system`, 2 replicas on the system nodes, managed by Argo CD | It must not run on the nodes it manages |
| NodePool `workers` | Spot only, amd64, categories c, m and r, generation 6 or newer, sizes large to 2xlarge | Many instance pools give Spot more places to find capacity, and Karpenter picks the cheapest that fits |
| Taint and label | `workload=media-worker:NoSchedule`, label `workload: media-worker` | Only workers land on Spot. Controllers and the API stay on On-Demand nodes. |
| Limit | 16 vCPUs | Half the account's 32-vCPU Spot quota, leaving room for replacements during an interruption |
| Consolidation | `WhenEmptyOrUnderutilized` after 60 s. Empty nodes may all go at once; one node at a time for underuse or drift | Nodes leave soon after the queue empties, without churning a busy pool |
| Worker protection | `karpenter.sh/do-not-disrupt` on worker pods, and a NodePool `terminationGracePeriod` of 90 s | Consolidation skips any node running a worker, and KEDA removes workers only as the queue empties. An interruption drain is capped at 90 s, which equals the worker's grace period, so its pods get `SIGTERM` as the drain starts. |
| EC2NodeClass `workers` | AMI pinned to `al2023@v20261210`, IMDSv2 with hop limit 1, encrypted 40 GiB gp3, cost tags | Same hardening as the system nodes. A new AMI is a Git change. The disk holds several workers' scratch space and the worker image. |
| Node identity | Role `eks-platform-karpenter-node` in `retained/`; instance profile and `EC2_LINUX` access entry in `platform/` | Terraform makes the instance profile, so the controller needs no IAM write permissions |
| Discovery | `karpenter.sh/discovery` tags on the private subnets and the cluster security group | The EC2NodeClass selects by tag, so no subnet or group IDs are in Git |
| Interruption queue | SQS queue with 300 s retention, fed by EventBridge rules for Spot interruption warnings, rebalance recommendations, AWS Health events, instance state changes and capacity reservation warnings | Karpenter taints and drains a node as soon as a notice arrives and requests a replacement at once |
| Spot service-linked role | `AWSServiceRoleForEC2Spot`, created in `retained/` | EC2 creates it on its own only for console Spot requests. Without it, Karpenter's first launch fails. |

KEDA (chart 2.21.1) runs a ScaledObject on the worker Deployment: between 0 and 24 replicas, one per 5 messages, counting both visible and in-flight messages, checked every 10 s, with a 120 s cooldown before scaling to zero. The operator reads the queue with its own Pod Identity role, which can only call `sqs:GetQueueAttributes` on the work queue. Its maximum of 24 workers at 500m CPU each fits within the NodePool's 16 vCPUs.

An AWS FIS experiment template in `retained/` sends a Spot interruption notice to one running instance tagged with the `workers` NodePool and this cluster, with a 2-minute warning. Its role may call `ec2:SendSpotInstanceInterruptions` only on instances carrying that NodePool tag.

## Identity

**Built**

- An IAM user, `bootstrap`, with MFA and access keys. It can only assume roles.
- An IAM role, `terraform-admin`, that trusts `bootstrap` only when MFA is present. Terraform, the scripts and the console all work through this role.
- The cluster grants Kubernetes access to `terraform-admin` through an access entry. No other human principal has one.
- Seven workload roles live in `retained/`: `eks-platform-api`, `eks-platform-worker`, `eks-platform-reconciler`, `eks-platform-aws-load-balancer-controller`, `eks-platform-external-dns`, `eks-platform-karpenter` and `eks-platform-keda-operator`. Each trusts the EKS Pod Identity service only for its own service account and namespace in this cluster. The associations live in `platform/` and are recreated with the cluster.

| Role | S3 | DynamoDB | SQS | KMS |
|---|---|---|---|---|
| API | Sign `PutObject` under `incoming/`, `GetObject` under `processed/` | `PutItem`, `GetItem`, `Query` | None | `Decrypt` and `GenerateDataKey` through S3, for the asset bucket only |
| Worker | `GetObjectVersion` and `PutObjectVersionTagging` under `incoming/`, `PutObject` under `processed/` | `GetItem`, `UpdateItem` | Receive, delete and change visibility on the work queue | Same as the API |
| Reconciler | `GetObjectVersion` under `incoming/` | `GetItem`, `UpdateItem` | Receive, change visibility and read attributes on the work DLQ. No delete, send or redrive. | None |

The load balancer controller role uses the policy published with controller chart 3.7.1, kept in `retained/policies/`. The ExternalDNS role may only create, upsert or delete `A`, `AAAA` and `TXT` records in this zone. The Karpenter role uses the controller policy published with Karpenter 1.15.4, minus the instance-profile writes (Terraform makes the profile) and `ec2:RebootInstances` (node repair is off). The KEDA role may only read the work queue's attributes.

Two more roles are not for pods. `eks-platform-karpenter-node` is the role Spot nodes run as. `eks-platform-fis` is trusted only by FIS experiments in this account and Region, and may only interrupt instances tagged with the `workers` NodePool.

With Bucket Keys, the KMS encryption context is the bucket ARN, so KMS cannot tell one prefix from another. The S3 statements carry the prefix split.

**Next:** a Pod Identity role for the Kyverno admission controller, and a GitHub Actions OIDC role restricted to this repository's main branch.

## GitOps

**Built**

- `scripts/up.sh` renders the Argo CD chart (10.20.9) with `gitops/bootstrap/argocd-values.yaml`, applies it with server-side apply and then applies one root Application.
- The root Application points at `gitops/apps/`. Every file there is an Application that Argo CD manages (the app of apps pattern).
- `gitops/apps/argocd.yaml` describes Argo CD itself, with the same chart version and values file, so Argo CD manages its own upgrades from Git.
- `gitops/apps/metrics-server.yaml` installs metrics-server (chart 3.14.0).
- `gitops/apps/aws-load-balancer-controller.yaml` (chart 3.7.1) creates the ALB for the API Ingress, and `gitops/apps/external-dns.yaml` (chart 1.24.0) publishes its hostname to the Route 53 zone with `policy: sync`.
- `gitops/apps/karpenter.yaml` (chart 1.15.4) and `gitops/apps/keda.yaml` (chart 2.21.1) install the two scalers. `gitops/apps/worker-nodes.yaml` deploys the NodePool and EC2NodeClass in `gitops/workloads/worker-nodes/`.
- Argo CD ignores fields the controllers write at runtime: the CA bundles in KEDA's APIService and webhook, and the load balancer controller's webhook certificate, so those Applications compare only what Git sets.
- `gitops/apps/media.yaml` deploys the Kustomize base in `gitops/workloads/media/`, with automated sync, pruning and self-heal. It ignores the worker's replica count, which KEDA owns.
- Both images are pinned by digest in that base. A release is a commit that changes a digest.
- No Helm release is kept in the cluster. Argo CD renders the chart itself and owns the objects.

**Next:** each further controller (Kyverno, ADOT) becomes one more file in `gitops/apps/`. Application images are promoted by a Git change after they are signed.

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
| API load balancer | $0.0225 |
| Public IPv4 addresses on the load balancer, one per zone | $0.010 |
| **Total** | **about $0.38** |

The API, Karpenter and KEDA run on the system nodes, so they add no hourly cost. Workers run on Spot nodes that exist only while there is queued work, billed at the Spot price of whichever type Karpenter chose, plus their gp3 volumes. A FIS drill costs $0.10 per action-minute, so one 2-minute interruption is $0.20. The load balancer also bills LCU-hours by traffic, which stays small at lab volumes. NAT data processing ($0.045 per GB) and CloudWatch Logs ingestion ($0.50 per GB) come on top and depend on usage.

While idle, the retained root costs about $1.70 per month: $1 for the KMS key, $0.50 for the Route 53 zone, $0.10 for the CloudWatch alarm, and under $0.10 for ECR image storage at $0.10 per GB-month, plus a few cents of S3 and DynamoDB storage. SQS, EventBridge and on-demand DynamoDB requests are charged per request, so they cost nothing while idle. A $50 monthly AWS Budgets alert watches the account.

Cost reporting uses a CUR 2.0 export with hourly granularity, resource IDs and EKS split cost allocation data, queried with Athena. Split cost allocation only covers pods that set CPU and memory requests, so every chart and manifest in `gitops/` sets them.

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
| Upload routing | S3 to EventBridge to SQS | S3 event notifications straight to SQS | Rules filter by prefix and add a delivery DLQ and metrics, and more targets can subscribe later without touching the bucket |
| API authentication | Cognito access tokens checked in the API | ALB OIDC authentication, or API Gateway JWT authorizers | The API checks signature, issuer, `token_use`, `client_id` and expiry itself and takes the owner from `sub`, so ownership checks need no extra hop |
| Edge exposure | ALB limited to the admin CIDR by a Terraform security group | An open ALB | The security group lives in `platform/` and reads `admin_cidr` from a gitignored file, so the IP never reaches Git |
| Upload method | Presigned POST | Presigned PUT | A POST policy enforces the exact key and a size range at S3, so an oversized upload is refused before it is stored |
| Workload credentials | EKS Pod Identity, roles in `retained/` | IRSA | No OIDC provider per cluster, and the role trust does not change when the cluster is rebuilt |
| Form limit | 25 slot items per owner, written in a transaction with the record | Counting `PENDING` records | A count can race; a conditional write on a fixed slot cannot |
| Type check | First bytes of the file, then the decoder that loaded it | The uploaded content type | The client controls the content type |
| Image decoders | Every libvips loader blocked except JPEG, PNG and WebP | `VIPS_BLOCK_UNTRUSTED` alone | That switch left GIF, TIFF, HEIF and PPM enabled |
| Worker capacity | Spot nodes from Karpenter, scaled from zero by KEDA | A fixed On-Demand node group, or Cluster Autoscaler | Workers are idle most of the time and every job is safe to retry, which suits Spot. Karpenter picks an instance type per launch instead of scaling a fixed group. |
| Worker scaling signal | SQS queue depth, including in-flight messages | CPU-based HPA | CPU says nothing about waiting work, and an HPA cannot scale to zero. Counting in-flight messages stops KEDA removing a worker mid-job. |
| Interruption handling | `karpenter.sh/do-not-disrupt` on workers, with a 90 s NodePool `terminationGracePeriod` | The annotation alone, or no annotation | The annotation alone blocked the interruption drain, so the busy node kept taking jobs until EC2 reclaimed it. Without it, consolidation could evict a busy worker. The grace period caps the drain, and Karpenter deletes a pod at the node's deadline minus the pod's grace, so a 90 s pod gets `SIGTERM` at once. |
| API availability | 2 replicas spread across system nodes, readiness gate, PodDisruptionBudget, 15 s pre-stop sleep | 1 replica | AZ rebalancing replaced the node running the only API pod and probes failed for 21 s. EKS does not respect PodDisruptionBudgets during AZ rebalancing, so only a second replica on another node covers it. |
| Worker replica count | Created at 0, ignored by Argo CD | Leaving `replicas` unset | Unset means 1, so every bootstrap launched a Spot node for no work, and a sync could reset what KEDA set |
| Spot node instance profile | Made by Terraform | Created by Karpenter | The controller then needs no IAM write permissions, and `terraform destroy` removes the profile |
| Malware scanner | clamd as a native sidecar with signatures baked into the image | A shared clamd service, or downloading signatures at start | The scanner is ready about 10 s after start with no network call, and the image digest records exactly which signatures scanned a file |
