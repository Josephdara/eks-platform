# Guide

This guide explains every part of the repository: what it does, how I configured it and why. To run things, use the [runbook](RUNBOOK.md). For the overall design, see [architecture.md](../architecture.md).

## Repository layout

| Path | What it is |
|---|---|
| `bootstrap/` | Terraform for the S3 bucket that stores all Terraform state |
| `retained/` | Terraform for resources that survive between sessions |
| `platform/` | Terraform for the disposable network and EKS cluster |
| `gitops/bootstrap/` | The Argo CD values file and the root Application, applied once by `up.sh` |
| `gitops/apps/` | One Argo CD Application per component. Argo CD manages everything here. |
| `gitops/workloads/media/` | The Kustomize base for the media API and worker |
| `app/api/` | The media API: Python, FastAPI, its Dockerfile and locked dependencies |
| `app/worker/` | The media worker: Python, libvips, ffmpeg and ClamAV in one image |
| `scripts/` | `up.sh` starts a session, `down.sh` ends it, `check-orphans.sh` looks for leftovers, and `build-api-image.sh` and `build-worker-image.sh` build, test and push the images |

## Why a disposable lab

The cluster costs about $0.35 per hour while it runs, which is roughly $250 for a month left on. Most of that is the EKS control plane, two nodes and the NAT gateway, none of which do anything useful when nobody is working. So the expensive part is built at the start of a session and destroyed at the end.

What makes that safe is the split between roots. Everything that holds data or identity (state, encryption key, image repositories, DNS zone, evidence, cost data) lives in roots that `down.sh` never touches. A full rebuild then only has to recreate compute and networking, and it proves the whole platform can come back from code. Mine takes about 14 minutes from approving the plan to every application being healthy.

The account is a lab account in `us-east-1`. AWS Free Tier credits are applied to it, and they will run out, so every change gets a cost check before it lands, and cost reports show usage before credits.

## Terraform state: `bootstrap/`

One S3 bucket, named `eks-platform-state-<account-id>-us-east-1`, holds the state for all three roots under different keys.

- **Versioning** keeps old state versions, so a bad apply can be rolled back. A lifecycle rule deletes noncurrent versions after 30 days but always keeps the newest 20.
- **Native locking** (`use_lockfile = true`) writes a `.tflock` object next to the state while Terraform runs, so two applies cannot run at once. No DynamoDB lock table is needed.
- **Encryption** is SSE-S3, **public access** is fully blocked, and the bucket policy denies any request that does not use TLS.
- **`prevent_destroy`** stops Terraform from ever deleting the bucket.

The bucket name contains the account ID, so it lives in a gitignored `backend.hcl` and is passed at `terraform init` time. The Terraform files in Git contain no account-specific values.

The bootstrap root itself is applied once with local state, then migrated into the bucket it created. That is the only way to solve the chicken-and-egg problem without a second tool.

## Identity

Nothing runs as root. An IAM user, `bootstrap`, has MFA and an access key, and its only permission is to assume `terraform-admin`. That role trusts `bootstrap` only when MFA was used, and grants administrator access for up to 8 hours.

The AWS CLI profile `saa-lab` assumes the role and asks for the MFA code. Terraform cannot answer that prompt, so a second profile, `saa-lab-tf`, uses `credential_process` to hand Terraform the session the CLI already cached. You type the MFA code once per 8 hours.

Inside the cluster, access uses **EKS access entries** in `API` mode. The cluster creator gets no automatic admin rights; instead Terraform creates one access entry for `terraform-admin` with `AmazonEKSClusterAdminPolicy`. Access is visible in code and in the EKS API, not hidden in a ConfigMap.

## Retained resources: `retained/`

