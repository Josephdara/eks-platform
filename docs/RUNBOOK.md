# Runbook

This runbook takes you from an empty AWS account to a running EKS cluster where Argo CD manages its own install, its add-ons and the media API and worker from Git. It shows how to build the two images, sign in as a test user, upload a file over HTTPS and get a thumbnail back, and how to recover work that ended up in the dead-letter queue. When you finish a session, it tears everything disposable down and proves nothing was left behind.

**Expected result:** `./scripts/up.sh` ends with `All Applications Synced and Healthy`, an uploaded image reaches `READY` with a thumbnail at `https://api.<your-subdomain>`, and `./scripts/down.sh` ends with `No orphaned resources found.`

Everything runs in `us-east-1`.

## Prerequisites

- An AWS account you can sign in to as root once, for the console steps below.
- A domain whose DNS you control. I use Cloudflare for `josephdara.com` and delegate one subdomain to Route 53.
- A GitHub account.
- These tools. The versions are the ones this runbook was tested with.

| Tool | Version tested |
|---|---|
| Terraform | 1.16.4 |
| AWS CLI | 2.43.3 |
| kubectl | 1.37.0 |
| Helm | 4.2.1 |
| Docker with Buildx | 29.8.0 |
| jq | any recent |
| git | 2.54 |
| GitHub CLI (`gh`) | 2.96.0, optional |

## Values to replace

These are mine. Change them to yours before you run anything.

| Value in this repo | Where it lives | Replace with |
|---|---|---|
| `eks.josephdara.com` | `retained/locals.tf` (`domain_name`), `domainFilters` in `gitops/apps/external-dns.yaml` | A subdomain of a domain you control |
| `api.eks.josephdara.com` | Both `host` values in `gitops/workloads/media/ingress.yaml` | `api.` followed by your subdomain. It must match the certificate, which Terraform names the same way. |
| `Josephdara/eks-platform` | `repoURL` in `gitops/bootstrap/root-app.yaml` and `gitops/apps/argocd.yaml` | Your GitHub owner and repository |
| `<account-id>` | Bucket names, ARNs and URLs in this runbook | Your 12-digit AWS account ID |
| `<admin-ip>` | `platform/terraform.tfvars` (you create it) | The public IP that may reach the Kubernetes API |
| `terraform-admin` | `retained/data.tf`, `platform/data.tf` | The admin role name, if you use a different one |
| `bootstrap`, `saa-lab`, `saa-lab-tf` | `~/.aws/config`; the scripts default to `saa-lab-tf` | Your profile names. Set `AWS_PROFILE` when you run the scripts if yours differ. |
| `<mfa-device-name>` | `~/.aws/config` | The name of your IAM user's MFA device |
| `048543278169` | `gitops/workloads/media/kustomization.yaml`: `ASSET_BUCKET`, `WORK_QUEUE_URL`, `WORK_DLQ_URL` and both image names | Your account ID. Copy the values from `terraform output` in `retained/`. |
| `COGNITO_ISSUER` and `COGNITO_CLIENT_ID` | `gitops/workloads/media/kustomization.yaml` | The `cognito_issuer` and `cognito_api_client_id` outputs of `retained/` |
| `queueURL` | `gitops/workloads/media/scaling.yaml` | Your `work_queue_url` output from `retained/` |
| `https://api.eks.josephdara.com` | The `--api` default in `scripts/burst.py` | Your API URL. Pass `--api` or set `API` when you run it. |
| `test-user-1`, `test-user-2` | The burst command in this runbook | Your test user names |
| Both image `digest` values | `gitops/workloads/media/kustomization.yaml` | The digests of your own images, printed by the build scripts |

## One-time setup outside code

These steps happen in the AWS console, at your DNS provider or on GitHub. None of them are in Terraform.

### 1. Create a budget alert first

Do this before you create anything else.

In **Billing and Cost Management > Budgets**, create a monthly cost budget. Mine is $50 with three email alerts: actual spend above 85%, actual spend above 100%, and forecasted spend above 100%.

### 2. Create the admin identities

Terraform and the scripts never use root. Create these in IAM:

- **IAM user `bootstrap`** with an MFA device and an access key. Its only permission is `sts:AssumeRole` on the admin role.
- **IAM role `terraform-admin`** with `AdministratorAccess`, a maximum session duration of 8 hours (28800 seconds), and a trust policy that allows only `bootstrap`, only when `aws:MultiFactorAuthPresent` is `true`.

Then add three profiles to `~/.aws/config`. Put the access key for `bootstrap` in `~/.aws/credentials` under `[bootstrap]`.

