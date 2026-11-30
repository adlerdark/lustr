# File Cleanup: duplicates & moving files

lustr never deletes or moves your video files itself. In **Settings → File Cleanup** you mark the files, lustr writes a script, and you run that script on your server. A rescan afterwards brings lustr up to date, and your metadata stays where it belongs.

## Host paths (set these first)

lustr runs in a Docker container, where your folders have container names like `/media`. The scripts run on the server itself, so lustr needs to know each folder's real path there.

**File Cleanup → Host paths** lists the folders lustr can see. Next to each one, type the same folder's path on the server. You'll find them in your compose file or Portainer stack: a volume line like `/mnt/videos:/media:ro` means `/media` → `/mnt/videos`.

- Include lustr's **data folder** (usually `/app/data`). The scripts are saved in its `scripts` folder, and lustr uses this path to tell you where they are.
- For a network share mounted on the server, use the folder where the server mounts it, not the share's path on the NAS. lustr shows what Docker reports as a hint, but that hint can be the NAS's path.
- This is one setting for all of lustr. The **Host paths…** buttons on the other pages lead here.

## Merged files

This page lists every video that has more than one copy, either copies you merged or copies a scan joined. A multi-part video (cd1, cd2 …) is one copy split over several files, so it only appears here if another copy was merged into it as well. For each file you see its path on the server, its library, resolution, codec, length, bitrate and size. A library shown in yellow is not the video's own library.

- **▶** plays a file in the small player at the top, and the list scrolls so that video's files sit right below the player. Click ▶ on another file of the same video and it opens at the same spot, so you can compare them directly.
- **Make primary** chooses the file lustr plays.
- **Keep / Duplicate** marks a copy you don't want. You can mark several files of one video, but not the primary, and at least one file always stays. The parts of a multi-part video can't be marked, only the other copies.
- **Move…** marks a file to move instead (see below).

When you're done, click **Write delete script…**. lustr lists everything the script will delete. Nothing happens until you confirm, and even then lustr only writes the script.

## Files to move

To mark files to move, right-click a video and choose **Mark for move…**. If the video has several files, tick the ones to move right there in the menu.

On **File Cleanup → Files to move**, pick a library and browse to a folder. You can also type a new sub-folder, which the script creates. Tick files and click **Send selected here**. Each row shows where the file is and where it's going, with a status:

- **Ready**: it will be moved.
- **Pick a folder**: no target folder chosen yet.
- **A file with that name is there**: the script never overwrites anything, so this file is left out.
- **Moved – rescan to finish**: the script has moved it; a rescan links it up.

Then click **Write move script…** and confirm.

## Running a script

After writing a script, lustr shows its name, where it's saved on the server and the commands to run it, for example:

    bash /home/me/lustr/data/scripts/lustr-move-20261124-210300.sh --dry-run
    bash /home/me/lustr/data/scripts/lustr-move-20261124-210300.sh

- `--dry-run` shows what it would do and changes nothing. Run that first.
- The script prints every step and writes the same output to a `.log` file next to it.
- Before touching a file, it checks that the file is still there with the size it had when you marked it. If not, it skips the file. A move never overwrites a file already at the target.
- Subtitle files with the same name (`.srt`, `.ass`, `.vtt` …) go with their video, unless another copy of the video in the same folder still uses them.
- Run it as a user who may change those folders. The media volumes are usually read-only inside lustr, which is why the script runs on the server.

Writing a script doesn't change your marks, so you can write a new one at any time.

## Rescan

Click **Rescan affected folders** on either page. lustr rescans the library folders the marked files are in, plus the target folders for moves. Any scan does the same work, including automatic scans and Rescan in the top bar:

- A **moved** file keeps its video, along with its metadata, play history, markers and clips. It isn't added as a new video, and it doesn't show up in File Changes for you to merge.
- A **deleted duplicate** is simply removed from its video, and the video keeps its other files.

The mark goes away once the scan has seen the change. If a file is still where it was (the script hasn't run, or it skipped the file), the file stays marked.
