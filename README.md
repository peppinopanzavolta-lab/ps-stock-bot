# PlayStation 5 Slim Italia Stock Bot

Monitora in tempo reale **PlayStation Italia**, **Euronics**, **MediaWorld**, **Unieuro** e **Amazon.it** per le **PS5 Slim** (Disco e Digital) definite in `products.json`, con filtro anti-bagarini su venditori terzi e cadenza di 5s/6s su PlayStation Italia e 30s sui retailer.

Quando una console torna disponibile invia:
- **Notifica Telegram** con negozio, prezzo e link diretto alla pagina prodotto.
- **Notifica desktop GNOME** urgente con pulsante **Apri negozio** (apre subito il browser al clic).

## Configurazione locale (PC acceso, ogni 5s)

1. Crea il bot con `@BotFather` su Telegram e copia il token.
2. Ottieni il tuo chat ID con `@userinfobot`.
3. Inserisci `TELEGRAM_BOT_TOKEN` e `TELEGRAM_CHAT_ID` nel file `.env`.
4. Testa le notifiche:

```bash
.venv/bin/python telegram_bot.py --test-desktop
.venv/bin/python telegram_bot.py --test-telegram
```

5. Avvia o riavvia il servizio in background `systemd --user`:

```bash
systemctl --user restart ps-stock-bot.service
systemctl --user status ps-stock-bot.service
```

## Copertura 24/7 a PC spento (GitHub Actions)

La copertura 24/7 usa una staffetta alternata tra due workflow (`.github/workflows/check-stock.yml` **Turno A** e `.github/workflows/check-stock-b.yml` **Turno B**), ciascuno in esecuzione per 55 minuti con controlli ogni 5 secondi su PlayStation Italia (30s sui retailer) e passaggio di consegne anticipato (`--handover-lead 20`) così il turno successivo si avvia mentre il precedente sta terminando (un solo worker attivo alla volta, zero buchi e `cron` ogni 15 minuti come backup):

1. Pusha le modifiche sul repository GitHub.
2. In `Settings > Secrets and variables > Actions`, assicurati che siano presenti:
   - `TELEGRAM_BOT_TOKEN`
   - `TELEGRAM_CHAT_ID`
3. Dalla scheda `Actions` verifica che il workflow sia attivo (puoi testarlo manualmente con `Run workflow`).
