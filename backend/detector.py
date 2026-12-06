"""
detector.py v2 — Hybrid CAD Annotation Detector
================================================
PRIMARY  : detect_from_pdf_page(fitz_page, dpi_scale)
           Native vector text from PyMuPDF — instant, 100% accurate for digital PDFs.
FALLBACK : detect_annotations(image_bgr)
           Full-page OCR pipeline for scanned / raster-embedded drawings.

Fixes vs v1:
  P1  — cv2.RETR_EXTERNAL dropped all inside-border contours → replaced with full-page OCR
  P4  — loose [\\d] classifier produced false Dimension labels → strict engineering patterns
  P5  — title block exclusion was disabled for landscape → now 0.78 for all orientations
  P6  — broken regex [1-7, 11, 12] in correct_ocr_text → proper alternation
  P7  — MIN_NEAR_LINE_CONF was 15, letting hallucinations through → raised to 40
  P8  — no structured field parsing → _parse_annotation_fields() added
  P9  — per-contour pytesseract loop (500+ OS processes) → single full-page OCR call
  P10 — ignored native PDF text → detect_from_pdf_page() added as primary path
"""

import re
import math
from typing import List, Dict, Any, Tuple, Optional

import cv2
import numpy as np
import pytesseract


# ─── Tunable constants ────────────────────────────────────────────────────────
MIN_OCR_CONF       = 50    # v1: 45 — higher = fewer line/arrow hallucinations
MIN_NEAR_LINE_CONF = 40    # v1: 15 — was letting through OCR noise on CAD lines
DEDUP_RADIUS       = 12    # points/pixels dedup threshold
BORDER_FRAC_X      = 0.016 # 1.6% left + right border exclusion (grid markers only)
BORDER_FRAC_Y      = 0.024 # 2.4% top + bottom border exclusion (grid markers & banners)
TITLE_BLOCK_FRAC   = 0.78  # v1: 0.97 for landscape — now 0.78 for all orientations
GROUP_Y_DELTA      = 10    # px: same-line vertical tolerance for OCR grouping
GROUP_X_GAP        = 25    # px: horizontal gap allowed within a token group
NEAR_LINE_DIST     = 60    # px: distance from HoughLine to count token as near-line
MIN_NATIVE_WORDS   = 5     # if PDF has fewer meaningful words, use OCR fallback


# ─── Regex helpers ────────────────────────────────────────────────────────────
_TITLE_BLOCK_REJECT = re.compile(
    r'ALL DIMENSIONS|IN\s+mm\b|DRAWN\s*BY|CHECKED\s*BY|APPROVED\s*BY|CUSTOMER|'
    r'MATERIAL|HEAT\s*TREATMENT|HARDNESS|DRAWING\s*(?:NO|NUMBER)|SHEET\s*(?:\d+\s*OF|\s*:|\s+SIZE)|CUST\s*FILE|'
    r'\bREV\.?\b|PVT\.?\s*LTD|TOTAL\s*WT|EST\.?\s*WEIGHT|DO\s+NOT\s+SCALE|'
    r'THIRD\s+ANGLE|FIRST\s+ANGLE|PROJECTION|GENERAL\s+TOLERANCE|'
    r'UNLESS\s+(?:OTHERWISE|NOTED)|REMOVE\s+SHARP|WELDING\s+PROCEDURE|'
    r'THIS\s+PRINT|PROPERTY\s+AND\s+INVENTION|WITHOUT\s+PERMISSION|'
    r'RESERVED\s+BY|REPRODUCED|FABRICATING|MACHINING\s+(?:IMPERIAL|METRIC)|'
    r'CONCENTRICITY|STRAIGHTNESS|SQUARENESS|PARALLELISM|FLATNESS|TRUE\s+POSITION|'
    r'MIN\.?\s*RADIUS\s+UNLESS|MACHINED\s+SURFACES|CASTING|'
    r'IF\s+IN\s+DOUBT|PLEASE\s+ASK|RELEASE\s+FOR\s+PRODUCTION|REVISION\s+DESCRIPTION|'
    r'\b(?:ECN|CHKD|APVD|APPRV\'?D|MODELED|INIT\.)\b|YY/MM/DD|'
    r'\bAISI\s+\d+|\bSPEC\s+(?:CMS|ENG)\b|\bISO\s*2768|'
    r'^\s*\d{1,2}/\d{1,2}/\d{2,4}\s*$|'
    r'^NOTE\s*:?|^NOTES\s*:|TOLERANCE\s*:|SCALE\s*:|DRG\.|'
    r'\b(?:VIEW|SECTION|SEC\.|DETAIL)\s+[A-Z0-9]|SCALE\s+\d+\s*:\s*\d+|'
    r'CARBURIZE|PERMISSIBLE|APPROVAL\s+RECEIVED|STAMP\s+\d|DWG#|REV#|P\.O\.#|'
    r'\bQTY\b|\bNOS\.?\b(?!\s*\d)|^\s*\d+\.\s+[A-Z]',
    re.IGNORECASE | re.MULTILINE,
)

_SECTION_VIEW = re.compile(
    r'^(?:VIEW|SECTION|SEC\.|DETAIL)\s+[A-Z0-9]|^[A-Z]-[A-Z]$|\bSCALE\s+\d+\s*:\s*\d+',
    re.IGNORECASE,
)

_ENGLISH_WORDS = re.compile(
    r'^(?:are|the|and|for|not|all|nos|with|this|that|from|into|each|item|'
    r'date|rev|total|details|sheet|weight|wt|material|pvt|ltd|decimal|angular|'
    r'inch|deg|type|drawn|checked|approved|notes?|typ|thru|deep)$',
    re.IGNORECASE,
)

_PUNCT_ONLY  = re.compile(r'^[\W_]+$')
# Strip leading separator/noise punctuation, but NEVER strip a decimal point before a digit (e.g. .13, .001)
_CLEAN_PREFIX = re.compile(r'^(?:[_\-\|\\\/\s]+|\.(?!\d))+')

# MacRoman / Windows-1252 degree-symbol variants that CAD fonts sometimes embed
_DEGREE_FIXUP = re.compile(r'[\x83\xb0\u00b0]')

# Standard surface roughness numbers (micro-inch & micro-meter) for stacked pairs like 16/8, 32/8
_ROUGHNESS_VALS = {'0.4', '0.8', '1.6', '3.2', '6.3', '12.5', '25', '4', '8', '16', '32', '63', '125', '250'}

