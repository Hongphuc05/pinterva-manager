import base64
import logging
import math
import re
import threading
import uuid
from collections import OrderedDict
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from time import monotonic
from typing import Any
from zoneinfo import ZoneInfo

from fastapi import (
    APIRouter,
    Depends,
    File,
    Form,
    HTTPException,
    Query,
    Request,
    Response,
    UploadFile,
    status,
)
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import or_
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.adapters.db.models import (
    ApprovalDecision,
    ApprovalRequest,
    Assignment,
    ExternalObservation,
    FinanceNote,
    Order,
    OrderAsset,
    OrderWorkNote,
    OrderWorkNoteAttachment,
    OrderWorkNoteRead,
    Platform,
    PrintervalAssignmentRequest,
    ResultVersion,
    TelegramActionLog,
    User,
    WorkflowEvent,
)
from app.adapters.printerval import login_session
from app.adapters.printerval.api_adapter import PrintervalApiAdapter
from app.adapters.printerval.api_client import (
    PrintervalApiClient,
    PrintervalApiConfigurationError,
    PrintervalApiError,
)
from app.adapters.printerval.interface import ALL_JOB_TYPES
from app.api.concurrency import OrderCommandPayload
from app.api.deps import (
    DEFAULT_PLATFORM_ID,
    get_current_platform_id,
    get_current_user,
    get_db,
    require_any_role,
    require_role,
)
from app.application import fix_dispute, order_pages
from app.application.assignment_commands import (
    AssignmentCommandError,
    revoke_assignment_command,
)
from app.application.concurrency import lock_order_for_command
from app.application.crawl import DiscoverFailedError, refresh_order_detail, scan_orders_fast
from app.application.customer_request import CustomerRequestError, answer_customer_request
from app.application.fix_done_note import FixDoneNoteError, answer_fix_done_note, require_note
from app.application.fix_template_confirm import (
    TemplateConfirmError,
    confirm_fix_template,
    open_request,
    record_template_answer,
    refresh_fix_template,
)
from app.application.order_queries import (
    FIX_STATES,
    count_support_submitted_orders,
    get_order_detail_for_user,
    get_order_history,
    is_unreleased_fix,
    list_orders_for_user,
)
from app.application.order_transitions import apply_transition
from app.application.order_work_notes import (
    PRIVATE_WORK_NOTE_ASSETS_DIR,
    create_text_work_note,
    create_work_note,
)
from app.application.printerval_alerts import pending_push_question, pending_template_confirm
from app.application.printerval_assignment_requests import (
    PRINTERVAL_STATUSES,
    PrintervalAssignmentValidationError,
    create_request,
    platform_default_designer,
)
from app.application.printerval_chat import fix_chat_text, fix_reasons, read_fix_chat_text
from app.application.processing_leases import acquire_processing_lease
from app.application.result_images import ResultImageError, attach_images
from app.application.sanitization import (
    decode_proxy_url,
    is_printerval_asset_host,
    is_public_https_url,
    sanitize_job_templates,
    sanitize_order_detail_for_designer,
    sanitize_order_summary_for_designer,
    sanitize_workflow_event_for_designer,
    wrapped_source_url,
)
from app.application.support_compare import notify_support_new_waiting_orders
from app.config import get_settings
from app.domain.access import (
    ROLE_ADMIN,
    ROLE_DESIGNER,
    ROLE_DESIGNER_TRELLO,
    ROLE_SUPPORT,
    SUPPORT_CLASSIFICATION_STATES,
    WORK_DOMAIN_DUPLICATE,
    WORK_DOMAIN_STANDARD,
)
from app.domain.models import OrderState

logger = logging.getLogger(__name__)

router = APIRouter()


class OrderSummaryOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    # Admin only: QC's latest message in Printerval's chat, for orders in Fix (see printerval_chat).
    fix_reason: str | None = None
    # Admin only: "Báo fix không đúng" of the current Fix and why a new one cannot be filed.
    fix_dispute: dict | None = None
    fix_dispute_blocked: str | None = None
    id: uuid.UUID
    version: int
    external_order_id: str
    state: str
    work_domain: str = "standard"
    batch_id: uuid.UUID | None
    product_name: str | None = None
    sku: str | None = None
    thumbnail_url: str | None = None
    assigned_designer_name: str | None = None
    assigned_designer_id: uuid.UUID | None = None
    assignment_id: uuid.UUID | None = None
    product_skus: list[dict] | None = None
    order_created_at_ext: datetime | None = None
    deadline_at_ext: datetime | None = None
    deadline_tacahu: datetime | None = None
    created_at: datetime
    updated_at: datetime
    # Read-only mirror of Printerval's own site status — never written back to the
    # site from here (see app/application/status_sync.py).
    printerval_status: str | None = None
    platform_status: str | None = None
    printerval_status_synced_at: datetime | None = None
    platform_status_synced_at: datetime | None = None
    status_changed_at: datetime | None = None
    note_outsource: str = ""
    previous_note_outsource: str | None = None
    fix_approved_by_admin: bool = False
    fix_rejected_by_admin: bool = False
    fix_return_count: int = 0
    designer_note: str = ""
    designer_note_released_for_fix: bool = False
    template_missing: bool = False
    template_resolved_at: datetime | None = None
    suppress_note_outsource_for_designer: bool = False
    duplicate_check_status: str = "uncheck"
    sku_image_url: str | None = None
    external_order_url: str | None = None
    source_files: list[dict] | None = None
    source_download_all_url: str | None = None
    product_image_urls: list[str] | None = None
    printerval_designer: str | None = None
    platform_designer: str | None = None
    printerval_assignment_lifecycle: str | None = None
    platform_assignment_lifecycle: str | None = None
    printerval_assignment_error: str | None = None
    platform_assignment_error: str | None = None
    is_paid: bool = False
    paid_at: datetime | None = None
    review_submitted_at: datetime | None = None


class OrdersListResponse(BaseModel):
    orders: list[Any]
    # Support only: orders already handed in by a designer, hidden from the list.
    submitted_count: int | None = None


CRAWLED_ASSETS_DIR = Path(__file__).resolve().parent.parent.parent.parent / "crawled_assets"


# Recently proxied images, per API process: a popup listing 140 orders asked Printerval for every
# thumbnail again on each open, tying up the server. ponytail: in-memory LRU bounded by bytes; move
# to a shared/disk cache if several processes keep refetching the same images.
_ASSET_CACHE: "OrderedDict[str, tuple[float, bytes, str]]" = OrderedDict()
_ASSET_CACHE_MAX_BYTES = 64 * 1024 * 1024
_ASSET_CACHE_TTL_SECONDS = 6 * 3600
_asset_cache_bytes = 0
_asset_cache_lock = threading.Lock()


def _asset_cache_get(url: str) -> tuple[bytes, str] | None:
    with _asset_cache_lock:
        hit = _ASSET_CACHE.get(url)
        if hit is None:
            return None
        if monotonic() - hit[0] > _ASSET_CACHE_TTL_SECONDS:
            _asset_cache_drop(url)
            return None
        _ASSET_CACHE.move_to_end(url)
        return hit[1], hit[2]


def _asset_cache_drop(url: str) -> None:
    global _asset_cache_bytes
    entry = _ASSET_CACHE.pop(url, None)
    if entry is not None:
        _asset_cache_bytes -= len(entry[1])


def _asset_cache_put(url: str, content: bytes, content_type: str) -> None:
    global _asset_cache_bytes
    if len(content) > _ASSET_CACHE_MAX_BYTES // 8:
        return
    with _asset_cache_lock:
        _asset_cache_drop(url)
        _ASSET_CACHE[url] = (monotonic(), content, content_type)
        _asset_cache_bytes += len(content)
        while _asset_cache_bytes > _ASSET_CACHE_MAX_BYTES and _ASSET_CACHE:
            _asset_cache_drop(next(iter(_ASSET_CACHE)))


@router.get("/assets/proxy")
def api_asset_proxy(u: str = Query(...)):
    raw_url = decode_proxy_url(u)
    if not raw_url:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Invalid or expired asset token")
    from urllib.parse import urlparse

    parsed = urlparse(raw_url)
    if parsed.scheme not in ("http", "https") or not is_printerval_asset_host(parsed.hostname):
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Unsupported asset host")
    cached = _asset_cache_get(raw_url)
    if cached is not None:
        return Response(content=cached[0], media_type=cached[1], headers={"Cache-Control": "public, max-age=86400"})
    try:
        import httpx

        with httpx.Client(
            timeout=15.0,
            follow_redirects=True,
            headers={
                "User-Agent": (
                    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                    "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
                ),
                "Accept": "image/avif,image/webp,image/apng,image/svg+xml,image/*,*/*;q=0.8",
                "Referer": "https://printerval.com/",
                "Origin": "https://printerval.com",
            },
        ) as client:
            resp = client.get(raw_url)
            source = wrapped_source_url(raw_url) if resp.status_code != 200 else None
            if source and is_public_https_url(source):
                # The CDN turned the server away: fetch the image it wraps from its source instead.
                # No redirects: they could lead anywhere, including our own network.
                resp = client.get(source, follow_redirects=False, headers={"Referer": "", "Origin": ""})
            if resp.status_code != 200:
                raise HTTPException(status.HTTP_404_NOT_FOUND, "Asset not found")
            content_type = resp.headers.get("content-type", "image/jpeg")
            if not content_type.lower().startswith("image/"):
                raise HTTPException(status.HTTP_502_BAD_GATEWAY, "Upstream did not return an image")
            _asset_cache_put(raw_url, resp.content, content_type)
            return Response(
                content=resp.content,
                media_type=content_type,
                headers={"Cache-Control": "public, max-age=86400"},
            )
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status.HTTP_502_BAD_GATEWAY, "Failed to load asset") from exc


def _is_allowed_gallery_url(url: str) -> bool:
    from app.application.gallery_helper import is_allowed_gallery_url

    return is_allowed_gallery_url(url)


class GalleryImportItem(BaseModel):
    external_order_id: str
    image_urls: list[str]
    product_url: str | None = None


class SingleGalleryImportResponse(BaseModel):
    ok: bool
    order_id: uuid.UUID
    external_order_id: str
    image_count: int


class BatchGalleryImportRequest(BaseModel):
    platform_id: uuid.UUID | None = None
    items: list[GalleryImportItem]


class BatchGalleryImportResponse(BaseModel):
    ok: bool
    synced_orders_count: int
    total_images_count: int
    message: str


@router.post("/integrations/printerval-gallery", response_model=SingleGalleryImportResponse)
@router.post("/integrations/platform-gallery", response_model=SingleGalleryImportResponse)
def import_single_printerval_gallery(
    payload: GalleryImportItem,
    platform_id: uuid.UUID | None = Query(default=None),
    db: Session = Depends(get_db),
):
    """Receive and update product gallery for a single order from Chrome extension."""
    from app.application.gallery_helper import deduplicate_gallery_urls

    raw_id = payload.external_order_id.strip()
    if not raw_id:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "Thiếu mã đơn")

    m = re.search(r"([A-Za-z0-9_-]+)", raw_id)
    external_order_id = m.group(1).upper() if m else raw_id.upper()

    raw_allowed = [u.strip() for u in payload.image_urls if _is_allowed_gallery_url(u.strip())]
    image_urls = deduplicate_gallery_urls(raw_allowed)
    if not image_urls:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "Không có ảnh hợp lệ để đồng bộ")

    from sqlalchemy import func
    query = db.query(Order).filter(func.upper(Order.external_order_id) == external_order_id)
    if platform_id:
        query = query.filter(Order.platform_id == platform_id)
    order = query.first()
    if order is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, f"Không tìm thấy đơn {external_order_id}")

    order.product_image_urls = image_urls
    db.commit()
    return SingleGalleryImportResponse(
        ok=True,
        order_id=order.id,
        external_order_id=order.external_order_id,
        image_count=len(image_urls),
    )


@router.post("/integrations/printerval-gallery/batch", response_model=BatchGalleryImportResponse)
@router.post("/integrations/platform-gallery/batch", response_model=BatchGalleryImportResponse)
def import_batch_printerval_gallery(
    payload: BatchGalleryImportRequest,
    db: Session = Depends(get_db),
):
    """Receive and update product galleries for multiple orders in bulk from Chrome extension."""
    from app.application.gallery_helper import deduplicate_gallery_urls

    if not payload.items:
        return BatchGalleryImportResponse(
            ok=True,
            synced_orders_count=0,
            total_images_count=0,
            message="Danh sách đơn trống, không có gì để đồng bộ.",
        )

    # Collect valid mapping of external_order_id -> image_urls
    clean_map: dict[str, list[str]] = {}
    for item in payload.items:
        raw_id = item.external_order_id.strip()
        if not raw_id:
            continue
        m = re.search(r"([A-Za-z0-9_-]+)", raw_id)
        ext_id = m.group(1).upper() if m else raw_id.upper()
        raw_allowed = [u.strip() for u in item.image_urls if _is_allowed_gallery_url(u.strip())]
        valid_urls = deduplicate_gallery_urls(raw_allowed)
        if valid_urls:
            clean_map[ext_id] = valid_urls

    if not clean_map:
        return BatchGalleryImportResponse(
            ok=True,
            synced_orders_count=0,
            total_images_count=0,
            message="Không tìm thấy ảnh hợp lệ trong payload.",
        )

    from sqlalchemy import func
    query = db.query(Order).filter(func.upper(Order.external_order_id).in_(list(clean_map.keys())))
    if payload.platform_id:
        query = query.filter(Order.platform_id == payload.platform_id)
    orders = query.all()

    synced_count = 0
    total_imgs = 0
    for order in orders:
        key = (order.external_order_id or "").strip().upper()
        imgs = clean_map.get(key)
        if imgs:
            order.product_image_urls = imgs
            synced_count += 1
            total_imgs += len(imgs)

    db.commit()
    return BatchGalleryImportResponse(
        ok=True,
        synced_orders_count=synced_count,
        total_images_count=total_imgs,
        message=f"Đã đồng bộ thành công {total_imgs} ảnh cho {synced_count} đơn hàng!",
    )


@router.get("/integrations/extension/download")
def download_extension_zip():
    """Package the CopyImage Chrome extension directory into a zip archive and stream it."""
    import io
    import zipfile

    from fastapi.responses import StreamingResponse

    # Possible CopyImage directory locations
    candidates = [
        Path(__file__).resolve().parent.parent.parent.parent / "CopyImage",
        Path(__file__).resolve().parent.parent.parent / "CopyImage",
        Path.cwd() / "CopyImage",
        Path("/app/CopyImage"),
    ]
    copy_image_dir = next((p for p in candidates if p.exists() and p.is_dir()), None)
    if not copy_image_dir:
        raise HTTPException(
            status.HTTP_404_NOT_FOUND,
            "Không tìm thấy thư mục extension CopyImage trên máy chủ",
        )

    zip_buffer = io.BytesIO()
    with zipfile.ZipFile(zip_buffer, "w", zipfile.ZIP_DEFLATED) as zip_file:
        for file_path in sorted(copy_image_dir.rglob("*")):
            if file_path.is_file() and not file_path.name.startswith("."):
                arcname = file_path.relative_to(copy_image_dir)
                zip_file.write(file_path, arcname)

    zip_buffer.seek(0)
    return StreamingResponse(
        zip_buffer,
        media_type="application/zip",
        headers={
            "Content-Disposition": 'attachment; filename="tacahu-copyimage-extension.zip"',
            "Cache-Control": "no-cache, no-store, must-revalidate",
            "Pragma": "no-cache",
            "Expires": "0",
        },
    )



class PendingGalleryOrder(BaseModel):
    id: uuid.UUID
    external_order_id: str
    product_name: str | None = None
    thumbnail_url: str | None = None
    sales_url: str | None = None
    image_count: int = 0


class PendingGalleriesResponse(BaseModel):
    orders: list[PendingGalleryOrder]


