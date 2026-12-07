"""
tests/test_fsn_basis.py
------------------------------------------------------------------
"How items are classed" on the Classification page (backend/catalog.py
fsn_basis, GET /api/fsn/basis), on a small hand-built history:

  - its figures are step3's own: the 80th-percentile row is the split the
    pipeline writes to Dim_Product, and equals /api/fsn/sensitivity's;
  - every item that sold either keeps its class at all three cutoffs or is
    borderline, and the borderline list says what it is at each;
  - the manuscript's stability test (most items keep their class) is
    reported, with the share;
  - a tally since the last update shows as a mismatch with Dim_Product;
  - each rule's source is the manuscript's reference, with its DOI.
------------------------------------------------------------------
"""
import os
import sqlite3
import sys

import pandas as pd
import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "backend"))
sys.path.insert(0, os.path.join(ROOT, "scripts"))

import catalog  # noqa: E402
import step3_fsn_classification as step3  # noqa: E402

END = pd.Timestamp("2026-07-31")


@pytest.fixture
def con(tmp_path):
    """Twenty items selling 1..20 units a day on each of the last 10 days,
    plus one never sold (N). The pipeline's classes are written to
    Dim_Product, as step3 would."""
    c = sqlite3.connect(tmp_path / "ustore.db")
    c.executescript("""
        CREATE TABLE Dim_Product (product_id INTEGER PRIMARY KEY, item_name TEXT, entry_date TEXT,
                                  fsn_class TEXT, is_hvl INTEGER);
        CREATE TABLE Dim_Date (date_id INTEGER PRIMARY KEY, calendar_date TEXT);
        CREATE TABLE Fact_Sales (sale_id INTEGER PRIMARY KEY, product_id INTEGER, date_id INTEGER,
                                 quantity_sold INTEGER, imputation_flag INTEGER, is_censored INTEGER,
                                 transaction_type TEXT);
    """)
    days = [END - pd.Timedelta(days=d) for d in range(10)]
    c.executemany("INSERT INTO Dim_Date VALUES (?, ?)",
                  [(int(d.strftime("%Y%m%d")), d.strftime("%Y-%m-%d")) for d in days])
    for pid in range(1, 22):
        c.execute("INSERT INTO Dim_Product (product_id, item_name) VALUES (?, ?)", (pid, f"item {pid}"))
        units = pid if pid <= 20 else 0
        c.executemany("INSERT INTO Fact_Sales (product_id, date_id, quantity_sold, imputation_flag, "
                      "is_censored, transaction_type) VALUES (?, ?, ?, 0, 0, 'sale')",
                      [(pid, int(d.strftime("%Y%m%d")), units) for d in days])
    products = pd.read_sql("SELECT product_id, item_name, entry_date FROM Dim_Product", c)
    df = step3.classify(products, step3.load_fact(c)).df
    c.executemany("UPDATE Dim_Product SET fsn_class = ?, is_hvl = ? WHERE product_id = ?",
                  [(f, int(h), int(p)) for f, h, p in zip(df.fsn_class, df.is_hvl, df.product_id)])
    c.commit()
    yield c
    c.close()


def test_the_figures_are_the_pipelines_own(con):
    b = catalog.fsn_basis(con)
    p80 = next(t for t in b["by_threshold"] if t["primary"])
    assert p80["percentile"] == step3.PRIMARY_THRESHOLD == 80
    assert {k: p80[k] for k in "FSN"} == b["last_update"]          # what Dim_Product holds
    assert b["matches_last_update"]
    sens = catalog.fsn_sensitivity(con)
    for t in b["by_threshold"]:
        assert sens[f"p{t['percentile']}"] == {k: t[k] for k in ("F", "S", "N", "cutoff")}
    assert b["rules"]["stale_days"] == step3.STALE_DAYS
    assert b["rules"]["hvl_min_dates"] == step3.HVL_MIN_DATES
    assert b["window_end"] == "2026-07-31"


def test_every_seller_is_stable_or_borderline(con):
    b = catalog.fsn_basis(con)
    assert b["moving"] == 20 and b["by_threshold"][0]["N"] == 1
    assert b["stable"] + b["borderline_count"] == b["moving"]
    assert b["borderline_count"] == len(b["borderline"]) > 0
    for item in b["borderline"]:
        assert len(set(item["classes"].values())) > 1               # it does change group
    # Fast at the loosest cutoff, Slow at the strictest - never the other way.
    assert all(i["classes"]["75"] == "F" and i["classes"]["85"] == "S" for i in b["borderline"])
    assert b["stable_share"] == pytest.approx(b["stable"] / b["moving"], abs=1e-4)
    assert b["confirmed"] == (b["stable"] / b["moving"] > 0.5)


def test_a_tally_since_the_last_update_shows_as_a_mismatch(con):
    con.execute("UPDATE Fact_Sales SET quantity_sold = 0 WHERE product_id = 20")   # the top seller stops
    con.execute("UPDATE Fact_Sales SET quantity_sold = 0 WHERE product_id = 19")
    con.commit()
    b = catalog.fsn_basis(con)
    assert not b["matches_last_update"]


def test_each_rule_cites_the_manuscripts_reference():
    cites = {r["cite"]: r for r in catalog.FSN_REFERENCES}
    assert {"Dunford et al., 2014", "Tambunan et al., 2018", "Mohammed et al., 2024"} <= set(cites)
    assert "10.1051/matecconf/201819714005" in cites["Tambunan et al., 2018"]["full"]
    assert "10.37602/IJSSMR.2024.7410" in cites["Mohammed et al., 2024"]["full"]
    assert "10.24382/swfr-wr17" in cites["Dunford et al., 2014"]["full"]
    assert all(r["basis"] for r in catalog.FSN_REFERENCES)