# Strict engineering dimension patterns (supports leading-dot imperial like .13, .422, R.02)
_DIM_PATTERNS = re.compile(
    r'[Øø∅]\s*\d*(?:\.\d+)?'                                    # Diameter:  Ø50, ø12, Ø.422
    r'|\b(?:DIA|Dia|dia)\.?\s*\d*(?:\.\d+)?'                     # Dia prefix: DIA 50, Dia. .25
    r'|\b(?:SR|sr|[Rr])\s*(?:\d+\.\d*|\.\d+|\d+)'                # Radius:    R6, R.13, R.02, R1.38
    r'|\b[Mm]\d+(?:\s*[xX×]\s*\d+(?:\.\d+)?)?(?:-[0-9][A-Za-z]+)?'  # Thread: M10, M10x1.5, M6-6H
    r'|\b(?:\d+/\d+-\d+\s*)?(?:RC|Rc|rc|Rp|G|NPT|BSPT|UNC|UNF)(?:\s*[-–]\s*\d+[AB])?(?:\s*[\d/]+)?' # Thread: 1/2-13 UNC - 2B, RC7
    r'|\b[Cc]\s*(?:\d+\.\d+|\.\d+|\d+)'                          # Chamfer:   C1, C1.5
    r'|(?:\d+\.\d+|\.\d+|\d+)\s*[xX×]\s*\d+(?:\.\d+)?\s*[°\x83]' # Chamfer:   1x45°, .06 1.5 x 45°
    r'|\b\d+(?:\.\d+)?\s*[HhGgKkNnPpFfEe][0-9]{1,2}\b'           # Fit:       39H8, 10 H12, 30h7
    r'|\(\s*[a-zA-Z]\d+\s+FIT\s*\)'                              # Fit note:  (p6 FIT)
    r'|(?:^|[\s(\[])(?:\d+\.\d+|\.\d+)'                          # Decimal:   39.5, .13, .422, 13.280
    r'|\b\d+(?:\.\d+)?\s*[°\x83]'                                # Angle:     45°, 30°
    r'|\b\d+\s*[xX×]\s*@\s*\d+'                                  # Pattern:   3X @ 120, 3X @120
    r'|\b\d+(?:\.\d+)?\s*(?:mm|in|inch)\b'                       # With unit: 50mm, 2inch
    r'|±\s*(?:\d+\.\d+|\.\d+|\d+)'                               # Symmetric: ±0.05, ±.005
    r'|\+\s*(?:\d+\.\d+|\.\d+|\d+)\s*[/\\]\s*[-−]?\s*(?:\d+\.\d+|\.\d+|\d+)' # Bilateral: +0.039/-0.000
    r'|(?:\d+\.\d+|\.\d+)\s*[/\\-]\s*(?:\d+\.\d+|\.\d+)\b'       # Limits:    12.5 - 12.8, 39.039/39.000
    r'|\b\d+\s*[xX×]\s*(?:[ØøRMC]|Dia)?\s*(?:\d+\.\d+|\.\d+|\d+)' # Multiplier: 4X Ø12, 2X R.13, 4X .422
    r'|\b\d+\s*-\s*[ØøR]\s*(?:\d+\.\d+|\.\d+|\d+)'               # Multiplier: 2-Ø10
    r'|\(\s*(?:\d+\.\d+|\.\d+)\s*\)'                             # Reference: (1845.0)
    r'|\[\s*(?:\d+\.\d+|\.\d+)\s*\]'                             # Basic:     [50.0]
)

_SURFACE_FINISH = re.compile(r'\b(?:Ra|Rz|Rt|Rq)\b', re.IGNORECASE)
_GDNT_SYMBOLS   = re.compile(r'[⊙⊖⊕⊗⌀○△□◇⊥∥∠⌖⌒↗◎平]')
_GDNT_PATTERN   = re.compile(r'^\s*(?:[Øø∅]\s*)?(?:\d*\.\d+)\s+[A-Z](?:\s*[-–]\s*[A-Z])*(?:\s*[ⓂⓁⓈ])?\s*$')

# ISO fit code pattern: e.g. H8, h7, g6, H12
_FIT_CODE = re.compile(r'([HhKkNnPpFfEeGg])(\d{1,2})$')


def _calculate_limits(nominal: str, upper_tol: str, lower_tol: str) -> Tuple[str, str]:
    """Calculate upper and lower limits for AS9102 Form 3 characteristic accountability."""
    try:
        nom_str = nominal.strip()
        if 'x' in nom_str.lower():
            nom_str = nom_str.lower().split('x')[-1]
        nom_clean = re.sub(r'[^\d\.]', '', nom_str)
        if not nom_clean:
            return ('', '')
        nom_val = float(nom_clean)

        up_clean = re.sub(r'[^\d\.\+\-]', '', upper_tol.strip())
        low_clean = re.sub(r'[^\d\.\+\-]', '', lower_tol.strip())

        if not up_clean and not low_clean:
            return ('', '')

        up_val = float(up_clean) if up_clean else 0.0
        low_val = float(low_clean) if low_clean else 0.0

        upper_limit = round(nom_val + up_val, 4)
        lower_limit = round(nom_val + low_val, 4)
        return (f"{upper_limit:g}", f"{lower_limit:g}")
    except Exception:
        return ('', '')


def _determine_designator(text: str) -> str:
    """Classify characteristic designator per AS9102 (Reference, Basic, Critical, Major, Standard)."""
    t = text.strip()
    if (t.startswith('(') and t.endswith(')') and 'FIT' not in t.upper()) or 'REF' in t.upper():
        return 'Reference'
    if (t.startswith('[') and t.endswith(']')) or 'BASIC' in t.upper():
        return 'Basic'
    if re.search(r'\b[HhGgKkNnPpFfEe]\d{1,2}\b', t) or re.search(r'\(\s*[a-zA-Z]\d+\s+FIT\s*\)', t) or 'CRITICAL' in t.upper() or 'KEY' in t.upper():
        return 'Critical'
    if '±0.0' in t or '+0.0' in t or '±.0' in t or '+.0' in t:
        return 'Major'
    return 'Standard'


def _suggest_inspection_tool(text: str, ann_type: str) -> str:
    """Recommend industrial inspection tool/method per characteristic type."""
    t = text.upper()
    if 'RA' in t or 'RZ' in t or ann_type == 'Surface Finish':
        return 'Surface Roughness Tester (Profilometer)'
    if 'RC' in t or re.search(r'\bM\d+', t) or 'UNC' in t or 'UNF' in t:
        return 'Thread Plug / Ring Gauge'
    if 'Ø' in text or 'DIA' in t:
        return 'Bore Gauge / Outside Micrometer'
    if re.search(r'\b(?:SR|R)\s*(?:\d|\.)', t):
        return 'Radius Gauge / Optical Comparator'
    if '°' in text or 'DEG' in t or '@' in text:
        return 'Bevel Protractor / Optical Comparator'
    if ann_type == 'GD&T' or any(c in text for c in '⌖⊥∥∠'):
        return 'CMM / Dial Indicator'
    if ann_type == 'Tolerance':
        return 'Digital Micrometer / Height Gauge'
    if ann_type == 'Note':
        return 'Visual Inspection'
    return 'Digital Vernier Caliper / Height Gauge'


# ═════════════════════════════════════════════════════════════════════════════
#  STRUCTURED FIELD PARSER  (Industrial FAI / AS9102 Compliant)
# ═════════════════════════════════════════════════════════════════════════════