@router.get("/orders/pending-galleries", response_model=PendingGalleriesResponse)
def api_get_pending_galleries(
    state: str | None = Query(default=None),
    limit: int = Query(default=2000, ge=1, le=10000),
    user: User = Depends(require_role("admin")),
    platform_id: uuid.UUID = Depends(get_current_platform_id),
    db: Session = Depends(get_db),
):
    """List orders for the active platform to inspect/sync product galleries."""
    query = db.query(Order).filter(Order.platform_id == platform_id)
    if state:
        st = state.strip().upper()
        if st in ("WAITING", "OPEN"):
            query = query.filter(Order.state.in_(["WAITING", "OPEN_FOR_ALLOCATION", "DISCOVERED", "PENDING", "OPEN"]))
        else:
            query = query.filter(Order.state == st)
    orders = (
        query
        .order_by(Order.created_at.desc())
        .limit(limit)
        .all()
    )
    result = []
    for order in orders:
        sales_url = None
        if order.product_skus and isinstance(order.product_skus, list):
            for sku_item in order.product_skus:
                if isinstance(sku_item, dict) and sku_item.get("sales_url"):
                    sales_url = sku_item["sales_url"]
                    break
        if not sales_url and order.external_order_url and "orders?id=" not in order.external_order_url:
            sales_url = order.external_order_url

        if not sales_url:
            sku_to_check = order.sku
            if not sku_to_check and order.product_skus and isinstance(order.product_skus, list):
                for sku_item in order.product_skus:
                    if isinstance(sku_item, dict) and sku_item.get("sku"):
                        sku_to_check = sku_item["sku"]
                        break
            if sku_to_check:
                match = re.search(r'[pP](\d+)', str(sku_to_check))
                if match:
                    pid = match.group(1)
                    title = (order.product_name or 'product').lower()
                    slug = re.sub(r'[^a-zA-Z0-9]+', '-', title).strip('-')
                    # Detect German storefront words
                    is_de = any(w in title for w in ['mit ', 'für ', 'und ', 'geschenk', 'becher', 'tasse', 'kissen', 'mütze', 'größe', 'weiss', 'weiß', 'schwarz'])
                    if is_de:
                        sales_url = f"https://printerval.com/de/{slug}-p{pid}"
                    else:
                        sales_url = f"https://printerval.com/{slug}-p{pid}"

        img_urls = order.product_image_urls or []
        result.append(
            PendingGalleryOrder(
                id=order.id,
                external_order_id=order.external_order_id,
                product_name=order.product_name,
                thumbnail_url=order.thumbnail_url,
                sales_url=sales_url,
                image_count=len(img_urls),
            )
        )
    return PendingGalleriesResponse(orders=result)


class UpdateGalleryPayload(OrderCommandPayload):
    image_urls: list[str]
    product_url: str | None = None
    designer_note: str | None = None
    note_outsource: str | None = None


class UpdateGalleryResponse(BaseModel):
    ok: bool
    order_id: uuid.UUID
    image_count: int
    designer_note: str | None = None
    note_outsource: str | None = None


class UploadGalleryImageRequest(BaseModel):
    filename: str
    content_base64: str


class UploadGalleryImageResponse(BaseModel):
    ok: bool
    image_url: str


@router.post("/orders/{order_id}/upload-gallery-image", response_model=UploadGalleryImageResponse)
def api_upload_gallery_image(
    order_id: str,
    payload: UploadGalleryImageRequest,
    user: User = Depends(require_role("admin")),
    platform_id: uuid.UUID = Depends(get_current_platform_id),
    db: Session = Depends(get_db),
):
    """Admin endpoint to upload a product gallery image from local device."""
    order = get_order_detail_for_user(db, user, order_id)
    if order is None or order.platform_id != platform_id:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Không tìm thấy đơn hàng")

    filename = payload.filename or "image.png"
    ext = Path(filename).suffix.lower()
    if ext not in (".jpg", ".jpeg", ".png", ".webp", ".gif", ".avif"):
        ext = ".png"

    raw_data = payload.content_base64
    if "," in raw_data:
        raw_data = raw_data.split(",", 1)[1]

    try:
        content = base64.b64decode(raw_data)
    except Exception:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "Dữ liệu ảnh base64 không hợp lệ")

    if len(content) > 25 * 1024 * 1024:  # 25MB limit
        raise HTTPException(status.HTTP_413_REQUEST_ENTITY_TOO_LARGE, "File ảnh vượt quá dung lượng cho phép (25MB)")

    safe_name = f"{uuid.uuid4().hex}{ext}"
    target_dir = CRAWLED_ASSETS_DIR / "galleries" / str(order.id)
    target_dir.mkdir(parents=True, exist_ok=True)
    target_path = target_dir / safe_name

    with open(target_path, "wb") as f:
        f.write(content)

    rel_url = f"/crawled_assets/galleries/{order.id}/{safe_name}"
    return UploadGalleryImageResponse(ok=True, image_url=rel_url)


@router.patch("/orders/{order_id}/gallery", response_model=UpdateGalleryResponse)
def api_update_order_gallery(
    order_id: str,
    payload: UpdateGalleryPayload,
    user: User = Depends(require_role("admin")),
    platform_id: uuid.UUID = Depends(get_current_platform_id),
    db: Session = Depends(get_db),
):
    """Admin-only update of an order's product gallery images and notes."""
    order = _lock_order_by_identifier(
        db, order_id, expected_version=payload.expected_version, platform_id=platform_id
    )
    if order is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Không tìm thấy đơn hàng")

    from app.application.gallery_helper import deduplicate_gallery_urls

    raw_allowed = [u.strip() for u in payload.image_urls if u.strip() and _is_allowed_gallery_url(u.strip())]
    clean_images = deduplicate_gallery_urls(raw_allowed)

    order.product_image_urls = clean_images
    if payload.designer_note is not None:
        order.designer_note = payload.designer_note.strip()
    if payload.note_outsource is not None:
        order.note_outsource = payload.note_outsource.strip()

    db.add(WorkflowEvent(
        order_id=order.id,
        from_state=order.state,
        to_state=order.state,
        actor_id=user.id,
        evidence={
            "action": "UPDATE_GALLERY_IMAGES",
            "actor_role": "admin",
            "actor_name": user.full_name or user.username,
            "description": f"Admin cập nhật {len(clean_images)} ảnh chi tiết sản phẩm / ghi chú.",
            "image_count": len(clean_images),
        },
    ))
    db.commit()
    return UpdateGalleryResponse(
        ok=True,
        order_id=order.id,
        image_count=len(clean_images),
        designer_note=order.designer_note,
        note_outsource=order.note_outsource,
    )


@router.post("/orders/{order_id}/sync-gallery", response_model=UpdateGalleryResponse)
def api_trigger_order_gallery_sync(
    order_id: str,
    user: User = Depends(require_role("admin")),
    platform_id: uuid.UUID = Depends(get_current_platform_id),
    db: Session = Depends(get_db),
):
    """Admin endpoint to scrape & sync product gallery directly on the server."""
    order = get_order_detail_for_user(db, user, order_id)
    if order is None or order.platform_id != platform_id:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Không tìm thấy đơn hàng")

    # Determine sales_url
    sales_url = None
    if order.product_skus and isinstance(order.product_skus, list):
        for sku_item in order.product_skus:
            if isinstance(sku_item, dict) and sku_item.get("sales_url"):
                sales_url = sku_item["sales_url"]
                break
    if not sales_url and order.external_order_url and "orders?id=" not in order.external_order_url:
        sales_url = order.external_order_url
    if not sales_url:
        sku_to_check = order.sku
        if not sku_to_check and order.product_skus and isinstance(order.product_skus, list):
            for sku_item in order.product_skus:
                if isinstance(sku_item, dict) and sku_item.get("sku"):
                    sku_to_check = sku_item["sku"]
                    break
        if sku_to_check:
            match = re.search(r'[pP](\d+)', str(sku_to_check))
            if match:
                pid = match.group(1)
                title = (order.product_name or 'product').lower()
                slug = re.sub(r'[^a-zA-Z0-9]+', '-', title).strip('-')
                is_de = any(w in title for w in ['mit ', 'für ', 'und ', 'geschenk', 'becher', 'tasse', 'kissen', 'mütze', 'größe', 'weiss', 'weiß', 'schwarz'])
                if is_de:
                    sales_url = f"https://printerval.com/de/{slug}-p{pid}"
                else:
                    sales_url = f"https://printerval.com/{slug}-p{pid}"

    if not sales_url:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "Không xác định được link sản phẩm")

    try:
        from playwright.sync_api import sync_playwright

        from app.adapters.printerval.gallery_scraper import PLAYWRIGHT_EXTRACT_GALLERY_SNIPPET

        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True, args=['--disable-blink-features=AutomationControlled'])
            context = browser.new_context(
                user_agent='Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36'
            )
            page = context.new_page()
            page.goto(sales_url, timeout=25000, wait_until='domcontentloaded')
            page.wait_for_timeout(2500)
            res = page.evaluate(PLAYWRIGHT_EXTRACT_GALLERY_SNIPPET, sales_url)
            browser.close()

            if res.get('success') and res.get('images'):
                clean_images = []
                for u in res['images']:
                    u = u.strip()
                    if u and _is_allowed_gallery_url(u) and u not in clean_images:
                        clean_images.append(u)
                if clean_images:
                    order.product_image_urls = clean_images
                    db.commit()
                    return UpdateGalleryResponse(ok=True, order_id=order.id, image_count=len(clean_images))
    except Exception:
        pass

    raise HTTPException(status.HTTP_500_INTERNAL_SERVER_ERROR, "Không bóc tách được ảnh sản phẩm từ trang")



class ResultVersionOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: uuid.UUID
    drive_url: str = ""
    version_marker: int
    submitted_at: datetime | None = None
    qc_feedback: str | None = None


class OrderDetailOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    fix_reason: str | None = None  # Admin only, see OrderSummaryOut
    fix_dispute: dict | None = None  # Admin only
    fix_dispute_blocked: str | None = None
    # Admin only: Printerval waits for a confirmation that this Fix was about the template.
    fix_template_confirm: dict | None = None
    # Admin only: Printerval refused the Review push for want of "Đã sửa gì" ({message, requested_at}).
    fix_done_note_request: dict | None = None
    # Admin only: Printerval asks whether the design follows the buyer's note ({delivery_note, requested_at}).
    customer_request_question: dict | None = None
    id: uuid.UUID
    version: int
    external_order_id: str
    state: str
    work_domain: str = "standard"
    batch_id: uuid.UUID | None
    product_name: str | None
    thumbnail_url: str | None
    sku: str | None
    product_category: str | None
    product_variants: list[dict] | None
    multiple_design: bool
    double_sided: bool
    priority_label: str | None
    deadline_at_ext: datetime | None
    deadline_tacahu: datetime | None = None
    order_created_at_ext: datetime | None = None
    created_at_ext: datetime | None = None
    note_outsource: str
    previous_note_outsource: str | None = None
    fix_approved_by_admin: bool = False
    fix_rejected_by_admin: bool = False
    fix_return_count: int = 0
    designer_note: str = ""
    designer_note_released_for_fix: bool = False
    template_missing: bool = False
    template_resolved_at: datetime | None = None
    suppress_note_outsource_for_designer: bool = False
    duplicate_check_status: str = "uncheck"
    custom_config: dict | None
    product_skus: list[dict] | None = None
    assigned_designer_name: str | None = None
    assignment_id: uuid.UUID | None = None
    sub_status: str | None = None
    result_versions: list[ResultVersionOut] = []
    design_tool_url: str | None
    sku_image_url: str | None = None
    external_order_url: str | None = None
    source_files: list[dict] | None = None
    job_templates: list[dict] | None = None
    source_download_all_url: str | None = None
    product_image_urls: list[str] | None = None
    printerval_designer: str | None = None
    platform_designer: str | None = None
    printerval_status: str | None = None
    platform_status: str | None = None
    status_changed_at: datetime | None = None
    is_paid: bool = False
    paid_at: datetime | None = None
    created_at: datetime
    updated_at: datetime



class WorkflowEventOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: str | None = None
    created_at: datetime
    from_state: str | None = None
    to_state: str
    actor_id: str | None = None
    actor_name: str | None = None
    actor_role: str | None = None
    action: str | None = None
    description: str | None = None
    designer_name: str | None = None
    evidence: dict | None = None


class OrderHistoryItemOut(BaseModel):
    id: str
    created_at: datetime
    order_id: str
    external_order_id: str
    product_name: str | None = None
    thumbnail_url: str | None = None
    from_state: str | None = None
    to_state: str
    actor_id: str | None = None
    actor_name: str | None = None
    actor_role: str | None = None
    action: str | None = None
    description: str | None = None
    designer_name: str | None = None
    evidence: dict | None = None


class OrderHistoryListResponse(BaseModel):
    items: list[OrderHistoryItemOut]
    total: int
    page: int
    page_size: int
    total_pages: int


class OrderDetailResponse(BaseModel):
    order: Any
    history: list[WorkflowEventOut | Any]


def _work_note_accessible_order(
    db: Session,
    user: User,
    order_id: str,
    platform_id: uuid.UUID,
) -> Order:
    # Same reach as the order detail page: the Duplicate Board is shared, so a Trello Designer
    # reads the notes (e.g. Support's duplicate link) of every duplicate order, not only their own.
    order = get_order_detail_for_user(
        db, user, order_id, allow_shared_trello=user.role == ROLE_DESIGNER_TRELLO, platform_id=platform_id
    )
    if order is None or (order.platform_id is not None and order.platform_id != platform_id):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Không tìm thấy đơn hàng")
    return order


def _work_note_out(note: OrderWorkNote, author: User, attachments: list[OrderWorkNoteAttachment]) -> dict:
    return {
        "id": str(note.id),
        "body": note.body,
        "author_name": author.full_name or author.username,
        "author_role": author.role,
        "created_at": note.created_at,
        "attachments": [
            {
                "id": str(attachment.id),
                "filename": attachment.original_filename,
                "content_type": attachment.content_type,
                "byte_size": attachment.byte_size,
                "url": f"/api/orders/{note.order_id}/work-notes/{note.id}/attachments/{attachment.id}",
            }
            for attachment in attachments
        ],
    }


class RefreshResponse(BaseModel):
    flash: str
    summary: dict | None = None


class SyncStatusResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    is_running: bool
    last_started_at: datetime | None = None
    last_finished_at: datetime | None = None
    worker_task_id: str | None = None
    last_heartbeat_at: datetime | None = None
    progress: dict | None = None
    last_result: dict | None = None
    last_error: str | None = None


class RefreshRequest(BaseModel):
    # Mirrors Printerval's own filter bar (Loại design job). Only "Tất cả 2D & 3D" is
    # confirmed safe on the fast HTTP API path (docs/phase0-field-map.md §4); any other
    # value routes this crawl through the slower, DOM-verified Playwright fallback
    # instead of guessing an unconfirmed HTTP query value for it (a real past incident:
    # a wrong filter string silently returned 0 orders instead of erroring).
    job_type: str = ALL_JOB_TYPES
    printerval_status: str = "Waiting"
    printerval_designer: str | None = None
    # Plain "YYYY-MM-DD" from the date picker (filters on created_at) — live-confirmed
    # 2026-09-08 against the real site's own find endpoint (date_from/date_to,
    # "YYYY-MM-DD HH:MM:SS"). Only applies on the fast HTTP path (job_type == default).
    date_from: str | None = None
    date_to: str | None = None
    deadline_tacahu: datetime | None = None


class PrintervalLoginStatus(BaseModel):
    session_open: bool


class OrderStatesResponse(BaseModel):
    states: list[str]


class PrintervalOptionsResponse(BaseModel):
    designers: list[str]
    statuses: list[str]
    synced_at: datetime | None = None
    # The mother account's default Printerval Designer ("Mặc định" in the assign dropdowns).
    default_designer: str | None = None


class DefaultDesignerRequest(BaseModel):
    designer: str | None = Field(default=None, max_length=255)


class PrintervalAssignmentPayload(BaseModel):
    # Optional: a quick Printerval-only edit (e.g. from the read-only status mirror
    # tab) doesn't need to also assign this order to an internal designer — only the
    # site-side Designer/Status actually change then. When given, the internal
    # Assignment/state are updated too, same as before.
    designer_id: str | None = None
    printerval_designer: str
    printerval_status: str = "Doing"


class PrintervalAssignmentResponse(BaseModel):
    request_id: uuid.UUID
    lifecycle: str


class BulkPrintervalAssignmentPayload(BaseModel):
    order_ids: list[str]
    designer_id: str | None = None
    printerval_designer: str | None = None
    printerval_status: str = "Doing"


class BulkPrintervalAssignmentResponse(BaseModel):
    request_ids: list[uuid.UUID]
    queued_count: int


@router.get("/order-states", response_model=OrderStatesResponse)
def api_order_states(user: User = Depends(get_current_user)):
    return OrderStatesResponse(states=[s.value for s in OrderState])


