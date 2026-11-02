from __future__ import annotations

import base64
import ipaddress
import re
import socket
from typing import Any
from urllib.parse import urlparse

from pydantic import BaseModel

# Printerval serves images from many hosts (assets.printerval.com, asset.prtvstatic.com,
# cdn-printerval.prtvstatic.com/unsafe/WxH/..., ...) and adds new ones. A fixed host list broke the
# Designer gallery each time one appeared (cdn-printerval on 19/10), so trust the two domains instead.
PRINTERVAL_ASSET_DOMAINS = ("printerval.com", "prtvstatic.com", "printervalcdn.com")


def is_printerval_asset_host(host: str | None) -> bool:
    host = (host or "").lower().rstrip(".")
    return any(host == domain or host.endswith("." + domain) for domain in PRINTERVAL_ASSET_DOMAINS)


# Printerval's CDN wraps an outside image (Etsy...) as /unsafe/<size>/asset/<hex>: the hex is the source
# "host/path" with every byte XORed with 120. Cloudflare in front of that route turns the server away
# (403 "Attention Required") while browsers pass, so Designers, who see images through our proxy, got
# broken images where Admin saw them fine (DJ4213864).
_WRAPPED_ASSET = re.compile(r"^/unsafe/[^/]+/asset/([0-9a-fA-F]+)(?:\.[A-Za-z0-9]+)?$")
_WRAPPED_KEY = 120


def wrapped_source_url(raw_url: str) -> str | None:
    """The outside image a Printerval CDN URL wraps, or None when it wraps none."""
    parsed = urlparse(raw_url)
    if not is_printerval_asset_host(parsed.hostname):
        return None
    match = _WRAPPED_ASSET.match(parsed.path)
    if not match or len(match.group(1)) % 2:
        return None
    try:
        decoded = bytes(b ^ _WRAPPED_KEY for b in bytes.fromhex(match.group(1))).decode("ascii")
    except (ValueError, UnicodeDecodeError):
        return None
    decoded = decoded.removeprefix("https://").removeprefix("http://")
    if not decoded or not decoded.isprintable() or " " in decoded:
        return None
    return f"https://{decoded}"


def is_public_https_url(url: str) -> bool:
    """https to a named host that resolves only to public addresses. The asset proxy is open to anyone
    holding a link, so a decoded source must never reach the server's own network."""
    parsed = urlparse(url)
    host = parsed.hostname
    if parsed.scheme != "https" or not host or parsed.port not in (None, 443) or parsed.username:
        return False
    try:
        ipaddress.ip_address(host)
        return False  # a bare IP is never an image CDN
    except ValueError:
        pass
    try:
        addresses = {info[4][0] for info in socket.getaddrinfo(host, 443, proto=socket.IPPROTO_TCP)}
    except OSError:
        return False
    return bool(addresses) and all(ipaddress.ip_address(a.split("%")[0]).is_global for a in addresses)


def encode_proxy_url(raw_url: str | None) -> str | None:
    if not raw_url or not isinstance(raw_url, str):
        return raw_url
    url = raw_url.strip()
    if not url:
        return url
    if url.startswith(("/crawled_assets/", "/order_assets/", "/assets/")):
        return url
    if "printerval" in url.lower() or "prtvstatic" in url.lower():
        encoded = base64.urlsafe_b64encode(url.encode("utf-8")).decode("ascii")
        return f"/api/assets/proxy?u={encoded}"
    return url


def decode_proxy_url(encoded_u: str | None) -> str | None:
    if not encoded_u or not isinstance(encoded_u, str):
        return None
    try:
        raw = base64.urlsafe_b64decode(encoded_u.encode("ascii")).decode("utf-8")
        if raw.startswith(("http://", "https://")):
            return raw
    except Exception:
        pass
    return None


def sanitize_text(text: str | None, replacement: str = "Hệ thống mẹ") -> str | None:
    if text is None or not isinstance(text, str):
        return text
    # Replace Printerval with neutral terms
    cleaned = re.sub(r"printerval", replacement, text, flags=re.IGNORECASE)
    cleaned = re.sub(r"https?://[^\s]*printerval[^\s]*", "", cleaned, flags=re.IGNORECASE)
    return cleaned


