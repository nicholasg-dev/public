# Portworx License Reconciliation Tool

This tool gives you a clear, repeatable view of how your Portworx deployment compares with the licenses you have purchased. Point it at your Kubernetes clusters and it will:

* Inventory Portworx on every cluster: nodes, custom resources, StorageClasses, volumes, and Portworx ConfigMaps (key names only). Secrets are not listed unless you opt in, and then only names, never values.
* Combine the results into one report across all of your environments.
* Compare the Portworx nodes it finds with your purchased license quantities, and list anything that needs your attention.
* Tell you when it could not see everything. A cluster it could only partly read is flagged as incomplete, never reported as low usage.

It runs from any machine that already has `kubectl` (or `oc`) access to your clusters, with nothing extra to install.

## Safety and scope

The tool is read-only by design. Here is exactly what it can and cannot do:

* **Read-only.** The tool can only run `kubectl version`, `api-resources`, `config get-contexts`, and `get`. Every command is checked against that allow-list in code before it runs. Nothing is created, changed, labeled, or deleted.
* **Optional `--pxctl`:** also runs one `kubectl exec <portworx pod> -- /opt/pwx/bin/pxctl license list -j` per cluster. That command only reads license state. The code refuses any other exec command.
* **Secrets are off by default.** Licensing does not need them, so the tool does not list them and the default RBAC does not grant access to them. If you add `--include-secrets` (and apply `rbac/px-license-reader-secrets.yaml`), it records names, types, and key names only. Values are discarded in memory and never written to any file.
* **Detectable changes:** every run writes `manifest.json` with SHA-256 hashes of its outputs and inputs (including `history.csv`). This catches accidental edits. It is not signed, so it does not stop someone who deliberately edits a report and recomputes the hashes.
* **Shareable output:** `--redact` is a best-effort sharing mode. It hashes names, drops Portworx object bodies and kubectl error details, and masks hosts, IP addresses, and URLs. Review the files before you share them.
* **No credentials stored:** the tool strips environment variable values and credential-looking fields (tokens, keys, passwords, configs) from every Portworx object before writing anything.
* **Scope:** one cluster at a time per kubeconfig context, `--workers` clusters in parallel (default 4).

## Requirements

* Python 3.8 or later. Standard library only, no `pip install`.
* `kubectl` (or `oc`) on PATH, with a kubeconfig context for each cluster.
* Read-only RBAC on each cluster: `rbac/px-license-reader.yaml`. It grants only what licensing needs (nodes, pods, namespaces, StorageClasses, PersistentVolumes, Portworx StorageClusters and StorageNodes, and ConfigMaps in one namespace). Optional extras: `rbac/px-license-reader-pxctl.yaml` for `--pxctl`, `rbac/px-license-reader-secrets.yaml` for `--include-secrets`, and `rbac/px-license-reader-resources.yaml` for the inventory of Stork, Autopilot, KDMP and other Portworx resources (these can hold credentials, so skip it unless you want them).
* **Run as the reader account.** The manifests create a `px-license-reader` ServiceAccount, but kubectl does not use it on its own. Create a kubeconfig context for that account (for example with `kubectl create token px-license-reader -n kube-system` and a context that uses the token) and run the tool with that context. If you run it with your admin kubeconfig, the least-privilege setup has no effect.
* The Roles and RoleBindings are written for the `kube-system` namespace. If Portworx is installed elsewhere (for example `portworx`), change the namespace in those objects.

If the tool cannot read the Kubernetes nodes, the Portworx StorageClusters, the Portworx StorageNodes, the Portworx pods, or API discovery on a cluster, it marks that cluster **incomplete** (`CLUSTER_INCOMPLETE`) and exits with code 3 unless you pass `--allow-incomplete`. Fix the access and run again.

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

### Collection only (no license file)

If you only want the data, for example so that someone else can compare it with your agreement, leave out `--licenses`. The tool still inventories every cluster and writes all the outputs. There is no entitlement comparison, and `reconciliation.csv` stays essentially empty.

```bash
python3 px_license_reconcile.py --inventory inventory.json --average-days 30
```

