import re
from urllib.parse import urljoin, urlsplit

from bs4 import BeautifulSoup

from models import NormalizedProduct


def main_element(html):
    main = BeautifulSoup(html, "lxml").select_one("main")
    if main is None:
        raise ValueError("Missing assortment content")
    return main


def listing_links(html, url):
    categories, products = {}, {}
    prefix = "/de/bestellung/sortiment/"
    for anchor in main_element(html).select("a[href]"):
        target = urlsplit(urljoin(url, anchor["href"]))
        if target.netloc != urlsplit(url).netloc or target.scheme != "https" or not target.path.startswith(prefix):
            continue
        path = target.path.removeprefix(prefix).strip("/")
        link = target._replace(query="", fragment="").geturl()
        if re.fullmatch(r"produkt-detailseite/[^/]+", path):
            products[link] = anchor.get_text(" ", strip=True)
        elif path and "/" not in path:
            categories[link] = anchor.get_text(" ", strip=True) or path
    return categories, products


def text(node):
    return " ".join(" ".join(node.stripped_strings).split()) if node else ""


def table_rows(table):
    values = {}
    for row in table.select("tr") if table else []:
        cells = row.find_all("td", recursive=False)
        if len(cells) == 2 and not cells[0].find("table"):
            values[text(cells[0])] = text(cells[1])
    return values


def parse_product(html, url, category):
    main = main_element(html)
    codes = set(re.findall(r"Art\.-Nr\.?\s*:?\s*(\d+)\b", text(main)))
    name = text(main.select_one("h1") or main.select_one("h2"))
    if len(codes) != 1 or not name:
        raise ValueError("Missing product name or ambiguous article number")
    headings = {text(h): h for h in reversed(main.select("h3"))}
    if "Info" not in headings:
        raise ValueError("Missing product information")
    info = table_rows(headings["Info"].find_next_sibling("table"))
    weight = info.get("Gewicht Gramm", info.get("Gewicht Kilogramm", ""))
    unit = "g" if "Gewicht Gramm" in info else "kg" if weight else ""
    pieces = info.get("Stück", "")
    ingredients = main.select_one(".ProductDetail__ingredients")
    if ingredients:
        for tag in ingredients.select("p,br,li,div"):
            tag.append(" ")
    nutrition = headings.get("Nährwertangaben")
    nutrients = table_rows(nutrition.find_next_sibling("table")) if nutrition else {}
    basis = text(nutrition.find_next_sibling("p")) if nutrition else ""
    energy = re.fullmatch(r"(\d+) KJ / (\d+) KCAL", nutrients.get("Energie", ""), re.I)
    nutritional_values = ""
    if basis and energy and min(map(int, energy.groups())) > 0:
        nutritional_values = basis + ": " + ", ".join(f"{k}: {v}" for k, v in nutrients.items())
    allergy = main.select_one(".ProductDetail__allergies")
    return NormalizedProduct(
        product_url=url, canonical_url=url, category_path=category,
        sku=codes.pop(), product_name=name, item_name=name, vessel_size=weight,
        vessel_unit=unit, bundle_size=pieces, bundle_type="CT" if pieces else "",
        order_by="bundle", packaging_mode="structured_supplier_units",
        packaging_source="product_info", packaging_evidence=f"{weight} {unit}, {pieces} Stück",
        ingredients=" ".join(ingredients.get_text().split()) if ingredients else "",
        allergens=", ".join(text(li) for li in allergy.select("li")) if allergy else "",
        nutritional_values=nutritional_values,
    )
