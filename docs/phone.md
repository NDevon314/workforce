# Using Workforce from your phone

Workforce works in your phone's browser (Android or iPhone). On a narrow screen it switches to a phone layout with a bottom bar: **Org, Tasks, Files, Talk** (the directive box and feed) and **More** (Insights, Playbook, Import, brain mode, Setup, sign out). The business switcher stays at the top, so you can change business from the phone too.

Only this PC can open Workforce until you turn on remote access. Other devices then have to sign in with a password.

## At home, on the same Wi-Fi

1. On the PC, open **Setup → 4 · Phone and remote access**.
2. Choose a password (8 or more characters).
3. Click **Turn on remote access**, then restart Workforce. Workforce now listens on your network at port 8765. With `--app` the port is fixed at 8765 so the address doesn't change.
4. Windows asks whether to allow Workforce through the firewall: choose **Private networks** only. If you missed that prompt, click **Allow through Windows Firewall** in Setup.
5. On the phone, open the **On the same Wi-Fi** address that Setup shows (for example `http://192.168.1.20:8765`) and sign in.
6. Optional: in Chrome's menu, choose **Add to Home screen**.

## Away from home, with Tailscale

[Tailscale](https://tailscale.com/download) links your own devices into a private network, so you never have to open your router.

1. Install Tailscale on the PC and on the phone, and sign in to the same account on both.
2. Turn on remote access in Setup (the steps above). Setup then shows the PC's Tailscale address, such as `http://my-pc:8765` or `http://100.x.y.z:8765`.
3. Open that address on the phone, with Tailscale switched on, and sign in.

For https, which a full app install needs (offline shell, no browser bar), run this on the PC:

```bash
tailscale serve --bg 8765
```

Then open `https://my-pc.<your-tailnet>.ts.net` on the phone. Requests that come through `tailscale serve` still have to sign in.

## Notifications

Workforce can tell you when an agent asks you something, so you don't have to keep checking.

1. Open Workforce on the phone (or the PC) at a **secure address** (see below).
2. Tap **More → 🔔 Notify me** on a phone, or **🔔 Notify me** in the header on a computer.
3. Allow notifications when the browser asks.

You then get a notification for:

- every new question for you (in every business with real push; otherwise in the business you have open);
- an answer in [Messages](features.md#messages) that you haven't seen yet;
- alerts: a daily Claude budget reached, a directive that has gone quiet, and similar. Budget alerts always come
  through; other alerts come at most once every 2 minutes per business;
- each [briefing](features.md#briefings): what's done, what's being worked on and what's next.

When a question offers options like **A)** and **B)**, the notification has buttons for the first two. Tapping one
answers the question straight away. Tapping the notification itself opens the questions panel for that business.
Use **Send a test** under the button to check it works.

### Two levels

- **While Workforce is open** (a browser tab in the background, or the installed app): works out of the box.
- **Even when Workforce is closed on the phone**: needs the optional push package on the PC. Run this once in the
  Workforce folder, then restart Workforce and tap **Notify me** again on the phone:

  ```bash
  pip install -e .[push]
  ```

  Without it, everything still works at the first level. The More panel says which level you have.

### It needs a secure address

Browsers only allow notifications on `https://` addresses, or on `http://localhost` on the PC itself. The plain
`http://192.168.x.x:8765` Wi-Fi address and `http://my-pc:8765` Tailscale address **can't** show notifications. The
button tells you so instead of failing quietly. On the phone, use Tailscale's https address:

```bash
tailscale serve --bg 8765
```

Then open `https://my-pc.<your-tailnet>.ts.net` on the phone and turn notifications on there.

- **iPhone and iPad:** add Workforce to the Home Screen first (Share → **Add to Home Screen**), open it from that icon,
  then tap **Notify me**. Safari doesn't allow notifications in an ordinary tab. iPhones show no answer buttons; tap
  the notification to answer.
- **Android (Chrome):** works in a tab or as an installed app.

### Privacy

- The notification key pair is made once and kept on the PC in `~/.workforce/push_vapid.pem`, readable only by you.
  The phones that turned notifications on are listed in `~/.workforce/push_devices.json`. Neither is ever in the
  Workforce folder or the logs.
- Push messages are encrypted for your phone before they leave the PC; the browser's push service (Google, Apple or
  Mozilla) only passes them on.
- A phone that signs out, or **Sign out all devices** in Setup, stops getting notifications.
- To turn them off on one device, tap **🔔** again.

## Security

See also [Security](security.md).


- **Never port-forward Workforce on your router.** Workers can run commands on this PC. Use Tailscale to reach it from outside.
- A password is always required for other devices. It is stored only as a salted PBKDF2 hash in `~/.workforce/auth.json`. After 5 wrong passwords in 5 minutes, sign-in is blocked for a while.
- Sign-ins last 30 days. If you lose a phone, click **Sign out all devices** in Setup. Changing the password does the same.
- To turn phone access off, use the toggle in Setup and restart.
