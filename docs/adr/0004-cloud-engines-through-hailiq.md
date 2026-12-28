# Cloud engines go through HailIQ, chosen per job, and never as a fallback

Designing and speaking on the Mac is private and free, but it needs about 12 GB of model weights, 5 to 16 GB of memory, and minutes per Voice. Voicewright can now also run both in the cloud. It asks HailIQ, a self-hosted AI gateway, which holds the provider keys, picks the model, and enforces the budget. Voicewright knows only HailIQ's address and its own key.

This Mac stays the default engine. The user picks Free cloud or Paid cloud on the page, and each job's request names its engine. If a cloud engine fails, the job fails and says why. It is never redone on another engine: switching from this Mac to the cloud would send text the user meant to keep private, and switching from free to paid would spend money.

## Considered Options

- **Call a provider directly:** fewer parts, but Voicewright would hold a provider key and need its own budget and privacy rules, which HailIQ already has.
- **Stock cloud voices:** HailIQ already offered them, but a Voice is the user's own design. A stock voice can't be designed, tuned, or given Emotion presets.
- **Fall back to the cloud when a local model can't load:** convenient, but it breaks the promise that nothing leaves the Mac unless the user says so.

## Consequences

- HailIQ needed two new endpoints: design a voice from a description, and speak from a reference clip. It hosts the same model families Voicewright runs locally (Qwen3-TTS VoiceDesign and Chatterbox), so a Voice made on one engine can be spoken on the other. The two can still sound a little different.
- Every take, preset, and Output records the engine and model that made it.
- Free cloud requests use HailIQ's `free` mode and accept providers that may train on the text. Paid cloud requests use `paid` mode and only providers that don't train on it. The page says so next to the picker.
- An engine is offered only while HailIQ has a model for both designing and speaking that its rules allow. At the time of writing no free model does both, so Free cloud is listed as not available.
- The hosted Chatterbox takes exaggeration only up to 1; the local one goes to 2. A preset set higher is refused before anything is sent, not quietly lowered.
- Another website open in the browser could post to a local address, so a cloud job is refused unless the request comes from Voicewright's own page or a program on this Mac.
- Once the open page has gone back to this Mac, for example because HailIQ was down, only the user turns a cloud engine on again.
- Long lines are split at sentence ends and sent in pieces, because the hosted model stops after about 40 seconds of speech.
