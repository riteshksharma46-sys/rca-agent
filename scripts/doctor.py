"""Doctor — pre-flight and connectivity check for the RCA agent.

Usage:
    python scripts/doctor.py          # all checks
    python scripts/doctor.py --quick  # skip slow network checks
    python scripts/doctor.py --json   # machine-readable
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import socket
import sys
from pathlib import Path
from typing import Any, Callable, Dict, List, Tuple
from urllib.parse import urlparse

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))


def _dotenv():
    try:
        from dotenv import load_dotenv

        env_path = PROJECT_ROOT / ".env"
        if env_path.exists():
            load_dotenv(env_path)
    except ImportError:
        pass


_dotenv()


COLOR = sys.stdout.isatty()
def c_red(s):    return f"\033[31m{s}\033[0m" if COLOR else s
def c_green(s):  return f"\033[32m{s}\033[0m" if COLOR else s
def c_yellow(s): return f"\033[33m{s}\033[0m" if COLOR else s


Check = Tuple[str, Callable[[], Tuple[str, str]]]  # (name, fn → (status, detail))


# ---------------------------------------------------------------- checks
def check_python_version() -> Tuple[str, str]:
    if sys.version_info < (3, 10):
        return "FAIL", f"Python {sys.version.split()[0]} is too old (need 3.10+)"
    return "OK", sys.version.split()[0]


def check_env_file() -> Tuple[str, str]:
    env_path = PROJECT_ROOT / ".env"
    if not env_path.exists():
        return "FAIL", "No .env — run `cp .env.example .env` and fill in credentials"
    return "OK", str(env_path)


def check_config_yaml() -> Tuple[str, str]:
    try:
        from agent.config import load_config

        cfg = load_config()
        return "OK", f"llm.context_window={cfg['llm']['context_window']}"
    except Exception as exc:  # noqa: BLE001
        return "FAIL", f"{type(exc).__name__}: {exc}"


def check_directories() -> Tuple[str, str]:
    needed = ["data/chroma", "data/repos", "data/cookies", "logs/audit"]
    missing = [d for d in needed if not (PROJECT_ROOT / d).is_dir()]
    if missing:
        return "FAIL", f"Missing: {missing} — run ./setup.sh"
    return "OK", "all directories present"


def check_dep_imports() -> Tuple[str, str]:
    missing: List[str] = []
    for mod in (
        "yaml",
        "requests",
        "chromadb",
        "sentence_transformers",
        "streamlit",
        "mcp",
        "loguru",
    ):
        try:
            __import__(mod)
        except ImportError:
            missing.append(mod)
    if missing:
        return "FAIL", f"Missing packages: {missing} — run `pip install -r requirements.txt`"
    return "OK", "core deps importable"


def check_llama_server() -> Tuple[str, str]:
    try:
        import requests

        url = os.environ.get("LLAMA_BASE_URL", "http://127.0.0.1:8080")
        r = requests.get(f"{url}/v1/models", timeout=3)
        if r.status_code == 200:
            return "OK", f"{url} returned {len(r.json().get('data', []))} models"
        return "WARN", f"{url} returned HTTP {r.status_code}"
    except Exception as exc:  # noqa: BLE001
        return "WARN", f"unreachable: {exc} — start llama-server before running the agent"


def check_tcp(name: str, env_var: str, default_port: int) -> Tuple[str, str]:
    raw = os.environ.get(env_var)
    if not raw:
        return "SKIP", f"{env_var} not set"
    try:
        p = urlparse(raw if "://" in raw else f"https://{raw}")
        host = p.hostname
        port = p.port or default_port
        if not host:
            return "WARN", f"could not parse host from {env_var}={raw}"
        with socket.create_connection((host, port), timeout=3):
            return "OK", f"{host}:{port} reachable"
    except Exception as exc:  # noqa: BLE001
        return "WARN", f"{raw}: {exc}"


def check_splunk_tcp() -> Tuple[str, str]:
    return check_tcp("Splunk", "SPLUNK_HOST", 8089)


def check_servicenow_tcp() -> Tuple[str, str]:
    return check_tcp("ServiceNow", "SERVICENOW_INSTANCE_URL", 443)


def check_bitbucket_tcp() -> Tuple[str, str]:
    return check_tcp("Bitbucket", "BITBUCKET_BASE_URL", 443)


def check_jira_tcp() -> Tuple[str, str]:
    return check_tcp("Jira", "JIRA_BASE_URL", 443)


def check_confluence_tcp() -> Tuple[str, str]:
    return check_tcp("Confluence", "CONFLUENCE_BASE_URL", 443)


def check_jenkins_tcp() -> Tuple[str, str]:
    return check_tcp("Jenkins", "JENKINS_BASE_URL", 443)


def check_playwright_optional() -> Tuple[str, str]:
    try:
        import playwright  # noqa: F401
        return "OK", "playwright importable (SSO cookie-fallback available)"
    except ImportError:
        return "SKIP", "playwright not installed (optional) — `pip install playwright && playwright install chromium` to enable SSO fallback"


def check_mcp_servers_exist() -> Tuple[str, str]:
    servers = [
        "mcp_servers/bitbucket_server.py",
        "mcp_servers/splunk_server.py",
        "mcp_servers/servicenow_server.py",
        "mcp_servers/jira_server.py",
        "mcp_servers/confluence_server.py",
        "mcp_servers/jenkins_server.py",
    ]
    missing = [s for s in servers if not (PROJECT_ROOT / s).exists()]
    if missing:
        return "FAIL", f"missing: {missing}"
    return "OK", f"{len(servers)} server scripts present"


# ---------------------------------------------------------------- runner
CHECKS_QUICK: List[Check] = [
    ("python-version", check_python_version),
    ("env-file", check_env_file),
    ("config-yaml", check_config_yaml),
    ("directories", check_directories),
    ("dependencies", check_dep_imports),
    ("mcp-servers", check_mcp_servers_exist),
    ("playwright-optional", check_playwright_optional),
]

CHECKS_FULL: List[Check] = CHECKS_QUICK + [
    ("llama-server", check_llama_server),
    ("splunk-tcp", check_splunk_tcp),
    ("servicenow-tcp", check_servicenow_tcp),
    ("bitbucket-tcp", check_bitbucket_tcp),
    ("jira-tcp", check_jira_tcp),
    ("confluence-tcp", check_confluence_tcp),
    ("jenkins-tcp", check_jenkins_tcp),
]

STATUS_COLORS = {"OK": c_green, "WARN": c_yellow, "FAIL": c_red, "SKIP": lambda s: s}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--quick", action="store_true", help="Skip network checks")
    parser.add_argument("--json", action="store_true", help="Machine-readable output")
    args = parser.parse_args()

    checks = CHECKS_QUICK if args.quick else CHECKS_FULL
    results: List[Dict[str, Any]] = []
    for name, fn in checks:
        try:
            status, detail = fn()
        except Exception as exc:  # noqa: BLE001
            status, detail = "FAIL", f"raised {type(exc).__name__}: {exc}"
        results.append({"name": name, "status": status, "detail": detail})

    if args.json:
        print(json.dumps(results, indent=2))
    else:
        try:
            from agent.config import branding

            name = branding()["name"]
        except Exception:
            name = "RTCE AI"
        print(f"{name} — doctor")
        print("=" * 60)
        for r in results:
            status = STATUS_COLORS.get(r["status"], lambda s: s)(f"[{r['status']:4s}]")
            print(f"  {status}  {r['name']:22s} {r['detail']}")

    # Exit code reflects only FAILs
    fails = sum(1 for r in results if r["status"] == "FAIL")
    if fails and not args.json:
        print(f"\n{c_red(f'{fails} FAIL(s)')} — fix these before running the agent.")
    sys.exit(min(fails, 1))


if __name__ == "__main__":
    main()
