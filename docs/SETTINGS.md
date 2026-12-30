# Settings

`~/.handware/config.env` is a list of `export NAME='value'` lines. After a change, run `./install --update`.

| Name | What it does |
|---|---|
| `OPENROUTER_API_KEY` | Your key |
| `HW_MODEL` | The model that writes pages and chats, by its OpenRouter name |
| `HW_PROVIDERS` | Which providers to try, in order, separated by commas. Leave it empty for OpenRouter's choice. |
| `HW_REASONING` | `off`, `low`, `medium` or `high` |
| `HW_TOOL_MODEL` | The model that writes tools and games. `cli:claude-sonnet-5-6` uses the `claude` command on this computer. |
| `HW_TOOL_DRAFTS` | 1 to 5 first drafts of a tool side by side. The best one goes on. |
| `HW_WEATHER_NAME`, `HW_WEATHER_LAT`, `HW_WEATHER_LON` | Where you live, for the weather |
| `HW_SERVER_ADDR` | The address of this server, as your old computer sees it |
| `HW_WEB` | `0` takes The Web off the menu |
| `HW_LIVE_SEARCH` | The live browser's search page. Your words are added at the end. |
| `HW_GLASS_COST` | Fine tuning of the live screen, as JSON. See `qd/qdglass.py`. |

Films have a file of their own, `~/.handware/films/settings.json`. For example, `{"direct": "off"}` plays them from the Mac's disk even with the HandWare firmware. The rest is explained at the top of `qd/qdfilm.py`.

## What lives in ~/.handware

| | |
|---|---|
| `apps/` | Your Library: every page and tool, one file each. Back this up. |
| `data/` | What your tools remember |
| `midi/` | MIDI files. Drop your own in here. |
| `films/` | Prepared films, and where you stopped. Safe to delete. |
| `slideshow/`, `photos/` | Your photos, dithered for a Mac and in color for an IIGS |
| `disks/` | The disks for an IIGS. Any `.po` or `.hdv` you put here shows up on the card, too. |
| `fonts/` | The Mac's fonts, read from your own disk |
| `ota/` | The client your Mac gets from File > Install Update |
| `server/` | The running copy of `qd/`. Change the one in this repository, then `./install --update`. |
| `logs/` | What happened |