```ini
[profile bootstrap]
region = us-east-1

[profile saa-lab]
role_arn = arn:aws:iam::<account-id>:role/terraform-admin
source_profile = bootstrap
mfa_serial = arn:aws:iam::<account-id>:mfa/<mfa-device-name>
role_session_name = saa-lab
duration_seconds = 28800
region = us-east-1

[profile saa-lab-tf]
credential_process = aws configure export-credentials --profile saa-lab --format process
region = us-east-1
```

`saa-lab` asks for your MFA code once and caches the role session for 8 hours. `saa-lab-tf` hands that cached session to Terraform and the scripts, which cannot answer an MFA prompt themselves.

**Check it worked.** Run this and type your MFA code:

```bash
aws sts get-caller-identity --profile saa-lab
```

The `Arn` in the output ends in `assumed-role/terraform-admin/saa-lab`.

### 3. Check your vCPU quotas

New accounts often start at 5 vCPUs for On-Demand and 5 for Spot. Two `m6i.large` nodes use 4, and a managed node group update briefly adds a node, so 5 is too tight. Check yours:

```bash
aws service-quotas get-service-quota --service-code ec2 --quota-code L-1216C47A --profile saa-lab-tf --query 'Quota.[QuotaName,Value]' --output text
```

```bash
aws service-quotas get-service-quota --service-code ec2 --quota-code L-34B43A08 --profile saa-lab-tf --query 'Quota.[QuotaName,Value]' --output text
```

The first is Running On-Demand Standard instances, the second is All Standard Spot Instance Requests. If either is below what you need, request an increase in the **Service Quotas** console. I run with 16 On-Demand and 32 Spot.

### 4. Opt in to split cost allocation data

