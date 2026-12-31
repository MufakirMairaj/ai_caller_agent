"""Product knowledge base: loads products.xlsx, fuzzy search, stock checks and updates."""

from __future__ import annotations

import os
import re
import threading
from dataclasses import asdict, dataclass
from pathlib import Path

import pandas as pd
from filelock import FileLock, Timeout
from loguru import logger
from rapidfuzz import fuzz, process, utils

REQUIRED_COLUMNS = ["product_id", "name", "category", "price", "qty", "description"]


@dataclass(frozen=True)
class Product:
    product_id: str
    name: str
    category: str
    price: float
    qty: int
    description: str
    aliases: str = ""  # other names callers use, comma separated (optional column)

    @property
    def in_stock(self) -> bool:
        """True if at least one is available."""
        return self.qty > 0

    def to_dict(self) -> dict:
        """Product as a plain dict, including the in_stock flag."""
        d = asdict(self)
        d["in_stock"] = self.in_stock
        return d


class ProductFileLockedError(RuntimeError):
    """Raised when products.xlsx cannot be written (e.g. open in Excel)."""


# Model numbers stay whole ("a15", "s24", "i5", "128gb"); other text splits into words and numbers.
_TOKEN = re.compile(r"[^\W\d_]+\d+[^\W\d_]*|\d+[^\W\d_]+|\d+|[^\W\d_]+")
# Words that say nothing about which product is meant.
STOPWORDS = frozenset(
    """a an and any are at bag bags can cheap cheapest do does for get give have how i in is it item items
    kind like me much my need of on one or please price product products sell selling show some something
    the to want what which with would you your""".split()
)
_DESCRIPTION_NOISE = frozenset("bottle can gram grams kilogram litre litres ml pack piece pieces size".split())


def _singular(token: str) -> str:
    """'laptops' -> 'laptop', 'earbuds' -> 'earbud' (but 'glass' stays)."""
    return token[:-1] if len(token) > 3 and token.endswith("s") and not token.endswith("ss") else token


_UNITS = re.compile(r"(\d+)\s*(watts?|w|gb|gigs?|tb|mah|hz)\b", re.I)
_UNIT_NAMES = {"watt": "w", "watts": "w", "gig": "gb", "gigs": "gb"}


def _join_units(text: str) -> str:
    """'33 watt' / '256 gb' -> '33w' / '256gb', the way the catalogue writes them."""
    return _UNITS.sub(lambda m: m.group(1) + _UNIT_NAMES.get(m.group(2).lower(), m.group(2).lower()), text)


def _tokens(text: str) -> list[str]:
    """Split text into lowercase words/model numbers and make them singular."""
    return [_singular(t) for t in _TOKEN.findall(_join_units(str(text)).lower())]


def _token_score(token: str, vocabulary: frozenset[str]) -> float:
    """100 for an exact word match, else a fuzzy score for misheard words (0 if too far off)."""
    if token in vocabulary:
        return 100.0
    if token.isdigit() or len(token) < 3:
        return 0.0
    needed = 88 if len(token) <= 4 else 76  # short words need to be nearly exact ("oil" != "toilet")
    best = max((fuzz.ratio(token, v) for v in vocabulary if not v.isdigit()), default=0.0)
    return float(best) if best >= needed else 0.0


def _merge_split_words(tokens: list[str], index: dict[str, dict]) -> list[str]:
    """Rejoin words speech-to-text split apart ("tooth paste" -> "toothpaste")."""
    vocabulary = set().union(*(i["name"] for i in index.values())) if index else set()
    out: list[str] = []
    for t in tokens:
        if out and out[-1] + t in vocabulary:
            out[-1] += t
        else:
            out.append(t)
    return out


def _build_index(p: "Product") -> dict[str, frozenset[str]]:
    """Pre-compute the word sets (name+aliases, category, description) used for searching one product."""
    return {
        "name": frozenset(_tokens(p.name) + _tokens(p.aliases)),
        "category": frozenset(_tokens(p.category)) - {"and"},
        "description": frozenset(_tokens(p.description)) - STOPWORDS - _DESCRIPTION_NOISE,
    }


def _normalize(text: str) -> str:
    """Lowercase, remove punctuation and extra spaces."""
    text = utils.default_process(text)  # lowercase, strip punctuation
    return re.sub(r"\s+", " ", text).strip()


