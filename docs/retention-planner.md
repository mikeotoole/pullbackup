# Snapshot retention planner (dry-run only)

`backend/pullbackup/services/retention.py` is the first deliverable of the
lineage-safe retention fix. It **plans**; it deletes nothing, is not called by
the runner, and is separate from the legacy `runner._prune_zfs_hourly`.

## Why

`_prune_zfs_hourly` lists snapshots recursively but keeps only names that start
with the task root's exact `zfs-auto-snap_hourly-` prefix. Child datasets and
every other real snapshot family are therefore invisible to it, and it knows
nothing about lineage (a common base the next incremental send needs, holds,
clones, a resumable receive). When configured, the runner calls it only after
it verifies the Syncoid transfer: exit zero alone is not sufficient if the
captured output cannot be verified. That guard does not change which snapshots
legacy pruning selects, wire in the planner, or authorize live cleanup.

## Policy

A `RetentionPolicy` names its snapshot families explicitly. Each `FamilyRule`
has a name, a name prefix and how many UTC buckets to keep (`hourly`, `daily`,
`weekly`; weeks are Monday-aligned). The newest snapshot of the family in each
kept bucket represents it. The longest matching prefix wins. `min_restorable`
(at least 1) newest snapshots of each family present in a dataset are always
protected. `DEFAULT_POLICY` names no family, so nothing is a candidate under
it; `legacy_hourly_policy(n)` expresses today's single family as a value.
There is no enable flag: every plan states `execution_enabled: false`.

## Inputs

Callers supply a destination `Inventory` and a source `Inventory` (the lineage),
each a bounded, read-once snapshot of datasets, snapshots (GUID, creation,
holds, clones, advisory `used`) and per-dataset receive state, stamped with a
capture time, a completeness flag and the **explicit set of datasets expected
beneath the root**. That manifest is mandatory on BOTH sides and must equal the
enumerated datasets exactly. A dataset's receive state defaults to unknown
(`None`), which keeps every snapshot in it; only an explicit `False` lets
disposal proceed. Nothing here reads storage; the planner takes an injected `now`.

## Verdicts

A snapshot is a **candidate** only if nothing protects it and no window keeps
it. Protections (default-deny): `unknown_family`, `held`, `holds_unknown`,
`clone_origin`, `clones_unknown`, `guid_unknown`, `guid_duplicate`,
`creation_unknown`, `future_dated`, `receive_resumable`,
`receive_state_unknown`, `lineage_unknown` (no source counterpart),
`no_common_base` and `common_base`: **every** snapshot whose GUID is present on
both sides, in every dataset and family, whatever its age or window. Only
destination-only snapshots can be candidates. `shared_guid`: a destination
snapshot whose GUID appears **anywhere** in the source inventory (any dataset,
e.g. after a source rename/move) is protected even when its counterpart path
does not hold that GUID. This global protection only adds safety: it never
counts as a counterpart base (`no_common_base` still depends on the counterpart
dataset alone) and never makes a dataset without a counterpart disposable.
A source or destination snapshot GUID that is not a non-empty string (a
destination GUID may also be absent/`None`, which is protected per snapshot)
blocks the plan
(`source_guid_invalid`/`destination_guid_invalid`). `recent_restorable` also applies.

The whole plan is **blocked** (zero candidates) on: a missing, stale,
future-stamped or incomplete inventory, a missing, malformed or mismatched
descendant manifest on either side (`descendant_expectation_missing`/`_invalid`,
`descendant_not_enumerated`, `dataset_not_expected`), a dataset outside the
root, a snapshot listed under the wrong dataset, a snapshot name that is empty
or contains `,` `@` `/` `%` or whitespace or a duplicate name in a dataset
(`snapshot_name_invalid`/`_duplicate`), or an enumeration over
`max_datasets`/`max_snapshots`. Enumeration reads at most the bound plus one item.

## Status and reclaim

Status is `planned`, `nothing_to_plan` or `blocked`: a maintenance vocabulary
disjoint from run states, with no transfer-success signal; a blocked or failed
plan can never renew a backup's freshness. Snapshots share blocks, so
per-candidate `advisory_unique_bytes` is shown as reported and never summed;
`reclaim.guaranteed_bytes` is always `null`.

## Plan identity

`plan.to_dict()` is canonical (sorted) and carries `digest`, the sha256 of the
canonical JSON of everything else (policy, `now`, both inventory digests,
blockers and verdicts). Input order never changes it. `verify_plan_dict` checks
a stored plan.

## Not included

A destructive executor, the production policy, any wiring into the runner and
any enabling of broader retention need a later, exact approval.