def _summarize_orders(db: Session, user: User, orders: list[Order]) -> list[OrderSummaryOut]:
    """List rows for ``orders``: designer names, assignment ids and the latest Printerval request."""
    order_ids = [o.id for o in orders]
    assignments = (
        db.query(Assignment, User)
        .join(User, User.id == Assignment.designer_id)
        .filter(Assignment.order_id.in_(order_ids), Assignment.status == "approved")
        .all()
        if order_ids
        else []
    )
    designer_map = {a.order_id: u.full_name or u.username for a, u in assignments}
    designer_id_map = {a.order_id: u.id for a, u in assignments}
    assignment_id_map = {a.order_id: a.id for a, _ in assignments}
    # Only the newest request per order is shown, so let Postgres pick it (DISTINCT ON)
    # instead of pulling every request ever made for every order.
    requests = (
        db.query(PrintervalAssignmentRequest)
        .filter(PrintervalAssignmentRequest.order_id.in_(order_ids))
        .distinct(PrintervalAssignmentRequest.order_id)
        .order_by(
            PrintervalAssignmentRequest.order_id,
            PrintervalAssignmentRequest.created_at.desc(),
        )
        .all()
        if order_ids
        else []
    )
    request_map = {request.order_id: request for request in requests}

    is_admin = user.role == ROLE_ADMIN
    fix_reason_map = (
        fix_reasons(db, [o.id for o in orders if o.state == OrderState.REVISION.value]) if is_admin else {}
    )
    out_list = []
    for o in orders:
        item = OrderSummaryOut.model_validate(o)
        item.fix_reason = fix_reason_map.get(o.id)
        if is_admin and (o.fix_dispute or o.state == OrderState.REVISION.value):
            dispute_view = fix_dispute.view(o)
            item.fix_dispute = dispute_view["dispute"]
            item.fix_dispute_blocked = dispute_view["blocked_reason"]
        elif not is_admin:
            item.fix_dispute = None
        item.assigned_designer_name = designer_map.get(o.id)
        if not item.assigned_designer_name and (
            (user.printerval_designer_option and o.printerval_designer == user.printerval_designer_option)
            or (user.full_name and o.printerval_designer == user.full_name)
        ):
            item.assigned_designer_name = user.full_name or user.username
        item.assigned_designer_id = designer_id_map.get(o.id)
        item.assignment_id = assignment_id_map.get(o.id)
        latest_request = request_map.get(o.id)
        item.printerval_assignment_lifecycle = latest_request.lifecycle if latest_request else None
        if latest_request and latest_request.lifecycle in ("failed", "unknown_outcome"):
            item.printerval_assignment_error = (
                f"{latest_request.error_class}: {latest_request.error_message}"
                if latest_request.error_message
                else latest_request.error_class
            )
        if not is_admin:
            item = sanitize_order_summary_for_designer(item)
        out_list.append(item)
    return out_list


@router.get("/orders", response_model=OrdersListResponse)
def api_orders_list(
    status_filter: str | None = Query(default=None, alias="status"),
    batch_id: str | None = None,
    designer_id: str | None = None,
    work_domain: str | None = None,
    duplicate_check_status: str | None = None,
    user: User = Depends(get_current_user),
    platform_id: uuid.UUID = Depends(get_current_platform_id),
    db: Session = Depends(get_db),
):
    orders = list_orders_for_user(
        db,
        user,
        status=status_filter,
        batch_id=batch_id,
        designer_id=designer_id,
        platform_id=platform_id,
        work_domain=work_domain,
        duplicate_check_status=duplicate_check_status,
    )
    out_list = _summarize_orders(db, user, orders)

    submitted_count = (
        count_support_submitted_orders(db, platform_id)
        if user.role == ROLE_SUPPORT
        else None
    )
    return OrdersListResponse(orders=out_list, submitted_count=submitted_count)


@router.get("/orders/platform-designers")
def api_orders_platform_designers(
    user: User = Depends(require_role(ROLE_ADMIN)),
    platform_id: uuid.UUID = Depends(get_current_platform_id),
    db: Session = Depends(get_db),
):
    """Distinct Printerval designer names seen on this platform's orders (crawl filter options)."""
    rows = (
        db.query(Order.printerval_designer)
        .filter(Order.platform_id == platform_id, Order.printerval_designer.is_not(None))
        .distinct()
        .order_by(Order.printerval_designer)
        .all()
    )
    return {"designers": [name for (name,) in rows if name]}


@router.get("/orders/page")
def api_orders_page(
    tab: str | None = None,
    doing_sub: str = "all",
    fix_sub: str = "all",
    q: str = "",
    status_filter: str | None = Query(default=None, alias="status"),
    designer_id: str | None = None,
    platform_status: str | None = None,
    batch: str | None = None,
    date_field: str = "status_changed_at",
    date_from: date | None = None,
    date_to: date | None = None,
    fix_returned: bool = False,
    synced_images: bool = False,
    check_status: str | None = Query(default=None, pattern="^(unchecked|checked)$"),
    sort_field: str = "status_changed_at",
    sort_dir: str = "desc",
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=100, ge=1, le=order_pages.MAX_PAGE_SIZE),
    ids_only: bool = False,
    user: User = Depends(
        require_any_role(ROLE_ADMIN, ROLE_SUPPORT, ROLE_DESIGNER, ROLE_DESIGNER_TRELLO)
    ),
    platform_id: uuid.UUID = Depends(get_current_platform_id),
    db: Session = Depends(get_db),
):
    """One page of the role's order list: tab, filters, sort and pagination run in SQL."""
    role_tabs = order_pages.tabs_for_role(user.role)
    tab = tab or role_tabs[0]
    if tab not in role_tabs:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "tab không hợp lệ")
    if date_field not in order_pages.DATE_FIELDS or sort_field not in order_pages.DATE_FIELDS:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "trường ngày không hợp lệ")
    params = order_pages.PageParams(
        role=user.role,
        tab=tab,
        doing_sub=doing_sub,
        fix_sub=fix_sub,
        q=q,
        status=status_filter,
        designer_id=designer_id,
        platform_status=platform_status,
        batch=batch,
        date_field=date_field,
        date_from=date_from,
        date_to=date_to,
        fix_returned=fix_returned,
        synced_images=synced_images,
        check_status=check_status,
        sort_field=sort_field,
        sort_desc=sort_dir != "asc",
        page=page,
        page_size=page_size,
    )
    loaded = order_pages.load_orders_page(db, user, platform_id, params)
    empty_counts = {key: 0 for key in role_tabs}
    if loaded is None:
        return {"items": [], "ids": [], "total": 0, "page": page, "page_size": page_size,
                "counts": empty_counts, "aux": {"synced_images": 0, "fix_returned": 0}}
    meta, tab_query = loaded
    ordered = order_pages.order_page_query(tab_query, params)
    if ids_only:
        ids = [row[0] for row in ordered.with_entities(Order.id).limit(order_pages.MAX_IDS).all()]
        return {"ids": [str(i) for i in ids], "total": tab_query.count()}
    total = tab_query.count()
    rows = ordered.offset((page - 1) * page_size).limit(page_size).all()
    return {
        "items": _summarize_orders(db, user, rows),
        "submitted_count": (
            count_support_submitted_orders(db, platform_id)
            if user.role == ROLE_SUPPORT
            else None
        ),
        "total": total,
        "page": page,
        "page_size": page_size,
        **meta,
    }


# Declared before /orders/{order_id} — a literal path segment after a path-param
# route of the same method would otherwise never be reached (FastAPI/Starlette
# matches routes in declaration order; "sync-status" would be swallowed as order_id).
@router.get("/orders/sync-status", response_model=SyncStatusResponse)
def api_orders_sync_status(
    user: User = Depends(get_current_user),
    platform_id: uuid.UUID = Depends(get_current_platform_id),
    db: Session = Depends(get_db),
):
    from app.adapters.db.models import PlatformSyncState

    state = db.get(PlatformSyncState, platform_id)
    if state is None:
        return SyncStatusResponse(is_running=False)

    return SyncStatusResponse.model_validate(state)


@router.post("/orders/sync-status/run")
def api_orders_sync_status_run(
    user: User = Depends(require_role("admin")),
    platform_id: uuid.UUID = Depends(get_current_platform_id),
    db: Session = Depends(get_db),
):
    """Trigger a platform-wide status sync job (for Topbar sync button / admin)."""
    from app.api.routes.sync_jobs_api import _dispatch_status_job
    from app.application.sync_jobs import create_or_get_status_sync_job

    platform = db.get(Platform, platform_id)
    if platform is None or not (platform.account_password or platform.session_cookie):
        raise HTTPException(status.HTTP_409_CONFLICT, "Platform chưa có thông tin xác thực Printerval.")
    if not platform.team_outsource:
        raise HTTPException(status.HTTP_409_CONFLICT, "Platform chưa có Team Outsource Printerval.")

    job, created = create_or_get_status_sync_job(
        db,
        platform=platform,
        actor=user,
        order_ids=None,
        filters=None,
    )
    if created:
        _dispatch_status_job(job.id)
    return {"ok": True, "job_id": str(job.id), "message": "Đã bắt đầu đồng bộ toàn bộ đơn hàng trong database."}


@router.post("/orders/sync-status/reset", response_model=SyncStatusResponse)
def api_orders_sync_status_reset(
    user: User = Depends(require_role("admin")),
    platform_id: uuid.UUID = Depends(get_current_platform_id),
    db: Session = Depends(get_db),
):
    """Force reset the is_running lock if stuck."""
    from app.adapters.db.models import PlatformSyncState

    state = db.get(PlatformSyncState, platform_id)
    if state:
        state.is_running = False
        state.last_finished_at = datetime.now(UTC)
        db.commit()
        return SyncStatusResponse.model_validate(state)
    return SyncStatusResponse(is_running=False)


class RefreshOrderDetailResponse(BaseModel):
    ok: bool
    message: str


@router.post("/orders/{order_id}/refresh-detail", response_model=RefreshOrderDetailResponse)
def api_refresh_order_detail(
    order_id: str,
    user: User = Depends(require_role("admin")),
    platform_id: uuid.UUID = Depends(get_current_platform_id),
    db: Session = Depends(get_db),
):
    """"Cập nhật toàn bộ" for one order from the "Trạng Thái Đơn" tab — re-fetches
    everything the crawl's one-time import would have captured (SKU details, source
    files, images, deadline, product info...), for an order that's already past
    that point. import_claimed_orders only ever runs once per order (gated on state);
    this exists because product and source details can change after the first import.
    Synchronous, same shape as /orders/refresh — a single order's detail fetch is
    normally sub-second on the fast HTTP path."""
    order = get_order_detail_for_user(db, user, order_id)
    if order is None or order.platform_id != platform_id:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Order not found for active platform")
    platform = db.get(Platform, platform_id)
    if platform is None or not (platform.account_password or platform.session_cookie) or not platform.team_outsource:
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            "Platform chưa có Session Cookie hoặc mật khẩu, hoặc chưa có Team Outsource Printerval.",
        )
    settings = get_settings()
    with PrintervalApiClient(
        base_url=settings.printerval_api_base_url,
        username=platform.account_username,
        password=platform.account_password,
        team_outsource=platform.team_outsource,
        session_cookie=platform.session_cookie,
    ) as api_client:
        adapter = PrintervalApiAdapter(api_client=api_client, download_images=True)
        result = refresh_order_detail(db, adapter, order)
    if not result["success"]:
        return RefreshOrderDetailResponse(
            ok=False,
            message=f"Không cập nhật được đơn {order.external_order_id} (lỗi ở bước {result['stage']}) — xem dead_letters.",
        )
    return RefreshOrderDetailResponse(ok=True, message=f"Đã cập nhật toàn bộ thông tin đơn {order.external_order_id}.")


@router.get("/orders/{order_id}/printerval-options", response_model=PrintervalOptionsResponse)
@router.get("/orders/{order_id}/platform-options", response_model=PrintervalOptionsResponse)
def api_printerval_options(
    order_id: str,
    user: User = Depends(require_role("admin")),
    platform_id: uuid.UUID = Depends(get_current_platform_id),
    db: Session = Depends(get_db),
):
    order = get_order_detail_for_user(db, user, order_id)
    if order is None or order.platform_id != platform_id:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Order not found for active platform")
    platform = db.get(Platform, platform_id)
    if platform is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Platform not found")
    return PrintervalOptionsResponse(
        designers=platform.printerval_designer_options or [],
        statuses=platform.printerval_status_options or list(PRINTERVAL_STATUSES),
        synced_at=platform.printerval_options_synced_at,
        default_designer=platform_default_designer(platform),
    )


@router.get("/platforms/current/printerval-designers", response_model=PrintervalOptionsResponse)
def api_current_platform_designers(
    user: User = Depends(require_role("admin")),
    platform_id: uuid.UUID = Depends(get_current_platform_id),
    db: Session = Depends(get_db),
):
    """The active mother account's Printerval Designers and its default (no order needed)."""
    platform = db.get(Platform, platform_id)
    if platform is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Platform not found")
    return PrintervalOptionsResponse(
        designers=platform.printerval_designer_options or [],
        statuses=platform.printerval_status_options or list(PRINTERVAL_STATUSES),
        synced_at=platform.printerval_options_synced_at,
        default_designer=platform_default_designer(platform),
    )


@router.put("/platforms/current/default-printerval-designer", response_model=PrintervalOptionsResponse)
def api_set_default_printerval_designer(
    payload: DefaultDesignerRequest,
    user: User = Depends(require_role("admin")),
    platform_id: uuid.UUID = Depends(get_current_platform_id),
    db: Session = Depends(get_db),
):
    """Choose which Printerval Designer "Mặc định" means on the active mother account (null: first listed)."""
    platform = db.get(Platform, platform_id)
    if platform is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Platform not found")
    chosen = (payload.designer or "").strip() or None
    if chosen and chosen not in (platform.printerval_designer_options or []):
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            "Designer này không có trong danh sách Designer Printerval của acc mẹ. Hãy tải lại danh sách trước.",
        )
    before = platform.default_printerval_designer
    platform.default_printerval_designer = chosen
    db.commit()
    logger.info("default Printerval Designer of platform %s set by %s: %r -> %r", platform.id, user.username, before, chosen)
    return PrintervalOptionsResponse(
        designers=platform.printerval_designer_options or [],
        statuses=platform.printerval_status_options or list(PRINTERVAL_STATUSES),
        synced_at=platform.printerval_options_synced_at,
        default_designer=platform_default_designer(platform),
    )


@router.post("/platforms/printerval-options/refresh", response_model=PrintervalOptionsResponse)
@router.post("/platforms/platform-options/refresh", response_model=PrintervalOptionsResponse)
def api_refresh_printerval_options(
    user: User = Depends(require_role("admin")),
    platform_id: uuid.UUID = Depends(get_current_platform_id),
    db: Session = Depends(get_db),
):
    platform = db.get(Platform, platform_id)
    if platform is None or not (platform.account_password or platform.session_cookie) or not platform.team_outsource:
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            "Platform needs a Printerval session cookie or password and team scope",
        )
    settings = get_settings()
    try:
        with PrintervalApiClient(
            base_url=settings.printerval_api_base_url,
            username=platform.account_username,
            password=platform.account_password,
            team_outsource=platform.team_outsource,
            session_cookie=platform.session_cookie,
        ) as client:
            designers = client.list_designer_options()
    except (PrintervalApiConfigurationError, PrintervalApiError) as exc:
        raise HTTPException(
            status.HTTP_502_BAD_GATEWAY,
            "Could not load Printerval Designer options",
        ) from exc
    platform.printerval_designer_options = designers
    platform.printerval_status_options = list(PRINTERVAL_STATUSES)
    platform.printerval_options_synced_at = datetime.now(UTC)
    db.commit()
    return PrintervalOptionsResponse(
        designers=designers,
        statuses=platform.printerval_status_options,
        synced_at=platform.printerval_options_synced_at,
        default_designer=platform_default_designer(platform),
    )


@router.post(
    "/orders/{order_id}/printerval-assignment",
    response_model=PrintervalAssignmentResponse,
)
@router.post(
    "/orders/{order_id}/platform-assignment",
    response_model=PrintervalAssignmentResponse,
)
def api_printerval_assignment(
    order_id: str,
    payload: PrintervalAssignmentPayload,
    user: User = Depends(require_role("admin")),
    platform_id: uuid.UUID = Depends(get_current_platform_id),
    db: Session = Depends(get_db),
):
    order = get_order_detail_for_user(db, user, order_id)
    if order is None or order.platform_id != platform_id:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Order not found for active platform")
    designer: User | None = None
    if payload.designer_id:
        try:
            designer = db.get(User, uuid.UUID(payload.designer_id))
        except ValueError:
            designer = None
        if designer is None or not designer.active:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "Designer not found")
    if not payload.printerval_designer.strip():
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Printerval Designer is required")
    if payload.printerval_status not in PRINTERVAL_STATUSES:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Invalid Printerval status")
    if designer is not None:
        assignment = (
            db.query(Assignment)
            .filter(
                Assignment.order_id == order.id,
                Assignment.status.in_(("draft", "approved")),
            )
            .order_by(Assignment.created_at.desc())
            .first()
        )
        if assignment is None:
            assignment = Assignment(order_id=order.id, designer_id=designer.id, status="approved")
            db.add(assignment)
        else:
            assignment.designer_id = designer.id
            assignment.status = "approved"
        order.state = OrderState.WAITING.value
    try:
        request = create_request(
            db,
            order=order,
            # A pure Printerval-only edit (no internal designer chosen) still needs an
            # internal_designer_id for the audit trail (NOT NULL) — the acting admin
            # is the correct "who did this", not a guessed/forced designer pick.
            internal_designer=designer or user,
            platform_id=platform_id,
            designer_option=payload.printerval_designer,
            target_status=payload.printerval_status,
        )
    except PrintervalAssignmentValidationError as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(exc)) from exc
    from app.workers.assignment_sync_tasks import sync_printerval_assignment_request

    sync_printerval_assignment_request.delay(str(request.id))
    return PrintervalAssignmentResponse(request_id=request.id, lifecycle=request.lifecycle)


