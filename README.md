# Waveshare Modbus RTU Relay — integrazione Home Assistant

[![Validate](https://github.com/GiuseppeP96/ha-waveshare-modbus-relay/actions/workflows/validate.yml/badge.svg)](https://github.com/GiuseppeP96/ha-waveshare-modbus-relay/actions/workflows/validate.yml)
[![HACS Custom](https://img.shields.io/badge/HACS-Custom-41BDF5.svg)](https://hacs.xyz/)

Integrazione per le schede relè e I/O **Waveshare Modbus RTU** su RS485. Si sceglie il modello e l'indirizzo: l'integrazione crea uno switch per ogni relè o uscita, un sensore binario per ogni ingresso digitale e, sui modelli con ingressi, la modalità con cui ogni uscita segue il proprio ingresso.

La conformità alla [Integration Quality Scale](https://contributors.home-assistant.io/core/quality-scale/rules/) di Home Assistant fino al livello **Platinum** è documentata regola per regola in [`quality_scale.yaml`](custom_components/waveshare_modbus_relay/quality_scale.yaml).

**Collaudata sul campo** su un impianto reale. La mappa dei registri proviene dal wiki Waveshare (protocollo di sviluppo V3): alla prima installazione di un modello conviene verificare uscite, ingressi e modalità prima di collegare carichi critici.

## Dispositivi supportati

| Modello | Uscite | Ingressi | Modalità di controllo | Wiki |
|---|---|---|---|---|
| Modbus RTU Relay (D) | 8 relè | 8 DI isolati | sì | [link](https://www.waveshare.com/wiki/Modbus_RTU_Relay_(D)) |
| Modbus RTU Relay | 8 relè | — | — | [link](https://www.waveshare.com/wiki/Modbus_RTU_Relay) |
| Modbus RTU IO 8CH | 8 DO | 8 DI | sì | [link](https://www.waveshare.com/wiki/Modbus_RTU_IO_8CH) |

Tutti usano la stessa mappa: uscite come coil da 0x0000 (FC01 lettura, FC05 scrittura), ingressi come discrete input da 0x0000 (FC02), modalità di controllo nei registri 0x1000–0x1007 (FC03/FC06), versione firmware nel registro 0x8000, impulso temporizzato con FC05 su 0x0200–0x0207. Altri modelli Waveshare con questa mappa si aggiungono con una riga in [`models.py`](custom_components/waveshare_modbus_relay/models.py); le versioni a 16 o 32 canali e i moduli analogici non sono supportati.

## Casi d'uso

- Comando di carichi (pompe, valvole, illuminazione, consensi a macchine) da Home Assistant e dalle automazioni.
- Lettura di contatti puliti o tensioni (allarmi, stati di macchina, pulsanti, finecorsa).
- Logica locale senza Home Assistant: con la modalità «collegata», «toggle» o «fronte» un ingresso comanda direttamente la sua uscita, anche se Home Assistant o la rete sono fermi.
- Replica di uscite e ingressi su un Home Assistant remoto tramite il mirror MQTT, senza VPN.

## Prerequisiti

- Home Assistant 2026.12.0 o successivo.
- Collegamento RS485: adattatore USB/seriale sull'host di Home Assistant, oppure un convertitore Ethernet/RS485 (Modbus TCP o RTU su TCP).
- Indirizzo e velocità della scheda (fabbrica: indirizzo 1, 9600 baud, 8N1). Ogni dispositivo sulla stessa linea deve avere un indirizzo diverso.

## Installazione

1. HACS → menu ⋮ → **Repository personalizzati** → `https://github.com/GiuseppeP96/ha-waveshare-modbus-relay`, categoria **Integrazione**.
2. Installa «Waveshare Modbus RTU Relay» e riavvia Home Assistant.
3. **Impostazioni → Dispositivi e servizi → Aggiungi integrazione → Waveshare Modbus RTU Relay.**

In alternativa copia `custom_components/waveshare_modbus_relay` in `config/custom_components` e riavvia.

### Parametri di configurazione

| Campo | Descrizione |
|---|---|
| Nome | Nome del dispositivo in Home Assistant. |
| Modello | Determina quanti relè/uscite e ingressi vengono creati. |
| Indirizzo Modbus | Indirizzo della scheda, 1–247. |
| Tipo di connessione | `serial` (RS485 diretto), `tcp` (Modbus TCP) oppure `rtu_tcp` (frame RTU su TCP, tipico dei convertitori seriali). |
| Porta seriale, velocità | Solo per `serial`: per esempio `/dev/ttyUSB0`, 4800–115200 baud. Parità N, 8 bit, 1 stop. |
| Host, porta TCP | Solo per `tcp` e `rtu_tcp`. |

Prima di creare la voce l'integrazione legge una volta uscite e ingressi, **senza scrivere nulla**: se la scheda non risponde compare «impossibile comunicare», se risponde ma rifiuta la lettura compare «verifica il modello». La stessa scheda (connessione e indirizzo) non può essere configurata due volte.

### Opzioni

**Impostazioni → Dispositivi e servizi → Waveshare Modbus RTU Relay → Configura:**

- **Polling**: intervallo di lettura di uscite e ingressi, 1–3600 s (predefinito 2 s).
- **Mirror MQTT**: vedi la sezione dedicata.

**Riconfigura** (menu ⋮ della voce) permette di cambiare nome, modello, indirizzo e connessione senza eliminare la voce.

## Entità e funzionamento

- **Relè N** (o **Uscita N** sull'IO 8CH): switch. Ogni comando usa FC05 ed è seguito dalla rilettura delle uscite: se l'uscita non cambia compare un errore. Lo stato mostrato è sempre quello letto dalla scheda, anche quando l'uscita è cambiata per un ingresso.
- **Ingresso N**: sensore binario, acceso quando l'ingresso è attivo.
- **Modalità uscita N** (solo modelli con ingressi, categoria configurazione):

  | Modalità | Comportamento | Comandi da Home Assistant |
  |---|---|---|
  | Normale | L'uscita risponde solo ai comandi (impostazione di fabbrica). | sì |
  | Collegata | L'uscita copia lo stato del suo ingresso. | no: il comando viene rifiutato con un errore |
  | Toggle | Ogni impulso sull'ingresso inverte l'uscita. | sì |
  | Fronte | Ogni cambio di livello dell'ingresso inverte l'uscita. | sì |

  La modalità è salvata nella scheda, quindi resta attiva anche senza Home Assistant. Lo switch mostra la modalità nell'attributo `control_mode`.
- **Aggiornamento dati**: a ogni intervallo una richiesta per le uscite e una per gli ingressi. Modalità e firmware vengono letti all'avvio e poi ogni 30 cicli; una modalità cambiata con un altro strumento appare quindi entro 30 cicli. All'avvio di Home Assistant l'integrazione **non scrive nulla** sulle uscite.
- **Linea condivisa**: più schede, collector di temperatura e gateway Aermec sulla stessa porta seriale o dietro lo stesso convertitore condividono una sola connessione e si alternano richiesta per richiesta, anche se appartengono a integrazioni diverse.
- Se la scheda non risponde tutte le entità diventano non disponibili; l'evento viene registrato una volta nel log, e una volta al ritorno. Dopo 5 letture consecutive fallite compare una **riparazione** («non risponde» o «rifiuta la lettura»), che sparisce da sola alla prima lettura riuscita.
- **Diagnostica** scaricabile dal menu del dispositivo, con host, porta seriale e dati MQTT oscurati. La versione firmware compare nelle informazioni del dispositivo.

## Azioni

### `waveshare_modbus_relay.pulse`

Accende un relè o un'uscita per la durata indicata; è la scheda a spegnerlo, quindi l'impulso termina anche se Home Assistant si ferma nel frattempo.

| Campo | Descrizione |
|---|---|
| `entity_id` | Uno o più switch di questa integrazione. |
| `duration` | Secondi, da 0,1 a 3276,7, a passi di 0,1. |

Non è disponibile per le uscite in modalità collegata. L'integrazione non fornisce condizioni o trigger propri: si usano quelli standard di switch e sensori binari.

## Esempi di automazione

Apertura cancello con un impulso di 1 secondo:

```yaml
automation:
  - alias: "Apri cancello"
    triggers:
      - trigger: state
        entity_id: input_button.apri_cancello
    actions:
      - action: waveshare_modbus_relay.pulse
        target:
          entity_id: switch.quadro_rele_1
        data:
          duration: 1
```

Notifica quando scatta un allarme sull'ingresso 3:

```yaml
automation:
  - alias: "Allarme pompa"
    triggers:
      - trigger: state
        entity_id: binary_sensor.quadro_ingresso_3
        to: "on"
    actions:
      - action: notify.notify
        data:
          message: "Allarme pompa attivo"
```

## Mirror MQTT per un Home Assistant remoto (opzionale)

Da Opzioni → «Mirror MQTT» l'integrazione pubblica le proprie entità su un broker MQTT con TLS e accetta i comandi dal broker. Il funzionamento e i campi sono gli stessi delle altre integrazioni ([dettagli nel README del temperature collector](https://github.com/GiuseppeP96/ha-temperature-collector#mirror-mqtt-per-un-home-assistant-remoto-opzionale)). Per questa integrazione:

- Relè, uscite e ingressi vengono replicati; i relè si comandano anche dal cloud.
- Le **modalità di controllo non vengono replicate** e i comandi per esse dal broker sono ignorati: si cambiano solo in locale.
- L'azione «impulso» non è disponibile dal cloud.
- Le entità di diagnostica vengono replicate solo attivando «Replica le entità di diagnostica» nelle opzioni MQTT (questa integrazione per ora non ne ha).

## Limitazioni note

- Un ingresso che cambia e torna allo stato precedente tra due letture non viene visto: per pulsanti molto brevi usa le modalità «toggle» o «fronte», che la scheda gestisce da sola.
- Indirizzo, velocità e parità della scheda non sono modificabili dall'integrazione.
- La linea RS485 ammette un solo master: non usare in parallelo ESPHome, Node-RED o un BMS sulla stessa linea.
- Su una linea condivisa vale la velocità della prima voce caricata: tutti i dispositivi della linea devono usare la stessa.
- Le schede non sono rilevabili automaticamente: indirizzo e connessione vanno inseriti a mano.

## Risoluzione dei problemi

| Sintomo | Cosa controllare |
|---|---|
| «Impossibile comunicare» | Porta seriale, velocità, indirizzo, fili A/B invertiti, alimentazione, resistenza di terminazione su linee lunghe. |
| «Verifica il modello» / riparazione «rifiuta la lettura» | Modello errato (per esempio un modello con ingressi su una scheda senza) o indirizzo usato da un altro dispositivo. Usa **Riconfigura**. |
| Il relè non risponde e compare «modalità collegata» | L'uscita segue il suo ingresso: imposta «Normale», «Toggle» o «Fronte» nella modalità dell'uscita. |
| «La scheda non ha confermato il comando» | Il comando è arrivato ma l'uscita non è cambiata: controlla la modalità e l'alimentazione dei relè. |
| Ingressi lenti a cambiare | Riduci l'intervallo di polling nelle opzioni. |

Per segnalare un problema allega la diagnostica e il log con:

```yaml
logger:
  logs:
    custom_components.waveshare_modbus_relay: debug
    pymodbus: info
```

## Rimozione

1. **Impostazioni → Dispositivi e servizi → Waveshare Modbus RTU Relay →** menu ⋮ della voce **→ Elimina.** Le uscite restano nello stato in cui si trovano. Se il mirror MQTT è attivo, le entità vengono rimosse anche dall'Home Assistant remoto.
2. Per disinstallare il codice: HACS → Waveshare Modbus RTU Relay → **Rimuovi**, poi riavvia Home Assistant.

## Sviluppo

```sh
pip install -r requirements_test.txt
python -m mypy custom_components
python -m pytest --cov=custom_components/waveshare_modbus_relay
```

`modbus_line.py` e `cloud_mqtt.py` sono copie di [ha-shared](https://github.com/GiuseppeP96/ha-shared): si modificano lì e si copiano con `sync.sh`. La CI verifica che le copie siano identiche.
