"""Copertina: indirizzi rifiutati, redirect, limiti, formati e sfondo. Uso: cover_test.py"""
import asyncio, io, os, sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
from aiohttp import web
from PIL import Image

from echobridge import cover
from echobridge.music import track_info

bad = 0


def check(ok, what):
    global bad
    print(("ok   " if ok else "FAIL ") + what); bad += not ok


def png(im, fmt="PNG", **k):
    b = io.BytesIO(); im.save(b, fmt, **k); return b.getvalue()


for ip in ("127.0.0.1", "10.0.0.1", "192.168.178.1", "172.16.0.1", "169.254.169.254", "100.64.0.1", "0.0.0.0", "224.0.0.1", "::1", "fe80::1",
           "fd00::1", "::ffff:192.168.1.1", "2002:c0a8:0101::1", "64:ff9b::c0a8:101", "::"):
    check(not cover.public(ip), f"rifiutato {ip}")
for ip in ("8.8.8.8", "2606:4700::1111", "64:ff9b::808:808"):
    check(cover.public(ip), f"accettato {ip}")


async def why(url):
    try:
        return await cover.download(url)
    except Exception as e:                       # noqa: BLE001
        return str(e) or type(e).__name__


async def net():
    async def hop(r):
        n = int(r.match_info["n"]); raise web.HTTPFound(f"/hop/{n - 1}" if n else "/ok")
    async def private(r): raise web.HTTPFound("http://127.0.0.2:18341/ok")
    async def file(r): raise web.HTTPFound("file:///etc/passwd")
    async def endless(r):
        s = web.StreamResponse(); await s.prepare(r)         # senza Content-Length
        try:
            while True: await s.write(b"x" * 100000)
        except OSError: pass
        return s
    async def slow(r): await asyncio.sleep(3); return web.Response(body=b"tardi")
    async def ok(r): return web.Response(body=b"immagine")
    app = web.Application()
    app.add_routes([web.get("/hop/{n}", hop), web.get("/private", private), web.get("/file", file), web.get("/endless", endless),
                    web.get("/slow", slow), web.get("/ok", ok)])
    run = web.AppRunner(app, shutdown_timeout=0.1); await run.setup(); await web.TCPSite(run, "127.0.0.1", 18341).start()
    base = "http://127.0.0.1:18341"
    for url in (base + "/ok", "http://localhost:18341/ok", "http://[::1]:18341/ok", "http://[::ffff:127.0.0.1]:18341/ok",
                "http://①②⑦.0.0.1:18341/ok", "http://0x7f.1:18341/ok"):
        check("indirizzo non pubblico" in str(await why(url)), f"rifiutato {url}")
    for url in ("http://2130706433:18341/ok", "http://0177.0.0.1:18341/ok", "http://127.1:18341/ok"):
        check("not a canonical" in str(await why(url)) or "indirizzo non pubblico" in str(await why(url)), f"rifiutato {url}")
    for url in ("file:///etc/passwd", "ftp://example.com/x", "ciao", ""):
        check("http o https" in str(await why(url)), f"rifiutato {url!r}")
    real = cover.public
    cover.public = lambda ip: ip == "127.0.0.1" or real(ip)              # da qui il server di prova vale come pubblico
    check(await why(base + "/hop/2") == b"immagine", "3 redirect: sì")
    check(await why(base + "/hop/3") == "troppi redirect", "4 redirect: no")
    check(await why(base + "/private") == "indirizzo non pubblico", "redirect verso un indirizzo privato: no")
    check("http o https" in str(await why(base + "/file")), "redirect verso un file: no")
    check("più di 5 MB" in str(await why(base + "/endless")), "troppo grande senza dirlo: no")
    cover.TIMEOUT_S = 0.5
    check(await why(base + "/slow") == "TimeoutError", "troppo lenta: no")
    await run.cleanup()

asyncio.run(net())

wide = Image.new("RGB", (640, 360), (250, 220, 0)); wide.paste((200, 30, 30), (140, 0, 500, 360))
for fmt in ("PNG", "JPEG", "WEBP", "GIF"):
    im = cover.decode(png(wide, fmt)); p = im.getpixel((5, 180))
    check(im.mode == "RGB" and im.size == (360, 360) and p[0] > 150 and p[1] < 80, f"{fmt} 16:9: solo il centro ({im.size}, {p})")
im = cover.decode(png(wide), logo=True)
check(im.size == (640, 640) and im.getpixel((5, 5)) in (cover.LIGHT, cover.DARK) and im.getpixel((5, 320)) == (250, 220, 0), "logo largo: intero, su sfondo neutro")
for color, back in (((10, 10, 10, 255), cover.LIGHT), ((250, 250, 250, 255), cover.DARK)):
    logo = Image.new("RGBA", (200, 200), (0, 0, 0, 0)); logo.paste(color, (50, 50, 150, 150)); im = cover.decode(png(logo), logo=True)
    check(im.mode == "RGB" and im.getpixel((5, 5)) == back and im.getpixel((100, 100)) == color[:3], f"logo trasparente {color[:3]}: si vede")
check(cover.decode(png(Image.new("RGBA", (50, 50), (0, 0, 0, 0)))).size == (50, 50), "immagine tutta trasparente")
check(max(cover.decode(png(Image.new("RGB", (4000, 4000)), "JPEG")).size) <= cover.SIDE, "grande: ridotta")
for data, what in ((png(Image.new("1", (6000, 5000))), "troppi pixel"), (b"<svg xmlns='http://www.w3.org/2000/svg'/>", "SVG"), (b"", "vuota"), (png(wide)[:500], "troncata")):
    try:
        cover.decode(data); check(False, f"{what}: rifiutata")
    except Exception as e:                       # noqa: BLE001
        check(True, f"{what}: rifiutata ({type(e).__name__})")

check(track_info({"artist": " A ", "album": "", "image": None, "duration": "12.5"}) == {"artist": "A", "duration": 12.5}, "campi: i vuoti non ci sono")
for d in (-1, 0, "x", float("nan"), float("inf"), [3], None):
    check(track_info({"duration": d, "artist": 3}) == {}, f"durata non valida: {d!r}")
print("COPERTINA OK" if not bad else f"FALLITI: {bad}"); sys.exit(bool(bad))