@router.post(
    "/orders/bulk-printerval-assignment",
    response_model=BulkPrintervalAssignmentResponse,
)
@router.post(
    "/orders/bulk-platform-assignment",
    response_model=BulkPrintervalAssignmentResponse,
)
def api_bulk_printerval_assignment(
    payload: BulkPrintervalAssignmentPayload,
    user: User = Depends(require_role("admin")),
    platform_id: uuid.UUID = Depends(get_current_platform_id),
    db: Session = Depends(get_db),
):
    if not payload.order_ids:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Danh sách đơn hàng không được để trống")
    designer: User | None = None
    if payload.designer_id:
        try:
            designer_id = uuid.UUID(payload.designer_id)
        except ValueError as exc:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "Invalid designer ID") from exc
        designer = db.get(User, designer_id)
        if designer is None or not designer.active:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "Designer not found")

    has_printerval_designer = bool(payload.printerval_designer and payload.printerval_designer.strip())
    if payload.printerval_status not in PRINTERVAL_STATUSES:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Invalid Printerval status")
    try:
        order_ids = [uuid.UUID(order_id) for order_id in payload.order_ids]
    except ValueError as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Invalid order ID") from exc
    if len(set(order_ids)) != len(order_ids):
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Danh sách đơn hàng bị trùng")
    orders = db.query(Order).filter(Order.id.in_(order_ids)).all()
    if len(orders) != len(order_ids) or any(order.platform_id != platform_id for order in orders):
        raise HTTPException(
            status.HTTP_404_NOT_FOUND,
            "Mỗi đơn phải thuộc platform đang chọn",
        )

    # If Printerval Designer is provided, use the full request lifecycle
    if has_printerval_designer:
        requests: list[PrintervalAssignmentRequest] = []
        for order in orders:
            if designer is not None:
                assignment = (
                    db.query(Assignment)
                    .filter(
                        Assignment.order_id == order.id,
                        Assignment.status.in_(("draft", "approved")),
                    )
                    .order_by(Assignment.created_at.desc())
                    .first()
                )
                if assignment is None:
                    db.add(Assignment(order_id=order.id, designer_id=designer.id, status="approved"))
                else:
                    assignment.designer_id = designer.id
                    assignment.status = "approved"
                order.state = OrderState.WAITING.value
            try:
                requests.append(
                    create_request(
                        db,
                        order=order,
                        internal_designer=designer or user,
                        platform_id=platform_id,
                        designer_option=payload.printerval_designer.strip(),
                        target_status=payload.printerval_status,
                    )
                )
            except PrintervalAssignmentValidationError as exc:
                raise HTTPException(status.HTTP_400_BAD_REQUEST, str(exc)) from exc

        from app.workers.assignment_sync_tasks import sync_printerval_assignment_request

        for request in requests:
            sync_printerval_assignment_request.delay(str(request.id))
        return BulkPrintervalAssignmentResponse(
            request_ids=[request.id for request in requests],
            queued_count=len(requests),
        )

    # Status-only update (or with optional internal designer change)
    from app.workers.assignment_sync_tasks import sync_order_review_to_printerval_task

    status_state_map = {
        "Doing": OrderState.IN_PROGRESS,
        "Review": OrderState.QC_PENDING,
        "Fix": OrderState.REVISION,
        "Done": OrderState.DONE,
        "Waiting": OrderState.WAITING,
        "Skipped": OrderState.DONE,
    }
    mapped_state = status_state_map.get(payload.printerval_status)

    for order in orders:
        if designer is not None:
            assignment = (
                db.query(Assignment)
                .filter(
                    Assignment.order_id == order.id,
                    Assignment.status.in_(("draft", "approved")),
                )
                .order_by(Assignment.created_at.desc())
                .first()
            )
            if assignment is None:
                db.add(Assignment(order_id=order.id, designer_id=designer.id, status="approved"))
            else:
                assignment.designer_id = designer.id
                assignment.status = "approved"
        if mapped_state:
            order.state = mapped_state.value
            order.status_changed_at = datetime.now(UTC)
        order.printerval_status = payload.printerval_status.lower()
        order.printerval_status_synced_at = datetime.now(UTC)

        # Trigger background task to push status to Printerval via direct HTTP API
        sync_order_review_to_printerval_task.delay(str(order.id), None, payload.printerval_status)

    db.commit()
    return BulkPrintervalAssignmentResponse(
        request_ids=[],
        queued_count=len(orders),
    )



STATE_LABEL_VI: dict[str, str] = {
    "OPEN": "Waiting",
    "WAITING": "Waiting",
    "OPEN_FOR_ALLOCATION": "Waiting",
    "DISCOVERED": "Waiting",
    "PENDING": "Waiting",
    "IN_PROGRESS": "Doing",
    "DOING": "Doing",
    "ASSIGNED": "Doing",
    "QC_PENDING": "Review",
    "REVIEW": "Review",
    "REVISION": "Fix",
    "FIX": "Fix",
    "REVISION_REQUESTED": "Fix",
    "DONE": "Done",
    "COMPLETED": "Done",
    "CLAIMED_IMPORTED": "Done",
    "CANCELLED": "Đã hủy",
    "EXCEPTION": "Lỗi",
}


def get_friendly_state_label(state: str | None) -> str:
    if not state:
        return "Mới"
    return STATE_LABEL_VI.get(state.upper(), state)


def format_event_description(
    from_state: str | None,
    to_state: str,
    action: str | None,
    actor_name: str | None,
    actor_role: str | None,
    designer_name: str | None,
    raw_desc: str | None = None,
    evidence: dict | None = None,
) -> str:
    from_st = (from_state or "").upper()
    to_st = (to_state or "").upper()
    act = (action or "").upper()
    role_prefix = {"admin": "Admin ", "designer": "Designer ", "support": "Support "}.get(actor_role or "", "")
    actor_display = f"{role_prefix}{actor_name}" if actor_name else ""

    # If raw_desc is already custom and good (not the default 'Chuyển trạng thái từ...')
    if raw_desc and not raw_desc.startswith("Chuyển trạng thái từ ") and "chuyển trạng thái từ " not in raw_desc.lower():
        return raw_desc

    # Duplicate classification: who decided matters in a dispute over Support pay, so say it plainly
    # (these used to fall into the generic "phân công đơn" wording below).
    ev = evidence or {}
    who = actor_display or "Hệ thống"
    if act == "DUPLICATE_STATUS_CHANGED":
        label = {
            "duplicate": "Trùng lặp",
            "non_duplicate": "Không trùng lặp",
            "uncheck": "Chưa kiểm tra",
        }.get(str(ev.get("to_check_status") or ""), str(ev.get("to_check_status") or "?"))
        return f"{who} phân loại đơn: {label}"
    if act == "WORK_DOMAIN_CHANGED":
        if ev.get("to_domain") == "duplicate":
            return f"{who} chuyển đơn sang Trùng lặp (Duplicate Board)"
        return f"{who} chuyển đơn về Không trùng lặp"

    if act == "UPDATE_RESULT_LINK":
        return f"{who} cập nhật link bài thiết kế (bản v{ev.get('version_marker', '?')})"

    # Assignment
    if act in ("ASSIGN", "REASSIGN") or (from_st in ("OPEN", "DISCOVERED", "OPEN_FOR_ALLOCATION") and to_st in ("WAITING", "IN_PROGRESS", "DOING")):
        target_des = designer_name or "Designer"
        if actor_display:
            return f"{actor_display} phân công đơn cho {target_des}"
        return f"Phân công đơn cho {target_des}"

    # Waiting -> Doing
    if (from_st in ("WAITING", "OPEN_FOR_ALLOCATION", "DISCOVERED", "PENDING", "OPEN", "") and to_st in ("IN_PROGRESS", "DOING")) or act == "START_DOING":
        if actor_display:
            return f"{actor_display} nhận đơn vào Doing"
        return "Nhận đơn vào Doing"

    # Doing -> Review (Initial submission)
    if (from_st in ("IN_PROGRESS", "DOING", "ASSIGNED") and to_st in ("QC_PENDING", "REVIEW")) or (act == "SUBMIT_REVIEW" and from_st not in ("REVISION", "FIX", "REVISION_REQUESTED")):
        if actor_display:
            return f"{actor_display} nộp bài sang Review"
        return "Designer nộp bài sang Review"

    # Fix -> Review (Resubmission after fix)
    if (from_st in ("REVISION", "FIX", "REVISION_REQUESTED") and to_st in ("QC_PENDING", "REVIEW")) or act == "RESUBMIT_FIX":
        if actor_display:
            return f"{actor_display} nộp lại bài sau khi fix"
        return "Designer nộp lại bài sau khi fix"

    # Review -> Fix (Admin requests fix)
    if (from_st in ("QC_PENDING", "REVIEW") and to_st in ("REVISION", "FIX", "REVISION_REQUESTED")) or act == "REQUEST_FIX":
        if actor_display:
            return f"{actor_display} yêu cầu sửa bài (Fix)"
        return "Admin yêu cầu sửa bài (Fix)"

    # Review -> Done (Admin approves)
    if (from_st in ("QC_PENDING", "REVIEW") and to_st in ("DONE", "COMPLETED")) or act == "APPROVE_DONE":
        if actor_display:
            return f"{actor_display} duyệt hoàn thành đơn hàng (Done)"
        return "Admin duyệt hoàn thành đơn hàng (Done)"

    # Review -> Doing (Revert to edit)
    if (from_st in ("QC_PENDING", "REVIEW") and to_st in ("IN_PROGRESS", "DOING")) or act == "REVERT_TO_DOING":
        if actor_display:
            return f"{actor_display} chuyển lại về Doing để chỉnh sửa"
        return "Chuyển lại về Doing để chỉnh sửa"

    # Move to Waiting
    if to_st in ("WAITING", "OPEN_FOR_ALLOCATION") or act == "SET_WAITING":
        if actor_display:
            return f"{actor_display} chuyển đơn về Waiting"
        return "Chuyển đơn về Waiting"

    # Flag missing template
    if act == "FLAG_MISSING_TEMPLATE":
        if actor_display:
            return f"{actor_display} báo đơn thiếu template"
        return "Designer báo đơn thiếu template"

    # Generic friendly fallback
    from_lbl = get_friendly_state_label(from_state)
    to_lbl = get_friendly_state_label(to_state)
    if actor_display:
        return f"{actor_display}: {from_lbl} → {to_lbl}"
    return f"{from_lbl} → {to_lbl}"


@router.get("/orders/{order_id}/work-notes")
def api_list_order_work_notes(
    order_id: str,
    user: User = Depends(require_any_role(ROLE_ADMIN, ROLE_DESIGNER, ROLE_DESIGNER_TRELLO, ROLE_SUPPORT)),
    platform_id: uuid.UUID = Depends(get_current_platform_id),
    db: Session = Depends(get_db),
):
    order = _work_note_accessible_order(db, user, order_id, platform_id)
    notes = (
        db.query(OrderWorkNote)
        .filter(OrderWorkNote.order_id == order.id)
        .order_by(OrderWorkNote.created_at.asc())
        .all()
    )
    read_state = (
        db.query(OrderWorkNoteRead)
        .filter(OrderWorkNoteRead.order_id == order.id, OrderWorkNoteRead.user_id == user.id)
        .one_or_none()
    )
    has_unread_update = bool(
        notes
        and any(
            note.author_id != user.id
            and (read_state is None or note.created_at > read_state.last_seen_at)
            for note in notes
        )
    )
    if notes:
        last_seen_at = notes[-1].created_at
        if read_state is None:
            db.add(OrderWorkNoteRead(order_id=order.id, user_id=user.id, last_seen_at=last_seen_at))
        elif last_seen_at > read_state.last_seen_at:
            read_state.last_seen_at = last_seen_at
        db.commit()

    if not notes:
        return {"notes": [], "has_unread_update": False}
    author_ids = {note.author_id for note in notes}
    authors = {author.id: author for author in db.query(User).filter(User.id.in_(author_ids)).all()}
    note_ids = [note.id for note in notes]
    attachments_by_note: dict[uuid.UUID, list[OrderWorkNoteAttachment]] = {note_id: [] for note_id in note_ids}
    for attachment in (
        db.query(OrderWorkNoteAttachment)
        .filter(OrderWorkNoteAttachment.note_id.in_(note_ids))
        .order_by(OrderWorkNoteAttachment.created_at.asc())
        .all()
    ):
        attachments_by_note[attachment.note_id].append(attachment)
    return {
        "has_unread_update": has_unread_update,
        "notes": [
            _work_note_out(note, authors[note.author_id], attachments_by_note[note.id])
            for note in notes
            if note.author_id in authors
        ]
    }


@router.post("/orders/{order_id}/work-notes", status_code=status.HTTP_201_CREATED)
async def api_create_order_work_note(
    order_id: str,
    body: str = Form(default=""),
    request_id: str = Form(min_length=1, max_length=128),
    images: list[UploadFile] = File(default=[]),
    user: User = Depends(require_any_role(ROLE_ADMIN, ROLE_DESIGNER, ROLE_DESIGNER_TRELLO, ROLE_SUPPORT)),
    platform_id: uuid.UUID = Depends(get_current_platform_id),
    db: Session = Depends(get_db),
):
    order = _work_note_accessible_order(db, user, order_id, platform_id)
    note = await create_work_note(
        db,
        order_id=order.id,
        author=user,
        body=body,
        idempotency_key=request_id,
        images=images,
    )
    attachments = (
        db.query(OrderWorkNoteAttachment)
        .filter(OrderWorkNoteAttachment.note_id == note.id)
        .order_by(OrderWorkNoteAttachment.created_at.asc())
        .all()
    )
    return _work_note_out(note, user, attachments)


@router.get("/orders/{order_id}/work-notes/{note_id}/attachments/{attachment_id}")
def api_download_order_work_note_attachment(
    order_id: str,
    note_id: uuid.UUID,
    attachment_id: uuid.UUID,
    user: User = Depends(require_any_role(ROLE_ADMIN, ROLE_DESIGNER, ROLE_DESIGNER_TRELLO, ROLE_SUPPORT)),
    platform_id: uuid.UUID = Depends(get_current_platform_id),
    db: Session = Depends(get_db),
):
    order = _work_note_accessible_order(db, user, order_id, platform_id)
    attachment = (
        db.query(OrderWorkNoteAttachment)
        .join(OrderWorkNote, OrderWorkNote.id == OrderWorkNoteAttachment.note_id)
        .filter(
            OrderWorkNoteAttachment.id == attachment_id,
            OrderWorkNoteAttachment.note_id == note_id,
            OrderWorkNote.order_id == order.id,
        )
        .one_or_none()
    )
    if attachment is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Không tìm thấy ảnh ghi chú")
    path = (PRIVATE_WORK_NOTE_ASSETS_DIR / attachment.storage_key).resolve()
    if PRIVATE_WORK_NOTE_ASSETS_DIR.resolve() not in path.parents or not path.is_file():
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Không tìm thấy ảnh ghi chú")
    from fastapi.responses import FileResponse

    return FileResponse(
        path,
        media_type=attachment.content_type,
        filename=attachment.original_filename,
        content_disposition_type="inline",
        headers={"Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff"},
    )