def _parse_annotation_fields(text: str, ann_type: str) -> Dict[str, str]:
    """
    Extract nominal_value, tolerances, limits, tool suggestions, etc. from annotation text.
    Returns a dict whose keys match the Balloon model's fields.
    """
    fields: Dict[str, str] = {
        'nominal_value':   '',
        'units':           '',
        'tolerance_upper': '',
        'tolerance_lower': '',
        'upper_limit':     '',
        'lower_limit':     '',
        'char_designator': 'Standard',
        'inspection_tool': '',
        'surface_finish':  '',
        'process':         '',
        'datum_ref':       '',
        'tolerance_zone':  '',
        'quantity':        '',
        'material':        '',
        'description':     '',
        'remarks':         '',
    }
    # Normalise degree symbols before parsing
    t = _DEGREE_FIXUP.sub('°', text.strip())

    fields['char_designator'] = _determine_designator(t)
    fields['inspection_tool'] = _suggest_inspection_tool(t, ann_type)

    # 1. Quantity / Multiplier extraction (e.g. 4X Ø12, 2X R15.7, 4 HOLES)
    m_qty = re.search(r'\b(\d+)\s*[xX×]\s*(?!\d*\s*°)', t)
    if not m_qty:
        m_qty = re.search(r'\b(\d+)\s*-\s*[ØøR]', t)
    if not m_qty:
        m_qty = re.search(r'\b(\d+)\s*(?:HOLES?|PLACES?|NOS?\.?)\b', t, re.IGNORECASE)
    if m_qty:
        fields['quantity'] = m_qty.group(1)

    if ann_type == 'Surface Finish':
        fields['units'] = 'µm'
        m = re.search(r'(Ra|Rz|Rt|Rq)\s*(\d*\.?\d+)', t, re.IGNORECASE)
        if m:
            fields['surface_finish'] = f'{m.group(1).upper()} {m.group(2)}'
            fields['nominal_value']  = m.group(2)
        else:
            m2 = re.fullmatch(r'\s*(\d*\.?\d+)\s*/\s*(\d*\.?\d+)\s*', t)
            if m2:
                fields['surface_finish'] = f'{m2.group(1)}/{m2.group(2)}'
                fields['nominal_value']  = m2.group(1)
                fields['upper_limit']    = m2.group(1)
                fields['lower_limit']    = m2.group(2)
        return fields

    if ann_type == 'GD&T':
        fields['units'] = 'mm'
        m = re.search(r'(\d*\.\d+)\s+([A-Z](?:\s*-\s*[A-Z])*)', t)
        if m:
            fields['tolerance_zone'] = m.group(1)
            fields['datum_ref']      = m.group(2).replace(' ', '')
        return fields

    if ann_type == 'Tolerance':
        fields['units'] = '°' if '°' in t else 'mm'
        # Bilateral: +0.039 / -0.000
        m_bi = re.search(r'\+\s*(\d*\.\d+|\d+)\s*[/\\]\s*[-−]?\s*(\d*\.\d+|\d+)', t)
        if m_bi:
            fields['tolerance_upper'] = f'+{m_bi.group(1)}'
            fields['tolerance_lower'] = f'-{m_bi.group(2)}'
            fields['tolerance_zone']  = m_bi.group(1)
        # Symmetric ±
        m_sym = re.search(r'[±]\s*(\d*\.\d+|\d+)', t)
        if m_sym:
            fields['tolerance_zone']  = m_sym.group(1)
            fields['tolerance_upper'] = f'+{m_sym.group(1)}'
            fields['tolerance_lower'] = f'-{m_sym.group(1)}'
        # Leading decimal (0.150 or .150)
        if not m_bi and not m_sym:
            m_dec = re.search(r'^0?\.(\d+)', t)
            if m_dec:
                fields['tolerance_zone'] = t
        return fields

    if ann_type in ('Dimension', 'Linear', 'Diameter', 'Radius', 'Angle'):
        fields['units'] = '°' if ('°' in t or re.search(r'\b\d+\s*[xX×]\s*@\s*\d+', t)) else 'mm'

        # Pattern angle: 3X @ 120
        m_pat = re.search(r'(\d+)\s*[xX×]\s*@\s*(\d+(?:\.\d+)?)', t)
        if m_pat and not re.search(r'\d+\.\d+\s+\d+\.\d+', t):
            fields['quantity']      = m_pat.group(1)
            fields['nominal_value'] = m_pat.group(2)
            fields['units']         = '°'
            return fields

        # Chamfer: 1x45°, .06 1.5 x 45°, C1.5
        m_cha = re.search(r'(\d*\.?\d+)\s*[xX×]\s*(\d+(?:\.\d+)?)\s*°', t)
        if m_cha:
            fields['nominal_value'] = f'{m_cha.group(1)}x{m_cha.group(2)}°'
            fields['process']       = 'CHAMFER'
            fields['units']         = '°'
            return fields
        m_c = re.search(r'\b[Cc]\s*(\d*\.\d+|\d+)', t)
        if m_c:
            fields['nominal_value'] = f'C{m_c.group(1)}'
            fields['process']       = 'CHAMFER'
            return fields

        # Diameter: Ø48, ø50, Dia 50, Ø.422
        m_dia = re.search(r'(?:[Øø∅]|[Dd][Ii][Aa]\.?)\s*(\d*\.\d+|\d+)', t)
        if m_dia:
            fields['nominal_value'] = m_dia.group(1)

        # Radius: R13.2, R.13, R.02, SR10
        m_rad = re.search(r'(?:[Ss][Rr]|[Rr])\s*(\d*\.\d+|\d+)', t) if not m_dia else None
        if m_rad:
            fields['nominal_value'] = m_rad.group(1)

        # Metric Thread: M10x1.5, M10
        m_thr = None
        if not m_dia and not m_rad:
            m_thr = re.search(r'\b[Mm](\d+)(?:\s*[xX×]\s*(\d*\.?\d+))?', t)
            if m_thr:
                pitch = f'x{m_thr.group(2)}' if m_thr.group(2) else ''
                fields['nominal_value'] = f'M{m_thr.group(1)}{pitch}'
                fields['process']       = 'THREAD'

        # Pipe / Gas / Unified Thread: RC7, Rc 1/4, 1/2-13 UNC - 2B
        m_rc = re.search(r'\b(\d+/\d+-\d+\s*)?(RC|Rc|Rp|G|NPT|BSPT|UNC|UNF)(?:\s*[-–]\s*\d+[AB])?(?:\s+([\d/]+)(?!\.))?', t, re.IGNORECASE)
        if m_rc:
            fields['process'] = 'THREAD'
            if not m_dia and not m_rad and not m_thr and not re.search(r'(?:^|\s)\.\d+', t):
                prefix = m_rc.group(1) or ''
                suffix = f' {m_rc.group(3)}' if m_rc.group(3) else ''
                fields['nominal_value'] = f'{prefix}{m_rc.group(2).upper()}{suffix}'.strip()

        # Fit code with nominal: 39H8, 10 H12, 30 H11, or (p6 FIT)
        m_fit = re.search(r'(\d*\.?\d+)\s*([HhGgKkNnPpFfEe]\d{1,2})\b', t)
        if m_fit:
            if not fields['nominal_value']:
                fields['nominal_value'] = m_fit.group(1)
            fields['tolerance_zone'] = m_fit.group(2).upper()
            fields['char_designator'] = 'Critical'
        else:
            m_fit_note = re.search(r'\(\s*([a-zA-Z]\d+)\s+FIT\s*\)', t, re.IGNORECASE)
            if m_fit_note:
                fields['tolerance_zone'] = m_fit_note.group(1)
                fields['char_designator'] = 'Critical'

        # Limit dimensions: 12.5 / 12.8 or 39.039 - 39.000
        m_lim = re.search(r'(\d*\.\d+)\s*[/\\-]\s*(\d*\.\d+)', t)
        if m_lim:
            v1, v2 = float(m_lim.group(1)), float(m_lim.group(2))
            fields['upper_limit'] = f"{max(v1, v2):g}"
            fields['lower_limit'] = f"{min(v1, v2):g}"
            if not fields['nominal_value']:
                fields['nominal_value'] = f"{min(v1, v2):g}"

        # If we still have no nominal, extract first numeric value (incl. leading-dot decimals like .13, .422)
        if not fields['nominal_value']:
            m_num = re.search(r'(?<!\d)(?:\d*\.\d+|\b\d+\b)', t)
            if m_num:
                fields['nominal_value'] = m_num.group(0)

        # Bilateral tolerance on same line: (+0.039 / -0.000) or (+ 0.05 / 0.0)
        m_bi = re.search(
            r'\+\s*(\d*\.\d+)\s*(?:[/\\-]|$).*?[-−]?\s*(\d*\.\d+)'
            r'|\([-−]\s*(\d*\.\d+)\).*?\(\+\s*(\d*\.\d+)\)',
            t,
        )
        if m_bi:
            if m_bi.group(1):
                fields['tolerance_upper'] = f'+{m_bi.group(1)}'
                fields['tolerance_lower'] = f'-{m_bi.group(2)}'
            else:
                fields['tolerance_upper'] = f'+{m_bi.group(4)}'
                fields['tolerance_lower'] = f'-{m_bi.group(3)}'

        # Symmetric ± tolerance on same line: e.g. 50 ± 0.05
        m_sym = re.search(r'[±]\s*(\d*\.\d+|\d+)', t)
        if m_sym and not fields['tolerance_upper']:
            fields['tolerance_upper'] = f'+{m_sym.group(1)}'
            fields['tolerance_lower'] = f'-{m_sym.group(1)}'

        # Calculate Upper & Lower Limits for AS9102 Form 3
        if not fields['upper_limit'] and fields['nominal_value'] and (fields['tolerance_upper'] or fields['tolerance_lower']):
            up_lim, low_lim = _calculate_limits(
                fields['nominal_value'],
                fields['tolerance_upper'],
                fields['tolerance_lower'],
            )
            fields['upper_limit'] = up_lim
            fields['lower_limit'] = low_lim

        return fields

    if ann_type == 'Note':
        fields['description'] = t
        return fields

    return fields


