# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Mike O'Toole
"""Lineage-safe snapshot retention PLANNER (dry-run only).

Written RED first. Root cause (Dec 7): `runner._prune_zfs_hourly` listed
recursively but kept only snapshots whose name starts with the exact
task-root hourly prefix, so child datasets and every other real snapshot family
were invisible to retention, and it ran only after a success.

This file holds a READ-ONLY planner. Every inventory here is test-owned data;
nothing reads storage, no clock is read (`now` is injected), and one test
proves the planner cannot reach any process-spawning primitive.
"""
import hashlib
import itertools
import json
import os
import random
import subprocess
from datetime import datetime, timedelta, timezone

import pytest
from pullbackup.models import RunState
from pullbackup.services import retention as R
from pullbackup.services.retention import (
    DatasetInventory as DI, FamilyRule, Inventory, RetentionPolicy, Snapshot as S,
)

NOW = int(datetime(2026, 12, 7, 12, 30, 0, tzinfo=timezone.utc).timestamp())  # a Monday, mid-hour
HOUR = 3600
DAY = 86400
HS = NOW // HOUR * HOUR  # start of the current hour bucket
H = "zfs-auto-snap_hourly-"
D = "zfs-auto-snap_daily-"
ROOT = "tank/dest/task"
SROOT = "pool/src"
BASE = "syncoid_base"


def policy(**kw):
    kw.setdefault("families", (FamilyRule("hourly", H, hourly=3), FamilyRule("daily", D, daily=2, weekly=1)))
    return RetentionPolicy(**kw)


_guid = itertools.count(1000)


def snap(ds, name, age, guid=None, holds=0, clones=(), used=0):
    return S(ds, name, str(next(_guid)) if guid is None else guid, NOW - age, holds, clones, used)


def inv(root, datasets, captured_at=NOW, complete=True, expected="auto"):
    datasets = tuple(datasets)
    if expected == "auto":
        expected = frozenset(d.name for d in datasets)
    return Inventory(root, tuple(datasets), captured_at, complete, expected)


def ds(name, snaps, resumable=False, base=True):
    """A destination dataset. By default it also carries ONE snapshot shared with
    the source (`BASE`, an unknown family so it never shifts a window); every
    other snapshot is destination-only disposable data unless a test shares it."""
    snaps = list(snaps)
    if base:
        snaps.append(S(name, BASE, "BASEGUID-" + name[len(ROOT):], NOW - 60, 0, (), 0))
    return DI(name, tuple(snaps), resumable)


def plan_of(dest, source=None, pol=None, now=NOW):
    return R.plan_retention(dest, source, pol or policy(), now)


def mirror(dest_inv, root=SROOT, share=None):
    """A source inventory carrying the destination's GUIDs for the snapshots `share` selects
    (default: only the shared `BASE`). Everything else is destination-only."""
    share = share or (lambda s: s.name == BASE)
    out = []
    for d in dest_inv.datasets:
        rel = d.name[len(dest_inv.root):]
        out.append(ds(root + rel, [S(root + rel, s.name, s.guid, s.creation, 0, (), 0) for s in d.snapshots if share(s)], base=False))
    return inv(root, out)


def hourly_set(dsname, ages_h, prefix=H, **kw):
    # a=1 is in the current hour bucket, a=2 the previous one, ... (NOW is mid-hour)
    return [snap(dsname, f"{prefix}{a}", (a - 1) * HOUR + 600, **kw) for a in ages_h]


def candidates(plan):
    return {(c.dataset, c.name) for c in plan.candidates}


def protections(plan, dataset, name):
    return dict(((p.dataset, p.name), p.reasons) for p in plan.protected)[(dataset, name)]


# ---- root, children, mixed families -------------------------------------

def test_root_and_child_datasets_are_both_planned():
    root_snaps = hourly_set(ROOT, [1, 2, 3, 4, 5])
    child_snaps = hourly_set(ROOT + "/child", [1, 2, 3, 4, 5])
    grand = hourly_set(ROOT + "/child/grand", [1, 2, 3, 4, 5])
    dest = inv(ROOT, [ds(ROOT, root_snaps), ds(ROOT + "/child", child_snaps), ds(ROOT + "/child/grand", grand)])
    plan = plan_of(dest, mirror(dest))
    assert plan.status == R.PLANNED
    for dname in (ROOT, ROOT + "/child", ROOT + "/child/grand"):
        assert candidates(plan) >= {(dname, H + "4"), (dname, H + "5")}, dname
        assert (dname, H + "1") not in candidates(plan)


def test_mixed_families_are_judged_by_their_own_rules():
    snaps = (
        hourly_set(ROOT, [1, 2, 3, 4, 5])
        + [snap(ROOT, f"{D}{d}", d * DAY + 60) for d in (1, 2, 3, 4)]
    )
    dest = inv(ROOT, [ds(ROOT, snaps)])
    plan = plan_of(dest, mirror(dest))
    # hourly keeps 3 hourly buckets (a=1..3); daily keeps today+yesterday (d=1);
    # its one weekly bucket is the current week, which holds no daily snapshot.
    assert candidates(plan) == {(ROOT, H + "4"), (ROOT, H + "5"), (ROOT, D + "2"), (ROOT, D + "3"), (ROOT, D + "4")}


def test_every_family_rule_only_touches_its_own_prefix():
    # a daily snapshot is never judged by the hourly window even when it is "old"
    snaps = hourly_set(ROOT, [1]) + [snap(ROOT, D + "x", 50 * HOUR)]
    dest = inv(ROOT, [ds(ROOT, snaps)])
    only_hourly = policy(families=(FamilyRule("hourly", H, hourly=1),))
    plan = plan_of(dest, mirror(dest), only_hourly)
    assert candidates(plan) == set()
    assert "unknown_family" in protections(plan, ROOT, D + "x")


@pytest.mark.parametrize("name", ["manual-before-upgrade", "syncoid_host_2026", "zfs-auto-snap_monthly-1", "", "x" + H + "1"])
def test_unknown_families_are_default_deny(name):
    snaps = hourly_set(ROOT, [1, 2, 3, 4]) + [snap(ROOT, name or "plain", 900 * DAY)]
    dest = inv(ROOT, [ds(ROOT, snaps)])
    plan = plan_of(dest, mirror(dest))
    assert (ROOT, name or "plain") not in candidates(plan)
    assert "unknown_family" in protections(plan, ROOT, name or "plain")


