"""One loopback entry for the existing APIs; children live until Ctrl+C."""
import argparse
import asyncio
from contextlib import asynccontextmanager
import json
import os
from pathlib import Path
import re
import socket
import subprocess
import sys

from dotenv import load_dotenv
import httpx
from starlette.applications import Starlette
from starlette.background import BackgroundTask
from starlette.requests import Request
from starlette.responses import JSONResponse, StreamingResponse
from starlette.routing import Route
import uvicorn

ROOT = Path(__file__).resolve().parents[1]
RUNTIME = ROOT / ".demo"
GATEWAY_API_PATHS = {"/api/v1/qa/ask", "/api/v1/documents/add"}
HOP_HEADERS = {"connection", "keep-alive", "proxy-authenticate", "proxy-authorization",
               "te", "trailer", "transfer-encoding", "upgrade"}


def upstream_port(path):
    if (path == "/api/v1" or path.startswith("/api/v1/")) and path.rstrip("/") not in GATEWAY_API_PATHS:
        return 8000
    return 8001


def clean_headers(headers, *, incoming=False):
    blocked = HOP_HEADERS | {part.strip().lower() for part in headers.get("connection", "").split(",")}
    if incoming:
        blocked |= {"host", "x-internal-token", "forwarded", "x-forwarded-host", "x-forwarded-proto"}
    items = headers.multi_items() if isinstance(headers, httpx.Headers) else headers.items()
    return [(key, value) for key, value in items if key.lower() not in blocked]


async def proxy(request: Request):
    path = request.url.path
    if path == "/_demo/health":
        return JSONResponse({"status": "ok"})
    if path in {"/docs", "/redoc", "/openapi.json"}:
        return JSONResponse({"detail": "Not found"}, status_code=404)
    port = upstream_port(path)
    raw_path = request.scope["raw_path"]
    if query := request.scope.get("query_string"):
        raw_path += b"?" + query
    target = httpx.URL(f"http://127.0.0.1:{port}").copy_with(raw_path=raw_path)
    client = request.app.state.client
    outgoing = client.build_request(request.method, target, headers=clean_headers(request.headers, incoming=True),
                                    content=request.stream())
    try:
        response = await client.send(outgoing, stream=True)
    except httpx.HTTPError:
        return JSONResponse({"detail": "Local API unavailable"}, status_code=502)
    headers = httpx.Headers(clean_headers(response.headers))
    if location := headers.get("location"):
        redirect = httpx.URL(location)
        if redirect.host in {"127.0.0.1", "localhost"} and redirect.port == port:
            headers["location"] = redirect.raw_path.decode("ascii")

    async def body():
        try:
            async for chunk in response.aiter_raw():
                yield chunk
        finally:
            await response.aclose()

    result = StreamingResponse(body(), status_code=response.status_code,
                               background=BackgroundTask(response.aclose))
    result.raw_headers = headers.raw
    return result


def require_free_ports(ports):
    for port in ports:
        with socket.socket() as probe:
            probe.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            try:
                probe.bind(("127.0.0.1", port))
            except OSError as error:
                raise RuntimeError(f"Port {port} is occupied; stop its owner before starting the demo") from error


