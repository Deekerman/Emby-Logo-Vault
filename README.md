# Emby channel logo vault

Back up, preview and restore live TV channel logos across all three Emby
channel image slots, and across Dispatcharr. Built for IPTV setups where a
provider or EPG refresh can silently replace your channel artwork.

Single Python file, standard library only, no pip install. Python 3.8 or newer.

## Why

Emby has no export for channel logos. If an M3U or EPG source overwrites them,
they are gone. This keeps a local copy, tells you what changed, and pushes the
good version back.

One vault holds every logo you like. From there you push to Emby, or to
Dispatcharr, or to both. The two are separate actions: nothing reaches either
server as a side effect of the other.

Both servers are optional, so long as you configure one. Run it against Emby
alone, Dispatcharr alone, or both together.

## Emby's three logo slots

| Slot | Used on | Notes |
|---|---|---|
| `Primary` | light backgrounds | the historic channel logo, usually dark artwork |
| `LogoLight` | dark backgrounds | plain light artwork |
| `LogoLightColor` | dark backgrounds | the default on most clients |

Primary is dark art for light backgrounds and the LogoLight pair is light art
for dark backgrounds. That inversion is why the interface has a background
switcher: you cannot judge a logo without seeing it on the background it will
actually appear on.

Dispatcharr holds one logo per channel, not three, so it appears as a single
fourth column. Leave it unconfigured and nothing changes; configure it on its
own and that one column is the whole grid.

## Install

Three ways: paste a compose file into Dockge or Portainer, clone and build
with Compose, or just run the script.

### Docker, pasted into Dockge or Portainer

No checkout needed. This pulls a published image, so it is the whole stack:

```yaml
services:
  logovault:
    image: ghcr.io/deekerman/emby-logo-vault:latest
    container_name: logovault
    restart: unless-stopped
    user: "1000:1000"
    environment:
      EMBY_URL: "http://192.168.1.10:8096"
      EMBY_API_KEY: "replace_me"
      # DISPATCHARR_URL: "http://192.168.1.10:9191"
      # DISPATCHARR_API_KEY: "replace_me"
      TZ: "UTC"
    ports:
      - "8077:8077"
    volumes:
      - vault:/vault
volumes:
  vault:
```

Fill in Emby, Dispatcharr, or both, and delete the lines for whichever you do
not have. Use addresses the *container* can reach: `localhost` means the
container itself, so use a LAN IP. The vault is a named volume, so there is no
directory to create and no ownership to get right.

The longer version, with the healthcheck and comments, is
[`contrib/docker-compose.ghcr.yml`](contrib/docker-compose.ghcr.yml).

**That port is open to your LAN and the interface has no authentication.**
Use `"127.0.0.1:8077:8077"` instead if you only browse from the Docker host.
See [SECURITY.md](SECURITY.md).

### Docker Compose from a checkout

Builds the image locally instead of pulling it:

```bash
git clone https://github.com/Deekerman/Emby-Logo-Vault.git
cd Emby-Logo-Vault
cp .env.example .env
editor .env                 # fill in whichever servers you have
mkdir -p vault && sudo chown "$(id -u):$(id -g)" vault
docker compose up -d
```