@router.get("/orders/{order_id}", response_model=OrderDetailResponse)
def api_order_detail(
    order_id: str, request: Request, user: User = Depends(get_current_user), db: Session = Depends(get_db)
):
    order = get_order_detail_for_user(
        db,
        user,
        order_id,
        allow_shared_trello=user.role == ROLE_DESIGNER_TRELLO,
        # Support: the mother account it picked; everyone else: their own (Admin unchanged).
        platform_id=get_current_platform_id(request, user, db) if user.role == ROLE_SUPPORT else user.platform_id,
    )
    if order is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Order not found")
    history = get_order_history(db, order_id)

    assignment = (
        db.query(Assignment, User)
        .join(User, User.id == Assignment.designer_id)
        .filter(Assignment.order_id == order.id, Assignment.status != "cancelled")
        .first()
    )

    # 1. Defensive model validation for order_out
    try:
        order_out = OrderDetailOut.model_validate(order)
    except Exception as exc:
        logger.warning("Pydantic validation fallback for order %s: %s", order.id, exc)
        clean_config = order.custom_config if isinstance(order.custom_config, dict) else None
        clean_sources = order.source_files if isinstance(order.source_files, list) else None
        clean_skus = order.product_skus if isinstance(order.product_skus, list) else None
        clean_variants = order.product_variants if isinstance(order.product_variants, list) else None

        raw_dict = {
            "id": order.id,
            "version": order.version,
            "external_order_id": order.external_order_id,
            "state": order.state,
            "work_domain": order.work_domain or "standard",
            "batch_id": order.batch_id,
            "product_name": order.product_name,
            "thumbnail_url": order.thumbnail_url,
            "sku": order.sku,
            "product_category": order.product_category,
            "product_variants": clean_variants,
            "multiple_design": bool(order.multiple_design),
            "double_sided": bool(order.double_sided),
            "priority_label": order.priority_label,
            "deadline_at_ext": order.deadline_at_ext,
            "deadline_tacahu": order.deadline_tacahu,
            "order_created_at_ext": order.order_created_at_ext,
            "created_at_ext": order.created_at_ext,
            "note_outsource": order.note_outsource or "",
            "previous_note_outsource": order.previous_note_outsource,
            "fix_approved_by_admin": bool(order.fix_approved_by_admin),
            "fix_rejected_by_admin": bool(order.fix_rejected_by_admin),
            "fix_return_count": order.fix_return_count or 0,
            "designer_note": order.designer_note or "",
            "designer_note_released_for_fix": bool(order.designer_note_released_for_fix),
            "template_missing": bool(order.template_missing),
            "template_resolved_at": order.template_resolved_at,
            "suppress_note_outsource_for_designer": bool(order.suppress_note_outsource_for_designer),
            "duplicate_check_status": order.duplicate_check_status or "uncheck",
            "custom_config": clean_config,
            "product_skus": clean_skus,
            "source_files": clean_sources,
            "product_image_urls": order.product_image_urls,
            "printerval_designer": order.printerval_designer,
            "platform_designer": order.printerval_designer,
            "printerval_status": order.printerval_status,
            "platform_status": order.printerval_status,
            "status_changed_at": order.status_changed_at,
            "is_paid": bool(order.is_paid),
            "paid_at": order.paid_at,
            "created_at": order.created_at,
            "updated_at": order.updated_at,
        }
        order_out = OrderDetailOut.model_validate(raw_dict)

    if user.role == ROLE_ADMIN:  # everyone else goes through the Designer sanitizer below
        order_out.job_templates = sanitize_job_templates(order.job_templates)

    # 2. Defensive custom config & sources normalization
    try:
        from app.adapters.printerval.row_mapper import normalize_order_custom_config_and_sources
        norm_config, norm_sources = normalize_order_custom_config_and_sources(
            order.custom_config, order.source_files, order.product_skus
        )
        if norm_config is not None:
            order_out.custom_config = norm_config
        if norm_sources is not None:
            order_out.source_files = norm_sources
    except Exception as exc:
        logger.warning("Normalizer exception for order %s: %s", order.id, exc)

    if not order_out.product_image_urls and order.thumbnail_url:
        order_out.product_image_urls = [order.thumbnail_url]

    if assignment:
        asgn_obj, des_user = assignment
        order_out.assigned_designer_name = des_user.full_name or des_user.username
        order_out.assignment_id = asgn_obj.id
        order_out.sub_status = asgn_obj.sub_status
        try:
            versions = (
                db.query(ResultVersion)
                .filter(ResultVersion.assignment_id == asgn_obj.id)
                .order_by(ResultVersion.version_marker.asc())
                .all()
            )
            order_out.result_versions = [
                ResultVersionOut.model_validate(v) for v in versions
            ]
        except Exception as exc:
            logger.warning("ResultVersion validation error for order %s: %s", order.id, exc)
            order_out.result_versions = []

    actor_ids = {e.actor_id for e in history if e.actor_id}
    actors_map = {}
    if actor_ids:
        try:
            users = db.query(User).filter(User.id.in_(actor_ids)).all()
            actors_map = {u.id: (u.full_name or u.username, u.role) for u in users}
        except Exception:
            pass

    history_out = []
    for e in history:
        try:
            ev_dict = e.evidence if isinstance(e.evidence, dict) else {}
            actor_info = actors_map.get(e.actor_id)
            actor_name = ev_dict.get("actor_name") or (actor_info[0] if actor_info else None)
            actor_role = ev_dict.get("actor_role") or (actor_info[1] if actor_info else None)
            action = ev_dict.get("action")
            designer_name = ev_dict.get("designer_name")
            description = format_event_description(
                from_state=e.from_state,
                to_state=e.to_state,
                action=action,
                actor_name=actor_name,
                actor_role=actor_role,
                designer_name=designer_name,
                raw_desc=ev_dict.get("description"),
                evidence=ev_dict,
            )

            history_out.append(
                WorkflowEventOut(
                    id=str(e.id),
                    created_at=e.created_at,
                    from_state=e.from_state,
                    to_state=e.to_state,
                    actor_id=str(e.actor_id) if e.actor_id else None,
                    actor_name=actor_name,
                    actor_role=actor_role,
                    action=action,
                    description=description,
                    designer_name=designer_name,
                    evidence=ev_dict,
                )
            )
        except Exception as exc:
            logger.warning("History event parsing exception for event %s: %s", getattr(e, 'id', None), exc)

    is_admin = user.role == ROLE_ADMIN
    if is_admin and order.state == OrderState.REVISION.value:
        order_out.fix_reason = fix_chat_text(db, order)
    if is_admin and (order.fix_dispute or order.state == OrderState.REVISION.value):
        dispute_view = fix_dispute.view(order)
        order_out.fix_dispute = dispute_view["dispute"]
        order_out.fix_dispute_blocked = dispute_view["blocked_reason"]
    if is_admin:
        pending = pending_template_confirm(db, order)
        if pending is not None:
            template = (pending.payload or {}).get("fix_template") or {}
            order_out.fix_template_confirm = {
                "round": template.get("round"),
                "url": template.get("url"),
                "note": template.get("note"),
                "requested_at": pending.created_at,
            }
        asked = pending_push_question(db, order, "fix_done_note")
        if asked is not None:
            order_out.fix_done_note_request = {
                "message": (asked.payload or {}).get("error"),
                "requested_at": asked.created_at,
            }
        asked = pending_push_question(db, order, "customer_request")
        if asked is not None:
            order_out.customer_request_question = {
                "delivery_note": (asked.payload or {}).get("delivery_note") or "",
                "requested_at": asked.created_at,
            }
    if not is_admin:
        order_out = sanitize_order_detail_for_designer(order_out)
        history_out = []

    return OrderDetailResponse(
        order=order_out,
        history=history_out,
    )


@router.post("/orders/refresh", response_model=RefreshResponse)
def api_orders_refresh(
    payload: RefreshRequest = RefreshRequest(),
    user: User = Depends(require_any_role(ROLE_ADMIN, ROLE_SUPPORT)),
    platform_id: uuid.UUID = Depends(get_current_platform_id),
    db: Session = Depends(get_db),
):
    try:
        if payload.deadline_tacahu is None:
            raise HTTPException(
                status.HTTP_422_UNPROCESSABLE_ENTITY,
                "Vui lòng chọn Deadline Tacahu cho đợt đơn này.",
            )
        deadline_tacahu = payload.deadline_tacahu
        if deadline_tacahu.tzinfo is None:
            deadline_tacahu = deadline_tacahu.replace(tzinfo=ZoneInfo("Asia/Ho_Chi_Minh"))
        deadline_tacahu = deadline_tacahu.astimezone(UTC)
        settings = get_settings()
        platform = db.get(Platform, platform_id)
        if (
            platform is None
            or not platform.account_username
            or not (platform.account_password or platform.session_cookie)
            or not platform.team_outsource
        ):
            return RefreshResponse(
                flash="Platform chưa có Session Cookie hoặc mật khẩu, hoặc chưa có Team Outsource Printerval."
            )
        crawl_username = platform.account_username
        crawl_password = platform.account_password
        crawl_team_outsource = platform.team_outsource

        with PrintervalApiClient(
            base_url=settings.printerval_api_base_url,
            username=crawl_username,
            password=crawl_password,
            team_outsource=crawl_team_outsource,
            session_cookie=platform.session_cookie,
        ) as api_client:
            adapter = PrintervalApiAdapter(api_client=api_client, download_images=False)
            summary = scan_orders_fast(
                db,
                adapter,
                platform_id=platform_id,
                status=payload.printerval_status,
                designer=payload.printerval_designer,
                job_type=payload.job_type,
                date_from=f"{payload.date_from} 00:00:00" if payload.date_from else None,
                date_to=f"{payload.date_to} 23:59:59" if payload.date_to else None,
                deadline_tacahu=deadline_tacahu,
            )
        flash = (
            f"Đã quét nhanh qua API ({crawl_username}): {summary['scanned']} đơn khớp bộ lọc, "
            f"{summary['added']} đơn mới"
        )
        flash += "."
        notify_support_new_waiting_orders(
            db, platform_id=platform_id, added=int(summary.get("added_waiting", 0))
        )
        return RefreshResponse(flash=flash, summary=summary)
    except DiscoverFailedError:
        db.rollback()
        flash = (
            f"Crawl thất bại khi tìm đơn mới cho tài khoản '{crawl_username}' — "
            "có thể tài khoản/mật khẩu chưa đúng hoặc team_outsource không khớp. "
            "Xem bảng dead_letters (source=crawl.discover_waiting_orders) để biết chi tiết lỗi."
        )
        return RefreshResponse(flash=flash)
    except Exception as exc:
        db.rollback()
        flash = f"Crawl thất bại ({crawl_username}): {str(exc)}"
        return RefreshResponse(flash=flash)


@router.get("/printerval-login/status", response_model=PrintervalLoginStatus)
@router.get("/platform-login/status", response_model=PrintervalLoginStatus)
def api_printerval_login_status(user: User = Depends(require_role("admin"))):
    return PrintervalLoginStatus(session_open=login_session.is_session_open())


@router.post("/printerval-login/start", response_model=PrintervalLoginStatus)
@router.post("/platform-login/start", response_model=PrintervalLoginStatus)
def api_printerval_login_start(user: User = Depends(require_role("admin"))):
    login_session.start_session()
    return PrintervalLoginStatus(session_open=True)


@router.post("/printerval-login/done", response_model=PrintervalLoginStatus)
@router.post("/platform-login/done", response_model=PrintervalLoginStatus)
def api_printerval_login_done(user: User = Depends(require_role("admin"))):
    login_session.close_session()
    return PrintervalLoginStatus(session_open=False)


class AssignOrderRequest(BaseModel):
    designer_id: str


def _trigger_printerval_assignment_sync(order: Order, designer: User) -> str:
    """Enqueues the background job that mirrors this assignment onto Printerval (set
    Designer + status=Doing) — never runs inline (Playwright is slow), never touches
    our own state machine (claude.md §5 — the designer's own "Bắt đầu" action still
    owns ASSIGNED -> IN_PROGRESS). Returns a short status message for the response,
    it does not wait for the sync itself to finish."""
    if not designer.printerval_designer_option:
        return (
            f"Đã phân công nội bộ cho {designer.full_name or designer.username}. "
            "Designer này CHƯA có tên đăng ký trên Printerval (xem Quản Lý Tài Khoản) "
            "nên KHÔNG đồng bộ sang Printerval — chỉ lưu nội bộ."
        )
    from app.workers.assignment_sync_tasks import sync_assignment_to_printerval_task

    sync_assignment_to_printerval_task.delay(str(order.id), str(designer.id))
    return "Đã phân công nội bộ, đang đồng bộ sang Printerval trong nền (Doing + đổi Designer)."


@router.post("/orders/{order_id}/assign")
def api_assign_order(
    order_id: str,
    payload: AssignOrderRequest,
    user: User = Depends(require_role("admin")),
    db: Session = Depends(get_db),
):
    order = get_order_detail_for_user(db, user, order_id)
    if order is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Order not found")

    try:
        designer_uuid = uuid.UUID(payload.designer_id)
    except ValueError:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Invalid designer ID")

    designer = db.get(User, designer_uuid)
    if designer is None or not designer.active:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Designer not found or inactive")

    # Update or create assignment
    existing_assignment = (
        db.query(Assignment)
        .filter(
            Assignment.order_id == order.id,
            Assignment.status.in_(("draft", "approved")),
        )
        .order_by(Assignment.created_at.desc())
        .first()
    )
    old_designer_name = None
    if existing_assignment:
        if existing_assignment.designer_id:
            old_des = db.get(User, existing_assignment.designer_id)
            if old_des:
                old_designer_name = old_des.full_name or old_des.username
        existing_assignment.designer_id = designer.id
        existing_assignment.status = "approved"
    else:
        new_assignment = Assignment(
            order_id=order.id,
            designer_id=designer.id,
            status="approved",
        )
        db.add(new_assignment)

    old_state = order.state
    order.state = OrderState.WAITING.value
    order.status_changed_at = datetime.now(UTC)

    des_name = designer.full_name or designer.username
    admin_name = user.full_name or user.username
    is_reassign = existing_assignment is not None and old_designer_name and old_designer_name != des_name
    action_type = "REASSIGN" if is_reassign else "ASSIGN"
    if is_reassign:
        desc = f"Admin {admin_name} phân công lại từ {old_designer_name} sang {des_name} (chuyển về Waiting)"
    else:
        desc = f"Admin {admin_name} phân công đơn cho {des_name} (chuyển về Waiting)"

    event = WorkflowEvent(
        order_id=order.id,
        from_state=old_state,
        to_state=OrderState.WAITING.value,
        actor_id=user.id,
        evidence={
            "action": action_type,
            "actor_name": admin_name,
            "actor_role": user.role,
            "designer_id": str(designer.id),
            "designer_name": des_name,
            "old_designer_name": old_designer_name,
            "description": desc,
        },
    )
    db.add(event)
    db.commit()

    # Telegram notification for designer
    try:
        from app.workers.telegram_tasks import (
            async_notify_designer_new_order,
            safe_dispatch_telegram_task,
        )

        safe_dispatch_telegram_task(async_notify_designer_new_order, str(order.id), str(designer.id))
    except Exception:
        pass

    synced_message = _trigger_printerval_assignment_sync(order, designer)
    return {
        "ok": True,
        "assigned_designer_name": designer.full_name or designer.username,
        "printerval_sync_message": synced_message,
    }


class BulkAssignOrdersRequest(BaseModel):
    order_ids: list[str]
    designer_id: str


@router.post("/orders/bulk-assign")
def api_bulk_assign_orders(
    payload: BulkAssignOrdersRequest,
    user: User = Depends(require_role("admin")),
    db: Session = Depends(get_db),
):
    if not payload.order_ids:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Danh sách đơn hàng không được để trống")

    try:
        designer_uuid = uuid.UUID(payload.designer_id)
    except ValueError:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Invalid designer ID")

    designer = db.get(User, designer_uuid)
    if designer is None or not designer.active:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Designer not found or inactive")

    # Fetch orders (accepting either internal UUID or external_order_id)
    valid_uuids = []
    for oid in payload.order_ids:
        try:
            valid_uuids.append(uuid.UUID(oid))
        except ValueError:
            pass

    if valid_uuids:
        orders = db.query(Order).filter(Order.id.in_(valid_uuids)).all()
    else:
        orders = db.query(Order).filter(Order.external_order_id.in_(payload.order_ids)).all()

    if not orders:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Không tìm thấy đơn hàng phù hợp")

    updated_count = 0
    des_name = designer.full_name or designer.username
    admin_name = user.full_name or user.username
    now_utc = datetime.now(UTC)

    for order in orders:
        existing_assignment = (
            db.query(Assignment)
            .filter(
                Assignment.order_id == order.id,
                Assignment.status.in_(("draft", "approved")),
            )
            .order_by(Assignment.created_at.desc())
            .first()
        )
        old_designer_name = None
        if existing_assignment:
            if existing_assignment.designer_id:
                old_des = db.get(User, existing_assignment.designer_id)
                if old_des:
                    old_designer_name = old_des.full_name or old_des.username
            existing_assignment.designer_id = designer.id
            existing_assignment.status = "approved"
        else:
            new_assignment = Assignment(
                order_id=order.id,
                designer_id=designer.id,
                status="approved",
            )
            db.add(new_assignment)

        old_state = order.state
        order.state = OrderState.WAITING.value
        order.status_changed_at = now_utc
        updated_count += 1

        is_reassign = existing_assignment is not None and old_designer_name and old_designer_name != des_name
        action_type = "REASSIGN" if is_reassign else "ASSIGN"
        if is_reassign:
            desc = f"Admin {admin_name} phân công lại từ {old_designer_name} sang {des_name} (chuyển về Waiting)"
        else:
            desc = f"Admin {admin_name} phân công hàng loạt cho {des_name} (chuyển về Waiting)"

        event = WorkflowEvent(
            order_id=order.id,
            from_state=old_state,
            to_state=OrderState.WAITING.value,
            actor_id=user.id,
            evidence={
                "action": action_type,
                "actor_name": admin_name,
                "actor_role": user.role,
                "designer_id": str(designer.id),
                "designer_name": des_name,
                "old_designer_name": old_designer_name,
                "description": desc,
            },
        )
        db.add(event)

    db.commit()

    # Telegram notification for designer
    try:
        from app.workers.telegram_tasks import (
            async_notify_designer_new_order,
            safe_dispatch_telegram_task,
        )

        for order in orders:
            safe_dispatch_telegram_task(async_notify_designer_new_order, str(order.id), str(designer.id))
    except Exception:
        pass

    message = f"Đã phân công thành công {updated_count} đơn hàng cho {designer.full_name or designer.username}."
    if designer.printerval_designer_option:
        for order in orders:
            _trigger_printerval_assignment_sync(order, designer)
        message += " Đang đồng bộ sang Printerval trong nền (Doing + đổi Designer)."
    else:
        message += (
            " Designer này CHƯA có tên đăng ký trên Printerval nên KHÔNG đồng bộ sang site — chỉ lưu nội bộ."
        )
    return {
        "ok": True,
        "assigned_count": updated_count,
        "designer_name": designer.full_name or designer.username,
        "message": message,
    }


