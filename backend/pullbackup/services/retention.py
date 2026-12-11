# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Mike O'Toole
"""Lineage-safe snapshot retention: an explicit policy and a READ-ONLY planner.

Why this exists. `runner._prune_zfs_hourly` enumerates recursively but keeps
only snapshots whose name starts with the task root's exact hourly prefix, so
child datasets and every other real snapshot family are invisible to
retention, and it runs only after a successful transfer. This module is the
first deliverable of the fix: a policy that names its snapshot families, and a
planner that turns test-owned or caller-supplied INVENTORIES into a reviewable,
hashable plan. It does not delete anything and it is not wired to the runner.

Contract (the clauses are held by tests/test_retention_planner.py):

* Pure. The planner takes data and an injected `now` (epoch seconds). It reads
  no clock, storage or environment, spawns nothing, and has no destroy,
  execute or enable path; every plan reports `execution_enabled: false`.
  Destructive execution and the real policy need a later, exact approval.
* Default-deny. Only snapshots whose name matches an explicitly named family
  are ever candidates; an unknown family, unknown hold/clone/GUID/creation
  state, a dataset with no source counterpart or no common base, a resumable
  or unknown receive state (also when the caller omits it), and a snapshot dated
  in the future are PROTECTED. EVERY snapshot whose GUID exists on both sides
  is protected as a lineage base (`common_base`), whatever its age, window or
  family; only destination-only snapshots can ever be candidates.
  `DEFAULT_POLICY` names no family, so by default nothing is a candidate.
* Fail closed. A missing, stale, future-stamped or incomplete destination or
  source inventory, a missing, malformed or stale descendant manifest on EITHER
  side (`expected_datasets` must equal the enumerated datasets exactly), an
  unenumerated or out-of-scope descendant, an invalid or duplicate snapshot
  name (`,` `@` `/` `%`, whitespace, empty), or an enumeration over the policy
  bounds BLOCKS the whole plan: zero candidates.
* Windows are deterministic UTC buckets (hour, day, Monday-aligned week)
  counted back from `now`; the newest snapshot of a family in a bucket
  represents it. At least `min_restorable` newest snapshots of EACH family
  present in a dataset are protected whatever the windows say.
* Maintenance status (`planned`, `nothing_to_plan`, `blocked`) is a different
  vocabulary from run states and carries no transfer-success signal.
* Reclaim is never promised. Snapshots share blocks, so per-snapshot `used`
  figures are shown only as advisory per-candidate values; no sum is produced
  and `reclaim.guaranteed_bytes` is always null.
* Bounded. Inventories are consumed through `islice` at the policy bounds, so
  an unbounded stream is never drained.
* Deterministic. Input ordering never changes the plan; `digest` is the
  sha256 of the canonical JSON of the rest of the plan, which binds the
  policy, `now`, both inventories (by digest) and the verdicts.
"""
import hashlib
import json
import re
from dataclasses import dataclass
from datetime import timedelta
from itertools import islice
from typing import Iterable, Optional

SCHEMA = 1

# Maintenance status vocabulary (deliberately disjoint from RunState values).
PLANNED = "planned"
NOTHING_TO_PLAN = "nothing_to_plan"
BLOCKED = "blocked"
STATUSES = (PLANNED, NOTHING_TO_PLAN, BLOCKED)

_DATASET = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]*(?:/[A-Za-z0-9][A-Za-z0-9_.:-]*)*")
# One snapshot short name. No `,` `@` `/` `%` or whitespace: a name is never a
# multi-snapshot selector, bookmark or resume-token reference.
_SNAPNAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]*")
_HOUR = 3600
_DAY = 86400


# ---------------------------------------------------------------- policy

@dataclass(frozen=True)
class FamilyRule:
    """One explicitly named snapshot family and how many UTC buckets it keeps."""

    name: str
    prefix: str
    hourly: int = 0
    daily: int = 0
    weekly: int = 0


