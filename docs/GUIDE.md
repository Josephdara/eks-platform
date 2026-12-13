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
| `scripts/` | `up.sh` starts a session, `down.sh` ends it, `check-orphans.sh` looks for leftovers |

## Why a disposable lab

The cluster costs about $0.35 per hour while it runs, which is roughly $250 for a month left on. Most of that is the EKS control plane, two nodes and the NAT gateway, none of which do anything useful when nobody is working. So the expensive part is built at the start of a session and destroyed at the end.

What makes that safe is the split between roots. Everything that holds data or identity (state, encryption key, image repositories, DNS zone, evidence, cost data) lives in roots that `down.sh` never touches. A full rebuild then only has to recreate compute and networking, and it proves the whole platform can come back from code. Mine takes about 14 minutes from approving the plan to every application being healthy.

The account is a lab account in `us-east-1` with no Free Tier credits, so every change gets a cost check before it lands.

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
| KMS key `alias/eks-platform-data` | Yearly rotation, 30-day deletion window, `prevent_destroy`. The key policy lets IAM policies grant use, and lets `terraform-admin` administer it. | Will encrypt the asset bucket with SSE-KMS and S3 Bucket Keys. Each workload role gets only the key actions it needs. |
| ECR `eks-platform/api` and `eks-platform/worker` | Immutable tags. Untagged images expire after 14 days, and each repository keeps at most 20 images. | Immutable tags mean a tag always points at the same image, which signing and promotion rely on. The lifecycle rules cap storage cost. |
| Route 53 zone `eks.josephdara.com` | `prevent_destroy`, delegated from Cloudflare with four NS records | Will hold the API hostname and certificate validation records. Keeping the zone keeps its name servers, so the delegation never has to change. |
| Evidence bucket | Versioning, SSE-S3, public access blocked, TLS only, `prevent_destroy` | Stores raw results, such as each bootstrap run's timings and Git revision |
| CUR 2.0 export | Hourly, with resource IDs and EKS split cost allocation data, Parquet, 33 selected columns, delivered to its own bucket | Per-resource and per-pod cost. The column list keeps the export and Athena scans small. |
| Glue database and crawler | Crawler has no schedule and skips the export's `metadata/` folder | Builds the Athena table from the export. Run it by hand after the first delivery. |
| Athena workgroup `eks-platform-cost` | Settings enforced, 1 GiB scan limit per query, results expire after 7 days | Caps the cost of a careless query |
| Cost allocation tags | `project`, `env` and `repo` set to `Active` | Lets cost reports group by these tags. Every resource gets them through the provider's `default_tags`. |

The account-wide budget alert is not in Terraform. I created it in the console before anything else, so it was watching from the first resource.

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

`metrics-server` is the first add-on managed from Git. It gives `kubectl top`, which is how memory for the media workers will be sized.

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
- [Terraform S3 backend](https://developer.hashicorp.com/terraform/language/backend/s3): state locking options, including the DynamoDB table this repo does not use.
- [EKS Kubernetes version lifecycle](https://docs.aws.amazon.com/eks/latest/userguide/kubernetes-versions.html), [EKS pricing](https://aws.amazon.com/eks/pricing/) and [PrivateLink pricing](https://aws.amazon.com/privatelink/pricing/): the sources for the support and cost figures above.
