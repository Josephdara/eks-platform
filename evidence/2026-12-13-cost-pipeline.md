# Cost pipeline, 13 December 2026

The CUR 2.0 export, the Glue crawler and two Athena queries against the first December delivery.

## Results

| Check | Result |
|---|---|
| Glue crawler | Succeeded in 39.96 s and created 1 table with 33 columns and 2 partition keys |
| Query 1: cost by service and `project` tag | Succeeded, 2,658 bytes scanned |
| Query 2: cost by line item type | Succeeded, 4,034 bytes scanned |
| Cost allocation tags | `user_project`, `user_env` and `user_repo` present on tagged lines |

The crawler and query figures come from the Glue and Athena APIs. The query outputs are in [cost by service and project](raw/cost/cur-by-service-and-project-2026-12-athena-252b468f-4b18-4c12-ac5d-4d748f120a30.csv) and [cost by line item type](raw/cost/cur-line-item-types-2026-12-athena-dacff04d-f277-4ad4-ba1b-4200e0010173.csv).

## Usage and Free Tier credits

Query 1 showed tagged usage cancelled out by untagged negative lines. Query 2 grouped the lines by type and showed the negative lines are `Credit` lines labelled AWS Free Tier.

| Service | Usage | Free Tier credit |
|---|---|---|
| EC2 (On-Demand `m6i.large` hours $0.1535, NAT gateway hours $0.135, gp3 storage $0.0035, NAT data $0.0034) | $0.2954 | -$0.2954 |
| EKS cluster hours | $0.0969 | -$0.0969 |
| KMS key versions | $0.246 | -$0.246 |
| S3 requests | $0.0069 | -$0.0069 |
| VPC public IPv4 addresses | $0.0058 | -$0.0057 |

The VPC lines differ by $0.0001, which is the rounding of the four-decimal export. Each usage line's description states the rate it was billed at. Cost reports for this platform use `Usage` lines and list credits separately, so they show the cost without credits.

Query 1 also lists a second `project` tag value, `01-iam-access`, from other resources in the same account. Those lines are not part of this platform's cost.

## Scope

These queries cover the first export for December 2026, before any per-pod split cost allocation data was delivered.
