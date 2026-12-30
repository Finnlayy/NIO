# Apollo Core UI — orb, neural graph, FreeLLMAPI router

The frontend in `frontend/` is a Next 16 app. `/` and `/apollo` render the
**Apollo stage**: a radial neural-node graph around a shader orb, a control
deck, and a hybrid chat/log/CLI terminal. `/ops` keeps the widget grid.

```
frontend/src/apollo/
  types.ts       contract from the spec (§4) + additive UI types
  catalog.ts     palette, orb states, node categories/states, 36 providers,
                 635 endpoints, 16 seed candidates, 8 seed nodes, MCP servers
  routing.ts     weights -> composite score -> ranked chain, handoff note
  engine.ts      RouterState reducer: quota, failover, restore, roll-window
  commands.ts    CLI parser (8 commands), config coercion, Levenshtein hints
  graph.ts       ellipse layout, bezier axons, springs, easings, colour utils
  store.ts       zustand store: config, router, nodes, vesicles, impulses,
                 orb state, task rail, terminal entries, deck/terminal flags
  orbShader.ts   GLSL: SDF sphere, domain-warped fbm plasma, rim, halo,
                 amber shockwave, crimson error ring, dispatch flare
  ApolloOrb.tsx  WebGL renderer + Canvas2D fallback, quota tick ring, HUD
  NeuralGraph.tsx  canvas axons/vesicles/impulses + HTML node cards
  ApolloDeck.tsx 3-tab modal (runtime / router / bridge), draft + apply
  Terminal.tsx   unified chat+telemetry stream and raw log, CLI with
                 autocomplete, history, Tab completion
  ui.tsx         Badge, Toggle, Slider, Segmented, Field, MiniBar, ...

frontend/src/app/apollo/page.tsx   the stage shell (hotkeys, task rail)
frontend/src/app/api/apollo/route.ts   server-side OpenAI-compatible proxy
frontend/src/app/api/sandbox/route.ts  read-only command jail
```

## Orb states

`IDLE → LISTENING → THINKING → DISPATCHING → SYNTHESIZING`, plus
`FAILOVER_SWITCH` (amber shockwave) and `ERROR` (crimson pulse). Each state maps
to an energy/colour target in `ApolloOrb.tsx`; the shader interpolates, so a
state change is a colour drift rather than a cut. `prefers-reduced-motion`
freezes the plasma to a still frame and shortens the CSS animations.

The renderer reports itself in `[data-testid=apollo-orb]`'s `data-renderer`
attribute (`webgl` / `canvas2d` / `none`). WebGL is attempted first; the 2D
fallback draws the same glow, body, tick ring and shock/flare overlays.

## FreeLLMAPI failover

`routing.ts` is pure:

```
compositeScore(candidate, weights) =
  (reliability · w.rel + speed · w.spd + intelligence · w.int) / 100
```

`normalizeWeights` clamps to 0..100 and renormalises so the three buckets always
sum to exactly 100 (rounding drift lands on the largest bucket). `rankCandidates`
sorts desc, ties broken by reliability then id, so the leaderboard never
reshuffles between renders.

`engine.ts` holds the failover rules:

- `failover()` never re-picks the current candidate and never picks a
  `LIMIT_REACHED` one; it marks the previous model `LIMIT_REACHED`, sets
  `mode: "FAILOVER"`, increments `failoverCount` and attaches the handoff note.
- No usable candidate ⇒ `mode: "EXHAUSTED"`, `switched: false`. The UI says so;
  it never invents a model.
- `restorePrimary()` / `rollQuotaWindow()` reset the pool. A roll keeps the
  swap history and the last handoff note.

The **context handoff note** (`buildHandoffNote`) is plain text, ≤900 chars,
headed `CONTEXT HANDOFF · NIO/APOLLO`, ordered
`from → reason → task → directive → completed → pending → resume` so the next
model reads state, not a transcript.

`activeModelOf` is memoised on the identity of `RouterState`. It is used directly
as a zustand selector, and returning a fresh object each call trips React's
"getServerSnapshot should be cached" guard, which silently blocks hydration.

## Endpoints

`FREELLMAPI_HOST` names the gateway host with port. Unset, `127.0.0.1:3001` and `localhost:3001` count as the gateway. `FREELLMAPI_KEY` goes only there, provider keys only to their exact HTTPS host, and any other target gets a 403 without a request leaving the server.

`POST /api/apollo` — `{providerId?, endpointUrl?, messages, temperature?, maxTokens?}`.
The preferred selector is a provider ID; legacy endpoint URLs are exact-host
allowlisted. Credentials and models are resolved by the server secret adapter.
A missing endpoint chooses the server default, **not a simulation**.

