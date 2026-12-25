"""Calls to Seerr's own API."""
from __future__ import annotations

import re


def update_seerr_issue_status(seerr_url: str, api_key: str, seerr_issue_id: str, status: str) -> bool:
    """Sync a status change back to Seerr (the reverse of the webhook path -
    Seerr resolving an issue already flows into Debugarr; this is what makes
    !bug fixed/reopen flow the other way). `status` is Seerr's own "resolved"
    or "open". Best-effort: failures are logged, never raised, since this
    should never block the local status change from taking effect.
    """
    if not seerr_url or not api_key or not seerr_issue_id:
        return False
    if not re.fullmatch(r"[0-9]{1,12}", str(seerr_issue_id)) or status not in ("resolved", "open"):
        print("Seerr sync skipped: the stored issue id is not a Seerr issue number")
        return False
    try:
        import requests
        resp = requests.post(
            f"{seerr_url}/api/v1/issue/{seerr_issue_id}/{status}",
            headers={"X-Api-Key": api_key},
            timeout=10,
        )
        resp.raise_for_status()
        return True
    except Exception as exc:
        print(f"Failed to update Seerr issue {seerr_issue_id} to '{status}': {exc}")
        return False
