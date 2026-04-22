"""Auth abstraction with the three-stage fallback pattern.

Stage 1 — Token / basic auth (preferred). Zero interactivity.
Stage 2 — Saved session cookies on disk. Refresh only when expired.
Stage 3 — Playwright headless SSO with MFA (the "sign-on hack"). Interactive;
          used only when stages 1 and 2 fail or aren't configured.

This matches the pattern used by the TradeRisk MCP server for Splunk and
ServiceNow, but is generalised to any backend.

Design choices for small local models and WSL:
- Stage 3 is **opt-in** via env flag. Small models shouldn't be the thing that
  triggers a browser popup — you should refresh cookies manually during a known-
  attended window (ops cron at 9am weekdays, for example).
- Cookies are persisted to data/cookies/<backend>.json as a `requests`-friendly
  dict so a reload is one line.
- Playwright context is always cleaned up in `finally` — no leaked browser
  processes locking the profile directory.
- A hard timeout guards the MFA wait — if the user doesn't approve on their
  phone within N seconds, we bail cleanly with a helpful error.
"""

from __future__ import annotations

import json
import os
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

import requests

from mcp_servers._common import env, env_int, get_logger

PROJECT_ROOT = Path(__file__).resolve().parent.parent
COOKIE_DIR = PROJECT_ROOT / "data" / "cookies"
COOKIE_DIR.mkdir(parents=True, exist_ok=True)


# ---------------------------------------------------------------------------
# Cookie persistence
# ---------------------------------------------------------------------------
@dataclass
class CookieBundle:
    cookies: Dict[str, str]
    stored_at: float      # epoch seconds
    extras: Dict[str, Any]  # backend-specific bits like SN's g_ck

    @property
    def age_seconds(self) -> float:
        return time.time() - self.stored_at

    def to_jar(self) -> requests.cookies.RequestsCookieJar:
        jar = requests.cookies.RequestsCookieJar()
        for k, v in self.cookies.items():
            jar.set(k, v)
        return jar

    def to_dict(self) -> Dict[str, Any]:
        return {
            "cookies": self.cookies,
            "stored_at": self.stored_at,
            "extras": self.extras,
        }

    @staticmethod
    def from_dict(d: Dict[str, Any]) -> "CookieBundle":
        return CookieBundle(
            cookies=d.get("cookies", {}),
            stored_at=float(d.get("stored_at", 0)),
            extras=d.get("extras", {}),
        )


def cookie_path(backend: str) -> Path:
    return COOKIE_DIR / f"{backend}.json"


def load_cookies(backend: str) -> Optional[CookieBundle]:
    path = cookie_path(backend)
    if not path.exists():
        return None
    try:
        return CookieBundle.from_dict(json.loads(path.read_text()))
    except Exception:  # noqa: BLE001
        return None


def save_cookies(backend: str, jar_or_dict, extras: Optional[Dict[str, Any]] = None) -> None:
    if isinstance(jar_or_dict, dict):
        cookies = jar_or_dict
    else:
        cookies = {c.name: c.value for c in jar_or_dict}
    bundle = CookieBundle(
        cookies=cookies,
        stored_at=time.time(),
        extras=extras or {},
    )
    cookie_path(backend).write_text(json.dumps(bundle.to_dict(), indent=2))


def wipe_cookies(backend: str) -> None:
    cookie_path(backend).unlink(missing_ok=True)


