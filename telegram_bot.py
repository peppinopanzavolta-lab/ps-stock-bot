import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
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


def extract_product_status(html: str) -> tuple[str, str | None]:
    """Extract PlayStation availability and price from the GameCTA block."""
    soup = BeautifulSoup(html, "html.parser")
    cta = soup.find(attrs={"data-mfe-name": "ctaWithPrice"})

    if cta is not None:
        prev = cta.find_previous_sibling("script")
        if prev and prev.string:
            try:
                payload = json.loads(prev.string)
            except json.JSONDecodeError:
                payload = None
            if isinstance(payload, dict) and isinstance(payload.get("cache"), dict):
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


def check_product(session: requests.Session, url: str) -> dict:
    response = session.get(url, headers=DEFAULT_HEADERS, timeout=15)
    response.raise_for_status()
    status, price = extract_product_status(response.text)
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
                "open=Apri su PlayStation",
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


def _format_telegram_restock(name: str, price: str | None, url: str) -> str:
    lines = [f"🎮 RESTOCK PS5 ITALIA: {name}"]
    if price:
        lines.append(f"💰 Prezzo: {price}")
    lines.append(f"🛒 Apri su PlayStation:\n{url}")
    return "\n".join(lines)


def _check_with_cache(
    session: requests.Session,
    product: dict,
    target_url: str,
) -> dict:
    try:
        return check_product(session, target_url)
    except requests.HTTPError as exc:
        status_code = exc.response.status_code if exc.response is not None else None
        if status_code in {404, 410} and target_url != product["url"]:
            return check_product(session, product["url"])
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
) -> dict:
    raw_state = load_state(state_path)
    configured_names = {product["name"] for product in products}
    new_state = {name: value for name, value in raw_state.items() if name in configured_names}

    owns_session = session is None
    active_session = session or requests.Session()
    results: dict[str, dict] = {}
    if stats is not None:
        stats.setdefault("failures", 0)
        stats.setdefault("throttled", 0)

    try:
        max_workers = min(6, max(1, len(products)))
        with ThreadPoolExecutor(max_workers=max_workers) as executor:
            future_map = {}
            for product in products:
                name = product["name"]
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

    for product in products:
        name = product["name"]
        result = results.get(name)
        if result is None:
            continue

        status = result["status"]
        price = result["price"]
        final_url = result["final_url"]
        previous = new_state.get(name)
        prev_status = previous.get("status") if isinstance(previous, dict) else previous

        if status == "available" and prev_status != "available":
            if telegram_ready:
                try:
                    send_telegram(_format_telegram_restock(name, price, final_url))
                except requests.RequestException as exc:
                    print(f"[WARN] Invio Telegram fallito per {name}: {exc}", file=sys.stderr)
            if enable_desktop:
                body = (
                    f"Prezzo: {price}\nClicca 'Apri su PlayStation' per acquistare."
                    if price
                    else "Disponibile su PlayStation Italia! Clicca 'Apri su PlayStation'."
                )
                send_desktop_notification(f"RESTOCK PS5: {name}", body, final_url)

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
            )
            if args.once:
                break
            effective_interval = interval
            if stats.get("throttled", 0) >= max(1, len(products) // 2):
                effective_interval = min(60, interval * 2)
                print(
                    f"[WARN] PlayStation ha risposto 429/503: rallento temporaneamente a {effective_interval}s",
                    file=sys.stderr,
                )
            sleep_for = max(0.0, effective_interval - (time.monotonic() - cycle_start))
            if deadline is not None:
                remaining = deadline - time.monotonic()
                if remaining <= 0 or sleep_for >= remaining:
                    break
            time.sleep(sleep_for)


if __name__ == "__main__":
    main()
