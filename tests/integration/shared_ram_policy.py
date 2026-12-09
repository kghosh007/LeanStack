"""Exercise automatic RAM admission on the guarded Gate 5 mixed guest."""

import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
import time


def main():
    subprocess.run(["bash", str(Path(__file__).with_name("guard.sh")),
                    os.environ["LEANSTACK_EXPECTED_MACHINE_ID"], os.environ["LEANSTACK_ORIGIN_MACHINE_ID"]], check=True)
    config = Path("/etc/lsctl/shared-php.conf")
    receipt = Path("/var/lib/ls-shared-php/allowance.json")
    original = config.read_bytes()
    assert not config.is_symlink() and config.stat().st_uid == 0 and config.stat().st_mode & 0o077 == 0
    assert original.splitlines().count(b"tenant_fpm_mib=720") == 1

    def request(size):
        with tempfile.TemporaryDirectory(dir=config.parent) as directory:
            staged = Path(directory) / config.name
            with staged.open("xb") as stream:
                os.fchmod(stream.fileno(), config.stat().st_mode & 0o777)
                stream.write(original.replace(b"tenant_fpm_mib=720", f"tenant_fpm_mib={size}".encode()))
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(staged, config)

    def wait_for(predicate):
        deadline = time.monotonic() + 80
        while not predicate():
            if time.monotonic() >= deadline:
                raise AssertionError("Policy reconciliation missed its deadline")
            time.sleep(0.25)

    def admitted(size):
        return receipt.is_file() and json.loads(receipt.read_bytes()) == {"bytes": size * 1024**2}

    def origins():
        for domain, route in (("g5-wordpress.example.test", "/wp/v2/types/post"),
                              ("g5-retry.example.test", "/wc/store/v1/products"),
                              ("dedicated.example.test", "/wp/v2/types/post")):
            body = subprocess.check_output(["curl", "-ksSf", "--max-time", "20", "--noproxy", "*",
                                            "--resolve", f"{domain}:443:127.0.0.1", f"https://{domain}/?rest_route={route}"])
            assert isinstance(json.loads(body), list) if "wc/" in route else json.loads(body)["slug"] == "post"

    wait_for(lambda: admitted(720))
    try:
        request(1024)
        wait_for(lambda: admitted(1024))
        origins()
        old = receipt.stat().st_ino
        start = str(int(time.time()))
        request(16384)

        def refused():
            log = subprocess.check_output(["journalctl", "-u", "ls-shared-php-policy", "--since", "@" + start,
                                           "--no-pager", "-o", "cat"], text=True)
            return re.search(r"Shared PHP increase refused\. Deficit (\d+) bytes\. Retained 1073741824 bytes", log)

        wait_for(refused)
        deficit = int(refused()[1])
        subprocess.run(["systemctl", "restart", "ls-shared-php.service"], check=True)
        origins()
        assert receipt.stat().st_ino == old and admitted(1024)
        print(json.dumps({"accepted_mib": 1024, "refused_mib": 16384, "deficit_bytes": deficit,
                          "retained_after_restart_mib": 1024, "origins": 3}), flush=True)
    finally:
        request(720)
        wait_for(lambda: admitted(720))
        assert config.read_bytes() == original


if __name__ == "__main__":
    main()