@dataclass(frozen=True)
class RetentionPolicy:
    families: tuple = ()
    min_restorable: int = 1
    max_inventory_age: timedelta = timedelta(hours=1)
    max_datasets: int = 256
    max_snapshots: int = 20000

    def __post_init__(self):
        names, prefixes = set(), set()
        for f in self.families:
            if not f.name or f.name in names:
                raise ValueError("family names must be non-empty and unique")
            if not f.prefix or f.prefix in prefixes:
                raise ValueError("family prefixes must be non-empty and unique")
            if any(c in f.prefix for c in "@/,% \t\n"):
                raise ValueError("family prefix is not a snapshot-name prefix")
            if min(f.hourly, f.daily, f.weekly) < 0 or not (f.hourly or f.daily or f.weekly):
                raise ValueError("a family must keep at least one window and none negative")
            names.add(f.name)
            prefixes.add(f.prefix)
        if self.min_restorable < 1:
            raise ValueError("min_restorable must be at least 1")
        if self.max_datasets < 1 or self.max_snapshots < 1:
            raise ValueError("enumeration bounds must be at least 1")
        if self.max_inventory_age <= timedelta(0):
            raise ValueError("max_inventory_age must be positive")

    def to_dict(self) -> dict:
        return {
            "families": [
                {"name": f.name, "prefix": f.prefix, "hourly": f.hourly, "daily": f.daily, "weekly": f.weekly}
                for f in sorted(self.families, key=lambda f: f.name)
            ],
            "min_restorable": self.min_restorable,
            "max_inventory_age_seconds": int(self.max_inventory_age.total_seconds()),
            "max_datasets": self.max_datasets,
            "max_snapshots": self.max_snapshots,
        }


# Names no family: nothing is ever a candidate under it.
DEFAULT_POLICY = RetentionPolicy()


def legacy_hourly_policy(keep: int) -> RetentionPolicy:
    """The family today's pruner knows (`zfs-auto-snap_hourly-`), as a policy value."""
    if keep < 1:
        raise ValueError("prune retention must be at least 1")
    return RetentionPolicy(families=(FamilyRule("hourly", "zfs-auto-snap_hourly-", hourly=keep),))


# ------------------------------------------------------------- inventory

@dataclass(frozen=True)
class Snapshot:
    """One snapshot as a caller read it. None = not reported (never assumed safe)."""

    dataset: str
    name: str
    guid: Optional[str]
    creation: Optional[int]
    holds: Optional[int]
    clones: Optional[tuple]
    used: Optional[int] = None


@dataclass(frozen=True)
class DatasetInventory:
    name: str
    snapshots: Iterable
    resumable: Optional[bool] = None  # None (also when omitted) = receive state unknown: keep-only


@dataclass(frozen=True)
class Inventory:
    root: str
    datasets: Iterable
    captured_at: Optional[int]
    complete: bool
    expected_datasets: Optional[frozenset] = None


# ------------------------------------------------------------------ plan

@dataclass(frozen=True)
class Blocker:
    reason: str
    subject: str = ""


@dataclass(frozen=True)
class Candidate:
    dataset: str
    name: str
    guid: str
    creation: int
    family: str
    advisory_unique_bytes: Optional[int]


@dataclass(frozen=True)
class Verdict:
    dataset: str
    name: str
    reasons: tuple


@dataclass(frozen=True)
class RetentionPlan:
    status: str
    now: int
    policy: dict
    inventories: dict
    blockers: tuple
    candidates: tuple
    protected: tuple
    kept: tuple
    digest: str

    def _body(self) -> dict:
        return {
            "schema": SCHEMA,
            "status": self.status,
            "now": self.now,
            "policy": self.policy,
            "inventories": self.inventories,
            "blockers": [{"reason": b.reason, "subject": b.subject} for b in self.blockers],
            "candidates": [
                {"dataset": c.dataset, "name": c.name, "guid": c.guid, "creation": c.creation,
                 "family": c.family, "advisory_unique_bytes": c.advisory_unique_bytes}
                for c in self.candidates
            ],
            "protected": [{"dataset": p.dataset, "name": p.name, "reasons": list(p.reasons)} for p in self.protected],
            "kept": [{"dataset": p.dataset, "name": p.name, "reasons": list(p.reasons)} for p in self.kept],
            "reclaim": {"guaranteed_bytes": None, "basis": "unknown_shared_blocks"},
            "transfer_success": "not_applicable",
            "execution_enabled": False,
        }

    def to_dict(self) -> dict:
        body = self._body()
        body["digest"] = _digest(body)
        return body

    def verify(self) -> bool:
        return verify_plan_dict(self.to_dict()) and self.digest == _digest(self._body())


