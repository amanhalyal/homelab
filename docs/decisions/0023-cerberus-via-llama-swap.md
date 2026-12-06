# 0023. Serve Cerberus through llama-swap, and make the self-test reach the model

Date: 2026-12-06 · Status: accepted

## Context

On 2026-11-17 llama-swap was installed on Legion as a user service. It loads models on demand behind one local endpoint, serves Cerberus's model (Nemotron 3.5 Bolt E4B) as `bolt` alongside other models, and declares a conflict with the old `llama-worker` service. In the same second, the Cerberus enrichment timer stopped and was never restarted. The change was not written down.

The drain used to start `llama-worker` whenever events were queued, which would have stopped llama-swap. Leaving the timer off avoided that conflict, but it also ended digest enrichment silently for about three weeks, and 112 queued events expired unread.

Checking the outage turned up two more problems:

- **The weekly self-test was hollow.** With nothing listening, the classifier's model tier falls back to "investigate", which was the expected answer for every case that reaches the model. The log read "14/14 passed" every Sunday without calling the model once.
- **The live brief prompt produced junk.** The enrichment client used a short prompt with no examples, and the November briefs put event fields in the wrong slots, such as a host name as "since". The prompt that the evaluation harness actually scored gave correct briefs on the same events, in about 4 seconds each once the model was loaded.

## Decision

1. **The drain talks to llama-swap.** The model counts as ready when llama-swap lists it as loaded. Otherwise the drain sends a one-token warm-up request and waits up to 180 seconds. A cold load took 70 seconds with the model file uncached and 7.6 seconds with it cached.
2. **The drain never unloads the model.** llama-swap's two-minute idle timeout does that. Its unload endpoint unloads every model at once, which could stop another model in use.
3. **The live client uses the evaluated prompt,** with the event framed as an alert title and body. The prompt also lives in the classifier, which the evaluation harness scores, so the two copies have to be kept in step.
4. **The self-test warms the model first and fails every case if it cannot be reached.**

## Evidence

- The first drain run afterwards enriched 4 events with correct briefs, for example "jellyfin container is down on legion", and expired the 112 stale entries.
- Against a dead port, the self-test now reports 0 of 14 and fails. Against llama-swap it passes 14 of 14.

## Consequences

- `llama-worker` is no longer used by the drain or the self-test. Its unit and the nightly Tdarr window that stops it ([0015](0015-llama-gpu-offload.md)) are still installed, but the window now stops a service that is not running.
- Only one self-test case reaches the model; the rest are decided by rules. The self-test proves the model answers, not that it classifies well. The evaluation harness remains the quality check.
- The drain can load the model during Tdarr's 01:00 to 02:00 slot. That was already true before, since the drain was the only thing that started it.
- A timer switched off by hand looks the same as a quiet one. Nothing alerts when enrichment stops, which is how this lasted three weeks.