async def ready(client, process, url):
    for attempt in range(90):
        if process.poll() is not None:
            raise RuntimeError("Local service exited; inspect .demo/*.log")
        try:
            response = await client.get(url, timeout=1)
            if response.status_code == 200:
                return
        except httpx.HTTPError:
            pass
        if attempt and attempt % 10 == 0:
            print(f"Still waiting for {url}; startup details are in .demo/*.log", flush=True)
        await asyncio.sleep(1)
    raise RuntimeError("Local service startup timed out; inspect .demo/*.log")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--tunnel", choices=("quick", "ngrok", "none"), default="quick")
    parser.add_argument("--domain", default="", help="Your account's assigned ngrok dev domain")
    args = parser.parse_args()
    RUNTIME.mkdir(exist_ok=True)
    os.chdir(ROOT)
    for file in (ROOT / ".env", ROOT / "Learning_DB-master/.env"):
        load_dotenv(file)
    # Keep both processes on the same local database, JWT and service credentials.
    os.environ["LEARNING_DB_API_BASE_URL"] = "http://127.0.0.1:8000/api/v1"
    os.environ["PYTHONPATH"] = str(ROOT)
    os.environ["PYTHONUNBUFFERED"] = "1"
    require_free_ports((8000, 8001, 8080))
    url_file = RUNTIME / "public-url.txt"
    state_file = RUNTIME / "state.json"
    stop_file = RUNTIME / "stop"
    url_file.unlink(missing_ok=True)
    stop_file.unlink(missing_ok=True)
    processes = []
    logs = []

    def launch(name, command, cwd=ROOT):
        log = (RUNTIME / f"{name}.log").open("w", encoding="utf-8")
        logs.append(log)
        process = subprocess.Popen(command, cwd=cwd, stdout=log, stderr=subprocess.STDOUT)
        processes.append(process)
        state_file.write_text(json.dumps({"supervisor": os.getpid(), "children": [p.pid for p in processes]}))
        return process

    @asynccontextmanager
    async def lifespan(app):
        async with httpx.AsyncClient(timeout=httpx.Timeout(300, connect=3), trust_env=False,
                                     follow_redirects=False) as client:
            app.state.client = client
            watcher = None
            try:
                print("[2/4] Starting database API (8000)...", flush=True)
                learning = launch("learning", [sys.executable, "-m", "uvicorn", "main:app", "--host", "127.0.0.1",
                                              "--port", "8000", "--no-proxy-headers"], ROOT / "Learning_DB-master")
                await ready(client, learning, "http://127.0.0.1:8000/")
                print("[3/4] Starting application API (8001)...", flush=True)
                gateway = launch("gateway", [sys.executable, "-m", "uvicorn", "run.server:app", "--host", "127.0.0.1",
                                            "--port", "8001", "--no-proxy-headers"])
                await ready(client, gateway, "http://127.0.0.1:8001/knowledge_tree/health")
                print(f"[4/4] Local APIs ready; connecting tunnel ({args.tunnel})...", flush=True)
                if args.tunnel == "quick":
                    config = ROOT / ".tools/cloudflared-demo.yml"
                    config.write_text("no-autoupdate: true\n", encoding="utf-8")
                    launch("tunnel", [str(ROOT / ".tools/cloudflared.exe"), "tunnel", "--config", str(config),
                                      "--url", "http://127.0.0.1:8080", "--protocol", "http2", "--no-autoupdate"])
                elif args.tunnel == "ngrok":
                    if not re.fullmatch(r"[a-zA-Z0-9.-]+\.ngrok-free\.(app|dev)", args.domain):
                        raise RuntimeError("Supply the dev domain assigned in your ngrok dashboard")
                    launch("tunnel", [str(ROOT / ".tools/ngrok.exe"), "http", "http://127.0.0.1:8080",
                                      "--config", str(ROOT / ".tools/ngrok.yml"), "--url", f"https://{args.domain}",
                                      "--log", "stdout", "--log-format", "json"])

                async def monitor():
                    published = args.tunnel == "none"
                    for elapsed in range(10**9):
                        if stop_file.exists():
                            server.should_exit = True
                            return
                        if any(p.poll() is not None for p in processes):
                            print("A service or tunnel stopped. Check .demo/*.log and restart.", flush=True)
                            server.should_exit = True
                            return
                        if not published:
                            content = (RUNTIME / "tunnel.log").read_text(encoding="utf-8", errors="replace")
                            url = None
                            if args.tunnel == "quick":
                                match = re.search(r"https://[a-z0-9-]+\.trycloudflare\.com", content)
                                if match and "Registered tunnel connection" in content:
                                    url = match.group()
                            else:
                                try:
                                    status = await client.get("http://127.0.0.1:4040/api/tunnels", timeout=1)
                                    url = next((t["public_url"] for t in status.json().get("tunnels", [])
                                                if t["public_url"] == f"https://{args.domain}"), None)
                                except (httpx.HTTPError, ValueError):
                                    pass
                            if url:
                                url_file.write_text(url + "\n", encoding="utf-8")
                                print(f"Public URL: {url}\nBuild APK: ./scripts/build-demo-apk.ps1", flush=True)
                                published = True
                            elif elapsed == 90:
                                print("Tunnel has not connected. Check .demo/tunnel.log; no public URL is ready.", flush=True)
                        await asyncio.sleep(1)

                watcher = asyncio.create_task(monitor())
                print("Local APIs ready at http://127.0.0.1:8080. Keep this terminal open; Ctrl+C stops all services.", flush=True)
                yield
            finally:
                if watcher:
                    watcher.cancel()
                    await asyncio.gather(watcher, return_exceptions=True)
                url_file.unlink(missing_ok=True)
                for process in reversed(processes):
                    if process.poll() is None:
                        # Windows venv launchers may own another python process.
                        # Stop only this supervisor's child trees, including their workers.
                        subprocess.run(["taskkill", "/PID", str(process.pid), "/T", "/F"],
                                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                for process in reversed(processes):
                    try:
                        await asyncio.to_thread(process.wait, timeout=10)
                    except subprocess.TimeoutExpired:
                        process.kill()
                        await asyncio.to_thread(process.wait)
                for log in logs:
                    log.close()
                state_file.unlink(missing_ok=True)
                stop_file.unlink(missing_ok=True)

    app = Starlette(routes=[Route("/{path:path}", proxy, methods=["GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"])],
                    lifespan=lifespan)
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=8080, proxy_headers=False))
    server.run()


if __name__ == "__main__":
    main()
