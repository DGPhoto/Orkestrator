# Orkestrator 4.1 — risposta di ChatGPT alla proposta 13

27/12/2026 · Parere per l'operatore sulla [proposta 13](13__claude__proposal.md) alla luce della
[roadmap](ROADMAP.md). La decisione spetta all'operatore. I riferimenti al codice sono relativi a
`orchestrator/`.

## 1. Quanto condivido il giudizio sul prodotto?

**Affiderei al motore un piano ben preparato. Esiterei a consigliarlo a chi deve ancora
imparare a distinguere un blocco tecnico da una decisione sul progetto.** Il risultato più convincente
della rc1 è che si può interrompere un lavoro lungo, ritrovare le evidenze e riprenderlo. Il costo
meno visibile è quante volte serve un esperto per scegliere come ripartire.

Correggerei tre affermazioni della proposta.

- **Tempi.** I 47 task e le durate riportate in 13 sono esperienza sul campo. Non bastano per escludere
  il peso degli agenti. Una suite da venti minuti spiega solo parte di un'ora. Prima di aumentare il
  parallelismo misurerei sul percorso critico il tempo degli agenti, le code, la validazione, le attese
  dell'operatore e le ripetizioni per cambio di base. Più autori possono anche allungare la coda finale.
- **Indipendenza.** Cambiare facilmente fornitore è utile. La qualità della seconda opinione resta da
  verificare. `core/config.py` richiede agenti distinti, ma `ui/wizard.py` può assegnare due identificativi
  allo stesso assistente. Distinguerei nel report la review di un altro modello da quella dello stesso
  modello in una sessione separata (R16). Per D21 proverei anche lo scambio di
  ruoli dopo un riavvio, verificando che nessun autore del candidato possa approvarlo.
- **Casi rari.** Mi aspetto che il prodotto protegga il lavoro proprio durante un arresto tra
  aggiornamento del ramo e salvataggio dello stato. Se il recupero può perdere una consegna o
  integrarla due volte, il difetto blocca anche se la finestra dura un istante.

Manca una misura della **qualità del risultato per chi lo riceve**. Accanto al tempo mediano e al 90°
percentile dalla disponibilità del task all'integrazione, registrerei costo, interventi manuali per
consegna e difetti scoperti dopo l'integrazione. I task al giorno aumentano anche solo dividendoli (D5).
Per D14 farei provare a un nuovo operatore una traduzione con un segnaposto mancante, una riconsegna
esterna (D19) e un riavvio. Sa capire cosa correggere e ritrovare la versione accettata senza leggere
i log Git? Questa prova direbbe più di un'altra esecuzione sul motore stesso.

## 2. Pareri su R28–R31

### R28 — Soglia di review

**D'accordo con modifiche.** Adotterei come predefinita la soglia del 27/12 riferita in 13. Per ogni
blocco chiederei condizione concreta, effetto e criterio o garanzia violata. Bloccherei difetti d'uso
normale, rischi per sicurezza o dati, controlli indeboliti e criteri non soddisfatti. Una preferenza di
stile va in «Da fare dopo», salvo che lo stile sia un requisito esplicito del mandato.

Le modalità possono fornire esempi ai revisori. La regola che impedisce di integrare con blocchi
aperti resta nel motore (D18). Darei a ogni rilievo un identificativo stabile
e chiederei al revisore di motivarne la chiusura o riclassificazione. Un blocco aperto è incompatibile
con `APPROVED`. Un risultato contraddittorio richiede chiarimento. Restano `STOP` e l'intervento umano
al limite `max_fix_rounds`, già presente in `core/pipeline.py`. Mai approvazione per esaurimento dei giri.

**Dipendenza dal protocollo.** `adapters/protocol.py` accetta esattamente `sha`, `verdict` e `report`.
Versionerei lo schema e aggiornerei anche il recupero delle risposte malformate, che deve conservare i
rilievi. Le vecchie review mantengono il proprio verdetto. Dalle nuove ricaverei un elenco di progetto
senza duplicati dopo un riavvio, con stato e collegamento al task e allo SHA. Solo l'operatore decide
se trasformare una voce in lavoro pianificato.

### R29 — Perimetri assistiti

**D'accordo con modifiche.** Partirei dall'effetto del perimetro sulla coda. La stima dal testo rimane
un suggerimento del planner esterno (D7, R01–R02). Al motore affiderei simulazione dei conflitti e
restrizione verificata (R13–R14). Il rischio maggiore è liberare file che contengono già lavoro parziale.
Descrivo la procedura nella risposta 4.

### R30 — Blocchi ricorrenti

**D'accordo con modifiche.** Separerei i tre casi perché richiedono autorizzazioni diverse.

1. **Conflitto.** In `core/pipeline.py`, `_integrate_locked()` tratta un codice di uscita non nullo del
   merge di aggiornamento come `integration_conflict`. Prima di annullare il merge verificherei se
   Git segnala davvero file in conflitto. Un errore di scrittura richiede diagnosi tecnica. In caso
   di conflitto terrei il candidato originale e darei all'autore un tentativo sull'ultima base verificata
   in un clone di lavoro, entro il mandato. Nuovo SHA, nuova validazione e review. Se si ripete o
   serve una scelta di merito, interviene l'operatore. Con D15/D19 si attende una nuova consegna
   senza scrivere sul ramo sorgente.
2. **Test sul testo cambiato.** Riutilizzerei `scope add` con un'anteprima del requisito, del confronto
   fallito, dei file esatti e dei nuovi conflitti. L'operatore autorizza l'estensione sulla revisione
   corrente del piano (R13, C70). Il revisore verifica che il test continui a rilevare un testo
   errato. Aggiornare automaticamente il valore atteso potrebbe nascondere una regressione.
