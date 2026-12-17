import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import sys
import threading
import time

from bs4 import BeautifulSoup
import requests


DEFAULT_HEADERS = {
    "User-Agent": "Mozilla/5.0 (compatible; PSStockBot/1.0)",
    "Accept-Language": "it-IT,it;q=0.9,en;q=0.8",
}

UNAVAILABLE_MARKERS = (
    "non disponibile per l'acquisto",
    "non disponibile per l’acquisto",
    "scorte attualmente esaurite",
    "attualmente esaurite",
    "attualmente esaurito",
    "scorte esaurite",
    "attualmente non disponibile",
    "al momento non disponibile",
    "momentaneamente non disponibile",
    "esaurito",
    "non disponibile",
    "out of stock",
    "sold out",
    "temporarily unavailable",
    "currently unavailable",
)

AVAILABLE_MARKERS = (
    "aggiungi al carrello",
    "aggiungi alla cesta",
    "acquista ora",
    "compra ora",
    "buy now",
    "add to cart",
    "continua ad acquistare",
)

PLACEHOLDER_VALUES = {
    "",
    "replace-me",
    "123456:replace-me",
    "123456789",
}

PLAYSTATION_SHOP_ALL_URL = "https://www.playstation.com/it-it/consoles/ps5/shop-all/"


def _env_flag(name: str, default: bool) -> bool:
    raw = os.environ.get(name)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def is_telegram_configured() -> bool:
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    chat_id = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
    if token in PLACEHOLDER_VALUES or chat_id in PLACEHOLDER_VALUES:
        return False
    if "replace-me" in token.lower():
        return False
    return True


def classify_status(text: str) -> str:
    normalized = re.sub(r"\s+", " ", text.lower())
    if any(marker in normalized for marker in UNAVAILABLE_MARKERS):
        return "unavailable"
    if any(marker in normalized for marker in AVAILABLE_MARKERS):
        return "available"
    return "unknown"


def _extract_price_from_cta(cta_entry: dict, price_or_text: object) -> str | None:
    if isinstance(price_or_text, str) and "€" in price_or_text:
        return price_or_text.strip()
    price_obj = cta_entry.get("price")
    if isinstance(price_obj, dict):
        for field in ("discountedPrice", "basePrice"):
            val = price_obj.get(field)
            if isinstance(val, str) and val.strip():
                return val.strip()
    return None


def _parse_eur_price(raw: object) -> float | None:
    if isinstance(raw, (int, float)):
        return float(raw)
    if not isinstance(raw, str):
        return None
    cleaned = raw.replace("€", "").strip()
    if "," in cleaned and "." in cleaned:
        if cleaned.rfind(",") > cleaned.rfind("."):
            cleaned = cleaned.replace(".", "").replace(",", ".")
        else:
            cleaned = cleaned.replace(",", "")
    elif "," in cleaned:
        cleaned = cleaned.replace(",", ".")
    match = re.search(r"\d+(?:\.\d+)?", cleaned)
    return float(match.group(0)) if match else None


def _format_eur_price(raw: object) -> str | None:
    if isinstance(raw, str) and "€" in raw:
        return re.sub(r"\s+", " ", raw).strip()
    val = _parse_eur_price(raw)
    if val is None:
        return None
    return f"€{val:.2f}".replace(".", ",")


def _walk_products(node: object):
    if isinstance(node, list):
        for elem in node:
            yield from _walk_products(elem)
    elif isinstance(node, dict):
        node_type = node.get("@type")
        if node_type == "Product" or (isinstance(node_type, list) and "Product" in node_type):
            yield node
        for key in ("@graph", "object", "mainEntity", "item"):
            if key in node:
                yield from _walk_products(node[key])


def _iter_jsonld_products(html: str):
    for match in re.finditer(
        r'<script[^>]*type=["\']application/ld\+json["\'][^>]*>(.*?)</script>',
        html,
        re.DOTALL | re.IGNORECASE,
    ):
        raw_json = match.group(1).strip()
        if not raw_json:
            continue
        try:
            payload = json.loads(raw_json)
        except json.JSONDecodeError:
            continue
        yield from _walk_products(payload)