def test_empty_default_policy_enables_nothing():
    dest = inv(ROOT, [ds(ROOT, hourly_set(ROOT, range(1, 30)))])
    plan = R.plan_retention(dest, mirror(dest), R.DEFAULT_POLICY, NOW)
    assert R.DEFAULT_POLICY.families == ()
    assert plan.candidates == ()
    assert all("unknown_family" in p.reasons for p in plan.protected)


def test_longest_prefix_wins_and_overlap_is_deterministic():
    pol = RetentionPolicy(families=(FamilyRule("all", "zfs-", hourly=1), FamilyRule("hourly", H, hourly=3)))
    dest = inv(ROOT, [ds(ROOT, hourly_set(ROOT, [1, 2, 3, 4]))])
    assert candidates(plan_of(dest, mirror(dest), pol)) == {(ROOT, H + "4")}


# ---- windows -------------------------------------------------------------

def at(name, t, prefix=H):
    return S(ROOT, prefix + name, str(next(_guid)), t, 0, (), 0)


def test_hourly_window_boundaries_on_exact_bucket_edges():
    # window = current bucket + 2 previous. Edges: HS (current start), HS-1 (prev end),
    # HS-2h (H-2 start, last kept bucket), HS-2h-1 (H-3 end, first dropped).
    snaps = [at("cur", HS), at("prev_end", HS - 1), at("h2_start", HS - 2 * HOUR), at("h3_end", HS - 2 * HOUR - 1),
             at("h3_start", HS - 3 * HOUR), at("h4_end", HS - 3 * HOUR - 1)]
    dest = inv(ROOT, [ds(ROOT, snaps)])
    plan = plan_of(dest, mirror(dest), policy(families=(FamilyRule("hourly", H, hourly=3),)))
    # h3_end/h3_start share bucket H-3 (out of window); h4_end is H-4.
    assert {n for _, n in candidates(plan)} == {H + "h3_end", H + "h3_start", H + "h4_end"}
    assert H + "h2_start" in {p.name for p in plan.kept} | {p.name for p in plan.protected}


def test_only_newest_snapshot_per_bucket_is_kept_for_the_window():
    snaps = [at("a", HS + 600), at("b", HS + 300), at("c", HS + 60)]
    dest = inv(ROOT, [ds(ROOT, snaps)])
    plan = plan_of(dest, mirror(dest), policy(families=(FamilyRule("hourly", H, hourly=3),)))
    # all three share the current hourly bucket: only the newest is its representative
    assert candidates(plan) == {(ROOT, H + "b"), (ROOT, H + "c")}


def test_daily_window_boundaries():
    DS = NOW // DAY * DAY
    snaps = [at("today", DS, D), at("yday_start", DS - DAY, D), at("d2_end", DS - DAY - 1, D), at("d2_start", DS - 2 * DAY, D)]
    dest = inv(ROOT, [ds(ROOT, snaps)])
    got = {n for _, n in candidates(plan_of(dest, mirror(dest), policy(families=(FamilyRule("daily", D, daily=2),))))}
    assert got == {D + "d2_end", D + "d2_start"}


def test_weekly_window_boundaries_are_monday_aligned():
    assert datetime.fromtimestamp(NOW, timezone.utc).weekday() == 0  # premise of the fixture
    WS = NOW // DAY * DAY  # Monday 00:00 UTC
    pol = policy(families=(FamilyRule("weekly", D, weekly=2),))

    def got(snaps):
        dest = inv(ROOT, [ds(ROOT, snaps)])
        return {n for _, n in candidates(plan_of(dest, mirror(dest), pol))}

    # start edge: the previous Monday 00:00 is in the last kept week, the second before is not
    assert got([at("w0", WS + 1, D), at("w1_start", WS - 7 * DAY, D), at("w2_end", WS - 7 * DAY - 1, D)]) == {D + "w2_end"}
    # end edge: Sunday 23:59:59 belongs to the PREVIOUS week (it represents it, Monday 00:00 does not share it)
    assert got([at("w0", WS + 1, D), at("sun", WS - 1, D), at("mon_prev", WS - 7 * DAY, D)]) == {D + "mon_prev"}


@pytest.mark.parametrize("now_off", [0, 1, HOUR - 1, HOUR, DAY - 1, 7 * DAY])
def test_windows_are_a_pure_function_of_injected_now(now_off):
    dest = inv(ROOT, [ds(ROOT, hourly_set(ROOT, range(1, 12)))], captured_at=NOW + now_off)
    a = plan_of(dest, mirror(dest), now=NOW + now_off)
    b = plan_of(dest, mirror(dest), now=NOW + now_off)
    assert a.digest == b.digest


def test_future_dated_and_undated_snapshots_are_protected():
    snaps = hourly_set(ROOT, [1, 2, 3, 4]) + [
        S(ROOT, H + "future", "g-f", NOW + 10 * HOUR, 0, (), 0),
        S(ROOT, H + "undated", "g-u", None, 0, (), 0),
    ]
    dest = inv(ROOT, [ds(ROOT, snaps)])
    plan = plan_of(dest, mirror(dest))
    assert "future_dated" in protections(plan, ROOT, H + "future")
    assert "creation_unknown" in protections(plan, ROOT, H + "undated")
    assert (ROOT, H + "future") not in candidates(plan) and (ROOT, H + "undated") not in candidates(plan)


# ---- protections ---------------------------------------------------------

def _old_target(**kw):
    """Five hourly snapshots; #5 would be destroyed absent protection. Returns (dest, victim)."""
    snaps = hourly_set(ROOT, [1, 2, 3, 4])
    victim = snap(ROOT, H + "victim", 20 * HOUR, **kw)
    return inv(ROOT, [ds(ROOT, snaps + [victim])]), victim


def test_control_victim_is_a_candidate_when_nothing_protects_it():
    dest, victim = _old_target()
    assert (ROOT, victim.name) in candidates(plan_of(dest, mirror(dest)))


@pytest.mark.parametrize("kw,reason", [
    ({"holds": 1}, "held"),
    ({"holds": 5}, "held"),
    ({"holds": None}, "holds_unknown"),
    ({"clones": ("tank/clone/x",)}, "clone_origin"),
    ({"clones": None}, "clones_unknown"),
    ({"guid": None}, None),  # replaced below
])
def test_hold_clone_and_unknown_property_protections(kw, reason):
    if "guid" in kw:
        dest, victim = _old_target()
        victim = S(ROOT, victim.name, None, victim.creation, 0, (), 0)
        dest = inv(ROOT, [ds(ROOT, [s for s in dest.datasets[0].snapshots if s.name not in (victim.name, BASE)] + [victim])])
        reason = "guid_unknown"
    else:
        dest, victim = _old_target(**kw)
    plan = plan_of(dest, mirror(dest))
    assert (ROOT, victim.name) not in candidates(plan)
    assert reason in protections(plan, ROOT, victim.name)


