#!/usr/bin/env python3
"""Daily refresher for the US-Canada economic dashboard.

Pulls the latest readings from official sources and writes:
  data.json   - every series and latest reading the page shows
  index.html  - template.html with data.json inlined (published as the page)

Sources (no API keys needed):
  US      FRED fredgraph.csv (Federal Reserve Bank of St. Louis)
  Canada  Bank of Canada Valet API, Statistics Canada WDS API and table CSV
  Markets USD/CAD from the Bank of Canada Valet API (FRED DEXCAUS before 2017),
          bitcoin in USD from Coinbase via FRED (CBBTCUSD)

Usage: python3 refresh_data.py [output_dir]
If a single source fails, the previous value from data.json is kept and the
failure is listed under "warnings", so one outage never blanks the page.
"""
import csv, io, json, sys, urllib.request, zipfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
OUT = Path(sys.argv[1]).resolve() if len(sys.argv) > 1 else HERE
START = "1999-01-01"  # one extra year so CPI YoY starts in 2000
UA = {"User-Agent": "curl/8.5.0"}  # FRED drops requests with unfamiliar agents


def get(url, data=None, headers=None):
    h = dict(UA, **(headers or {}))
    for attempt in range(3):
        try:
            req = urllib.request.Request(url, data=data, headers=h)
            with urllib.request.urlopen(req, timeout=90) as r:
                return r.read()
        except Exception:
            if attempt == 2:
                raise


# ---------- source readers: each returns [(YYYY-MM-DD, float), ...] ascending
def fred(series_id, start=START):
    raw = get(f"https://fred.stlouisfed.org/graph/fredgraph.csv?id={series_id}&cosd={start}").decode()
    rows = list(csv.reader(io.StringIO(raw)))[1:]
    return [(d, float(v)) for d, v in rows if v not in ("", ".")]


def valet(series, start=START):
    d = json.loads(get(f"https://www.bankofcanada.ca/valet/observations/{series}/json?start_date={start}"))
    return [(o["d"], float(o[series]["v"])) for o in d["observations"] if o.get(series, {}).get("v") not in (None, "")]


def statcan_vector(vector_id, n=12):
    body = json.dumps([{"vectorId": vector_id, "latestN": n}]).encode()
    d = json.loads(get("https://www150.statcan.gc.ca/t1/wds/rest/getDataFromVectorsAndLatestNPeriods",
                       data=body, headers={"Content-Type": "application/json"}))
    pts = d[0]["object"]["vectorDataPoint"]
    return [(p["refPer"], float(p["value"])) for p in pts if p["value"] is not None]


def statcan_table_series(pid, vector):
    """Whole-table CSV download, filtered to one vector (works when WDS is locked)."""
    z = zipfile.ZipFile(io.BytesIO(get(f"https://www150.statcan.gc.ca/n1/tbl/csv/{pid}-eng.zip")))
    with z.open(f"{pid}.csv") as f:
        rows = csv.DictReader(io.TextIOWrapper(f, encoding="utf-8-sig"))
        return [(r["REF_DATE"][:10], float(r["VALUE"])) for r in rows if r["VECTOR"] == vector and r["VALUE"]]


# ---------- transforms
def yoy(series):
    by = {d: v for d, v in series}
    out = []
    for d, v in series:
        prev = by.get(f"{int(d[:4]) - 1}{d[4:]}")
        if prev:
            out.append((d, round((v / prev - 1) * 100, 2)))
    return [p for p in out if p[0] >= "2000-01-01"]


def month_end(series):
    """Collapse daily data to the last value in each month, dated YYYY-MM-01."""
    m = {}
    for d, v in series:
        m[d[:7] + "-01"] = v
    return sorted(m.items())


def market_history(series, daily_from):
    """Month-end points before daily_from, every daily point from then on."""
    return [p for p in month_end(series) if p[0] < daily_from[:7] + "-01"] + [p for p in series if p[0] >= daily_from[:7] + "-01"]


def market_block(series, src, unit):
    """Latest daily close with changes over 1 day, ~1 month, ~1 year and year to date."""
    d, v = series[-1]
    by = dict(series)

    def back(days=0, ytd=False):
        dt = datetime.strptime(d, "%Y-%m-%d")
        tgt = f"{dt.year - 1}-12-31" if ytd else (dt - timedelta(days=days)).strftime("%Y-%m-%d")
        prior = [p for p in series if p[0] <= tgt]
        return prior[-1] if prior else (None, None)

    out = {"date": d, "value": v, "unit": unit, "src": src}
    for k, ref in (("d1", series[-2] if len(series) > 1 else (None, None)), ("m1", back(30)),
                   ("y1", back(365)), ("ytd", back(ytd=True))):
        out[k + "_date"], out[k + "_value"] = ref
    return out