def _extract_euronics(html: str, *, max_price: float | None = None) -> tuple[str, str | None]:
    saw_out = False
    for prod in _iter_jsonld_products(html):
        offers = prod.get("offers")
        offer_list = offers if isinstance(offers, list) else ([offers] if isinstance(offers, dict) else [])
        for offer in offer_list:
            if not isinstance(offer, dict):
                continue
            avail = str(offer.get("availability") or "").lower()
            if avail.endswith("instock"):
                price_num = _parse_eur_price(offer.get("price"))
                if max_price is not None and price_num is not None and price_num > max_price:
                    saw_out = True
                    continue
                return "available", _format_eur_price(offer.get("price"))
            if avail.endswith("outofstock"):
                saw_out = True
    if saw_out:
        return "unavailable", None
    return "unknown", None


def _extract_mediaworld(html: str, *, max_price: float | None = None) -> tuple[str, str | None]:
    is_mp_offer = '"onlineStatus":"MP_OFFER"' in html
    saw_product = False
    for prod in _iter_jsonld_products(html):
        saw_product = True
        offers = prod.get("offers")
        offer_list = offers if isinstance(offers, list) else ([offers] if isinstance(offers, dict) else [])
        for offer in offer_list:
            if not isinstance(offer, dict):
                continue
            avail = str(offer.get("availability") or "").lower()
            if not avail.endswith("instock"):
                continue
            seller = offer.get("seller")
            seller_name = (
                str(seller.get("name") or "")
                if isinstance(seller, dict)
                else str(seller or "")
            )
            is_mw_seller = "mediaworld" in seller_name.lower()
            if seller_name and not is_mw_seller:
                continue
            if not seller_name and is_mp_offer:
                continue
            price_num = _parse_eur_price(offer.get("price"))
            if max_price is not None and price_num is not None and price_num > max_price:
                continue
            return "available", _format_eur_price(offer.get("price"))
    if saw_product:
        return "unavailable", None
    return "unknown", None


def _extract_unieuro(html: str, *, max_price: float | None = None) -> tuple[str, str | None]:
    match = re.search(
        r'"stock"\s*:\s*\{\s*"stockLevel"\s*:\s*(\d+)\s*,\s*"stockLevelStatus"\s*:\s*"([^"]+)"',
        html,
    )
    if match:
        level = int(match.group(1))
        status_str = match.group(2).lower()
        if status_str in {"instock", "lowstock"} or level > 0:
            price_str: str | None = None
            for pm in re.finditer(
                r'"(?:basePrice|price)"\s*:\s*\{[^{}]*"formattedValue"\s*:\s*"([^"]*€[^"]*)"',
                html,
            ):
                val = _parse_eur_price(pm.group(1))
                if val is not None and val >= 200:
                    price_str = _format_eur_price(pm.group(1))
                    break
            price_num = _parse_eur_price(price_str)
            if max_price is not None and price_num is not None and price_num > max_price:
                return "unavailable", None
            return "available", price_str
        if status_str == "outofstock" or level == 0:
            return "unavailable", None
    return _extract_euronics(html, max_price=max_price)


def _extract_amazon(html: str, *, max_price: float | None = None) -> tuple[str, str | None]:
    lowered = html.lower()
    if any(
        marker in lowered
        for marker in (
            "api-services-support@amazon.com",
            "inserisci i caratteri",
            "type the characters you see",
        )
    ):
        return "unknown", None

    soup = BeautifulSoup(html, "html.parser")
    if soup.find(id="outOfStock") is not None or soup.find(id="add-to-cart-button") is None:
        return "unavailable", None

    price_el = soup.select_one(
        "#corePrice_feature_div .a-offscreen, "
        "#corePriceDisplay_desktop_feature_div .a-offscreen, "
        "#priceblock_ourprice"
    )
    price_text = price_el.get_text(strip=True) if price_el else None
    price_num = _parse_eur_price(price_text)

    merchant_el = soup.find(id="merchantInfoFeature_feature_div") or soup.find(id="tabular-buybox")
    merchant_text = " ".join(merchant_el.stripped_strings).lower() if merchant_el else ""
    is_amazon_merchant = "amazon" in merchant_text

    if max_price is not None and price_num is not None and price_num > max_price and not is_amazon_merchant:
        return "unavailable", None

    return "available", (_format_eur_price(price_text) if price_text else None)