def test_duplicate_guid_in_a_dataset_is_protected():
    a, b = snap(ROOT, H + "a", 20 * HOUR, guid="dup"), snap(ROOT, H + "b", 21 * HOUR, guid="dup")
    dest = inv(ROOT, [ds(ROOT, hourly_set(ROOT, [1, 2, 3]) + [a, b])])
    plan = plan_of(dest, mirror(dest))
    assert {(ROOT, H + "a"), (ROOT, H + "b")}.isdisjoint(candidates(plan))
    assert "guid_duplicate" in protections(plan, ROOT, H + "a")


def test_every_common_guid_is_protected_even_when_a_newer_common_guid_exists():
    old = snap(ROOT, H + "base", 40 * HOUR, guid="BASE")
    dest = inv(ROOT, [ds(ROOT, hourly_set(ROOT, [1, 2, 3, 4]) + [old])])
    # source only knows the old base (it has pruned everything else the destination has)
    source = inv(SROOT, [ds(SROOT, [S(SROOT, H + "base", "BASE", NOW - 40 * HOUR, 0, (), 0)], base=False)])
    plan = plan_of(dest, source)
    assert (ROOT, H + "base") not in candidates(plan)
    assert "common_base" in protections(plan, ROOT, H + "base")
    # a NEWER common guid does not release the older one (newest-only protection is the defect)
    newer = [s for s in dest.datasets[0].snapshots if s.name == H + "1"][0]
    source2 = inv(SROOT, [ds(SROOT, [S(SROOT, H + "base", "BASE", NOW - 40 * HOUR, 0, (), 0),
                                      S(SROOT, "n", newer.guid, newer.creation, 0, (), 0)], base=False)])
    plan2 = plan_of(dest, source2)
    assert (ROOT, H + "base") not in candidates(plan2)
    assert "common_base" in protections(plan2, ROOT, H + "base")
    assert "common_base" in protections(plan2, ROOT, H + "1")


def test_vp_probe_two_shared_guids_hourly1_proposes_nothing():
    """Exact VP reproduction: source and destination both hold GUID1(old)+GUID2(new), hourly=1."""
    old = S(ROOT, H + "old", "GUID1", NOW - 30 * HOUR, 0, (), 0)
    new = S(ROOT, H + "new", "GUID2", NOW - 60, 0, (), 0)
    dest = inv(ROOT, [DI(ROOT, (old, new), False)])
    src = inv(SROOT, [DI(SROOT, (S(SROOT, H + "old", "GUID1", old.creation, 0, (), 0),
                                 S(SROOT, H + "new", "GUID2", new.creation, 0, (), 0)), False)])
    pol = policy(families=(FamilyRule("hourly", H, hourly=1),))
    plan = plan_of(dest, src, pol)
    assert plan.candidates == () and plan.status == R.NOTHING_TO_PLAN
    assert "common_base" in protections(plan, ROOT, H + "old")
    # source manifest absent: blocked, still zero candidates
    nosrc = inv(SROOT, src.datasets, expected=None)
    _blocked(plan_of(dest, nosrc, pol), "descendant_expectation_missing")


def test_destination_only_snapshots_are_still_disposed_positive_control():
    dest = inv(ROOT, [ds(ROOT, hourly_set(ROOT, [1, 2, 3, 4, 5]))])
    plan = plan_of(dest, mirror(dest))
    assert candidates(plan) == {(ROOT, H + "4"), (ROOT, H + "5")}


def test_every_common_guid_of_every_descendant_and_family_is_never_a_candidate():
    names = [ROOT, ROOT + "/child", ROOT + "/child/grand", ROOT + "/other"]
    shared_names = {}
    dsets = []
    for n in names:
        mine = (hourly_set(n, range(1, 9)) + [snap(n, f"{D}{d}", d * DAY + 60) for d in range(1, 9)]
                + [snap(n, "manual-" + str(i), (50 + i) * HOUR) for i in range(3)])
        shared_names[n] = {s.name for i, s in enumerate(mine) if i % 2 == 0}  # every other one is shared
        dsets.append(ds(n, mine))
    dest = inv(ROOT, dsets)
    src = mirror(dest, share=lambda s: s.name == BASE or s.name in shared_names[s.dataset])
    plan = plan_of(dest, src)
    assert plan.status == R.PLANNED
    src_guids = {n: {s.guid for d in src.datasets for s in d.snapshots if d.name == SROOT + n[len(ROOT):]} for n in names}
    for d in dest.datasets:
        for s in d.snapshots:
            if s.guid in src_guids[d.name]:
                assert (d.name, s.name) not in candidates(plan), (d.name, s.name)
                assert "common_base" in protections(plan, d.name, s.name) or (d.name, s.name) in {(k.dataset, k.name) for k in plan.kept}
    # destination-only family members outside every window remain disposable
    assert any(c.dataset == names[1] for c in plan.candidates)
    assert any(c.family == "daily" for c in plan.candidates)
    for c in plan.candidates:
        assert c.guid not in src_guids[c.dataset]


def test_common_guid_matching_ignores_unreported_creation():
    odd = S(ROOT, H + "odd", "SHARED", None, 0, (), 0)
    dest = inv(ROOT, [ds(ROOT, hourly_set(ROOT, [1, 2, 3, 4]) + [odd])])
    src = inv(SROOT, [ds(SROOT, [S(SROOT, H + "odd", "SHARED", None, 0, (), 0)], base=False)])
    plan = plan_of(dest, src)
    assert "common_base" in protections(plan, ROOT, H + "odd")
    assert (ROOT, H + "odd") not in candidates(plan)


def test_common_base_is_matched_by_guid_not_by_name():
    old = snap(ROOT, H + "base", 40 * HOUR, guid="BASE")
    dest = inv(ROOT, [ds(ROOT, hourly_set(ROOT, [1, 2, 3, 4]) + [old])])
    renamed = inv(SROOT, [ds(SROOT, [S(SROOT, "totally-different-name", "BASE", NOW - 40 * HOUR, 0, (), 0)], base=False)])
    assert "common_base" in protections(plan_of(dest, renamed), ROOT, H + "base")
    same_name_other_guid = inv(SROOT, [ds(SROOT, [S(SROOT, H + "base", "OTHER", NOW - 40 * HOUR, 0, (), 0)], base=False)])
    plan = plan_of(dest, same_name_other_guid)
    assert "no_common_base" in {r for p in plan.protected if p.dataset == ROOT for r in p.reasons}
    assert (ROOT, H + "base") not in candidates(plan)  # whole dataset protected: base unknown


