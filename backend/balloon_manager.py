import math
from typing import List, Dict, Any, Tuple, Optional


def _balloon_radius_img(page_w: float) -> float:
    """Estimate drawn balloon circle radius in image pixels based on page width."""
    if page_w <= 0:
        return 32.0
    return max(28.0, min(65.0, page_w * 0.0062))


def _circle_intersects_box(cx: float, cy: float, r: float, box: Tuple[float, float, float, float]) -> float:
    """Return penetration depth (>0) if circle (cx, cy, r) overlaps box (x0, y0, x1, y1), else 0."""
    x0, y0, x1, y1 = box
    nx = max(x0, min(cx, x1))
    ny = max(y0, min(cy, y1))
    dist = math.hypot(cx - nx, cy - ny)
    return max(0.0, r - dist)


def _clamp_to_box_edge(bx: float, by: float, box: Tuple[float, float, float, float]) -> Tuple[float, float]:
    """Return the point on the perimeter of `box` closest to (bx, by)."""
    x0, y0, x1, y1 = box
    return (max(x0, min(bx, x1)), max(y0, min(by, y1)))


def _pick_best_balloon_position(
    bbox: Tuple[float, float, float, float],
    all_bboxes: List[Tuple[float, float, float, float]],
    placed_balloons: List[Dict[str, float]],
    page_w: float = 0.0,
    page_h: float = 0.0,
) -> Tuple[float, float, float, float]:
    """
    Select an optimal (bx, by) outside all text bounding boxes and already-placed balloons,
    and set (fx, fy) on the nearest edge of the annotation's text box.
    """
    tx0, ty0, tx1, ty1 = bbox
    cx = (tx0 + tx1) / 2.0
    cy = (ty0 + ty1) / 2.0
    r_img = _balloon_radius_img(page_w)
    min_balloon_sep = r_img * 2.35
    margin = r_img + 16.0

    best_pos = (cx, ty0 - r_img * 1.35)
    best_penalty = float("inf")

    for ring_mult in (1.35, 2.35, 3.4):
        off = r_img * ring_mult
        diag = off * 0.85
        candidates = [
            (cx,         ty0 - off,  0.0),   # Top-center (cleanest for horizontal dims)
            (tx1 + diag, ty0 - diag, 2.0),   # North-East
            (tx0 - diag, ty0 - diag, 4.0),   # North-West
            (tx1 + off,  cy,         6.0),   # East
            (tx0 - off,  cy,         8.0),   # West
            (cx,         ty1 + off,  12.0),  # Bottom-center
            (tx1 + diag, ty1 + diag, 14.0),  # South-East
            (tx0 - diag, ty1 + diag, 16.0),  # South-West
        ]

        for bx, by, dir_pen in candidates:
            penalty = dir_pen + (ring_mult - 1.35) * 40.0

            # Page boundary check
            if page_w > 0:
                if bx < margin:
                    penalty += (margin - bx) * 20.0
                elif bx > page_w - margin:
                    penalty += (bx - (page_w - margin)) * 20.0
            if page_h > 0:
                if by < margin:
                    penalty += (margin - by) * 20.0
                elif by > page_h - margin:
                    penalty += (by - (page_h - margin)) * 20.0

            # Avoid covering ANY text box on the page (especially own text)
            for tbox in all_bboxes:
                overlap = _circle_intersects_box(bx, by, r_img * 1.05, tbox)
                if overlap > 0:
                    weight = 80.0 if tbox == bbox else 45.0
                    penalty += overlap * weight

            # Avoid colliding with already placed balloons
            for pb in placed_balloons:
                dist = math.hypot(bx - pb["x"], by - pb["y"])
                if dist < min_balloon_sep:
                    penalty += (min_balloon_sep - dist) * 25.0

            if penalty < best_penalty:
                best_penalty = penalty
                best_pos = (bx, by)

        if best_penalty < 20.0:
            break

    bx, by = best_pos
    fx, fy = _clamp_to_box_edge(bx, by, bbox)
    return bx, by, fx, fy