class UpdatePrintervalCredentialsRequest(BaseModel):
    username: str
    password: str | None = None
    team_outsource: str | None = None
    session_cookie: str | None = None


@router.post("/orders/printerval-credentials")
def api_update_printerval_credentials(
    payload: UpdatePrintervalCredentialsRequest,
    user: User = Depends(require_role("admin")),
    db: Session = Depends(get_db),
):
    from app.application.platform_credentials import (
        PlatformCredentialsError,
        ensure_platform_for_account,
        verify_and_save_platform_credentials,
    )

    # Backward-compatible deprecated route. New clients use
    # PATCH /platforms/{platform_id}/credentials so credentials always target a known
    # platform rather than being hidden under the orders resource.
    platform = ensure_platform_for_account(db, payload.username)
    try:
        platform = verify_and_save_platform_credentials(
            db,
            platform=platform,
            username=payload.username,
            password=payload.password,
            team_outsource=payload.team_outsource,
            session_cookie=payload.session_cookie,
        )
    except PlatformCredentialsError as exc:
        # `ensure_platform_for_account` may have flushed a newly-created platform
        # before live credential verification. Do not leave that unusable row behind
        # when verification fails.
        db.rollback()
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(exc)) from exc

    return {
        "ok": True,
        "platform_id": str(platform.id),
        "platform_name": platform.name,
        "account_username": platform.account_username,
        "message": f"Đã đăng nhập tài khoản Printerval thành công: {platform.account_username}",
    }


class UpdateOrderStateRequest(OrderCommandPayload):
    state: str
    drive_url: str | None = None
    note_outsource: str | None = None
    # A Designer sending the order to Review attaches 1-3 staged mockup images (see result_images).
    image_ids: list[str] = Field(default_factory=list, max_length=3)
    # "Đã sửa gì", required when this Review answers a Fix (see fix_done_note).
    fix_done_note: str | None = Field(default=None, max_length=4000)


class DesignerNoteRequest(OrderCommandPayload):
    designer_note: str = ""


class ProcessingLeaseTakeoverRequest(OrderCommandPayload):
    reason: str = Field(min_length=3, max_length=512)


def _get_order_by_identifier(db: Session, order_id: str) -> Order | None:
    try:
        order = db.get(Order, uuid.UUID(order_id))
    except ValueError:
        order = None
    return order or db.query(Order).filter(Order.external_order_id == order_id).first()


def _lock_order_by_identifier(
    db: Session,
    order_id: str,
    *,
    expected_version: int | None,
    platform_id: uuid.UUID | None = None,
) -> Order | None:
    current = _get_order_by_identifier(db, order_id)
    if current is None:
        return None
    return lock_order_for_command(
        db,
        order_id=current.id,
        expected_version=expected_version,
        platform_id=platform_id,
    )


@router.post("/orders/{order_id}/processing-lease/takeover")
def api_take_over_processing_lease(
    order_id: str,
    payload: ProcessingLeaseTakeoverRequest,
    user: User = Depends(require_role("admin")),
    platform_id: uuid.UUID = Depends(get_current_platform_id),
    db: Session = Depends(get_db),
):
    order = _lock_order_by_identifier(
        db, order_id, expected_version=payload.expected_version, platform_id=platform_id
    )
    if order is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Không tìm thấy đơn hàng")
    expires_at = acquire_processing_lease(
        db, order, actor_id=user.id, takeover_reason=payload.reason.strip()
    )
    db.commit()
    db.refresh(order)
    return {"ok": True, "order_id": str(order.id), "version": order.version, "processing_lock_expires_at": expires_at.isoformat()}


@router.put("/orders/{order_id}/designer-note")
def api_update_designer_note(
    order_id: str,
    payload: DesignerNoteRequest,
    user: User = Depends(require_role("admin")),
    platform_id: uuid.UUID = Depends(get_current_platform_id),
    db: Session = Depends(get_db),
):
    order = _lock_order_by_identifier(
        db, order_id, expected_version=payload.expected_version, platform_id=platform_id
    )
    if order is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Không tìm thấy đơn hàng")
    order.designer_note = payload.designer_note.strip()
    state = (order.state or "").upper()
    is_approved_fix = state in ("REVISION", "REVISION_REQUESTED", "FIX") and bool(order.fix_approved_by_admin)
    order.designer_note_released_for_fix = bool(order.designer_note) and is_approved_fix
    db.add(WorkflowEvent(
        order_id=order.id, from_state=order.state, to_state=order.state, actor_id=user.id,
        evidence={"action": "UPDATE_DESIGNER_NOTE", "actor_role": "admin", "actor_name": user.full_name or user.username,
                  "description": "Admin cập nhật ghi chú gửi Designer."},
    ))
    db.commit()
    return {"ok": True, "designer_note": order.designer_note}


@router.post("/orders/{order_id}/resolve-missing-template")
def api_resolve_missing_template(
    order_id: str,
    payload: DesignerNoteRequest,
    user: User = Depends(require_role("admin")),
    platform_id: uuid.UUID = Depends(get_current_platform_id),
    db: Session = Depends(get_db),
):
    order = _lock_order_by_identifier(
        db, order_id, expected_version=payload.expected_version, platform_id=platform_id
    )
    if order is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Không tìm thấy đơn hàng")
    if not order.template_missing:
        raise HTTPException(status.HTTP_409_CONFLICT, "Đơn này không nằm trong danh sách thiếu temp")

    assignment = (
        db.query(Assignment)
        .filter(Assignment.order_id == order.id, Assignment.status == "approved")
        .order_by(Assignment.created_at.desc())
        .with_for_update()
        .first()
    )
    if assignment is None:
        raise HTTPException(status.HTTP_409_CONFLICT, "Đơn thiếu assignment đang hoạt động")

    old_state = order.state
    # Keep the released instruction for the Designer and append the same text
    # to the shared Work Note in this transaction. Older clients may still
    # resolve without a note, so the field remains optional.
    supplied_note = payload.designer_note.strip()
    work_note = None
    if supplied_note:
        order.designer_note = supplied_note
        work_note = create_text_work_note(
            db,
            order_id=order.id,
            author=user,
            body=supplied_note,
            idempotency_key=f"resolve-missing-template:{order.id}:{order.version}",
        )
    # This is an explicit Admin release to the assigned Designer. The legacy
    # column name is retained for schema compatibility, but now represents a
    # note released to the active task (Fix or resolved missing template).
    order.designer_note_released_for_fix = bool(order.designer_note)
    order.template_missing = False
    order.template_resolved_at = datetime.now(UTC)
    order.template_missing_reported_at = None
    order.template_missing_reported_by_id = None
    # Upstream notes are never exposed to Designers. Only designer_note above
    # is released for this resolved task.
    order.suppress_note_outsource_for_designer = True
    assignment.sub_status = "doing"
    if order.state != OrderState.IN_PROGRESS.value:
        apply_transition(
            db, order, OrderState.IN_PROGRESS, actor_id=user.id,
            evidence={"action": "RESOLVE_MISSING_TEMPLATE", "actor_role": "admin", "actor_name": user.full_name or user.username,
                      "description": "Admin đã bổ sung temp/ghi chú và trả đơn về Doing cho Designer."},
            commit=False,
        )
    else:
        db.add(WorkflowEvent(
            order_id=order.id, from_state=old_state, to_state=OrderState.IN_PROGRESS.value, actor_id=user.id,
            evidence={"action": "RESOLVE_MISSING_TEMPLATE", "actor_role": "admin", "actor_name": user.full_name or user.username,
                      "description": "Admin đã bổ sung temp/ghi chú và trả đơn về Doing cho Designer."},
        ))
    db.commit()
    return {
        "ok": True,
        "state": order.state,
        "designer_note": order.designer_note,
        "work_note_id": str(work_note.id) if work_note else None,
        "template_resolved_at": order.template_resolved_at,
    }


@router.patch("/orders/{order_id}/state")
def api_update_order_state(
    order_id: str,
    payload: UpdateOrderStateRequest,
    user: User = Depends(get_current_user),
    platform_id: uuid.UUID = Depends(get_current_platform_id),
    db: Session = Depends(get_db),
):
    # Regular Designers are intentionally outside the optimistic-lock rollout.
    # Their owned assignment and allowed state transitions remain enforced below;
    # a harmless Admin note or external sync must not block a submission.
    expected_version = (
        payload.expected_version
        if user.role in (ROLE_ADMIN, ROLE_DESIGNER_TRELLO)
        else None
    )
    order = _lock_order_by_identifier(
        db,
        order_id,
        expected_version=expected_version,
        platform_id=platform_id,
    )

    if order is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Không tìm thấy đơn hàng")

    raw_state = payload.state.strip().upper()
    state_mapping = {
        "WAITING": OrderState.WAITING,
        "ASSIGNED": OrderState.WAITING,
        "DOING": OrderState.IN_PROGRESS,
        "IN_PROGRESS": OrderState.IN_PROGRESS,
        "REVIEW": OrderState.QC_PENDING,
        "QC_PENDING": OrderState.QC_PENDING,
        "FIX": OrderState.REVISION,
        "REVISION": OrderState.REVISION,
        "DONE": OrderState.DONE,
    }
    if raw_state not in state_mapping:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            f"Trạng thái không hợp lệ: {payload.state}. Chỉ chấp nhận Waiting, Doing, Review, Fix, Done.",
        )
    target_state = state_mapping[raw_state]
    done_note = None  # "Đã sửa gì" of a Fix resubmission (Review branch below)

    if user.role in (ROLE_DESIGNER, ROLE_DESIGNER_TRELLO):
        expected_domain = (
            WORK_DOMAIN_DUPLICATE if user.role == ROLE_DESIGNER_TRELLO else WORK_DOMAIN_STANDARD
        )
        if order.work_domain != expected_domain:
            raise HTTPException(
                status.HTTP_403_FORBIDDEN,
                "Bạn chỉ có thể cập nhật đơn thuộc phạm vi công việc của mình.",
            )
        if is_unreleased_fix(order):
            raise HTTPException(
                status.HTTP_409_CONFLICT,
                "Đơn Fix đang chờ Admin chấp nhận và giao lại; bạn chưa thể thao tác.",
            )
        if target_state not in (OrderState.WAITING, OrderState.IN_PROGRESS, OrderState.QC_PENDING):
            raise HTTPException(
                status.HTTP_403_FORBIDDEN,
                "Designer chỉ có quyền chuyển đơn sang Waiting, Doing (Đang làm) hoặc Review (Chờ duyệt). Chỉ Admin mới có quyền duyệt Done hoặc yêu cầu Fix.",
            )
        is_assigned = (
            db.query(Assignment)
            .filter(
                Assignment.order_id == order.id,
                Assignment.designer_id == user.id,
                Assignment.status != "cancelled",
            )
            .with_for_update()
            .first()
            is not None
        )
        is_printerval_assigned = (
            bool(user.printerval_designer_option and order.printerval_designer == user.printerval_designer_option)
            or bool(user.full_name and order.printerval_designer == user.full_name)
        )
        if not (is_assigned or is_printerval_assigned):
            raise HTTPException(
                status.HTTP_403_FORBIDDEN,
                "Bạn chỉ có thể cập nhật trạng thái các đơn hàng được phân công cho bạn.",
            )

    old_state = order.state
    order.state = target_state.value
    order.status_changed_at = datetime.now(UTC)

    submitted_link = (payload.drive_url or "").strip()
    submitted_note = (payload.note_outsource or "").strip()
    is_fix_order = bool(
        (order.fix_return_count and order.fix_return_count > 0)
        or old_state in (OrderState.REVISION.value, "FIX", "REVISION_REQUESTED")
        or order.fix_approved_by_admin
    )
    # A Fix keeps its link unless the Designer sends a different one (then it replaces it on Printerval too).
    new_link = submitted_link or submitted_note
    link_changed = bool(new_link) and new_link != (order.note_outsource or "")
    push_link = not is_fix_order or link_changed
    if new_link and push_link:
        order.note_outsource = new_link

    actor_name = user.full_name or user.username
    des_name = None
    curr_assignment = (
        db.query(Assignment)
        .filter(Assignment.order_id == order.id, Assignment.status != "cancelled")
        .with_for_update()
        .first()
    )
    if curr_assignment and curr_assignment.designer_id:
        des_user = db.get(User, curr_assignment.designer_id)
        if des_user:
            des_name = des_user.full_name or des_user.username
    if not des_name and order.printerval_designer:
        des_name = order.printerval_designer

    # Record submitted version if drive link provided and not fix order
    if submitted_link and curr_assignment and not is_fix_order:
        v_count = db.query(ResultVersion).filter(ResultVersion.assignment_id == curr_assignment.id).count()
        rv = ResultVersion(
            assignment_id=curr_assignment.id,
            drive_url=submitted_link,
            version_marker=v_count + 1,
            submitted_at=datetime.now(UTC),
            validated=True,
        )
        db.add(rv)

    actor_disp = f"{'Designer ' if user.role in (ROLE_DESIGNER, ROLE_DESIGNER_TRELLO) else ('Admin ' if user.role == ROLE_ADMIN else '')}{actor_name}"
    sync_review_to_printerval = False
    if target_state == OrderState.IN_PROGRESS:
        if curr_assignment:
            curr_assignment.sub_status = (
                "fixing"
                if old_state in (OrderState.REVISION.value, "FIX", "REVISION_REQUESTED") or is_fix_order
                else "doing"
            )
        if old_state in (OrderState.QC_PENDING.value, "REVIEW"):
            action_type = "REVERT_TO_DOING"
            desc = f"{actor_disp} chuyển lại về Doing để chỉnh sửa bài"
        else:
            action_type = "START_DOING"
            desc = f"{actor_disp} nhận đơn vào Doing"
    elif target_state == OrderState.QC_PENDING:
        # Printerval only takes a job to Review with a mockup in its Design column: every submission,
        # the Designer's or an Admin's on their behalf, carries 1-3 new images.
        try:
            done_note = require_note(order, payload.fix_done_note)
            attach_images(db, order, user, payload.image_ids)
        except (ResultImageError, FixDoneNoteError) as exc:
            db.rollback()
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, str(exc)) from exc
        order.fix_approved_by_admin = False
        order.fix_rejected_by_admin = False
        order.designer_note_released_for_fix = False
        order.fix_deadline_at = None
        order.deadline_overdue_notified_at = None
        if curr_assignment:
            curr_assignment.sub_status = "done"
        if old_state in (OrderState.REVISION.value, "FIX", "REVISION_REQUESTED") or is_fix_order:
            action_type = "RESUBMIT_FIX"
            desc = f"{actor_disp} nộp lại bài sau khi fix"
        else:
            action_type = "SUBMIT_REVIEW"
            desc = f"{actor_disp} nộp bài sang Review"
        sync_review_to_printerval = True
    elif target_state == OrderState.REVISION:
        action_type = "REQUEST_FIX"
        desc = f"{actor_disp} yêu cầu sửa bài (Fix)"
        order.fix_approved_by_admin = False
        order.fix_rejected_by_admin = False
        # A direct state update must follow the same privacy boundary as a
        # Platform-originated Fix: no old instruction is reusable by a
        # Designer until Admin explicitly releases a new note.
        order.designer_note = ""
        order.designer_note_released_for_fix = False
        order.suppress_note_outsource_for_designer = True
    elif target_state == OrderState.DONE:
        action_type = "APPROVE_DONE"
        desc = f"{actor_disp} duyệt hoàn thành đơn hàng (Done)"
    elif target_state == OrderState.WAITING:
        action_type = "SET_WAITING"
        desc = f"{actor_disp} chuyển đơn về Waiting"
    else:
        action_type = "CHANGE_STATE"
        from_lbl = get_friendly_state_label(old_state)
        to_lbl = get_friendly_state_label(target_state.value)
        desc = f"{actor_disp}: {from_lbl} → {to_lbl}"

    evidence_payload = {
        "action": action_type,
        "actor_name": actor_name,
        "actor_role": user.role,
        "designer_name": des_name,
        "description": desc,
        "source": "status_update",
    }
    if done_note:
        evidence_payload["fix_done_note"] = done_note
    if submitted_link:
        evidence_payload["drive_link"] = submitted_link
    elif order.note_outsource:
        evidence_payload["drive_link"] = order.note_outsource

    event = WorkflowEvent(
        order_id=order.id,
        from_state=old_state,
        to_state=target_state.value,
        actor_id=user.id,
        evidence=evidence_payload,
    )
    db.add(event)
    db.commit()
    db.refresh(order)

    if sync_review_to_printerval:
        try:
            from app.workers.assignment_sync_tasks import sync_order_review_to_printerval_task

            sync_order_review_to_printerval_task.delay(
                str(order.id),
                order.note_outsource if push_link else None,
                "Review",
                # Only the state: this route has just cleared fix_approved_by_admin, so expecting it set
                # made every Fix resubmission through here skip its own push silently.
                expected_state=OrderState.QC_PENDING.value,
            )
        except Exception:
            pass

    return {
        "ok": True,
        "order_id": str(order.id),
        "external_order_id": order.external_order_id,
        "state": order.state,
        "version": order.version,
        "note_outsource": order.note_outsource,
        "message": f"Đã chuyển trạng thái đơn {order.external_order_id} sang {target_state.value}",
    }


