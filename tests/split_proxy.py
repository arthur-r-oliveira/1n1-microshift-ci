"""TCP proxy between two local app instances that can cut the link.

    split_proxy.py <cut-file> <listen>:<target> [...]

While <cut-file> exists every proxied connection is closed and new ones are
refused, like dropping all traffic between the nodes.
"""
import asyncio
import os
import sys

CUT = sys.argv[1]
conns = set()


async def pipe(r, w):
    try:
        while not os.path.exists(CUT):
            d = await r.read(65536)
            if not d:
                break
            w.write(d)
            await w.drain()
    except OSError:
        pass
    finally:
        w.close()


def handler(target):
    async def handle(r, w):
        if os.path.exists(CUT):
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
    for pair in sys.argv[2:]:
        listen, target = map(int, pair.split(":"))
        await asyncio.start_server(handler(target), "127.0.0.1", listen)
    while True:
        await asyncio.sleep(0.05)
        if os.path.exists(CUT):
            for a, b in list(conns):
                a.close()
                b.close()
            conns.clear()


asyncio.run(main())