def test_dataset_without_a_source_counterpart_is_protected_whole():
    dest = inv(ROOT, [ds(ROOT, hourly_set(ROOT, [1, 2, 3, 4, 5])), ds(ROOT + "/orphan", hourly_set(ROOT + "/orphan", [1, 2, 3, 4, 5]))])
    source = inv(SROOT, [ds(SROOT, [S(SROOT, s.name, s.guid, s.creation, 0, (), 0) for s in dest.datasets[0].snapshots if s.name == BASE], base=False)])
    plan = plan_of(dest, source)
    assert all(d == ROOT for d, _ in candidates(plan)) and candidates(plan)
    assert all("lineage_unknown" in p.reasons for p in plan.protected if p.dataset == ROOT + "/orphan")


@pytest.mark.parametrize("resumable", [True, None])
def test_incomplete_or_unknown_resumable_receive_protects_the_whole_dataset(resumable):
    dest = inv(ROOT, [ds(ROOT, hourly_set(ROOT, [1, 2, 3, 4, 5, 6]), resumable=resumable)])
    plan = plan_of(dest, mirror(dest))
    assert plan.candidates == ()
    want = "receive_resumable" if resumable else "receive_state_unknown"
    assert all(want in p.reasons for p in plan.protected)


def test_omitted_receive_state_is_unknown_keep_only_not_assumed_clean():
    assert DI.__dataclass_fields__["resumable"].default is None
    snaps = tuple(hourly_set(ROOT, [1, 2, 3, 4, 5, 6]))
    omitted = inv(ROOT, [DI(ROOT, snaps + (S(ROOT, BASE, "BG", NOW - 60, 0, (), 0),))])  # resumable omitted
    src = inv(SROOT, [DI(SROOT, (S(SROOT, BASE, "BG", NOW - 60, 0, (), 0),), False)])
    plan = plan_of(omitted, src)
    assert plan.candidates == () and plan.status == R.NOTHING_TO_PLAN
    assert plan.protected and all("receive_state_unknown" in p.reasons for p in plan.protected)
    # positive control: the SAME data with receive state explicitly known-clean disposes of the old ones
    known = inv(ROOT, [DI(ROOT, omitted.datasets[0].snapshots, False)])
    assert candidates(plan_of(known, src)) == {(ROOT, H + "4"), (ROOT, H + "5"), (ROOT, H + "6")}


_BAD_SNAP_NAMES = ["a,b", "a@b", "a/b", "a%b", "", " a", "a b", "a\n", "@a", "a,", "-a", None, 7]


@pytest.mark.parametrize("side", ["dest", "src"])
@pytest.mark.parametrize("name", _BAD_SNAP_NAMES, ids=repr)
def test_ambiguous_snapshot_names_block_with_no_candidates(side, name):
    dest, src = _good()
    assert plan_of(dest, src).status == R.PLANNED  # control
    root = ROOT if side == "dest" else SROOT
    base = dest if side == "dest" else src
    bad = DI(root, tuple(base.datasets[0].snapshots) + (S(root, name, "G-bad", NOW - 900 * HOUR, 0, (), 0),), False)
    changed = inv(root, [bad])
    plan = plan_of(changed, src) if side == "dest" else plan_of(dest, changed)
    _blocked(plan, "snapshot_name_invalid")


@pytest.mark.parametrize("side", ["dest", "src"])
def test_duplicate_snapshot_identity_blocks(side):
    dest, src = _good()
    root = ROOT if side == "dest" else SROOT
    base = dest if side == "dest" else src
    first = base.datasets[0].snapshots[0]
    dup = DI(root, tuple(base.datasets[0].snapshots) + (S(root, first.name, "G-other", first.creation, 0, (), 0),), False)
    changed = inv(root, [dup])
    plan = plan_of(changed, src) if side == "dest" else plan_of(dest, changed)
    _blocked(plan, "snapshot_name_duplicate")


def test_family_prefix_cannot_be_a_multi_snapshot_selector():
    for bad in ("a,b", "a%", "x@y"):
        with pytest.raises(ValueError):
            RetentionPolicy(families=(FamilyRule("a", bad, hourly=1),))


def test_at_least_one_recent_restorable_version_survives_when_everything_is_old():
    snaps = hourly_set(ROOT, [100, 101, 102, 103])  # all far outside the 3-hour window
    dest = inv(ROOT, [ds(ROOT, snaps)])
    plan = plan_of(dest, mirror(dest))
    assert (ROOT, snaps[0].name) not in candidates(plan)
    assert "recent_restorable" in protections(plan, ROOT, snaps[0].name)
    assert len(candidates(plan)) == 3
    plan2 = plan_of(dest, mirror(dest), policy(min_restorable=2))
    assert len(candidates(plan2)) == 2


def test_unknown_family_snapshots_do_not_count_as_the_restorable_version():
    snaps = hourly_set(ROOT, [100, 101]) + [snap(ROOT, "manual", 1)]
    dest = inv(ROOT, [ds(ROOT, snaps)])
    plan = plan_of(dest, mirror(dest))
    assert (ROOT, H + "100") not in candidates(plan)  # newest KNOWN-family snapshot kept
    assert (ROOT, H + "101") in candidates(plan)


def test_min_restorable_below_one_is_rejected():
    with pytest.raises(ValueError):
        policy(min_restorable=0)


# ---- fail closed ---------------------------------------------------------

def _blocked(plan, reason):
    assert plan.status == R.BLOCKED, plan.status
    assert plan.candidates == ()
    assert reason in {b.reason for b in plan.blockers}, plan.blockers


def _good():
    dest = inv(ROOT, [ds(ROOT, hourly_set(ROOT, [1, 2, 3, 4, 5]))])
    return dest, mirror(dest)


def test_good_baseline_plans_candidates():
    dest, src = _good()
    assert plan_of(dest, src).status == R.PLANNED


def test_missing_destination_inventory_blocks():
    _, src = _good()
    _blocked(plan_of(None, src), "destination_inventory_missing")


def test_missing_source_inventory_blocks():
    dest, _ = _good()
    _blocked(plan_of(dest, None), "source_inventory_missing")


