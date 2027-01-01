"""TCP proxy between two local app instances that can cut the link.

    split_proxy.py [--blackhole] <cut-file> <listen>:<target> [...]

While <cut-file> exists the link is cut. By default every proxied connection
is closed and new ones are refused, like dropping all traffic between the
nodes. With --blackhole nothing is closed: bytes are held, as on a link that
went down silently (no FIN, no RST), and flow again once the file is removed.
Detecting that needs a timeout, which is what a client failover has to do.
"""
import asyncio
import os
import sys

args = sys.argv[1:]
BLACKHOLE = args[:1] == ["--blackhole"]
if BLACKHOLE:
    args = args[1:]
CUT = args[0]
conns = set()


async def pipe(r, w):
    try:
        while BLACKHOLE or not os.path.exists(CUT):
            try:
                d = await asyncio.wait_for(r.read(65536), 0.05)
            except asyncio.TimeoutError:
                continue
            if not d:
                break
            while BLACKHOLE and os.path.exists(CUT):
                await asyncio.sleep(0.02)  # hold the bytes while the link is down
            w.write(d)
            await w.drain()
    except OSError:
        pass
    finally:
        w.close()


def handler(target):
    async def handle(r, w):
        if os.path.exists(CUT) and not BLACKHOLE:
            w.close()
            return
        try:
            ur, uw = await asyncio.open_connection("127.0.0.1", target)
        except OSError:
            w.close()
            return
        conns.add((w, uw))
        await asyncio.gather(pipe(r, uw), pipe(ur, w))
    return handle


async def main():
    for pair in args[1:]:
        listen, target = map(int, pair.split(":"))
        await asyncio.start_server(handler(target), "127.0.0.1", listen)
    while True:
        await asyncio.sleep(0.05)
        if os.path.exists(CUT) and not BLACKHOLE:
            for a, b in list(conns):
                a.close()
                b.close()
            conns.clear()


asyncio.run(main())