In the Billing and Cost Management console, opt in to split cost allocation data for Amazon EKS. The CUR export in `retained/` already asks for it, but the data only appears after this account-level opt-in. See [Understanding split cost allocation data](https://docs.aws.amazon.com/cur/latest/userguide/split-cost-allocation-data.html).

### 5. Allow console access to the cluster

The root user cannot see Kubernetes objects in the EKS console, because only `terraform-admin` has an access entry. To use the console:

1. In **IAM > Users > bootstrap > Security credentials**, enable console access and set a password.
2. Sign in at `https://<account-id>.signin.aws.amazon.com/console` as `bootstrap`, with your MFA code.
3. Open the account menu at the top right, choose **Switch role**, and enter your account ID and `terraform-admin`.

**Check it worked.** With a cluster running, **EKS > Clusters > eks-platform > Resources** lists pods and Deployments.

## First-time setup

Run every Terraform command from inside the root's own folder. Running it from the repository root fails with `No configuration files`.

### 1. Create the state bucket

The state bucket cannot store its own state until it exists, so the first apply is local.

1. In `bootstrap/versions.tf`, comment out the `backend "s3"` block.
2. Apply:

   ```bash
   cd bootstrap
   ```

   ```bash
   AWS_PROFILE=saa-lab-tf terraform init
   ```

   ```bash
   AWS_PROFILE=saa-lab-tf terraform apply
   ```

   Expect `6 added`. The output `state_bucket_name` is `eks-platform-state-<account-id>-us-east-1`.

3. Create `bootstrap/backend.hcl` (it is gitignored):

   ```hcl
   bucket = "eks-platform-state-<account-id>-us-east-1"
   region = "us-east-1"
   ```

4. Restore the `backend "s3"` block, then move the state into the bucket. Answer `yes` when Terraform asks to copy the state.

   ```bash
   AWS_PROFILE=saa-lab-tf terraform init -migrate-state -backend-config=backend.hcl
   ```

**Check it worked.** `AWS_PROFILE=saa-lab-tf terraform plan` reports `No changes.` You can then delete the local `terraform.tfstate` and `terraform.tfstate.backup`.

### 2. Create the retained resources

Copy `bootstrap/backend.hcl` to `retained/backend.hcl` and `platform/backend.hcl`. Each root uses the same bucket with its own key.

```bash
cd ../retained
```

```bash
AWS_PROFILE=saa-lab-tf terraform init -backend-config=backend.hcl
```

```bash
AWS_PROFILE=saa-lab-tf terraform apply
```

The plan creates 76 resources: the KMS key, two ECR repositories, the Route 53 zone, the evidence bucket, the CUR export with its bucket, Glue database, crawler and Athena workgroup, the cost allocation tags, the media pipeline's data layer, two Cognito user pools with their app clients, the API's ACM certificate with its DNS validation record, seven IAM roles for pods, and the pieces that run workers on Spot. The data layer is the asset bucket, the DynamoDB table, the work queue and two dead-letter queues, and the EventBridge rule with its alarm. The Spot pieces are the node role Karpenter's instances use, the EC2 Spot service-linked role, and the FIS role and experiment template for the interruption drill.

The Spot service-linked role exists once per account. EC2 creates it on its own only when you request Spot from the console, and Karpenter requests Spot through the API, so Terraform creates it here. If you have launched Spot from the console in this account before, the role already exists and Terraform cannot create it a second time. My account did not have it, so I have not run that case.

The KMS key, the Route 53 zone, the three buckets, the DynamoDB table and both user pools have `prevent_destroy` set. Terraform refuses to delete them, on purpose. The table and the user pools also have deletion protection.

> **Note:** ACM validates the certificate through DNS, so it cannot be issued until the subdomain is delegated in the next step. I built the certificate after my delegation already existed, so I have not run this order from a fresh account. If the apply waits on `aws_acm_certificate_validation`, finish step 3, then run `terraform apply` again.

**Check it worked.** List the zone's name servers, which you need for the next step:

```bash
AWS_PROFILE=saa-lab-tf terraform output zone_name_servers
```

### 3. Delegate the subdomain to Route 53

At your DNS provider, add four `NS` records for the subdomain (for me, `eks` in the `josephdara.com` zone), one for each name server from the previous step.

**Check it worked.** Your provider's name servers return the Route 53 ones:

```bash
dig +short NS eks.josephdara.com
```

You see the same four `awsdns` name servers. Changes can take a few minutes to show up.

### 4. Create the test users

Sign-up is turned off, so users only exist if an administrator creates them. Create two users in the main pool and one in the second pool, which exists only so you can check that the API refuses its tokens.

You choose each password and type it at a hidden prompt, so it never appears on a command line or in your shell history. Passwords need at least 14 characters with upper and lower case letters, a number and a symbol. Keep them in your password manager.

From `retained/`, read the pool IDs:

```bash
POOL=$(AWS_PROFILE=saa-lab-tf terraform output -raw cognito_user_pool_id)
```

```bash
FOREIGN_POOL=$(AWS_PROFILE=saa-lab-tf terraform output -raw cognito_foreign_user_pool_id)
```

Define a helper that asks for a password and sets it as permanent:

```bash
setpw() { printf 'Password for %s: ' "$2"; read -rs PW; echo; aws cognito-idp admin-set-user-password --profile saa-lab-tf --user-pool-id "$1" --username "$2" --password "$PW" --permanent && echo "$2 ready"; unset PW; }
```

Create each user without sending an invitation, then set its password. Run these one at a time:

```bash
aws cognito-idp admin-create-user --profile saa-lab-tf --user-pool-id "$POOL" --username test-user-1 --message-action SUPPRESS --query User.Username --output text && setpw "$POOL" test-user-1
```

```bash
aws cognito-idp admin-create-user --profile saa-lab-tf --user-pool-id "$POOL" --username test-user-2 --message-action SUPPRESS --query User.Username --output text && setpw "$POOL" test-user-2
```

```bash
aws cognito-idp admin-create-user --profile saa-lab-tf --user-pool-id "$FOREIGN_POOL" --username foreign-user-1 --message-action SUPPRESS --query User.Username --output text && setpw "$FOREIGN_POOL" foreign-user-1
```

**Check it worked.** Each command prints the user name and then `<user> ready`. If you lose a password later, run `setpw` again for that user. The user keeps its `sub`, so its assets stay its own.

### 5. Publish the repository

Argo CD reads `gitops/` from GitHub without credentials, so the repository must be public.

> **Warning:** everything you commit becomes visible to anyone. State, `backend.hcl` and `terraform.tfvars` are gitignored. Run `git status` and read the list before your first commit.

```bash
git add -A
```

```bash
git status --short
```

```bash
git commit -m "Initial commit"
```

```bash
gh repo create <github-owner>/eks-platform --public --source=. --remote=origin --push
```

### 6. Allow your IP to reach the cluster and the API

Find your public IP:

```bash
curl -s https://checkip.amazonaws.com
```

Create `platform/terraform.tfvars` (it is gitignored):

```hcl
admin_cidr = "<admin-ip>/32"
```

This one address may reach both the Kubernetes API and the API's load balancer. If your IP changes later, see [Your IP changed](#your-ip-changed).

### 7. Build and publish the images

The media workload runs two images from your ECR repositories. Build both before your first session, or the `media` Application cannot start.

Each build script checks that Docker is running, that your local `HEAD` matches `origin/main` and that the app folder has no uncommitted changes. It then resolves the base image to a digest, builds for `linux/amd64`, runs smoke tests in a container with the same restrictions as the pod, and asks before pushing.

```bash
aws sts get-caller-identity --profile saa-lab
```

```bash
./scripts/build-api-image.sh
```

```bash
./scripts/build-worker-image.sh
```

The worker build downloads the current ClamAV signatures into the image and refuses to continue if they are more than 48 hours old. The image is about 400 MB compressed.

**Check it worked.** Every smoke test line starts with `PASS`, you type `yes` at `Push ...? Type yes to continue:`, and the last line prints the digest:

```text
Pin this in GitOps: <account-id>.dkr.ecr.us-east-1.amazonaws.com/eks-platform/worker@sha256:...
```

Put each digest into `gitops/workloads/media/kustomization.yaml`, then commit and push. If a cluster is running, Argo CD rolls the new image out within about 5 minutes.

The worker's signatures are fixed at build time. Rebuild and re-pin the worker image to update them.

## Start a session

> **Cost:** the running platform costs about $0.35 per hour. Tear it down when you stop.

1. Refresh your MFA session, which lasts 8 hours:

   ```bash
   aws sts get-caller-identity --profile saa-lab
   ```

2. From the repository root, start the platform:

   ```bash
   ./scripts/up.sh
   ```

   `up.sh` checks that your local `HEAD` matches `origin/main`, because Argo CD syncs what is on GitHub, not what is on your disk. Commit and push first.

   It shows the Terraform plan and asks `Apply this plan? Type yes to continue:`. From nothing, the plan is `57 to add`. The timer starts after you type `yes`.

**Check it worked.** The last lines look like this. From nothing, expect about 17 minutes.

```text
03:33:13  Cluster ready after 881s
...
03:34:59  All Applications Synced and Healthy after 987s
03:35:00  Results written to tmp/results/bootstrap-20261215T033459Z.json
```

`up.sh` also switches your kubectl context to `eks-platform`. To look around:

```bash
kubectl get nodes
```

```bash
kubectl -n argocd get applications
```

```bash
kubectl -n media get pods -o wide
```

Both system nodes are `Ready`, and `root`, `argocd`, `aws-load-balancer-controller`, `external-dns`, `karpenter`, `keda`, `media`, `metrics-server` and `worker-nodes` are `Synced` and `Healthy`. Two `api` pods show `1/1`, one on each system node.

There is no `worker` pod yet. The worker runs on Spot nodes that Karpenter starts only when there is work, and KEDA scales it from zero when messages arrive in the work queue. Check the scaler is ready:

```bash
kubectl -n media get scaledobject worker
```

`READY` is `True` and `ACTIVE` is `False` while the queue is empty. When you upload a file, a Spot node joins within about 40 seconds, and the worker pod shows `2/2`, the worker and its ClamAV sidecar, about 20 seconds later. About 4 to 5 minutes after the queue empties, the worker is back at zero and the Spot node is gone.

The API answers at `https://api.<your-subdomain>` once ExternalDNS has published the name, usually within a minute or two of the `media` Application turning healthy:

```bash
curl -s -m 10 https://api.eks.josephdara.com/healthz
```

## Sign in and try the API

Every request except `/healthz` needs an access token from the `api` app client. Tokens last 60 minutes.

1. From the repository root, read the pool and client IDs:

   ```bash
   POOL=$(AWS_PROFILE=saa-lab-tf terraform -chdir=retained output -raw cognito_user_pool_id)
   ```

   ```bash
   CLIENT=$(AWS_PROFILE=saa-lab-tf terraform -chdir=retained output -raw cognito_api_client_id)
   ```

2. Type the password at the hidden prompt and get a token. The token stays in a shell variable and is never printed.

   ```bash
   printf 'Password for test-user-1: '; read -rs PW; echo
   ```

   ```bash
   TOKEN=$(aws cognito-idp admin-initiate-auth --profile saa-lab-tf --user-pool-id "$POOL" --client-id "$CLIENT" --auth-flow ADMIN_USER_PASSWORD_AUTH --auth-parameters "$(jq -n --arg u test-user-1 --arg p "$PW" '{USERNAME:$u,PASSWORD:$p}')" --query AuthenticationResult.AccessToken --output text); unset PW
   ```

3. Ask for an upload form for an image. Use `video` for an MP4 or WebM file.

   ```bash
   API=https://api.eks.josephdara.com
   ```

   ```bash
   curl -s -X POST -H "Authorization: Bearer $TOKEN" -H 'content-type: application/json' -d '{"media_type":"image"}' "$API/assets" > form.json
   ```

   `form.json` holds the `asset_id`, the status `PENDING`, the size limit and an `upload` object with a URL and form fields. The form expires after 5 minutes.

4. Upload a file with the form. Replace `photo.jpg` with a JPEG, PNG or WebP file under 10 MiB.

   ```bash
   args=(); while IFS=$'\t' read -r k v; do args+=(--form-string "$k=$v"); done < <(jq -r '.upload.fields | to_entries[] | [.key, .value] | @tsv' form.json); curl -s -o /dev/null -w '%{http_code}\n' "${args[@]}" -F file=@photo.jpg "$(jq -r .upload.url form.json)"
   ```

   S3 answers `204`.

5. Check the status. When no worker is running, the first file takes about a minute while a Spot node starts. After that, a file takes a few seconds.

   ```bash
   curl -s -H "Authorization: Bearer $TOKEN" "$API/assets/$(jq -r .asset_id form.json)"
   ```

   The status is `READY` with `"outputs": ["metadata", "thumbnail"]`, or `REJECTED` with a `reason` such as `type` or `size`. A video gets a `poster` instead of a `thumbnail`.

6. Get a download link for the thumbnail. The link works for 5 minutes.

   ```bash
   curl -s -H "Authorization: Bearer $TOKEN" "$API/assets/$(jq -r .asset_id form.json)/outputs/thumbnail"
   ```

`GET /assets` lists your assets, newest first. Each user sees only their own assets, and another user's asset returns `404`. Records, outputs and uploads stay in the retained resources after you tear the cluster down. The worker tags every upload it finishes, and S3 deletes it a day later.

## Recover work from the dead-letter queue

A message moves to the work DLQ after 5 failed receives, for example while the scanner or DynamoDB was unavailable. The asset stays `PROCESSING` or `PENDING` until you act. Fix the cause first, then reconcile, then redrive.

1. Run the reconciler. It is a suspended CronJob, so it only runs when you create a Job from it:

   ```bash
   JOB=reconcile-$(date -u +%H%M%S)
   ```

   ```bash
   kubectl -n media create job --from=cronjob/reconcile "$JOB"
   ```

2. Read its output once the Job completes, usually within a minute:

   ```bash
   kubectl -n media logs "job/$JOB"
   ```

   It prints one line per DLQ message with an `action`, then a summary line with a `verdict`. `set-failed` means it marked the asset `FAILED`, and `terminal` means the asset is already `READY` or `REJECTED`.

> **Warning:** redrive only when the verdict is `ready`. A `not-ready` verdict means a record changed while the reconciler ran, a lease is still active, or a message could not be confirmed. Run the reconciler again first. It never deletes or moves messages, so running it twice is safe.

3. Move the DLQ messages back to the work queue:

   ```bash
   aws sqs start-message-move-task --profile saa-lab-tf --region us-east-1 --source-arn arn:aws:sqs:us-east-1:<account-id>:eks-platform-work-dlq --destination-arn arn:aws:sqs:us-east-1:<account-id>:eks-platform-work
   ```

**Check it worked.** The move task reports `COMPLETED`:

```bash
aws sqs list-message-move-tasks --profile saa-lab-tf --region us-east-1 --source-arn arn:aws:sqs:us-east-1:<account-id>:eks-platform-work-dlq --query 'Results[0].[Status,ApproximateNumberOfMessagesMoved]' --output text
```

A worker claims each `FAILED` asset with a fresh attempt, and the API shows `READY` a few seconds later. A message for an asset that is already `READY` or `REJECTED` is discarded.

## Recovery drill switches

Three settings in the `worker` config map of `gitops/workloads/media/kustomization.yaml` make the worker misbehave on purpose, so you can watch a recovery path work. Leave them at `0` and `false` at all other times.

| Switch | What it does |
|---|---|
| `TEST_PAUSE_FIRST_ATTEMPT_SECONDS` | Pauses a worker after it writes outputs and before it publishes, on an asset's first attempt only, with heartbeats stopped. Must be longer than the 90 s lease plus the 30 s margin. Another worker must be running to take over. KEDA now sets the worker count, and I have not re-run this drill since it did. |
| `TEST_EXTRA_JOB_SECONDS` | Holds every job this long after the scan and type check, with heartbeats running |
| `TEST_SCANNER_UNAVAILABLE` | Treats clamd as down, so every job is retried with backoff until the message reaches the DLQ |

A switch takes effect when Argo CD rolls the worker, after you commit and push. Confirm it reached the pod before you start a drill:

```bash
kubectl -n media logs deploy/worker -c worker | grep 'test switch'
```

You see `test switch <name>=<value> is on` for each switch that is on, and nothing when all are off.

## Run a burst test

`scripts/burst.py` uploads a batch of files through the API with two test users, waits until every asset is finished, and records the cluster while it scales from zero and back. It needs only Python 3.10 or later, the AWS CLI, `kubectl` and Docker.

1. Generate test files. This makes 40 JPEG images and 5 MP4 videos in `tmp/fixtures/`, with `ffmpeg` from the worker image you built:

   ```bash
   python3 scripts/burst.py fixtures
   ```

2. Get tokens for both test users and start the burst in one command, so the tokens stay in the same shell. Type each password at the hidden prompt. This run uploads 40 images and 10 videos, 25 per user, which is the most the API allows per user in 5 minutes:

   ```bash
   POOL=$(AWS_PROFILE=saa-lab-tf terraform -chdir=retained output -raw cognito_user_pool_id) && CLIENT=$(AWS_PROFILE=saa-lab-tf terraform -chdir=retained output -raw cognito_api_client_id) && tok() { printf "Password for $1: " >&2; read -rs PW; echo >&2; aws cognito-idp admin-initiate-auth --profile saa-lab-tf --user-pool-id "$POOL" --client-id "$CLIENT" --auth-flow ADMIN_USER_PASSWORD_AUTH --auth-parameters "$(jq -n --arg u "$1" --arg p "$PW" '{USERNAME:$u,PASSWORD:$p}')" --query AuthenticationResult.AccessToken --output text; unset PW; } && export TOKEN_1=$(tok test-user-1) && export TOKEN_2=$(tok test-user-2) && SSL_CERT_FILE=/etc/ssl/cert.pem AWS_PROFILE=saa-lab-tf python3 scripts/burst.py run --images 40 --videos 10
   ```

   `SSL_CERT_FILE` points Python at the macOS certificate store. Leave it out on Linux.

**Check it worked.** The run stops by itself once the queue is empty and the cluster has been back at zero worker pods and nodes for 2 minutes, about 8 minutes in all. It prints a summary:

```text
[04:07:35] 50 of 50 uploads accepted by S3
[04:09:12] 50 assets finished, 0 not finished
[04:15:29] Back to zero worker pods and nodes with an empty queue
```

In the summary, `by_status` shows `READY: 50`, `not_finished` and `duplicates` are `0`, and `outputs_valid_jpeg` is `50`. From a cold start, my 50-file run reached 10 workers on 3 Spot nodes, and every file was `READY` 74 to 86 seconds after upload. Almost all of that is the Spot node starting and pulling the worker image.

Results go to `tmp/results/burst-<UTC time>/`. The last line prints the command that copies them to the evidence bucket.

## Run the Spot interruption drill

The drill interrupts one Spot worker node while it holds jobs, and checks that every file still finishes. It uses the FIS experiment in `retained/`, which can only target instances tagged with the `workers` node pool.

Jobs normally take about a second, so first make each one last 120 seconds. That keeps a worker busy when the interruption arrives, and longer than the 60 s a stopping worker keeps a job, so the jobs on the interrupted node are handed to other workers.

1. Set `TEST_EXTRA_JOB_SECONDS=120` in the `worker` config map of `gitops/workloads/media/kustomization.yaml`, then commit and push. Once Argo CD has synced, check the value the worker will read:

   ```bash
   c=$(kubectl -n media get deploy worker -o jsonpath='{.spec.template.spec.containers[0].envFrom[1].configMapRef.name}'); kubectl -n media get cm "$c" -o jsonpath='{.data.TEST_EXTRA_JOB_SECONDS}{"\n"}'
   ```

   It prints `120`.

2. Start a 20-file burst with the command from [Run a burst test](#run-a-burst-test), changing the last part to `--images 16 --videos 4`.

> **Warning:** the next step reclaims a real Spot instance with a 2-minute notice. FIS charges $0.10 per action-minute; my runs used under one minute each.

3. About 90 seconds after the line `20 of 20 uploads accepted by S3`, when the Spot nodes are `Ready` and workers are busy, start the experiment in a second terminal:

   ```bash
   aws fis start-experiment --profile saa-lab-tf --experiment-template-id "$(AWS_PROFILE=saa-lab-tf terraform -chdir=retained output -raw fis_experiment_template_id)" --query 'experiment.[id,state.status]' --output text
   ```

   It prints the experiment ID and `initiating`. If no worker node exists yet, the experiment fails and nothing is interrupted.

4. Watch Karpenter replace the node:

   ```bash
   kubectl get nodeclaims -w
   ```

**Check it worked.** Within seconds of the notice, Karpenter logs the interruption and taints the node:

```bash
kubectl -n kube-system logs -l app.kubernetes.io/name=karpenter --tail=-1 | grep 'interruption message'
```

The workers on that node get `SIGTERM` at once, stop taking new jobs, and hand their jobs back after 60 seconds. Karpenter starts a replacement node at the same time. Workers elsewhere claim the handed-back assets and finish them. The node's events show Karpenter overriding the workers' `do-not-disrupt` annotation:

```bash
kubectl get events -A --sort-by=.lastTimestamp | grep -E 'grace-period|DisruptionBlocked|Disrupting'
```

You see `granted 89 seconds of grace-period` for each worker on the interrupted node. Later, while workers still run on the other Spot nodes, `DisruptionBlocked` lines cite the `do-not-disrupt` annotation, and once they are gone, `Disrupting Node: Empty`.

In my run, the replacement node was requested 2.2 seconds after the notice, workers on it claimed the three handed-back assets 63 seconds after the notice, and those assets were `READY` about 184 seconds after it, including the 120-second hold. The burst summary shows all 20 files `READY`, with `not_finished` and `duplicates` at `0`.

5. Set `TEST_EXTRA_JOB_SECONDS` back to `0`, then commit and push.

## Check the API survives a node drain

This moves every pod off one system node, the way a node group update does, and checks that the API keeps answering. Replace `<node-name>` with one of the names from `kubectl get nodes` that has an `api` pod on it.

1. Check both API pods are ready on different nodes, and the PodDisruptionBudget allows one to go:

   ```bash
   kubectl -n media get pods -l app.kubernetes.io/name=api -o wide
   ```

   ```bash
   kubectl -n media get pdb api
   ```

   `ALLOWED DISRUPTIONS` is `1`.

> **Warning:** while the node is drained, the cluster runs on one system node. Uncordon it when you are done.

2. Drain the node:

   ```bash
   kubectl drain <node-name> --ignore-daemonsets --delete-emptydir-data --timeout=5m
   ```

3. Bring it back:

   ```bash
   kubectl uncordon <node-name>
   ```

**Check it worked.** During the drain, the other API pod keeps serving while the evicted one stops, and its replacement starts on the node that was not drained. One Karpenter pod stays `Pending` until the uncordon, because its two replicas must run on different nodes. Afterwards every Application is `Synced` and `Healthy`. Both API pods stay on the node that was not drained until the next rollout spreads them again. In my run, health probes once a second for 10 minutes, across the drain and the uncordon, all returned `200`.

## Your IP changed

The Kubernetes API and the API's load balancer both allow only `admin_cidr`. When your public IP changes, `kubectl` and `curl` time out with no error.

1. Put the new address in `platform/terraform.tfvars` as `<admin-ip>/32`.
2. Plan and apply from `platform/`:

   ```bash
   AWS_PROFILE=saa-lab-tf terraform plan -out=ip.tfplan
   ```

   ```bash
   AWS_PROFILE=saa-lab-tf terraform apply ip.tfplan
   ```

   ```bash
   rm ip.tfplan
   ```

The plan is `0 to add, 2 to change, 0 to destroy`: the cluster endpoint's allowed CIDRs and the load balancer's security group rule. Mine applied in about 1 minute 15 seconds.

## Keep the certificate valid

The API certificate lives in `retained/`. Between sessions no load balancer uses it, and ACM reports it `INELIGIBLE` for managed renewal, so don't count on ACM renewing it. Check its expiry date:

```bash
aws acm describe-certificate --profile saa-lab-tf --region us-east-1 --certificate-arn "$(AWS_PROFILE=saa-lab-tf terraform -chdir=retained output -raw api_certificate_arn)" --query 'Certificate.[Status,NotAfter]' --output text
```

Before that date, replace it between sessions, while no load balancer uses it. The Ingress finds the certificate by hostname, so nothing in Git changes. I have not needed this yet.

```bash
AWS_PROFILE=saa-lab-tf terraform -chdir=retained apply -replace=aws_acm_certificate.api
```

## End a session

> **Warning:** this destroys the cluster, the VPC and everything in them. Retained resources are not touched.

```bash
./scripts/down.sh
```

`down.sh` stops Argo CD, deletes the Ingress and waits for its load balancer, target groups, security groups and DNS records to go, removes volumes and Karpenter nodes in order, then runs `terraform destroy`. Terraform lists `57 to destroy` and asks you to type `yes`. The whole run takes about 10 minutes.

**Check it worked.** It ends with the orphan check:

```text
Destroy complete! Resources: 57 destroyed.
Orphan check for cluster eks-platform in us-east-1
clear  EKS cluster
clear  EC2 instances
...
clear  ExternalDNS records
No orphaned resources found.
```

Your kubectl context still points at the deleted cluster. Switch contexts before working on another cluster.

## Check for leftovers at any time

This is read-only:

```bash
./scripts/check-orphans.sh
```

Any line starting with `FOUND` is a resource tagged for this cluster that still exists. While the cluster runs, that is expected. After a teardown, delete what it lists, or run `./scripts/down.sh` again. If only `ExternalDNS records` is found, delete the `A` and `TXT` records for the API host in the Route 53 console. ExternalDNS removed them in every teardown I ran.

## Troubleshooting

**Terraform or a script fails with `failed to refresh cached credentials, process provider error`, and you see `Enter MFA code for arn:aws:iam::...`.**
Your 8-hour role session expired, and Terraform cannot answer the MFA prompt. Run `aws sts get-caller-identity --profile saa-lab` in your own terminal, enter the code, and run the command again.

**Terraform says `No configuration files`.**
You ran it from the wrong folder. `cd` into `bootstrap/`, `retained/` or `platform/` first. The scripts handle this for you.

**`up.sh` stops with `no origin/main found` or `local HEAD ... differs from origin/main`.**
Argo CD would sync something other than what `up.sh` records. Push your commits, then run it again.

**The EKS console shows the cluster but says your principal has no access to Kubernetes objects.**
You are signed in as a principal without an access entry, usually root. Sign in as `bootstrap` and switch role to `terraform-admin` (see step 5 of the one-time setup).

**A build script stops with a credential process error while it reads Terraform outputs.**
The same expired MFA session. Run `aws sts get-caller-identity --profile saa-lab`, enter the code, and run the script again.

**The `worker` pod shows `1/2` right after it starts.**
ClamAV is loading its signatures, which takes about 10 seconds. The worker container starts once ClamAV answers. If it stays at `1/2` for more than 3 minutes, read the sidecar's log with `kubectl -n media logs deploy/worker -c clamd`.

**`POST /assets` returns `429` with a `Retry-After` header.**
You have 25 upload forms that have not expired. Wait the number of seconds in `Retry-After`, or use the forms you have.

**The upload returns `403` with `Policy Condition failed`.**
The form was changed or used for a different key. Ask for a new form and send its fields exactly as returned. A file over the size limit returns `400` with `EntityTooLarge` instead.

**`curl` to the API or `kubectl` hangs and then times out.**
Your public IP changed. See [Your IP changed](#your-ip-changed). `curl -s https://checkip.amazonaws.com` shows your current address.

**The API returns `401` with a token you just got.**
The API accepts only access tokens from the `api` app client. Check you asked for `AccessToken`, not `IdToken`, and used `cognito_api_client_id`. An expired token also returns `401`; get a new one.

**The API returns `503` with `authentication unavailable`.**
The API could not fetch the user pool's signing keys. Check that `COGNITO_ISSUER` in `gitops/workloads/media/kustomization.yaml` matches the `cognito_issuer` output, then read `kubectl -n media logs deploy/api`.

**`admin-initiate-auth` fails with `NotAuthorizedException: Incorrect username or password`.**
Reset the password with the `setpw` helper from [Create the test users](#4-create-the-test-users).

**`burst.py` fails with `CERTIFICATE_VERIFY_FAILED` on its first request.**
The python.org build of Python on macOS does not use the system certificates. Put `SSL_CERT_FILE=/etc/ssl/cert.pem` in front of the command, as the burst command does. No upload is made before this error.

**`burst.py` stops with `Environment variable TOKEN_1 is empty`.**
The tokens were set in another shell. Get the tokens and start the run in one command, as in [Run a burst test](#run-a-burst-test).

**No Spot node starts and Karpenter logs `ServiceLinkedRoleCreationNotPermitted`.**
The account has no EC2 Spot service-linked role. It is created by `retained/`. Check it exists with `aws iam get-role --profile saa-lab-tf --role-name AWSServiceRoleForEC2Spot`, and apply `retained/` if it does not.

**`up.sh` fails on the Karpenter interruption queue with `QueueDeletedRecently`.**
SQS does not let you reuse a queue name for 60 seconds after the queue is deleted, so this can happen when you start a session within a minute of ending one. Wait a minute and run `./scripts/up.sh` again. I have not hit it myself.

**The reconciler's verdict is `not-ready`.**
Read the lines above the summary. `lease-active` means a worker still holds the asset: wait 2 minutes and run it again. `changed-meanwhile` means a worker claimed the asset while the reconciler ran, and the claim was kept. Run the reconciler again before you redrive.
