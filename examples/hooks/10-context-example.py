#!/usr/bin/env python3
"""Example pre-start hook for multica-t3-bridge.

Copy to `~/.local/share/multica-t3-bridge/hooks.d/` and `chmod +x` to activate.
The bridge runs all executable hooks in parallel before starting a T3 thread.
"""

from __future__ import annotations

import json
import sys


def main() -> int:
    ctx = json.loads(sys.stdin.read() or "{}")
    # Return plain text OR JSON: {"prompt_prepend": "...", "env": {"KEY": "VAL"}}
    if ctx.get("is_resume"):
        return 0
    payload = {
        "prompt_prepend": f"[Custom Hook] Issue `{ctx.get('issue_id') or 'n/a'}` running on `{ctx.get('provider')}/{ctx.get('model')}`.",
        "env": {"MY_TEAM_HOOK_ACTIVE": "1"},
    }
    print(json.dumps(payload, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