def latest(series, n_back=1):
    d, v = series[-1]
    pd, pv = series[-1 - n_back] if len(series) > n_back else (None, None)
    return {"date": d, "value": v, "prev_date": pd, "prev_value": pv}


def q_growth_ann(series):
    (_, a), (_, b) = series[-2], series[-1]
    return round(((b / a) ** 4 - 1) * 100, 1)


def gdp_block(real, nom, unit, src, n=8):
    """Latest real and nominal GDP plus the last n quarters with growth rates."""
    r, nm = dict(real), dict(nom)
    dates = sorted(set(r) & set(nm))
    quarters = []
    for i, d in enumerate(dates):
        if i == 0:
            continue
        p = dates[i - 1]
        y = f"{int(d[:4]) - 1}{d[4:]}"
        quarters.append({
            "date": d, "real": r[d], "nominal": nm[d],
            "real_ann": round(((r[d] / r[p]) ** 4 - 1) * 100, 1),
            "nominal_ann": round(((nm[d] / nm[p]) ** 4 - 1) * 100, 1),
            "real_yoy": round((r[d] / r[y] - 1) * 100, 1) if y in r else None,
        })
    q = quarters[-n:]
    last = q[-1]
    return {"date": last["date"], "value": last["real"], "growth_ann": last["real_ann"],
            "nominal": last["nominal"], "nominal_ann": last["nominal_ann"], "real_yoy": last["real_yoy"],
            "unit": unit, "quarters": q, "src": src}