`GET /api/apollo` and `GET /api/apollo/providers` return secret-free presence and
measured health. Presence is never readiness. `POST /api/apollo/providers`
explicitly makes one small real completion per configured/modelled provider;
only success earns `ready`, valid for at most five minutes.

| case | status | error |
| --- | --- | --- |
| no credential/provider/model | 503 | `no_provider_configured`, `missing_secret`, `model_missing` |
| malformed JSON / no messages | 400 | `invalid_json`, `no_messages` |
| disallowed target | 403 | `forbidden target host` |
| body > 512,000 characters | 413 | `payload_too_large` |
| upstream authentication / quota failure | 502 | `auth_failed`, `rate_limited`, `credits_exhausted` (HTTP 402) |
| bad status / invalid or empty completion | 502 | `upstream_error`, `invalid_response` |
| network failure / timeout | 502 / 504 | `network_error`, `timeout` |

No upstream error is replaced by a simulated assistant response. The graph's
quota/failover controls are UI demonstrations, not live provider evidence.
See the [actual integration audit and secret setup](LIVE-PROVIDER-AUDIT-2026-11-03.md).

`POST /api/sandbox` — `{command}` in `pwd ls cat echo date whoami head wc uname`.
No shell: the command is tokenised in-process and run with `execFile`, so
`; | && $( ) > <` are inert text. Paths must be relative and stay inside
`<tmp>/nio-sandbox`, 5 s timeout, output capped. `GET` reports the allowlist.

## Testing

`package.json` and `tsconfig.json` are frozen, so there is no test framework.
`scripts/ui-test.mjs` compiles the import closure with the project's own `tsc`
into `.test-build/` and runs the plain-JS tests under `node --test`:

```bash
cd frontend
node scripts/ui-test.mjs     # 69 tests (Apollo + existing ops suite)
npx tsc --noEmit
npm run build
```

`src/ops/__tests__/apollo-router.test.js` covers the routing maths, the failover
engine (including the exhausted pool), handoff-note ordering and truncation, the
CLI table, and the geometry helpers (ring fit, widest-gap spawn, card collision
and the board fallback, spring
convergence). It is the spec for the visible behaviour.

## Dev server

```bash
cd frontend
npx next dev -H 0.0.0.0 -p 4001   # 0.0.0.0 so the preview proxy can reach it
```

`next.config.ts` allows `localhost`, `127.0.0.1` and `*.e2b.app` as dev origins;
without that Next refuses the client chunks when the page is served through a
proxy host and the stage never hydrates. `devIndicators: false` keeps the dev
badge out of the task rail.

## Layout behaviour

At ≥720 px the eight cards sit on the ellipse; the ellipse is clamped so a
196 × 96 card always fits on screen. Below 720 px the graph folds into a column
(orb, then a scrollable card grid) and the axons are skipped — eight cards
cannot share a ring at that width without overlapping.

`/spawn` can push past eight nodes, so the ring adapts instead of piling cards
up: `fitEllipse()` walks the radius out to the scene bounds and, when the height
will not allow it, steps the cards down (196 → 180 → 165 → 149 px). Only if even
the smallest step collides does the stage switch to `data-layout="board"` — an
opaque, scrollable two-column node board with the corner HUD and the axon legend
hidden (they belong to the radial scene). Before the `ResizeObserver` reports a
size the graph assumes a nominal 1440 × 720 scene, so the server and the first
client render agree and hydration stays clean.

## Interaktion und Barrierefreiheit

Diese Punkte sind nicht offensichtlich im Code und wurden im Browser verifiziert.

### Deck (Modal)

`ApolloDeck.tsx` ist ein echter Dialog, kein gestylter Container:

| Eigenschaft | Umsetzung |
|---|---|
| Fokus beim Öffnen | `dialog.focus()` — der Dialog ist `tabIndex={-1}` |
| Fokusfalle | Capture-Phase-`keydown` auf **Tab** *und* **Shift+Tab**, inklusive Fokus-Wiederherstellung, falls der Fokus entwischt |
| Schließen | Escape **oder** Klick auf den Scrim |
| Fokus danach | zurück auf den Trigger (den Orb) |
| Tabs | `role="tablist"` mit roving `tabIndex`, Pfeiltasten wechseln |

Zwei Fehler, die dabei behoben wurden und leicht zurückkommen:

1. **Backdrop.** Der Handler lag auf dem Overlay mit
   `target === currentTarget`. Der unscharfe Scrim ist aber ein **eigenes
   Kind**, also war `target` immer der Scrim und der Vergleich nie wahr.
   Lösung: Handler am Scrim, `stopPropagation()` am Panel.
2. **Fokusfalle.** Die Trap-Logik war korrekt; der Fokus blieb nur auf dem
   Trigger der Bühne, deshalb traf `activeElement === first/last` nie zu.
   Lösung: Fokus beim Öffnen aktiv in den Dialog setzen.

### Terminal

