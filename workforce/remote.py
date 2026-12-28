"""Phone and remote access: sign-in endpoints, the remote-access switch, the addresses to open on your phone,
Tailscale detection and (on Windows) a firewall rule."""
from __future__ import annotations

import ipaddress
import json
import os
import shutil
import socket
import subprocess
import sys

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel

from . import auth
from .config import ROOT

STATIC = ROOT / "static"
TAILNET = ipaddress.ip_network("100.64.0.0/10")
WILDCARD = ("0.0.0.0", "::", "")


class LoginIn(BaseModel):
    password: str


class PasswordIn(BaseModel):
    password: str
    current: str = ""


class RemoteIn(BaseModel):
    on: bool


# ---------------------------------------------------------------- where to listen
def bind_plan(cfg: dict, cli_remote: bool = False, cli_host: str | None = None, cli_port: int | None = None,
              app_mode: bool = False) -> dict:
    """Host and port to listen on. Remote access listens on every network, on the fixed port so phone links keep working."""
    remote = bool(cli_remote or cfg["server"].get("remote_access"))
    host = cli_host or ("0.0.0.0" if remote else cfg["server"]["host"])
    port = cli_port or (int(cfg["server"]["port"]) if (remote or not app_mode) else None)
    return {"remote": remote, "host": host, "port": port}


def listening_on_network(cfg: dict) -> bool:
    host = cfg["server"].get("bound_host", cfg["server"]["host"])
    return host in WILDCARD or not (host in ("127.0.0.1", "localhost", "::1"))


# ---------------------------------------------------------------- addresses for your phone
def lan_ipv4s() -> list[str]:
    """This computer's IPv4 addresses on its networks (Wi-Fi, Ethernet, Tailscale), loopback and link-local left out."""
    found: list[str] = []
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            s.connect(("10.255.255.255", 1))      # picks the main network's address; sends nothing
            found.append(s.getsockname()[0])
        finally:
            s.close()
    except OSError:
        pass
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            found.append(info[4][0])
    except OSError:
        pass
    out = []
    for ip in dict.fromkeys(found):
        try:
            a = ipaddress.ip_address(ip)
        except ValueError:
            continue
        if not (a.is_loopback or a.is_link_local or a.is_unspecified):
            out.append(ip)
    return out


def tailscale_bin() -> str | None:
    found = shutil.which("tailscale")
    if found:
        return found
    if os.name == "nt":
        for p in (r"C:\Program Files\Tailscale\tailscale.exe", r"C:\Program Files (x86)\Tailscale\tailscale.exe"):
            if os.path.exists(p):
                return p
    elif sys.platform == "darwin" and os.path.exists("/Applications/Tailscale.app/Contents/MacOS/Tailscale"):
        return "/Applications/Tailscale.app/Contents/MacOS/Tailscale"
    return None


def tailscale_info() -> dict:
    """Whether Tailscale is installed and connected, and this computer's Tailscale name and address."""
    exe = tailscale_bin()
    if not exe:
        return {"installed": False}
    try:
        out = subprocess.run([exe, "status", "--json"], capture_output=True, text=True, timeout=4,
                             encoding="utf-8", errors="replace")
        data = json.loads(out.stdout or "{}")
    except (OSError, subprocess.SubprocessError, ValueError):
        return {"installed": True, "running": False}
    me = data.get("Self") or {}
    ips = [ip for ip in me.get("TailscaleIPs") or [] if ":" not in ip]
    return {"installed": True, "running": data.get("BackendState") == "Running",
            "dns_name": (me.get("DNSName") or "").rstrip("."), "ip": ips[0] if ips else None}


def phone_urls(port: int, ips: list[str], ts: dict) -> list[dict]:
    urls: list[dict] = []
    for ip in ips:
        if ipaddress.ip_address(ip) in TAILNET:
            continue
        urls.append({"kind": "wifi", "label": "On the same Wi-Fi", "url": f"http://{ip}:{port}"})
    if ts.get("running"):
        if ts.get("dns_name"):
            urls.append({"kind": "tailscale", "label": "Anywhere, with Tailscale", "url": f"http://{ts['dns_name']}:{port}"})
        if ts.get("ip"):
            urls.append({"kind": "tailscale", "label": "Anywhere, with Tailscale (address)", "url": f"http://{ts['ip']}:{port}"})
    return urls