def _canon(body: dict) -> bytes:
    return json.dumps(body, sort_keys=True, separators=(",", ":"),
                      default=lambda o: f"<unserializable:{type(o).__name__}>").encode()


def _digest(body: dict) -> str:
    return hashlib.sha256(_canon(body)).hexdigest()


def verify_plan_dict(plan: dict) -> bool:
    """True only if `digest` is the sha256 of the rest of the plan."""
    if not isinstance(plan, dict) or "digest" not in plan:
        return False
    rest = {k: v for k, v in plan.items() if k != "digest"}
    return plan["digest"] == _digest(rest)


# --------------------------------------------------------------- planner

def _in_scope(name, root) -> bool:
    return bool(_DATASET.fullmatch(name)) and (name == root or name.startswith(root + "/"))


def _enumerate(inv, label, policy, blockers):
    """Bounded read of one inventory -> {dataset: [Snapshot,...]} or None."""
    if inv is None:
        blockers.append(Blocker(f"{label}_inventory_missing"))
        return None
    if not isinstance(inv.root, str) or not _DATASET.fullmatch(inv.root):
        blockers.append(Blocker(f"{label}_root_invalid"))
        return None
    datasets = list(islice(iter(inv.datasets), policy.max_datasets + 1))
    if len(datasets) > policy.max_datasets:
        blockers.append(Blocker("enumeration_bound_exceeded", f"{label}:datasets"))
        return None
    out, total = {}, 0
    for d in datasets:
        if d.name in out:
            blockers.append(Blocker("dataset_duplicate", d.name))
            continue
        if not _in_scope(d.name, inv.root):
            blockers.append(Blocker("dataset_out_of_scope", d.name))
            out[d.name] = []
            continue
        room = policy.max_snapshots - total
        snaps = list(islice(iter(d.snapshots), room + 1))
        if len(snaps) > room:
            blockers.append(Blocker("enumeration_bound_exceeded", f"{label}:snapshots"))
            return None
        total += len(snaps)
        seen = set()
        for s in snaps:
            if s.dataset != d.name:
                blockers.append(Blocker("snapshot_dataset_mismatch", f"{d.name}@{s.name}"))
            if not isinstance(s.name, str) or not _SNAPNAME.fullmatch(s.name):
                blockers.append(Blocker("snapshot_name_invalid", f"{d.name}@{s.name!r}"))
            elif s.name in seen:
                blockers.append(Blocker("snapshot_name_duplicate", f"{d.name}@{s.name}"))
            else:
                seen.add(s.name)
        out[d.name] = (snaps, d.resumable)
    return out


def _check_expected(inv, enum, label, blockers):
    """The explicit descendant manifest is mandatory for BOTH sides and must match the enumeration exactly."""
    exp = inv.expected_datasets
    if exp is None:
        blockers.append(Blocker("descendant_expectation_missing", label))
        return
    if (not isinstance(exp, (set, frozenset)) or not exp
            or any(not isinstance(n, str) or not _in_scope(n, inv.root) for n in exp)
            or inv.root not in exp):
        blockers.append(Blocker("descendant_expectation_invalid", label))
        return
    if enum is not None:
        for missing in sorted(exp - set(enum)):
            blockers.append(Blocker("descendant_not_enumerated", missing))
        for extra in sorted(set(enum) - exp):
            blockers.append(Blocker("dataset_not_expected", extra))


def _check_inventory(inv, label, now, policy, blockers):
    if inv is None:
        return
    if not isinstance(inv.captured_at, int) or isinstance(inv.captured_at, bool) or inv.captured_at > now:
        blockers.append(Blocker(f"{label}_inventory_time_invalid"))
    elif now - inv.captured_at > policy.max_inventory_age.total_seconds():
        blockers.append(Blocker(f"{label}_inventory_stale"))
    if inv.complete is not True:
        blockers.append(Blocker(f"{label}_inventory_incomplete"))


