"""
`drift-check upgrade <pkg> --find-safe`: the newest version you can move to without breaking
the calls in your code.

Checking every release would mean one sandbox per release, so only the newest patch of each
minor line is checked (1.24.4, 1.25.2, 1.26.4, 2.0.2, ...), and a binary search assumes that
once a release breaks your calls, later ones do too (removals are rarely undone). That needs
about log2(number of minor lines) sandboxes: 3-5 for most packages.
"""
from dataclasses import dataclass, field
from typing import Callable, Dict, List, Optional

from packaging.version import InvalidVersion, Version

from drift_check.models import Finding


@dataclass
class VersionResult:
    version: str
    breaking: Optional[bool]          # None: could not be checked (setup error)
    errors: int = 0
    warnings: int = 0
    note: str = ""
    findings: List[Finding] = field(default_factory=list)


def upgrade_candidates(releases: Dict[str, list], installed: str, target: str) -> List[str]:
    """
    Stable, non-yanked releases newer than `installed` and up to `target`, newest patch of each
    minor line, oldest first. `target` itself is always the last one.
    """
    try:
        low, high = Version(installed), Version(target)
    except InvalidVersion:
        return [target]
    best: Dict[tuple, tuple] = {}
    for version, files in releases.items():
        try:
            v = Version(version)
        except InvalidVersion:
            continue
        if v.is_prerelease or v.is_devrelease or not (low < v <= high):
            continue
        if files is not None and (not files or all(f.get("yanked") for f in files)):
            continue
        line = (v.major, v.minor)
        if line not in best or v > best[line][0]:
            best[line] = (v, version)
    picked = sorted(best.values())
    versions = [s for _, s in picked]
    # The requested target is checked exactly as asked, even if it is not the newest patch
    versions = [s for s in versions if Version(s) < high]
    versions.append(target)
    return versions


def newest_safe(candidates: List[str], check: Callable[[str], VersionResult],
                log: Optional[Callable[[VersionResult], None]] = None):
    """
    Binary search for the newest candidate with no breaking findings.
    Returns (newest safe version or None, first breaking version or None, results in check order).
    A version that could not be checked counts as breaking (the search stays on the safe side).
    """
    results: List[VersionResult] = []

    def run(i: int) -> bool:
        r = check(candidates[i])
        results.append(r)
        if log:
            log(r)
        return r.breaking is not False

    if not candidates:
        return None, None, results
    if not run(len(candidates) - 1):
        return candidates[-1], None, results      # the newest is fine: nothing to search

    lo, hi = -1, len(candidates) - 1              # lo: newest known safe (-1 = installed), hi: breaks
    while hi - lo > 1:
        mid = (lo + hi) // 2
        if run(mid):
            hi = mid
        else:
            lo = mid
    return (candidates[lo] if lo >= 0 else None), candidates[hi], results
