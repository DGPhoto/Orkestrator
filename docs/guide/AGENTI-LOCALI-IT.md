# Agenti AI che girano sul tuo computer

Orkestrator può lavorare con un modello AI che gira sul tuo computer, o su un server della tua organizzazione, invece
che con un servizio cloud. Questa guida dice come configurarlo e che cosa aspettarsi. Presuppone che tu abbia già un
progetto: altrimenti comincia da `GUIDA-RAPIDA-IT.md`. La stessa guida esiste in inglese: `LOCAL-AGENTS-EN.md`.

Servono tre cose:

1. un **server del modello**, per esempio Ollama o LM Studio, che fa girare il modello;
2. un **programma di sviluppo** che usa il modello, modifica i file ed esegue comandi. Il solo server del modello non
   può farlo;
3. le impostazioni dei due agenti in `project.json`.

<!-- section: models -->
## 1. Quale modello e quale hardware

| Dimensione del modello | Adatto a |
|---|---|
| Piccolo, 7–14 miliardi di parametri | Solo task piccoli e ben definiti: pochi file, una richiesta chiara, test già esistenti |
| Da circa 30 miliardi di parametri in su | Uso serio |

- Per un modello da circa 30 miliardi di parametri serve una GPU con 24 GB di memoria o più, oppure un server interno
  compatibile con l'interfaccia OpenAI.
- Un modello che non entra nella memoria della GPU può funzionare lo stesso, ma molto più lentamente.
- Imposta un contesto ampio sul server del modello. Deve contenere le istruzioni, i file e i risultati dei test. Se
  il contesto è troppo piccolo, il modello può perdere parte della richiesta senza dare errori.
- Più grande non vuol dire garantito: prova il tuo modello su un task piccolo prima di dargli lavoro vero.

<!-- section: reviewer -->
## 2. Usa un modello forte come reviewer

Consigliamo un modello forte come reviewer, anche quando l'autore è locale. È il reviewer che deve accorgersi degli
errori dell'autore, e un modello piccolo spesso approva un lavoro sbagliato.

Se il reviewer forte è un servizio cloud, il codice che controlla **esce dal tuo computer**: vedi la sezione 5. Se
questo non è accettabile, usa il modello locale più forte che riesci a far girare, scrivi buoni test e leggi tu stesso
le modifiche.

<!-- section: example -->
## 3. L'esempio

`examples/local-agents/project.json` è un esempio completo con due agenti locali:

| Agente | Adattatore | Ruolo | Programma |
|---|---|---|---|
| `local-goose` | `command` | Autore | Goose, un programma di sviluppo, con un modello in Ollama |
| `local-codex` | `codex` | Reviewer | Codex CLI con `--oss`, con un modello in Ollama |

1. Installa il server del modello e i due programmi, e scarica i due modelli.
2. Copia `agents`, `roles` ed `env` dall'esempio nel `project.json` del tuo progetto. Non copiare il repository: il
   suo indirizzo non è reale.
3. Scrivi i nomi dei tuoi modelli in `model`. Quelli dell'esempio sono solo un punto di partenza: il reviewer ha circa
   20 miliardi di parametri, quindi usane uno più forte se puoi.
4. Prova ogni programma a mano, fuori da Orkestrator, con una richiesta breve. Le opzioni cambiano da una versione
   all'altra: confronta i comandi con `codex exec --help` e `goose run --help`.
5. Dai al progetto un solo task piccolo e controlla il risultato prima di continuare.

Con LM Studio scrivi `lmstudio` al posto di `ollama` dopo `--local-provider`.

Per usare un altro programma con l'adattatore `command`, il programma deve:

- ricevere la richiesta sullo standard input (o da un file: usa `"input": "file"` e `{prompt_file}` nel comando);
- modificare i file nella cartella corrente senza fare domande;
- finire con la risposta finale indicata nella richiesta.

Mantieni queste parti dell'agente `local-codex`:

- `--oss` in **ogni** comando, anche in `recover_code` e `recover_review`. Questi due chiedono di nuovo una risposta che
  non si è potuta leggere. Senza di loro Orkestrator usa un comando Codex standard, senza `--oss`, che può andare nel
  cloud.
- `"sessions_dir": ""`. Altrimenti i limiti di un abbonamento cloud a Codex sullo stesso computer fermano anche
  l'agente locale.

La creazione guidata del progetto non propone agenti locali, e il Planner non può usare un reviewer locale per
preparare la bozza di un piano.

<!-- section: limits -->
## 4. Tempo e regole

- Un agente locale non ha **nessuna quota d'uso**, quindi Orkestrator non aspetta mai che un limite d'uso si azzeri. Se
  il server del modello è spento o occupato, può comunque aspettare e riprovare.
- Ha un **tempo massimo** per ogni sessione, come tutti gli altri agenti: `timeout_seconds`, 3600 secondi nell'esempio.
  Raggiunto il limite, la sessione viene fermata. Se il modello è lento, prima assegnagli task più piccoli, poi più tempo.
- I due modelli possono non entrare insieme nella memoria della GPU. Il server allora ne carica uno alla volta, e
  serve più tempo.
- Le **regole restano uguali**: nessun agente approva il proprio lavoro, ogni task modifica solo i file consentiti e i
  controlli del progetto devono passare.
- L'adattatore `command` non isola il programma: sul tuo computer può fare ciò che può fare il tuo utente. Orkestrator
  controlla i file del task dopo.

<!-- section: privacy -->
## 5. Il codice resta su questo computer?

**Solo se tutti gli agenti configurati e il server del modello girano su questo computer.** Un solo agente locale non
basta.

- **Se usi anche un agente cloud, il codice non resta solo su questo computer.** Vale per qualsiasi ruolo: autore,
  reviewer, secondo reviewer o riserva. Un agente cloud riceve il codice dei task su cui lavora, compreso quello
  scritto da un agente locale.
- Se il server del modello è su un altro computer, il codice va su quel computer.
- Alcuni server offrono anche modelli che girano nel cloud. Controlla che il modello scelto sia davvero scaricato.
- Le variabili `OLLAMA_HOST` e `CODEX_OSS_BASE_URL` possono mandare le richieste a un altro computer. Controllale.
- Gli strumenti dell'agente, come la ricerca sul web o i collegamenti esterni, possono mandare fuori dei dati. Lo
  stesso vale per le statistiche d'uso del programma: controlla le sue impostazioni.
- Orkestrator manda il lavoro al repository Git del progetto. Se è su GitHub, il codice va lì.

Orkestrator non controlla nessuna di queste cose al posto tuo.

<!-- section: logs -->
## 6. Log

I log restano su questo computer, nella cartella `logs` dell'istanza del progetto. Possono contenere le richieste, le
risposte e parti del codice. Anche i programmi di sviluppo e i server del modello possono tenere log propri. Leggi i
log prima di mandarli a qualcuno, e ricordati di loro quando elimini un progetto.

<!-- section: network -->
## 7. Chi può raggiungere il server del modello

Il server del modello deve ascoltare **solo su questo computer** (`127.0.0.1`) **o su una rete fidata**.

- Molti server del modello non chiedono una password. Chi può raggiungere il server può usarlo.
- Non impostare l'indirizzo `0.0.0.0` se non ti serve: apre il server a tutte le reti a cui è collegato il computer.
- Per un server interno, limita l'accesso con un firewall o una VPN e usa una connessione cifrata.
- Non aprire mai la sua porta verso Internet.