def _inventory_digest(enum, inv) -> dict:
    rows = sorted(
        ((dsname, s.name,
          s.guid if s.guid is None or isinstance(s.guid, str) else f"<invalid-guid:{type(s.guid).__name__}>",
          s.creation, s.holds,
          None if s.clones is None else sorted(s.clones), s.used)
         for dsname, v in enum.items() if v for s in v[0]),
        key=repr,
    )
    flags = sorted((dsname, v[1]) for dsname, v in enum.items() if v)
    return {
        "root": inv.root,
        "captured_at": inv.captured_at,
        "datasets": len(enum),
        "expected": None if not isinstance(inv.expected_datasets, (set, frozenset))
        or not all(isinstance(n, str) for n in inv.expected_datasets) else sorted(inv.expected_datasets),
        "snapshots": len(rows),
        "digest": _digest({"rows": rows, "flags": [[a, b] for a, b in flags], "complete": inv.complete}),
    }


def _family_of(policy, name):
    best = None
    for f in policy.families:
        if name.startswith(f.prefix) and (best is None or len(f.prefix) > len(best.prefix)):
            best = f
    return best


def _bucket_keep(snaps, now, size, window, label, reasons_by_id):
    """Mark the newest snapshot in each of the newest `window` buckets of `size` seconds."""
    if not window:
        return
    now_idx = now // size
    best = {}
    for s in snaps:
        idx = s.creation // size
        if now_idx - window < idx <= now_idx:
            cur = best.get(idx)
            if cur is None or (s.creation, s.name) > (cur.creation, cur.name):
                best[idx] = s
    for s in best.values():
        reasons_by_id[s.name].add(label)


