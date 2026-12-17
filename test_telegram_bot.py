import json
from pathlib import Path
from unittest.mock import patch

import requests

from telegram_bot import (
    check_product,
    classify_status,
    extract_product_status,
    get_status,
    monitor_once,
)


def test_6_ps5_slim_products_configured():
    products_path = Path(__file__).with_name("products.json")
    products = json.loads(products_path.read_text(encoding="utf-8"))
    assert len(products) == 6
    assert all("pdp-redirect" in product["url"] for product in products)
    names = [product["name"] for product in products]
    assert any("Disco" in name for name in names)
    assert any("Digital" in name for name in names)
    assert any("Ricondizionata" in name for name in names)


def test_extract_product_status_available_ignores_i18n_script_strings():
    html = """
    <html><body>
      <script id="__NEXT_DATA__" type="application/json">
        {"translations":{"msgid_not_available_purchase":"Non disponibile per l'acquisto"}}
      </script>
      <script type="application/json">
        {
          "cache": {
            "GameCTA:ADD_TO_CART:ADD_TO_CART:SKU1": {
              "__typename": "GameCTA",
              "type": "ADD_TO_CART",
              "action": {"type": "ADD_TO_CART"},
              "local": {
                "ctaType": "purchase",
                "hideCta": false,
                "priceOrText": "€549,99"
              }
            }
          }
        }
      </script>
      <div data-mfe-name="ctaWithPrice">Aggiungi al carrello</div>
    </body></html>
    """
    status, price = extract_product_status(html)
    assert status == "available"
    assert price == "€549,99"


def test_extract_product_status_unavailable_gamecta():
    html = """
    <html><body>
      <script type="application/json">
        {
          "cache": {
            "GameCTA:UNAVAILABLE:OPEN_ERROR_DIALOG:SKU2": {
              "__typename": "GameCTA",
              "type": "UNAVAILABLE",
              "action": {"type": "OPEN_ERROR_DIALOG"},
              "local": {
                "hideCta": true,
                "priceOrText": "msgid_not_available_purchase"
              }
            }
          }
        }
      </script>
      <div data-mfe-name="ctaWithPrice">Non disponibile per l'acquisto</div>
    </body></html>
    """
    status, price = extract_product_status(html)
    assert status == "unavailable"
    assert price is None


def test_extract_product_status_fallback_ignores_script_tags():
    html = """
    <html><body>
      <script>var msg = "Non disponibile per l'acquisto";</script>
      <button>Aggiungi al carrello</button>
    </body></html>
    """
    status, price = extract_product_status(html)
    assert status == "available"
    assert price is None


def test_status_handles_different_available_wording():
    assert classify_status("Prodotto disponibile - Add to cart") == "available"


def test_status_handles_different_unavailable_wording():
    assert classify_status("Al momento non disponibile") == "unavailable"


def test_status_handles_exact_unavailable_purchase_wording():
    assert classify_status("Non disponibile per l'acquisto") == "unavailable"


def test_monitor_once_notifies_only_on_transition_to_available(tmp_path, monkeypatch):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "999999:valid-test-token")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "987654321")
    state_path = tmp_path / "state.json"
    products = [
        {"name": "PS5 Slim Digital", "url": "https://www.playstation.com/api/pdp-redirect/?id=1"},
    ]

    with (
        patch(
            "telegram_bot.check_product",
            return_value={
                "status": "available",
                "price": "€449,99",
                "final_url": "https://www.playstation.com/it-it/ps5/digital/",
            },
        ),
        patch("telegram_bot.send_telegram") as mock_tg,
        patch("telegram_bot.send_desktop_notification") as mock_desktop,
    ):
        monitor_once(products, state_path, enable_telegram=True, enable_desktop=True)
        assert mock_tg.call_count == 1
        assert "€449,99" in mock_tg.call_args.args[0]
        assert "https://www.playstation.com/it-it/ps5/digital/" in mock_tg.call_args.args[0]
        assert mock_desktop.call_count == 1
        assert mock_desktop.call_args.args[2] == "https://www.playstation.com/it-it/ps5/digital/"

        # Second check still available: should not re-notify
        monitor_once(products, state_path, enable_telegram=True, enable_desktop=True)
        assert mock_tg.call_count == 1
        assert mock_desktop.call_count == 1


def test_monitor_once_caches_redirect_url_and_recovers_on_404(tmp_path):
    state_path = tmp_path / "state.json"
    redirect_url = "https://www.playstation.com/api/pdp-redirect/?id=1"
    direct_url = "https://www.playstation.com/it-it/ps5/digital/"
    new_direct_url = "https://www.playstation.com/it-it/ps5/digital-v2/"
    products = [{"name": "PS5 Slim Digital", "url": redirect_url}]
    resolved_urls: dict[str, str] = {}
    calls: list[str] = []

    def fake_check(_session, url):
        calls.append(url)
        if len(calls) == 1:
            return {"status": "unavailable", "price": None, "final_url": direct_url}
        if len(calls) == 2:
            return {"status": "unavailable", "price": None, "final_url": direct_url}
        if len(calls) == 3 and url == direct_url:
            resp = requests.Response()
            resp.status_code = 404
            raise requests.HTTPError("404 Not Found", response=resp)
        return {"status": "unavailable", "price": None, "final_url": new_direct_url}

    with patch("telegram_bot.check_product", side_effect=fake_check):
        monitor_once(products, state_path, enable_telegram=False, resolved_urls=resolved_urls)
        monitor_once(products, state_path, enable_telegram=False, resolved_urls=resolved_urls)
        monitor_once(products, state_path, enable_telegram=False, resolved_urls=resolved_urls)

    assert calls == [redirect_url, direct_url, direct_url, redirect_url]
    assert resolved_urls["PS5 Slim Digital"] == new_direct_url


def test_live_in_stock_item_returns_available_with_price():
    with requests.Session() as session:
        result = check_product(
            session,
            "https://www.playstation.com/it-it/accessories/dualsense-wireless-controller/buy-now/",
        )
    assert result["status"] == "available"
    assert result["price"] and "€" in result["price"]


def test_live_ps5_slim_page_returns_known_status():
    products_path = Path(__file__).with_name("products.json")
    products = json.loads(products_path.read_text(encoding="utf-8"))
    status = get_status(products[0]["url"])
    assert status in {"available", "unavailable"}
