# Configuration

What Berth reads: the **host config**, a YAML file installed with the host, and three files in the data folder that only Berth writes: the **models and workloads file**, `workloads.json`, the [settings that Berth keeps](#settings-that-berth-keeps), `settings.json`, and the [keys that Berth keeps](#keys-that-berth-keeps), `keys.json`. This page is the reference for every setting, and for installing Berth, running it as a service and backing it up. The reasons are in [design.md](design.md), and the host config to copy is [berth.example.yml](../config/berth.example.yml). [berth.first-start.example.yml](../config/berth.first-start.example.yml) has every setting, for a host that is set up from a file.

## Commands

| Command | What it does | Exit code |
|---|---|---|
| `berth check --config <path>` | Checks the host config, `workloads.json` and, when they are there, `settings.json`, `keys.json` and the [custom options](#custom-options) file, prints each problem, a note when the memory budget is above [the GPU limit of macOS](#the-gpu-limit-of-macos) or that limit is too high, then who shares the memory budget when an oMLX does, then what each name would get. Starts no engine and opens no listener | `0` when there is no problem, `1` when there is one, `2` for a wrong command line |
| `berth serve --config <path>` | Makes the same checks, reads the key files, then listens and serves until it is asked to stop. What it answers is in [http-api.md](http-api.md) | `0` after a stop, `1` when it cannot start |
| `berth settings --config <path>` | Shows the [settings that Berth keeps](#settings-that-berth-keeps), or what is wrong with them. No key and no path of a program is among them. `--restore` and `--reset-addresses` repair them while Berth is stopped: [When nobody can reach Berth](#when-nobody-can-reach-berth) | `0`, or `1` when something is wrong with them or they cannot be repaired |
| `berth videos --config <path>` | Runs the converter for clients that want MP4 files, a program of its own beside Berth with its own settings file: [videos.md](videos.md) | `0` after a stop, `1` when it cannot start |
| `berth --version` | Prints the version | `0` |

`--config` has no default. Problems go to standard error, one per line, with the file and the setting. A message never repeats a key, a key file's path or an engine command.

There are two kinds of problem:

- **Berth cannot start**: a file that cannot be read or does not follow this page, the [custom options](#custom-options) file among them, a missing file with the admin key, or, before the first start, another missing key file or key variable, or resident models that do not fit together. For `berth serve` also a key file without a usable key, a `listen` address in use, or another Berth on the same `data_dir`.
- **A name cannot be served**: the reason is shown and every other name still works. Examples are an unknown alias, a missing model file, a setting the engine does not allow, or a model that can never fit. A model folder or engine program that is not there is reported the same way.

A mistake in `settings.json` or `keys.json` is of the second kind, so that the web UI can be opened to repair it: see [Settings that Berth keeps](#settings-that-berth-keeps) and [Keys that Berth keeps](#keys-that-berth-keeps).

`berth check` fails on both. `berth serve` stops only on the first kind. An oMLX that does not answer is no problem of either kind: Berth starts, and requests for its models wait for it.

`berth serve` reads its files once, at the start. While it runs, models, workloads, and the settings and keys that Berth keeps are edited through the [management API](http-api.md). Its log goes to standard error: see [The log](#the-log).

### Stopping

Ctrl-C, `SIGTERM`, and on Windows Ctrl-Break stop Berth. It takes no more connections, refuses requests that wait with `503`, and gives running answers 30 s to end. Then it stops the engine instances it started and unloads its models from oMLX, which may take 10 s more, and 30 s for a `splash` instance with a persistent prompt cache. So **a service manager has to allow more than 40 s, or 60 s with such a `splash` engine,** before it kills Berth. **On macOS the whole stop takes about 50 s at most**, also when an engine hangs: running answers get 15 s, and engines the rest, which is at least about 30 s. See [As a service on macOS](#as-a-service-on-macos). Asked a second time, Berth cuts the running answers off. Ending the process in another way, on Windows also by closing its console, can leave engine instances running; the next start stops them. One that does not stop then is killed after 10 s, and Berth answers after that.

### As a service on macOS

[berth.launchd.example.plist](../config/berth.launchd.example.plist) is a launchd service to copy. What matters in it:

| Key | Value | Otherwise |
|---|---|---|
| `ExitTimeOut` | 60, the most that current macOS gives | launchd kills Berth too early, and the engines run on. Without it a LaunchAgent on macOS 27 was given 5 s: the running answer was cut off, and `llama-server` ran on until the next start of Berth |
| `KeepAlive` | `SuccessfulExit` false | Berth is not started again after a crash. launchd does not end `llama-server` then; the new Berth does |
| `UserName` | An account of its own, see [Files and accounts](#files-and-accounts) | Berth, and the engines it starts, run as root |

`ExitTimeOut` and `KeepAlive` were tried on macOS 27 with a LaunchAgent, with an `ExitTimeOut` of 90: a stop during an answer, a restart and a crash. A LaunchDaemon with the same values, under an account of its own, runs on the inference host since 2026-12-23. A start at boot has not been seen yet.

**launchd ends Berth after 60 s, whatever `ExitTimeOut` says.** [Apple's support confirms it](https://developer.apple.com/forums/thread/854315): the limit is there since macOS 26.4 and has no supported way around it. Seen on macOS 27.2.1 with an `ExitTimeOut` of 150 (2026-12-31). Berth is done before that, also when an engine hangs: see [Stopping](#stopping). Up to `1.0.0rc3` it was not when an engine hung during an answer: launchd ended Berth first, and the engine ran on with its memory until the next start.

So when an engine does not answer, first stop its running requests on the State page, then unload its model and wait until it is gone, before you stop or restart Berth. This way has not been tried with an engine that really hangs.

| To | Run |
|---|---|
| Install and start | `sudo launchctl bootstrap system /Library/LaunchDaemons/com.example.berth.plist` |
| Restart | `sudo launchctl kickstart -k system/com.example.berth` |
| Stop and remove | `sudo launchctl bootout system/com.example.berth`. It may return before Berth has stopped |

A changed file is read only when the service is removed and installed again. oMLX keeps a service of its own.

**Open files**: launchd gives a program 256, and each request takes two, so there would be room for about 120 at once, those that wait included. Berth raises that for itself at its start, to 10,240 or about 5,000 requests, so the service needs no setting for it. The log says how many it has. The engines Berth starts keep the 256: [design.md](design.md), "The limit on open files".

### As a service on Linux

[berth.systemd.example.service](../config/berth.systemd.example.service) is a systemd unit to copy. What matters in it:

| Setting | Value | Otherwise |
|---|---|---|
| `KillMode` | `mixed`: only Berth is asked to stop, and what is left once it has ended is killed | With the default, `control-group`, systemd stops the engines at the same moment as Berth, and running answers are cut off. With `process`, engines run on after a crash of Berth and keep their memory until it has started again |
| `TimeoutStopSec` | Above 40, or 60 with a `splash` engine; here 90 | The host's default counts. It is 90 unless somebody has changed it |
| `Restart` | `on-failure` | Berth is not started again after a crash. A Berth that cannot start is tried again every `RestartSec` |
| `OOMPolicy` | `continue` | When the kernel kills one engine because memory is short, systemd stops Berth and the other engines too, and starts Berth again |
| `LimitCORE` | `1`, not `0`: no memory dump after a crash | Berth's memory, with keys and requests in it, can be written to disk. On Ubuntu 24.04 `apport` left it in `/var/crash`, also with `0`: the kernel hands the dump to such a program whatever the limit, except with `1` |
| `User` | An account of its own, see [Files and accounts](#files-and-accounts) | Berth, and the engines it starts, run as root |

**Open files** need no setting: systemd gives a service 1024, enough for about 500 requests at once, and Berth raises that for itself as on macOS. A `LimitNOFILE` below 10,240 is a hard limit too and keeps it there.

After a crash the engines are therefore gone before Berth starts again, and Berth finds nothing to clean up. Why this and not Berth's own cleanup: [design.md](design.md), "Engine instances".

Tried on Ubuntu 24.04 with systemd 255, with a fake engine and with a real `llama-server`: `systemd-analyze verify`, a start at boot, a stop during an answer, restarts and crashes. With the fake one only: an engine killed for lack of memory, and the other two values of `KillMode`. The longest stop, with an answer that does not end and an engine that has to be killed, took 42 s. `LimitCORE` was added after the start at boot was tried.

| To | Run |
|---|---|
| Check the file, once Berth is installed | `systemd-analyze verify /etc/systemd/system/berth.service`. It prints nothing when all is well |
| Install and start | `sudo systemctl daemon-reload`, then `sudo systemctl enable --now berth` |
| Restart | `sudo systemctl restart berth` |
| Stop | `sudo systemctl stop berth`. It returns once Berth has stopped |
| Remove | `sudo systemctl disable --now berth`, delete the file, then `sudo systemctl daemon-reload` |
| Read the log | `journalctl -u berth` |

### As a service on Windows

**Not supported**: the owner decided on 2026-12-25 to leave it out, because Berth runs on Windows for development and tests only. This is what is known, for whoever tries it. Berth is a console program and does not answer the Windows service manager, so it needs a service wrapper, a program that runs another one as a service. The wrapper has to:

- **Run `berth.exe serve --config <path>` in a console**, under an account of its own ([Files and accounts](#files-and-accounts)).
- **Ask Berth to stop with Ctrl-C or Ctrl-Break, once.** Ending the process or closing its console leaves the engine instances running until the next start of Berth. A program can turn Ctrl-C off for those it starts. Berth then does not notice it, and only Ctrl-Break is left.
- **Wait more than 40 s**, such as 90, before it ends Berth. By their documentation WinSW waits 15 s and NSSM 1.5 s unless they are told otherwise.
- **Start Berth again** when it ends with another exit code than `0`.

Tried on Windows 11 without a service, with the installed `berth.exe` and a fake engine: Ctrl-C and Ctrl-Break sent to its console during an answer each let the answer end and stopped everything, with exit code `0`. With Ctrl-C turned off it went on running. After it was killed, the engine ran on, and the next start stopped it.

**Not tried**: Berth behind any real wrapper, how that asks it to stop, and a start at boot. Also how long Windows waits when it shuts down itself. That may be less than 40 s, and then running answers are cut off.

## Installing, updating and going back

One package serves every OS, with the web UI in it. Each [release](https://github.com/cmacnichol/Berth/releases) has it attached, as `berth-<version>-py3-none-any.whl` with the `requirements.txt` that belongs to it. For any other commit, build it from this repository. **It is not on a package index**: `pip install berth` installs an unrelated project. Each build gets a folder of its own on the host, and a link, `current`, says which one the service runs. The one before stays there, so going back needs no build and no download.

The commands are for bash and zsh, on Linux and macOS, with the paths of the examples. `<build>` stands for a name you choose for a build, such as its date and commit: the version number does not change with every commit. They were run on Ubuntu 24.04. On macOS only the installing was, with Python 3.15, without `sudo`, the account and the link.

### Build

Not needed for a release: download its two files instead. Otherwise, in the repository, on any machine with [uv](https://docs.astral.sh/uv/), at the commit you want:

```sh
uv build
uv export --quiet --locked --no-dev --no-emit-project --output-file dist/requirements.txt
```

Copy the two files, `berth-*.whl` and `requirements.txt`, to the host. The second file names the exact version and checksum of every package Berth needs, as it was tested. For the first install, copy the example host config and the service example too.

### Install a build

The host needs Python 3.12 or later, on Debian and Ubuntu with the package `python3-venv`, and has to reach a package index. Use a Python that Berth's account can run too, so not one in somebody's home folder.

```sh
build=/usr/local/berth/<build>
sudo mkdir -p /usr/local/berth
sudo python3 -m venv $build
sudo $build/bin/pip install --require-hashes -r requirements.txt
sudo $build/bin/pip install --no-deps berth-*.whl
```

**The first time only**, make an account without a login for Berth, on Linux with `sudo useradd --system --user-group --no-create-home --shell /usr/sbin/nologin service-user`. Then make the link, the files and a new admin key. Run again, this would replace that key:

```sh
sudo ln -sfn $build /usr/local/berth/current
sudo mkdir -p /usr/local/etc/berth
sudo install -m 644 berth.example.yml /usr/local/etc/berth/berth.yml
sudo install -o root -g service-user -m 640 /dev/null /usr/local/etc/berth/admin.key
openssl rand -hex 32 | sudo tee /usr/local/etc/berth/admin.key > /dev/null
sudo install -d -o service-user -g service-user -m 700 /usr/local/var/berth
```

Set the host's own values in `berth.yml` and check it, as Berth's account, so that files this account cannot reach are found too. With the short example it says that the memory budget and the model folders are not set yet, and that is all right:

```sh
sudo -u service-user /usr/local/berth/current/bin/berth check --config /usr/local/etc/berth/berth.yml
```

Then install the service: [on macOS](#as-a-service-on-macos) or [on Linux](#as-a-service-on-linux).

### Set up a new Berth

A new Berth listens at `127.0.0.1:8080`, so only the host itself can reach it, and serves nothing yet.

1. Open `http://127.0.0.1:8080` on the host and sign in with the admin key. From another computer, go through SSH: `ssh -L 8080:127.0.0.1:8080 <host>`, and open the same address there. Or put `listen: <address>:<port>` in the host config before the first start.
2. **Settings page**: the memory budget and the model folders, or the catalog as the source. Save.
3. **Engines page**: add the engines. Then choose the default engines on the Settings page.
4. **Keys page**: a key for each client.
5. **Settings page, "How Berth is reached"**: the address for the network, and the public URL or the trusted proxies when a reverse proxy is before Berth. Save, and sign in at the new address [within 5 minutes](#a-change-of-how-berth-is-reached).
6. **Models page**: register the models.

To do this from a file instead, start with [berth.first-start.example.yml](../config/berth.first-start.example.yml).

### Update

1. Read [CHANGELOG.md](../CHANGELOG.md) for every version since your build. It says which host configs need a change, and what to do before you go back.
2. Install the new build beside the old one, with the first block above.
3. Check your files with it, while the old one goes on serving: `sudo -u service-user $build/bin/berth check --config /usr/local/etc/berth/berth.yml`.
4. Keep the files as they are now, in the folder of the build they belong to: `sudo cp -p /usr/local/etc/berth/berth.yml /usr/local/var/berth/workloads.json /usr/local/berth/<former build>/`, and the same with `/usr/local/var/berth/settings.json` if it is there. `keys.json` beside it holds keys: a copy needs the same care.
5. Change the host config if step 1 or 3 asks for it, switch with `sudo ln -sfn $build /usr/local/berth/current`, and restart the service. That unloads all models.

Delete the folder of the build before once you no longer want to go back to it.

### Go back

1. Ask the former build whether it accepts the files of today: `sudo -u service-user /usr/local/berth/<former build>/bin/berth check --config /usr/local/etc/berth/berth.yml`. A Berth refuses a setting that it does not know.
2. Stop the service.
3. Only if it refused a file: put back the one you kept, with `sudo cp -p`. With `workloads.json`, every edit since the update is lost, so [export](#backup) first. A Berth from before 2026-12-27 refuses `usage_keep_days` in the host config: there it is enough to take that line out.
4. Only if the former build is from before 2026-12-27 and `inference_file` has [names of clients](#key-files): take `client=<name>` out of each line and leave the key. Such a Berth does not start with a name, and says which line is not a key. Step 1 does not find this, because `berth check` does not read the key files.
5. Only if the former build is from before 2026-12-28: it does not know `settings.json` and goes by the host config. Write the values of the web UI's Settings and Engines pages there, in the [form they have in the host config](#settings-that-berth-keeps), and take `programs` and `custom_options_file` out. It needs `listen`, `memory`, `models` and `engines` there. A build of that day that has the Settings page and no Engines page needs only the engines there. With the catalog source, give `catalog.inventory_cache` too: the path of `inventory.json` in `data_dir`.
6. Only if the former build is from before `keys.json`: it goes by the key files of the host config, so **a key that you took back on the web UI's Keys page works again**. Bring the files up to date first: take such keys out, and put in the ones you added. Berth cannot give you those, because it keeps no inference key and shows none.
7. Switch the link to the former build, and start the service.

Leave `usage.sqlite3` where it is. A Berth from before 2026-12-27 does not know it, and the usage totals go on after the next update, without the time in between. A later one that finds a file with a newer layout than its own leaves it alone, says so in the log, and keeps its totals in memory only.

### On Windows

The same, with `py -m venv <folder>` and `<folder>\Scripts\python -m pip install …`. In place of the link, give the service the path of the build's `Scripts\berth.exe`. Tried on Windows 11, without a service: installing, `berth check` and `berth serve`.

## Files and accounts

Berth needs an account of its own, without a login and without administrator rights. The engine instances it starts run under the same account.

| File | Who writes it | What Berth's account may do |
|---|---|---|
| The builds and the service definition | The administrator | Read and run, not write |
| Host config | The administrator | Read, **not write**: it names the programs that Berth runs |
| The file with the admin key, and the other key files until Berth has [taken them over](#keys-that-berth-keeps) | The administrator | Read, not write. No other account needs to read them, except the catalog's agent its token |
| `data_dir` | Berth | Everything. No other account may have any access: `keys.json` there holds keys. Berth lets only its own account read that file, but on Windows it has the rights of the folder |
| Model files | You, or the catalog | Read. Berth itself opens none, but the engine instances do |
| Engine programs | The administrator | Run, not write |
| The log | The service manager's journal, or on macOS the file in the service definition | Nothing with a journal. On macOS, write that file |

## Backup

Registered models, model defaults and workloads have their only record in Berth. An **export** has them all: "Export entries" on the web UI's Backup page, or `GET export` of the [management API](http-api.md). It holds no key and no model file. `workloads.json` in `data_dir` has the same content. Berth replaces that file in one step, so a copy of it is whole at any time, and a scheduled backup can take it without a key.

The Settings page has an export of its own, "Export settings" on the same page or `GET settings/export`. It has the [settings that Berth keeps](#settings-that-berth-keeps), the engines among them, and no key and no path of a program. `settings.json` in `data_dir` is the same, and a copy of it is whole at any time too.

What else to keep:

- **`inventory.json`** in `data_dir`, with the catalog source, needs no backup: Berth asks the catalog for it again.
- **The host config and the service definition**, wherever the host is set up from. The host config has the [programs](#programs) of the engines. With it the [custom options](#custom-options) file, if there is one.
- **The keys**, in a store for secrets and not beside the rest. Or make new ones after a loss, and give them to the clients. `keys.json` in `data_dir` has the catalog's token and oMLX's keys in clear, and a digest of each inference key, with which Berth accepts the clients again after it is put back. It is in no export, so leave it out of a backup that others can read.
- **`omlx-settings.json` and `omlx-profiles.json`** in `data_dir`, if they are there. They are of use only with the same oMLX.
- **`usage.sqlite3`** in `data_dir`, the [usage totals](http-api.md#usage-totals). Nothing else has them. It holds the names of clients, and no key and nothing of a request or answer. While Berth runs, do not copy the file itself: Berth may be writing it. Have SQLite make the copy, which is whole at any time. It lacks what Berth has not written yet, 10 s at most:

  ```sh
  sudo -u service-user sqlite3 /usr/local/var/berth/usage.sqlite3 ".backup '/usr/local/var/berth/usage.backup'"
  ```

  To restore it, stop Berth, and put the copy in the place of `usage.sqlite3`.

Leave out everything else in `data_dir`, and the inventory. They say what was true at that moment. With the catalog source, let Berth start while the catalog answers after a restore.

**To restore into an empty `data_dir`**: the export, or the copy, becomes `workloads.json` before Berth starts.

```sh
sudo install -d -o service-user -g service-user -m 700 /usr/local/var/berth
sudo install -o service-user -g service-user -m 600 <export> /usr/local/var/berth/workloads.json
sudo -u service-user /usr/local/berth/current/bin/berth check --config /usr/local/etc/berth/berth.yml
```

The export of the settings becomes `settings.json` in the same way. Without it, the first start takes the settings from the host config.

**Or into a new Berth that runs**: import the files on the Backup page, or with `POST import` and `PUT settings`.

Both give the same entries. They name engines and paths, so there have to be engines with the same names, and the model files have to be where they were. An entry that cannot be served is kept, and shown with the reason.

## The log

Berth writes one line for each event to standard error, with the time, the level and the part of Berth. A service manager puts it in a file or a journal.

| Level | What |
|---|---|
| `ERROR` | Something in Berth or on its disk is wrong: an edit that could not be written, an unreadable file, an error in Berth itself with its place in the code |
| `WARNING` | A client's request that failed, with the client's name, a load that failed, an engine that stopped or does not answer, a catalog that does not answer or refuses, a setting to change in oMLX, and a file of usage totals that cannot be used: once, until it can be again |
| `INFO` | Start and stop, how many files may be open, each load that starts, is ready or is unloaded, with why, and each edit. Also a client that left before its answer was complete, a request that was stopped by hand, with its load, and a request to the management API that was refused, such as an edit that has to be confirmed |
| `DEBUG` | Only with `log_level: debug`: every inference request with the client's name and how long it waited and took, and what the scheduler does. Answered `GET` requests are left out, because the UI sends one every few seconds |

To follow a problem:

- **A request** has an id of its own, the same in all its lines: `request 3f2a9c1e failed: POST /v1/chat/completions for coding from client story-app, 502 load_failed after 12.4 s: the engine could not load it`. Find it by its time, model and client; the client is not told the id. [State](http-api.md) shows the same id while the request runs. At `debug`, the line about its place names the load that answered.
- **The client** is the name that its key has on the Keys page, or `unnamed` ("[Keys that Berth keeps](#keys-that-berth-keeps)"). It says whose key it was, and nothing about where the request came from.
- **A load** is named by the first 8 characters of its `id` in [state](http-api.md), with its alias and engine.
- **A key that is refused** is logged with the address the request came from, which is the reverse proxy's when there is one. A browser that has not signed in yet shows only at `debug`.
- **An error that the engine answers** is logged with its status only, because the text can quote the request. The client has the text. An error that an engine sends inside a streamed answer that began with `200` is passed on and not logged.
- **A reason that the catalog gives** has `...` where Berth left something out: a folder, an address, or a name that it does not know. The catalog has the whole reason.
- **An engine that ends after it was ready** leaves only its exit code. Its output can quote requests, so Berth does not keep it.

**At no level**: request and response bodies, keys, what is in a wrong line of a key file, engine commands and addresses, folders, or a model name that Berth does not know. What the engines write down is in "What engines keep of requests" below.

**Size**: Berth does not limit or rotate the log. A service manager with a journal does. launchd does not: the file in the example service grows until something shortens it. Berth keeps writing to the file it was started with, so after a tool has renamed that file, restart Berth, which also unloads its models. Not tried on macOS yet. Turn `debug` off again after use.

## What engines keep of requests

Berth stores no request and no answer. Each engine has rules of its own, and Berth neither changes them nor looks after the files.

| | `llama-server` | `mlx-serve` | oMLX |
|---|---|---|---|
| Requests to `/v1/responses`, with their answers | Nothing | The last 256, in memory until the model is unloaded | **The last 1,000, as text in files.** They outlast an unload and a restart |
| What any request leaves on disk | Nothing | Nothing | **The prompt cache, on by default**: what the model has computed from prompts and answers |
| Its log | Berth keeps none of its output | The same, and no log file, because Berth turns it off | The part it cannot use of a request it refuses with `422`. At its log level `trace` also the text of requests and answers. With its setting "Save logs to disk" off there is no log file |

**Splash** writes no `/v1/responses` file. **Its prompt cache is on by default and, with `prompt_cache: persistent`, keeps prompts and replies unencrypted on disk**: see "The prompt cache of Splash", also for how to turn it off. A trial of 1.9.2 with the cache off found no text of a prompt or answer in its output or files. **Read in its source, not tried**: for video and PDF input it writes temporary files below `TMPDIR`, and it deletes them. The project owner accepted this on 2026-12-28.

The files of oMLX and its log line for a `422` were seen with a real one. The rest was read in the source: `llama-server` of commit 1d113fe07, `mlx-serve` of 9b6e8e1 and oMLX 0.8.9.

**Speech**: oMLX writes a voice that a client sends as `ref_audio` to a temporary file and deletes it after the answer. `mlx-serve` writes no file. Its output, which Berth throws away, names a voice that Kokoro does not have, and the text only at `debug`, which Berth does not offer. Read in the source of 0.8.9 and 26.12.6, not tried.

**Recordings to write down** (read in the source of `mlx-serve` 26.12.6 and oMLX 0.8.9, not tried): `mlx-serve` keeps them in memory only. **oMLX writes each to a temporary file** and deletes it when it has answered. One can stay behind when oMLX is killed meanwhile. Neither logs what was said or the name of the client's file.

**Basalt** writes prompts and replies to disk by default, in its session log. Berth always turns that log off, keeps the prompt cache in memory, and offers no option that changes either. Basalt's own log, `.basalt/logs/app.log` in its home folder below `data_dir`, has what it prints: the lines that were looked at hold counts and sizes, which is no proof for all of them. Berth does not empty that file. Read in the source of 0.25.0, not seen with Berth. Whether Basalt keeps requests to `/v1/responses` anywhere was not looked into.

**CrispASR** writes each recording to a temporary file and deletes it once it is read. Its output names the client's file and, when a voice is copied, the voice. Berth throws that away. Read in the source of 0.8.61.

**The files with `/v1/responses` on oMLX** are in the folder `response-state` inside its cache folder, which is `cache` under its `--base-path` unless it was given another.

- **A client prevents them with `store: false` in each request.** Berth passes it on. It works for the memory of `mlx-serve` too. What the client gives up is in [http-api.md](http-api.md#continuing-a-response). Requests to `/v1/chat/completions` never get such a file.
- **oMLX 0.8.9 has no setting against them.** Turning its cache off with `--no-cache`, or keeping the cache in memory only, does not stop them.
- **To remove them**, delete the files in that folder and restart oMLX, which has them in memory as well. Clearing the SSD cache on oMLX's page leaves them there. Not tried.

**The prompt cache of oMLX** is not written with `--no-cache`. oMLX then keeps none in memory either, so it reads the whole prompt of every request again. A client can keep a single request out of it with the header `X-oMLX-Cache-Store: off`, which Berth passes on. Not tried.

## Units and values

- **Sizes** end in `_gb`. 1 GB is 1,000,000,000 bytes.
- **Times** end in `_s` and are in seconds. In the host config they may have decimals; in an engine profile they are whole numbers.
- **Paths** are absolute.
- Types are not converted: `"8192"` is text, not a number. An unknown setting, or one given twice, is an error.

## Host config

Only `data_dir` and `keys.admin_file` are required, and only these, `programs` and `custom_options_file` count from here for good. All others are for the first start of a host that is set up from a file.

| Setting | Default | Value |
|---|---|---|
| `listen` | `127.0.0.1:8080` | [Berth keeps it](#settings-that-berth-keeps). IP address and port for clients, the management API and the UI. Quote IPv6: `"[::1]:8080"` |
| `public_url` | None | [Berth keeps it](#settings-that-berth-keeps). Where browsers open the UI: `http` or `https`, a host and nothing after it. When given, signing in works only at this address ([http-api.md](http-api.md), "Browser sessions"). Set it when a reverse proxy provides HTTPS |
| `openid_connect` | None | Goes before what is set in the web UI. [Signing in with OpenID Connect](#signing-in-with-openid-connect) |
| `trusted_proxies` | None | [Berth keeps it](#settings-that-berth-keeps). List of IP addresses or networks whose `X-Forwarded-Host` and `X-Forwarded-Proto` Berth believes. They count only without a `public_url` |
| `hooks_listen` | None | [Berth keeps it](#settings-that-berth-keeps). Loopback address and port for the catalog's calls, state and release. Required with `source: catalog`, and not used without it |
| `keys.admin_file` | Required | The admin key, see "Key files". It must exist; `berth check` does not read it |
| `keys.inference_file` | None | The keys of clients at the first start. [Berth keeps them](#keys-that-berth-keeps). Another file than `admin_file`. While it counts it must exist; `berth check` does not read it |
| `hold_s` | `120` | How long a request waits before `503`. Above 0. [Berth keeps it](#settings-that-berth-keeps) |
| `drain_after_s` | `30` | [Berth keeps it](#settings-that-berth-keeps). How long free memory has to stay low before an idle model is unloaded for it, with `memory.keep_free_gb`: also for a load that waits for free memory alone, but for that never when this is at `hold_s` or above. And how long there has to be room before a model that is [kept loaded when possible](#keeping-a-model-loaded) comes back by itself. 0 or more. A request that needs the room of a busy model does not wait for this: that is drained at once |
| `memory.budget_gb` | None. Nothing is loaded until it is set | [Berth keeps it](#settings-that-berth-keeps). What loaded models may use together on all engines, pools included. Above 0. On a Mac see "The GPU limit of macOS" |
| `memory.keep_free_gb` | None | [Berth keeps it](#settings-that-berth-keeps). How much of the host's memory must stay free when a model is loaded, and below which idle models are unloaded after a while, 0 or more. Without it Berth goes by the budget alone. See "Free memory" |
| `data_dir` | Required | The folder that holds `workloads.json`, `settings.json` and `keys.json`. `settings.before.json` there has the settings from before the last change. `voices` is the [voice folder](#voices-of-crispasr), with recordings of people. Berth also keeps `instances.json` and `instances.lock` there, to find its engine instances after a crash, `omlx-settings.json` and `omlx-profiles.json` when a profile gives oMLX `options`, with the catalog source `inventory.json`, the catalog's last list of models, and `catalog-doubts.json`, the files that may not be loaded while the catalog is down, and with an `mlx-serve` engine the folder `mlx-serve-home` ("The `mlx-serve` support profile"), with a `splash` engine the folder `splash-home` and, with a persistent prompt cache, `splash-prompt-cache`, which holds prompts and replies ("The prompt cache of Splash"), with a `basalt` engine the folder `basalt-home` ("The Basalt support profile"), and the empty folder `version-questions`, in which it asks the programs for their versions; do not edit them. The usage totals are in `usage.sqlite3`. One Berth per folder |
| `ui` | `true` | [Berth keeps it](#settings-that-berth-keeps). The web UI on the client address ([http-api.md](http-api.md), "The web UI") and the browser sessions it needs. The management API works without it |
| `usage_keep_days` | `400` | [Berth keeps it](#settings-that-berth-keeps). How many days the [usage totals](http-api.md#usage-totals) are kept, in `usage.sqlite3` in `data_dir`. `0` turns them off: Berth then neither reads nor writes the file, and does not delete it. At most 36,500 |
| `log_level` | `info` | `info` or `debug`, see [The log](#the-log). [Berth keeps it](#settings-that-berth-keeps) |
| `model_list.hide_without_workload`, `model_list.hide_unservable` | `false` | What clients do not see in the list of models: [The model list](#the-model-list). [Berth keeps them](#settings-that-berth-keeps) |
| `models.source` | `local` | [Berth keeps it](#settings-that-berth-keeps). `local` or `catalog`, see "The catalog source" |
| `models.folders` | None | [Berth keeps it](#settings-that-berth-keeps). The only folders Berth looks for model files in. Required with `source: local` |
| `models.default_engine` | None | [Berth keeps it](#settings-that-berth-keeps). An engine name for each format: `gguf`, `mlx`. Used when neither the workload nor the model default names an engine and, with the catalog source, the user has suggested none of this host's there ([design.md](design.md), "Which engine") |
| `catalog.url` | None | [Berth keeps it](#settings-that-berth-keeps). Loopback URL of the catalog's agent. Required with `source: catalog` |
| `catalog.token_file` | None | A file with the token of the hooks and nothing else, at the first start. [Berth keeps the token](#keys-that-berth-keeps). See "The catalog source" |
| `catalog.inventory_cache` | None | Not used any more: the last inventory is `inventory.json` in `data_dir`. While that is not there, Berth reads the file at this path once, so leave it in for the first start of a Berth that was updated |
| `catalog.inventory_poll_s` | `30` | [Berth keeps it](#settings-that-berth-keeps). How often Berth asks for the inventory. Above 0 |
| `engines` | None | [Berth keeps them](#settings-that-berth-keeps). The engines at the first start, each under a name of your choice: letters, digits, `.`, `_`, `-`. **The program of each stays in use from here**, see [Programs](#programs) |
| `programs` | None | The programs that an engine may be started with: [Programs](#programs) |
| `custom_options_file` | None | Absolute path of a file with engine options that Berth does not offer, and **does not support**: [Custom options](#custom-options) |

No two of the listen addresses, engine ports, engine endpoints and the catalog's URL may use the same port.

### Settings that Berth keeps

Berth keeps these settings itself, in `settings.json` in `data_dir`: `memory.budget_gb`, `memory.keep_free_gb`, `hold_s`, `drain_after_s`, `log_level`, [`model_list`](#the-model-list), `models.source`, `models.folders`, `models.default_engine`, `catalog.url`, `catalog.inventory_poll_s`, `hooks_listen`, [`engines`](#engines), without their programs, `usage_keep_days`, and [how Berth is reached](#a-change-of-how-berth-is-reached): `listen`, `public_url`, `trusted_proxies` and `ui`. **The first `berth serve` takes them over from the host config. When that lacks the memory budget, the models or the engines, Berth starts all the same, to be set up in the web UI, and takes them over with the first save there. From then on only `settings.json` counts**, and they are changed on the web UI's Settings page, the engines on its Engines page, or through the [management API](http-api.md#settings).

It keeps [`openid_connect`](#signing-in-with-openid-connect) there too, when that is set in the web UI. **That one is not taken over**: while the host config has `openid_connect`, the host config counts.

The keys are not among the settings: see [Keys that Berth keeps](#keys-that-berth-keeps).

They may stay in the host config or be taken out of it, but for the [programs](#programs) of the engines. An older Berth needs them there. When one there says something else, `berth check` prints a note and `berth serve` logs a warning that it is not used any more. `berth check` writes nothing, so before the first start it goes by the host config. A `settings.json` that a Berth without some of these settings has written gets those from the host config at the next start.

A change counts without a restart, but for `models.source` and `usage_keep_days`:

| Setting | From when |
|---|---|
| `memory.budget_gb` | At once. With a higher budget, loads that wait can start. With a lower one, idle models are unloaded, least recently used first and those kept loaded when possible last, until the rest fits. A resident model and one with a request in flight stay, and a busy one goes once it is idle. Until then more is reserved than the budget has, and nothing new is loaded |
| `memory.keep_free_gb` | At once. When less is free than the new number, idle models are unloaded one at a time, the first after `drain_after_s` |
| `hold_s` | For requests that arrive after it |
| `drain_after_s` | At once, also for requests that wait |
| `log_level`, `model_list` | At once |
| `models.folders`, `models.default_engine` | At once. A name whose files or engine change gets another load at its next request, and the old one goes once it is idle |
| `catalog.url`, `catalog.inventory_poll_s` | At once: Berth asks for the inventory with them |
| An engine | For new loads. A model that is loaded stays as it is until it is idle, and no request on it is ended. The next request for its name gets a load with the new settings |
| An engine that is removed | At once: nothing new is loaded on it. Running requests finish, and its models are unloaded when they are idle |
| `hooks_listen` | At once. Berth takes the new address before it leaves the old one. Change it in the catalog's agent too. Until then the catalog gets no answer and changes no file |
| `listen`, `public_url`, `trusted_proxies`, `ui` | At once, on trial: [A change of how Berth is reached](#a-change-of-how-berth-is-reached) |
| `usage_keep_days` | **After a restart** |
| `openid_connect` | At once, unless the host config has it. Who signed in that way has to do it again |
| `models.source` | **After a restart.** The Settings page says so until then. What the source in use needs, such as its folders, stays in use when the change leaves it out |

A change is refused when the memory pools or maxima of the engines, or the resident models, do not fit the new budget. So is a change of an engine's type or of an oMLX's address, and the removal of an oMLX, while it has a model in memory: unload its models first. An engine that is a default engine cannot be removed: choose another one before. And so is a change with which the next start would have a mistake: a new model folder that is not there, a default engine that does not exist or does not serve the format, a port that is in use or that another setting has, or the catalog source without its address, `hooks_listen` or its token. When other names could not be served any more, Berth asks first.

**A mistake in the file does not stop Berth.** It can only come from editing the file by hand, from damage, or from a change of the programs in the host config. Berth starts, shows the reason on the Settings and State pages, and `berth check` fails:

| What is wrong | What Berth does |
|---|---|
| `hold_s`, `drain_after_s`, `log_level` or `model_list` | Uses the default. For `model_list` that is both of its settings |
| A memory setting, or the file as a whole | Loads nothing, because it does not know what fits. Every name is unavailable |
| `models.source`, or with the local source `models.folders` | Loads nothing, because it does not know which models there are |
| An entry of `models.default_engine` | Goes on without it, or without all of them when the setting cannot be read. Names that need one are unavailable |
| `catalog.url` | Goes on with the last inventory, as when the catalog does not answer |
| `catalog.inventory_poll_s` | Uses the default |
| `listen` | Listens at `127.0.0.1:8080`, so that nobody else can reach it by mistake |
| `public_url`, `trusted_proxies`, `ui` | Uses the default |
| `openid_connect` | Goes on without it: only the admin key signs in |
| `usage_keep_days` | Keeps no usage totals, and deletes none |
| `hooks_listen` | Does not listen for the catalog, which then changes no file |
| An engine | Goes on without it. Names that need it are unavailable. **The next save on the Settings or Engines page leaves it out for good**: add it again there, or repair the file first |
| An engine whose program the host config does not have | Shows the engine, and names that need it are unavailable until the program is there again |
| The budget is too small for the memory pools or maxima | Loads nothing |
| The resident models do not fit together | Those are unavailable. The others are served |

Saving the Settings page repairs it without a restart, unless it changes the source of the models.

**A `hooks_listen` address that another program uses** does not stop Berth either. It says so in the log and on the State page, and tries again every 5 s.

#### A change of how Berth is reached

A new `listen`, `public_url`, `trusted_proxies` or `ui` can close the page that it was made on. So it counts at once, but **on trial for 5 minutes**:

- **It stays when somebody signs in with it**: at the new address, from the page at the new public URL, or through the new proxy. A browser that is signed in already has a button "Keep" there. Without the web UI, confirm it with the admin key: `POST /api/v1/settings/addresses/keep` ([http-api.md](http-api.md#settings)).
- **Otherwise it is undone** after 5 minutes, also when Berth stops or crashes meanwhile. What else was saved with it stays.
- **Until then the old address answers too**, so clients can be moved. An answer that is running is not cut off. With a new address on the same port that includes the old one, such as `0.0.0.0:8080` after `127.0.0.1:8080`, there is only the new one, which answers for both. The system then refuses connections for a moment.
- An address that Berth cannot take is refused, and nothing changes.

Once it is kept, the old address is closed: change it in the clients, the LLM gateway, the reverse proxy and the firewall.

#### Signing in with OpenID Connect

People can sign in to the web UI with a provider such as Authentik or Keycloak, instead of with the admin key. It is off until it is set up. **The admin key goes on working**, for programs and in the browser, so a provider that is down locks nobody out.

1. At the provider, make a confidential client for Berth with the authorization code flow. Its redirect address is `<where the UI is opened>/api/v1/session/openid-connect`, such as `https://berth.example.lan/api/v1/session/openid-connect`. The Settings page shows it.
2. Have the provider say the groups of who signs in. Authentik does with the scope `profile`. Keycloak needs a mapper of the type "Group Membership" in the client, with the claim name `groups` and "Full group path" off.
3. Put the client secret on the Keys page, and the rest on the Settings page, or all of it [in the host config](#openid-connect-in-the-host-config). There are [examples](#openid-connect-examples) for Keycloak, Authentik and a Docker secret:

| Setting | Default | Value |
|---|---|---|
| `openid_connect.issuer` | Required | The provider's address, as it names itself. `https`, or `http` on this host only |
| `openid_connect.client_id` | Required | The ID of the client |
| `openid_connect.allowed_group` | Required | Who is in this group may do everything that the admin key allows. Nobody else can sign in this way |
| `openid_connect.groups_claim` | `groups` | Where the provider says the groups: in the ID token, or else at its userinfo endpoint |
| `openid_connect.scopes` | `openid`, `profile` | What Berth asks for. `openid` has to be among them |

- **A session lasts 12 hours**, or until Berth restarts, any of these settings or the client secret is changed, or the user signs out. Somebody who is taken out of the group can go on until then. To end all such sessions at once, replace the client secret or restart Berth.
- Signing out of Berth does not sign out at the provider.
- **Berth trusts the provider's https certificate** as the system does. With a certificate authority of your own, name its file in the environment variable `SSL_CERT_FILE` of the service.
- The log says who signed in, and why somebody could not. It holds no code, token or secret.

##### OpenID Connect in the host config

To set it up without the web UI, for example with a script, put it in the host config:

```yaml
openid_connect:
  issuer: https://login.example.lan/realms/home
  client_id: berth
  allowed_group: berth-operators
  client_secret_file: /usr/local/etc/berth/openid-connect.secret
```

- **The host config goes before the web UI**, at every start and as a whole: what it leaves out gets its default, and not the value from the web UI. The Settings page then shows the values of the host config and does not let them be changed.
- `client_secret_file` is the absolute path of a file with the client secret and nothing else, that only Berth's account can read. It goes before the secret from the Keys page. Without it, that one counts. Neither the page nor the API shows the path.
- **A change counts after a restart**, also one of the secret in its file.
- Berth copies none of it into `settings.json` or `keys.json`. Take `openid_connect` out of the host config, and what was set in the web UI counts again, or nothing when that was never done.
- What the management API is given meanwhile is kept, and does not count until then.
- With a mistake in it, or a secret file that is not there or cannot be used, Berth does not start. `berth check` finds all but a secret of the wrong form.

##### OpenID Connect examples

Each is for a Berth that browsers open at `https://berth.example.lan`, with that as its `public_url`. The same values can go on the Settings page, and the client secret on the Keys page. The names in the providers' pages can differ between their versions.

**Keycloak**, with the realm `home`:

1. Under **Clients**, create a client of the type OpenID Connect with the client ID `berth`. Turn **Client authentication** on, and leave **Standard flow** on.
2. Give it the valid redirect URI `https://berth.example.lan/api/v1/session/openid-connect`.
3. In the client's **Client scopes** tab, open `berth-dedicated`, and add a mapper **Group Membership** by configuration. Its token claim name is `groups`, and **Full group path** is off. With it on, the group is called `/berth-operators`, and nobody is let in.
4. Make the group `berth-operators` and put the people in it.
5. Copy the client secret from the client's **Credentials** tab into the secret file.

```yaml
public_url: https://berth.example.lan
openid_connect:
  issuer: https://login.example.lan/realms/home
  client_id: berth
  allowed_group: berth-operators
  client_secret_file: /usr/local/etc/berth/openid-connect.secret
```

**Authentik**, with the application slug `berth`. This follows its documentation, and nobody has tried it with Berth yet:

1. Under **Applications**, create an application with the slug `berth` and a provider of the type **OAuth2/OIDC**, as a confidential client. Keep the issuer mode in which each provider has an issuer of its own.
2. Give it the redirect URI `https://berth.example.lan/api/v1/session/openid-connect`.
3. Leave the default mapping for the scope `profile` in place: it has the names of the groups in `groups`.
4. Make the group `berth-operators` and put the people in it.
5. Copy the client ID that Authentik made into the host config, and the client secret into the secret file.

```yaml
public_url: https://berth.example.lan
openid_connect:
  issuer: https://auth.example.lan/application/o/berth/
  client_id: <client ID from Authentik>
  allowed_group: berth-operators
  client_secret_file: /usr/local/etc/berth/openid-connect.secret
```

**Another provider** that says the groups under another name, and only when it is asked for one more scope:

```yaml
openid_connect:
  issuer: https://id.example.lan
  client_id: berth
  allowed_group: berth-operators
  groups_claim: roles
  scopes: [openid, profile, roles]
  client_secret_file: /usr/local/etc/berth/openid-connect.secret
```

**With a Docker Swarm secret.** There is no image of Berth, so this is only the part of a stack file for one of your own. Create the secret with `docker secret create berth_openid_connect <file>`. Swarm puts it at `/run/secrets/<name>`, where every account in the container can read it unless `uid` and `mode` say otherwise:

```yaml
services:
  berth:
    secrets:
      - source: berth_openid_connect
        uid: "1000"        # the account that Berth runs as in your image
        mode: 0400
secrets:
  berth_openid_connect:
    external: true
```

In the host config that is then:

```yaml
openid_connect:
  issuer: https://login.example.lan/realms/home
  client_id: berth
  allowed_group: berth-operators
  client_secret_file: /run/secrets/berth_openid_connect
```

A Swarm secret cannot be changed in place. For a new one, create it under another name, name that in both files, and deploy the stack again, which restarts Berth.

#### When nobody can reach Berth

Stop Berth, then run one of these as its account, with the same `--config`, and start it again:

| Command | What it does |
|---|---|
| `berth settings` | Shows the settings and changes nothing. Berth may run |
| `berth settings --restore` | Puts back the settings from before the last change, the engines among them. Run again, it undoes that |
| `berth settings --reset-addresses` | Berth listens at `127.0.0.1:8080`, with the web UI on and without `public_url` and `trusted_proxies`. All else stays |

When Berth does not start because its address is in use, the last one helps too.

#### The model list

Two settings say which names clients see in [`GET /v1/models`](http-api.md#with-an-inference-key). Both are off by default, and then every workload and alias is listed:

| Setting | When it is `true` |
|---|---|
| `model_list.hide_without_workload` | Only workloads are listed. No alias is, also not that of a model that a workload uses |
| `model_list.hide_unservable` | Names that cannot be served, those with `ready: false`, are not listed. A model that is only unloaded can be served and stays |

**They change the list only.** A client that asks for a hidden name is served as before, and the web UI and the management API still show every model. A client or LLM gateway that reads the list from time to time may take a name out when it is not there any more: with `hide_unservable`, that can happen while a model file is away.

### Keys that Berth keeps

The keys of clients, the catalog's token, the key of each oMLX and the client secret for [OpenID Connect](#signing-in-with-openid-connect) are Berth's own, in `keys.json` in `data_dir`. They are set, replaced and removed on the web UI's **Keys** page, or with the [management API](http-api.md#keys). A change counts at once, without a restart. The admin key is not among them: it stays in `keys.admin_file` and can be changed only there. A client secret from [the host config](#openid-connect-in-the-host-config) stays in its file too.

- **Berth can make a key.** The form for a new inference key has a generated one in it, and **Generate** makes one when you replace an inference key or set the catalog's token. It is `berth-` and 32 random bytes, made in the browser, and **Copy** puts it on the clipboard. A key of your own works too. The keys of oMLX and the client secret come from the other side, so Berth makes none for them.
- **Copy a generated key before you leave the page.** Once it is saved, it stays at the top of the Keys page until you dismiss it, replace or remove it there, leave the page or sign out, or the session ends. After that nobody can see it again. When saving is refused, also because somebody else changed a key, the same key stays in the form.
- **Never shown again.** The page and the API say that there is a key, since when, and which client an inference key belongs to. No answer, export or log line holds a key. Of an inference key Berth keeps only a digest; the keys that it sends itself it has to keep as they are.
- **Taken over once.** At its first start Berth takes the keys from `keys.inference_file`, `catalog.token_file` and `admin_key_file` or `admin_key_env` of each oMLX. From then on it does not read these, and says at each start which of them the host config still names. **Taking a key out of such a file no longer takes it back**: remove it on the Keys page. Once Berth has started, take the settings out of the host config and delete the files, but for a token file that the catalog's agent reads itself. The key of an oMLX that is added on the Engines page is set on the Keys page.
- **None of them has to be in the host config.** A new Berth can start with the admin key alone, and be given the others on the page. Until then no client can use it.
- **What is refused**: anything that is not one run of visible ASCII characters without spaces, an inference key that is also the admin key, the catalog's token or there already, and a token that is one of Berth's own keys.
- **A file that Berth cannot use** does not stop it. No key in it counts then, and none of the host config either, because one of them may have been removed since. Berth says so at the start, and on the State and Keys pages. Give it each key again there; the first one replaces the file.
- **Give every client a key of its own**, so that one can be taken back alone. Several keys may have the same name: to replace a key without a gap, add the new one under the same name, and remove the old one when the client has changed. "Change" with a new key ends the old one at once.
- **Add a new key here before its client uses it.** The LLM gateway stays away for 5 minutes after one `401` ([design.md](design.md), "What the LLM gateway does with Berth's answers").
- **The name of a client** has 1 to 40 letters, digits, `-`, `_` and `.`. A key without one belongs to the client `unnamed`, which cannot be given as a name. The log and the [usage totals](http-api.md#usage-totals) say with it who sent a request. It says who holds the key, and nothing more: it gives no rights and changes no order. Berth never takes it from the request, and tells it to no client and no engine. Keep names few and lasting. The LLM gateway is one client, whoever sends the request to it.

### Key files

The file with the admin key, and at the first start that with the keys of clients. UTF-8 text with one key per line. Empty lines and lines that start with `#` are skipped. A key is any run of visible ASCII characters without spaces; use long random ones.

- `admin_file` holds the keys of the operator. One that is also an inference key gives no operator access.
- Changes of `admin_file` count within a second, without a restart. To take a key back, remove its line; an empty file lets no operator in.
- While `admin_file` is missing or cannot be read, the keys read last stay valid, because it may be about to be replaced. Berth logs it once, without the path.

**A key in `inference_file` may have the name of its client behind it**, which Berth takes over with it:

```text
# clients
<key> client=story-app
<key> client=gateway
<key>
```

The name comes after spaces and the word `client=`. A line with only a key is valid too. **An older Berth does not start with a file that holds a name**: "[Go back](#go-back)".

What Berth does with a mistake depends on when it finds it:

| Mistake | At the start | While it runs |
|---|---|---|
| A line of `admin_file` that is no key | Berth does not start | The line is ignored, and its key opens nothing |
| A key of `admin_file` that is also an inference key | Berth does not start | It opens only what an inference key opens |
| A line of `inference_file` that is no key, a wrong name, a name without `client=` or without a key, and anything more on the line, such as a comment | Berth does not start, if it still takes the file over | The file is not read |
| The same key on two lines of `inference_file` with different names, or once with a name and once without | The same | The same |

The message names the setting and the line, and nothing that is on the line. While Berth runs, it logs each mistake once as an `ERROR`. `berth check` does not read the key files.

### The catalog source

With `source: catalog` the models come from the catalog's agent on this host. Berth asks it for the inventory at the start, every `inventory_poll_s` and after a prepare, and has it make a model's files ready before each load ([hook-contract.md](hook-contract.md)). The steps to link the two are in [integration.md](integration.md).

- **The token** is the one the catalog's agent has for its hooks, and none of Berth's own keys. It is set on the web UI's [Keys](#keys-that-berth-keeps) page, and a new one counts at once, in both directions. Without one neither can ask the other, and Berth says so. Berth sends it only to `catalog.url`, which has to be a loopback address; a redirect is not followed. On `hooks_listen` it is the only thing that is accepted, and on `listen` it is not.
- **The last usable inventory** is `inventory.json` in `data_dir`, and Berth starts with it when the catalog is down. Delete it only to forget the catalog's models. Without it and without the catalog, no name can be served.
- **`models.folders`** is not used, and neither are the models in `workloads.json`. Both may stay for a change back.
- **Changing the source** keeps every workload and model default. They are matched by alias: one whose alias the other source does not have is unavailable, with the reason, until it does or is pointed elsewhere. An alias that both have can stand for different models, so look through the workloads after a change. It takes a restart. Set it on the Settings page; for the catalog, its token has to be on the Keys page first.
- **`berth check`** uses the last inventory and asks the catalog nothing, so before the first `berth serve` it reports that there is none. A model of the catalog's that cannot be served is printed as a `note` and is no problem; a workload that points to it is one.
- For oMLX, the catalog's MLX models have to be inside one of oMLX's model folders, by the same path: Berth compares the path from prepare with oMLX's as text and follows no link. With ModelHarbor these are two folders: `models/hf`, and `models/mlx-views` for the builds that oMLX would not find in it.

### Engines

Berth [keeps the engines itself](#settings-that-berth-keeps). In the host config they are for the first start; afterwards they are added, changed and removed on the web UI's Engines page. The settings are the same in both, but for `program` and the two for the key of oMLX.

| Setting | Engine type | Default | Value |
|---|---|---|---|
| `type` | All | Required | `llama-server`, `mlx-serve`, `basalt`, `splash` or `crispasr` (one-model engines), or `omlx` (a multi-model engine) |
| `formats` | All | Required | List: `gguf`, `mlx`. For `mlx-serve` and `basalt` only `mlx`, for `crispasr` only `gguf` |
| `overhead_factor` | All | Required | Memory used for each byte of model file. 1 or more |
| `overhead_gb` | All | `0`, on `splash` `2` | Memory a load takes whatever its size, in GB. 0 or more. See "Memory" |
| `settings` | All | Required | The engine profile settings a workload or model default may use here. `omlx` has no `context_length` and `gpu_layers`, `mlx-serve` no `gpu_layers`, `basalt` no `context_length`, `drafting` or `gpu_layers`, and `crispasr` only `task`, which it needs, `idle_unload_s`, `keep_loaded`, `memory_gb` and `options`. An engine whose `tasks` leave out `chat` has no `drafting` and needs `task`. One for images, video, speech or transcription has no `context_length` and `parallel` either |
| `tasks` | `mlx-serve` | `[chat, embeddings]` | What the engine is for: `chat`, `embeddings` or both, or `[images]`, `[video]`, `[speech]` or `[transcription]`. Each of these four needs an engine of its own: see "An `mlx-serve` engine for images" and those after it. `mlx-serve` has no rerank. |
| `program` | `llama-server`, `mlx-serve`, `basalt`, `splash`, `crispasr` | Required | The program, such as `/usr/local/bin/llama-server`, without options or a command. A path with a space needs quotes of its own: `program: '"/opt/my engines/llama-server"'`. On the Engines page it is a name from [Programs](#programs), and no path |
| `options` | `llama-server`, `mlx-serve`, `basalt`, `splash`, `crispasr` | None. `basalt` has to give `prompt-cache-mb` | Options of the engine for every load of it, from its support profile, below |
| `prompt_cache` | `splash` | `persistent` | What is kept of prompts on disk: `persistent`, `session` or `off`. **`persistent` keeps prompts and replies unencrypted.** See "The prompt cache of Splash" |
| `prompt_cache_gb` | `splash` | `34.359738368`, which is 32 GiB | The most one engine instance keeps there, in GB. 0.001 or more |
| `prompt_cache_daily_writes_gb` | `splash` | No limit | The most one engine instance writes there a day, in GB. 0.001 or more |
| `ports` | One-model | Required | Range for its engine instances, such as `9100-9119` |
| `context_length.default` | `llama-server`, `mlx-serve`, `splash` | Required | Tokens for one request when nobody has set a length and the supported one is not known, and always for embeddings and rerank on `llama-server`. There it is also what room is made for when a chat model is loaded without a request. On `splash` it counts only with a `context_length.max`. See [The context length](#the-context-length). Not on an engine for images, video, speech or transcription. `basalt` and `crispasr` have no such setting |
| `context_length.max` | `llama-server`, `mlx-serve`, `splash` | No limit | The longest that Berth chooses by itself. Leave it out on `splash`, which then picks the length. A length that somebody set may be above it. Not below the default |
| `start_timeout_s` | All | `300` | How long a load may take. Above 0. May be longer than `hold_s` |
| `endpoint` | `omlx` | Required | Loopback URL |
| `admin_key_file` | `omlx` | None | A file with oMLX's main key and nothing else, at the first start. [Berth keeps the key](#keys-that-berth-keeps). Used for its admin endpoints and for every request forwarded to it |
| `admin_key_env` | `omlx` | None | In place of the file: the **name** of an environment variable that holds the key. Without a key on the Keys page Berth sends none |
| `memory_pool_gb` | `omlx` | This or `memory_max_gb` | The part of the budget reserved for it. The pools together may not be above the budget |
| `memory_max_gb` | `omlx` | This or `memory_pool_gb` | The most it may take of the budget it shares with the other engines. Not above what the pools of others leave of the budget. See "Sharing the budget with oMLX" |

### Programs

Which program an engine starts is decided on the host, and nowhere else. The host config has a list of programs, each with a name and the engine type it is for. The Engines page offers those names and shows no path, and nobody can start another program from there, also not with the admin key.

```yaml
programs:
  llama-server-new: { type: llama-server, program: /opt/llama.cpp-new/bin/llama-server }
```

- **The program of each engine in the host config's `engines` is in the list too**, under the engine's name. So an existing host config needs no `programs`.
- **Before you take an engine out of the host config, give its program in `programs`** under the same name. Without it Berth cannot start the engine any more, and `berth check` says so.
- `type` is a one-model engine type, and only an engine of that type can use the program. `program` has the form it has for an engine.
- A change counts after a restart. To try another version of an engine, add its program and an engine that uses it.

### Setting up oMLX

Berth attaches to an oMLX that the service manager keeps running. Of its settings it changes only those of a model it is about to load: its draft, as described below, and what a profile gives in `options` ("Engine options"). For some of these it keeps profiles of its own in oMLX, named `berth-…` ("Engine options on oMLX"). Berth has to be its only client: **a model that Berth did not load is unloaded as soon as nobody uses it.** What oMLX has to be set to:

| In oMLX | Set to | Otherwise |
|---|---|---|
| Listen address | Loopback | Clients can reach it without Berth, and each request can load a model |
| Model folder | One of `models.folders`, or a folder inside one. With the catalog source, the catalog's serving tier | A model is found by its path, so Berth would not find it |
| Idle timeout, for all and per model | Off | oMLX unloads models that Berth keeps. Shown as a problem |
| Pinned models | None. Use `keep_loaded` in Berth | oMLX loads them without Berth. Shown as a problem |
| Single model mode | Off | Each load unloads the others. Shown as a problem |
| Memory guard | A fixed number of GB (`--memory-guard-gb`), clearly above `memory_pool_gb` or `memory_max_gb`, whichever is set: it unloads from a limit below that number, and its caches count too | It unloads models that Berth has loaded. Shown as a problem when its limit is below the pool or maximum. A tier such as `balanced` moves with the free memory, so that may come and go. With `memory_max_gb` a tier is worse still: each model on another engine lowers it |
| Model fallback (`model_fallback`) | Off, as it is from the start | Workloads that differ only in request settings take turns, each time with a load. Shown as a problem when there are such settings |
| Parallel requests for each model | At least the highest `parallel` of any profile on this engine | Requests wait inside oMLX. Berth does not check this |

| SpecPrefill, per model | Off | It loads a second model that Berth does not count. The load fails with that reason |
| Lightning MTP, per model | Off, unless you want it. oMLX turns it on by itself for models that can | The model drafts with parts of itself where drafting is off in Berth, shown as a problem. It cannot be used together with a draft |

For models that speak there is more to install: "[Speech on oMLX](#speech-on-omlx)" below.

For drafting, oMLX also has to be **0.8.8 or newer**, and the draft has to be in one of its model folders. It has two kinds, and Berth sees which one a draft is: DFlash, for some model types, and VLM MTP, for models oMLX runs as vision models. Another model cannot be a draft there. When oMLX could not start a vision model as one, it runs it as text only and may then take no draft: drafting fails with that reason until the model starts and oMLX has reloaded its models.

**Before each load Berth sets the model's DFlash and VLM MTP switches and draft in oMLX**, when they differ from what the load needs. oMLX saves that, so what was set there by hand is replaced, and an oMLX profile applied to the model may be detached or updated. Set drafting in Berth, not there.

The problems are in the web UI's State page, in `GET state` and in the log. Berth looks at the settings once a minute, and every 10 seconds while a workload or model default has request settings.

**oMLX writes requests to disk by default**, some of them as text: see "What engines keep of requests" above. Berth does not show that as a problem.

When ModelHarbor's agent also lists this oMLX, its entry there needs `front_door:` with the name of the Berth entry. Otherwise ModelHarbor has oMLX rescan too, which can unload a model Berth is using ([its host agent guide](https://github.com/cmacnichol/ModelHarbor/blob/main/docs/host-agent.md#omlx-behind-berth)).

A model folder that is put there while oMLX runs is found only by a rescan, which unloads everything. Berth asks for one when a request needs it and oMLX has nothing in memory; otherwise the request fails with that reason, and unloading its models lets the next one through. For a model the catalog has put there, Berth unloads the others itself: idle ones at once, busy ones once their answers are done. It never does that to a resident one: then the request fails, and nothing else is unloaded, until that is unloaded by hand. When oMLX still does not find the model, its folder is most likely not one that oMLX looks in: check that oMLX's model folders are those of the catalog's serving tier. Berth does not unload the others again for the same files, so restart oMLX after changing its folders ([design.md](design.md), "Emptying oMLX for a new model").

When Berth says that oMLX **cannot list its models**, look in oMLX's model folders for one whose files are missing, or are links to nothing, and in oMLX's own log. Berth loads nothing there meanwhile. It has oMLX scan the folders again once, when nothing is in memory; after repairing or removing the folder, restart oMLX if the list does not come back.

#### Speech on oMLX

A model that oMLX lists with the type `audio_tts` can be used with `task: speech`, by a workload or its model default. The engine needs no other setting. oMLX 0.8.9 has run with it behind Berth, with Kokoro ([design.md](design.md), "With real engines behind Berth"). What follows was read in its source.

- **oMLX needs its part for audio**, which its package has as the extra `audio`: `omlx[audio]`. Without it oMLX still lists such models, but cannot load them and has no endpoint for them.
- **The engine options do nothing for speech.** oMLX passes none of a model's settings to one that speaks. Leave them out: a load setting would only make a second load.
- With `parallel` above 1, requests can wait inside oMLX.

### The `llama-server` support profile

A `llama-server` engine, like an `mlx-serve` engine, names the `program`, and Berth builds the command line itself. What else can be set is a fixed list, the engine's **support profile**: Berth has it in its code, with the values each option takes. An option that is not in it cannot be set.

```yaml
llama-server:
  type: llama-server
  program: /usr/local/bin/llama-server
  options:                 # for every load of this engine
    cache-ram: 4096
    sse-ping-interval: 10
```

`options` of the engine and `options` of an engine profile ("Engine options") take the same names. A profile's come over the engine's, and `false` leaves one out. A value of `true` is for an option that takes none. A whole number is at most 2147483647 where the table gives no other maximum, and on every engine. "Left out" is what happens when neither gives the option. **Behind the LLM gateway, give `sse-ping-interval: 10`**: the gateway ends a stream that is silent for 15 s, and `llama-server` is silent for 30 s while it reads a long prompt ([design.md](design.md), "What the LLM gateway does with Berth's answers").

| Option | Value | Left out | What it does |
|---|---|---|---|
| `cache-ram` | 0 or more, in MiB | 2048, which Berth gives | The prompt cache of one engine instance, counted in the size of each chat load. See below |
| `no-cache-idle-slots` | `true` | Copied | Does not copy idle slots to the prompt cache |
| `no-cache-prompt` | `true` | Reused | Does not reuse the prompt of an earlier request |
| `cache-reuse` | 0 or more | 0 | Smallest chunk reused from the cache by shifting it |
| `ctx-checkpoints` | 0 or more | 32 | Context checkpoints kept for each slot at most |
| `checkpoint-min-step` | 0 or more | 8192 | Tokens between checkpoints at least |
| `swa-full` | `true` | Off | Full-size cache for models with a sliding window |
| `cache-type-k`, `cache-type-v` | `f32`, `f16`, `bf16`, `q8_0`, `q4_0`, `q4_1`, `iq4_nl`, `q5_0`, `q5_1`, `f8_e4m3` | `f16` | Data type of the KV cache |
| `no-kv-offload` | `true` | On the GPU | Keeps the KV cache off the GPU |
| `load-mode` | `auto`, `none`, `mmap`, `mlock`, `mmap+mlock`, `dio` | `auto` | How the model file is read. `mlock` keeps the model in memory |
| `no-repack` | `true` | Repacked | Does not repack the weights in memory |
| `threads` | 1 or more | Chosen by the engine | CPU threads while generating |
| `threads-batch` | 1 or more | As `threads` | CPU threads while reading a prompt |
| `batch-size` | 1 or more | 2048 | Tokens in one logical batch. For embeddings and rerank see below |
| `ubatch-size` | 1 or more | 512 | Tokens in one physical batch. The same |
| `flash-attn` | `on`, `off`, `auto` | `auto` | Flash Attention |
| `no-warmup` | `true` | Warms up | No empty run after loading |
| `no-op-offload` | `true` | Offloaded | Keeps host tensor operations off the GPU |
| `split-mode` | `none`, `layer`, `row`, `tensor` | `layer` | How the model is split over several GPUs |
| `main-gpu` | 0 or more | 0 | The GPU for `split-mode` `none` or `row` |
| `cpu-moe` | `true` | Off | Keeps the expert weights of a mixture of experts on the CPU |
| `n-cpu-moe` | 0 to 1000 | 0 | Layers whose expert weights stay on the CPU. Not together with `cpu-moe` |
| `no-mmproj-offload` | `true` | On the GPU | Keeps the vision projector off the GPU |
| `image-min-tokens`, `image-max-tokens` | 1 or more | The model's own | Tokens a picture takes |
| `spec-draft-n-max` | 0 or more | 3 | Tokens drafted at once at most |
| `spec-draft-n-min` | 0 or more | 0 | Tokens a draft needs at least to be used |
| `spec-draft-p-min` | 0 to 1 | 0 | Least probability of a drafted token |
| `sse-ping-interval` | -1 or more, in seconds | 30 | Pings on a silent stream. -1 for none |
| `slot-prompt-similarity` | 0 to 1 | 0.1 | How alike a prompt picks a slot |
| `context-shift` | `true` | Off | Drops old tokens when the context is full |
| `no-webui` | `true` | Served | Does not serve the engine's own web page |
| `no-jinja` | `true` | On | Does not use the Jinja template engine for chat |
| `reasoning` | `on`, `off`, `auto` | `auto` | Thinking, as the chat template has it |
| `reasoning-format` | `none`, `auto`, `deepseek`, `deepseek-legacy` | `auto` | Where the thoughts of an answer are put |
| `reasoning-effort` | `default`, `minimal`, `low`, `medium`, `high`, `xhigh`, `max` | `default` | Reasoning effort given to the chat template |
| `reasoning-budget` | -1 or more | -1, no limit | Tokens of thinking. 0 ends it at once |
| `chat-template-kwargs` | An object of JSON, as text, such as `"{\"key\": 1}"` | None | Further values for the chat template |
| `no-reasoning-preserve` | `true` | Kept | Keeps in the history only the thinking of the last answer |
| `predict` | -1 or more | -1, no limit | Longest answer of a request that sets none |
| `temp` | 0 or more | The model's own, else 0.8 | Temperature of a request that sets none. So are the next rows |
| `top-k`, `top-p`, `min-p` | 0 or more; 0 to 1; 0 to 1 | The model's own, else 40, 0.95, 0.05 | Sampling |
| `repeat-penalty` | 0.01 or more | The model's own, else 1, off | Penalty for repeated tokens |
| `presence-penalty`, `frequency-penalty` | -2 to 2 | 0, off | Penalties |
| `repeat-last-n` | 0 or more | The model's own, else 64 | Tokens the penalties look back over |
| `seed` | -1 to 4294967295 | -1, random | Seed of the random numbers |
| `pooling` | `none`, `mean`, `cls`, `last`, `rank` | The model's own | Pooling of embeddings |

The names, values and defaults were read in the source of llama.cpp at commit 96585a55b. The State page shows the version that you have. An older `llama-server` does not have every option: one it does not know fails the load. `llama-server` b1-1a064ab, for one, has no `load-mode` and no `reasoning-effort`.

Berth gives these itself, so none of them is a setting: `--host 127.0.0.1`, `--port`, `--model`, `--alias`, `--fit off`, `--ctx-size` (the context length times the parallel requests), `--parallel` and `--cache-ram`. It also adds:

| Setting or file | Arguments |
|---|---|
| `task: embeddings` | `--embeddings --batch-size <context_length> --ubatch-size <context_length>` |
| `task: rerank` | `--rerank --batch-size <context_length> --ubatch-size <context_length>` |
| `gpu_layers` | `--n-gpu-layers <value>` |
| Projector | `--mmproj <path>` |
| Per-layer embedding table in a file of its own | `--ple <path>`, in quotes as in CSV when the path has a comma or a quotation mark |
| Draft, with `drafting` on | `--model-draft <path>`, and `--spec-type draft-simple` when the engine does not use the draft without it |

For embeddings and rerank, `llama-server` has to read one input in a single batch, so both batch sizes are what one request gets. `batch-size` and `ubatch-size` of the engine do not change that; those of a model's engine profile do. A large batch takes more memory, up to many times the size of a small model, and Berth's estimate does not have it ([design.md](design.md), "Measured memory"). Give such a model the context length its inputs need, not the engine's default, and a `memory_gb` when that is long. Berth gives these two tasks `--cache-ram 0` whatever `cache-ram` says: they have no use for the prompt cache, and older versions of `llama-server` fill it all the same.

**A model whose per-layer embedding table is a file of its own** (a split build, with an "n-gram" or "engram" table) is served from the catalog only, and by `llama-server` only. By its source, `llama-server` has `--ple` since v1.0.0. An older one ends at the start. With the local model source there is no setting for the table.

An ordinary smaller model as a draft needs `--spec-type`, and Berth learns it by starting the engine without it first. The first load with such a draft after each start of Berth therefore takes about twice as long.

A `program` may be more than one word when another program runs it, such as `llama serve`. No word may start with `-`. `llama-server` is started without any environment variable whose name starts with `LLAMA_`, because it reads options from them.

**Not offered**, among others: `cache-disk`, `log-prompts-dir` and `slot-save-path`, which write prompts to disk; `tools`, the MCP options and `agent`, which let a model run commands; `host`, `connect`, `rpc`, CORS and media options, which open the engine or what is behind it; adapters (`lora`, `control-vector`), with which a model does not answer as the one that is registered; options that take free text or a file (`chat-template`, `chat-template-file`, `grammar`, `json-schema`, `device`, `tensor-split`, `override-tensor`, `override-kv`); `log-file` and other log options; and `mlock`, `mmap` and `no-mmap`, which newer versions replace by `load-mode`. `jinja`, `cache-prompt` and `slots` are on already, `n-predict` is `predict` and `temperature` is `temp`.

#### The prompt cache of `llama-server`

`llama-server` keeps a copy of earlier conversations in memory, so that a client that comes back to one does not wait for its whole prompt again. The cache starts empty and grows to the option `cache-ram`, for each engine instance. `llama-server` would take 8192 MiB by itself, so **Berth always gives it a limit, 2048 MiB when nobody gives one, and adds that limit to the size of each chat load**. A profile's `cache-ram` comes over the engine's. Do not put it into `overhead_gb` as well.

- `0` turns it off. The last conversation of each parallel request is still kept, in the context itself.
- `-1`, no limit, is refused.
- A conversation that is larger than the limit is not kept at all, and a long one can take several GB. The example has 4096, a guess; the 2048 of Berth is one too.
- It is a number of MiB: 4096 counts as 4.3 GB.
- A `memory_gb` in a profile has to cover the cache too, because nothing is added to it.

It needs a `llama-server` from 2025-10-09 or later. Before 2026-07-07 the limit is not strict: one conversation is kept however large it is.

**Context checkpoints are not counted.** For models with a sliding window, and recurrent or hybrid ones, `llama-server` also keeps up to 32 checkpoints for each parallel request, which `cache-ram` does not limit. Their size depends on the model, and they can take more than the cache: 2.9 GB was seen after eight short turns of one conversation. For such a model, limit their number with the option `ctx-checkpoints`, or state a `memory_gb` that covers them. The State page shows what a load really takes.

#### The `mlx-serve` support profile

An `mlx-serve` engine names the `program`, and Berth builds the command line itself. What else can be set is a fixed list, the engine's **support profile**: Berth has it in its code, with the values each option takes. An option that is not in it cannot be set.

```yaml
mlx-serve:
  type: mlx-serve
  program: /usr/local/bin/mlx-serve
  options:                 # for every load of this engine
    log-level: warn
    prefix-cache-mem: 2GB
```

`options` of the engine and `options` of an engine profile ("Engine options") take the same names. A profile's come over the engine's, and `false` leaves one out.

| Option | Value | Left out | What it does |
|---|---|---|---|
| `log-level` | `error`, `warn`, `info` | `info` | How much the engine writes. **Give `warn`**: otherwise it writes the beginning of each prompt to its output, which Berth reads and throws away |
| `prefix-cache-mem` | A size above 0, such as `512MB` or `2GB` (`mlx-serve` takes 0 for no limit). A bare number is GB, and the units count in powers of 1024 | 2 GB, or more on some models with a long context | Memory for the prefix cache. It comes on top of the model: cover it with `overhead_gb` |
| `prefix-cache-entries` | 0 or more | 32 | Entries in that cache. `0` turns reuse off |
| `kv-quant` | `off`, `4`, `8` | `off` | Quantizes the KV cache |
| `prefill-chunk` | 1 or more | 8192 | Tokens of a prompt processed at once. Lower takes less memory at the peak |
| `no-mtp` | `true` | Drafts | No drafting with the model's own MTP head |
| `no-pld` | `true` | Drafts | No drafting from repeated text of the prompt |
| `no-vision` | `true` | Reads pictures | Does not load the part that reads pictures |
| `max-tokens` | 1 or more | What is left of the context window, or 4096 when that is not known | The longest answer of a request that sets none |
| `temp` | 0 to 2 | The model's own, else 1 | Temperature of a request that sets none |
| `reasoning-budget` | -1 or more | -1, no limit | Tokens a model may think for. `0` turns thinking off |
| `no-w8a8`, `w8a8` | `true`, one of the two | `w8a8` on an M5 with 64 GB or more | For models for images and video. It does nothing for speech |

The names and values were read in the documentation of `mlx-serve` at commit 9b6e8e1. The State page shows the version that you have.

Berth gives these itself, so none of them is a setting: `--host 127.0.0.1`, `--port`, `--model`, `--ctx-size` from the context length, `--log-file off`, `--no-plugins`, the key below, and `--metrics`, which tells Berth what the engine is working on. With `drafting` on it also gives `--drafter <path>`. With it off it gives `--no-drafter`, because `mlx-serve` otherwise loads some drafts it finds inside the model's folder. `mlx-serve` does not divide its context among parallel requests, and Berth itself limits those.

A `program` may be more than one word when another program runs it, such as an interpreter and a script. No word may start with `-`.

For `task: embeddings` Berth also gives `--embedding-max-length <context_length>`. **The context length is then what each input of a request may use**, not the whole request: a longer one gets `400` from the engine, and nothing is cut off. An input can never be longer than the model allows. When the profile asks for more, State shows the model's length as `context_cut_to`. Berth does not check that the model was made for embeddings.

**`drafting` stands for a draft model only**: a DFlash draft or a Gemma assistant, given by its folder. `mlx-serve` also drafts with parts of the model's own files (MTP) and with repeated text of the prompt (PLD). Neither loads a second model, and both are on by default, whatever `drafting` says. The options `no-mtp` and `no-pld` turn them off.

A Gemma assistant cannot be used with a mixture-of-experts model, and with a model that has its own MTP only when that is off. `mlx-serve` would load it and not use it, so Berth lets the load fail with that reason.

**Each engine instance gets a random key**, with `--api-key-env` and `--api-key-strict`, so another program on the host cannot use the engine without Berth, nor have it load or download a model. Only `/health` answers without the key. An account that can read the memory or the environment of Berth's processes, which are its own account and an administrator, can still get it. `mlx-serve` knows both options since 26.8.11, and an older one does not start.

The engine gets **a `HOME` of its own**: `mlx-serve-home` in `data_dir`, which Berth makes for its own account only and never empties. Put nothing there: `mlx-serve` would read settings, plugins and cloud providers from it. Of Berth's environment it gets only `PATH`, `TMPDIR`, `USER`, `LOGNAME`, `LANG`, `LC_…`, `TZ` and what Windows needs, so an `MLX_SERVE_…` or `HF_…` variable has no effect.

#### An `mlx-serve` engine for images

`tasks: [images]` makes it an engine that makes and changes pictures. It is an entry of its own in `engines`, beside one for chat and embeddings if there is one, because the two need different settings. The [example host config](../config/berth.example.yml) has one.

- It has no `context_length` setting, and `context_length`, `parallel` and `drafting` are not among its `settings`.
- A workload has to name the engine and set `task: images`, itself or through its model's default. The default task is `chat`, which this engine refuses.
- It makes one picture at a time. Further requests for the same load wait in Berth.
- `overhead_gb` has to cover the largest picture you want: a picture takes memory on top of the model, more for a larger one and for each picture an edit starts from. Clients choose the size, up to the largest that the model can make ([http-api.md](http-api.md), "Images"). The engine refuses a picture it has no room for with Qwen-Image, and not with FLUX.2 klein.
- The option `no-w8a8` keeps the weights in memory as they are in the files. Without it, `mlx-serve` can turn on a faster way by itself on recent Macs, with which a 4-bit model takes more memory than its files.

#### An `mlx-serve` engine for video

`tasks: [video]` makes it an engine that makes video with sound, from text or from a first picture. All that is said of an engine for images holds for it, with `task: video`, and it is again an entry of its own. The [example host config](../config/berth.example.yml) has one. It was run with LTX-2.5.

- **The answer is not a file that can be played**, and is large: [http-api.md](http-api.md), "Video". For clients that need an MP4, such as Open WebUI, there is [the converter](videos.md).
- **Memory.** Berth's estimate for the 8-bit LTX-2.5 is the size of its files, 64 GB. That covered 4 seconds at 1280x704 (62 GB at most), but not 2 seconds at 1920x1088 (64.5 GB) or **10 seconds at 1280x704, which took 96 GB**. Clients choose the size and Berth does not look at it, so give the model a `memory_gb` for the largest video you want to allow. It cannot be below the size of the files.
- **Time.** A request takes the graphics processor for as long as the video takes, and a client has to wait that long: [http-api.md](http-api.md) has examples. The hold limit is only for the time before a request reaches the engine, so a second one can get `503` while a long video is made.

#### An `mlx-serve` engine for speech

`tasks: [speech]` makes it an engine that says a text aloud. **`mlx-serve` 26.12.6 has run with it behind Berth, with Kokoro only.** The rest was read in its source. It is an entry of its own, without a `context_length`, and without `context_length`, `parallel` and `drafting` among its `settings`. A workload or model default has to name it and set `task: speech`. The [example host config](../config/berth.first-start.example.yml) has one.

- It loads Qwen3-TTS, Kokoro and Ming-3.0-tts by their folders. What a client can ask of each is in [http-api.md](http-api.md#speech).
- It makes one sound at a time. Further requests for the same load wait in Berth.
- **Of the options only `log-level` does something for speech.** The engine accepts the others and does not use them.
- **Memory.** While it makes a sound, Kokoro takes far more than its 0.36 GB of files: up to 12.3 GB. It works in pieces, so **from about 1,000 characters on, a longer text takes hardly more**, up to the 4,096 characters that were tried. The `overhead_gb: 12.5` of the example covers all of them, and reserves 12.9 GB while a request runs. Within a second or so after the sound nearly all of it comes back, and Berth then counts only what the engine still has ("Memory").
- **Give the model a `memory_gb`** when clients ask for slower speech, which takes more: with `speed` 0.5 it was 14.1 GB, and with 0.25 18.3 GB, so `memory_gb: 15` or `20`. Give one too when all texts are short: 480 characters took 7.2 GB. Berth looks at neither the speed nor the length. For Qwen3-TTS and Ming-3.0-tts nothing was measured.

The single figures are in [design.md](design.md), "Speech and transcription with a real `mlx-serve`".

#### An `mlx-serve` engine for transcription

`tasks: [transcription]` makes it an engine that writes down recordings. As one for images it is an entry of its own, without `context_length`, `parallel` and `drafting`, and does one request at a time. A workload has to name it and set `task: transcription`. The [example host config](../config/berth.first-start.example.yml) has one. **`mlx-serve` 26.12.6 has run with it behind Berth, with Qwen3-ASR only.** The rest was read in its source.

- **Models**: Qwen3-ASR, Nemotron 3.5 Transcribe, and LFM3-Audio and other chat models that hear. Leave the option `no-vision` out: it also drops the part of a model that hears, and every request then gets `400`.
- **It gets one model and no helpers.** `mlx-serve` can use a second model for the times of words and a third for who speaks, but only finds them in a folder of models, which Berth does not give it. What clients then cannot ask for is in [http-api.md](http-api.md#transcription).
- **Memory.** It goes with the length of the recording, and it grows with the first recordings after a load, by up to about 2 GB, because the engine keeps something of each. The `overhead_gb: 7` of the example covers **recordings of up to 4 minutes** with `mlx-community/Qwen3-ASR-0.6B-8bit`: 8.2 GB reserved, at most 8.0 GB seen. Give the model a `memory_gb` for longer ones: 10 minutes took up to 9.9 GB, so `memory_gb: 11`. Still longer recordings and other models were not measured.

**On oMLX** no engine of its own is needed: a model that oMLX lists as `audio_stt` gets a workload or model default with `task: transcription`. oMLX has to be installed with its extra `audio`, and needs `ffmpeg` for some formats, in the `PATH` of its service: without it M4A got `500`, while WAV and MP3 worked. Seen with Parakeet on 0.8.9 from Homebrew, which had the audio part already.

#### The Splash support profile

A `splash` engine runs [Splash](https://github.com/incoai/splash), for chat. It needs a Mac with an Apple M3 or newer and macOS 26.4 or later. Berth starts one process for each loaded model. What a real 1.9.2 did behind Berth is in [design.md](design.md), "The support profiles with real engines".

**Splash is not a general engine.** It runs only the model families it has code for, and every model decodes with a DFlash2 draft trained for its family. A quantised copy of a draft, a draft of another kind or no draft is refused. In 1.9.3:

| Family | Its draft |
|---|---|
| Qwen3.8-27B | `incoai/Qwen3.8-27B-DFlash2` |
| Qwen3.6-35B-A3B | `incoai/Qwen3.6-35B-A3B-DFlash2` |
| Qwen3.5-122B-A10B, and its fine-tune Ornith-1.5-122B | `incoai/Ornith-1.5-122B-DFlash2` |
| Qwen3.8-Flash-Next | `incoai/Qwen3.8-Flash-Next-DFlash2` |
| Qwen4-35B-A3B | `incoai/Qwen4-35B-A3B-DFlash2` |
| Flint | `incoai/Flint-DFlash2` |
| Inkling-2-Mini | `incoai/Inkling-2-Mini-DFlash2` |
| Muse-Glimmer-1.5-30B | `meta-models/Muse-Glimmer-1.5-30B-assistant` |
| Mistral 5 Nano (`NemoChonk-Nano-95B-A7B`), from Splash 1.9.3 | `tlwu/NemoChonk-Nano-95B-A7B-DFlash2` |

```yaml
splash:
  type: splash
  program: /usr/local/bin/splash
  ports: 9160-9179
  formats: [gguf, mlx]
  overhead_factor: 1.2
  overhead_gb: 2
  settings: [task, context_length, parallel, drafting, idle_unload_s, keep_loaded, memory_gb, prompt_cache, options]
  context_length: { default: 16384 }
  prompt_cache: persistent   # the default; keeps prompts and replies unencrypted on disk
```

- **`drafting` is on by default** for every name on this engine, and `drafting: false` is refused. Each name needs a draft: the model's only one, or the one `draft` names. `settings` need not list `drafting`: this engine always allows `drafting` and `draft`. Berth always names the draft and counts its size.
- **The draft is a folder**, also for a GGUF model.
- A `gguf` model reads pictures when it has a projector. An `mlx` model has its own part for them.
- `parallel` is 1 to 64, and a context length at most 1048576. A context above what the model's family takes fails the start.
- A context above a model's own window, such as 262144 tokens for Qwen3, makes Splash extend the window (YaRN), which changes answers.
- **Splash may read parts of a model from the SSD**, which is how some of its models are meant to run. Berth gives it the memory it reserves for the load, less `overhead_gb`, as its `--max-memory`, and Splash chooses what stays in memory. Berth reserves the size of the files unless a `memory_gb` says otherwise: give a smaller one to run a model in less memory than its files, at the cost of slower answers. The load fails when Splash does not start for lack of memory, or gives a shorter context than asked: state a larger `memory_gb` or ask for a shorter context. A `memory_gb` changed while the model is loaded counts in the budget at once, but Splash keeps the limit it started with until it is loaded again: unload the model after lowering it.
- **`overhead_gb` is 2 by default**, for what the server takes beside `--max-memory` (0.4 to 0.65 GB seen). By Splash's documentation, pictures and video also take host memory outside `--max-memory`: up to twice 256 MiB, and about twice 1.7 GB with Muse Glimmer. Give more for those.

`options` of the engine and of an engine profile take the same names, as on `mlx-serve`:

| Option | Value | Left out | What it does |
|---|---|---|---|
| `language-only` | `true` | Reads pictures | Does not load the part that reads pictures |
| `kv-format` | `int8`, `bf16`, `nvfp4`, `q4_gs32_zpf16` | `int8` | KV cache storage. `bf16` takes about twice the memory. `nvfp4` is for Qwen4-35B-A3B only, `q4_gs32_zpf16` for Muse Glimmer only |
| `state-format` | `fp32`, `bf16` | `fp32` | Recurrent state of running requests |
| `cached-states` | `int8`, `exact` | `int8` | Recurrent state of cached states |
| `weights` | `original`, `auto` | `original` | `auto` loads some weights smaller, which changes answers |
| `activations` | `auto`, `bf16` | `auto`, which is `bf16` for Inkling-2 | `auto` rounds activations to 8 bits where that is faster |
| `verify-rows` | `auto`, `all` | `auto` | How much of the draft each step verifies |
| `decode-share` | 0 or more | 0.5 | Decode time owed for prompt reading time |
| `decode-gap` | 1 to 30000 | 500 | Milliseconds a prompt is read at once while other requests decode |
| `gpu-share` | 50 to 100 | 100 | Percent of the time the GPU is kept at work |
| `disable-ane` | `true` | Uses it | Prompts are read by the GPU alone |
| `reasoning-effort` | `none`, `minimal`, `low`, `medium`, `high`, `xhigh`, `max` | The request's | Effort of every request, whatever it asks. Not together with the next |
| `default-reasoning-effort` | The same | The model's | Effort of a request that sets none |
| `thinking-token-budget` | 0 or more | No limit | Thinking tokens of a request that sets no limit |
| `strict-thinking` | `auto`, `on`, `off`, as text: `"on"` in YAML | `off` | Keeps an answer from ending while the model still thinks |
| `max-image-pixels` | 65536 to 4194304 | 4194304 | Pixels a picture is scaled down to |

The names, values and defaults were read from `splash serve --help` of 1.9.3, in its source. Each was given to a real 1.9.2 with a Qwen4 model; 1.9.3 has not run behind Berth. Which of them a model family ignores was not tried.

Berth gives these itself, so none of them is a setting: `serve`, `--host 127.0.0.1`, `--port`, `--model berth/model` (the name Berth sends Splash), `--model-dir`, `--draft-model`, `--mmproj`, `--offline`, `--no-webui`, `--allowed-origin '*'` (Berth passes a client's `Origin` on, and Splash would refuse the request; only a request with the key gets an answer), `--max-context` (only when there is a length to give), `--max-concurrent-requests`, `--max-memory`, `--idle-release off` and those of the prompt cache, below.

Each engine instance gets a random key in `SPLASH_API_KEY`. It also gets `SPLASH_APP_PID`, so that it stops when Berth ends in any way, and **a `HOME` of its own**: `splash-home` in `data_dir`. Of Berth's environment it gets what `mlx-serve` gets, so no `SPLASH_…` or `HF_…` variable has an effect.

#### The prompt cache of Splash

Splash keeps what it has computed from prompts, so that the next turn of a conversation does not read its whole prompt again. **By default Berth has it keep this on disk, also after the model is unloaded** (owner's decision). It ran with a real Splash 1.9.2 on 2026-12-29: [design.md](design.md), "Splash 1.9.2 behind Berth". The 14 days, the disk that is nearly full, the daily limit and `cache_salt` were only read. **Splash 1.9.3 encrypts this cache**, by its release notes, not tried: what is said here about it being unencrypted is of 1.9.2. The key is in Splash's `HOME`, which is `splash-home` in `data_dir`, so whoever can read all of `data_dir`, or a backup of it, has the key too. At its first start 1.9.3 deletes the unencrypted cache of an earlier version.

> **With `prompt_cache: persistent`, the default, prompts and replies are stored on the host's disk unencrypted.** Whoever can read the folder can turn what is in it back into text: the service account and the administrators of the host.

**To turn it off**, set the engine's prompt cache to `off` on the Engines page, wait until its models are unloaded, and delete the folder `splash-prompt-cache` in `data_dir`. Berth does not delete it, and Splash removes old caches from it only while it keeps a persistent one. Berth warns in its log at each start while the folder has something and no engine is `persistent`.

| `prompt_cache` | What Berth gives Splash | What it keeps |
|---|---|---|
| `persistent` | `--max-cache-disk`, `--persistent-cache`, `--cache-dir` | Computed data, the token ids of prompts and replies, and recent replies, in `splash-prompt-cache` in `data_dir`. Kept when the model is unloaded or Berth restarts |
| `session` | `--max-cache-disk` | Computed data without token ids, in deleted files below `TMPDIR` that no listing shows. Gone when the model is unloaded |
| `off` | `--max-cache-disk 0` | Nothing |

- **A workload or model default may only lower it**, with the setting `prompt_cache`, when the engine's `settings` list it: a higher one makes the name unavailable. It is a load setting, so names that differ in it do not share a load. As with every setting, a workload's comes before its model default's, also when the default's is lower.
- **Size**: `prompt_cache_gb`, 32 GiB by default, **for each running instance**, so several together can take more. **Do not go below 1 GB**: a prompt of 12,000 tokens took 0.16 GB with one model, and with a limit of 0.2 GB nothing was left after an unload. Splash keeps less on a volume that is nearly full. `prompt_cache_daily_writes_gb` limits what is written in a day, to spare the drive. With a cache on, part of the memory of the load is used to write it, which can shorten the longest context that fits.
- **The folder** is made by Splash for its own account only (folders 0700, files 0600), and left out of Time Machine when Splash makes it. So do not make it yourself. Other backup tools read it unless you exclude it. Old caches, also of models that are gone, are removed by a later start after 14 days without use.
- **One instance for one model's folder.** A second instance of the same model, for example under other load settings, waits 20 s and then keeps a cache only while it is loaded.
- **All clients share it**, as they share the cache in memory: a request reuses what another client's same beginning left, and `cached_tokens` in its answer shows it. A request with a `cache_salt` of its own shares only with requests that have the same. Berth adds none.
- **A change of model, draft, context layout or Splash's cache format starts empty.**
- **Stopping**: a `persistent` instance gets 30 s, and on macOS 60 s, or about 30 s when Berth itself stops, to write its cache before it is killed ("Stopping").
- **State** shows for each load what Splash says: how much is used of what it may take, and why it keeps none when it turned the cache off, which Berth also logs.
- There is no action to clear the cache. To clear it, stop Berth and delete the folder.
- The raw options of the cache (`max-cache-disk`, `persistent-cache`, `cache-dir` and the others) are refused. oMLX's own Splash integration has an SSD cache setting of its own, which these settings do not reach.


#### The Basalt support profile

[Basalt](https://github.com/goodmai/basalt) is an engine for MLX models on Apple silicon, not the CUDA engine of the same name. Berth uses it for chat only. It was written against the source of 0.25.0 and run with that version on macOS ([design.md](design.md), "The support profiles with real engines"). Basalt has releases every few days. As for `mlx-serve`, an engine names its `program`, and only the options of its support profile can be set.

```yaml
basalt:
  type: basalt
  program: /usr/local/bin/basalt
  options:
    prompt-cache-mb: 2048    # required
```

| Option | Value | Left out | What it does |
|---|---|---|---|
| `prompt-cache-mb` | A whole number of MiB, 0 to 1073741824. **The engine has to give it**, and `false` is refused | Half of what the GPU may use beside the model | Memory for the prompt cache of one engine instance. Berth **adds it to the size of each load by itself**, the profile's value before the engine's. `0` turns the cache off |
| `max-tokens` | 2048 to 128000 | 65536 | The longest answer: of a request that sets none, and no request gets a longer one. See "Parallel requests" below |
| `no-wired-limit` | `true` | The model's memory is kept wired | macOS may then take the memory of the loaded model for other programs |

Berth gives these itself, so none of them is a setting: `serve --rest`, `--host 127.0.0.1`, `--port`, `--model-path`, `--pin-model` (no request can load or switch a model), `--session-log off`, `--no-default-config`, `--no-cloud-fallback`, `--no-mtp` and `--max-concurrent` with `parallel`. So `parallel` is a load setting, as for `llama-server`.

- **No context length.** Basalt has no option for one, so the engine has no `context_length` and a profile may not give it. A request's answer is cut to what memory has room for, and a prompt that leaves no room gets `413`. That room is what the host has, not what Berth reserved: a prompt of 500,000 tokens was answered, and the engine took 8 GB more than its reservation while it did.
- **Memory** beside the files and the prompt cache: each request that runs at once has a KV cache of its own. `overhead_gb` has to cover it, or give the profile a `memory_gb`, which then has to cover the prompt cache too. A small model stayed within the reservation of the example up to prompts of 54,000 tokens.
- **A key for each engine instance.** Berth makes a random one, gives it in `BASALT_API_KEY` and sends it with every request to the instance. Without one, whoever reaches the port could also use Basalt's admin routes, which download and load models.
- **A home of its own**: `basalt-home` in `data_dir`, which Berth makes for its own account only and never empties. Basalt ignores `HOME` and asks macOS for the account's home, so Berth also sets `CFFIXED_USER_HOME`. Of Berth's environment it gets only `PATH`, `TMPDIR`, `USER`, `LOGNAME`, `LANG`, `LC_…`, `TZ` and what Windows needs.
- **Parallel requests.** Basalt reserves memory for each running request by its prompt and its `max_tokens`, 65536 at most when it sets none, and answers `503` at once when there is no room, also under memory pressure or heat. With `parallel` above 1, a lower `max-tokens` lets more requests run at once. Read in its source.
- **No `/v1/completions`.** Basalt has chat completions and responses only. Berth refuses the request with `400` before it loads anything.
- A request's `Origin` header is not passed on, because Basalt refuses one that is not its own.
- **A model that Basalt cannot load** can leave it running without one ("stub mode"). Berth reads that in what Basalt prints while it starts, stops it, and the load fails at once with `Basalt could not load the model`. The log has what Basalt printed. When a Basalt words this differently, the load ends only when `start_timeout_s` does.

#### The CrispASR support profile

[CrispASR](https://github.com/CrispStrobe/CrispASR) is an engine for audio, with GGUF models. Berth uses it for `speech` and `transcription`, one process for each loaded model. One engine entry serves both: the model decides which it can do. It was written against the source of 0.8.61, which has releases every week or two.

```yaml
crispasr:
  type: crispasr
  program: /usr/local/bin/crispasr
  ports: 9230-9239
  formats: [gguf]
  overhead_factor: 1.2
  overhead_gb: 1
  settings: [task, idle_unload_s, keep_loaded, memory_gb, options]
```

A workload or model default has to name the engine and set `task: speech` or `task: transcription`.

| Option | Value | Left out | What it does |
|---|---|---|---|
| `backend` | A name such as `kokoro` | Found by what the model file says it is | The kind of model, for a file that CrispASR does not recognise |
| `voice` | A name, not a path and without the ending of a file | The model's own default, if it has one | The voice for requests that name none |
| `language` | A language such as `en` | `auto` | The language of requests that name none. Some models need one |
| `tts-steps` | 1 to 100 | The model's own | Steps for speech, on models that work in steps |
| `tts-max-input-chars` | A whole number, 0 or more | 4096 | The longest text of one request for speech. `0` means no limit |
| `threads` | 1 to 512 | 4, or fewer on a small processor | Threads of the processor, for what does not run on the GPU |
| `no-watermark` | `true` | Speech carries an inaudible mark | Leaves the mark out of WAV and MP3. See "Marks in speech" below |

- **Voices** are built into some models. Files of others go into the [voice folder](#voices-of-crispasr).
- **Marks in speech.** CrispASR marks speech so that software can tell that it was made by AI, which the EU's AI Act asks for: with an inaudible sound, and in WAV and MP3 with a signed note (C2PA) in the file. `no-watermark` leaves out the sound in WAV and MP3 only. **You then take on the duty to say that the speech was made by AI**, where the law asks for it. AAC, Opus, PCM and streams always have the sound, and the note cannot be turned off here.
- **One request at a time.** When a client leaves, CrispASR ends a transcription soon, but makes speech to its end. The place stays taken until then.
- **A key for each engine instance**, random, in `CRISPASR_API_KEYS`, and **a home of its own**: `crispasr-home` in `data_dir`.
- **A model that needs a codec** gets it by path, as `--codec-model`, from any folder. With the local model source, `files.codec` of the registered model names it; with the catalog, the catalog links it. Its size counts in the memory of the load. Only `crispasr` takes one: on another engine the name is unavailable, with the reason. `codec-model` is refused as an option.
- **A codec that is missing.** Without it Qwen3-TTS does not start, and Orpheus, Zonos and Chatterbox start and then fail on each request. Berth opens no model file, so it goes by the option `backend`, or without it by the name of the file and the catalog's alias. When that says one of these kinds and no codec is named, the name is unavailable before a load, also when CrispASR would have found one beside the model. If the name misleads, set `backend` to what the model is. For any other model Berth guesses nothing.
- **A GGUF file made for another program may not load.** The Qwen3-TTS files of `Serveurperso/Qwen3-TTS-GGUF` do not: CrispASR 0.8.61 expects other names inside them (seen on 2027-01-01).

##### Voices of CrispASR

Voice files and recordings of people live in `voices` in `data_dir`, the **voice folder**. Berth makes it when there is a `crispasr` engine, and gives only its own account access; on Windows it has the rights of `data_dir`. Berth lists names there, and never opens, writes, moves or deletes what is in it. **You put files there and delete them yourself.** CrispASR reads them.

- **A name, not a path.** `anna.wav` is asked for as `anna`, in a request or as the option `voice`. Berth refuses a name with `/`, `\`, `:` or `..`, one that begins with `.` or `~`, one with the ending of a file, and a file that is a link to somewhere outside the folder. The folder itself may not be a link either.
- **A recording to copy** is a `.wav`, and for some models the text that is said in it goes beside it as `.txt`. The client has to say in the request that it may copy the voice, with `consent_attestation`. Berth passes that on and never fills it in.
- **A voice file**, such as one of Kokoro's for each voice, is a `.gguf`. Berth does not count its size.
- **A voice beside the model is not found by its name any more.** Up to `1.0.0rc3` the folder of the model was the voice folder, so the model itself counted as a voice. Kokoro still takes its default voice from `kokoro-voice-af_heart.gguf` beside the model when nobody names one.
- **No name of a voice is in Berth's log.** One that is set as the option `voice` is in the engine profile, which the web UI and the management API show.

##### Helper models of CrispASR

For some features CrispASR uses a small second model. **It downloads one by itself when it is first needed**, from an address that is fixed in the program, into `crispasr-home/helper-models` in `data_dir`. For most models and requests none is needed.

| File | Size | Downloaded when |
|---|---|---|
| `fireredpunc-q4_k.gguf` | 58 MB | A model for transcription that writes no punctuation of its own starts: FireRed-ASR, wav2vec 2.0, Canary-Qwen, Higgs or Ark. Not Parakeet, Whisper, Canary, Cohere, Qwen3-ASR, Voxtral and most others |
| `ggml-silero-v6.3.0.bin` | 0.9 MB | A request has `vad=true`, which cuts a recording at its silences |
| `pyannote-seg-3.0.gguf` | 6 MB | A request has `diarize=true` with `diarize_method=pyannote`. The method used when none is named needs no model |
| `wespeaker-resnet34-lm.gguf` | 24 MB | The same with `foxnose`, and `diarize_embedder=auto` |
| `Nemotron-3-Diarization.q8_0.gguf` | 107 MB | The same with `sortformer` |

- **Kokoro also gets a pronunciation dictionary** for the language it speaks, into `crispasr-home/.cache/crispasr`: 6 MB for English, 7 to 36 MB for German, French, Spanish and Russian. Without it words can sound wrong.
- **Once each.** CrispASR does not look for newer versions, of these files or of itself. To get a file again, delete it and unload the model.
- **They come from Hugging Face and GitHub over HTTPS**, most from the account of CrispASR's author. CrispASR checks no checksum.
- **What needs one first waits for it**, a request or the start of the model. When a download fails, the feature is left out and the request is answered all the same. On a host without internet access, put the files there yourself, under these names.
- **A client cannot choose what is downloaded**, only ask for the features in the table.
- **Never downloaded**: whole models, and `ggml-tiny.bin`, which finds the language for models that cannot. For those, set `language`.
- Their memory is not counted, so `overhead_gb` has to cover it.

This was read in the source of 0.8.61. The files for `vad` and the three `diarize_method`s and the English dictionary were also seen to arrive behind Berth, on macOS on 2026-12-31.

## Models and workloads file

`workloads.json` in `data_dir`. A new Berth makes an empty one, `{ "version": 1 }`. Later it has to exist when Berth starts. **While Berth runs, only Berth writes it**: an edit through the [management API](http-api.md) replaces the file, and changes made by hand since the start are lost. Stop Berth first, or import them.

```json
{
  "version": 1,
  "models": {
    "coder-large": {
      "format": "gguf",
      "files": { "model": "/opt/models/coder-large/coder-large-Q5_K_M-00001-of-00002.gguf" },
      "drafts": { "coder-draft": "/opt/models/coder-draft/coder-draft-Q8_0.gguf" }
    }
  },
  "model_defaults": {
    "coder-large": { "engine": "llama-server", "profile": { "context_length": 32768 } }
  },
  "workloads": {
    "coding-default": {
      "alias": "coder-large",
      "profile": { "parallel": 2, "drafting": true }
    }
  }
}
```

| Setting | Value |
|---|---|
| `version` | Required. `1` |
| `models.<alias>.format` | Required. `gguf` or `mlx` |
| `models.<alias>.files.model` | Required. The GGUF file, or the first shard of a split one; for MLX, the model's folder |
| `models.<alias>.files.projector` | A GGUF vision projector |
| `models.<alias>.files.codec` | The GGUF codec of a speech model, for CrispASR only. It may be in another folder than the model |
| `models.<alias>.drafts` | Draft models by alias, each with its path. Registering one does not turn drafting on |
| `model_defaults.<alias>` | `engine` and `profile` for the model. They apply to requests by alias and to its workloads |
| `workloads.<name>` | `alias` (required), `engine` and `profile` |

- An alias or workload name has up to 128 letters, digits, `.`, `_`, `:`, `/`, `@` and `-`, and starts with a letter or digit.
- A workload may not have the name of a registered model. When a model of the catalog's gets the name of a workload, the workload keeps it, and the model cannot be asked for by its alias.
- Every path must be inside a model folder as it is written, and still be inside one once links are followed. For a model folder that is itself a link, its real location counts too. Berth reads names and sizes there and opens no file.
- In the Hugging Face cache a model's files are links from `snapshots/` into `blobs/`, so the model folder is the repository's folder, `models--<owner>--<name>`, not the snapshot.
- An MLX folder needs a `config.json` and a `.safetensors` file, and may not contain a link to another folder. Without a `config.json` it is taken for an image model when its folders `transformer` and `vae` each hold a `.safetensors` file.

### Engine profile settings

| Setting | Default | Value |
|---|---|---|
| `task` | `chat` | `chat`, `embeddings`, `rerank`, `images`, `video`, `speech` or `transcription`. On `mlx-serve` only those in the engine's `tasks`, which can never have `rerank`. `images` and `video` nowhere else, and `speech` and `transcription` also on oMLX |
| `context_length` | The supported one, else the engine's | Tokens one request gets, prompt and answer together. For embeddings on `mlx-serve`, tokens each input gets. See [The context length](#the-context-length). One-model engines only, not on Basalt and not for images, video, speech or transcription |
| `parallel` | `1` | Requests at once, 1 to 256. Not for images and video, nor for speech and transcription on `mlx-serve`, which are done one at a time |
| `drafting` | `false`, on `splash` `true` | Whether to use a draft. For `chat` only. If the engine does not use the draft, the load fails; it is never served without. For `omlx` see "Setting up oMLX", for `mlx-serve` "The `mlx-serve` support profile" |
| `draft` | The model's only draft | A draft's alias. Used only with `drafting` on, and needed when the model has several. A single one is written in when the entry is saved. With the catalog, only drafts that work with the engine count for that ([hook-contract.md](hook-contract.md), "Which draft"). Allowed where `drafting` is |
| `gpu_layers` | Not passed | A whole number, 0 or more, or `"all"`. `llama-server` only |
| `idle_unload_s` | `900` | 1 or more. For never, use `keep_loaded` |
| `keep_loaded` | `no` | `no`, `when_possible` or `always`. See "Keeping a model loaded" |
| `memory_gb` | Estimated | The size of the whole load, draft included. Not below the size of its files, except on Splash, where it has to be above `overhead_gb`. Required when the catalog does not know that size |
| `prompt_cache` | The engine's | `persistent`, `session` or `off`, never more than the engine's. `splash` only; other engine types take `off`, which changes nothing there. See "The prompt cache of Splash" |
| `options` | None | Options of the engine's own. See "Engine options" |

### The context length

Leave `context_length` empty in a workload and in the model default, and Berth gives the model its **supported context length**: the shortest of

- the length that the model was made for,
- the longest that the memory budget has room for when this model is loaded alone, with all its requests in parallel. What memory pools take is not in it. What else is loaded changes nothing, and neither do resident models or `keep_free_gb`,
- the engine's `context_length.max`, when it has one.

It holds on `mlx-serve`, for embeddings too, and for chat on `llama-server`. The rest:

- **The catalog has to say two things**: `context_length` and `context_bytes_per_token`. When one is missing, and for registered models, the supported length is not known and the engine's default is used. It is used too when the memory has room for less than 2,048 tokens, because such a number says nothing. ModelHarbor does not send the second one yet (its issue 464).
- **On `llama-server` the length is the most that a chat model can get.** What it has now is chosen each time it is loaded: see below.
- **For embeddings and rerank on `llama-server` the engine's default is used**, because a long context takes far more memory there than the catalog's number says. The form still says what is supported.
- **Splash picks the length itself when it loads the model**, for registered models too: what fits in the memory reserved for the load, at most the length that the model was made for. The State page and the model list show it once the model is loaded, and the log has it. With little memory it stops at about 65,000 tokens, to keep more of the model in memory. To get a longer context, raise `memory_gb`, or set the length: then Splash reads more of the model from the SSD, or does not start when even that is not enough.
- **With a `context_length.max`, Splash can only be told an exact length**, so Berth works it out as above, but for the memory that the load reserves, not the whole budget. That is often far too short. With room for less than the engine's default, or a number missing, the default is used. A maximum that is not below the model's own length changes nothing.
- **Basalt and oMLX have no such setting.**

**A length that you set is used as it is**, also above the engine's maximum. Berth never refuses one because of the memory and never shortens it. When it is above the model's own length, or seems not to fit in the budget, it is saved and Berth shows a warning. The numbers for memory are estimates, and often too high. Refused is only what an engine cannot be given at all: more than 1,048,576 on Splash, and more than 2,147,483,647 anywhere. What the engine really gives is on the State page, once the model is loaded.

**`llama-server` takes the memory for the whole context when it loads the model**, and only a new start changes that. So Berth chooses the context of a chat model at each load, when the catalog gives both numbers:

- The load gets all the context that fits in the memory free at that moment, in the budget and, with `keep_free_gb`, on the host, up to the length of the name. That holds for a length that you set too. Nothing is unloaded for the extra length, and what other models are waiting for is left to them.
- It is at least enough for the request that waits: what Berth expects of its prompt, and 8,192 tokens for the answer. Room for that is made as for any load. Without a request, as for a resident model, it is the engine's default.
- When a longer conversation comes, the model is loaded again with a longer context. Running requests finish first, and the new one waits in its place. It is never loaded again only to become shorter, but for the case of a resident model below.
- When no longer context can be had, the request goes to the engine, which refuses it if it really does not fit. That can also happen when a prompt has more tokens than Berth expected. Berth goes by the number in that answer from then on, so the same request works when it is sent again.
- **One such model can take the whole memory budget**, or all the free memory of the host down to 2 GB above `keep_free_gb`. The next model that is asked for then has it unloaded, also when both would fit with shorter contexts. An idle model that has more context than it needed is unloaded at once, also when only the host is short of memory. To keep two models loaded side by side, set a shorter `context_length` or a `memory_gb`.
- A resident model leaves the other resident ones and the largest other model their room. When another model is asked for that has no room all the same, because it was added later or other programs took memory, the resident one is loaded again with less once its running requests are over.
- With a `memory_gb` the load keeps to that: its context is what fits in it beside the files, but not less than the engine's default, and does not change.
- An engine option for the cache counts where its effect is known: `cache-type-k` and `cache-type-v` of `f32` take double. Smaller types count as 16 bits, which is too much and not too little.

The State page shows what each request can use now, and the most.

The form of a workload or model default says what is supported and what bounds it, also while a length is set. A length that the memory bounds is a multiple of 1,024. When the budget, the engine or the catalog's numbers change, the length can change with them. Requests that are running finish, and the next one loads the model again with the new length.

Names for the same model with a different `parallel` or `memory_gb` can get different lengths when the memory bounds them, and then each needs a load of its own. Set the same `context_length` for both to let them share one.

### Keeping a model loaded

| `keep_loaded` | Loaded when Berth starts | Unloaded when idle for long | Unloaded for room |
|---|---|---|---|
| `no` | No | Yes, after `idle_unload_s` | Yes |
| `when_possible` | Yes, in room that is there | No | Yes, as the last choice |
| `always`, a resident model | Yes | No | Never |

**`always` is a promise with a price**: the resident models have to fit in the budget together, and what they take is lost to all others, so some workloads can become unavailable. `when_possible` takes nothing from others for good:

- It is loaded at the start after the resident models, and only if it fits beside them. Nothing is unloaded for it.
- When another model needs its memory, or [free memory](#free-memory) stays low, idle models without the mark go first. If that is not enough, this one goes too, the least recently used first when there are several. That holds for the budget and for [free memory](#free-memory). One that is answering is drained, like any other, and its answers finish.
- It is loaded again with the next request, as always, or by itself once there has been room for it for `drain_after_s`, without unloading anything. So two such models that do not fit together do not take turns by themselves: the one that is loaded stays.
- After an unload by hand, and after it could not be loaded, it stays away until the next request or a restart. The catalog can have it unloaded while it is idle. It then comes back once the catalog has its files ready.

The State page lists under "Not loaded now" each such model that is not in memory, and why.

A workload's value goes before that of its model default, also when it is the weaker one. Names that share a load share the strongest value.

**`resident` is the old name**, until `1.0.0rc3`. In a profile, an import and the management API, `resident: true` is read as `always` and `false` as `no`, and giving both settings is refused. In an engine's `settings` it stands for `keep_loaded`. Berth writes only the new name, and a file with the old one stays as it is until something in it is edited. In YAML an unquoted `no` means false, so `keep_loaded` takes `false` as `no`. `true` is refused.

### Engine options

`options` in a profile gives the engine its own options. Each engine type takes those of its support profile and no others ("The `llama-server` support profile", "The `mlx-serve` support profile", "The Basalt support profile", "The Splash support profile", "Engine options on oMLX"). The other one-model engines get them on their command line. On oMLX they are the settings it saves for a model. The engine's `settings` have to list `options`.

```json
{ "alias": "coder", "profile": { "options": { "cache-ram": 2048, "ctx-checkpoints": 4, "swa-full": true } } }
```

- The name is the long one, without `--` and with `-` for `_`. The short forms, such as `-ctk`, are refused.
- The value is a number or text. On a command line, `true` is for an option that takes no value, and `false` leaves out an option that the model default or the engine has.
- **Some options exclude each other**: `cpu-moe` and `n-cpu-moe`, `w8a8` and `no-w8a8`, `reasoning-effort` and `default-reasoning-effort`. One place may give one of them. The workload's replaces the model default's, and a profile's replaces the engine's.
- Text may not start with `-`, unless it is a number, and has up to 8192 characters. An option that takes two values cannot be given.
- **Each option by itself** comes from the workload, else from the model default. The two groups are joined.
- They are load settings: two names with other options are two loads. What only writes the same differently makes no second load: `4` and `4.0`, and on a command line also `false` for what nothing gives, the engine's own value, and a value the engine takes anyway. On oMLX some options are no load settings: "Engine options on oMLX".
- On `llama-server`, `cache-ram` counts towards the size of a chat load, and on Basalt `prompt-cache-mb` towards every load. No other option changes the size Berth counts, `prefix-cache-mem` of `mlx-serve` included. State `memory_gb` when one takes much memory.
- **An option that is not in the list** can only come from the [custom options](#custom-options) file on the host, which Berth does not support.
- An oMLX of another version than the support profile's may not have an option, or not take a value: that is found when the model loads, and the load fails.
- The support profiles were made from one version of each engine, and a newer one can have options that belong on them. Which one is in [`blocked_options_from`](http-api.md) in state, and the State page shows the version that you have, under "Versions".

#### Custom options

> **Berth does not support custom options.** A model that does not load, takes more memory than Berth counts, or answers wrongly because of one is not a mistake in Berth. Take the option out before you report a problem.

The support profiles have the options that Berth knows and has checked. For others there is a file on the host, named by `custom_options_file` in the host config. [config/custom-options.example.yml](../config/custom-options.example.yml) is one to copy:

```yaml
engines:                 # for every load of an engine
  llama-server:
    threads-http: 4
models:                  # for a model, by its alias. Wins over the engine's
  coder:
    override-kv: "tokenizer.ggml.add_bos_token=bool:false"
workloads:               # for a workload. Wins over both
  story-writer:
    verbose-prompt: false
```

- **Only somebody with access to the host can write it.** Berth reads it at the start, never writes it, and neither the web UI nor the API can change it. Give it to an administrator, and let Berth's account only read it. **Whoever can write it can have Berth's account do anything**, because no option is refused.
- **It wins** over the same option in the web UI, in an engine and in a profile, and over the options that exclude it.
- **Even over what Berth sets itself**, such as the address, the port or the context length. Berth does not promise to work then: with another address or port the load fails.
- **Some options let whoever can send a request run commands or read files on the host**, such as those for built-in tools of an engine. Read what an option does first.
- A name is the long one, without `--`. A value is text, a number, `true` for an option without a value, or `false`, which leaves the option out. An option cannot be given twice.
- **On oMLX they are settings of the model** in oMLX's API, with `-` for `_`. There `false` is saved as `false`. oMLX refuses a setting that it does not know, and then the load fails.
- They are load settings: a workload with some of its own gets a load of its own.
- Berth does not count their memory, but for `cache-ram` on `llama-server` and `prompt-cache-mb` on Basalt. State `memory_gb` when one takes much. For embeddings and rerank on `llama-server`, `cache-ram` stays 0.
- **The web UI shows the names** at the engine, model or workload, and that they come from this file. The values are never shown, logged or answered. But put no key in it: everybody with an account on the host can see the command line of a program.
- **`berth check`** checks the form of the file and lists what it adds and overrides. A name of an engine, model or workload that Berth does not have is a note. A file that is missing or has a mistake in its form stops the start.

#### Engine options on oMLX

```json
{ "alias": "writer", "engine": "omlx", "profile": { "options": { "temperature": 0.7, "max-context-window": 32768, "turboquant-kv-enabled": true } } }
```

The names are those of a model's settings in oMLX's API, with `-` for `_`. **Only those of the support profile of oMLX can be set**, the two tables below. They are from the source of oMLX 0.8.9 (commit 7053ba8), not from a run. An option that is not in them, or a value that is not allowed, makes the workload or model unavailable, with the reason. There are no options for oMLX in the host config, because Berth does not start it.

**What a name leaves out** comes from the settings that you have saved for the model in oMLX, else from what oMLX does itself, which the tables give. oMLX also has global settings and, for some models, values from the model's own files, which come before these.

There are two kinds. **Request settings** are for single requests to a loaded model. Workloads that differ only in these **share one load**, can run at the same time, and an edit of one needs no new load:

| Option | Value | When neither Berth nor oMLX has one | What it is |
|---|---|---|---|
| `temperature` | A number, 0 or more | the model's own, else 1 | Sampling temperature |
| `top-p` | A number from 0 to 1 | 0.95 | Nucleus sampling |
| `top-k` | A whole number, 0 or more | 0, off | Sample from this many tokens only |
| `min-p` | A number from 0 to 1 | 0, off | Lowest probability sampled from |
| `repetition-penalty` | A number, 0 or more | 1, none | Penalty for repeats |
| `presence-penalty` | A number | 0, none | Penalty for a token that was there |
| `force-sampling` | `true`, `false` | false | Keep temperature, top-p and top-k over what a request sends |
| `max-tokens` | A whole number, 1 or more | 32768 | Longest answer |
| `enable-thinking` | `true`, `false` | as the model has it | Whether the model thinks |
| `preserve-thinking` | `true`, `false` | kept when the chat template can | Keep the thinking of earlier turns |
| `thinking-budget-enabled` | `true`, `false` | false | Limit how long it thinks |
| `thinking-budget-tokens` | A whole number, 0 or more | no limit | Tokens it may think for, with thinking-budget-enabled. 0 takes back a saved limit |
| `reasoning-parser` | Text | found by itself | How grammars treat thinking: the name of a parser of xgrammar, such as `qwen_3` or `gemma_4`. oMLX refuses a name it does not have, and the load fails |
| `cache-reasoning-output` | `true`, `false` | cached when later turns keep it | Cache the thinking for the next turn |
| `max-tool-result-tokens` | A whole number, 0 or more | no limit | Longer results of tools are cut. 0 takes back a saved limit |
| `chat-template-kwargs` | An object of JSON, as text | none | Further values for the chat template |
| `forced-ct-kwargs` | A list of names in JSON, as text | none | Names in chat-template-kwargs that a request cannot change |
| `guided-grammar-enabled` | `true`, `false` | false | Hold answers to guided-grammar |
| `guided-grammar` | Text | none | A grammar in EBNF |

- **Berth keeps them in oMLX as profiles of oMLX's own**, one for each set of settings, named `berth-…`. It makes one when a request needs it and deletes it when no workload does. Do not change, rename or apply them on oMLX's page. Berth puts a changed one right and shows a problem. With a renamed one it cannot use these settings until you delete it or give its name back. An applied one acts on every workload of the model until you set each of its settings back on the page of the model. oMLX also clears the other request settings and the context window that you had saved for the model there, so enter those again. Berth cannot know what they were. Your own profiles are left alone, whatever their name.
- **`omlx-profiles.json`** in `data_dir` says which are Berth's. Without the file Berth deletes none of those it made before, and you can delete them on oMLX's page.
- What a workload leaves out comes from the settings that you have saved for the model in oMLX. What a client sends with its request goes before both, with two exceptions: `force-sampling` keeps `temperature`, `top-p` and `top-k` as they are here, and no other setting, and `forced-ct-kwargs` does so for the keys of `chat-template-kwargs` that it names. For `top-p`, `top-k` and `forced-ct-kwargs` that was read in oMLX's source, not tried.
- **When Berth cannot use profiles**, these options are load settings like the others, and the State page says why: oMLX's model fallback is on, oMLX refuses one, or there is another profile with the name that Berth needs.
- **They are always load settings** with `drafting` on, and for embeddings and rerank. So is a value that takes a setting back: an empty text, or `0` for `max-tool-result-tokens` or `thinking-budget-tokens`.

**All other options of the support profile are load settings.** oMLX has no settings for one load: **it saves them for the model, for good.**

| Option | Value | When neither Berth nor oMLX has one | What it is |
|---|---|---|---|
| `max-context-window` | A whole number, 0 or more | the model's own, else 32768 | Longest prompt that is accepted, in tokens. 0 switches the check off |
| `gpu-power-limit-w` | `0`, or a whole number from 2 to 1000 | no limit | Watts the GPU of the whole Mac may draw while this model answers: 0 for no limit, else from 2 |
| `turboquant-kv-enabled` | `true`, `false` | false | Compress the KV cache |
| `turboquant-kv-scheme` | `turboquant` `affine4` `affine8` | turboquant | Format of the compressed cache. affine4 needs 4 bits and affine8 needs 8 |
| `turboquant-kv-bits` | `2`, `2.5`, `3`, `3.5`, `4`, `6`, `8` | 4 | Bits of the compressed cache |
| `turboquant-skip-last` | `true`, `false` | true | Leave the last layer's cache as it is, which some models need |
| `mtp-enabled` | `true`, `false` | false, but oMLX turns it on for models that can | Lightning MTP: draft with the model's own head. Not together with drafting |
| `mtp-adaptive-max-depth` | A whole number, 1 to 8 | by the model | Most tokens Lightning MTP drafts at once |
| `mtp-fixed-depth` | A whole number, 1 to 8 | adaptive | Draft exactly this many tokens with Lightning MTP |
| `activation-fp16-enabled` | `true`, `false` | false | Compute in float16 in place of the weights' bfloat16 |
| `a8-prefill-enabled` | `true`, `false` | false | Faster reading of prompts on an M5, which changes results a little. Some models only |
| `a8-prefill-min-tokens` | A whole number, 1 or more | 128 | Shortest input that a8-prefill-enabled is used for |
| `qwen35-ane-prefill-enabled` | `true`, `false` | false | Read prompts on the Neural Engine too. Experimental, for some models, not with a8-prefill-enabled |
| `moe-expert-offload-enabled` | `true`, `false` | false | Read experts of a mixture-of-experts model from disk when needed: less memory, slower |
| `moe-expert-offload-resident-fraction` | A number, 0.01 to 1 | 0.25 | Part of the experts kept in memory |
| `qwen4-ple-ssd-offload` | `true`, `false` | false | Keep a large table of the weights on disk. For Qwen4 models |
| `deepseek-v41-engram-ssd-offload` | `true`, `false` | false | Keep a large table of the weights on disk. For DeepSeek V4.1 |
| `hy4-engram-ssd-offload` | `true`, `false` | false | Keep a large table of the weights on disk. For Hy4 |
| `deepseek-v41-ced-prefill-enabled` | `true`, `false` | true | A shorter way through the decoder while reading a prompt. For DeepSeek V4.1 |
| `index-cache-freq` | `0`, or 2 or more | off | IndexCache: every Nth layer keeps its indexer, from 2. For DeepSeek's sparse attention |
| `skip-vision-encoder` | `true`, `false` | false | Do not load what reads pictures |
| `embedding-audio-enabled` | `true`, `false` | false | Let an embedding model read audio, which takes more memory |
| `embedding-audio-max-seconds` | A number, 0.1 or more | the model's own | Longest audio an embedding model reads, in seconds |
| `loopcd-enabled` | `true`, `false` | false | LoopCD, for looped Inkling 2 models |
| `loopcd-skip-thinking` | `true`, `false` | false | Leave LoopCD off while thinking |
| `dflash-draft-quant-enabled` | `true`, `false` | true | With a DFlash draft: quantize the draft when it is loaded |
| `dflash-draft-quant-weight-bits` | `2`, `4`, `8` | 4 | Bits of the quantized DFlash draft |
| `dflash-draft-quant-group-size` | `32`, `64`, `128` | 64 | Group size of the quantized DFlash draft |
| `dflash-draft-window-size` | A whole number, 0 or more | the draft's own, else 2048 | Tokens of context a DFlash draft looks at. 0 for the draft's own |
| `dflash-block-size` | A whole number, 1 or more | the draft's own | Tokens a DFlash draft proposes at once |
| `dflash-verify-mode` | `adaptive` `dflash` `off` | adaptive | How many of a DFlash draft's tokens are checked at once |
| `vlm-mtp-draft-block-size` | A whole number, 1 or more | by mlx-vlm | Tokens an MTP draft of a vision model proposes at once |

So:

- **Berth writes them just before it loads the model**, and remembers in `omlx-settings.json` in `data_dir` what was there. The next load of the model by Berth that does not give an option gets that back. Until then it stays in oMLX, also after Berth has stopped. Do not delete the file: Berth would take its own values for yours.
- **A setting that you change in oMLX meanwhile is yours**: Berth shows it as a problem while the model is loaded, and does not put the older value back. The next load that gives the option replaces it again.
- `true` and `false` are values like any other. `false` does not leave an option out.
- **Two workloads that differ in one of these take turns**, because oMLX holds a model once. Each switch loads the model again. Berth says so when you save such a workload.
- `chat-template-kwargs` and `forced-ct-kwargs` take JSON as text, such as `"{\"key\": 1}"`. `NaN`, endless numbers such as `1e400` and half a character (`\ud800` alone) are refused, in other options too: by its source, oMLX would save them and then fail to show its list of models.
- An option that this oMLX does not know, such as one of a newer version than it is, or does not use with the model, fails the load with that reason. A request setting with a value that oMLX refuses concerns its own workload only: that load fails, or while another workload shares a resident model the workload is not served, and `rejected` in state says why. For a value it refuses Berth names the options it wanted to change. oMLX's own message is not shown, because it can hold paths.
- An oMLX profile applied to the model may be detached or updated by a change.
- `mtp-enabled` set to `false` turns Lightning MTP off for a load, so that it can use a draft.

Not offered, with the reason that Berth gives:

| Not offered | Why |
|---|---|
| `trust-remote-code` | It lets a model run commands on the host |
| `external-engine`, `prefill-helper-…` | Another program or computer would run the model, or a part of it |
| `specprefill-…` | It loads a second model that Berth does not count |
| `lora-adapter` | It loads other files, and the model would not answer as the one that is registered |
| `dflash-enabled`, `dflash-draft-model`, `vlm-mtp-enabled`, `vlm-mtp-draft-model` | Use the setting `drafting` |
| `is-pinned`, `ttl-seconds` | Berth decides when a model is loaded and unloaded |
| `model-type-override` | Berth relies on what oMLX uses the model for |
| `model-alias`, `additional-aliases`, `active-profile-name`, `display-name`, `description`, `is-default`, `is-favorite`, `is-hidden` | They are about oMLX's own names and pages |
| `qwen35-ane-prefill-…` but `qwen35-ane-prefill-enabled` | Fine tuning of an experimental way to read prompts, 19 settings |

**What an earlier Berth has written into oMLX is still put back**, also for a setting that is not offered any more: at the next load of that model by Berth. When no name of the model is left that can be served, because all of them give such an option, change them first.

### Which value applies

- **Engine**: the workload's, else the model default's, else the host config's for the format.
- **Each setting**, and each option in `options`: the workload's, else the model default's, else the default above. `null` is the same as leaving a setting out.
- An inherited setting is never dropped or lowered to suit an engine. When a workload picks an engine that does not allow a setting from the model default, the workload is refused.

### Memory

A load counts as `memory_gb`, or as the bytes of its files (model, projector, per-layer embedding table, codec, and draft if used) times `overhead_factor`, plus `overhead_gb` once for the load, not for each file. A chat load on `llama-server` also counts its prompt cache: the profile's option `cache-ram`, else the engine's, else 2048 MiB. A load on Basalt counts it too: the option `prompt-cache-mb` of the profile, else of the engine. Nothing is added to `memory_gb`. With the catalog, the sizes are those in the inventory, and Berth looks at no file. Names with the same alias, engine and load settings share one load, which counts at the highest `memory_gb` among them.

**That is the least a loaded model counts as. It counts as more while its requests take more**, and as less again after them, so a single model can use all the memory there is ([design.md](design.md), "Counting what a load uses"):

- **Berth measures each second while a request runs**, and adds what the engine takes beyond the size above. This holds for every task but images and video, and also for a load with a `memory_gb`.
- **On `mlx-serve`, Basalt and oMLX it also estimates the context of a chat request before it forwards it**, when the catalog says how much memory a token takes. Registered models have no such number, and an older catalog sends none: then growth is only measured. On `llama-server` the whole context that it is started with is added to the size when the model is loaded, as far as it is more than `overhead_factor` adds. Splash gets a limit at its start and keeps to it.
- **When the memory is short, idle models are unloaded at once**, least recently used first, those kept loaded when possible last, and no more than needed. A resident model and one with a request in flight never are. When that is not enough, busy ones are **drained** at once: the running requests finish, and later ones for that model wait.
- **Memory is given in the order in which requests came, across all models.** Requests that fit together run together. When one does not fit, nothing that came later takes memory that it needs, and a later request that needs no more memory goes on. So two models that do not fit together, used in turns, are loaded again each time. To avoid that, raise the budget, or use models that fit together. A request that waits longer than `hold_s` gets an error, and the next one goes on ([design.md](design.md), "One order for memory").
- **A running answer is never cut off by Berth.** When it takes more than there is and nothing idle is left, new requests in that part of the budget wait, and the engine's own guard decides about the running one. So set the budget, and the `overhead_gb` of each engine, such that normal requests fit: a model that always takes more than the budget leaves makes requests go one at a time.
- **An estimate refuses nothing.** When it is above all the memory there can be, Berth makes what room it can, and the request goes to the engine once nothing else runs in that load.
- **Speech and transcription** count with their whole size only while they have a request, and with what they really take between requests. The first request after a pause can therefore unload idle models, or wait.

**A large per-layer embedding ("n-gram") table does not count where `llama-server` reads it from the file when it needs it**, and `memory_gb` may then be lower by as much. The catalog has to say how large the table is, and Berth has to be sure of the engine. In any doubt the table counts in full, as do all files of a registered model. All of this has to be so:

- The program of the engine is `llama-server` v0.7.0 (build 11669) or later. Berth asks it just after its own start, so for about a second the table still counts. `berth check` asks no program and counts it always, so it can refuse a `memory_gb` there that Berth accepts once it runs.
- The option `load-mode` is not `mmap+mlock`, which keeps all of the file in memory.
- Berth runs on macOS. On Linux and Windows `llama-server` does not read a table this way on some graphics cards, and Berth cannot tell. When you know that yours does, give the engine `lazy-mode: "on"` in the [custom options](#custom-options) file, with the quotes. That is not supported.
- The custom options have no `lazy-mode: "off"`, and none that says where parts of the model go, such as `no-mmap` or `override-tensor`.

What the engine has read of the table stays in memory while nothing else needs it. Berth counts it as far as it measures it, like everything that a process takes beyond its size. A setting in `llama-server`'s own configuration files, `/etc/llama/config.ini` and `~/.config/llama/config.ini`, is not seen by Berth: do not turn `lazy-mode` off there.

What has to fit:

- Resident loads must fit together: in the pool of an `omlx` that has one, otherwise in the budget less all pools. Those of an `omlx` with `memory_max_gb` must also fit in that.
- Any other load must fit in what the resident ones leave.
- On `omlx`, a resident load keeps out the same model with other load settings or under another alias. The load settings there are `task`, the draft and the engine options that are no request settings. While Berth cannot use profiles in oMLX, a resident load also keeps out workloads that differ from it in request settings.

### Sharing the budget with oMLX

`memory_pool_gb` keeps a part of the budget for oMLX, also while it is empty, and oMLX never gets more. With `memory_max_gb` in its place, oMLX takes its memory from the same budget as the other engines, and nothing is kept for it. Any mix of models then loads as long as it fits in the budget, and oMLX's part in its maximum. Keep the pool when you want to be sure of room for oMLX, or that a large model there and one on another engine are not loaded together.

- **Models of all engines make room for each other**: idle ones least recently used first, and busy ones are drained when that is not enough. To keep a model in memory, set its `keep_loaded`.
- **While oMLX does not answer**, what Berth had loaded there still counts, and other engines use what is left. A load that needs more waits and says so in state.
- **The whole maximum counts while Berth cannot know what oMLX has in memory**: from Berth's start until oMLX first answers, while it has a model that Berth did not load, and when it stops answering during a load. An oMLX that is not running at Berth's start holds nothing back. A maximum below the budget leaves the other engines room in the meantime.
- **Set oMLX's memory guard to a fixed number clearly above `memory_max_gb`** ("Setting up oMLX"). It must not follow the free memory, because other engines take of that now.
- **What oMLX takes beside its models counts too**, such as its caches and the context of its requests: Berth goes by its whole process, up to `memory_max_gb` or the pool, and adds what is beyond the sizes of its loads to the one used last. What is above the maximum is not counted, so `memory.keep_free_gb` is still of use.

### Free memory

The budget is what you allow the models. It cannot know that other programs use the host too, or that a number in it is too high for the host. With `memory.keep_free_gb`, a load has to fit twice: in the budget, and in what the host really has free, less `keep_free_gb` and less what the loaded models may still take of the memory reserved for them. This holds for every engine and for resident loads.

- **A request to a loaded model** whose context needs more than is free makes room or waits in the same way, but idle models go at once for it, and busy ones are drained when that is not enough. When running requests have taken more than was foreseen and too little is left, idle models go for that too, and no more than the growth asks for.
- A load that does not fit in free memory waits, and its requests are held as usual. Berth measures again every 2 s. State and the State page say how much the load needs and how much is free for it, and the log says it once.
- Once a load has waited `drain_after_s`, Berth unloads idle models for it, of any engine, least recently used first and those kept loaded when possible last, and no more than needed. It does so only when that gives enough memory. What comes free is kept for that load.
- **A resident model, or one with a request in flight, is never unloaded or drained for a load because free memory is short.** The load then waits until the hold ends, as it does when other programs have the memory.
- A model that is [kept loaded when possible](#keeping-a-model-loaded) comes back only when free memory has been enough for `drain_after_s`, measured every 10 s. So a number that is too low for a while delays it.
- Others may start before a load that the host has too little free memory for, as long as that is so.
- **Idle models also go when nothing waits**, because another program or an engine's cache has grown. While a model is idle, Berth measures every 5 s. Once less than `keep_free_gb` has been free for `drain_after_s` without a break, it unloads one idle model, in the same order. It waits that long again before the next one. So a short peak unloads nothing. When an unload did not raise the free memory by at least half of what the model had, something else is taking the memory: no other model goes then until there has been enough free once, and an event says so. A model that is unloaded for this comes back with its next request, and one that is kept loaded when possible also by itself, once there is room for all that it had.
- When the system does not say how much is free, the budget alone counts, and the log has a warning.
- Look at the free memory on the State page before you set it, with and without a model loaded. The number is there without the setting too. It is the system's, and on macOS Berth adds the pages of files that the system still keeps and no engine needs, such as those of an unloaded model. The pages of a loaded model never count as free. When Berth cannot see the process of an oMLX, because it runs under another account, nothing is added and the number can be too low after a model with a mapped file was unloaded ([design.md](design.md), "File pages on macOS"). Memory on a separate graphics card is not in it, so leave the setting out on such a host.

### Do not kill an engine on macOS

**Do not end an engine that has a model loaded with `kill -9` or with Force Quit.** Unload the model in Berth, or stop Berth. Users of oMLX report that the memory of a very large model stayed taken after a kill until the Mac was restarted, and that later loads hung. With engines that Berth started, all memory came back after a kill, in one try each with 2 GB and 22 GB (2026-12-31). Nothing larger was tried.

Berth therefore gives an engine 60 s to stop on macOS before it kills it. It is less when Berth itself stops ([Stopping](#stopping)), and 10 s for an engine that an earlier Berth left. After a kill it looks for up to 10 s whether the memory comes back. When more than half of it, and more than 1 GB, is still missing, the log and the State page say so, until Berth is started again. It does not look while it stops itself. Another program that took memory in those seconds looks the same. So look at the free memory first, and restart the Mac when it stays low with no model loaded. Berth counts the memory of that load as free again: only `keep_free_gb` then holds loads back.

### The GPU limit of macOS

macOS limits how much memory the GPU may use. The setting is `iogpu.wired_limit_mb`, in MiB, and `0` means that none is set. Then the system's own default applies, about three quarters of the memory. Berth reads the setting, at `berth check` and, while `berth serve` runs, each time state is asked for, so the State page follows a change without a restart. Berth never changes it.

**When `memory.budget_gb` is above the limit**, `berth check` prints a note with both numbers, and the State page shows the same. With `0` the limit is Berth's estimate from the memory of the host, and the text says so. Models may then not get all of the budget: nobody has seen yet whether the limit counts for all programs together or for each by itself.

**When the limit is above 95 % of the host's memory**, both warn too, whatever the budget is: the system may then kill an engine while a large model loads. The warning gives the highest value in MiB. When the host's memory is not known, there is no such warning.

It is only a warning. Berth loads and unloads as without it, and `berth check` does not fail because of it. To end it, do one of these:

- Lower the memory budget on the Settings page to the number that the warning gives for the GPU, when the warning is about the budget.
- Raise the limit, to at most the highest value that the warning gives: `sudo sysctl iogpu.wired_limit_mb=<MiB>`. 1 GB of the budget is about 954 MiB. The warning does not suggest this when the budget is above that value. The new limit lasts until the Mac restarts.
- When the limit is too high, lower it with the same command, to at most that value.

When the budget is above a limit that is also too high, do both as the warning says: lower the limit, and the budget to the number it gives.

On Windows and Linux, and when the setting cannot be read, there is no warning.