def _status_from_gamecta_payload(payload: object) -> tuple[str, str | None] | None:
    if not (isinstance(payload, dict) and isinstance(payload.get("cache"), dict)):
        return None
    for key, entry in payload["cache"].items():
        if not isinstance(entry, dict):
            continue
        if not (key.startswith("GameCTA:") or entry.get("__typename") == "GameCTA"):
            continue
        cta_type = str(entry.get("type") or "").upper()
        action = entry.get("action") if isinstance(entry.get("action"), dict) else {}
        action_type = str(action.get("type") or "").upper()
        local = entry.get("local") if isinstance(entry.get("local"), dict) else {}
        hide_cta = bool(local.get("hideCta"))
        price_or_text = local.get("priceOrText")

        if (
            cta_type in {"ADD_TO_CART", "BUY_NOW", "PREORDER"}
            or action_type in {"ADD_TO_CART", "BUY_NOW"}
            or (local.get("ctaType") == "purchase" and not hide_cta)
        ):
            return "available", _extract_price_from_cta(entry, price_or_text)

        if (
            cta_type == "UNAVAILABLE"
            or action_type == "OPEN_ERROR_DIALOG"
            or hide_cta
            or price_or_text == "msgid_not_available_purchase"
        ):
            return "unavailable", None
    return None


def _extract_playstation(html: str) -> tuple[str, str | None]:
    """Extract PlayStation availability and price from the GameCTA block."""
    cta_match = re.search(r'<div[^>]*data-mfe-name=["\']ctaWithPrice["\']', html)
    if cta_match:
        window = html[max(0, cta_match.start() - 32768) : cta_match.start()]
        last_close = window.rfind("</script>")
        if last_close != -1 and not window[last_close + 9 :].strip():
            last_open = window.rfind("<script", 0, last_close)
            if last_open != -1:
                tag_end = window.find(">", last_open)
                if tag_end != -1:
                    raw_json = window[tag_end + 1 : last_close].strip()
                    if raw_json:
                        try:
                            parsed = _status_from_gamecta_payload(json.loads(raw_json))
                            if parsed is not None:
                                return parsed
                        except json.JSONDecodeError:
                            pass

    soup = BeautifulSoup(html, "html.parser")
    cta = soup.find(attrs={"data-mfe-name": "ctaWithPrice"})

    if cta is not None:
        prev = cta.find_previous_sibling("script")
        if prev and prev.string:
            try:
                parsed = _status_from_gamecta_payload(json.loads(prev.string))
                if parsed is not None:
                    return parsed
            except json.JSONDecodeError:
                pass

        cta_text = " ".join(cta.stripped_strings)
        if classify_status(cta_text) == "unavailable":
            return "unavailable", None
        if "€" in cta_text or classify_status(cta_text) == "available":
            price_match = re.search(r"€\s*\d[\d.,]*", cta_text)
            return "available", (price_match.group(0) if price_match else None)

    for tag in soup(["script", "style"]):
        tag.decompose()
    clean_text = " ".join(soup.stripped_strings)
    return classify_status(clean_text), None