# ═════════════════════════════════════════════════════════════════════════════
#  TEXT CLASSIFIER  (strict — P4 fix)
# ═════════════════════════════════════════════════════════════════════════════

def _classify_text_strict(
    text: str,
    require_engineering: bool = True,
) -> Optional[str]:
    """
    Classify text as an engineering annotation type.

    Args:
        text: raw annotation text string
        require_engineering: True for OCR fallback path (standalone integers
            too ambiguous without engineering prefix). False for native PDF
            path (numbers in the drawing zone are real dimensions).

    Returns:
        Annotation type string, or None if not an annotation.
    """
    t = text.strip()
    if not t:
        return None

    clean = re.sub(r'[\s\W]', '', t)
    if not clean:
        return None

    # Single letter → section/datum marker, not an annotation
    if re.fullmatch(r'[A-Za-z]', clean):
        return None

    # Single digit → border grid reference, not a dimension
    if re.fullmatch(r'\d', clean):
        return None

    # Numbered note bullet marker ("1.", "2.", "3.")
    if re.fullmatch(r'\d+\.', t):
        return None

    # Section/view/detail/scale labels: "VIEW C", "SECTION A-A", "DETAIL B", "SCALE 2 : 1"
    if _SECTION_VIEW.search(t):
        return None

    if _ENGLISH_WORDS.match(t):
        return None

    if _PUNCT_ONLY.match(t):
        return None

    if _TITLE_BLOCK_REJECT.search(t):
        return None

    # Surface finish (Ra/Rz or standard roughness pair like 16/8, 32/8)
    if _SURFACE_FINISH.search(t):
        return 'Surface Finish'
    m_sf = re.fullmatch(r'\s*(\d*\.?\d+)\s*/\s*(\d*\.?\d+)\s*', t)
    if m_sf and m_sf.group(1) in _ROUGHNESS_VALS and m_sf.group(2) in _ROUGHNESS_VALS:
        return 'Surface Finish'

    # GD&T (including .001 A feature control frame values)
    if _GDNT_SYMBOLS.search(t) or _GDNT_PATTERN.match(t):
        return 'GD&T'

    # Tolerance patterns
    if re.search(
        r'[±]'
        r'|\+\s*\d*[\.,]\d+.*[/\\]'
        r'|^\s*0?\.\d{2,}\s*$',
        t,
    ):
        return 'Tolerance'

    # Engineering dimension patterns (NOT arbitrary prose)
    if _DIM_PATTERNS.search(t):
        return 'Dimension'

    # Standalone integers: allowed in native PDF path (they're in drawing zone)
    # Rejected in OCR path (too ambiguous without engineering prefix)
    if re.fullmatch(r'\d+', clean):
        return None if require_engineering else 'Dimension'

    # Do NOT blindly label arbitrary non-dimensional drawing text/prose as 'Note'
    return None


def _correct_ocr_text(text: str) -> str:
    """Fix common OCR misreads on CAD drawings."""
    t = text.strip()
    if not t:
        return t
    # "O50" or "Q50" → "Ø50"  (P6 fix: was [1-7, 11, 12] — wrong char-class)
    t = re.sub(r'^[oOQ]\s*(\d+\.?\d*)$', r'Ø\1', t)
    # Lowercase ø/∅ → Ø
    t = re.sub(r'^[ø∅]\s*', 'Ø', t)
    # "+/-" variants → "±"
    t = re.sub(r'^(?:\+[-=]|\+/-|\+-)\s*(\d)', r'±\1', t)
    # Trailing letter "o" → degree symbol
    t = re.sub(r'(\d+)\s*o$', r'\1°', t)
    return t


# ═════════════════════════════════════════════════════════════════════════════
#  DEDUPLICATION
# ═════════════════════════════════════════════════════════════════════════════

def _deduplicate(
    annotations: List[Dict],
    radius: float = DEDUP_RADIUS,
) -> List[Dict]:
    kept: List[Dict] = []
    for ann in annotations:
        if not any(
            math.hypot(ann['x'] - k['x'], ann['y'] - k['y']) < radius
            for k in kept
        ):
            kept.append(ann)
    return kept


# ═════════════════════════════════════════════════════════════════════════════
#  PATH 1 — NATIVE PDF TEXT EXTRACTION  (P10 fix — PRIMARY PATH)
# ═════════════════════════════════════════════════════════════════════════════

_TB_ANCHOR_KEYWORDS = {
    'drawn', 'checked', 'approved', "apprv'd", 'apprvd', 'apvd', 'chkd',
    'ecn', 'modeled', 'customer', 'drawing', 'drg', 'title', 'sheet',
    'projection', 'revision', 'rev', 'material', 'fabricating', 'machining',
    'welding', 'reproduced', 'permission', 'concentricity', 'straightness',
    'squareness', 'parallelism', 'flatness', 'unless', 'init.',
}

_TABLE_HEADER_RE = re.compile(
    r'SPUR\s+GEAR\s+DATA|HELICAL\s+GEAR\s+DATA|GEAR\s+DATA|'
    r'EXTERNAL\s+SPLINE|INTERNAL\s+SPLINE|SPLINE\s+DATA|'
    r'BILL\s+OF\s+MATERIALS|PARTS\s+LIST|'
    r'TOLERANCE\s*[-–]\s*UNLESS|WELDING\s+PROCEDURE',
    re.IGNORECASE,
)


def _extract_span_metadata(page: Any) -> Tuple[List[Tuple[float, float, float, float, str]], List[Tuple[float, float, float, float]]]:
    """
    Return:
      - bboxes of AIGDT/AMGDT symbol font spans so 'P'/'n' can be mapped to 'Ø'
      - bboxes of pure-red (#FF0000) annotation pin '1' markers to ignore
    """
    symbol_boxes: List[Tuple[float, float, float, float, str]] = []
    pin_boxes: List[Tuple[float, float, float, float]] = []
    try:
        pdict = page.get_text('dict')
        for blk in pdict.get('blocks', []):
            if blk.get('type') != 0:
                continue
            for line in blk.get('lines', []):
                for span in line.get('spans', []):
                    font = str(span.get('font', '')).upper()
                    txt = str(span.get('text', '')).strip()
                    color = int(span.get('color', 0))
                    size = float(span.get('size', 12.0))
                    x0, y0, x1, y1 = span['bbox']
                    if ('GDT' in font or 'SYMBOL' in font) and txt in ('P', 'n'):
                        symbol_boxes.append((x0, y0, x1, y1, txt))
                    elif txt == '1' and color == 16711680 and size <= 10.5:
                        pin_boxes.append((x0, y0, x1, y1))
    except Exception:
        pass
    return symbol_boxes, pin_boxes


