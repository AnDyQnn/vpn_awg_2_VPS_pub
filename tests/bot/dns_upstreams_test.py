"""DNS settings: preserve the configured IPv4 resolver pair, not search suffixes."""
import asyncio
import tempfile
from pathlib import Path
import dnsnames
import utils


async def main():
    orig = utils.CONFIGS_DIR
    try:
        with tempfile.TemporaryDirectory() as d:
            utils.CONFIGS_DIR = d
            cases = [
                ("10.13.13.20", "192.0.2.1, 192.0.2.2, example.test"),
                ("10.13.13.21", "192.0.2.3, example.test"),
                ("10.13.13.22", "192.0.2.4, 192.0.2.4, 192.0.2.5"),
                ("10.13.13.23", "example.test, 2001:db8::1"),
            ]
            for i, (ip, dns) in enumerate(cases):
                (Path(d) / f"peer{i}.conf").write_text(f"[Interface]\nAddress = {ip}/32\nDNS = {dns}\n", encoding="utf-8")
            primary, fallbacks = await dnsnames.client_upstreams()
            assert primary == {"10.13.13.20": "192.0.2.1", "10.13.13.21": "192.0.2.3", "10.13.13.22": "192.0.2.4"}, primary
            assert fallbacks == {"10.13.13.20": "192.0.2.2", "10.13.13.22": "192.0.2.5"}, fallbacks
            print("PASS: two configured resolvers, no duplicate, no search suffix, IPv4 only")
    finally:
        utils.CONFIGS_DIR = orig
    print("ВСЁ ПРОШЛО")


asyncio.run(main())
