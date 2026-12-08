"""One row per tool for the last complete year: its stars, the change on the year before, its share of the
stars of all the tools on the dashboard, and its rank by stars."""

INPUTS = ["stars_yearly"]


def build(stars_yearly):
    if not stars_yearly:
        return []
    last = max(r["year"] for r in stars_yearly)
    by_repo: dict[str, dict[int, int]] = {}
    for r in stars_yearly:
        by_repo.setdefault(r["repo"], {})[r["year"]] = r["stars"]

    total = sum(years.get(last, 0) for years in by_repo.values())
    total_prev = sum(years.get(last - 1, 0) for years in by_repo.values())
    rows = []
    for repo, years in by_repo.items():
        stars = years.get(last, 0)
        prev = years.get(last - 1, 0)
        share = stars / total if total else None
        share_prev = prev / total_prev if total_prev else None
        rows.append(
            {
                "repo": repo,
                "year": last,
                "stars": stars,
                "stars_prev": prev,
                "growth": stars / prev - 1 if prev else None,
                "share": share,
                "share_change_pp": (share - share_prev) * 100 if share is not None and share_prev is not None else None,
                "stars_since_2016": sum(years.values()),
            }
        )
    rows.sort(key=lambda r: r["stars"], reverse=True)
    for rank, r in enumerate(rows, start=1):
        r["rank"] = rank
    return rows