def _detect_excluded_zones(
    page: Any,
    raw_words: List,
    page_w: float,
    page_h: float,
) -> Tuple[Optional[Tuple[float, float, float, float]], List[Tuple[float, float, float, float]]]:
    """
    Dynamically detect:
      1. Title block / revision / general-tolerance / legal zone in lower page.
      2. Specification / data tables (e.g. Spur Gear Data, Spline Data, BOM).
    """
    line_groups: Dict[Tuple[int, int], List] = {}
    for w in raw_words:
        line_groups.setdefault((int(w[5]), int(w[6])), []).append(w)

    anchors = []
    for _k, lwords in line_groups.items():
        ltext = ' '.join(str(w[4]) for w in sorted(lwords, key=lambda x: x[0])).strip()
        if _SECTION_VIEW.search(ltext) or re.match(r'^\d+\.\s+[A-Za-z]', ltext):
            continue
        for w in lwords:
            txt = re.sub(r'[^\w\'.]', '', str(w[4])).lower()
            if txt in _TB_ANCHOR_KEYWORDS and w[1] > page_h * 0.65 and w[0] > page_w * 0.20:
                # 'rev' can appear in stray notes; only count it as a title-block anchor near the bottom
                if txt == 'rev' and w[1] < page_h * 0.85:
                    continue
                anchors.append(w)

    tb_box: Optional[Tuple[float, float, float, float]] = None
    br_anchors = [w for w in anchors if w[0] > page_w * 0.50 and w[1] > page_h * 0.70]
    if len(anchors) >= 3 or len(br_anchors) >= 2:
        use_anchors = anchors if len(anchors) >= 3 else br_anchors
        tb_box = (
            min(w[0] for w in use_anchors) - 18.0,
            min(w[1] for w in use_anchors) - 14.0,
            page_w,
            page_h,
        )

    table_boxes: List[Tuple[float, float, float, float]] = []
    try:
        for d in page.get_drawings():
            r = d['rect']
            # Genuine data tables sit within reasonable width (<45% page width) and have their header at the TOP
            if (page_w * 0.10 < r.width < page_w * 0.45
                    and page_h * 0.12 < r.height < page_h * 0.50):
                header_band_y1 = r.y0 + min(80.0, r.height * 0.25)
                top_words = [
                    str(w[4]) for w in raw_words
                    if r.x0 - 2 <= (w[0] + w[2]) / 2.0 <= r.x1 + 2
                    and r.y0 - 2 <= (w[1] + w[3]) / 2.0 <= header_band_y1
                ]
                if top_words and _TABLE_HEADER_RE.search(' '.join(top_words)):
                    table_boxes.append((r.x0 - 4.0, r.y0 - 4.0, r.x1 + 4.0, r.y1 + 4.0))
    except Exception:
        pass

    return tb_box, table_boxes


def _in_excluded_zone(
    bx0: float, by0: float, bx1: float, by1: float,
    x_min: float, x_max: float, y_min: float, y_max: float,
    tb_box: Optional[Tuple[float, float, float, float]],
    table_boxes: List[Tuple[float, float, float, float]],
    page_w: float, page_h: float,
) -> bool:
    cx = (bx0 + bx1) / 2.0
    cy = (by0 + by1) / 2.0
    if cx < x_min or cx > x_max or cy < y_min or cy > y_max:
        return True
    if tb_box and bx1 >= tb_box[0] and by1 >= tb_box[1]:
        return True
    if cx > page_w * 0.72 and cy > page_h * 0.80:
        return True
    for tx0, ty0, tx1, ty1 in table_boxes:
        if tx0 <= cx <= tx1 and ty0 <= cy <= ty1:
            return True
    return False


def _should_stack_segments(g: Dict[str, Any], b: Dict[str, Any]) -> bool:
    """Decide whether lower horizontal segment `b` is part of the same CAD callout as `g`."""
    g_txt = g['text'].strip()
    b_txt = b['text'].strip()
    g_last = g['last_seg']

    # Vertical gap check (allow overlap for tall multi-line tolerance parens)
    v_gap = b['y0'] - g['y1']
    max_v = max(5.0, 0.32 * min(g_last['h'], b['h']))
    if v_gap > max_v:
        return False

    # Horizontal alignment / overlap check
    h_tol = max(14.0, 0.8 * min(g_last['h'], b['h']))
    x_overlap = min(g['x1'], b['x1']) - max(g['x0'], b['x0'])
    if x_overlap < -h_tol:
        return False
    # Allow stacked tolerance rows right next to tall '(' when x_overlap >= -h_tol
    has_tol_parens = g_txt.count('(') > g_txt.count(')') or bool(re.search(r'^\s*[\+\-±(]', b_txt))
    if not has_tol_parens and abs(g['cx'] - b['cx']) > max(g['w'], b['w']) * 0.75 + 25.0:
        return False

    # Font size shouldn't jump wildly unless tall multi-line paren/tolerance
    if not has_tol_parens and max(g_last['h'], b['h']) / max(1.0, min(g_last['h'], b['h'])) > 1.7:
        return False

    # Never merge a fresh independent R/Ø/C/GD&T dimension below an existing dimension
    # unless upper line is just a multiplier like "3X @120" or "4X"
    # (Exception: when upper line is a tolerance row like "(- + 0.039" and lower is the fit "Ø 39 H8")
    if _GDNT_PATTERN.match(b_txt) or _GDNT_PATTERN.match(g_txt):
        return False
    is_g_multiplier = bool(re.fullmatch(r'\d+\s*[xX×]\s*(?:@\s*\d+°?)?', g_txt))
    is_g_tol_row = bool(re.search(r'\(\s*[-+]|^\s*[+-±]\s*\d*\.\d+', g_txt))
    is_b_fit = bool(re.search(r'\b\d+\s*[HhGgKkNnPpFfEe]\d{1,2}\b', b_txt))
    is_b_fresh_dim = bool(re.match(r'^(?:[Rr]\s*\d|[Rr]\.\d|[Øø∅]|[Cc]\s*\d|DETAIL\b|SECTION\b|VIEW\b)', b_txt))
    if is_b_fresh_dim and not is_g_multiplier and not (is_g_tol_row and is_b_fit):
        return False
    if is_g_tol_row and is_b_fit:
        return True

    # 1. Explicit continuation: unclosed paren, tolerance/fit/modifier/thread line
    if g_txt.count('(') > g_txt.count(')'):
        return True
    if re.search(r'^\s*(?:[\+\-±]?\s*\d*\.\d+\s*\)?|\(\s*[a-zA-Z]\d+\s+FIT\s*\)|B\.C\.D\.?|THRU|DEEP|TYP\.?|\d+/\d+-\d+\s*UN[CF])', b_txt, re.IGNORECASE):
        g_nums = [float(x) for x in re.findall(r'(?:\d*\.\d+)', g_txt)]
        b_nums = [float(x) for x in re.findall(r'(?:\d*\.\d+)', b_txt)]
        if len(g_nums) >= 2 and len(b_nums) >= 2 and not re.search(r'[+\-±()]', b_txt):
            v1, v2 = g_nums[0], b_nums[0]
            if max(v1, v2) > 0 and abs(v1 - v2) / max(v1, v2) > 0.15:
                return False
        return True

    # 2. Multiplier line above dimension ("3X @120" above "2.25 57.2")
    if is_g_multiplier:
        return True

    # 3. Stacked surface roughness integers at same left edge ("16" over "8", "32" over "8")
    if (g_txt in _ROUGHNESS_VALS and b_txt in _ROUGHNESS_VALS
            and abs(g['x0'] - b['x0']) < 8.0 and '.' not in g_txt and '.' not in b_txt):
        return True

    # 4. Two-line view/detail labels so they get rejected together ("DETAIL B" + "SCALE 2 : 1")
    if _SECTION_VIEW.search(g_txt) and _SECTION_VIEW.search(b_txt):
        return True

    return False


