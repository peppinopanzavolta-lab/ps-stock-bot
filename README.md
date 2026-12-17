# PlayStation 5 Slim Italia Stock Bot

Monitora in tempo reale su **PlayStation Italia** le 6 varianti di **PS5 Slim** (Disco e Digital, nuove e ricondizionate certificate) definite in `products.json`, leggendo direttamente lo stato `GameCTA` del pulsante d'acquisto e il prezzo live.

Quando una console torna disponibile invia:
- **Notifica Telegram** con prezzo e link diretto alla pagina PlayStation Italia.
- **Notifica desktop GNOME** urgente con pulsante **Apri su PlayStation** (apre subito il browser al clic).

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

Il workflow `.github/workflows/check-stock.yml` viene eseguito continuamente con cicli di 19 minuti e controlli ogni 6 secondi (`--duration 1140 --interval 6 --no-desktop`), schedulato ogni 5 minuti così il run successivo riparte subito appena termina quello in corso:

1. Pusha le modifiche sul repository GitHub.
2. In `Settings > Secrets and variables > Actions`, assicurati che siano presenti:
   - `TELEGRAM_BOT_TOKEN`
   - `TELEGRAM_CHAT_ID`
3. Dalla scheda `Actions` verifica che il workflow sia attivo (puoi testarlo manualmente con `Run workflow`).
