# Roster Headshots

A small web app for video board and graphics crews. Paste a team's roster page URL. The app finds every player and downloads their full-resolution headshots. It then shrinks each one to a maximum long edge (800px by default) and removes the background. You get transparent PNGs named `First Last.png`, one at a time or as a zip.

## Install on Ubuntu (22.04 or 24.04)

Copy this folder to the server, then run:

```bash
cd roster-headshots
sudo ./install.sh
```

The script:

- installs Python
- creates a `headshots` service user
- puts the app in `/opt/roster-headshots`
- downloads the background-removal model (about 900 MB)
- starts a systemd service on port **8080**

When it finishes, it prints the address to open, for example `http://192.168.1.50:8080`.

Options:

| Command | What it does |
|---|---|
| `sudo ./install.sh --with-browser` | Also installs headless Chromium, for roster pages that only show players after JavaScript runs |
| `sudo PORT=9000 ./install.sh` | Uses a different port on the first install. Later, change `PORT` in `/etc/roster-headshots.env` |

To upgrade, copy the new version over and run `sudo ./install.sh` again. Your settings and past rosters are kept.

## Using it

1. Paste a roster URL, for example `https://godordt.com/sports/womens-basketball/roster`, and click **Find players**.
2. Check the names. Rename anyone whose name should be spelled differently, since the name becomes the file name. Untick anyone you don't need.
3. Set **Max size** if you want something other than 800px, then click **Process**.
4. Results appear on a checkerboard so you can see the transparency. Download single PNGs, or use **Download all (.zip)**.

You can change settings and click **Process again** on any past roster without scanning it again.

### Sites that block the server

Some athletics sites block anything that isn't a normal web browser. Many PrestoSports sites do this, behind an Amazon CloudFront firewall. For those, the app says **"This site blocks automated tools (HTTP 403)"**. Use the bookmark button instead:

1. In the app, open **Blocked site? Send the roster from your own browser**. Drag the **Send to Roster Headshots** button to your browser's bookmarks bar. This is a one-time setup for each browser.
2. Open the roster page in your browser, the same as you normally would.
3. Click the bookmark. The app opens in a new window with the players and photos already copied over from your browser. Review the names and click **Process**.

How it works:

- The bookmark sends the page as your browser shows it. That also helps with sites that build the roster with JavaScript.
- If a photo can't be copied (for example, one hosted on a different site), the server tries to download it itself.
- Each copy of the bookmark points at the server it was dragged from. If you move the app to a new address, drag the button again.
- If clicking it does nothing, allow pop-ups for that roster site.

### Settings in the page

| Setting | What it does |
|---|---|
| Max size (long edge) | Images larger than this are shrunk to fit. Smaller images are never enlarged. Default 800px. |
| Background removal model | **BiRefNet Portrait** gives the best hair edges and is the slowest. **ISNet** is a good, quicker middle ground. **U2-Net Human** is fastest and roughest. Other models download the first time you pick them. |
| Remove background | Untick to only resize. |
| Trim empty space | Crops each PNG tight to the player. Image sizes then vary, so leave it off if your board layout needs every image the same size. |
| Extra-fine edges | Alpha matting. Slower; sometimes cleaner around hair. |
| Include coaches & staff | Adds staff headshots to the list. |

The page remembers your settings in your browser.

## Server settings

Edit `/etc/roster-headshots.env`, then run `sudo systemctl restart roster-headshots`.

| Variable | Default | Meaning |
|---|---|---|
| `PORT` | `8080` | Port the app listens on |
| `HEADSHOTS_DEFAULT_MAX_EDGE` | `800` | Starting value for Max size |
| `HEADSHOTS_DEFAULT_MODEL` | `birefnet-portrait` | Starting model |
| `HEADSHOTS_PASSWORD` | *(empty)* | Set this to require a login. The username comes from `HEADSHOTS_USER` (default `admin`) |
| `HEADSHOTS_KEEP_DAYS` | `30` | Rosters older than this are deleted at startup. `0` keeps them forever |
| `HEADSHOTS_RENDER_JS` | `auto` | `auto` uses the headless browser only if a page shows no players without it. `always` and `never` are the other choices |
| `HEADSHOTS_ALLOW_PRIVATE` | `0` | Set to `1` to allow URLs on private network addresses |
| `HEADSHOTS_DATA_DIR` | `/var/lib/roster-headshots` | Where jobs and models are stored |

## Hardware

- Everything runs on the CPU; no graphics card is needed.
- BiRefNet Portrait needs about **3–4 GB of free RAM**. On a typical 4-core server, a 20-player roster takes a few minutes with it.
- For a smaller machine, set `HEADSHOTS_DEFAULT_MODEL=isnet-general-use`. It needs about 1 GB and is several times faster.

Images process one at a time, in the order they were queued. The web page stays usable while they run, and a job interrupted by a restart picks up where it left off.

## Which sites work

The app was tested against these roster layouts:

- Sidearm Sports list and card views, used by most NAIA, D-II and D-III schools (Dordt, Dakota State)
- Sidearm's newer platform, used by many D-I schools (South Dakota State, Alabama)

For other platforms, including PrestoSports, it falls back to finding links to player bio pages that contain a photo. It also strips the size settings from photo links, such as `?max_width=160`, so you get the full-resolution original. If a site lists players without photos, the app tells you. For sites that block the server, use the bookmark button.

## Troubleshooting

| Problem | Fix |
|---|---|
| Logs | `journalctl -u roster-headshots -f` |
| "This site blocks automated tools (HTTP 403)" | Use the **Send to Roster Headshots** bookmark (see above). |
| First run of a model is slow | It's downloading. Models are stored in `/var/lib/roster-headshots/models`. |
| Running out of memory | Switch to `isnet-general-use`. |
| Other computers can't reach it | `sudo ufw allow 8080/tcp` |

## Running without installing (for testing)

```bash
python3 -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt
python wsgi.py    # then open http://127.0.0.1:8080
```

## License

MIT. See [LICENSE](LICENSE).
