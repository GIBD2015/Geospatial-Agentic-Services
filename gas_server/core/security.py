"""Security utilities for GAS 1.0.0 and GAS Canvas.

Provides centralized protections for:
1. Safe Remote URL validation (SSRF protection against cloud metadata, loopback, and private IPs)
2. Authentication verification (Bearer tokens, API keys)
3. Input validation for workflow DAGs, MCP requests, and tool arguments.
"""

from __future__ import annotations

import ipaddress
import os
import re
import secrets
import socket
from typing import Any
from urllib.parse import urlparse


class SecurityValidationError(ValueError):
    """Raised when an input or remote URL violates security policies."""


def is_safe_remote_url(url: str, *, allow_local: bool | None = None) -> tuple[bool, str]:
    """Validate that a URL is a safe HTTP/HTTPS destination and not an SSRF vector."""
    if not isinstance(url, str) or not url.strip():
        return False, "URL must be a non-empty string."

    parsed = urlparse(url.strip())
    scheme = (parsed.scheme or "").lower()
    if scheme not in {"http", "https"}:
        return False, f"Prohibited URL scheme '{scheme}'. Only HTTP and HTTPS are permitted."

    hostname = (parsed.hostname or "").strip()
    if not hostname:
        return False, "URL is missing a valid hostname."

    # Determine whether local/loopback/private addresses are allowed
    if allow_local is None:
        allow_local = os.getenv("GAS_ALLOW_LOCAL_SERVERS", "").strip().lower() in {
            "1",
            "true",
            "yes",
            "on",
        }

    # Prohibited dangerous hostnames
    lowered_host = hostname.lower()
    if lowered_host in {"instance-data", "metadata.google.internal"}:
        return False, f"Access to cloud metadata host '{hostname}' is blocked."

    # Resolve IP addresses for the hostname to inspect network scope
    try:
        addr_info = socket.getaddrinfo(hostname, parsed.port or (443 if scheme == "https" else 80))
    except socket.gaierror as exc:
        return False, f"Could not resolve hostname '{hostname}': {exc}"

    ip_addresses: list[ipaddress.IPv4Address | ipaddress.IPv6Address] = []
    for entry in addr_info:
        sockaddr = entry[4]
        ip_str = sockaddr[0]
        try:
            ip_addresses.append(ipaddress.ip_address(ip_str))
        except ValueError:
            continue

    if not ip_addresses:
        return False, f"No IP addresses resolved for hostname '{hostname}'."

    for ip in ip_addresses:
        # Check cloud metadata addresses (e.g. 169.254.169.254)
        if ip.is_link_local:
            return False, f"Access to link-local/cloud metadata address '{ip}' is blocked."

        if not allow_local:
            if ip.is_loopback:
                return False, f"Access to loopback address '{ip}' is blocked."
            if ip.is_private:
                return False, f"Access to private IP address '{ip}' is blocked."
            if ip.is_unspecified:
                return False, f"Access to unspecified address '{ip}' is blocked."
            if ip.is_multicast:
                return False, f"Access to multicast address '{ip}' is blocked."

    return True, ""


def validate_safe_remote_url(url: str, *, allow_local: bool | None = None) -> str:
    """Validate a URL against SSRF policy or raise SecurityValidationError."""
    safe, reason = is_safe_remote_url(url, allow_local=allow_local)
    if not safe:
        raise SecurityValidationError(f"Unsafe remote URL: {reason}")
    return url.strip()


def verify_request_auth(headers: Any) -> tuple[bool, str | None]:
    """Check API key or Bearer token authentication against configured environment tokens.

    If neither GAS_API_KEY nor GAS_AUTH_TOKEN nor GAS_MCP_API_KEY is configured in the
    environment, requests are permitted (open dev mode). If configured, incoming headers
    must supply a matching token via Authorization: Bearer <token> or X-API-Key: <token>.
    """
    configured_token = (
        os.getenv("GAS_API_KEY")
        or os.getenv("GAS_AUTH_TOKEN")
        or os.getenv("GAS_MCP_API_KEY")
    )
    if not configured_token:
        # No authentication configured on server
        return True, None

    auth_header = ""
    api_key_header = ""
    if hasattr(headers, "get"):
        auth_header = str(headers.get("Authorization") or "").strip()
        api_key_header = str(headers.get("X-API-Key") or headers.get("X-Gas-Api-Key") or "").strip()

    supplied = ""
    if auth_header.lower().startswith("bearer "):
        supplied = auth_header[7:].strip()
    elif api_key_header:
        supplied = api_key_header

    if supplied and secrets.compare_digest(supplied, configured_token.strip()):
        return True, None

    if supplied:
        return False, "Invalid authentication token or API key."
    return False, "Authentication required: missing Bearer token or X-API-Key header."


_STEP_ID_PATTERN = re.compile(r"^[A-Za-z0-9_\-\.]{1,128}$")
_AGENT_ID_PATTERN = re.compile(r"^[A-Za-z0-9_]{1,128}$")


def validate_workflow_plan_input(plan: Any, max_steps: int = 100) -> dict[str, Any]:
    """Sanitize and validate a workflow DAG plan input against injection and DoS vectors."""
    if not isinstance(plan, dict):
        raise SecurityValidationError("Workflow plan must be a JSON object.")

    raw_steps = plan.get("steps") or plan.get("nodes")
    if not isinstance(raw_steps, list) or not raw_steps:
        raise SecurityValidationError("Workflow plan must contain a non-empty 'steps' or 'nodes' list.")

    if len(raw_steps) > max_steps:
        raise SecurityValidationError(f"Workflow plan exceeds maximum allowed steps ({max_steps}).")

    for idx, item in enumerate(raw_steps, start=1):
        if not isinstance(item, dict):
            raise SecurityValidationError(f"Step at index {idx - 1} must be an object.")

        step_id = str(item.get("step_id") or item.get("id") or item.get("node_id") or "").strip()
        if step_id and not _STEP_ID_PATTERN.match(step_id):
            raise SecurityValidationError(f"Invalid characters in step_id '{step_id}'.")

        data_block = item.get("data") if isinstance(item.get("data"), dict) else {}
        agent_id = str(
            item.get("agent_id")
            or item.get("agentId")
            or data_block.get("agentId")
            or data_block.get("agent_id")
            or ""
        ).strip()
        if agent_id and not _AGENT_ID_PATTERN.match(agent_id):
            raise SecurityValidationError(f"Invalid characters in agent_id '{agent_id}'.")

        instructions = str(
            item.get("instructions")
            or item.get("query")
            or item.get("prompt")
            or data_block.get("instructions")
            or item.get("task", {}).get("instructions", "")
        ).strip()
        if len(instructions) > 50000:
            raise SecurityValidationError(f"Step '{step_id}' instructions exceed maximum character limit.")

        # Check input datasets if URLs are passed
        datasets = (
            item.get("input_datasets")
            or item.get("inputs", {}).get("input_datasets")
            or data_block.get("inputDatasets")
            or []
        )
        if isinstance(datasets, list):
            for ds in datasets:
                if isinstance(ds, str) and (ds.startswith("http://") or ds.startswith("https://")):
                    safe, reason = is_safe_remote_url(ds)
                    if not safe:
                        raise SecurityValidationError(f"Step '{step_id}' references unsafe dataset URL: {reason}")

    return plan