def extract_product_status(
    html: str,
    url: str = "",
    *,
    max_price: float | None = None,
) -> tuple[str, str | None]:
    """Extract product availability and price based on retailer URL."""
    lowered_url = url.lower()
    if "euronics.it" in lowered_url:
        return _extract_euronics(html, max_price=max_price)
    if "mediaworld.it" in lowered_url:
        return _extract_mediaworld(html, max_price=max_price)
    if "unieuro.it" in lowered_url:
        return _extract_unieuro(html, max_price=max_price)
    if "amazon.it" in lowered_url:
        return _extract_amazon(html, max_price=max_price)
    return _extract_playstation(html)


def load_env() -> None:
    env_path = Path(__file__).with_name(".env")
    if not env_path.exists():
        return
    for line in env_path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        os.environ.setdefault(key.strip(), value.strip())


def check_product(
    session: requests.Session,
    url: str,
    *,
    max_price: float | None = None,
) -> dict:
    response = session.get(url, headers=DEFAULT_HEADERS, timeout=15)
    response.raise_for_status()
    status, price = extract_product_status(
        response.text,
        response.url,
        max_price=max_price,
    )
    return {
        "status": status,
        "price": price,
        "final_url": response.url,
    }


def get_status(url: str) -> str:
    with requests.Session() as session:
        return check_product(session, url)["status"]


def get_discount_snapshot(url: str) -> str:
    response = requests.get(url, headers=DEFAULT_HEADERS, timeout=20)
    response.raise_for_status()
    soup = BeautifulSoup(response.text, "html.parser")
    text = " ".join(soup.stripped_strings).lower()
    text = re.sub(r"\s+", " ", text)
    matches = re.findall(
        r"(?:risparmia[^.!?]{0,80}|sconto(?: del| del prezzo)?[^.!?]{0,80}"
        r"|offerta[^.!?]{0,80}|promozione[^.!?]{0,80})",
        text,
    )
    normalized = "\n".join(sorted(set(matches)))
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()


def get_page_snapshot(url: str, mode: str) -> str:
    response = requests.get(url, headers=DEFAULT_HEADERS, timeout=20)
    response.raise_for_status()

    if mode == "raw_html":
        return hashlib.sha256(response.content).hexdigest()

    soup = BeautifulSoup(response.text, "html.parser")
    records = []
    for element in soup.find_all(["li", "article"]):
        text = " ".join(element.stripped_strings)
        text = re.sub(r"\s+", " ", text).lower()
        if mode == "deal" and re.search(
            r"risparmia|sconto|offerta|promozione|fino a",
            text,
        ):
            records.append(text)
        elif mode == "bundle" and re.search(
            r"bundle|console ps5|ps5 pro|edizione",
            text,
        ):
            records.append(text)
        elif mode == "store" and re.search(
            r"ps5|playstation 5|ps5 pro",
            text,
        ):
            records.append(text)

    normalized = "\n".join(sorted(set(records)))
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()


def discover_catalog_products(catalog_url: str) -> list[dict]:
    response = requests.get(catalog_url, headers=DEFAULT_HEADERS, timeout=20)
    response.raise_for_status()
    soup = BeautifulSoup(response.text, "html.parser")
    products = []
    seen = set()

    for anchor in soup.find_all("a", href=True):
        name = " ".join(anchor.stripped_strings)
        name = re.sub(r"\s+", " ", name).strip()
        href = anchor["href"].strip()
        if not href:
            continue
        if href.startswith("/"):
            href = "https://www.playstation.com" + href
        href = href.split("?")[0]

        is_product = (
            (
                "/ps5/" in href
                and ("/buy-now/" in href or "/product/" in href)
            )
            or "/product/" in href
        )
        is_navigation = any(
            href.endswith(path)
            for path in (
                "/it-it/ps5/",
                "/it-it/ps5/games/",
                "/it-it/consoles/ps5/shop-all/",
                "/it-it/store/hardware/",
            )
        )
        if is_product and not is_navigation and href not in seen:
            seen.add(href)
            products.append({
                "name": name or href.rsplit("/", 2)[-2].replace("-", " ").title(),
                "url": href,
            })

    return products


