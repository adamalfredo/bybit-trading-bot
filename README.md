# Bybit Trading Bot

Sistema dual-bot per trading di futures Bybit in modalita hedge:
- **Bot LONG** (main-pullback.py): breakout 4h con filtro daily e trailing ATR per default
- **Bot SHORT** (main-short-pullback.py): strategia esistente, non modificata dal breakout LONG

I due bot operano in parallelo su Railway come servizi indipendenti.

---

## Deploy su Railway

### Servizio LONG
- **Build command:** pip install -r requirements.txt
- **Start command:** python main-pullback.py

### Servizio SHORT
- **Build command:** pip install -r requirements.txt
- **Start command:** python main-short-pullback.py

Se Bybit rifiuta l'impostazione dello stop o il fill supera lo stop previsto, il bot richiede una chiusura di emergenza e mantiene la posizione monitorata finché Bybit non ne conferma la chiusura. Se la richiesta fallisce viene inviato un avviso Telegram.

All'avvio i bot recuperano tutte le pagine delle posizioni Bybit prima di consentire nuovi ingressi. Se il recupero fallisce, avvisano su Telegram e riprovano; finché non riesce, anche la gestione locale delle posizioni resta ferma. Se una posizione recuperata non ha stop e Bybit rifiuta di impostarlo, viene richiesta una chiusura di emergenza.

Gli ordini di ingresso includono uno stop su Bybit e un identificativo del bot. Un'esecuzione parziale fa richiedere la cancellazione del residuo; il fallback market parte solo dopo la conferma dello stato finale senza fill. Se lo stato resta incerto, il bot avvisa e sospende nuovi ingressi finché non è verificabile. Al riavvio annulla e riconcilia gli ordini di ingresso ancora aperti con il proprio identificativo, senza toccare quelli manuali. Un fill confermato viene registrato solo dopo aver verificato quantità e prezzo della posizione.

Se la quantità arrotondata scende sotto i minimi Bybit, l'ingresso viene saltato senza aumentare la dimensione. Un rifiuto esplicito per valore minimo insufficiente viene registrato senza attendere la riconciliazione di un ordine non creato.

### Variabili d ambiente (identiche per entrambi i servizi)

| Variabile | Descrizione |
|---|---|
| BYBIT_API_KEY | API key Bybit |
| BYBIT_API_SECRET | API secret Bybit |
| BYBIT_ACCOUNT_TYPE | UNIFIED (default) |
| BYBIT_TESTNET | 	rue per testnet, alse per produzione |
| TELEGRAM_TOKEN | Token bot Telegram per notifiche |
| TELEGRAM_CHAT_ID | Chat ID Telegram |
| PYTHONUNBUFFERED | 1 (obbligatorio per log in tempo reale su Railway) |
| TZ | Etc/UTC (timestamp coerenti) |

---

## Strategia

### LONG breakout (default)

Il LONG cerca la rottura del massimo delle 20 candele 4h precedenti, con
close > EMA20 > EMA50 e RSI tra 55 e 78. Il close daily precedente deve
essere sopra EMA50, con EMA50 crescente rispetto a cinque giorni prima.
Il segnale deve riferirsi all'ultima candela 4h chiusa; dati daily non aggiornati
impediscono l'ingresso. Il prezzo live deve rispettare il limite di drift di 0,25R.

Lo stop iniziale e il minimo delle ultime 20 candele 4h, meno 1 ATR.
Dopo una chiusura ad almeno 1R, il trailing segue il massimo raggiunto meno
2 ATR, senza abbassare lo stop. Il bot richiede la chiusura dopo 24 candele 4h;
non imposta un take profit fisso o parziale per il breakout. Restano attivi
i limiti di rischio e lo stop su Bybit. Il trailing dipende dal bot e dai dati
di mercato disponibili; lo stop su Bybit resta la protezione in caso di problemi.
I risultati storici sono esplorativi e non garantiscono profitti futuri.

Per tornare alla mean reversion LONG impostare `LIVE_STRATEGY_MODE=mean_reversion`
nel solo servizio LONG. `LONG_ENTRIES_ENABLED=true` abilita nuovi ingressi; se
non impostata, gli ingressi LONG sono in pausa. La strategia SHORT non cambia.

