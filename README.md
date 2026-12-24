# RSSI Replay

[![RHFest](https://github.com/ethomas997/rh-rssi-replay/actions/workflows/rhfest.yaml/badge.svg)](https://github.com/ethomas997/rh-rssi-replay/actions/workflows/rhfest.yaml)

A plugin for the [RotorHazard](https://github.com/RotorHazard/RotorHazard) race timer that replays the RSSI recorded in a saved race. The recording is fed into simulated (mock) nodes when a race is run, so passes and laps are detected as they would be with timing hardware.

Useful for trying out EnterAt / ExitAt levels, race formats, and other timer features using real race data, with no hardware or pilots needed.

<img src="images/rssi_replay_panel.png" alt="RSSI Replay panel" width="800">

## Requirements

- RotorHazard 4.6.0-beta.1 or later (RHAPI 1.13)
- All nodes on the timer must be mock nodes (no timing hardware connected)
- A saved race that has RSSI history, in the timer's database or in a database file

## Installation

1. On the RotorHazard **Settings** page, open the **Plugins** panel and click **Browse Community Plugins**.
2. Find **RSSI Replay** under **Utilities** and click **Install**.
3. Restart the RotorHazard server.

If the timer has no internet access, download `rh_rssi_replay.zip` from the [latest release](https://github.com/ethomas997/rh-rssi-replay/releases/latest), then use **Upload** in the **Plugins** panel to import it.

## Usage

1. On the **Advanced Settings** page, set **Mock Nodes (minimum)** to the number of seats to use.
2. On the **Run** page, open the **RSSI Replay** panel.
3. Select a race under **Race to Replay**.
4. Start a race. It is stopped when the end of the recording is reached.

The race is replayed each time a race is started, until **Race to Replay** is set to *None*.

### Panel Controls

- **Status**: What the plugin is doing, with the playback position and the number of passes for each seat.
- **Race to Replay**: The saved race to use, listed by heat and round (for example, *H1R11*).
- **Playback Speed**: From 0.1x to 50x. Can be changed during playback.
- **Select DB...**: Use the races in another database: a backup on the timer, or a .db or .zip file on your computer.
- **Use Server DB**: Go back to the timer's own database.

The table shows the pilot and the EnterAt / ExitAt levels recorded for each seat, next to the seat's current levels.

### Notes

- Passes are detected using the *current* EnterAt / ExitAt levels. To get the same laps as the original race, set them to the recorded levels.
- Lap times change with the playback speed; at 2x, a 40-second lap is recorded as 20 seconds.
- The race clock is not affected by the playback speed. For slow playback, use a race format with no time limit.

## Technical Details

- Recordings are matched to seats by number. Recorded seats that the timer does not have are skipped, as are seats with no frequency set.
- When a race is selected, the plugin sets **Mock Node Signal** (on the **Advanced Settings** page) to *RSSI Replay*. The previous setting is restored when the race is deselected.
- The time before the race start is always played at normal speed.
- Databases selected with **Select DB...** are only read, never modified. A file from your computer is held in memory and not saved on the timer.
- In a .zip file, such as one saved with the timer's logs, the file named *database.db* is used.
- The selected race, database, and playback speed are reset when the server is restarted.

## License

MIT; see [LICENSE](LICENSE).
