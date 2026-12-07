"""
stock_add.py - the two ways units are entered in the Inventory tab.

ADD (mode "add"): units entered in the Monthly Inventory Count card, a count
file or the store's inventory report, or a held import row settled later, are
added to the item's units on hand at that moment: 2 on hand, 5 entered -> 7.
A delivery.

NEW COUNT (mode "count", set_count): the units become the figure on hand for
the month, replacing what was there: 2 on hand, 5 counted -> 5. A stock-take.

How it is stored. The result (on hand + units added) is saved as this month's
row in Inventory_Count, dated now, with the newest sale id and
`added_balance` = 1. catalog.load_current_stock then runs it down like any
count, and for a row marked this way every sale typed into the tally after it
comes off, even one dated earlier (catalog.units_out_since): Sales Tally
always subtracts. A second addition in the same month starts from the on-hand
figure at that moment, so sales between the two are not lost or taken twice.

A new count, and the admin's correction from Current Inventory (which is a
new count that always asks for the admin), set the figure exactly. Adding
cannot lower a figure, so they are how a wrong one is put right.
"""
from datetime import date, datetime

import catalog
import db as dbmod

ADD, COUNT = "add", "count"
MODES = (ADD, COUNT)


def set_count(con, pid, month, qty, note, who, now):
    """Save a new count: `qty` becomes `pid`'s figure for `month`, replacing
    any there. Returns the row it replaced ({quantity, added_balance}) or
    None. Does not commit."""
    cols = {r[1] for r in con.execute("PRAGMA table_info(Inventory_Count)")}
    added = "added_balance" if "added_balance" in cols else "NULL"
    previous = con.execute(f"""
        SELECT quantity, {added} FROM Inventory_Count WHERE product_id = ? AND count_month = ?
    """, (pid, month)).fetchone()
    con.execute("""
        INSERT INTO Inventory_Count (product_id, count_month, quantity, note, counted_by, date_logged,
                                     seen_through_sale_id, added_balance)
        VALUES (?, ?, ?, ?, ?, ?, ?, 0)
        ON CONFLICT (product_id, count_month) DO UPDATE SET
            quantity = excluded.quantity,
            note = excluded.note,
            counted_by = excluded.counted_by,
            date_logged = excluded.date_logged,
            seen_through_sale_id = excluded.seen_through_sale_id,
            added_balance = 0
    """, (pid, month, qty, note, who, now, dbmod.newest_sale_id(con)))
    return {"quantity": previous[0], "added_balance": bool(previous[1])} if previous else None


def on_hand(con):
    """{product_id: whole units on hand now}, for every item with a figure
    (catalog.load_current_stock). An item with none is absent."""
    names = {r["product_id"]: r["item_name"]
             for r in dbmod.rows(con, "SELECT product_id, item_name FROM Dim_Product")}
    return {pid: int(round(s["qty"])) for pid, s in catalog.load_current_stock(con, names).items()}


class Additions:
    """Adds units to items' stock, for one request. The on-hand figures are
    read once and kept up to date as additions are saved, so an item listed
    twice in one file is added twice. Does not commit."""

    def __init__(self, con, who):
        self.con = con
        self.who = who
        self.month = date.today().strftime("%Y-%m")
        self.now = datetime.now().isoformat(timespec="seconds")
        self._on_hand = None

    def before(self, pid):
        if self._on_hand is None:
            self._on_hand = on_hand(self.con)
        return self._on_hand.get(pid, 0)

    def add(self, pid, units, note=None):
        """Add `units` to `pid`'s stock. Returns (before, after)."""
        before = self.before(pid)
        after = before + int(units)
        self.con.execute("""
            INSERT INTO Inventory_Count (product_id, count_month, quantity, note, counted_by, date_logged,
                                         seen_through_sale_id, added_balance)
            VALUES (?, ?, ?, ?, ?, ?, ?, 1)
            ON CONFLICT (product_id, count_month) DO UPDATE SET
                quantity = excluded.quantity,
                note = COALESCE(excluded.note, Inventory_Count.note),
                counted_by = excluded.counted_by,
                date_logged = excluded.date_logged,
                seen_through_sale_id = excluded.seen_through_sale_id,
                added_balance = 1
        """, (pid, self.month, after, note, self.who, self.now, dbmod.newest_sale_id(self.con)))
        self._on_hand[pid] = after
        return before, after
