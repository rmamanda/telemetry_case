"""Tiny product catalog shared by the demo services: 12 products in 4 categories."""

CATEGORIES = ["beverages", "snacks", "cleaning", "hygiene"]
PRODUCTS = [f"p{n:02d}" for n in range(1, 13)]
POPULAR_FALLBACK = ["p01", "p04", "p07"]


def category_of(product_id: str) -> str:
    return CATEGORIES[(int(product_id[1:]) - 1) // 3]


def products_in(category: str) -> list[str]:
    return [p for p in PRODUCTS if category_of(p) == category]
