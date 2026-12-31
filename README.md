# Iridium Live

Dictation and meeting app for macOS. Speech recognition runs locally with
[Phonon-2](https://huggingface.co/FermionResearch/Phonon-2), Parakeet or
[TinyASR](https://huggingface.co/TelegramMessenger/TinyASR), with Apple's on-device speech, or in the cloud: Albastar's
API or any OpenAI-compatible one, ElevenLabs, AssemblyAI or Deepgram.

![Captions at the top of the screen and a note being dictated](docs/hero.png)

## Features

- **Speech engines** (Settings, Speech, Dictation engine): Phonon-2 (default) or Parakeet on this Mac's GPU, TinyASR on
  its CPU, Apple's on-device speech, the API (below), or ElevenLabs v2, ElevenLabs v3, AssemblyAI and Deepgram with
  their key. Apple gives captions word by word while you speak. The cloud engines get each phrase when it ends, so no
  captions while you speak: each caption would be a paid request. When Apple or a cloud engine fails or is slower than
  the speech timeout, Phonon-2 on this Mac finishes the take (or it fails with Retry, `apiFallback: "fail"`).
- **Languages:** TinyASR writes in more than 70 languages, one at a time: the one picked in Settings, Speech, Language,
  which lists them all while TinyASR is chosen. Its model for that language, 30 to 40 MB, downloads on first use.
- **Captions:** live text at the top or bottom of the screen the pointer is on.
- **Typing** into the app in front. Misheard words are fixed while you speak. Apps that lose typed keys, such as Tern,
  get each sentence as one paste instead (Settings, Typing, Paste into); your clipboard comes back right after. The
  record button starts the moment it is pressed.
- **Sounds:** a short sound when recording starts, when you release, and when the text is typed (Settings, Typing,
  Sounds). Typed plays only when the text reached the app or note it was aimed at.
- **Notes:** dictate into a note and edit it like any text. Saved notes are in My notes. Opening another note saves
  the unsaved one as a numbered note first, so nothing is left where My notes cannot show it. With the AI correction
  provider's key (Groq, OpenRouter, Anthropic or the API's), a take is filed by topic about 20 s after you stop: each
  part goes to the note it belongs to or starts a new one, with tags, and a notice shows where it went, with Undo. A
  take that could not be filed says why and stays where it was dictated. Tags can be edited; My notes filters by tag
  and sorts by recent, title or tag. Settings, Notes, File takes by topic.
- **Hotkeys:** hold, double-tap or toggle. Several hotkeys can share a key.
- **Microphone:** the MacBook's own. While the lid is closed, your default input, such as AirPods or a USB microphone.
  If no sound arrives, the status line says so.
- **WhatsApp and Telegram:** a record button in the chat window. Stream mode types while you speak. Collect mode
  inserts the whole message at the end and can send it.
- **AI correction** (optional, Groq, OpenRouter, Anthropic or the API): removes filler words and formats numbers,
  dates and links while you dictate, and corrects each meeting transcript once it is written. Custom instructions.
- **API** (optional): Settings, Provider is Albastar (`https://api.albastov.com/v1`, the Albastar key) or Custom
  (any OpenAI-compatible base URL, with its own key); nothing else differs between them. Settings, Speech, Dictation
  engine, API transcribes there and loads no speech model on this Mac, in one of two ways. **Live**: a realtime
  transcription socket (`GET {base}/realtime?intent=transcription`, OpenAI's events, `turn_detection: null`) is open
  while you speak; each phrase's audio goes out as it is spoken and the app's own pause detection commits it; captions
  are the server's `.delta` events when it sends them. **After stop**: the phrases of a recording wait, and when it
  stops they all go out at once to `POST {base}/audio/transcriptions`. Phrases come back in the order they were
  spoken. When the socket cannot open or a phrase fails there, the rest of that recording goes over HTTP; when the API
  is offline or slower than the speech timeout, the take is finished on this Mac with Phonon-2 (or fails with Retry,
  `apiFallback: "fail"`), and the next take tries the API again. As the AI correction or analysis provider, the API
  gets `POST {base}/chat/completions` with a model from the API's `GET {base}/models`, or Auto (`model: "auto"`,
  `requirements: {"reasoning": "off"}`) when the API offers it: the API picks the model. The status line, History and
  the event log show which model answered. `python replay.py take.wav [--asr api-live|api]` plays a recording through
  the engine at the API and prints, per phrase, end of speech to corrected text.
- **Models window:** every OpenRouter model and provider with latency, throughput, price, context and uptime, measured
  per provider. Sort, resize, reorder, show or hide any column. Star a model and provider to save it to My models,
  then pick from the last three in Settings.
- **Corrections:** say "Let's meet on Tuesday", then "I mean Wednesday", and "Tuesday" becomes "Wednesday", also in
  the typed text. Works with correction keywords such as "I mean", "no wait" and "scratch that".
- **Add quotes** (optional): "quote … end quote" becomes quotation marks.
- **When correction fails:** retry, fail and notify, or insert the raw text. An answer cut off at its length limit, or
  containing model markers such as `<EOS_TOKEN>`, is never typed; what you said is typed instead. Once a phrase has
  failed, the next ones get one try each until the provider answers again. Turning correction off or picking another
  provider counts from the next phrase, even mid-retry.
- **History:** every recording, searchable, with timing and cost. A recording is saved to disk while you speak, so
  nothing is lost if the model is slow to load, the engine stops or the app quits: it shows as failed, with Retry.
  Text that arrives after its recording stopped is typed only if nothing has moved since: the same app in front, no
  newer recording, no key pressed or click made. Otherwise it waits in History and the status line says why. Play
  what you said, retry the correction of any entry or add it to the current note.
- **Event log:** every decision about a recording, one line each: what the app asked the engine, what heard and
  cleaned each phrase, and why text was or was not typed. Open it from the menu (Event log).
- **Corrections window:** what AI correction read and changed for each recording: the earlier sentences it used in
  orange, and every change as a word diff, live while you dictate. Open it from the menu or a history row.
- **Out of the way:** right-click the control to make it compact (one thin line) or hide it for 15 minutes, an hour
  or until you show it again. Hotkeys keep working while it is hidden.
- **Menu bar icon:** start dictation, record a meeting, show or hide the control, quit. It turns red while recording.

![WhatsApp with the record button and the live transcript](docs/chat.png)

![History with timing details, and the AI cleanup settings](docs/panes.png)

## Meetings

Record a meeting with your microphone and the other side of the call, with a live transcript while it runs and a
full transcript with speakers afterwards. The meeting button in the bar opens the meeting pane, where you choose the
microphone, system audio and engine and press Record. While a meeting records, a strip under the bar shows the time
and the last thing said, with Pause and Stop, even with the pane closed. Dictation keeps working during a meeting,
and the live transcript leaves out what your microphone picks up from your speakers.
Speakers can be renamed and merged, lines can be edited and played back, and a meeting can be exported as Markdown,
SRT, VTT or text.

A meeting can be recorded now and transcribed later: Settings, Meetings, When it ends, Transcribe or Later, and Live
transcript off for nothing running while you record. The microphone you choose is the one recorded, whatever the
Mac's default input is, so headphones that become the default (Bluetooth ones switch to call mode when their
microphone opens) are left alone. A chosen microphone that is not connected is replaced by the default input until it
is. One that drops out mid-meeting is picked up again; the meeting keeps recording the other side meanwhile.

