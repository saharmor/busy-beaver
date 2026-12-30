# Setting up Busy Beaver

The whole setup, step by step. [What you need](../README.md#what-you-need) and what the device does are in the README.

## Desktop beaver

On a Mac with Apple's command line tools (`xcode-select --install`), start at step 2 and use `./run.sh desktop`
in place of `./run.sh`.
If the service is already running, use `./run.sh window`. Install the hooks in step 3. With them, a question
is answered from the card without pasting or Accessibility access (not with `--no-answers`).
Click the pill to see chats and choose Talk, Chime (default) or Silent for this window.
Right-click the beaver to hide it for 1 or 3 hours. Until it returns it shows no cards and makes no sound.
To bring it back sooner, restart it with the command you started it with.

Click a card or row to open the Claude Code extension tab in Cursor or VS Code, the Codex app thread or the
Devin page. For Claude Code or Codex CLI in Terminal or iTerm2, macOS asks for permission the first time
to select the exact tab. Ghostty, Warp and editor terminals only bring the app to the front.

## 1. Flash the firmware

Connect the device by USB. Replace `/dev/cu.usbmodemXXXX` with its port from `ls /dev/cu.usbmodem*`.
Start at the repository root.

```sh
cd firmware
pio run
pio run -t upload --upload-port /dev/cu.usbmodemXXXX
```

If upload fails, see the [reset instructions](../firmware/README.md).

## 2. Run the service on your Mac

Return to the repository root for all remaining shell commands.

```sh
python3 -m venv backend/.venv
source backend/.venv/bin/activate
pip install -r backend/requirements.txt
./run.sh
```

The service creates `backend/.env` with a random `BEAVER_SECRET` only if the file is missing.
Stop with Ctrl-C. For a new file, append the remaining settings once.

```sh
grep -v '^BEAVER_SECRET=' backend/.env.example >> backend/.env
```

For an existing file, add only missing settings. Use at least 16 random characters for `BEAVER_SECRET`.
Keep settings in `backend/.env`, which Git ignores. Restart after changes.
Set `OPENAI_API_KEY` for voice input, suggested replies and DevinDash.

By default, only your Mac can reach the service. Start it on your network for the device.

```sh
HOST=0.0.0.0 ./run.sh
```

Leave it running on port 8788 (`WATCH_PORT`). Discovery uses UDP 8789.
`./run.sh open` opens Watcher and the device simulator in your browser.
`./run.sh --demo` starts a local demo with two simulated Devin sessions.

## 3. Connect your agents

The service finds recent local Claude Code and Codex sessions.

**Claude Code.** Install user-level hooks for all projects.

```sh
python3 scripts/install_claude_hooks.py
```

The device can then answer permission requests and questions: Claude Code waits about 35 seconds for your tap
on a permission request and up to 75 seconds when a turn ends with a question, then shows its own dialog.
While you are using the Mac (keyboard or mouse in the last 30 seconds), a permission card stays 10 seconds.
Add `--no-approvals` or `--no-answers` to leave either out. `BEAVER_APPROVALS=false` turns approvals off in the service.
See [Security](#7-security) for network access. Start or resume a session to load the hooks.

**Codex.** Run the first command for turn notifications and the second for replies.

```sh
python3 scripts/install_codex_notify.py
python3 scripts/install_codex_hooks.py
```

**omp.** Install the extension for every project, or add `--project ~/code/app` for only that one. With `--project`,
keep the new file out of git, since it holds a path on your Mac: ignore the folder `.omp/extensions/`. omp does not load
a file that git ignores by its own name.

```sh
python3 scripts/install_omp_extension.py
```

The device shows when an [omp](https://github.com/can1357/oh-my-pi) chat works, finishes, fails, asks a question or waits
for a tool approval. Answer in omp itself. Plan reviews, headless runs and subagents are not shown. Start a new omp chat
to load it. `./run.sh e2e-omp` checks it against your omp version.

All four installers support `--dry-run` and `--remove`.

**Desktop replies.** For automatic delivery to Claude Code in Cursor or the Codex app, install Xcode's
command line tools. Grant the app running the service access in System Settings > Privacy & Security >
Accessibility. If delivery fails, check the chat before pasting the copied reply.

**Devin.** Set `DEVIN_API_KEY` and `DEVIN_ORG_ID` to follow active sessions in your organization.
The board skips the configured DevinDash bot and its cart sessions.
Replies from the device can resume paid work. `ALLOW_DEVIN_ANSWERS=false` makes Devin read-only.

## 4. Put the device on Wi-Fi

Open the USB console.

```sh
pio device monitor --port /dev/cu.usbmodemXXXX --baud 115200 --eol LF
```

Enter your network details and the value after `BEAVER_SECRET=` in `backend/.env`, one command per line.

```text
wifi add "NETWORK NAME" "WIFI PASSWORD"
secret YOUR_BEAVER_SECRET
show
```

`show` reports the network count and whether the secret is set. The device finds your Mac automatically.

For hidden password entry, close the monitor and run `/usr/bin/python3 scripts/beaver_wifi_add.py`
instead of `wifi add`. Add `--port /dev/cu.usbmodemXXXX` if needed. Reopen the monitor for `secret` and `show`.

## 5. DevinDash (optional)

DevinDash reorders DoorDash meals. It is off by default, and the beaver shows no food page, Lunch row or DevinDash
tile until you set `DEVINDASH=live`. `DEVINDASH=replay` simulates orders without Devin or DoorDash.

Connect DoorDash to your DevinDash bot. Tell it never to check out without explicit confirmation,
even during dry runs. Set the Devin credentials from step 3 and `DEVIN_BOT_SESSION_ID`.
Live mode can spend one Devin message refreshing past orders on connection.

**Real orders require both `DEVINDASH=live` and `DEVINDASH_REAL_ORDERS=true`.** Live mode alone is a dry run.
`MAX_ORDER_TOTAL` caps the total the bot reports before checkout. The default is $40.

Pick a past order. Check the items, location and total. Only matching carts offer **Order**.
Hold **Order** for 1.5 seconds. Tap anywhere during the 3-second countdown to undo.
Someone with your secret can bypass these touch controls. The browser simulator cannot confirm real orders.

## 6. Away from home (optional)

Tailscale Funnel lets the device reach your Mac from other networks. Anyone can reach the public HTTPS
address. The microphone is off over Funnel.

1. Install Tailscale on your Mac and sign in.
2. Run `./run.sh away on`. If prompted, follow the link, click **Enable** and repeat the command.
3. Restart the service. Connect the device to home Wi-Fi once to learn the address, or enter `remote NAME` over USB.

The service keeps your Mac awake only on external power.
`./run.sh away status` shows what's public. To stop sharing, run `./run.sh away off` and restart.

## 7. Security

**Network.** Only the device socket (`/ws`) is reachable over Wi-Fi or Funnel. It requires `BEAVER_SECRET`.
Watcher, the simulator, hooks and speech files stay on your Mac.
Use trusted Wi-Fi. Local device messages are signed but unencrypted. Others can read agent questions and commands.

**Permissions.** The device can approve a permission request on your Mac and on your Wi-Fi, with a tap and only
when the whole request fits on its screen. Set `BEAVER_APPROVALS=false` to keep approvals on the Mac.
In away mode approvals stay off unless you also set `BEAVER_APPROVALS_LAN=true`.
Voice tasks beyond your Mac need `BEAVER_TASKS_LAN=true`.

**USB.** Connect only to trusted computers. They can change settings without a password, read storage or replace firmware.

**Lost device.** The device stores Wi-Fi passwords and the secret unencrypted. Replace `BEAVER_SECRET` in
`backend/.env` and restart the service. Run `./run.sh away off` and change every saved Wi-Fi password.
Set the new secret on the replacement over USB.

**OpenAI.** With `OPENAI_API_KEY` set, OpenAI transcribes recordings and uses your words and a pending
question to distinguish replies from food requests. Voice tasks send repo aliases. Live DevinDash sends
bot replies for summaries.

Suggestions and turn triage send the session title and up to the last 600 characters of the agent's message.
The service removes recognized keys and tokens from agent text and skips read-only Devin chats.
Set `BEAVER_SUGGEST=false` to disable both features.

**Anthropic.** The service sends Claude Code's access token from Keychain or its credentials file to
Anthropic's usage endpoint. It never changes or renews the login.

**Files.** Programs running as you can read `backend/.env`. Keep `run/` and service output private.
Logs can include transcripts and announcements.

## 8. Troubleshooting

| Screen | What to do |
| --- | --- |
| **Set up Wi-Fi** | Add a network in step 4. |
| **Joining Wi-Fi** | Wait while the device tries saved networks. |
| **Can't join Wi-Fi** | Check range and 2.4 GHz support. Run `wifi list` over USB, then repeat `wifi add` with the correct password. |
| **Set the secret** | Repeat the USB secret command in step 4. |
| **Can't reach your Mac** | Wake the Mac. Check that `HOST=0.0.0.0 ./run.sh` is running and both devices can communicate on the same network. Allow incoming Python connections if prompted. To set the address manually, enter `backend MAC_LAN_IP:8788` over USB. |

For `Voice in: off`, check `OPENAI_API_KEY`. See `run/devindash.log` for DevinDash errors.

`./run.sh test` runs backend tests.

## Make it yours

**Voice tasks** are off by default. Copy `targets.example.json` to `targets.json`, list your local repos and set
`BEAVER_TASKS=true`. For device access, see [Security](#7-security).
Tap **New task**. Hold the Claude Code, Codex or Devin button while speaking.
Review the card. Tap **Start** on the device (3 seconds to undo) or use **Hold to start** in Watcher.

Paid Devin tasks require `ALLOW_DISPATCH=true` and the repo's `github` entry.
Limits are 2 ACUs per task and 3 tasks per day.

To add an agent, see [watch_sources.py](../backend/watch_sources.py) and [watch_serve.py](../backend/watch_serve.py).
See [device.json](../protocol/device.json) for the protocol and [firmware/src](../firmware/src) for the device code.
