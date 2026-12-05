"""Live product catalog for the snapshot pagination demo.

The catalog is the mutable source of truth (operators add and take
products offline while readers are paging).  Pagination never queries
this object while walking pages: :meth:`ProductCatalog.freeze_filter`
returns an ordered, plain-data copy for one filter, and that frozen copy
is what the pagination cache stores as a read-only snapshot.
"""

from __future__ import annotations

import threading
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Iterable


STATUS_ON_SALE = 'onsale'
STATUS_OFF_SHELF = 'offshelf'
STATUS_ALL = 'all'
VALID_STATUSES = (STATUS_ON_SALE, STATUS_OFF_SHELF, STATUS_ALL)

CATEGORIES = ('digital', 'home', 'food', 'clothing', 'books')


@dataclass(frozen=True)
class Product:
    """One product record.  ``seq`` is the insertion order key."""

    id: str
    name: str
    category: str
    price_cents: int
    status: str = STATUS_ON_SALE
    seq: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            'id': self.id,
            'name': self.name,
            'category': self.category,
            'price_cents': self.price_cents,
            'status': self.status,
            'seq': self.seq,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Product:
        return cls(
            id=str(data['id']),
            name=str(data['name']),
            category=str(data.get('category', 'misc')),
            price_cents=int(data.get('price_cents', 0)),
            status=str(data.get('status', STATUS_ON_SALE)),
            seq=int(data.get('seq', 0)),
        )


class CatalogError(KeyError):
    """Raised when an admin mutation targets an unknown product."""


class ProductCatalog:
    """Thread-safe in-memory catalog with a monotonic data generation.

    Every successful add / status change / removal bumps
    :attr:`generation`.  Snapshots record the generation they were frozen
    from, so a credential can prove which dataset era it belongs to.
    """

    def __init__(self, products: Iterable[Product] | None = None) -> None:
        """Create an empty catalog or seed it with the given products."""
        self._lock = threading.RLock()
        self._products: dict[str, Product] = {}
        self._next_seq = 0
        self.generation = 0
        for product in products or ():
            self._store_locked(product, bump=False)
        if self._products:
            # The seeded dataset is generation 1; mutations move to 2+.
            self.generation = 1

    @classmethod
    def demo_seed(cls, count: int = 32_000) -> ProductCatalog:
        """Build a deterministic catalog resembling the ops backlog."""
        products: list[Product] = []
        for seq in range(1, count + 1):
            status = STATUS_OFF_SHELF if seq % 17 == 0 else STATUS_ON_SALE
            products.append(
                Product(
                    id=f'P{seq:06d}',
                    name=f'示例商品 {seq:06d}',
                    category=CATEGORIES[seq % len(CATEGORIES)],
                    price_cents=990 + (seq * 37) % 90_000,
                    status=status,
                    seq=seq,
                ),
            )
        return cls(products)

    def _store_locked(self, product: Product, *, bump: bool) -> Product:
        existing = self._products.get(product.id)
        if existing is not None and existing == product:
            return existing
        self._products[product.id] = product
        if product.seq > self._next_seq:
            self._next_seq = product.seq
        if bump:
            self.generation += 1
        return product

    def stats(self) -> dict[str, int]:
        with self._lock:
            on_sale = sum(
                1
                for product in self._products.values()
                if product.status == STATUS_ON_SALE
            )
            return {
                'generation': self.generation,
                'total': len(self._products),
                'onsale': on_sale,
                'offshelf': len(self._products) - on_sale,
            }

    def get(self, product_id: str) -> Product:
        with self._lock:
            try:
                return self._products[product_id]
            except KeyError as exc:
                raise CatalogError(product_id) from exc

    def add_product(
        self,
        name: str,
        *,
        category: str = 'misc',
        price_cents: int = 0,
        status: str = STATUS_ON_SALE,
        product_id: str | None = None,
    ) -> Product:
        if status not in VALID_STATUSES or status == STATUS_ALL:
            raise ValueError(f'unknown product status: {status!r}')
        name = (name or '').strip()
        if not name:
            raise ValueError('product name is required')
        with self._lock:
            self._next_seq += 1
            next_id = product_id or f'P{self._next_seq + 900_000:06d}'
            if next_id in self._products:
                raise ValueError(f'product id already exists: {next_id}')
            product = Product(
                id=next_id,
                name=name,
                category=(category or 'misc').strip().lower() or 'misc',
                price_cents=max(0, int(price_cents)),
                status=status,
                seq=self._next_seq,
            )
            return self._store_locked(product, bump=True)

    def set_status(self, product_id: str, status: str) -> Product:
        if status not in (STATUS_ON_SALE, STATUS_OFF_SHELF):
            raise ValueError(f'unknown product status: {status!r}')
        with self._lock:
            current = self.get(product_id)
            if current.status == status:
                return current
            updated = Product(
                id=current.id,
                name=current.name,
                category=current.category,
                price_cents=current.price_cents,
                status=status,
                seq=current.seq,
            )
            self._products[product_id] = updated
            self.generation += 1
            return updated

    def offline_product(self, product_id: str) -> Product:
        """Operator action: take a product off the shelf."""
        return self.set_status(product_id, STATUS_OFF_SHELF)

    def remove_product(self, product_id: str) -> None:
        with self._lock:
            if product_id not in self._products:
                raise CatalogError(product_id)
            del self._products[product_id]
            self.generation += 1

    def freeze_filter(
        self,
        *,
        status: str = STATUS_ON_SALE,
        category: str = STATUS_ALL,
        keyword: str = '',
    ) -> list[dict[str, Any]]:
        """Return the stable ordered frozen rows for a canonical filter.

        Ordering is newest insertion first (``seq`` descending) with the
        id as a tie-breaker.  The returned list is plain data and never
        changes when the catalog is mutated afterwards.
        """
        keyword_norm = (keyword or '').strip().lower()
        category_norm = (category or STATUS_ALL).strip().lower()
        with self._lock:
            rows = list(self._products.values())

        def matches(product: Product) -> bool:
            status_ok = (
                status not in (STATUS_ON_SALE, STATUS_OFF_SHELF)
                or product.status == status
            )
            category_ok = (
                category_norm in (STATUS_ALL, '')
                or product.category == category_norm
            )
            keyword_ok = (
                not keyword_norm or keyword_norm in product.name.lower()
            )
            return status_ok and category_ok and keyword_ok

        matched = [product for product in rows if matches(product)]
        matched.sort(key=lambda product: (-product.seq, product.id))
        return [product.to_dict() for product in matched]
