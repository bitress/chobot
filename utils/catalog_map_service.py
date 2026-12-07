"""
Catalog, Interactive Island Map & Live Telemetry Service
========================================================
Provides high-performance search and rendering utilities for:
- Item search & details (/api/items/search)
- DIY Recipe crafting & ingredient search (/api/recipes/search)
- Item customizations & variations (/api/items/customizations)
- Unified island item locator (/api/island/items)
- Interactive island radar map generator & scaler (/api/island/map/image)
- Multi-island telemetry & flight logger summary (/api/telemetry)
- Live players & island visitor tracker (/api/players/live)
"""

from __future__ import annotations

import io
import json
import logging
import os
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from typing import Any

try:
    from PIL import Image, ImageDraw, ImageFont
    HAS_PIL = True
except ImportError:
    Image = None  # type: ignore
    ImageDraw = None  # type: ignore
    ImageFont = None  # type: ignore
    HAS_PIL = False

from utils.cache import render_cache
from utils.config import Config
from utils.database import connect_db

logger = logging.getLogger("CatalogMapService")

_BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_MAP_STORAGE_DIR = os.path.join(_BASE_DIR, "storage", "maps")
os.makedirs(_MAP_STORAGE_DIR, exist_ok=True)

# In-memory cached indices
_LOCK = threading.RLock()
_ITEMS_LOADED = False
_ITEMS_LIST: list[dict[str, Any]] = []
_ITEMS_BY_NAME: dict[str, dict[str, Any]] = {}
_ITEMS_BY_ID: dict[str, dict[str, Any]] = {}
_RECIPES_LIST: list[dict[str, Any]] = []
_TREASURE_ISLANDS: list[dict[str, Any]] = []
_TREASURE_BY_ITEM: dict[str, list[dict[str, Any]]] = {}
_TREASURE_BY_ISLAND: dict[str, list[dict[str, Any]]] = {}


def _ensure_catalog_loaded() -> None:
    """Ensure catalog and recipes are loaded into memory once for sub-millisecond responses."""
    global _ITEMS_LOADED, _ITEMS_LIST, _ITEMS_BY_NAME, _ITEMS_BY_ID
    global _RECIPES_LIST, _TREASURE_ISLANDS, _TREASURE_BY_ITEM, _TREASURE_BY_ISLAND

    if _ITEMS_LOADED:
        return

    with _LOCK:
        if _ITEMS_LOADED:
            return

        t0 = time.time()
        # 1. Load items_detail.json
        items_detail_file = os.path.join(_BASE_DIR, "items_detail.json")

        if os.path.exists(items_detail_file):
            try:
                with open(items_detail_file, encoding="utf-8") as f:
                    data = json.load(f)
                    _ITEMS_LIST = data.get("items", [])
                    _TREASURE_ISLANDS = data.get("treasureIslands", [])

                    for it in _ITEMS_LIST:
                        name = (it.get("Name") or "").strip()
                        if name:
                            _ITEMS_BY_NAME[name.lower()] = it
                        internal_id = str(it.get("Internal ID") or "").strip()
                        if internal_id:
                            _ITEMS_BY_ID[internal_id.lower()] = it

                    for ti in _TREASURE_ISLANDS:
                        ti_item = (ti.get("item") or "").strip().lower()
                        ti_isl = (ti.get("islandID") or "").strip().lower()
                        if ti_item:
                            _TREASURE_BY_ITEM.setdefault(ti_item, []).append(ti)
                        if ti_isl:
                            _TREASURE_BY_ISLAND.setdefault(ti_isl, []).append(ti)
            except Exception as exc:
                logger.error(f"[CatalogMapService] Error loading items_detail.json: {exc}")

        # 2. Load recipes from data/acnh.min.json
        acnh_min_file = os.path.join(_BASE_DIR, "data", "acnh.min.json")
        if os.path.exists(acnh_min_file):
            try:
                with open(acnh_min_file, encoding="utf-8") as f:
                    acnh_data = json.load(f)
                    _RECIPES_LIST = acnh_data.get("recipes", [])
            except Exception as exc:
                logger.error(f"[CatalogMapService] Error loading recipes from acnh.min.json: {exc}")

        _ITEMS_LOADED = True
        logger.info(
            f"[CatalogMapService] Loaded catalog in {time.time() - t0:.2f}s: "
            f"{len(_ITEMS_LIST)} items, {len(_RECIPES_LIST)} recipes, {len(_TREASURE_ISLANDS)} island items"
        )


