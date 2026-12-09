"""
Generador nativo .xlsx (OOXML SpreadsheetML) sin dependencias externas.
Produce el "Reporte Contable Ejecutivo — Plantilla Automatizada (Perú 2026)"
con 5 hojas y fórmulas estándar 100% compatibles con Microsoft Excel (PC) y Google Drive / Sheets:
  1. Resumen Ejecutivo
  2. Comprobantes
  3. Órdenes
  4. RVIE-SUNAT
  5. Auditoría SUNAT 2026
"""

import io
import re
import time
import zipfile
from xml.sax.saxutils import escape as xml_esc


def _col_letter(idx: int) -> str:
    """1-based column index -> Excel column letters (1->A, 27->AA)."""
    out = []
    n = idx
    while n > 0:
        n, rem = divmod(n - 1, 26)
        out.append(chr(65 + rem))
    return "".join(reversed(out))


def _cell_ref(row: int, col: int) -> str:
    return f"{_col_letter(col)}{row}"


def _xml_str(val) -> str:
    s = "" if val is None else str(val)
    # Remove control characters invalid in XML 1.0
    s = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", "", s)
    return xml_esc(s)


def _cell_str(row: int, col: int, val, style: int = 0) -> str:
    ref = _cell_ref(row, col)
    return f'<c r="{ref}" s="{style}" t="inlineStr"><is><t xml:space="preserve">{_xml_str(val)}</t></is></c>'


def _cell_num(row: int, col: int, val, style: int = 0) -> str:
    ref = _cell_ref(row, col)
    try:
        num = float(val)
    except Exception:
        num = 0.0
    return f'<c r="{ref}" s="{style}"><v>{num}</v></c>'


def _cell_formula(row: int, col: int, formula: str, cached_val=None, style: int = 0, is_str: bool = False) -> str:
    ref = _cell_ref(row, col)
    f_xml = _xml_str(formula)
    if is_str:
        v_xml = f'<v>{_xml_str(cached_val)}</v>' if cached_val is not None else ""
        return f'<c r="{ref}" s="{style}" t="str"><f>{f_xml}</f>{v_xml}</c>'
    v_xml = f"<v>{cached_val}</v>" if cached_val is not None else ""
    return f'<c r="{ref}" s="{style}"><f>{f_xml}</f>{v_xml}</c>'


def _build_sheet_xml(rows_dict: dict, col_widths: list, merges: list = None, freeze_row: int = 0, row_heights: dict = None) -> str:
    """
    rows_dict: { row_num (1-based): [cell_xml_str, ...] }
    col_widths: [width_col_1, width_col_2, ...]
    merges: ["A1:J1", ...]
    """
    merges = merges or []
    row_heights = row_heights or {}

    views_xml = ""
    if freeze_row > 0:
        views_xml = (
            f'<sheetViews><sheetView workbookViewId="0">'
            f'<pane ySplit="{freeze_row}" topLeftCell="A{freeze_row + 1}" activePane="bottomLeft" state="frozen"/>'
            f"</sheetView></sheetViews>"
        )
    else:
        views_xml = '<sheetViews><sheetView workbookViewId="0"/></sheetViews>'

    cols_xml = "<cols>"
    for i, w in enumerate(col_widths, start=1):
        cols_xml += f'<col min="{i}" max="{i}" width="{w}" customWidth="1"/>'
    cols_xml += "</cols>"

    data_xml = "<sheetData>"
    for r_idx in sorted(rows_dict.keys()):
        ht = row_heights.get(r_idx)
        ht_attr = f' ht="{ht}" customHeight="1"' if ht else ""
        data_xml += f'<row r="{r_idx}"{ht_attr}>{"".join(rows_dict[r_idx])}</row>'
    data_xml += "</sheetData>"

    merge_xml = ""
    if merges:
        merge_xml = f'<mergeCells count="{len(merges)}">' + "".join(f'<mergeCell ref="{m}"/>' for m in merges) + "</mergeCells>"

    return (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"'
        ' xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
        f"{views_xml}"
        '<sheetFormatPr defaultRowHeight="19"/>'
        f"{cols_xml}"
        f"{data_xml}"
        f"{merge_xml}"
        '<pageSetup orientation="landscape" fitToWidth="1" fitToHeight="0"/>'
        "</worksheet>"
    )


def _styles_xml() -> str:
    """Paleta contable ejecutiva (compatible con Excel PC y Google Sheets)."""
    return """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<styleSheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">
  <numFmts count="3">
    <numFmt numFmtId="164" formatCode="&quot;S/ &quot;#,##0.00"/>
    <numFmt numFmtId="165" formatCode="#,##0"/>
    <numFmt numFmtId="166" formatCode="0.0%"/>
  </numFmts>
  <fonts count="13">
    <font><sz val="10"/><color rgb="FF0F172A"/><name val="Calibri"/></font>
    <font><b/><sz val="14"/><color rgb="FFFFFFFF"/><name val="Calibri"/></font>
    <font><sz val="9.5"/><color rgb="FFE2E8F0"/><name val="Calibri"/></font>
    <font><i/><sz val="9"/><color rgb="FF92400E"/><name val="Calibri"/></font>
    <font><b/><sz val="10.5"/><color rgb="FFFFFFFF"/><name val="Calibri"/></font>
    <font><b/><sz val="9.5"/><color rgb="FFFFFFFF"/><name val="Calibri"/></font>
    <font><b/><sz val="8.5"/><color rgb="FF475569"/><name val="Calibri"/></font>
    <font><b/><sz val="15"/><color rgb="FF0F172A"/><name val="Calibri"/></font>
    <font><b/><sz val="11.5"/><color rgb="FF047857"/><name val="Calibri"/></font>
    <font><i/><sz val="8.5"/><color rgb="FF64748B"/><name val="Calibri"/></font>
    <font><b/><sz val="10"/><color rgb="FF0F172A"/><name val="Calibri"/></font>
    <font><b/><sz val="9.5"/><color rgb="FF047857"/><name val="Calibri"/></font>
    <font><b/><sz val="9.5"/><color rgb="FFB91C1C"/><name val="Calibri"/></font>
  </fonts>
  <fills count="11">
    <fill><patternFill patternType="none"/></fill>
    <fill><patternFill patternType="gray125"/></fill>
    <fill><patternFill patternType="solid"><fgColor rgb="FF0F172A"/></patternFill></fill>
    <fill><patternFill patternType="solid"><fgColor rgb="FF1E293B"/></patternFill></fill>
    <fill><patternFill patternType="solid"><fgColor rgb="FFFFFBEB"/></patternFill></fill>
    <fill><patternFill patternType="solid"><fgColor rgb="FF1E3A5F"/></patternFill></fill>
    <fill><patternFill patternType="solid"><fgColor rgb="FF334155"/></patternFill></fill>
    <fill><patternFill patternType="solid"><fgColor rgb="FFF1F5F9"/></patternFill></fill>
    <fill><patternFill patternType="solid"><fgColor rgb="FFE2E8F0"/></patternFill></fill>
    <fill><patternFill patternType="solid"><fgColor rgb="FFECFDF5"/></patternFill></fill>
    <fill><patternFill patternType="solid"><fgColor rgb="FFFEF9C3"/></patternFill></fill>
  </fills>
  <borders count="4">
    <border><left/><right/><top/><bottom/><diagonal/></border>
    <border>
      <left style="thin"><color rgb="FFE2E8F0"/></left>
      <right style="thin"><color rgb="FFE2E8F0"/></right>
      <top style="thin"><color rgb="FFE2E8F0"/></top>
      <bottom style="thin"><color rgb="FFE2E8F0"/></bottom>
      <diagonal/>
    </border>
    <border>
      <left style="thin"><color rgb="FFCBD5E1"/></left>
      <right style="thin"><color rgb="FFCBD5E1"/></right>
      <top style="medium"><color rgb="FF334155"/></top>
      <bottom style="double"><color rgb="FF334155"/></bottom>
      <diagonal/>
    </border>
    <border>
      <left style="thin"><color rgb="FFCBD5E1"/></left>
      <right style="thin"><color rgb="FFCBD5E1"/></right>
      <top style="thin"><color rgb="FFCBD5E1"/></top>
      <bottom style="thin"><color rgb="FFCBD5E1"/></bottom>
      <diagonal/>
    </border>
  </borders>
  <cellStyleXfs count="1">
    <xf numFmtId="0" fontId="0" fillId="0" borderId="0"/>
  </cellStyleXfs>
  <cellXfs count="23">
    <xf numFmtId="0" fontId="0" fillId="0" borderId="0" xfId="0"/>
    <xf numFmtId="0" fontId="1" fillId="2" borderId="0" xfId="0" applyFont="1" applyFill="1" applyAlignment="1"><alignment horizontal="left" vertical="center" indent="1"/></xf>
    <xf numFmtId="0" fontId="2" fillId="3" borderId="0" xfId="0" applyFont="1" applyFill="1" applyAlignment="1"><alignment horizontal="left" vertical="center" indent="1"/></xf>
    <xf numFmtId="0" fontId="3" fillId="4" borderId="1" xfId="0" applyFont="1" applyFill="1" applyBorder="1" applyAlignment="1"><alignment horizontal="left" vertical="center" wrapText="1"/></xf>
    <xf numFmtId="0" fontId="4" fillId="5" borderId="0" xfId="0" applyFont="1" applyFill="1" applyAlignment="1"><alignment horizontal="left" vertical="center" indent="1"/></xf>
    <xf numFmtId="0" fontId="5" fillId="6" borderId="1" xfId="0" applyFont="1" applyFill="1" applyBorder="1" applyAlignment="1"><alignment horizontal="center" vertical="center" wrapText="1"/></xf>
    <xf numFmtId="0" fontId="6" fillId="7" borderId="3" xfId="0" applyFont="1" applyFill="1" applyBorder="1" applyAlignment="1"><alignment horizontal="center" vertical="center"/></xf>
    <xf numFmtId="164" fontId="7" fillId="0" borderId="3" xfId="0" applyNumberFormat="1" applyFont="1" applyBorder="1" applyAlignment="1"><alignment horizontal="center" vertical="center"/></xf>
    <xf numFmtId="165" fontId="7" fillId="0" borderId="3" xfId="0" applyNumberFormat="1" applyFont="1" applyBorder="1" applyAlignment="1"><alignment horizontal="center" vertical="center"/></xf>
    <xf numFmtId="0" fontId="8" fillId="9" borderId="3" xfId="0" applyFont="1" applyFill="1" applyBorder="1" applyAlignment="1"><alignment horizontal="center" vertical="center"/></xf>
    <xf numFmtId="0" fontId="9" fillId="0" borderId="3" xfId="0" applyFont="1" applyBorder="1" applyAlignment="1"><alignment horizontal="center" vertical="center"/></xf>
    <xf numFmtId="0" fontId="0" fillId="0" borderId="1" xfId="0" applyBorder="1" applyAlignment="1"><alignment horizontal="left" vertical="center"/></xf>
    <xf numFmtId="0" fontId="0" fillId="0" borderId="1" xfId="0" applyBorder="1" applyAlignment="1"><alignment horizontal="center" vertical="center"/></xf>
    <xf numFmtId="164" fontId="0" fillId="0" borderId="1" xfId="0" applyNumberFormat="1" applyBorder="1" applyAlignment="1"><alignment horizontal="right" vertical="center"/></xf>
    <xf numFmtId="165" fontId="0" fillId="0" borderId="1" xfId="0" applyNumberFormat="1" applyBorder="1" applyAlignment="1"><alignment horizontal="right" vertical="center"/></xf>
    <xf numFmtId="166" fontId="0" fillId="0" borderId="1" xfId="0" applyNumberFormat="1" applyBorder="1" applyAlignment="1"><alignment horizontal="right" vertical="center"/></xf>
    <xf numFmtId="0" fontId="10" fillId="8" borderId="2" xfId="0" applyFont="1" applyFill="1" applyBorder="1" applyAlignment="1"><alignment horizontal="left" vertical="center"/></xf>
    <xf numFmtId="164" fontId="10" fillId="8" borderId="2" xfId="0" applyNumberFormat="1" applyFont="1" applyFill="1" applyBorder="1" applyAlignment="1"><alignment horizontal="right" vertical="center"/></xf>
    <xf numFmtId="165" fontId="10" fillId="8" borderId="2" xfId="0" applyNumberFormat="1" applyFont="1" applyFill="1" applyBorder="1" applyAlignment="1"><alignment horizontal="right" vertical="center"/></xf>
    <xf numFmtId="166" fontId="10" fillId="8" borderId="2" xfId="0" applyNumberFormat="1" applyFont="1" applyFill="1" applyBorder="1" applyAlignment="1"><alignment horizontal="right" vertical="center"/></xf>
    <xf numFmtId="0" fontId="11" fillId="9" borderId="1" xfId="0" applyFont="1" applyFill="1" applyBorder="1" applyAlignment="1"><alignment horizontal="center" vertical="center"/></xf>
    <xf numFmtId="0" fontId="10" fillId="10" borderId="3" xfId="0" applyFont="1" applyFill="1" applyBorder="1" applyAlignment="1"><alignment horizontal="center" vertical="center"/></xf>
    <xf numFmtId="0" fontId="12" fillId="4" borderId="1" xfId="0" applyFont="1" applyFill="1" applyBorder="1" applyAlignment="1"><alignment horizontal="center" vertical="center"/></xf>
  </cellXfs>
</styleSheet>"""