def send_telegram(message: str) -> None:
    token = os.environ["TELEGRAM_BOT_TOKEN"].strip()
    chat_id = os.environ["TELEGRAM_CHAT_ID"].strip()
    response = requests.post(
        f"https://api.telegram.org/bot{token}/sendMessage",
        json={"chat_id": chat_id, "text": message, "disable_web_page_preview": False},
        timeout=20,
    )
    response.raise_for_status()


def run_desktop_alert_worker(title: str, body: str, url: str) -> None:
    """Display an urgent GNOME notification and open PlayStation if clicked."""
    if not shutil.which("notify-send"):
        return
    try:
        result = subprocess.run(
            [
                "notify-send",
                "-a",
                "PS5 Stock Bot",
                "-u",
                "critical",
                "-i",
                "dialog-information",
                "-A",
                "open=Apri negozio",
                title,
                body,
            ],
            capture_output=True,
            text=True,
            timeout=300,
        )
    except (subprocess.SubprocessError, OSError):
        return

    if result.stdout.strip() == "open" and shutil.which("xdg-open"):
        subprocess.Popen(
            ["xdg-open", url],
            start_new_session=True,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )


def send_desktop_notification(title: str, body: str, url: str) -> None:
    """Spawn a detached worker so interactive notify-send never blocks polling."""
    if not shutil.which("notify-send"):
        print("[WARN] notify-send non trovato: notifica desktop saltata.", file=sys.stderr)
        return
    subprocess.Popen(
        [
            sys.executable,
            str(Path(__file__).resolve()),
            "--desktop-alert-worker",
            title,
            body,
            url,
        ],
        start_new_session=True,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )


def load_state(path: Path) -> dict:
    if not path.exists():
        return {}
    return json.loads(path.read_text(encoding="utf-8"))


def save_state(path: Path, state: dict) -> None:
    path.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")


def _format_telegram_restock(
    name: str,
    price: str | None,
    url: str,
    store: str = "PlayStation Italia",
) -> str:
    lines = [f"🎮 RESTOCK ({store}): {name}"]
    if price:
        lines.append(f"💰 Prezzo: {price}")
    lines.append(f"🛒 Apri pagina:\n{url}")
    return "\n".join(lines)


def _check_with_cache(
    session: requests.Session,
    product: dict,
    target_url: str,
) -> dict:
    max_price = product.get("max_price")
    try:
        return check_product(session, target_url, max_price=max_price)
    except requests.HTTPError as exc:
        status_code = exc.response.status_code if exc.response is not None else None
        if status_code in {404, 410} and target_url != product["url"]:
            return check_product(session, product["url"], max_price=max_price)
        raise