@pytest.mark.parametrize("which", ["dest", "src"])
def test_stale_inventory_blocks_at_the_exact_boundary(which):
    dest, src = _good()
    limit = int(policy().max_inventory_age.total_seconds())
    ok = {"dest": (inv(ROOT, dest.datasets, NOW - limit), src), "src": (dest, inv(SROOT, src.datasets, NOW - limit))}[which]
    assert plan_of(*ok).status == R.PLANNED
    bad = {"dest": (inv(ROOT, dest.datasets, NOW - limit - 1), src), "src": (dest, inv(SROOT, src.datasets, NOW - limit - 1))}[which]
    _blocked(plan_of(*bad), f"{'destination' if which == 'dest' else 'source'}_inventory_stale")


@pytest.mark.parametrize("which", ["dest", "src"])
def test_future_stamped_or_missing_capture_time_blocks(which):
    dest, src = _good()
    for captured in (NOW + 1, None):
        d = inv(ROOT, dest.datasets, captured) if which == "dest" else dest
        s = inv(SROOT, src.datasets, captured) if which == "src" else src
        plan = plan_of(d, s)
        assert plan.status == R.BLOCKED and plan.candidates == ()


@pytest.mark.parametrize("which", ["dest", "src"])
def test_incomplete_enumeration_blocks(which):
    dest, src = _good()
    d = inv(ROOT, dest.datasets, complete=False) if which == "dest" else dest
    s = inv(SROOT, src.datasets, complete=False) if which == "src" else src
    plan = plan_of(d, s)
    assert plan.status == R.BLOCKED
    assert plan.candidates == ()


def test_unenumerated_descendant_blocks():
    dest = inv(ROOT, [ds(ROOT, hourly_set(ROOT, [1, 2, 3, 4, 5]))], expected=frozenset({ROOT, ROOT + "/child"}))
    _blocked(plan_of(dest, mirror(dest)), "descendant_not_enumerated")


def test_descendant_expectation_absent_blocks_rather_than_assuming_none():
    dest = inv(ROOT, [ds(ROOT, hourly_set(ROOT, [1, 2, 3, 4, 5]))], expected=None)
    _blocked(plan_of(dest, mirror(dest)), "descendant_expectation_missing")


def test_source_descendant_expectation_absent_blocks():
    dest, src = _good()
    nosrc = Inventory(SROOT, src.datasets, NOW, True, None)
    plan = plan_of(dest, nosrc)
    _blocked(plan, "descendant_expectation_missing")
    assert ("descendant_expectation_missing", "source") in {(b.reason, b.subject) for b in plan.blockers}


def _bad_manifests(root):
    return {
        "empty": frozenset(),
        "string": root,
        "list": [root],
        "non_str_member": frozenset({root, 7}),
        "root_missing": frozenset({root + "/x"}),
        "out_of_scope_member": frozenset({root, "tank/elsewhere"}),
        "lookalike_member": frozenset({root, root + "-sibling"}),
    }


@pytest.mark.parametrize("which", ["dest", "src"])
@pytest.mark.parametrize("kind", sorted(_bad_manifests("x")))
def test_malformed_manifest_on_either_side_blocks(which, kind):
    dest, src = _good()
    root = ROOT if which == "dest" else SROOT
    bad = _bad_manifests(root)[kind]
    if which == "src":
        src = Inventory(SROOT, src.datasets, NOW, True, bad)
    else:
        dest = Inventory(ROOT, dest.datasets, NOW, True, bad)
    plan = plan_of(dest, src)
    assert plan.status == R.BLOCKED and plan.candidates == ()
    assert ("descendant_expectation_invalid", "destination" if which == "dest" else "source") in {(b.reason, b.subject) for b in plan.blockers}


@pytest.mark.parametrize("which", ["dest", "src"])
def test_stale_or_partial_manifest_blocks_both_directions(which):
    dest, src = _good()
    root = ROOT if which == "dest" else SROOT
    base = dest if which == "dest" else src
    # manifest names a descendant that was not enumerated (partial enumeration)
    more = Inventory(root, base.datasets, NOW, True, frozenset({root, root + "/gone"}))
    # manifest lacks a dataset that WAS enumerated (stale manifest)
    extra = Inventory(root, tuple(base.datasets) + (ds(root + "/new", [], base=False),), NOW, True, frozenset({root}))
    for case, reason in ((more, "descendant_not_enumerated"), (extra, "dataset_not_expected")):
        d, s = (case, src) if which == "dest" else (dest, case)
        plan = plan_of(d, s)
        _blocked(plan, reason)


def test_dataset_outside_the_root_blocks_and_is_never_planned():
    outside = "tank/other/x"
    dest = inv(ROOT, [ds(ROOT, hourly_set(ROOT, [1, 2, 3, 4, 5])), ds(outside, hourly_set(outside, [1, 2, 3, 4, 5]))],
               expected=frozenset({ROOT, outside}))
    plan = plan_of(dest, mirror(dest))
    _blocked(plan, "dataset_out_of_scope")
    assert all(d != outside for d, _ in candidates(plan))


@pytest.mark.parametrize("bad", ["tank/dest/task-sibling", "tank/dest/tas", "tank/dest/task/../x", "tank/dest/task;rm", "/tank/dest/task/x"])
def test_prefix_lookalike_and_malformed_dataset_names_block(bad):
    dest = inv(ROOT, [ds(ROOT, hourly_set(ROOT, [1, 2, 3, 4, 5])), ds(bad, [])], expected=frozenset({ROOT, bad}))
    _blocked(plan_of(dest, mirror(dest)), "dataset_out_of_scope")


def test_snapshot_listed_under_the_wrong_dataset_blocks():
    stray = S(ROOT + "/other", H + "1", "g", NOW - 60, 0, (), 0)
    dest = inv(ROOT, [ds(ROOT, [stray])])
    _blocked(plan_of(dest, mirror(dest)), "snapshot_dataset_mismatch")


def test_enumeration_is_bounded_by_dataset_count():
    pol = policy(max_datasets=2)
    names = [ROOT, ROOT + "/a", ROOT + "/b"]
    dest = inv(ROOT, [ds(n, hourly_set(n, [1, 2, 3, 4, 5])) for n in names], expected=frozenset(names))
    _blocked(plan_of(dest, mirror(dest), pol), "enumeration_bound_exceeded")


def test_enumeration_is_bounded_by_snapshot_count():
    pol = policy(max_snapshots=6)
    dest = inv(ROOT, [ds(ROOT, hourly_set(ROOT, range(1, 7)))], expected=frozenset({ROOT}))
    _blocked(plan_of(dest, mirror(dest), pol), "enumeration_bound_exceeded")
    ok = inv(ROOT, [ds(ROOT, hourly_set(ROOT, range(1, 6)))], expected=frozenset({ROOT}))
    assert plan_of(ok, mirror(ok), pol).status == R.PLANNED