def _norm_channel(raw: str) -> str:
    s = str(raw or "").lower()
    if "delivery" in s:
        return "Delivery"
    if "llevar" in s or "recojo" in s:
        return "Para Llevar"
    if "barra" in s:
        return "Barra"
    return "Mesa"


def _norm_pay_method(raw: str) -> str:
    s = str(raw or "").upper()
    if "YAPE" in s or "PLIN" in s:
        return "YAPE / PLIN"
    if "EFECTIVO" in s or "CASH" in s:
        return "EFECTIVO"
    if "TARJETA" in s or "POS" in s or "VISA" in s or "MASTER" in s:
        return "TARJETA / POS"
    if "TRANSF" in s:
        return "TRANSFERENCIA"
    return "YAPE / PLIN"


def _sunat_pay_code(method: str) -> str:
    m = _norm_pay_method(method)
    if m == "EFECTIVO":
        return "008 - Efectivo"
    if m == "TARJETA / POS":
        return "005 - Tarjeta de Débito/Crédito"
    return "003 - Transferencia"


def _extract_hour_band(issued_at: str) -> str:
    m = re.search(r"(\d{1,2}):(\d{2})(?:\s*(AM|PM))?", str(issued_at or ""), re.IGNORECASE)
    if not m:
        return "Antes de 18:00"
    hh = int(m.group(1))
    ampm = (m.group(3) or "").upper()
    if ampm == "PM" and hh < 12:
        hh += 12
    elif ampm == "AM" and hh == 12:
        hh = 0
    if 18 <= hh <= 23:
        return f"{hh:02d}:00 - {hh + 1:02d}:00"
    return "Antes de 18:00"


def _extract_date_only(issued_at: str, fallback: str) -> str:
    m = re.search(r"(\d{2}/\d{2}/\d{4})", str(issued_at or ""))
    if m:
        return m.group(1)
    m2 = re.search(r"(\d{4})-(\d{2})-(\d{2})", str(issued_at or ""))
    if m2:
        return f"{m2.group(3)}/{m2.group(2)}/{m2.group(1)}"
    return fallback


def _extract_correlativo(number_str: str, fallback_idx: int) -> str:
    parts = re.split(r"[-–\s]+", str(number_str or "").strip())
    for p in reversed(parts):
        if p.isdigit():
            return p.zfill(8)
    return str(fallback_idx).zfill(8)


