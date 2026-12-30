# Mogao user guide
This document's purpose is to go over every feature of the app and explain things that may not be immediately obvious. My goal is to keep the interface simple and self-explanatory, but I realize that may not always be the case.

1. [Setup](#setup)
2. [Books](#books)
3. [Vocabulary coverage](#vocabulary-coverage)
4. [Reader](#reader)
5. [Videos](#videos)
6. [Video player](#video-player)
7. [Known Words](#known-words)
8. [Status](#status)

## Setup

### Running quickstart
The app comes with a [`quickstart.sh`](../quickstart.sh) script that is the easiest way to get started. Before running it, you need to have uv installed (it's responsible for installing Python and its dependencies). You can also install [Anki](https://apps.ankiweb.net/#downloads) with [AnkiConnect](https://ankiweb.net/shared/info/2055492159) and [FFmpeg](https://ffmpeg.org/download.html) at this point. The script will create a virtual environment and install the dependencies, create config files and ask you a few questions.

[Prerequisites](../README.md#prerequisites) · [Quickstart](../README.md#quickstart)

### Editing `config.toml`
After running the quickstart script, open the `config.toml` file with any text editor and edit it to your liking. That's particularly important if you want to use a pre-existing Anki deck or use AI features with non-default settings. The reference explains each field in detail.

[`config.toml` reference](CONFIG.md)

### Editing `.env`
If you want to use the AI features, you will need to provide API keys in the `.env` file.

[Secrets and API keys](../README.md#generating-secrets-and-api-keys)

### Starting the server and logging in
After running the quickstart script and modifying config files, you're ready to start the server:
```shell
uv run server.py
```

If the Anki integration is enabled, Anki has to be running before you start the server.

You can now open Mogao in the browser by following the link printed out by the server.

Refer to the Deployment section of the README for more information about accessing the app from other devices.

[Connecting to the server](../README.md#deployment)

If you enabled authentication, you will be prompted to enter the password you set up during quickstart.

<img src="assets/user-guide/login.png" width="250" alt="Mogao login form with Password, Show and Log in">

If you ever want to change the password, stop the server, clear the value of `MOGAO_ADMIN_HASH` in the `.env` file, run `./quickstart.sh` again and restart the server.

## Books

### Switching sections
After opening the app, you'll see the **Books** library. You can go to the **Videos** library, the list of **Known Words** or the **Status** page using the switcher in the top left part of the website.

<p>
  <img src="assets/user-guide/books.png" width="265" alt="Books with the sort menu, Add Books and four library cards">
  &emsp;&emsp;
  <img src="assets/user-guide/sections.png" width="265" alt="The Books menu open with links to Videos, Known Words and Status">
</p>

### Adding books
At first, your library will be empty. You can add your books using the **Add Books** button. Mogao accepts EPUB, Markdown, TXT and HTML files. You can upload one or more files at once. They will be processed and converted to the format Mogao uses. Mogao will automatically generate a simple cover for books without one. If you enabled the dictionary generation feature, the process will start after uploading the book.

### Sorting
You can sort your library by length, vocabulary familiarity and several other criteria.

### Book card
Each book gets a card in the library that includes the cover, progress bar, title, author, number of chapters, total number of Chinese characters, number of cards you mined from it and the percentage of the words you know.

### Removing a book
When you hover over the book card (or hold it on a touchscreen), a red icon will appear that you can tap if you want to remove the book from your library. It will also remove the generated dictionary. The cards you mined from it will not be removed from Anki.

<img src="assets/user-guide/remove-book.png" width="265" alt="Remove button on a book cover">

## Vocabulary coverage
You can tap the **% known** button to open the Vocabulary coverage popup.

### Reading the graph
Mogao counts occurrences of every word in the book and compares them against your mining deck, all of the known sources defined in the `config.toml` file and the list of [Known Words](#known-words). The book is then split into sections of 1000 word occurrences which are also analyzed. Your current position in the book is also shown on the graph.

<p>
  <img src="assets/user-guide/coverage.png" width="265" alt="Vocabulary coverage for 渡口来信 at the saved reading position">
  &emsp;&emsp;
  <img src="assets/user-guide/coverage-section.png" width="265" alt="The slider selects a later section while the dashed line marks the saved position">
</p>

### Exploring unfamiliar words
Under the graph, you can see a list of the unfamiliar words sorted by their number of occurrences, both in the currently selected section and in the entire book. You can tap them to see their dictionary definitions. You can also mark them as known without creating a flashcard by tapping the **Unknown** button. You can't create Anki cards from this list, because there is no example sentence available.

<p>
  <img src="assets/user-guide/unknown-words.png" width="265" alt="The ten most frequent unfamiliar words in the entire book and their counts">
  &emsp;&emsp;
  <img src="assets/user-guide/coverage-lookup.png" width="265" alt="Looking up 渡船 from the list of unfamiliar words">
</p>

<p>
  <img src="assets/user-guide/all-words.png" width="265" alt="Expanded list and Show top 10">
</p>

### Searching the custom dictionary
If you have dictionary generation enabled, you can see the words defined in the generated dictionary by tapping the **Custom dictionary** button. The definitions are expanded automatically here and you can tap the word to open the popup and mark the word as known. The LLM doesn't know which words are already defined in the regular dictionary, so some words may show both their regular definition and the definition generated by the LLM. You can also search the custom dictionary. The search field accepts Chinese characters, pinyin (ignoring tones) or the text inside of the definition.

<p>
  <img src="assets/user-guide/custom-search.png" width="265" alt="Custom dictionary results for qingshi typed without tone marks">
  &emsp;&emsp;
  <img src="assets/user-guide/custom-lookup.png" width="265" alt="The generated entry for 青石渡 opened from the search results">
</p>

<p>
  <img src="assets/user-guide/custom-dictionary.png" width="265" alt="Custom dictionary before searching">
</p>

### Comparing Simplified and Traditional subtitles
Similar Vocabulary coverage popups are also available for videos. Mogao lets you upload both Simplified and Traditional subtitles for a video and there is a separate section for each of them.

<p>
  <img src="assets/user-guide/video-coverage.png" width="265" alt="Vocabulary graph for the Simplified subtitle track">
  &emsp;&emsp;
  <img src="assets/user-guide/video-traditional.png" width="265" alt="Traditional selected with its own list of unfamiliar words">
</p>

## Reader
Tap the book card to open the reader. You can also go to `<server address and port>/read/latest` to directly open the book you most recently read. You'll be greeted by the text of your book. In the bottom right corner you'll see two character counters, one for the current chapter and another for the entire book. In the top left corner, you'll see a hamburger menu button. It gets hidden when you scroll down. Scroll up to see it again. After you tap it, the table of contents and a few buttons will become visible. Use the back arrow button to go back to the library. When you reach the end of a chapter, you'll see the **Next** and **Previous** buttons. 

<p>
  <img src="assets/user-guide/reader.png" width="265" alt="Chapter four with the menu button and progress for the section and book">
  &emsp;&emsp;
  <img src="assets/user-guide/contents.png" width="265" alt="The current chapter highlighted in the contents alongside the library, i+1 and % buttons">
</p>

<p>
  <img src="assets/user-guide/chapter-end.png" width="265" alt="Previous and Next at the end of a section">
</p>

### Underlines and the Word Coverage popup
Use the **i+1** button to cycle between three modes:
- Underline all words depending on your familiarity with them.
- Underline the only unknown word in the sentence (i+1, blue line).
- Don't underline anything.

Tapping the **%** button will open a small popup with a summary of the current chapter. It shows how many words you know, how many you don't, how many i+1 targets there are and how many out-of-vocabulary words were encountered (words that are not in the dictionary at all).

<p>
  <img src="assets/user-guide/reader-all.png" width="265" alt="The same passage with all word boundaries underlined by vocabulary status">
  &emsp;&emsp;
  <img src="assets/user-guide/reader-stats.png" width="265" alt="Word Coverage counts for Known, i+1 targets, Unknown (2+) and OOV">
</p>

The reader will automatically switch between light and dark modes depending on your device settings.

<p>
  <img src="assets/user-guide/reader-plain.png" width="265" alt="Underlines off">
  &emsp;&emsp;
  <img src="assets/user-guide/reader-dark.png" width="265" alt="Dark mode">
</p>

### Looking up a word
Tapping a character will open a popup with all of the matching words starting with this character, sorted by length. You will see the characters, the frequency rank for the word, the corresponding Traditional or Simplified form and the definitions. Tapping the **Unknown** button will mark the word as known without creating a flashcard. Tapping the button on the right side will create an Anki flashcard. Swipe down or use the close button to dismiss the popup.

You can follow the links within the definitions. The **Anki** button will be hidden then, because we lack context for the potential flashcard. 
<p>
  <img src="assets/user-guide/lookup.png" width="265" alt="茶馆 highlighted with its pronunciation, Traditional form, definition and classifier">
  &emsp;&emsp;
  <img src="assets/user-guide/lookup-nested.png" width="265" alt="Following the classifier link to 家 opens a lookup with a Back button">
</p>

### Creating an Anki card
You can tap the green button to create a flashcard. For words with multiple pronunciations, the one next to the selected button will be used for the `pinyin` field defined in `config.toml`. The other pronunciations and definitions will also be included on the card within the `meaning` field. The button will turn gray and display a checkmark to show that the card with this word already exists in the deck. After creating the card, Anki will perform a sync, so it's automatically available on all the devices you use Anki on. If you have enabled postprocessing, the created card will be tagged with extra tags that let the Postprocessor know which cards still need processing. After postprocessing, the card will get updated and the tags will get removed.

<p>
  <img src="assets/user-guide/lookup-readings.png" width="265" alt="Separate add buttons for the biànyí and piányi readings of 便宜">
  &emsp;&emsp;
  <img src="assets/user-guide/card-saved.png" width="265" alt="Check marks beside both readings after adding the card for 便宜">
</p>

Here's how the created Anki flashcard would look using the default template:
<p>
  <img src="assets/user-guide/anki-book-front.png" width="265" alt="Front of the Anki card for 便宜 with the word underlined in the sentence about ferry tickets">
  &emsp;&emsp;
  <img src="assets/user-guide/anki-book-back.png" width="265" alt="Back of the Anki card for 便宜 showing piányi as the selected reading, the alternative biànyí, definitions, sentence pinyin, translation and audio controls">
</p>

### Choosing a generated definition
If a word has both an LLM-generated definition and a regular dictionary entry, tapping the button next to the LLM-generated one will use it as the primary definition and include the other definition as a secondary one. Tapping the button next to the regular definition will only use this definition and ignore the LLM-generated one.

<p>
  <img src="assets/user-guide/lookup-custom.png" width="265" alt="Dictionary and LLM entries for 码头 with separate add buttons">
  &emsp;&emsp;
  <img src="assets/user-guide/lookup-generated.png" width="265" alt="A generated definition for the name 青石渡 in the passage">
</p>

### Replacing a suspended card
If the word you're looking up is already present in your deck, but the card is suspended (for example when it becomes a leech), the **Anki** button will turn yellow and display a circular arrow. Tapping the button will replace the suspended flashcard with a new one using the current sentence.

<img src="assets/user-guide/replace-card.png" width="265" alt="A circular arrow on 口袋 offers to replace a suspended card">

### Marking a word as known without creating a card
Tap the **Unknown** button to add it to the list of Known Words without creating a flashcard. It impacts the vocabulary coverage calculations and the i+1 word detection. Tap the **Known** button to remove it from the list. You can still create a flashcard for it afterward if you want to.

<img src="assets/user-guide/mark-known.png" width="265" alt="茶馆 marked Known with the Anki add button still available">

## Videos
The Videos library is very similar to the Books library.

### Uploading files
You can add video files by using the **Add Videos** button. A progress bar will appear. Do not close this page or navigate away from this page until the upload finishes.
<p>
  <img src="assets/user-guide/videos.png" width="265" alt="Video library with Add Videos, a URL field, watching progress and two subtitle scores">
  &emsp;&emsp;
  <img src="assets/user-guide/video-processing.png" width="265" alt="Upload complete while the video is still processing">
</p>

### Downloading from a URL
You can paste a link to a video and tap the **Download** button to automatically download online videos from supported websites using [yt-dlp](https://github.com/yt-dlp/yt-dlp). It will also automatically download the subtitles if they're available. Keep in mind that some websites may block downloads if you're hosting Mogao on a cloud server using a data center IP address.

<img src="assets/user-guide/download-started.png" width="265" alt="Download started">

The download will continue in the background and you can close this page and follow the progress on the [Status](#status) page.

### Finding and managing videos
Tap the video card to open the player. You can also go to `<server address and port>/video/watch/latest` to directly open the video you most recently watched.

## Video player

### Playback controls
At the bottom of the video player there are buttons for controlling the playback. These include a **Play/Pause** button and buttons for jumping forward and backward in 10-second increments or between subtitle cues. On the right you'll find a volume slider (hidden on some devices), the playback speed controls and a **Fullscreen** button. At the top left you'll find the **Library** button and other buttons whose functionality is explained further down. On some devices the bottom controls can cover a part of the video. If the playback controls obscure part of the video, open the three-dot menu and switch between **Below** and **Overlay** to change their position.

<img src="assets/user-guide/player-overlay.jpg" width="720" alt="Video player with the timeline and playback controls in Overlay mode">

### Adding and managing subtitles
If the video already includes subtitles, they will be automatically available to use. If you have subtitles in separate files, you can upload them by opening the menu (the button with three dots) and using the buttons there. You can also remove or replace existing subtitles. If Mogao failed to download the subtitles, you can retry the download from the same menu.

<p>
  <img src="assets/user-guide/player-upload.jpg" width="720" alt="Subtitle options offering Upload Simplified and Upload Traditional before any tracks are loaded">
</p>

<p>
  <img src="assets/user-guide/player-menu.jpg" width="720" alt="Replace or remove a track">
</p>

<p>
  <img src="assets/user-guide/player-retry.jpg" width="720" alt="Retry a failed subtitle download">
</p>

### Switching between subtitles and the transcript
You can switch between the **Simplified** and **Traditional** scripts by tapping the button with the script name on it. You can also tap the mode button to switch between **Subtitles** under the video and **Transcript** on the right. On narrow devices, the transcript will appear below the video instead. In transcript mode, you can tap the timestamps to jump to that place in the video.

<p>
  <img src="assets/user-guide/player-subtitles.jpg" width="720" alt="Subtitles mode with the interactive Simplified line below the captions in the video">
</p>

<p>
  <img src="assets/user-guide/player-simplified.jpg" width="720" alt="Simplified transcript beside the video with the line containing 过日子 highlighted">
</p>

<p>
  <img src="assets/user-guide/player-traditional.jpg" width="720" alt="Traditional transcript with the same line containing 過日子 highlighted">
</p>

### Autopause, Loop and Gaps
The Mogao video player comes with a few features that can be particularly useful for language learning. With **Autopause** on, the video will pause after each subtitle cue. The **Gaps** button lets you pick how the player handles gaps between subtitles. You can either automatically fast-forward them at 3x speed or directly skip to the next spoken section. Use **Gaps: Normal** if you don't want to modify the way the gaps are treated. With **Loop** on, the video will immediately jump to the start of the subtitle cue after reaching the end if **Autopause** is disabled. If both **Loop** and **Autopause** are enabled at the same time, the cue repeats after resuming playback.

<img src="assets/user-guide/player-gaps.jpg" width="720" alt="Autopause and Loop on with the three Gaps options open">

### Changing speed and holding for 2×
You can control the playback speed by moving the slider or selecting one of the predefined options. Press and hold the video to temporarily play it at 2× speed. Release to return to the previous speed.

<p>
  <img src="assets/user-guide/player-speed.jpg" width="720" alt="Playback speed panel with presets, slider and minus and plus buttons">
</p>

<p>
  <img src="assets/user-guide/player-hold.jpg" width="720" alt="The temporary 2× indicator during a hold">
</p>

### Looking up words and creating cards from video
Looking up words works the same as in the reader. Tap a word and a popup will open. Additionally, the video will pause. The Anki card created from the video will include a screenshot of the video frame and the sentence audio field will contain the actual audio from the video.

<img src="assets/user-guide/player-lookup.jpg" width="720" alt="Playback paused with 过日子 selected in the transcript and its definition open">

<img src="assets/user-guide/anki-video-back.png" width="265" alt="Back of the Anki card for 过日子 with the subtitle, its translation, an audio control and the corresponding video frame">

## Known Words
You may already know some words and have no reason to create flashcards for them. To let Mogao know which words it should treat as known, you can mark them using the **Unknown** button in the lookup popup.

### Finding a word
You can search the known words just like you search the custom dictionary. The search field accepts Chinese characters, pinyin (ignoring tones) or words from the definition.

<p>
  <img src="assets/user-guide/known-words.png" width="265" alt="Words marked as known without a card and a Forget button for each">
  &emsp;&emsp;
  <img src="assets/user-guide/known-search.png" width="265" alt="Searching for 茶 finds 茶馆 and other matching words">
</p>

### Looking up or forgetting a word
You can tap any word and a popup will open. You can also unmark the word by tapping the **Known** button. You can also do it by tapping the **Forget** button, without the need to open the popup. Neither action affects existing Anki flashcards.

<img src="assets/user-guide/known-lookup.png" width="265" alt="Looking up 茶馆 in Known Words">

## Status
The Status page shows the server's current status, available storage space and the progress of postprocessing, video downloads and dictionary generation jobs. It also lets you run postprocessing immediately without waiting for the conditions to be met and retry failed dictionary generation jobs. At the bottom of the page you can see some stats like the number of items in your library and the total number of Anki flashcards created using Mogao.
<p>
  <img src="assets/user-guide/status.png" width="265" alt="Status showing waiting cards, Run now, a dictionary in progress and a video being processed">
  &emsp;&emsp;
  <img src="assets/user-guide/status-retry.png" width="265" alt="Needs attention with a failed dictionary job and its Retry button">
</p>

<img src="assets/user-guide/status-server.png" width="265" alt="Storage use, server version, uptime and book, video and flashcard counts">
