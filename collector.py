import base64
import html
import json
import os
import queue
import re
import socket
import subprocess
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qs, quote, unquote, urlparse

import requests
from bs4 import BeautifulSoup

DONORS_URL = "https://www.mahsaserver.com/donors?interval_days=1"
XRAY_BIN = os.environ.get("XRAY_BIN", "./xray")
MAX_CHANNELS = 60
MAX_SUB_URLS = 40
MAX_CONFIGS_TO_TEST = 240
TOP_SERVERS_LIMIT = 30
WORKERS = 12
HOURS_WINDOW = 36

BROWSER_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "en-US,en;q=0.9",
}

RESERVED_TG_PATHS = {
    "s", "c", "iv", "bg", "share", "proxy", "socks", "joinchat",
    "addstickers", "addtheme", "setlanguage", "login", "contact",
    "confirmphone", "addlist", "boost", "nft", "giftcode", "premium",
}

SKIP_URL_DOMAINS = (
    "t.me", "telegram.me", "telegram.org", "mahsaserver.com",
    "instagram.com", "youtube.com", "youtu.be", "twitter.com", "x.com",
    "google.com", "play.google.com", "apps.apple.com", "facebook.com",
    "whatsapp.com", "linkedin.com", "wikipedia.org", "w3.org",
)

CONFIG_REGEX = re.compile(
    r"(?:vless|vmess|trojan|ss)://[^\s\"'<>`\[\]{}()]+",
    re.IGNORECASE,
)
URL_REGEX = re.compile(r"https?://[^\s\"'<>`\[\]{}()]+", re.IGNORECASE)
TG_LINK_REGEX = re.compile(
    r"(?:https?://)?(?:t\.me|telegram\.me)/(?:s/)?([A-Za-z0-9_]{4,32})",
    re.IGNORECASE,
)


def log(msg: str) -> None:
    print(f"[{datetime.now(timezone.utc).strftime('%H:%M:%S')}] {msg}", flush=True)


def safe_b64decode(data: str) -> str:
    cleaned = re.sub(r"\s+", "", data.strip())
    if not cleaned:
        return ""
    padding = (-len(cleaned)) % 4
    cleaned += "=" * padding
    for decoder in (base64.b64decode, base64.urlsafe_b64decode):
        try:
            return decoder(cleaned).decode("utf-8", errors="ignore")
        except Exception:
            continue
    return ""


def extract_channels_from_text(text: str) -> set[str]:
    channels = set()
    for match in TG_LINK_REGEX.findall(text):
        name = match.strip().strip("/")
        lower = name.lower()
        if lower in RESERVED_TG_PATHS or lower.endswith("bot"):
            continue
        if re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{3,31}", name):
            channels.add(name)
    return channels


def fetch_donor_channels() -> list[str]:
    channels: set[str] = set()
    log(f"Fetching donors page: {DONORS_URL}")

    try:
        resp = requests.get(DONORS_URL, headers=BROWSER_HEADERS, timeout=20)
        if resp.ok:
            channels.update(extract_channels_from_text(resp.text))
            soup = BeautifulSoup(resp.text, "html.parser")
            for a in soup.find_all("a", href=True):
                channels.update(extract_channels_from_text(a["href"]))
    except Exception as e:
        log(f"Direct HTTP fetch failed: {e}")

    if len(channels) < 3:
        log("Few/no channels in static HTML; rendering page with Playwright...")
        try:
            from playwright.sync_api import sync_playwright

            with sync_playwright() as p:
                browser = p.chromium.launch(headless=True)
                page = browser.new_page(user_agent=BROWSER_HEADERS["User-Agent"])
                page.goto(DONORS_URL, wait_until="networkidle", timeout=45000)
                page.wait_for_timeout(4000)
                for _ in range(4):
                    page.mouse.wheel(0, 2000)
                    page.wait_for_timeout(800)

                content = page.content()
                channels.update(extract_channels_from_text(content))
                hrefs = page.eval_on_selector_all(
                    "a[href]", "els => els.map(e => e.href)"
                )
                for href in hrefs:
                    channels.update(extract_channels_from_text(str(href)))
                browser.close()
        except Exception as e:
            log(f"Playwright fetch failed: {e}")

    result = sorted(channels)[:MAX_CHANNELS]
    log(f"Found {len(result)} Telegram channels.")
    return result