# ---------------------------------------------------------------- routes
def remote_router(get_cfg, same_site) -> APIRouter:
    r = APIRouter()
    guard = [Depends(same_site)]
    store = auth.STORE

    @r.get("/login")
    async def login_page():
        return FileResponse(STATIC / "login.html", headers={"Cache-Control": "no-store"})

    @r.get("/manifest.webmanifest")
    async def manifest():
        return FileResponse(STATIC / "manifest.webmanifest", media_type="application/manifest+json")

    @r.get("/sw.js")
    async def service_worker():
        return FileResponse(STATIC / "sw.js", media_type="text/javascript", headers={"Cache-Control": "no-cache"})

    @r.get("/api/auth/status")
    async def auth_status(request: Request):
        local, signed = auth.is_local(request.scope), auth.is_signed_in(request.scope)
        return {"local": local, "signed_in": signed, "allowed": local or signed, "has_password": store.has_password(),
                "remote_access": bool(get_cfg()["server"].get("remote_access"))}

    @r.post("/api/auth/login", dependencies=guard)
    async def login(body: LoginIn, request: Request):
        ip = auth.client_ip(request.scope)
        if store.too_many_fails(ip):
            raise HTTPException(429, f"Too many wrong passwords. Wait {auth.FAIL_WINDOW_S // 60} minutes and try again.")
        if not store.has_password():
            raise HTTPException(400, "No password is set yet. Set one on the PC running Workforce (Settings page).")
        if not store.verify_password(body.password):
            store.note_fail(ip)
            raise HTTPException(401, "Wrong password.")
        store.clear_fails(ip)
        token = store.new_session(request.headers.get("user-agent", ""), ip)
        resp = JSONResponse({"ok": True})
        resp.set_cookie(auth.COOKIE, token, max_age=auth.SESSION_DAYS * 86400, httponly=True, samesite="lax",
                        secure=auth.is_https(request.scope), path="/")
        return resp

    @r.post("/api/auth/logout", dependencies=guard)
    async def logout(request: Request):
        store.end_session(auth.session_token(request.scope))
        resp = JSONResponse({"ok": True})
        resp.delete_cookie(auth.COOKIE, path="/")
        return resp

    @r.post("/api/auth/password", dependencies=guard)
    async def set_password(body: PasswordIn, request: Request):
        local = auth.is_local(request.scope)
        if not local and store.has_password():
            ip = auth.client_ip(request.scope)
            if store.too_many_fails(ip):
                raise HTTPException(429, "Too many wrong passwords. Wait a few minutes.")
            if not store.verify_password(body.current):
                store.note_fail(ip)
                raise HTTPException(401, "Your current password is wrong.")
        try:
            store.set_password(body.password)
        except ValueError as e:
            raise HTTPException(400, str(e))
        resp = JSONResponse({"ok": True, "message": "Password saved. Every device has been signed out."})
        if not local:   # keep this device signed in after changing the password from it
            token = store.new_session(request.headers.get("user-agent", ""), auth.client_ip(request.scope))
            resp.set_cookie(auth.COOKIE, token, max_age=auth.SESSION_DAYS * 86400, httponly=True, samesite="lax",
                            secure=auth.is_https(request.scope), path="/")
        return resp

    @r.post("/api/auth/revoke_all", dependencies=guard)
    async def revoke_all():
        return {"ok": True, "signed_out": store.revoke_all()}

    @r.get("/api/remote/status")
    async def remote_status(request: Request):
        cfg = get_cfg()
        port = int(cfg["server"].get("bound_port") or cfg["server"]["port"])
        listening = listening_on_network(cfg)
        configured = bool(cfg["server"].get("remote_access"))
        import asyncio
        ts = await asyncio.to_thread(tailscale_info)
        ips = await asyncio.to_thread(lan_ipv4s)
        return {"local": auth.is_local(request.scope), "configured": configured, "listening": listening,
                "restart_needed": configured != listening, "port": port, "has_password": store.has_password(),
                "sessions": store.session_count(), "tailscale": ts, "urls": phone_urls(port, ips, ts) if listening else [],
                "would_be_urls": phone_urls(port, ips, ts), "windows": os.name == "nt"}

    @r.post("/api/remote/access", dependencies=guard)
    async def set_remote(body: RemoteIn):
        if body.on and not store.has_password():
            return {"ok": False, "error": "Set a password first, so nobody else on the network can get in."}
        store.set_remote(body.on)
        cfg = get_cfg()
        cfg["server"]["remote_access"] = body.on
        return {"ok": True, "configured": body.on, "restart_needed": body.on != listening_on_network(cfg),
                "message": "Saved. Restart Workforce to apply (close its window and open it again)."}

    @r.post("/api/remote/firewall", dependencies=guard)
    async def firewall(request: Request):
        if not auth.is_local(request.scope):
            raise HTTPException(400, "This opens a Windows permission prompt on the PC, so do it from the PC itself.")
        if os.name != "nt":
            raise HTTPException(400, "This button is for Windows. On other systems, allow the port in your firewall settings.")
        port = int(get_cfg()["server"]["port"])
        rule = (f"netsh advfirewall firewall delete rule name=Workforce; "
                f"netsh advfirewall firewall add rule name=Workforce dir=in action=allow protocol=TCP "
                f"localport={port} profile=private; Write-Host Done; Start-Sleep 3")
        try:
            subprocess.Popen(["powershell", "-NoProfile", "-Command",
                              f"Start-Process powershell -Verb RunAs -ArgumentList '-NoProfile','-Command','{rule}'"])
        except OSError as e:
            raise HTTPException(500, f"Couldn't open PowerShell: {e}")
        return {"ok": True, "message": "Windows will ask for permission. Click Yes to allow phones on your home network."}

    return r