For the most complete data, also:

* add `--pxctl` (and apply `rbac/px-license-reader-pxctl.yaml`) to record each cluster's own license type, node maximum, and expiry;
* run it daily, for example from cron, so `history.csv` builds up and the report can show average, peak, and p95 usage instead of a single snapshot.

The data for validation is in `nodes.csv` (one row per Portworx node, with online state, storage role, VM or bare metal, capacity and used TiB), `clusters.csv` (per-cluster counts, versions, capacity, PV totals, Backup detection, completeness), `resources.csv`, and `report.json` (the full raw collection).

<Note>
The tool reconciles node-count entitlements only (`vm_nodes`, `bm_nodes`, `nodes`, `backup_nodes`). For capacity-based or node-hour metered agreements, use it for the inventory and compare against the agreement yourself. Node counts are snapshots, so schedule it if you need usage over time.
</Note>

### Sending the results to Portworx

To have your results reviewed, send the timestamped folder the tool created under `px-license-reports/` (a zip is fine). The most useful files are `summary.md`, `reconciliation.csv`, `discrepancies.csv`, `clusters.csv`, and `nodes.csv`.

* The files contain cluster and node names. `--redact` hashes names and masks hosts and addresses, but it is best effort and it also removes detail (object bodies and error text), so review the files before you send them.
* Do not send `.redact-salt`. It sits next to the report folders, not inside them, and anyone holding it can test guesses against the hashes.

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
| `px_namespace` | no       | Extra namespace to scan for Portworx ConfigMaps (and Secrets, with `--include-secrets`)                       |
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
| Every Portworx custom resource | All listable API resources in groups matching `*.libopenstorage.org`, `portworx.io`, `*.portworx.io`, `*.portworx.com` (StorageCluster, StorageNode, Stork, Autopilot, KDMP, and so on). Full objects (with credential-looking fields removed) for StorageCluster and StorageNode; name, namespace, and phase for the rest. The default RBAC only grants StorageClusters and StorageNodes; the rest need `rbac/px-license-reader-resources.yaml` and are skipped with a warning without it (`--full-resources` keeps everything) |
| Portworx nodes                 | StorageNode objects plus pods labeled `name=portworx`                                                                                                                                                                                                                                                                   |
| Kubernetes nodes               | Ready state, roles, providerID, instance type, OS, kernel, runtime, Portworx labels                                                                                                                                                                                                                                     |
| Storage                        | Portworx StorageClasses; Portworx PersistentVolumes by count and capacity                                                                                                                                                                                                                                               |
| ConfigMaps and Secrets         | In Portworx namespaces only, filtered to Portworx-related names, labels, or owners. ConfigMaps: key names (values with `--include-configmap-data`). Secrets: key names only                                                                                                                                             |
| License state (optional)       | `pxctl license list -j`: node maximum, license type, expiry, notices                                                                                                                                                                                                                                                    |
| Identity                       | `kube-system` namespace UID (to detect two contexts pointing at one cluster) and Portworx cluster UID                                                                                                                                                                                                                   |


## Outputs

Each run writes a timestamped folder under `px-license-reports/`:


| File                 | Contents                                                                                                                                                                    |
| -------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `summary.md`         | Readable summary: totals, pool table, discrepancies by severity                                                                                                             |
| `report.json`        | Everything collected plus reconciliation and discrepancies                                                                                                                  |
| `clusters.csv`       | One row per cluster, including a `complete` flag and `incomplete_reasons`, and the Backup counting breakdown                                                                |
| `nodes.csv`          | One row per Portworx node: online, storage or storageless, VM or bare metal and how that was decided, and whether it is excluded from the Backup count                      |
| `resources.csv`      | Object counts per Portworx resource type per cluster                                                                                                                        |
| `reconciliation.csv` | One row per license pool: entitled, in use now, min and max range, all vs online vs excluding storageless, average, peak, p95, headroom, status, `complete`, per-cluster breakdown |
| `discrepancies.csv`  | Every finding with severity, code, pool, cluster, and detail                                                                                                                |
| `manifest.json`      | The command line, tool version, and SHA-256 hash of every output file and input file, so later changes to a report can be detected                                          |