class ApproveFixRequest(OrderCommandPayload):
    designer_id: uuid.UUID | None = None
    designer_note: str | None = None
    note_outsource: str | None = None  # ignored: sent by older clients
    # Answer to Printerval's "was this Fix about the template?", required when the Fix carries that question.
    template_confirm: str | None = None
    template_confirm_note: str | None = None


@router.post("/orders/{order_id}/approve-fix")
def api_approve_fix(
    order_id: str,
    payload: ApproveFixRequest,
    user: User = Depends(require_role("admin")),
    db: Session = Depends(get_db),
):
    order = _lock_order_by_identifier(db, order_id, expected_version=payload.expected_version)

    if order is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Không tìm thấy đơn hàng")

    template_request = open_request(order)
    if template_request is not None and not payload.template_confirm and not template_request.get("decision"):
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_ENTITY,
            "Printerval hỏi Fix này có phải do đổi template không, hãy chọn xác nhận hoặc không đúng trước khi duyệt Fix.",
        )
    if template_request is not None and payload.template_confirm:
        try:
            record_template_answer(
                db, order, user, payload.template_confirm, payload.template_confirm_note, source="web"
            )
        except TemplateConfirmError as exc:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, str(exc)) from exc

    admin_designer_note = (payload.designer_note or "").strip()
    # QC writes the Fix in Printerval's chat; note_outsource only holds the link Tacahu pushed, so it is
    # neither the Fix reason nor overwritten here. An explicit Admin note wins; otherwise the chat's Fix
    # text (without Printerval image links) is copied into designer_note.
    outbound_designer_note = admin_designer_note or read_fix_chat_text(db, order, for_designer=True) or ""
    if not outbound_designer_note:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_ENTITY,
            "Chưa có nội dung Fix từ khung chat, hãy nhập Ghi chú cho Designer trước khi duyệt Fix.",
        )
    order.designer_note = outbound_designer_note
    order.designer_note_released_for_fix = True

    # Ẩn note_outsource gốc khỏi Designer; Des chỉ thấy designer_note (Ghi chú từ Admin)
    order.suppress_note_outsource_for_designer = True

    assigned_designer_name = None
    target_des_id = None
    if payload.designer_id:
        target_des = db.get(User, payload.designer_id)
        if target_des:
            target_des_id = target_des.id
            assigned_designer_name = target_des.full_name or target_des.username
            curr_assignment = (
                db.query(Assignment)
                .filter(Assignment.order_id == order.id, Assignment.status != "cancelled")
                .with_for_update()
                .first()
            )
            if curr_assignment:
                curr_assignment.designer_id = target_des.id
                curr_assignment.status = "approved"
            else:
                db.add(Assignment(order_id=order.id, designer_id=target_des.id, status="approved"))
    else:
        curr_assignment = (
            db.query(Assignment)
            .filter(Assignment.order_id == order.id, Assignment.status != "cancelled")
            .with_for_update()
            .first()
        )
        if curr_assignment and curr_assignment.designer_id:
            target_des_id = curr_assignment.designer_id
            target_des = db.get(User, curr_assignment.designer_id)
            if target_des:
                assigned_designer_name = target_des.full_name or target_des.username

    order.state = OrderState.REVISION.value
    order.fix_approved_by_admin = True
    order.fix_deadline_at = datetime.now(UTC) + timedelta(hours=1)
    order.deadline_overdue_notified_at = None
    order.status_changed_at = datetime.now(UTC)

    admin_name = user.full_name or user.username
    desc = f"Admin {admin_name} chấp nhận Fix & giao bài cho {assigned_designer_name or 'Designer'}"
    if order.designer_note:
        desc += f" (Note Des: {order.designer_note})"

    event = WorkflowEvent(
        order_id=order.id,
        from_state=OrderState.REVISION.value,
        to_state=OrderState.REVISION.value,
        actor_id=user.id,
        evidence={
            "action": "APPROVE_FIX_FOR_DESIGNER",
            "actor_name": admin_name,
            "actor_role": user.role,
            "designer_name": assigned_designer_name,
            "description": desc,
            "designer_note": order.designer_note,
            "note_outsource": order.note_outsource,
        },
    )
    db.add(event)
    db.commit()
    db.refresh(order)


    # The Fix card in the Admins' Telegram chats is settled: remove it.
    try:
        from app.api.routes.telegram_api import _clean_completed_fix_conversations

        _clean_completed_fix_conversations(db, order.id)
    except Exception:
        logger.warning("Telegram Fix card cleanup failed for order %s", order.id, exc_info=True)

    # Telegram notification for designer
    if target_des_id:
        try:
            from app.workers.telegram_tasks import (
                async_notify_designer_urgent_fix,
                safe_dispatch_telegram_task,
            )

            safe_dispatch_telegram_task(async_notify_designer_urgent_fix, str(order.id), str(target_des_id), order.designer_note)
        except Exception:
            pass

    return {
        "ok": True,
        "order_id": str(order.id),
        "external_order_id": order.external_order_id,
        "fix_approved_by_admin": True,
        "version": order.version,
        "designer_note": order.designer_note,
        "note_outsource": order.note_outsource,
        "message": "Đã chấp nhận Fix và giao bài cho Designer.",
    }


class FixDisputeRequest(OrderCommandPayload):
    note: str = Field(max_length=fix_dispute.NOTE_MAX + 200)
    images: list[str] = Field(default_factory=list, max_length=20)


class FixDoneNoteRequest(BaseModel):
    note: str = Field(min_length=1, max_length=4000)
    request_id: str = Field(min_length=1, max_length=100)


@router.post("/orders/{order_id}/printerval-fix-done-note")
def api_write_fix_done_note(
    order_id: uuid.UUID,
    payload: FixDoneNoteRequest,
    user: User = Depends(require_role(ROLE_ADMIN)),
    platform_id: uuid.UUID = Depends(get_current_platform_id),
    db: Session = Depends(get_db),
):
    """Write the "Đã sửa gì" Printerval asked for and send the order to Review again."""
    try:
        result = answer_fix_done_note(
            db, order_id=order_id, platform_id=platform_id, admin=user, note=payload.note, request_id=payload.request_id,
        )
    except LookupError as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, str(exc)) from exc
    except FixDoneNoteError as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, str(exc)) from exc
    try:
        from app.workers.assignment_sync_tasks import sync_order_review_to_printerval_task

        sync_order_review_to_printerval_task.delay(
            result["order_id"], None, result["target_status"],
            expected_state=OrderState.QC_PENDING.value, alert_id=result["alert_id"],
        )
    except Exception as exc:
        logger.exception('Failed to enqueue the Review push after "Đã sửa gì" for %s', result["order_code"])
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE, "Đã ghi nhưng chưa gửi được lên Printerval, thử lại sau"
        ) from exc
    return {"ok": True, "order_id": result["order_id"]}


class CustomerRequestAnswer(BaseModel):
    answer: str = Field(pattern="^(yes|no)$")
    note: str | None = Field(default=None, max_length=1000)
    request_id: str = Field(min_length=1, max_length=100)


@router.post("/orders/{order_id}/printerval-customer-request")
def api_answer_customer_request(
    order_id: uuid.UUID,
    payload: CustomerRequestAnswer,
    user: User = Depends(require_role(ROLE_ADMIN)),
    platform_id: uuid.UUID = Depends(get_current_platform_id),
    db: Session = Depends(get_db),
):
    """Answer Printerval's "did the design follow the buyer's note?" and send the order to Review again."""
    try:
        result = answer_customer_request(
            db, order_id=order_id, platform_id=platform_id, admin=user,
            answer=payload.answer, note=payload.note, request_id=payload.request_id,
        )
    except LookupError as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, str(exc)) from exc
    except CustomerRequestError as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, str(exc)) from exc
    try:
        from app.workers.assignment_sync_tasks import sync_order_review_to_printerval_task

        sync_order_review_to_printerval_task.delay(
            result["order_id"], None, result["target_status"],
            expected_state=result["state"], customer_request=result["fields"], alert_id=result["alert_id"],
        )
    except Exception as exc:
        logger.exception("Failed to enqueue the Review push after the buyer-note answer for %s", result["order_code"])
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE, "Đã ghi nhưng chưa gửi được lên Printerval, thử lại sau"
        ) from exc
    return {"ok": True, "order_id": result["order_id"]}


class FixTemplateConfirmRequest(BaseModel):
    decision: str = Field(pattern="^(agree|disagree)$")
    note: str | None = Field(default=None, max_length=500)
    request_id: str = Field(min_length=1, max_length=100)


@router.get("/orders/{order_id}/fix-template")
def api_fix_template(
    order_id: uuid.UUID,
    user: User = Depends(require_role(ROLE_ADMIN)),
    platform_id: uuid.UUID = Depends(get_current_platform_id),
    db: Session = Depends(get_db),
):
    """Printerval's template question for the order's Fix (null when it asks none), with any answer so far."""
    order = db.get(Order, order_id)
    if order is None or order.platform_id != platform_id:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Không tìm thấy đơn hàng")
    request = open_request(order)
    if order.state == OrderState.REVISION.value:
        request = refresh_fix_template(db, order)
        db.commit()
    return {"request": request}


@router.post("/orders/{order_id}/printerval-template-confirm")
def api_confirm_fix_template(
    order_id: uuid.UUID,
    payload: FixTemplateConfirmRequest,
    user: User = Depends(require_role(ROLE_ADMIN)),
    platform_id: uuid.UUID = Depends(get_current_platform_id),
    db: Session = Depends(get_db),
):
    """Answer Printerval's "was this Fix about the template?" and send the order to Review again."""
    try:
        result = confirm_fix_template(
            db, order_id=order_id, platform_id=platform_id, admin=user,
            decision=payload.decision, note=payload.note, request_id=payload.request_id,
        )
    except LookupError as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, str(exc)) from exc
    except TemplateConfirmError as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, str(exc)) from exc
    try:
        from app.workers.assignment_sync_tasks import sync_order_review_to_printerval_task

        sync_order_review_to_printerval_task.delay(
            result["order_id"],
            None,
            result["target_status"],
            expected_state=OrderState.QC_PENDING.value,
            template_confirm=result["template_confirm"],
            alert_id=result["alert_id"],
        )
    except Exception as exc:
        logger.exception("Failed to enqueue the template-confirmed Review push for %s", result["order_code"])
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            "Đã ghi xác nhận nhưng chưa gửi được lên Printerval, thử lại sau",
        ) from exc
    return {"ok": True, "order_id": result["order_id"]}


def _clean_fix_cards(db: Session, order: Order) -> None:
    """The Fix card in the Admins' Telegram chats is settled: remove it."""
    try:
        from app.api.routes.telegram_api import _clean_completed_fix_conversations

        _clean_completed_fix_conversations(db, order.id)
    except Exception:
        logger.warning("Telegram Fix card cleanup failed for order %s", order.id, exc_info=True)


def _dispute_response(order: Order) -> dict:
    view = fix_dispute.view(order)
    return {
        "ok": True,
        "order_id": str(order.id),
        "state": order.state,
        "version": order.version,
        "fix_dispute": view["dispute"],
        "fix_dispute_blocked": view["blocked_reason"],
    }


@router.post("/orders/{order_id}/fix-dispute")
def api_submit_fix_dispute(
    order_id: str,
    payload: FixDisputeRequest,
    user: User = Depends(require_role("admin")),
    db: Session = Depends(get_db),
):
    """"Báo fix không đúng": dispute Printerval's Fix (reason + up to 5 image links). Printerval moves
    the job to Review and another reviewer arbitrates (see app/application/fix_dispute.py)."""
    order = _lock_order_by_identifier(db, order_id, expected_version=payload.expected_version)
    if order is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Không tìm thấy đơn hàng")
    try:
        fix_dispute.submit(db, order, admin=user, note=payload.note, images=payload.images, source="web")
    except fix_dispute.FixDisputeError as exc:
        db.rollback()
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(exc)) from exc
    db.commit()
    db.refresh(order)
    _clean_fix_cards(db, order)
    fix_dispute.queue_send(order)
    return _dispute_response(order)


@router.post("/orders/{order_id}/fix-dispute/retry")
def api_retry_fix_dispute(
    order_id: str,
    payload: OrderCommandPayload,
    user: User = Depends(require_role("admin")),
    db: Session = Depends(get_db),
):
    """Send a dispute whose push to Printerval failed again, unchanged."""
    order = _lock_order_by_identifier(db, order_id, expected_version=payload.expected_version)
    if order is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Không tìm thấy đơn hàng")
    try:
        fix_dispute.retry(db, order, admin=user)
    except fix_dispute.FixDisputeError as exc:
        db.rollback()
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(exc)) from exc
    db.commit()
    db.refresh(order)
    fix_dispute.queue_send(order)
    return _dispute_response(order)


class SyncPrintervalStatusPayload(BaseModel):
    order_ids: list[str] = Field(min_length=1)


@router.post("/orders/sync-printerval-status")
@router.post("/orders/sync-platform-status")
def api_sync_printerval_status(
    payload: SyncPrintervalStatusPayload,
    user: User = Depends(get_current_user),
    platform_id: uuid.UUID = Depends(get_current_platform_id),
    db: Session = Depends(get_db),
):
    from app.application.status_sync import sync_selected_order_statuses

    platform = db.get(Platform, platform_id)
    if platform is None or not (platform.account_username and (platform.account_password or platform.session_cookie)):
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            "Chưa cấu hình tài khoản hoặc cookie Printerval cho platform hiện tại.",
        )

    # The browser must snapshot the visible tab before it submits.  Resolving a
    # mutable state filter here could pull in hundreds of orders that were not
    # actually present in that tab when the user clicked sync.
    query = db.query(Order).filter(Order.platform_id == platform_id)
    if user.role in (ROLE_DESIGNER, ROLE_DESIGNER_TRELLO):
        asgn_order_ids = (
            db.query(Assignment.order_id)
            .filter(Assignment.designer_id == user.id, Assignment.status != "cancelled")
        )
        expected_domain = (
            WORK_DOMAIN_DUPLICATE if user.role == ROLE_DESIGNER_TRELLO else WORK_DOMAIN_STANDARD
        )
        query = query.filter(
            Order.work_domain == expected_domain,
            or_(Order.state.not_in(FIX_STATES), Order.fix_approved_by_admin.is_(True)),
            or_(
                Order.id.in_(asgn_order_ids),
                Order.printerval_designer == user.printerval_designer_option,
                Order.printerval_designer == user.full_name,
            )
        )

    raw_ids = [s.strip() for s in payload.order_ids if s.strip()]
    if not raw_ids:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "Cần chọn ít nhất một đơn để đồng bộ.")
    u_ids = []
    ext_ids = []
    for rid in raw_ids:
        try:
            u_ids.append(uuid.UUID(rid))
        except ValueError:
            ext_ids.append(rid)
    query = query.filter(or_(Order.id.in_(u_ids), Order.external_order_id.in_(ext_ids)))

    orders = query.all()
    if not orders:
        return {"ok": True, "checked_count": 0, "updated_count": 0, "message": "Không có đơn hàng nào cần kiểm tra."}

    result = sync_selected_order_statuses(db, platform, orders, actor_id=user.id)

    return {
        "ok": True,
        "checked_count": result["checked"],
        "updated_count": result["updated"],
        "not_found_count": result["not_found"],
        "failed_count": result["failed"],
        "message": (
            f"Đã kiểm tra {result['checked']} đơn trong tab, cập nhật {result['updated']} thay đổi"
            f"; không tìm thấy {result['not_found']}; lỗi {result['failed']}."
        ),
    }


class DesignerWorkloadOrderOut(BaseModel):
    id: str
    version: int
    external_order_id: str
    state: str
    thumbnail_url: str | None = None
    product_image_urls: list[str] | None = None
    deadline_at_ext: str | None = None
    deadline_tacahu: str | None = None
    product_name: str | None = None
    work_domain: str = "standard"
    printerval_designer: str | None = None
    platform_designer: str | None = None
    note_outsource: str = ""
    previous_note_outsource: str | None = None
    fix_approved_by_admin: bool = False
    fix_return_count: int = 0


