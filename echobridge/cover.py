"""Copertina del brano: la scarica e la prepara per lo schermo dell'Echo.

L'URL viene da elenchi pubblici (radio, YouTube), quindi non è fidato: solo http/https verso indirizzi pubblici, controllati
nel momento in cui ci si collega (anche dopo un redirect, e anche se il DNS cambia risposta), con limiti a tempo, peso e pixel.
"""
import asyncio
import io
import ipaddress
import socket

import aiohttp
from aiohttp.abc import AbstractResolver
from PIL import Image, ImageOps, ImageStat
from yarl import URL

TIMEOUT_S = 8
MAX_BYTES = 5_000_000
MAX_PIXELS = 25_000_000
MAX_REDIRECTS = 3
SIDE = 800                                       # l'Echo la vuole 400x400: di più non serve
FORMATS = ("JPEG", "PNG", "WEBP", "AVIF", "GIF", "BMP", "ICO")
LIGHT, DARK = (236, 236, 236), (44, 44, 44)      # sfondi neutri per i loghi
NAT64 = ipaddress.ip_network("64:ff9b::/96")


def public(ip):
    """Un indirizzo di internet: non di casa, non locale, nemmeno nascosto dentro un IPv6."""
    a = ipaddress.ip_address(ip)
    if a.version == 6:
        inner = a.ipv4_mapped or a.sixtofour or (a.teredo[1] if a.teredo else None)
        if inner is None and a in NAT64:
            inner = ipaddress.ip_address(int(a) & 0xFFFFFFFF)
        if inner is not None:
            return public(inner)
    return a.is_global and not a.is_multicast


class PublicResolver(AbstractResolver):
    """Dà ad aiohttp solo indirizzi controllati: si collega proprio a quelli, senza chiederli di nuovo al DNS."""

    async def resolve(self, host, port=0, family=socket.AF_UNSPEC):
        found = await asyncio.get_running_loop().getaddrinfo(host, port, family=family, type=socket.SOCK_STREAM)
        out = []
        for fam, _, proto, _, addr in found:
            if not public(addr[0]):
                raise ValueError("indirizzo non pubblico")
            out.append({"hostname": host, "host": addr[0], "port": port, "family": fam, "proto": proto,
                        "flags": socket.AI_NUMERICHOST})
        return out

    async def close(self):
        pass


def _check(url: URL):
    """url è quello che aiohttp userà, già normalizzato: controllare il testo di partenza lascerebbe passare ①②⑦.0.0.1."""
    if url.scheme not in ("http", "https") or not url.raw_host:
        raise ValueError("serve un URL http o https")
    try:
        ipaddress.ip_address(url.raw_host)
    except ValueError:
        return                                   # un nome: lo controlla PublicResolver
    if not public(url.raw_host):                 # un indirizzo già scritto: aiohttp non passa dal resolver
        raise ValueError("indirizzo non pubblico")


async def download(url):
    async with asyncio.timeout(TIMEOUT_S):
        conn = aiohttp.TCPConnector(resolver=PublicResolver(), use_dns_cache=False)
        async with aiohttp.ClientSession(connector=conn, auto_decompress=False, trust_env=False,
                                         cookie_jar=aiohttp.DummyCookieJar(),
                                         headers={"Accept": "image/*", "Accept-Encoding": "identity"}) as http:
            url = URL(url)
            for _ in range(MAX_REDIRECTS + 1):
                _check(url)
                async with http.get(url, allow_redirects=False) as r:
                    if r.status in (301, 302, 303, 307, 308):
                        url = url.join(URL(r.headers.get("Location", "")))
                        continue
                    if r.status != 200:
                        raise ValueError(f"HTTP {r.status}")
                    data = bytearray()
                    if (r.content_length or 0) <= MAX_BYTES:
                        async for part in r.content.iter_chunked(65536):
                            data += part
                            if len(data) > MAX_BYTES:
                                break
                        else:
                            return bytes(data)
                    raise ValueError(f"più di {MAX_BYTES // 1_000_000} MB")
            raise ValueError("troppi redirect")


def decode(data, logo=False):
    """Un quadrato RGB: di una copertina il centro (le miniature di YouTube sono 16:9), un logo intero su sfondo neutro."""
    Image.init()
    im = Image.open(io.BytesIO(data), formats=[f for f in FORMATS if f in Image.OPEN])
    if im.width * im.height > MAX_PIXELS:
        raise ValueError(f"troppi pixel ({im.width}x{im.height})")
    im.draft("RGB", (SIDE, SIDE))                # un JPEG grande: lo legge già ridotto
    im = ImageOps.exif_transpose(im)
    if not logo:
        im = ImageOps.fit(im, (min(im.size),) * 2) if im.width != im.height else im
    clear = im.has_transparency_data
    im = im.convert("RGBA" if clear else "RGB")
    im.thumbnail((SIDE, SIDE))
    if not clear and im.width == im.height:
        return im
    mask = im.getchannel("A") if clear else None
    grey = ImageStat.Stat(im.convert("RGB").convert("L"), mask=mask)
    back = DARK if grey.count[0] and grey.mean[0] > 128 else LIGHT       # chiaro sotto un logo scuro, e viceversa
    out = Image.new("RGB", (max(im.size),) * 2, back)
    out.paste(im, ((out.width - im.width) // 2, (out.height - im.height) // 2), mask)
    return out


async def fetch(url, logo=False):
    return await asyncio.to_thread(decode, await download(url), logo)
