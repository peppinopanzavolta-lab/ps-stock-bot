import json
from pathlib import Path
import subprocess
from unittest.mock import patch

import requests

from telegram_bot import (
    _run_handover_cmd,
    check_product,
    classify_status,
    extract_product_status,
    get_status,
    monitor_once,
)


def test_14_italian_store_products_configured():
    products_path = Path(__file__).with_name("products.json")
    products = json.loads(products_path.read_text(encoding="utf-8"))
    assert len(products) == 14
    stores = {product.get("store") for product in products}
    assert stores == {"PlayStation Italia", "Euronics", "MediaWorld", "Unieuro", "Amazon.it"}
    ps_products = [p for p in products if p.get("store") == "PlayStation Italia"]
    assert len(ps_products) == 6
    assert all("pdp-redirect" in product["url"] for product in ps_products)
    retailers = [p for p in products if p.get("store") != "PlayStation Italia"]
    assert len(retailers) == 8
    assert all(p.get("check_every") == 30 for p in retailers)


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

    def fake_check(_session, url, **_kwargs):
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
    assert resolved_urls["PS5 Slim Digital"] == new_direct_url


def test_euronics_parser():
    in_stock_html = """
    <script type="application/ld+json">
      {"@type":"Product","offers":{"@type":"Offer","price":"499.00","availability":"http://schema.org/InStock"}}
    </script>
    """
    out_stock_html = """
    <script type="application/ld+json">
      {"@type":"Product","offers":{"@type":"Offer","price":"549.00","availability":"http://schema.org/OutOfStock"}}
    </script>
    """
    assert extract_product_status(in_stock_html, "https://www.euronics.it/p.html") == ("available", "€499,00")
    assert extract_product_status(out_stock_html, "https://www.euronics.it/p.html") == ("unavailable", None)


def test_mediaworld_parser_blocks_third_party_scalpers():
    scalper_html = """
    <script>var state={"onlineStatus":"MP_OFFER"};</script>
    <script type="application/ld+json">
      {"@type":"Product","offers":{"@type":"Offer","price":1195.9,"availability":"https://schema.org/InStock","seller":{"@type":"Organization","name":"Acosolution"}}}
    </script>
    """
    mw_direct_html = """
    <script type="application/ld+json">
      {"@type":"Product","offers":{"@type":"Offer","price":549.99,"availability":"https://schema.org/InStock","seller":{"@type":"Organization","name":"MediaWorld"}}}
    </script>
    """
    assert extract_product_status(scalper_html, "https://www.mediaworld.it/it/product/p.html", max_price=720) == ("unavailable", None)
    assert extract_product_status(mw_direct_html, "https://www.mediaworld.it/it/product/p.html", max_price=720) == ("available", "€549,99")


def test_unieuro_parser():
    out_html = '<script>{"stock":{"stockLevel":0,"stockLevelStatus":"outOfStock"}}</script>'
    in_html = '<script>{"basePrice":{"formattedValue":"€ 549,99"},"stock":{"stockLevel":5,"stockLevelStatus":"inStock"}}</script>'
    assert extract_product_status(out_html, "https://www.unieuro.it/online/p") == ("unavailable", None)
    assert extract_product_status(in_html, "https://www.unieuro.it/online/p") == ("available", "€ 549,99")


def test_amazon_parser():
    oos_html = '<div id="outOfStock">Non disponibile</div>'
    amz_html = """
    <div id="corePrice_feature_div"><span class="a-offscreen">€549,99</span></div>
    <div id="merchantInfoFeature_feature_div">Venduto e spedito da Amazon</div>
    <input id="add-to-cart-button" type="submit"/>
    """
    scalper_html = """
    <div id="corePrice_feature_div"><span class="a-offscreen">€999,00</span></div>
    <div id="merchantInfoFeature_feature_div">Venduto da NegozioTerzo</div>
    <input id="add-to-cart-button" type="submit"/>
    """
    captcha_html = "<html><body>Inserisci i caratteri che vedi qui sotto api-services-support@amazon.com</body></html>"
    assert extract_product_status(oos_html, "https://www.amazon.it/dp/B0CLT54ZNZ", max_price=720) == ("unavailable", None)
    assert extract_product_status(amz_html, "https://www.amazon.it/dp/B0CLT54ZNZ", max_price=720) == ("available", "€549,99")
    assert extract_product_status(scalper_html, "https://www.amazon.it/dp/B0CLT54ZNZ", max_price=720) == ("unavailable", None)
    assert extract_product_status(captcha_html, "https://www.amazon.it/dp/B0CLT54ZNZ", max_price=720) == ("unknown", None)


def test_monitor_once_respects_check_every_throttling(tmp_path):
    state_path = tmp_path / "state.json"
    products = [
        {"name": "PS5 Fast", "store": "PlayStation Italia", "url": "https://www.playstation.com/1"},
        {"name": "Euronics Slow", "store": "Euronics", "check_every": 30, "url": "https://www.euronics.it/1"},
    ]
    last_checked: dict[str, float] = {}
    checked_urls: list[str] = []

    def fake_check(_session, url, **_kwargs):
        checked_urls.append(url)
        return {"status": "unavailable", "price": None, "final_url": url}

    with patch("telegram_bot.check_product", side_effect=fake_check):
        monitor_once(products, state_path, enable_telegram=False, last_checked=last_checked)
        monitor_once(products, state_path, enable_telegram=False, last_checked=last_checked)

    assert checked_urls == [
        "https://www.playstation.com/1",
        "https://www.euronics.it/1",
        "https://www.playstation.com/1",
    ]


def test_run_handover_cmd_handles_success_and_failure(capsys):
    ok_res = subprocess.CompletedProcess(args=["gh"], returncode=0, stdout="", stderr="")
    fail_res = subprocess.CompletedProcess(args=["gh"], returncode=1, stdout="", stderr="forbidden")

    with patch("telegram_bot.subprocess.run", return_value=ok_res):
        _run_handover_cmd("gh workflow run check-stock-b.yml --ref main")
    captured = capsys.readouterr()
    assert "Cambio turno avviato" in captured.out

    with patch("telegram_bot.subprocess.run", return_value=fail_res):
        _run_handover_cmd("gh workflow run check-stock-b.yml --ref main")
    captured = capsys.readouterr()
    assert "Cambio turno fallito" in captured.err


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