# ============================================================================
# 1. ITEM SEARCH
# ============================================================================

def search_catalog_items(
    query: str,
    category: str | None = None,
    limit: int = 50,
    offset: int = 0,
) -> dict[str, Any]:
    """Search items by name, category, or internal ID using nhl_map_parser."""
    from utils import nhl_map_parser
    return nhl_map_parser.search_catalog_items(query=query, category=category, limit=limit, offset=offset)


def search_catalog_recipes(
    query: str,
    category: str | None = None,
    material: str | None = None,
    limit: int = 50,
    offset: int = 0,
) -> dict[str, Any]:
    """Search crafting DIY recipes by recipe name, crafted item, or material requirement using nhl_map_parser."""
    from utils import nhl_map_parser
    return nhl_map_parser.search_catalog_recipes(
        query=query, category=category, material=material, limit=limit, offset=offset
    )


def get_item_customizations(item_query: str) -> dict[str, Any]:
    """Retrieve full customization kits, Cyrus price, and variations using nhl_map_parser."""
    from utils import nhl_map_parser
    return nhl_map_parser.get_item_customizations(item_query)


def search_island_items_unified(
    query: str = "",
    island_name: str | None = None,
    acre: str | None = None,
    category: str | None = None,
    limit: int = 100,
    offset: int = 0,
) -> dict[str, Any]:
    """Unified search across live .nhl island maps and treasure islands databases."""
    from utils import nhl_map_parser
    return nhl_map_parser.search_island_items(
        island_name=island_name,
        query=query,
        acre=acre,
        category=category,
        limit=limit,
        offset=offset,
    )


# ============================================================================
# 5. ISLAND RADAR MAP IMAGE RENDERER & SCALER
# ============================================================================

def render_island_map_image(
    island_name: str = "Hiraya",
    scale: float = 1.0,
    theme: str = "radar",
    overlay_items: bool = False,
    overlay_players: bool = True,
    format_type: str = "png",
) -> tuple[bytes, str]:
    """
    Renders or scales an island map image:
    1. Looks for cached CDN map at storage/maps/<island>.png or fetches from https://cdn.chopaeng.com/maps/<island>.png.
    2. If not on CDN, generates a high-definition ACNH 7x6 acre radar map with coordinates, landmass, and ocean.
    3. Overlays live visitor radar blips if overlay_players is true.
    4. Resizes smoothly using scale (clamped 0.1 .. 4.0).
    5. Returns (image_bytes, mimetype).
    """
    if not HAS_PIL:
        raise RuntimeError(
            "Pillow library is required for map rendering. Please install it using: pip install Pillow"
        )

    clean_name = (island_name or "Hiraya").strip()
    norm_name = clean_name.lower()

    cache_key = f"{norm_name}:{scale}:{theme}:{overlay_items}:{overlay_players}:{format_type}"
    cached_img = render_cache.get(cache_key)
    if cached_img is not None:
        return cached_img

    local_cache_path = os.path.join(_MAP_STORAGE_DIR, f"{norm_name}.png")

    img: Any | None = None

    # Step 1: Check local storage cache
    if os.path.exists(local_cache_path):
        try:
            img = Image.open(local_cache_path).convert("RGBA")
        except Exception:
            img = None

    # Step 2: If not in local storage, attempt to fetch from CDN
    if img is None:
        cdn_url = f"https://cdn.chopaeng.com/maps/{norm_name}.png"
        try:
            req = urllib.request.Request(cdn_url, headers={"User-Agent": "ChoBot-MapService/1.0"})
            with urllib.request.urlopen(req, timeout=3.5) as resp:
                if resp.status == 200:
                    raw_data = resp.read()
                    img = Image.open(io.BytesIO(raw_data)).convert("RGBA")
                    # Save to local storage for fast future access
                    with open(local_cache_path, "wb") as f:
                        f.write(raw_data)
        except Exception:
            img = None

    # Step 3: Procedural ACNH Radar Map Generation if CDN image is not present
    if img is None:
        img = _generate_procedural_radar_map(clean_name, theme=theme)

    # Step 4: Overlay live players if active
    if overlay_players:
        img = _overlay_live_players(img, clean_name)

    # Step 5: Overlay ground items from .nhl if requested
    if overlay_items:
        img = _overlay_ground_items(img, clean_name)

    # Step 5: Scale image
    clamped_scale = max(0.1, min(4.0, float(scale)))
    if abs(clamped_scale - 1.0) > 0.01:
        new_w = max(32, int(img.width * clamped_scale))
        new_h = max(32, int(img.height * clamped_scale))
        resample_method = getattr(getattr(Image, "Resampling", None), "LANCZOS", getattr(Image, "LANCZOS", 1))
        img = img.resize((new_w, new_h), resample_method)

    # Export to requested image format
    buffer = io.BytesIO()
    fmt = format_type.strip().lower()
    if fmt in ("jpg", "jpeg"):
        img_rgb = img.convert("RGB")
        img_rgb.save(buffer, format="JPEG", quality=90)
        mimetype = "image/jpeg"
    elif fmt == "webp":
        img.save(buffer, format="WEBP", quality=90)
        mimetype = "image/webp"
    else:
        img.save(buffer, format="PNG", optimize=True)
        mimetype = "image/png"

    res = (buffer.getvalue(), mimetype)
    ttl = 5.0 if overlay_players else 120.0
    render_cache.set(cache_key, res, ttl=ttl)
    return res