def clean_uri(uri: str) -> str:
    uri = html.unescape(uri).strip()
    return uri.rstrip(".,;:!?\"'\\")


def is_candidate_sub_url(url: str) -> bool:
    url_l = url.lower()
    if any(
        ext in url_l
        for ext in (".png", ".jpg", ".jpeg", ".gif", ".mp4", ".apk", ".zip", ".exe", ".pdf", ".css", ".js")
    ):
        return False
    host = urlparse(url).netloc.lower()
    if not host:
        return False
    for skip in SKIP_URL_DOMAINS:
        if host == skip or host.endswith("." + skip):
            return False
    return True


def scrape_channel_today(channel: str, cutoff_utc: datetime) -> tuple[list[str], list[str]]:
    configs: list[str] = []
    sub_urls: list[str] = []
    url = f"https://t.me/s/{channel}"

    try:
        resp = requests.get(url, headers=BROWSER_HEADERS, timeout=15)
        if not resp.ok:
            return configs, sub_urls
    except Exception:
        return configs, sub_urls

    soup = BeautifulSoup(resp.text, "html.parser")
    messages = soup.select(".tgme_widget_message_wrap")

    for msg in messages:
        time_tag = msg.select_one("time[datetime]")
        if not time_tag:
            continue
        dt_str = time_tag.get("datetime", "").replace("Z", "+00:00")
        try:
            msg_dt = datetime.fromisoformat(dt_str)
            if msg_dt.tzinfo is None:
                msg_dt = msg_dt.replace(tzinfo=timezone.utc)
        except Exception:
            continue

        if msg_dt < cutoff_utc:
            continue

        text_parts = []
        body = msg.select_one(".tgme_widget_message_text")
        if body:
            text_parts.append(body.get_text("\n"))
            for a in body.find_all("a", href=True):
                text_parts.append(a["href"])
            for code in body.find_all(["code", "pre"]):
                text_parts.append(code.get_text("\n"))

        combined = "\n".join(text_parts)
        for cfg in CONFIG_REGEX.findall(combined):
            configs.append(clean_uri(cfg))

        for link in URL_REGEX.findall(combined):
            cleaned = clean_uri(link)
            if is_candidate_sub_url(cleaned):
                sub_urls.append(cleaned)

    return configs, sub_urls


def fetch_configs_from_sub_url(url: str) -> list[str]:
    found: list[str] = []
    try:
        resp = requests.get(
            url,
            headers={"User-Agent": "v2rayNG/2.0.0"},
            timeout=10,
            stream=True,
        )
        if not resp.ok:
            return found

        content_bytes = b""
        for chunk in resp.iter_content(chunk_size=65536):
            content_bytes += chunk
            if len(content_bytes) > 1_500_000:
                break
        text = content_bytes.decode("utf-8", errors="ignore").strip()
        if not text:
            return found

        direct = CONFIG_REGEX.findall(text)
        if direct:
            found.extend(clean_uri(c) for c in direct)
        else:
            decoded = safe_b64decode(text)
            if decoded:
                found.extend(clean_uri(c) for c in CONFIG_REGEX.findall(decoded))
    except Exception:
        pass
    return found


def xray_accepts_config(cfg: dict) -> bool:
    with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as tf:
        json.dump(cfg, tf)
        path = tf.name
    try:
        res = subprocess.run(
            [XRAY_BIN, "run", "-test", "-c", path],
            capture_output=True,
            text=True,
            timeout=8,
        )
        return res.returncode == 0
    except Exception:
        return False
    finally:
        if os.path.exists(path):
            os.remove(path)


def detect_xray_schema() -> dict[str, bool]:
    base_in = [{"port": 19999, "listen": "127.0.0.1", "protocol": "socks"}]
    flat_vless = xray_accepts_config({
        "inbounds": base_in,
        "outbounds": [{
            "protocol": "vless",
            "settings": {
                "address": "1.1.1.1",
                "port": 443,
                "id": "00000000-0000-0000-0000-000000000000",
                "encryption": "none",
            },
            "streamSettings": {"network": "tcp", "security": "tls", "tlsSettings": {"serverName": "example.com"}},
        }],
    })
    flat_vmess = xray_accepts_config({
        "inbounds": base_in,
        "outbounds": [{
            "protocol": "vmess",
            "settings": {
                "address": "1.1.1.1",
                "port": 443,
                "id": "00000000-0000-0000-0000-000000000000",
                "security": "auto",
            },
        }],
    })
    flat_trojan = xray_accepts_config({
        "inbounds": base_in,
        "outbounds": [{
            "protocol": "trojan",
            "settings": {
                "address": "1.1.1.1",
                "port": 443,
                "password": "test",
            },
            "streamSettings": {"network": "tcp", "security": "tls", "tlsSettings": {"serverName": "example.com"}},
        }],
    })
    flat_ss = xray_accepts_config({
        "inbounds": base_in,
        "outbounds": [{
            "protocol": "shadowsocks",
            "settings": {
                "address": "1.1.1.1",
                "port": 443,
                "method": "aes-128-gcm",
                "password": "test",
            },
        }],
    })
    return {
        "vless": flat_vless,
        "vmess": flat_vmess,
        "trojan": flat_trojan,
        "ss": flat_ss,
    }


