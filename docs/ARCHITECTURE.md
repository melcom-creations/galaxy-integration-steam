# How the Plugin Works

This page is for anyone who wants to change the plugin or find out why it does something. For using it, see the [README](../README.md).

[Overview](#overview) | [Signing in](#signing-in) | [Staying connected](#staying-connected) | [Library](#library) | [Achievements](#achievements) | [Files](#files) | [Design decisions](#design-decisions) | [Testing and building](#testing-and-building)

## Overview

Galaxy starts the plugin as a separate program in its own 64-bit Python 3.13, and they exchange JSON messages. The plugin talks to Steam's servers directly, the way the Steam client does. It doesn't need the Steam client for that. The client is only used to launch, install and uninstall games.

```mermaid
flowchart LR
    galaxy["GOG Galaxy"]
    subgraph plugin["Plugin"]
        entry["plugin.py"]
        backend["backend_steam_network.py"]
        session["steam_network<br/>connection, protocol, caches"]
        local["client.py<br/>installed games"]
        status["status.py<br/>messages for the user"]
    end
    steam["Steam's servers"]
    pc["Steam client<br/>registry and library folders"]
    windows["Windows notifications<br/>and status.txt"]

    galaxy <-->|JSON messages| entry
    entry --> backend
    entry --> local
    backend --> session
    backend --> status
    session <-->|WebSocket, protobuf| steam
    local --> pc
    status --> windows
```

The connection to Steam has three layers:

1. `websocket_client.py` connects, signs in and reconnects.
2. `protocol_client.py` turns Steam's answers into plain data and puts them into the caches.
3. `protocol/protobuf_client.py` packs and unpacks the messages, and limits how many achievement requests run at once.

The caches (`games_cache.py`, `stats_cache.py`, `times_cache.py`, `friends_cache.py`) are where the two sides meet: the connection fills them, and the backend waits for them to be ready and answers Galaxy from them.

## Signing in

Steam ends every login the same way: it hands out a *refresh token*, and the plugin logs in with that. The token is saved and used at each start. When Steam refuses it, Galaxy shows the sign-in window again.

```mermaid
sequenceDiagram
    actor User
    participant Galaxy
    participant Plugin
    participant Steam

    Galaxy->>Plugin: authenticate
    alt saved login
        Plugin->>Plugin: unlock the token (DPAPI or Keychain)
    else QR code
        Plugin->>Galaxy: show the sign-in page
        User->>Plugin: "Sign in with a QR code"
        Plugin->>Steam: begin a QR session
        Steam-->>Plugin: address to show as a code
        Plugin->>User: page with the code, on 127.0.0.1
        User->>Steam: scan and approve in the Steam app
        loop every few seconds
            Plugin->>Steam: approved yet?
        end
        Steam-->>Plugin: refresh token
    else password
        Plugin->>Galaxy: show the sign-in page
        User->>Plugin: account name and password
        Plugin->>Steam: ask for a one-time RSA key
        Plugin->>Steam: encrypted password
        User->>Plugin: Steam Guard code or approval
        Steam-->>Plugin: refresh token
    end
    Plugin->>Steam: log in with the token
    Steam-->>Plugin: licenses and friends
    Plugin-->>Galaxy: signed in
```

After a new sign-in, the window shows a summary before Galaxy is told. It moves on by itself.

The QR code page is a tiny web server that only this computer can reach. Its address contains a random part, and it never serves a password or token.

## Staying connected

```mermaid
stateDiagram-v2
    [*] --> Connecting
    Connecting --> SigningIn: connected
    SigningIn --> SignedIn: accepted
    SignedIn --> Connecting: connection dropped
    Connecting --> Waiting: failed
    SigningIn --> Waiting: server had a problem
    Waiting --> Connecting: try again
    SigningIn --> SignInNeeded: saved login refused
    SignedIn --> SignInNeeded: login ended by Steam
    SignInNeeded --> Connecting: user signs in again
```

* **A single drop** reconnects at once, logs in with the token and repeats the imports that were cut off. The user isn't told.
* **Offline:** it tries about every 20 seconds, for as long as it takes.
* **Steam has a problem:** the wait doubles each time, from 20 seconds up to 5 minutes, and another server is used. A server that failed is avoided for 5 minutes, unless all of them failed.
* **An idle sign-in page:** Steam closes connections that aren't logged in after about a minute. That is normal and doesn't count as a failure.

Waits vary by up to 20% so that not everybody returns at the same moment.

## Library

Steam doesn't send a list of games. It sends *licenses*. Each belongs to a *package*, and a package contains *apps*, which can be games, but also demos, DLCs, soundtracks or tools.

```mermaid
flowchart TD
    licenses["Licenses from Steam"] --> expired{"Expired?"}
    expired -->|yes| dropped["Dropped"]
    expired -->|no| known{"Package unchanged<br/>since last time?"}
    known -->|yes| cache["Use the saved details"]
    known -->|no| details["Request package,<br/>then its new apps"]
    details --> cache
    cache --> shared{"Borrowed through<br/>Family Sharing?"}
    shared -->|yes| family["Steam Family Sharing<br/>subscription"]
    shared -->|no| type{"Type of app"}
    type -->|game| owned["Owned games"]
    type -->|DLC| parent["Linked to its main game"]
    type -->|demo or playtest| demos{"import_demos?"}
    demos -->|yes| owned
    demos -->|no| ignored["Ignored and counted"]
    type -->|tool, soundtrack,<br/>video, other| ignored
```

* Everything is requested again every 30 days, because titles can change without notice.
* Steam won't describe some items. They are skipped, so they don't hold up the rest.
* An import waits up to 90 seconds for the details, then continues with the games known so far. Later ones are added when they arrive.
* Steam calls a playtest `beta`.

## Achievements

Fetching achievements for a large library is slow, so the plugin first asks for the play times. It then only requests games that were played since their last check, or whose check is 7 to 13 days old. The day depends on the app ID, so they don't all come due at once.

```mermaid
sequenceDiagram
    participant Galaxy
    participant Plugin
    participant Steam

    Galaxy->>Plugin: import achievements of all games
    Plugin->>Steam: play times
    Steam-->>Plugin: last played, minutes played
    Plugin->>Plugin: pick the games that may have changed
    par up to 8 games at once, last played first
        Plugin->>Steam: unlocked achievements
        Plugin->>Steam: names of all achievements
        Steam-->>Plugin: both answers
        Plugin-->>Galaxy: achievements of this game
    end
    Plugin-->>Galaxy: finished
```

Steam sometimes doesn't answer. A game is tried three times, waiting 10, 20 and 30 seconds. After that, its earlier achievements stay and the next sync tries again.

## Files

| File in `src` | Purpose |
| --- | --- |
| `plugin.py` | What Galaxy calls. Starts everything. |
| `backend_steam_network.py` | Sign-in steps, library, achievements, play times, collections and friends |
| `backend_interface.py` | Tells Galaxy which features the backend has |
| `client.py` | Installed games, their state and size |
| `registry_monitor.py`, `uri_scheme_handler.py` | Notice when a game is installed or started; check for `steam://` links |
| `http_client.py` | The one small web request that isn't on the Steam connection |
| `settings.py` | `settings.ini` |
| `status.py`, `windows_notification.py` | Wording of all messages; showing them |

| File in `src/modules/steam_network` | Purpose |
| --- | --- |
| `websocket_client.py`, `websocket_list.py` | Connecting, signing in, reconnecting; choosing a server |
| `protocol_client.py`, `protocol/` | Steam's messages. `protocol/messages` is generated code. |
| `appinfo.py` | Reads the few needed fields of Steam's app descriptions |
| `games_cache.py`, `stats_cache.py`, `times_cache.py`, `friends_cache.py` | Library, achievements, play times, friends |
| `user_info_cache.py`, `secure_credential_storage.py` | The login, and its protection with DPAPI or the macOS Keychain |
| `authentication_cache.py`, `steam_auth_polling_data.py`, `steam_public_key.py` | Data needed during a password sign-in |
| `local_machine_cache.py`, `machine_id.py` | The ID this computer reports to Steam |
| `presence.py` | What friends are playing |
| `qr_code.py`, `qr_login/`, `custom_login/` | Drawing QR codes; the sign-in pages |
| `title_overrides.py`, `w3_hack.py` | Games that need a different title or ID to be recognised by Galaxy |

The other folders in `src/modules` are bundled libraries: Galaxy's plugin SDK, `protobuf`, `websockets`, `vdf` and `certifi`. The SDK's `jsonrpc.py` was changed so that the log holds no personal data. Repeat that change if you replace the SDK.

## Design decisions

* **Why not "Sign in through Steam" in the browser?** That page only tells who you are and gives no access to your library. Valve restricts the kind that does. A QR code is the closest thing: no password is entered on the computer.
* **Why Python?** Galaxy runs plugins in Python. A faster language wouldn't help, because the time went into waiting for Steam and into repeated work, not into computing.
* **Why so few libraries?** Each one is a bigger download and something to keep up to date. HTTP, RSA, QR codes, DPAPI and notifications are small enough to do with Python and Windows alone.
* **Why no separate settings window?** Galaxy offers none to plugins. The tickbox on the sign-in page covers the one choice that matters before the first import.
* **How does one package work on Windows and macOS?** The plugin itself is plain Python. Of the libraries, only `protobuf` and `websockets` contain compiled files, for Windows. Both fall back to plain Python elsewhere, which is slower but does the same. What differs between the systems is in `client.py`, `registry_monitor.py`, `uri_scheme_handler.py` and `secure_credential_storage.py`.
* **Undocumented parts:** Valve doesn't document the protocol, so Steam can change it at any time. When something stops working for everyone at once, look there first.

## Testing and building

You need Python 3.13. There is nothing to install.

```text
python -S -m unittest discover -t . -s tests
python build.py
```

`-S` keeps other installed libraries out of the way, so the tests use the bundled ones. `tests/fake_steam.py` is a small Steam server that speaks the real protocol, so sign-in, dropped connections and imports are tested without an account. Some tests need Windows or macOS and are skipped elsewhere. GitHub runs them on Windows for every push and pull request. To run them on macOS too, start the workflow by hand on the Actions page. GitHub has few Macs, so this can take several attempts.

To release a new version:

1. Change the version in `src/manifest.json` and describe it in `CHANGELOG.md`.
2. Run the tests, then `python build.py`. The ZIP archive is written to `build`, named and laid out the way the Plugin Updater expects.
3. Try it in Galaxy: start it, sign in, and switch Wi-Fi off for a minute.

The Plugin Updater can insert code for the Steam Achievement Notifier into `plugin.py`. It looks for certain lines there and calls `is_windows()`. A test checks that they still exist.

Keep names, IDs and login data out of the log, because users are asked to share it.