def _extract_stacked_limits(seg_texts: List[str]) -> Tuple[str, str]:
    """Extract stacked upper/lower limits from dual-unit or limit stack rows (e.g. 3.999 over 3.998)."""
    if len(seg_texts) < 2:
        return ('', '')
    row_nums = []
    for st in seg_texts:
        if re.search(r'[+\-±()]', st):
            continue
        m = re.match(r'^\s*(\d*\.\d+)\b', st)
        if m:
            row_nums.append((m.group(1), float(m.group(1))))
    if len(row_nums) >= 2:
        s1, v1 = row_nums[0]
        s2, v2 = row_nums[1]
        if max(v1, v2) > 0 and 0 < abs(v1 - v2) / max(v1, v2) <= 0.15:
            return (s1, s2) if v1 >= v2 else (s2, s1)
    return ('', '')


def detect_from_pdf_page(
    page: Any,
    dpi_scale: float = 300.0 / 72.0,
) -> List[Dict[str, Any]]:
    """
    Extract CAD annotations directly from a PyMuPDF page's embedded vector text.

    Groups words by true spatial proximity (never trusting MuPDF block_no across
    wide gaps), excludes border/title-block/data-table zones, and classifies
    strictly so non-dimensional labels and prose are not ballooned.
    """
    page_w: float = page.rect.width
    page_h: float = page.rect.height

    x_min = page_w * BORDER_FRAC_X
    x_max = page_w * (1.0 - BORDER_FRAC_X)
    y_min = page_h * BORDER_FRAC_Y
    y_max = page_h * (1.0 - BORDER_FRAC_Y)

    # words → (x0, y0, x1, y1, text, block_no, line_no, word_no)
    raw_words = page.get_text('words')
    if not raw_words:
        return []

    aigdt_syms, pin_boxes = _extract_span_metadata(page)
    tb_box, table_boxes = _detect_excluded_zones(page, raw_words, page_w, page_h)

    # Normalise words and filter out excluded zones early
    tokens: List[Dict[str, Any]] = []
    for w in raw_words:
        wx0, wy0, wx1, wy1 = float(w[0]), float(w[1]), float(w[2]), float(w[3])
        if _in_excluded_zone(wx0, wy0, wx1, wy1, x_min, x_max, y_min, y_max, tb_box, table_boxes, page_w, page_h):
            continue
        wtxt = str(w[4]).strip()
        if not wtxt:
            continue
        wcx, wcy = (wx0 + wx1) / 2.0, (wy0 + wy1) / 2.0
        # Skip pure-red annotation pin '1' markers
        if wtxt == '1' and any(px0 <= wcx <= px1 and py0 <= wcy <= py1 for px0, py0, px1, py1 in pin_boxes):
            continue
        # Map AIGDT/symbol 'P'/'n' diameter glyphs to 'Ø'
        if wtxt in ('P', 'n'):
            if any(sx0 <= wcx <= sx1 and sy0 <= wcy <= sy1 and stxt == wtxt for sx0, sy0, sx1, sy1, stxt in aigdt_syms):
                wtxt = 'Ø'
        wtxt = wtxt.replace('\x91', 'Ø')
        wtxt = _DEGREE_FIXUP.sub('°', wtxt)
        tokens.append({
            'x0': wx0, 'y0': wy0, 'x1': wx1, 'y1': wy1,
            'cx': wcx, 'cy': wcy,
            'h': max(1.0, wy1 - wy0),
            'text': wtxt,
        })

    if not tokens:
        return []

    # Step 1: Group tokens into horizontal line segments by spatial proximity
    tokens.sort(key=lambda t: (round(t['cy'] / 3.0), t['x0']))
    used = [False] * len(tokens)
    line_segs: List[Dict[str, Any]] = []
    _paren_re = re.compile(r'^[()\[\]{}\-+±/]+$')

    for i, tok in enumerate(tokens):
        if used[i]:
            continue
        used[i] = True
        seg_toks = [tok]
        sx0, sy0, sx1, sy1 = tok['x0'], tok['y0'], tok['x1'], tok['y1']
        sh = tok['h']

        # Extend right along the same visual line
        changed = True
        while changed:
            changed = False
            scy = (sy0 + sy1) / 2.0
            for j in range(len(tokens)):
                if used[j]:
                    continue
                cand = tokens[j]
                is_paren = bool(_paren_re.match(cand['text']) or _paren_re.match(seg_toks[-1]['text']))
                y_tol = max(6.0, 0.55 * max(sh, cand['h'])) if is_paren else max(4.0, 0.45 * min(sh, cand['h']))
                if abs(cand['cy'] - scy) > y_tol:
                    continue
                if not is_paren and max(sh, cand['h']) / max(1.0, min(sh, cand['h'])) > 1.65:
                    continue
                dx = cand['x0'] - sx1
                is_fresh_prefix = bool(re.match(r'^(?:[Rr]\s*\d|[Rr]\.\d|[Øø∅])', cand['text']))
                x_tol = max(9.0, 0.75 * min(sh, cand['h'])) if is_fresh_prefix else max(11.0, 1.5 * min(sh, cand['h']))
                if -0.5 * min(sh, cand['h']) <= dx <= x_tol:
                    seg_toks.append(cand)
                    used[j] = True
                    sx0 = min(sx0, cand['x0'])
                    sy0 = min(sy0, cand['y0'])
                    sx1 = max(sx1, cand['x1'])
                    sy1 = max(sy1, cand['y1'])
                    if not is_paren:
                        sh = (sh + cand['h']) / 2.0
                    changed = True

        seg_toks.sort(key=lambda t: t['x0'])
        seg_text = ' '.join(t['text'] for t in seg_toks).strip()
        line_segs.append({
            'x0': sx0, 'y0': sy0, 'x1': sx1, 'y1': sy1,
            'cx': (sx0 + sx1) / 2.0, 'cy': (sy0 + sy1) / 2.0,
            'w': sx1 - sx0, 'h': sy1 - sy0,
            'words': seg_toks,
            'text': seg_text,
        })

    # Step 2: Merge vertically stacked callout lines strictly
    line_segs.sort(key=lambda s: (s['y0'], s['x0']))
    groups: List[Dict[str, Any]] = []
    for seg in line_segs:
        merged = False
        for g in reversed(groups):
            if seg['y0'] - g['y1'] > 25.0:
                continue
            if _should_stack_segments(g, seg):
                g['segs'].append(seg)
                # Join roughness pairs with '/' ("16/8", "32/8")
                if (g['text'].strip() in _ROUGHNESS_VALS and seg['text'].strip() in _ROUGHNESS_VALS
                        and '.' not in g['text'] and '.' not in seg['text']):
                    g['text'] = f"{g['text'].strip()}/{seg['text'].strip()}"
                elif seg['x1'] <= g['x0'] + 5.0 and re.search(r'\b\d+\s*[HhGgKkNnPpFfEe]\d{1,2}\b', seg['text']):
                    g['text'] = f"{seg['text']} {g['text']}"
                else:
                    g['text'] = f"{g['text']} {seg['text']}"
                g['words'].extend(seg['words'])
                g['x0'] = min(g['x0'], seg['x0'])
                g['y0'] = min(g['y0'], seg['y0'])
                g['x1'] = max(g['x1'], seg['x1'])
                g['y1'] = max(g['y1'], seg['y1'])
                g['cx'] = (g['x0'] + g['x1']) / 2.0
                g['cy'] = (g['y0'] + g['y1']) / 2.0
                g['w'] = g['x1'] - g['x0']
                g['h'] = g['y1'] - g['y0']
                g['last_seg'] = seg
                merged = True
                break
        if not merged:
            groups.append({
                'x0': seg['x0'], 'y0': seg['y0'], 'x1': seg['x1'], 'y1': seg['y1'],
                'cx': seg['cx'], 'cy': seg['cy'], 'w': seg['w'], 'h': seg['h'],
                'segs': [seg],
                'words': list(seg['words']),
                'text': seg['text'],
                'last_seg': seg,
            })

    annotations: List[Dict] = []
    obstacle_bboxes: List[List[float]] = []
    for g in groups:
        g_bbox_img = [
            round(g['x0'] * dpi_scale, 1),
            round(g['y0'] * dpi_scale, 1),
            round(g['x1'] * dpi_scale, 1),
            round(g['y1'] * dpi_scale, 1),
        ]
        text = _CLEAN_PREFIX.sub('', g['text']).strip()
        if not text:
            continue
        if _TITLE_BLOCK_REJECT.search(text):
            obstacle_bboxes.append(g_bbox_img)
            continue

        ann_type = _classify_text_strict(text, require_engineering=False)
        if ann_type is None:
            obstacle_bboxes.append(g_bbox_img)
            continue

        cx_img = round(g['cx'] * dpi_scale, 1)
        cy_img = round(g['cy'] * dpi_scale, 1)
        bbox_img = g_bbox_img

        fields = _parse_annotation_fields(text, ann_type)

        # Extract stacked tolerance deviations (e.g. +0.039 / -0.000) or stacked limits (3.999 / 3.998)
        if len(g['segs']) >= 2:
            raw_words_fmt = [(w['x0'], w['y0'], w['x1'], w['y1'], w['text']) for w in g['words']]
            upper, lower = _extract_stacked_tolerances(raw_words_fmt)
            if upper:
                fields['tolerance_upper'] = upper
            if lower:
                fields['tolerance_lower'] = lower
            if fields['nominal_value'] and (fields['tolerance_upper'] or fields['tolerance_lower']) and not fields['upper_limit']:
                up_l, low_l = _calculate_limits(fields['nominal_value'], fields['tolerance_upper'], fields['tolerance_lower'])
                if up_l:
                    fields['upper_limit'] = up_l
                if low_l:
                    fields['lower_limit'] = low_l
            if not fields['upper_limit'] and not fields['tolerance_upper']:
                up_s, low_s = _extract_stacked_limits([s['text'] for s in g['segs']])
                if up_s and low_s:
                    fields['upper_limit'] = up_s
                    fields['lower_limit'] = low_s

        annotations.append({
            'text':      text,
            'type':      ann_type,
            'x':         cx_img,
            'y':         cy_img,
            'feature_x': cx_img,
            'feature_y': cy_img,
            'bbox':      bbox_img,
            **fields,
        })

    deduped = _deduplicate(annotations, radius=DEDUP_RADIUS * dpi_scale)
    if deduped and obstacle_bboxes:
        deduped[0]['_obstacles'] = obstacle_bboxes
    return deduped