class KnowledgeBase:
    """In-memory product catalog backed by an Excel file. Thread-safe."""

    def __init__(self, path: Path, search_cutoff: float = 70.0, sync=None) -> None:
        """Load the product catalog from the Excel file (downloaded from S3 first on AWS)."""
        from app.cloud import NullSync

        self.sync = sync or NullSync()
        self.path = Path(path)
        self.search_cutoff = search_cutoff
        self._lock = threading.RLock()
        self._products: dict[str, Product] = {}
        self._index: dict[str, dict] = {}
        self._mtime = 0.0
        self._dirty = False  # stock changed in memory but not yet saved
        self._deltas: dict[str, int] = {}  # stock changes not yet written to the file
        self.sync.pull(self.path)
        self.reload()

    # ------------------------------------------------------------------ loading
    def reload(self) -> None:
        """(Re)read products.xlsx into memory and rebuild the search index."""
        if not self.path.exists():
            raise FileNotFoundError(
                f"{self.path} not found. Run: python scripts/make_sample_products.py"
            )
        df = pd.read_excel(self.path, dtype={"product_id": str})
        missing = [c for c in REQUIRED_COLUMNS if c not in df.columns]
        if missing:
            raise ValueError(f"products.xlsx is missing columns: {missing}")
        products: dict[str, Product] = {}
        for row in df.itertuples(index=False):
            pid = str(row.product_id).strip()
            if not pid or pid.lower() == "nan":
                continue
            products[pid.upper()] = Product(
                product_id=pid.upper(),
                name=str(row.name).strip(),
                category=str(row.category).strip() if pd.notna(row.category) else "",
                price=float(row.price),
                qty=max(0, int(row.qty)) if pd.notna(row.qty) else 0,
                description=str(row.description).strip() if pd.notna(row.description) else "",
                aliases=str(getattr(row, "aliases", "") or "") if pd.notna(getattr(row, "aliases", "")) else "",
            )
        with self._lock:
            self._products = products
            self._index = {pid: _build_index(p) for pid, p in products.items()}
            self._dirty = False
            self._mtime = self.path.stat().st_mtime
        logger.info("Loaded {} products from {}", len(products), self.path)

    def refresh(self) -> bool:
        """Get the newest products.xlsx (from S3 on AWS) and reload it if it changed."""
        try:
            self.sync.pull(self.path, max_age=2.0)
        except Exception as e:
            logger.warning("Could not refresh products.xlsx from S3: {}", e)
        return self.reload_if_changed()

    def reload_if_changed(self) -> bool:
        """Pick up edits made to products.xlsx between calls (new prices, restocks)."""
        if self._dirty or not self.path.exists() or self.path.stat().st_mtime == self._mtime:
            return False
        self.reload()
        return True

    # ------------------------------------------------------------------ queries
    def __len__(self) -> int:
        """Number of products in the catalog."""
        return len(self._products)

    def all(self) -> list[Product]:
        """All products as a list."""
        with self._lock:
            return list(self._products.values())

    def categories(self) -> list[str]:
        """Sorted list of all category names."""
        return sorted({p.category for p in self.all() if p.category})

    def product_names(self) -> list[str]:
        """Names of all products (used to help Whisper recognise them)."""
        return [p.name for p in self.all()]

    def get(self, product_id: str) -> Product | None:
        """Find a product by id (case-insensitive). Returns None if not found."""
        with self._lock:
            return self._products.get(str(product_id).strip().upper())

    def search(self, query: str, limit: int = 3) -> list[tuple[Product, float]]:
        """Search names, aliases, categories and descriptions. Returns (product, score)."""
        limit = max(1, min(int(limit), 500))
        hits = [r for r in self._score_all(query) if r[1] >= self.search_cutoff]
        # Drop weak matches when strong ones exist ("oil" shouldn't surface "oil control" face wash).
        return [r for r in hits if r[1] >= hits[0][1] - 20][:limit]

    def closest(self, query: str, limit: int = 2) -> list[tuple[Product, float]]:
        """Best guesses regardless of cutoff (used for 'did you mean' suggestions)."""
        limit = max(1, min(int(limit), 10))
        ranked = [r for r in self._score_all(query) if r[1] > 0][:limit]
        if len(ranked) < limit:
            have = {p.product_id for p, _ in ranked}
            q = _normalize(query or "")
            if q:
                products = {p.product_id: p for p in self.all() if p.product_id not in have}
                choices = {pid: _normalize(p.name) for pid, p in products.items()}
                for _, score, pid in process.extract(q, choices, scorer=fuzz.WRatio, limit=limit - len(ranked)):
                    ranked.append((products[pid], round(float(score), 1)))
        return ranked

    def in_category(self, category: str) -> list[Product]:
        """Products in the best-matching category, or [] if no category is close."""
        cats = self.categories()
        hit = process.extractOne(_normalize(category or ""), {c: _normalize(c) for c in cats}, scorer=fuzz.WRatio)
        if not hit or hit[1] < 80:
            return []
        return [p for p in self.all() if p.category == hit[2]]

    def _score_all(self, query: str) -> list[tuple[Product, float]]:
        """Score every product against the query (0-100) and return them best first.

        Each query word is matched against name, category and description, with fuzzy
        matching for misheard words; the product's score is the average over the words.
        """
        with self._lock:
            products = list(self._products.values())
            index = dict(self._index)
        # Merge before dropping stopwords so "a 15" can become "a15".
        tokens = [t for t in _merge_split_words(_tokens(query or ""), index) if t not in STOPWORDS]
        if not tokens:
            return []
        scored = []
        for p in products:
            idx = index[p.product_id]
            per_token = []
            category_hits = 0
            for t in tokens:
                in_category = _token_score(t, idx["category"])
                category_hits += in_category == 100.0
                per_token.append(
                    max(
                        _token_score(t, idx["name"]),
                        in_category if in_category == 100.0 else in_category * 0.9,
                        _token_score(t, idx["description"]) * 0.65,
                    )
                )
            scored.append((p, round(sum(per_token) / len(per_token), 1), category_hits))
        # Best score first; on ties, products in the category the caller named ("laptop" -> laptops,
        # not laptop chargers), then in-stock items.
        scored.sort(key=lambda r: (-r[1], -r[2], not r[0].in_stock, r[0].product_id))
        return [(p, score) for p, score, _ in scored]

    def check_stock(self, product_id: str, quantity: int) -> dict:
        """Check if `quantity` of a product is available. Returns a dict with the result."""
        p = self.get(product_id)
        if p is None:
            return {"found": False, "available": False, "max_available": 0}
        return {
            "found": True,
            "product_id": p.product_id,
            "name": p.name,
            "available": quantity <= p.qty and quantity > 0,
            "max_available": p.qty,
        }

    # ------------------------------------------------------------------ updates
    def reserve_and_decrement(self, items: list[tuple[str, int]]) -> list[Product]:
        """Atomically verify stock for all items and decrement in memory.

        Raises ValueError if any item is unknown or short. Returns the products
        as they were *before* the decrement (for pricing).
        """
        with self._lock:
            needed: dict[str, int] = {}
            for pid, qty in items:
                key = str(pid).strip().upper()
                needed[key] = needed.get(key, 0) + int(qty)
            snapshot: list[Product] = []
            for pid, qty in needed.items():
                p = self._products.get(pid)
                if p is None:
                    raise ValueError(f"Unknown product_id {pid}")
                if qty > p.qty:
                    raise ValueError(f"Only {p.qty} of {p.name} in stock (asked {qty})")
                snapshot.append(p)
            for pid, qty in needed.items():
                p = self._products[pid]
                self._products[pid] = Product(**{**asdict(p), "qty": p.qty - qty})
                self._deltas[pid] = self._deltas.get(pid, 0) - qty
            self._dirty = True
            return snapshot

    def restock(self, items: list[tuple[str, int]]) -> None:
        """Put stock back (e.g. when an order is cancelled). Unknown ids are ignored."""
        with self._lock:
            for pid, qty in items:
                key = str(pid).strip().upper()
                p = self._products.get(key)
                if p is not None and int(qty) > 0:
                    self._products[key] = Product(**{**asdict(p), "qty": p.qty + int(qty)})
                    self._deltas[key] = self._deltas.get(key, 0) + int(qty)
                    self._dirty = True

    def save(self, retries: int = 3, timeout: float = 2.0) -> None:
        """Write the stock changes made since the last save into products.xlsx (other columns untouched).

        Changes are applied to the file's current numbers, so edits made in Excel meanwhile (a restock)
        and other calls' orders (on AWS: other Lambda instances) are kept.
        """
        from app.cloud import SyncConflict

        lock = FileLock(str(self.path) + ".lock", timeout=timeout)
        last_err: Exception | None = None
        attempt = conflicts = 0
        while attempt < retries:
            try:
                with lock, self._lock:
                    self.sync.pull(self.path)
                    df = pd.read_excel(self.path, dtype={"product_id": str})
                    deltas = dict(self._deltas)
                    df["qty"] = [
                        max(0, (int(q) if pd.notna(q) else 0) + deltas.get(str(pid).strip().upper(), 0))
                        for pid, q in zip(df["product_id"], df["qty"])
                    ]
                    if (self.path.parent / f"~${self.path.name}").exists():
                        raise PermissionError("open in Excel")
                    # Write-then-rename: a crash mid-write can't corrupt the catalog.
                    tmp = self.path.with_name(f".{self.path.stem}.tmp.xlsx")
                    df.to_excel(tmp, index=False, sheet_name="products")
                    os.replace(tmp, self.path)
                    self.sync.push(self.path)
                    self._deltas = {}
                    self.reload()  # in-memory stock = what is now in the file
                    return
            except SyncConflict as e:
                conflicts += 1
                last_err = e
                if conflicts > 8:
                    break
                threading.Event().wait(0.05 * conflicts)
            except (PermissionError, Timeout, OSError) as e:  # open in Excel on Windows
                last_err = e
                attempt += 1
                threading.Event().wait(0.5)
        raise ProductFileLockedError(
            f"Could not update {self.path.name} (is it open in Excel?): {last_err}"
        )

    @property
    def has_unsaved_changes(self) -> bool:
        """True if stock changed in memory but hasn't been written to products.xlsx yet."""
        return self._dirty
