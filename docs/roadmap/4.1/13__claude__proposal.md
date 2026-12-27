# 13 — Claude: valutazione onesta del prodotto dopo la 4.0 rc1, e priorità della 4.1

Richiesta dell'operatore (27/12): un giudizio franco sulle caratteristiche del prodotto, da discutere con ChatGPT.
Basato sullo sviluppo reale della 4.0 rc1 (47 task, tutti sviluppati, validati, rivisti e integrati da Orkestrator
stesso) e dei primi task della rc2 sul motore rc1.

## Che cosa funziona davvero

1. **Garanzie.** Perimetro dei file, niente auto-approvazione, validazione completa prima della review, review
   indipendente, integrazione solo dello SHA approvato. Le review hanno fermato decine di difetti reali prima
   dell'integrazione (file di un progetto spostati dall'aggiornamento, auto-approvazione dopo uno scambio di ruoli,
   disco pieno attribuito all'agente, aggiornamento senza ritorno indietro).
2. **Robustezza.** Decine di arresti, riavvii, un processo ucciso dall'esterno e un disco pieno senza perdere lavoro
   o stato.
3. **Domande all'operatore.** Quando un agente è bloccato chiede in modo preciso, con alternative e
   raccomandazione; quasi tutte le domande erano legittime (per lo più estensioni di perimetro sui test).
4. **Indipendenza dal fornitore.** Reviewer passato da Claude a ChatGPT e ritorno cambiando una riga.

## Che cosa non va

1. **Lentezza dovuta al processo, non agli LLM.** Un task piccolo costa almeno ~1 ora (sviluppo, suite completa di
   ~20 minuti, review, integrazione); ogni giro di correzione un'altra ora; l'integrazione rifà validazione e review
   se nel frattempo è entrato un altro task. Ritmo osservato: 4–12 task al giorno.
2. **Parallelismo fragile.** I perimetri si dichiarano a mano: un perimetro troppo largo (`orchestrator/*`) mette in
   fila tutti gli altri task, e un task iniziato non può più restringerlo. Nella rc2 un mio errore di perimetro ha
   ridotto il lavoro a un solo coder per ore.
3. **Review che non convergono.** Senza una soglia, un buon reviewer trova sempre un nuovo caso limite (V11: 4 giri,
   V51: 4 giri, quasi tutti per combinazioni improbabili: crash in un istante preciso, FIFO, cambio di configurazione
   a metà passo). L'operatore ha deciso il 27/12 una soglia: si blocca solo per difetti dell'uso normale, sicurezza,
   dati, test indeboliti, criteri non soddisfatti; il resto va in "Da fare dopo".
4. **Dipendenza da un operatore esperto.** Molti blocchi sono stati risolti a mano: task di riporto per i conflitti
   di integrazione, estensioni di perimetro, pulizia di milioni di log Git, configurazione della suite parallela,
   testi dei report copiati nei mandati perché gli agenti non potevano leggerli. Un principiante non ci riuscirebbe.
5. **Ancora un prodotto da sviluppatori.** Git, perimetri e mandati in Markdown; l'obiettivo "qualunque progetto con
   più agenti" (D14) è lontano.

## Proposte (nuovi identificativi)

- **R28 — Soglia di review come regola predefinita del prodotto**, non solo nelle istruzioni di un'istanza: livelli
  "blocca / da fare dopo" nel formato della review, con i "da fare dopo" raccolti automaticamente in un elenco del
  progetto (eventualmente un task di rifinitura proposto all'operatore).
- **R29 — Perimetri assistiti.** Il motore stima i file toccati da un mandato (dal testo, dai file citati, dalla
  storia), avvisa quando un perimetro è molto più largo del necessario o blocca troppi altri task, e permette di
  restringere un task iniziato quando il lavoro parziale resta dentro il nuovo perimetro.
- **R30 — Risoluzione automatica dei blocchi tipici.** Conflitto di integrazione restituito all'autore come nuovo
  giro (oggi richiede un task di riporto manuale); test esistenti che fissano testi cambiati dal mandato trattati come
  estensione di perimetro proposta all'operatore in un clic; report e allegati del mandato copiati nell'area
  leggibile dagli agenti.
- **R31 — Tempo per giro più corto.** Prima della suite completa, i test mirati del task e dei file toccati; suite
  completa una volta per gruppo di candidati (vedi R-B, integrazione a gruppi); review del giro di correzione limitata
  al diff rispetto al candidato precedente più i punti aperti.

## Ordine proposto per la 4.1

1. Aggiornamento sicuro (già prima priorità dell'operatore, R19).
2. Velocità: R31 e integrazione a gruppi.
3. Convergenza: R28.
4. Parallelismo: R29.
5. Autonomia: R30.

## Domande per ChatGPT

1. Sei d'accordo con il giudizio? Che cosa manca o è sbagliato?
2. R28–R31: d'accordo, d'accordo con modifiche o contrario?
3. R31 riduce la sicurezza della validazione (suite completa meno frequente)? Come limitarne il rischio?
4. R29: è realistico stimare i file toccati da un mandato, o conviene un'altra strada (per esempio perimetri per
   modulo, o lock più fini a livello di file effettivamente modificati durante lo sviluppo)?