def _has_tolerance_stack(words: List) -> bool:
    """Return True if words span >1 line AND any word looks like a tolerance value."""
    lines = {int(w[6]) for w in words}
    if len(lines) < 2:
        return False
    tol_re = re.compile(r'[\+\-−±]?\s*\d*\.\d+')
    return any(tol_re.search(w[4].strip()) for w in words)


def _extract_stacked_tolerances(words: List) -> Tuple[str, str]:
    """
    For a block with stacked tolerance lines, extract upper/lower tolerance values.

    Returns (upper, lower) strings e.g. ('+0.039', '-0.000').
    """
    y_rows: List[Tuple[float, List]] = []
    for w in sorted(words, key=lambda w: w[1]):
        wcy = (w[1] + w[3]) / 2.0
        placed = False
        for row in y_rows:
            if abs(wcy - row[0]) <= 4.0:
                row[1].append(w)
                placed = True
                break
        if not placed:
            y_rows.append((wcy, [w]))

    row_strs: List[Tuple[float, str]] = []
    for row_y, rwords in sorted(y_rows, key=lambda r: r[0]):
        rwords_s = sorted(rwords, key=lambda w: w[0])
        row_str  = ' '.join(w[4] for w in rwords_s).strip()
        row_strs.append((row_y, row_str))

    upper = ''
    lower = ''

    for row_y, row_str in row_strs:
        m_plus = re.search(r'\+\s*(\d*\.\d+)', row_str)
        if m_plus and not upper:
            upper = f'+{m_plus.group(1)}'
            continue
        m_plain = re.search(r'^\s*[-−]?\s*(\d*\.\d+)\s*$', row_str)
        if m_plain and upper and not lower:
            lower = f'-{m_plain.group(1)}'
            continue

    return (upper, lower)


# ═════════════════════════════════════════════════════════════════════════════
#  PATH 2 — FULL-PAGE OCR  (P1 + P9 fix — FALLBACK for scanned drawings)
# ═════════════════════════════════════════════════════════════════════════════

def _find_nearest_feature(
    tx: float, ty: float,
    lines: List[Tuple],
    contours: List,
) -> Tuple[float, float]:
    """Find nearest geometry point (line endpoint or contour centroid) to tx, ty."""
    best_dist = float('inf')
    best_pt: Tuple[float, float] = (tx, ty)

    for x1, y1, x2, y2 in lines:
        for px, py in [(x1, y1), (x2, y2)]:
            d = (px - tx) ** 2 + (py - ty) ** 2
            if d < best_dist:
                best_dist = d
                best_pt = (float(px), float(py))

    for cnt in contours:
        M = cv2.moments(cnt)
        if M['m00'] != 0:
            cx = float(M['m10'] / M['m00'])
            cy = float(M['m01'] / M['m00'])
            d = (cx - tx) ** 2 + (cy - ty) ** 2
            if d < best_dist:
                best_dist = d
                best_pt = (cx, cy)

    return best_pt


def _group_tokens(
    raw_tokens: List[Dict],
    y_delta: int = GROUP_Y_DELTA,
    x_gap:   int = GROUP_X_GAP,
) -> List[Dict]:
    """Group adjacent OCR tokens on the same line into single annotation tokens."""
    if not raw_tokens:
        return []

    tokens = sorted(raw_tokens, key=lambda t: (t['cy'], t['x']))
    used = [False] * len(tokens)
    groups: List[Dict] = []

    for i, tok in enumerate(tokens):
        if used[i]:
            continue
        group_text = tok['text']
        gx1 = tok['x']
        gy1 = tok['cy']
        gx2 = tok['x'] + tok['w']
        max_conf = tok['conf']
        best_feat = (tok['feat_x'], tok['feat_y'])

        for j in range(i + 1, len(tokens)):
            if used[j]:
                continue
            other = tokens[j]
            if abs(other['cy'] - gy1) > y_delta:
                break  # sorted by cy — no point continuing
            dx_gap = other['x'] - gx2
            if 0 <= dx_gap <= x_gap:
                group_text += ' ' + other['text']
                gx2 = other['x'] + other['w']
                if other['conf'] > max_conf:
                    max_conf = other['conf']
                    best_feat = (other['feat_x'], other['feat_y'])
                used[j] = True

        groups.append({
            'text':   group_text.strip(),
            'x':      float((gx1 + gx2) / 2.0),
            'w':      float(gx2 - gx1),
            'cy':     float(gy1),
            'feat_x': float(best_feat[0]),
            'feat_y': float(best_feat[1]),
        })

    return groups


