# Mogao

Mogao is a mobile-first EPUB reader and video player for Chinese learners with instant dictionary lookups and Anki flashcard creation.

Try the Chinese EPUB reader and video player in the [Mogao live demo](https://mogao.org/) or explore the [user guide](docs/USER_GUIDE.md) for a walkthrough with screenshots.

<p align="center">
  <img
    src="docs/assets/screenshot_popup.jpg"
    alt="A word selected in the ebook reader with its dictionary definition displayed"
    height="360"
  >
  &nbsp;&nbsp;&nbsp;&nbsp;
  <img
    src="docs/assets/screenshot_video_player.png"
    alt="Watching a video with interactive Chinese subtitles"
    height="360"
  >
</p>

## Features

- 📖 EPUB reader
- 📺 Video player with subtitles under the video or in the sidebar
- 🔍 Instantaneous dictionary lookups with just a tap
- 🧠 Seamless Anki flashcard creation
- ✨ Effortless flashcard enrichment with pinyin, translation and audio
- 🧩 Automatic i+1 sentence detection with the new word highlighted
- 📚 Custom dictionary generation per book/video for rare and specific words
- 🖋️ Support for both Simplified and Traditional characters
- 📊 Comprehension score calculation based on book/video vocabulary and your known words
- 📱 Designed for use on phones and tablets

## Quickstart

Install the [prerequisites](#prerequisites), clone the repository and run the quickstart script:

```shell
git clone https://github.com/haussbrandt/mogao.git
cd mogao
./quickstart.sh
```

The quickstart script will handle some of the required things, but there are still some steps you may need to perform manually (like set up the API keys, modify the Anki configuration or disable features you don't want to use). The script will print a list of these steps at the end.

By default, Mogao will create a new note type and deck for you. You can modify config.toml to use a preexisiting one or change the name or field names of the new one.

Read the [user guide](docs/USER_GUIDE.md) to learn more about Mogao's features.

## Design philosophy

Mogao was created with the intention of making a tool specifically tailored to my needs. It intentionally doesn't provide too many customization options and tries to use sane defaults instead.

The goal is to make looking up words in a dictionary and creating Anki flashcards from media as frictionless as possible on the target mobile devices (see below). That means one click lookup, one click flashcard creation and instant Anki sync with no manual action required. This comes at a price of some initial setup difficulty and a requirement for hosting the server on a general-purpose computer. The other features like the vocabulary coverage analysis are extras that were developed as natural extensions of the existing app.

The target devices are the ones I use: an Android phone with Chrome for reading books and an iPad with Safari for watching videos, and while Mogao works on other devices such as PCs too, it's not trying to optimize the experience for them.

## Installation and configuration

### Prerequisites

Mogao is based on Python 3.12+ and it's the only hard dependency of this project. To use all the features, there are also these optional dependencies:
- Anki + AnkiConnect - necessary for creating flashcards
- FFmpeg/ffprobe - necessary for the audio and video features

The recommended setup also uses:
- uv - the recommended way to manage Python dependencies
- Caddy or another proxy - HTTPS deployment

### Config files

Mogao reads the configuration options from two files that need to be present in its root directory: `.env` for secrets and `config.toml` for other settings. If you skipped quickstart, copy the provided examples:

```shell
cp .env.example .env
cp config.example.toml config.toml
```

#### Generating secrets and API keys

Skip the next two commands if you used quickstart or disabled authentication.

Run the following command to generate the `MOGAO_SESSION_SECRET` value:
```shell
uv run python -c 'import secrets; print(secrets.token_hex(32))'
```

Run the following command to generate the admin password hash using an interactive prompt:
```shell
uv run python -c 'import bcrypt, getpass; p = getpass.getpass("Admin password: "); print(bcrypt.hashpw(p.encode(), bcrypt.gensalt()).decode())'
```

Place the outputs in `.env`.

Put the API keys to the AI services in the same file. LLM text post-processing
uses `POSTPROCESSING_API_KEY`, while book and video dictionary generation use
`DICTIONARY_GENERATION_API_KEY`.

#### config.toml

You can configure certain features of Mogao like the Anki deck and field names, paths, AI models used etc. in `config.toml`.
See the [complete `config.toml` reference](docs/CONFIG.md) for every available field.

If you don't want to use specific features, you can disable them by setting their `enabled` value to `false`.

If you disable certain features like audio postprocessing or video, some Anki fields will stop being required in the card model. They still have to be specified in the config (they can be empty strings or any value), but they will get ignored.

The text post-processing and dictionary generation sections each accept their
own OpenAI-compatible `base_url` and `llm` model. This allows the two features
to use different providers.

### Dictionary setup

Mogao includes a ready-to-use popup dictionary based on
[CC-CEDICT](https://cc-cedict.org/) with frequency data derived from
[BCC corpus](https://bcc.blcu.edu.cn/),
[SUBTLEX-CH](https://doi.org/10.1371/journal.pone.0010729) and Taiwan's
[NAER general frequency table (通用詞頻表)](https://coct.naer.edu.tw/page.jsp?ID=41).

To rebuild both dictionaries from the latest sources, run

```shell
uv run python -m scripts.build_dictionary
```

The builder converts frequency counts to comparable ranks and writes
`static/dict.json` for Python and `static/dict.bin.gz` for the browser.

The builder also accepts local or alternative sources. Run
`uv run python -m scripts.build_dictionary --help` for all options.

```shell
uv run python -m scripts.build_dictionary \
  --cedict path/to/cedict_ts.u8 \
  --without-bcc \
  --without-subtlex \
  --without-naer \
  --frequency path/to/yomitan-frequency-directory
```

`--frequency` accepts a Yomitan term-metadata JSON file, directory or ZIP and
may be supplied more than once.

## Deployment

You can deploy Mogao on a variety of devices - your PR, a Raspberry Pi or a local server. Start it with `uv run server.py`

Mogao listens on `127.0.0.1:8123` by default, so only the computer running it
can connect. Keep that computer running whenever you want to use Mogao. Use
`--port 9000` to change the port.

- **On the same computer:** Open `http://localhost:8123`.
- **On a phone or tablet:** Use [Tailscale Serve](https://tailscale.com/docs/features/tailscale-serve)
  or an HTTPS reverse proxy on the computer running Mogao, pointing to
  `http://127.0.0.1:8123`. Then open its HTTPS address. Tailscale Serve requires
  Tailscale on both devices.
- **Directly on a local network:** Run `uv run server.py --host 0.0.0.0`.
  Other devices can then open `http://<host-ip>:8123`. On a trusted network,
  set `secure_cookies = false` under `[server]` in `config.toml` to log in over HTTP.
  HTTP exposes both credentials and session cookies to anyone who can
  intercept the traffic. Keep the default `true` when using HTTPS.
- **On a remote server:** Put Mogao behind an HTTPS reverse proxy such as
  Caddy, forwarding requests to `127.0.0.1:8123`. Configure the server's
  firewall so port `8123` is not publicly accessible.
  For public deployments, rate-limit `POST /login` at the proxy.

If you enable Anki features, the computer running Mogao must be able to reach
the AnkiConnect URL set in `config.toml`.

## License

Mogao is licensed under the [MIT license](LICENSE). Portions of the code are derived from third-party projects; see [Third-Party Notices](THIRD_PARTY_NOTICES).
