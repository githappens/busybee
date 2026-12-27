"""What a trial's job intervals say about sharing. Pure: no processes, no clock.

A build is {"submitted", "admitted", "exited", "jobs": [(start, end), ...]} in
seconds on one clock. Every job of a build is independent, so from admission
until its last job starts a build always has ready work: any time in that span
without a running job is contention or startup, never a dependency.
"""


def in_flight(jobs):
    """[(time, count)] steps of how many of `jobs` run at once."""
    edges = sorted([(s, 1) for s, _ in jobs] + [(e, -1) for _, e in jobs])
    steps, count = [], 0
    for at, change in edges:
        count += change
        if steps and steps[-1][0] == at:
            steps[-1] = (at, count)
        else:
            steps.append((at, count))
    return steps


def mean_in_flight(jobs, begin, end):
    return sum(max(0.0, min(e, end) - max(s, begin)) for s, e in jobs) / (end - begin)


def zero_progress(build):
    """Intervals with ready work and nothing running, longest first."""
    until, at, gaps = max(s for s, _ in build["jobs"]), build["admitted"], []
    for start, end in sorted(build["jobs"]):
        if start > at:
            gaps.append(start - at)
        at = max(at, end)
        if start >= until:
            break
    return sorted(gaps, reverse=True)


def completion_gap(build):
    """The longest wait for the next finished job while the build had ready work."""
    until = max(s for s, _ in build["jobs"])
    ends = [build["admitted"]] + sorted(e for _, e in build["jobs"] if e <= until) + [until]
    return max(b - a for a, b in zip(ends, ends[1:]))


def overlap(builds):
    """The span in which every build is admitted and still has jobs to start,
    whether or not each is making progress; None when there is none."""
    begin = max(b["admitted"] for b in builds)
    end = min(max(s for s, _ in b["jobs"]) for b in builds)
    return (begin, end) if end > begin else None


def shares(builds, begin, end):
    """Each build's part of all job time in the span."""
    means = [mean_in_flight(b["jobs"], begin, end) for b in builds]
    total = sum(means)
    return [m / total if total else 0.0 for m in means]


def trial(builds, pool, startup=2.0):
    """The metrics of one trial; `builds` maps labels to builds."""
    names, all_builds = list(builds), list(builds.values())
    begin = min(b["submitted"] for b in all_builds)
    jobs = [j for b in all_builds for j in b["jobs"]]
    finish = max(e for _, e in jobs)
    steps = in_flight(jobs)
    out = {"batch_s": finish - begin, "jobs_per_s": len(jobs) / (finish - begin), "peak_running": max(n for _, n in steps),
           "over_pool_s": sum(b - a for (a, n), (b, _) in zip(steps, steps[1:]) if n > pool), "builds": {}}
    span = overlap(all_builds) if len(all_builds) > 1 else None
    if span:
        cut = min(span[0] + startup, span[1])
        out["overlap_s"] = span[1] - span[0]
        out["share_startup"] = dict(zip(names, shares(all_builds, span[0], cut)))
        if span[1] > cut:
            out["share_sustained"] = dict(zip(names, shares(all_builds, cut, span[1])))
    for name, b in builds.items():
        gaps, stalls = zero_progress(b), zero_progress({**b, "admitted": min(s for s, _ in b["jobs"])})
        durations = sorted(e - s for s, e in b["jobs"])
        last = max(e for _, e in b["jobs"])
        # A build runs one job on its implicit slot; the others hold a token each.
        tokens = sum(max(0, n - 1) * (t1 - t0) for (t0, n), (t1, _) in zip(in_flight(b["jobs"]), in_flight(b["jobs"])[1:]))
        out["builds"][name] = {
            "queue_s": b["admitted"] - b["submitted"], "first_job_s": min(s for s, _ in b["jobs"]) - b["admitted"],
            "elapsed_s": last - b["submitted"], "after_admission_s": last - b["admitted"],
            "exit_lag_s": b["exited"] - last, "zero_progress_s": sum(gaps), "longest_zero_progress_s": gaps[0] if gaps else 0.0,
            "longest_stall_s": max(stalls, default=0.0),
            "longest_completion_gap_s": completion_gap(b), "median_job_s": durations[len(durations) // 2],
            "token_seconds": tokens, "implicit_seconds": sum(e - s for s, e in b["jobs"]) - tokens}
    return out


def guest_trial(builds, pool, vcpus, static=False):
    """Sweep simultaneous changes together. Only a running jobserver build
    can account for an implicit job. Static jobs use their grant instead."""
    out = trial(builds, pool)
    begin = min(b["submitted"] for b in builds.values())
    jobs = [job for b in builds.values() for job in b["jobs"]]
    out["mean_running"] = mean_in_flight(jobs, begin, begin + out["batch_s"])
    if "check" in builds:
        out["check_s"] = max(e for _, e in builds["check"]["jobs"]) - builds["short"]["submitted"]
    out["guest_peaks"] = {}
    changes = {}
    for name, b in builds.items():
        steps = in_flight(b["jobs"])
        guest = name in ("g1", "g2")
        if guest:
            out["guest_peaks"][name] = max(n for _, n in steps)
        implicit = not (guest and static)
        if not implicit:
            metrics = out["builds"][name]
            metrics["token_seconds"] += metrics["implicit_seconds"]
            metrics["implicit_seconds"] = 0
        previous = 0
        for at, n in steps:
            demand = max(0, n - implicit)
            changes[at] = changes.get(at, 0) + demand - previous
            previous = demand
    at, demand, peak, over = begin, 0, 0, 0
    for end, delta in sorted(changes.items()):
        if demand > pool:
            over += end - at
        demand += delta
        peak = max(peak, demand)
        at = end
    out.update(peak_beyond_implicit=peak, over_budget_s=over, vcpus=vcpus, raw=builds)
    return out
