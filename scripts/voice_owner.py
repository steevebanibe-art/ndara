"""What the owner of the voice line can do once a caller has hung up.

    python scripts/voice_owner.py words                  open answers that nobody has read yet
    python scripts/voice_owner.py show c_2222abcd        let the results quote this call
    python scripts/voice_owner.py erase c_2222abcd       delete its answers, take it off the page

A call has a public reference, which begins with c_: the page gives it under "Your words". Read an
answer before you show it. The masks hide numbers and addresses, but they do not find every name,
nor what a caller says about someone else.

The script talks to the running server, at NDARA_PUBLIC_URL or at the address given with --url. It
reads NDARA_ADMIN_TOKEN from the environment, the same as on the server. The token is never an
argument: other programs can read the command line.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import urllib.error
import urllib.request
from collections.abc import Mapping
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from ndara.console import setup as setup_console  # noqa: E402

HEADER = "X-NDARA-Admin-Token"
HOME = "http://127.0.0.1:7860"
_REFERENCE = re.compile(r"c_[a-z0-9]{4,20}")


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """The token must not follow a redirection to another site."""

    def redirect_request(self, *_: Any, **__: Any) -> None:
        return None


def ask(url: str, path: str, method: str, token: str) -> dict[str, Any]:
    """One request to the server. Exits with a clear message when it says no."""
    request = urllib.request.Request(url.rstrip("/") + "/api/owner" + path, method=method,
                                     headers={HEADER: token},
                                     data=b"" if method == "POST" else None)
    try:
        with urllib.request.build_opener(_NoRedirect).open(request, timeout=20) as answer:
            return json.loads(answer.read())
    except urllib.error.HTTPError as error:
        reason = error.read(300).decode("utf-8", "replace").strip()
        sys.exit(f"The server refused ({error.code}): {reason or error.reason}")
    except (urllib.error.URLError, TimeoutError, ValueError) as error:
        sys.exit(f"No answer from {url}: {getattr(error, 'reason', error)}")


def address(given: str, env: Mapping[str, str]) -> str:
    """Where the server is. The token only travels encrypted, or inside this computer."""
    url = given or env.get("NDARA_PUBLIC_URL", "").strip() or HOME
    parts = urlsplit(url)
    at_home = parts.hostname in ("127.0.0.1", "localhost", "::1")
    if not parts.hostname or parts.scheme != "https" and not (parts.scheme == "http" and at_home):
        sys.exit("The address of the server must begin with https://")
    return url


def main(arguments: list[str] | None = None, env: Mapping[str, str] = os.environ) -> int:
    setup_console()
    parser = argparse.ArgumentParser(
        description=__doc__.split("\n", 1)[0],
        epilog="The token is read from NDARA_ADMIN_TOKEN, never from the command line.")
    parser.add_argument("what", choices=("words", "show", "erase"))
    parser.add_argument("call", nargs="?", default="", help="public reference, such as c_2222abcd")
    parser.add_argument("--url", default="", help=f"default: NDARA_PUBLIC_URL, or {HOME}")
    options = parser.parse_args(arguments)
    if options.what != "words" and not _REFERENCE.fullmatch(options.call):
        parser.error("give the reference of the call: it begins with c_")
    token = env.get("NDARA_ADMIN_TOKEN", "").strip()
    if not token:
        sys.exit("Set NDARA_ADMIN_TOKEN first, with the same value as on the server.")
    url = address(options.url, env)

    if options.what == "words":
        waiting = ask(url, "/words", "GET", token)["waiting"]
        for one in waiting:
            print(f"{one['call'] or '(no reference)'}  {one['at'][:16]}  {one['step_id']}: "
                  f"{one['words']}")
        print(f"{len(waiting)} to read." if waiting else "Nothing to read.")
        return 0
    done = ask(url, f"/calls/{options.call}/{options.what}", "POST", token)
    if options.what == "show":
        print(f"The results may now quote {options.call}.")
    elif done["erased"]:
        print(f"{options.call} is erased, and no longer on the page.")
    else:
        print(f"{options.call} is in progress. It has left the page, and its answers will be "
              "deleted when it is over.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