Open `http://localhost:8077`. See [Docker notes](#docker-notes) for the
details that bite: container networking, file ownership and the open port.

### Just the script

```bash
git clone https://github.com/Deekerman/Emby-Logo-Vault.git
cd Emby-Logo-Vault
chmod +x emby_logo_vault.py
```

There is nothing to install. The script imports only the standard library.

## Setup

Configure Emby, Dispatcharr, or both. Either server on its own is a complete
setup; the columns, the buttons and the command line all follow whichever you
have configured.

### Emby

Get an API key from Emby: Dashboard > Advanced > API Keys > New API Key.

```bash
export EMBY_URL="http://192.168.1.10:8096"
export EMBY_API_KEY="your_key_here"
export EMBY_LOGO_VAULT="/opt/logovault/vault"

./emby_logo_vault.py
```

Open `http://your-host:8077`.

First run: press **Deep scan**, confirm the logo columns populate, then
**Back up everything**.

### Dispatcharr

```bash
export DISPATCHARR_URL="http://192.168.1.10:9191"
export DISPATCHARR_API_KEY="your_key_here"
```

The key comes from Dispatcharr's API keys, or use
`DISPATCHARR_USER` and `DISPATCHARR_PASS` instead and it logs in for a token.
Pushing needs an admin level account, since uploading a logo does.

### One server or two

Set both and you get four columns: the three Emby slots and Dispatcharr.

Set only Dispatcharr and you get one column, one push button, and a vault that
holds one logo per channel. There is no Deep scan and no Fill blanks, because
both are about Emby's three slots. `restore` then defaults to Dispatcharr, so
`restore --force` on its own does the right thing.

Set only Emby and nothing differs from before Dispatcharr existed.

Set neither and it says so and stops.

Either server being unreachable leaves the other working; the page says which
one is down in the footer rather than failing to load.

## Web interface

**Preview background** switches every tile between white, near black and a
transparency checker. The checker catches artwork with a baked in white box
instead of a real alpha channel.

**Filters** narrow to All, Changed, Not saved, Edited or Excluded, plus a
channel name search. Every bulk action respects the current filter.

**Selection** bar offers Every cell, one button per slot, and Clear. Each is a
toggle. There is a per channel checkbox too. Empty slots are never selected.
The footer buttons show how many of your selection each action can actually act
on, since pushing needs vault artwork and saving needs artwork on the server.

**Push to Emby** and **Push to Dispatcharr** are separate buttons. Each takes
only the cells belonging to its own destination, so selecting everything and
pressing one of them cannot touch the other server.

**Per cell actions** appear on hover:

- **Copy to** duplicates that slot's artwork into either of the other two
- **From vault** picks artwork already held, folded by content hash so a logo
  shared by six channels appears once
- **Upload** takes a file from your computer, or drag one onto the cell
- **Forget** drops it from the vault

Everything writes to the vault only. Nothing reaches Emby until you push.

**Groups** lets you exclude whole categories from bulk operations: events, PPV,
adult, 24/7 filler. Tick a group and it is skipped by **Back up everything**,
**Fill blanks** and the command line, while the per cell buttons still work on
it, so you can always fix one channel by hand.

Groups are read from both servers. Emby imports M3U `tvg-group` values as tags,
and Dispatcharr has its own channel groups, which it reports with any override
applied. Both usually come from the same M3U, so a group with the same name on
each side is one entry, and one tick covers a channel on both servers. A
Dispatcharr group is enough on its own: if Emby has no tag for a channel but
Dispatcharr files it under Events, ticking Events still skips its Emby slots.

If neither server reports groups, use the name patterns box instead: one rule
per line, matched anywhere in the channel name, case insensitive, or prefix a
line with `re:` for a regular expression.

## Command line

```bash
./emby_logo_vault.py backup             # save every logo to the vault
./emby_logo_vault.py status             # drift report, changes nothing
./emby_logo_vault.py restore --preview  # what a push would change
./emby_logo_vault.py restore            # push the vault back to Emby
./emby_logo_vault.py restore --force    # push everything regardless

./emby_logo_vault.py restore --target dispatcharr   # push to Dispatcharr only
./emby_logo_vault.py restore --target both          # push to each in turn

./emby_logo_vault.py fill                              # copy Primary into empty slots
./emby_logo_vault.py fill --source LogoLightColor      # copy a different slot
./emby_logo_vault.py fill --source Dispatcharr         # seed Emby from Dispatcharr
./emby_logo_vault.py fill --overwrite                  # replace filled slots too

./emby_logo_vault.py groups             # list groups from both servers
./emby_logo_vault.py exclude "Events" "PPV"
./emby_logo_vault.py include "Sports"
```

`restore` defaults to `--target emby` whenever Emby is configured, so existing
scripts and timers keep pushing only to Emby. With Dispatcharr configured on
its own it defaults to `--target dispatcharr`. Naming a target you have not
configured is refused rather than silently doing nothing.

`backup` saves from both servers when both are configured. `status` prints a
column per slot. `fill` needs two slots to copy between, so it is unavailable
with Dispatcharr alone.

`serve` is the default when no subcommand is given. It takes `--host`, `--port`
and `--open`.

## How it decides what changed

Matching is by normalized channel name, not Emby item ID. A tuner rebuild or an
M3U regeneration assigns new IDs, which would orphan an ID keyed backup.

Drift detection compares Emby's image tags first, falling back to a sha256 byte
comparison when tags are unavailable. So a source that swaps in its own artwork
is caught, rather than only missing artwork being noticed.

**Deep scan** exists because some Emby builds omit LogoLight tags from the
channel list response. It queries each image endpoint directly. Slower, so it is
a button rather than the default, but the CLI `backup` always deep probes.

For Dispatcharr the equivalent of an image tag is the logo's URL, which is
unique per logo row, so drift is spotted without downloading anything.

## Why pushing to Dispatcharr sticks

Dispatcharr keeps provider metadata in a channel's own fields and your edits in
a separate override record. An M3U sync rewrites the fields and leaves the
override alone. So for a channel Dispatcharr created from your M3U, this writes
the logo as an override, and a refresh cannot undo it. Channels you made by
hand have no override and sync never touches them, so there it writes the field
directly.

Dispatcharr's M3U then publishes whichever logo wins, which is how Emby ends up
with your artwork on its next guide refresh. That makes pushing to Dispatcharr
the durable fix and pushing to Emby the immediate one. Doing both is reasonable:
one takes effect now, the other survives the next refresh.

Dispatcharr accepts PNG, JPEG, GIF, WebP and SVG up to 5 MB. Bitmaps are
refused before anything is uploaded.

## Vault layout

```
vault/
  manifest.json              current state
  manifest.<timestamp>.json  previous snapshots, kept automatically
  exclusions.json            group and name pattern rules
  images/                    the artwork itself
```

Backups snapshot the old manifest before overwriting, so running a backup after
a bad source has already clobbered things does not destroy your good copy.

## Docker notes

The image is `python:3.13-alpine` plus the one script, about 70 MB. It runs as
uid 1000, not root.

It is published to `ghcr.io/deekerman/emby-logo-vault:latest` for `amd64` and
`arm64`, rebuilt on every push to `main`. The repository's own
`docker-compose.yml` builds from source instead, so a checkout always runs the
code in front of you rather than whatever was published last.

**Reaching your servers.** `EMBY_URL` and `DISPATCHARR_URL` must be addresses
the *container* can reach. `localhost` means the container itself, so it will
not work:

| Where Emby or Dispatcharr runs | What to use |
|---|---|
| Another machine on the LAN | its IP, e.g. `http://192.168.1.10:8096` |
| Docker on this host, different compose project | the host's LAN IP, or `http://172.17.0.1:8096` |
| The same compose project | the service name, e.g. `http://emby:8096` |

**File ownership.** The vault is bind mounted to `./vault` so your artwork
lives on the host where you can back it up. If Docker creates that directory
it will belong to root and the container cannot write to it, so create it
yourself first. The container tells you plainly if it cannot write, rather
than failing on the first save:

```bash
mkdir -p vault && sudo chown "$(id -u):$(id -g)" vault
```

If your user is not 1000, set `PUID` and `PGID` in `.env` to match (`id -u`,
`id -g`).

**The port.** `docker-compose.yml` publishes to `127.0.0.1:8077` only, because
the interface has no authentication. To reach it from elsewhere on your LAN,
change the mapping to `"8077:8077"` and read [SECURITY.md](SECURITY.md) first.

**Command line inside the container:**

```bash
docker compose exec logovault python /app/emby_logo_vault.py status
docker compose exec logovault python /app/emby_logo_vault.py backup
docker compose exec logovault python /app/emby_logo_vault.py restore --preview
```

**Scheduled backups** are an opt-in second service, the equivalent of the
systemd timer below. Daily by default; set `BACKUP_INTERVAL` in seconds.

```bash
docker compose --profile backup up -d
```

Read the caution about scheduled backups at the end of the next section before
you enable it.

## Running as a service

Without Docker. A unit file and an environment file template are in
[`contrib/`](contrib).

```bash
sudo useradd --system --home /opt/logovault --shell /usr/sbin/nologin logovault
sudo mkdir -p /opt/logovault/vault
sudo cp emby_logo_vault.py /opt/logovault/
sudo chown -R logovault:logovault /opt/logovault

sudo cp contrib/logovault.service /etc/systemd/system/
sudo cp contrib/logovault.env.example /etc/logovault.env
sudo chmod 600 /etc/logovault.env
sudo editor /etc/logovault.env          # fill in EMBY_URL and EMBY_API_KEY

sudo systemctl daemon-reload
sudo systemctl enable --now logovault
```

A scheduled backup keeps the vault current, but consider whether you want one.
If a bad source overwrites your logos on Saturday, Sunday's run bakes the bad
version in as the new backup. The manifest snapshots give you a way back, but
you would have to go looking. For a frozen known good state, run backups by hand.

## Cautions

There is no authentication on the interface and the API keys sit in the
environment, so keep the port on your LAN.

The vault directory holds the only copy of your logos. Put it somewhere your
existing backups already cover.

Copying Primary into a logo slot is often useful, since many providers ship only
one logo, but it is not universally safe. Primary is dark artwork, and a black
wordmark on a dark guide is invisible. Check the dark preview before pushing.

## Development

The tests use only `unittest` from the standard library and never touch a real
Emby server.

```bash
python3 -m unittest discover -s tests -v
python3 -m compileall -q emby_logo_vault.py

docker build -t emby-logo-vault:local .     # the image, if you changed it
docker compose config --quiet               # validate the compose file
```

See [CONTRIBUTING.md](CONTRIBUTING.md).

## Licence

[MIT](LICENSE).
