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
| `gitops/workloads/media/` | The Kustomize base for the media API and worker, and the worker's KEDA scaler |
| `gitops/workloads/worker-nodes/` | Karpenter's NodePool and EC2NodeClass for Spot worker nodes |
| `app/api/` | The media API: Python, FastAPI, its Dockerfile and locked dependencies |
| `app/worker/` | The media worker and the DLQ reconciler: Python, libvips, ffmpeg and ClamAV in one image |
| `scripts/` | `up.sh` starts a session, `down.sh` ends it, `check-orphans.sh` looks for leftovers, `build-api-image.sh` and `build-worker-image.sh` build, test and push the images, and `burst.py` runs load tests |

## Why a disposable lab

The cluster costs about $0.38 per hour while it runs, which is roughly $277 for a month left on, before any Spot worker hours. Most of that is the EKS control plane, two nodes and the NAT gateway, none of which do anything useful when nobody is working. So the expensive part is built at the start of a session and destroyed at the end.

What makes that safe is the split between roots. Everything that holds data or identity (state, encryption key, image repositories, DNS zone, evidence, cost data) lives in roots that `down.sh` never touches. A full rebuild then only has to recreate compute, networking and the edge, and it proves the whole platform can come back from code. Mine took 15 to 22 minutes from approving the plan to every application being healthy, depending on how many add-ons Argo CD had to sync.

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
| Route 53 zone `eks.josephdara.com` | `prevent_destroy`, delegated from Cloudflare with four NS records | Holds the certificate validation record, and the API hostname while a session runs. Keeping the zone keeps its name servers, so the delegation never has to change. |
| Evidence bucket | Versioning, SSE-S3, public access blocked, TLS only, `prevent_destroy` | Stores raw results, such as each bootstrap run's timings and Git revision |
| CUR 2.0 export | Hourly, with resource IDs and EKS split cost allocation data, Parquet, 33 selected columns, delivered to its own bucket | Per-resource and per-pod cost. The column list keeps the export and Athena scans small. |
| Glue database and crawler | Crawler has no schedule and skips the export's `metadata/` folder | Builds the Athena table from the export. Run it by hand after the first delivery. |
| Athena workgroup `eks-platform-cost` | Settings enforced, 1 GiB scan limit per query, results expire after 7 days | Caps the cost of a careless query |
| Cost allocation tags | `project`, `env` and `repo` set to `Active` | Lets cost reports group by these tags. Every resource gets them through the provider's `default_tags`. |
| Asset bucket, DynamoDB table, SQS queues, EventBridge rule and alarm | See [The media data path](#the-media-data-path-retainedassetstf-eventstf-recordstf) | Asset records, uploads and queued work survive a cluster rebuild |
| Cognito user pools | A main pool for users and a second pool that only exists to test that its tokens are refused | See [Sign-in](#sign-in-retainedauthtf) |
| ACM certificate for `api.eks.josephdara.com` | DNS-validated through the zone, `create_before_destroy` | Issued once and kept, so a rebuild never waits for validation |
| Seven IAM roles for pods | Trusted by EKS Pod Identity for one service account each | See [Workload identity](#workload-identity-retainedworkload-identitytf-platformworkload-identitytf) |
| Karpenter node role and the EC2 Spot service-linked role | The role Spot nodes run as, and the role EC2 needs before it accepts Spot requests made through the API | See [Spot workers](#spot-workers-gitopsappskarpenteryaml-kedayaml-gitopsworkloadsworker-nodes) |
| FIS role and experiment template | Interrupts one Spot worker node on demand | See [The Spot interruption drill](#the-spot-interruption-drill-retainedfistf) |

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

The roles live in `retained/`, so they survive every rebuild. Their trust policies accept the Pod Identity service only when the session tags name this cluster's ARN and the role's own namespace and service account. The cluster name is fixed, so the ARN is the same after every rebuild and the trust never changes. The associations that link each service account to its role are in `platform/` and are recreated with the cluster.

The permissions follow what each pod does:

- **API:** `PutObject` under `incoming/` (only so the presigned forms it signs are valid), `GetObject` under `processed/` (for download links), and `PutItem`, `GetItem` and `Query` on the table.
- **Worker:** receive, delete and change visibility on the work queue; `GetObjectVersion` and `PutObjectVersionTagging` under `incoming/`; `PutObject` under `processed/`; and `GetItem` and `UpdateItem` on the table.

- **Reconciler:** receive, change visibility and read attributes on the work DLQ; `GetObjectVersion` under `incoming/` to confirm an upload version exists; and `GetItem` and `UpdateItem` on the table. It cannot delete, send or move messages, so a redrive always needs an operator.
- **AWS Load Balancer Controller:** the IAM policy published with chart 3.7.1, kept as a file in `retained/policies/` so a chart upgrade is a reviewed policy change too.
- **ExternalDNS:** list hosted zones, list and change records in this zone only, and only `CREATE`, `UPSERT` and `DELETE` on `A`, `AAAA` and `TXT` records. It cannot touch the certificate validation record or the NS records.
- **Karpenter:** the controller policy published with Karpenter 1.15.4, with its statement IDs unchanged so a diff against the next release is easy to read. Launches, tagging and deletion are scoped to resources tagged for this cluster. Two parts are left out: instance-profile writes, because Terraform makes the profile, and `ec2:RebootInstances`, because node repair is off.
- **KEDA operator:** `sqs:GetQueueAttributes` on the work queue, and nothing else. It needs the queue's depth, not its messages.

The API and worker get `kms:Decrypt` and `kms:GenerateDataKey` only through S3 and only for the asset bucket's encryption context. With Bucket Keys, that context is the bucket ARN rather than the object's, so KMS cannot separate the prefixes. The S3 statements do that. On the cluster, the worker's role was refused when it tried to write to `incoming/`.

## The API: `app/api/`

A FastAPI app served by uvicorn on port 8080, with these endpoints:

| Endpoint | What it does |
|---|---|
| `GET /healthz` | Readiness and liveness. The only endpoint that needs no token, so the load balancer can health-check it. |
| `POST /assets` | Takes `{"media_type": "image"}` or `"video"`, writes a `PENDING` record and returns a presigned POST form |
| `GET /assets` | Lists the owner's assets, newest first, 20 per page by default, with an `after` cursor |
| `GET /assets/{id}` | Returns one asset's status, outputs and rejection reason |
| `GET /assets/{id}/outputs/{name}` | Returns a 5-minute download link for `thumbnail`, `poster` or `metadata`, only when the asset is `READY` |

The form is a presigned POST rather than a PUT URL, because a POST policy can enforce the exact key and a size range. S3 refuses a different key with `403` and a file over the limit with `EntityTooLarge`, before anything is stored. The limits are 10 MiB for images and 50 MiB for videos, and a form is valid for 5 minutes.

An owner can hold 25 forms that have not expired. The API writes a slot item and the `PENDING` record in one DynamoDB transaction, each with a condition: the slot must be free or expired, and the record must be new. Two requests cannot take the same slot, and the 26th request gets `429` with a `Retry-After` header that says when the oldest form expires.

The owner is the `sub` claim of the caller's access token. Every record and key is scoped to it, so an asset belonging to someone else returns `404`, the same answer as an asset that does not exist.

## The worker: `app/worker/`

The worker runs one job at a time and sorts each message before it does any work, as described in [architecture.md](../architecture.md#worker). The parts that matter for safety:

- **Size before download.** `HeadObject` reads the exact version's size and rejects anything over the record's limit, so a file written to the bucket by other means is never downloaded in full.
- **Type from bytes.** The worker reads the file's first bytes and accepts only JPEG, PNG, WebP, MP4 and WebM, and the detected type must match the media type the form was issued for. The uploaded content type is ignored, because the client controls it.
- **Scan first.** clamd scans the file through a shared folder before the type check and before any decoder opens it. A detection, or a file beyond clamd's scan limits, rejects the asset. A clamd error is retried. Scanning before the type check also means malware that is not a valid image, such as the EICAR test file, is reported as `malware` rather than `type`.
- **Decoders locked down.** libvips blocks every loader and re-enables only JPEG, PNG and WebP, and the worker checks that the loader libvips picked matches the detected type. Images over 40 megapixels are rejected. ffprobe and ffmpeg run with the demuxer forced to the detected container, only that format and the `file` protocol allowed, and a 60 s timeout.
- **Outputs.** A 512 px JPEG thumbnail at quality 85 with metadata stripped, or a 512 px poster frame taken 1 s into the video, plus `metadata.json` with the type, dimensions and, for video, the codec and duration.

The worker also serves `/healthz`, which fails if the poll loop has not run for 10 minutes, and `/metrics`, which reports job counts by result (`ready`, `rejected`, `retry`, `lost`, `discarded`), any drill switch that is on, and the version and build time of the loaded ClamAV daily database.

### Recovery

Every message is sorted on receipt by the asset's record, as the table in [architecture.md](../architecture.md#worker) shows. The pieces that keep work safe when something goes wrong:

- **One conditional claim.** A single DynamoDB update binds the upload version, sets `PROCESSING`, records a new attempt ID and the message ID, sets a 90 s lease and removes the pending TTL. It only succeeds from `PENDING`, `FAILED`, or `PROCESSING` with an expired lease, so two workers can never both hold an asset.
- **Heartbeats.** Every 30 s the worker extends its lease and keeps the message hidden until 30 s after the lease ends. If the worker dies, the message reappears only once another worker may claim.
- **Publishing is conditional.** Outputs go under the attempt's own prefix, and `READY` is written only if the record still names this attempt and its lease is live. A worker that lost its lease logs `lost its lease and did not publish`, and its outputs are never referenced.
- **Duplicates.** S3 can deliver an event twice, and each copy is its own SQS message. A copy whose ID differs from the recorded message is deleted while the lease is live, because the recorded message drives any retry.
- **Shutdown.** The pod has a 90 s grace period. On `SIGTERM` the worker stops polling and finishes its job. At 60 s, if the job is still running, it clears the lease and makes the message visible so another worker starts at once. 90 s fits inside the 2-minute warning a Spot instance gets before EC2 reclaims it. `SHUTDOWN_GRACE_SECONDS` in the worker's environment must match the pod's grace period, and the worker refuses to start if it is 30 s or less.
- **Retries and the DLQ.** A transient error, such as clamd being down, releases the lease and hides the message for `min(30 * 2^(n-1), 300)` seconds. After 5 receives SQS moves the message to the work DLQ.

### The reconciler: `media_worker.reconcile`

A DLQ message on its own does not say whether the work failed, so a redrive could repeat work that later succeeded, or leave an asset `PROCESSING` forever. The reconciler settles that first. It reads every DLQ message and decides per message:

| Record | Action |
|---|---|
| `READY` or `REJECTED` | `terminal`: nothing to do, the redriven copy will be discarded |
| `FAILED` | `already-failed` |
| `PROCESSING`, same message, lease expired | `set-failed` with reason `retries-exhausted` |
| `PROCESSING`, different message | `stale-message`: the recorded message drives the retry |
| `PROCESSING`, lease still live | `lease-active`: not safe yet |
| `PENDING`, key matches and the upload version exists | `set-failed`, binding that version and removing the pending TTL |

Messages with no record, a key that is not an asset key, or a version other than the bound one are safe to redrive, because the worker discards them. A `PENDING` record whose key does not match, or whose version cannot be confirmed, is reported as not safe.

Both `set-failed` updates are conditional, so if a worker claims the asset at the same moment, the update fails, the claim stands, and the reconciler reports `changed-meanwhile`. It makes every message it read visible again and ends with a verdict: `ready` when every message is settled, `not-ready` otherwise, or `empty`. It runs as a suspended CronJob, so it only runs when an operator creates a Job from it, and it has a `--pause-before-update` option that holds it between reading and writing, which the drills used to force that race.

### Drill switches

Three settings, `TEST_PAUSE_FIRST_ATTEMPT_SECONDS`, `TEST_EXTRA_JOB_SECONDS` and `TEST_SCANNER_UNAVAILABLE`, make the worker pause before publishing, hold a job longer, or treat the scanner as down. They let each recovery path be tested on the real cluster with real AWS services instead of mocks. They are off in Git, the worker logs a warning for each one that is on, and `/metrics` reports them, so a forgotten switch is visible.

## Images: `app/*/Dockerfile` and the build scripts

Both images are built the same way, so that a digest in Git describes exactly what runs:

- **Base pinned by digest.** The scripts resolve `python:3.13-slim` and `clamav/clamav-debian:1.5_base` to digests at build time and record them.
- **Hash-locked dependencies.** pip installs with `--require-hashes` and only from wheels. pyvips is the one exception: newer releases are published only as source, so it is built from a hash-pinned source archive using hash-pinned build tools, with no network access during the build.
- **Signatures in the image.** The worker image downloads the ClamAV signatures at build time, and the build fails if the daily database is more than 48 hours old. The tag carries the daily version, for example `e40a69e6d15c-db28210`. clamd starts in about 10 seconds with no download, and the digest records which signatures scanned a file. Updating signatures means rebuilding the image.
- **Smoke tests with the pod's restrictions.** Before pushing, each script runs the image read-only, with no capabilities and no privilege escalation. The API must answer `/healthz` as uid 1000. clamd must pass a clean file, find EICAR, pass a file of exactly 50 MiB and flag one a byte larger. The worker must refuse a GIF and produce a 512 px thumbnail and poster.
- **Revision checks.** A script refuses to build if your local `HEAD` differs from GitHub or the app folder has uncommitted changes, so an image's revision label always matches a commit.

## Workload manifests: `gitops/workloads/media/`

A Kustomize base with the namespace, both Deployments, their service accounts and the API Service. `gitops/apps/media.yaml` points Argo CD at it with automated sync, pruning and self-heal.

- **Config.** A `configMapGenerator` makes four config maps: `media` (region, table, bucket, queue URL) for every pod, `api` (the Cognito issuer and app client), `worker` (lease, heartbeat, backoff and the drill switches) and `reconciler` (the DLQ URL). Kustomize adds a hash of the contents to each name, so a change rolls only the pods that use it.
- **Images.** Both are referenced by digest in the `images` list. Promoting a release is a commit that changes a digest.
- **Pod Security.** The namespace enforces the `restricted` profile. Every container runs as uid 1000 with a read-only root filesystem, the runtime's default seccomp profile, no privilege escalation and all capabilities dropped.
- **ClamAV as a native sidecar.** clamd is an init container with `restartPolicy: Always`. Kubernetes starts it first, waits for its startup probe (`clamdscan --ping`, up to 3 minutes), then starts the worker, and on shutdown stops it after the worker, so a scan in progress can finish. The two containers share the clamd socket and the scan folder through `emptyDir` volumes with size limits.
- **Sized from measurements.** clamd requests and is limited to 1,600 MiB: the measured peak of 1,245 MiB, from scanning a 40-megapixel PNG, plus 25 percent. The worker requests 512 MiB and is limited to 1 GiB, against a measured peak of 208 MiB. The API requests 128 MiB and is limited to 256 MiB, against a measured peak of 68 MiB.
- **Ephemeral storage.** Each container requests and is limited in ephemeral storage. The worker gets up to 1.5 GiB for ffmpeg's temporary files, so a large video cannot fill the node's disk.
- **Rollouts.** The worker uses a rolling update with `maxUnavailable: 0`, so new pods start before old ones stop, and a 90 s grace period. Each pod has its own clamd, and on Spot nodes Karpenter adds capacity for the extra pods.
- **Placement.** The worker selects the `workload: media-worker` node label and tolerates the matching taint, so it runs only on Spot nodes from the `workers` NodePool. It carries `karpenter.sh/do-not-disrupt`, so consolidation leaves a node alone while a worker runs on it. KEDA removes workers as the queue empties, and the empty node goes after that. The API and the reconciler stay on the system nodes.
- **API availability.** The API runs 2 replicas, because a single pod went down with its node during AZ rebalancing, which ignores PodDisruptionBudgets.
  - A topology spread rule keeps one pod per node. `matchLabelKeys: [pod-template-hash]` makes it count only pods of the same release, since during a rollout the old release's pods would otherwise tip the count and put both new pods on one node. `nodeTaintsPolicy: Honor` leaves out nodes the API cannot use, so Spot workers and a cordoned node do not look like empty slots.
  - The namespace label `elbv2.k8s.aws/pod-readiness-gate-inject: enabled` adds the load balancer's readiness gate, so a new pod is ready only once the target group reports it healthy. A rollout then never stops the last healthy pod before its replacement takes traffic.
  - A 15 s `preStop` sleep keeps a stopping pod answering while the load balancer deregisters it.
  - A PodDisruptionBudget lets one pod go at a time in drains and node group updates.
  - The spread rule only applies when a pod is scheduled. After a drain, both pods stay on the surviving node until the next rollout.
- **Replica count.** The worker Deployment is created at 0 replicas, and KEDA sets the count after that. The media Application ignores `/spec/replicas` with `RespectIgnoreDifferences`, so a sync never resets it. Leaving the field unset would mean 1 replica, and a Spot node, at every bootstrap.
- **Ingress.** One Ingress for the API host, described in [The edge](#the-edge-gitopsappsaws-load-balancer-controlleryaml-external-dnsyaml-platformedgetf).
- **Reconciler.** A CronJob with `suspend: true` and no retries, running the worker image with its own service account.

## Network: `platform/vpc.tf`

The VPC is `10.40.0.0/16` with a public and a private subnet in each of two zones.

- **Zones are pinned by zone ID** (`use1-az1`, `use1-az2`), not by name. Zone names like `us-east-1a` map to different physical zones in each account. `use1-az3` was left out because it offers none of the m7i, m6i or t3 large instance types.
- **Private subnets are /19.** The VPC CNI gives every pod a real VPC IP address, so pod density is limited by subnet size.
- **Public subnets** are tagged `kubernetes.io/role/elb` and private ones `kubernetes.io/role/internal-elb`, so the AWS Load Balancer Controller finds them without subnet IDs in Git. The API load balancer sits in the public subnets.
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

## Spot workers: `gitops/apps/karpenter.yaml`, `keda.yaml`, `gitops/workloads/worker-nodes/`

Workers sit idle most of the time and every job is safe to retry, so they run on Spot instances that exist only while there is work. Two controllers share the job: KEDA decides how many worker pods to run, and Karpenter launches nodes for pods that have nowhere to go.

**KEDA** (chart 2.21.1) watches the work queue through the ScaledObject in `gitops/workloads/media/scaling.yaml`.

- **One worker per 5 messages, from 0 to 24.** Visible and in-flight messages both count, so a worker in the middle of a job is not scaled away.
- **Checked every 10 s, scale to zero after 120 s** with an empty queue.
- **Its own identity.** The TriggerAuthentication uses the operator's Pod Identity role (`identityOwner: keda`), which may only read the queue's attributes. The worker's role is never borrowed.
- **Fields KEDA writes itself.** The operator generates its own certificates and writes the CA into its APIService and admission webhook. The Application ignores those fields so it does not fight the operator.

**Karpenter** (chart 1.15.4) runs two replicas on the system nodes, never on the nodes it manages.

- **NodePool `workers`.** Spot only, amd64, instance categories c, m and r of generation 6 or newer, sizes large to 2xlarge. That is many Spot pools to choose from, and Karpenter picks the cheapest that fits the pending pods. The cap is 16 vCPUs, half my 32-vCPU Spot quota, so replacements still fit during an interruption.
- **Taint.** Nodes carry `workload=media-worker:NoSchedule`, and only the worker tolerates it, so controllers and the API never land on Spot.
- **Consolidation.** `WhenEmptyOrUnderutilized` after 60 s. Empty nodes can all go at once; underused or drifted nodes go one at a time, and unhealthy nodes are not replaced automatically.
- **EC2NodeClass `workers`.** The AMI is pinned (`al2023@v20261210`), so a new AMI is a reviewed Git change. Nodes get the same IMDSv2 hop limit of 1 as the system nodes, an encrypted 40 GiB gp3 volume and the cost tags, which Terraform's default tags cannot reach. Subnets and the security group are found by `karpenter.sh/discovery` tags, which `platform/` sets.
- **Node identity.** The node role lives in `retained/`. `platform/` wraps it in an instance profile and gives it an `EC2_LINUX` access entry, so the controller needs no IAM write permissions and `terraform destroy` removes the profile.
- **Interruption queue.** `platform/karpenter.tf` creates an SQS queue and five EventBridge rules from Karpenter's published template: Spot interruption warnings, rebalance recommendations, AWS Health events, instance state changes and capacity reservation warnings. When a notice arrives, Karpenter taints the node, starts draining it and requests a replacement.

**`do-not-disrupt` with a drain deadline.** Workers carry `karpenter.sh/do-not-disrupt`, so consolidation never evicts one mid-job. On its own, the annotation also blocks an interruption drain: in the first drill, a busy node kept taking jobs until EC2 reclaimed it, and the replacement was requested more than 2 minutes late. The NodePool's `terminationGracePeriod: 90s` fixes that. It is the longest a drain may take, and it overrides the annotation. Karpenter deletes each pod at the node's deadline minus the pod's own grace period, and the worker's grace period is also 90 s, so a draining worker gets `SIGTERM` as the drain starts. It then finishes its job or hands it back at 60 s, inside the 2-minute Spot warning.

**The Spot service-linked role.** EC2 needs `AWSServiceRoleForEC2Spot` before it accepts a Spot request, but creates it on its own only for requests made in the console. Karpenter uses the API, so `retained/karpenter.tf` creates the role. Without it, every launch fails with `AuthFailure.ServiceLinkedRoleCreationNotPermitted`.

## The Spot interruption drill: `retained/fis.tf`

An AWS Fault Injection Service experiment template sends a real Spot interruption notice to one worker node, with the 2-minute warning, so the drain and the worker's shutdown can be tested without waiting for AWS to reclaim capacity.

- **Target.** One running Spot instance tagged with the `workers` NodePool and this cluster. If none is running, the experiment fails instead of doing nothing.
- **Its role.** Trusted only by FIS experiments in this account and Region. It may call `ec2:SendSpotInstanceInterruptions` only on instances tagged with the `workers` NodePool, plus `ec2:DescribeInstances` to find them. The IAM policy simulator confirmed it is denied on any other instance and for `TerminateInstances`.
- **Kept in `retained/`.** The template does not depend on the cluster, so it survives rebuilds and its ID stays the same. `terraform output fis_experiment_template_id` prints it.
- **Cost.** $0.10 per action-minute, so one run is $0.20.

The `TEST_EXTRA_JOB_SECONDS` drill switch holds each job longer, so the node is busy when the notice arrives. The [runbook](RUNBOOK.md#run-the-spot-interruption-drill) has the steps.

## The edge: `gitops/apps/aws-load-balancer-controller.yaml`, `external-dns.yaml`, `platform/edge.tf`

**AWS Load Balancer Controller** (chart 3.7.1) turns the API Ingress into an internet-facing ALB.

- **Region and VPC are set explicitly.** Pods cannot read instance metadata because of the hop limit of 1, so the controller is given the region and finds the VPC by its `Name` tag.
- **Target type `ip`.** The ALB sends traffic straight to pod IPs, which the VPC CNI makes routable, with no NodePort hop.
- **HTTPS only.** The listener is 443 with `ELBSecurityPolicy-TLS13-1-2-2021-06`. There is no port 80 listener to redirect from. The controller finds the ACM certificate by the Ingress host, so a replaced certificate needs no change in Git.
- **Two replicas**, so its admission webhooks keep answering while one pod restarts. The Service webhook is off, because nothing here uses LoadBalancer Services.

**The security group** comes from Terraform in `platform/edge.tf`, not from the controller. It allows 443 only from `admin_cidr`, which lives in a gitignored `terraform.tfvars`, so my IP never reaches the public repository. The Ingress refers to the group by name, and the controller adds the rule that lets the ALB reach the pods.

**ExternalDNS** (chart 1.24.0) watches Ingresses and writes the API hostname into the retained zone, with a TXT record that marks it as its own. `policy: sync` means it also deletes the record when the Ingress goes, which the teardown relies on. `domainFilters` and its IAM role both limit it to this one zone.

**The certificate** is in `retained/`, validated through a CNAME in the same zone. Requesting and validating a certificate every session would add minutes to each rebuild, and a kept certificate costs nothing. Between sessions no load balancer uses it, so ACM marks it ineligible for managed renewal, and the runbook covers replacing it.

## Sign-in: `retained/auth.tf`

**The user pool** is on the Lite tier with `AllowAdminCreateUserOnly`, so nobody can sign themselves up; Cognito answers a sign-up call with `NotAuthorizedException`. Account recovery is admin only, passwords need 14 characters with all four character classes, and the pool has deletion protection and `prevent_destroy`, because deleting it would change every user's `sub` and orphan their assets.

**App clients** have no secret and allow only `ADMIN_USER_PASSWORD_AUTH` and refresh tokens, so tokens are issued only to callers with AWS credentials for the pool. Access and ID tokens last 60 minutes. A second client, `other`, and a second pool exist only so the tests can show that their tokens are refused.

**The API checks every token itself** with PyJWT:

- the signature, with RS256 only, against the key from the pool's JWKS endpoint that matches the token's `kid`
- `iss` equals the pool's issuer URL, and `exp` has not passed, allowing 30 s of clock skew
- `token_use` is `access`, so an ID token is refused
- `client_id` is the `api` client, so a token from another client of the same pool is refused

Any failure is `401`. If the JWKS endpoint cannot be reached the API returns `503`, so an outage is not mistaken for a bad token. I checked tokens in the API rather than at the load balancer, because the API needs the `sub` for every ownership check anyway, and this keeps one place where the rules live.

## GitOps: `gitops/`

Argo CD runs the app of apps pattern. `up.sh` applies one root Application, which points at `gitops/apps/`. Every file there is another Application.

`gitops/apps/argocd.yaml` describes Argo CD itself, using the same chart version (10.20.9) and the same values file that `up.sh` installed with. Once Argo CD is up, it takes ownership of its own objects, and upgrades happen through a Git change. That Application does not prune, so a bad commit cannot make Argo CD delete parts of itself.

The values file turns off Dex (no SSO) and notifications, keeps the Argo CD server internal, and sets CPU and memory requests on every component. EKS split cost allocation only counts pods that have requests.

`metrics-server` gives `kubectl top`. The AWS Load Balancer Controller, ExternalDNS, Karpenter and KEDA are the other add-ons, each one Application file, and `worker-nodes` deploys the NodePool and EC2NodeClass. The media containers were sized from cgroup peak memory instead, because `kubectl top` shows current use, not the peak.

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

**`down.sh`** follows the teardown order in [architecture.md](../architecture.md#teardown-order). The load balancer, its target groups and security groups are not in Terraform state, so the script deletes the Ingress while the controller still runs and waits up to 10 minutes for them to go, then waits for ExternalDNS to remove its records. Only then does `terraform destroy` run, so it never trips over a security group the controller still uses. It then deletes Karpenter's NodePools, waits for their Spot nodes to go and deletes the EC2NodeClass while the controller still runs, so no instance or launch template is left outside Terraform. Steps for things that do not exist, such as volumes, are skipped. Terraform still asks for your `yes`.

**`build-api-image.sh` and `build-worker-image.sh`** build an image, run its smoke tests, ask before pushing to ECR, and print the digest to put in `gitops/workloads/media/kustomization.yaml`. See [Images](#images-appdockerfile-and-the-build-scripts).

**`burst.py`** is a load test client using only Python's standard library. `fixtures` makes test images and videos with ffmpeg in the worker image. `run` reads one access token per test user from environment variables, never writing or printing them, asks the API for upload forms (waiting when the 25-form limit answers `429`), uploads to S3, waits for every asset to finish, and records the cluster every 2 seconds until the workers are back to zero. `--verify` downloads each derivative and checks it is a JPEG. `record` samples the cluster without uploading. `summarize` writes `summary.json` with the cold-start timeline, peak pods and nodes, upload-to-`READY` percentiles, duplicates, DLQ depth and API health probes. Each run's folder goes to the evidence bucket.

**`check-orphans.sh`** is read-only. It looks for 14 kinds of resource still tied to the cluster, by cluster tags or by the `project` tag: the cluster itself, instances, load balancers, target groups, network interfaces, security groups, EBS volumes, launch templates, instance profiles, NAT gateways, Elastic IPs, VPCs, the EKS log group, and `A`, `AAAA` or `TXT` records in the zone, which only ExternalDNS writes. It exits with an error if it finds any.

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
- [Karpenter disruption](https://karpenter.sh/docs/concepts/disruption/): consolidation, interruption handling, `do-not-disrupt` and `terminationGracePeriod`, the settings behind the worker's drain behaviour.
- [EC2 Spot best practices](https://docs.aws.amazon.com/AWSEC2/latest/UserGuide/spot-best-practices.html): why spreading across many instance types matters.
- [AWS FIS Spot interruption action](https://docs.aws.amazon.com/fis/latest/userguide/fis-actions-reference.html): the action the drill uses. Its other EC2 and EKS actions can stop instances or terminate nodes instead.
- [Kubernetes topology spread constraints](https://kubernetes.io/docs/concepts/scheduling-eviction/topology-spread-constraints/): the rule that spreads the API pods, including `matchLabelKeys` and `nodeTaintsPolicy`. Pod anti-affinity is the stricter alternative.
- [Pod readiness gate](https://kubernetes-sigs.github.io/aws-load-balancer-controller/latest/deploy/pod_readiness_gate/): how the load balancer controller holds a pod's readiness until its target is healthy.
- [Managed node groups](https://docs.aws.amazon.com/eks/latest/userguide/managed-node-groups.html) and [their update behavior](https://docs.aws.amazon.com/eks/latest/userguide/managed-node-update-behavior.html): node group updates respect PodDisruptionBudgets, and AZ rebalancing does not.
- [Kubernetes sidecar containers](https://kubernetes.io/docs/concepts/workloads/pods/sidecar-containers/): how native sidecars start before and stop after the main container.
- [AWS Load Balancer Controller](https://kubernetes-sigs.github.io/aws-load-balancer-controller/latest/) and the [Gateway API](https://gateway-api.sigs.k8s.io/): Ingress is the older and simpler Kubernetes routing API. The Gateway API splits the load balancer and its routes between teams.
- [ExternalDNS](https://kubernetes-sigs.github.io/external-dns/latest/): the controller used here. The other route is writing records in Terraform, which needs the load balancer's name before it exists.
- [cert-manager](https://cert-manager.io/docs/): issues certificates inside the cluster, often from Let's Encrypt. ACM is free with an ALB and keeps private keys out of the cluster.
- [ALB user authentication](https://docs.aws.amazon.com/elasticloadbalancing/latest/application/listener-authenticate-users.html) and [API Gateway JWT authorizers](https://docs.aws.amazon.com/apigateway/latest/developerguide/http-api-jwt-authorizer.html): checking tokens at the edge instead of in the API.
- [Verifying a Cognito JSON web token](https://docs.aws.amazon.com/cognito/latest/developerguide/amazon-cognito-user-pools-using-tokens-verifying-a-jwt.html): the checks the API makes, as AWS documents them.
- [SQS dead-letter queue redrive](https://docs.aws.amazon.com/AWSSimpleQueueService/latest/SQSDeveloperGuide/sqs-configure-dead-letter-queue-redrive.html): the move task used after reconciliation.
- [Terraform S3 backend](https://developer.hashicorp.com/terraform/language/backend/s3): state locking options, including the DynamoDB table this repo does not use.
- [EKS Kubernetes version lifecycle](https://docs.aws.amazon.com/eks/latest/userguide/kubernetes-versions.html), [EKS pricing](https://aws.amazon.com/eks/pricing/) and [PrivateLink pricing](https://aws.amazon.com/privatelink/pricing/): the sources for the support and cost figures above.