### Pullback legacy

Le descrizioni seguenti si riferiscono alla logica pullback legacy, non al
breakout LONG predefinito.

**Filtro daily** - seleziona sole coin con trend strutturale confermato:
- LONG: close > EMA50 + slope positiva + max 20% sopra EMA50
- SHORT: close < EMA50 + slope negativa + max 20% sotto EMA50

**Segnale 4h** - entry sulla reazione alla EMA20:
- LONG: pullback al supporto EMA20, candela verde che rimbalza sopra
- SHORT: bounce alla resistenza EMA20, candela rossa che rifiuta sotto

**Filtri segnale 4h (entrambi i bot):**
- RSI(14): 30-65 (LONG) / 35-65 (SHORT)
- Corpo candela >= 40% del range
- Volume >= 1.5x media 20 candele
- Close entro 3% dalla EMA20
- SL: sotto/sopra swing low/high ultime 3 barre + 0.3xATR

**Regime gate BTC:**
- Bot LONG: sempre attivo (filtro daily per coin e sufficiente)
- Bot SHORT: attivo solo quando BTC < EMA50 daily E slope EMA50 negativa; altrimenti idle automatico

**Exit:**
- SL iniziale + Ratchet floor fissi (>=15%->+7%lev ... >=500%->+465%lev)
- ATR trail dal massimo/minimo (2xATR), attivo dal primo ratchet
- Partial TP: 50% chiuso a +2R
- Time stop: chiude dopo 10 giorni se P&L < 10% lev
- Circuit breaker: blocca tutto se drawdown giornaliero > 3%

---

## Ratchet Table

| P&L lev | Floor garantito |
|---|---|
| >=15% | +7% |
| >=25% | +15% |
| >=40% | +25% |
| >=60% | +40% |
| >=80% | +60% |
| >=100% | +80% |
| >=125% | +100% |
| >=150% | +120% |
| >=175% | +148% |
| >=200% | +173% |
| >=250% | +223% |
| >=300% | +273% |
| >=400% | +370% |
| >=500% | +465% |

---

## MCP Server (VS Code Copilot)

ybit_mcp_server.py espone strumenti MCP per monitorare i bot direttamente da VS Code Copilot:
- get_bot_summary - equity, posizioni aperte, ultimi 10 trade, statistiche 7gg
- get_railway_status - stato deploy LONG e SHORT
- get_railway_logs - ultimi N log di un bot (bot: long o short)
- get_open_orders - ordini aperti su Bybit

Configurazione in .vscode/mcp.json.

---

## Roadmap

Vedere Roadmap.md per le migliorie segnali pendenti (da valutare dopo 20+ trade aggiuntivi):
1. [PRIORITA 1] Slope EMA20(4h) positiva - log DIAG-SLOPE gia attivo
2. [PRIORITA 2] Struttura pre-pullback: 2+ candele sopra EMA20 prima del ritocco
3. [PRIORITA 3] RSI min da 30 a 38
4. [PRIORITA 4] EMA_TOUCH_TOL da 1.2% a 0.5%

---

## Runner operativo (best strategy v2)

Il LONG usa `breakout` per default; il servizio SHORT mantiene il proprio default.
Per selezionare la mean reversion sul LONG impostare `LIVE_STRATEGY_MODE=mean_reversion`.

Per eseguire un dry run paper-ready con la configurazione vincente salvata in best_strategy_v2.json:

```bash
python run_best_strategy_v2.py
```

Il comando:
- carica automaticamente la famiglia e i parametri dal JSON vincitore,
- scarica dati 4h/daily dai simboli in universo,
- applica il regime gate long/short,
- calcola metriche per simbolo + aggregato,
- applica il gate GO/NO-GO,
- salva un report testuale in validation_v2_latest.txt,
- salva uno stato macchina-legibile in live_gate_status_v2.json.

Opzioni utili:

```bash
python run_best_strategy_v2.py --min-trades 50 --bars-4h 1500 --bars-d 350
python run_best_strategy_v2.py --symbols BTCUSDT ETHUSDT SOLUSDT
python run_best_strategy_v2.py --report-out my_latest_report.txt
python run_best_strategy_v2.py --status-out my_live_gate_status.json
```