def sanitize_source_files(source_files: list[dict[str, Any]] | None) -> list[dict[str, Any]] | None:
    if not source_files or not isinstance(source_files, list):
        return source_files
    cleaned_sources = []
    for item in source_files:
        if isinstance(item, dict):
            name = item.get("name") or "source"
            name = sanitize_text(str(name), "source")
            url = encode_proxy_url(item.get("url"))
            cleaned_sources.append({"name": name, "url": url or ""})
        else:
            cleaned_sources.append(item)
    return cleaned_sources


def sanitize_job_templates(templates: list[dict[str, Any]] | None) -> list[dict[str, Any]]:
    """Template images go through the asset proxy; the PSD link and note are the template's own."""
    cleaned = []
    for item in templates or []:
        if isinstance(item, dict) and (item.get("url") or item.get("image_url")):
            cleaned.append({
                "url": item.get("url"),
                "note": sanitize_text(str(item["note"]), "") if item.get("note") else None,
                "image_url": encode_proxy_url(item.get("image_url")),
            })
    return cleaned


def sanitize_custom_config(config: dict[str, Any] | None) -> dict[str, Any] | None:
    if not config or not isinstance(config, dict):
        return config

    def _sanitize_val(val: Any) -> Any:
        if isinstance(val, str):
            if "printerval" in val.lower():
                if val.strip().startswith(("http://", "https://")):
                    return encode_proxy_url(val)
                return sanitize_text(val, "Web mẹ")
            return val
        elif isinstance(val, dict):
            return {
                sanitize_text(str(k), "tùy_chọn"): _sanitize_val(v)
                for k, v in val.items()
            }
        elif isinstance(val, list):
            return [_sanitize_val(item) for item in val]
        return val

    return _sanitize_val(config)


class DesignerOrderSummaryOut(BaseModel):
    id: Any
    version: int
    external_order_id: str
    state: str
    work_domain: str = "standard"
    batch_id: Any | None = None
    product_name: str | None = None
    sku: str | None = None
    thumbnail_url: str | None = None
    assigned_designer_name: str | None = None
    assigned_designer_id: Any | None = None
    assignment_id: Any | None = None
    product_skus: list[dict] | None = None
    order_created_at_ext: Any | None = None
    deadline_tacahu: Any | None = None
    created_at: Any | None = None
    updated_at: Any | None = None
    processing_lock_owned_by_me: bool = False
    processing_lock_expires_at: Any | None = None
    status_changed_at: Any | None = None
    note_outsource: str = ""
    previous_note_outsource: str | None = None
    fix_approved_by_admin: bool = False
    fix_rejected_by_admin: bool = False
    fix_return_count: int = 0
    designer_note: str = ""
    designer_note_released_for_fix: bool = False
    template_missing: bool = False
    template_resolved_at: Any | None = None
    duplicate_check_status: str = "uncheck"
    sku_image_url: str | None = None
    source_files: list[dict] | None = None
    product_image_urls: list[str] | None = None
    is_paid: bool = False
    paid_at: Any | None = None
    review_submitted_at: Any | None = None