| Resource | Configuration | Why |
|---|---|---|
| KMS key `alias/eks-platform-data` | Yearly rotation, 30-day deletion window, `prevent_destroy`. The key policy lets IAM policies grant use, and lets `terraform-admin` administer it. | Encrypts the asset bucket with SSE-KMS and S3 Bucket Keys. Each workload role gets only the key actions it needs. |
| ECR `eks-platform/api` and `eks-platform/worker` | Immutable tags. Untagged images expire after 14 days, and each repository keeps at most 20 images. | Immutable tags mean a tag always points at the same image, which signing and promotion rely on. The lifecycle rules cap storage cost. |
| Route 53 zone `eks.josephdara.com` | `prevent_destroy`, delegated from Cloudflare with four NS records | Will hold the API hostname and certificate validation records. Keeping the zone keeps its name servers, so the delegation never has to change. |
| Evidence bucket | Versioning, SSE-S3, public access blocked, TLS only, `prevent_destroy` | Stores raw results, such as each bootstrap run's timings and Git revision |
| CUR 2.0 export | Hourly, with resource IDs and EKS split cost allocation data, Parquet, 33 selected columns, delivered to its own bucket | Per-resource and per-pod cost. The column list keeps the export and Athena scans small. |
| Glue database and crawler | Crawler has no schedule and skips the export's `metadata/` folder | Builds the Athena table from the export. Run it by hand after the first delivery. |
| Athena workgroup `eks-platform-cost` | Settings enforced, 1 GiB scan limit per query, results expire after 7 days | Caps the cost of a careless query |
| Cost allocation tags | `project`, `env` and `repo` set to `Active` | Lets cost reports group by these tags. Every resource gets them through the provider's `default_tags`. |
| Asset bucket, DynamoDB table, SQS queues, EventBridge rule and alarm | See [The media data path](#the-media-data-path-retainedassetstf-eventstf-recordstf) | Asset records, uploads and queued work survive a cluster rebuild |
| IAM roles `eks-platform-api` and `eks-platform-worker` | Trusted by EKS Pod Identity for one service account each | See [Workload identity](#workload-identity-retainedworkload-identitytf-platformworkload-identitytf) |

The account-wide budget alert is not in Terraform. I created it in the console before anything else, so it was watching from the first resource.

## The media data path: `retained/assets.tf`, `events.tf`, `records.tf`

**Asset bucket.** Versioned, encrypted with the platform KMS key using S3 Bucket Keys, all public access blocked, and a bucket policy that refuses any request without TLS. Object ownership is set to bucket owner enforced, so ACLs play no part. Uploads land under `incoming/<owner>/<asset_id>` and outputs under `processed/<asset_id>/<attempt_id>/`.

Versioning matters here. A form can be used more than once before it expires, so two uploads can share one key. The S3 event carries the version ID, and the worker binds the record to exactly one version, so the record always describes the bytes that were scanned.

**Lifecycle rules.** S3 has three constraints that shaped them: a rule that filters on tags cannot also abort incomplete multipart uploads or remove expired delete markers, and removing delete markers cannot share a rule with a day count. So there are three rules on `incoming/`:

1. Versions tagged `cleanup=true` expire after 1 day. The worker adds the tag to every upload it finishes.
2. Everything else expires after 30 days, and incomplete multipart uploads are aborted after 1 day.
3. Expired delete markers are removed.

S3 adds a size condition of more than 0 bytes to the tag rule, so the API's upload forms require at least 1 byte. An empty object would never match the 1-day rule.

**Events.** The bucket sends its notifications to EventBridge. One rule on the default bus matches `Object Created` for keys starting with `incoming/` and sends them to the work queue. If EventBridge cannot deliver, the event goes to a separate events DLQ, and a CloudWatch alarm fires on the rule's `FailedInvocations`. Both queue policies only accept messages from this rule.

**Work queue.** Long polling of 20 s keeps empty receives cheap. The visibility timeout is 300 s, which covers the 60 s tool timeout and the scan, and the worker shortens or extends it as it goes. After 5 receives a message moves to the work DLQ. Both DLQs keep messages for 14 days, and the work queue keeps them for 4 days, because a message moved to a DLQ keeps its original enqueue time.

**DynamoDB table.** On-demand capacity, so an idle table costs only its storage. The partition key is `owner_id` and the sort key is `asset_id`, so one query lists an owner's assets in order. The TTL attribute `expires_at` is set only on records that no worker has claimed, and it expires 14 days after the form does, longer than any message can wait in a DLQ. The table has deletion protection and `prevent_destroy`.

The same partition also holds the upload slots, `slot#00` to `slot#24`. Asset IDs follow the UUIDv7 layout and always sort before `slot#`, so listing assets reads the key range below it and never sees a slot.

## Workload identity: `retained/workload-identity.tf`, `platform/workload-identity.tf`

Each pod gets AWS credentials from EKS Pod Identity. The Pod Identity agent add-on runs on every node, and EKS injects the credential endpoint and a token into any pod whose service account has an association.

The two roles live in `retained/`, so they survive every rebuild. Their trust policies accept the Pod Identity service only when the session tags name this cluster's ARN, the `media` namespace and the role's own service account. The cluster name is fixed, so the ARN is the same after every rebuild and the trust never changes. The associations that link each service account to its role are in `platform/` and are recreated with the cluster.

The permissions follow what each pod does:

- **API:** `PutObject` under `incoming/` (only so the presigned forms it signs are valid), `GetObject` under `processed/` (for download links), and `PutItem`, `GetItem` and `Query` on the table.
- **Worker:** receive, delete and change visibility on the work queue; `GetObjectVersion` and `PutObjectVersionTagging` under `incoming/`; `PutObject` under `processed/`; and `GetItem` and `UpdateItem` on the table.

Both get `kms:Decrypt` and `kms:GenerateDataKey` only through S3 and only for the asset bucket's encryption context. With Bucket Keys, that context is the bucket ARN rather than the object's, so KMS cannot separate the prefixes. The S3 statements do that. On the cluster, the worker's role was refused when it tried to write to `incoming/`.

## The API: `app/api/`

A FastAPI app served by uvicorn on port 8080, with these endpoints:

| Endpoint | What it does |
|---|---|
| `GET /healthz` | Readiness and liveness |
| `POST /assets` | Takes `{"media_type": "image"}` or `"video"`, writes a `PENDING` record and returns a presigned POST form |
| `GET /assets` | Lists the owner's assets, newest first, 20 per page by default, with an `after` cursor |
| `GET /assets/{id}` | Returns one asset's status, outputs and rejection reason |
| `GET /assets/{id}/outputs/{name}` | Returns a 5-minute download link for `thumbnail`, `poster` or `metadata`, only when the asset is `READY` |

The form is a presigned POST rather than a PUT URL, because a POST policy can enforce the exact key and a size range. S3 refuses a different key with `403` and a file over the limit with `EntityTooLarge`, before anything is stored. The limits are 10 MiB for images and 50 MiB for videos, and a form is valid for 5 minutes.

An owner can hold 25 forms that have not expired. The API writes a slot item and the `PENDING` record in one DynamoDB transaction, each with a condition: the slot must be free or expired, and the record must be new. Two requests cannot take the same slot, and the 26th request gets `429` with a `Retry-After` header that says when the oldest form expires.

Until sign-in exists, the owner comes from `TEST_OWNER_ID` in the workload config. Every record and key is scoped to the owner, so an asset belonging to someone else returns `404`.

## The worker: `app/worker/`

The worker runs one job at a time and sorts each message before it does any work, as described in [architecture.md](../architecture.md#worker). The parts that matter for safety:

- **Size before download.** `HeadObject` reads the exact version's size and rejects anything over the record's limit, so a file written to the bucket by other means is never downloaded in full.
- **Type from bytes.** The worker reads the file's first bytes and accepts only JPEG, PNG, WebP, MP4 and WebM, and the detected type must match the media type the form was issued for. The uploaded content type is ignored, because the client controls it.
- **Scan before decode.** clamd scans the file through a shared folder before any decoder opens it. A detection, or a file beyond clamd's scan limits, rejects the asset. A clamd error is retried.
- **Decoders locked down.** libvips blocks every loader and re-enables only JPEG, PNG and WebP, and the worker checks that the loader libvips picked matches the detected type. Images over 40 megapixels are rejected. ffprobe and ffmpeg run with the demuxer forced to the detected container, only that format and the `file` protocol allowed, and a 60 s timeout.
- **Outputs.** A 512 px JPEG thumbnail at quality 85 with metadata stripped, or a 512 px poster frame taken 1 s into the video, plus `metadata.json` with the type, dimensions and, for video, the codec and duration.

The worker also serves `/healthz`, which fails if the poll loop has not run for 10 minutes, and `/metrics`, which reports job counts by result and the version and build time of the loaded ClamAV daily database. On `SIGTERM` it stops polling and finishes the job in progress.

## Images: `app/*/Dockerfile` and the build scripts

Both images are built the same way, so that a digest in Git describes exactly what runs:

- **Base pinned by digest.** The scripts resolve `python:3.13-slim` and `clamav/clamav-debian:1.5_base` to digests at build time and record them.
- **Hash-locked dependencies.** pip installs with `--require-hashes` and only from wheels. pyvips is the one exception: newer releases are published only as source, so it is built from a hash-pinned source archive using hash-pinned build tools, with no network access during the build.
- **Signatures in the image.** The worker image downloads the ClamAV signatures at build time, and the build fails if the daily database is more than 48 hours old. The tag carries the daily version, for example `e40a69e6d15c-db28210`. clamd starts in about 10 seconds with no download, and the digest records which signatures scanned a file. Updating signatures means rebuilding the image.
- **Smoke tests with the pod's restrictions.** Before pushing, each script runs the image read-only, with no capabilities and no privilege escalation. The API must answer `/healthz` as uid 1000. clamd must pass a clean file, find EICAR, pass a file of exactly 50 MiB and flag one a byte larger. The worker must refuse a GIF and produce a 512 px thumbnail and poster.
- **Revision checks.** A script refuses to build if your local `HEAD` differs from GitHub or the app folder has uncommitted changes, so an image's revision label always matches a commit.

## Workload manifests: `gitops/workloads/media/`

A Kustomize base with the namespace, both Deployments, their service accounts and the API Service. `gitops/apps/media.yaml` points Argo CD at it with automated sync, pruning and self-heal.

- **Config.** A `configMapGenerator` holds the region, table, bucket, queue URL and test owner. Kustomize adds a hash of the contents to the ConfigMap's name, so a config change rolls the pods.
- **Images.** Both are referenced by digest in the `images` list. Promoting a release is a commit that changes a digest.
- **Pod Security.** The namespace enforces the `restricted` profile. Every container runs as uid 1000 with a read-only root filesystem, the runtime's default seccomp profile, no privilege escalation and all capabilities dropped.
- **ClamAV as a native sidecar.** clamd is an init container with `restartPolicy: Always`. Kubernetes starts it first, waits for its startup probe (`clamdscan --ping`, up to 3 minutes), then starts the worker, and on shutdown stops it after the worker, so a scan in progress can finish. The two containers share the clamd socket and the scan folder through `emptyDir` volumes with size limits.
- **Sized from measurements.** clamd requests and is limited to 1,600 MiB: the measured peak of 1,245 MiB, from scanning a 40-megapixel PNG, plus 25 percent. The worker requests 512 MiB and is limited to 1 GiB, against a measured peak of 208 MiB. The API requests 128 MiB and is limited to 256 MiB, against a measured peak of 68 MiB.
- **Rollouts.** The worker uses the `Recreate` strategy, so two clamd copies never run at once, and a 300 s grace period, longer than the slowest job.

## Network: `platform/vpc.tf`

The VPC is `10.40.0.0/16` with a public and a private subnet in each of two zones.

- **Zones are pinned by zone ID** (`use1-az1`, `use1-az2`), not by name. Zone names like `us-east-1a` map to different physical zones in each account. `use1-az3` was left out because it offers none of the m7i, m6i or t3 large instance types.
- **Private subnets are /19.** The VPC CNI gives every pod a real VPC IP address, so pod density is limited by subnet size.
- **Public subnets** are tagged `kubernetes.io/role/elb` and private ones `kubernetes.io/role/internal-elb`, so the AWS Load Balancer Controller can find them later.
- **One NAT gateway** in the first zone handles internet egress for both. A second one would double that cost for a resilience a lab does not need.
- **S3 and DynamoDB gateway endpoints** are free and keep that traffic, including ECR image layers, off the NAT gateway.

[architecture.md](../architecture.md#interface-endpoint-alternative) compares this with interface endpoints and lists Karpenter's limits in a fully private cluster.

## Cluster: `platform/eks.tf`, `nodes.tf`, `addons.tf`

- **Version 1.37 with upgrade policy `STANDARD`.** If a version slips into extended support, the control plane price goes from $0.10 to $0.60 per hour. `STANDARD` makes EKS upgrade the cluster instead.
- **API endpoint** is reachable privately from inside the VPC and publicly only from `admin_cidr`, your own IP.
- **Control plane logs** cover `audit` and `authenticator`. Terraform creates the log group first with 7-day retention. Otherwise EKS creates it on its own with no expiry.
- **`bootstrap_self_managed_addons = false`** stops EKS from installing unmanaged copies of the CNI, kube-proxy and CoreDNS. Terraform installs them as managed add-ons with pinned versions instead.
- **Add-on order matters.** The CNI, kube-proxy and the Pod Identity agent are DaemonSets, and nodes only become Ready once the CNI is running, so they go in before the node group. CoreDNS is a Deployment and needs nodes, so it goes in after.
- **System node group:** two `m6i.large` On-Demand nodes on Amazon Linux 2023, fixed at two. A custom launch template requires IMDSv2 with a hop limit of 1, so pods cannot reach the node's instance credentials, and gives each node an encrypted 20 GiB gp3 root volume.
- **Tags on nodes.** The provider's `default_tags` do not reach instances that a managed node group launches. The launch template copies them onto instances, volumes and network interfaces so cost reports can see them.

## GitOps: `gitops/`

Argo CD runs the app of apps pattern. `up.sh` applies one root Application, which points at `gitops/apps/`. Every file there is another Application.

`gitops/apps/argocd.yaml` describes Argo CD itself, using the same chart version (10.20.9) and the same values file that `up.sh` installed with. Once Argo CD is up, it takes ownership of its own objects, and upgrades happen through a Git change. That Application does not prune, so a bad commit cannot make Argo CD delete parts of itself.

The values file turns off Dex (no SSO) and notifications, keeps the Argo CD server internal, and sets CPU and memory requests on every component. EKS split cost allocation only counts pods that have requests.

`metrics-server` is the first add-on managed from Git. It gives `kubectl top`. The media containers were sized from cgroup peak memory instead, because `kubectl top` shows current use, not the peak.

### Why `up.sh` does not use `helm install`

The first bootstrap used `helm upgrade --install`. With Helm 4.2.1 the install stalled: the cluster's audit log showed Helm's last request was the cleanup step before the chart's pre-install hook, and nothing after it, well past Helm's own timeout. Instead of depending on that behaviour, `up.sh` now renders the chart with `helm template` and applies it with `kubectl apply --server-side`. The chart's pre-install Job runs as an ordinary Job, and Argo CD adopts everything a few seconds later. No Helm release is left in the cluster to go stale.

I also kept cluster installs out of Terraform. Configuring Terraform's Kubernetes or Helm provider from a cluster created in the same apply is a known source of failed plans and stuck destroys.

## Scripts: `scripts/`

**`up.sh`**
1. Refuses to start if the Argo CD version in the script and in `gitops/apps/argocd.yaml` disagree, or if your local `HEAD` is not what GitHub has.
2. Plans `platform/`, asks you to approve, applies, updates your kubeconfig and waits for nodes.
3. Installs Argo CD if it is not there, then applies the root Application.
4. Waits until every Application in `gitops/apps/` is `Synced` and `Healthy`.
5. Writes a results file with timings, the Kubernetes version, the Git revision and each Application's status, and uploads it to the evidence bucket.

**`down.sh`** follows the teardown order in [architecture.md](../architecture.md#teardown-order). Steps for things that do not exist yet are skipped, so the script does not need rewriting when load balancers, volumes or Karpenter arrive. Terraform still asks for your `yes`.

**`build-api-image.sh` and `build-worker-image.sh`** build an image, run its smoke tests, ask before pushing to ECR, and print the digest to put in `gitops/workloads/media/kustomization.yaml`. See [Images](#images-appdockerfile-and-the-build-scripts).

**`check-orphans.sh`** is read-only. It looks for 13 kinds of resource still tied to the cluster, by cluster tags or by the `project` tag: the cluster itself, instances, load balancers, network interfaces, security groups, EBS volumes, launch templates, instance profiles, NAT gateways, Elastic IPs, VPCs, the EKS log group, and Route 53 records other than the zone's own NS and SOA. It exits with an error if it finds any.

## Other ways to do this

- [terraform-aws-modules/eks](https://github.com/terraform-aws-modules/terraform-aws-eks): the community EKS module. Less code to write, more defaults to understand. I wrote the resources directly to see each one.
- [eksctl](https://docs.aws.amazon.com/eks/latest/eksctl/what-is-eksctl.html): a CLI that creates and manages clusters from a config file. Faster to start, but outside Terraform.
- [EKS Auto Mode](https://docs.aws.amazon.com/eks/latest/userguide/automode.html): AWS manages nodes, networking add-ons, load balancing and storage. It would replace much of `platform/` and Karpenter, with less control over each piece.
- [Flux](https://fluxcd.io/flux/): the other main GitOps tool, built as a set of Kubernetes controllers.
- [Argo CD cluster bootstrapping](https://argo-cd.readthedocs.io/en/stable/operator-manual/cluster-bootstrapping/): covers the app of apps pattern used here and the ApplicationSet alternative for many clusters.
- [Cluster Autoscaler](https://github.com/kubernetes/autoscaler/tree/master/cluster-autoscaler): the older node autoscaler that scales node groups. Karpenter launches right-sized nodes directly.
- [EKS access entries](https://docs.aws.amazon.com/eks/latest/userguide/access-entries.html) and the [aws-auth ConfigMap](https://docs.aws.amazon.com/eks/latest/userguide/auth-configmap.html): the two ways to map IAM to Kubernetes. The ConfigMap is deprecated.
- [EKS private clusters](https://docs.aws.amazon.com/eks/latest/userguide/private-clusters.html) and [Karpenter in private clusters](https://karpenter.sh/docs/getting-started/getting-started-with-karpenter/#private-clusters): what changes without a NAT gateway.
- [S3 event notifications](https://docs.aws.amazon.com/AmazonS3/latest/userguide/EventNotifications.html) and [S3 with EventBridge](https://docs.aws.amazon.com/AmazonS3/latest/userguide/EventBridge.html): S3 can send events straight to SQS, SNS or Lambda. EventBridge adds rule filtering, a delivery DLQ and more targets.
- [EKS Pod Identity](https://docs.aws.amazon.com/eks/latest/userguide/pod-identities.html) and [IRSA](https://docs.aws.amazon.com/eks/latest/userguide/iam-roles-for-service-accounts.html): the two ways to give pods IAM roles. IRSA needs an OIDC provider for each cluster.
- [GuardDuty Malware Protection for S3](https://docs.aws.amazon.com/guardduty/latest/ug/gdu-malware-protection-s3.html): a managed scanner for new S3 objects, instead of running ClamAV.
- [Using Lambda with S3](https://docs.aws.amazon.com/lambda/latest/dg/with-s3.html): processing uploads with functions instead of pods.
- [KEDA AWS SQS scaler](https://keda.sh/docs/latest/scalers/aws-sqs/): scales workers on queue depth, down to zero.
- [Kubernetes sidecar containers](https://kubernetes.io/docs/concepts/workloads/pods/sidecar-containers/): how native sidecars start before and stop after the main container.
- [Terraform S3 backend](https://developer.hashicorp.com/terraform/language/backend/s3): state locking options, including the DynamoDB table this repo does not use.
- [EKS Kubernetes version lifecycle](https://docs.aws.amazon.com/eks/latest/userguide/kubernetes-versions.html), [EKS pricing](https://aws.amazon.com/eks/pricing/) and [PrivateLink pricing](https://aws.amazon.com/privatelink/pricing/): the sources for the support and cost figures above.