Engines (Settings, Speech, Meeting engine, from the same list as dictation): Apple on this Mac (default), Phonon-2,
Parakeet and TinyASR on this Mac, the API, or ElevenLabs v2, ElevenLabs v3, AssemblyAI and Deepgram with their key. With
Apple, Phonon-2, Parakeet, TinyASR or the API, speaker detection on this Mac tells the voices on the other side of the
call apart. Any meeting can be transcribed again with another engine. The live transcript uses Apple on device speech. In
a language Apple does not know, such as Swedish, the app says so instead of transcribing: pick TinyASR there.

With AI correction on (Settings, AI correction), the correction model reads each new transcript once it is written
and fixes misheard words, names, punctuation, capitals, numbers and dates, and removes filler words and false starts.
Only the text changes: timings, speakers and audio stay, and nothing is summarized or left out. Click a corrected line
to see what was heard. When correction fails, the transcript stays as heard and the summary still runs. Correct with
AI, in a meeting's menu, runs it again. Summaries, action items and chat use the analysis model (Settings, Analysis):
Groq, OpenRouter, Anthropic or the API.

Meetings live in `~/Library/Application Support/Iridium Live/Meetings`, one folder per meeting with its audio,
transcript and summary. Meetings from the old Iridium app are copied in once, after first launch.

## Numbers

M1 Max, 32 GB.

| | |
|---|---|
| Speed | 79x realtime |
| Word error rate | 8.18% (Open ASR Leaderboard, 300 clips) |
| Phonon-2 vs Parakeet TDT v3 | 9.28% vs 9.27% word error rate, 86x vs 58x realtime |
| Pause that splits speech | 0.7 s |
| Cleanup, Groq with Qwen3.8 27B | 143 ms median |
| Corrections test, Qwen3.8 27B on Cerebras (OpenRouter) | 22 of 22 corrections right, 0 wrong edits, 0 of 20 look-alikes changed, 284 ms median |
| Memory | 1.0 GB with the speech model loaded, 0.5 GB unloaded |
| Speech model ready | Parakeet 1.5 s, Phonon-2 0.7 s |
| TinyASR vs Phonon-2 vs Parakeet, English | 9.0% vs 7.1% vs 7.2% word error rate, 24 vs 122 vs 60 ms per caption (240 Open ASR clips, cut into phrases by the app) |
| TinyASR, other languages | word error rate: Russian 6.7%, German 7.9%, Ukrainian 11.5%, Norwegian 12.1%, Swedish 16.0% (25 FLEURS clips each) |