| Eigenschaft | Wert |
|---|---|
| Autofokus | 40 ms nach dem Öffnen (nach der Einblend-Animation) |
| Notizen | `/note <text>` und `/vault <suche>`, siehe [`VAULT.md`](VAULT.md) |
| Copy | `navigator.clipboard` mit `execCommand`-Fallback, danach ein „copied"-Badge |
| Busy-Gate | während eines Turns sind Senden und `/clear` gesperrt; die Fußzeile zeigt `mid-turn · command held` |
| Verlauf | ↑/↓, Tab vervollständigt Kommandos |
| Diktat | Mikrofon-Button, Text landet im Feld und wird nie automatisch gesendet, siehe [`SPEECH.md`](SPEECH.md) |

Das Busy-Gate ist Absicht: ein `/clear` mitten im Turn zerstörte den Kontext,
aus dem die Antwort gerade gebaut wurde.

### Regler im Deck

**Regel: kein Deck-Regler darf eine Live-Action aufrufen.** Bis auf wenige
Ausnahmen editieren alle Regler einen **Entwurf** und übernehmen ihn erst mit
*Apply & hot-reload*. Ein Regler, der live schreibt, während sein `value` aus
dem unveränderten Entwurf kommt, zeigt einen Thumb, der nicht zur Zahl passt —
und Escape verwirft dann nichts, weil es nichts zu verwerfen gibt.

Die Routing-Gewichte folgen dem: `patchRouting({ weights: … })` auf den
Entwurf, normalisierte Vorschau (`rel 29% · spe 14% · int 57%`), Neusortierung
der Rangliste sofort sichtbar, Escape verwirft, Apply schreibt in den Router.

Ausnahme: der **Quota-Drain** ist bewusst live (er simuliert den Verbrauch),
schreibt aber nur den Router — nicht `config`.

### Der Update-Depth-Fehler

`store.setQuota` schrieb den Quotienten zusätzlich nach `config`. Der
Seed-Effect des Decks war auf `config` geschlüsselt — jeder Slider-Tick
erzeugte also ein neues `config`-Objekt, setzte den Entwurf zurück und löste
einen zusätzlichen synchronen Render aus. Nach ~40–60 Tastatur-Wiederholungen
überschritt React sein Verschachtelungslimit:

```
Maximum update depth exceeded
forceStoreRerender → setState → setQuota → onChange
```

Behoben durch zwei Änderungen: `setQuota` und `restorePrimary` fassen `config`
nicht mehr an, und der Seed-Effect ist auf `[open, config]` geschlüsselt statt
nur auf `open`.

**Warum das lange unentdeckt blieb:** Einzelne Schritte (`a9c`, `a9d`) waren
immer grün. Erst **60 Ticks in Folge** lösten den Fehler aus. `a9f-bisect.mjs`
ist deshalb das Regressionstor — wer es entfernt, verliert die einzige
Abdeckung für diese Klasse.

## Geometrie des Rings

| Größe | Wert |
|---|---|
| Karte | 196 × 96 px (Hover: 202 × 132) |
| Ring | `RING {rx: 0.405, ry: 0.355}` der kurzen Kante |
| Klemmung | `w/2 − 112`, `h/2 − 62` |
| Kompakt | unter 720 px Breite: Spalte, Axone entfallen |
| Board | wenn selbst die kleinste Kartenstufe kollidiert |

Die Kartenstufen sind 196 → 180 → 165 → 149 px. Skaliert wird eine **innere**
Box, nicht die positionierte: eine Skalierung der äußeren Box verschiebt die
Karte zusätzlich um den `translate`-Anteil und ließ sie ~98 px neben ihrem
Ringplatz landen.

## HUD-Klemmung

Die Ecken-Chips weichen dem Orb aus, statt ihn zu überdecken. Gemessene Werte
(Orb-Breite / verfügbarer Platz):

| Viewport | Orb | Platz |
|---|---:|---:|
| 1440×900 | 930 | 1170 |
| 1100×800 | 760 | 1000 |
| 1000×900 | 710 | 950 |
| 900×900 | 644 | 884 |
| 834×1112 | 578 | 818 |
| 768×1024 | 512 | 752 |
| 390×844 | 134 | 374 |

Der Orb ist `min(78vmin, 520px, 84vw)`.

## Terminal-Ausgabe

Der Terminal-Log ist **kein** Chatprotokoll, sondern eine Mischung:

| Ansicht | Inhalt |
|---|---|
| Unified | Chat-Blasen (du / Apollo), Dispatch-Zeilen, Node-Ereignisse |
| Raw log | dieselben Einträge ohne Gruppierung, mit Zeitstempel und Origin |

Fehlerhafte Kommandos bekommen einen `hint` („did you mean `/router`?") und
werden einklappbar angezeigt, statt die Sitzung zu fluten.