def assign_balloon_numbers(
    detections: List[Dict[str, Any]],
    document_id: str,
    page: int,
    start_no: int = 1,
    page_width: float = 0.0,
    page_height: float = 0.0,
) -> List[Dict[str, Any]]:
    """
    Convert raw detector detections into balloon dicts with sequential numbers.
    Follows industrial FAI / AS9102 inspection standards:
      1. Spatial Sorting: Top-to-Bottom, Left-to-Right reading flow across visual bands.
      2. Non-Colliding Initial Placement: Picks optimal clear direction outside text boxes.
      3. Structured Fields: Preserves nominals, tolerances, calculated limits, and tools.
    """
    band_height = max(120.0, page_height * 0.03) if page_height > 0 else 150.0
    sorted_detections = sorted(
        detections,
        key=lambda d: (
            round(float(d.get("feature_y", d.get("y", 0.0))) / band_height) * band_height,
            float(d.get("feature_x", d.get("x", 0.0))),
        ),
    )

    all_bboxes: List[Tuple[float, float, float, float]] = []
    obstacle_bboxes: List[Tuple[float, float, float, float]] = []
    for det in sorted_detections:
        obs = det.pop("_obstacles", None)
        if obs:
            for ob in obs:
                if len(ob) == 4:
                    obstacle_bboxes.append((float(ob[0]), float(ob[1]), float(ob[2]), float(ob[3])))
        b = det.get("bbox")
        if b and len(b) == 4:
            all_bboxes.append((float(b[0]), float(b[1]), float(b[2]), float(b[3])))
        else:
            fx = float(det.get("feature_x", det.get("x", 0.0)))
            fy = float(det.get("feature_y", det.get("y", 0.0)))
            all_bboxes.append((fx - 25.0, fy - 15.0, fx + 25.0, fy + 15.0))

    avoid_bboxes = all_bboxes + obstacle_bboxes

    balloons = []
    placed_positions: List[Dict[str, float]] = []

    for idx, det in enumerate(sorted_detections):
        bbox = all_bboxes[idx]
        fx = float(det.get("feature_x", det.get("x", 0.0)))
        fy = float(det.get("feature_y", det.get("y", 0.0)))

        raw_x = det.get("x")
        raw_y = det.get("y")
        if raw_x is not None and raw_y is not None and (raw_x != fx or raw_y != fy):
            bx, by = float(raw_x), float(raw_y)
        else:
            bx, by, fx, fy = _pick_best_balloon_position(
                bbox, avoid_bboxes, placed_positions, page_width, page_height
            )

        placed_positions.append({"x": bx, "y": by})

        balloon = {
            "document_id": document_id,
            "balloon_no": start_no + idx,
            "text": str(det.get("text", "")),
            "type": str(det.get("type", "Note")),
            "x": float(bx),
            "y": float(by),
            "feature_x": float(fx),
            "feature_y": float(fy),
            "page": int(page),
            "nominal_value":   str(det.get("nominal_value",   "")),
            "units":           str(det.get("units", "mm" if det.get("type") in ("Dimension", "Linear", "Diameter", "Radius", "Angle") else "")),
            "tolerance_upper": str(det.get("tolerance_upper", "")),
            "tolerance_lower": str(det.get("tolerance_lower", "")),
            "upper_limit":     str(det.get("upper_limit",     "")),
            "lower_limit":     str(det.get("lower_limit",     "")),
            "char_designator": str(det.get("char_designator", "Standard")),
            "inspection_tool": str(det.get("inspection_tool", "")),
            "surface_finish":  str(det.get("surface_finish",  "")),
            "process":         str(det.get("process",         "")),
            "datum_ref":       str(det.get("datum_ref",       "")),
            "tolerance_zone":  str(det.get("tolerance_zone",  "")),
            "quantity":        str(det.get("quantity",        "")),
            "material":        str(det.get("material",        "")),
            "description":     str(det.get("description",     "")),
            "remarks":         str(det.get("remarks",         "")),
        }
        balloons.append(balloon)

    return balloons


def spread_overlapping_balloons(
    balloons: List[Dict[str, Any]],
    min_distance: float = 42.0,
    max_iterations: int = 120,
    page_width: float = 0.0,
    page_height: float = 0.0,
) -> List[Dict[str, Any]]:
    """
    Repulsion physics simulation:
      1. Pushes apart overlapping balloons (dist < effective_min_distance).
      2. Ensures balloons maintain clearance from feature point so the circle never covers numbers.
      3. Clamps positions within page bounds if dimensions are given.
    """
    r_img = _balloon_radius_img(page_width)
    eff_min_dist = max(min_distance, r_img * 2.15)
    min_feat_clearance = max(28.0, r_img * 1.15)
    margin = r_img + 12.0

    for _ in range(max_iterations):
        moved = False
        for i in range(len(balloons)):
            b1 = balloons[i]

            # 1. Repel from feature point if too close (avoid obscuring dimension digits)
            dfx = b1["x"] - b1["feature_x"]
            dfy = b1["y"] - b1["feature_y"]
            feat_dist = math.hypot(dfx, dfy)
            if feat_dist < min_feat_clearance:
                if feat_dist > 0:
                    push = (min_feat_clearance - feat_dist)
                    b1["x"] += (dfx / feat_dist) * push
                    b1["y"] += (dfy / feat_dist) * push
                else:
                    b1["x"] += min_feat_clearance
                    b1["y"] -= min_feat_clearance
                moved = True

            # 2. Pairwise balloon repulsion
            for j in range(i + 1, len(balloons)):
                b2 = balloons[j]
                dx = b2["x"] - b1["x"]
                dy = b2["y"] - b1["y"]
                dist = math.hypot(dx, dy)

                if 0 < dist < eff_min_dist:
                    overlap = (eff_min_dist - dist) / 2.0
                    nx = dx / dist
                    ny = dy / dist
                    b1["x"] = float(b1["x"] - nx * overlap)
                    b1["y"] = float(b1["y"] - ny * overlap)
                    b2["x"] = float(b2["x"] + nx * overlap)
                    b2["y"] = float(b2["y"] + ny * overlap)
                    moved = True
                elif dist == 0:
                    b2["x"] = float(b2["x"] + eff_min_dist)
                    b2["y"] = float(b2["y"] + eff_min_dist)
                    moved = True

            # 3. Canvas boundary clamping
            if page_width > 0:
                b1["x"] = max(margin, min(page_width - margin, b1["x"]))
            if page_height > 0:
                b1["y"] = max(margin, min(page_height - margin, b1["y"]))

        if not moved:
            break

    # Final clamping pass for all balloons
    if page_width > 0 or page_height > 0:
        for b in balloons:
            if page_width > 0:
                b["x"] = max(margin, min(page_width - margin, b["x"]))
            if page_height > 0:
                b["y"] = max(margin, min(page_height - margin, b["y"]))

    return balloons
