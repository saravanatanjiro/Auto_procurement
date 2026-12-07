"""M05 catalog, vendors, departments and seed data."""
from __future__ import annotations

import re

from .foundation import Database, ABZEnterpriseError

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS departments(dept_id TEXT PRIMARY KEY, name TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS catalog_items(
  item_id TEXT PRIMARY KEY, name TEXT NOT NULL, category TEXT NOT NULL, unit TEXT NOT NULL,
  ref_price_paise INTEGER NOT NULL, tax_bps INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS vendors(
  vendor_id TEXT PRIMARY KEY, name TEXT NOT NULL, email TEXT NOT NULL, rating_x10 INTEGER NOT NULL,
  payment_terms_days INTEGER NOT NULL, lead_time_days INTEGER NOT NULL,
  shipping_fee_paise INTEGER NOT NULL, price_factor_bps INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS vendor_categories(vendor_id TEXT NOT NULL, category TEXT NOT NULL,
  PRIMARY KEY(vendor_id, category));
"""

DEPARTMENTS = [("ENG", "Engineering"), ("OPS", "Operations"), ("MKT", "Marketing"), ("HR", "Human Resources")]
ITEMS = [  # item_id, name, category, unit, ref price paise, tax bps
    ("ITM-001", "Laptop 14-inch Business", "IT_HARDWARE", "each", 6_200_000, 1800),
    ("ITM-002", "Monitor 24-inch", "IT_HARDWARE", "each", 1_150_000, 1800),
    ("ITM-003", "Wireless Keyboard and Mouse Set", "IT_HARDWARE", "each", 240_000, 1800),
    ("ITM-004", "USB-C Docking Station", "IT_HARDWARE", "each", 820_000, 1800),
    ("ITM-005", "A4 Paper Ream 500 sheets", "OFFICE_SUPPLIES", "ream", 32_000, 1200),
    ("ITM-006", "Ballpoint Pens Box of 50", "OFFICE_SUPPLIES", "box", 45_000, 1200),
    ("ITM-007", "Whiteboard Markers Pack", "OFFICE_SUPPLIES", "pack", 38_000, 1200),
    ("ITM-008", "Notebook Pack of 10", "OFFICE_SUPPLIES", "pack", 65_000, 1200),
    ("ITM-009", "Ergonomic Chair", "FURNITURE", "each", 980_000, 1800),
    ("ITM-010", "Standing Desk", "FURNITURE", "each", 2_150_000, 1800),
    ("ITM-011", "Filing Cabinet 4-drawer", "FURNITURE", "each", 640_000, 1800),
    ("ITM-012", "Meeting Table 6-seater", "FURNITURE", "each", 2_800_000, 1800),
]
VENDORS = [  # id, name, email, rating_x10, terms days, lead days, shipping paise, price factor bps, categories
    ("V-001", "Orbit Tech Distributors", "sales@orbittech.example", 45, 30, 5, 150_000, 10200, ["IT_HARDWARE", "OFFICE_SUPPLIES"]),
    ("V-002", "ByteBazaar Wholesale", "quotes@bytebazaar.example", 38, 15, 3, 50_000, 9600, ["IT_HARDWARE"]),
    ("V-003", "Nimbus Systems India", "rfq@nimbus.example", 42, 45, 7, 0, 10000, ["IT_HARDWARE", "FURNITURE"]),
    ("V-004", "PaperTrail Supplies", "orders@papertrail.example", 40, 30, 2, 25_000, 9900, ["OFFICE_SUPPLIES"]),
    ("V-005", "Deskcraft Interiors", "sales@deskcraft.example", 44, 45, 10, 300_000, 10100, ["FURNITURE"]),
    ("V-006", "UrbanNest Furniture", "hello@urbannest.example", 36, 30, 6, 150_000, 9500, ["FURNITURE", "OFFICE_SUPPLIES"]),
]


def init(db: Database) -> None:
    db.script(SCHEMA_SQL)


def seed(db: Database) -> None:
    for d in DEPARTMENTS:
        db.execute("INSERT OR IGNORE INTO departments VALUES(?,?)", d)
    for i in ITEMS:
        db.execute("INSERT OR IGNORE INTO catalog_items VALUES(?,?,?,?,?,?)", i)
    for v in VENDORS:
        db.execute("INSERT OR IGNORE INTO vendors VALUES(?,?,?,?,?,?,?,?)", v[:8])
        for c in v[8]:
            db.execute("INSERT OR IGNORE INTO vendor_categories VALUES(?,?)", (v[0], c))


def get_department(db: Database, dept_id: str) -> dict:
    row = db.one("SELECT * FROM departments WHERE dept_id=?", (dept_id,))
    if not row:
        raise ABZEnterpriseError("NOT_FOUND", f"department {dept_id} not found")
    return row


def get_item(db: Database, item_id: str) -> dict:
    row = db.one("SELECT * FROM catalog_items WHERE item_id=?", (item_id,))
    if not row:
        raise ABZEnterpriseError("NOT_FOUND", f"item {item_id} not found")
    return row


def get_vendor(db: Database, vendor_id: str) -> dict:
    row = db.one("SELECT * FROM vendors WHERE vendor_id=?", (vendor_id,))
    if not row:
        raise ABZEnterpriseError("NOT_FOUND", f"vendor {vendor_id} not found")
    return row


def vendors_for_category(db: Database, category: str, limit: int) -> list[dict]:
    return db.all(
        "SELECT v.* FROM vendors v JOIN vendor_categories c ON c.vendor_id=v.vendor_id "
        "WHERE c.category=? ORDER BY v.vendor_id LIMIT ?", (category, limit))


def search_items(db: Database, query: str) -> list[dict]:
    tokens = re.findall(r"[a-z0-9]+", query.lower())
    scored = []
    for it in db.all("SELECT * FROM catalog_items ORDER BY item_id"):
        hay = (it["name"] + " " + it["category"].replace("_", " ")).lower()
        score = sum(1 for t in tokens if t in hay or (t.endswith("s") and len(t) > 3 and t[:-1] in hay))
        if score:
            scored.append((-score, it["item_id"], it))
    scored.sort(key=lambda x: (x[0], x[1]))
    return [s[2] for s in scored[:5]]


def list_items(db: Database) -> list[dict]:
    """Return all catalog items."""
    return db.all("SELECT * FROM catalog_items ORDER BY item_id")