def build_stream_settings(params: dict[str, str], host_fallback: str) -> dict:
    net = (params.get("type") or params.get("net") or "tcp").lower()
    if net == "splithttp":
        net = "xhttp"
    elif net == "raw":
        net = "tcp"
    if net in ("h2", "http", "quic"):
        return {}

    security = (params.get("security") or params.get("tls") or "none").lower()
    if security in ("true", "1"):
        security = "tls"
    elif security in ("false", "0", ""):
        security = "none"

    stream: dict = {"network": net, "security": security}
    sni = params.get("sni") or params.get("host") or host_fallback
    fp = (params.get("fp") or "chrome").lower()
    if fp not in ("chrome", "firefox", "safari", "randomized", "random"):
        fp = "chrome"

    if security == "tls":
        tls_settings: dict = {
            "serverName": sni,
            "fingerprint": fp,
        }
        alpn = params.get("alpn")
        if alpn:
            alpn_list = [x.strip() for x in alpn.split(",") if x.strip()]
            if alpn_list:
                tls_settings["alpn"] = alpn_list
        pcs = params.get("pcs") or params.get("pinSHA256")
        if pcs:
            tls_settings["pinnedPeerCertSha256"] = pcs
        vcn = params.get("vcn")
        if vcn:
            tls_settings["verifyPeerCertByName"] = vcn
        stream["tlsSettings"] = tls_settings

    elif security == "reality":
        pbk = params.get("pbk", "")
        if not pbk:
            return {}
        reality_settings: dict = {
            "serverName": sni,
            "fingerprint": fp,
            "publicKey": pbk,
            "shortId": params.get("sid", ""),
        }
        spx = params.get("spx")
        if spx:
            reality_settings["spiderX"] = spx
        stream["realitySettings"] = reality_settings

    path = params.get("path") or "/"
    req_host = params.get("host", "")

    if net == "ws":
        ws: dict = {"path": path}
        if req_host:
            ws["host"] = req_host
            ws["headers"] = {"Host": req_host}
        stream["wsSettings"] = ws
    elif net == "grpc":
        stream["grpcSettings"] = {
            "serviceName": params.get("serviceName") or path.lstrip("/"),
            "multiMode": params.get("mode") == "multi",
        }
    elif net == "httpupgrade":
        hu: dict = {"path": path}
        if req_host:
            hu["host"] = req_host
        stream["httpupgradeSettings"] = hu
    elif net == "xhttp":
        xh: dict = {"path": path}
        if req_host:
            xh["host"] = req_host
        if params.get("mode"):
            xh["mode"] = params["mode"]
        stream["xhttpSettings"] = xh
    elif net == "tcp" and params.get("headerType") == "http":
        stream["tcpSettings"] = {
            "header": {
                "type": "http",
                "request": {
                    "path": [path or "/"],
                    "headers": {"Host": [req_host] if req_host else []},
                },
            }
        }

    return stream


