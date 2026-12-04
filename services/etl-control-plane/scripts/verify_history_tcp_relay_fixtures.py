"""Exercise the actual relay CLI before socket creation; no network or L2 claim."""
import io
import sys
from contextlib import redirect_stderr
from unittest.mock import AsyncMock, patch

from history_tcp_relay import main


class ListenerReached(Exception):
    pass


def cli(host, upstream_port=9030, listen_port=9030, extra=()):
    argv = ['history_tcp_relay.py', '--listen-port', str(listen_port),
            '--upstream-host', host, '--upstream-port', str(upstream_port), *extra]
    listener = AsyncMock(side_effect=ListenerReached)
    connector = AsyncMock()
    with patch.object(sys, 'argv', argv), \
            patch('history_tcp_relay.asyncio.start_server', listener), \
            patch('history_tcp_relay.asyncio.open_connection', connector), redirect_stderr(io.StringIO()):
        try:
            main()
        except ListenerReached:
            listener.assert_awaited_once()
            connector.assert_not_awaited()
            return True
        except (SystemExit, ValueError):
            listener.assert_not_awaited()
            connector.assert_not_awaited()
            return False
    raise AssertionError('relay entrypoint returned without validation or listener')


def run():
    # This frozen command comes from the trusted named Doris receipt; Docker
    # assigned .5 instead of the former .6. No socket is opened by this fixture.
    assert cli('172.19.0.5'), 'approved Doris command must reach listener creation'
    assert cli('172.19.0.6')
    for host, port in (('172.19.0.2', 5432), ('172.19.0.3', 6379),
                       ('172.20.0.10', 8040)):
        assert cli(host, port, port)
    for host in ('8.8.8.8', '127.0.0.1', '169.254.169.254', '0.0.0.0',
                 '224.0.0.1', '255.255.255.255', '::1', 'fc00::1', '', 'doris.local'):
        assert not cli(host), 'unapproved address reached listener: ' + host
    for upstream_port, listen_port in ((9031, 9030), (9030, 9031), (5432, 9030),
                                       (9030, 8040), (80, 80), (0, 0), (65536, 65536)):
        assert not cli('172.19.0.5', upstream_port, listen_port)
    assert not cli('172.19.0.5', extra=('--role', 'unapproved'))
    print('PASS relay CLI trusted Doris .5 and approved role ports; invalid addresses/ports denied; no sockets; real_l2_claim=false')


if __name__ == '__main__':
    run()
