# TTS Research — Dec 28, 2026
Prepared by Research Desk for Anthony. All requests and benchmarks are as published; nothing below was audio-tested.

---

## Part 1 — Best open-weights TTS vs Gemini TTS

**Bottom line:** Fish Audio Drama 3 is the top open-weights model and is level with Gemini 3.8 Flash TTS on short clips, but at ~35B parameters it does not fit a 12 GB card. For an RTX 3080 Ti with commercial use, the best are **VoxCPM2**, **Ming-3.0-tts** and **IndexTTS-2.5**. No open model has been shown to match Gemini over a full chapter.
**Confidence:** medium. **Biggest risk:** every blind ranking uses ~30–45 s clips; no independent long-form open-vs-proprietary test was found.

### Model table

| Model | Released | Params | VRAM | Fits 12 GB Windows | Commercial | Strengths | Weaknesses | Link |
|---|---|---|---|---|---|---|---|---|
| Fish Audio Drama 3 | Oct 2026 | 35B MoE, 3B active | ~46 GB (second-hand); ~32 GB 4-bit (second-hand) | No (smallest GGUF 15.9 GiB; community "drama3-small" 9.74 GiB untested) | Only under $500k/yr revenue; no hosted service | Top open model on Artificial Analysis (1285); tied with Gemini in an audiobook blind test; bracket directions; 16 speakers | Size; revenue cap | [card](https://huggingface.co/fishaudio/drama-3), [license](https://huggingface.co/fishaudio/drama-3/raw/main/LICENSE) |
| Breeze TTS 2 | Aug 25, 2026 | 3B | ~7.7 GiB | WSL (Linux required) | **No** (covers outputs) | Instruction voice direction; vocal events | Non-commercial | [card](https://huggingface.co/BreezeBlue/Breeze-TTS-2) |
| Ming-3.0-tts 0.5B | Sep 22, 2026 | 0.5B (1.48B files) | ~5 GB | Yes | Yes, MIT | Best commercial open model on AA (1175); style control; 14 sound tags | 7 languages; weaker speaker similarity | [card](https://huggingface.co/inclusionAI/Ming-3.0-tts-0.5B) |
| VoxCPM2 | Apr 3, 2026 | 2B | ~8 GB | Yes (Triton workarounds) | Yes, Apache-2.0 | Voice design, style cloning, 48 kHz, 30 langs; top speaker similarity on HF leaderboard (72.72) | "Occasional instability" on long/expressive input; skips measured in a paper | [card](https://huggingface.co/openbmb/VoxCPM2) |
| IndexTTS-2.5 | Aug 10, 2026 | ~0.8B | ~6 GB | Yes | Yes, under 100M MAU / RMB 1B revenue; can't improve other commercial models | Emotion separate from voice; pronunciation markup; speed | Segmented long text; cloning only; 22.05 kHz | [card](https://huggingface.co/IndexTeam/IndexTTS-2.5) |
| MOSS-TTS v1.5 | May 25, 2026 | 8.5B | ~17 GB bf16; Q4 GGUF 5.05 GB (maybe v1.0) | Quantized probably (unverified) | Yes, Apache-2.0 | Vendor claims up to 1 hr single run; pauses; pronunciation | Size; limited style | [card](https://huggingface.co/OpenMOSS-Team/MOSS-TTS-v1.5) |
| Qwen3-TTS 1.7B | Jan 22, 2026 | 1.7B / 0.6B | ~3.9 GB | Yes | Yes, Apache-2.0 | Instruction style, voice design, 3 s cloning | Worst-of-10 WER 45.7–47.8% past ~1,000 words; OOM on long input | [card](https://huggingface.co/Qwen/Qwen3-TTS-12Hz-1.7B-CustomVoice) |
| Higgs TTS 3 | Jun 4, 2026 | ~4B | 10–11 GB (one report) | Tight | Non-commercial; Creator Use Grant covers monetized audiobooks with credit | 21 emotion tags; 100+ langs | AA 1033; chat-tuned | [card](https://huggingface.co/bosonai/higgs-tts-3-4b) |
| ZONOS3-Mini | Nov 9, 2026 | 800M (~100M active) | ~2 GB (est.) | Yes | Yes, Apache-2.0 | Browser-capable; cloning; emotion/pace | Weaker on in-the-wild audio (vendor test) | [card](https://huggingface.co/Zyphra/ZONOS3-Mini) |
| Kokoro-82M | Jan 27, 2025 | 82M | <1 GB / CPU | Yes | Yes, Apache-2.0 | Fast, stable | No cloning or style; AA 1062 | [card](https://huggingface.co/hexgrad/Kokoro-82M) |

Older models lag on AA: Chatterbox 1024 (retired Nov 2026), VibeVoice 1.5B 956, OpenAudio S1 1093, Zonos-v0.1 1000. F5-TTS, OmniVoice, Spark-TTS, Voxtral TTS are non-commercial.

### Top 3 for audiobooks on the 3080 Ti
1. **VoxCPM2** — Apache-2.0, ~8 GB, style directions while cloning, best speaker similarity. Generate paragraph-sized chunks; check for skipped words.
2. **Ming-3.0-tts 0.5B** — MIT, small, highest-rated commercial open model on AA.
3. **IndexTTS-2.5** — ~6 GB, emotion separate from voice; prosody resets at segment joins.

### Benchmarks
- **Artificial Analysis Speech Arena** (read Dec 28, 2026): Qwen-Audio-3.1-TTS-Plus 1367 leads; Gemini 3.8 Flash TTS 1289; Fish Drama 3 1285; Gemini 3.8 Flash-Lite 1272; Breeze TTS 2 1237; Eleven v3 1201; Ming-3.0 1175; Gemini 2.5 Flash TTS 1079; Gemini 2.5 Pro 1041. [source](https://artificialanalysis.ai/text-to-speech/leaderboard)
- **Woodstitch audiobook blind test** (Nov 6, 2026; 78 listeners, 481 judgments, ~45 s): ElevenLabs v4 56.2%, Gemini 3.8 Flash 54.4%, Drama 3 52.6% — "cannot be ordered." Funded by an audiobook studio. [source](https://woodstitch.com/research/which-tts-model-is-best-for-audiobooks)
- **TTS Arena V2** (read Dec 28, 2026): no Gemini or Drama 3; OpenAudio S2 rank 8 (1562). [source](https://tts-agi-tts-arena-v2.hf.space/leaderboard)
- **Long-form failures paper** (Sep 15, 2026): Qwen3-TTS and VoxCPM2 deteriorate on long prompts. [source](https://arxiv.org/html/2609.16989)
- **Gemini long-form drift** (Google forum, Oct 22–Dec 18, 2026): voice changes ~every 500 input tokens; still reported after Dec 14 fix. [source](https://discuss.ai.google.dev/t/gemini-3-8-flash-tts-voice-changes-every-500-input-tokens-on-long-text-internal-chunking/191419); Google claims "minimal speaker drift" [source](https://blog.google/innovation-and-ai/models-and-research/gemini-models/gemini-3-8-text-to-speech/)
- **Speko 10-minute test** (May 23, 2026): Gemini 3.1 Flash TTS preview broke after ~1 min; Speko not neutral. [source](https://benchmarks.speko.ai/blog/10-minute-tts-benchmark/)
- **Community:** [r/LocalLLaMA on Breeze TTS 2](https://www.reddit.com/r/LocalLLaMA/comments/1x5qr7b/breezebluetts2_is_currently_the_best_tts_model/); [Nov 2026 summary](https://brog.app/post/the-best-open-source-local-audio-ai-models-right-now-november-2026-tl34xbl99m)

**Other side:** Gemini's weakness is long-text consistency, not quality; an open model that holds a voice across a chapter could win in practice.

### Couldn't verify
Chapter-length open-vs-Gemini blind test; Drama 3 on 12 GB; 3080 Ti speeds; native Windows for MOSS/Higgs; whether MOSS Q4 is v1.5; full Reddit threads; HF Open TTS Leaderboard raw data (numbers via Krisp tracker, Dec 27, 2026).

---

## Part 2 — Fish Audio Drama 3 follow-ups

**On a 32 GB RTX 5090:** probably yes quantized (smallest GGUF 15.9 GiB), not at full size (~46 GB). Unconfirmed by anyone. License: free under $500k/yr revenue.

**Testing / API** ([pricing page](https://fish.audio/plan/)):
- Free web plan: no card, ~7 min/month, 500 chars per generation, personal use only.
- Plus $15/mo (first year 50% off), 200 min; unclear whether Drama 3 is included.
- API is pay-as-you-go, separate from plans. Drama 3: $50 per million UTF-8 bytes ([diyai](https://diyai.io/ai-tools/audio-generation/fish-audio-pricing/), [Opper](https://opper.ai/fish-audio/fish-drama-3)) ≈ $25 for a 90k-word (~500k char) book. S3 Pro: $15/M ≈ $7.50/book; free S3 Pro tier for evaluation.

**Local vs hosted — same results?** Close, probably not identical: 4-bit quantization costs some quality; hosted build may differ from open weights (unverified); Fish licensed voices are cloud-only. Test: same paragraph on free web vs local 4-bit.

---

## Part 3 — German-accented English with Google TTS

**Answer:** Most reliable Google route is **Gemini 3.8 Voice Replication** from a consenting adult recorded speaking **English** with a German accent. **Confidence:** medium-high on API details, low on the accent carrying through. **Biggest risk:** no documented German-accented English success; Google doesn't promise a clone keeps its accent.

### Key facts
- Gemini 3.8 reads `text` verbatim. Delivery goes in `speech_metadata.style`, but Google says: "Avoid putting age, gender, names, or permanent accent changes in `speech_metadata.style`." [Gemini TTS docs](https://ai.google.dev/gemini-api/docs/speech-generation)
- Language is auto-detected from text, so German voices don't make English sound German.
- System instructions aren't supported on Gemini 3.8 TTS. [Cloud docs](https://docs.cloud.google.com/gemini-enterprise-agent-platform/models/text-to-speech)
- Voices API (Beta): types `prompted`, `replicated`, `prebuilt`; IDs like `voice_abc123def456`. [Voices API](https://ai.google.dev/api/voices)
- Replication needs: Paid Tier 1+, no allowlist; 10–30 s reference (24 kHz mono 16-bit WAV recommended; MP3 accepted; FLAC not mentioned); consent recording by the same person: "I am the owner of this voice and I consent to Google using this voice to create a synthetic voice model." Synthetic/watermarked audio rejected. [Voice replication](https://ai.google.dev/gemini-api/docs/voice-replication)
- Record the reference in English: a German-source clone inserted German words in 2 of 236 English takes. [forum, Oct 30, 2026](https://discuss.ai.google.dev/t/gemini-3-8-flash-tts-with-a-replicated-voice-sometimes-speaks-german-words-in-spanish-and-russian-text/197033)
- Limits: 200 custom voices per project; expire after 1 year unused. 3.8 Flash TTS output rises $9 → $18 per M audio tokens on Jan 1, 2027. [model page](https://ai.google.dev/gemini-api/docs/models/gemini-3.8-flash-tts)
- Vertex AI differs (Preview, `VOICE_TYPE_REPLICATED`, 60 s WAV, different consent line). [Cloud voice replication](https://docs.cloud.google.com/gemini-enterprise-agent-platform/models/text-to-speech/voice-replication)
- Cloud Instant Custom Voice is closed to new users. [docs](https://cloud.google.com/text-to-speech/docs/chirp3-instant-custom-voice)

### Request bodies (untested)

**1. Create voice** — `POST https://generativelanguage.googleapis.com/v1beta/voices` (headers `x-goog-api-key`, `Content-Type: application/json`)
```json
{
  "store": true,
  "voice": {
    "model": "gemini-3.8-flash-tts",
    "type": "replicated",
    "display_name": "German-accented English narrator",
    "replicated": {
      "source_audio": {"mime_type": "audio/wav", "data": "<BASE64_REFERENCE_WAV>"},
      "consent_audio": {"mime_type": "audio/wav", "data": "<BASE64_CONSENT_WAV>"}
    }
  }
}
```

**2. Generate** — `POST https://generativelanguage.googleapis.com/v1beta/models/gemini-3.8-flash-tts:generateContent` (no `systemInstruction`; no accent in `style`)
```json
{
  "contents": [{"role": "user", "parts": [{
    "text": "Chapter One. The fog rolled quietly across the harbor at dawn.",
    "speechMetadata": {"style": "calm and reflective"}
  }]}],
  "generationConfig": {
    "responseModalities": ["AUDIO"],
    "speechConfig": {"voiceConfig": {"voice": "<RETURNED_VOICE_ID>"}}
  }
}
```

Interactions API alternative — `POST https://generativelanguage.googleapis.com/v1beta/interactions`:
```json
{
  "model": "gemini-3.8-flash-tts",
  "input": [{"type": "user_input", "content": [{"type": "text", "text": "Chapter One. The fog rolled quietly across the harbor at dawn."}]}],
  "response_format": {"type": "audio"},
  "generation_config": {"speech_config": [{"voice": "<RETURNED_VOICE_ID>"}]}
}
```

**Fallback A — Voice Remix** (`POST /v1beta/voices`; uses the text-prompt approach that already failed once):
```json
{
  "store": true,
  "voice": {
    "model": "gemini-3.8-flash-tts",
    "type": "prompted",
    "prompted": {
      "base_voice": "Charon",
      "input": "Change the accent to that of a native German speaker from Munich speaking fluent English with a distinct German accent."
    }
  }
}
```
[Remixing docs](https://ai.google.dev/gemini-api/docs/voice-remixing)

**Fallback B — Gemini 2.5 Pro on Cloud TTS** (`POST https://texttospeech.googleapis.com/v1/text:synthesize`, OAuth; retires Jun 15, 2027):
```json
{
  "input": {
    "prompt": "You are a narrator who grew up in Germany and speaks English with a strong German accent. Read the following in that accent.",
    "text": "Chapter One. The fog rolled quietly across the harbor at dawn."
  },
  "voice": {"languageCode": "en-us", "name": "Charon", "model_name": "gemini-2.5-pro-tts"},
  "audioConfig": {"audioEncoding": "LINEAR16"}
}
```
[Cloud Gemini-TTS](https://docs.cloud.google.com/text-to-speech/docs/gemini-tts)

Listen to three different paragraphs before wiring in; identical requests have been reported to vary.

### Live Verification Notes (Dec 28, 2026)
- `systemInstruction` on `gemini-3.8-flash-tts`: confirmed `HTTP 400: Developer instruction is not enabled for this model`.
- Inline accent prompt: confirmed via Whisper `tiny.en` that the instruction was read aloud verbatim into the audio.
- Prebuilt `de-DE` voices (`de-de-advisor-11`, `de-de-csagent-5`, `de-de-podcaster-1`) on English text: produced clean neutral English, no German accent.
- `POST /v1beta/voices` (`type: "prompted"`, created `voice_otp81g2fw952`): succeeded and returned a persistent voice ID + sample, but the output still lacked a German accent.
- Extended Voice Library `GET /v1beta/voices?language_code=en-IE`: returned 80 Dublin English voices (39 female, including `en-ie-commercial-5`, age 58, low pitch).
- `recipe/openai-tts` chunks at `300` chars (~60–75 tokens) per call, staying well below Gemini 3.8's reported ~500-token speaker-drift threshold.
