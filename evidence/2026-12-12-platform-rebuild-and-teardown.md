# Platform rebuild and teardown, 12 to 15 December 2026

Seven bootstrap runs, each recorded by `scripts/up.sh`, and the teardown check after the recovery drills.

## Results

| Started (UTC) | Kind | Argo CD Applications | Terraform until nodes `Ready` | Total | Git revision | File |
|---|---|---|---|---|---|---|
| 2026-12-12 19:20:57 | Existing cluster | 3 | 4 s | **79 s** | `fc3fe67` | [bootstrap-20261212T192216Z.json](raw/platform/bootstrap-20261212T192216Z.json) |
| 2026-12-12 19:39:55 | From nothing | 3 | 772 s | **848 s** | `fc3fe67` | [bootstrap-20261212T195403Z.json](raw/platform/bootstrap-20261212T195403Z.json) |
| 2026-12-13 21:09:18 | From nothing | 3 | 779 s | **852 s** | `b2301f4` | [bootstrap-20261213T212330Z.json](raw/platform/bootstrap-20261213T212330Z.json) |
| 2026-12-14 02:55:37 | From nothing, with the media workload | 4 | 806 s | **898 s** | `5538dc2` | [bootstrap-20261214T031035Z.json](raw/platform/bootstrap-20261214T031035Z.json) |
| 2026-12-14 17:53:37 | From nothing, adding the load balancer controller and ExternalDNS | 6 | 983 s | **1,289 s** | `9257ba2` | [bootstrap-20261214T181506Z.json](raw/platform/bootstrap-20261214T181506Z.json) |
| 2026-12-15 03:18:32 | From nothing, adding Karpenter, KEDA and the Spot NodePool | 9 | 881 s | **987 s** | `a0dc57d` | [bootstrap-20261215T033459Z.json](raw/platform/bootstrap-20261215T033459Z.json) |
| 2026-12-15 14:05:06 | From nothing | 9 | 717 s | **830 s** | `89a1436` | [bootstrap-20261215T141856Z.json](raw/platform/bootstrap-20261215T141856Z.json) |

In every run, every Application finished `Synced` and `Healthy`, and the cluster reported Kubernetes `v1.37.1-eks-91f89a9`.

| Teardown after the recovery drills, 2026-12-14 | Result |
|---|---|
| `terraform destroy` on `platform/` | 40 resources destroyed |
| Orphan check | Clear on all 14 checks, run again read-only afterwards |
| `platform/` state | 0 resources |
| Route 53 zone | Only NS, SOA and the certificate validation record; nothing left by ExternalDNS |
| API certificate | Still issued, in use by nothing |
| `retained/` | `terraform plan` reports no changes |
| Work queue and both dead-letter queues | Empty |

File: [drill8-teardown-20261214T215500Z.txt](raw/recovery/drill8-teardown-20261214T215500Z.txt)

## Method

`up.sh` starts its timer when the Terraform plan is approved. It records the time until both nodes are `Ready`, then the total time until every Argo CD Application is `Synced` and `Healthy`, with the Git revision and each Application's state. On a cluster that already exists, Terraform has nothing to change, so the first column is only the time to confirm the nodes.

The teardown file was written from the `down.sh` output during the run, then every check was repeated read-only.

## Scope

The scripts do not record teardown time. Later teardowns, with 57 disposable resources, are reported in the [README](../README.md) without a separate results file.
