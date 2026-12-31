# Steam Integration Plugin for GOG Galaxy 2.1+ (64-bit)

This plugin imports your Steam library into GOG Galaxy 2.1+ 64-bit. Based on the original community integration, it has been updated for the current GOG Galaxy client and Python 3.13, with improved support for large libraries.

> **☕ Optional support**
>
> This integration is free and will remain free. If you'd like to support my work, you're welcome to [☕ buy me a coffee through PayPal](https://paypal.me/melcom2630). Support is entirely optional and always appreciated.

The steps below are for Windows. Dependencies are bundled; no separate Python installation is needed.

[Installation](#-installation) | [First Start](#-first-start-and-initial-sync) | [Settings](#️-settings) | [Notifications](#-notifications-and-status-file) | [Privacy](#-privacy-and-stored-data) | [Troubleshooting](#️-troubleshooting) | [Support](#-support--feedback)

## ✨ Features

**Library**

* Imports your owned Steam games, with DLCs linked to their main games
* Lists games borrowed through Steam Family Sharing as a separate subscription
* Adds new purchases while Galaxy is running
* Can import demos and playtests too
* Syncs your Steam collections as tags, and hidden games

**Playing**

* Detects installed games and their size
* Launches, installs and uninstalls games through Steam
* Syncs achievements, including those of DLCs, and game time

**Friends**

* Shows your Steam friends, their nicknames and what they are playing

**Signing in**

* Lets you sign in with a QR code and the Steam app instead of a password
* Protects your saved Steam login with Windows' own encryption, or the Keychain on macOS
* Logs in again by itself after a lost connection
* Tells you what it is doing through Windows notifications and a plain status file

> [!NOTE]
> The same package also contains everything for macOS, see [macOS](#-macos). It has not been tried in GOG Galaxy on a Mac yet, because I do not have access to one. If you use macOS and would like to help test the integration, feel free to contact me.

## 📦 Installation

### 🔄 Automatic Installation with Plugin Updater (Recommended)

Use the [melcom GOG Galaxy Plugin Updater](https://github.com/melcom-creations/galaxy-integrations-64bit/tree/main/tools/melcom-galaxy_plugin_updater) to install or update the integration.

1. Download and extract the Plugin Updater.
2. Double-click `update-plugins.bat`.
3. Select your preferred language and follow the displayed instructions.

When installing the Steam integration, the updater can also offer optional automatic startup support for [Steam Achievement Notifier](https://github.com/SteamAchievementNotifier/SteamAchievementNotifier).

### 📂 Manual Installation

1. Close GOG Galaxy completely, including the system tray application.
2. Download the [latest release package](https://github.com/melcom-creations/galaxy-integration-steam/releases/latest).
3. Extract the plugin folder from the ZIP archive into:

   ```text
   %localappdata%\GOG.com\Galaxy\plugins\installed\
   ```

Place `manifest.json` directly inside this folder, without an extra nested plugin folder:

```text
%localappdata%\GOG.com\Galaxy\plugins\installed\steam_ca27391f-2675-49b1-92c0-896d43afa4f8\
```

> [!IMPORTANT]
> Do not place backup copies of this plugin inside the `plugins\installed` directory. GOG Galaxy scans every folder inside this directory during startup, so duplicate plugin folders can cause GUID conflicts or load an outdated version.

### 🍎 macOS

There is nothing to build or install besides the release package.

1. Quit GOG Galaxy and download the [latest release package](https://github.com/melcom-creations/galaxy-integration-steam/releases/latest).
2. Extract the plugin folder from the ZIP archive into:

   ```text
   ~/Library/Application Support/GOG.com/Galaxy/plugins/installed/
   ```

Don't reinstall the integration through Galaxy's own window, because that downloads an older version.

Some things differ from Windows: your login is kept in the Keychain, there are no notifications, and `settings.ini` and `status.txt` are in `~/Library/Application Support/GOG.com/Galaxy/Configuration/plugins/steam/`.

**Next step:** Continue with [First Start and Initial Sync](#-first-start-and-initial-sync).

### Updating

Use the Plugin Updater, or follow the manual steps with the new release package. Your settings and saved login are stored elsewhere, so they are kept. Only when you update from 2.1.12 or earlier do you have to sign in to Steam once more.

### Uninstalling

1. In Galaxy, open **Settings -> Integrations** and disconnect Steam.
2. Close Galaxy completely and delete the plugin's `steam_...` folder.
3. Optional: remove what else it left behind, as listed under [Privacy and Stored Data](#-privacy-and-stored-data), and remove the device in Steam's account settings.

## 🚀 First Start and Initial Sync

1. Start GOG Galaxy. Steam itself doesn't have to be running.
2. Connect the Steam integration through **Settings -> Integrations** if necessary, and [sign in](#signing-in).
3. Wait until the synchronization has finished. If your games don't appear, open the account menu in the top-right corner and select **Sync integrations**.

Achievements and play times arrive game by game in the background, most recently played games first. The first synchronization takes longest: later ones only ask Steam about games you have played since. A game that Steam doesn't answer for is tried three times, and again at the next synchronization.

### Signing in

**With a QR code**

1. Choose **Sign in with a QR code** in the Steam sign-in window. The code opens in your web browser. **Show the code here** shows it in Galaxy's window instead.
2. Open the Steam app on your phone, tap the Steam Guard shield and scan the code.
3. Approve the sign-in. It is listed as "(GOG Galaxy)" with your computer's name.

The page comes from the plugin itself and can only be opened on your computer.

**With your password**

Enter your Steam account name and password. Steam Guard then asks for a code from the app or an email, or for your approval in the app.

**Afterwards**

A summary shows how many games were found and what is ignored. It closes by itself after 10 seconds. Let it, because closing the window yourself may cancel the sign-in.

Galaxy signs in by itself from then on. You can end the plugin's access at any time by removing the device in Steam's account settings.

## ⚙️ Settings

Galaxy has no settings page for plugins, so the settings are in a text file. The plugin creates it when it first starts:

```text
%LOCALAPPDATA%\GOG.com\Galaxy\Configuration\plugins\steam\settings.ini
```

Paste that line into File Explorer's address bar to open the file. Save your changes and restart Galaxy.

| Setting | Default | What it does |
| --- | --- | --- |
| `import_demos` | `no` | Imports demos and playtests too. You can also tick **Also import demos and playtests** on the first page when you sign in to Steam. |
| `notifications` | `yes` | Shows Windows notifications. |

### Why Steam Shows a Higher Number

Tools, soundtracks and videos are never imported, and demos and playtests only if you choose so. The start-up notification and `status.txt` tell how many items of each type were ignored. The plugin log also lists the app IDs of all but the tools, soundtracks and videos.

## 🔔 Notifications and Status File

Galaxy doesn't let plugins show messages in its main window, so this plugin uses Windows notifications. They tell you when:

* you are signed in and your library is imported, each time Galaxy starts
* games were added or removed
* the connection to Steam is lost and restored (interruptions that end at once are not mentioned)
* you have to sign in to Steam again

Windows' own Do Not Disturb applies too. The messages then wait in the notification centre.

`status.txt`, next to `settings.ini`, lists the same messages and a few more, also when notifications are off:

```text
2026-12-28
17:13:11 Steam plugin 2.2.0-64bit started
17:13:13 Saved login unlocked with Windows DPAPI
17:13:14 Signed in to Steam with your saved login.
17:13:14 Imported 412 of 470 items. Ignored 9 demos, 1 playtest, 18 soundtracks, 2 videos, 20 tools and 8 others.
17:13:16 Achievements up to date for 412 games
17:15:57 Steam connection lost. Retrying about every 20 seconds.
17:19:21 Steam connection restored after 3 minutes.
```

## 🔒 Privacy and Stored Data

The plugin itself only connects to Steam: to `api.steampowered.com` for a list of Steam's connection servers, and then to one of those servers. There is no tracking. Galaxy receives what you import and handles it under GOG's own privacy policy.

* **Your password** is encrypted with a one-time key from Steam, used once and never saved.
* **Your login** is a token from Steam. Windows encrypts it with DPAPI, so other Windows users, or someone who copies the file to another computer, can't read it. Programs that you run yourself still could. On macOS it is kept in your Keychain, under "GOG Galaxy Steam plugin".
* **Steam learns** your computer's name, which it shows in your list of devices, and a scrambled ID that tells this computer apart from others.

| What | Where |
| --- | --- |
| Settings and status file | `%LOCALAPPDATA%\GOG.com\Galaxy\Configuration\plugins\steam\` |
| Library and achievement cache | Galaxy's database in `%ProgramData%\GOG.com\Galaxy\storage\plugins\` |
| Log | `%ProgramData%\GOG.com\Galaxy\logs\` |
| Name shown on notifications | Registry: `HKEY_CURRENT_USER\Software\Classes\AppUserModelId\melcom.GalaxySteamPlugin` |

## ⚠️ Known Limitations

### 🏆 Achievement Metadata Depends on GOG Galaxy Servers

The Steam integration can import and sync unlocked achievements, but achievement metadata such as names, descriptions, icons, and total counts is provided by GOG Galaxy backend services.

If GOG has not yet updated this metadata for newer DLCs or game updates, achievements may not immediately appear correctly in the Galaxy interface even when the plugin import has completed successfully.

No plugin action is usually required. The display updates after GOG refreshes the achievement metadata on its servers.

### 🖼️ Galaxy's Own Windows

The question "Disconnect {{platformName}}" is a mistake in Galaxy, which forgets to fill in the name. Disconnecting works anyway.

## 🛠️ Troubleshooting

First look at `status.txt`, which says in plain English what the plugin did last (see [Notifications and Status File](#-notifications-and-status-file)).

| Problem | What to do |
| --- | --- |
| No notifications | Check that Do Not Disturb is off, and look for "Steam in GOG Galaxy" in **Windows Settings -> System -> Notifications**. If the settings there are locked, a policy blocks notifications for all apps. Privacy tools often set one. |
| "Can't reach Steam" or "Steam connection lost" | Check your internet connection. The plugin keeps trying and reconnects by itself. |
| "Steam no longer accepts your saved login" | Connect Steam again in Galaxy's settings. This happens after you remove the device in Steam's account settings, for example. |
| Fewer games than in Steam | See [Why Steam Shows a Higher Number](#why-steam-shows-a-higher-number). |
| An installed demo is missing | Steam may have withdrawn it. The plugin only imports what your account still has a license for. |
| An achievement is missing | Play times and achievements are compared at each sync. Select **Sync integrations** after playing. For new DLCs, see [Known Limitations](#️-known-limitations). |

If that doesn't help, restart Galaxy and Steam and synchronize once. If the problem remains, collect a fresh log. A database reset is not required for this.

### 🧪 Create a Fresh Diagnostic Log

1. Close GOG Galaxy completely, including the system tray application.
2. Open `%ProgramData%\GOG.com\Galaxy\logs\`. Move the existing `plugin-steam-ca27391f-2675-49b1-92c0-896d43afa4f8.log` to a backup folder outside this directory, if present. Leave other logs in place.
3. Start Galaxy, reproduce the problem once, then close Galaxy completely to finish writing the log.
4. Check the log for anything you don't want to share. It should not contain names or your login, but it does contain some app IDs.
5. Send the newly created plugin log, not the entire folder. Include the plugin and Galaxy versions, your steps, the expected and actual result, and whether the problem can be reproduced.

See [Support & Feedback](#-support--feedback) for contact options.

### 🔄 Reset Plugin Storage (Last Resort)

Use this only if restarting and synchronizing do not help, or when requested for troubleshooting. Cached library data and local playtime may be lost; signing in again may be required. Keep the backup.

1. Close GOG Galaxy completely, including the system tray application.
2. Open `%ProgramData%\GOG.com\Galaxy\storage\plugins\`.
3. Find the active `steam_...-storage.db` file for your Galaxy account. If unsure which file is correct, stop. Leave other integrations' databases unchanged.
4. Append `.old` to its name. If that backup already exists, use an unused suffix; never overwrite it.
5. Start Galaxy, reconnect if necessary, and select **Sync integrations** once. Wait until it finishes.

To undo: close Galaxy, rename the new database to an unused backup name, then restore the saved database's original name. Never restore it while Galaxy is running.

## 💻 Development

[How the plugin works](https://github.com/melcom-creations/galaxy-integration-steam/blob/main/docs/ARCHITECTURE.md) explains the code with diagrams, and how to test and build it.

## 🙏 Credits

**Original Community Integration**  
Friends of Galaxy  
[Friends of Galaxy Steam integration](https://github.com/FriendsOfGalaxy/galaxy-integration-steam)

**Authorization Flow Contributions**  
ABaumher  
[ABaumher on GitHub](https://github.com/ABaumher)

**64-bit Port, Maintenance and Improvements**  
melcom

**Connection, Synchronization and QR Code Sign-in**  
[MisterZeus](https://github.com/MisterZeus)

**macOS Support**  
[mxshooter](https://github.com/mxshooter)

## 📚 References

This integration is based on and inspired by several open-source projects and community resources.

* [SteamKit](https://github.com/SteamRE/SteamKit)
* [ValuePython/steam](https://github.com/ValuePython/steam)
* [prncc/steam-scraper](https://github.com/prncc/steam-scraper)
* [rhaarm/steam-scraper](https://github.com/rhaarm/steam-scraper)
* [mulhod/steam_reviews](https://github.com/mulhod/steam_reviews)
* [summersb92/aeolipile](https://github.com/summersb92/aeolipile)
* [rcpoison/steam-scraper](https://github.com/rcpoison/steam-scraper)
* [chmccc/steam-scraper](https://github.com/chmccc/steam-scraper)

## ❤️ Special Thanks

I want to take a moment to thank the people who kept me going during this intense development phase:

* A huge thank you to my friend [**Hustlefan**](https://www.gog.com/u/Hustlefan). Over the past few days, you've been much more than just moral support. You gave me the encouragement I needed, patiently put up with all my Discord spam, and helped beta test the plugins. I'm really happy that you're pleased with the results. Thanks so much for all your support, my friend.

* And a big thank you to my girlfriend [**Florence H.** (fl0H0815)](https://www.gog.com/u/Florence_Heart). While she was enjoying the good life at her parents' place - complete with air conditioning and a huge swimming pool - she kept my spirits up by sending me photos of herself, her friends, her parents, and even her parents' dog. She reminded me that there's a wonderful world outside of a code editor every now and then... 🙈

  *Now that's what I call real support.* ❤️

* A special thank you to GOG community member [**nickpeyon**](https://www.gog.com/u/nickpeyon), with whom I had extensive email conversations. Your massive Steam game collection helped inspire the direction for several of the large-library improvements in this project.

Thank you all for having my back!

## 🤝 Support & Feedback

**GitHub Issues are intentionally disabled.** Health-related limitations prevent me from reliably managing separate issue trackers across all of my plugin repositories.

Before contacting me, follow [Troubleshooting](#-troubleshooting) and prepare a fresh Steam plugin log with a detailed description.

* **GOG:** Send me a message or add me as a friend through my [GOG profile](https://www.gog.com/u/melcom).
* **Email:** `melcom @ gmx.net`
* **Discord:** `.melcom` - the leading dot is part of the username. You can send me a message or add me as a friend.

Logs can be attached directly or shared through Dropbox or OneDrive. Response times may vary depending on my health and available development time. Thank you for your understanding.