# ---------------------------------------------------------------------------
# Generic auth session — composes the three stages
# ---------------------------------------------------------------------------
class AuthSession:
    """A requests.Session-like holder that auto-picks an auth path.

    Consumer backends (splunk_server.py, servicenow_server.py) instantiate this
    with their backend name + stage-3 helper, then use `.session` for HTTP.
    """

    def __init__(
        self,
        backend: str,
        *,
        token: Optional[str] = None,
        basic_auth: Optional[Tuple[str, str]] = None,
        cookie_ttl_seconds: int = 3600 * 8,   # 8h default
        playwright_login_fn: Optional[Callable[[], Tuple[Dict[str, str], Dict[str, Any]]]] = None,
        playwright_enabled_env: Optional[str] = None,
    ):
        self.backend = backend
        self.log = get_logger(f"auth-{backend}")
        self.token = token
        self.basic_auth = basic_auth
        self.cookie_ttl = cookie_ttl_seconds
        self.playwright_fn = playwright_login_fn
        self.playwright_env = playwright_enabled_env
        self.bundle: Optional[CookieBundle] = None
        self.session = requests.Session()
        self._ensure_authed()

    # ---------- internal -----------------------------------------------------
    def _ensure_authed(self) -> None:
        # Stage 1: token / basic auth — always applies if given
        if self.token:
            self.session.headers["Authorization"] = self._format_token(self.token)
            self.log.info("auth stage 1 (token)")
            return
        if self.basic_auth:
            self.session.auth = self.basic_auth
            self.log.info("auth stage 1 (basic)")
            return

        # Stage 2: saved cookies
        bundle = load_cookies(self.backend)
        if bundle and bundle.age_seconds < self.cookie_ttl:
            self.session.cookies = bundle.to_jar()
            self.bundle = bundle
            self.log.info(
                "auth stage 2 (cookies age=%dm)", int(bundle.age_seconds / 60)
            )
            return
        if bundle:
            self.log.warning(
                "cookies for %s expired (%.1fh old); will try stage 3",
                self.backend,
                bundle.age_seconds / 3600,
            )

        # Stage 3: Playwright SSO — opt-in
        if self.playwright_fn and self._playwright_allowed():
            self.log.warning("auth stage 3 (Playwright SSO)")
            cookies, extras = self.playwright_fn()
            save_cookies(self.backend, cookies, extras)
            self.session.cookies = requests.cookies.cookiejar_from_dict(cookies)
            self.bundle = CookieBundle(cookies, time.time(), extras)
            return

        # No auth configured
        raise RuntimeError(
            f"No viable auth path for '{self.backend}'. "
            f"Set a token/basic-auth env var, or enable {self.playwright_env} "
            f"and have a refresh helper ready."
        )

    def _playwright_allowed(self) -> bool:
        if not self.playwright_env:
            return False
        return (env(self.playwright_env, "false") or "false").lower() in {"1", "true", "yes"}

    def _format_token(self, tok: str) -> str:
        return tok if tok.lower().startswith("bearer ") else f"Bearer {tok}"

    # ---------- public -------------------------------------------------------
    def extra(self, key: str) -> Optional[Any]:
        """Pull a backend-specific extra from the cookie bundle (e.g. SN's g_ck)."""
        return (self.bundle.extras.get(key) if self.bundle else None)

    def invalidate(self) -> None:
        """Call this on a 401/403 to force re-auth on next request."""
        self.bundle = None
        wipe_cookies(self.backend)
        self._ensure_authed()


