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

## Security

See also [Security](security.md).


- **Never port-forward Workforce on your router.** Workers can run commands on this PC. Use Tailscale to reach it from outside.
- A password is always required for other devices. It is stored only as a salted PBKDF2 hash in `~/.workforce/auth.json`. After 5 wrong passwords in 5 minutes, sign-in is blocked for a while.
- Sign-ins last 30 days. If you lose a phone, click **Sign out all devices** in Setup. Changing the password does the same.
- To turn phone access off, use the toggle in Setup and restart.