def _generate_procedural_radar_map(island_name: str, theme: str = "radar") -> Any:
    """Generate a crisp, aesthetic Animal Crossing 7x6 Acre Radar Map with authentic ACNH acre notation."""
    width, height = 896, 768  # 112x96 tiles * 8px
    theme_clean = (theme or "radar").strip().lower()

    if theme_clean in ("dark", "night"):
        ocean_color = (14, 28, 48, 255)
        sand_color = (175, 160, 115, 255)
        grass_color = (42, 110, 58, 255)
        grid_color = (0, 255, 200, 50)
        pier_color = (125, 90, 60, 255)
        pier_outline = (85, 60, 40, 255)
        plaza_color = (140, 130, 120, 160)
    elif theme_clean in ("satellite", "natural"):
        ocean_color = (32, 90, 135, 255)
        sand_color = (242, 230, 175, 255)
        grass_color = (82, 178, 80, 255)
        grid_color = (255, 255, 255, 65)
        pier_color = (165, 120, 80, 255)
        pier_outline = (125, 90, 55, 255)
        plaza_color = (180, 170, 150, 180)
    else:  # "radar" or default
        ocean_color = (26, 68, 115, 255)
        sand_color = (235, 222, 160, 255)
        grass_color = (78, 175, 78, 255)
        grid_color = (255, 255, 255, 65)
        pier_color = (160, 115, 75, 255)
        pier_outline = (120, 85, 50, 255)
        plaza_color = (170, 160, 140, 160)

    img = Image.new("RGBA", (width, height), ocean_color)
    draw = ImageDraw.Draw(img)

    # 1. Shoreline beach (sand)
    draw.rounded_rectangle([48, 48, width - 48, height - 80], radius=44, fill=sand_color)

    # 2. Lush Grassland island terrain
    draw.rounded_rectangle([72, 72, width - 72, height - 104], radius=36, fill=grass_color)

    # 3. Secret Beach (Redd's beach) in Acre A-4 (top center)
    draw.rectangle([width // 2 - 28, 48, width // 2 + 28, 76], fill=sand_color)

    # 7 Columns (1..7 from West to East) x 6 Rows (A..F from North to South)
    col_width = width / 7.0
    row_height = height / 6.0
    row_letters = ["A", "B", "C", "D", "E", "F"]
    col_numbers = ["1", "2", "3", "4", "5", "6", "7"]

    # 4. Resident Services Plaza in Acre D-4 (center)
    plaza_cx = width // 2
    plaza_cy = int(row_height * 3.5)
    draw.rounded_rectangle(
        [plaza_cx - 40, plaza_cy - 32, plaza_cx + 40, plaza_cy + 32],
        radius=8,
        fill=plaza_color,
        outline=(255, 255, 255, 40),
        width=1,
    )

    # 5. Airport South Pier in Acre F-4 (bottom center, column 4)
    pier_x1 = width // 2 - 38
    pier_x2 = width // 2 + 38
    draw.rectangle([pier_x1, height - 104, pier_x2, height - 28], fill=pier_color, outline=pier_outline, width=3)
    for py in range(height - 96, height - 32, 12):
        draw.line([(pier_x1 + 4, py), (pier_x2 - 4, py)], fill=pier_outline, width=1)

    # 6. Subtle radar grid lines
    for c in range(1, 7):
        cx = int(c * col_width)
        draw.line([(cx, 0), (cx, height)], fill=grid_color, width=1)
    for r in range(1, 6):
        ry = int(r * row_height)
        draw.line([(0, ry), (width, ry)], fill=grid_color, width=1)

    # 7. Authentic ACNH Acre labels (A1..A7, B1..B7, ..., F1..F7)
    for r_idx, r_letter in enumerate(row_letters):
        for c_idx, c_num in enumerate(col_numbers):
            label = f"{r_letter}{c_num}"
            lx = int(c_idx * col_width + 8)
            ly = int(r_idx * row_height + 6)
            draw.text((lx, ly), label, fill=(255, 255, 255, 170))

    # 8. Island Banner in top-right ocean corner (Acre A-7) so Acre A-1 is completely visible
    banner_text = f"{island_name.upper()}"
    banner_w = max(200, len(banner_text) * 8 + 36)
    bx2 = width - 16
    bx1 = bx2 - banner_w
    draw.rounded_rectangle([bx1, 14, bx2, 52], radius=10, fill=(15, 30, 50, 225), outline=(255, 215, 0, 210), width=2)
    draw.text((bx1 + 16, 23), banner_text, fill=(255, 235, 120, 255))

    return img


def _overlay_live_players(img: Any, island_name: str) -> Any:
    """Overlay active visitor radar blips and name badges onto the island map."""
    try:
        from utils.sysbot_telemetry import get_cached_island_telemetry
        tel = get_cached_island_telemetry(island_name, mask_sub_dodo=True)
        if not tel:
            return img

        visitors = tel.get("visitor_list") or []
        if not visitors:
            return img

        draw = ImageDraw.Draw(img)
        # Position radar pings around central plazas
        row_height = img.height / 6.0

        center_x = img.width // 2
        center_y = int(row_height * 3.5)

        offsets = [
            (-60, -40), (60, -40), (-80, 50), (80, 50),
            (0, -90), (0, 90), (-120, 0), (120, 0)
        ]

        for idx, visitor in enumerate(visitors[:8]):
            dx, dy = offsets[idx % len(offsets)]
            px = center_x + dx
            py = center_y + dy

            # Glowing radar ring
            draw.ellipse([px - 14, py - 14, px + 14, py + 14], outline=(0, 255, 200, 180), width=3)
            # Dot
            draw.ellipse([px - 6, py - 6, px + 6, py + 6], fill=(255, 80, 80, 255))
            # Name tag badge
            v_name = str(visitor)[:12]
            name_box_w = max(40, len(v_name) * 8 + 12)
            draw.rounded_rectangle(
                [px - name_box_w // 2, py + 16, px + name_box_w // 2, py + 34],
                radius=6,
                fill=(10, 25, 45, 230),
                outline=(0, 255, 200, 200),
                width=1
            )
            draw.text((px - name_box_w // 2 + 6, py + 18), v_name, fill=(255, 255, 255, 255))

    except Exception as exc:
        logger.debug(f"[CatalogMapService] Overlay players note: {exc}")

    return img


def _overlay_ground_items(img: Any, island_name: str) -> Any:
    """Overlay on-ground item markers onto the radar map (using HttpApiServer live RAM dots with NHL fallback)."""
    if not HAS_PIL or not img:
        return img
    try:
        from utils.sysbot_api import SysBotClientPool
        client = SysBotClientPool.get_client(island_name)
        if client and client.base_url:
            data = client.get_island_map_data_sync()
            dots = data.get("dots") if isinstance(data, dict) else None
            if dots:
                draw = ImageDraw.Draw(img)
                scale_x = img.width / 224.0
                scale_y = img.height / 192.0
                for dot in dots[:2000]:
                    if isinstance(dot, (list, tuple)) and len(dot) >= 2:
                        px = int(dot[0] * scale_x)
                        py = int(dot[1] * scale_y)
                        draw.rectangle([px - 1, py - 1, px + 1, py + 1], fill=(255, 235, 60, 220))
                return img
    except Exception as exc:
        logger.debug(f"[CatalogMapService] SysBot live overlay items note: {exc}")

    try:
        from utils.nhl_map_parser import get_island_map_data
        map_data = get_island_map_data(island_name)
        items = map_data.get("items") or []
        if not items:
            return img

        draw = ImageDraw.Draw(img)
        scale_x = img.width / 224.0
        scale_y = img.height / 192.0

        for it in items[:1500]:
            x = it.get("x")
            y = it.get("y")
            if x is not None and y is not None:
                px = int(x * scale_x)
                py = int(y * scale_y)
                draw.rectangle([px - 1, py - 1, px + 1, py + 1], fill=(255, 235, 60, 220))
    except Exception as exc:
        logger.debug(f"[CatalogMapService] Overlay items note: {exc}")

    return img


# ============================================================================
# 6. TELEMETRY & HEALTH SUMMARY
# ============================================================================

def build_telemetry_payload(
    island_filter: str | None = None,
    viewer: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """
    Assemble high-speed telemetry across all 48 ports.
    Respects user authorization via Unified Auth for sub-island Dodo reveals.
    """
    from utils import island_access
    from utils.nhl_map_parser import get_island_map_telemetry
    from utils.sysbot_telemetry import (
        _is_sub_island,
        get_all_cached_telemetry,
        get_all_islands_health,
        get_island_load_overview,
        get_live_visitor_overview,
    )

    all_ports = getattr(Config, "ALL_ISLAND_PORT_ORDER", [])
    raw_telemetry = get_all_cached_telemetry(mask_sub_dodo=False)

    viewer_roles = viewer.get("roles", []) if viewer else []
    viewer_is_admin = bool(viewer and viewer.get("is_admin"))
    viewer_is_mod = bool(viewer and (viewer.get("is_mod") or viewer_is_admin or island_access.is_mod(viewer_roles)))

    islands_result: dict[str, dict[str, Any]] = {}
    online_count = 0
    total_visitors = 0

    target_filter = (island_filter or "").strip().lower()
    order_key = (getattr(Config, "ORDER_BOT_ISLAND", None) or "Sinta").strip().lower()

    for idx, raw_name in enumerate(all_ports):
        name_clean = raw_name.strip()
        norm_key = name_clean.lower()

        if target_filter and target_filter not in (norm_key, name_clean.upper()):
            continue

        tel_entry = raw_telemetry.get(norm_key, {})
        is_sub = _is_sub_island(name_clean)
        is_online = bool(tel_entry.get("is_online"))

        if is_online:
            online_count += 1

        v_list = tel_entry.get("visitor_list") or []
        v_count = tel_entry.get("visitors_count") if tel_entry.get("visitors_count") is not None else len(v_list)
        total_visitors += v_count

        # Same rules as GET /api/islands (_process_island_data), so this public endpoint never
        # shows more than that one does:
        #   - The Order Bot island's code is bot-only and never sent, not even to mods.
        #   - Sub island codes are never sent in bulk telemetry (except to mods): members
        #     reveal them through POST /api/islands/<name>/dodo, which re-checks their live
        #     Discord roles, rules acceptance and moderation status, and records the reveal for
        #     the flight logger. `dodo_accessible` only tells the UI whether a reveal would be allowed.
        #   - Free island codes only while the island is online and SysBot says the code is valid.
        is_order = norm_key == order_key
        if is_order:
            can_see_dodo = False
            dodo_accessible = False
        elif not is_sub or viewer_is_mod or viewer_is_admin:
            can_see_dodo = True
            dodo_accessible = True
        else:
            can_see_dodo = False
            dodo_accessible = bool(viewer) and island_access.has_island_access(
                viewer_roles, None, False, island_name=name_clean, user=viewer,
            )

        code_is_live = is_online and bool(tel_entry.get("is_dodo_valid"))
        exposed_dodo = tel_entry.get("raw_dodo") if (can_see_dodo and code_is_live) else None

        gametime_info = tel_entry.get("gametime") or {}

        islands_result[name_clean.upper()] = {
            "name": name_clean,
            "port_index": idx + 1,
            "is_sub": is_sub,
            "type": "Order" if is_order else ("VIP" if is_sub else "Free"),
            "is_online": is_online,
            "status": "ONLINE" if is_online else "OFFLINE",
            "dodo_code": exposed_dodo,
            "dodo_accessible": dodo_accessible,
            "visitors": v_list,
            "visitor_count": v_count,
            "max_visitors": 7,
            "gametime": gametime_info.get("formatted") or gametime_info.get("game_time"),
            "nooks_status": gametime_info.get("nooks_status"),
            "last_arrival": tel_entry.get("last_arrival"),
            "last_departure": tel_entry.get("last_departure"),
            "last_poll_ts": tel_entry.get("last_poll_ts"),
        }

    visitor_summary = get_live_visitor_overview()
    health_summary = get_all_islands_health()
    load_summary = get_island_load_overview()
    map_telemetry = get_island_map_telemetry()

    return {
        "ok": True,
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "summary": {
            "total_islands": len(all_ports),
            "online_islands": online_count,
            "total_visitors": total_visitors,
            "active_islands_count": visitor_summary.get("active_islands_count", 0),
            "maps_available": map_telemetry.get("islands_with_maps", 0),
        },
        "visitor_overview": visitor_summary,
        "load_overview": load_summary,
        "health": health_summary,
        "map_telemetry": map_telemetry,
        "islands": islands_result,
    }


# ============================================================================
# 7. LIVE PLAYERS TRACKER
# ============================================================================

_POSITIONS_CACHE: dict[str, tuple[float, dict[str, Any]]] = {}
_POSITIONS_CACHE_LOCK = threading.Lock()
_POSITIONS_CACHE_TTL = 2.0


def viewer_can_see_positions(viewer: dict[str, Any] | None, island_name: str) -> bool:
    """
    Where players stand follows the Dodo code rule: anyone may see it on free islands,
    only viewers with access (or mods) on member/sub islands.
    """
    from utils import island_access

    if not island_access.is_member_island(None, None, island_name):
        return True
    if not viewer:
        return False
    return island_access.has_island_access(
        viewer.get("roles", []), [], False, island_name=island_name, user=viewer,
    )


def fetch_island_player_positions(island_name: str) -> dict[str, Any] | None:
    """
    Fetch /api/players/positions for one island, shared across viewers for a couple of seconds
    so several open maps do not each make SysBot read Switch memory.
    Returns None when positions are switched off (PLAYER_POSITIONS_ENABLED), or the island's
    SysBot is unreachable or does not support positions.
    """
    if not getattr(Config, "PLAYER_POSITIONS_ENABLED", False):
        return None
    # Keyed by configured island only, so request-supplied names cannot grow the cache.
    known = Config.resolve_known_island(island_name)
    if not known:
        return None
    key = known.lower()

    now = time.monotonic()
    with _POSITIONS_CACHE_LOCK:
        hit = _POSITIONS_CACHE.get(key)
        if hit and now - hit[0] <= _POSITIONS_CACHE_TTL:
            return hit[1]

    try:
        from utils.sysbot_api import get_island_sysbot_client
        data = get_island_sysbot_client(island_name, timeout=4).get_player_positions_sync()
    except Exception as exc:
        logger.debug(f"[CatalogMapService] Player positions fetch note for {island_name}: {exc}")
        data = None

    if not isinstance(data, dict) or not data.get("success") or not isinstance(data.get("players"), list):
        data = None

    with _POSITIONS_CACHE_LOCK:
        _POSITIONS_CACHE[key] = (now, data)  # cache misses too, so an old SysBot build is not hammered
    return data


def _positions_by_name(positions: dict[str, Any]) -> dict[str, list[dict[str, Any]]]:
    """Group SysBot position rows by lower-cased name, in slot order (two visitors can share a name)."""
    grouped: dict[str, list[dict[str, Any]]] = {}
    rows = sorted(
        (p for p in positions.get("players") or [] if isinstance(p, dict)),
        key=lambda p: p.get("slot") if isinstance(p.get("slot"), int) else 99,
    )
    for p in rows:
        name = str(p.get("name") or "").strip().lower()
        if name:
            grouped.setdefault(name, []).append(p)
    return grouped


def build_live_players_payload(
    island_filter: str | None = None,
    viewer: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """
    Retrieve real-time player presence across all islands.
    Cross-references SysBot active visitor lists with SQLite flight logs.
    """
    from utils.sysbot_telemetry import get_all_cached_telemetry

    all_telemetry = get_all_cached_telemetry(mask_sub_dodo=True)
    target_filter = (island_filter or "").strip().lower()

    # Pre-fetch recent arrival logs from DB for enrichment
    recent_arrivals: dict[tuple[str, str], dict[str, Any]] = {}
    try:
        with connect_db() as conn:
            from sqlalchemy import String, select, type_coerce
            from utils.db_models import IslandEventLog as E
            rows = conn.run(
                select(E.player, E.origin_island, E.island_name, type_coerce(E.timestamp, String()).label("timestamp"))
                .where(E.event_type == "arrival", E.player.is_not(None))
                .order_by(E.timestamp.desc()).limit(200)
            ).fetchall()
            for r in rows:
                p_name = str(r["player"]).strip().lower()
                isl = str(r["island_name"]).strip().lower()
                key = (isl, p_name)
                if key not in recent_arrivals:
                    recent_arrivals[key] = {
                        "origin_island": r["origin_island"] or "",
                        "arrived_at": r["timestamp"],
                    }
    except Exception as exc:
        logger.debug(f"[CatalogMapService] Arrivals enrichment note: {exc}")

    players_list: list[dict[str, Any]] = []
    by_island: dict[str, dict[str, Any]] = {}

    total_online_islands = 0

    for isl_key, data in all_telemetry.items():
        isl_name = data.get("island") or isl_key.capitalize()
        norm_key = isl_key.lower()

        if target_filter and target_filter not in (norm_key, isl_name.lower()):
            continue

        if data.get("is_online"):
            total_online_islands += 1

        v_list = data.get("visitor_list") or []
        by_island[isl_name] = {
            "island": isl_name,
            "is_online": bool(data.get("is_online")),
            "visitor_count": len(v_list),
            "visitors": v_list,
        }

        # Positions only for a single-island request (an open map), never the all-islands
        # overview: that would make every SysBot read Switch memory on each poll.
        grouped: dict[str, list[dict[str, Any]]] = {}
        if (
            target_filter
            and v_list
            and data.get("is_online")
            and getattr(Config, "PLAYER_POSITIONS_ENABLED", False)
            and viewer_can_see_positions(viewer, isl_name)
        ):
            positions = fetch_island_player_positions(isl_name)
            if positions:
                grouped = _positions_by_name(positions)
                by_island[isl_name]["positions_tracking"] = positions.get("visitor_tracking") or "unknown"

        for p in v_list:
            clean_p = str(p).strip()
            arr_info = recent_arrivals.get((norm_key, clean_p.lower()), {})
            entry: dict[str, Any] = {
                "name": clean_p,
                "island": isl_name,
                "status": "visiting",
                "origin_island": arr_info.get("origin_island", ""),
                "arrived_at": arr_info.get("arrived_at"),
                "is_host": clean_p.lower() in ("chopaeng", "cho paeng"),
            }
            matches = grouped.get(clean_p.lower())
            if matches:
                pos = matches.pop(0)
                if pos.get("has_position") and pos.get("x") is not None and pos.get("y") is not None:
                    entry["x"] = pos["x"]
                    entry["y"] = pos["y"]
                    entry["acre"] = pos.get("acre")
            players_list.append(entry)

    return {
        "ok": True,
        "total_players": len(players_list),
        "total_online_islands": total_online_islands,
        "active_islands_count": len([i for i in by_island.values() if i["visitor_count"] > 0]),
        "players": players_list,
        "by_island": by_island,
    }