Phonon-2 is English only.

## Install

Requirements: Apple silicon, macOS 26 and [uv](https://docs.astral.sh/uv/), which the app uses to run its speech engine.

**Download:** take the zip from [Releases](https://github.com/SignedAdam/iridium-live/releases/latest), unzip it and move
Iridium Live to Applications. The app is not notarized by Apple, so macOS blocks the first launch: open System Settings,
Privacy & Security, scroll down and press Open Anyway.

**Build:** needs the Xcode command line tools, and [Rust](https://rustup.rs) for TinyASR's library.

```sh
git clone https://github.com/SignedAdam/iridium-live
cd iridium-live
make install   # build and copy to /Applications
make run       # run from the terminal
make check     # print the paths the app uses
make cert      # create a local signing certificate, so permissions survive rebuilds
make dist      # zip the app into dist/
```

On first launch the app asks for Microphone and Accessibility access. API keys are optional and stored in the login
keychain. The speech model (about 1 GB) downloads on first use.

## Privacy

- Audio stays on your Mac. Each recording is written while you speak and deleted once transcribed, unless Keep audio
  is on. Failed recordings keep theirs.
- With AI correction on, text is sent to Groq, OpenRouter, Anthropic or the API: the new text, the earlier text of the
  same recording, the end of the current note, and each new meeting transcript. Filing notes by topic sends the new
  note text and the titles and tags of your notes. Summaries, action items and chat send the meeting transcript to the
  analysis provider.
- With the API, ElevenLabs, AssemblyAI or Deepgram as an engine, the audio is sent there: each phrase in dictation, a
  meeting's recording when it is transcribed.

## Files

`~/Library/Application Support/Iridium Live`

| | |
|---|---|
| `settings.json` | settings, see below |
| `notes.txt` | unsaved note |
| `Notes/` | saved notes |
| `journal.txt` | everything dictated, in order |
| `backups/` | earlier versions of notes |
| `history.jsonl` | history with timing |
| `usage.jsonl` | AI model calls: tokens, cost, time |
| `Recordings/` | one file per recording; `takes.jsonl` tracks the ones still in progress |
| `Meetings/` | one folder per meeting: audio, transcript, summary |
| `chat-apps.json` | chat app settings |

Event log: `~/Library/Logs/Iridium Live/events.log` (menu, Event log). Engine log: `~/Library/Logs/Iridium Live/engine.log`.
Meetings transcribed with Phonon-2, Parakeet, TinyASR or the API: `~/Library/Logs/Iridium Live/transcribe.log`.

## Settings file

Settings are in `~/Library/Application Support/Iridium Live/settings.json`, pretty-printed with sorted keys, one key
per setting. To change one by hand: quit Iridium Live, edit the file, open the app again (the app reads it only at
launch, and writes it on every change in Settings). Keys the app does not know are kept.

If the file does not parse, the app says so in the status line, runs on the last good settings
(`settings.last-good.json`) and leaves the file as it is until the next launch; fix it and reopen. The first launch
with no file writes it from the settings of earlier versions.

For speech and AI:

| Key | Default | |
|---|---|---|
| `speechModel` | `"phonon-2"` | the dictation engine: `"phonon-2"`, `"parakeet"`, `"tinyasr"`, `"apple"`, `"api"`, `"elevenlabs"`, `"elevenlabs-v3"`, `"assemblyai"` or `"deepgram"` |
| `meetingEngine` | `"apple"` | the engine of meeting transcripts, the same ids |
| `language` | `"en-US"` | the language of TinyASR, Apple, the cloud engines and the live transcript |
| `apiProvider` | `"albastar"` | `"custom"`: `apiCustomBase` with the Custom API key (`CUSTOM_API_KEY`) |
| `apiCustomBase` | `""` | an OpenAI-compatible base URL, such as `https://openrouter.ai/api/v1` |
| `apiSpeechMode` | `"live"` | `"live"`: the realtime socket while you speak; `"after-stop"`: the whole recording when it stops |
| `apiSpeechModels` | `{}` | the speech model id per provider (`"parakeet"` at Albastar) |
| `apiSpeechTimeoutS` | `8` | longest wait for one phrase from the API, Apple or a cloud engine before the fallback |
| `apiFallback` | `"local"` | `"local"`: finish the take with Phonon-2 on this Mac; `"fail"`: History shows it failed, with Retry |
| `cleanupProvider` | `"openrouter"` | the AI correction provider: `"groq"`, `"openrouter"`, `"anthropic"` or `"api"` |
| `cleanupModels` | `{}` | per provider; `"api-albastar"` / `"api-custom"` take an id from the API's `GET /models`, `"auto"` by default |
| `cleanupTimeoutS` | `{"groq": 2.5, "openrouter": 2.5, "anthropic": 4, "api": 4}` | longest correction of one phrase, per provider, 0.5 to 30 s |
| `summaryProvider` | `"openrouter"` | the analysis provider, the same four |
| `summaryModels` | `{}` | per provider, like `cleanupModels` |

Settings of earlier versions carry over: `speechModel: "vegeta"` becomes the API after stop at Albastar,
`"vegeta-live"` the API live, and the `vegeta…` settings become the `api…` ones. `meetingLanguage` becomes
`language`, and the meeting engine ids `apple.speechanalyzer`, `fluidaudio.parakeet`, `cloud.elevenlabs`,
`cloud.elevenlabs.v3`, `cloud.assemblyai` and `cloud.deepgram` become the ids above.

The Albastar key (`CITADEL_API_KEY`) and the Custom API key are in the login keychain like the other keys: Settings,
Setup.


Keys work the same way: put `keys.json` (`{"citadel": "…"}`, ids as in `Sources/Keychain.swift`) next to `settings.json` while the app is closed. At launch the app moves them into the Keychain and deletes the file.

## Code

| | |
|---|---|
| `Sources/` | the app (SwiftUI) |
| `live.py` | the speech engine (Python, MLX), run by the app as a child process |
| `segmenter.py` | voice detection; splits speech at pauses |
| `asr.py` | Phonon-2 and Parakeet; hands TinyASR to `tinyasr.py` |
| `tinyasr.py` | TinyASR: its model for each language, captions and whole phrases, through its library (Rust, built by the Makefile) |
| `remote.py` | the API: its base URL and key, speech to text over HTTP (after stop), its model list; the phrase lane of the API and the Swift engines, with Phonon-2 on this Mac as the fallback |
| `realtime.py` | live speech to text over the API's realtime transcription socket, reopened on a drop |
| `bridge.py` | Swift engines in dictation: Apple's stream with captions and the cloud engines, answered by `Sources/SpeechBridge.swift` |
| `transcribe.py` | a meeting's audio through Phonon-2, Parakeet, TinyASR or the API, for MeetingKit (`Sources/FileTranscriber.swift`) |
| `cleanup.py` | AI correction of dictation with Groq, OpenRouter, Anthropic and the API (Auto or a named model) |
| `replay.py` | plays a recording through the engine at the API and prints the time per phrase |
| `tests/` | Python tests (`make test`); `tests/api_stub.py` stands in for an OpenAI-compatible API (HTTP and the realtime socket) |
| `takes.py` | saves every recording while you speak |
| `downloads.py` | downloads the speech model |
| `Packages/ModelCatalog` | Swift package: `OpenRouterCatalog` (models, providers, stats) and `SortableTable` (sortable SwiftUI table) |
| `Packages/MeetingKit` | Swift package: the engine catalog, Apple's speech stream, meeting recording, transcription, AI correction, summaries |

## Credits

- [Phonon-2](https://huggingface.co/FermionResearch/Phonon-2) by Fermion Research (CC-BY-4.0), from NVIDIA's
  [Parakeet TDT 0.6B v3](https://huggingface.co/nvidia/parakeet-tdt-0.6b-v3) (CC-BY-4.0)
- [TinyASR](https://github.com/dkaraush/tinyasr) by Telegram (Apache 2.0)
- [Silero VAD](https://github.com/snakers4/silero-vad) (MIT)
- [mlx-audio](https://github.com/Blaizzy/mlx-audio) (MIT)
- [TikTok Sans](https://github.com/tiktok/TikTokSans) (SIL Open Font License, in `fonts/`)
- [LobeHub icons](https://github.com/lobehub/lobe-icons) (MIT, in `Packages/ModelCatalog/Brands/`): model maker and
  provider logos
- [FluidAudio](https://github.com/FluidInference/FluidAudio) (Apache 2.0): speaker detection for meetings
- Sounds from Freesound (CC0, in `Resources/Sounds/`): [Recording Start](https://freesound.org/people/AbdrTar/sounds/519985/)
  by AbdrTar, [hint](https://freesound.org/people/dland/sounds/320181/) by dland,
  [UI Pause](https://freesound.org/people/Feraly_/sounds/836452/) by Feraly_

## License

MIT, see [LICENSE](LICENSE). The font, icons and models above keep their own licenses.