def _ocr_full_page(
    gray: np.ndarray,
    lines: List[Tuple],
    contours: List,
    x_min: int, x_max: int,
    y_min: int, y_max: int,
    near_line_dist: int,
) -> List[Dict]:
    """
    Run a SINGLE full-page Tesseract call (psm 11) and return filtered tokens.

    P9 fix: replaces the v1 per-contour pytesseract loop (500+ OS processes).
    """
    scale = 1.5
    upscaled = cv2.resize(
        gray, None, fx=scale, fy=scale, interpolation=cv2.INTER_CUBIC)
    kernel = np.array([[0, -1, 0], [-1, 5, -1], [0, -1, 0]])
    sharpened = cv2.filter2D(upscaled, -1, kernel)
    thresh = cv2.adaptiveThreshold(
        sharpened, 255,
        cv2.ADAPTIVE_THRESH_GAUSSIAN_C,
        cv2.THRESH_BINARY, 31, 5,
    )

    # One Tesseract call for the entire page (psm 11 = sparse text)
    ocr = pytesseract.image_to_data(
        thresh,
        config='--psm 11 --oem 3',
        output_type=pytesseract.Output.DICT,
    )

    tokens: List[Dict] = []
    n = len(ocr['text'])

    for i in range(n):
        text = (ocr['text'][i] or '').strip()
        conf = float(ocr['conf'][i])

        if not text or conf < 0:
            continue

        # Convert upscaled coordinates back to original image space
        ox = int(ocr['left'][i] / scale)
        oy = int(ocr['top'][i] / scale)
        ow = int(ocr['width'][i] / scale)
        oh = int(ocr['height'][i] / scale)
        cx = float(ox + ow / 2.0)
        cy = float(oy + oh / 2.0)

        # Spatial exclusion
        if cx < x_min or cx > x_max:
            continue
        if cy < y_min or cy > y_max:
            continue

        # Hard confidence floor (P7 fix: was 15, now 40)
        if conf < MIN_NEAR_LINE_CONF:
            continue

        is_eng = bool(re.search(r'[Øøø∅RrMmHh°±\d\.\+\-/]', text))

        # Medium-confidence tokens: only if engineering text near a dim line
        if conf < MIN_OCR_CONF:
            if not is_eng:
                continue
            near = False
            for lx1, ly1, lx2, ly2 in lines:
                dx = lx2 - lx1
                dy = ly2 - ly1
                if dx == 0 and dy == 0:
                    d = math.hypot(cx - lx1, cy - ly1)
                else:
                    t_val = max(0.0, min(1.0,
                        ((cx - lx1) * dx + (cy - ly1) * dy) / (dx * dx + dy * dy)))
                    d = math.hypot(
                        cx - (lx1 + t_val * dx),
                        cy - (ly1 + t_val * dy),
                    )
                if d < near_line_dist:
                    near = True
                    break
            if not near:
                continue

        feat_x, feat_y = _find_nearest_feature(cx, cy, lines, contours)

        tokens.append({
            'text':   text,
            'x':      ox,
            'w':      ow,
            'cy':     cy,
            'conf':   conf,
            'feat_x': float(feat_x),
            'feat_y': float(feat_y),
        })

    return tokens


# ─── Public OCR entry point ───────────────────────────────────────────────────

def detect_annotations(image: np.ndarray) -> List[Dict[str, Any]]:
    """
    Detect CAD annotation text from a BGR page image (OCR fallback path).
    Always returns a list — never None.
    """
    if image is None or image.size == 0:
        return []
    try:
        return _detect_ocr_impl(image)
    except Exception as exc:
        import logging
        logging.getLogger(__name__).error(
            'detect_annotations failed: %s', exc, exc_info=True)
        return []


def _detect_ocr_impl(image: np.ndarray) -> List[Dict[str, Any]]:
    """Core OCR detection logic."""
    gray = cv2.cvtColor(image, cv2.COLOR_BGR2GRAY)
    img_h, img_w = gray.shape

    scale_ratio = img_h / 1200.0
    group_y_delta  = int(max(6,  GROUP_Y_DELTA  * scale_ratio))
    group_x_gap    = int(max(15, GROUP_X_GAP    * scale_ratio))
    dedup_radius   = int(max(15, DEDUP_RADIUS   * scale_ratio))
    near_line_dist = int(max(30, NEAR_LINE_DIST * scale_ratio))

    # Exclusion zones (P5 fix: TITLE_BLOCK_FRAC = 0.78 for all orientations)
    y_min = int(img_h * BORDER_FRAC_Y)
    y_max = int(img_h * TITLE_BLOCK_FRAC)
    x_min = int(img_w * BORDER_FRAC_X)
    x_max = int(img_w * (1.0 - BORDER_FRAC_X))

    # Structural features
    edges = cv2.Canny(gray, 50, 150, apertureSize=3)
    raw_lines = cv2.HoughLinesP(
        edges, rho=1, theta=np.pi / 180,
        threshold=60, minLineLength=40, maxLineGap=10,
    )
    lines: List[Tuple] = []
    if raw_lines is not None:
        for ln in raw_lines:
            lines.append(tuple(int(v) for v in ln[0]))

    _, thresh_full = cv2.threshold(
        gray, 0, 255, cv2.THRESH_BINARY_INV + cv2.THRESH_OTSU)
    cnts, _ = cv2.findContours(
        thresh_full, cv2.RETR_LIST, cv2.CHAIN_APPROX_SIMPLE)  # P1 fix: RETR_LIST
    contours = [
        c for c in cnts
        if 200 < cv2.contourArea(c) < img_w * img_h * 0.04
    ]

    # Single full-page OCR call (P9 fix: replaces per-contour loop)
    raw_tokens = _ocr_full_page(
        gray, lines, contours,
        x_min, x_max, y_min, y_max,
        near_line_dist,
    )

    # Group adjacent tokens on the same line
    grouped = _group_tokens(raw_tokens, y_delta=group_y_delta, x_gap=group_x_gap)

    # Classify, clean, parse structured fields
    classified: List[Dict] = []
    for g in grouped:
        clean_text = _CLEAN_PREFIX.sub('', g['text']).strip()
        clean_text = _correct_ocr_text(clean_text)
        if not clean_text:
            continue
        if _TITLE_BLOCK_REJECT.search(clean_text):
            continue
        # OCR path: require engineering patterns (require_engineering=True)
        ann_type = _classify_text_strict(clean_text, require_engineering=True)
        if ann_type is None:
            continue
        fields = _parse_annotation_fields(clean_text, ann_type)
        tx = round(float(g['x']), 1)
        ty = round(float(g['cy']), 1)
        half_w = max(20.0, float(g.get('w', 40.0)) / 2.0)
        half_h = max(12.0, 14.0 * scale_ratio)
        classified.append({
            'text':      clean_text,
            'type':      ann_type,
            'x':         tx,
            'y':         ty,
            'feature_x': tx,
            'feature_y': ty,
            'bbox':      [round(tx - half_w, 1), round(ty - half_h, 1), round(tx + half_w, 1), round(ty + half_h, 1)],
            **fields,
        })

    return _deduplicate(classified, radius=dedup_radius)