# ---------------------------------------------------------------------------
# Playwright helpers — the "sign-on hack"
# ---------------------------------------------------------------------------
def playwright_microsoft_sso(
    target_url: str,
    success_url_fragment: str,
    mfa_timeout_seconds: int = 60,
    extra_cookies_filter: Optional[List[str]] = None,
    extract_from_page: Optional[Dict[str, str]] = None,
) -> Tuple[Dict[str, str], Dict[str, Any]]:
    """Headless Microsoft SSO flow that waits for the user to approve MFA.

    Args:
        target_url: the protected URL to navigate to (triggers the SSO redirect).
        success_url_fragment: a substring of the URL we expect post-login.
        mfa_timeout_seconds: hard cap on how long we wait for MFA approval.
        extra_cookies_filter: if provided, only save cookies matching these names.
        extract_from_page: dict of `{output_key: JS_expression}` — values are
            evaluated in the page context after login and stored as extras
            (e.g., {"g_ck": "window.g_ck"} for ServiceNow CSRF token).

    Returns:
        (cookies_dict, extras_dict)

    Environment:
        PLAYWRIGHT_HEADLESS=true/false  (default true; set false for debugging)

    Raises:
        RuntimeError on timeout or Playwright failure. Browser context is
        always cleaned up via `finally`.
    """
    try:
        from playwright.sync_api import sync_playwright  # type: ignore
    except ImportError as exc:
        raise RuntimeError(
            "playwright is not installed. "
            "`pip install playwright && playwright install chromium`"
        ) from exc

    headless = (env("PLAYWRIGHT_HEADLESS", "true") or "true").lower() != "false"
    log = get_logger("auth-playwright")

    browser = None
    try:
        pw = sync_playwright().start()
        try:
            browser = pw.chromium.launch(headless=headless)
            context = browser.new_context()
            page = context.new_page()

            log.info("navigating to %s", target_url)
            page.goto(target_url, wait_until="domcontentloaded")

            # Wait for SSO completion by watching the URL
            deadline = time.time() + mfa_timeout_seconds
            log.warning(
                "waiting up to %ds for MFA approval (check your phone)",
                mfa_timeout_seconds,
            )
            while time.time() < deadline:
                current = page.url
                if success_url_fragment in current:
                    log.info("SSO success, URL=%s", current)
                    break
                page.wait_for_timeout(1000)
            else:
                raise RuntimeError(
                    f"MFA timeout after {mfa_timeout_seconds}s — user did not "
                    f"complete Microsoft approval"
                )

            cookies = {c["name"]: c["value"] for c in context.cookies()}
            if extra_cookies_filter:
                cookies = {k: v for k, v in cookies.items() if k in extra_cookies_filter}

            extras: Dict[str, Any] = {}
            if extract_from_page:
                for key, js in extract_from_page.items():
                    try:
                        extras[key] = page.evaluate(js)
                    except Exception as exc:  # noqa: BLE001
                        log.warning("could not evaluate %s: %s", js, exc)

            return cookies, extras
        finally:
            if browser:
                try:
                    browser.close()
                except Exception:  # noqa: BLE001
                    pass
            pw.stop()
    except Exception as exc:
        if browser:
            try:
                browser.close()
            except Exception:  # noqa: BLE001
                pass
        raise RuntimeError(f"Playwright SSO failed: {exc}") from exc


# ---------------------------------------------------------------------------
# Specialised helpers
# ---------------------------------------------------------------------------
def build_splunk_auth() -> AuthSession:
    """Auth for Splunk: prefer token, then cookies, then SSO."""
    token = env("SPLUNK_TOKEN")
    basic = None
    if not token:
        u, p = env("SPLUNK_USERNAME"), env("SPLUNK_PASSWORD")
        if u and p:
            basic = (u, p)

    def _pw():
        base = env("SPLUNK_HOST", required=True)
        return playwright_microsoft_sso(
            target_url=base.rstrip("/"),
            success_url_fragment="app/launcher",
            mfa_timeout_seconds=env_int("PLAYWRIGHT_MFA_TIMEOUT", 60),
        )

    return AuthSession(
        backend="splunk",
        token=token,
        basic_auth=basic,
        cookie_ttl_seconds=env_int("SPLUNK_COOKIE_TTL_SEC", 8 * 3600),
        playwright_login_fn=_pw,
        playwright_enabled_env="SPLUNK_USE_SSO_FALLBACK",
    )


def build_servicenow_auth() -> AuthSession:
    """Auth for ServiceNow. Extras carry g_ck CSRF token for write calls."""
    token = env("SERVICENOW_TOKEN")
    basic = None
    if not token:
        u, p = env("SERVICENOW_USERNAME"), env("SERVICENOW_PASSWORD")
        if u and p:
            basic = (u, p)

    def _pw():
        base = env("SERVICENOW_INSTANCE_URL", required=True)
        return playwright_microsoft_sso(
            target_url=base.rstrip("/") + "/nav_to.do?uri=incident_list.do",
            success_url_fragment="nav_to.do",
            mfa_timeout_seconds=env_int("PLAYWRIGHT_MFA_TIMEOUT", 60),
            extract_from_page={"g_ck": "window.g_ck"},
        )

    return AuthSession(
        backend="servicenow",
        token=token,
        basic_auth=basic,
        cookie_ttl_seconds=env_int("SERVICENOW_COOKIE_TTL_SEC", 30 * 60),  # SNow sessions expire fast
        playwright_login_fn=_pw,
        playwright_enabled_env="SERVICENOW_USE_SSO_FALLBACK",
    )