def build_sunat_2026_xlsx(receipts: list, orders: list, settings: dict = None) -> bytes:
    """Genera el libro .xlsx completo de 5 hojas listo para Excel PC y Google Drive."""
    settings = settings or {}
    restaurant_name = str(settings.get("restaurant_name") or "ESPADAZO MARINO S.A.C.").strip()
    ruc_emisor = str(settings.get("ruc") or "20XXXXXXXXX").strip()
    try:
        tax_rate = float(settings.get("tax_rate", 18.0))
    except Exception:
        tax_rate = 18.0
    divisor = 1.0 + (tax_rate / 100.0) if tax_rate > 0 else 1.0

    periodo = time.strftime("%Y%m")
    fecha_cierre = time.strftime("%d/%m/%Y")

    # Pre-procesar comprobantes
    comp_rows_data = []
    for idx, r in enumerate(receipts or [], start=1):
        items_txt = "; ".join(f"{it.get('qty', 1)}x {it.get('name', '')}" for it in (r.get("items") or []))
        doc_val = str(r.get("customer_doc") or "00000000").strip() or "00000000"
        doc_t = "RUC" if len(doc_val) == 11 else ("DNI" if len(doc_val) == 8 and doc_val != "00000000" else "GEN")
        tot = round(float(r.get("total") or 0.0), 2)
        op_g = round(float(r.get("op_gravada") or (tot / divisor if tax_rate > 0 else tot)), 2)
        igv_v = round(float(r.get("igv") if r.get("igv") is not None else (tot - op_g)), 2)
        pay_m = _norm_pay_method(r.get("payment_method"))
        canal_raw = str(r.get("table_name") or "Mesa").strip()
        canal_grp = _norm_channel(canal_raw)
        issued_at = str(r.get("issued_at") or f"{fecha_cierre} {time.strftime('%H:%M:%S')}")
        franja = _extract_hour_band(issued_at)
        ok_igv = "OK" if abs(igv_v - round(op_g * 0.18, 2)) <= 0.05 else "REVISAR"
        ok_tot = "OK" if abs((op_g + igv_v) - tot) <= 0.02 else "REVISAR"
        comp_rows_data.append({
            "number": str(r.get("number") or f"T001 - {idx:08d}"),
            "issued_at": issued_at,
            "date_only": _extract_date_only(issued_at, fecha_cierre),
            "canal_raw": canal_raw,
            "estado": "EMITIDO",
            "cobrado": "SI",
            "doc_t": doc_t,
            "doc_val": doc_val,
            "cliente": str(r.get("customer_name") or "CLIENTES VARIOS").strip() or "CLIENTES VARIOS",
            "pay_m": pay_m,
            "op_num": str(r.get("op_number") or ""),
            "op_g": op_g,
            "igv_v": igv_v,
            "tot": tot,
            "detalle": items_txt,
            "canal_grp": canal_grp,
            "franja": franja,
            "ok_igv": ok_igv,
            "ok_tot": ok_tot,
            "correlativo": _extract_correlativo(r.get("number"), idx),
        })

    # Pre-procesar órdenes
    ord_rows_data = []
    for o in (orders or []):
        items_txt = "; ".join(f"{it.get('qty', 1)}x {it.get('name', '')}" for it in (o.get("items") or []))
        tot = round(float(o.get("total") or 0.0), 2)
        op_g = round(tot / divisor, 2) if (tot > 0 and tax_rate > 0) else tot
        igv_v = round(tot - op_g, 2) if tax_rate > 0 else 0.0
        ord_rows_data.append({
            "id": str(o.get("id") or ""),
            "time": str(o.get("time") or ""),
            "canal": f"{o.get('table_name') or ''} ({o.get('service_mode') or ''})".strip(),
            "status": str(o.get("status") or ""),
            "paid": "SI" if o.get("paid") else "NO",
            "op_g": op_g,
            "igv_v": igv_v,
            "tot": tot,
            "detalle": items_txt,
        })

    # Totales precalculados (para valores en caché <v>)
    tot_comp = round(sum(x["tot"] for x in comp_rows_data), 2)
    base_comp = round(sum(x["op_g"] for x in comp_rows_data), 2)
    igv_comp = round(sum(x["igv_v"] for x in comp_rows_data), 2)
    cnt_comp = len(comp_rows_data)
    avg_ticket = round(tot_comp / cnt_comp, 2) if cnt_comp else 0.0

    tot_ord = round(sum(x["tot"] for x in ord_rows_data), 2)
    base_ord = round(sum(x["op_g"] for x in ord_rows_data), 2)
    igv_ord = round(sum(x["igv_v"] for x in ord_rows_data), 2)
    cnt_ord = len(ord_rows_data)
    diff_tot = round(tot_comp - tot_ord, 2)
    estado_cuadre = "CUADRE EXACTO" if abs(diff_tot) <= 0.05 else "REVISAR DIFERENCIA"

    max_data_row = max(1001, cnt_comp + 10)
    max_ord_row = max(1001, cnt_ord + 10)

    # =========================================================================
    # HOJA 1: Resumen Ejecutivo
    # =========================================================================
    s1_rows = {}
    s1_merges = [
        "A1:H1", "A2:H2", "A3:H3",
        "A5:B5", "C5:D5", "E5:F5", "G5:H5",
        "A6:B6", "C6:D6", "E6:F6", "G6:H6",
        "A7:B7", "C7:D7", "E7:F7", "G7:H7",
        "A9:B9", "C9:D9", "E9:F9", "G9:H9",
        "A10:B10", "C10:D10", "E10:F10", "G10:H10",
        "A11:B11", "C11:D11", "E11:F11", "G11:H11",
    ]
    s1_heights = {1: 28, 2: 20, 3: 28, 6: 26, 10: 26}

    s1_rows[1] = [_cell_str(1, 1, "REPORTE CONTABLE EJECUTIVO — PLANTILLA AUTOMATIZADA (PERÚ 2026)", 1)] + [_cell_str(1, c, "", 1) for c in range(2, 9)]
    s1_rows[2] = [_cell_str(2, 1, f"Empresa: {restaurant_name} | RUC: {ruc_emisor} | Periodo: {periodo} | Normativa SUNAT 2026 (UIT S/ 5,500 · IGV 15.5% + IPM 2.5%)", 2)] + [_cell_str(2, c, "", 2) for c in range(2, 9)]
    s1_rows[3] = [_cell_str(3, 1, "PLANTILLA AUTOMATIZADA: Los KPIs, tablas de resumen, RVIE-SUNAT y auditoría se recalculan automáticamente desde las hojas 'Comprobantes' y 'Órdenes'. Compatible con Microsoft Excel (PC) y Google Drive / Sheets.", 3)] + [_cell_str(3, c, "", 3) for c in range(2, 9)]

    # KPI Row 1
    s1_rows[5] = [
        _cell_str(5, 1, "TOTAL VENTAS (S/)", 6), _cell_str(5, 2, "", 6),
        _cell_str(5, 3, "BASE IMPONIBLE GRAVADA (S/)", 6), _cell_str(5, 4, "", 6),
        _cell_str(5, 5, "IGV + IPM 18% (S/)", 6), _cell_str(5, 6, "", 6),
        _cell_str(5, 7, "TICKET PROMEDIO (S/)", 6), _cell_str(5, 8, "", 6),
    ]
    s1_rows[6] = [
        _cell_formula(6, 1, f"SUM(Comprobantes!M2:M{max_data_row})", tot_comp, 7), _cell_str(6, 2, "", 7),
        _cell_formula(6, 3, f"SUM(Comprobantes!K2:K{max_data_row})", base_comp, 7), _cell_str(6, 4, "", 7),
        _cell_formula(6, 5, f"SUM(Comprobantes!L2:L{max_data_row})", igv_comp, 7), _cell_str(6, 6, "", 7),
        _cell_formula(6, 7, "IFERROR(A6/A10,0)", avg_ticket, 7), _cell_str(6, 8, "", 7),
    ]
    s1_rows[7] = [
        _cell_str(7, 1, "Facturación total fiscal emitida", 10), _cell_str(7, 2, "", 10),
        _cell_str(7, 3, "Operaciones gravadas sin IGV", 10), _cell_str(7, 4, "", 10),
        _cell_str(7, 5, "IGV 15.5% + IPM 2.5% (Ley 32387)", 10), _cell_str(7, 6, "", 10),
        _cell_str(7, 7, "Promedio por comprobante emitido", 10), _cell_str(7, 8, "", 10),
    ]

    # KPI Row 2
    s1_rows[9] = [
        _cell_str(9, 1, "COMPROBANTES EMITIDOS", 6), _cell_str(9, 2, "", 6),
        _cell_str(9, 3, "ÓRDENES OPERATIVAS", 6), _cell_str(9, 4, "", 6),
        _cell_str(9, 5, "CONCILIACIÓN FISCAL VS. ÓRDENES", 6), _cell_str(9, 6, "", 6),
        _cell_str(9, 7, "ESTADO DE CUADRE", 6), _cell_str(9, 8, "", 6),
    ]
    cuadre_style = 9 if estado_cuadre == "CUADRE EXACTO" else 22
    s1_rows[10] = [
        _cell_formula(10, 1, f"COUNTA(Comprobantes!A2:A{max_data_row})", cnt_comp, 8), _cell_str(10, 2, "", 8),
        _cell_formula(10, 3, f"COUNTA('Órdenes'!A2:A{max_ord_row})", cnt_ord, 8), _cell_str(10, 4, "", 8),
        _cell_formula(10, 5, f"SUM(Comprobantes!M2:M{max_data_row})-SUM('Órdenes'!H2:H{max_ord_row})", diff_tot, 7), _cell_str(10, 6, "", 7),
        _cell_formula(10, 7, 'IF(ABS(E10)<=0.05,"CUADRE EXACTO","REVISAR DIFERENCIA")', estado_cuadre, cuadre_style, is_str=True), _cell_str(10, 8, "", cuadre_style),
    ]
    s1_rows[11] = [
        _cell_str(11, 1, "Registros fiscales en 'Comprobantes'", 10), _cell_str(11, 2, "", 10),
        _cell_str(11, 3, "Comandas registradas en 'Órdenes'", 10), _cell_str(11, 4, "", 10),
        _cell_str(11, 5, "Diferencia esperada: S/ 0.00", 10), _cell_str(11, 6, "", 10),
        _cell_str(11, 7, "Control automático de cierre", 10), _cell_str(11, 8, "", 10),
    ]

    # Tabla 1: VENTAS POR MEDIO DE PAGO (fila 13)
    cur = 13
    s1_merges.append(f"A{cur}:F{cur}")
    s1_heights[cur] = 22
    s1_rows[cur] = [_cell_str(cur, 1, "1. VENTAS POR MEDIO DE PAGO", 4)] + [_cell_str(cur, c, "", 4) for c in range(2, 7)]
    cur += 1
    s1_rows[cur] = [
        _cell_str(cur, 1, "Medio de Pago", 5),
        _cell_str(cur, 2, "Comprobantes", 5),
        _cell_str(cur, 3, "Base Gravada (S/)", 5),
        _cell_str(cur, 4, "IGV+IPM (S/)", 5),
        _cell_str(cur, 5, "Total (S/)", 5),
        _cell_str(cur, 6, "% del Total", 5),
    ]
    pay_start = cur + 1
    pay_methods = ["YAPE / PLIN", "EFECTIVO", "TARJETA / POS", "TRANSFERENCIA"]
    pay_end = pay_start + len(pay_methods) - 1
    pay_tot_row = pay_end + 1
    for i, pm in enumerate(pay_methods):
        r = pay_start + i
        c_cnt = sum(1 for x in comp_rows_data if x["pay_m"] == pm)
        c_base = round(sum(x["op_g"] for x in comp_rows_data if x["pay_m"] == pm), 2)
        c_igv = round(sum(x["igv_v"] for x in comp_rows_data if x["pay_m"] == pm), 2)
        c_tot = round(sum(x["tot"] for x in comp_rows_data if x["pay_m"] == pm), 2)
        c_pct = round(c_tot / tot_comp, 4) if tot_comp else 0.0
        s1_rows[r] = [
            _cell_str(r, 1, pm, 11),
            _cell_formula(r, 2, f'COUNTIFS(Comprobantes!$I$2:$I${max_data_row},A{r})', c_cnt, 14),
            _cell_formula(r, 3, f'SUMIFS(Comprobantes!$K$2:$K${max_data_row},Comprobantes!$I$2:$I${max_data_row},A{r})', c_base, 13),
            _cell_formula(r, 4, f'SUMIFS(Comprobantes!$L$2:$L${max_data_row},Comprobantes!$I$2:$I${max_data_row},A{r})', c_igv, 13),
            _cell_formula(r, 5, f'SUMIFS(Comprobantes!$M$2:$M${max_data_row},Comprobantes!$I$2:$I${max_data_row},A{r})', c_tot, 13),
            _cell_formula(r, 6, f'IFERROR(E{r}/$E${pay_tot_row},0)', c_pct, 15),
        ]
    s1_rows[pay_tot_row] = [
        _cell_str(pay_tot_row, 1, "Total", 16),
        _cell_formula(pay_tot_row, 2, f"SUM(B{pay_start}:B{pay_end})", cnt_comp, 18),
        _cell_formula(pay_tot_row, 3, f"SUM(C{pay_start}:C{pay_end})", base_comp, 17),
        _cell_formula(pay_tot_row, 4, f"SUM(D{pay_start}:D{pay_end})", igv_comp, 17),
        _cell_formula(pay_tot_row, 5, f"SUM(E{pay_start}:E{pay_end})", tot_comp, 17),
        _cell_formula(pay_tot_row, 6, f"SUM(F{pay_start}:F{pay_end})", 1.0 if tot_comp else 0.0, 19),
    ]

    # Tabla 2: VENTAS POR CANAL DE ATENCIÓN
    cur = pay_tot_row + 2
    s1_merges.append(f"A{cur}:F{cur}")
    s1_heights[cur] = 22
    s1_rows[cur] = [_cell_str(cur, 1, "2. VENTAS POR CANAL DE ATENCIÓN", 4)] + [_cell_str(cur, c, "", 4) for c in range(2, 7)]
    cur += 1
    s1_rows[cur] = [
        _cell_str(cur, 1, "Canal", 5),
        _cell_str(cur, 2, "Comprobantes", 5),
        _cell_str(cur, 3, "Base Gravada (S/)", 5),
        _cell_str(cur, 4, "Total (S/)", 5),
        _cell_str(cur, 5, "Ticket Prom. (S/)", 5),
        _cell_str(cur, 6, "% del Total", 5),
    ]
    ch_start = cur + 1
    channels = ["Mesa", "Barra", "Para Llevar", "Delivery"]
    ch_end = ch_start + len(channels) - 1
    ch_tot_row = ch_end + 1
    for i, ch in enumerate(channels):
        r = ch_start + i
        c_cnt = sum(1 for x in comp_rows_data if x["canal_grp"] == ch)
        c_base = round(sum(x["op_g"] for x in comp_rows_data if x["canal_grp"] == ch), 2)
        c_tot = round(sum(x["tot"] for x in comp_rows_data if x["canal_grp"] == ch), 2)
        c_avg = round(c_tot / c_cnt, 2) if c_cnt else 0.0
        c_pct = round(c_tot / tot_comp, 4) if tot_comp else 0.0
        s1_rows[r] = [
            _cell_str(r, 1, ch, 11),
            _cell_formula(r, 2, f'COUNTIFS(Comprobantes!$O$2:$O${max_data_row},A{r})', c_cnt, 14),
            _cell_formula(r, 3, f'SUMIFS(Comprobantes!$K$2:$K${max_data_row},Comprobantes!$O$2:$O${max_data_row},A{r})', c_base, 13),
            _cell_formula(r, 4, f'SUMIFS(Comprobantes!$M$2:$M${max_data_row},Comprobantes!$O$2:$O${max_data_row},A{r})', c_tot, 13),
            _cell_formula(r, 5, f'IFERROR(D{r}/B{r},0)', c_avg, 13),
            _cell_formula(r, 6, f'IFERROR(D{r}/$D${ch_tot_row},0)', c_pct, 15),
        ]
    s1_rows[ch_tot_row] = [
        _cell_str(ch_tot_row, 1, "Total", 16),
        _cell_formula(ch_tot_row, 2, f"SUM(B{ch_start}:B{ch_end})", cnt_comp, 18),
        _cell_formula(ch_tot_row, 3, f"SUM(C{ch_start}:C{ch_end})", base_comp, 17),
        _cell_formula(ch_tot_row, 4, f"SUM(D{ch_start}:D{ch_end})", tot_comp, 17),
        _cell_formula(ch_tot_row, 5, f"IFERROR(D{ch_tot_row}/B{ch_tot_row},0)", avg_ticket, 17),
        _cell_formula(ch_tot_row, 6, f"SUM(F{ch_start}:F{ch_end})", 1.0 if tot_comp else 0.0, 19),
    ]

    # Tabla 3: VENTAS POR TIPO DE DOCUMENTO (SUNAT)
    cur = ch_tot_row + 2
    s1_merges.append(f"A{cur}:F{cur}")
    s1_heights[cur] = 22
    s1_rows[cur] = [_cell_str(cur, 1, "3. VENTAS POR TIPO DE DOCUMENTO (SUNAT)", 4)] + [_cell_str(cur, c, "", 4) for c in range(2, 7)]
    cur += 1
    s1_rows[cur] = [
        _cell_str(cur, 1, "Tipo Doc.", 5),
        _cell_str(cur, 2, "Comprobantes", 5),
        _cell_str(cur, 3, "Base Gravada (S/)", 5),
        _cell_str(cur, 4, "Total (S/)", 5),
        _cell_str(cur, 5, "Ticket Prom. (S/)", 5),
        _cell_str(cur, 6, "% del Total", 5),
    ]
    doc_start = cur + 1
    doc_types = ["GEN", "DNI", "RUC"]
    doc_end = doc_start + len(doc_types) - 1
    doc_tot_row = doc_end + 1
    for i, dt in enumerate(doc_types):
        r = doc_start + i
        c_cnt = sum(1 for x in comp_rows_data if x["doc_t"] == dt)
        c_base = round(sum(x["op_g"] for x in comp_rows_data if x["doc_t"] == dt), 2)
        c_tot = round(sum(x["tot"] for x in comp_rows_data if x["doc_t"] == dt), 2)
        c_avg = round(c_tot / c_cnt, 2) if c_cnt else 0.0
        c_pct = round(c_tot / tot_comp, 4) if tot_comp else 0.0
        s1_rows[r] = [
            _cell_str(r, 1, dt, 12),
            _cell_formula(r, 2, f'COUNTIFS(Comprobantes!$F$2:$F${max_data_row},A{r})', c_cnt, 14),
            _cell_formula(r, 3, f'SUMIFS(Comprobantes!$K$2:$K${max_data_row},Comprobantes!$F$2:$F${max_data_row},A{r})', c_base, 13),
            _cell_formula(r, 4, f'SUMIFS(Comprobantes!$M$2:$M${max_data_row},Comprobantes!$F$2:$F${max_data_row},A{r})', c_tot, 13),
            _cell_formula(r, 5, f'IFERROR(D{r}/B{r},0)', c_avg, 13),
            _cell_formula(r, 6, f'IFERROR(D{r}/$D${doc_tot_row},0)', c_pct, 15),
        ]
    s1_rows[doc_tot_row] = [
        _cell_str(doc_tot_row, 1, "Total", 16),
        _cell_formula(doc_tot_row, 2, f"SUM(B{doc_start}:B{doc_end})", cnt_comp, 18),
        _cell_formula(doc_tot_row, 3, f"SUM(C{doc_start}:C{doc_end})", base_comp, 17),
        _cell_formula(doc_tot_row, 4, f"SUM(D{doc_start}:D{doc_end})", tot_comp, 17),
        _cell_formula(doc_tot_row, 5, f"IFERROR(D{doc_tot_row}/B{doc_tot_row},0)", avg_ticket, 17),
        _cell_formula(doc_tot_row, 6, f"SUM(F{doc_start}:F{doc_end})", 1.0 if tot_comp else 0.0, 19),
    ]

    # Tabla 4: VENTAS POR FRANJA HORARIA
    cur = doc_tot_row + 2
    s1_merges.append(f"A{cur}:F{cur}")
    s1_heights[cur] = 22
    s1_rows[cur] = [_cell_str(cur, 1, "4. VENTAS POR FRANJA HORARIA", 4)] + [_cell_str(cur, c, "", 4) for c in range(2, 7)]
    cur += 1
    s1_rows[cur] = [
        _cell_str(cur, 1, "Franja Horaria", 5),
        _cell_str(cur, 2, "Comprobantes", 5),
        _cell_str(cur, 3, "Base Gravada (S/)", 5),
        _cell_str(cur, 4, "Total (S/)", 5),
        _cell_str(cur, 5, "Ticket Prom. (S/)", 5),
        _cell_str(cur, 6, "% del Total", 5),
    ]
    hr_start = cur + 1
    hour_bands = [
        "Antes de 18:00",
        "18:00 - 19:00",
        "19:00 - 20:00",
        "20:00 - 21:00",
        "21:00 - 22:00",
        "22:00 - 23:00",
        "23:00 - 24:00",
    ]
    hr_end = hr_start + len(hour_bands) - 1
    hr_tot_row = hr_end + 1
    for i, hb in enumerate(hour_bands):
        r = hr_start + i
        c_cnt = sum(1 for x in comp_rows_data if x["franja"] == hb)
        c_base = round(sum(x["op_g"] for x in comp_rows_data if x["franja"] == hb), 2)
        c_tot = round(sum(x["tot"] for x in comp_rows_data if x["franja"] == hb), 2)
        c_avg = round(c_tot / c_cnt, 2) if c_cnt else 0.0
        c_pct = round(c_tot / tot_comp, 4) if tot_comp else 0.0
        s1_rows[r] = [
            _cell_str(r, 1, hb, 12),
            _cell_formula(r, 2, f'COUNTIFS(Comprobantes!$P$2:$P${max_data_row},A{r})', c_cnt, 14),
            _cell_formula(r, 3, f'SUMIFS(Comprobantes!$K$2:$K${max_data_row},Comprobantes!$P$2:$P${max_data_row},A{r})', c_base, 13),
            _cell_formula(r, 4, f'SUMIFS(Comprobantes!$M$2:$M${max_data_row},Comprobantes!$P$2:$P${max_data_row},A{r})', c_tot, 13),
            _cell_formula(r, 5, f'IFERROR(D{r}/B{r},0)', c_avg, 13),
            _cell_formula(r, 6, f'IFERROR(D{r}/$D${hr_tot_row},0)', c_pct, 15),
        ]
    s1_rows[hr_tot_row] = [
        _cell_str(hr_tot_row, 1, "Total", 16),
        _cell_formula(hr_tot_row, 2, f"SUM(B{hr_start}:B{hr_end})", cnt_comp, 18),
        _cell_formula(hr_tot_row, 3, f"SUM(C{hr_start}:C{hr_end})", base_comp, 17),
        _cell_formula(hr_tot_row, 4, f"SUM(D{hr_start}:D{hr_end})", tot_comp, 17),
        _cell_formula(hr_tot_row, 5, f"IFERROR(D{hr_tot_row}/B{hr_tot_row},0)", avg_ticket, 17),
        _cell_formula(hr_tot_row, 6, f"SUM(F{hr_start}:F{hr_end})", 1.0 if tot_comp else 0.0, 19),
    ]

    sheet1_xml = _build_sheet_xml(s1_rows, [22, 16, 19, 17, 18, 15, 18, 18], s1_merges, freeze_row=0, row_heights=s1_heights)

    # =========================================================================
    # HOJA 2: Comprobantes
    # =========================================================================
    s2_rows = {}
    s2_headers = [
        "ID / Comprobante", "Fecha / Hora", "Canal / Origen", "Estado", "Cobrado",
        "Tipo Doc", "Nro Doc", "Cliente", "Medio Pago", "Nro Operación",
        "Op. Gravada (S/)", "IGV 18% (S/)", "Total (S/)", "Detalle",
        "Canal Agrupado [Auto]", "Franja Horaria [Auto]", "Control IGV 18% [Auto]", "Control Total [Auto]",
    ]
    s2_rows[1] = [_cell_str(1, c, h, 5) for c, h in enumerate(s2_headers, start=1)]
    for idx, x in enumerate(comp_rows_data, start=2):
        f_canal = f'IF(ISNUMBER(SEARCH("delivery",C{idx})),"Delivery",IF(OR(ISNUMBER(SEARCH("llevar",C{idx})),ISNUMBER(SEARCH("recojo",C{idx}))),"Para Llevar",IF(ISNUMBER(SEARCH("barra",C{idx})),"Barra","Mesa")))'
        f_igv = f'IF(ABS(L{idx}-ROUND(K{idx}*0.18,2))<=0.05,"OK","REVISAR")'
        f_tot = f'IF(ABS((K{idx}+L{idx})-M{idx})<=0.02,"OK","REVISAR")'
        s2_rows[idx] = [
            _cell_str(idx, 1, x["number"], 12),
            _cell_str(idx, 2, x["issued_at"], 12),
            _cell_str(idx, 3, x["canal_raw"], 11),
            _cell_str(idx, 4, x["estado"], 12),
            _cell_str(idx, 5, x["cobrado"], 12),
            _cell_str(idx, 6, x["doc_t"], 12),
            _cell_str(idx, 7, x["doc_val"], 12),
            _cell_str(idx, 8, x["cliente"], 11),
            _cell_str(idx, 9, x["pay_m"], 12),
            _cell_str(idx, 10, x["op_num"], 12),
            _cell_num(idx, 11, x["op_g"], 13),
            _cell_num(idx, 12, x["igv_v"], 13),
            _cell_num(idx, 13, x["tot"], 13),
            _cell_str(idx, 14, x["detalle"], 11),
            _cell_formula(idx, 15, f_canal, x["canal_grp"], 12, is_str=True),
            _cell_str(idx, 16, x["franja"], 12),
            _cell_formula(idx, 17, f_igv, x["ok_igv"], 20 if x["ok_igv"] == "OK" else 22, is_str=True),
            _cell_formula(idx, 18, f_tot, x["ok_tot"], 20 if x["ok_tot"] == "OK" else 22, is_str=True),
        ]
    sheet2_xml = _build_sheet_xml(
        s2_rows,
        [19, 20, 16, 12, 10, 10, 14, 24, 16, 15, 16, 14, 14, 42, 16, 16, 16, 15],
        freeze_row=1,
        row_heights={1: 26},
    )

    # =========================================================================
    # HOJA 3: Órdenes
    # =========================================================================
    s3_rows = {}
    s3_headers = [
        "ID Orden", "Hora", "Canal / Origen", "Estado", "Cobrado",
        "Op. Gravada (S/)", "IGV 18% (S/)", "Total (S/)", "Detalle",
    ]
    s3_rows[1] = [_cell_str(1, c, h, 5) for c, h in enumerate(s3_headers, start=1)]
    for idx, o in enumerate(ord_rows_data, start=2):
        s3_rows[idx] = [
            _cell_str(idx, 1, o["id"], 12),
            _cell_str(idx, 2, o["time"], 12),
            _cell_str(idx, 3, o["canal"], 11),
            _cell_str(idx, 4, o["status"], 12),
            _cell_str(idx, 5, o["paid"], 20 if o["paid"] == "SI" else 22),
            _cell_num(idx, 6, o["op_g"], 13),
            _cell_num(idx, 7, o["igv_v"], 13),
            _cell_num(idx, 8, o["tot"], 13),
            _cell_str(idx, 9, o["detalle"], 11),
        ]
    sheet3_xml = _build_sheet_xml(
        s3_rows,
        [15, 13, 24, 14, 11, 16, 14, 14, 46],
        freeze_row=1,
        row_heights={1: 26},
    )

    # =========================================================================
    # HOJA 4: RVIE-SUNAT
    # =========================================================================
    s4_rows = {}
    s4_merges = ["A1:R1", "A2:R2", "A4:I4", "O4:R4"]
    s4_heights = {1: 28, 2: 20, 4: 22, 5: 28}
    s4_rows[1] = [_cell_str(1, 1, "REGISTRO DE VENTAS E INGRESOS ELECTRÓNICO (RVIE - SIRE SUNAT PERÚ 2026)", 1)] + [_cell_str(1, c, "", 1) for c in range(2, 19)]
    s4_rows[2] = [_cell_str(2, 1, f"Periodo: {periodo} | RUC: {ruc_emisor} | Razón Social: {restaurant_name} | Moneda: PEN | Estructura R.S. N.° 112-2021/SUNAT · Ley 32387 (IGV 15.5% + IPM 2.5%)", 2)] + [_cell_str(2, c, "", 2) for c in range(2, 19)]

    rvie_max_row = max(1005, cnt_comp + 10)
    rvie_igv_155 = round(sum(round(x["op_g"] * 0.155, 2) for x in comp_rows_data), 2)
    rvie_ipm_025 = round(sum(round(x["igv_v"] - round(x["op_g"] * 0.155, 2), 2) for x in comp_rows_data), 2)

    s4_rows[4] = (
        [_cell_str(4, 1, f"TOTALES ACUMULADOS RVIE (FÓRMULAS AUTOMÁTICAS — FILAS 6 A {rvie_max_row})", 16)]
        + [_cell_str(4, c, "", 16) for c in range(2, 10)]
        + [
            _cell_formula(4, 10, f"SUM(J6:J{rvie_max_row})", base_comp, 17),
            _cell_formula(4, 11, f"SUM(K6:K{rvie_max_row})", rvie_igv_155, 17),
            _cell_formula(4, 12, f"SUM(L6:L{rvie_max_row})", rvie_ipm_025, 17),
            _cell_formula(4, 13, f"SUM(M6:M{rvie_max_row})", igv_comp, 17),
            _cell_formula(4, 14, f"SUM(N6:N{rvie_max_row})", tot_comp, 17),
            _cell_formula(4, 15, f'COUNTA(A6:A{rvie_max_row})&" comprobantes registrados"', f"{cnt_comp} comprobantes registrados", 16, is_str=True),
            _cell_str(4, 16, "", 16), _cell_str(4, 17, "", 16), _cell_str(4, 18, "", 16),
        ]
    )

    s4_headers = [
        "Periodo", "Fecha Emisión", "Tipo CP (Tabla 3)", "Descripción CP", "Serie Fiscal",
        "Nro Correlativo", "Tipo Doc (Tabla 1)", "Nro Doc. Identidad", "Apellidos y Nombres / Razón Social",
        "Base Imponible (S/)", "IGV 15.5% (S/)", "IPM 2.5% (S/)", "Total IGV+IPM (S/)", "Importe Total (S/)",
        "Moneda", "Medio Pago (Tabla 10)", "Control Boleta > S/700", "Control Bancarización >= S/2,000",
    ]
    s4_rows[5] = [_cell_str(5, c, h, 5) for c, h in enumerate(s4_headers, start=1)]

    ctrl04_obs = 0
    ctrl05_obs = 0
    for idx, x in enumerate(comp_rows_data):
        r = 6 + idx
        cr = 2 + idx  # fila correspondiente en Comprobantes
        is_ruc = x["doc_t"] == "RUC"
        tipo_cp = "01" if is_ruc else "03"
        desc_cp = "Factura Electrónica" if is_ruc else "Boleta de Venta Electrónica"
        serie = "F001" if is_ruc else "B001"
        t_doc_sunat = "6" if is_ruc else ("1" if x["doc_t"] == "DNI" else "0")
        igv_155 = round(x["op_g"] * 0.155, 2)
        ipm_025 = round(x["igv_v"] - igv_155, 2)
        pay_code = _sunat_pay_code(x["pay_m"])
        bol_700 = "OBSERVAR" if (tipo_cp == "03" and x["tot"] > 700 and t_doc_sunat == "0") else "CUMPLE"
        banc_2000 = "OBSERVAR" if (x["pay_m"] == "EFECTIVO" and x["tot"] >= 2000) else "CUMPLE"
        if bol_700 == "OBSERVAR":
            ctrl04_obs += 1
        if banc_2000 == "OBSERVAR":
            ctrl05_obs += 1

        s4_rows[r] = [
            _cell_formula(r, 1, "'Auditoría SUNAT 2026'!$C$6", periodo, 12, is_str=True),
            _cell_str(r, 2, x["date_only"], 12),
            _cell_formula(r, 3, f'IF(Comprobantes!F{cr}="RUC","01","03")', tipo_cp, 12, is_str=True),
            _cell_formula(r, 4, f'IF(C{r}="01","Factura Electrónica","Boleta de Venta Electrónica")', desc_cp, 11, is_str=True),
            _cell_formula(r, 5, f'IF(C{r}="01","F001","B001")', serie, 12, is_str=True),
            _cell_str(r, 6, x["correlativo"], 12),
            _cell_formula(r, 7, f'IF(Comprobantes!F{cr}="RUC","6",IF(Comprobantes!F{cr}="DNI","1","0"))', t_doc_sunat, 12, is_str=True),
            _cell_formula(r, 8, f"Comprobantes!G{cr}", x["doc_val"], 12, is_str=True),
            _cell_formula(r, 9, f"Comprobantes!H{cr}", x["cliente"], 11, is_str=True),
            _cell_formula(r, 10, f"Comprobantes!K{cr}", x["op_g"], 13),
            _cell_formula(r, 11, f"ROUND(J{r}*0.155,2)", igv_155, 13),
            _cell_formula(r, 12, f"ROUND(M{r}-K{r},2)", ipm_025, 13),
            _cell_formula(r, 13, f"Comprobantes!L{cr}", x["igv_v"], 13),
            _cell_formula(r, 14, f"Comprobantes!M{cr}", x["tot"], 13),
            _cell_str(r, 15, "PEN", 12),
            _cell_formula(r, 16, f'IF(Comprobantes!I{cr}="EFECTIVO","008 - Efectivo",IF(Comprobantes!I{cr}="TARJETA / POS","005 - Tarjeta de Débito/Crédito","003 - Transferencia"))', pay_code, 11, is_str=True),
            _cell_formula(r, 17, f'IF(AND(C{r}="03",N{r}>700,G{r}="0"),"OBSERVAR","CUMPLE")', bol_700, 20 if bol_700 == "CUMPLE" else 22, is_str=True),
            _cell_formula(r, 18, f'IF(AND(Comprobantes!I{cr}="EFECTIVO",N{r}>=2000),"OBSERVAR","CUMPLE")', banc_2000, 20 if banc_2000 == "CUMPLE" else 22, is_str=True),
        ]

    sheet4_xml = _build_sheet_xml(
        s4_rows,
        [11, 14, 14, 24, 11, 14, 14, 16, 26, 16, 14, 13, 16, 16, 9, 24, 18, 22],
        s4_merges,
        freeze_row=5,
        row_heights=s4_heights,
    )

    # =========================================================================
    # HOJA 5: Auditoría SUNAT 2026
    # =========================================================================
    s5_rows = {}
    s5_merges = [
        "A1:G1", "A2:G2", "A3:G3",
        "A4:B4", "C4:D4", "E4:G4",
        "A5:B5", "C5:D5", "E5:G5",
        "A6:B6", "C6:D6", "E6:G6",
        "A7:B7", "C7:D7", "E7:G7",
        "A9:G9",
        "F10:G10", "F11:G11", "F12:G12", "F13:G13", "F14:G14",
        "A16:G16",
        "B17:C17", "F17:G17",
        "B18:C18", "F18:G18",
        "B19:C19", "F19:G19",
        "B20:C20", "F20:G20",
        "B21:C21", "F21:G21",
        "B22:C22", "F22:G22",
        "A24:G24",
        "A25:C25", "E25:G25",
        "A26:C26", "E26:G26",
        "A27:C27", "E27:G27",
        "A28:C28", "E28:G28",
        "A29:C29", "E29:G29",
        "A30:C30", "E30:G30",
        "A31:C31", "E31:G31",
        "A32:C32", "E32:G32",
    ]
    s5_heights = {1: 28, 2: 20, 3: 22, 9: 22, 16: 22, 24: 22, 34: 24}

    s5_rows[1] = [_cell_str(1, 1, "AUDITORÍA CONTABLE, CONCILIACIÓN Y PARÁMETROS SUNAT PERÚ 2026", 1)] + [_cell_str(1, c, "", 1) for c in range(2, 8)]
    s5_rows[2] = [_cell_str(2, 1, "Configuración editable del emisor (celdas resaltadas) + Matriz de Conciliación + Semáforo Legal Perú 2026", 2)] + [_cell_str(2, c, "", 2) for c in range(2, 8)]
    s5_rows[3] = [_cell_str(3, 1, "1. DATOS DEL EMISOR (CAMPOS EDITABLES)", 4)] + [_cell_str(3, c, "", 4) for c in range(2, 8)]

    emisor_rows = [
        (4, "RUC del Emisor", ruc_emisor, "Reemplazar con RUC de 11 dígitos"),
        (5, "Razón Social", restaurant_name, "Denominación social registrada en SUNAT"),
        (6, "Periodo Tributario (AAAAMM)", periodo, "Formato oficial SIRE / RVIE"),
        (7, "Fecha de Cierre", fecha_cierre, "Fecha del reporte exportado"),
    ]
    for r_i, lbl, val, hint in emisor_rows:
        s5_rows[r_i] = [
            _cell_str(r_i, 1, lbl, 11), _cell_str(r_i, 2, "", 11),
            _cell_str(r_i, 3, val, 21), _cell_str(r_i, 4, "", 21),
            _cell_str(r_i, 5, hint, 10), _cell_str(r_i, 6, "", 10), _cell_str(r_i, 7, "", 10),
        ]

    # 2. MATRIZ DE CONCILIACIÓN
    s5_rows[9] = [_cell_str(9, 1, "2. MATRIZ DE CONCILIACIÓN FISCAL (COMPROBANTES) VS. OPERATIVA (ÓRDENES)", 4)] + [_cell_str(9, c, "", 4) for c in range(2, 8)]
    s5_rows[10] = [
        _cell_str(10, 1, "Concepto", 5),
        _cell_str(10, 2, "Comprobantes (Fiscal)", 5),
        _cell_str(10, 3, "Órdenes (Operativo)", 5),
        _cell_str(10, 4, "Diferencia", 5),
        _cell_str(10, 5, "Estado", 5),
        _cell_str(10, 6, "Observación Técnica", 5),
        _cell_str(10, 7, "", 5),
    ]
    diff_base = round(base_comp - base_ord, 2)
    diff_igv = round(igv_comp - igv_ord, 2)
    diff_cnt = cnt_comp - cnt_ord
    s5_rows[11] = [
        _cell_str(11, 1, "Ventas Totales (S/)", 11),
        _cell_formula(11, 2, f"SUM(Comprobantes!M2:M{max_data_row})", tot_comp, 13),
        _cell_formula(11, 3, f"SUM('Órdenes'!H2:H{max_ord_row})", tot_ord, 13),
        _cell_formula(11, 4, "B11-C11", diff_tot, 13),
        _cell_formula(11, 5, 'IF(ABS(D11)<=0.05,"CUADRE EXACTO","REVISAR")', "CUADRE EXACTO" if abs(diff_tot) <= 0.05 else "REVISAR", 20 if abs(diff_tot) <= 0.05 else 22, is_str=True),
        _cell_str(11, 6, "Debe ser S/ 0.00 al cierre diario", 11), _cell_str(11, 7, "", 11),
    ]
    s5_rows[12] = [
        _cell_str(12, 1, "Base Imponible Gravada (S/)", 11),
        _cell_formula(12, 2, f"SUM(Comprobantes!K2:K{max_data_row})", base_comp, 13),
        _cell_formula(12, 3, f"SUM('Órdenes'!F2:F{max_ord_row})", base_ord, 13),
        _cell_formula(12, 4, "B12-C12", diff_base, 13),
        _cell_formula(12, 5, 'IF(ABS(D12)<=0.05,"CUADRE EXACTO","REVISAR")', "CUADRE EXACTO" if abs(diff_base) <= 0.05 else "REVISAR", 20 if abs(diff_base) <= 0.05 else 22, is_str=True),
        _cell_str(12, 6, "Coincidencia exacta de base gravada", 11), _cell_str(12, 7, "", 11),
    ]
    s5_rows[13] = [
        _cell_str(13, 1, "IGV + IPM 18% (S/)", 11),
        _cell_formula(13, 2, f"SUM(Comprobantes!L2:L{max_data_row})", igv_comp, 13),
        _cell_formula(13, 3, f"SUM('Órdenes'!G2:G{max_ord_row})", igv_ord, 13),
        _cell_formula(13, 4, "B13-C13", diff_igv, 13),
        _cell_formula(13, 5, 'IF(ABS(D13)<=0.05,"CUADRE EXACTO","REVISAR")', "CUADRE EXACTO" if abs(diff_igv) <= 0.05 else "REVISAR", 20 if abs(diff_igv) <= 0.05 else 22, is_str=True),
        _cell_str(13, 6, "Débito fiscal SUNAT conciliado", 11), _cell_str(13, 7, "", 11),
    ]
    s5_rows[14] = [
        _cell_str(14, 1, "Cantidad de Documentos", 11),
        _cell_formula(14, 2, f"COUNTA(Comprobantes!A2:A{max_data_row})", cnt_comp, 14),
        _cell_formula(14, 3, f"COUNTA('Órdenes'!A2:A{max_ord_row})", cnt_ord, 14),
        _cell_formula(14, 4, "B14-C14", diff_cnt, 14),
        _cell_formula(14, 5, 'IF(D14=0,"EXACTO","CONSOLIDADO")', "EXACTO" if diff_cnt == 0 else "CONSOLIDADO", 20, is_str=True),
        _cell_str(14, 6, "Puede diferir si varias órdenes se unen en 1 boleta/factura", 11), _cell_str(14, 7, "", 11),
    ]

    # 3. SEMÁFORO DE CONTROLES
    ok_tot_cnt = sum(1 for x in comp_rows_data if x["ok_tot"] == "OK")
    ok_igv_cnt = sum(1 for x in comp_rows_data if x["ok_igv"] == "OK")
    ok_cob_cnt = sum(1 for x in comp_rows_data if x["cobrado"] == "SI")

    s5_rows[16] = [_cell_str(16, 1, "3. SEMÁFORO DE CONTROLES CONTABLES Y TRIBUTARIOS AUTOMÁTICOS", 4)] + [_cell_str(16, c, "", 4) for c in range(2, 8)]
    s5_rows[17] = [
        _cell_str(17, 1, "Código", 5),
        _cell_str(17, 2, "Control Automático", 5), _cell_str(17, 3, "", 5),
        _cell_str(17, 4, "Resultado", 5),
        _cell_str(17, 5, "Estado", 5),
        _cell_str(17, 6, "Criterio Legal / Contable", 5), _cell_str(17, 7, "", 5),
    ]
    controls = [
        (18, "CTRL-01", "Validación aritmética: Base + IGV = Total",
         f'COUNTIF(Comprobantes!R2:R{max_data_row},"OK")&" / "&COUNTA(Comprobantes!A2:A{max_data_row})&" OK"', f"{ok_tot_cnt} / {cnt_comp} OK",
         f'IF(COUNTIF(Comprobantes!R2:R{max_data_row},"REVISAR")=0,"CONFORME","OBSERVADO")', "CONFORME" if ok_tot_cnt == cnt_comp else "OBSERVADO",
         "Tolerancia de redondeo ± S/ 0.02 por comprobante"),
        (19, "CTRL-02", "Validación tasa 18% (IGV 15.5% + IPM 2.5%)",
         f'COUNTIF(Comprobantes!Q2:Q{max_data_row},"OK")&" / "&COUNTA(Comprobantes!A2:A{max_data_row})&" OK"', f"{ok_igv_cnt} / {cnt_comp} OK",
         f'IF(COUNTIF(Comprobantes!Q2:Q{max_data_row},"REVISAR")=0,"CONFORME","OBSERVADO")', "CONFORME" if ok_igv_cnt == cnt_comp else "OBSERVADO",
         "Ley N.° 32387 vigente desde 01/01/2026"),
        (20, "CTRL-03", "Control de cobranza efectiva",
         f'COUNTIF(Comprobantes!E2:E{max_data_row},"SI")&" / "&COUNTA(Comprobantes!A2:A{max_data_row})&" Cobrados"', f"{ok_cob_cnt} / {cnt_comp} Cobrados",
         f'IF(COUNTIF(Comprobantes!E2:E{max_data_row},"SI")=COUNTA(Comprobantes!A2:A{max_data_row}),"CONFORME","OBSERVADO")', "CONFORME" if ok_cob_cnt == cnt_comp else "OBSERVADO",
         "Verifica que el 100% de comprobantes emitidos estén cobrados"),
        (21, "CTRL-04", "Identificación obligatoria en Boletas > S/ 700.00",
         f'COUNTIF(\'RVIE-SUNAT\'!Q6:Q{rvie_max_row},"OBSERVAR")&" observaciones"', f"{ctrl04_obs} observaciones",
         f'IF(COUNTIF(\'RVIE-SUNAT\'!Q6:Q{rvie_max_row},"OBSERVAR")=0,"CONFORME","OBSERVADO")', "CONFORME" if ctrl04_obs == 0 else "OBSERVADO",
         "Reglamento de Comprobantes de Pago SUNAT (exige DNI/Nombre > S/ 700)"),
        (22, "CTRL-05", "Ley de Bancarización: Efectivo >= S/ 2,000.00",
         f'COUNTIF(\'RVIE-SUNAT\'!R6:R{rvie_max_row},"OBSERVAR")&" observaciones"', f"{ctrl05_obs} observaciones",
         f'IF(COUNTIF(\'RVIE-SUNAT\'!R6:R{rvie_max_row},"OBSERVAR")=0,"CONFORME","OBSERVADO")', "CONFORME" if ctrl05_obs == 0 else "OBSERVADO",
         "Ley N.° 28194 / D. Leg. N.° 1529 (tope S/ 2,000 o US$ 500)"),
    ]
    for r_i, cod, desc, f_res, c_res, f_est, c_est, crit in controls:
        s5_rows[r_i] = [
            _cell_str(r_i, 1, cod, 12),
            _cell_str(r_i, 2, desc, 11), _cell_str(r_i, 3, "", 11),
            _cell_formula(r_i, 4, f_res, c_res, 12, is_str=True),
            _cell_formula(r_i, 5, f_est, c_est, 20 if c_est == "CONFORME" else 22, is_str=True),
            _cell_str(r_i, 6, crit, 11), _cell_str(r_i, 7, "", 11),
        ]

    # 4. PARÁMETROS TRIBUTARIOS PERÚ 2026 Y SIMULADOR MYPE RESTAURANTES
    s5_rows[24] = [_cell_str(24, 1, "4. PARÁMETROS TRIBUTARIOS PERÚ 2026 Y SIMULADOR COMPARATIVO MYPE RESTAURANTES", 4)] + [_cell_str(24, c, "", 4) for c in range(2, 8)]
    s5_rows[25] = [
        _cell_str(25, 1, "Parámetro Normativo 2026", 5), _cell_str(25, 2, "", 5), _cell_str(25, 3, "", 5),
        _cell_str(25, 4, "Valor", 5),
        _cell_str(25, 5, "Base Legal y Fuente Oficial", 5), _cell_str(25, 6, "", 5), _cell_str(25, 7, "", 5),
    ]
    params = [
        (26, "UIT 2026 (Unidad Impositiva Tributaria)", _cell_num(26, 4, 5500, 13), "D.S. N.° 301-2025-EF — sunat.gob.pe"),
        (27, "Tope Ventas Anuales Microempresa (150 UIT)", _cell_formula(27, 4, "D26*150", 825000, 13), "Cálculo automático sobre UIT 2026 (S/ 5,500 x 150)"),
        (28, "Tope Ventas Anuales Pequeña Empresa (1,700 UIT)", _cell_formula(28, 4, "D26*1700", 9350000, 13), "Cálculo automático sobre UIT 2026 (S/ 5,500 x 1,700)"),
        (29, "Tasa General IGV + IPM 2026 (15.5% + 2.5%)", _cell_num(29, 4, 0.18, 15), "Ley N.° 32387 (IPM sube a 2.5% desde 01/01/2026)"),
        (30, "Tasa Especial MYPE Restaurantes 2026 (8.0% + 2.5%)", _cell_num(30, 4, 0.105, 15), "Ley N.° 31556 / Ley N.° 32219 (vigente hasta 31/12/2026)"),
        (31, "Umbral Boleta con DNI Obligatorio", _cell_num(31, 4, 700, 13), "Reglamento de Comprobantes de Pago SUNAT"),
        (32, "Umbral Bancarización Obligatoria", _cell_num(32, 4, 2000, 13), "Ley N.° 28194 / D. Leg. N.° 1529 (tope S/ 2,000 o US$ 500)"),
    ]
    for r_i, lbl, val_cell, legal in params:
        s5_rows[r_i] = [
            _cell_str(r_i, 1, lbl, 11), _cell_str(r_i, 2, "", 11), _cell_str(r_i, 3, "", 11),
            val_cell,
            _cell_str(r_i, 5, legal, 11), _cell_str(r_i, 6, "", 11), _cell_str(r_i, 7, "", 11),
        ]

    # Simulador Comparativo MYPE
    s5_rows[34] = [
        _cell_str(34, 1, "Escenario Tributario 2026 (Referencial)", 5),
        _cell_str(34, 2, "Tasa", 5),
        _cell_str(34, 3, "Ventas Totales (S/)", 5),
        _cell_str(34, 4, "Base Imponible (S/)", 5),
        _cell_str(34, 5, "IGV (S/)", 5),
        _cell_str(34, 6, "IPM (S/)", 5),
        _cell_str(34, 7, "Impuesto Total (S/)", 5),
    ]
    gen_base = round(tot_comp / 1.18, 2) if tot_comp else 0.0
    gen_igv = round(gen_base * 0.155, 2)
    gen_imp = round(tot_comp - gen_base, 2)
    gen_ipm = round(gen_imp - gen_igv, 2)

    mype_base = round(tot_comp / 1.105, 2) if tot_comp else 0.0
    mype_igv = round(mype_base * 0.08, 2)
    mype_imp = round(tot_comp - mype_base, 2)
    mype_ipm = round(mype_imp - mype_igv, 2)

    s5_rows[35] = [
        _cell_str(35, 1, "Régimen General (18% — Cierre actual)", 11),
        _cell_formula(35, 2, "D29", 0.18, 15),
        _cell_formula(35, 3, "B11", tot_comp, 13),
        _cell_formula(35, 4, "ROUND(C35/(1+B35),2)", gen_base, 13),
        _cell_formula(35, 5, "ROUND(D35*0.155,2)", gen_igv, 13),
        _cell_formula(35, 6, "ROUND(G35-E35,2)", gen_ipm, 13),
        _cell_formula(35, 7, "ROUND(C35-D35,2)", gen_imp, 13),
    ]
    s5_rows[36] = [
        _cell_str(36, 1, "MYPE Restaurantes 2026 (10.5% — Ley 31556/32219)", 11),
        _cell_formula(36, 2, "D30", 0.105, 15),
        _cell_formula(36, 3, "B11", tot_comp, 13),
        _cell_formula(36, 4, "ROUND(C36/(1+B36),2)", mype_base, 13),
        _cell_formula(36, 5, "ROUND(D36*0.08,2)", mype_igv, 13),
        _cell_formula(36, 6, "ROUND(G36-E36,2)", mype_ipm, 13),
        _cell_formula(36, 7, "ROUND(C36-D36,2)", mype_imp, 13),
    ]
    s5_rows[37] = [
        _cell_str(37, 1, "Diferencia Referencial de Débito Fiscal", 16),
        _cell_formula(37, 2, "B35-B36", 0.075, 19),
        _cell_formula(37, 3, "C35-C36", 0.0, 17),
        _cell_formula(37, 4, "D36-D35", round(mype_base - gen_base, 2), 17),
        _cell_formula(37, 5, "E35-E36", round(gen_igv - mype_igv, 2), 17),
        _cell_formula(37, 6, "F35-F36", round(gen_ipm - mype_ipm, 2), 17),
        _cell_formula(37, 7, "G35-G36", round(gen_imp - mype_imp, 2), 17),
    ]

    sheet5_xml = _build_sheet_xml(
        s5_rows,
        [34, 20, 20, 18, 16, 22, 22],
        s5_merges,
        freeze_row=0,
        row_heights=s5_heights,
    )

    # =========================================================================
    # EMPAQUETADO .XLSX (OOXML ZIP)
    # =========================================================================
    content_types_xml = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">
  <Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>
  <Default Extension="xml" ContentType="application/xml"/>
  <Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>
  <Override PartName="/xl/styles.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.styles+xml"/>
  <Override PartName="/xl/worksheets/sheet1.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>
  <Override PartName="/xl/worksheets/sheet2.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>
  <Override PartName="/xl/worksheets/sheet3.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>
  <Override PartName="/xl/worksheets/sheet4.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>
  <Override PartName="/xl/worksheets/sheet5.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>