def uri_to_outbound_and_key(uri: str, flat_map: dict[str, bool]) -> tuple[dict | None, str | None]:
    try:
        lower = uri.lower()
        if lower.startswith("vless://"):
            p = urlparse(uri)
            uuid = unquote(p.username or "")
            host = p.hostname
            port = p.port
            if not (uuid and host and port):
                return None, None
            qs = {k: v[0] for k, v in parse_qs(p.query).items() if v}
            stream = build_stream_settings(qs, host)
            if not stream:
                return None, None
            encryption = qs.get("encryption") or "none"
            # New Xray rejects unencrypted VLESS to public IPs
            if stream.get("security") == "none" and encryption == "none":
                return None, None
            flow = qs.get("flow") or ""
            if flow and (stream.get("network") != "tcp" or stream.get("security") not in ("tls", "reality")):
                flow = ""

            if flat_map.get("vless", True):
                settings: dict = {
                    "address": host,
                    "port": port,
                    "id": uuid,
                    "encryption": encryption,
                }
                if flow:
                    settings["flow"] = flow
            else:
                user_obj: dict = {"id": uuid, "encryption": encryption}
                if flow:
                    user_obj["flow"] = flow
                settings = {"vnext": [{"address": host, "port": port, "users": [user_obj]}]}

            return {
                "tag": "proxy",
                "protocol": "vless",
                "settings": settings,
                "streamSettings": stream,
            }, f"vless|{host}|{port}|{uuid}"

        if lower.startswith("trojan://"):
            p = urlparse(uri)
            password = unquote(p.username or "")
            host = p.hostname
            port = p.port
            if not (password and host and port):
                return None, None
            qs = {k: v[0] for k, v in parse_qs(p.query).items() if v}
            if "security" not in qs:
                qs["security"] = "tls"
            stream = build_stream_settings(qs, host)
            if not stream or stream.get("security") == "none":
                return None, None

            if flat_map.get("trojan", True):
                settings = {"address": host, "port": port, "password": password}
            else:
                settings = {"servers": [{"address": host, "port": port, "password": password}]}

            return {
                "tag": "proxy",
                "protocol": "trojan",
                "settings": settings,
                "streamSettings": stream,
            }, f"trojan|{host}|{port}|{password}"

        if lower.startswith("vmess://"):
            raw = uri[8:].split("#", 1)[0]
            decoded = safe_b64decode(raw)
            if not decoded:
                return None, None
            j = json.loads(decoded)
            host = str(j.get("add") or "").strip()
            port = int(j.get("port") or 0)
            uuid = str(j.get("id") or "").strip()
            if not (host and port and uuid):
                return None, None
            params = {
                "type": str(j.get("net") or "tcp"),
                "security": "tls" if str(j.get("tls") or "").lower() == "tls" else "none",
                "sni": str(j.get("sni") or j.get("host") or host),
                "host": str(j.get("host") or ""),
                "path": str(j.get("path") or "/"),
                "fp": str(j.get("fp") or "chrome"),
                "alpn": str(j.get("alpn") or ""),
                "headerType": str(j.get("type") or ""),
            }
            stream = build_stream_settings(params, host)
            if not stream:
                return None, None
            scy = str(j.get("scy") or "auto")

            if flat_map.get("vmess", True):
                settings = {
                    "address": host,
                    "port": port,
                    "id": uuid,
                    "security": scy,
                }
            else:
                settings = {
                    "vnext": [{
                        "address": host,
                        "port": port,
                        "users": [{"id": uuid, "alterId": int(j.get("aid") or 0), "security": scy}],
                    }]
                }

            return {
                "tag": "proxy",
                "protocol": "vmess",
                "settings": settings,
                "streamSettings": stream,
            }, f"vmess|{host}|{port}|{uuid}"

        if lower.startswith("ss://"):
            body = uri[5:].split("#", 1)[0].split("?", 1)[0]
            if "@" in body:
                userinfo, server_part = body.rsplit("@", 1)
                if ":" not in userinfo:
                    userinfo = safe_b64decode(userinfo)
                userinfo = unquote(userinfo)
            else:
                decoded = safe_b64decode(body)
                if "@" not in decoded:
                    return None, None
                userinfo, server_part = decoded.rsplit("@", 1)
            if ":" not in userinfo or ":" not in server_part:
                return None, None
            method, password = userinfo.split(":", 1)
            p = urlparse(f"ss://{server_part}")
            host, port = p.hostname, p.port
            if not (method and password and host and port):
                return None, None

            if flat_map.get("ss", True):
                settings = {
                    "address": host,
                    "port": port,
                    "method": method,
                    "password": password,
                }
            else:
                settings = {
                    "servers": [{
                        "address": host,
                        "port": port,
                        "method": method,
                        "password": password,
                    }]
                }

            return {
                "tag": "proxy",
                "protocol": "shadowsocks",
                "settings": settings,
            }, f"ss|{host}|{port}|{method}|{password}"
    except Exception:
        return None, None
    return None, None