def _week_keep(snaps, now, window, reasons_by_id):
    if not window:
        return
    wk = lambda t: ((t // _DAY) + 3) // 7  # Monday-aligned (1970-01-01 is a Thursday)
    now_idx = wk(now)
    best = {}
    for s in snaps:
        idx = wk(s.creation)
        if now_idx - window < idx <= now_idx:
            cur = best.get(idx)
            if cur is None or (s.creation, s.name) > (cur.creation, cur.name):
                best[idx] = s
    for s in best.values():
        reasons_by_id[s.name].add("window_weekly")


def _global_source_guids(src, dest, blockers):
    """The validated GUID set of the WHOLE source inventory (every dataset, any path).

    A source snapshot GUID must be a non-empty str; a destination GUID must be
    None (unknown, protected per snapshot) or a str. Anything else cannot certify
    a candidate list, so it blocks the plan (structured, fail closed)."""
    guids = set()
    for label, enum, strict in (("source", src, True), ("destination", dest, False)):
        for dsname, entry in enum.items():
            if not entry:
                continue
            snaps = entry[0]
            for s in snaps:
                g = s.guid
                if type(g) is str and g:  # exact built-in str: subclasses can lie about hash/eq
                    if strict:
                        guids.add(g)
                elif strict or g is not None:
                    blockers.append(Blocker(f"{label}_guid_invalid", f"{dsname}@{s.name}"))
    return guids


def _classify_dataset(dsname, snaps, resumable, src_snaps, policy, now, global_guids=frozenset()):
    """-> (candidates, protected, kept) for one destination dataset."""
    safety = {s.name: set() for s in snaps}
    window = {s.name: set() for s in snaps}
    guid_count = {}
    for s in snaps:
        if s.guid:
            guid_count[s.guid] = guid_count.get(s.guid, 0) + 1

    if resumable is True:
        for r in safety.values():
            r.add("receive_resumable")
    elif resumable is not False:
        for r in safety.values():
            r.add("receive_state_unknown")

    if src_snaps is None:
        for r in safety.values():
            r.add("lineage_unknown")
    else:
        # EVERY GUID present on both sides is a lineage base (a later send may
        # need any of them): protected whatever its age, window or family.
        src_guids = {s.guid for s in src_snaps if s.guid}
        common = [s for s in snaps if s.guid and s.guid in src_guids]
        if not common:
            for r in safety.values():
                r.add("no_common_base")
        else:
            for s in common:
                safety[s.name].add("common_base")

    # Global invariant: a GUID present ANYWHERE in the source inventory (e.g. after a
    # rename/move) is protected here too. This only ADDS protection: it never
    # supplies a counterpart base nor clears no_common_base/lineage_unknown.
    for s in snaps:
        if s.guid and s.guid in global_guids:
            safety[s.name].add("shared_guid")

    fam = {}
    for s in snaps:
        r = safety[s.name]
        f = _family_of(policy, s.name)
        fam[s.name] = f
        if f is None:
            r.add("unknown_family")
        if s.holds is None:
            r.add("holds_unknown")
        elif s.holds > 0:
            r.add("held")
        if s.clones is None:
            r.add("clones_unknown")
        elif len(s.clones) > 0:
            r.add("clone_origin")
        if not s.guid:
            r.add("guid_unknown")
        elif guid_count[s.guid] > 1:
            r.add("guid_duplicate")
        if not isinstance(s.creation, int) or isinstance(s.creation, bool):
            r.add("creation_unknown")
        elif s.creation > now:
            r.add("future_dated")

    dated = {s.name: s for s in snaps if "creation_unknown" not in safety[s.name] and "future_dated" not in safety[s.name]}
    for f in policy.families:
        members = [s for s in dated.values() if fam[s.name] is f]
        _bucket_keep(members, now, _HOUR, f.hourly, "window_hourly", window)
        _bucket_keep(members, now, _DAY, f.daily, "window_daily", window)
        _week_keep(members, now, f.weekly, window)
        newest = sorted(members, key=lambda s: (s.creation, s.name), reverse=True)[: policy.min_restorable]
        for s in newest:
            safety[s.name].add("recent_restorable")

    candidates, protected, kept = [], [], []
    for s in snaps:
        if safety[s.name]:
            protected.append(Verdict(dsname, s.name, tuple(sorted(safety[s.name] | window[s.name]))))
        elif window[s.name]:
            kept.append(Verdict(dsname, s.name, tuple(sorted(window[s.name]))))
        else:
            candidates.append(Candidate(dsname, s.name, s.guid, s.creation, fam[s.name].name, s.used))
    return candidates, protected, kept


def plan_retention(destination, source, policy: RetentionPolicy, now: int) -> RetentionPlan:
    """Plan (never perform) snapshot retention for `destination` using `source` lineage."""
    blockers: list = []
    dest = _enumerate(destination, "destination", policy, blockers)
    src = _enumerate(source, "source", policy, blockers)
    _check_inventory(destination, "destination", now, policy, blockers)
    _check_inventory(source, "source", now, policy, blockers)

    for label, inv in (("destination", destination), ("source", source)):
        if inv is not None and isinstance(inv.root, str) and _DATASET.fullmatch(inv.root):
            _check_expected(inv, dest if label == "destination" else src, label, blockers)

    inventories = {}
    for label, inv, enum in (("destination", destination, dest), ("source", source, src)):
        inventories[label] = None if enum is None else _inventory_digest(enum, inv)

    candidates, protected, kept = [], [], []
    global_guids = frozenset()
    if dest is not None and src is not None:
        global_guids = frozenset(_global_source_guids(src, dest, blockers))
    if not blockers:
        src_by_rel = {k[len(source.root):]: v[0] for k, v in src.items()}
        for dsname in sorted(dest):
            snaps, resumable = dest[dsname]
            rel = dsname[len(destination.root):]
            c, p, k = _classify_dataset(dsname, snaps, resumable, src_by_rel.get(rel), policy, now,
                                      global_guids)
            candidates += c
            protected += p
            kept += k

    candidates.sort(key=lambda c: (c.dataset, c.creation, c.name))
    protected.sort(key=lambda v: (v.dataset, v.name))
    kept.sort(key=lambda v: (v.dataset, v.name))
    blockers = sorted(set(blockers), key=lambda b: (b.reason, b.subject))

    status = BLOCKED if blockers else (PLANNED if candidates else NOTHING_TO_PLAN)
    plan = RetentionPlan(status, now, policy.to_dict(), inventories, tuple(blockers),
                         tuple(candidates), tuple(protected), tuple(kept), "")
    return RetentionPlan(plan.status, now, plan.policy, plan.inventories, plan.blockers,
                         plan.candidates, plan.protected, plan.kept, _digest(plan._body()))