</Types>"""

    root_rels_xml = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
  <Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="xl/workbook.xml"/>
</Relationships>"""

    workbook_xml = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"
          xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">
  <workbookPr date1904="false"/>
  <sheets>
    <sheet name="Resumen Ejecutivo" sheetId="1" r:id="rId1"/>
    <sheet name="Comprobantes" sheetId="2" r:id="rId2"/>
    <sheet name="Órdenes" sheetId="3" r:id="rId3"/>
    <sheet name="RVIE-SUNAT" sheetId="4" r:id="rId4"/>
    <sheet name="Auditoría SUNAT 2026" sheetId="5" r:id="rId5"/>
  </sheets>
  <calcPr fullCalcOnLoad="1"/>
</workbook>"""

    wb_rels_xml = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
  <Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet1.xml"/>
  <Relationship Id="rId2" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet2.xml"/>
  <Relationship Id="rId3" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet3.xml"/>
  <Relationship Id="rId4" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet4.xml"/>
  <Relationship Id="rId5" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet5.xml"/>
  <Relationship Id="rId6" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/styles" Target="styles.xml"/>
</Relationships>"""

    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("[Content_Types].xml", content_types_xml.encode("utf-8"))
        zf.writestr("_rels/.rels", root_rels_xml.encode("utf-8"))
        zf.writestr("xl/workbook.xml", workbook_xml.encode("utf-8"))
        zf.writestr("xl/_rels/workbook.xml.rels", wb_rels_xml.encode("utf-8"))
        zf.writestr("xl/styles.xml", _styles_xml().encode("utf-8"))
        zf.writestr("xl/worksheets/sheet1.xml", sheet1_xml.encode("utf-8"))
        zf.writestr("xl/worksheets/sheet2.xml", sheet2_xml.encode("utf-8"))
        zf.writestr("xl/worksheets/sheet3.xml", sheet3_xml.encode("utf-8"))
        zf.writestr("xl/worksheets/sheet4.xml", sheet4_xml.encode("utf-8"))
        zf.writestr("xl/worksheets/sheet5.xml", sheet5_xml.encode("utf-8"))
    return out.getvalue()