def monitor_once(
    products: list[dict],
    state_path: Path,
    *,
    enable_telegram: bool = True,
    enable_desktop: bool = False,
    session: requests.Session | None = None,
    resolved_urls: dict[str, str] | None = None,
    stats: dict | None = None,
    last_checked: dict[str, float] | None = None,
) -> dict:
    raw_state = load_state(state_path)
    configured_names = {product["name"] for product in products}
    new_state = {name: value for name, value in raw_state.items() if name in configured_names}

    now_mono = time.monotonic()
    due_products = []
    for product in products:
        name = product["name"]
        check_every = float(product.get("check_every") or 0)
        if last_checked is not None and check_every > 0:
            prev_ts = last_checked.get(name)
            if prev_ts is not None and (now_mono - prev_ts) < check_every:
                continue
        due_products.append(product)

    owns_session = session is None
    active_session = session or requests.Session()
    results: dict[str, dict] = {}
    if stats is not None:
        stats.setdefault("failures", 0)
        stats.setdefault("throttled", 0)
        stats["checked"] = len(due_products)

    try:
        if due_products:
            max_workers = min(8, max(1, len(due_products)))
            with ThreadPoolExecutor(max_workers=max_workers) as executor:
                future_map = {}
                for product in due_products:
                    name = product["name"]
                    if last_checked is not None:
                        last_checked[name] = now_mono
                    target_url = (
                        resolved_urls.get(name, product["url"])
                        if resolved_urls is not None
                        else product["url"]
                    )
                    future_map[
                        executor.submit(_check_with_cache, active_session, product, target_url)
                    ] = product

                for future in as_completed(future_map):
                    product = future_map[future]
                    name = product["name"]
                    try:
                        result = future.result()
                        results[name] = result
                        if resolved_urls is not None:
                            resolved_urls[name] = result["final_url"]
                    except requests.RequestException as exc:
                        if stats is not None:
                            stats["failures"] += 1
                            if (
                                isinstance(exc, requests.HTTPError)
                                and exc.response is not None
                                and exc.response.status_code in {429, 503}
                            ):
                                stats["throttled"] += 1
                        print(f"[WARN] {name}: controllo fallito ({exc})", file=sys.stderr)
    finally:
        if owns_session:
            active_session.close()

    telegram_ready = enable_telegram and is_telegram_configured()
    timestamp = time.strftime("%Y-%m-%d %H:%M:%S")

    for product in due_products:
        name = product["name"]
        result = results.get(name)
        if result is None:
            continue

        status = result["status"]
        price = result["price"]
        final_url = result["final_url"]
        store = product.get("store") or "PlayStation Italia"
        previous = new_state.get(name)
        prev_status = previous.get("status") if isinstance(previous, dict) else previous

        if status == "available" and prev_status != "available":
            if telegram_ready:
                try:
                    send_telegram(_format_telegram_restock(name, price, final_url, store=store))
                except requests.RequestException as exc:
                    print(f"[WARN] Invio Telegram fallito per {name}: {exc}", file=sys.stderr)
            if enable_desktop:
                body = (
                    f"Prezzo: {price}\nClicca 'Apri negozio' per acquistare."
                    if price
                    else f"Disponibile su {store}! Clicca 'Apri negozio'."
                )
                send_desktop_notification(f"RESTOCK ({store}): {name}", body, final_url)

        new_state[name] = {
            "status": status,
            "price": price,
            "url": final_url,
        }
        price_label = f" ({price})" if price else ""
        print(f"[{timestamp}] {name}: {status}{price_label}")

    if new_state != raw_state:
        save_state(state_path, new_state)
    return new_state


def _run_handover_cmd(cmd: str) -> None:
    try:
        result = subprocess.run(
            shlex.split(cmd),
            capture_output=True,
            text=True,
            timeout=20,
        )
    except (subprocess.SubprocessError, OSError, ValueError) as exc:
        print(f"[WARN] Cambio turno fallito ({exc})", file=sys.stderr)
        return
    if result.returncode == 0:
        print("[INFO] Cambio turno avviato.")
    else:
        detail = (result.stderr or result.stdout or "").strip()
        print(f"[WARN] Cambio turno fallito ({result.returncode}): {detail}", file=sys.stderr)


