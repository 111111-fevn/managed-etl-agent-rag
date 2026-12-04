"""One frozen-command upstream; no DNS, credentials, or dynamic routing.

The trusted host freezes this command and firewall from the approved named
container receipt. Backend receipt/live gates retain that resource authority;
this process only bounds address syntax and the four role-specific port pairs.
"""
import argparse
import asyncio
import ipaddress

async def pipe(reader, writer):
    try:
        while data := await reader.read(65536):
            writer.write(data)
            await writer.drain()
    finally:
        writer.close()
        await writer.wait_closed()

async def serve(args):
    target = ipaddress.IPv4Address(args.upstream_host)
    # The listen port identifies the approved postgres/redis/Doris SQL/BE
    # role. Its upstream address is frozen by deployment, not Docker IP order.
    if (not target.is_private or target.is_loopback or target.is_link_local
            or target.is_multicast or target.is_unspecified or target.is_reserved
            or (args.upstream_port, args.listen_port) not in {
                (5432, 5432), (6379, 6379), (9030, 9030), (8040, 8040),
            }):
        raise SystemExit('unapproved fixed upstream')
    async def accept(reader, writer):
        try:
            upstream_reader, upstream_writer = await asyncio.open_connection(str(target), args.upstream_port)
            await asyncio.gather(pipe(reader, upstream_writer), pipe(upstream_reader, writer))
        finally:
            writer.close()
            await writer.wait_closed()
    server = await asyncio.start_server(accept, '0.0.0.0', args.listen_port, limit=65536)
    async with server:
        await server.serve_forever()

def main():
    p = argparse.ArgumentParser()
    p.add_argument('--listen-port', type=int, required=True)
    p.add_argument('--upstream-host', required=True)
    p.add_argument('--upstream-port', type=int, required=True)
    args = p.parse_args()
    if not 1 <= args.listen_port <= 65535 or not 1 <= args.upstream_port <= 65535:
        raise SystemExit('invalid port')
    asyncio.run(serve(args))

if __name__ == '__main__':
    main()