class DesignerWorkloadOut(BaseModel):
    id: str
    username: str
    full_name: str
    printerval_designer_option: str | None = None
    platform_designer_option: str | None = None
    total_orders: int
    waiting_count: int = 0
    doing_count: int
    review_count: int
    fix_count: int
    done_count: int
    orders: list[DesignerWorkloadOrderOut]


@router.get("/designers/workload", response_model=list[DesignerWorkloadOut])
def api_designers_workload(
    user: User = Depends(require_role("admin")),
    platform_id: uuid.UUID = Depends(get_current_platform_id),
    db: Session = Depends(get_db),
):
    designers = (
        db.query(User)
        .filter(
            User.role.in_([ROLE_DESIGNER, ROLE_DESIGNER_TRELLO]),
            User.active.is_(True),
            (User.platform_id == platform_id) | (User.platform_id.is_(None)),
        )
        .order_by(User.full_name)
        .all()
    )

    platform_orders = (
        db.query(Order)
        .filter(Order.platform_id == platform_id)
        .order_by(Order.created_at.desc())
        .all()
    )

    assignments = (
        db.query(Assignment)
        .filter(Assignment.status.in_(["approved", "draft"]))
        .order_by(Assignment.created_at.asc())
        .all()
    )
    order_designer_assignment = {a.order_id: a.designer_id for a in assignments}

    results = []
    for des in designers:
        des_orders = []
        for o in platform_orders:
            assigned_des_id = order_designer_assignment.get(o.id)
            is_match = (assigned_des_id == des.id)
            if is_match:
                des_orders.append(o)

        waiting_count = sum(1 for o in des_orders if o.state in ("WAITING", "OPEN"))
        doing_count = sum(1 for o in des_orders if o.state in ("IN_PROGRESS", "ASSIGNED") and o.state != "WAITING")
        review_count = sum(1 for o in des_orders if o.state in ("QC_PENDING", "RESULT_SUBMITTED", "SUBMITTING_TO_SITE"))
        fix_count = sum(1 for o in des_orders if o.state in ("REVISION", "REVISION_REQUESTED"))
        done_count = sum(1 for o in des_orders if o.state in ("DONE", "SKIPPED"))

        def state_priority(s: str) -> int:
            if s in ("QC_PENDING", "RESULT_SUBMITTED"):
                return 0
            if s in ("REVISION", "REVISION_REQUESTED"):
                return 1
            if s == "IN_PROGRESS":
                return 2
            if s in ("WAITING", "OPEN"):
                return 3
            return 4

        des_orders.sort(key=lambda x: (state_priority(x.state), -(x.created_at.timestamp() if x.created_at else 0)))

        results.append(
            DesignerWorkloadOut(
                id=str(des.id),
                username=des.username,
                full_name=des.full_name or des.username,
                printerval_designer_option=des.printerval_designer_option,
                platform_designer_option=des.printerval_designer_option,
                total_orders=len(des_orders),
                waiting_count=waiting_count,
                doing_count=doing_count,
                review_count=review_count,
                fix_count=fix_count,
                done_count=done_count,
                orders=[
                    DesignerWorkloadOrderOut(
                        id=str(o.id),
                        version=o.version,
                        external_order_id=o.external_order_id,
                        state=o.state,
                        thumbnail_url=o.thumbnail_url,
                        product_image_urls=(
                            o.product_image_urls
                            if o.product_image_urls
                            else ([o.thumbnail_url] if o.thumbnail_url else None)
                        ),
                        deadline_at_ext=str(o.deadline_at_ext) if o.deadline_at_ext else None,
                        deadline_tacahu=(
                            o.deadline_tacahu.isoformat() if o.deadline_tacahu else None
                        ),
                        product_name=o.product_name,
                        work_domain=o.work_domain or "standard",
                        printerval_designer=o.printerval_designer,
                        platform_designer=o.printerval_designer,
                        note_outsource=o.note_outsource or "",
                        previous_note_outsource=o.previous_note_outsource,
                        fix_approved_by_admin=o.fix_approved_by_admin,
                        fix_return_count=o.fix_return_count,
                    )
                    for o in des_orders
                ],
            )
        )

    return results


@router.get("/orders-history", response_model=OrderHistoryListResponse)
def api_get_orders_history(
    request: Request,
    page: int = Query(1, ge=1),
    page_size: int = Query(30, ge=1, le=100),
    search: str | None = None,
    order_id: str | None = None,
    designer_id: str | None = None,
    action: str | None = None,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    # The route is admin-only in the UI, but an authenticated Designer could
    # still call it manually. Keep the audit trail completely unavailable to
    # both Designer roles at the API boundary as well.
    if user.role in (ROLE_DESIGNER, ROLE_DESIGNER_TRELLO):
        return OrderHistoryListResponse(
            items=[], total=0, page=page, page_size=page_size, total_pages=1
        )

    query = (
        db.query(WorkflowEvent, Order)
        .join(Order, Order.id == WorkflowEvent.order_id)
    )

    if user.role == ROLE_SUPPORT:
        query = query.filter(
            Order.platform_id == get_current_platform_id(request, user, db),
            Order.state.in_(SUPPORT_CLASSIFICATION_STATES),
        )
    else:
        header_platform_id = request.headers.get("X-Platform-Id")
        if header_platform_id and header_platform_id != "ALL":
            try:
                p_uuid = uuid.UUID(header_platform_id)
                if p_uuid != DEFAULT_PLATFORM_ID:
                    query = query.filter(Order.platform_id == p_uuid)
            except ValueError:
                pass

    if user.role in (ROLE_DESIGNER, ROLE_DESIGNER_TRELLO):
        asgn_order_ids = (
            db.query(Assignment.order_id)
            .filter(Assignment.designer_id == user.id, Assignment.status != "cancelled")
        )
        expected_domain = (
            WORK_DOMAIN_DUPLICATE if user.role == ROLE_DESIGNER_TRELLO else WORK_DOMAIN_STANDARD
        )
        query = query.filter(
            Order.work_domain == expected_domain,
            or_(Order.state.not_in(FIX_STATES), Order.fix_approved_by_admin.is_(True)),
            or_(
                Order.id.in_(asgn_order_ids),
                Order.printerval_designer == user.printerval_designer_option,
                Order.printerval_designer == user.full_name,
            )
        )

    if order_id and order_id.strip():
        clean_oid = order_id.strip()
        try:
            o_uuid = uuid.UUID(clean_oid)
            query = query.filter(Order.id == o_uuid)
        except ValueError:
            query = query.filter(Order.external_order_id.ilike(f"%{clean_oid}%"))

    if search and search.strip():
        term = f"%{search.strip()}%"
        query = query.filter(
            or_(
                Order.external_order_id.ilike(term),
                Order.product_name.ilike(term),
                WorkflowEvent.from_state.ilike(term),
                WorkflowEvent.to_state.ilike(term),
                WorkflowEvent.evidence["description"].astext.ilike(term),
                WorkflowEvent.evidence["actor_name"].astext.ilike(term),
                WorkflowEvent.evidence["designer_name"].astext.ilike(term),
            )
        )

    if action and action.strip() and action != "ALL":
        query = query.filter(WorkflowEvent.evidence["action"].astext == action.strip())

    if designer_id and designer_id.strip() and designer_id != "ALL":
        try:
            d_uuid = uuid.UUID(designer_id.strip())
            d_user = db.get(User, d_uuid)
            if d_user:
                d_name = d_user.full_name or d_user.username
                query = query.filter(
                    or_(
                        WorkflowEvent.evidence["designer_id"].astext == str(d_uuid),
                        WorkflowEvent.evidence["designer_name"].astext == d_name,
                        WorkflowEvent.actor_id == d_uuid,
                    )
                )
        except ValueError:
            pass

    total = query.count()
    offset = (page - 1) * page_size
    results = query.order_by(WorkflowEvent.created_at.desc()).offset(offset).limit(page_size).all()

    actor_ids = {event.actor_id for event, _ in results if event.actor_id}
    actors_map = {}
    if actor_ids:
        users = db.query(User).filter(User.id.in_(actor_ids)).all()
        actors_map = {u.id: (u.full_name or u.username, u.role) for u in users}

    items = []
    for event, order in results:
        actor_info = actors_map.get(event.actor_id)
        actor_name = (event.evidence or {}).get("actor_name") or (actor_info[0] if actor_info else None)
        actor_role = (event.evidence or {}).get("actor_role") or (actor_info[1] if actor_info else None)
        action_type = (event.evidence or {}).get("action")
        designer_name = (event.evidence or {}).get("designer_name")
        desc = format_event_description(
            from_state=event.from_state,
            to_state=event.to_state,
            action=action_type,
            actor_name=actor_name,
            actor_role=actor_role,
            designer_name=designer_name,
            raw_desc=(event.evidence or {}).get("description"),
            evidence=event.evidence or {},
        )

        items.append(
            OrderHistoryItemOut(
                id=str(event.id),
                created_at=event.created_at,
                order_id=str(order.id),
                external_order_id=order.external_order_id,
                product_name=order.product_name,
                thumbnail_url=order.thumbnail_url,
                from_state=event.from_state,
                to_state=event.to_state,
                actor_id=str(event.actor_id) if event.actor_id else None,
                actor_name=actor_name,
                actor_role=actor_role,
                action=action_type,
                description=desc,
                designer_name=designer_name,
                evidence=event.evidence,
            )
        )

    total_pages = max(1, math.ceil(total / page_size))
    return OrderHistoryListResponse(
        items=items,
        total=total,
        page=page,
        page_size=page_size,
        total_pages=total_pages,
    )


@router.get("/orders/{order_id}/history", response_model=list[WorkflowEventOut])
def api_get_single_order_history(
    order_id: str,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    order = None
    try:
        order_uuid = uuid.UUID(order_id)
        order = db.get(Order, order_uuid)
    except ValueError:
        pass
    if order is None:
        order = db.query(Order).filter(Order.external_order_id == order_id).first()

    if order is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Không tìm thấy đơn hàng")

    if user.role == ROLE_SUPPORT:
        if get_order_detail_for_user(db, user, str(order.id)) is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "Không tìm thấy đơn hàng")
        # Support has no audit-trail view. Returning an empty list also prevents
        # a direct API call from exposing events for an otherwise visible Waiting
        # order beyond the classification screen.
        return []

    # Reuse the same authorization gate as the detail page. This also hides a
    # Printerval Fix until Admin explicitly releases it, and applies to Trello
    # designers as well as regular designers.
    if user.role in (ROLE_DESIGNER, ROLE_DESIGNER_TRELLO):
        if get_order_detail_for_user(db, user, str(order.id)) is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "Không tìm thấy đơn hàng")
        # Designers do not have an audit-trail view. Returning an empty list
        # here also prevents historical notes and submitted links from being
        # recovered through the dedicated API in DevTools.
        return []

    history = get_order_history(db, str(order.id))
    actor_ids = {e.actor_id for e in history if e.actor_id}
    actors_map = {}
    if actor_ids:
        users = db.query(User).filter(User.id.in_(actor_ids)).all()
        actors_map = {u.id: (u.full_name or u.username, u.role) for u in users}

    history_out = []
    for e in history:
        actor_info = actors_map.get(e.actor_id)
        actor_name = (e.evidence or {}).get("actor_name") or (actor_info[0] if actor_info else None)
        actor_role = (e.evidence or {}).get("actor_role") or (actor_info[1] if actor_info else None)
        action = (e.evidence or {}).get("action")
        designer_name = (e.evidence or {}).get("designer_name")
        description = format_event_description(
            from_state=e.from_state,
            to_state=e.to_state,
            action=action,
            actor_name=actor_name,
            actor_role=actor_role,
            designer_name=designer_name,
            raw_desc=(e.evidence or {}).get("description"),
            evidence=e.evidence or {},
        )

        history_out.append(
            WorkflowEventOut(
                id=str(e.id),
                created_at=e.created_at,
                from_state=e.from_state,
                to_state=e.to_state,
                actor_id=str(e.actor_id) if e.actor_id else None,
                actor_name=actor_name,
                actor_role=actor_role,
                action=action,
                description=description,
                designer_name=designer_name,
                evidence=e.evidence,
            )
        )

    is_admin = user.role == ROLE_ADMIN
    if not is_admin:
        history_out = [sanitize_workflow_event_for_designer(ev) for ev in history_out]

    return history_out


class BulkDeleteOrdersPayload(BaseModel):
    order_ids: list[str]


@router.post("/orders/bulk-delete")
def api_bulk_delete_orders(
    payload: BulkDeleteOrdersPayload,
    user: User = Depends(require_role("admin")),
    platform_id: uuid.UUID = Depends(get_current_platform_id),
    db: Session = Depends(get_db),
):
    """Admin endpoint to permanently delete selected orders and their cascades from database."""
    if not payload.order_ids:
        return {"ok": True, "deleted_count": 0}

    parsed_ids = []
    for oid in payload.order_ids:
        try:
            parsed_ids.append(uuid.UUID(oid))
        except ValueError:
            pass

    if not parsed_ids:
        return {"ok": True, "deleted_count": 0}

    orders = db.query(Order).filter(Order.id.in_(parsed_ids), Order.platform_id == platform_id).all()
    valid_ids = [o.id for o in orders]
    if not valid_ids:
        return {"ok": True, "deleted_count": 0}

    try:
        # 1. Delete rows with a direct FK to orders.  A Fix order has Telegram
        # callback logs, so omitting TelegramActionLog here makes PostgreSQL reject
        # the final orders DELETE with a foreign-key violation.
        db.query(FinanceNote).filter(FinanceNote.order_id.in_(valid_ids)).delete(synchronize_session=False)
        db.query(TelegramActionLog).filter(TelegramActionLog.order_id.in_(valid_ids)).delete(
            synchronize_session=False
        )

        # 2. Gather assignments & result versions
        assignments = db.query(Assignment).filter(Assignment.order_id.in_(valid_ids)).all()
        asgn_ids = [a.id for a in assignments]

        rv_ids = []
        if asgn_ids:
            result_versions = db.query(ResultVersion).filter(ResultVersion.assignment_id.in_(asgn_ids)).all()
            rv_ids = [rv.id for rv in result_versions]

        # 3. Delete ApprovalDecisions & ApprovalRequests linked to ResultVersions, Assignments, or Orders
        approval_reqs_filter = []
        if rv_ids:
            approval_reqs_filter.append(ApprovalRequest.target_version_id.in_(rv_ids))
        if asgn_ids:
            approval_reqs_filter.append(ApprovalRequest.target_id.in_(asgn_ids))
        approval_reqs_filter.append(ApprovalRequest.target_id.in_(valid_ids))

        approval_reqs = db.query(ApprovalRequest).filter(or_(*approval_reqs_filter)).all()
        ar_ids = [ar.id for ar in approval_reqs]
        if ar_ids:
            db.query(ApprovalDecision).filter(ApprovalDecision.approval_request_id.in_(ar_ids)).delete(synchronize_session=False)
            db.query(ApprovalRequest).filter(ApprovalRequest.id.in_(ar_ids)).delete(synchronize_session=False)

        # 4. Delete ResultVersions
        if rv_ids:
            db.query(ResultVersion).filter(ResultVersion.id.in_(rv_ids)).delete(synchronize_session=False)

        # 5. Delete Assignments (clear replacement_of_id self references first)
        if asgn_ids:
            db.query(Assignment).filter(Assignment.id.in_(asgn_ids)).update({"replacement_of_id": None}, synchronize_session=False)
            db.query(Assignment).filter(Assignment.id.in_(asgn_ids)).delete(synchronize_session=False)

        # 6. Delete remaining direct order children
        db.query(WorkflowEvent).filter(WorkflowEvent.order_id.in_(valid_ids)).delete(synchronize_session=False)
        db.query(ExternalObservation).filter(ExternalObservation.order_id.in_(valid_ids)).delete(synchronize_session=False)
        db.query(OrderAsset).filter(OrderAsset.order_id.in_(valid_ids)).delete(synchronize_session=False)
        db.query(PrintervalAssignmentRequest).filter(PrintervalAssignmentRequest.order_id.in_(valid_ids)).delete(
            synchronize_session=False
        )

        # 7. Delete Orders
        db.query(Order).filter(Order.id.in_(valid_ids)).delete(synchronize_session=False)
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Không thể xóa đơn vì vẫn còn dữ liệu liên quan. Hãy thử lại hoặc liên hệ kỹ thuật.",
        ) from exc

    return {"ok": True, "deleted_count": len(valid_ids)}


@router.post("/orders/{order_id}/revoke-assignment")
def revoke_single_order_assignment(
    order_id: uuid.UUID,
    user: User = Depends(require_role("admin")),
    platform_id: uuid.UUID = Depends(get_current_platform_id),
    db: Session = Depends(get_db),
):
    try:
        revoke_assignment_command(
            db,
            platform_id=platform_id,
            actor=user,
            order_ids=[order_id],
        )
    except AssignmentCommandError as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(exc)) from exc
    return {"ok": True, "message": "Đã hủy chia đơn thành công, đơn đã quay về trạng thái Waiting."}