def main() -> None:
    load_env()
    parser = argparse.ArgumentParser(description="Notifica disponibilita PS5 Slim su PlayStation Italia")
    parser.add_argument("--once", action="store_true", help="Effettua un solo controllo")
    parser.add_argument("--duration", type=float, default=0.0, help="Durata massima polling in secondi (0 = infinito)")
    parser.add_argument("--interval", type=int, default=None, help="Intervallo tra controlli in secondi (min 5)")
    parser.add_argument(
        "--desktop",
        action=argparse.BooleanOptionalAction,
        default=_env_flag("ENABLE_DESKTOP_NOTIFICATIONS", False),
        help="Abilita o disabilita le notifiche desktop GNOME",
    )
    parser.add_argument(
        "--telegram",
        action=argparse.BooleanOptionalAction,
        default=_env_flag("ENABLE_TELEGRAM", True),
        help="Abilita o disabilita le notifiche Telegram",
    )
    parser.add_argument("--test-telegram", action="store_true", help="Invia un messaggio di prova Telegram")
    parser.add_argument("--test-desktop", action="store_true", help="Invia una notifica desktop di prova")
    parser.add_argument(
        "--desktop-alert-worker",
        nargs=3,
        metavar=("TITLE", "BODY", "URL"),
        help=argparse.SUPPRESS,
    )
    parser.add_argument(
        "--handover-cmd",
        type=str,
        default=None,
        help="Comando per avviare il turno successivo prima della scadenza",
    )
    parser.add_argument(
        "--handover-lead",
        type=float,
        default=20.0,
        help="Secondi prima della fine di --duration per avviare --handover-cmd",
    )
    args = parser.parse_args()

    if args.desktop_alert_worker:
        run_desktop_alert_worker(*args.desktop_alert_worker)
        return

    if args.test_desktop:
        send_desktop_notification(
            "Test Notifica PS5 Stock Bot",
            "Le notifiche desktop funzionano! Clicca il pulsante per aprire PlayStation Italia.",
            PLAYSTATION_SHOP_ALL_URL,
        )
        print("Notifica desktop di prova inviata.")
        return

    if args.test_telegram:
        if not is_telegram_configured():
            parser.error(
                "Configura TELEGRAM_BOT_TOKEN e TELEGRAM_CHAT_ID nel file .env "
                "(vedi .env.example)"
            )
        send_telegram("✅ Il bot PS5 Slim Italia è configurato correttamente.")
        print("Messaggio Telegram inviato.")
        return

    if args.telegram and not is_telegram_configured():
        print(
            "[INFO] TELEGRAM_BOT_TOKEN o TELEGRAM_CHAT_ID non configurati in .env: "
            "notifiche Telegram disattivate finché non li inserisci.",
            file=sys.stderr,
        )

    products_path = Path(__file__).with_name("products.json")
    products = json.loads(products_path.read_text(encoding="utf-8"))
    state_path = Path(os.environ.get("STATE_FILE", "state.json"))
    if not state_path.is_absolute():
        state_path = Path(__file__).with_name(os.fspath(state_path))

    raw_interval = args.interval if args.interval is not None else int(os.environ.get("POLL_INTERVAL_SECONDS", "5"))
    interval = max(5, raw_interval)
    deadline = (time.monotonic() + args.duration) if args.duration > 0 else None
    resolved_urls: dict[str, str] = {}
    last_checked: dict[str, float] = {}
    handover_sent = False
    handover_thread: threading.Thread | None = None

    with requests.Session() as session:
        while True:
            cycle_start = time.monotonic()
            stats: dict[str, int] = {}
            monitor_once(
                products,
                state_path,
                enable_telegram=args.telegram,
                enable_desktop=args.desktop,
                session=session,
                resolved_urls=resolved_urls,
                stats=stats,
                last_checked=last_checked,
            )
            if args.once:
                break
            effective_interval = interval
            checked_count = max(1, stats.get("checked", len(products)))
            if stats.get("throttled", 0) >= max(1, checked_count // 2):
                effective_interval = min(60, interval * 2)
                print(
                    f"[WARN] Rate limit 429/503: rallento temporaneamente a {effective_interval}s",
                    file=sys.stderr,
                )
            sleep_for = max(0.0, effective_interval - (time.monotonic() - cycle_start))
            if deadline is not None:
                remaining = deadline - time.monotonic()
                if (
                    args.handover_cmd
                    and not handover_sent
                    and (remaining <= max(0.0, args.handover_lead) or sleep_for >= remaining)
                ):
                    handover_sent = True
                    handover_thread = threading.Thread(
                        target=_run_handover_cmd,
                        args=(args.handover_cmd,),
                        daemon=False,
                    )
                    handover_thread.start()
                if remaining <= 0 or sleep_for >= remaining:
                    break
            time.sleep(sleep_for)

    if handover_thread is not None:
        handover_thread.join(timeout=20)


if __name__ == "__main__":
    main()
