# Portworx License Reconciliation Tool

This tool gives you a clear, repeatable view of how your Portworx deployment compares with the licenses you have purchased. Point it at your Kubernetes clusters and it will:

* Inventory Portworx on every cluster: nodes, custom resources, StorageClasses, volumes, and Portworx ConfigMaps and Secrets (names only, never secret values).
* Combine the results into one report across all of your environments.
* Compare the Portworx nodes it finds with your purchased license quantities, and list anything that needs your attention.

It runs from any machine that already has `kubectl` (or `oc`) access to your clusters, with nothing extra to install.

## Safety and scope

The tool is read-only by design. Here is exactly what it can and cannot do:

* **Read-only.** The tool can only run `kubectl version`, `api-resources`, `config get-contexts`, and `get`. Every command is checked against that allow-list in code before it runs. Nothing is created, changed, labeled, or deleted.
* **Optional `--pxctl`:** also runs one `kubectl exec <portworx pod> -- /opt/pwx/bin/pxctl license list -j` per cluster. That command only reads license state. The code refuses any other exec command.
* **Secrets:** the tool records names, types, and key names only. Values are discarded in memory and never written to any file. Use `--skip-secrets` to not list Secrets at all.
* **Scope:** one cluster at a time per kubeconfig context, `--workers` clusters in parallel (default 4).

## Requirements

* Python 3.8 or later. Standard library only, no `pip install`.
* `kubectl` (or `oc`) on PATH, with a kubeconfig context for each cluster.
* Read-only RBAC on each cluster: `rbac/px-license-reader.yaml`. Add `rbac/px-license-reader-pxctl.yaml` only if you use `--pxctl`.

## Quick start

```bash
cp inventory.example.json inventory.json   # list your clusters
cp licenses.example.csv  licenses.csv      # enter purchased license lines

python3 px_license_reconcile.py --inventory inventory.json --dry-run          # check scope first
python3 px_license_reconcile.py --inventory inventory.json --licenses licenses.csv
```

### Recommended first run

1. Apply `rbac/px-license-reader.yaml` to one non-production cluster.
2. Add that cluster to `inventory.json` and run with `--dry-run` to confirm the scope.
3. Run the tool against that cluster and compare the node counts in `summary.md` with `kubectl get storagenodes -A` and `pxctl status`.
4. Once the counts match what you expect, add your remaining clusters.

### Other ways to choose clusters

```bash
python3 px_license_reconcile.py --all-contexts --kubeconfig ~/.kube/config --licenses licenses.csv
python3 px_license_reconcile.py --contexts prod-east-01,prod-west-01 --licenses licenses.csv
python3 px_license_reconcile.py --inventory inventory.json --licenses licenses.csv --kubectl oc --pxctl
```

To reconcile a saved report again (different license file, date, or counting basis) without connecting to any cluster:

```bash
python3 px_license_reconcile.py --from-report px-license-reports/<run>/report.json --licenses licenses.csv --count-basis online
```

## Inputs

### inventory.json


