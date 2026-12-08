import re
from decimal import Decimal
from urllib.parse import urljoin, urlsplit
from xml.etree import ElementTree

from bs4 import BeautifulSoup

from models import NormalizedProduct

# These article codes each label two different published products. This also
# protects limited runs where the other page may fall outside the selected set.
AMBIGUOUS_CODES = {"586462", "176366"}
MEASURE = re.compile(r"(?:≈\s*)?(?:(\d+)\s*[x×]\s*)?(\d+(?:[.,]\d+)?)\s*(kg|g|ml|cl|dl|l)", re.I)


def product_urls(xml: str, base: str) -> list[str]:
    root = ElementTree.fromstring(xml)
    origin = urlsplit(base)
    urls = set()
    for loc in root.findall("{*}url/{*}loc"):
        parts = urlsplit((loc.text or "").strip())
        if (parts.scheme, parts.netloc) != (origin.scheme, origin.netloc):
            continue
        if re.fullmatch(r"/our-products/[^/]+/?", parts.path):
            urls.add(base.rstrip("/") + parts.path.rstrip("/") + "/")
    if not urls:
        raise ValueError("Lactalis product sitemap contains no product URLs")
    return sorted(urls)


def parse_product(html: str, url: str) -> NormalizedProduct:
    soup = BeautifulSoup(html, "lxml")
    detail = soup.select_one("li.u-post-content")
    title = detail.select_one("h1") if detail else None
    if not title or not (name := title.get_text(" ", strip=True)):
        raise ValueError("Missing Lactalis product title")
    codes = re.findall(r"Art\.\s*Code:\s*(\d+)\b", detail.get_text(" ", strip=True), re.I)
    if len(codes) != 1:
        raise ValueError("Expected one supplier article code")

    attributes = [" ".join(p.stripped_strings) for p in detail.select("p.u-link-icon")]
    measures = [(s, m) for s in attributes if (m := MEASURE.fullmatch(s))]
    if len(measures) != 1:
        raise ValueError("Expected one labelled pack weight or volume")
    raw_size, measure = measures[0]
    size = Decimal(measure[2].replace(",", ".")) * int(measure[1] or 1)
    cartons = [m[1] for s in attributes if (m := re.fullmatch(r"Stück pro Karton:\s*(\d+)", s, re.I))]
    if len(cartons) > 1 or any("karton" in s.casefold() for s in attributes) and not cartons:
        raise ValueError("Unrecognised carton count")
    cart = cartons[0] if cartons else ""
    desc = detail.select_one("div.u-c--grey")
    description = desc.get_text("\n", strip=True) if desc else ""
    image = soup.select_one("li.u-post-content + li img[src]")
    dietary = [s for s in attributes if s in {"Glutenfrei", "Für Vegetarier geeignet"}]
    return NormalizedProduct(
        product_url=url, canonical_url=url, category_path="Lactalis", product_name=name, item_name=name,
        sku=codes[0], image_url=urljoin(url, image["src"]) if image else "",
        description="\n".join(filter(None, [description, *attributes])),
        country="IT" if any(s in {"Italien", "Hergestellt in Italien"} for s in attributes) else "",
        dietary_labels=", ".join(dietary), vessel_size=format(size, "f"), vessel_unit=measure[3].lower(),
        bundle_size=cart if cart and int(cart) > 1 else "", bundle_type="CT" if cart and int(cart) > 1 else "",
        packaging_mode="structured_supplier_units", packaging_source="lactalis_product_information",
        packaging_evidence=" | ".join(attributes), raw_fill_text=raw_size,
        specs={"source_sku": codes[0], "pieces_per_carton": cart},
    )
