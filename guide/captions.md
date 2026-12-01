# Captions

lustr can show captions (subtitles) in the player, in two ways:

1. **Subtitles that come with the file** are used as they are: a `.srt` or `.vtt` file next to the video (`name.srt`, `name.en.srt`), or a text subtitle track inside it.
2. Otherwise lustr can **make captions on the server** with Whisper, a speech-to-text model. Nothing leaves your server.

## Watching with captions

When a video has captions, the player's **CC** button turns them on and picks the language. If it has none, the CC button offers **CC: make captions**. The video goes to the front of the queue, and the CC menu appears once they're ready.

## Searching what's said

**💬** in the top bar (on a phone, under **⋯**) opens **Subtitle search**. It finds the videos where something is said, from their captions:

- `hello there`: both words, anywhere in the video. `"hello there"`: that phrase. `danc*`: dance, dancing, dancer… `-word`: leaves out videos that say it.
- Whole words are matched, ignoring capitals and accents (`cafe` finds “Café”).
- It searches the open library, or **All libraries**. Your display settings apply, as in the grid.
- The videos with the most matching lines come first, each with its first few lines. **Show all … lines** lists the rest.
- Click a line to play the video from just before it, with captions on in that language. Close the video to get back to your results.
- **Show in the library** turns the search into `said:` keywords in the library search box, so you can sort, filter and select the videos.

In the library search box, `said:hello` or `said:"hello there"` finds the same videos and goes with any other filter. `said:a said:b` means both, and `said:a OR said:b` means either.

Only videos with captions can be found. When a video's captions are made, replaced or removed, the search follows straight away. Whisper's captions can mishear names and unusual words.

## Editing subtitles

**✎ Subtitles** in the player's top bar opens the editor under the video, which keeps playing above it.

- **The list:** every line, with the one being spoken highlighted and followed (untick **Follow the video** to stop that). Click a line to edit it, and the video jumps there. **↑ / ↓** go through the lines.
- **The selected line:**
  - Type in its text.
  - Change its **Start** and **End** by typing a time (`1:02.500`), with **− / +** (0.1 s), or with **= playhead**. **I / O** set them from the playhead too.
  - **▶ Play line** plays just that line.
  - **✂ Split at playhead** makes two lines: the first ends at the playhead, and the text splits at the cursor.
  - **⤓ Join with next** makes this line and the next one into one. **Delete line** removes it.
- **+ Line at playhead** adds a new line.
- **Find and replace** works in this track: **Next** finds the next line, and **Replace all** changes every match. This is good for a name Whisper keeps getting wrong.
- **Shift all** moves every line earlier (`-0.8`) or later (`1.5`) when the captions are out of sync.
- **Save** keeps the changes. The player shows them straight away, and [Subtitle search](#searching-whats-said) finds the new words. A line left empty is dropped. Lines that end before they start show in red and have to be fixed first.
- **Your original is kept:**
  - The first save of a track keeps its original copy, and **↺ Revert** brings it back.
  - An edited track is marked ✎ in the CC menu. Making captions again (Whisper, or reading subtitle files) leaves it alone, so Revert first if you want new ones.
- **⬇ .srt** downloads the saved track as an `.srt` file named after the video. lustr never changes the files in your library: to keep the subtitles with the video, put that file next to it yourself.
- **A video without captions** can get a track written by hand: pick the language and **Start a track by hand**.

## How captions look

**Settings → Captions → How captions look** sets the look for everyone, in both players:

- **Size**, from 50% to 300%.
- **Text colour**, **Background** colour and **Background opacity** (0% is no box at all).
- **Edge**: **Outline**, **Drop shadow**, **Raised**, **Depressed**, or none. An edge keeps text readable without a background.
- **Font**: Sans-serif, Serif, Monospace or Casual.
- **Position**: at the **Bottom** or the **Top** of the picture (in the new player).

The preview shows the result as you change it, and a video that's open picks up the change straight away. **Reset** goes back to the defaults.

> Note: on an iPhone or iPad in full screen, the system's own caption settings can take over.

## Making captions for many videos

- Right-click videos → **Generate Captions**.
- **Manage Library → Generate Captions**: every video in the library that has none.
- With the **night window** (below).

Captions are made in the background at low priority, one video at a time. **Remove Captions** in the right-click menu deletes them.

## Settings

**Settings → Captions**:

- **Model**: bigger models are more accurate but slower. The default, **small**, is a good balance.
- **Language**: `auto` detects it per video; or give a code like `en`, `de` or `fr`.
- **CPU cores**: fewer cores make captions slower but leave more room for playback.
- **Use subtitles that come with the file**: on by default.
- **Make captions when I play a video that has none**.
- **Night window**: work through chosen libraries a little at a time during the hours you set.

The page also shows the queue, the video being worked on, and any that failed.

> Note: if the page says Whisper isn't installed, the image was built without it. Only subtitles that come with the files are found until you rebuild the image.

To find videos with or without captions, use the top bar's **⏷ Filters**, or search `captions:yes` / `captions:no`.
