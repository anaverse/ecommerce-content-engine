"""Products and reviews: the only facts a draft is allowed to use."""
from __future__ import annotations

import csv
from dataclasses import dataclass
from pathlib import Path


@dataclass
class Product:
    handle: str
    title: str
    url: str
    price: str
    description: str
    image: str
    active: bool = True


@dataclass
class Review:
    id: str
    product: str      # product title the review is about
    author: str
    location: str
    rating: int
    body: str


def load_products(path: str | Path) -> list[Product]:
    with open(path, newline="") as f:
        return [
            Product(
                handle=r["handle"], title=r["title"].strip(), url=r["url"].strip(), price=r["price"],
                description=r["description"].strip(), image=r.get("image", ""),
                active=r.get("status", "active").lower() == "active",
            )
            for r in csv.DictReader(f)
        ]


def load_reviews(path: str | Path) -> list[Review]:
    with open(path, newline="") as f:
        return [
            Review(
                id=r["id"], product=r["product"].strip(), author=r["author"].strip(),
                location=r.get("location", "").strip(), rating=int(r["rating"]), body=r["body"].strip(),
            )
            for r in csv.DictReader(f)
        ]