class DesignerOrderDetailOut(BaseModel):
    id: Any
    version: int
    external_order_id: str
    state: str
    work_domain: str = "standard"
    batch_id: Any | None = None
    product_name: str | None = None
    sku: str | None = None
    product_category: str | None = None
    product_variants: list[dict] | None = None
    multiple_design: bool = False
    double_sided: bool = False
    priority_label: str | None = None
    deadline_tacahu: Any | None = None
    order_created_at_ext: Any | None = None
    created_at_ext: Any | None = None
    created_at: Any | None = None
    updated_at: Any | None = None
    processing_lock_owned_by_me: bool = False
    processing_lock_expires_at: Any | None = None
    status_changed_at: Any | None = None
    note_outsource: str = ""
    previous_note_outsource: str | None = None
    fix_approved_by_admin: bool = False
    fix_rejected_by_admin: bool = False
    fix_return_count: int = 0
    designer_note: str = ""
    designer_note_released_for_fix: bool = False
    template_missing: bool = False
    template_resolved_at: Any | None = None
    duplicate_check_status: str = "uncheck"
    is_paid: bool = False
    paid_at: Any | None = None
    custom_config: dict | None = None
    product_skus: list[dict] | None = None
    assigned_designer_name: str | None = None
    assignment_id: Any | None = None
    sub_status: str | None = None
    result_versions: list[Any] = []
    sku_image_url: str | None = None
    thumbnail_url: str | None = None
    source_files: list[dict] | None = None
    job_templates: list[dict] | None = None
    product_image_urls: list[str] | None = None


def _apply_designer_note_policy(item_dict: dict[str, Any]) -> None:
    """Enforce the Designer-facing note boundary.

    Upstream note_outsource and submitted-result links are operational records for
    Admin. Designers receive only an explicit Admin instruction released for their
    active task. The release flag gives old rows a safe default: hidden.
    """
    state = str(item_dict.get("state") or "").upper()
    note_released_for_task = bool(item_dict.pop("designer_note_released_for_fix", False))
    has_released_designer_note = (
        note_released_for_task
        and bool(str(item_dict.get("designer_note") or "").strip())
        and (
            # An approved Fix note stays visible after the Designer starts it
            # and the internal state changes from REVISION to IN_PROGRESS.
            (state in {"REVISION", "REVISION_REQUESTED", "FIX"} and bool(item_dict.get("fix_approved_by_admin")))
            # A missing-template resolution is an explicit Admin release back
            # to an active task, not an upstream note leak.
            or (state in {"WAITING", "ASSIGNED", "IN_PROGRESS", "PENDING"} and not bool(item_dict.get("template_missing")))
        )
    )
    item_dict.pop("suppress_note_outsource_for_designer", None)
    item_dict["note_outsource"] = ""
    item_dict["previous_note_outsource"] = None
    item_dict["result_versions"] = []
    if not has_released_designer_note:
        item_dict["designer_note"] = ""


def sanitize_order_summary_for_designer(item: Any) -> Any:
    """Sanitizes an OrderSummaryOut instance or dict for designer view."""
    item_dict = item.model_dump() if isinstance(item, BaseModel) else dict(item)
    for k in [
        "external_order_url",
        "printerval_designer",
        "printerval_status",
        "printerval_status_synced_at",
        "printerval_assignment_lifecycle",
        "printerval_assignment_error",
        "source_download_all_url",
        "design_tool_url",
        "deadline_at_ext",
        "fix_dispute",
        "fix_dispute_blocked",
    ]:
        item_dict.pop(k, None)

    if item_dict.get("product_name"):
        item_dict["product_name"] = sanitize_text(item_dict["product_name"], "")
    if item_dict.get("sku"):
        item_dict["sku"] = sanitize_text(item_dict["sku"], "")
    if item_dict.get("thumbnail_url"):
        item_dict["thumbnail_url"] = encode_proxy_url(item_dict["thumbnail_url"])
    if item_dict.get("sku_image_url"):
        item_dict["sku_image_url"] = encode_proxy_url(item_dict["sku_image_url"])
    if item_dict.get("product_image_urls"):
        item_dict["product_image_urls"] = [
            encode_proxy_url(u) for u in item_dict["product_image_urls"] if u
        ]
    if item_dict.get("source_files"):
        item_dict["source_files"] = sanitize_source_files(item_dict["source_files"])
    _apply_designer_note_policy(item_dict)
    return DesignerOrderSummaryOut(**item_dict)