| Field          | Required | Meaning                                                                             |
| -------------- | -------- | ----------------------------------------------------------------------------------- |
| `name`         | yes      | Unique cluster name used in every report and for `cluster_match` patterns           |
| `context`      | yes      | kubeconfig context                                                                  |
| `kubeconfig`   | no       | Path to the kubeconfig (default: kubectl's own resolution)                          |
| `environment`  | no       | Free text, for example `prod`, `dr`, `nonprod`                                      |
| `license_pool` | no       | `pool_id` (or several, separated by `;`) from the licenses CSV                      |
| `node_type`    | no       | `auto` (default), `vm`, or `bm`. Overrides hardware detection for the whole cluster |
| `px_namespace` | no       | Extra namespace to scan for Portworx ConfigMaps and Secrets                         |
| `enabled`      | no       | `false` skips the cluster                                                           |


Keys in `defaults` apply to every cluster. Use one inventory file per environment, or one file with an `environment` field. Both work.

### licenses.csv


| Column                         | Required | Meaning                                                                                   |
| ------------------------------ | -------- | ----------------------------------------------------------------------------------------- |
| `pool_id`                      | yes      | License pool. Rows with the same `pool_id` are added together (one row per contract line) |
| `unit`                         | yes      | `vm_nodes`, `bm_nodes`, `nodes` (VM plus bare metal), or `backup_nodes`                   |
| `quantity`                     | yes      | Purchased quantity on that line                                                           |
| `term_start`, `term_end`       | no       | `YYYY-MM-DD`. Only lines active on `--as-of` (default today) count toward entitlement     |
| `product`, `contract`, `notes` | no       | Carried into the report                                                                   |
| `cluster_match`                | no       | Glob patterns on cluster name, separated by `;` (for example `prod-*;dr-*`)               |


A cluster belongs to a pool if the inventory names the pool, or its name matches a `cluster_match` pattern. Your Portworx account team can help you fill in your purchased quantities and term dates.

## What is collected


| Data                           | Source                                                                                                                                                                                                                                                                                                                  |
| ------------------------------ | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Every Portworx custom resource | All listable API resources in groups matching `*.libopenstorage.org`, `portworx.io`, `*.portworx.io`, `*.portworx.com` (StorageCluster, StorageNode, Stork, Autopilot, KDMP, and so on). Full objects for StorageCluster and StorageNode; name, namespace, and phase for the rest (`--full-resources` keeps everything) |
| Portworx nodes                 | StorageNode objects plus pods labeled `name=portworx`                                                                                                                                                                                                                                                                   |
| Kubernetes nodes               | Ready state, roles, providerID, instance type, OS, kernel, runtime, Portworx labels                                                                                                                                                                                                                                     |
| Storage                        | Portworx StorageClasses; Portworx PersistentVolumes by count and capacity                                                                                                                                                                                                                                               |
| ConfigMaps and Secrets         | In Portworx namespaces only, filtered to Portworx-related names, labels, or owners. ConfigMaps: key names (values with `--include-configmap-data`). Secrets: key names only                                                                                                                                             |
| License state (optional)       | `pxctl license list -j`: node maximum, license type, expiry, notices                                                                                                                                                                                                                                                    |
| Identity                       | `kube-system` namespace UID (to detect two contexts pointing at one cluster) and Portworx cluster UID                                                                                                                                                                                                                   |


## Outputs

Each run writes a timestamped folder under `px-license-reports/`:


| File                 | Contents                                                                                             |
| -------------------- | ---------------------------------------------------------------------------------------------------- |
| `summary.md`         | Readable summary: totals, pool table, discrepancies by severity                                      |
| `report.json`        | Everything collected plus reconciliation and discrepancies                                           |
| `clusters.csv`       | One row per cluster                                                                                  |
| `nodes.csv`          | One row per Portworx node: online, storage or storageless, VM or bare metal and how that was decided |
| `resources.csv`      | Object counts per Portworx resource type per cluster                                                 |
| `reconciliation.csv` | One row per license pool: entitled, in use, utilization, headroom, status, per-cluster breakdown     |
| `discrepancies.csv`  | Every finding with severity, code, pool, cluster, and detail                                         |


`px-license-reports/history.csv` gets one row per cluster per run, which lets `--average-days N` report average usage as well as the point-in-time count.

## How usage is counted

* **Portworx node:** a Kubernetes node that has a StorageNode object or a Portworx pod. Storage and storageless nodes are both counted, and reported separately in `nodes.csv` and `clusters.csv`. Your Portworx account team can confirm whether storageless nodes count under your agreement.
* **`--count-basis all`** (default) counts every Portworx node. **`online`** counts only nodes whose StorageNode phase is `Online`.
* **VM or bare metal:** decided in this order: inventory `node_type` override; node label (VM labels win over bare-metal labels, the same precedence Portworx's own detection override uses); `.metal` instance types; providerID prefix (`vsphere://`, `azure://`, `gce://` and similar mean VM; `metal3://` and similar mean bare metal; `aws://` means VM unless the instance type is `.metal`). Anything else is "unknown". This is a heuristic. Portworx decides on each node from hardware data, and when it cannot tell, it treats the node as a VM. `--unknown-node-type` (default `vm`) matches that default. Use `bm` or `exclude` to change it, and the `--vm-label` / `--bm-label` flags to match your labels.
* **Portworx Backup:** `backup_nodes` counts every Kubernetes node in the cluster except those labeled `portworx.io/nobackup=true`, which Portworx Backup leaves out of its license count. With `--count-basis online`, only Ready nodes count.
* **Duplicates:** contexts pointing at the same cluster (same `kube-system` UID) are counted once. Portworx cluster UIDs that appear in more than one cluster (for example a Metro DR stretched cluster) are flagged so nodes are not counted twice.
* **Point in time vs. metered usage:** node counts are a snapshot. If your subscription is usage-metered (billed on node hours), schedule the tool and use `--average-days` before comparing its results with your metered figures.

## Discrepancy codes


| Code                                                           | Severity       | Meaning                                                                       |
| -------------------------------------------------------------- | -------------- | ----------------------------------------------------------------------------- |
| `POOL_OVER_ENTITLEMENT`                                        | high           | Usage above active entitlement                                                |
| `POOL_INCOMPLETE`                                              | high           | One or more assigned clusters could not be collected, so usage is understated |
| `POOL_NOT_ACTIVE`                                              | high or low    | No license line active on the as-of date (high if the pool is in use)         |
| `PX_LICENSE_NODE_LIMIT`                                        | high           | More Portworx nodes than the cluster's own license maximum (`--pxctl`)        |
| `PX_LICENSE_EXPIRED` / `PX_TRIAL_LICENSE`                      | high           | Cluster license expired, or a trial license is in use (`--pxctl`)             |
| `CLUSTER_UNREACHABLE`                                          | high or medium | Collection failed (high if the cluster is in a pool)                          |
| `POOL_UNDERUTILIZED`                                           | medium         | Below `--under-threshold` (default 50%)                                       |
| `POOL_NO_CLUSTERS`                                             | medium         | Entitlement with no cluster assigned                                          |
| `POOL_TERM_ENDING` / `PX_LICENSE_EXPIRING`                     | medium         | Within `--expiry-warning-days` (default 90)                                   |
| `CLUSTER_UNMAPPED`                                             | medium         | Portworx is running but the cluster is in no pool                             |
| `PX_NOT_FOUND`                                                 | medium         | Cluster is in a pool but has no Portworx                                      |
| `STALE_STORAGENODE`                                            | medium         | StorageNode object with no Kubernetes node; not counted                       |
| `CLUSTER_IN_MULTIPLE_POOLS`                                    | medium         | Cluster counted in more than one node pool                                    |
| `PX_LICENSE_TYPE_MISMATCH`                                     | medium         | VM license on apparent bare-metal nodes, or the reverse (heuristic)           |
| `UNKNOWN_POOL`                                                 | medium         | Inventory names a pool that is not in the licenses CSV                        |
| `NODE_TYPE_UNKNOWN`, `PARTIAL_COLLECTION`, `SHARED_PX_CLUSTER` | low            | Classification gaps, failed reads (often RBAC), shared Portworx cluster UID   |
| `DUPLICATE_CONTEXT`                                            | info           | Second context for the same cluster; counted once                             |


## Exit codes

`0` success; `1` no cluster could be collected; `2` a discrepancy at or above `--fail-on` (default `none`), for CI and scheduled jobs.

## Scheduling

Daily cron entry, building history for 30-day averages:

```cron
15 2 * * *  cd /opt/px-license-reconcile && python3 px_license_reconcile.py --inventory inventory.json --licenses licenses.csv --average-days 30 --quiet --fail-on high || echo "Portworx license check flagged issues" | mail -s "PX license check" platform-team@example.com
```

Run it from a host or CI runner that already holds kubeconfigs for every cluster. Replace the email address with your own team's. The reports contain cluster names, node names, and license details, so we recommend storing them somewhere access-controlled.

## Tests

The package includes automated tests you can run at any time, for example after adjusting the script:

```bash
python3 -m unittest discover -s tests -v
```

The tests run the tool end to end against `tests/fake_kubectl.py`, which returns sample data shaped like kubectl output, so they never connect to a real cluster.

## Support

* Questions about this tool, or help filling in `licenses.csv`: contact your Portworx account team.
* Issues with Portworx itself: open a case through the [Everpure Support portal](https://pure1.purestorage.com/support).

## Disclaimer

This tool is provided as-is, as a convenience to help you review license usage. It is not part of the Portworx product. Your license agreement is the authoritative source for your entitlements. The tool's results reflect what it can see in your clusters at the time it runs.