def test_bounded_enumeration_never_consumes_an_unbounded_stream():
    pol = policy(max_snapshots=10, max_datasets=3)
    pulled = []

    def endless():
        for i in itertools.count():
            pulled.append(i)
            yield S(ROOT, f"{H}{i}", f"g{i}", NOW - 60 - i, 0, (), 0)

    dest = inv(ROOT, [DI(ROOT, endless(), False)], expected=frozenset({ROOT}))
    plan = plan_of(dest, None, pol)
    assert plan.status == R.BLOCKED
    assert len(pulled) <= pol.max_snapshots + 1

    pulled.clear()

    def endless_datasets():
        for i in itertools.count():
            pulled.append(i)
            yield DI(f"{ROOT}/d{i}", (), False)

    dest2 = Inventory(ROOT, endless_datasets(), NOW, True, frozenset({ROOT}))
    assert plan_of(dest2, None, pol).status == R.BLOCKED
    assert len(pulled) <= pol.max_datasets + 1


def test_blocked_plan_has_no_candidates_for_any_blocker_even_with_obvious_victims():
    dest, src = _good()
    for plan in (plan_of(None, src), plan_of(dest, None), plan_of(inv(ROOT, dest.datasets, complete=False), src)):
        assert plan.status == R.BLOCKED and plan.candidates == ()


# ---- maintenance status vs transfer success ------------------------------

def test_maintenance_status_vocabulary_is_disjoint_from_run_states():
    vocab = {R.PLANNED, R.BLOCKED, R.NOTHING_TO_PLAN}
    assert len(vocab) == 3
    assert vocab.isdisjoint({s.value for s in RunState})
    dest, src = _good()
    assert plan_of(dest, src).status in vocab
    assert plan_of(None, src).status in vocab
    assert plan_of(inv(ROOT, [ds(ROOT, hourly_set(ROOT, [1]))]), None).status in vocab


def test_plan_carries_no_transfer_success_signal_and_nothing_to_plan_is_distinct():
    dest = inv(ROOT, [ds(ROOT, hourly_set(ROOT, [1, 2]))], expected=frozenset({ROOT}))
    plan = plan_of(dest, mirror(dest))
    assert plan.status == R.NOTHING_TO_PLAN
    d = plan.to_dict()
    assert d["transfer_success"] == "not_applicable"
    assert d["execution_enabled"] is False
    assert not any(k in d for k in ("success", "last_success", "run_state", "freshness"))


# ---- reclaim honesty -----------------------------------------------------

def test_shared_blocks_are_never_summed_into_a_guaranteed_reclaim():
    snaps = hourly_set(ROOT, (1, 2, 3, 4, 5, 6), used=1000)
    dest = inv(ROOT, [ds(ROOT, snaps)], expected=frozenset({ROOT}))
    plan = plan_of(dest, mirror(dest))
    assert len(plan.candidates) == 3
    d = plan.to_dict()
    assert d["reclaim"]["guaranteed_bytes"] is None
    assert d["reclaim"]["basis"] == "unknown_shared_blocks"
    assert all(c["advisory_unique_bytes"] == 1000 for c in d["candidates"])
    # no number anywhere in the plan is the naive sum of the candidates' figures
    def numbers(x):
        if isinstance(x, bool):
            return
        if isinstance(x, (int, float)):
            yield x
        elif isinstance(x, dict):
            for v in x.values():
                yield from numbers(v)
        elif isinstance(x, list):
            for v in x:
                yield from numbers(v)
    assert 3000 not in set(numbers(d))


def test_missing_used_property_is_unknown_not_zero():
    s = [S(ROOT, f"{H}{a}", f"g{a}", NOW - a * HOUR - 60, 0, (), None) for a in range(1, 6)]
    dest = inv(ROOT, [ds(ROOT, s)], expected=frozenset({ROOT}))
    d = plan_of(dest, mirror(dest)).to_dict()
    assert all(c["advisory_unique_bytes"] is None for c in d["candidates"])


# ---- deterministic, hashable plan ----------------------------------------

def _rich():
    names = [ROOT, ROOT + "/a", ROOT + "/b"]
    dest = inv(ROOT, [ds(n, hourly_set(n, range(1, 9)) + [snap(n, "manual", 500 * HOUR)]) for n in names], expected=frozenset(names))
    return dest, mirror(dest)


def test_plan_is_identical_regardless_of_input_ordering():
    dest, src = _rich()
    base = plan_of(dest, src)
    rng = random.Random(7)
    for _ in range(10):
        dsets = list(dest.datasets)
        rng.shuffle(dsets)
        shuffled = inv(ROOT, [DI(d.name, tuple(rng.sample(d.snapshots, len(d.snapshots))), d.resumable) for d in dsets], expected=dest.expected_datasets)
        assert plan_of(shuffled, src).digest == base.digest
        assert plan_of(shuffled, src).to_dict() == base.to_dict()


def test_digest_is_sha256_of_canonical_json_and_verifiable():
    dest, src = _rich()
    plan = plan_of(dest, src)
    body = plan.to_dict()
    digest = body.pop("digest")
    canon = json.dumps(body, sort_keys=True, separators=(",", ":")).encode()
    assert digest == hashlib.sha256(canon).hexdigest() == plan.digest
    assert plan.verify()
    assert R.verify_plan_dict(plan.to_dict())
    tampered = plan.to_dict()
    tampered["candidates"] = tampered["candidates"][:-1]
    assert not R.verify_plan_dict(tampered)


def test_digest_binds_policy_inputs_and_now():
    dest, src = _rich()
    base = plan_of(dest, src)
    assert plan_of(dest, src, policy(min_restorable=2)).digest != base.digest
    assert plan_of(dest, src, policy(families=(FamilyRule("hourly", H, hourly=4),))).digest != base.digest
    # policy fields that change no verdict still change the digest
    assert plan_of(dest, src, policy(max_snapshots=999)).digest != base.digest
    assert plan_of(dest, src, policy(max_inventory_age=timedelta(hours=2))).digest != base.digest
    assert plan_of(dest, src, now=NOW + 1).digest != base.digest
    # inventory facts that change no verdict (capture time, advisory used) still change the digest
    assert plan_of(inv(ROOT, dest.datasets, NOW - 5, expected=dest.expected_datasets), src).digest != base.digest
    bumped = [DI(d.name, tuple(S(s.dataset, s.name, s.guid, s.creation, s.holds, s.clones, 7) if s.name == "manual" else s for s in d.snapshots), d.resumable) for d in dest.datasets]
    assert plan_of(inv(ROOT, bumped, expected=dest.expected_datasets), src).digest != base.digest
    changed = inv(ROOT, [ds(d.name, d.snapshots[:-1] if d.name == ROOT else d.snapshots) for d in dest.datasets], expected=dest.expected_datasets)
    assert plan_of(changed, src).digest != base.digest