`px-license-reports/history.csv` gets one row per cluster per run (tagged with a `run_id`), which lets `--average-days N` report average, peak, and 95th-percentile usage as well as the point-in-time count. A `history.csv` written by version 1.0.0 is upgraded automatically.

### Sharing reports

`--redact` is a best-effort sharing mode, not a guarantee. It replaces known cluster, node, pod, namespace, StorageClass, and identifier names with salted hashes, removes Portworx object bodies and kubectl error details, and masks hosts, IP addresses, and URLs. Free text you typed (`environment`, `notes`) is hashed too. Always review the files before you share them. The salt is kept in `<out>/.redact-salt` (owner-only permissions), next to the report folders rather than inside them, so the same name gets the same hash on every run. Do not share that file: anyone holding it can test guesses against the hashes. Use `--redact-salt` to supply your own.

## How usage is counted

* **Portworx node:** a Kubernetes node that has a StorageNode object or a Portworx pod. Storage and storageless nodes are both counted, and reported separately in `nodes.csv` and `clusters.csv`. Your Portworx account team can confirm whether storageless nodes count under your agreement.
* **`--count-basis all`** (default) counts every Portworx node. **`online`** counts only nodes whose StorageNode phase is `Online` (a node with no StorageNode object counts as online if its Portworx pod is Ready). Portworx pods in a Failed or Succeeded phase, such as evicted pods, are ignored.
* **VM or bare metal:** decided in this order: inventory `node_type` override; node label (VM labels win over bare-metal labels, the same precedence Portworx's own detection override uses); `.metal` instance types; providerID prefix (`vsphere://`, `azure://`, `gce://` and similar mean VM; `metal3://` and similar mean bare metal; `aws://` means VM unless the instance type is `.metal`). Anything else is "unknown" and is reported as a range (`used_min` to `used_max`), with a `POOL_POSSIBLY_OVER` finding if the upper end would exceed the entitlement. This is a heuristic. Portworx decides on each node from hardware data, and when it cannot tell, it treats the node as a VM. `--unknown-node-type` (default `vm`) matches that default. Use `bm` or `exclude` to change it, and the `--vm-label` / `--bm-label` flags to match your labels.
* **Portworx Backup:** `backup_nodes` counts every Kubernetes node in the cluster except those labeled `portworx.io/nobackup=true`, which Portworx Backup leaves out of its license count. With `--count-basis online`, only Ready nodes count. The Backup breakdown in `clusters.csv` shows control-plane and unschedulable nodes that were counted and nodes excluded by the label. Backup presence is detected from the `kdmp` API group or a `px-backup` / `pxcentral` namespace; if neither is found, the cluster is still counted and `BACKUP_NOT_DETECTED` is raised. Both the counting rule and the detection are heuristics, so confirm them against your licensing agreement.
* **Duplicates:** contexts pointing at the same cluster (same `kube-system` UID) are counted once. Portworx cluster UIDs that appear in more than one cluster (for example a Metro DR stretched cluster) are flagged so nodes are not counted twice.
* **Side-by-side figures:** `reconciliation.csv` and `summary.md` show the count for all nodes, online nodes only, and excluding storageless nodes, so you can see how much the counting basis changes the result.
* **Incomplete data:** if a critical read fails (Kubernetes nodes, StorageClusters, StorageNodes, Portworx pods, or API discovery), the cluster is marked incomplete and the pool status is `INCOMPLETE_DATA` rather than a low-usage result. If usage is already over the entitlement, the over-entitlement finding is still raised and noted as a lower bound.
* **Point in time vs. metered usage:** node counts are a snapshot. If your subscription is usage-metered (billed on node hours), schedule the tool and use `--average-days` before comparing its results with your metered figures. With history, the status is always judged on the higher of today's count and the average, so a current overage is never hidden by a low average. The report also shows average, peak (and when it happened), and p95, and raises `POOL_PEAK_OVER` if the peak exceeded the entitlement. `--history-gap-hours` (default 36) sets when a gap between runs raises `HISTORY_GAPS`.
* **License file checks:** `LICENSE_FILE_WARNING` flags likely mistakes in `licenses.csv`, such as a line with quantity 0, a duplicated line (which would double the entitlement), or a product name that does not match the unit (for example Backup with `nodes`).

### Pool status

`WITHIN_ENTITLEMENT`, `UNDER_THRESHOLD`, `OVER_ENTITLEMENT`, `INCOMPLETE_DATA`, `NOT_ACTIVE`, and `NO_CLUSTERS`.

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
| `CLUSTER_INCOMPLETE`                                           | high or medium | Critical reads failed, so usage may be understated (high if in a pool)        |
| `POOL_POSSIBLY_OVER`                                           | medium         | Within entitlement now, but over if unclassified nodes belong to this type    |
| `POOL_PEAK_OVER`                                               | medium         | Peak in the history window exceeded the entitlement                           |
| `POOL_TERM_ENDING` / `PX_LICENSE_EXPIRING`                     | medium         | Within `--expiry-warning-days` (default 90)                                   |
| `CLUSTER_UNMAPPED`                                             | medium         | Portworx is running but the cluster is in no pool                             |
| `PX_NOT_FOUND`                                                 | medium         | Cluster is in a pool but has no Portworx                                      |
| `STALE_STORAGENODE`                                            | medium         | StorageNode object with no Kubernetes node; not counted                       |
| `CLUSTER_IN_MULTIPLE_POOLS`                                    | medium         | Cluster counted in more than one node pool                                    |
| `PX_LICENSE_TYPE_MISMATCH`                                     | medium         | VM license on apparent bare-metal nodes, or the reverse (heuristic)           |
| `UNKNOWN_POOL`                                                 | medium         | Inventory names a pool that is not in the licenses CSV                        |
| `NODE_TYPE_UNKNOWN`                                            | medium         | Nodes could not be classified VM or bare metal                                |
| `BACKUP_NOT_DETECTED`                                          | low            | Cluster in a Backup pool but no Backup components found (still counted)       |
| `HISTORY_GAPS` / `LICENSE_FILE_WARNING` / `NO_CLUSTER_UID`     | low            | Gap in run history; licenses file problem; kube-system UID unreadable         |
| `PARTIAL_COLLECTION` / `SHARED_PX_CLUSTER`                     | low            | Non-critical failed reads (often RBAC); shared Portworx cluster UID           |
| `DUPLICATE_CONTEXT`                                            | info           | Second context for the same cluster; counted once                             |


## Other options

| Flag | Meaning |
| ---- | ------- |
| `--out DIR` | Output directory (default `px-license-reports`) |
| `--quiet` | Print nothing except errors |
| `--timeout SECONDS` | Per-request kubectl timeout (default 60) |
| `--workers N` | Clusters collected in parallel (default 4) |
| `--px-namespace NS` | Extra namespace to scan for Portworx ConfigMaps (repeatable) |
| `--px-pod-selector` | Label selector for Portworx pods (default `name=portworx`) |
| `--group-regex` | Regex for the Portworx API groups to inventory |
| `--pxctl-path` | Path to `pxctl` inside the Portworx pod (default `/opt/pwx/bin/pxctl`); the file name must be `pxctl` |
| `--include-configmap-data` | Also store ConfigMap values (off by default; review before sharing) |

When you re-run reconciliation with `--from-report`, the as-of date and the history window use today's date unless you pass `--as-of`, and `--vm-label` / `--bm-label` do not apply (node types were decided when the data was collected). If the source report was made with `--redact`, `cluster_match` patterns cannot be re-applied (names are hashes), so the tool reuses the pool assignments saved in the report.

## Exit codes

`0` success; `1` no cluster could be collected; `2` a discrepancy at or above `--fail-on` (default `none`), for CI and scheduled jobs; `3` one or more clusters were incomplete or unreachable (suppress with `--allow-incomplete`); `4` a usage error, an invalid input file, or an unexpected failure. Code 1 takes precedence, then 2, then 3.

`--skip-secrets` is still accepted so old command lines keep working, but Secrets are now off unless you pass `--include-secrets`.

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
