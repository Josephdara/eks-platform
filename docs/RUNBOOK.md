# Runbook

This runbook takes you from an empty AWS account to a running EKS cluster where Argo CD manages its own install and its add-ons from Git. When you finish a session, it tears everything disposable down and proves nothing was left behind.

**Expected result:** `./scripts/up.sh` ends with `All Applications Synced and Healthy`, and `./scripts/down.sh` ends with `No orphaned resources found.`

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
| jq | any recent |
| git | 2.54 |
| GitHub CLI (`gh`) | 2.96.0, optional |

## Values to replace

These are mine. Change them to yours before you run anything.

| Value in this repo | Where it lives | Replace with |
|---|---|---|
| `eks.josephdara.com` | `retained/locals.tf` (`domain_name`) | A subdomain of a domain you control |
| `Josephdara/eks-platform` | `repoURL` in `gitops/bootstrap/root-app.yaml` and `gitops/apps/argocd.yaml` | Your GitHub owner and repository |
| `<account-id>` | Bucket names, ARNs and URLs in this runbook | Your 12-digit AWS account ID |
| `<admin-ip>` | `platform/terraform.tfvars` (you create it) | The public IP that may reach the Kubernetes API |
| `terraform-admin` | `retained/data.tf`, `platform/data.tf` | The admin role name, if you use a different one |
| `bootstrap`, `saa-lab`, `saa-lab-tf` | `~/.aws/config`; the scripts default to `saa-lab-tf` | Your profile names. Set `AWS_PROFILE` when you run the scripts if yours differ. |
| `<mfa-device-name>` | `~/.aws/config` | The name of your IAM user's MFA device |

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

Expect `29 added`. This creates the KMS key, two ECR repositories, the Route 53 zone, the evidence bucket, the CUR export bucket and export, the Glue database and crawler, the Athena workgroup and the cost allocation tags.

The KMS key, the Route 53 zone and the three buckets have `prevent_destroy` set. Terraform refuses to delete them, on purpose.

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

### 4. Publish the repository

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

### 5. Allow your IP to reach the cluster

Find your public IP:

```bash
curl -s https://checkip.amazonaws.com
```

Create `platform/terraform.tfvars` (it is gitignored):

```hcl
admin_cidr = "<admin-ip>/32"
```

If your IP changes later, update this file before the next `up.sh` run, or `kubectl` cannot reach the cluster.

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

   It shows the Terraform plan and asks `Apply this plan? Type yes to continue:`. From nothing, the plan is `32 to add`. The timer starts after you type `yes`.

**Check it worked.** The last lines look like this. From nothing, expect about 14 minutes.

```text
19:52:47  Cluster ready after 772s
19:52:48  Installing Argo CD chart 10.20.9
19:53:25  Argo CD workloads rolled out
19:53:26  Waiting for Applications: root argocd metrics-server
19:54:03  All Applications Synced and Healthy after 848s
19:54:04  Results written to tmp/results/bootstrap-20261212T195403Z.json
19:54:06  Uploaded to s3://eks-platform-evidence-<account-id>-us-east-1/bootstrap/
```

`up.sh` also switches your kubectl context to `eks-platform`. To look around:

```bash
kubectl get nodes
```

```bash
kubectl -n argocd get applications
```

Both nodes are `Ready`, and `root`, `argocd` and `metrics-server` are `Synced` and `Healthy`.

## End a session

> **Warning:** this destroys the cluster, the VPC and everything in them. Retained resources are not touched.

```bash
./scripts/down.sh
```

`down.sh` stops Argo CD, removes load balancers, volumes and Karpenter nodes in order, then runs `terraform destroy`. Terraform lists `32 to destroy` and asks you to type `yes`. The whole run takes about 10 minutes.

**Check it worked.** It ends with the orphan check:

```text
Destroy complete! Resources: 32 destroyed.
Orphan check for cluster eks-platform in us-east-1
clear  EKS cluster
clear  EC2 instances
...
clear  Route 53 records
No orphaned resources found.
```

Your kubectl context still points at the deleted cluster. Switch contexts before working on another cluster.

## Check for leftovers at any time

This is read-only:

```bash
./scripts/check-orphans.sh
```

Any line starting with `FOUND` is a resource tagged for this cluster that still exists. While the cluster runs, that is expected. After a teardown, delete what it lists, or run `./scripts/down.sh` again.

## Troubleshooting

**Terraform or a script fails with `failed to refresh cached credentials, process provider error`, and you see `Enter MFA code for arn:aws:iam::...`.**
Your 8-hour role session expired, and Terraform cannot answer the MFA prompt. Run `aws sts get-caller-identity --profile saa-lab` in your own terminal, enter the code, and run the command again.

**Terraform says `No configuration files`.**
You ran it from the wrong folder. `cd` into `bootstrap/`, `retained/` or `platform/` first. The scripts handle this for you.

**`up.sh` stops with `no origin/main found` or `local HEAD ... differs from origin/main`.**
Argo CD would sync something other than what `up.sh` records. Push your commits, then run it again.

**The EKS console shows the cluster but says your principal has no access to Kubernetes objects.**
You are signed in as a principal without an access entry, usually root. Sign in as `bootstrap` and switch role to `terraform-admin` (see step 5 of the one-time setup).