def rename_config(uri: str, label: str) -> str:
    if uri.lower().startswith("vmess://"):
        try:
            raw = uri[8:].split("#", 1)[0]
            j = json.loads(safe_b64decode(raw))
            j["ps"] = label
            encoded = base64.b64encode(
                json.dumps(j, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            ).decode("ascii")
            return f"vmess://{encoded}"
        except Exception:
            return uri
    base = uri.split("#", 1)[0]
    return f"{base}#{quote(label)}"


def wait_for_port(port: int, proc: subprocess.Popen, timeout: float = 1.8) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            return False
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.15):
                return True
        except OSError:
            time.sleep(0.08)
    return False


def test_single_config(
    uri: str,
    outbound: dict,
    port_pool: queue.Queue,
) -> dict:
    port = port_pool.get()
    cfg_path = ""
    proc = None
    try:
        xray_cfg = {
            "log": {"loglevel": "error"},
            "inbounds": [{
                "listen": "127.0.0.1",
                "port": port,
                "protocol": "socks",
                "settings": {"auth": "noauth", "udp": True},
            }],
            "outbounds": [outbound],
        }
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as tf:
            json.dump(xray_cfg, tf)
            cfg_path = tf.name

        proc = subprocess.Popen(
            [XRAY_BIN, "run", "-c", cfg_path],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )

        if not wait_for_port(port, proc, timeout=1.8):
            err_msg = ""
            if proc.poll() is not None:
                _, stderr = proc.communicate(timeout=1)
                err_msg = (stderr or "").strip().splitlines()[-1:]
                err_msg = err_msg[0] if err_msg else f"xray exit {proc.returncode}"
            else:
                err_msg = "xray port timeout"
            return {"ok": False, "stage": "xray_start", "error": err_msg[:180]}

        proxies = {
            "http": f"socks5h://127.0.0.1:{port}",
            "https": f"socks5h://127.0.0.1:{port}",
        }

        # Step 1: Real connectivity + ping test via Cloudflare
        ping_ms = None
        last_err = ""
        for probe_url in (
            "https://cp.cloudflare.com/generate_204",
            "http://cp.cloudflare.com/generate_204",
        ):
            try:
                t0 = time.monotonic()
                r_cf = requests.get(
                    probe_url,
                    proxies=proxies,
                    timeout=7,
                    headers=BROWSER_HEADERS,
                )
                if r_cf.status_code in (200, 204):
                    ping_ms = int((time.monotonic() - t0) * 1000)
                    break
                last_err = f"cf status {r_cf.status_code}"
            except Exception as e:
                last_err = str(e)[:180]

        if ping_ms is None:
            return {"ok": False, "stage": "cf_ping", "error": last_err}

        # Step 2: Verify Instagram is reachable through this server
        ig_ok = False
        for ig_url in (
            "https://www.instagram.com/accounts/login/",
            "https://www.instagram.com/robots.txt",
        ):
            try:
                r_ig = requests.get(
                    ig_url,
                    proxies=proxies,
                    timeout=9,
                    allow_redirects=True,
                    headers=BROWSER_HEADERS,
                )
                hdr_keys = " ".join(k.lower() for k in r_ig.headers.keys())
                body_l = r_ig.text[:5000].lower()
                if r_ig.status_code < 500 and (
                    "instagram" in body_l
                    or "instagram.com" in r_ig.url.lower()
                    or "x-ig-" in hdr_keys
                    or "ig_did" in r_ig.headers.get("set-cookie", "").lower()
                ):
                    ig_ok = True
                    break
            except Exception:
                continue

        return {
            "ok": True,
            "uri": uri,
            "ping_ms": ping_ms,
            "ig_ok": ig_ok,
        }
    except Exception as e:
        return {"ok": False, "stage": "exception", "error": str(e)[:180]}
    finally:
        if proc is not None:
            try:
                proc.terminate()
                proc.wait(timeout=1.5)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass
        if cfg_path and os.path.exists(cfg_path):
            try:
                os.remove(cfg_path)
            except Exception:
                pass
        port_pool.put(port)