def test_candidates_are_sorted_and_reasons_are_sorted():
    dest, src = _rich()
    plan = plan_of(dest, src)
    keys = [(c.dataset, c.creation, c.name) for c in plan.candidates]
    assert keys == sorted(keys) and keys
    for p in plan.protected:
        assert list(p.reasons) == sorted(p.reasons) and p.reasons


def test_every_snapshot_is_either_candidate_or_protected_never_lost():
    dest, src = _rich()
    plan = plan_of(dest, src)
    all_ids = {(s.dataset, s.name) for d in dest.datasets for s in d.snapshots}
    cand = candidates(plan)
    prot = {(p.dataset, p.name) for p in plan.protected} | {(k.dataset, k.name) for k in plan.kept}
    assert cand | prot == all_ids and cand.isdisjoint(prot)


# ---- no destructive path -------------------------------------------------

def test_planning_cannot_reach_any_process_or_destructive_primitive(monkeypatch):
    def boom(*a, **k):
        raise AssertionError("dry-run planner reached a process primitive")

    import asyncio
    for target, attr in [(asyncio, "create_subprocess_exec"), (asyncio, "create_subprocess_shell"),
                         (subprocess, "run"), (subprocess, "Popen"), (subprocess, "check_output"),
                         (os, "system"), (os, "execvp"), (os, "remove"), (os, "unlink")]:
        monkeypatch.setattr(target, attr, boom)
    dest, src = _rich()
    assert plan_of(dest, src).status == R.PLANNED
    assert plan_of(None, src).status == R.BLOCKED


def test_module_exposes_no_executor_and_plans_are_never_enabled():
    public = [n for n in dir(R) if not n.startswith("_")]
    forbidden = ("destroy", "execute", "apply", "prune", "delete", "run_", "enable")
    assert not [n for n in public if any(f in n.lower() for f in forbidden)], public
    assert not hasattr(R, "subprocess") and not hasattr(R, "asyncio") and not hasattr(R, "os")
    dest, src = _rich()
    for pol in (policy(), R.DEFAULT_POLICY, R.legacy_hourly_policy(24)):
        assert plan_of(dest, src, pol).to_dict()["execution_enabled"] is False
    assert not hasattr(RetentionPolicy, "enabled") and "enabled" not in RetentionPolicy.__dataclass_fields__


def test_plan_and_policy_objects_are_immutable():
    dest, src = _rich()
    plan = plan_of(dest, src)
    with pytest.raises(Exception):
        plan.status = "x"
    with pytest.raises(Exception):
        policy().min_restorable = 9
    with pytest.raises(Exception):
        plan.candidates[0].name = "x"


def test_runner_prune_is_untouched_and_not_wired_to_the_planner():
    from pullbackup.services import runner
    assert not hasattr(runner, "retention")
    import inspect
    assert "plan_retention" not in inspect.getsource(runner) and "services.retention" not in inspect.getsource(runner)


# ---- policy validation ---------------------------------------------------

@pytest.mark.parametrize("fams", [
    (FamilyRule("a", H, hourly=1), FamilyRule("a", D, daily=1)),   # duplicate name
    (FamilyRule("a", H, hourly=1), FamilyRule("b", H, daily=1)),   # duplicate prefix
    (FamilyRule("a", "", hourly=1),),                                # empty prefix matches everything
    (FamilyRule("a", H, hourly=0, daily=0, weekly=0),),              # keeps nothing
    (FamilyRule("a", H, hourly=-1),),
    (FamilyRule("a", "has@at", hourly=1),),
    (FamilyRule("a", "has/slash", hourly=1),),
])
def test_invalid_policies_are_rejected(fams):
    with pytest.raises(ValueError):
        RetentionPolicy(families=fams)


@pytest.mark.parametrize("kw", [{"max_datasets": 0}, {"max_snapshots": 0}, {"min_restorable": 0}])
def test_invalid_bounds_are_rejected(kw):
    with pytest.raises(ValueError):
        policy(**kw)


def test_legacy_hourly_policy_models_exactly_the_old_family():
    pol = R.legacy_hourly_policy(24)
    assert [(f.prefix, f.hourly, f.daily, f.weekly) for f in pol.families] == [(H, 24, 0, 0)]
    with pytest.raises(ValueError):
        R.legacy_hourly_policy(0)


# ---- global (cross-path) GUID protection ---------------------------------
# D-crosspath: "every GUID present on both supplied inventories" is global, not per
# relative path. A snapshot moved/renamed on the source keeps its GUID elsewhere.

def _crosspath_pair(extra_dest=(), extra_src=None, old_age=40 * HOUR):
    child = ROOT + "/child"
    old = snap(child, H + "old", old_age, guid="GUID1")
    new = snap(child, H + "new", 30 * HOUR, guid="GUID2")
    dest = inv(ROOT, [ds(ROOT, hourly_set(ROOT, [1, 2, 3, 4, 5])),
                      ds(child, hourly_set(child, [1, 2, 3, 4]) + [old, new] + list(extra_dest))])
    base = lambda p: S(p, BASE, "BASEGUID-" + p[len(SROOT):], NOW - 60, 0, (), 0)
    src_ds = [ds(SROOT, [base(SROOT)], base=False),
              ds(SROOT + "/child", [base(SROOT + "/child"), S(SROOT + "/child", H + "new", "GUID2", new.creation, 0, (), 0)], base=False),
              ds(SROOT + "/renamed", [S(SROOT + "/renamed", H + "old", "GUID1", old.creation, 0, (), 0)] + list(extra_src or ()), base=False)]
    return dest, inv(SROOT, src_ds), child


def test_crosspath_guid_after_source_rename_is_protected():
    dest, src, child = _crosspath_pair()
    plan = plan_of(dest, src)
    assert plan.status == R.PLANNED
    assert (child, H + "old") not in candidates(plan)
    assert "shared_guid" in protections(plan, child, H + "old")
    assert "common_base" in protections(plan, child, H + "new")