def sanitize_order_detail_for_designer(item: Any) -> Any:
    """Sanitizes an OrderDetailOut instance for designer view."""
    item_dict = item.model_dump() if isinstance(item, BaseModel) else dict(item)
    for k in [
        "external_order_url",
        "printerval_designer",
        "printerval_status",
        "source_download_all_url",
        "design_tool_url",
        "deadline_at_ext",
    ]:
        item_dict.pop(k, None)

    if item_dict.get("product_name"):
        item_dict["product_name"] = sanitize_text(item_dict["product_name"], "")
    if item_dict.get("sku"):
        item_dict["sku"] = sanitize_text(item_dict["sku"], "")
    if item_dict.get("thumbnail_url"):
        item_dict["thumbnail_url"] = encode_proxy_url(item_dict["thumbnail_url"])
    if item_dict.get("sku_image_url"):
        item_dict["sku_image_url"] = encode_proxy_url(item_dict["sku_image_url"])
    if item_dict.get("product_image_urls"):
        item_dict["product_image_urls"] = [
            encode_proxy_url(u) for u in item_dict["product_image_urls"] if u
        ]
    if item_dict.get("source_files"):
        item_dict["source_files"] = sanitize_source_files(item_dict["source_files"])
    item_dict["job_templates"] = sanitize_job_templates(item_dict.get("job_templates"))
    if item_dict.get("custom_config"):
        item_dict["custom_config"] = sanitize_custom_config(item_dict["custom_config"])
    _apply_designer_note_policy(item_dict)
    return DesignerOrderDetailOut(**item_dict)


def sanitize_workflow_event_for_designer(event: Any) -> Any:
    """Sanitizes a WorkflowEventOut instance or dict for designer view."""
    private_evidence_keys = {
        "note_outsource",
        "previous_note_outsource",
        "drive_url",
        "designer_note",
        "description",
    }
    if isinstance(event, BaseModel):
        if event.actor_name and "printerval" in event.actor_name.lower():
            event.actor_name = "Hệ thống mẹ"
        if event.description:
            event.description = sanitize_text(event.description, "Hệ thống mẹ")
        if event.evidence and isinstance(event.evidence, dict):
            clean_ev = {}
            for k, v in event.evidence.items():
                if "printerval" in str(k).lower() or str(k) in private_evidence_keys:
                    continue
                if isinstance(v, str):
                    if "printerval" in v.lower():
                        v = sanitize_text(v, "Hệ thống mẹ")
                clean_ev[k] = v
            event.evidence = clean_ev
    elif isinstance(event, dict):
        if event.get("actor_name") and "printerval" in str(event["actor_name"]).lower():
            event["actor_name"] = "Hệ thống mẹ"
        if event.get("description"):
            event["description"] = sanitize_text(event["description"], "Hệ thống mẹ")
        if event.get("evidence") and isinstance(event["evidence"], dict):
            clean_ev = {}
            for k, v in event["evidence"].items():
                if "printerval" in str(k).lower() or str(k) in private_evidence_keys:
                    continue
                if isinstance(v, str):
                    if "printerval" in v.lower():
                        v = sanitize_text(v, "Hệ thống mẹ")
                clean_ev[k] = v
            event["evidence"] = clean_ev
    return event


def sanitize_platform_for_designer(platform_out: Any) -> Any:
    """Sanitizes PlatformOut instance or dict for designer view."""
    if isinstance(platform_out, BaseModel):
        if platform_out.account_username:
            platform_out.account_username = re.sub(
                r"@.*printerval.*", "@gmail.com", platform_out.account_username, flags=re.IGNORECASE
            )
        if platform_out.name:
            platform_out.name = sanitize_text(platform_out.name, "Acc Mẹ") or platform_out.name
        platform_out.team_outsource = None
    elif isinstance(platform_out, dict):
        if platform_out.get("account_username"):
            platform_out["account_username"] = re.sub(
                r"@.*printerval.*", "@gmail.com", str(platform_out["account_username"]), flags=re.IGNORECASE
            )
        if platform_out.get("name"):
            platform_out["name"] = sanitize_text(str(platform_out["name"]), "Acc Mẹ") or platform_out["name"]
        platform_out["team_outsource"] = None
    return platform_out