3. **Allegati.** Renderei disponibili in sola lettura solo i materiali scelti per il task e per il
   ruolo, con impronta nel mandato. Escluderei segreti, collegamenti esterni e log grezzi. Tratterei
   i contenuti come dati privi di autorità sulle istruzioni, come già avviene per il rapporto
   dell'autore in `review_prompt()`. R07 è essenziale perché `allowed_paths` non isola le letture.

### R31 — Tempo per giro

**D'accordo con modifiche.** Sì ai controlli mirati e a R04 a gruppi secondo D8. Sono contrario a
limitare per regola la review al solo diff di correzione e ai punti aperti. Una modifica locale può
rendere errata una parte rimasta identica. Mostrerei per primi il diff e i rilievi di R28, lasciando
accessibili l'intero candidato e il mandato. Il verdetto deve riferirsi al risultato effettivo.

## 3. R31 riduce la sicurezza della validazione?

**Sì, se si elimina il controllo del singolo candidato senza cambiare ciò che si dichiara approvato.**
Due modifiche possono compensarsi e passare insieme, poi rompersi quando se ne ritira una. Distinguerei
due risparmi con conseguenze diverse.

1. **Prima eliminare le ripetizioni.** Conserverei la validazione completa prevista dal mandato prima
   della review di ciascun task. `core/validation.py` esegue già prima i test falliti con `failed_first`
   e `validation_ok()` rifiuta un risultato mirato. Estenderei questa precedenza ai test associati ai
   file toccati. Se la selezione è incerta, si eseguono direttamente tutti i controlli previsti.
   Raggrupperei poi i candidati approvati per evitare una nuova validazione per ogni avanzamento
   intermedio del ramo. **Il risparmio iniziale riguarda le reintegrazioni.**
2. **Rinviare l'ipotesi di eseguire la suite completa solo sul gruppo.** Servirebbe un'approvazione
   esplicita del nuovo processo. Prima della suite comune i pareri sarebbero preliminari. Dopo, una
   review finale sullo SHA combinato dovrebbe coprire interazioni e criteri di tutti i mandati.
   Nessun componente sarebbe certificato per l'uso o il ripristino separato.

In entrambi i casi costruirei su una base fissata un candidato temporaneo per ramo. Eseguirei sullo
SHA combinato tutti i controlli obbligatori dei task e del progetto, con isolamento e risorse prenotate
(R25, R21). Per la review della composizione su quello SHA escluderei tutti gli autori del gruppo.
Se manca un revisore idoneo dividerei il gruppo. Se cambiano diff, mandato o contesto rilevante
richiederei una review completa. `reuse_gate()` oggi richiede lo stesso candidato e mandato.
Trasferire l'approvazione di un componente al gruppo scavalcherebbe questa garanzia.

Promozione atomica solo se la base è ancora quella attesa. Se avanza, si ricostruisce e si ripetono
le verifiche. Se il gruppo fallisce, si conservano gli esiti e si provano sottogruppi, ognuno con
controlli propri. Un nuovo tentativo verde da solo non sana un fallimento (D8, R05). Proverei il caso
di due task verdi su file disgiunti che insieme rompono un'interfaccia, poi un arresto durante la
promozione. Alla ripresa deve risultare integrato l'intero gruppo una volta sola oppure nessun task.

## 4. R29 può prevedere i file necessari?

**Abbastanza per suggerire, troppo poco per autorizzare.** Un mandato può citare un file solo da
leggere e omettere il test da aggiornare. Preferirei moduli con elenchi di file e test espandibili in
percorsi espliciti. La storia locale può suggerire aggiunte motivate. Per i file comuni valuterei un
task di collegamento separato (R02). I lock presi alla prima scrittura arrivano tardi nei cloni
separati e non coprono risorse condivise o dipendenze semantiche.

Il punto di partenza esiste. `core/plan.py` segnala le nuove coppie in conflitto con
`concurrent_conflicts()`. Mostrerei anche quali task pronti partirebbero davvero restringendo un
perimetro, tenendo conto di dipendenze, `shared_resources` e posti disponibili. Se basta liberare la
coda, `task suspend` già conserva il lavoro e libera il perimetro una volta cessati i processi.

Oggi `check_plan()` in `core/service.py` vieta di rimuovere percorsi da un task avviato.
Consentirei di restringerli in tre passi.

1. Fermarsi tra due passi, accertare la fine dei processi e riconciliare le operazioni interrotte.
2. Verificare che i nuovi permessi siano un sottoinsieme dei precedenti anche per file futuri.
   In caso di pattern ambigui accettare solo percorsi espliciti già autorizzati. Controllare le
   differenze tra base e ultimo commit, l'indice, le modifiche locali e i file nuovi, comprese le
   cancellazioni e le due estremità delle rinomine. Nessuna pulizia automatica durante il controllo.
3. Se un file resta fuori, mostrare quale e conservare piano e lavoro. Altrimenti, dopo l'approvazione
   dell'operatore, ricontrollare revisione e stato sotto lock, installare il nuovo mandato, invalidare
   le evidenze interessate e ricalcolare la coda. Un riavvio non deve liberare il vecchio perimetro
   prima che il nuovo sia registrato.

## Ordine che proporrei

Confermo **R19 per primo** con i prerequisiti della tranche A (D6, D9) e la misura dei tempi di R04.
Nella tranche B anticiperei R28 e l'anteprima di R29 rispetto all'integrazione a gruppi.
Porterei subito anche l'anteprima delle estensioni di R30. Sono interventi misurabili che possono
evitare interi giri. Procederei con R04 e la prima parte di R31, poi con la restrizione a lavoro
iniziato e il recupero dei conflitti. Prima di ridurre i controlli individuali vorrei vedere quanto
tempo resta da recuperare e quanti difetti arrivano a chi usa il risultato.