def test_crosspath_protection_does_not_supply_a_counterpart_base():
    child = ROOT + "/child"
    dest = inv(ROOT, [ds(ROOT, hourly_set(ROOT, [1, 2, 3, 4, 5])),
                      ds(child, hourly_set(child, [1, 2, 3, 4, 5]) + [snap(child, H + "old", 40 * HOUR, guid="GUID1")])])
    base = S(SROOT, BASE, "BASEGUID-", NOW - 60, 0, (), 0)
    # GUID1 exists only under an unrelated source path; the counterpart has no common GUID
    src = inv(SROOT, [ds(SROOT, [base], base=False),
                      ds(SROOT + "/child", [S(SROOT + "/child", "x", "OTHER", NOW, 0, (), 0)], base=False),
                      ds(SROOT + "/elsewhere", [S(SROOT + "/elsewhere", "y", "GUID1", NOW, 0, (), 0)], base=False)])
    plan = plan_of(dest, src)
    assert plan.status == R.PLANNED
    assert not any(d == child for d, _ in candidates(plan))
    for p in plan.protected:
        if p.dataset == child:
            assert "no_common_base" in p.reasons


def test_crosspath_does_not_make_a_missing_counterpart_disposable():
    orphan = ROOT + "/orphan"
    dest = inv(ROOT, [ds(ROOT, hourly_set(ROOT, [1, 2, 3, 4, 5])),
                      ds(orphan, hourly_set(orphan, [1, 2, 3, 4, 5]) + [snap(orphan, H + "old", 40 * HOUR, guid="G9")])])
    src = inv(SROOT, [ds(SROOT, [S(SROOT, BASE, "BASEGUID-", NOW - 60, 0, (), 0),
                                 S(SROOT, "m", "G9", NOW, 0, (), 0)], base=False)])
    plan = plan_of(dest, src)
    assert not any(d == orphan for d, _ in candidates(plan))
    assert all("lineage_unknown" in p.reasons for p in plan.protected if p.dataset == orphan)


@pytest.mark.parametrize("src_path", ["", "/child/deep", "/sibling", "/sibling/cousin", "/a/b/c/d"])
def test_crosspath_guid_at_any_source_path_protects_every_destination_family(src_path):
    child = ROOT + "/child"
    mine = hourly_set(child, range(1, 9)) + [snap(child, f"{D}{d}", d * DAY + 60) for d in range(1, 9)] \
        + [snap(child, "manual-" + str(i), (50 + i) * HOUR) for i in range(3)]
    dest = inv(ROOT, [ds(ROOT, hourly_set(ROOT, [1, 2, 3, 4, 5])), ds(child, mine)])
    # the counterpart shares ONLY the base; every other child snapshot is shared at a different path
    src_snaps = [S(SROOT + src_path, s.name, s.guid, s.creation, 0, (), 0) for s in mine]
    paths = {SROOT: [S(SROOT, BASE, "BASEGUID-", NOW - 60, 0, (), 0)],
             SROOT + "/child": [S(SROOT + "/child", BASE, "BASEGUID-/child", NOW - 60, 0, (), 0)]}
    paths.setdefault(SROOT + src_path, [])
    paths[SROOT + src_path] = paths[SROOT + src_path] + src_snaps
    plan = plan_of(dest, inv(SROOT, [ds(p, v, base=False) for p, v in paths.items()]))
    shared = {s.guid for s in mine}
    assert all(c.guid not in shared for c in plan.candidates)
    for s in mine:
        assert (child, s.name) not in candidates(plan)


def test_crosspath_and_samepath_common_both_protect_and_unmatched_stay_candidates():
    extra = snap(ROOT + "/child", H + "unmatched", 45 * HOUR, guid="UNMATCHED")
    dest, src, child = _crosspath_pair(extra_dest=[extra])
    plan = plan_of(dest, src)
    assert (child, H + "unmatched") in candidates(plan)  # destination-only positive control
    assert (child, H + "old") not in candidates(plan) and (child, H + "new") not in candidates(plan)


def test_crosspath_plan_is_order_independent_and_digest_stable():
    dest, src, _ = _crosspath_pair()
    base = plan_of(dest, src)
    rng = random.Random(7)
    for _ in range(5):
        d2 = Inventory(dest.root, tuple(DI(d.name, tuple(rng.sample(d.snapshots, len(d.snapshots))), d.resumable)
                                        for d in rng.sample(dest.datasets, len(dest.datasets))),
                       dest.captured_at, dest.complete, dest.expected_datasets)
        s2 = Inventory(src.root, tuple(DI(d.name, tuple(rng.sample(d.snapshots, len(d.snapshots))), d.resumable)
                                       for d in rng.sample(src.datasets, len(src.datasets))),
                       src.captured_at, src.complete, src.expected_datasets)
        p2 = plan_of(d2, s2)
        assert p2.candidates == base.candidates and p2.protected == base.protected
        assert p2.digest == base.digest and p2.inventories == base.inventories


_MIXED = {1: "a", "b": "c"}
class _UnhashableStr(str):
    __hash__ = None


class _AlteredHashStr(str):
    def __hash__(self):
        return 0


_BAD_EXTRA = [_MIXED, {"nested": {1: "a", "b": "c"}}, {(1, 2): "a"},
              _UnhashableStr("GZ"), _AlteredHashStr("GUID1"), _AlteredHashStr("GZ")]


@pytest.mark.parametrize("bad", [None, "", 7, ["G"], ("G",), {"G"}, b"G"] + _BAD_EXTRA)
def test_malformed_source_guid_blocks_structured(bad):
    dest, src, _ = _crosspath_pair()
    sd = list(src.datasets)
    sd[2] = DI(sd[2].name, sd[2].snapshots + (S(sd[2].name, "bad", bad, NOW, 0, (), 0),), sd[2].resumable)
    plan = plan_of(dest, Inventory(src.root, tuple(sd), src.captured_at, src.complete, frozenset(d.name for d in sd)))
    _blocked(plan, "source_guid_invalid")
    assert plan.verify()


@pytest.mark.parametrize("bad", ["", 7, ["G"], {"G"}, b"G"] + _BAD_EXTRA)
def test_malformed_destination_guid_blocks_structured(bad):
    dest, src, child = _crosspath_pair()
    dd = list(dest.datasets)
    dd[1] = DI(dd[1].name, dd[1].snapshots + (S(child, H + "bad", bad, NOW - 40 * HOUR, 0, (), 0),), dd[1].resumable)
    plan = plan_of(Inventory(dest.root, tuple(dd), dest.captured_at, dest.complete, dest.expected_datasets), src)
    _blocked(plan, "destination_guid_invalid")
    assert plan.verify()
