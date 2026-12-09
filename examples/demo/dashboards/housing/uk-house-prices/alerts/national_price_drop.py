"""Fires when the national median sale price of the last complete year is more than 5% below the year before.

For anyone following the UK housing market: one message per year that drops, through the application log."""

INPUTS = ["national_yearly"]
TITLE = "National median house price down more than 5%"

THRESHOLD = -0.05


def check(national_yearly, *, now):
    rows = sorted(national_yearly, key=lambda r: r["year"])
    if len(rows) < 2:
        return []
    prev, last = rows[-2], rows[-1]
    if not prev["median_price"]:
        return []
    change = last["median_price"] / prev["median_price"] - 1
    if change >= THRESHOLD:
        return []
    return [
        {
            "key": str(last["year"]),
            "summary": f"Median price {last['year']}: £{last['median_price']:,.0f}, "
            f"{change:+.1%} on {prev['year']} (£{prev['median_price']:,.0f})",
            "values": {
                "median_price": last["median_price"],
                "median_price_prev": prev["median_price"],
                "change": round(change, 4),
            },
            "as_of": f"{last['year']}-12-31",
        }
    ]