# ---------- build
def build(old):
    data = {"updated": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%MZ"), "warnings": []}
    us, ca, mkt, hist = {}, {}, {}, {}
    blocks = {"us": us, "ca": ca, "mkt": mkt}

    def step(country, name, fn):
        try:
            fn()
        except Exception as e:  # keep the last good value for this piece
            data["warnings"].append(f"{country} {name}: {type(e).__name__}: {e}"[:200])
            if name in old.get(country, {}):
                blocks[country][name] = old[country][name]
            for k, prev in old.get("history", {}).get(name, {}).items():
                if country == "mkt" or k == country:
                    hist.setdefault(name, {})[k] = prev

    # --- CPI (headline, all items, YoY %)
    def us_cpi():
        s = fred("CPIAUCSL")
        y = yoy(s)
        us["cpi"] = {**latest(y), "index": s[-1][1], "src": "BLS CPI-U, all items, SA (FRED: CPIAUCSL)"}
        hist.setdefault("cpi", {})["us"] = y

    def ca_cpi():
        s = valet("V41690973")
        y = yoy(s)
        ca["cpi"] = {**latest(y), "index": s[-1][1], "src": "Statistics Canada total CPI, NSA (v41690973 via Bank of Canada Valet)"}
        hist.setdefault("cpi", {})["ca"] = y

    # --- Policy rate
    def us_rate():
        up = fred("DFEDTARU", "2008-12-16")
        lo = fred("DFEDTARL", "2008-12-16")
        pre = fred("DFEDTAR", START)  # single target before Dec 2008
        hist.setdefault("rate", {})["us"] = [p for p in month_end([p for p in pre if p[0] < "2008-12-16"] + up) if p[0] >= "2000-01-01"]
        changes = [p for i, p in enumerate(up) if i == 0 or p[1] != up[i - 1][1]]
        us["rate"] = {"date": up[-1][0], "value": up[-1][1], "low": lo[-1][1],
                      "last_change": changes[-1][0], "prev_value": changes[-2][1] if len(changes) > 1 else None,
                      "src": "Federal funds target range (FRED: DFEDTARU / DFEDTARL)"}

    def ca_rate():
        daily = valet("V39079", "2009-04-21")
        bank = valet("V122530", START)  # Bank Rate; target = Bank Rate - 0.25 before 2009-04
        early = [(d, round(v - 0.25, 2)) for d, v in bank if d < "2009-04-01"]
        hist.setdefault("rate", {})["ca"] = [p for p in early + month_end(daily) if p[0] >= "2000-01-01"]
        changes = [p for i, p in enumerate(daily) if i == 0 or p[1] != daily[i - 1][1]]
        ca["rate"] = {"date": daily[-1][0], "value": daily[-1][1], "last_change": changes[-1][0],
                      "prev_value": changes[-2][1] if len(changes) > 1 else None,
                      "src": "Bank of Canada target for the overnight rate (V39079); pre-2009 = Bank Rate - 0.25"}

    # --- Money supply
    def us_money():
        s = fred("M2SL", "2024-01-01")
        us["money"] = {**latest(s, 12), "unit": "USD billions", "label": "M2",
                       "src": "Federal Reserve M2, SA (FRED: M2SL)"}

    def ca_money():
        mpp = valet("V41552801", "2024-01-01")
        m2 = valet("V41552796", "2024-01-01")
        ca["money"] = {**latest(mpp, 12), "unit": "CAD millions", "label": "M2++", "m2": m2[-1][1], "m2_date": m2[-1][0],
                       "src": "Bank of Canada M2++ (gross) SA (V41552801); M2 (gross) SA (V41552796)"}

    # --- Real GDP (quarterly, SAAR)
    def us_gdp():
        real = fred("GDPC1", "2022-01-01")
        nom = fred("GDP", "2022-01-01")
        us["gdp"] = gdp_block(real, nom, "USD billions",
                              "BEA GDP, SAAR: real chained 2017 (FRED: GDPC1), nominal current dollars (FRED: GDP)")

    def ca_gdp():
        real = statcan_vector(62305752, 14)
        nom = statcan_vector(62305783, 14)
        ca["gdp"] = gdp_block(real, nom, "CAD millions",
                              "Statistics Canada GDP at market prices, SAAR (table 36-10-0104): real chained 2017 v62305752, nominal v62305783")

    # --- Unemployment rate
    def us_unemp():
        s = fred("UNRATE", "2024-01-01")
        us["unemp"] = {**latest(s), "src": "BLS unemployment rate, SA (FRED: UNRATE)"}

    def ca_unemp():
        s = statcan_vector(2062815, 13)
        ca["unemp"] = {**latest(s), "src": "Statistics Canada LFS unemployment rate, 15+, SA (table 14-10-0287, v2062815)"}

    # --- Population
    def us_pop():
        s = fred("POPTHM", "2024-01-01")
        us["pop"] = {**latest(s, 12), "unit": "thousands", "src": "BEA total population, monthly (FRED: POPTHM)"}

    def ca_pop():
        s = statcan_table_series("17100009", "v1")
        ca["pop"] = {**latest(s, 4), "unit": "persons", "src": "Statistics Canada quarterly population estimate (table 17-10-0009, v1)"}

    # --- Markets: USD/CAD and bitcoin (daily; history month-end, daily for the last ~13 months)
    daily_from = (datetime.now(timezone.utc) - timedelta(days=400)).strftime("%Y-%m-%d")

    def mkt_fx():
        boc = valet("FXUSDCAD", "2017-01-01")  # BoC daily average rate, published since 2017
        early = [p for p in fred("DEXCAUS", "2000-01-01") if p[0] < boc[0][0]]  # Fed H.10 noon rate before that
        s = early + boc
        mkt["fx"] = market_block(s, "Bank of Canada daily average exchange rate (Valet: FXUSDCAD); before 2017, "
                                    "Federal Reserve H.10 noon rate (FRED: DEXCAUS)", "CAD per USD")
        hist["fx"] = {"usdcad": market_history(s, daily_from)}

    def mkt_btc():
        s = fred("CBBTCUSD", "2015-01-01")
        mkt["btc"] = market_block(s, "Coinbase bitcoin price, USD, daily close (FRED: CBBTCUSD)", "USD")
        hist["btc"] = {"usd": market_history(s, daily_from)}

    for name in ("cpi", "rate", "money", "gdp", "unemp", "pop"):
        step("us", name, locals()[f"us_{name}"])
        step("ca", name, locals()[f"ca_{name}"])
    step("mkt", "fx", mkt_fx)
    step("mkt", "btc", mkt_btc)

    data.update(us=us, ca=ca, mkt=mkt, history=hist)
    return data


def main():
    OUT.mkdir(parents=True, exist_ok=True)
    jf = OUT / "data.json"
    old = json.loads(jf.read_text()) if jf.exists() else {}
    data = build(old)
    jf.write_text(json.dumps(data, separators=(",", ":")))
    tpl = (HERE / "template.html").read_text()
    blob = json.dumps(data, separators=(",", ":")).replace("</", "<\\/")
    (OUT / "index.html").write_text(tpl.replace("/*__DATA__*/null", blob))
    print(f"updated {data['updated']}; warnings: {len(data['warnings'])}")
    for w in data["warnings"]:
        print("  -", w)


if __name__ == "__main__":
    main()