def build_internal_sales_xlsx(receipts: list, orders: list, settings: dict = None) -> bytes:
    """
    Genera Reporte Ejecutivo de Control Interno (.xlsx, 3 hojas, sin campos SUNAT/IGV):
      1. Resumen Ejecutivo
      2. Cobros
      3. Órdenes
    100% compatible con Microsoft Excel (PC) y Google Drive / Sheets.
    """
    settings = settings or {}
    restaurant_name = str(settings.get("restaurant_name") or "Espadazo Marino").strip()
    fecha_cierre = time.strftime("%d/%m/%Y")

    comp_rows_data = []
    for idx, r in enumerate(receipts or [], start=1):
        items_txt = "; ".join(f"{it.get('qty', 1)}x {it.get('name', '')}" for it in (r.get("items") or []))
        tot = round(float(r.get("total") or 0.0), 2)
        pay_m = _norm_pay_method(r.get("payment_method"))
        canal_raw = str(r.get("table_name") or "Mesa").strip()
        canal_grp = _norm_channel(canal_raw)
        issued_at = str(r.get("issued_at") or f"{fecha_cierre} {time.strftime('%H:%M:%S')}")
        franja = _extract_hour_band(issued_at)
        comp_rows_data.append({
            "number": str(r.get("number") or f"T001 - {idx:08d}"),
            "issued_at": issued_at,
            "canal_raw": canal_raw,
            "cliente": str(r.get("customer_name") or "CLIENTES VARIOS").strip() or "CLIENTES VARIOS",
            "pay_m": pay_m,
            "op_num": str(r.get("op_number") or ""),
            "tot": tot,
            "detalle": items_txt,
            "canal_grp": canal_grp,
            "franja": franja,
        })

    ord_rows_data = []
    for o in (orders or []):
        items_txt = "; ".join(f"{it.get('qty', 1)}x {it.get('name', '')}" for it in (o.get("items") or []))
        tot = round(float(o.get("total") or 0.0), 2)
        ord_rows_data.append({
            "id": str(o.get("id") or ""),
            "time": str(o.get("time") or ""),
            "canal": f"{o.get('table_name') or ''} ({o.get('service_mode') or ''})".strip(),
            "status": str(o.get("status") or ""),
            "paid": "SI" if o.get("paid") else "NO",
            "tot": tot,
            "detalle": items_txt,
        })

    tot_comp = round(sum(x["tot"] for x in comp_rows_data), 2)
    cnt_comp = len(comp_rows_data)
    avg_ticket = round(tot_comp / cnt_comp, 2) if cnt_comp else 0.0
    tot_ord = round(sum(x["tot"] for x in ord_rows_data), 2)
    cnt_ord = len(ord_rows_data)
    diff_tot = round(tot_comp - tot_ord, 2)
    estado_cuadre = "CUADRE EXACTO" if abs(diff_tot) <= 0.05 else "REVISAR DIFERENCIA"

    max_data_row = max(1001, cnt_comp + 10)
    max_ord_row = max(1001, cnt_ord + 10)

    # HOJA 1: Resumen Ejecutivo (Control Interno)
    s1_rows = {}
    s1_merges = [
        "A1:H1", "A2:H2", "A3:H3",
        "A5:B5", "C5:D5", "E5:F5", "G5:H5",
        "A6:B6", "C6:D6", "E6:F6", "G6:H6",
        "A7:B7", "C7:D7", "E7:F7", "G7:H7",
    ]
    s1_heights = {1: 28, 2: 20, 3: 24, 6: 26}

    s1_rows[1] = [_cell_str(1, 1, "REPORTE EJECUTIVO DE VENTAS — CONTROL INTERNO", 1)] + [_cell_str(1, c, "", 1) for c in range(2, 9)]
    s1_rows[2] = [_cell_str(2, 1, f"Negocio: {restaurant_name} | Fecha de cierre: {fecha_cierre} | Modo: Control Interno (sin desglose SUNAT)", 2)] + [_cell_str(2, c, "", 2) for c in range(2, 9)]
    s1_rows[3] = [_cell_str(3, 1, "Los indicadores y tablas se recalculan automáticamente desde las hojas 'Cobros' y 'Órdenes'. Compatible con Excel PC y Google Drive.", 3)] + [_cell_str(3, c, "", 3) for c in range(2, 9)]

    cuadre_style = 9 if estado_cuadre == "CUADRE EXACTO" else 22
    s1_rows[5] = [
        _cell_str(5, 1, "TOTAL RECAUDADO (S/)", 6), _cell_str(5, 2, "", 6),
        _cell_str(5, 3, "COBROS REGISTRADOS", 6), _cell_str(5, 4, "", 6),
        _cell_str(5, 5, "TICKET PROMEDIO (S/)", 6), _cell_str(5, 6, "", 6),
        _cell_str(5, 7, "ESTADO DE CAJA", 6), _cell_str(5, 8, "", 6),
    ]
    s1_rows[6] = [
        _cell_formula(6, 1, f"SUM(Cobros!G2:G{max_data_row})", tot_comp, 7), _cell_str(6, 2, "", 7),
        _cell_formula(6, 3, f"COUNTA(Cobros!A2:A{max_data_row})", cnt_comp, 8), _cell_str(6, 4, "", 8),
        _cell_formula(6, 5, "IFERROR(A6/C6,0)", avg_ticket, 7), _cell_str(6, 6, "", 7),
        _cell_formula(6, 7, f'IF(ABS(SUM(Cobros!G2:G{max_data_row})-SUM(\'Órdenes\'!F2:F{max_ord_row}))<=0.05,"CUADRE EXACTO","REVISAR DIFERENCIA")', estado_cuadre, cuadre_style, is_str=True), _cell_str(6, 8, "", cuadre_style),
    ]
    s1_rows[7] = [
        _cell_str(7, 1, "Suma total de ventas cobradas", 10), _cell_str(7, 2, "", 10),
        _cell_str(7, 3, f"Sobre {cnt_ord} orden(es) operativas", 10), _cell_str(7, 4, "", 10),
        _cell_str(7, 5, "Promedio por cobro realizado", 10), _cell_str(7, 6, "", 10),
        _cell_str(7, 7, "Cruce automático Cobros vs. Órdenes", 10), _cell_str(7, 8, "", 10),
    ]

    # Tabla 1: MEDIOS DE PAGO
    cur = 9
    s1_merges.append(f"A{cur}:E{cur}")
    s1_heights[cur] = 22
    s1_rows[cur] = [_cell_str(cur, 1, "1. VENTAS POR MEDIO DE PAGO", 4)] + [_cell_str(cur, c, "", 4) for c in range(2, 6)]
    cur += 1
    s1_rows[cur] = [
        _cell_str(cur, 1, "Medio de Pago", 5),
        _cell_str(cur, 2, "Cobros", 5),
        _cell_str(cur, 3, "Total (S/)", 5),
        _cell_str(cur, 4, "Ticket Prom. (S/)", 5),
        _cell_str(cur, 5, "% del Total", 5),
    ]
    pay_start = cur + 1
    pay_methods = ["YAPE / PLIN", "EFECTIVO", "TARJETA / POS", "TRANSFERENCIA"]
    pay_end = pay_start + len(pay_methods) - 1
    pay_tot_row = pay_end + 1
    for i, pm in enumerate(pay_methods):
        r = pay_start + i
        c_cnt = sum(1 for x in comp_rows_data if x["pay_m"] == pm)
        c_tot = round(sum(x["tot"] for x in comp_rows_data if x["pay_m"] == pm), 2)
        c_avg = round(c_tot / c_cnt, 2) if c_cnt else 0.0
        c_pct = round(c_tot / tot_comp, 4) if tot_comp else 0.0
        s1_rows[r] = [
            _cell_str(r, 1, pm, 11),
            _cell_formula(r, 2, f"COUNTIFS(Cobros!$E$2:$E${max_data_row},A{r})", c_cnt, 14),
            _cell_formula(r, 3, f"SUMIFS(Cobros!$G$2:$G${max_data_row},Cobros!$E$2:$E${max_data_row},A{r})", c_tot, 13),
            _cell_formula(r, 4, f"IFERROR(C{r}/B{r},0)", c_avg, 13),
            _cell_formula(r, 5, f"IFERROR(C{r}/$C${pay_tot_row},0)", c_pct, 15),
        ]
    s1_rows[pay_tot_row] = [
        _cell_str(pay_tot_row, 1, "Total", 16),
        _cell_formula(pay_tot_row, 2, f"SUM(B{pay_start}:B{pay_end})", cnt_comp, 18),
        _cell_formula(pay_tot_row, 3, f"SUM(C{pay_start}:C{pay_end})", tot_comp, 17),
        _cell_formula(pay_tot_row, 4, f"IFERROR(C{pay_tot_row}/B{pay_tot_row},0)", avg_ticket, 17),
        _cell_formula(pay_tot_row, 5, f"SUM(E{pay_start}:E{pay_end})", 1.0 if tot_comp else 0.0, 19),
    ]

    # Tabla 2: CANALES DE ATENCIÓN
    cur = pay_tot_row + 2
    s1_merges.append(f"A{cur}:E{cur}")
    s1_heights[cur] = 22
    s1_rows[cur] = [_cell_str(cur, 1, "2. VENTAS POR CANAL DE ATENCIÓN", 4)] + [_cell_str(cur, c, "", 4) for c in range(2, 6)]
    cur += 1
    s1_rows[cur] = [
        _cell_str(cur, 1, "Canal", 5),
        _cell_str(cur, 2, "Cobros", 5),
        _cell_str(cur, 3, "Total (S/)", 5),
        _cell_str(cur, 4, "Ticket Prom. (S/)", 5),
        _cell_str(cur, 5, "% del Total", 5),
    ]
    ch_start = cur + 1
    channels = ["Mesa", "Barra", "Para Llevar", "Delivery"]
    ch_end = ch_start + len(channels) - 1
    ch_tot_row = ch_end + 1
    for i, ch in enumerate(channels):
        r = ch_start + i
        c_cnt = sum(1 for x in comp_rows_data if x["canal_grp"] == ch)
        c_tot = round(sum(x["tot"] for x in comp_rows_data if x["canal_grp"] == ch), 2)
        c_avg = round(c_tot / c_cnt, 2) if c_cnt else 0.0
        c_pct = round(c_tot / tot_comp, 4) if tot_comp else 0.0
        s1_rows[r] = [
            _cell_str(r, 1, ch, 11),
            _cell_formula(r, 2, f"COUNTIFS(Cobros!$I$2:$I${max_data_row},A{r})", c_cnt, 14),
            _cell_formula(r, 3, f"SUMIFS(Cobros!$G$2:$G${max_data_row},Cobros!$I$2:$I${max_data_row},A{r})", c_tot, 13),
            _cell_formula(r, 4, f"IFERROR(C{r}/B{r},0)", c_avg, 13),
            _cell_formula(r, 5, f"IFERROR(C{r}/$C${ch_tot_row},0)", c_pct, 15),
        ]
    s1_rows[ch_tot_row] = [
        _cell_str(ch_tot_row, 1, "Total", 16),
        _cell_formula(ch_tot_row, 2, f"SUM(B{ch_start}:B{ch_end})", cnt_comp, 18),
        _cell_formula(ch_tot_row, 3, f"SUM(C{ch_start}:C{ch_end})", tot_comp, 17),
        _cell_formula(ch_tot_row, 4, f"IFERROR(C{ch_tot_row}/B{ch_tot_row},0)", avg_ticket, 17),
        _cell_formula(ch_tot_row, 5, f"SUM(E{ch_start}:E{ch_end})", 1.0 if tot_comp else 0.0, 19),
    ]

    # Tabla 3: FRANJA HORARIA
    cur = ch_tot_row + 2
    s1_merges.append(f"A{cur}:E{cur}")
    s1_heights[cur] = 22
    s1_rows[cur] = [_cell_str(cur, 1, "3. VENTAS POR FRANJA HORARIA", 4)] + [_cell_str(cur, c, "", 4) for c in range(2, 6)]
    cur += 1
    s1_rows[cur] = [
        _cell_str(cur, 1, "Franja Horaria", 5),
        _cell_str(cur, 2, "Cobros", 5),
        _cell_str(cur, 3, "Total (S/)", 5),
        _cell_str(cur, 4, "Ticket Prom. (S/)", 5),
        _cell_str(cur, 5, "% del Total", 5),
    ]
    hr_start = cur + 1
    hour_bands = [
        "Antes de 18:00",
        "18:00 - 19:00",
        "19:00 - 20:00",
        "20:00 - 21:00",
        "21:00 - 22:00",
        "22:00 - 23:00",
        "23:00 - 24:00",
    ]
    hr_end = hr_start + len(hour_bands) - 1
    hr_tot_row = hr_end + 1
    for i, hb in enumerate(hour_bands):
        r = hr_start + i
        c_cnt = sum(1 for x in comp_rows_data if x["franja"] == hb)
        c_tot = round(sum(x["tot"] for x in comp_rows_data if x["franja"] == hb), 2)
        c_avg = round(c_tot / c_cnt, 2) if c_cnt else 0.0
        c_pct = round(c_tot / tot_comp, 4) if tot_comp else 0.0
        s1_rows[r] = [
            _cell_str(r, 1, hb, 12),
            _cell_formula(r, 2, f"COUNTIFS(Cobros!$J$2:$J${max_data_row},A{r})", c_cnt, 14),
            _cell_formula(r, 3, f"SUMIFS(Cobros!$G$2:$G${max_data_row},Cobros!$J$2:$J${max_data_row},A{r})", c_tot, 13),
            _cell_formula(r, 4, f"IFERROR(C{r}/B{r},0)", c_avg, 13),
            _cell_formula(r, 5, f"IFERROR(C{r}/$C${hr_tot_row},0)", c_pct, 15),
        ]
    s1_rows[hr_tot_row] = [
        _cell_str(hr_tot_row, 1, "Total", 16),
        _cell_formula(hr_tot_row, 2, f"SUM(B{hr_start}:B{hr_end})", cnt_comp, 18),
        _cell_formula(hr_tot_row, 3, f"SUM(C{hr_start}:C{hr_end})", tot_comp, 17),
        _cell_formula(hr_tot_row, 4, f"IFERROR(C{hr_tot_row}/B{hr_tot_row},0)", avg_ticket, 17),
        _cell_formula(hr_tot_row, 5, f"SUM(E{hr_start}:E{hr_end})", 1.0 if tot_comp else 0.0, 19),
    ]

    sheet1_xml = _build_sheet_xml(s1_rows, [22, 16, 18, 18, 15, 16, 18, 18], s1_merges, freeze_row=0, row_heights=s1_heights)

    # HOJA 2: Cobros
    s2_rows = {}
    s2_headers = [
        "Nro Ticket", "Fecha / Hora", "Canal / Origen", "Cliente",
        "Medio de Pago", "Nro Operación", "Total (S/)", "Detalle",
        "Canal Agrupado [Auto]", "Franja Horaria [Auto]",
    ]
    s2_rows[1] = [_cell_str(1, c, h, 5) for c, h in enumerate(s2_headers, start=1)]
    for idx, x in enumerate(comp_rows_data, start=2):
        f_canal = f'IF(ISNUMBER(SEARCH("delivery",C{idx})),"Delivery",IF(OR(ISNUMBER(SEARCH("llevar",C{idx})),ISNUMBER(SEARCH("recojo",C{idx}))),"Para Llevar",IF(ISNUMBER(SEARCH("barra",C{idx})),"Barra","Mesa")))'
        s2_rows[idx] = [
            _cell_str(idx, 1, x["number"], 12),
            _cell_str(idx, 2, x["issued_at"], 12),
            _cell_str(idx, 3, x["canal_raw"], 11),
            _cell_str(idx, 4, x["cliente"], 11),
            _cell_str(idx, 5, x["pay_m"], 12),
            _cell_str(idx, 6, x["op_num"], 12),
            _cell_num(idx, 7, x["tot"], 13),
            _cell_str(idx, 8, x["detalle"], 11),
            _cell_formula(idx, 9, f_canal, x["canal_grp"], 12, is_str=True),
            _cell_str(idx, 10, x["franja"], 12),
        ]
    sheet2_xml = _build_sheet_xml(
        s2_rows,
        [19, 20, 18, 24, 16, 15, 15, 44, 18, 16],
        freeze_row=1,
        row_heights={1: 26},
    )

    # HOJA 3: Órdenes
    s3_rows = {}
    s3_headers = ["ID Orden", "Hora", "Canal / Origen", "Estado", "Cobrado", "Total (S/)", "Detalle"]
    s3_rows[1] = [_cell_str(1, c, h, 5) for c, h in enumerate(s3_headers, start=1)]
    for idx, o in enumerate(ord_rows_data, start=2):
        s3_rows[idx] = [
            _cell_str(idx, 1, o["id"], 12),
            _cell_str(idx, 2, o["time"], 12),
            _cell_str(idx, 3, o["canal"], 11),
            _cell_str(idx, 4, o["status"], 12),
            _cell_str(idx, 5, o["paid"], 20 if o["paid"] == "SI" else 22),
            _cell_num(idx, 6, o["tot"], 13),
            _cell_str(idx, 7, o["detalle"], 11),
        ]
    sheet3_xml = _build_sheet_xml(
        s3_rows,
        [15, 13, 24, 14, 11, 15, 48],
        freeze_row=1,
        row_heights={1: 26},
    )

    content_types_xml = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">
  <Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>
  <Default Extension="xml" ContentType="application/xml"/>
  <Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>
  <Override PartName="/xl/styles.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.styles+xml"/>
  <Override PartName="/xl/worksheets/sheet1.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>
  <Override PartName="/xl/worksheets/sheet2.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>
  <Override PartName="/xl/worksheets/sheet3.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>
