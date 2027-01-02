# Use Workforce on your phone

Keep Workforce running on your computer. In **Simple** view, use the bottom bar to open **Inbox**, **Tasks** or **Messages**. **More** has **Updates**, **Reports** and **Outputs**. Tap **Updates** to send a request.

## At home, on the same Wi-Fi

1. On the computer, open **⚙ Settings → Phone and remote access**.
2. Save a strong, unique password. Select **Turn on remote access**, then close and reopen Workforce.
3. If Windows asks for firewall access, allow private networks only.
4. Connect the phone to the same trusted network. Open the **On the same Wi-Fi** address shown in Settings and sign in.

An address starting with HTTP sends traffic without encryption. For a secure connection, use the HTTPS option below.

## Away from home, with Tailscale

Install [Tailscale](https://tailscale.com/download) on both devices and sign in to the same account. Enable remote access as above. With Tailscale connected, open the Tailscale address in Settings on your phone.

For HTTPS, run this on the computer if Workforce uses its usual port of 8765.

    tailscale serve --bg 8765

Open the HTTPS address Tailscale gives you and sign in to Workforce. Keep that address for future visits.

## Notifications

Open the HTTPS address. On iPhone, add the site to your Home Screen and open it from there. Tap the bell, then **Notify me**, and allow notifications.

For silent nights, turn on **Quiet at night** in Settings. Nothing is pushed in those hours; when they end, one notification
says how many cards wait.

If alerts only arrive while the page is open, check whether the computer has the optional push support installed.

## Security

Never forward the Workforce port on your router. Staff can run commands on your computer.

Lost a phone? Select **Sign out all devices** in Settings. To disable remote access entirely, turn it off in Settings and restart Workforce.

See [Security](security.md) for details.