def main() -> None:
    flat_map = detect_xray_schema()
    log(f"Xray flat schema support: {flat_map}")

    channels = fetch_donor_channels()
    cutoff_utc = datetime.now(timezone.utc) - timedelta(hours=HOURS_WINDOW)

    raw_configs: list[str] = []
    candidate_sub_urls: list[str] = []

    with ThreadPoolExecutor(max_workers=10) as ex:
        futures = {
            ex.submit(scrape_channel_today, ch, cutoff_utc): ch for ch in channels
        }
        for fut in as_completed(futures):
            cfgs, urls = fut.result()
            raw_configs.extend(cfgs)
            candidate_sub_urls.extend(urls)

    unique_sub_urls = list(dict.fromkeys(candidate_sub_urls))[:MAX_SUB_URLS]
    log(
        f"Scraped recent posts: {len(raw_configs)} direct configs, "
        f"{len(unique_sub_urls)} candidate subscription URLs."
    )

    if unique_sub_urls:
        with ThreadPoolExecutor(max_workers=10) as ex:
            futures = [ex.submit(fetch_configs_from_sub_url, u) for u in unique_sub_urls]
            for fut in as_completed(futures):
                raw_configs.extend(fut.result())

    seen_keys: set[str] = set()
    test_queue: list[tuple[str, dict]] = []
    for uri in raw_configs:
        outbound, key = uri_to_outbound_and_key(uri, flat_map)
        if outbound and key and key not in seen_keys:
            seen_keys.add(key)
            test_queue.append((uri, outbound))
            if len(test_queue) >= MAX_CONFIGS_TO_TEST:
                break

    log(f"Unique valid configs queued for Xray testing: {len(test_queue)}")

    port_pool: queue.Queue = queue.Queue()
    for p in range(21000, 21000 + WORKERS):
        port_pool.put(p)

    results: list[dict] = []
    fail_counts = {"xray_start": 0, "cf_ping": 0, "exception": 0}
    sample_errors: list[str] = []

    with ThreadPoolExecutor(max_workers=WORKERS) as ex:
        futures = [
            ex.submit(test_single_config, uri, outbound, port_pool)
            for uri, outbound in test_queue
        ]
        for fut in as_completed(futures):
            res = fut.result()
            if res.get("ok"):
                results.append(res)
            else:
                stage = res.get("stage", "exception")
                fail_counts[stage] = fail_counts.get(stage, 0) + 1
                err = f"{stage}: {res.get('error', '')}"
                if len(sample_errors) < 5 and err not in sample_errors:
                    sample_errors.append(err)

    ig_verified = sorted(
        [r for r in results if r["ig_ok"]],
        key=lambda x: x["ping_ms"],
    )
    ping_only = sorted(
        [r for r in results if not r["ig_ok"]],
        key=lambda x: x["ping_ms"],
    )

    log(
        f"Test finished: {len(ig_verified)} passed Ping+Instagram, "
        f"{len(ping_only)} passed Ping only, fails={fail_counts}"
    )

    selected = ig_verified[:TOP_SERVERS_LIMIT]
    used_fallback = False
    if not selected and ping_only:
        selected = ping_only[:15]
        used_fallback = True

    final_uris = []
    for idx, item in enumerate(selected, start=1):
        tag = f"V2M #{idx} | {item['ping_ms']}ms | {'IG' if item['ig_ok'] else 'OK'}"
        final_uris.append(rename_config(item["uri"], tag))

    if final_uris:
        plain_text = "\n".join(final_uris) + "\n"
        b64_text = base64.b64encode(plain_text.encode("utf-8")).decode("ascii")
        with open("sub_plain.txt", "w", encoding="utf-8") as f:
            f.write(plain_text)
        with open("sub.txt", "w", encoding="utf-8") as f:
            f.write(b64_text)
        log(f"Saved {len(final_uris)} verified servers to sub.txt.")
    else:
        log("Warning: 0 working servers found; keeping previous sub.txt if present.")
        if not os.path.exists("sub.txt"):
            with open("sub.txt", "w", encoding="utf-8") as f:
                f.write("")
            with open("sub_plain.txt", "w", encoding="utf-8") as f:
                f.write("")

    status = {
        "updated_utc": datetime.now(timezone.utc).isoformat(),
        "flat_schema": flat_map,
        "channels_checked": len(channels),
        "configs_tested": len(test_queue),
        "ig_verified_count": len(ig_verified),
        "ping_only_count": len(ping_only),
        "saved_count": len(final_uris),
        "fallback_used": used_fallback,
        "best_ping_ms": selected[0]["ping_ms"] if selected else None,
        "fail_counts": fail_counts,
        "sample_errors": sample_errors,
    }
    with open("status.json", "w", encoding="utf-8") as f:
        json.dump(status, f, indent=2)


if __name__ == "__main__":
    main()