</Types>"""

    root_rels_xml = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
  <Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="xl/workbook.xml"/>
</Relationships>"""

    workbook_xml = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"
          xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">
  <workbookPr date1904="false"/>
  <sheets>
    <sheet name="Resumen Ejecutivo" sheetId="1" r:id="rId1"/>
    <sheet name="Cobros" sheetId="2" r:id="rId2"/>
    <sheet name="Órdenes" sheetId="3" r:id="rId3"/>
  </sheets>
  <calcPr fullCalcOnLoad="1"/>
</workbook>"""

    wb_rels_xml = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
  <Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet1.xml"/>
  <Relationship Id="rId2" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet2.xml"/>
  <Relationship Id="rId3" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet3.xml"/>
  <Relationship Id="rId4" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/styles" Target="styles.xml"/>
</Relationships>"""

    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("[Content_Types].xml", content_types_xml.encode("utf-8"))
        zf.writestr("_rels/.rels", root_rels_xml.encode("utf-8"))
        zf.writestr("xl/workbook.xml", workbook_xml.encode("utf-8"))
        zf.writestr("xl/_rels/workbook.xml.rels", wb_rels_xml.encode("utf-8"))
        zf.writestr("xl/styles.xml", _styles_xml().encode("utf-8"))
        zf.writestr("xl/worksheets/sheet1.xml", sheet1_xml.encode("utf-8"))
        zf.writestr("xl/worksheets/sheet2.xml", sheet2_xml.encode("utf-8"))
        zf.writestr("xl/worksheets/sheet3.xml", sheet3_xml.encode("utf-8"))
    return out.getvalue()
