"""
========================================================================================
Aplicación Web: Extractor de Ortofotos PNOA (España) para AutoCAD
Desarrollador: Especialista SIG y Desarrollador Senior en Python
Descripción:
    Automatiza la extracción de ortofotografías aéreas georreferenciadas de máxima
    resolución del Plan Nacional de Ortofotografía Aérea (IGN PNOA) a partir de
    polilíneas cerradas delimitadas en planos CAD (.dxf).
    
    Genera para cada polígono la georreferenciación estándar requerida
    por AutoCAD, AutoCAD Map 3D, Civil 3D y BricsCAD:
      1. {nombre}.tif -> Imagen raster descargada del servicio WMS.
      2. {nombre}.tfw -> Archivo de calibración espacial (World File) con coordenadas exactas.

    Incluye:
      - Visor cartográfico interactivo (Satélite y PNOA WMS) para verificar la ubicación del DXF.
      - Sistema de resolución DNS ultra-resiliente (DoH fallback) para prevenir errores
        transitorios de red [Errno 11002 getaddrinfo failed] con www.ign.es.
      - Control estricto de límites de MapServer (máx. 4096 px) y modo mosaico/teselas continuo.

Comando de instalación de dependencias:
    pip install streamlit ezdxf shapely pyproj requests pandas folium streamlit-folium

Comando para ejecutar la aplicación:
    streamlit run app.py
========================================================================================
"""

import io
import os
import re
import ssl
import json
import math
import socket
import zipfile
import urllib.request
from urllib.parse import urlparse
import traceback
import concurrent.futures
import unicodedata
from typing import List, Dict, Any, Tuple, Optional

import sys
from pathlib import Path

# Asegurar que el directorio de la aplicación siempre esté en sys.path
_APP_DIR = str(Path(__file__).resolve().parent)
if _APP_DIR not in sys.path:
    sys.path.insert(0, _APP_DIR)

import streamlit as st
import streamlit.components.v1 as components

# Streamlit Page Config debe ser la primera llamada de Streamlit
st.set_page_config(
    page_title="GeoRaster to CAD | Extractor Georreferenciado Universal",
    page_icon="🌍",
    layout="wide",
    initial_sidebar_state="expanded"
)

import pandas as pd
import requests
from requests.adapters import HTTPAdapter
from urllib3.util import Retry
import urllib3
urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
import shapefile
import ezdxf
from shapely.geometry import Polygon, LineString, MultiLineString, shape
from shapely.ops import polygonize
from pyproj import CRS, Transformer
from pyproj.database import query_crs_info
import folium
from folium.plugins import Draw, LocateControl
from streamlit_folium import st_folium
from PIL import Image, ImageDraw, ImageChops
Image.MAX_IMAGE_PIXELS = None  # Permitir ensamblado y procesamiento de imágenes y mosaicos de gran tamaño sin límite artificial
import xml.etree.ElementTree as ET
import importlib
import wms_bot
importlib.reload(wms_bot)
from wms_bot import render_floating_assistant_button, show_wms_assistant_dialog


# --------------------------------------------------------------------------------------
# 0. SISTEMA DE RESOLUCIÓN DNS ULTRA-RESILIENTE (DOH FALLBACK PARA IGN EN WINDOWS)
# --------------------------------------------------------------------------------------
if os.name == "nt" and not getattr(socket, "_is_resilient_dns_patched", False):
    _orig_getaddrinfo = socket.getaddrinfo
    _dns_cache: Dict[str, str] = {}
    _KNOWN_IGN_IPS = [
        "3.166.160.90",
        "3.166.160.37",
        "3.166.160.84",
        "3.166.160.66",
        "18.173.166.12",
        "18.173.166.45"
    ]

    def _resolve_host_fallback(hostname: str) -> Optional[str]:
        host_lower = str(hostname).lower()
        if not hostname or ("ign.es" not in host_lower and "idee.es" not in host_lower):
            return None
        if hostname in _dns_cache:
            return _dns_cache[hostname]
        
        # 1. Resolver vía Google DoH directamente a la IP 8.8.8.8 (sin requerir DNS local)
        try:
            ctx = ssl.create_default_context()
            ctx.check_hostname = False
            ctx.verify_mode = ssl.CERT_NONE
            req = urllib.request.Request(
                f"https://8.8.8.8/resolve?name={hostname}&type=A",
                headers={"Host": "dns.google", "User-Agent": "curl/7.68.0"}
            )
            with urllib.request.urlopen(req, timeout=4, context=ctx) as r:
                data = json.loads(r.read().decode())
                for item in data.get("Answer", []):
                    if item.get("type") == 1:
                        ip = item.get("data")
                        _dns_cache[hostname] = ip
                        return ip
        except Exception:
            pass

        # 2. Resolver vía Cloudflare DoH directamente a la IP 1.1.1.1
        try:
            ctx = ssl.create_default_context()
            ctx.check_hostname = False
            ctx.verify_mode = ssl.CERT_NONE
            req = urllib.request.Request(
                f"https://1.1.1.1/dns-query?name={hostname}&type=A",
                headers={"Accept": "application/dns-json", "User-Agent": "curl/7.68.0"}
            )
            with urllib.request.urlopen(req, timeout=4, context=ctx) as r:
                data = json.loads(r.read().decode())
                for item in data.get("Answer", []):
                    if item.get("type") == 1:
                        ip = item.get("data")
                        _dns_cache[hostname] = ip
                        return ip
        except Exception:
            pass

        # 3. Fallback estático de IPs CloudFront del IGN
        if "ign.es" in hostname.lower():
            ip = _KNOWN_IGN_IPS[0]
            _dns_cache[hostname] = ip
            return ip

        return None

    def _resilient_getaddrinfo(host, port, family=0, type=0, proto=0, flags=0):
        try:
            return _orig_getaddrinfo(host, port, family, type, proto, flags)
        except socket.gaierror as e:
            fallback_ip = _resolve_host_fallback(str(host))
            if fallback_ip:
                return _orig_getaddrinfo(fallback_ip, port, socket.AF_INET, type, proto, flags)
            raise e

    socket.getaddrinfo = _resilient_getaddrinfo
    socket._is_resilient_dns_patched = True


# --------------------------------------------------------------------------------------
# 1. UTILIDADES Y SANITIZACIÓN DE NOMBRES
# --------------------------------------------------------------------------------------
def sanitize_filename(name: str) -> str:
    """
    Sanitiza nombres de archivo reemplazando caracteres especiales, tildes y espacios
    por guiones bajos, asegurando compatibilidad multiplataforma y con AutoCAD.
    """
    if not name:
        return "ortofoto"
    clean = re.sub(r"[^\w\-]", "_", str(name).strip())
    clean = re.sub(r"_+", "_", clean).strip("_")
    return clean or "ortofoto"


def format_file_size(num_bytes: int) -> str:
    """
    Formatea tamaños de bytes de forma legible y clara (B, KB, MB, GB).
    """
    if num_bytes < 1024:
        return f"{num_bytes} B"
    elif num_bytes < 1024 * 1024:
        return f"{num_bytes / 1024:.1f} KB"
    else:
        return f"{num_bytes / (1024 * 1024):.2f} MB"


def create_resilient_session(timeout: int = 35) -> requests.Session:
    """
    Crea una sesión HTTP con reintentos exponenciales automáticos para mitigar caídas.
    """
    session = requests.Session()
    session.verify = False
    retries = Retry(
        total=5,
        backoff_factor=1.5,
        status_forcelist=[429, 500, 502, 503, 504],
        raise_on_status=False
    )
    adapter = HTTPAdapter(max_retries=retries)
    session.mount("https://", adapter)
    session.mount("http://", adapter)
    return session


# --------------------------------------------------------------------------------------
# 2. LECTURA Y EXTRACCIÓN DE POLÍGONOS CAD (ezdxf & shapely)
# --------------------------------------------------------------------------------------
def load_dxf_document(file_bytes: bytes) -> ezdxf.document.Drawing:
    """
    Carga de forma robusta un archivo DXF desde memoria, normalizando saltos de línea (CRLF)
    y gestionando codificaciones comunes de planos AutoCAD en España (UTF-8, CP1252, Latin-1).
    """
    for encoding in ["utf-8", "cp1252", "latin-1", "iso-8859-1"]:
        try:
            raw_text = file_bytes.decode(encoding, errors="surrogateescape")
            normalized_text = raw_text.replace("\r\n", "\n").replace("\r", "\n")
            doc = ezdxf.read(io.StringIO(normalized_text))
            return doc
        except Exception:
            continue

    try:
        doc, _ = ezdxf.recover.read(io.BytesIO(file_bytes))
        return doc
    except Exception as err:
        raise ValueError(f"No fue posible interpretar el archivo DXF: {err}")


def get_recommended_resolution(area_m2: float) -> Tuple[float, str, str]:
    """
    Calcula la resolución óptima recomendada (m/px) en función del tamaño del área (m²):
      - < 5.000 m² (< 0.5 ha): 0.25 m/px - Muy Alta (Edificación, solares y detalle máximo)
      - 5.000 a 25.000 m² (0.5 a 2.5 ha): 0.50 m/px - Alta (Parcelas residenciales / naves)
      - 25.000 a 150.000 m² (2.5 a 15 ha): 1.00 m/px - Estándar (Urbanizaciones y obras civiles)
      - 150.000 a 1.000.000 m² (15 a 100 ha): 2.00 m/px - Normal (Grandes fincas rústicas)
      - > 1.000.000 m² (> 100 ha): 4.00 m/px - Panorámica (Escala comarcal y territorial)
    """
    if area_m2 < 5000:
        return 0.25, "0.25 m/px (Muy Alta)", "Solares y edificación (< 0.5 ha)"
    elif area_m2 < 25000:
        return 0.50, "0.50 m/px (Alta)", "Parcelas y naves (0.5 a 2.5 ha)"
    elif area_m2 < 150000:
        return 1.00, "1.00 m/px (Estándar)", "Urbanizaciones y obras (2.5 a 15 ha)"
    elif area_m2 < 1000000:
        return 2.00, "2.00 m/px (Normal)", "Grandes fincas e infraestructuras (15 a 100 ha)"
    else:
        return 4.00, "4.00 m/px (Panorámica)", "Escala territorial (> 100 ha)"


def parse_dxf_polygons(file_bytes: bytes, filename: str, service_tag: str = "pnoa") -> List[Dict[str, Any]]:
    """
    Extrae todas las polilíneas cerradas (LWPOLYLINE y POLYLINE con closed=True)
    del espacio modelo del DXF y calcula su Bounding Box, área y vértices.
    Soporta también ensamblado y poligonización de mallas de líneas sueltas (LINE) y polilíneas abiertas.
    """
    doc = load_dxf_document(file_bytes)
    msp = doc.modelspace()
    
    extracted_polygons: List[Dict[str, Any]] = []
    base_file_prefix = os.path.splitext(sanitize_filename(filename))[0]
    polygon_counter = 1

    unclosed_line_strings: List[LineString] = []
    lines_for_polygonize: List[LineString] = []

    for entity in msp.query("LWPOLYLINE POLYLINE"):
        try:
            dxftype = entity.dxftype()
            layer = getattr(entity.dxf, "layer", "0")
            pts: List[Tuple[float, float]] = []

            if dxftype == "LWPOLYLINE":
                pts = [(float(p[0]), float(p[1])) for p in entity.get_points("xy")]
            elif dxftype == "POLYLINE":
                pts = [(float(p.x), float(p.y)) for p in entity.points()]

            if len(pts) < 3:
                if len(pts) == 2:
                    unclosed_line_strings.append(LineString(pts))
                continue

            is_cad_closed = bool(entity.is_closed)
            is_geom_closed = (abs(pts[0][0] - pts[-1][0]) < 1e-5 and abs(pts[0][1] - pts[-1][1]) < 1e-5)

            if not (is_cad_closed or is_geom_closed):
                unclosed_line_strings.append(LineString(pts))
                continue

            poly = Polygon(pts)
            if not poly.is_valid:
                try:
                    poly = poly.buffer(0)
                except Exception:
                    pass
            if poly.is_empty or not hasattr(poly, "bounds"):
                continue

            minx, miny, maxx, maxy = poly.bounds
            width = maxx - minx
            height = maxy - miny

            if width <= 0.001 or height <= 0.001:
                continue

            clean_layer = sanitize_filename(layer)
            clean_tag = sanitize_filename(service_tag)
            output_name = f"{base_file_prefix}_{clean_tag}_{clean_layer}_p{polygon_counter}"

            # Calcular resolución recomendada según el tamaño de la superficie
            rec_res, rec_label, _ = get_recommended_resolution(poly.area)

            extracted_polygons.append({
                "incluir": True,
                "id": polygon_counter,
                "capa": layer,
                "nombre_archivo": output_name,
                "resolucion_m_px": rec_res,
                "calidad_sugerida": rec_label,
                "ancho_m": round(width, 2),
                "alto_m": round(height, 2),
                "area_m2": round(poly.area, 2),
                "num_vertices": len(pts),
                "bounds": (minx, miny, maxx, maxy),
                "pts": pts
            })
            polygon_counter += 1

        except Exception:
            continue

    # Lectura de entidades CIRCLE (Afecciones, buffers o límites radiales)
    for circle in msp.query("CIRCLE"):
        try:
            layer = getattr(circle.dxf, "layer", "0")
            c_center = circle.dxf.center
            radius = float(circle.dxf.radius)
            if radius <= 0.1:
                continue

            cx_c, cy_c = float(c_center.x), float(c_center.y)
            num_pts = 36
            circle_pts = [
                (
                    cx_c + radius * math.cos(2 * math.pi * i / num_pts),
                    cy_c + radius * math.sin(2 * math.pi * i / num_pts)
                )
                for i in range(num_pts)
            ]
            circle_pts.append(circle_pts[0])
            poly = Polygon(circle_pts)
            minx, miny, maxx, maxy = poly.bounds
            width = maxx - minx
            height = maxy - miny
            if width <= 0.001 or height <= 0.001:
                continue

            clean_layer = sanitize_filename(layer)
            clean_tag = sanitize_filename(service_tag)
            output_name = f"{base_file_prefix}_{clean_tag}_{clean_layer}_circ{polygon_counter}"
            rec_res, rec_label, _ = get_recommended_resolution(poly.area)

            extracted_polygons.append({
                "incluir": True,
                "id": polygon_counter,
                "capa": f"{layer} (Círculo)",
                "nombre_archivo": output_name,
                "resolucion_m_px": rec_res,
                "calidad_sugerida": rec_label,
                "ancho_m": round(width, 2),
                "alto_m": round(height, 2),
                "area_m2": round(poly.area, 2),
                "num_vertices": len(circle_pts),
                "bounds": (minx, miny, maxx, maxy),
                "pts": circle_pts
            })
            polygon_counter += 1
        except Exception:
            continue

    # Lectura de entidades LINE sueltas del espacio modelo
    for line_ent in msp.query("LINE"):
        try:
            p_s = line_ent.dxf.start
            p_e = line_ent.dxf.end
            sx, sy = float(p_s.x), float(p_s.y)
            ex, ey = float(p_e.x), float(p_e.y)
            if (sx - ex) ** 2 + (sy - ey) ** 2 > 1e-8:
                lines_for_polygonize.append(LineString([(sx, sy), (ex, ey)]))
        except Exception:
            continue

    # Poligonización de líneas sueltas y polilíneas abiertas conectadas
    all_raw_lines = lines_for_polygonize + unclosed_line_strings
    if all_raw_lines:
        try:
            malla_polys = list(polygonize(all_raw_lines))
            for m_poly in malla_polys:
                if not m_poly.is_valid or m_poly.area <= 0.01:
                    continue
                minx, miny, maxx, maxy = m_poly.bounds
                width = maxx - minx
                height = maxy - miny
                if width <= 0.001 or height <= 0.001:
                    continue

                # Evitar duplicar polígonos ya añadidos
                is_duplicate = False
                for ep in extracted_polygons:
                    if abs(ep["area_m2"] - m_poly.area) < 0.1:
                        try:
                            ep_poly = Polygon(ep["pts"])
                            if m_poly.equals_exact(ep_poly, tolerance=0.1):
                                is_duplicate = True
                                break
                        except Exception:
                            pass
                if is_duplicate:
                    continue

                poly_pts = [(float(c[0]), float(c[1])) for c in m_poly.exterior.coords]
                clean_layer = "LINE_POLIGONO"
                clean_tag = sanitize_filename(service_tag)
                output_name = f"{base_file_prefix}_{clean_tag}_{clean_layer}_p{polygon_counter}"
                rec_res, rec_label, _ = get_recommended_resolution(m_poly.area)

                extracted_polygons.append({
                    "incluir": True,
                    "id": polygon_counter,
                    "capa": "LINE (Malla de líneas)",
                    "nombre_archivo": output_name,
                    "resolucion_m_px": rec_res,
                    "calidad_sugerida": rec_label,
                    "ancho_m": round(width, 2),
                    "alto_m": round(height, 2),
                    "area_m2": round(m_poly.area, 2),
                    "num_vertices": len(poly_pts),
                    "bounds": (minx, miny, maxx, maxy),
                    "pts": poly_pts
                })
                polygon_counter += 1
        except Exception:
            pass

    return extracted_polygons


def extract_kml_bytes_from_kmz(file_bytes: bytes) -> bytes:
    """Extrae el archivo XML .kml principal contenido en un archivo comprimido .kmz."""
    with zipfile.ZipFile(io.BytesIO(file_bytes)) as zf:
        kml_files = [n for n in zf.namelist() if n.lower().endswith(".kml")]
        if not kml_files:
            raise ValueError("El archivo KMZ no contiene ningún archivo .kml válido.")
        return zf.read(kml_files[0])


def detect_epsg_from_lonlat(lon: float, lat: float) -> List[Dict[str, Any]]:
    """
    Calcula el sistema de proyección UTM o regional recomendado (EPSG)
    a partir de las coordenadas geográficas reales (Longitud, Latitud WGS 84).
    """
    recommendations: List[Dict[str, Any]] = []
    utm_zone = int(math.floor((lon + 180.0) / 6.0)) + 1
    is_north = (lat >= 0)

    # 1. España Peninsular y Baleares
    if 35.0 <= lat <= 44.5 and -10.0 <= lon <= 5.0:
        zone = 29 if lon <= -6.0 else (30 if lon <= 0.0 else 31)
        recommendations.append({
            "code": 25800 + zone,
            "name": f"ETRS89 / UTM zone {zone}N (EPSG:{25800 + zone})",
            "region": f"🇪🇸 España Peninsular (Huso {zone})",
            "reason": f"Ubicación geográfica detectada en España (Lat: {lat:.4f}°, Lon: {lon:.4f}°).",
            "confidence": "Muy Alta"
        })
    # Islas Canarias
    elif 27.0 <= lat <= 30.0 and -19.0 <= lon <= -13.0:
        recommendations.append({
            "code": 32628,
            "name": "WGS 84 / UTM zone 28N (EPSG:32628)",
            "region": "🇪🇸 Islas Canarias (España)",
            "reason": "Ubicación geográfica en el archipiélago canario.",
            "confidence": "Muy Alta"
        })

    # Suecia / Escandinavia
    if 55.0 <= lat <= 69.5 and 10.5 <= lon <= 24.5:
        recommendations.append({
            "code": 3006,
            "name": "SWEREF99 TM (EPSG:3006)",
            "region": "🇸🇪 Suecia (SWEREF99 TM Oficial)",
            "reason": f"Ubicación geográfica detectada en Suecia (Lat: {lat:.4f}°, Lon: {lon:.4f}°).",
            "confidence": "Muy Alta"
        })

    # 2. Colombia
    if -4.5 <= lat <= 13.5 and -80.0 <= lon <= -66.0:
        if 4.0 <= lat <= 5.5 and -75.0 <= lon <= -73.5:
            recommendations.append({
                "code": 3116,
                "name": "MAGNA-SIRGAS / Colombia Bogota zone (EPSG:3116)",
                "region": "🇨🇴 Colombia (Bogotá D.C. / Cundinamarca)",
                "reason": f"Ubicación geográfica detectada en Bogotá D.C. / Sabana de Bogotá (Lat: {lat:.4f}°, Lon: {lon:.4f}°).",
                "confidence": "Muy Alta"
            })
            recommendations.append({
                "code": 9377,
                "name": "MAGNA-SIRGAS / Origen Nacional (EPSG:9377)",
                "region": "🇨🇴 Colombia (Proyección Oficial Nacional)",
                "reason": "Sistema nacional oficial único de Colombia.",
                "confidence": "Alta"
            })
        else:
            recommendations.append({
                "code": 9377,
                "name": "MAGNA-SIRGAS / Origen Nacional (EPSG:9377)",
                "region": "🇨🇴 Colombia (Proyección Oficial Nacional)",
                "reason": f"Ubicación geográfica detectada en Colombia (Lat: {lat:.4f}°, Lon: {lon:.4f}°).",
                "confidence": "Muy Alta"
            })
            recommendations.append({
                "code": 3116,
                "name": "MAGNA-SIRGAS / Colombia Bogota zone (EPSG:3116)",
                "region": "🇨🇴 Colombia (Bogotá D.C. / Cundinamarca)",
                "reason": "Zona central de Bogotá D.C. y Cundinamarca.",
                "confidence": "Media"
            })

    # 3. Australia
    if -45.0 <= lat <= -9.0 and 110.0 <= lon <= 155.0:
        if 48 <= utm_zone <= 58:
            recommendations.append({
                "code": 7800 + utm_zone,
                "name": f"GDA2020 / MGA zone {utm_zone} (EPSG:{7800 + utm_zone})",
                "region": f"🇦🇺 Australia (Map Grid of Australia Huso {utm_zone})",
                "reason": f"Ubicación geográfica en Australia (Zona MGA {utm_zone}).",
                "confidence": "Muy Alta"
            })

    # 4. Proyección Universal UTM Mundial
    generic_code = (32600 + utm_zone) if is_north else (32700 + utm_zone)
    hem_str = "Norte" if is_north else "Sur"
    recommendations.append({
        "code": generic_code,
        "name": f"WGS 84 / UTM zone {utm_zone}{'N' if is_north else 'S'} (EPSG:{generic_code})",
        "region": f"🌎 Proyección Universal UTM Huso {utm_zone} {hem_str}",
        "reason": f"Cálculo automático de Huso UTM según longitud ({lon:.4f}°).",
        "confidence": "Alta"
    })
    return recommendations


def parse_kml_or_kmz_polygons(
    file_bytes: bytes,
    filename: str,
    target_crs_str: str,
    service_tag: str = "pnoa"
) -> Tuple[List[Dict[str, Any]], Optional[Tuple[float, float]]]:
    """
    Extrae polígonos de archivos KML o KMZ de Google Earth, reproyectando las coordenadas
    geográficas WGS 84 (EPSG:4326) al sistema de coordenadas CAD activo (target_crs_str).
    Retorna la lista de polígonos y el centroide promedio (lon, lat) para recomendación inteligente de EPSG.
    """
    is_kmz = filename.lower().endswith(".kmz") or file_bytes[:4] == b"PK\x03\x04"
    if is_kmz:
        kml_bytes = extract_kml_bytes_from_kmz(file_bytes)
    else:
        kml_bytes = file_bytes

    try:
        root = ET.fromstring(kml_bytes)
    except Exception as e:
        raise ValueError(f"Error al interpretar el archivo XML del KML: {e}")

    transformer = Transformer.from_crs("EPSG:4326", target_crs_str, always_xy=True)

    extracted_polygons: List[Dict[str, Any]] = []
    base_file_prefix = os.path.splitext(sanitize_filename(filename))[0]
    polygon_counter = 1
    all_lons: List[float] = []
    all_lats: List[float] = []

    for pm in root.iter():
        if pm.tag.endswith("Placemark"):
            pm_name = f"Parcela_{polygon_counter}"
            for child in pm:
                if child.tag.endswith("name") and child.text:
                    pm_name = child.text.strip()
                    break

            # Buscar coordenadas en Polygon, MultiGeometry, LinearRing, LineString
            for el in pm.iter():
                if el.tag.endswith("coordinates") and el.text:
                    raw_text = el.text.strip()
                    lonlats: List[Tuple[float, float]] = []
                    for token in raw_text.split():
                        parts = token.split(",")
                        if len(parts) >= 2:
                            try:
                                lon = float(parts[0])
                                lat = float(parts[1])
                                if -180.0 <= lon <= 180.0 and -90.0 <= lat <= 90.0:
                                    lonlats.append((lon, lat))
                                    all_lons.append(lon)
                                    all_lats.append(lat)
                            except ValueError:
                                pass

                    if len(lonlats) >= 3:
                        # Asegurar cierre de polígono
                        if lonlats[0] != lonlats[-1]:
                            lonlats.append(lonlats[0])

                        cad_pts: List[Tuple[float, float]] = []
                        for lon, lat in lonlats:
                            try:
                                x, y = transformer.transform(lon, lat)
                                cad_pts.append((x, y))
                            except Exception:
                                pass

                        if len(cad_pts) >= 3:
                            poly = Polygon(cad_pts)
                            if poly.area > 0.01:
                                minx, miny, maxx, maxy = poly.bounds
                                width = maxx - minx
                                height = maxy - miny

                                clean_layer = sanitize_filename(pm_name)
                                clean_tag = sanitize_filename(service_tag)
                                output_name = f"{base_file_prefix}_{clean_tag}_{clean_layer}_p{polygon_counter}"
                                rec_res, rec_label, _ = get_recommended_resolution(poly.area)

                                extracted_polygons.append({
                                    "incluir": True,
                                    "id": polygon_counter,
                                    "capa": pm_name,
                                    "nombre_archivo": output_name,
                                    "resolucion_m_px": rec_res,
                                    "calidad_sugerida": rec_label,
                                    "ancho_m": round(width, 2),
                                    "alto_m": round(height, 2),
                                    "area_m2": round(poly.area, 2),
                                    "num_vertices": len(cad_pts),
                                    "bounds": (minx, miny, maxx, maxy),
                                    "pts": cad_pts,
                                    "origen": "kml"
                                })
                                polygon_counter += 1

    centroid = None
    if all_lons and all_lats:
        centroid = (sum(all_lons) / len(all_lons), sum(all_lats) / len(all_lats))

    return extracted_polygons, centroid


def parse_shapefile_zip(
    zip_bytes: bytes,
    filename: str,
    target_crs_str: str,
    service_tag: str = "pnoa"
) -> Tuple[List[Dict[str, Any]], Optional[CRS], Optional[Tuple[float, float]]]:
    """
    Extrae polígonos cerrados de un archivo Shapefile comprimido en formato .ZIP (.shp, .shx, .dbf, .prj).
    Soporta múltiples capas/shapefiles dentro del ZIP, geometrías de polígono (Polygon/MultiPolygon),
    polilíneas cerradas (PolyLine/PolyLineZ), mallas de líneas conectadas mediante poligonización automática,
    y envolventes de ámbito de trabajo para trazados lineales abiertos.
    Detecta automáticamente la proyección oficial desde el archivo .prj (WKT) y sincroniza o transforma
    las coordenadas al sistema CAD activo garantizando coincidencia espacial milimétrica.
    Retorna la lista de polígonos, el CRS oficial detectado y el centroide (lon, lat) para el visor interactivo.
    """
    try:
        z = zipfile.ZipFile(io.BytesIO(zip_bytes))
    except Exception as e:
        raise ValueError(f"El archivo subido no es un archivo .ZIP válido: {e}")

    shp_names = [n for n in z.namelist() if n.lower().endswith(".shp") and not n.startswith("__MACOSX") and not "/." in n]
    if not shp_names:
        raise ValueError("El archivo .ZIP no contiene ningún archivo '.shp'. Asegúrate de incluir el archivo .shp y sus acompañantes (.shx, .dbf, .prj).")

    # 1. Detección de proyección oficial (.prj)
    detected_crs: Optional[CRS] = None
    for n in z.namelist():
        if n.lower().endswith(".prj") and not n.startswith("__MACOSX") and not "/." in n:
            try:
                prj_wkt = z.read(n).decode("utf-8", errors="ignore").strip()
                if prj_wkt:
                    detected_crs = CRS.from_user_input(prj_wkt)
                    break
            except Exception:
                pass

    transformer = None
    crs_to_wgs84 = None
    if detected_crs is not None:
        try:
            target_crs_obj = CRS.from_user_input(target_crs_str)
            if detected_crs.is_geographic or detected_crs.to_string() != target_crs_obj.to_string():
                transformer = Transformer.from_crs(detected_crs, target_crs_str, always_xy=True)
            crs_to_wgs84 = Transformer.from_crs(detected_crs, "EPSG:4326", always_xy=True)
        except Exception:
            pass

    if crs_to_wgs84 is None:
        try:
            crs_to_wgs84 = Transformer.from_crs(target_crs_str, "EPSG:4326", always_xy=True)
        except Exception:
            pass

    extracted_polygons: List[Dict[str, Any]] = []
    base_file_prefix = os.path.splitext(sanitize_filename(filename))[0]
    polygon_counter = 1
    all_lons: List[float] = []
    all_lats: List[float] = []

    lines_for_polygonize: List[LineString] = []
    open_lines_for_fallback: List[Any] = []

    def add_poly_entry(poly_geom: Polygon, pm_name: str):
        nonlocal polygon_counter
        raw_pts = list(poly_geom.exterior.coords)
        if len(raw_pts) < 3:
            return

        cad_pts = []
        for px, py in raw_pts:
            if transformer:
                try:
                    tx, ty = transformer.transform(px, py)
                    cad_pts.append((tx, ty))
                except Exception:
                    cad_pts.append((px, py))
            else:
                cad_pts.append((px, py))

        for px, py in raw_pts:
            if crs_to_wgs84:
                try:
                    lon, lat = crs_to_wgs84.transform(px, py)
                    if -180.0 <= lon <= 180.0 and -90.0 <= lat <= 90.0:
                        all_lons.append(lon)
                        all_lats.append(lat)
                except Exception:
                    pass

        if len(cad_pts) >= 3:
            final_poly = Polygon(cad_pts)
            if final_poly.area > 0.01:
                minx, miny, maxx, maxy = final_poly.bounds
                width = maxx - minx
                height = maxy - miny

                clean_layer = sanitize_filename(pm_name)
                clean_tag = sanitize_filename(service_tag)
                output_name = f"{base_file_prefix}_{clean_tag}_{clean_layer}_p{polygon_counter}"
                rec_res, rec_label, _ = get_recommended_resolution(final_poly.area)

                extracted_polygons.append({
                    "incluir": True,
                    "id": polygon_counter,
                    "capa": pm_name,
                    "nombre_archivo": output_name,
                    "resolucion_m_px": rec_res,
                    "calidad_sugerida": rec_label,
                    "ancho_m": round(width, 2),
                    "alto_m": round(height, 2),
                    "area_m2": round(final_poly.area, 2),
                    "num_vertices": len(cad_pts),
                    "bounds": (minx, miny, maxx, maxy),
                    "pts": cad_pts,
                    "origen": "shapefile"
                })
                polygon_counter += 1

    # 2. Iterar sobre todos los archivos .shp encontrados en el .ZIP
    for main_shp in shp_names:
        base_no_ext = os.path.splitext(main_shp)[0]
        layer_stem = os.path.basename(base_no_ext)
        shp_io = io.BytesIO(z.read(main_shp))

        def find_companion(ext: str) -> Optional[io.BytesIO]:
            target = (base_no_ext + ext).lower()
            matches = [n for n in z.namelist() if n.lower() == target]
            if matches:
                return io.BytesIO(z.read(matches[0]))
            folder = os.path.dirname(main_shp).lower()
            cand = [n for n in z.namelist() if n.lower().endswith(ext) and os.path.dirname(n).lower() == folder]
            return io.BytesIO(z.read(cand[0])) if cand else None

        dbf_io = find_companion(".dbf")
        shx_io = find_companion(".shx")

        shapes = []
        records = []
        try:
            r = shapefile.Reader(shp=shp_io, dbf=dbf_io, shx=shx_io)
            shapes = r.shapes()
            if dbf_io is not None:
                try:
                    records = r.records()
                except Exception:
                    records = []
        except Exception:
            try:
                shp_io.seek(0)
                r = shapefile.Reader(shp=shp_io)
                shapes = r.shapes()
            except Exception:
                continue

        for idx, s in enumerate(shapes):
            if not s.points:
                continue

            rec_dict = {}
            if idx < len(records):
                try:
                    rec_dict = records[idx].as_dict() if hasattr(records[idx], "as_dict") else {}
                except Exception:
                    pass

            name_val = (
                rec_dict.get("NOMBRE") or rec_dict.get("NAME") or rec_dict.get("nombre") or rec_dict.get("name") or
                rec_dict.get("REF_CATAST") or rec_dict.get("REFCAT") or rec_dict.get("PARCELA") or
                rec_dict.get("ID") or rec_dict.get("id") or rec_dict.get("LAYER") or rec_dict.get("layer") or
                (f"{layer_stem}_{idx+1}" if len(shp_names) > 1 else f"Parcela_{polygon_counter}")
            )
            if len(shp_names) > 1 and not str(name_val).startswith(layer_stem):
                name_val = f"{layer_stem}_{name_val}"

            try:
                geo = shape(s.__geo_interface__)
            except Exception:
                continue

            # Caso A: Polígonos nativos (Polygon / MultiPolygon)
            if geo.geom_type in ("Polygon", "MultiPolygon"):
                polys_list = [geo] if geo.geom_type == "Polygon" else list(geo.geoms)
                for p_idx, poly_geom in enumerate(polys_list):
                    pm_name = f"{name_val}_p{p_idx+1}" if len(polys_list) > 1 else str(name_val)
                    add_poly_entry(poly_geom, pm_name)

            # Caso B: Polilíneas (LineString / MultiLineString / PolyLine / PolyLineZ)
            elif geo.geom_type in ("LineString", "MultiLineString"):
                lines_list = [geo] if geo.geom_type == "LineString" else list(geo.geoms)
                for l_idx, line in enumerate(lines_list):
                    coords = list(line.coords)
                    if len(coords) >= 3:
                        # Verificar si es una polilínea cerrada
                        d_se = ((coords[0][0] - coords[-1][0]) ** 2 + (coords[0][1] - coords[-1][1]) ** 2) ** 0.5
                        if d_se < 0.1 or coords[0] == coords[-1]:
                            try:
                                poly_cand = Polygon([(c[0], c[1]) for c in coords])
                                if poly_cand.is_valid and poly_cand.area > 0.0000001:
                                    pm_name = f"{name_val}_l{l_idx+1}" if len(lines_list) > 1 else str(name_val)
                                    add_poly_entry(poly_cand, pm_name)
                                    continue
                            except Exception:
                                pass
                    if len(coords) >= 2:
                        lines_for_polygonize.append(LineString([(c[0], c[1]) for c in coords]))
                        open_lines_for_fallback.append(line)

    # Caso C: Trazados o líneas conectadas que forman polígonos cerrados mediante poligonización
    if lines_for_polygonize:
        try:
            malla_polys = list(polygonize(lines_for_polygonize))
            for m_idx, mp in enumerate(malla_polys):
                if mp.is_valid and mp.area > 0.0000001:
                    add_poly_entry(mp, f"Poligono_malla_{m_idx+1}")
        except Exception:
            pass

    # Caso D: Si no se encontró ningún polígono cerrado pero hay trazados lineales, generar ámbito / envolvente
    if not extracted_polygons and open_lines_for_fallback:
        all_x = [pt[0] for l in open_lines_for_fallback for pt in l.coords]
        all_y = [pt[1] for l in open_lines_for_fallback for pt in l.coords]
        if all_x and all_y:
            minx, miny, maxx, maxy = min(all_x), min(all_y), max(all_x), max(all_y)
            if minx == maxx:
                minx -= 25.0
                maxx += 25.0
            if miny == maxy:
                miny -= 25.0
                maxy += 25.0
            box_poly = Polygon([(minx, miny), (maxx, miny), (maxx, maxy), (minx, maxy), (minx, miny)])
            add_poly_entry(box_poly, "Ambito_General_Traza")

    centroid = None
    if all_lons and all_lats:
        centroid = (sum(all_lons) / len(all_lons), sum(all_lats) / len(all_lats))

    return extracted_polygons, detected_crs, centroid


def parse_drawn_features(
    drawings: List[Dict[str, Any]],
    target_crs_str: str,
    start_id: int = 1,
    service_tag: str = "wms"
) -> List[Dict[str, Any]]:
    """
    Convierte las geometrías dibujadas por el usuario en el mapa interactivo (GeoJSON WGS 84)
    a polígonos proyectados en el sistema de coordenadas CAD activo (target_crs_str).
    """
    if not drawings:
        return []

    transformer = Transformer.from_crs("EPSG:4326", target_crs_str, always_xy=True)
    extracted: List[Dict[str, Any]] = []

    for i, feature in enumerate(drawings):
        geom = feature.get("geometry", {})
        gtype = geom.get("type", "")
        coords = geom.get("coordinates", [])

        rings = []
        if gtype == "Polygon" and coords:
            rings = coords[0]
        elif gtype == "MultiPolygon" and coords:
            rings = coords[0][0]

        if len(rings) >= 3:
            cad_pts: List[Tuple[float, float]] = []
            for pt in rings:
                try:
                    lon, lat = float(pt[0]), float(pt[1])
                    x, y = transformer.transform(lon, lat)
                    cad_pts.append((x, y))
                except Exception:
                    pass

            if len(cad_pts) >= 3:
                poly = Polygon(cad_pts)
                if poly.area > 0.01:
                    minx, miny, maxx, maxy = poly.bounds
                    w = maxx - minx
                    h = maxy - miny
                    rec_res, rec_label, _ = get_recommended_resolution(poly.area)
                    curr_id = start_id + i

                    extracted.append({
                        "incluir": True,
                        "id": curr_id,
                        "capa": f"DIBUJO_MAPA_{curr_id}",
                        "nombre_archivo": f"dibujo_mapa_{service_tag}_p{curr_id}",
                        "resolucion_m_px": rec_res,
                        "calidad_sugerida": rec_label,
                        "ancho_m": round(w, 2),
                        "alto_m": round(h, 2),
                        "area_m2": round(poly.area, 2),
                        "num_vertices": len(cad_pts),
                        "bounds": (minx, miny, maxx, maxy),
                        "pts": cad_pts,
                        "es_dibujo": True
                    })

    return extracted


def export_polygons_to_dxf(polygons: List[Dict[str, Any]]) -> bytes:
    """
    Genera un archivo DXF AutoCAD R2010 con las polilíneas cerradas (LWPOLYLINE) y sus capas,
    permitiendo al usuario abrir las geometrías dibujadas o de KML directamente en AutoCAD.
    """
    doc = ezdxf.new("R2010")
    msp = doc.modelspace()
    for p in polygons:
        pts = p.get("pts", [])
        if len(pts) >= 3:
            layer_name = sanitize_filename(str(p.get("capa", "0")))[:31]
            try:
                doc.layers.new(name=layer_name)
            except Exception:
                pass
            pl = msp.add_lwpolyline(pts, close=True)
            pl.dxf.layer = layer_name
    buf = io.StringIO()
    doc.write(buf)
    return buf.getvalue().encode("utf-8")


# --------------------------------------------------------------------------------------
# 2.1 RECOMENDACIÓN INTELIGENTE DE PROYECCIÓN CARTOGRÁFICA (CRS / EPSG)
# --------------------------------------------------------------------------------------
def detect_recommended_epsg(
    bounds: Tuple[float, float, float, float],
    layer_names: Optional[List[str]] = None,
    raw_text: Optional[str] = None
) -> List[Dict[str, Any]]:
    """
    Analiza las coordenadas espaciales (X, Y), nombres de capas y metadatos del DXF
    para determinar y recomendar los Sistemas de Coordenadas de Referencia (EPSG/CRS)
    más probables a nivel mundial y regional.
    
    Retorna una lista de recomendaciones ordenadas por probabilidad/confianza.
    """
    recommendations: List[Dict[str, Any]] = []
    minx, miny, maxx, maxy = bounds
    cx = (minx + maxx) / 2.0
    cy = (miny + maxy) / 2.0

    search_corpus = ""
    if layer_names:
        search_corpus += " " + " ".join(layer_names)
    if raw_text:
        search_corpus += " " + raw_text[:50000]
    search_corpus_upper = search_corpus.upper()

    # 1. BÚSQUEDA EXPLÍCITA EN METADATOS Y CAPAS (MÁXIMA PRIORIDAD)
    explicit_codes: List[int] = []

    # Patrón EPSG: 4 o 5 dígitos precedidos de EPSG
    for m in re.finditer(r"(?:EPSG|[A-Z]*EPSG)[_\-\s:]*(\d{4,5})", search_corpus_upper):
        code = int(m.group(1))
        if code not in explicit_codes:
            explicit_codes.append(code)

    # Patrón MGA zone (Australia)
    for m in re.finditer(r"\bMGA[_\-\s]*(\d{2})\b", search_corpus_upper):
        zone = int(m.group(1))
        if 48 <= zone <= 58:
            if (7800 + zone) not in explicit_codes:
                explicit_codes.append(7800 + zone) # GDA2020
            if (28300 + zone) not in explicit_codes:
                explicit_codes.append(28300 + zone) # GDA94

    # Patrón SWEREF / Suecia
    if any(w in search_corpus_upper for w in ["SWEREF", "SWEDEN", "SVERIGE", "STOCKHOLM", "ESTOCOLMO", "GOTEBORG", "MALMO"]):
        if 3006 not in explicit_codes:
            explicit_codes.append(3006)

    # Patrón Colombia / Bogotá
    if any(w in search_corpus_upper for w in ["BOGOTA", "BOGOTÁ", "CUNDINAMARCA"]):
        if 3116 not in explicit_codes:
            explicit_codes.append(3116)
    if any(w in search_corpus_upper for w in ["MAGNA", "COLOMBIA", "ORIGEN NACIONAL", "ORIGEN-NACIONAL", "SIRGAS"]):
        if 9377 not in explicit_codes:
            explicit_codes.append(9377)

    # Patrón España Peninsular
    if any(w in search_corpus_upper for w in ["MADRID", "ESPAÑA", "ESPANA", "ETRS89", "PNOA"]):
        if 25830 not in explicit_codes:
            explicit_codes.append(25830)

    # Patrón Australia
    if any(w in search_corpus_upper for w in ["AUSTRALIA", "MELBOURNE", "SYDNEY", "BRISBANE", "PERTH", "GDA2020", "GDA94"]):
        if 7855 not in explicit_codes and "MELBOURNE" in search_corpus_upper:
            explicit_codes.append(7855)
        elif 7856 not in explicit_codes and any(k in search_corpus_upper for k in ["SYDNEY", "BRISBANE"]):
            explicit_codes.append(7856)
        elif 7855 not in explicit_codes:
            explicit_codes.append(7855)

    # Patrón UTM zone (ej: UTM 30N, UTM30, UTM 55S)
    for m in re.finditer(r"\bUTM[_\-\s]*(\d{1,2})\s*([NSns]?)\b", search_corpus_upper):
        zone = int(m.group(1))
        hem = m.group(2).upper()
        if 1 <= zone <= 60:
            if hem == "S" or cy > 5000000:
                if 49 <= zone <= 56:
                    if (7800 + zone) not in explicit_codes:
                        explicit_codes.append(7800 + zone)
                else:
                    code_utm_s = 32700 + zone
                    if code_utm_s not in explicit_codes:
                        explicit_codes.append(code_utm_s)
            else:
                if zone in [28, 29, 30, 31]:
                    if zone == 28:
                        if 32628 not in explicit_codes:
                            explicit_codes.append(32628)
                    else:
                        if (25800 + zone) not in explicit_codes:
                            explicit_codes.append(25800 + zone)
                else:
                    code_utm_n = 32600 + zone
                    if code_utm_n not in explicit_codes:
                        explicit_codes.append(code_utm_n)

    # Validar códigos explícitos encontrados con pyproj
    for code in explicit_codes:
        try:
            crs_obj = CRS.from_epsg(code)
            recommendations.append({
                "code": code,
                "name": crs_obj.name,
                "region": crs_obj.area_of_use.name if crs_obj.area_of_use else "Definido en plano CAD",
                "reason": f"Detectado explícitamente en capas o metadatos del archivo DXF.",
                "confidence": "Muy Alta"
            })
        except Exception:
            pass

    if recommendations:
        return recommendations

    # 2. ANÁLISIS GEOMÉTRICO BASADO EN COORDENADAS (X, Y)
    # A. Coordenadas Geográficas (Grados decimales WGS84)
    if -180.0 <= minx <= 180.0 and -180.0 <= maxx <= 180.0 and -90.0 <= miny <= 90.0 and -90.0 <= maxy <= 90.0:
        recommendations.append({
            "code": 4326,
            "name": "WGS 84 (Coordenadas Geográficas en Grados)",
            "region": "🌎 Cobertura Global",
            "reason": f"Las coordenadas (X={cx:.4f}°, Y={cy:.4f}°) se encuentran dentro del rango angular mundial (-180° a 180°, -90° a 90°).",
            "confidence": "Muy Alta"
        })
        return recommendations

    # B. Colombia - Origen Nacional Único (MAGNA-SIRGAS EPSG:9377)
    if 4000000 <= cx <= 6000000 and 1000000 <= cy <= 3500000:
        recommendations.append({
            "code": 9377,
            "name": "MAGNA-SIRGAS / Origen Nacional (EPSG:9377)",
            "region": "🇨🇴 Colombia (Sistema Oficial Único)",
            "reason": f"Coordenadas proyectadas características de Colombia con Falso Este ~5.000.000 m y Falso Norte ~2.000.000 m.",
            "confidence": "Muy Alta"
        })
        return recommendations

    # B2. Colombia - Bogotá D.C. / MAGNA-SIRGAS Bogotá (EPSG:3116)
    if 700000 <= cx <= 1300000 and 700000 <= cy <= 1300000:
        recommendations.append({
            "code": 3116,
            "name": "MAGNA-SIRGAS / Colombia Bogota zone (EPSG:3116)",
            "region": "🇨🇴 Colombia - Bogotá D.C. y Cundinamarca",
            "reason": f"Coordenadas características de Bogotá (X={cx:,.0f} m, Y={cy:,.0f} m) con origen Falso Este 1.000.000 m y Falso Norte 1.000.000 m.",
            "confidence": "Muy Alta"
        })
        return recommendations

    # C. España Peninsular y Europa Sur (UTM Husos 29, 30, 31)
    # Latitudes 35.8° a 44.5° N -> Y entre 3.800.000 m y 4.980.000 m; X entre 150.000 m y 850.000 m.
    if 3800000 <= cy <= 4980000 and 150000 <= cx <= 850000:
        text_lower = search_corpus.lower()
        pref_spain_zone = 30
        if any(w in text_lower for w in ["galicia", "coruña", "pontevedra", "ourense", "lugo", "huelva", "vigo", "asturias"]):
            pref_spain_zone = 29
        elif any(w in text_lower for w in ["catalunya", "cataluña", "barcelona", "girona", "tarragona", "lleida", "baleares", "mallorca", "menorca", "ibiza"]):
            pref_spain_zone = 31

        spain_zones = [30, 29, 31]
        if pref_spain_zone != 30:
            spain_zones.remove(pref_spain_zone)
            spain_zones.insert(0, pref_spain_zone)

        spain_info = {
            30: ("ETRS89 / UTM zone 30N (EPSG:25830)", "🇪🇸 España Peninsular (Centro, Madrid, Andalucía, Valencia, Norte)", "Muy Alta" if pref_spain_zone == 30 else "Alta"),
            29: ("ETRS89 / UTM zone 29N (EPSG:25829)", "🇪🇸 España (Galicia, Huelva y Asturias Occidental)", "Alta" if pref_spain_zone == 29 else "Media"),
            31: ("ETRS89 / UTM zone 31N (EPSG:25831)", "🇪🇸 España (Cataluña, Baleares y Franja Oriental)", "Alta" if pref_spain_zone == 31 else "Media")
        }

        for z in spain_zones:
            epsg_sp = 25800 + z
            name, reg, conf = spain_info[z]
            recommendations.append({
                "code": epsg_sp,
                "name": name,
                "region": reg,
                "reason": f"Coordenadas UTM características de España y Europa (Y={cy:,.0f} m, X={cx:,.0f} m).",
                "confidence": conf
            })
        return recommendations

    # D1. Suecia / Escandinavia (SWEREF99 TM - EPSG:3006)
    # Latitudes 55° a 69° N -> Y entre 6.100.000 m y 7.650.000 m; X entre 250.000 m y 950.000 m.
    if 6100000 <= cy <= 7650000 and 250000 <= cx <= 950000:
        recommendations.append({
            "code": 3006,
            "name": "SWEREF99 TM (EPSG:3006)",
            "region": "🇸🇪 Suecia (Proyección Oficial Nacional SWEREF99 TM)",
            "reason": f"Coordenadas métricas características de Suecia con Falso Norte ~{cy:,.0f} m y Falso Este ~{cx:,.0f} m.",
            "confidence": "Muy Alta"
        })
        recommendations.append({
            "code": 3007,
            "name": "SWEREF99 12 00 (EPSG:3007)",
            "region": "🇸🇪 Suecia (Zona Local Oeste 12° 00' E)",
            "reason": "Zona de proyección local SWEREF99 para el oeste de Suecia.",
            "confidence": "Media"
        })
        return recommendations

    # D. Hemisferio Sur - Australia (UTM False Northing = 10.000.000 m)
    # Solo se prioriza Australia si existen palabras clave explícitas o se descarta Europa/Norte
    if 5000000 <= cy <= 9000000 and 150000 <= cx <= 850000:
        text_lower = search_corpus.lower()
        has_aus_hints = any(w in text_lower for w in [
            "sydney", "nsw", "brisbane", "gold coast", "qld", "queensland",
            "melbourne", "victoria", "vic", "tasmania", "hobart", "act", "canberra",
            "adelaide", "south australia", "sa", "perth", "western australia", "wa",
            "australia", "gda", "mga"
        ])

        if has_aus_hints:
            pref_zone = None
            if any(w in text_lower for w in ["sydney", "nsw", "brisbane", "gold coast", "qld", "queensland"]):
                pref_zone = 56
            elif any(w in text_lower for w in ["melbourne", "victoria", "vic", "tasmania", "hobart", "act", "canberra"]):
                pref_zone = 55
            elif any(w in text_lower for w in ["adelaide", "south australia", "sa"]):
                pref_zone = 54
            elif any(w in text_lower for w in ["perth", "western australia", "wa"]):
                pref_zone = 50

            aus_zones = [55, 56, 54, 50, 51, 52, 53, 49]
            if pref_zone and pref_zone in aus_zones:
                aus_zones.remove(pref_zone)
                aus_zones.insert(0, pref_zone)

            zone_names = {
                55: "Victoria, Melbourne, NSW, QLD",
                56: "Sydney, Brisbane, Gold Coast, NSW Este",
                54: "South Australia, Adelaide",
                50: "Western Australia, Perth",
                51: "Western Australia interior",
                52: "NT / SA Central",
                53: "Northern Territory, Darwin, Alice Springs",
                49: "Western Australia Oeste"
            }

            for idx, z in enumerate(aus_zones[:4]):
                gda2020_code = 7800 + z
                recommendations.append({
                    "code": gda2020_code,
                    "name": f"GDA2020 / MGA zone {z} (EPSG:{gda2020_code})",
                    "region": f"🇦🇺 Australia ({zone_names.get(z, f'Zone {z}')})",
                    "reason": f"Coordenadas UTM de Australia (Y={cy:,.0f} m, X={cx:,.0f} m) con términos geográficos coincidentes.",
                    "confidence": "Alta" if idx == 0 else "Media",
                    "alt_code": 28300 + z,
                    "alt_name": f"GDA94 / MGA zone {z} (EPSG:{28300 + z})"
                })
            return recommendations
        else:
            # Si no hay indicios de Australia, coordenadas Y entre 5.000.000 y 9.000.000 m corresponden a Europa / Hemisferio Norte
            for z in [30, 31, 29]:
                epsg_code_n = 25800 + z
                recommendations.append({
                    "code": epsg_code_n,
                    "name": f"ETRS89 / UTM zone {z}N (EPSG:{epsg_code_n})",
                    "region": "🇪🇺 Europa / Hemisferio Norte (UTM)",
                    "reason": f"Coordenadas métricas UTM del Hemisferio Norte (Y={cy:,.0f} m, X={cx:,.0f} m).",
                    "confidence": "Alta" if z == 30 else "Media"
                })
            return recommendations

    # E. Islas Canarias (UTM Huso 28N)
    # Latitudes 27.5° a 29.5° N -> Y entre 3.000.000 m y 3.350.000 m; X entre 150.000 m y 750.000 m.
    if 3000000 <= cy <= 3350000 and 150000 <= cx <= 750000:
        recommendations.append({
            "code": 32628,
            "name": "WGS 84 / UTM zone 28N (EPSG:32628)",
            "region": "🇪🇸 Islas Canarias (España) / África Noroeste",
            "reason": f"Coordenadas UTM del archipiélago canario (Y={cy:,.0f} m, X={cx:,.0f} m).",
            "confidence": "Muy Alta"
        })
        recommendations.append({
            "code": 4083,
            "name": "REGCAN95 / UTM zone 28N (EPSG:4083)",
            "region": "🇪🇸 Islas Canarias (Red Geodésica Oficial REGCAN95)",
            "reason": "Referencia geodésica oficial de las Islas Canarias.",
            "confidence": "Alta"
        })
        return recommendations

    # F. México (UTM Husos 11N a 16N)
    if 1550000 <= cy <= 3600000 and 150000 <= cx <= 850000:
        recommendations.append({
            "code": 6369,
            "name": "ITRF2008 / UTM zone 14N (EPSG:6369)",
            "region": "🇲🇽 México (Zona Central / CDMX / Puebla / Veracruz)",
            "reason": f"Rango de coordenadas UTM común en México y Centroamérica (Y={cy:,.0f} m).",
            "confidence": "Media"
        })
        recommendations.append({
            "code": 6367,
            "name": "ITRF2008 / UTM zone 12N (EPSG:6367)",
            "region": "🇲🇽 México (Noroeste / Sonora / Sinaloa)",
            "reason": "Zona 12N para estados del noroeste de México.",
            "confidence": "Media"
        })
        return recommendations

    # G. Web Mercator Pseudo-Mercator (EPSG:3857)
    if abs(cx) > 1000000 or abs(cy) > 1000000:
        recommendations.append({
            "code": 3857,
            "name": "WGS 84 / Pseudo-Mercator (EPSG:3857)",
            "region": "🌎 Cobertura Global (Mapas Web)",
            "reason": "Valores métricos extensos compatibles con la proyección Web Mercator estándar.",
            "confidence": "Baja"
        })

    return recommendations


# --------------------------------------------------------------------------------------
# 2.2 GESTIÓN INTEGRAL DE SISTEMAS DE COORDENADAS EPSG Y PROYECCIONES PERSONALIZADAS
# --------------------------------------------------------------------------------------
CUSTOM_EPSG_FILE = Path(__file__).resolve().parent / "custom_epsg.json"

KNOWN_COUNTRIES = [
    ("Suecia", "🇸🇪", ["sweden", "sverige", "sweref"]),
    ("Colombia", "🇨🇴", ["colombia", "magna-sirgas", "magna"]),
    ("España", "🇪🇸", ["spain", "españa", "canary", "canarias", "balearic", "etrs89 / utm zone 28", "etrs89 / utm zone 29", "etrs89 / utm zone 30", "etrs89 / utm zone 31", "etrs89 / utm 30n", "etrs89 / utm 29n", "etrs89 / utm 31n"]),
    ("Australia", "🇦🇺", ["australia", "gda2020", "gda94", "mga zone"]),
    ("México", "🇲🇽", ["mexico", "méxico", "itrf2008", "itrf92"]),
    ("Chile", "🇨🇱", ["chile", "sirgas-chile"]),
    ("Argentina", "🇦🇷", ["argentina", "posgar"]),
    ("Perú", "🇵🇪", ["peru", "perú"]),
    ("Estados Unidos", "🇺🇸", ["united states", "usa", "nad83"]),
    ("Francia", "🇫🇷", ["france", "rgf93"]),
    ("Alemania", "🇩🇪", ["germany", "deutschland", "dhdn"]),
    ("Reino Unido", "🇬🇧", ["united kingdom", "ukcs", "great britain", "osgb"]),
    ("Italia", "🇮🇹", ["italy", "italia"]),
    ("Portugal", "🇵🇹", ["portugal", "azores", "madeira"]),
    ("Noruega", "🇳🇴", ["norway", "svalbard"]),
    ("Finlandia", "🇫🇮", ["finland"]),
    ("Canadá", "🇨🇦", ["canada"]),
    ("Brasil", "🇧🇷", ["brazil", "brasil"]),
    ("Ecuador", "🇪🇨", ["ecuador"]),
]


def identify_zone_country(
    rec_list: Optional[List[Dict[str, Any]]] = None,
    centroid: Optional[Tuple[float, float]] = None,
    shp_crs: Any = None
) -> Optional[Dict[str, str]]:
    """
    Identifica de forma automática el país o zona geográfica donde caen las geometrías
    cargadas (por coordenadas WGS84, recomendaciones espaciales o CRS oficial).
    """
    # 1. Por coordenadas geográficas del centroide (Longitud, Latitud)
    if centroid:
        lon, lat = centroid
        if 55.0 <= lat <= 69.5 and 10.5 <= lon <= 24.5:
            return {"name": "Suecia", "flag": "🇸🇪", "key": "sweden"}
        elif -4.5 <= lat <= 13.5 and -80.0 <= lon <= -66.0:
            return {"name": "Colombia", "flag": "🇨🇴", "key": "colombia"}
        elif (35.0 <= lat <= 44.5 and -10.0 <= lon <= 5.0) or (27.0 <= lat <= 30.0 and -19.0 <= lon <= -13.0):
            return {"name": "España", "flag": "🇪🇸", "key": "spain"}
        elif -45.0 <= lat <= -9.0 and 110.0 <= lon <= 155.0:
            return {"name": "Australia", "flag": "🇦🇺", "key": "australia"}
        elif 14.0 <= lat <= 33.0 and -118.0 <= lon <= -86.0:
            return {"name": "México", "flag": "🇲🇽", "key": "mexico"}
        elif -56.0 <= lat <= -17.5 and -76.0 <= lon <= -66.0:
            return {"name": "Chile", "flag": "🇨🇱", "key": "chile"}
        elif -55.5 <= lat <= -21.5 and -74.0 <= lon <= -53.0:
            return {"name": "Argentina", "flag": "🇦🇷", "key": "argentina"}
        elif -18.5 <= lat <= 0.0 and -81.5 <= lon <= -68.5:
            return {"name": "Perú", "flag": "🇵🇪", "key": "peru"}
        elif 24.0 <= lat <= 50.0 and -125.0 <= lon <= -66.5:
            return {"name": "Estados Unidos", "flag": "🇺🇸", "key": "united states"}
        elif (36.8 <= lat <= 42.2 and -9.6 <= lon <= -6.1) or (32.3 <= lat <= 33.2 and -17.3 <= lon <= -16.2):
            return {"name": "Portugal", "flag": "🇵🇹", "key": "portugal"}
        elif 41.3 <= lat <= 51.1 and -5.5 <= lon <= 9.6:
            return {"name": "Francia", "flag": "🇫🇷", "key": "france"}
        elif 47.2 <= lat <= 55.1 and 5.8 <= lon <= 15.1:
            return {"name": "Alemania", "flag": "🇩🇪", "key": "germany"}
        elif 49.8 <= lat <= 60.9 and -8.7 <= lon <= 1.8:
            return {"name": "Reino Unido", "flag": "🇬🇧", "key": "united kingdom"}
        elif 35.4 <= lat <= 47.1 and 6.6 <= lon <= 18.6:
            return {"name": "Italia", "flag": "🇮🇹", "key": "italy"}
        elif 57.9 <= lat <= 71.2 and 4.5 <= lon <= 31.1:
            return {"name": "Noruega", "flag": "🇳🇴", "key": "norway"}
        elif 59.7 <= lat <= 70.1 and 19.4 <= lon <= 31.6:
            return {"name": "Finlandia", "flag": "🇫🇮", "key": "finland"}
        elif 41.6 <= lat <= 83.2 and -141.0 <= lon <= -52.6:
            return {"name": "Canadá", "flag": "🇨🇦", "key": "canada"}
        elif -33.8 <= lat <= 5.3 and -74.0 <= lon <= -34.7:
            return {"name": "Brasil", "flag": "🇧🇷", "key": "brazil"}
        elif -5.1 <= lat <= 1.5 and -92.0 <= lon <= -75.1:
            return {"name": "Ecuador", "flag": "🇪🇨", "key": "ecuador"}

    # 2. Por CRS del Shapefile (.prj) o recomendaciones geodésicas de coordenadas
    check_texts = []
    if shp_crs:
        check_texts.append(getattr(shp_crs, "name", ""))
        area_obj = getattr(shp_crs, "area_of_use", None)
        if area_obj and getattr(area_obj, "name", None):
            check_texts.append(area_obj.name)

    if rec_list:
        for r in rec_list[:3]:
            check_texts.append(r.get("region", ""))
            check_texts.append(r.get("name", ""))
            try:
                c = CRS.from_epsg(r["code"])
                if c.area_of_use and c.area_of_use.name:
                    check_texts.append(c.area_of_use.name)
            except Exception:
                pass

    full_text = " ".join(check_texts).lower()
    for name, flag, keys in KNOWN_COUNTRIES:
        if any(k in full_text for k in keys):
            return {"name": name, "flag": flag, "key": keys[0]}

    # 3. Fallback genérico a cualquier país de la base de datos de PROJ
    if rec_list:
        try:
            c = CRS.from_epsg(rec_list[0]["code"])
            if c.area_of_use and c.area_of_use.name:
                raw_country = c.area_of_use.name.split("-")[0].split(",")[0].split(";")[0].strip()
                if len(raw_country) > 2 and raw_country not in ["World", "Global", "Europe"]:
                    return {"name": raw_country, "flag": "📍", "key": raw_country.lower()}
        except Exception:
            pass

    return None


POPULAR_EPSG_PRESETS: List[Tuple[str, int]] = [
    # España
    ("🇪🇸 EPSG:25830 — España UTM 30N (Península / Centro / Madrid) [⭐ Oficial]", 25830),
    ("🇪🇸 EPSG:25829 — España UTM 29N (Galicia / Asturias / Huelva) [⭐ Oficial]", 25829),
    ("🇪🇸 EPSG:25831 — España UTM 31N (Cataluña / Baleares / C. Valenciana) [⭐ Oficial]", 25831),
    ("🇪🇸 EPSG:32628 — Canarias UTM 28N (Islas Canarias) [⭐ Oficial]", 32628),
    ("🇪🇸 EPSG:23030 — España ED50 UTM 30N (Cartografía Histórica pre-2007)", 23030),
    # Colombia
    ("🇨🇴 EPSG:9377 — Colombia Origen Nacional (MAGNA-SIRGAS) [⭐ Oficial Único CAD]", 9377),
    ("🇨🇴 EPSG:3116 — Colombia Zona Bogotá / Central (MAGNA)", 3116),
    ("🇨🇴 EPSG:3115 — Colombia Zona Oeste (Medellín / Cali / Valle)", 3115),
    ("🇨🇴 EPSG:3117 — Colombia Zona Este Central (Boyacá / Meta / Santander)", 3117),
    ("🇨🇴 EPSG:3118 — Colombia Zona Este (Orinoquía / Amazonía)", 3118),
    ("🇨🇴 EPSG:3114 — Colombia Zona Oeste Lejano (Pacífico / Nariño)", 3114),
    # México
    ("🇲🇽 EPSG:6369 — México ITRF2008 / UTM 14N (CDMX / Centro / Puebla) [⭐ Oficial]", 6369),
    ("🇲🇽 EPSG:6368 — México ITRF2008 / UTM 13N (Jalisco / Guadalajara) [⭐ Oficial]", 6368),
    ("🇲🇽 EPSG:6370 — México ITRF2008 / UTM 15N (Veracruz / Sureste / Yucatán) [⭐ Oficial]", 6370),
    ("🇲🇽 EPSG:6367 — México ITRF2008 / UTM 12N (Sonora / Chihuahua) [⭐ Oficial]", 6367),
    ("🇲🇽 EPSG:6366 — México ITRF2008 / UTM 11N (Baja California / Tijuana) [⭐ Oficial]", 6366),
    ("🇲🇽 EPSG:4484 — México ITRF92 / UTM 11N (Baja California Ovest)", 4484),
    # Panamá
    ("🇵🇦 EPSG:32618 — Panamá WGS 84 / UTM 18N (Ciudad de Panamá / Canal / Colón) [⭐ Oficial]", 32618),
    ("🇵🇦 EPSG:32617 — Panamá WGS 84 / UTM 17N (Chiriquí / Bocas del Toro / Veraguas) [⭐ Oficial]", 32617),
    ("🇵🇦 EPSG:5469 — Panamá-Colón 1911 / Lambert (Histórico)", 5469),
    # Perú
    ("🇵🇪 EPSG:32718 — Perú WGS 84 / UTM 18S (Lima / Centro) [⭐ Oficial]", 32718),
    ("🇵🇪 EPSG:32717 — Perú WGS 84 / UTM 17S (Norte / Piura) [⭐ Oficial]", 32717),
    ("🇵🇪 EPSG:32719 — Perú WGS 84 / UTM 19S (Sur / Arequipa / Cusco) [⭐ Oficial]", 32719),
    # Chile
    ("🇨🇱 EPSG:5361 — Chile SIRGAS-Chile / UTM 19S (Santiago / Centro) [⭐ Oficial]", 5361),
    ("🇨🇱 EPSG:5362 — Chile SIRGAS-Chile / UTM 18S (Norte / Antofagasta) [⭐ Oficial]", 5362),
    # Argentina
    ("🇦🇷 EPSG:5345 — Argentina POSGAR 07 / Faja 4 (Buenos Aires / Centro) [⭐ Oficial]", 5345),
    ("🇦🇷 EPSG:5346 — Argentina POSGAR 07 / Faja 5 (Litoral / Mesopotamia) [⭐ Oficial]", 5346),
    ("🇦🇷 EPSG:5344 — Argentina POSGAR 07 / Faja 3 (Cuyo / Mendoza) [⭐ Oficial]", 5344),
    # Bélgica
    ("🇧🇪 EPSG:3812 — Bélgica ETRS89 / Belgian Lambert 2008 [⭐ Oficial]", 3812),
    ("🇧🇪 EPSG:31370 — Bélgica BD72 / Belgian Lambert 72 [Histórico]", 31370),
    # Australia
    ("🇦🇺 EPSG:7855 — Australia GDA2020 / MGA 55 (Sydney / Melbourne) [⭐ Oficial]", 7855),
    ("🇦🇺 EPSG:7856 — Australia GDA2020 / MGA 56 (Brisbane / Gold Coast) [⭐ Oficial]", 7856),
    ("🇦🇺 EPSG:7854 — Australia GDA2020 / MGA 54 (Adelaide) [⭐ Oficial]", 7854),
    ("🇦🇺 EPSG:28355 — Australia GDA94 / MGA 55 (Histórico)", 28355),
    ("🇦🇺 EPSG:28356 — Australia GDA94 / MGA 56 (Histórico)", 28356),
    # USA
    ("🇺🇸 EPSG:26918 — USA NAD83 / UTM 18N (Nueva York / Washington DC)", 26918),
    ("🇺🇸 EPSG:26910 — USA NAD83 / UTM 10N (California / San Francisco)", 26910),
    # Global
    ("🌎 EPSG:32630 — Global WGS 84 / UTM 30N (Métrico CAD)", 32630),
    ("🌎 EPSG:3857 — Global WGS 84 / Web Mercator (Google / OSM)", 3857),
    ("🌎 EPSG:4326 — Global WGS 84 (Geográficas Lat/Lon en Grados)", 4326)
]


def load_custom_epsgs() -> List[Dict[str, Any]]:
    """Carga los sistemas EPSG instalados por el usuario desde custom_epsg.json."""
    if not CUSTOM_EPSG_FILE.exists():
        return []
    try:
        with open(CUSTOM_EPSG_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
            return data.get("installed", [])
    except Exception:
        return []


def save_custom_epsg_entry(
    code_or_str: Any,
    alias: str = "",
    definition: str = ""
) -> Tuple[bool, str, Dict[str, Any]]:
    """
    Valida e instala persistentemente un nuevo código EPSG o sistema de coordenadas.
    Acepta código numérico (ej. 32619), código con prefijo (EPSG:32619, ESRI:102100)
    o definición WKT / PROJ personalizada.
    """
    try:
        target_val = definition.strip() if definition.strip() else str(code_or_str).strip()
        if not target_val:
            return False, "El código o definición no puede estar vacío.", {}

        clean_num = target_val.upper().replace("EPSG:", "").strip()
        if clean_num.isdigit():
            num_code = int(clean_num)
            crs_obj = CRS.from_epsg(num_code)
            actual_code: Any = num_code
        else:
            crs_obj = CRS.from_user_input(target_val)
            epsg_val = crs_obj.to_epsg()
            actual_code = epsg_val if epsg_val is not None else target_val

        name = crs_obj.name
        area = crs_obj.area_of_use.name if crs_obj.area_of_use else "Área definida por el usuario"
        display_alias = alias.strip() if alias.strip() else name

        entry: Dict[str, Any] = {
            "code": actual_code,
            "name": name,
            "alias": display_alias,
            "area": area,
            "is_projected": crs_obj.is_projected,
            "definition": definition.strip() if definition.strip() else ""
        }

        current_list = load_custom_epsgs()
        updated_list = [x for x in current_list if str(x.get("code")) != str(actual_code)]
        updated_list.insert(0, entry)

        with open(CUSTOM_EPSG_FILE, "w", encoding="utf-8") as f:
            json.dump({"installed": updated_list}, f, indent=2, ensure_ascii=False)

        return True, f"Sistema EPSG:{actual_code} ({name}) instalado y activado.", entry
    except Exception as e:
        return False, f"Error al validar el sistema de coordenadas: {e}", {}


def delete_custom_epsg_entry(code_to_delete: Any) -> bool:
    """Elimina un sistema EPSG de la lista de instalados del usuario."""
    try:
        current_list = load_custom_epsgs()
        updated_list = [x for x in current_list if str(x.get("code")) != str(code_to_delete)]
        with open(CUSTOM_EPSG_FILE, "w", encoding="utf-8") as f:
            json.dump({"installed": updated_list}, f, indent=2, ensure_ascii=False)
        return True
    except Exception:
        return False


@st.cache_data(show_spinner=False)
def get_full_epsg_database() -> List[Dict[str, Any]]:
    """
    Obtiene y cachea el catálogo completo de sistemas de referencia de coordenadas EPSG
    disponibles en la base de datos oficial de PROJ / pyproj (>7.200 sistemas).
    """
    try:
        infos = query_crs_info(auth_name="EPSG", allow_deprecated=False)
        catalog: List[Dict[str, Any]] = []
        for info in infos:
            code_str = info.code
            if not code_str.isdigit():
                continue
            code_num = int(code_str)
            area = info.area_of_use.name if info.area_of_use else ""
            catalog.append({
                "code": code_num,
                "name": info.name,
                "area": area,
                "type": info.type.name
            })
        catalog.sort(key=lambda x: x["code"])
        return catalog
    except Exception:
        return []


def extract_epsg_code(item: Any) -> Any:
    """Extrae el código numérico o identificador EPSG de cualquier texto de opción."""
    if isinstance(item, int):
        return item
    s = str(item).strip()
    m = re.search(r"\(EPSG:([A-Za-z0-9_]+)\)", s, re.IGNORECASE)
    if m:
        v = m.group(1)
        return int(v) if v.isdigit() else v
    m2 = re.search(r"^EPSG:([A-Za-z0-9_]+)", s, re.IGNORECASE)
    if m2:
        v = m2.group(1)
        return int(v) if v.isdigit() else v
    m3 = re.search(r"EPSG:([A-Za-z0-9_]+)", s, re.IGNORECASE)
    if m3:
        v = m3.group(1)
        return int(v) if v.isdigit() else v
    if s.isdigit():
        return int(s)
    return s


def normalize_search_text(txt: str) -> str:
    """Elimina acentos y normaliza a minúsculas para búsquedas insensibles a tildes."""
    s = str(txt).lower().strip()
    s = unicodedata.normalize('NFKD', s)
    return ''.join(c for c in s if not unicodedata.combining(c))


# Mapeo multilingüe de países a términos en español e inglés oficiales de PROJ/EPSG
COUNTRY_SEARCH_SYNONYMS: Dict[str, List[str]] = {
    # España
    "espana": ["spain", "españa", "espana", "canary", "canarias", "balearic", "baleares", "peninsula", "madrid"],
    "spain": ["spain", "españa", "espana", "canary", "canarias", "balearic", "baleares", "peninsula"],
    # Colombia
    "colombia": ["colombia", "magna-sirgas", "bogota", "bogotá"],
    # México
    "mexico": ["mexico", "méxico", "itrf", "inegi"],
    # Argentina
    "argentina": ["argentina", "posgar"],
    # Chile
    "chile": ["chile", "sirgas-chile", "santiago"],
    # Perú
    "peru": ["peru", "perú", "psad56", "lima"],
    # Ecuador
    "ecuador": ["ecuador", "quito"],
    # Bolivia
    "bolivia": ["bolivia", "psad56 / bolivia"],
    # Venezuela
    "venezuela": ["venezuela", "regven", "caracas"],
    # Brasil
    "brasil": ["brazil", "brasil", "sad69", "sirgas 2000"],
    "brazil": ["brazil", "brasil", "sad69", "sirgas 2000"],
    # Uruguay
    "uruguay": ["uruguay", "montevideo"],
    # Paraguay
    "paraguay": ["paraguay", "asuncion"],
    # Panamá
    "panama": ["panama", "panamá"],
    # Costa Rica
    "costa rica": ["costa rica", "crtm05", "ocotepeque"],
    # Guatemala
    "guatemala": ["guatemala", "gtm"],
    # Honduras
    "honduras": ["honduras"],
    # El Salvador
    "el salvador": ["el salvador"],
    # Nicaragua
    "nicaragua": ["nicaragua"],
    # Cuba
    "cuba": ["cuba"],
    # República Dominicana
    "dominicana": ["dominican", "república dominicana", "republica dominicana"],
    "republica dominicana": ["dominican", "república dominicana", "republica dominicana"],
    # Puerto Rico
    "puerto rico": ["puerto rico"],
    # Estados Unidos
    "estados unidos": ["united states", "usa", "nad83", "nad27"],
    "eeuu": ["united states", "usa", "nad83", "nad27"],
    "usa": ["united states", "usa", "nad83"],
    # Canadá
    "canada": ["canada", "canadá"],
    # Bélgica
    "belgica": ["belgium", "bélgica", "belgica", "bd72", "lambert 2008", "lambert 72"],
    "belgium": ["belgium", "bélgica", "belgica", "bd72", "lambert 2008", "lambert 72"],
    # Francia
    "francia": ["france", "francia", "rgf93", "lambert"],
    "france": ["france", "francia", "rgf93", "lambert"],
    # Alemania
    "alemania": ["germany", "alemania", "dhdn"],
    "germany": ["germany", "alemania", "dhdn"],
    # Portugal
    "portugal": ["portugal", "ptra08", "lisbon"],
    # Italia
    "italia": ["italy", "italia", "monte mario", "rome"],
    "italy": ["italy", "italia", "monte mario", "rome"],
    # Reino Unido / Gran Bretaña
    "reino unido": ["united kingdom", "uk", "great britain", "british national grid", "osgb"],
    "inglaterra": ["united kingdom", "uk", "great britain", "british national grid", "osgb"],
    "uk": ["united kingdom", "uk", "great britain", "osgb"],
    # Suecia
    "suecia": ["sweden", "suecia", "sweref99"],
    "sweden": ["sweden", "suecia", "sweref99"],
    # Noruega
    "noruega": ["norway", "noruega"],
    "norway": ["norway", "noruega"],
    # Dinamarca
    "dinamarca": ["denmark", "dinamarca"],
    "denmark": ["denmark", "dinamarca"],
    # Finlandia
    "finlandia": ["finland", "finlandia"],
    "finland": ["finland", "finlandia"],
    # Suiza
    "suiza": ["switzerland", "suiza", "ch1903"],
    "switzerland": ["switzerland", "suiza", "ch1903"],
    # Austria
    "austria": ["austria", "mgi"],
    # Países Bajos / Holanda
    "paises bajos": ["netherlands", "países bajos", "amsterdam"],
    "holanda": ["netherlands", "países bajos", "amsterdam"],
    "netherlands": ["netherlands", "países bajos"],
    # Polonia
    "polonia": ["poland", "polonia"],
    "poland": ["poland", "polonia"],
    # Grecia
    "grecia": ["greece", "grecia", "egsa87"],
    "greece": ["greece", "grecia", "egsa87"],
    # Marruecos
    "marruecos": ["morocco", "marruecos", "merchich"],
    "morocco": ["morocco", "marruecos", "merchich"],
    # Australia
    "australia": ["australia", "gda2020", "gda94", "mga"],
    # Nueva Zelanda
    "nueva zelanda": ["new zealand", "nztm2000"],
    "new zealand": ["new zealand", "nztm2000"],
    # Japón
    "japon": ["japan", "japón"],
    "japan": ["japan", "japón"],
    # China
    "china": ["china", "cgcs2000"]
}


def get_epsg_dropdown_options(
    filter_mode: str = "🌐 Todos (7.200+)",
    active_code: Any = 25830,
    custom_list: Optional[List[Dict[str, Any]]] = None,
    detected_country: Optional[Dict[str, str]] = None,
    search_query: Optional[str] = None
) -> Tuple[List[str], int]:
    """
    Genera dinámicamente la lista de opciones para el desplegable de Streamlit según el
    filtro seleccionado o la búsqueda activa por EPSG o nombre de país.
    """
    if custom_list is None:
        custom_list = []

    popular_codes = {c for _, c in POPULAR_EPSG_PRESETS}
    installed_codes = {x["code"] for x in custom_list if "code" in x}

    options: List[str] = []

    sq_clean = (search_query or "").strip().upper().replace("EPSG:", "").strip()

    # Si hay una búsqueda activa por código EPSG o nombre de país / texto, filtramos estrictamente
    if sq_clean:
        seen_codes: set = set()

        # A) Coincidencia directa con CRS oficial si el usuario escribió un número EPSG
        if sq_clean.isdigit():
            num_code = int(sq_clean)
            try:
                c_direct = CRS.from_epsg(num_code)
                area_txt = c_direct.area_of_use.name if c_direct.area_of_use else ""
                area_disp = (area_txt[:70] + "...") if len(area_txt) > 70 else area_txt
                options.append(f"EPSG:{num_code} — {c_direct.name}" + (f" [{area_disp}]" if area_disp else ""))
                seen_codes.add(num_code)
            except Exception:
                pass

            # Buscar en sistemas personalizados / instalados
            for itm in custom_list:
                c_code = itm.get("code")
                c_alias = str(itm.get("alias", itm.get("name", "")))
                if str(c_code) == sq_clean and c_code not in seen_codes:
                    options.append(f"⭐ [Instalado] {c_alias} (EPSG:{c_code})")
                    seen_codes.add(c_code)

            # Buscar en los preajustes populares
            for lbl, code in POPULAR_EPSG_PRESETS:
                if code not in seen_codes and str(code) == sq_clean:
                    options.append(lbl)
                    seen_codes.add(code)

            # Buscar en la base de datos oficial PROJ
            all_crs = get_full_epsg_database()
            for c in all_crs:
                code_num = c["code"]
                if code_num in seen_codes:
                    continue
                code_str = str(code_num)
                if code_str == sq_clean or (len(sq_clean) >= 3 and code_str.startswith(sq_clean) and len(options) < 30):
                    area_disp = (c["area"][:70] + "...") if len(c["area"]) > 70 else c["area"]
                    options.append(f"EPSG:{code_num} — {c['name']}" + (f" [{area_disp}]" if area_disp else ""))
                    seen_codes.add(code_num)
                    if len(options) >= 50:
                        break

        else:
            # B) Búsqueda por PAÍS o texto general (ej: España, Colombia, México, Bélgica, UTM 30N)
            norm_q = normalize_search_text(sq_clean)
            terms = COUNTRY_SEARCH_SYNONYMS.get(norm_q)
            if not terms:
                for c_key, c_terms in COUNTRY_SEARCH_SYNONYMS.items():
                    if c_key in norm_q or norm_q in c_key:
                        terms = c_terms
                        break
            if not terms:
                terms = [sq_clean.lower(), norm_q]

            # 1. Sistemas populares que coincidan con el país
            for lbl, code in POPULAR_EPSG_PRESETS:
                lbl_norm = normalize_search_text(lbl)
                if any(t in lbl.lower() or t in lbl_norm for t in terms):
                    options.append(lbl)
                    seen_codes.add(code)

            # 2. Sistemas instalados por el usuario
            for itm in custom_list:
                c_code = itm.get("code")
                c_name = str(itm.get("name", ""))
                c_alias = str(itm.get("alias", c_name))
                all_txt = normalize_search_text(f"{c_name} {c_alias}")
                if any(t in all_txt for t in terms) and c_code not in seen_codes:
                    options.append(f"⭐ [Instalado] {c_alias} (EPSG:{c_code})")
                    seen_codes.add(c_code)

            # 3. Base de datos completa oficial PROJ (>7.200 sistemas)
            all_crs = get_full_epsg_database()
            for c in all_crs:
                code_num = c["code"]
                if code_num in seen_codes:
                    continue
                area_l = c["area"].lower()
                name_l = c["name"].lower()
                area_norm = normalize_search_text(area_l)
                name_norm = normalize_search_text(name_l)
                if any(t in area_l or t in name_l or t in area_norm or t in name_norm for t in terms):
                    area_disp = (c["area"][:70] + "...") if len(c["area"]) > 70 else c["area"]
                    options.append(f"EPSG:{code_num} — {c['name']}" + (f" [{area_disp}]" if area_disp else ""))
                    seen_codes.add(code_num)
                    if len(options) >= 80:
                        break

        # Si no hubo ninguna coincidencia, avisar amigablemente
        if not options:
            options = [f"⚠️ Ningún sistema coincide con '{search_query}'"]
            return options, 0

        # Localizar si el código activo actual está en los resultados de la búsqueda
        selected_idx = 0
        for idx, opt in enumerate(options):
            if str(extract_epsg_code(opt)) == str(active_code):
                selected_idx = idx
                break

        return options, selected_idx

    # 1. Proyecciones instaladas por el usuario (siempre destacadas al inicio si aplican)
    for itm in custom_list:
        c_code = itm.get("code")
        c_alias = itm.get("alias", itm.get("name", ""))
        options.append(f"⭐ [Instalado] {c_alias} (EPSG:{c_code})")

    # 2. Filtrado por País / Zona Detectada (Ej: Suecia -> solo Suecia, Colombia -> solo Colombia)
    if filter_mode and filter_mode.startswith("🎯") and detected_country:
        country_key = detected_country["key"].lower()
        country_name = detected_country["name"].lower()
        all_crs = get_full_epsg_database()

        # Primero, sistemas populares que pertenezcan a este país
        matched_popular = set()
        for lbl, code in POPULAR_EPSG_PRESETS:
            lbl_lower = lbl.lower()
            if any(k in lbl_lower for k in [country_name, country_key]):
                options.append(lbl)
                matched_popular.add(code)

        # Luego, todos los sistemas oficiales del catálogo que correspondan a este país
        for c in all_crs:
            code_num = c["code"]
            if code_num in matched_popular or code_num in installed_codes:
                continue
            area_lower = c["area"].lower()
            name_lower = c["name"].lower()
            if country_key in area_lower or country_key in name_lower or country_name in area_lower or country_name in name_lower:
                area_disp = c["area"][:70] + "..." if len(c["area"]) > 70 else c["area"]
                options.append(f"EPSG:{code_num} — {c['name']}" + (f" [{area_disp}]" if area_disp else ""))

    elif filter_mode == "🛠️ Instalados":
        pass  # Solo las instaladas
    elif filter_mode == "⭐ Populares":
        for lbl, _ in POPULAR_EPSG_PRESETS:
            options.append(lbl)
    elif filter_mode == "🇪🇸 España":
        for lbl, code in POPULAR_EPSG_PRESETS:
            if "España" in lbl or "Canarias" in lbl:
                options.append(lbl)
        all_crs = get_full_epsg_database()
        for c in all_crs:
            code_num = c["code"]
            if code_num in popular_codes or code_num in installed_codes:
                continue
            area_lower = c["area"].lower()
            if any(k in area_lower for k in ["spain", "canary", "balearic"]):
                area_disp = c["area"][:70] + "..." if len(c["area"]) > 70 else c["area"]
                options.append(f"EPSG:{code_num} — {c['name']} [{area_disp}]")
    elif filter_mode == "🌎 Latam":
        latam_keys = [
            "colombia", "mexico", "chile", "argentina", "peru", "ecuador",
            "bolivia", "venezuela", "paraguay", "uruguay", "panama",
            "costa rica", "guatemala", "honduras", "el salvador", "nicaragua",
            "dominican", "cuba", "puerto rico", "brazil"
        ]
        for lbl, code in POPULAR_EPSG_PRESETS:
            if any(k in lbl.lower() for k in ["colombia", "méxico", "chile", "argentina", "perú"]):
                options.append(lbl)
        all_crs = get_full_epsg_database()
        for c in all_crs:
            code_num = c["code"]
            if code_num in popular_codes or code_num in installed_codes:
                continue
            area_lower = c["area"].lower()
            if any(k in area_lower for k in latam_keys):
                area_disp = c["area"][:70] + "..." if len(c["area"]) > 70 else c["area"]
                options.append(f"EPSG:{code_num} — {c['name']} [{area_disp}]")
    else:  # "🌐 Todos (7.200+)"
        for lbl, _ in POPULAR_EPSG_PRESETS:
            options.append(lbl)
        all_crs = get_full_epsg_database()
        for c in all_crs:
            code_num = c["code"]
            if code_num in popular_codes or code_num in installed_codes:
                continue
            area_disp = c["area"][:70] + "..." if len(c["area"]) > 70 else c["area"]
            options.append(f"EPSG:{code_num} — {c['name']}" + (f" [{area_disp}]" if area_disp else ""))

    # 3. Asegurar que el código activo actual esté siempre presente
    active_in_options = any(str(extract_epsg_code(opt)) == str(active_code) for opt in options)
    if not active_in_options:
        try:
            c_temp = CRS.from_user_input(f"EPSG:{active_code}" if str(active_code).isdigit() else str(active_code))
            area_str = (c_temp.area_of_use.name[:70] + "...") if c_temp.area_of_use and len(c_temp.area_of_use.name) > 70 else (c_temp.area_of_use.name if c_temp.area_of_use else "")
            custom_label = f"🎯 [Activo] EPSG:{active_code} — {c_temp.name}" + (f" [{area_str}]" if area_str else "")
        except Exception:
            custom_label = f"🎯 [Activo] EPSG:{active_code}"
        options.insert(0, custom_label)

    # 4. Localizar el índice del código activo
    selected_idx = 0
    for idx, opt in enumerate(options):
        if str(extract_epsg_code(opt)) == str(active_code):
            selected_idx = idx
            break

    return options, selected_idx


# --------------------------------------------------------------------------------------
# 3. CATÁLOGO DE SERVICIOS CARTOGRÁFICOS, HISTÓRICOS Y SATELITALES (MUNDIAL Y NACIONAL)
# --------------------------------------------------------------------------------------
WAYBACK_CONFIG_URL = "https://s3-us-west-2.amazonaws.com/config.maptiles.arcgis.com/waybackconfig.json"
WAYBACK_TILE_URL_FMT = (
    "https://wayback.maptiles.arcgis.com/arcgis/rest/services/World_Imagery/"
    "WMTS/1.0.0/default028mm/MapServer/tile/{r_num}/{{z}}/{{y}}/{{x}}"
)
WAYBACK_FALLBACK_RELEASES: List[Tuple[int, str]] = [
    (3692, "2026-11-18"),
    (26334, "2026-08-05"),
    (13192, "2025-12-18"),
    (49999, "2025-07-31"),
    (16453, "2024-12-12"),
    (56102, "2023-12-07"),
    (45134, "2022-12-14"),
    (26120, "2021-12-21"),
    (29260, "2020-12-16"),
    (4756, "2019-12-12"),
    (23448, "2018-12-14"),
    (25521, "2017-11-16"),
    (18966, "2016-12-20"),
    (28163, "2015-12-16"),
    (5844, "2014-12-30"),
    (10, "2014-02-20"),
]

PNOA_HISTORICO_FLIGHTS: List[Tuple[str, str, str]] = [
    ("OrtoExpeditaLIDAR2025", "2025 — PNOA LiDAR Expedita", "pnoa_2025"),
    ("PNOA2024", "2024 — Campaña Anual PNOA", "pnoa_2024"),
    ("PNOA2023", "2023 — Campaña Anual PNOA", "pnoa_2023"),
    ("PNOA2022", "2022 — Campaña Anual PNOA", "pnoa_2022"),
    ("PNOA2021", "2021 — Campaña Anual PNOA", "pnoa_2021"),
    ("PNOA2020", "2020 — Campaña Anual PNOA", "pnoa_2020"),
    ("PNOA2019", "2019 — Campaña Anual PNOA", "pnoa_2019"),
    ("PNOA2018", "2018 — Campaña Anual PNOA", "pnoa_2018"),
    ("PNOA2017", "2017 — Campaña Anual PNOA", "pnoa_2017"),
    ("PNOA2016", "2016 — Campaña Anual PNOA", "pnoa_2016"),
    ("PNOA2015", "2015 — Campaña Anual PNOA", "pnoa_2015"),
    ("PNOA2014", "2014 — Campaña Anual PNOA", "pnoa_2014"),
    ("PNOA2013", "2013 — Campaña Anual PNOA", "pnoa_2013"),
    ("PNOA2012", "2012 — Campaña Anual PNOA", "pnoa_2012"),
    ("PNOA2011", "2011 — Campaña Anual PNOA", "pnoa_2011"),
    ("PNOA2010", "2010 — Campaña Anual PNOA", "pnoa_2010"),
    ("PNOA2009", "2009 — Campaña Anual PNOA", "pnoa_2009"),
    ("PNOA2008", "2008 — Campaña Anual PNOA", "pnoa_2008"),
    ("PNOA2007", "2007 — Campaña Anual PNOA", "pnoa_2007"),
    ("PNOA2006", "2006 — Campaña Anual PNOA", "pnoa_2006"),
    ("PNOA2005", "2005 — Campaña Anual PNOA", "pnoa_2005"),
    ("PNOA2004", "2004 — Campaña Anual PNOA", "pnoa_2004"),
    ("pnoa10_2018", "2018 — PNOA 10 cm (Galicia)", "pnoa10_2018"),
    ("pnoa10_2016", "2016 — PNOA 10 cm (Madrid)", "pnoa10_2016"),
    ("pnoa10_2013", "2013 — PNOA 10 cm (Madrid)", "pnoa10_2013"),
    ("pnoa10_2009", "2009 — PNOA 10 cm (Madrid)", "pnoa10_2009"),
    ("pnoa10_2008", "2008 — PNOA 10 cm (Illes Balears)", "pnoa10_2008"),
    ("SIGPAC", "1997–2003 — Vuelo SIGPAC", "sigpac_1997_2003"),
    ("OLISTAT", "1997–1998 — Vuelo OLISTAT", "olistat_1997_1998"),
    ("Nacional_1981-1986", "1981–1986 — Vuelo Nacional", "vuelo_nacional_1981_1986"),
    ("Interministerial_1973-1986", "1973–1986 — Vuelo Interministerial", "interministerial_1973_1986"),
    ("AMS_1956-1957", "1956–1957 — Vuelo Americano Serie B", "americano_1956_1957"),
]

IDECA_HISTORICO_FLIGHTS: List[Dict[str, str]] = [
    {
        "key": "2025_urb",
        "label": "2025 — Ortofoto Urbana Bogotá D.C. (Alta Res.)",
        "url": "https://serviciosgis.catastrobogota.gov.co/image/services/imagenesfunciones/orthourbana2025funcion/ImageServer/WMSServer",
        "layer": "orthourbana2025funcion",
        "tag": "bogota_2025",
    },
    {
        "key": "2025_rur",
        "label": "2025 — Ortofoto Rural Bogotá D.C.",
        "url": "https://serviciosgis.catastrobogota.gov.co/image/services/imagenesfunciones/orthorural2025funcion/ImageServer/WMSServer",
        "layer": "orthorural2025funcion",
        "tag": "bogota_rural_2025",
    },
    {
        "key": "2020",
        "label": "2020 — Ortofoto Oficial Bogotá D.C.",
        "url": "https://serviciosgis.catastrobogota.gov.co/image/services/imagenesfunciones/ortho2020funcion/ImageServer/WMSServer",
        "layer": "ortho2020funcion",
        "tag": "bogota_2020",
    },
    {
        "key": "2017",
        "label": "2017 — Ortofoto Oficial Bogotá D.C.",
        "url": "https://serviciosgis.catastrobogota.gov.co/arcgis/services/imagenes/Ortho2017/MapServer/WMSServer",
        "layer": "0",
        "tag": "bogota_2017",
    },
    {
        "key": "2015",
        "label": "2015 — Ortofoto Oficial Bogotá D.C.",
        "url": "https://serviciosgis.catastrobogota.gov.co/arcgis/services/imagenes/Ortho2015/MapServer/WMSServer",
        "layer": "0",
        "tag": "bogota_2015",
    },
    {
        "key": "2014",
        "label": "2014 — Ortofoto Oficial Bogotá D.C.",
        "url": "https://serviciosgis.catastrobogota.gov.co/arcgis/services/imagenes/Ortho2014/MapServer/WMSServer",
        "layer": "0",
        "tag": "bogota_2014",
    },
    {
        "key": "2010",
        "label": "2010 — Ortofoto Oficial Bogotá D.C.",
        "url": "https://serviciosgis.catastrobogota.gov.co/arcgis/services/imagenes/Ortho2010/MapServer/WMSServer",
        "layer": "0",
        "tag": "bogota_2010",
    },
    {
        "key": "2009",
        "label": "2009 — Ortofoto Oficial Bogotá D.C.",
        "url": "https://serviciosgis.catastrobogota.gov.co/arcgis/services/imagenes/Ortho2009/MapServer/WMSServer",
        "layer": "1",
        "tag": "bogota_2009",
    },
    {
        "key": "2007",
        "label": "2007 — Ortofoto Oficial Bogotá D.C.",
        "url": "https://serviciosgis.catastrobogota.gov.co/arcgis/services/imagenes/Ortho2007/MapServer/WMSServer",
        "layer": "0",
        "tag": "bogota_2007",
    },
    {
        "key": "2004",
        "label": "2004 — Ortofoto Oficial Bogotá D.C.",
        "url": "https://serviciosgis.catastrobogota.gov.co/arcgis/services/imagenes/Ortho2004/MapServer/WMSServer",
        "layer": "0",
        "tag": "bogota_2004",
    },
    {
        "key": "1998",
        "label": "1998 — Ortofoto Histórica Bogotá D.C.",
        "url": "https://serviciosgis.catastrobogota.gov.co/arcgis/services/imagenes/Ortho1998/MapServer/WMSServer",
        "layer": "0",
        "tag": "bogota_1998",
    },
]


def _lonlat_to_xyz_tile(lon_deg: float, lat_deg: float, zoom: int) -> Tuple[int, int]:
    """Convierte longitud/latitud WGS84 a índices de tesela Web Mercator (x, y)."""
    lat_clamped = max(-85.0511, min(85.0511, float(lat_deg)))
    lon_norm = ((float(lon_deg) + 180.0) % 360.0) - 180.0
    lat_rad = math.radians(lat_clamped)
    n = 2.0 ** zoom
    xtile = int((lon_norm + 180.0) / 360.0 * n)
    ytile = int((1.0 - math.asinh(math.tan(lat_rad)) / math.pi) / 2.0 * n)
    max_idx = max(0, int(n) - 1)
    return max(0, min(max_idx, xtile)), max(0, min(max_idx, ytile))


@st.cache_data(ttl=86400, max_entries=4, show_spinner=False)
def get_wayback_releases() -> List[Dict[str, Any]]:
    """Obtiene y cachea el catálogo oficial de cortes históricos de Esri World Imagery Wayback (2014-Hoy)."""
    releases: List[Dict[str, Any]] = []
    try:
        resp = requests.get(WAYBACK_CONFIG_URL, timeout=8, headers={"User-Agent": "Mozilla/5.0"})
        if resp.status_code == 200:
            cfg = resp.json()
            for k, v in cfg.items():
                if not str(k).isdigit() or not isinstance(v, dict):
                    continue
                m = re.search(r"(\d{4}-\d{2}-\d{2})", v.get("itemTitle", ""))
                if not m:
                    continue
                r_num = int(k)
                raw_url = v.get("itemURL", "")
                if "{level}" in raw_url:
                    xyz_url = raw_url.replace("{level}", "{z}").replace("{row}", "{y}").replace("{col}", "{x}")
                else:
                    xyz_url = WAYBACK_TILE_URL_FMT.format(r_num=r_num)
                releases.append({
                    "r_num": r_num,
                    "date": m.group(1),
                    "url": xyz_url,
                })
    except Exception:
        pass

    if not releases:
        for r_num, dt in WAYBACK_FALLBACK_RELEASES:
            releases.append({
                "r_num": r_num,
                "date": dt,
                "url": WAYBACK_TILE_URL_FMT.format(r_num=r_num),
            })

    releases.sort(key=lambda x: x["date"], reverse=True)
    return releases


@st.cache_data(ttl=3600, max_entries=128, show_spinner=False)
def get_wayback_local_changes(lat_round: float, lon_round: float) -> List[Dict[str, Any]]:
    """
    Detecta qué fechas de Esri Wayback contienen realmente una fotografía satelital distinta
    sobre las coordenadas indicadas usando saltos rápidos en el endpoint oficial tilemap.
    """
    all_rels = get_wayback_releases()
    if len(all_rels) <= 16:
        return all_rels

    r_idx_map = {r["r_num"]: i for i, r in enumerate(all_rels)}
    tx, ty = _lonlat_to_xyz_tile(lon_round, lat_round, 15)
    unique_rels: List[Dict[str, Any]] = []
    seen_rnums = set()

    sess = requests.Session()
    sess.headers.update({"User-Agent": "Mozilla/5.0"})
    idx = 0
    hops = 0
    while idx < len(all_rels) and hops < 55:
        hops += 1
        r_num = all_rels[idx]["r_num"]
        tm_url = (
            f"https://wayback.maptiles.arcgis.com/arcgis/rest/services/"
            f"World_Imagery/MapServer/tilemap/{r_num}/15/{ty}/{tx}/1/1"
        )
        try:
            resp = sess.get(tm_url, timeout=4)
            if resp.status_code != 200:
                break
            tm = resp.json()
            if not tm.get("data") or tm["data"][0] == 0:
                idx += 1
                continue
            sel = tm.get("select", [r_num])[0]
            if sel in r_idx_map:
                target_rel = all_rels[r_idx_map[sel]]
                if target_rel["r_num"] not in seen_rnums:
                    unique_rels.append(target_rel)
                    seen_rnums.add(target_rel["r_num"])
                idx = max(idx + 1, r_idx_map[sel] + 1)
            else:
                if r_num not in seen_rnums:
                    unique_rels.append(all_rels[idx])
                    seen_rnums.add(r_num)
                idx += 1
        except Exception:
            break

    return unique_rels if unique_rels else all_rels


@st.cache_data(ttl=3600, max_entries=256, show_spinner=False)
def get_wayback_max_native_zoom(r_num: int, lat_round: float, lon_round: float) -> int:
    """Determina el zoom nativo máximo disponible (19..14) para un corte histórico en esta zona."""
    sess = requests.Session()
    sess.headers.update({"User-Agent": "Mozilla/5.0"})
    for z in (19, 18, 17, 16, 15):
        tx, ty = _lonlat_to_xyz_tile(lon_round, lat_round, z)
        tm_url = (
            f"https://wayback.maptiles.arcgis.com/arcgis/rest/services/"
            f"World_Imagery/MapServer/tilemap/{r_num}/{z}/{ty}/{tx}/1/1"
        )
        try:
            resp = sess.get(tm_url, timeout=3)
            if resp.status_code == 200:
                tm = resp.json()
                if tm.get("data") and tm["data"][0] == 1:
                    return z
        except Exception:
            return 18
    return 14


SERVICES_CATALOG: Dict[str, Dict[str, Any]] = {
    "esri_wayback": {
        "name": "🕰️ Satélite Histórico Mundial (Esri Wayback 2014 - Hoy)",
        "type": "xyz",
        "url": WAYBACK_TILE_URL_FMT.format(r_num=26334),
        "layer": "",
        "tag": "sat_historico",
        "badge": "Satélite Histórico",
        "description": "Archivo satelital histórico mundial por fechas (2014 a la actualidad, Maxar/WorldView). Ideal para multitemporales en cualquier país.",
        "folium_name": "🕰️ Satélite Histórico (Wayback)",
    },
    "ideca_historico": {
        "name": "🕰️ Ortofotos Históricas Bogotá D.C. (IDECA 1998 - 2025)",
        "type": "wms",
        "url": "https://serviciosgis.catastrobogota.gov.co/image/services/imagenesfunciones/orthourbana2025funcion/ImageServer/WMSServer",
        "layer": "orthourbana2025funcion",
        "tag": "bogota_historico",
        "badge": "Bogotá Histórico",
        "description": "Serie histórica oficial de vuelos aerofotogramétricos de Bogotá D.C. (1998 a 2025) de máxima nitidez publicados por IDECA / Catastro.",
        "folium_name": "🕰️ Ortofoto Histórica Bogotá",
    },
    "custom": {
        "name": "⚙️ Agregar WMS externo (Cualquier servidor WMS del mundo)",
        "type": "wms",
        "url": "",
        "layer": "",
        "tag": "wms_custom",
        "badge": "WMS Externo",
        "description": "Introduce la URL y capa de cualquier servidor WMS del mundo (gobiernos estatales, catastro, etc.).",
        "folium_name": "⚙️ WMS Externo",
    },
    "camino_santiago": {
        "name": "Camino de Santiago",
        "type": "wms",
        "url": "https://www.ign.es/wms-inspire/camino-santiago",
        "layer": "camino_frances,caminos_galicia,caminos_norte,caminos_andaluces",
        "tag": "camino_santiago",
        "badge": "Camino Santiago",
        "description": "Trazados oficiales del Camino de Santiago (Camino Francés, Caminos del Norte, Galicia y Andalucía).",
        "folium_name": "Camino de Santiago (IGN)",
    },
    "mapa_raster": {
        "name": "Cartografía raster (MTN Topográfico - IGN)",
        "type": "wms",
        "url": "https://www.ign.es/wms-inspire/mapa-raster",
        "layer": "mtn_rasterizado",
        "tag": "mtn_raster",
        "badge": "Mapa Ráster MTN",
        "description": "Cartografía topográfica oficial con curvas de nivel, toponimia y altitudes del IGN.",
        "folium_name": "Cartografía raster (MTN)",
    },
    "cuadriculas": {
        "name": "Cuadrículas cartográficas (IGN)",
        "type": "wms",
        "url": "https://www.ign.es/wms-inspire/cuadriculas",
        "layer": "cuadricula-mtn25-actual,cuadricula-mtn50-actual",
        "tag": "cuadriculas",
        "badge": "Cuadrículas MTN",
        "description": "Distribución de hojas y cuadrículas cartográficas oficiales MTN25 y MTN50 del IGN.",
        "folium_name": "Cuadrículas cartográficas",
    },
    "direcciones_ccpp": {
        "name": "Direcciones y Códigos Postales (CartoCiudad)",
        "type": "wms",
        "url": "https://www.cartociudad.es/wms-inspire/direcciones-ccpp",
        "layer": "codigo-postal,AD.Address",
        "tag": "direcciones_ccpp",
        "badge": "Direcciones y CCPP",
        "description": "Delimitación oficial de códigos postales y direcciones de CartoCiudad (IGN).",
        "folium_name": "Direcciones y Códigos Postales",
    },
    "esri_sat": {
        "name": "Esri World Imagery (Mundial - Alta Resolución)",
        "type": "xyz",
        "url": "https://server.arcgisonline.com/ArcGIS/rest/services/World_Imagery/MapServer/tile/{z}/{y}/{x}",
        "layer": "",
        "tag": "esri_sat",
        "badge": "Esri Satélite",
        "description": "Ortofotografía satelital global de Esri / Maxar de alta resolución.",
        "folium_name": "🛰️ Esri World Imagery",
    },
    "fototeca": {
        "name": "Fototeca (Vuelos históricos IGN)",
        "type": "wms",
        "url": "https://wms-fototeca.idee.es/fototeca",
        "layer": "infoVuelos,anos30,anos40,anos50",
        "tag": "fototeca",
        "badge": "Fototeca Histórica",
        "description": "Fotogramas y vuelos aéreos históricos de España (años 30, 40, vuelo americano de los 50).",
        "folium_name": "Fototeca Histórica IGN",
    },
    "google_hybrid": {
        "name": "Google Híbrido (Mundial - Satélite + Vías y Nombres)",
        "type": "xyz",
        "url": "https://{s}.google.com/vt/lyrs=y&x={x}&y={y}&z={z}",
        "layer": "",
        "tag": "google_hybrid",
        "badge": "Google Híbrido",
        "description": "Satélite de Google con red de carreteras, calles principales y toponimia sobreimpresas.",
        "folium_name": "🌍 Google Híbrido (Satélite + Vías)",
    },
    "google_sat": {
        "name": "Google Satélite (Mundial - Máxima Resolución)",
        "type": "xyz",
        "url": "https://{s}.google.com/vt/lyrs=s&x={x}&y={y}&z={z}",
        "layer": "",
        "tag": "google_sat",
        "badge": "Google Satélite",
        "description": "Fotografía satelital mundial de Google de alta resolución sin rótulos.",
        "folium_name": "🌍 Google Satélite (Google Maps)",
    },
    "hidrografia": {
        "name": "Hidrografía - Información Geográfica de Referencia",
        "type": "wms",
        "url": "https://servicios.idee.es/wms-inspire/hidrografia",
        "layer": "HY.Network,HY.PhysicalWaters.Waterbodies",
        "tag": "hidrografia",
        "badge": "Hidrografía IGR",
        "description": "Red fluvial, cursos de agua, masas de agua y puntos de interés hidrográfico oficial.",
        "folium_name": "Hidrografía IGR",
    },
    "hojas_kilometricas": {
        "name": "Hojas kilométricas (Madrid - 1860)",
        "type": "wms",
        "url": "https://www.ign.es/wms/hojas-kilometricas",
        "layer": "Mapas,Parcelas_Catastrales",
        "tag": "hojas_kilometricas",
        "badge": "Hojas Kilométricas 1860",
        "description": "Cartografía histórica detallada parcelaria de Madrid y municipios circundantes (1860-1870).",
        "folium_name": "Hojas kilométricas (1860)",
    },
    "geofisica_sismica": {
        "name": "Información sísmica (IGN)",
        "type": "wms",
        "url": "https://www.ign.es/wms-inspire/geofisica",
        "layer": "Ultimos365dias,NZ.ObservedEvent",
        "tag": "sismica",
        "badge": "Información Sísmica",
        "description": "Registro oficial y mapa de epicentros de terremotos y estaciones sísmicas del IGN.",
        "folium_name": "Información sísmica (IGN)",
    },
    "ign_base": {
        "name": "Mapa base (IGN Base)",
        "type": "wms",
        "url": "https://www.ign.es/wms-inspire/ign-base",
        "layer": "IGNBaseTodo",
        "tag": "ign_base",
        "badge": "IGN Base",
        "description": "Cartografía vectorial continua y callejero integrado oficial de toda España.",
        "folium_name": "Mapa base (IGN Base)",
    },
    "mdp05": {
        "name": "Modelo Digital de Pendientes (MDP05)",
        "type": "wms",
        "url": "https://wms-pendientes.idee.es/pendientes",
        "layer": "MDP05",
        "tag": "mdp05",
        "badge": "Pendientes MDP05",
        "description": "Mapa raster continuo del porcentaje de inclinación y pendientes del terreno (LiDAR 5m).",
        "folium_name": "Modelo Digital de Pendientes",
    },
    "mdt_relieve": {
        "name": "Modelos Digitales del Terreno (Relieve LiDAR - IGN)",
        "type": "wms",
        "url": "https://servicios.idee.es/wms-inspire/mdt",
        "layer": "EL.ElevationGridCoverage",
        "tag": "mdt_relieve",
        "badge": "Relieve MDT",
        "description": "Sombreado continuo del terreno derivado de LiDAR y MDT para análisis topográfico.",
        "folium_name": "Modelos Digitales del Terreno",
    },
    "satelites_historicos": {
        "name": "Mosaicos de Satélite históricos de España (Sentinel)",
        "type": "wms",
        "url": "https://wms-satelites-historicos.idee.es/satelites-historicos",
        "layer": "SENTINEL.2026verano_432-1184,teselas_sentinel2_espanna",
        "tag": "satelites_historicos",
        "badge": "Satélites Históricos",
        "description": "Mosaicos satelitales estacionales multiespectrales de España (misiones Sentinel-2).",
        "folium_name": "Mosaicos Satélite Históricos",
    },
    "nombres_geograficos": {
        "name": "Nombres Geográficos (NGBE - IGN)",
        "type": "wms",
        "url": "https://www.ign.es/wms-inspire/ngbe",
        "layer": "GN.GeographicalNames",
        "tag": "nombres_geograficos",
        "badge": "Nombres Geográficos",
        "description": "Nomenclátor Geográfico Básico de España: toponimia oficial normalizada.",
        "folium_name": "Nombres Geográficos (NGBE)",
    },
    "ocupacion_suelo_historico": {
        "name": "Ocupación de Suelo histórico (CORINE)",
        "type": "wms",
        "url": "https://servicios.idee.es/wms-inspire/ocupacion-suelo-historico",
        "layer": "corine2018",
        "tag": "corine_historico",
        "badge": "Suelo Histórico",
        "description": "Evolución histórica de coberturas de suelo en España (series CORINE Land Cover y SIOSE).",
        "folium_name": "Ocupación de Suelo Histórico",
    },
    "ocupacion_suelo": {
        "name": "Ocupación del Suelo (SIOSE / Cubierta Terrestre)",
        "type": "wms",
        "url": "https://servicios.idee.es/wms-inspire/ocupacion-suelo",
        "layer": "LC.LandCoverSurfaces",
        "tag": "ocupacion_suelo",
        "badge": "Ocupación del Suelo",
        "description": "Información oficial sobre coberturas y usos del suelo en España (SIOSE / INSPIRE).",
        "folium_name": "Ocupación del Suelo",
    },
    "pnoa_historico": {
        "name": "🕰️ Ortofotos Históricas España (PNOA Anual / Vuelo Americano 1956 - Hoy)",
        "type": "wms",
        "url": "https://www.ign.es/wms/pnoa-historico",
        "layer": "PNOA2024",
        "tag": "pnoa_historico",
        "badge": "PNOA Histórico",
        "description": "Archivo completo de vuelos históricos del IGN España año por año: Vuelo Americano (1956-57), Interministerial, SIGPAC y campañas PNOA 2004-2025.",
        "folium_name": "🕰️ Ortofotos Históricas PNOA",
    },
    "pnoa": {
        "name": "Ortofotos máxima actualidad del PNOA (Vuelo Oficial)",
        "type": "wms",
        "url": "https://www.ign.es/wms-inspire/pnoa-ma",
        "layer": "OI.OrthoimageCoverage",
        "tag": "pnoa",
        "badge": "Ortofoto PNOA",
        "description": "Ortofotografías aéreas oficiales de España de máxima resolución del PNOA. Ideal para urbanismo y edificación.",
        "folium_name": "Ortofotos PNOA Máxima Actualidad",
    },
    "pnoa_provisionales": {
        "name": "Ortofotos provisionales del PNOA",
        "type": "wms",
        "url": "https://wms-pnoa.idee.es/pnoa-provisionales",
        "layer": "OrtoimagenRapida",
        "tag": "pnoa_provisionales",
        "badge": "PNOA Provisionales",
        "description": "Ortoimágenes rápidas de emergencia y provisionales previas a la publicación oficial.",
        "folium_name": "Ortofotos provisionales PNOA",
    },
    "planimetrias": {
        "name": "Planimetrías (Minutas cartográficas)",
        "type": "wms",
        "url": "https://www.ign.es/wms/minutas-cartograficas",
        "layer": "Minutas",
        "tag": "planimetrias",
        "badge": "Minutas Históricas",
        "description": "Planimetrías y altimetrías manuscritas históricas levantadas a finales del siglo XIX y principios del XX.",
        "folium_name": "Planimetrías (Minutas)",
    },
    "primera_edicion_mtn": {
        "name": "Primera edición de los Mapas Topográficos Nacionales (MTN)",
        "type": "wms",
        "url": "https://www.ign.es/wms/primera-edicion-mtn",
        "layer": "MTN50,MTN25",
        "tag": "primera_edicion_mtn",
        "badge": "MTN 1ª Edición",
        "description": "Primera edición histórica impresa del Mapa Topográfico Nacional a escala 1:50.000 y 1:25.000.",
        "folium_name": "Primera edición MTN",
    },
    "transporte": {
        "name": "Red de Transporte - Información Geográfica de Referencia",
        "type": "wms",
        "url": "https://servicios.idee.es/wms-inspire/transportes",
        "layer": "TN.RoadTransportNetwork.RoadLink,TN.RailTransportNetwork.RailwayLink",
        "tag": "transporte",
        "badge": "Red de Transporte",
        "description": "Redes de carreteras, vías férreas, aeropuertos y navegación aérea y marítima de España.",
        "folium_name": "Red de Transporte IGR",
    },
    "volcanologia": {
        "name": "Red de Vigilancia Volcánica del IGN",
        "type": "wms",
        "url": "https://wms-volcanologia.ign.es/volcanologia",
        "layer": "sis,gps",
        "tag": "volcanologia",
        "badge": "Vigilancia Volcánica",
        "description": "Estaciones sísmicas, deformación GNSS y seguimiento volcánico del IGN.",
        "folium_name": "Red Vigilancia Volcánica",
    },
    "redes_geodesicas": {
        "name": "Redes geodésicas (IGN)",
        "type": "wms",
        "url": "https://www.ign.es/wms-inspire/redes-geodesicas",
        "layer": "RED_REGENTE,RED_NAP,RED_ERGNSS",
        "tag": "redes_geodesicas",
        "badge": "Redes Geodésicas",
        "description": "Red de vértices geodésicos (REGENTE, ROI), nivelación de alta precisión (REDNAP) y estaciones GNSS.",
        "folium_name": "Redes geodésicas (IGN)",
    },
    "unidades_administrativas": {
        "name": "Unidades administrativas (Límites oficiales)",
        "type": "wms",
        "url": "https://www.ign.es/wms-inspire/unidades-administrativas",
        "layer": "AU.AdministrativeBoundary,AU.AdministrativeUnit",
        "tag": "unidades_admin",
        "badge": "Unidades Administrativas",
        "description": "Límites y divisiones territoriales oficiales de municipios, provincias y comunidades autónomas.",
        "folium_name": "Unidades administrativas",
    },
}


def compute_georeferencing_parameters(
    bounds: Tuple[float, float, float, float],
    buffer_pct: float,
    pixel_size: float,
    max_pixels_lado: int = 4000,
    max_pixels_totales: int = 16000000
) -> Dict[str, Any]:
    """
    Calcula el Bounding Box expandido por el buffer porcentual, pre-valida y escala
    las dimensiones en píxeles garantizando que NUNCA superen el límite de 4096 px
    impuesto por el servidor MapServer del IGN PNOA.
    """
    minx, miny, maxx, maxy = bounds

    # 1 & 2: Buffer porcentual
    dx = (maxx - minx) * buffer_pct
    dy = (maxy - miny) * buffer_pct
    bbox_buf = (minx - dx, miny - dy, maxx + dx, maxy + dy)
    width_m = bbox_buf[2] - bbox_buf[0]
    height_m = bbox_buf[3] - bbox_buf[1]

    # Forzar límite estricto del servidor WMS del IGN (máx. 4096 px)
    # Capped en 4000 px para evitar fallos por redondeo
    server_max_side = min(int(max_pixels_lado), 4000)
    server_max_total = min(int(max_pixels_totales), 16000000)

    ancho_px_ideal = width_m / pixel_size
    alto_px_ideal = height_m / pixel_size

    factor = min(
        server_max_side / ancho_px_ideal,
        server_max_side / alto_px_ideal,
        (server_max_total / (ancho_px_ideal * alto_px_ideal)) ** 0.5,
        1.0
    )

    if factor >= 1.0:
        # Sin reducción: se amplía ligeramente el encuadre (centrado) hasta un número entero de
        # píxeles para que el tamaño de píxel sea EXACTAMENTE el solicitado (ej. 0.25 m/px).
        ancho_px = max(1, math.ceil(ancho_px_ideal - 1e-9))
        alto_px = max(1, math.ceil(alto_px_ideal - 1e-9))
        extra_w = ancho_px * pixel_size - width_m
        extra_h = alto_px * pixel_size - height_m
        bbox_buf = (
            bbox_buf[0] - extra_w / 2.0,
            bbox_buf[1] - extra_h / 2.0,
            bbox_buf[2] + extra_w / 2.0,
            bbox_buf[3] + extra_h / 2.0,
        )
        width_m = ancho_px * pixel_size
        height_m = alto_px * pixel_size
    else:
        ancho_px = min(server_max_side, max(1, round(ancho_px_ideal * factor)))
        alto_px = min(server_max_side, max(1, round(alto_px_ideal * factor)))

    pixel_x = width_m / ancho_px
    pixel_y = - (height_m / alto_px)
    x_center_ul = bbox_buf[0] + (pixel_x / 2.0)
    y_center_ul = bbox_buf[3] + (pixel_y / 2.0)

    tfw_content = (
        f"{pixel_x:.10f}\n"
        f"0.0000000000\n"
        f"0.0000000000\n"
        f"{pixel_y:.10f}\n"
        f"{x_center_ul:.10f}\n"
        f"{y_center_ul:.10f}\n"
    )

    return {
        "bbox_buf": bbox_buf,
        "width_m": width_m,
        "height_m": height_m,
        "ancho_px": ancho_px,
        "alto_px": alto_px,
        "pixel_x": pixel_x,
        "pixel_y": pixel_y,
        "tfw_content": tfw_content,
        "scaled": factor < 0.999,
        "factor": factor,
        "ancho_px_ideal": ancho_px_ideal,
        "alto_px_ideal": alto_px_ideal,
        "tile_suffix": ""
    }


def compute_tiled_georeferencing(
    bounds: Tuple[float, float, float, float],
    buffer_pct: float,
    pixel_size: float,
    max_tile_side: int = 4000
) -> List[Dict[str, Any]]:
    """
    Subdivide un Bounding Box extenso en una cuadrícula continua de teselas contiguas
    de máximo 4000 px cada una, preservando exactamente la resolución de píxel solicitada.
    """
    minx, miny, maxx, maxy = bounds
    dx = (maxx - minx) * buffer_pct
    dy = (maxy - miny) * buffer_pct
    bbox_buf = (minx - dx, miny - dy, maxx + dx, maxy + dy)
    width_m = bbox_buf[2] - bbox_buf[0]
    height_m = bbox_buf[3] - bbox_buf[1]

    ancho_px_ideal = width_m / pixel_size
    alto_px_ideal = height_m / pixel_size

    # Si cabe en una sola imagen de <= 4000 px, retornar una sola
    if ancho_px_ideal <= max_tile_side and alto_px_ideal <= max_tile_side:
        res = compute_georeferencing_parameters(bounds, buffer_pct, pixel_size, max_tile_side)
        res["tile_suffix"] = ""
        res["row_idx"] = 0
        res["col_idx"] = 0
        res["n_rows"] = 1
        res["n_cols"] = 1
        res["offset_x_px"] = 0
        res["offset_y_px"] = 0
        res["total_grid_w"] = res["ancho_px"]
        res["total_grid_h"] = res["alto_px"]
        res["full_bbox_buf"] = res["bbox_buf"]
        res["full_width_m"] = res["width_m"]
        res["full_height_m"] = res["height_m"]
        return [res]

    # Número entero de píxeles totales y encuadre ampliado (centrado) a múltiplo exacto del
    # tamaño de píxel: todas las teselas tienen EXACTAMENTE la resolución solicitada.
    total_grid_w = max(1, math.ceil(ancho_px_ideal - 1e-9))
    total_grid_h = max(1, math.ceil(alto_px_ideal - 1e-9))
    extra_w = total_grid_w * pixel_size - width_m
    extra_h = total_grid_h * pixel_size - height_m
    bbox_buf = (
        bbox_buf[0] - extra_w / 2.0,
        bbox_buf[1] - extra_h / 2.0,
        bbox_buf[2] + extra_w / 2.0,
        bbox_buf[3] + extra_h / 2.0,
    )
    width_m = total_grid_w * pixel_size
    height_m = total_grid_h * pixel_size

    nx = max(1, math.ceil(total_grid_w / max_tile_side))
    ny = max(1, math.ceil(total_grid_h / max_tile_side))

    def _split_px(total: int, parts: int) -> List[int]:
        base, rem = divmod(total, parts)
        return [base + (1 if i < rem else 0) for i in range(parts)]

    col_w_px = _split_px(total_grid_w, nx)
    row_h_px = _split_px(total_grid_h, ny)

    tiles = []
    curr_y_offset = 0
    for r in range(ny):
        h_px = row_h_px[r]
        tile_h_m = h_px * pixel_size
        sub_maxy = bbox_buf[3] - curr_y_offset * pixel_size
        sub_miny = sub_maxy - tile_h_m
        curr_x_offset = 0
        for c in range(nx):
            w_px = col_w_px[c]
            tile_w_m = w_px * pixel_size
            sub_minx = bbox_buf[0] + curr_x_offset * pixel_size
            sub_maxx = sub_minx + tile_w_m

            pix_x = pixel_size
            pix_y = -pixel_size
            x_c = sub_minx + (pix_x / 2.0)
            y_c = sub_maxy + (pix_y / 2.0)

            tfw = (
                f"{pix_x:.10f}\n"
                f"0.0000000000\n"
                f"0.0000000000\n"
                f"{pix_y:.10f}\n"
                f"{x_c:.10f}\n"
                f"{y_c:.10f}\n"
            )

            tiles.append({
                "bbox_buf": (sub_minx, sub_miny, sub_maxx, sub_maxy),
                "width_m": tile_w_m,
                "height_m": tile_h_m,
                "ancho_px": w_px,
                "alto_px": h_px,
                "pixel_x": pix_x,
                "pixel_y": pix_y,
                "tfw_content": tfw,
                "scaled": False,
                "tile_suffix": f"_t{r+1}_{c+1}" if (nx > 1 or ny > 1) else "",
                "row_idx": r,
                "col_idx": c,
                "n_rows": ny,
                "n_cols": nx,
                "offset_x_px": curr_x_offset,
                "offset_y_px": curr_y_offset,
                "total_grid_w": total_grid_w,
                "total_grid_h": total_grid_h,
                "full_bbox_buf": bbox_buf,
                "full_width_m": width_m,
                "full_height_m": height_m
            })
            curr_x_offset += w_px
        curr_y_offset += h_px

    return tiles


@st.cache_data(ttl=600, show_spinner=False)
def fetch_wms_service_layers(clean_url: str) -> List[Tuple[str, str]]:
    """
    Consulta el GetCapabilities del servidor WMS para extraer automáticamente
    las capas disponibles con su código técnico y título legible.
    """
    clean_url = clean_url.split("?")[0].strip()
    if not clean_url or not clean_url.startswith("http"):
        return []
    try:
        session = create_resilient_session(timeout=8)
        resp = session.get(clean_url, params={"SERVICE": "WMS", "REQUEST": "GetCapabilities"}, timeout=8)
        if resp.status_code != 200:
            return []
        import xml.etree.ElementTree as ET
        root = ET.fromstring(resp.content)
        layers = []
        for el in root.iter():
            if el.tag.endswith("Layer"):
                name_el = el.find("{*}Name")
                title_el = el.find("{*}Title")
                if name_el is not None and name_el.text:
                    n = name_el.text.strip()
                    t = title_el.text.strip() if title_el is not None and title_el.text else n
                    if not n.startswith("<![CDATA") and n.upper() != "WMS":
                        if not any(x[0] == n for x in layers):
                            layers.append((n, t))
        return layers
    except Exception:
        return []


@st.cache_data(ttl=600, show_spinner=False)
def fetch_wms_server_limits(clean_url: str) -> Tuple[Optional[int], Optional[int]]:
    """
    Inspecciona el documento GetCapabilities del servidor WMS para extraer límites
    nativos de dimensiones (MaxWidth y MaxHeight), previniendo errores HTTP 400 por exceso de píxeles.
    """
    clean_url = clean_url.split("?")[0].strip()
    if not clean_url or not clean_url.startswith("http"):
        return None, None
    try:
        session = create_resilient_session(timeout=8)
        resp = session.get(clean_url, params={"SERVICE": "WMS", "REQUEST": "GetCapabilities"}, timeout=8)
        if resp.status_code != 200:
            return None, None
        import xml.etree.ElementTree as ET
        root = ET.fromstring(resp.content)
        max_w, max_h = None, None
        for el in root.iter():
            tag = el.tag.lower()
            if tag.endswith("maxwidth") and el.text and el.text.strip().isdigit():
                max_w = int(el.text.strip())
            elif tag.endswith("maxheight") and el.text and el.text.strip().isdigit():
                max_h = int(el.text.strip())
        return max_w, max_h
    except Exception:
        return None, None


_CRS_ERROR_MARKERS = (
    "invalidcrs", "invalidsrs", "crs not supported", "srs not supported",
    "unsupported crs", "unsupported srs", "invalid crs", "invalid srs",
)


def _is_crs_error(msg: str) -> bool:
    """Indica si el mensaje de error del servidor WMS se debe a que no admite el CRS pedido."""
    low = (msg or "").lower()
    return any(k in low for k in _CRS_ERROR_MARKERS)


def _densified_bounds(transformer: Transformer, bbox: Tuple[float, float, float, float], n: int = 24) -> Tuple[float, float, float, float]:
    """
    Bounding box en el CRS destino de un rectángulo del CRS origen, muestreando sus 4 bordes
    (no solo las esquinas), porque entre proyecciones los bordes rectos se curvan.
    """
    minx, miny, maxx, maxy = bbox
    src_x: List[float] = []
    src_y: List[float] = []
    for i in range(n + 1):
        t = i / n
        x_t = minx + t * (maxx - minx)
        y_t = miny + t * (maxy - miny)
        src_x += [x_t, x_t, minx, maxx]
        src_y += [miny, maxy, y_t, y_t]
    xs, ys = transformer.transform(src_x, src_y)
    return min(xs), min(ys), max(xs), max(ys)


def _warp_to_target_grid(
    src_img: Image.Image,
    transformer: Transformer,
    target_bbox: Tuple[float, float, float, float],
    out_w: int,
    out_h: int,
    src_xy_to_px,
    cell_px: int = 64,
) -> Image.Image:
    """
    Reproyecta una imagen al encuadre/píxel exacto del plano mediante una malla (Image.MESH)
    de celdas de ~cell_px píxeles: cada nodo se transforma rigurosamente con pyproj, así que el
    error de la interpolación es sub-píxel incluso en ámbitos grandes.
    transformer: CRS del plano -> CRS de la imagen origen. src_xy_to_px: coord. origen -> píxel origen.
    """
    minx, miny, maxx, maxy = target_bbox
    res_x = (maxx - minx) / out_w
    res_y = (maxy - miny) / out_h
    nx = max(1, math.ceil(out_w / cell_px))
    ny = max(1, math.ceil(out_h / cell_px))
    xs_px = [round(i * out_w / nx) for i in range(nx + 1)]
    ys_px = [round(j * out_h / ny) for j in range(ny + 1)]

    grid_x = [minx + px * res_x for py in ys_px for px in xs_px]
    grid_y = [maxy - py * res_y for py in ys_px for px in xs_px]
    tx, ty = transformer.transform(grid_x, grid_y)
    nodes = [src_xy_to_px(a, b) for a, b in zip(tx, ty)]

    def node(i: int, j: int) -> Tuple[float, float]:
        return nodes[j * (nx + 1) + i]

    mesh = []
    for j in range(ny):
        for i in range(nx):
            box = (xs_px[i], ys_px[j], xs_px[i + 1], ys_px[j + 1])
            ul, ll, lr, ur = node(i, j), node(i, j + 1), node(i + 1, j + 1), node(i + 1, j)
            mesh.append((box, (ul[0], ul[1], ll[0], ll[1], lr[0], lr[1], ur[0], ur[1])))
    return src_img.transform((out_w, out_h), Image.MESH, mesh, resample=Image.BICUBIC)


def fetch_single_wms_call(
    session: requests.Session,
    clean_url: str,
    wms_layer: str,
    crs_to_use: str,
    bbox_tuple: Tuple[float, float, float, float],
    w: int,
    h: int,
    timeout: int = 30
) -> Tuple[bool, str, Optional[bytes], Optional[Image.Image]]:
    """
    Intenta descargar una tesela o imagen WMS individual probando versiones OGC (1.3.0 y 1.1.1)
    y formatos (TIFF, PNG, JPEG), parseando de forma robusta cualquier excepción XML del servidor.
    """
    minx, miny, maxx, maxy = bbox_tuple
    bbox_xy = f"{minx},{miny},{maxx},{maxy}"
    bbox_yx = f"{miny},{minx},{maxy},{maxx}"
    is_yx = False
    try:
        crs_obj = CRS.from_user_input(crs_to_use)
        if crs_obj.axis_info and len(crs_obj.axis_info) >= 2:
            first_dir = str(crs_obj.axis_info[0].direction).lower()
            if "north" in first_dir or "lat" in first_dir:
                is_yx = True
    except Exception:
        pass

    # Orden de ejes según el estándar: WMS 1.3.0 respeta el orden oficial del CRS (lat/lon o N/E
    # cuando corresponde) y WMS 1.1.1 siempre usa X/Y. NO se prueba nunca el orden invertido: un
    # servidor podría devolver una imagen válida pero de OTRO lugar, y se guardaría como correcta.
    bbox_130 = bbox_yx if is_yx else bbox_xy
    bbox_111 = bbox_xy

    attempts = [
        ("1.3.0", "image/tiff", "CRS", bbox_130),
        ("1.3.0", "image/png", "CRS", bbox_130),
        ("1.1.1", "image/tiff", "SRS", bbox_111),
        ("1.1.1", "image/png", "SRS", bbox_111),
        ("1.3.0", "image/jpeg", "CRS", bbox_130),
        ("1.1.1", "image/jpeg", "SRS", bbox_111)
    ]
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
        "Accept": "image/tiff,image/png,image/jpeg,image/*,*/*;q=0.8"
    }
    last_err = ""
    for ver, fmt, crs_param, req_bbox in attempts:
        params = {
            "SERVICE": "WMS",
            "VERSION": ver,
            "REQUEST": "GetMap",
            "LAYERS": wms_layer,
            "STYLES": "",
            "FORMAT": fmt,
            crs_param: crs_to_use,
            "BBOX": req_bbox,
            "WIDTH": w,
            "HEIGHT": h,
            "TRANSPARENT": "TRUE"
        }
        try:
            resp = session.get(clean_url, params=params, headers=headers, timeout=timeout)
            content_type = resp.headers.get("Content-Type", "").lower()
            start_bytes = resp.content[:600]

            if (
                "xml" in content_type
                or start_bytes.startswith(b"<?xml")
                or b"<ServiceException" in start_bytes
                or b"<ExceptionReport" in start_bytes
            ):
                text = resp.text
                m = re.search(r"<ServiceException[^>]*>(.*?)</ServiceException>", text, re.DOTALL)
                if m:
                    last_err = m.group(1).strip()
                else:
                    m2 = re.search(r"<ExceptionText[^>]*>(.*?)</ExceptionText>", text, re.DOTALL)
                    if m2:
                        last_err = m2.group(1).strip()
                    else:
                        last_err = text[:250].replace("\n", " ").strip()

                # Si el error es por CRS inválido o dimensiones excedidas, detener reintentos de formato
                if _is_crs_error(last_err) or any(k in last_err.lower() for k in ["exceeds supported maximum", "greater than maximum supported"]):
                    return False, last_err, None, None
                continue

            if resp.status_code != 200:
                last_err = f"Código HTTP {resp.status_code}"
                continue

            is_image = (
                "image" in content_type
                or start_bytes.startswith(b"\x89PNG")
                or start_bytes.startswith(b"II*\x00")
                or start_bytes.startswith(b"MM\x00*")
                or start_bytes.startswith(b"\xff\xd8")
            )
            if is_image:
                try:
                    img = Image.open(io.BytesIO(resp.content))
                    if img.mode in ("RGBA", "LA") or (img.mode == "P" and "transparency" in img.info):
                        extrema = img.getextrema()
                        alpha_ext = extrema[3] if img.mode == "RGBA" else (extrema[1] if img.mode == "LA" else None)
                        if alpha_ext and alpha_ext[1] == 0:
                            last_err = "El servidor devolvió un mosaico vacío (100% transparente) sin datos en estas coordenadas."
                            continue
                    return True, "", resp.content, img
                except Exception as e:
                    last_err = f"Error decodificando imagen: {e}"
                    continue
        except Exception as req_err:
            last_err = str(req_err)
            continue
    return False, last_err, None, None


def fetch_wms_tiled_subblocks(
    session: requests.Session,
    clean_url: str,
    wms_layer: str,
    crs_to_use: str,
    bbox_tuple: Tuple[float, float, float, float],
    total_w: int,
    total_h: int,
    max_tile_side: int = 512,
    timeout: int = 30
) -> Tuple[bool, str, Optional[Image.Image]]:
    """
    Subdivide una petición WMS en una cuadrícula de subtelas concurrentes cuando el servidor
    impone límites de tamaño máximo (ej. 512x512 en Geoscience Australia) y las ensambla en una sola imagen.
    """
    minx, miny, maxx, maxy = bbox_tuple
    n_cols = max(1, int(math.ceil(total_w / max_tile_side)))
    n_rows = max(1, int(math.ceil(total_h / max_tile_side)))

    col_widths = []
    w_rem = total_w
    for c in range(n_cols):
        cw = w_rem // (n_cols - c)
        col_widths.append(cw)
        w_rem -= cw

    row_heights = []
    h_rem = total_h
    for r in range(n_rows):
        rh = h_rem // (n_rows - r)
        row_heights.append(rh)
        h_rem -= rh

    x_res = (maxx - minx) / total_w
    y_res = (maxy - miny) / total_h

    tiles_tasks = []
    curr_y_px = 0
    curr_y_coord = maxy
    for r, rh in enumerate(row_heights):
        next_y_coord = curr_y_coord - (rh * y_res)
        curr_x_px = 0
        curr_x_coord = minx
        for c, cw in enumerate(col_widths):
            next_x_coord = curr_x_coord + (cw * x_res)
            tile_bbox = (curr_x_coord, next_y_coord, next_x_coord, curr_y_coord)
            tiles_tasks.append((c, r, curr_x_px, curr_y_px, cw, rh, tile_bbox))
            curr_x_coord = next_x_coord
            curr_x_px += cw
        curr_y_coord = next_y_coord
        curr_y_px += rh

    canvas = Image.new("RGB", (total_w, total_h), (255, 255, 255))
    tile_error = None

    def fetch_subtile(task):
        c, r, x_px, y_px, cw, rh, sub_bbox = task
        ok, err_msg, raw_bytes, img_obj = fetch_single_wms_call(
            session, clean_url, wms_layer, crs_to_use, sub_bbox, cw, rh, timeout=timeout
        )
        if ok and img_obj:
            return x_px, y_px, img_obj
        raise RuntimeError(err_msg or f"Fallo en subtela ({c},{r})")

    with concurrent.futures.ThreadPoolExecutor(max_workers=min(8, len(tiles_tasks))) as executor:
        future_map = {executor.submit(fetch_subtile, t): t for t in tiles_tasks}
        for fut in concurrent.futures.as_completed(future_map):
            try:
                x_px, y_px, img_obj = fut.result()
                canvas.paste(img_obj.convert("RGB"), (x_px, y_px))
            except Exception as e:
                tile_error = str(e)

    if tile_error:
        return False, tile_error, None
    return True, "", canvas


def fetch_wms_rectified_3857(
    session: requests.Session,
    clean_url: str,
    wms_layer: str,
    crs_str: str,
    bbox_tuple: Tuple[float, float, float, float],
    total_w: int,
    total_h: int,
    max_tile_side: int = 512,
    timeout: int = 30
) -> bytes:
    """
    Fallback cuando el servidor WMS NO admite el EPSG del plano: descarga en Web Mercator
    (EPSG:3857) con resolución igual o más fina que la pedida y la reproyecta rigurosamente
    (malla pyproj) al encuadre y tamaño de píxel exactos del plano. Nunca se usa otro EPSG
    "parecido" (ED50, MGA94, etc.), porque desplazaría la imagen respecto al .tfw.
    """
    t_3857 = Transformer.from_crs(crs_str, "EPSG:3857", always_xy=True)
    b_minx, b_miny, b_maxx, b_maxy = _densified_bounds(t_3857, bbox_tuple)

    # Tamaño de un píxel del plano medido en metros Mercator (varía con la latitud):
    # se toma el más pequeño del recuadro para que la fuente nunca sea más gruesa que lo pedido.
    minx, miny, maxx, maxy = bbox_tuple
    res_x = (maxx - minx) / total_w
    res_y = (maxy - miny) / total_h
    src_res = float("inf")
    for px, py in [(minx, miny), (minx, maxy), (maxx, miny), (maxx, maxy), ((minx + maxx) / 2, (miny + maxy) / 2)]:
        x0, y0 = t_3857.transform(px, py)
        x1, y1 = t_3857.transform(px + res_x, py)
        x2, y2 = t_3857.transform(px, py + res_y)
        src_res = min(src_res, math.hypot(x1 - x0, y1 - y0), math.hypot(x2 - x0, y2 - y0))

    src_w = max(1, math.ceil((b_maxx - b_minx) / src_res))
    src_h = max(1, math.ceil((b_maxy - b_miny) / src_res))
    b_maxx = b_minx + src_w * src_res
    b_miny = b_maxy - src_h * src_res

    ok, err, canvas_3857 = fetch_wms_tiled_subblocks(
        session, clean_url, wms_layer, "EPSG:3857", (b_minx, b_miny, b_maxx, b_maxy),
        src_w, src_h, max_tile_side=max_tile_side, timeout=timeout
    )
    if not ok or canvas_3857 is None:
        raise ValueError(err or "El servidor no devolvió imagen en EPSG:3857")

    def to_px(x: float, y: float) -> Tuple[float, float]:
        return (x - b_minx) / src_res, (b_maxy - y) / src_res

    rectified = _warp_to_target_grid(canvas_3857, t_3857, bbox_tuple, total_w, total_h, to_px)
    out = io.BytesIO()
    rectified.save(out, format="TIFF")
    return out.getvalue()


def fetch_wms_ortho(
    session: requests.Session,
    wms_url: str,
    wms_layer: str,
    crs_str: str,
    bbox_buf: Tuple[float, float, float, float],
    ancho_px: int,
    alto_px: int,
    timeout: int = 35
) -> bytes:
    """
    Ejecuta la descarga GetMap bajo los estándares OGC WMS (1.3.0 y 1.1.1) SIEMPRE en el EPSG
    exacto del plano, con particionado adaptativo de teselas según límites del servidor
    (MaxWidth/MaxHeight). Si el servidor no admite ese EPSG, descarga en EPSG:3857 y reproyecta
    con rigor; jamás sustituye el EPSG por otro distinto.
    """
    clean_url = wms_url.split("?")[0].strip()
    if not clean_url:
        raise ValueError("La URL del servidor WMS está vacía. Por favor introduce una URL válida en la barra lateral.")

    host = urlparse(clean_url).netloc or "WMS"
    ancho_px = min(4000, max(1, int(ancho_px)))
    alto_px = min(4000, max(1, int(alto_px)))

    # 1. Obtener límites de dimensiones nativas del servidor WMS
    srv_w, srv_h = fetch_wms_server_limits(clean_url)
    max_tile = min(srv_w or 4000, srv_h or 4000, 4000)
    last_error = ""

    # 2. Petición directa en el EPSG del plano si entra en los límites del servidor
    if ancho_px <= max_tile and alto_px <= max_tile:
        ok, err_msg, raw_bytes, img_obj = fetch_single_wms_call(
            session, clean_url, wms_layer, crs_str, bbox_buf, ancho_px, alto_px, timeout=timeout
        )
        if ok:
            if raw_bytes and (raw_bytes.startswith(b"II*\x00") or raw_bytes.startswith(b"MM\x00*")):
                return raw_bytes
            out_tif = io.BytesIO()
            img_obj.save(out_tif, format="TIFF")
            return out_tif.getvalue()

        last_error = err_msg
        # Comprobar si el servidor impone un límite de dimensiones no declarado en GetCapabilities
        m_lim = re.search(r"(?:exceeds supported maximum|greater than maximum supported|maximum allowed width|maxwidth)\s*(\d+)", err_msg, re.I)
        if m_lim:
            max_tile = min(max_tile, int(m_lim.group(1)))

    # 3. Subparticionado en cuadrícula concurrente si excede el límite del servidor
    if (ancho_px > max_tile or alto_px > max_tile) and not _is_crs_error(last_error):
        ok_t, err_t, canvas = fetch_wms_tiled_subblocks(
            session, clean_url, wms_layer, crs_str, bbox_buf, ancho_px, alto_px, max_tile_side=max_tile, timeout=timeout
        )
        if ok_t and canvas:
            out_tif = io.BytesIO()
            canvas.save(out_tif, format="TIFF")
            return out_tif.getvalue()
        last_error = err_t

    # 4. El servidor no admite el EPSG del plano: descargar en EPSG:3857 y reproyectar con rigor
    if _is_crs_error(last_error) and crs_str.strip().upper() != "EPSG:3857":
        try:
            return fetch_wms_rectified_3857(
                session, clean_url, wms_layer, crs_str, bbox_buf, ancho_px, alto_px, max_tile_side=max_tile, timeout=timeout
            )
        except Exception as e_3857:
            last_error = (
                f"El servidor no admite {crs_str} y tampoco se pudo descargar en EPSG:3857 para reproyectar ({e_3857}). "
                f"Comprueba en la barra lateral qué EPSG admite este servidor y configúralo manualmente."
            )

    # 5. Diagnóstico guiado si la capa no existe en el servidor
    if "LayerNotDefined" in last_error or "unacceptable layer names" in last_error.lower():
        available = fetch_wms_service_layers(clean_url)
        if available:
            layer_sample = ", ".join([f"'{n}' ({t})" if n != t else f"'{n}'" for n, t in available[:8]])
            if len(available) > 8:
                layer_sample += f", ... (+{len(available)-8} más)"
            raise ValueError(
                f"Servidor WMS ({host}): La capa solicitada '{wms_layer}' no existe en este servidor.\n\n"
                f"📋 Capas válidas en este servidor: {layer_sample}\n\n"
                f"👉 Por favor selecciona o introduce una de estas capas (ej: '{available[0][0]}') en la barra lateral."
            )

    raise ValueError(f"Servidor WMS ({host}): {last_error or 'No fue posible obtener imagen en los formatos disponibles (TIFF/PNG/JPEG)'}")


# Zoom máximo con imagen REAL garantizada en Google / Esri. Por encima (z20, z21) ambos servidores
# devuelven en muchas zonas (ej. Madrid, Soria, Sevilla) teselas que son solo una ampliación del
# zoom 19, sin más detalle. z19 ≈ 0.23 m/px en España y ≈ 0.30 m/px en el ecuador.
XYZ_MAX_ZOOM = 19
XYZ_MAX_TILES = 2500       # Protección de memoria: ~2500 teselas = lienzo de ~12.800 px de lado


def xyz_native_resolution(lat_deg: float, zoom: int) -> float:
    """Tamaño de píxel real sobre el terreno (m/px) de una tesela Web Mercator a esa latitud y zoom."""
    return 156543.03392 * math.cos(math.radians(lat_deg)) / (2 ** zoom)


def fetch_xyz_ortho(
    session: requests.Session,
    tile_url_template: str,
    crs_str: str,
    bbox_buf: Tuple[float, float, float, float],
    ancho_px: int,
    alto_px: int,
    timeout: int = 25,
    max_zoom: int = XYZ_MAX_ZOOM,
    allow_zoom_stepdown: bool = False,
) -> bytes:
    """
    Descarga ortofotografía de servidores de teselas XYZ (Google / Esri / Wayback) en Web Mercator
    y la reproyecta (malla pyproj) al encuadre y resolución exactos del plano.

    Garantía de resolución: para servicios actuales elige el zoom cuya resolución sobre el terreno es
    IGUAL O MÁS FINA que la pedida. Para archivos históricos (allow_zoom_stepdown=True), si una captura
    antigua (ej. 2014) fue archivada hasta zoom 17 o 18, desciende automáticamente al máximo zoom real
    disponible de esa fecha y lo rectifica al encuadre CAD exacto.
    """
    ancho_px = min(4000, max(1, int(ancho_px)))
    alto_px = min(4000, max(1, int(alto_px)))

    # Esri devuelve una imagen gris "Map data not yet available" con HTTP 200 donde no hay datos;
    # con blankTile=false responde 404 y podemos detectarlo.
    if "arcgisonline.com" in tile_url_template and "blanktile" not in tile_url_template.lower():
        tile_url_template += ("&" if "?" in tile_url_template else "?") + "blankTile=false"

    t_3857 = Transformer.from_crs(crs_str, "EPSG:3857", always_xy=True)
    t_4326 = Transformer.from_crs(crs_str, "EPSG:4326", always_xy=True)

    minx, miny, maxx, maxy = bbox_buf
    target_res = min((maxx - minx) / ancho_px, (maxy - miny) / alto_px)
    if target_res <= 0:
        raise ValueError("Encuadre de descarga no válido (tamaño cero).")

    # Peor caso: el punto más cercano al ecuador es donde una tesela tiene píxeles más gruesos.
    _, lats = t_4326.transform(
        [minx, minx, maxx, maxx, (minx + maxx) / 2], [miny, maxy, miny, maxy, (miny + maxy) / 2]
    )
    lat_worst = 0.0 if min(lats) <= 0.0 <= max(lats) else min(lats, key=abs)

    zoom = max(0, math.ceil(math.log2(156543.03392 * math.cos(math.radians(lat_worst)) / target_res) - 1e-9))
    if zoom > max_zoom:
        if allow_zoom_stepdown:
            zoom = max_zoom
        else:
            raise ValueError(
                f"La resolución pedida ({target_res:.3f} m/px) es más fina que la máxima con imagen real garantizada "
                f"en este servicio aquí (≈ {xyz_native_resolution(lat_worst, max_zoom):.3f} m/px). Por encima, Google/Esri "
                f"solo entregan ampliaciones sin más detalle. Elige una resolución igual o mayor, o usa la "
                f"ortofoto PNOA del IGN (hasta 0.15–0.25 m/px reales en España)."
            )

    origin_shift = 20037508.342789244
    b_minx, b_miny, b_maxx, b_maxy = _densified_bounds(t_3857, bbox_buf)
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36",
        "Accept": "image/webp,image/apng,image/*,*/*;q=0.8"
    }

    min_allowed_zoom = 12 if allow_zoom_stepdown else zoom
    curr_zoom = zoom
    last_missing = 0
    last_native_res = xyz_native_resolution(lat_worst, zoom)

    while curr_zoom >= min_allowed_zoom:
        native_res = xyz_native_resolution(lat_worst, curr_zoom)
        last_native_res = native_res
        s_world = 256.0 * (2 ** curr_zoom)

        def merc_to_world_px(x: float, y: float, _sw: float = s_world) -> Tuple[float, float]:
            return (x + origin_shift) / (2.0 * origin_shift) * _sw, (origin_shift - y) / (2.0 * origin_shift) * _sw

        wx0, wy0 = merc_to_world_px(b_minx, b_maxy)
        wx1, wy1 = merc_to_world_px(b_maxx, b_miny)
        n_world = 2 ** curr_zoom
        tile_x_min = max(0, int(math.floor(wx0 / 256.0)) - 1)
        tile_x_max = min(n_world - 1, int(math.floor(wx1 / 256.0)) + 1)
        tile_y_min = max(0, int(math.floor(wy0 / 256.0)) - 1)
        tile_y_max = min(n_world - 1, int(math.floor(wy1 / 256.0)) + 1)

        n_tiles = (tile_x_max - tile_x_min + 1) * (tile_y_max - tile_y_min + 1)
        if n_tiles > XYZ_MAX_TILES:
            raise ValueError(
                f"El ámbito requiere {n_tiles} teselas a zoom {curr_zoom} (≈{native_res:.3f} m/px), por encima del límite de "
                f"{XYZ_MAX_TILES}. Usa el modo 'Dividir en teselas' o reduce el ámbito; no se rebaja la resolución."
            )

        def fetch_single_tile(tx: int, ty: int, _z: int = curr_zoom):
            sub = "mt" + str((tx + ty) % 4)
            url = tile_url_template.format(x=tx, y=ty, z=_z, s=sub)
            try:
                resp = session.get(url, headers=headers, timeout=timeout)
                if resp.status_code == 200 and len(resp.content) > 100:
                    return tx, ty, resp.content
            except Exception:
                pass
            return tx, ty, None

        req_x0, req_x1 = int(math.floor(wx0 / 256.0)), int(math.floor(wx1 / 256.0))
        req_y0, req_y1 = int(math.floor(wy0 / 256.0)), int(math.floor(wy1 / 256.0))

        # Sonda rápida de la tesela central cuando se permite descenso histórico para evitar ráfagas de 404
        if allow_zoom_stepdown and curr_zoom > min_allowed_zoom:
            probe_tx = (req_x0 + req_x1) // 2
            probe_ty = (req_y0 + req_y1) // 2
            _, _, probe_data = fetch_single_tile(probe_tx, probe_ty)
            if not probe_data:
                curr_zoom -= 1
                continue

        canvas_w = (tile_x_max - tile_x_min + 1) * 256
        canvas_h = (tile_y_max - tile_y_min + 1) * 256
        canvas = Image.new("RGB", (canvas_w, canvas_h), (230, 230, 230))
        missing_required = 0

        tile_coords = [(tx, ty) for ty in range(tile_y_min, tile_y_max + 1) for tx in range(tile_x_min, tile_x_max + 1)]
        with concurrent.futures.ThreadPoolExecutor(max_workers=min(12, len(tile_coords) or 1)) as pool:
            futures = [pool.submit(fetch_single_tile, tx, ty) for tx, ty in tile_coords]
            for fut in concurrent.futures.as_completed(futures):
                tx, ty, data = fut.result()
                pasted = False
                if data:
                    try:
                        img = Image.open(io.BytesIO(data)).convert("RGB")
                        canvas.paste(img, ((tx - tile_x_min) * 256, (ty - tile_y_min) * 256))
                        pasted = True
                    except Exception:
                        pass
                if not pasted and req_x0 <= tx <= req_x1 and req_y0 <= ty <= req_y1:
                    missing_required += 1

        if missing_required == 0:
            def to_canvas_px(
                x: float,
                y: float,
                _tx0: int = tile_x_min,
                _ty0: int = tile_y_min,
                _m2p=merc_to_world_px,
            ) -> Tuple[float, float]:
                wx, wy = _m2p(x, y)
                return wx - _tx0 * 256.0, wy - _ty0 * 256.0

            rectified = _warp_to_target_grid(canvas, t_3857, bbox_buf, ancho_px, alto_px, to_canvas_px)
            out_buf = io.BytesIO()
            rectified.save(out_buf, format="TIFF")
            return out_buf.getvalue()

        last_missing = missing_required
        curr_zoom -= 1

    raise ValueError(
        f"El servicio no tiene imagen a zoom {zoom} (≈{last_native_res:.3f} m/px) en {last_missing} tesela(s) de esta zona. "
        f"No se entrega una imagen de menor detalle: elige una resolución más gruesa "
        f"(≥ {last_native_res * 2:.2f} m/px) o prueba otro servicio."
    )


# --------------------------------------------------------------------------------------
# 4. MAPA INTERACTIVO DE CONFIRMACIÓN DE UBICACIÓN
# --------------------------------------------------------------------------------------
CRS_REGIONAL_CENTROIDS: Dict[int, Tuple[float, float, int]] = {
    # 🇪🇸 España (Península, Islas y husos oficiales)
    25830: (40.4168, -3.7038, 6),    # Península Central / Madrid (ETRS89 UTM 30N)
    25829: (42.5000, -7.8000, 7),    # Galicia / Asturias / Huelva (ETRS89 UTM 29N)
    25831: (41.4000, 1.8000, 7),     # Cataluña / Baleares / C. Valenciana (ETRS89 UTM 31N)
    25828: (28.4500, -15.5000, 7),   # Islas Canarias (ETRS89 UTM 28N)
    32628: (28.3000, -15.5000, 8),   # Islas Canarias Oficial (WGS 84 UTM 28N)
    23030: (40.4168, -3.7038, 6),    # España ED50 UTM 30N
    23029: (42.5000, -7.8000, 7),    # España ED50 UTM 29N
    23031: (41.4000, 1.8000, 7),     # España ED50 UTM 31N
    4258:  (40.4168, -3.7038, 6),    # ETRS89 Geográficas Lat/Lon España
    4230:  (40.4168, -3.7038, 6),    # ED50 Geográficas Lat/Lon España
    # 🇨🇴 Colombia
    9377: (4.6500, -74.1000, 6),     # Colombia Origen Nacional Oficial
    3116: (4.7110, -74.0721, 9),     # Bogotá D.C. / Cundinamarca (MAGNA Bogotá)
    3115: (5.0000, -75.8000, 8),     # Medellín / Cali / Antioquia / Valle (MAGNA Oeste)
    3117: (6.5000, -73.1000, 8),     # Bucaramanga / Boyacá / Santander (MAGNA Este Central)
    3118: (4.0000, -71.0000, 7),     # Orinoquía / Llanos / Amazonía (MAGNA Este)
    3114: (2.2000, -78.0000, 8),     # Nariño / Pasto / Chocó (MAGNA Oeste Lejano)
    4686: (4.6500, -74.1000, 6),     # MAGNA-SIRGAS Geográficas
    # 🇲🇽 México
    6369: (19.4326, -99.1332, 8),    # Ciudad de México / Centro / Puebla (UTM 14N)
    6368: (20.6597, -103.3496, 8),   # Jalisco / Guadalajara / Nayarit (UTM 13N)
    6370: (19.8000, -90.5000, 7),    # Veracruz / Tabasco / Yucatán / Cancún (UTM 15N)
    6367: (29.0730, -110.9559, 7),   # Sonora / Hermosillo / Chihuahua (UTM 12N)
    6366: (32.5149, -117.0382, 8),   # Baja California / Tijuana (UTM 11N)
    4484: (31.5000, -115.5000, 7),   # Baja California ITRF92 (UTM 11N)
    # 🇵🇦 Panamá
    32618: (8.9824, -79.5199, 9),    # Ciudad de Panamá / Canal / Colón (UTM 18N)
    32617: (8.4273, -82.4309, 9),    # Chiriquí / David / Bocas del Toro (UTM 17N)
    5368:  (8.9824, -79.5199, 9),    # MACARIO SOLIS Panamá
    5370:  (8.9824, -79.5199, 9),    # MACARIO SOLIS Panamá
    5371:  (8.9824, -79.5199, 9),    # MACARIO SOLIS Panamá
    5469:  (8.9824, -79.5199, 9),    # Panamá-Colón 1911
    # 🇵🇪 Perú
    32718: (-12.0464, -77.0428, 9),  # Lima / Callao / Junín (UTM 18S)
    32717: (-5.1945, -80.6328, 8),   # Piura / Trujillo / Norte (UTM 17S)
    32719: (-14.5000, -72.0000, 7),  # Cusco / Arequipa / Sur (UTM 19S)
    # 🇨🇱 Chile
    5361: (-33.4489, -70.6693, 8),   # Santiago / Valparaíso / Centro (UTM 19S)
    5362: (-23.6509, -70.3975, 7),   # Antofagasta / Norte (UTM 18S)
    # 🇦🇷 Argentina
    5346: (-34.6037, -58.3816, 7),   # Buenos Aires / Faja 4
    5347: (-35.0000, -57.5000, 7),   # La Plata / Faja 5
    # 🇧🇪 Bélgica
    31370: (50.8503, 4.3517, 8),     # Bruselas / Bélgica Lambert 72
    3812:  (50.8503, 4.3517, 8),     # Bélgica Lambert 2008
    # 🇸🇪 Suecia (Únicamente si se selecciona expresamente SWEREF99 TM)
    3006: (59.3293, 18.0686, 6),     # Estocolmo / SWEREF99 TM
    # 🇦🇺 Australia
    7855: (-37.8136, 144.9631, 8),   # Melbourne (MGA zone 55)
    7856: (-33.8688, 151.2093, 8),   # Sydney (MGA zone 56)
    7854: (-31.9505, 115.8605, 8),   # Perth (MGA zone 54)
    28355: (-37.8136, 144.9631, 8),
    28356: (-33.8688, 151.2093, 8),
    # 🇺🇸 Estados Unidos
    26918: (40.7128, -74.0060, 8),   # Nueva York / NAD83 zone 18N
    26910: (37.7749, -122.4194, 8),  # California / San Francisco (NAD83 zone 10N)
    # 🌎 Sistemas Globales (Inician en España como vista de bienvenida predeterminada)
    3857: (40.4168, -3.7038, 6),     # Web Mercator
    4326: (40.4168, -3.7038, 6),     # WGS 84 Geográficas
    32630: (40.4168, -3.7038, 6),    # WGS 84 UTM 30N
}


def get_crs_default_center(crs_str: str) -> Tuple[float, float, int]:
    """
    Obtiene latitud, longitud y nivel de zoom precisos para centrar el visor
    según la región y el sistema de coordenadas de referencia (CRS) activo.
    Inicia por defecto en España (Península Ibérica / Madrid) para EPSG:25830.
    """
    try:
        clean_num_str = re.sub(r"[^\d]", "", str(crs_str))
        if clean_num_str.isdigit():
            num_code = int(clean_num_str)
            if num_code in CRS_REGIONAL_CENTROIDS:
                return CRS_REGIONAL_CENTROIDS[num_code]

        c = CRS.from_user_input(crs_str)
        epsg_resolved = c.to_epsg()
        if epsg_resolved and epsg_resolved in CRS_REGIONAL_CENTROIDS:
            return CRS_REGIONAL_CENTROIDS[epsg_resolved]

        c_name = (c.name or "").lower()
        area_name = (c.area_of_use.name if c.area_of_use else "").lower()
        full_text = f"{c_name} {area_name}"

        # Reconocimiento inteligente por país en metadatos oficiales del CRS
        if any(k in full_text for k in ["spain", "españa", "etrs89", "ed50", "canary", "canarias", "balearic"]):
            if "canary" in full_text or "canarias" in full_text:
                return 28.3000, -15.5000, 8
            if "galicia" in full_text or "29n" in full_text:
                return 42.5000, -7.8000, 7
            if "catal" in full_text or "balearic" in full_text or "31n" in full_text:
                return 41.4000, 1.8000, 7
            return 40.4168, -3.7038, 6

        if "colombia" in full_text or "magna" in full_text:
            return 4.6500, -74.1000, 6

        if "mexic" in full_text or "méxic" in full_text:
            return 19.4326, -99.1332, 7

        if "panam" in full_text:
            return 8.9824, -79.5199, 9

        if "peru" in full_text or "perú" in full_text:
            return -12.0464, -77.0428, 8

        if "chile" in full_text:
            return -33.4489, -70.6693, 7

        if "argentin" in full_text or "posgar" in full_text:
            return -34.6037, -58.3816, 6

        if "belgi" in full_text:
            return 50.8503, 4.3517, 8

        if "sweden" in full_text or "sweref" in full_text:
            return 59.3293, 18.0686, 6

        a = c.area_of_use
        if a and a.west is not None and a.east is not None and a.south is not None and a.north is not None:
            lat_south = max(-80.0, a.south)
            lat_north = min(84.0, a.north)
            if lat_north > 70.0 and lat_south < 45.0:
                lat = lat_south + (min(55.0, lat_north) - lat_south) * 0.5
            else:
                lat = (lat_south + lat_north) / 2.0
            lon = (a.west + a.east) / 2.0
            return lat, lon, 7
    except Exception:
        pass

    # Fallback predeterminado de bienvenida: España Peninsular / Madrid
    return 40.4168, -3.7038, 6


def generate_preview_map(
    polygons: Optional[List[Dict[str, Any]]] = None,
    crs_str: str = "EPSG:25830",
    buffer_pct: float = 0.04,
    active_service_key: str = "google_sat",
    custom_wms_url: str = "",
    custom_wms_layer: str = "",
    custom_wms_tag: str = "wms_custom",
    enable_draw: bool = True,
    auto_locate: bool = False,
    custom_xyz_url: str = "",
    custom_xyz_name: str = "",
    custom_xyz_max_native_zoom: int = 19,
) -> folium.Map:
    """
    Crea un mapa interactivo con ortofotografía satelital y capas oficiales del IGN.
    Permite visualizar polígonos existentes (DXF/KML), geolocalizar la posición actual del
    navegador (GPS) y trazar nuevas parcelas directamente en el visor mediante la barra
    de herramientas de dibujo (Draw: polígonos y rectángulos).
    """
    has_polys = bool(polygons)
    all_lats: List[float] = []
    all_lons: List[float] = []
    converted_polygons = []

    if has_polys:
        try:
            transformer = Transformer.from_crs(crs_str, "EPSG:4326", always_xy=True)
            for p in polygons:
                pts = p.get("pts", [])
                bounds = p.get("bounds")
                if not pts or not bounds:
                    continue

                latlon_ring = []
                for x, y in pts:
                    try:
                        lon, lat = transformer.transform(x, y)
                        if -90 <= lat <= 90 and -180 <= lon <= 180:
                            latlon_ring.append([lat, lon])
                            all_lats.append(lat)
                            all_lons.append(lon)
                    except Exception:
                        continue

                # Marco rectangular ortogonal exacto de la salida TIF con buffer
                minx, miny, maxx, maxy = bounds
                dx = (maxx - minx) * buffer_pct
                dy = (maxy - miny) * buffer_pct
                bbox_buf = (minx - dx, miny - dy, maxx + dx, maxy + dy)
                width_salida = bbox_buf[2] - bbox_buf[0]
                height_salida = bbox_buf[3] - bbox_buf[1]
                bbox_corners = [
                    (bbox_buf[0], bbox_buf[1]),
                    (bbox_buf[2], bbox_buf[1]),
                    (bbox_buf[2], bbox_buf[3]),
                    (bbox_buf[0], bbox_buf[3])
                ]

                bbox_latlon = []
                for x, y in bbox_corners:
                    try:
                        lon, lat = transformer.transform(x, y)
                        if -90 <= lat <= 90 and -180 <= lon <= 180:
                            bbox_latlon.append([lat, lon])
                            all_lats.append(lat)
                            all_lons.append(lon)
                    except Exception:
                        continue

                if len(latlon_ring) >= 3:
                    converted_polygons.append({
                        "info": p,
                        "locations": latlon_ring,
                        "bbox_locations": bbox_latlon,
                        "width_salida": round(width_salida, 1),
                        "height_salida": round(height_salida, 1),
                        "center": [sum(pt[0] for pt in latlon_ring)/len(latlon_ring), sum(pt[1] for pt in latlon_ring)/len(latlon_ring)]
                    })
        except Exception:
            pass

    if all_lats and all_lons:
        center_lat = sum(all_lats) / len(all_lats)
        center_lon = sum(all_lons) / len(all_lons)
        zoom_start = 15
    elif "active_map_center" in st.session_state and st.session_state["active_map_center"]:
        center_lat, center_lon, zoom_start = st.session_state["active_map_center"]
    else:
        center_lat, center_lon, zoom_start = get_crs_default_center(crs_str)

    m = folium.Map(
        location=[center_lat, center_lon],
        zoom_start=zoom_start,
        control_scale=True
    )

    folium.TileLayer(
        tiles="https://mt1.google.com/vt/lyrs=s&x={x}&y={y}&z={z}",
        attr="Google Maps",
        name="🌍 Google Satélite (Mundial)",
        overlay=False,
        control=True
    ).add_to(m)

    folium.TileLayer(
        tiles="https://mt1.google.com/vt/lyrs=y&x={x}&y={y}&z={z}",
        attr="Google Maps",
        name="🌍 Google Híbrido (Satélite + Vías)",
        overlay=False,
        control=True
    ).add_to(m)

    folium.TileLayer(
        tiles="https://server.arcgisonline.com/ArcGIS/rest/services/World_Imagery/MapServer/tile/{z}/{y}/{x}",
        attr="Esri Satellite",
        name="🛰️ Esri World Imagery",
        overlay=False,
        control=True
    ).add_to(m)

    folium.TileLayer(
        tiles="OpenStreetMap",
        name="🗺️ Callejero OpenStreetMap",
        overlay=False,
        control=True
    ).add_to(m)

    # Si el servicio activo es Satélite Histórico Mundial (Esri Wayback), añadir capa superpuesta activa
    if active_service_key == "esri_wayback" and custom_xyz_url:
        try:
            folium.TileLayer(
                tiles=custom_xyz_url,
                attr="Esri World Imagery Wayback",
                name=custom_xyz_name or "🕰️ Satélite Histórico (Wayback)",
                overlay=True,
                control=True,
                show=True,
                max_zoom=21,
                max_native_zoom=max(12, min(19, int(custom_xyz_max_native_zoom))),
            ).add_to(m)
        except Exception:
            pass

    # Si el servicio seleccionado es un WMS de SERVICES_CATALOG (incluyendo vuelos históricos dinámicos)
    if active_service_key in SERVICES_CATALOG and SERVICES_CATALOG[active_service_key].get("type") == "wms" and active_service_key != "custom":
        serv = SERVICES_CATALOG[active_service_key]
        w_url = custom_wms_url if custom_wms_url else serv.get("url", "")
        w_layer = custom_wms_layer if custom_wms_layer else serv.get("layer", "")
        w_name = custom_wms_tag if (custom_wms_url or custom_wms_layer) and custom_wms_tag else serv.get("folium_name", serv.get("name", "Capa WMS"))
        if w_url and w_layer:
            try:
                folium.WmsTileLayer(
                    url=w_url.split("?")[0].strip(),
                    layers=w_layer,
                    fmt="image/png",
                    transparent=True,
                    name=w_name,
                    overlay=True,
                    control=True,
                    show=True
                ).add_to(m)
            except Exception:
                pass

    if active_service_key == "custom" and custom_wms_url and custom_wms_layer:
        try:
            folium.WmsTileLayer(
                url=custom_wms_url.split("?")[0].strip(),
                layers=custom_wms_layer,
                fmt="image/png",
                transparent=True,
                name=f"⚙️ WMS Personalizado ({custom_wms_tag})",
                overlay=True,
                control=True,
                show=True
            ).add_to(m)
        except Exception:
            pass

    colors = ["#f59e0b", "#06b6d4", "#10b981", "#ec4899", "#8b5cf6", "#3b82f6"]
    for i, poly_item in enumerate(converted_polygons):
        p_info = poly_item["info"]
        col = colors[i % len(colors)]

        # 1. Polígono del Marco de la Imagen de Salida (TIF resultante con buffer)
        if len(poly_item["bbox_locations"]) == 4:
            bbox_popup_html = f"""
            <div style="font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, sans-serif; font-size: 13px; line-height: 1.5; min-width: 210px; color: #f8fafc;">
                <div style="color: {col}; font-size: 14px; font-weight: 700; border-bottom: 1px solid #334155; padding-bottom: 4px; margin-bottom: 6px;">🖼️ Imagen de Salida TIF #{p_info['id']}</div>
                <div style="margin-bottom: 3px;"><b style="color: #94a3b8;">Archivo:</b> <span style="font-family: monospace;">{p_info['nombre_archivo']}.tif</span></div>
                <div style="margin-bottom: 3px;"><b style="color: #94a3b8;">Encuadre:</b> {poly_item['width_salida']} × {poly_item['height_salida']} m</div>
                <div style="margin-bottom: 3px;"><b style="color: #94a3b8;">Buffer perimetral:</b> {round(buffer_pct * 100)}%</div>
                <div><b style="color: #94a3b8;">Calidad recomendada:</b> <span style="color: #10b981; font-weight: 600;">{p_info.get('calidad_sugerida', '1.00 m/px')}</span></div>
            </div>
            """

            folium.Polygon(
                locations=poly_item["bbox_locations"],
                color=col,
                weight=2,
                dash_array="6, 6",
                fill=True,
                fill_color=col,
                fill_opacity=0.10,
                popup=folium.Popup(bbox_popup_html, max_width=320),
                tooltip=f"🖼️ Salida #{p_info['id']} | {poly_item['width_salida']}m × {poly_item['height_salida']}m"
            ).add_to(m)

        # 2. Polígono de la Geometría CAD (Parcela interior)
        popup_html = f"""
        <div style="font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, sans-serif; font-size: 13px; line-height: 1.5; min-width: 190px; color: #f8fafc;">
            <div style="color: {col}; font-size: 14px; font-weight: 700; border-bottom: 1px solid #334155; padding-bottom: 4px; margin-bottom: 6px;">📐 Geometría CAD #{p_info['id']}</div>
            <div style="margin-bottom: 3px;"><b style="color: #94a3b8;">Capa:</b> <span style="background: #334155; padding: 1px 5px; border-radius: 4px; font-family: monospace;">{p_info['capa']}</span></div>
            <div style="margin-bottom: 3px;"><b style="color: #94a3b8;">Nombre:</b> {p_info['nombre_archivo']}</div>
            <div style="margin-bottom: 3px;"><b style="color: #94a3b8;">Dimensiones:</b> {p_info['ancho_m']} × {p_info['alto_m']} m</div>
            <div style="margin-bottom: 3px;"><b style="color: #94a3b8;">Área:</b> <span style="color: #38bdf8; font-weight: 600;">{p_info['area_m2']:,} m²</span> ({(p_info['area_m2']/10000):.2f} ha)</div>
            <div><b style="color: #94a3b8;">Calidad sugerida:</b> <span style="color: #10b981; font-weight: 600;">{p_info.get('calidad_sugerida', '1.00 m/px')}</span></div>
        </div>
        """

        folium.Polygon(
            locations=poly_item["locations"],
            color=col,
            weight=3,
            fill=True,
            fill_color=col,
            fill_opacity=0.35,
            popup=folium.Popup(popup_html, max_width=300),
            tooltip=f"📐 Parcela #{p_info['id']} | {p_info['capa']} ({p_info['ancho_m']}m × {p_info['alto_m']}m)"
        ).add_to(m)

        folium.CircleMarker(
            location=poly_item["center"],
            radius=6,
            color="#ffffff",
            weight=2,
            fill=True,
            fill_color=col,
            fill_opacity=0.9,
            tooltip=f"Centroide Polígono #{p_info['id']}"
        ).add_to(m)

    if all_lats and all_lons:
        min_lat, max_lat = min(all_lats), max(all_lats)
        min_lon, max_lon = min(all_lons), max(all_lons)
        m.fit_bounds([[min_lat, min_lon], [max_lat, max_lon]])

    # Barra de herramientas para dibujar polígonos o rectángulos libres en el mapa
    if enable_draw:
        Draw(
            export=False,
            filename="poligono.geojson",
            position="topleft",
            draw_options={
                "polyline": False,
                "rectangle": True,
                "polygon": True,
                "circle": False,
                "marker": False,
            },
            edit_options={"edit": True, "remove": True}
        ).add_to(m)

    # Botón y servicio de geolocalización GPS del navegador
    LocateControl(
        auto_start=auto_locate,
        position="topleft",
        strings={
            "title": "📍 Mostrar mi ubicación actual (GPS del navegador)",
            "popup": "Estás a una distancia estimada de {distance} {unit} de este punto"
        },
        locateOptions={
            "enableHighAccuracy": True,
            "maxZoom": 18
        }
    ).add_to(m)

    folium.LayerControl(position="topright", collapsed=False).add_to(m)

    return m


def render_crs_zone_helper(active_code: Any, search_query: str = "") -> None:
    """
    Muestra una guía visual interactiva en la barra lateral para orientar al usuario
    sobre qué huso/zona EPSG oficial debe utilizar según la región o ciudad de su proyecto.
    """
    code_str = str(active_code).strip()
    sq_norm = normalize_search_text(search_query)

    is_colombia = (
        code_str in {"9377", "3114", "3115", "3116", "3117", "3118", "4686", "6247"}
        or any(k in sq_norm for k in ["colombia", "bogota", "medellin", "cali", "antioquia", "magna"])
    )
    is_spain = (
        code_str in {"25828", "25829", "25830", "25831", "32628", "23028", "23029", "23030", "23031", "4258"}
        or any(k in sq_norm for k in ["espana", "spain", "madrid", "galicia", "canarias", "cataluna", "barcelona"])
    )
    is_mexico = (
        code_str in {"6366", "6367", "6368", "6369", "6370", "6371", "4484"}
        or any(k in sq_norm for k in ["mexico", "cdmx", "jalisco", "guadalajara", "yucatan"])
    )
    is_panama = (
        code_str in {"32617", "32618", "5469", "5472", "5368", "5370", "5371"}
        or "panama" in sq_norm
    )
    is_peru = (
        code_str in {"32717", "32718", "32719", "24877", "24878", "24879"}
        or any(k in sq_norm for k in ["peru", "lima", "arequipa", "cusco"])
    )

    if is_colombia:
        with st.sidebar.expander("🗺️ ¿Qué zona de Colombia debo elegir?", expanded=True):
            st.markdown("""
            <div style="font-size: 0.85rem; line-height: 1.45; color: #cbd5e1;">
                <div style="color: #38bdf8; font-weight: 700; margin-bottom: 4px;">🇨🇴 Guía oficial para Colombia:</div>
                <div style="margin-bottom: 6px; padding: 4px 8px; background: rgba(56, 189, 248, 0.12); border-left: 3px solid #38bdf8; border-radius: 4px;">
                    <b>⭐ EPSG:9377 (Origen Nacional):</b> Norma oficial única del IGAC (Res. 471/2020) para <u>toda Colombia</u>. Recomendado para todos los planos nuevos.
                </div>
                <b>Sistemas tradicionales de 5 orígenes (pre-2020):</b><br/>
                • <b>EPSG:3116 (Bogotá / Central):</b> Bogotá D.C., Cundinamarca, Huila, Tolima.<br/>
                • <b>EPSG:3115 (Oeste):</b> Medellín, Cali, Antioquia, Valle del Cauca, Cauca, Eje Cafetero.<br/>
                • <b>EPSG:3117 (Este Central):</b> Boyacá, Meta (Villavicencio), Santander, Casanare.<br/>
                • <b>EPSG:3118 (Este):</b> Arauca, Vichada, Guainía, Vaupés, Amazonas.<br/>
                • <b>EPSG:3114 (Oeste Lejano):</b> Nariño (Pasto), Chocó pacífico.
            </div>
            """, unsafe_allow_html=True)

    elif is_spain:
        with st.sidebar.expander("🗺️ ¿Qué huso de España debo elegir?", expanded=True):
            st.markdown("""
            <div style="font-size: 0.85rem; line-height: 1.45; color: #cbd5e1;">
                <div style="color: #38bdf8; font-weight: 700; margin-bottom: 4px;">🇪🇸 Husos oficiales UTM ETRS89 (IGN):</div>
                • <b>⭐ EPSG:25830 (UTM 30N):</b> Península Central, Madrid, Castilla y León, Castilla-La Mancha, Andalucía central, País Vasco, Cantabria, Navarra, La Rioja, Aragón oeste.<br/>
                • <b>EPSG:25829 (UTM 29N):</b> Galicia (A Coruña, Pontevedra, Lugo, Ourense), Asturias occidental, Extremadura / Huelva oeste.<br/>
                • <b>EPSG:25831 (UTM 31N):</b> Cataluña (Barcelona, Girona, Lleida, Tarragona), Islas Baleares, Comunidad Valenciana este.<br/>
                • <b>EPSG:32628 (UTM 28N):</b> Islas Canarias (Tenerife, Gran Canaria, Lanzarote, etc.).<br/>
                • <i>EPSG:23030 (ED50 UTM 30N):</i> Solo para cartografía histórica pre-2007.
            </div>
            """, unsafe_allow_html=True)

    elif is_mexico:
        with st.sidebar.expander("🗺️ ¿Qué zona de México debo elegir?", expanded=True):
            st.markdown("""
            <div style="font-size: 0.85rem; line-height: 1.45; color: #cbd5e1;">
                <div style="color: #38bdf8; font-weight: 700; margin-bottom: 4px;">🇲🇽 Zonas oficiales UTM ITRF2008 (INEGI):</div>
                • <b>⭐ EPSG:6369 (UTM 14N):</b> Ciudad de México (CDMX), Edo. de México, Puebla, Querétaro, Guanajuato, Hidalgo, Morelos, San Luis Potosí.<br/>
                • <b>EPSG:6368 (UTM 13N):</b> Jalisco (Guadalajara), Michoacán, Colima, Nayarit, Sinaloa, Durango, Zacatecas.<br/>
                • <b>EPSG:6370 (UTM 15N):</b> Veracruz, Tabasco, Chiapas, Campeche, Yucatán (Mérida), Quintana Roo (Cancún).<br/>
                • <b>EPSG:6367 (UTM 12N):</b> Sonora (Hermosillo), Chihuahua oeste, Baja California Sur.<br/>
                • <b>EPSG:6366 (UTM 11N):</b> Baja California (Tijuana, Mexicali, Ensenada).
            </div>
            """, unsafe_allow_html=True)

    elif is_panama:
        with st.sidebar.expander("🗺️ ¿Qué zona de Panamá debo elegir?", expanded=True):
            st.markdown("""
            <div style="font-size: 0.85rem; line-height: 1.45; color: #cbd5e1;">
                <div style="color: #38bdf8; font-weight: 700; margin-bottom: 4px;">🇵🇦 Zonas UTM métricas para Panamá (WGS 84):</div>
                • <b>⭐ EPSG:32618 (UTM 18N):</b> Ciudad de Panamá, Zona del Canal, Colón, Darién, Guna Yala, Panamá Oeste.<br/>
                • <b>EPSG:32617 (UTM 17N):</b> Chiriquí (David), Bocas del Toro, Veraguas, Herrera, Los Santos.<br/>
                <i>Nota: EPSG:5368, 5370 y 5371 (Macario Solís) son geocéntricos y angulares (grados); para planos CAD métricos se recomienda UTM 18N o 17N.</i>
            </div>
            """, unsafe_allow_html=True)

    elif is_peru:
        with st.sidebar.expander("🗺️ ¿Qué zona de Perú debo elegir?", expanded=True):
            st.markdown("""
            <div style="font-size: 0.85rem; line-height: 1.45; color: #cbd5e1;">
                <div style="color: #38bdf8; font-weight: 700; margin-bottom: 4px;">🇵🇪 Zonas UTM métricas para Perú (WGS 84):</div>
                • <b>⭐ EPSG:32718 (UTM 18S):</b> Lima, Callao, Junín, Pasco, Huánuco, Ica, Huancavelica, Ayacucho, Áncash.<br/>
                • <b>EPSG:32717 (UTM 17S):</b> Piura, Lambayeque, Tumbes, La Libertad, Cajamarca.<br/>
                • <b>EPSG:32719 (UTM 19S):</b> Arequipa, Cusco, Puno, Moquegua, Tacna, Madre de Dios.
            </div>
            """, unsafe_allow_html=True)


# --------------------------------------------------------------------------------------
# 5. INTERFAZ GRÁFICA STREAMLIT
# --------------------------------------------------------------------------------------
def render_ui():
    """Construye y gestiona la interfaz interactiva de Streamlit."""

    st.markdown("""
    <style>
        /* Encabezado principal en Modo Oscuro */
        .main-header {
            background: linear-gradient(135deg, #091e3a 0%, #0f172a 50%, #1e293b 100%);
            border: 1px solid #334155;
            padding: 1.8rem 2rem;
            border-radius: 14px;
            color: #ffffff;
            margin-bottom: 1.5rem;
            box-shadow: 0 8px 24px rgba(0, 0, 0, 0.4);
        }
        .main-header h1 {
            color: #38bdf8 !important;
            margin: 0;
            font-size: 2.1rem;
            font-weight: 700;
            letter-spacing: -0.02em;
        }
        .main-header p {
            color: #cbd5e1 !important;
            margin: 0.5rem 0 0 0;
            font-size: 1.05rem;
        }

        /* Botón de descarga principal */
        .stDownloadButton button {
            background: linear-gradient(135deg, #10b981 0%, #059669 100%) !important;
            color: white !important;
            font-weight: bold !important;
            font-size: 1.05rem !important;
            padding: 0.75rem 2rem !important;
            border-radius: 10px !important;
            border: none !important;
            box-shadow: 0 4px 14px rgba(16, 185, 129, 0.35) !important;
            transition: all 0.2s ease !important;
        }
        .stDownloadButton button:hover {
            background: linear-gradient(135deg, #34d399 0%, #047857 100%) !important;
            transform: translateY(-2px);
            box-shadow: 0 6px 20px rgba(16, 185, 129, 0.45) !important;
        }

        /* Ajustes de contenedores y desplegables */
        div[data-testid="stExpander"] {
            border: 1px solid #334155 !important;
            background-color: #1e293b !important;
            border-radius: 10px !important;
        }
        div[data-testid="stExpander"] details summary {
            color: #f1f5f9 !important;
        }

        /* Métricas */
        div[data-testid="stMetricValue"] {
            color: #38bdf8 !important;
        }

        /* Leaflet Popups oscuros */
        .leaflet-popup-content-wrapper, .leaflet-popup-tip {
            background: #1e293b !important;
            color: #f8fafc !important;
            box-shadow: 0 10px 25px rgba(0,0,0,0.6) !important;
            border: 1px solid #334155 !important;
        }
        .leaflet-container {
            border-radius: 12px;
            border: 1px solid #334155;
        }

        /* Tarjetas de información y resumen estructurado */
        .summary-card {
            background-color: #1e293b;
            border: 1px solid #334155;
            border-radius: 12px;
            padding: 1.2rem 1.4rem;
            margin: 0.8rem 0;
            box-shadow: 0 4px 12px rgba(0, 0, 0, 0.25);
        }
        .cad-kbd {
            background: #0f172a;
            color: #38bdf8;
            border: 1px solid #38bdf8;
            border-radius: 5px;
            padding: 2px 7px;
            font-family: monospace;
            font-weight: 600;
            font-size: 0.9em;
        }

        /* Menú desplegable amplio y sin truncamiento para los sistemas EPSG */
        div[data-baseweb="popover"],
        div[data-baseweb="popover"] > div,
        div[data-baseweb="popover"] ul,
        div[data-baseweb="popover"] ul[role="listbox"] {
            min-width: 520px !important;
            max-width: 850px !important;
            width: max-content !important;
            box-shadow: 0 16px 45px rgba(0, 0, 0, 0.9), 0 0 24px rgba(56, 189, 248, 0.4) !important;
            border: 1.5px solid rgba(56, 189, 248, 0.55) !important;
            border-radius: 12px !important;
            background-color: #0b1329 !important;
            z-index: 9999999 !important;
        }
        div[data-baseweb="popover"] li[role="option"] {
            white-space: normal !important;
            word-break: break-word !important;
            overflow: visible !important;
            padding: 10px 14px !important;
            line-height: 1.4 !important;
            font-size: 13px !important;
            border-bottom: 1px solid rgba(255, 255, 255, 0.08) !important;
            cursor: pointer !important;
        }
        div[data-baseweb="popover"] li[role="option"] * {
            white-space: normal !important;
            word-break: break-word !important;
            overflow: visible !important;
            text-overflow: unset !important;
        }
        div[data-baseweb="popover"] li[role="option"]:hover {
            background-color: rgba(56, 189, 248, 0.22) !important;
            color: #38bdf8 !important;
        }

        /* Tooltip flotante idéntico a la captura 2 */
        #custom-floating-tooltip {
            position: fixed !important;
            z-index: 2147483647 !important;
            pointer-events: none !important;
            background-color: #e5e5e5 !important;
            color: #171717 !important;
            font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, "Helvetica Neue", Arial, sans-serif !important;
            font-size: 13.5px !important;
            font-weight: 500 !important;
            line-height: 1.35 !important;
            letter-spacing: -0.01em !important;
            padding: 8px 14px !important;
            border-radius: 10px !important;
            box-shadow: 0 8px 24px rgba(0, 0, 0, 0.45), 0 2px 6px rgba(0, 0, 0, 0.25) !important;
            border: 1px solid rgba(255, 255, 255, 0.25) !important;
            max-width: 440px !important;
            min-width: 140px !important;
            word-break: break-word !important;
            white-space: normal !important;
            opacity: 0;
            visibility: hidden;
            transform: scale(0.96);
            transition: opacity 0.12s cubic-bezier(0.16, 1, 0.3, 1), transform 0.12s cubic-bezier(0.16, 1, 0.3, 1), visibility 0.12s !important;
        }
        #custom-floating-tooltip.visible {
            opacity: 1 !important;
            visibility: visible !important;
            transform: scale(1) !important;
        }

        /* Lista desplegable virtual de Streamlit */
        div[data-testid="stSelectboxVirtualDropdown"] {
            border-radius: 10px !important;
            box-shadow: 0 16px 45px rgba(0, 0, 0, 0.8), 0 0 20px rgba(56, 189, 248, 0.25) !important;
            border: 1px solid rgba(56, 189, 248, 0.4) !important;
            background-color: #0b1329 !important;
        }
        div[data-testid="stSelectboxVirtualDropdown"] [role="option"]:hover,
        div[data-testid="stSelectboxVirtualDropdown"] [data-item-hl]:hover {
            background-color: rgba(56, 189, 248, 0.18) !important;
            color: #38bdf8 !important;
        }
    </style>
    """, unsafe_allow_html=True)

    # Inyección del Tooltip dinámico en el DOM principal (compatible con todas las versiones en Streamlit Cloud)
    _tooltip_script_html = """
    <script>
    (function() {
        const doc = (function() {
            try {
                if (window.parent && window.parent.document && window.parent.document.body) {
                    return window.parent.document;
                }
            } catch(e) {}
            return document;
        })();

        const win = (function() {
            try {
                if (window.parent && window.parent.window) {
                    return window.parent.window;
                }
            } catch(e) {}
            return window;
        })();

        function initTooltip() {
            if (!doc || !doc.body) return;

            let tooltip = doc.getElementById('custom-floating-tooltip');
            if (!tooltip) {
                tooltip = doc.createElement('div');
                tooltip.id = 'custom-floating-tooltip';
                doc.body.appendChild(tooltip);
            }

            if (win.__custom_floating_tooltip_installed) return;
            win.__custom_floating_tooltip_installed = true;

            let currentAnchor = null;

            function hideTooltip() {
                currentAnchor = null;
                if (tooltip) tooltip.classList.remove('visible');
            }

            function showTooltipFor(anchor, text) {
                if (!text || text.length < 3) return hideTooltip();
                if (currentAnchor === anchor && tooltip.classList.contains('visible')) return;

                currentAnchor = anchor;
                tooltip.textContent = text;
                tooltip.classList.add('visible');

                if (anchor && anchor.hasAttribute && anchor.hasAttribute('title')) {
                    anchor.removeAttribute('title');
                }

                const rect = anchor.getBoundingClientRect();
                const tipWidth = tooltip.offsetWidth || 300;
                const tipHeight = tooltip.offsetHeight || 44;

                // Posición horizontal: a la derecha del elemento (estilo captura 2)
                let left = rect.right + 12;
                if (left + tipWidth > win.innerWidth - 12) {
                    left = rect.left - tipWidth - 12;
                }
                left = Math.max(12, Math.min(left, win.innerWidth - tipWidth - 12));

                // Posición vertical: centrado verticalmente respecto al elemento
                let top = rect.top + (rect.height / 2) - (tipHeight / 2);
                top = Math.max(12, Math.min(top, win.innerHeight - tipHeight - 12));

                tooltip.style.left = Math.round(left) + 'px';
                tooltip.style.top = Math.round(top) + 'px';
            }

            function findTargetInfo(el) {
                if (!el || el === doc.body || el === doc.documentElement) return null;

                // 1. Opción dentro de lista desplegable abierta (virtual dropdown de Streamlit o BaseWeb)
                const dropdown = el.closest('[data-testid="stSelectboxVirtualDropdown"], [data-baseweb="popover"], ul[role="listbox"], [role="listbox"]');
                if (dropdown) {
                    const item = el.closest('[data-item-hl], [role="option"], li, [textvalue], [tabindex="0"], [tabindex="-1"]') || (el !== dropdown ? el : null);
                    if (item) {
                        let text = item.getAttribute('textvalue') ||
                                   item.getAttribute('textValue') ||
                                   item.getAttribute('aria-label') ||
                                   item.innerText ||
                                   item.textContent || '';
                        text = text.replace(/\\s+/g, ' ').trim();
                        if (text && text.length > 0 && text !== 'No results') {
                            return { anchor: item, text: text };
                        }
                    }
                }

                // 2. Selectbox cerrado (muestra la opción seleccionada)
                const selectbox = el.closest('[data-testid="stSelectbox"], [data-baseweb="select"]');
                if (selectbox) {
                    // Si está sobre la etiqueta o el icono de ayuda, ignorar
                    if (el.closest('label, [data-testid="stWidgetLabel"], [data-testid="stTooltipHoverTarget"]')) {
                        return null;
                    }
                    const input = selectbox.querySelector('input');
                    if (input && input.value && input.value.trim()) {
                        const anchor = input.closest('div[role="combobox"]') || input.parentElement || input;
                        return { anchor: anchor, text: input.value.replace(/\\s+/g, ' ').trim() };
                    }
                    const valDiv = selectbox.querySelector('[role="combobox"], [data-baseweb="select"] > div');
                    if (valDiv) {
                        const text = (valDiv.innerText || valDiv.textContent || '').replace(/\\s+/g, ' ').trim();
                        if (text && text.length > 5) {
                            return { anchor: valDiv, text: text };
                        }
                    }
                }

                return null;
            }

            doc.addEventListener('mouseover', function(e) {
                const info = findTargetInfo(e.target);
                if (info) {
                    showTooltipFor(info.anchor, info.text);
                } else {
                    hideTooltip();
                }
            }, true);

            doc.addEventListener('mouseout', function(e) {
                if (!e.relatedTarget || !e.relatedTarget.closest) {
                    hideTooltip();
                    return;
                }
                const inRel = e.relatedTarget.closest('[data-testid="stSelectboxVirtualDropdown"], [data-baseweb="popover"], [data-testid="stSelectbox"], [data-baseweb="select"]');
                if (!inRel) {
                    hideTooltip();
                }
            }, true);

            win.addEventListener('scroll', hideTooltip, true);
            doc.addEventListener('click', hideTooltip, true);
            doc.addEventListener('keydown', function(e) {
                if (e.key === 'Escape') hideTooltip();
            }, true);
        }

        if (doc.readyState === 'loading') {
            doc.addEventListener('DOMContentLoaded', initTooltip);
        } else {
            initTooltip();
        }
    })();
    </script>
    """
    try:
        st.html(_tooltip_script_html, unsafe_allow_javascript=True)
    except TypeError:
        components.html(_tooltip_script_html, height=0, width=0)

    # Sincronización segura de estados pendientes antes de instanciar widgets de Streamlit
    if "pending_map_center" in st.session_state:
        st.session_state["active_map_center"] = st.session_state.pop("pending_map_center")

    if "wms_applied_toast" in st.session_state:
        st.toast(st.session_state.pop("wms_applied_toast"), icon="🚀")

    if "pending_detected_zone" in st.session_state:
        zone_info = st.session_state.pop("pending_detected_zone")
        st.session_state["detected_zone_country"] = zone_info
        if "epsg_view_mode" in st.session_state:
            del st.session_state["epsg_view_mode"]

    if "pending_epsg_code" in st.session_state:
        new_code = st.session_state.pop("pending_epsg_code")
        try:
            val_code = int(new_code)
        except (ValueError, TypeError):
            val_code = str(new_code)
        st.session_state["active_epsg_code"] = val_code
        st.session_state["sidebar_epsg_input"] = str(val_code)
        if "sidebar_epsg_select_widget" in st.session_state:
            del st.session_state["sidebar_epsg_select_widget"]
        spain_codes = {25828, 25829, 25830, 25831, 25832, 23028, 23029, 23030, 23031, 4258, 4230, 32628}
        if isinstance(val_code, int) and val_code in spain_codes:
            st.session_state["dismiss_pnoa_notice"] = False

    if "pending_sidebar_service" in st.session_state:
        st.session_state["sidebar_service_select"] = str(st.session_state.pop("pending_sidebar_service"))
    if "pending_custom_wms_url" in st.session_state:
        st.session_state["custom_wms_url_val"] = str(st.session_state.pop("pending_custom_wms_url"))
    if "pending_custom_wms_layer" in st.session_state:
        st.session_state["custom_wms_layer_input"] = str(st.session_state.pop("pending_custom_wms_layer"))

    if "active_epsg_code" not in st.session_state:
        st.session_state["active_epsg_code"] = 25830
    if "sidebar_epsg_input" not in st.session_state:
        st.session_state["sidebar_epsg_input"] = str(st.session_state["active_epsg_code"])
    if "sidebar_epsg_num_search" not in st.session_state:
        st.session_state["sidebar_epsg_num_search"] = ""
    if "epsg_manually_selected" not in st.session_state:
        st.session_state["epsg_manually_selected"] = False

    # Callbacks de sincronización bidireccional segura para los widgets de coordenadas
    def _on_sidebar_epsg_num_search_change():
        raw_search = st.session_state.get("sidebar_epsg_num_search", "").strip()
        raw_val = raw_search.upper().replace("EPSG:", "").strip()
        if raw_val.isdigit():
            num_code = int(raw_val)
            try:
                _ = CRS.from_epsg(num_code)
                st.session_state["active_epsg_code"] = num_code
                st.session_state["sidebar_epsg_input"] = str(num_code)
                st.session_state["epsg_manually_selected"] = True
                spain_codes = {25828, 25829, 25830, 25831, 25832, 23028, 23029, 23030, 23031, 4258, 4230, 32628}
                if num_code in spain_codes:
                    st.session_state["dismiss_pnoa_notice"] = False
                if "sidebar_epsg_select_widget" in st.session_state:
                    del st.session_state["sidebar_epsg_select_widget"]
                st.session_state["sidebar_epsg_search_error"] = None
                st.session_state["gps_auto_locate_active"] = False
                st.session_state["active_map_center"] = get_crs_default_center(f"EPSG:{num_code}")
                if not st.session_state.get("persisted_drawings"):
                    st.session_state["draw_version"] = st.session_state.get("draw_version", 0) + 1
            except Exception:
                st.session_state["sidebar_epsg_search_error"] = f"⚠️ El código EPSG:{num_code} no existe en la base de datos oficial."
        elif raw_val:
            st.session_state["sidebar_epsg_search_error"] = None
            if "sidebar_epsg_select_widget" in st.session_state:
                del st.session_state["sidebar_epsg_select_widget"]
            matched_opts, matched_idx = get_epsg_dropdown_options(
                filter_mode=st.session_state.get("epsg_view_mode") or "🌐 Todos (7.200+)",
                active_code=st.session_state.get("active_epsg_code", 25830),
                custom_list=load_custom_epsgs(),
                detected_country=st.session_state.get("detected_zone_country"),
                search_query=raw_search,
            )
            if matched_opts and not str(matched_opts[0]).startswith("⚠️"):
                chosen_code = extract_epsg_code(matched_opts[matched_idx])
                if chosen_code is not None:
                    prev_code = st.session_state.get("active_epsg_code", 25830)
                    st.session_state["active_epsg_code"] = chosen_code
                    st.session_state["sidebar_epsg_input"] = str(chosen_code)
                    st.session_state["epsg_manually_selected"] = True
                    spain_codes = {25828, 25829, 25830, 25831, 25832, 23028, 23029, 23030, 23031, 4258, 4230, 32628}
                    if isinstance(chosen_code, int) and chosen_code in spain_codes:
                        st.session_state["dismiss_pnoa_notice"] = False
                    if str(chosen_code) != str(prev_code):
                        crs_arg = f"EPSG:{chosen_code}" if str(chosen_code).isdigit() else str(chosen_code)
                        st.session_state["gps_auto_locate_active"] = False
                        st.session_state["active_map_center"] = get_crs_default_center(crs_arg)
                        if not st.session_state.get("persisted_drawings"):
                            st.session_state["draw_version"] = st.session_state.get("draw_version", 0) + 1
        else:
            st.session_state["sidebar_epsg_search_error"] = None
            if "sidebar_epsg_select_widget" in st.session_state:
                del st.session_state["sidebar_epsg_select_widget"]

    def _on_sidebar_epsg_select_change():
        selected_item = st.session_state.get("sidebar_epsg_select_widget")
        if selected_item and not str(selected_item).startswith("⚠️"):
            parsed_code = extract_epsg_code(selected_item)
            if parsed_code is not None:
                st.session_state["active_epsg_code"] = parsed_code
                st.session_state["sidebar_epsg_input"] = str(parsed_code)
                st.session_state["epsg_manually_selected"] = True
                st.session_state["sidebar_epsg_search_error"] = None
                spain_codes = {25828, 25829, 25830, 25831, 25832, 23028, 23029, 23030, 23031, 4258, 4230, 32628}
                if isinstance(parsed_code, int) and parsed_code in spain_codes:
                    st.session_state["dismiss_pnoa_notice"] = False
                crs_arg = f"EPSG:{parsed_code}" if str(parsed_code).isdigit() else str(parsed_code)
                st.session_state["gps_auto_locate_active"] = False
                st.session_state["active_map_center"] = get_crs_default_center(crs_arg)
                if not st.session_state.get("persisted_drawings"):
                    st.session_state["draw_version"] = st.session_state.get("draw_version", 0) + 1

    def _on_epsg_view_mode_change():
        if "sidebar_epsg_select_widget" in st.session_state:
            del st.session_state["sidebar_epsg_select_widget"]

    def _on_clear_epsg_search():
        st.session_state["sidebar_epsg_num_search"] = ""
        st.session_state["sidebar_epsg_search_error"] = None
        if "sidebar_epsg_select_widget" in st.session_state:
            del st.session_state["sidebar_epsg_select_widget"]

    # ----------------------------------------------------------------------------------
    # BARRA LATERAL (SIDEBAR): CONFIGURACIÓN GLOBAL
    # ----------------------------------------------------------------------------------
    st.sidebar.header("⚙️ Configuración Global")

    # 1. Sistema de Referencia de Coordenadas (CRS / Proyección)
    st.sidebar.subheader("1. Proyección Cartográfica (CRS)")
    
    # Cargar sistemas EPSG instalados por el usuario
    custom_epsgs = load_custom_epsgs()

    # Cargar zona geográfica detectada en el proyecto
    detected_zone = st.session_state.get("detected_zone_country")

    # Armar opciones del selector de píldoras dinámicamente
    if detected_zone:
        pill_detected_lbl = f"🎯 {detected_zone['flag']} {detected_zone['name']} (Zona detectada)"
        pill_options = [pill_detected_lbl, "🌐 Todos (7.200+)", "⭐ Populares", "🛠️ Instalados"]
        default_pill = pill_detected_lbl
    else:
        pill_options = ["🌐 Todos (7.200+)", "⭐ Populares", "🇪🇸 España", "🌎 Latam", "🛠️ Instalados"]
        default_pill = "🌐 Todos (7.200+)"

    if "epsg_view_mode" in st.session_state and st.session_state["epsg_view_mode"] not in pill_options:
        st.session_state["epsg_view_mode"] = default_pill

    epsg_filter_view = st.sidebar.pills(
        "Filtro de visualización:",
        options=pill_options,
        default=default_pill,
        key="epsg_view_mode",
        help="Elige qué conjunto de sistemas EPSG desplegar. Se acota automáticamente al país detectado en tu plano o archivo.",
        on_change=_on_epsg_view_mode_change
    )
    if not epsg_filter_view:
        epsg_filter_view = default_pill

    curr_active_code = st.session_state.get("active_epsg_code", 25830)

    # Buscador directo por código EPSG o nombre de país
    epsg_search_num = st.sidebar.text_input(
        "🔍 Buscar por código EPSG o país (ej: España, 25830):",
        key="sidebar_epsg_num_search",
        placeholder="Ej: España, Colombia, México, Bélgica, 25830...",
        help="Escribe el nombre de un país (ej: España, Colombia, México, Bélgica, Francia) o un código numérico EPSG (ej: 25830, 4484) para filtrar la lista desplegable.",
        on_change=_on_sidebar_epsg_num_search_change
    )

    active_search_query = st.session_state.get("sidebar_epsg_num_search", "").strip()

    if st.session_state.get("sidebar_epsg_search_error"):
        st.sidebar.warning(st.session_state["sidebar_epsg_search_error"])

    curr_active_code = st.session_state.get("active_epsg_code", 25830)
    epsg_options, default_epsg_idx = get_epsg_dropdown_options(
        filter_mode=epsg_filter_view,
        active_code=curr_active_code,
        custom_list=custom_epsgs,
        detected_country=detected_zone,
        search_query=active_search_query
    )

    if active_search_query:
        col_badge, col_btn = st.sidebar.columns([3, 2])
        with col_badge:
            st.markdown(
                f"<div style='color: #38bdf8; font-size: 11.5px; padding-top: 5px; font-weight: 600;'>"
                f"🔎 Filtro: <code>{active_search_query}</code> ({len(epsg_options)})</div>",
                unsafe_allow_html=True
            )
        with col_btn:
            st.button(
                "✖ Ver todos",
                key="btn_clear_epsg_filter",
                help="Quitar filtro y ver lista completa",
                on_click=_on_clear_epsg_search
            )

    if detected_zone and epsg_filter_view.startswith("🎯"):
        st.sidebar.markdown(f"""
        <div style="background: rgba(14, 165, 233, 0.12); border: 1px solid #0284c7; border-radius: 8px; padding: 7px 11px; margin-top: 4px; margin-bottom: 8px;">
            <div style="color: #38bdf8; font-weight: 700; font-size: 12px;">🎯 Zona detectada: {detected_zone['flag']} {detected_zone['name']}</div>
            <div style="color: #94a3b8; font-size: 11px; margin-top: 2px;">Mostrando en el desplegable únicamente los <b>{len(epsg_options)} sistemas oficiales</b> de {detected_zone['name']}.</div>
        </div>
        """, unsafe_allow_html=True)

    # Sincronización limpia del índice seleccionado para evitar advertencias de Streamlit
    curr_epsg_widget_val = st.session_state.get("sidebar_epsg_select_widget")
    if curr_epsg_widget_val and curr_epsg_widget_val in epsg_options:
        sel_idx = epsg_options.index(curr_epsg_widget_val)
    else:
        sel_idx = default_epsg_idx
        if "sidebar_epsg_select_widget" in st.session_state:
            del st.session_state["sidebar_epsg_select_widget"]

    # Lista desplegable completa de Sistemas de Coordenadas
    selected_epsg_item = st.sidebar.selectbox(
        "📋 O selecciona de la lista desplegable:",
        options=epsg_options,
        index=sel_idx,
        key="sidebar_epsg_select_widget",
        help="Pasa el mouse por encima de cualquier opción para ver su nombre completo y ámbito territorial.",
        on_change=_on_sidebar_epsg_select_change
    )

    if selected_epsg_item and not str(selected_epsg_item).startswith("⚠️"):
        _sync_code = extract_epsg_code(selected_epsg_item)
        if _sync_code is not None and str(_sync_code) != str(st.session_state.get("active_epsg_code")):
            st.session_state["active_epsg_code"] = _sync_code
            st.session_state["sidebar_epsg_input"] = str(_sync_code)

    epsg_code = st.session_state.get("active_epsg_code", 25830)
    crs_str = f"EPSG:{epsg_code}" if str(epsg_code).isdigit() else str(epsg_code)

    # Tarjeta de estado de proyección activa
    try:
        pyproj_crs = CRS.from_user_input(crs_str)
        crs_name = pyproj_crs.name
        area_name = pyproj_crs.area_of_use.name if pyproj_crs.area_of_use else "Global / No especificado"
        proj_type = "Proyectada (Plano métrico)" if pyproj_crs.is_projected else ("Geográfica (Lat/Lon)" if pyproj_crs.is_geographic else "Sistema Compuesto")
        st.sidebar.markdown(f"""
        <div style="background: rgba(16, 185, 129, 0.12); border: 1px solid #059669; border-radius: 8px; padding: 8px 12px; margin-top: 5px; margin-bottom: 10px;">
            <div style="font-weight: 700; color: #10b981; font-size: 13px;">✅ {crs_str} Activo</div>
            <div style="color: #f1f5f9; font-size: 12px; font-weight: 600;" title="{crs_name}">{crs_name}</div>
            <div style="color: #94a3b8; font-size: 11px; margin-top: 2px;" title="{area_name}">📍 Ámbito: {area_name}</div>
            <div style="color: #64748b; font-size: 10px; margin-top: 2px;">📐 Tipo: {proj_type}</div>
        </div>
        """, unsafe_allow_html=True)

        if pyproj_crs.is_geographic:
            st.sidebar.warning(
                "⚠️ **Sistema Angular (Grados Lat/Lon):** "
                f"`{crs_str}` mide en grados angulares, no en metros. "
                "AutoCAD y Civil 3D requieren proyecciones métricas proyectadas (ej. UTM ETRS89 en España, MGA en Australia, UTM WGS 84) "
                "para que las cotas y mediciones en CAD correspondan 1:1 en metros y evitar imágenes diminutas de 1×1 píxel."
            )
    except Exception as crs_err:
        st.sidebar.error(f"⚠️ {crs_str} no reconocido: {crs_err}")

    # Guía interactiva de recomendación de zonas oficiales para orientar al usuario
    render_crs_zone_helper(epsg_code, active_search_query)

    # Herramienta para Instalar / Agregar un nuevo código EPSG o sistema personalizado
    with st.sidebar.expander("➕ Instalar / Agregar Nuevo EPSG", expanded=False):
        st.markdown(
            "<span style='font-size: 0.85rem; color: #cbd5e1;'>"
            "Agrega cualquier código EPSG oficial o proyección personalizada para tenerla disponible permanentemente en tu desplegable:"
            "</span>",
            unsafe_allow_html=True
        )
        new_code_in = st.text_input(
            "Código EPSG o identificador:",
            placeholder="Ej: 32619, 4686, ESRI:102100...",
            key="install_epsg_code_in"
        )
        new_alias_in = st.text_input(
            "Nombre o referencia de proyecto (opcional):",
            placeholder="Ej: Proyecto Mina Centinela...",
            key="install_epsg_alias_in"
        )
        adv_mode = st.checkbox("⚙️ Definición avanzada (WKT o PROJ.4)", key="install_epsg_adv_chk")
        adv_wkt_in = ""
        if adv_mode:
            adv_wkt_in = st.text_area(
                "Definición WKT o PROJ:",
                placeholder="PROJCS[...] o +proj=...",
                key="install_epsg_wkt_in"
            )

        if st.button("💾 Instalar y Activar EPSG", type="primary", width="stretch", key="btn_install_epsg_action"):
            target_val = adv_wkt_in if (adv_mode and adv_wkt_in.strip()) else new_code_in
            if not target_val.strip():
                st.warning("⚠️ Ingresa un código numérico EPSG o definición.")
            else:
                ok, msg, entry = save_custom_epsg_entry(new_code_in, alias=new_alias_in, definition=adv_wkt_in)
                if ok:
                    st.session_state["pending_epsg_code"] = entry["code"]
                    st.session_state["epsg_manually_selected"] = True
                    st.success(f"✅ ¡{msg}!")
                    st.rerun()
                else:
                    st.error(f"❌ {msg}")

        if custom_epsgs:
            st.markdown("---")
            st.markdown("<b style='font-size: 0.85rem;'>📋 Mis sistemas EPSG instalados:</b>", unsafe_allow_html=True)
            for c_item in custom_epsgs:
                col_c1, col_c2 = st.columns([3.8, 1.2])
                col_c1.markdown(f"<span style='font-size: 0.8rem;'>⭐ <b>EPSG:{c_item['code']}</b><br><span style='color: #94a3b8;'>{c_item.get('alias', c_item.get('name'))[:30]}</span></span>", unsafe_allow_html=True)
                if col_c2.button("🗑️", key=f"btn_del_epsg_{c_item['code']}", help=f"Desinstalar EPSG:{c_item['code']}"):
                    delete_custom_epsg_entry(c_item['code'])
                    if str(st.session_state.get("active_epsg_code")) == str(c_item['code']):
                        st.session_state["pending_epsg_code"] = 25830
                    st.rerun()

    # 2. Buffer porcentual de encuadre
    st.sidebar.subheader("2. Margen de Encuadre (Buffer)")
    buffer_slider = st.sidebar.slider(
        "Buffer porcentual (%):",
        min_value=0,
        max_value=15,
        value=4,
        step=1,
        help="Margen perimetral adicional (%) alrededor del polígono para no cortar bordes de obra o parcela."
    )
    buffer_pct = buffer_slider / 100.0

    # 3. Estrategia para áreas extensas (> 4000 px)
    st.sidebar.subheader("3. Estrategia para Áreas Extensas")
    large_area_mode = st.sidebar.radio(
        "Si la imagen excede el límite del IGN (4000 px):",
        options=[
            "Dividir en mosaico / teselas (Máxima resolución - Recomendado)",
            "Unir en una sola imagen (Mosaico cosido a máxima resolución)",
            "Ajustar a 4000 px (Imagen única reducida / menor calidad)"
        ],
        index=0,
        help=(
            "El servidor del IGN rechaza peticiones mayores a 4096 px.\n\n"
            "- 'Dividir en mosaico': Descarga teselas contiguas respetando la resolución exacta solicitada (0.50 m/px). Recomendado para AutoCAD Map 3D / Civil 3D ya que no satura la memoria.\n"
            "- 'Unir en una sola imagen': Descarga por teselas y las cose automáticamente en un único archivo .tif continuo preservando la resolución solicitada (0.50 m/px).\n"
            "- 'Ajustar a 4000 px': Escala a la baja la resolución (aumenta el tamaño de celda, ej: 2.70 m/px) para forzar un único archivo de tamaño reducido."
        )
    )

    # 4. Servicio Cartográfico y Satelital (WMS IGN / Google Satélite / Esri)
    st.sidebar.subheader("4. Servicio Cartográfico / Satelital")
    if st.sidebar.button("🤖 Abrir Asistente WMS", key="btn_sidebar_open_wms", use_container_width=True, help="Abrir Asistente WMS Mundial"):
        show_wms_assistant_dialog(
            active_epsg=st.session_state.get("active_epsg_code", 25830),
            current_service_name=st.session_state.get("sidebar_service_select", "Ortofoto PNOA"),
            uploaded_filename=st.session_state.get("last_uploaded_filename", None),
            detected_zone=st.session_state.get("detected_zone_country", None)
        )
    service_keys = list(SERVICES_CATALOG.keys())
    service_labels = [SERVICES_CATALOG[k]["name"] for k in service_keys]

    pnoa_idx = service_keys.index("pnoa") if "pnoa" in service_keys else 0
    google_sat_idx = service_keys.index("google_sat") if "google_sat" in service_keys else 8

    if "selected_service_idx" not in st.session_state:
        st.session_state["selected_service_idx"] = pnoa_idx

    default_serv_idx = st.session_state.get("selected_service_idx", pnoa_idx)
    if default_serv_idx >= len(service_labels):
        default_serv_idx = pnoa_idx

    def _on_service_select_change():
        chosen_lbl = st.session_state.get("sidebar_service_select")
        if chosen_lbl in service_labels:
            st.session_state["selected_service_idx"] = service_labels.index(chosen_lbl)
            chosen_key = service_keys[service_labels.index(chosen_lbl)]
            has_user_geom = bool(st.session_state.get("persisted_drawings") or st.session_state.get("last_uploaded_filename"))
            if chosen_key == "ideca_historico":
                curr_c = st.session_state.get("active_epsg_code", 25830)
                if str(curr_c) not in {"9377", "3116"} and not st.session_state.get("epsg_manually_selected") and not has_user_geom:
                    st.session_state["active_map_center"] = (4.6500, -74.0800, 12)
                    st.session_state["active_epsg_code"] = 9377
                    st.session_state["sidebar_epsg_input"] = "9377"
                    st.session_state.pop("sidebar_epsg_select_widget", None)
                    st.session_state["draw_version"] = st.session_state.get("draw_version", 0) + 1
            elif any(k in chosen_lbl.lower() for k in ["pnoa", "ign", "mdt"]):
                spain_all_codes = {25828, 25829, 25830, 25831, 25832, 23028, 23029, 23030, 23031, 4258, 4230, 32628, 4083}
                curr_c = st.session_state.get("active_epsg_code", 25830)
                is_already_spain = str(curr_c).isdigit() and int(curr_c) in spain_all_codes
                if not is_already_spain and not st.session_state.get("epsg_manually_selected") and not has_user_geom:
                    st.session_state["active_map_center"] = (40.4168, -3.7038, 6)
                    st.session_state["active_epsg_code"] = 25830
                    st.session_state["sidebar_epsg_input"] = "25830"
                    st.session_state.pop("sidebar_epsg_select_widget", None)
                    st.session_state["draw_version"] = st.session_state.get("draw_version", 0) + 1

    if "sidebar_service_select" not in st.session_state or st.session_state["sidebar_service_select"] not in service_labels:
        st.session_state["sidebar_service_select"] = service_labels[default_serv_idx]

    selected_service_label = st.sidebar.selectbox(
        "Capa o servicio a descargar:",
        options=service_labels,
        key="sidebar_service_select",
        on_change=_on_service_select_change,
        help=(
            "Selecciona la fuente de imagen para tu plano CAD:\n"
            "- Ortofoto Aérea PNOA (IGN España - Vuelo oficial de máxima resolución)\n"
            "- Google Satélite (Fotografía satelital mundial de alta resolución)\n"
            "- Google Híbrido (Satélite con carreteras, autopistas y nombres)\n"
            "- Esri World Imagery (Imágenes satelitales globales de alta resolución)\n"
            "- Mapa Ráster IGN (Cartografía MTN25/MTN50 oficial con curvas de nivel)\n"
            "- Modelo Digital del Terreno (Sombreado continuo de relieve LiDAR/MDT)\n"
            "- Personalizado (Cualquier servidor WMS 1.3.0)"
        )
    )

    selected_service_key = service_keys[service_labels.index(selected_service_label)]
    st.session_state["selected_service_idx"] = service_labels.index(selected_service_label)
    service_info = dict(SERVICES_CATALOG[selected_service_key])
    hist_epoch_suffix = ""
    hist_timeline_label = ""
    custom_xyz_url = ""
    custom_xyz_name = ""
    custom_xyz_max_native_zoom = 19

    if selected_service_key == "custom":
        st.sidebar.markdown("""
        <div style="background: rgba(56, 189, 248, 0.1); border-left: 3px solid #38bdf8; padding: 6px 10px; border-radius: 4px; margin-bottom: 8px; font-size: 12px; color: #cbd5e1;">
            💡 <b>Conexión WMS Universal:</b> Puedes conectar cualquier servidor de cartografía u ortofotos oficial del mundo (Australia, Europa, América, etc.).
        </div>
        """, unsafe_allow_html=True)
        wms_url = st.sidebar.text_input(
            "URL base del servicio WMS:",
            value=st.session_state.get("custom_wms_url_val", ""),
            placeholder="https://servidor-geoportal.com/.../WMSServer",
            help="URL base del servicio OGC WMS (sin parámetros después del signo ?)"
        ).split("?")[0].strip()
        st.session_state["custom_wms_url_val"] = wms_url

        # Detección y exploración inteligente de capas publicadas por el servidor
        detected_layers = fetch_wms_service_layers(wms_url) if (wms_url and wms_url.startswith("http")) else []

        # Si el usuario cambió la URL del WMS, sincronizar automáticamente a la primera capa
        last_url = st.session_state.get("last_custom_wms_url", "")
        if wms_url and wms_url != last_url:
            st.session_state["last_custom_wms_url"] = wms_url
            if detected_layers:
                st.session_state["custom_wms_layer_input"] = detected_layers[0][0]
            # Autocentrador para URL personalizada
            loc_info = wms_bot.resolve_wms_geographic_info(
                url=wms_url,
                layer=st.session_state.get("custom_wms_layer_input", "")
            )
            if loc_info.get("center"):
                st.session_state["active_map_center"] = loc_info["center"]
                st.session_state["draw_version"] = st.session_state.get("draw_version", 0) + 1
            if loc_info.get("epsg"):
                st.session_state["pending_epsg_code"] = loc_info["epsg"]
            if loc_info.get("country"):
                st.session_state["pending_detected_zone"] = loc_info["country"]
            if loc_info.get("label"):
                st.toast(f"🎯 Visor centrado automáticamente en {loc_info['label']}", icon="🚀")

            # Aprendizaje colaborativo: indexar WMS automáticamente en la base comunitaria si es válido
            if detected_layers:
                try:
                    first_layer = detected_layers[0][0]
                    learned, learn_msg, _ = wms_bot.learn_and_save_wms_service(
                        url=wms_url,
                        layer=first_layer,
                        region=loc_info.get("country", "")
                    )
                    if learned:
                        st.toast(f"⭐ WMS indexado en la comunidad: {learn_msg}", icon="🧠")
                except Exception:
                    pass

        if detected_layers:
            layer_labels = [f"{n} ({t})" if n != t and t else n for n, t in detected_layers]
            layer_names = [n for n, t in detected_layers]

            def _on_detected_layer_change():
                sel = st.session_state.get("custom_detected_layer_select")
                if sel and sel != "(Escribir o editar abajo)":
                    idx = layer_labels.index(sel)
                    st.session_state["custom_wms_layer_input"] = layer_names[idx]
                    st.session_state["pending_custom_wms_layer"] = layer_names[idx]

            st.sidebar.selectbox(
                "📋 Capas disponibles detectadas en este servidor:",
                options=["(Escribir o editar abajo)"] + layer_labels,
                key="custom_detected_layer_select",
                on_change=_on_detected_layer_change,
                help="Selecciona una capa detectada en el servidor WMS para rellenar automáticamente el campo."
            )

        if "custom_wms_layer_input" not in st.session_state:
            st.session_state["custom_wms_layer_input"] = detected_layers[0][0] if detected_layers else "0"

        wms_layer = st.sidebar.text_input(
            "Nombre técnico de la capa (Layer):",
            key="custom_wms_layer_input",
            placeholder="0, 1 o 0,1,2,3",
            help="Identificador exacto de la capa en el servidor WMS (ej: 0, 1, 0,1,2,3, ortho2020funcion, etc.)"
        ).strip()
        st.session_state["custom_wms_layer_val"] = wms_layer

        wms_tag = st.sidebar.text_input(
            "Etiqueta para archivos (Tag):",
            value="wms_custom",
            help="Prefijo corto que se incluirá en los nombres de archivo .tif y .tfw"
        ).strip()
    elif selected_service_key == "esri_wayback":
        # Determinar coordenada de referencia del proyecto o del visor para filtrar cambios reales
        _wb_bbox = st.session_state.get("wms_project_bbox_ll")
        if _wb_bbox and len(_wb_bbox) == 4:
            _ref_lon = (_wb_bbox[0] + _wb_bbox[2]) / 2.0
            _ref_lat = (_wb_bbox[1] + _wb_bbox[3]) / 2.0
        elif st.session_state.get("active_map_center"):
            _ref_lat, _ref_lon, _ = st.session_state["active_map_center"]
        else:
            _ref_lat, _ref_lon, _ = get_crs_default_center(crs_str)

        wb_local_only = st.sidebar.checkbox(
            "🎯 Solo mostrar fechas con foto nueva en esta zona",
            value=True,
            key="wayback_local_only_chk",
            help="Analiza el archivo de Esri Wayback sobre tu ubicación y filtra únicamente los cortes donde realmente cambió la fotografía aérea."
        )
        wb_releases = (
            get_wayback_local_changes(round(_ref_lat, 3), round(_ref_lon, 3))
            if wb_local_only
            else get_wayback_releases()
        )
        wb_dates = [r["date"] for r in wb_releases]

        if "pending_hist_date" in st.session_state:
            _p_dt = st.session_state.pop("pending_hist_date")
            if _p_dt in wb_dates:
                st.session_state["wayback_date_select"] = _p_dt

        if st.session_state.get("wayback_date_select") not in wb_dates and wb_dates:
            st.session_state["wayback_date_select"] = wb_dates[0]

        sel_wb_date = st.sidebar.selectbox(
            f"📅 Fecha de captura histórica ({len(wb_dates)} disponibles):",
            options=wb_dates,
            key="wayback_date_select",
            help="Elige cualquier corte histórico (2014 a hoy) para previsualizarlo en el mapa y descargarlo georreferenciado en .tif + .tfw."
        )
        sel_wb_idx = wb_dates.index(sel_wb_date) if sel_wb_date in wb_dates else 0
        sel_wb = wb_releases[sel_wb_idx]

        c_wb_prev, c_wb_next = st.sidebar.columns(2)
        with c_wb_prev:
            if st.button("⏪ Más antigua", key="btn_wb_older_sb", width="stretch", disabled=(sel_wb_idx >= len(wb_dates) - 1)):
                st.session_state["pending_hist_date"] = wb_dates[min(len(wb_dates) - 1, sel_wb_idx + 1)]
                st.rerun()
        with c_wb_next:
            if st.button("Más reciente ⏩", key="btn_wb_newer_sb", width="stretch", disabled=(sel_wb_idx <= 0)):
                st.session_state["pending_hist_date"] = wb_dates[max(0, sel_wb_idx - 1)]
                st.rerun()

        custom_xyz_max_native_zoom = get_wayback_max_native_zoom(sel_wb["r_num"], round(_ref_lat, 3), round(_ref_lon, 3))
        _wb_nat_res = xyz_native_resolution(_ref_lat, custom_xyz_max_native_zoom)

        st.sidebar.markdown(
            f"<div style='background: rgba(245, 158, 11, 0.12); border: 1px solid #d97706; border-radius: 8px; padding: 7px 10px; font-size: 11.5px; color: #fde68a; margin-bottom: 6px;'>"
            f"🕰️ <b>Corte activo: {sel_wb['date']}</b><br/>"
            f"<span style='color: #cbd5e1;'>Detalle nativo máx. en zona: <b>Zoom {custom_xyz_max_native_zoom}</b> (≈{_wb_nat_res:.2f} m/px)</span>"
            f"</div>",
            unsafe_allow_html=True,
        )

        custom_xyz_url = sel_wb["url"]
        custom_xyz_name = f"🕰️ Satélite Histórico ({sel_wb['date']})"
        hist_epoch_suffix = sel_wb["date"].replace("-", "_")
        hist_timeline_label = f"Satélite Histórico Mundial — {sel_wb['date']} ({sel_wb_idx + 1}/{len(wb_dates)} épocas)"
        service_info["url"] = custom_xyz_url
        service_info["badge"] = f"Satélite {sel_wb['date']}"
        service_info["tag"] = f"sat_{hist_epoch_suffix}"
        service_info["allow_zoom_stepdown"] = True
        wms_url = custom_xyz_url
        wms_layer = ""
        wms_tag = service_info["tag"]

    elif selected_service_key == "pnoa_historico":
        pnoa_labels = [lbl for _, lbl, _ in PNOA_HISTORICO_FLIGHTS]
        if "pending_pnoa_hist_lbl" in st.session_state:
            _p_pl = st.session_state.pop("pending_pnoa_hist_lbl")
            if _p_pl in pnoa_labels:
                st.session_state["pnoa_hist_flight_select"] = _p_pl

        if st.session_state.get("pnoa_hist_flight_select") not in pnoa_labels:
            st.session_state["pnoa_hist_flight_select"] = pnoa_labels[0]

        sel_pnoa_lbl = st.sidebar.selectbox(
            "📅 Campaña o vuelo histórico (IGN España):",
            options=pnoa_labels,
            key="pnoa_hist_flight_select",
            help="Selecciona el año de campaña anual PNOA (2004–2025) o vuelos históricos nacionales (SIGPAC, Interministerial, Americano 1956–57)."
        )
        sel_pnoa_idx = pnoa_labels.index(sel_pnoa_lbl)
        sel_pnoa_layer, _, sel_pnoa_tag = PNOA_HISTORICO_FLIGHTS[sel_pnoa_idx]

        c_ph_prev, c_ph_next = st.sidebar.columns(2)
        with c_ph_prev:
            if st.button("⏪ Más antiguo", key="btn_ph_older_sb", width="stretch", disabled=(sel_pnoa_idx >= len(pnoa_labels) - 1)):
                st.session_state["pending_pnoa_hist_lbl"] = pnoa_labels[min(len(pnoa_labels) - 1, sel_pnoa_idx + 1)]
                st.rerun()
        with c_ph_next:
            if st.button("Más reciente ⏩", key="btn_ph_newer_sb", width="stretch", disabled=(sel_pnoa_idx <= 0)):
                st.session_state["pending_pnoa_hist_lbl"] = pnoa_labels[max(0, sel_pnoa_idx - 1)]
                st.rerun()

        st.sidebar.caption(f"ℹ️ **Capa WMS activa:** `{sel_pnoa_layer}` (IGN España)")
        wms_url = service_info["url"]
        wms_layer = sel_pnoa_layer
        wms_tag = sel_pnoa_tag
        hist_epoch_suffix = sel_pnoa_tag
        hist_timeline_label = f"IGN Histórico — {sel_pnoa_lbl}"
        service_info["layer"] = wms_layer
        service_info["tag"] = wms_tag
        service_info["badge"] = f"IGN {sel_pnoa_lbl.split('—')[0].strip()}"
        service_info["folium_name"] = f"🕰️ {sel_pnoa_lbl}"

    elif selected_service_key == "ideca_historico":
        ideca_labels = [f["label"] for f in IDECA_HISTORICO_FLIGHTS]
        if "pending_ideca_hist_lbl" in st.session_state:
            _p_il = st.session_state.pop("pending_ideca_hist_lbl")
            if _p_il in ideca_labels:
                st.session_state["ideca_hist_flight_select"] = _p_il

        if st.session_state.get("ideca_hist_flight_select") not in ideca_labels:
            st.session_state["ideca_hist_flight_select"] = ideca_labels[0]

        sel_ideca_lbl = st.sidebar.selectbox(
            "📅 Año de vuelo oficial Bogotá (IDECA):",
            options=ideca_labels,
            key="ideca_hist_flight_select",
            help="Serie histórica aerofotogramétrica oficial de Bogotá D.C. (1998 a 2025) publicada por IDECA / Catastro Distrital."
        )
        sel_ideca_idx = ideca_labels.index(sel_ideca_lbl)
        sel_ideca = IDECA_HISTORICO_FLIGHTS[sel_ideca_idx]

        c_id_prev, c_id_next = st.sidebar.columns(2)
        with c_id_prev:
            if st.button("⏪ Más antiguo", key="btn_id_older_sb", width="stretch", disabled=(sel_ideca_idx >= len(ideca_labels) - 1)):
                st.session_state["pending_ideca_hist_lbl"] = ideca_labels[min(len(ideca_labels) - 1, sel_ideca_idx + 1)]
                st.rerun()
        with c_id_next:
            if st.button("Más reciente ⏩", key="btn_id_newer_sb", width="stretch", disabled=(sel_ideca_idx <= 0)):
                st.session_state["pending_ideca_hist_lbl"] = ideca_labels[max(0, sel_ideca_idx - 1)]
                st.rerun()

        st.sidebar.caption(f"ℹ️ **Servidor IDECA:** `{sel_ideca['layer']}`")
        wms_url = sel_ideca["url"]
        wms_layer = sel_ideca["layer"]
        wms_tag = sel_ideca["tag"]
        hist_epoch_suffix = sel_ideca["tag"]
        hist_timeline_label = f"Bogotá IDECA — {sel_ideca_lbl}"
        service_info["url"] = wms_url
        service_info["layer"] = wms_layer
        service_info["tag"] = wms_tag
        service_info["badge"] = f"Bogotá {sel_ideca_lbl.split('—')[0].strip()}"
        service_info["folium_name"] = f"🕰️ {sel_ideca_lbl}"
    else:
        st.sidebar.caption(f"ℹ️ **{service_info['badge']}:** {service_info['description']}")
        with st.sidebar.expander("⚙️ Ver detalles técnicos del servicio", expanded=False):
            if service_info.get("type") == "xyz":
                info_tech = f"Tipo: Servidor de teselas XYZ (Web Mercator EPSG:3857)\nURL Plantilla: {service_info['url']}"
            else:
                info_tech = f"Tipo: OGC WMS 1.3.0\nURL: {service_info['url']}\nCapa: {service_info['layer']}"
                if selected_service_key == "mapa_raster":
                    info_tech += "\nEndpoint WMTS: https://www.ign.es/wmts/mapa-raster"
            st.code(info_tech, language="text")
        wms_url = service_info["url"]
        wms_layer = service_info.get("layer", "")
        wms_tag = service_info["tag"]

    # 5. Límites de seguridad
    with st.sidebar.expander("🛡️ Límites de Seguridad de Descarga", expanded=False):
        max_pixels_lado = st.number_input(
            "Máx. píxeles por lado:",
            min_value=1000,
            max_value=4000,
            value=4000,
            step=250,
            help="Límite del servidor IGN: Máximo 4000 px para evitar rechazos por MapServer (MAXSIZE=4096)."
        )
        max_pixels_totales = st.number_input(
            "Máx. píxeles acumulados:",
            min_value=1000000,
            max_value=16000000,
            value=16000000,
            step=1000000,
            help="Límite acumulado de resolución (ancho × alto) de seguridad."
        )

    # ----------------------------------------------------------------------------------
    # ENCABEZADO Y EXPLICACIÓN PARA USUARIOS DE AUTOCAD
    # ----------------------------------------------------------------------------------
    st.markdown("""
    <div class="main-header">
        <h1>🌍 GeoRaster to CAD | Extractor Georreferenciado Universal</h1>
        <p>Extracción y georreferenciación de <b>cualquier servidor WMS del mundo</b>, Google Satélite, Esri y cartografía oficial para AutoCAD, Civil 3D y BricsCAD en formato <b>TIF + TFW</b>.</p>
    </div>
    """, unsafe_allow_html=True)

    with st.expander("📖 Guía de uso rápido y cómo insertar en AutoCAD / Civil 3D", expanded=False):
        g_tab1, g_tab2, g_tab3, g_tab4 = st.tabs([
            "🚀 Flujo en 4 Pasos",
            "🖥️ Inserción en AutoCAD / Civil 3D",
            "✂️ Recorte de Minutas (DELIMIMG)",
            "🌐 Proyecciones (CRS / EPSG)"
        ])
        with g_tab1:
            st.markdown("""
            1. **Define la proyección (CRS)**: En la barra lateral, escribe el código **EPSG** de tu plano (ej. `25830` España ETRS89, `9377` Colombia MAGNA, `7855` Australia GDA2020, `32618` WGS84 UTM 18N) o selecciona un filtro regional entre los más de 7.200 sistemas oficiales.
            2. **Selecciona la fuente de imagen**: Elige **Google Satélite** (mundial nítido), **Google Híbrido** (con carreteras), **Esri World Imagery**, servicios oficiales (**PNOA / IGN**) o **Cualquier servidor WMS del mundo**.
            3. **Carga tu archivo o dibuja**: Admite planos **AutoCAD (.dxf)** con polilíneas cerradas, Shapefiles **(.zip)** con sus componentes (.shp, .prj, etc.), Google Earth **(.kml / .kmz)** o trazado interactivo directamente en el mapa.
            4. **Verifica y Descarga**: Comprueba el encuadre en el visor, ajusta la resolución ($m/px$) y descarga el paquete `.zip` con los pares **`.tif` + `.tfw`** listos para CAD.
            """)
        with g_tab2:
            st.markdown("""
            - **AutoCAD Map 3D / Civil 3D / BricsCAD (Recomendado):**
              1. Ejecuta el comando <span class="cad-kbd">_MAPIINSERT</span> (o menú *Insertar* → *Imagen ráster*).
              2. Selecciona todos los archivos `.tif` generados.
              3. AutoCAD detectará automáticamente los archivos `.tfw` asociados e insertará las ortofotos en su **posición UTM exacta al milímetro**, sin necesidad de escalar ni desplazar.
            - **AutoCAD Estándar / LT:**
              - Inserta mediante el comando <span class="cad-kbd">_IMAGEATTACH</span> (`ENLAZARIMG`) especificando el punto de inserción y escala indicados en la tabla resumen.
            """)
        with g_tab3:
            st.markdown("""
            **Cómo recortar una ortofoto inclinada siguiendo la forma exacta de tu parcela:**
            1. En AutoCAD, escribe el comando <span class="cad-kbd">_IMAGECLIP</span> (o <span class="cad-kbd">DELIMIMG</span> en español).
            2. Selecciona el borde de la imagen ráster descargada.
            3. Elige la opción **Nuevo contorno** (<span class="cad-kbd">N</span>).
            4. Elige **Seleccionar polilínea** (<span class="cad-kbd">S</span>) y toca la polilínea de tu parcela o minuta.
            5. AutoCAD ocultará instantáneamente el fondo sobrante, conservando la georreferenciación milimétrica intacta.
            """)
        with g_tab4:
            st.markdown("""
            - **Detección inteligente de zona**: Al subir tu archivo DXF o Shapefile, el sistema analiza las coordenadas métricas $(X, Y)$ y recomienda automáticamente la proyección oficial con 1 clic.
            - **Catálogo Geodésico Mundial**: Compatible con más de 7.200 códigos EPSG oficiales de 120+ países, además de soporte para códigos personalizados mediante WKT / PROJ.4.
            """)

    if "processed_zip_data" not in st.session_state:
        st.session_state["processed_zip_data"] = None
    if "processed_zip_name" not in st.session_state:
        st.session_state["processed_zip_name"] = None
    if "processed_summary" not in st.session_state:
        st.session_state["processed_summary"] = []
    if "demo_active" not in st.session_state:
        st.session_state["demo_active"] = False
    if "draw_only_mode" not in st.session_state:
        st.session_state["draw_only_mode"] = False
    if "persisted_drawings" not in st.session_state:
        st.session_state["persisted_drawings"] = []
    if "draw_version" not in st.session_state:
        st.session_state["draw_version"] = 0
    if "is_vector_exportable" not in st.session_state:
        st.session_state["is_vector_exportable"] = False

    # ----------------------------------------------------------------------------------
    # CARGA DE ARCHIVO (DXF / SHAPEFILE / KML / KMZ)
    # ----------------------------------------------------------------------------------
    uploaded_file = st.file_uploader(
        "📁 Carga tu plano AutoCAD (.dwg / .dxf), Shapefile (.zip) o Google Earth (.kml / .kmz):",
        type=["dwg", "dxf", "kml", "kmz", "zip"],
        help="Sube un archivo DWG o DXF con polilíneas cerradas, un archivo Shapefile comprimido en .ZIP (con .shp, .shx, .dbf, .prj), o un archivo KML / KMZ exportado desde Google Earth."
    )

    file_polygons: List[Dict[str, Any]] = []
    dxf_display_name = ""
    is_vector_exportable = False
    kml_centroid: Optional[Tuple[float, float]] = None
    raw_dxf_snippet = ""
    dxf_bytes = None

    if uploaded_file is not None:
        filename = uploaded_file.name
        ext = os.path.splitext(filename)[1].lower()
        file_bytes = uploaded_file.getvalue()
        dxf_display_name = filename
        st.session_state["last_uploaded_filename"] = filename
        file_signature = f"{filename}_{len(file_bytes)}"

        auto_detected_code = None
        auto_detected_zone = None
        auto_candidate_codes: List[Any] = []

        try:
            if ext == ".zip":
                with st.spinner("Leyendo geometrías y proyección del Shapefile (.zip)..."):
                    file_polygons, detected_shp_crs, shp_centroid = parse_shapefile_zip(
                        file_bytes, filename, target_crs_str=crs_str, service_tag=wms_tag
                    )
                kml_centroid = shp_centroid
                is_vector_exportable = True
                if not file_polygons:
                    st.warning("⚠️ No se encontraron polígonos cerrados en el archivo Shapefile (.shp). Comprueba que contiene geometrías tipo Polygon o MultiPolygon.")
                elif detected_shp_crs is not None:
                    shp_epsg = detected_shp_crs.to_epsg()
                    crs_info_name = detected_shp_crs.name
                    if shp_epsg:
                        auto_detected_code = shp_epsg
                        auto_detected_zone = identify_zone_country(centroid=shp_centroid, shp_crs=detected_shp_crs)
                    else:
                        st.info(f"🧭 **Shapefile georreferenciado verificado:** `{crs_info_name}` ({len(file_polygons)} geometrías detectadas).")

            elif ext in (".kml", ".kmz"):
                with st.spinner("Leyendo polígonos de Google Earth (KML/KMZ)..."):
                    file_polygons, kml_centroid = parse_kml_or_kmz_polygons(
                        file_bytes, filename, target_crs_str=crs_str, service_tag=wms_tag
                    )
                is_vector_exportable = True
                if not file_polygons:
                    st.warning("⚠️ No se encontraron polígonos cerrados en el archivo KML/KMZ. Comprueba que contiene geometrías tipo Polygon o rutas cerradas en Google Earth.")
                elif kml_centroid:
                    recs = detect_epsg_from_lonlat(kml_centroid[0], kml_centroid[1])
                    if recs:
                        auto_detected_code = recs[0]["code"]
                        auto_candidate_codes = [r["code"] for r in recs]
                        auto_detected_zone = identify_zone_country(rec_list=recs, centroid=kml_centroid)

            elif ext == ".dwg":
                converted_bytes = None
                from ezdxf.addons import odafc
                if odafc.is_installed():
                    try:
                        with st.spinner("Convirtiendo plano DWG con ODA File Converter..."):
                            import tempfile
                            with tempfile.NamedTemporaryFile(suffix=".dwg", delete=False) as tf:
                                tf.write(file_bytes)
                                temp_dwg = tf.name
                            doc = odafc.readfile(temp_dwg)
                            stream = io.StringIO()
                            doc.write(stream)
                            converted_bytes = stream.getvalue().encode("utf-8")
                            try:
                                os.remove(temp_dwg)
                            except Exception:
                                pass
                    except Exception as exc:
                        st.error(f"Error al procesar archivo DWG con ODA: {exc}")
                
                if converted_bytes:
                    file_bytes = converted_bytes
                    ext = ".dxf"
                else:
                    st.warning("""
                    📁 **Archivo AutoCAD DWG detectado:**
                    Los archivos DWG modernos son un formato binario propietario cerrado de Autodesk.
                    
                    **¿Cómo usarlo?**
                    1. **En AutoCAD / BricsCAD:** Guarda el plano como **DXF** (*Guardar como → AutoCAD 2018 DXF*). Se procesará de inmediato.
                    2. **Para lectura directa automática:** Instala la utilidad gratuita [ODA File Converter](https://www.opendesign.com/guestfiles/oda_file_converter). Una vez instalada, esta app convertirá tus archivos DWG en segundo plano automáticamente.
                    """)

            if ext == ".dxf":
                with st.spinner("Leyendo entidades del plano DXF..."):
                    file_polygons = parse_dxf_polygons(file_bytes, filename, service_tag=wms_tag)
                dxf_bytes = file_bytes
                raw_dxf_snippet = file_bytes[:100000].decode("latin-1", errors="ignore")

                # Extraer puntos del plano para análisis de coordenadas espaciales
                all_xs = [pt[0] for p in file_polygons for pt in p.get("pts", [])]
                all_ys = [pt[1] for p in file_polygons for pt in p.get("pts", [])]
                if not all_xs:
                    try:
                        doc = load_dxf_document(file_bytes)
                        msp = doc.modelspace()
                        for e in msp:
                            dxft = e.dxftype()
                            if dxft in ("LINE", "POINT"):
                                p1 = getattr(e.dxf, "start", None) or getattr(e.dxf, "location", None)
                                if p1:
                                    all_xs.append(float(p1.x))
                                    all_ys.append(float(p1.y))
                            elif dxft in ("LWPOLYLINE", "POLYLINE"):
                                for pt in e.get_points("xy") if dxft == "LWPOLYLINE" else e.points():
                                    all_xs.append(float(pt[0] if dxft == "LWPOLYLINE" else pt.x))
                                    all_ys.append(float(pt[1] if dxft == "LWPOLYLINE" else pt.y))
                    except Exception:
                        pass

                if all_xs and all_ys:
                    dxf_bounds = (min(all_xs), min(all_ys), max(all_xs), max(all_ys))
                    dxf_layers = list(set(p.get("capa", "") for p in file_polygons))
                    recs = detect_recommended_epsg(dxf_bounds, layer_names=dxf_layers, raw_text=raw_dxf_snippet)
                    if recs:
                        auto_detected_code = recs[0]["code"]
                        auto_candidate_codes = [r["code"] for r in recs]
                        auto_detected_zone = identify_zone_country(rec_list=recs)

                if not file_polygons:
                    st.warning("""
                    ⚠️ **No se encontraron polilíneas cerradas en el espacio modelo del archivo DXF.**
                    
                    **Recomendaciones para AutoCAD:**
                    - Comprueba que las parcelas son entidades `LWPOLYLINE` o `POLYLINE`.
                    - Selecciona la polilínea, abre la paleta de Propiedades (`Ctrl+1`) y verifica que **Cerrada = Sí**.
                    - En la línea de comandos, ejecuta `EDITPOL` (`PEDIT`) y elige la opción **Cerrar**.
                    """)

            # Sincronización y ajuste automático de coordenadas al cargar un nuevo archivo
            if auto_detected_code is not None:
                if st.session_state.get("last_auto_detected_file") != file_signature:
                    st.session_state["last_auto_detected_file"] = file_signature
                    curr_code = st.session_state.get("active_epsg_code", 25830)
                    if st.session_state.get("epsg_manually_selected") and any(str(c) == str(curr_code) for c in auto_candidate_codes):
                        auto_detected_code = curr_code
                    needs_rerun = False

                    if auto_detected_zone:
                        st.session_state["pending_detected_zone"] = auto_detected_zone
                        needs_rerun = True

                    if str(auto_detected_code) != str(curr_code):
                        st.session_state["pending_epsg_code"] = auto_detected_code
                        st.session_state["just_auto_detected"] = {
                            "code": auto_detected_code,
                            "zone": auto_detected_zone["name"] if auto_detected_zone else f"EPSG:{auto_detected_code}",
                            "flag": auto_detected_zone["flag"] if auto_detected_zone else "📍"
                        }
                        needs_rerun = True
                    elif auto_detected_zone:
                        st.session_state["just_auto_detected"] = {
                            "code": auto_detected_code,
                            "zone": auto_detected_zone["name"],
                            "flag": auto_detected_zone["flag"]
                        }

                    if needs_rerun:
                        st.rerun()

            just_info = st.session_state.pop("just_auto_detected", None)
            if just_info:
                st.success(
                    f"🎯 **Ubicación detectada automáticamente:** Se configuró el sistema en "
                    f"**EPSG:{just_info['code']}** ({just_info['flag']} {just_info['zone']}). "
                    f"El visor se ha centrado directamente en las coordenadas de tu archivo."
                )

        except Exception as e:
            st.error(f"❌ Error al procesar el archivo `{filename}`: {e}")
            with st.expander("Detalle del error técnico"):
                st.code(traceback.format_exc())
    else:
        st.session_state.pop("last_auto_detected_file", None)

    # Integrar geometrías dibujadas interactivamente en el mapa
    persisted_drawings = st.session_state.get("persisted_drawings", [])
    drawn_polys: List[Dict[str, Any]] = []
    if persisted_drawings:
        drawn_polys = parse_drawn_features(
            persisted_drawings,
            target_crs_str=crs_str,
            start_id=len(file_polygons) + 1,
            service_tag=wms_tag
        )
        is_vector_exportable = True

    extracted_polygons = file_polygons + drawn_polys
    if not dxf_display_name:
        dxf_display_name = "trazado_mapa.dxf" if drawn_polys else "proyecto.dxf"

    # Ubicación del plano en lon/lat para que el buscador WMS filtre por "lo que cubre mi zona"
    project_bbox_ll = None
    if extracted_polygons:
        try:
            all_b = [p["bounds"] for p in extracted_polygons if p.get("bounds")]
            pminx, pminy = min(b[0] for b in all_b), min(b[1] for b in all_b)
            pmaxx, pmaxy = max(b[2] for b in all_b), max(b[3] for b in all_b)
            to_ll = Transformer.from_crs(crs_str, "EPSG:4326", always_xy=True)
            lons, lats = to_ll.transform([pminx, pminx, pmaxx, pmaxx], [pminy, pmaxy, pminy, pmaxy])
            if all(math.isfinite(v) for v in list(lons) + list(lats)):
                project_bbox_ll = (min(lons), min(lats), max(lons), max(lats))
        except Exception:
            project_bbox_ll = None
    _prev_bbox_ll = st.session_state.get("wms_project_bbox_ll")
    st.session_state["wms_project_bbox_ll"] = project_bbox_ll
    if selected_service_key == "esri_wayback" and project_bbox_ll and (
        not _prev_bbox_ll
        or abs(_prev_bbox_ll[0] - project_bbox_ll[0]) > 0.01
        or abs(_prev_bbox_ll[1] - project_bbox_ll[1]) > 0.01
    ):
        st.rerun()

    # ----------------------------------------------------------------------------------
    # BOTÓN FLOTANTE EN ESQUINA INFERIOR DERECHA (ASISTENTE WMS MUNDIAL)
    # ----------------------------------------------------------------------------------
    render_floating_assistant_button(
        active_epsg=st.session_state.get("active_epsg_code", 25830),
        current_service_name=selected_service_label,
        uploaded_filename=dxf_display_name,
        detected_zone=detected_zone
    )

    # ----------------------------------------------------------------------------------
    # AVISOS INTELIGENTES (COBERTURA PNOA / PROYECCIÓN EN GRADOS)
    # ----------------------------------------------------------------------------------
    is_spain_service = selected_service_key not in ["google_sat", "google_hybrid", "esri_sat", "esri_wayback", "ideca_historico", "custom"]
    spain_epsg_set = {
        25828, 25829, 25830, 25831, 25832,
        23028, 23029, 23030, 23031,
        4258, 4230, 32628, 4083, 3040, 3041, 3042, 3043, 2062
    }
    spain_zone_keys = {
        "spain", "espana", "euskadi", "pais vasco", "bizkaia", "araba", "alava", "gipuzkoa",
        "cataluna", "catalunya", "andalucia", "galicia", "valencia", "canarias", "baleares",
        "navarra", "madrid", "asturias", "cantabria", "aragon", "extremadura", "murcia",
        "castilla y leon", "castilla-la mancha", "la rioja", "ceuta", "melilla"
    }
    is_outside_spain = False
    try:
        epsg_is_spain = str(epsg_code).isdigit() and int(epsg_code) in spain_epsg_set
        zone_is_spain = bool(detected_zone and detected_zone.get("key", "").lower() in spain_zone_keys)

        if str(epsg_code).isdigit() and int(epsg_code) not in spain_epsg_set and not zone_is_spain:
            is_outside_spain = True
        elif detected_zone and not zone_is_spain and not epsg_is_spain:
            is_outside_spain = True
    except Exception:
        pass

    if is_spain_service and is_outside_spain and not st.session_state.get("dismiss_pnoa_notice", False):
        col_pnoa_txt, col_pnoa_btn = st.columns([3.0, 1.1])
        with col_pnoa_txt:
            zone_label = f"{detected_zone['flag']} {detected_zone['name']}" if detected_zone else crs_str
            st.info(
                f"ℹ️ **Servicio activo: {service_info['name']} (Cobertura oficial: España)**\n\n"
                f"Las coordenadas del proyecto corresponden a un ámbito internacional ({zone_label}). "
                "Los servicios oficiales del IGN y PNOA ofrecen ortofotos exclusivas para el territorio español. "
                "Para obtener imágenes satelitales en esta ubicación fuera de España, puedes cambiar a **Google Satélite** o **Esri World Imagery**."
            )
        with col_pnoa_btn:
            st.write("")
            if st.button("🌐 Cambiar a Google Satélite", key="btn_pnoa_switch_to_sat", width="stretch"):
                all_s_keys = list(SERVICES_CATALOG.keys())
                if "google_sat" in all_s_keys:
                    st.session_state["selected_service_idx"] = all_s_keys.index("google_sat")
                    st.session_state["pending_sidebar_service"] = SERVICES_CATALOG["google_sat"]["name"]
                    st.rerun()
            if st.button("✕ Descartar aviso", key="btn_pnoa_dismiss_notice", width="stretch"):
                st.session_state["dismiss_pnoa_notice"] = True
                st.rerun()

    is_crs_geo = False
    try:
        if "pyproj_crs" in locals() and pyproj_crs and pyproj_crs.is_geographic:
            is_crs_geo = True
    except Exception:
        pass

    if is_crs_geo:
        st.warning(
            f"⚠️ **Aviso de Proyección CAD ({crs_str} - Coordenadas en grados):** "
            f"El sistema activo `{crs_str}` es un sistema de coordenadas geográficas angular (expresado en grados Lat/Lon, no en metros). "
            "En AutoCAD y topografía los dibujos se trabajan en metros; calcular una resolución métrica (ej. 0.50 m/px) sobre grados angulares puede "
            "producir imágenes de 1×1 píxel o archivos TFW descalibrados. "
            "**Recomendación:** Selecciona en la barra lateral el huso o proyección métrica correspondiente a tu proyecto (ej. UTM ETRS89 en España, MGA en Australia, UTM WGS 84)."
        )

    # ----------------------------------------------------------------------------------
    # VISOR CARTOGRÁFICO INTERACTIVO Y HERRAMIENTA DE TRAZADO
    # ----------------------------------------------------------------------------------
    st.markdown("---")
    col_map_h, col_map_btn = st.columns([2.6, 1.4])
    with col_map_h:
        st.markdown(f"### 🗺️ Visor Cartográfico y Trazado de Áreas ({service_info['badge']})")
        st.caption(
            "Verifica la ubicación de tus geometrías CAD/KML (**contorno sólido**) y el **recuadro de la imagen TIF de salida** (**línea discontinua** con buffer). "
            "Usa el botón **📍 Mi GPS** para centrar en tu posición actual, y las herramientas de **polígono/rectángulo** en la esquina superior izquierda (✏️) para trazar parcelas."
        )
    with col_map_btn:
        st.write("")
        c_gps, c_clear = st.columns(2)
        with c_gps:
            if st.button("📍 Mi GPS", width="stretch", help="Centra el mapa en las coordenadas GPS de tu navegador"):
                st.session_state["gps_auto_locate_active"] = True
                st.session_state["draw_only_mode"] = True
                st.session_state["draw_version"] = st.session_state.get("draw_version", 0) + 1
                st.rerun()
        with c_clear:
            if st.session_state.get("persisted_drawings"):
                if st.button("🗑️ Borrar", width="stretch", help="Elimina los polígonos dibujados manualmente"):
                    st.session_state["persisted_drawings"] = []
                    st.session_state["gps_auto_locate_active"] = False
                    st.session_state["draw_version"] = st.session_state.get("draw_version", 0) + 1
                    st.session_state["processed_zip_data"] = None
                    st.rerun()

    draw_ver = st.session_state.get("draw_version", 0)
    auto_locate = bool(st.session_state.get("gps_auto_locate_active", False)) and not bool(extracted_polygons)

    if selected_service_key in ("esri_wayback", "pnoa_historico", "ideca_historico") and hist_timeline_label:
        c_ht_info, c_ht_older, c_ht_newer = st.columns([2.8, 0.8, 0.8])
        with c_ht_info:
            st.markdown(
                f"<div style='background: rgba(245, 158, 11, 0.14); border: 1px solid #d97706; border-radius: 8px; padding: 7px 12px; font-size: 13px; color: #fef3c7;'>"
                f"🕰️ <b>Modo Histórico Activo:</b> {hist_timeline_label} · "
                f"<span style='color:#cbd5e1;font-size:12px;'>Puedes alternar la casilla de la capa en la esquina superior derecha del mapa para comparar <b>Antes vs. Actual</b>.</span>"
                f"</div>",
                unsafe_allow_html=True,
            )
        with c_ht_older:
            if selected_service_key == "esri_wayback":
                if st.button("⏪ Anterior", key="btn_map_wb_older", width="stretch", disabled=(sel_wb_idx >= len(wb_dates) - 1)):
                    st.session_state["pending_hist_date"] = wb_dates[min(len(wb_dates) - 1, sel_wb_idx + 1)]
                    st.rerun()
            elif selected_service_key == "pnoa_historico":
                if st.button("⏪ Anterior", key="btn_map_ph_older", width="stretch", disabled=(sel_pnoa_idx >= len(pnoa_labels) - 1)):
                    st.session_state["pending_pnoa_hist_lbl"] = pnoa_labels[min(len(pnoa_labels) - 1, sel_pnoa_idx + 1)]
                    st.rerun()
            elif selected_service_key == "ideca_historico":
                if st.button("⏪ Anterior", key="btn_map_id_older", width="stretch", disabled=(sel_ideca_idx >= len(ideca_labels) - 1)):
                    st.session_state["pending_ideca_hist_lbl"] = ideca_labels[min(len(ideca_labels) - 1, sel_ideca_idx + 1)]
                    st.rerun()
        with c_ht_newer:
            if selected_service_key == "esri_wayback":
                if st.button("Siguiente ⏩", key="btn_map_wb_newer", width="stretch", disabled=(sel_wb_idx <= 0)):
                    st.session_state["pending_hist_date"] = wb_dates[max(0, sel_wb_idx - 1)]
                    st.rerun()
            elif selected_service_key == "pnoa_historico":
                if st.button("Siguiente ⏩", key="btn_map_ph_newer", width="stretch", disabled=(sel_pnoa_idx <= 0)):
                    st.session_state["pending_pnoa_hist_lbl"] = pnoa_labels[max(0, sel_pnoa_idx - 1)]
                    st.rerun()
            elif selected_service_key == "ideca_historico":
                if st.button("Siguiente ⏩", key="btn_map_id_newer", width="stretch", disabled=(sel_ideca_idx <= 0)):
                    st.session_state["pending_ideca_hist_lbl"] = ideca_labels[max(0, sel_ideca_idx - 1)]
                    st.rerun()

    _map_wms_url = wms_url if selected_service_key in ("custom", "pnoa_historico", "ideca_historico") else ""
    _map_wms_layer = wms_layer if selected_service_key in ("custom", "pnoa_historico", "ideca_historico") else ""
    _map_wms_tag = (
        wms_tag
        if selected_service_key == "custom"
        else (service_info.get("folium_name", wms_tag) if selected_service_key in ("pnoa_historico", "ideca_historico") else "custom")
    )

    preview_map = generate_preview_map(
        polygons=extracted_polygons if extracted_polygons else None,
        crs_str=crs_str,
        buffer_pct=buffer_pct,
        active_service_key=selected_service_key,
        custom_wms_url=_map_wms_url,
        custom_wms_layer=_map_wms_layer,
        custom_wms_tag=_map_wms_tag,
        enable_draw=True,
        auto_locate=auto_locate,
        custom_xyz_url=custom_xyz_url,
        custom_xyz_name=custom_xyz_name,
        custom_xyz_max_native_zoom=custom_xyz_max_native_zoom,
    )

    if preview_map is not None:
        map_output = st_folium(
            preview_map,
            use_container_width=True,
            height=480,
            returned_objects=["all_drawings", "last_active_drawing"],
            key=f"cad_map_v{draw_ver}"
        )

        if map_output and map_output.get("all_drawings"):
            leaflet_drawings = map_output.get("all_drawings")
            saved_drawings = list(st.session_state.get("persisted_drawings", []))
            saved_signatures = {
                json.dumps(f.get("geometry", {}).get("coordinates", [])) for f in saved_drawings
            }
            any_added = False
            for feat in leaflet_drawings:
                coords = feat.get("geometry", {}).get("coordinates", [])
                sig = json.dumps(coords)
                if sig not in saved_signatures:
                    saved_drawings.append(feat)
                    saved_signatures.add(sig)
                    any_added = True
            if any_added:
                st.session_state["persisted_drawings"] = saved_drawings
                st.session_state["draw_only_mode"] = True
                st.session_state["gps_auto_locate_active"] = False
                # Recordar el centroide real trazado y autodetectar EPSG si el usuario no eligió uno manualmente
                try:
                    last_geom = saved_drawings[-1].get("geometry", {})
                    last_coords = last_geom.get("coordinates", [])
                    ring = last_coords[0] if last_geom.get("type") == "Polygon" and last_coords else (
                        last_coords[0][0] if last_geom.get("type") == "MultiPolygon" and last_coords else []
                    )
                    if ring:
                        lon_c = sum(float(pt[0]) for pt in ring) / len(ring)
                        lat_c = sum(float(pt[1]) for pt in ring) / len(ring)
                        st.session_state["active_map_center"] = (lat_c, lon_c, 15)
                        if not st.session_state.get("epsg_manually_selected", False):
                            d_recs = detect_epsg_from_lonlat(lon_c, lat_c)
                            if d_recs:
                                d_code = d_recs[0]["code"]
                                d_zone = identify_zone_country(rec_list=d_recs, centroid=(lon_c, lat_c))
                                if d_zone:
                                    st.session_state["pending_detected_zone"] = d_zone
                                if str(d_code) != str(st.session_state.get("active_epsg_code", 25830)):
                                    st.session_state["pending_epsg_code"] = d_code
                except Exception:
                    pass
                st.rerun()
    else:
        st.info("ℹ️ No fue posible proyectar las geometrías sobre el mapa. Comprueba que el CRS coincida con las coordenadas del plano.")

    # ----------------------------------------------------------------------------------
    # TABLA DE PERSONALIZACIÓN Y RESOLUCIÓN
    # ----------------------------------------------------------------------------------
    if not extracted_polygons:
        st.info(
            "👆 **¿Cómo empezar?** Puedes:\n"
            "- Cargar un archivo **AutoCAD (.dxf)** con polilíneas cerradas.\n"
            "- Cargar un archivo **Google Earth (.kml / .kmz)** con parcelas o polígonos.\n"
            "- O trazar directamente una parcela en el visor usando la herramienta de **polígono o rectángulo** en la barra superior izquierda del mapa (✏️)."
        )
    else:
        total_area_m2 = sum(float(p.get("area_m2", 0)) for p in extracted_polygons)
        if total_area_m2 >= 10000:
            area_str = f"{total_area_m2 / 10000:.2f} ha"
        else:
            area_str = f"{total_area_m2:,.0f} m²"

        all_min_x = min(p["bounds"][0] for p in extracted_polygons)
        all_min_y = min(p["bounds"][1] for p in extracted_polygons)
        all_max_x = max(p["bounds"][2] for p in extracted_polygons)
        all_max_y = max(p["bounds"][3] for p in extracted_polygons)
        bb_w = all_max_x - all_min_x
        bb_h = all_max_y - all_min_y
        if bb_w >= 1000 or bb_h >= 1000:
            extent_str = f"{bb_w/1000:.2f} × {bb_h/1000:.2f} km"
        else:
            extent_str = f"{bb_w:,.0f} × {bb_h:,.0f} m"

        layers_found = list(set(p["capa"] for p in extracted_polygons))

        st.markdown("#### 📊 Resumen del Ámbito del Proyecto")
        col_m1, col_m2, col_m3, col_m4, col_m5 = st.columns(5)
        col_m1.metric("Polígonos", len(extracted_polygons), help="Total de geometrías cerradas identificadas")
        col_m2.metric("Superficie Total", area_str, help=f"Área acumulada: {total_area_m2:,.1f} m²")
        col_m3.metric("Extensión BBox", extent_str, help="Encuadre total del proyecto (Ancho × Alto)")
        col_m4.metric("Capas CAD", len(layers_found), help="Capas o fuentes detectadas en el plano")
        col_m5.metric("Proyección (CRS)", crs_str, help=f"Sistema cartográfico activo: {crs_str}")

        # Inicializar y sincronizar el estado de la tabla preservando personalizaciones al cambiar EPSG o resolución
        geom_overrides_key = f"overrides_{dxf_display_name}_{len(extracted_polygons)}"
        if geom_overrides_key not in st.session_state:
            st.session_state[geom_overrides_key] = {}
        saved_overrides: Dict[Any, Dict[str, Any]] = st.session_state[geom_overrides_key]

        state_key = f"df_{dxf_display_name}_{len(extracted_polygons)}_{crs_str}"
        if state_key not in st.session_state:
            table_data = []
            for p in extracted_polygons:
                row_copy = dict(p)
                row_copy.pop("pts", None)
                pid = row_copy.get("id")
                if pid in saved_overrides:
                    ovr = saved_overrides[pid]
                    if "incluir" in ovr:
                        row_copy["incluir"] = ovr["incluir"]
                    if "resolucion_m_px" in ovr:
                        row_copy["resolucion_m_px"] = ovr["resolucion_m_px"]
                    if "nombre_archivo" in ovr and ovr["nombre_archivo"]:
                        row_copy["nombre_archivo"] = ovr["nombre_archivo"]
                table_data.append(row_copy)
            st.session_state[state_key] = pd.DataFrame(table_data)

        active_df = st.session_state[state_key]
        editor_ver = st.session_state.get(f"ver_{state_key}", 0)
        editor_widget_key = f"editor_{state_key}_{editor_ver}"

        live_df = active_df.copy()
        raw_editor_state = st.session_state.get(editor_widget_key)
        if isinstance(raw_editor_state, dict):
            for r_idx_raw, r_changes in raw_editor_state.get("edited_rows", {}).items():
                try:
                    r_pos = int(r_idx_raw)
                    if 0 <= r_pos < len(live_df) and isinstance(r_changes, dict):
                        for col_k, col_v in r_changes.items():
                            if col_k in live_df.columns and col_v is not None:
                                live_df.iat[r_pos, live_df.columns.get_loc(col_k)] = col_v
                except Exception:
                    pass

        def _persist_df_overrides(df_obj: pd.DataFrame) -> None:
            ovr_map = dict(st.session_state.get(geom_overrides_key, {}))
            for _, r_it in df_obj.iterrows():
                ovr_map[r_it["id"]] = {
                    "incluir": bool(r_it["incluir"]),
                    "resolucion_m_px": float(r_it["resolucion_m_px"]),
                    "nombre_archivo": str(r_it["nombre_archivo"]),
                }
            st.session_state[geom_overrides_key] = ovr_map

        st.markdown("---")
        st.markdown("### 📋 Personalización de Polígonos y Recomendación de Calidad")

        with st.expander("💡 Guía de Calidad Recomendada de Imagen según el Tamaño del Área", expanded=False):
            st.markdown("""
            La aplicación analiza el área ($m^2$ y hectáreas) de cada polígono CAD y asigna automáticamente la resolución óptima recomendada para obtener el máximo nivel de detalle sin sobrecargar la memoria ni exceder los límites de descarga del IGN:
            
            | Superficie de la Geometría | Nivel de Calidad | Resolución Sugerida ($m/px$) | Tipo de Proyecto / Uso Habitual |
            | :--- | :--- | :--- | :--- |
            | **< 5.000 m²** (< 0.5 ha) | 🌟 **Muy Alta** | `0.25 m/px` | Solares urbanos, parcelas pequeñas, edificación y detalle fino |
            | **5.000 a 25.000 m²** (0.5 a 2.5 ha) | 🔍 **Alta** | `0.50 m/px` | Parcelas y naves industriales, urbanizaciones compactas |
            | **25.000 a 150.000 m²** (2.5 a 15 ha) | 📐 **Estándar** | `1.00 m/px` | Obras lineales medianas, polígonos, desarrollos urbanísticos |
            | **150.000 a 1.000.000 m²** (15 a 100 ha) | 🚜 **Normal** | `2.00 m/px` | Grandes fincas rústicas, parques solares, infraestructuras |
            | **> 1.000.000 m²** (> 100 ha) | 🗺️ **Panorámica** | `4.00 m/px` | Escala territorial, términos municipales, cuencas |
            
            *Nota: Cada fila ha sido inicializada automáticamente con la resolución recomendada. Puedes ajustar los valores a tu gusto de manera individual o por lotes.*
            """)

        # 1. Ajuste rápido de resolución por lote
        r1, r2, r3 = st.columns([2.0, 1.3, 1.3])
        with r1:
            preset_res = st.selectbox(
                "Resolución rápida sugerida:",
                options=[
                    "Mantener selección individual",
                    "🪄 Recomendada según área (Auto)",
                    "0.25 m/px - Muy Alta (< 0.5 ha)",
                    "0.50 m/px - Alta (0.5 a 2.5 ha)",
                    "1.00 m/px - Estándar (2.5 a 15 ha)",
                    "2.00 m/px - Normal (15 a 100 ha)",
                    "4.00 m/px - Panorámica (> 100 ha)"
                ],
                index=0
            )

        with r2:
            st.write("")
            st.write("")
            btn_apply_all = st.button("📏 Aplicar a todos", width="stretch")

        with r3:
            st.write("")
            st.write("")
            btn_apply_rec = st.button("🪄 Calidad sugerida", width="stretch", help="Restaura la resolución recomendada según el área en m² de cada polígono")

        # 2. Barra de selección rápida de polígonos
        total_polys = len(live_df)
        selected_count = int(live_df["incluir"].sum()) if "incluir" in live_df.columns else 0

        s1, s2, s3, s4 = st.columns([2.0, 1.2, 1.2, 1.0])
        with s1:
            st.markdown(
                f"<div style='padding-top: 6px; font-weight: 600; font-size: 13.5px; color: #38bdf8;'>"
                f"📍 <b>{selected_count}</b> de <b>{total_polys}</b> polígono(s) marcado(s)"
                f"</div>",
                unsafe_allow_html=True
            )
        with s2:
            btn_select_all = st.button("✅ Seleccionar todo", width="stretch", help="Marca todos los polígonos de la tabla")
        with s3:
            btn_deselect_all = st.button("⬜ Deseleccionar todo", width="stretch", help="Desmarca todos los polígonos de la tabla")
        with s4:
            btn_invert_sel = st.button("🔄 Invertir", width="stretch", help="Invierte la selección actual de polígonos")

        if btn_select_all:
            live_df["incluir"] = True
            _persist_df_overrides(live_df)
            st.session_state[state_key] = live_df
            st.session_state[f"ver_{state_key}"] = editor_ver + 1
            st.rerun()

        if btn_deselect_all:
            live_df["incluir"] = False
            _persist_df_overrides(live_df)
            st.session_state[state_key] = live_df
            st.session_state[f"ver_{state_key}"] = editor_ver + 1
            st.rerun()

        if btn_invert_sel:
            live_df["incluir"] = ~live_df["incluir"].astype(bool)
            _persist_df_overrides(live_df)
            st.session_state[state_key] = live_df
            st.session_state[f"ver_{state_key}"] = editor_ver + 1
            st.rerun()

        if btn_apply_rec:
            for idx, row in live_df.iterrows():
                rec_res, rec_label, _ = get_recommended_resolution(float(row.get("area_m2", 0)))
                live_df.at[idx, "resolucion_m_px"] = rec_res
                live_df.at[idx, "calidad_sugerida"] = rec_label
            _persist_df_overrides(live_df)
            st.session_state[state_key] = live_df
            st.session_state[f"ver_{state_key}"] = editor_ver + 1
            st.rerun()

        if btn_apply_all and preset_res != "Mantener selección individual":
            if "Recomendada" in preset_res:
                for idx, row in live_df.iterrows():
                    rec_res, rec_label, _ = get_recommended_resolution(float(row.get("area_m2", 0)))
                    live_df.at[idx, "resolucion_m_px"] = rec_res
                    live_df.at[idx, "calidad_sugerida"] = rec_label
            else:
                val = float(preset_res.split(" ")[0])
                live_df["resolucion_m_px"] = val
            _persist_df_overrides(live_df)
            st.session_state[state_key] = live_df
            st.session_state[f"ver_{state_key}"] = editor_ver + 1
            st.rerun()

        column_config = {
            "incluir": st.column_config.CheckboxColumn(
                "Descargar",
                help="Marcar para incluir en la descarga",
                default=True
            ),
            "id": st.column_config.NumberColumn("ID", disabled=True, width="small"),
            "capa": st.column_config.TextColumn("Capa / Nombre", disabled=True, width="medium"),
            "area_m2": st.column_config.NumberColumn(
                "Área (m²)",
                disabled=True,
                format="%.1f m²",
                help="Superficie total encerrada por el polígono"
            ),
            "calidad_sugerida": st.column_config.TextColumn(
                "Calidad Sugerida",
                help="Resolución recomendada por el sistema según el área de la geometría",
                disabled=True,
                width="medium"
            ),
            "resolucion_m_px": st.column_config.NumberColumn(
                "Resolución (m/px)",
                help="Tamaño de píxel en metros (Personalizable: Muy Alta 0.25, Alta 0.50, Estándar 1.00, Normal 2.00, Panorámica 4.00 o manual)",
                min_value=0.1,
                max_value=20.0,
                step=0.25,
                format="%.2f m/px",
                required=True,
                width="medium"
            ),
            "nombre_archivo": st.column_config.TextColumn(
                "Nombre Base Archivo",
                help="Nombre que recibirán los archivos .tif y .tfw",
                required=True,
                width="large"
            ),
            "ancho_m": st.column_config.NumberColumn("Ancho (m)", disabled=True, format="%.1f m"),
            "alto_m": st.column_config.NumberColumn("Alto (m)", disabled=True, format="%.1f m"),
            "num_vertices": st.column_config.NumberColumn("Vértices", disabled=True),
            "bounds": None
        }

        column_order = [
            "incluir", "id", "capa",
            "area_m2", "calidad_sugerida", "resolucion_m_px",
            "nombre_archivo", "ancho_m", "alto_m", "num_vertices"
        ]

        edited_df = st.data_editor(
            active_df,
            column_config=column_config,
            column_order=column_order,
            hide_index=True,
            width="stretch",
            num_rows="fixed",
            key=editor_widget_key
        )
        _persist_df_overrides(edited_df)

        selected_rows = edited_df[edited_df["incluir"] == True].to_dict("records")
        if len(selected_rows) == 0:
            st.warning("⚠️ No has seleccionado ningún polígono para descargar. Marca las casillas en la tabla o pulsa '✅ Seleccionar todo'.")
        else:
            st.info(f"📍 **{len(selected_rows)}** polígono(s) seleccionado(s) listos para descargar.")

            # Diagnóstico de resolución y aviso preventivo para ámbitos extensos
            large_polys = []
            for r in selected_rows:
                r_b = r["bounds"]
                r_res = float(r["resolucion_m_px"])
                r_dx = (r_b[2] - r_b[0]) * buffer_pct
                r_dy = (r_b[3] - r_b[1]) * buffer_pct
                r_wm = (r_b[2] - r_b[0]) + 2 * r_dx
                r_hm = (r_b[3] - r_b[1]) + 2 * r_dy
                req_w_px = r_wm / r_res
                req_h_px = r_hm / r_res

                if req_w_px > 4000 or req_h_px > 4000:
                    large_polys.append({
                        "nombre": r["nombre_archivo"],
                        "wm": r_wm,
                        "hm": r_hm,
                        "w_px": int(req_w_px),
                        "h_px": int(req_h_px),
                        "res": r_res
                    })

            if large_polys:
                if "ajustar" in large_area_mode.lower():
                    st.warning(
                        f"⚠️ **Aviso de Resolución en Áreas Extensas ({len(large_polys)} polígono(s) superan 4.000 px):**\n\n"
                        f"Al estar activa la opción *'Ajustar a 4000 px'*, el servidor limitará el tamaño y reducirá la resolución de celda para no sobrepasar el límite. "
                        f"👉 Para mantener tu resolución exacta sin perder nitidez, selecciona en el menú lateral **'Dividir en mosaico'** o **'Unir en una sola imagen'**."
                    )
                elif "unir" in large_area_mode.lower() or "cosido" in large_area_mode.lower():
                    st.success(
                        f"🖼️ **Resolución Exacta Preservada ({len(large_polys)} polígono(s) extensos):** "
                        f"Se descargarán en cuadrícula de teselas a resolución nativa y se ensamblarán automáticamente en memoria en **un único archivo .tif continuo** por polígono."
                    )
                else:
                    st.success(
                        f"🧩 **Resolución Exacta Preservada ({len(large_polys)} polígono(s) extensos):** "
                        f"Se dividirán automáticamente en teselas de máx. 4.000 px garantizando la resolución solicitada. Se insertan juntas en 1 paso en AutoCAD con `_MAPIINSERT`."
                    )

        # Opción de conveniencia para áreas extensas
        has_any_multi = False
        for r in selected_rows:
            r_b = r["bounds"]
            r_res = float(r["resolucion_m_px"])
            r_dx = (r_b[2] - r_b[0]) * buffer_pct
            r_dy = (r_b[3] - r_b[1]) * buffer_pct
            if ((r_b[2] - r_b[0]) + 2 * r_dx) / r_res > 4000 or ((r_b[3] - r_b[1]) + 2 * r_dy) / r_res > 4000:
                has_any_multi = True
                break

        auto_include_stitched = False
        if has_any_multi and ("dividir" in large_area_mode.lower() or "teselas" in large_area_mode.lower()):
            auto_include_stitched = st.checkbox(
                "📦 Incluir de una vez ambas opciones en el ZIP (teselas separadas + imagen unida)",
                value=False,
                help="Añade automáticamente al archivo ZIP tanto las teselas divididas como una copia de la imagen completamente unida a la resolución exacta configurada."
            )

        # ------------------------------------------------------------------------------
        # BOTÓN DE DESCARGA WMS / SATÉLITE
        # ------------------------------------------------------------------------------
        st.write("")
        btn_process = st.button(
            f"🚀 Descargar Cartografía ({service_info['badge']}) y Generar Georreferenciación",
            type="primary",
            width="stretch",
            disabled=(len(selected_rows) == 0)
        )

        if btn_process:
            if selected_service_key == "custom":
                if not wms_url.strip():
                    st.error("⚠️ Debes introducir la URL de tu servidor WMS en la barra lateral para continuar.")
                    st.stop()
                if not wms_layer.strip():
                    st.error("⚠️ Debes introducir el identificador técnico de la capa (Layer) en la barra lateral.")
                    st.stop()

            st.session_state["processed_zip_data"] = None
            st.session_state["processed_summary"] = []
            st.session_state["stitched_zip_data"] = None
            st.session_state["cached_mosaic_data"] = None

            # Pre-calcular el plan de descarga para conocer el total exacto de imágenes/teselas a descargar
            planned_downloads = []
            is_stitch_mode_global = ("unir" in large_area_mode.lower()) or ("cosido" in large_area_mode.lower())
            is_tiled_mode_global = ("dividir" in large_area_mode.lower()) or ("teselas" in large_area_mode.lower())

            for r in selected_rows:
                r_bounds = r["bounds"]
                r_pixel_size = float(r["resolucion_m_px"])
                if is_stitch_mode_global or is_tiled_mode_global:
                    r_jobs = compute_tiled_georeferencing(
                        bounds=r_bounds,
                        buffer_pct=buffer_pct,
                        pixel_size=r_pixel_size,
                        max_tile_side=4000
                    )
                else:
                    r_job = compute_georeferencing_parameters(
                        bounds=r_bounds,
                        buffer_pct=buffer_pct,
                        pixel_size=r_pixel_size,
                        max_pixels_lado=max_pixels_lado,
                        max_pixels_totales=max_pixels_totales
                    )
                    r_jobs = [r_job]
                planned_downloads.append(r_jobs)

            total_tiles_to_download = max(1, sum(len(j_list) for j_list in planned_downloads))
            completed_tiles = 0

            progress_bar = st.progress(0.0, text=f"📥 Preparando descarga: 0% (0/{total_tiles_to_download} imágenes)")
            status_text = st.empty()
            log_expander = st.expander("📝 Detalle del procesamiento en tiempo real", expanded=True)

            session = create_resilient_session(timeout=35)
            zip_buffer = io.BytesIO()

            success_count = 0
            summary_log = []
            used_names = set()
            total_count = len(selected_rows)
            cached_mosaic_polygons = []
            downloaded_rasters_for_scr = []

            base_dxf_stem = os.path.splitext(sanitize_filename(dxf_display_name))[0]
            if not base_dxf_stem:
                base_dxf_stem = "proyecto"

            with zipfile.ZipFile(zip_buffer, "w", zipfile.ZIP_DEFLATED) as zf:
                # Si las geometrías fueron dibujadas en el mapa o provienen de KML/KMZ, exportar vector CAD complementario
                pts_map = {p["id"]: p.get("pts", []) for p in extracted_polygons}
                polys_for_dxf = []
                for r in selected_rows:
                    r_pts = pts_map.get(r["id"], [])
                    if r_pts:
                        polys_for_dxf.append({
                            "capa": r.get("capa", "0"),
                            "pts": r_pts
                        })

                if is_vector_exportable and polys_for_dxf:
                    try:
                        dxf_vector_bytes = export_polygons_to_dxf(polys_for_dxf)
                        zf.writestr(f"vector_{base_dxf_stem}.dxf", dxf_vector_bytes)
                        log_expander.info(f"📐 Archivo CAD vectorial incluido en el ZIP: `vector_{base_dxf_stem}.dxf` ({len(polys_for_dxf)} polígono(s) cerrados).")
                    except Exception as dxf_err:
                        log_expander.warning(f"⚠️ No se pudo generar vector DXF complementario: {dxf_err}")

                for idx, row in enumerate(selected_rows):
                    clean_base = sanitize_filename(row["nombre_archivo"])
                    if hist_epoch_suffix and hist_epoch_suffix.lower() not in clean_base.lower():
                        clean_base = f"{clean_base}_{sanitize_filename(hist_epoch_suffix)}"
                    pixel_size = float(row["resolucion_m_px"])
                    bounds = row["bounds"]

                    tile_jobs = planned_downloads[idx]
                    is_stitch_mode = is_stitch_mode_global
                    is_tiled_mode = is_tiled_mode_global

                    row_mosaic_cache = {
                        "clean_base": clean_base,
                        "bounds": bounds,
                        "pixel_size": pixel_size,
                        "tile_jobs": tile_jobs,
                        "tiles_data": [],
                        "is_multi_tile": len(tile_jobs) > 1
                    }

                    # MODO UNIR EN UNA SOLA IMAGEN (Si son varias teselas y el usuario solicitó coser)
                    if is_stitch_mode and len(tile_jobs) > 1:
                        tot_w = tile_jobs[0]["total_grid_w"]
                        tot_h = tile_jobs[0]["total_grid_h"]
                        full_bbox = tile_jobs[0]["full_bbox_buf"]
                        full_w_m = tile_jobs[0]["full_width_m"]
                        full_h_m = tile_jobs[0]["full_height_m"]

                        # Protección de memoria en servidor / nube (límite 64 MP)
                        if tot_w * tot_h > 64_000_000:
                            log_expander.warning(
                                f"ℹ️ [{clean_base}] El ámbito ({tot_w} × {tot_h} px = {int(tot_w*tot_h/1e6)} MP) es demasiado grande para ensamblado en memoria continua sin colapsar el servidor. "
                                f"Se guardan automáticamente las {len(tile_jobs)} teselas individuales a {pixel_size:.2f} m/px (se insertan juntas en AutoCAD con _MAPIINSERT sin consumir memoria)."
                            )
                            # Caer a modo teselas individuales seguras
                            for job in tile_jobs:
                                suffix = job.get("tile_suffix", "")
                                final_name = f"{clean_base}{suffix}"
                                counter = 1
                                while final_name in used_names:
                                    final_name = f"{clean_base}{suffix}_{counter}"
                                    counter += 1
                                used_names.add(final_name)
                                pct_curr = min(100, int(round((completed_tiles / total_tiles_to_download) * 100)))
                                status_text.markdown(f"⏳ **Descargando [{pct_curr}%] ({completed_tiles + 1}/{total_tiles_to_download}):** `{final_name}.tif` ({job['ancho_px']} × {job['alto_px']} px a {pixel_size:.2f} m/px)...")
                                try:
                                    if service_info.get("type") == "xyz":
                                        sub_bytes = fetch_xyz_ortho(session=session, tile_url_template=service_info["url"], crs_str=crs_str, bbox_buf=job["bbox_buf"], ancho_px=job["ancho_px"], alto_px=job["alto_px"], allow_zoom_stepdown=bool(service_info.get("allow_zoom_stepdown", False)))
                                    else:
                                        sub_bytes = fetch_wms_ortho(session=session, wms_url=wms_url, wms_layer=wms_layer, crs_str=crs_str, bbox_buf=job["bbox_buf"], ancho_px=job["ancho_px"], alto_px=job["alto_px"])
                                    zf.writestr(f"{final_name}.tif", sub_bytes)
                                    zf.writestr(f"{final_name}.tfw", job["tfw_content"].encode("utf-8"))
                                    downloaded_rasters_for_scr.append({'name': final_name, 'minx': job['bbox_buf'][0], 'miny': job['bbox_buf'][1], 'scale': abs(job['pixel_x'])})
                                    s_kb = len(sub_bytes) / 1024.0
                                    summary_log.append({"Archivo": final_name, "Servicio": service_info["badge"], "Dimensiones (px)": f"{job['ancho_px']} × {job['alto_px']}", "Extensión (m)": f"{job['width_m']:.1f} × {job['height_m']:.1f}", "Resolución Real": f"{abs(job['pixel_x']):.3f} m/px", "Estado": "Descargado", "Detalle": f"{s_kb:.1f} KB"})
                                    success_count += 1
                                except Exception as err:
                                    log_expander.error(f"❌ [{final_name}] Error: {err}")
                                completed_tiles += 1
                                pct_done = min(100, int(round((completed_tiles / total_tiles_to_download) * 100)))
                                frac_done = min(1.0, completed_tiles / total_tiles_to_download)
                                progress_bar.progress(frac_done, text=f"📥 Progreso de descarga: {pct_done}% completado ({completed_tiles}/{total_tiles_to_download} imágenes)")
                            continue

                        status_text.markdown(
                            f"⏳ **Descargando y ensamblando [{idx + 1}/{total_count}] ({service_info['badge']}):** `{clean_base}.tif` "
                            f"({tot_w} × {tot_h} px en {len(tile_jobs)} teselas a {pixel_size:.2f} m/px)..."
                        )

                        master_canvas = Image.new("RGB", (tot_w, tot_h), (255, 255, 255))
                        sub_errors = []

                        for t_idx, job in enumerate(tile_jobs):
                            pct_curr = min(100, int(round((completed_tiles / total_tiles_to_download) * 100)))
                            status_text.markdown(
                                f"⏳ **Descargando [{pct_curr}%] - Tesela [{t_idx + 1}/{len(tile_jobs)}] ({completed_tiles + 1}/{total_tiles_to_download}) de `{clean_base}` ({service_info['badge']}):** "
                                f"({job['ancho_px']} × {job['alto_px']} px)..."
                            )
                            try:
                                if service_info.get("type") == "xyz":
                                    sub_bytes = fetch_xyz_ortho(
                                        session=session,
                                        tile_url_template=service_info["url"],
                                        crs_str=crs_str,
                                        bbox_buf=job["bbox_buf"],
                                        ancho_px=job["ancho_px"],
                                        alto_px=job["alto_px"],
                                        allow_zoom_stepdown=bool(service_info.get("allow_zoom_stepdown", False)),
                                    )
                                else:
                                    sub_bytes = fetch_wms_ortho(
                                        session=session,
                                        wms_url=wms_url,
                                        wms_layer=wms_layer,
                                        crs_str=crs_str,
                                        bbox_buf=job["bbox_buf"],
                                        ancho_px=job["ancho_px"],
                                        alto_px=job["alto_px"]
                                    )
                                sub_img = Image.open(io.BytesIO(sub_bytes)).convert("RGB")
                                master_canvas.paste(sub_img, (job["offset_x_px"], job["offset_y_px"]))
                            except Exception as sub_err:
                                sub_errors.append(f"Tesela {t_idx + 1}: {sub_err}")
                            completed_tiles += 1
                            pct_done = min(100, int(round((completed_tiles / total_tiles_to_download) * 100)))
                            frac_done = min(1.0, completed_tiles / total_tiles_to_download)
                            progress_bar.progress(frac_done, text=f"📥 Progreso de descarga: {pct_done}% completado ({completed_tiles}/{total_tiles_to_download} imágenes)")

                        if sub_errors:
                            err_msg = "; ".join(sub_errors)
                            log_expander.error(f"❌ [{clean_base}] Fallo al descargar subteselas: {err_msg}")
                            summary_log.append({
                                "Archivo": clean_base,
                                "Servicio": service_info["badge"],
                                "Dimensiones (px)": f"{tot_w} × {tot_h}",
                                "Extensión (m)": f"{full_w_m:.1f} × {full_h_m:.1f}",
                                "Resolución Real": "-",
                                "Estado": "Error",
                                "Detalle": err_msg
                            })
                        else:
                            out_tif = io.BytesIO()
                            master_canvas.save(out_tif, format="TIFF", compression="tiff_deflate")
                            stitched_bytes = out_tif.getvalue()

                            pix_x = full_w_m / tot_w
                            pix_y = - (full_h_m / tot_h)
                            x_c = full_bbox[0] + (pix_x / 2.0)
                            y_c = full_bbox[3] + (pix_y / 2.0)
                            master_tfw = (
                                f"{pix_x:.10f}\n"
                                f"0.0000000000\n"
                                f"0.0000000000\n"
                                f"{pix_y:.10f}\n"
                                f"{x_c:.10f}\n"
                                f"{y_c:.10f}\n"
                            )

                            final_name = clean_base
                            counter = 1
                            while final_name in used_names:
                                final_name = f"{clean_base}_{counter}"
                                counter += 1
                            used_names.add(final_name)

                            zf.writestr(f"{final_name}.tif", stitched_bytes)
                            zf.writestr(f"{final_name}.tfw", master_tfw.encode("utf-8"))
                            downloaded_rasters_for_scr.append({'name': final_name, 'minx': full_bbox[0], 'miny': full_bbox[1], 'scale': abs(pix_x)})

                            size_mb = len(stitched_bytes) / (1024.0 * 1024.0)
                            log_expander.success(
                                f"✅ [{final_name}] Imagen cosida continua generada ({tot_w} × {tot_h} px, "
                                f"{len(tile_jobs)} teselas ensambladas, {size_mb:.2f} MB, res exacta: {abs(pix_x):.3f} m/px)"
                            )

                            summary_log.append({
                                "Archivo": final_name,
                                "Servicio": service_info["badge"],
                                "Dimensiones (px)": f"{tot_w} × {tot_h}",
                                "Extensión (m)": f"{full_w_m:.1f} × {full_h_m:.1f}",
                                "Resolución Real": f"{abs(pix_x):.3f} m/px",
                                "Estado": "Descargado (Cosido)",
                                "Detalle": f"{size_mb:.2f} MB ({len(tile_jobs)} teselas)"
                            })
                            success_count += 1

                    # MODO TESELAS INDIVIDUALES O IMAGEN ÚNICA (<= 4000 px o Ajustada)
                    else:
                        for job in tile_jobs:
                            suffix = job.get("tile_suffix", "")
                            final_name = f"{clean_base}{suffix}"
                            
                            counter = 1
                            while final_name in used_names:
                                final_name = f"{clean_base}{suffix}_{counter}"
                                counter += 1
                            used_names.add(final_name)

                            pct_curr = min(100, int(round((completed_tiles / total_tiles_to_download) * 100)))
                            status_text.markdown(
                                f"⏳ **Descargando [{pct_curr}%] ({completed_tiles + 1}/{total_tiles_to_download}) ({service_info['badge']}):** `{final_name}.tif` "
                                f"({job['ancho_px']} × {job['alto_px']} px, res: {abs(job['pixel_x']):.2f} m/px)..."
                            )

                            try:
                                if service_info.get("type") == "xyz":
                                    img_bytes = fetch_xyz_ortho(
                                        session=session,
                                        tile_url_template=service_info["url"],
                                        crs_str=crs_str,
                                        bbox_buf=job["bbox_buf"],
                                        ancho_px=job["ancho_px"],
                                        alto_px=job["alto_px"],
                                        allow_zoom_stepdown=bool(service_info.get("allow_zoom_stepdown", False)),
                                    )
                                else:
                                    img_bytes = fetch_wms_ortho(
                                        session=session,
                                        wms_url=wms_url,
                                        wms_layer=wms_layer,
                                        crs_str=crs_str,
                                        bbox_buf=job["bbox_buf"],
                                        ancho_px=job["ancho_px"],
                                        alto_px=job["alto_px"]
                                    )

                                zf.writestr(f"{final_name}.tif", img_bytes)
                                zf.writestr(f"{final_name}.tfw", job["tfw_content"].encode("utf-8"))
                                downloaded_rasters_for_scr.append({'name': final_name, 'minx': job['bbox_buf'][0], 'miny': job['bbox_buf'][1], 'scale': abs(job['pixel_x'])})

                                row_mosaic_cache["tiles_data"].append({
                                    "job": job,
                                    "img_bytes": img_bytes,
                                    "final_name": final_name
                                })

                                size_kb = len(img_bytes) / 1024.0
                                scaled_note = " (ajustado al límite del IGN)" if job.get("scaled", False) else ""
                                log_expander.success(
                                    f"✅ [{final_name}] Descargado ({job['ancho_px']} × {job['alto_px']} px, "
                                    f"{size_kb:.1f} KB, res: {abs(job['pixel_x']):.3f} m/px){scaled_note}"
                                )

                                summary_log.append({
                                    "Archivo": final_name,
                                    "Servicio": service_info["badge"],
                                    "Dimensiones (px)": f"{job['ancho_px']} × {job['alto_px']}",
                                    "Extensión (m)": f"{job['width_m']:.1f} × {job['height_m']:.1f}",
                                    "Resolución Real": f"{abs(job['pixel_x']):.3f} m/px",
                                    "Estado": "Descargado",
                                    "Detalle": f"{size_kb:.1f} KB"
                                })
                                success_count += 1

                            except Exception as err:
                                err_msg = str(err)
                                log_expander.error(f"❌ [{final_name}] Error: {err_msg}")
                                summary_log.append({
                                    "Archivo": final_name,
                                    "Servicio": service_info["badge"],
                                    "Dimensiones (px)": f"{job['ancho_px']} × {job['alto_px']}",
                                    "Extensión (m)": f"{job['width_m']:.1f} × {job['height_m']:.1f}",
                                    "Resolución Real": "-",
                                    "Estado": "Error",
                                    "Detalle": err_msg
                                })

                            completed_tiles += 1
                            pct_done = min(100, int(round((completed_tiles / total_tiles_to_download) * 100)))
                            frac_done = min(1.0, completed_tiles / total_tiles_to_download)
                            progress_bar.progress(frac_done, text=f"📥 Progreso de descarga: {pct_done}% completado ({completed_tiles}/{total_tiles_to_download} imágenes)")

                        # Si se marcó incluir también la versión unida de una vez en el ZIP
                        if auto_include_stitched and row_mosaic_cache["is_multi_tile"] and len(row_mosaic_cache["tiles_data"]) == len(tile_jobs):
                            try:
                                f_job = tile_jobs[0]
                                a_w, a_h = f_job["total_grid_w"], f_job["total_grid_h"]
                                m_canvas_auto = Image.new("RGB", (a_w, a_h), (255, 255, 255))
                                for td in row_mosaic_cache["tiles_data"]:
                                    jb = td["job"]
                                    sim = Image.open(io.BytesIO(td["img_bytes"])).convert("RGB")
                                    m_canvas_auto.paste(sim, (jb["offset_x_px"], jb["offset_y_px"]))

                                out_auto = io.BytesIO()
                                m_canvas_auto.save(out_auto, format="TIFF", compression="tiff_deflate")
                                auto_bytes = out_auto.getvalue()

                                p_x = f_job["full_width_m"] / a_w
                                p_y = - (f_job["full_height_m"] / a_h)
                                x_c = f_job["full_bbox_buf"][0] + (p_x / 2.0)
                                y_c = f_job["full_bbox_buf"][3] + (p_y / 2.0)
                                auto_tfw = (
                                    f"{p_x:.10f}\n"
                                    f"0.0000000000\n"
                                    f"0.0000000000\n"
                                    f"{p_y:.10f}\n"
                                    f"{x_c:.10f}\n"
                                    f"{y_c:.10f}\n"
                                )
                                auto_name = f"{clean_base}_unida"
                                zf.writestr(f"{auto_name}.tif", auto_bytes)
                                zf.writestr(f"{auto_name}.tfw", auto_tfw.encode("utf-8"))
                                downloaded_rasters_for_scr.append({'name': auto_name, 'minx': f_job['full_bbox_buf'][0], 'miny': f_job['full_bbox_buf'][1], 'scale': abs(p_x)})
                                auto_mb = len(auto_bytes) / (1024.0 * 1024.0)
                                log_expander.info(f"🧩 [{auto_name}] Versión unida añadida al ZIP ({a_w} × {a_h} px, {auto_mb:.2f} MB)")
                                summary_log.append({
                                    "Archivo": auto_name,
                                    "Servicio": service_info["badge"],
                                    "Dimensiones (px)": f"{a_w} × {a_h}",
                                    "Extensión (m)": f"{f_job['full_width_m']:.1f} × {f_job['full_height_m']:.1f}",
                                    "Resolución Real": f"{abs(p_x):.3f} m/px",
                                    "Estado": "Descargado (Unido en ZIP)",
                                    "Detalle": f"{auto_mb:.2f} MB"
                                })
                            except Exception as auto_err:
                                log_expander.warning(f"⚠️ No se pudo ensamblar versión unida automática: {auto_err}")

                    cached_mosaic_polygons.append(row_mosaic_cache)

                if downloaded_rasters_for_scr:
                    scr_lines = [
                        "; ==============================================================================",
                        "; SCRIPT DE INSERCIÓN AUTOMÁTICA EN AUTOCAD (TODAS LAS VERSIONES / LT / BRICSCAD)",
                        "; Generado automáticamente por PNOA-AutoCAD",
                        ";",
                        "; INSTRUCCIONES DE USO:",
                        "; 1. Descomprime TODO el contenido de este archivo ZIP en la MISMA carpeta donde",
                        ";    tienes guardado tu archivo de dibujo DWG.",
                        "; 2. En AutoCAD, escribe el comando SCRIPT y selecciona este archivo .scr,",
                        ";    o simplemente ARRASTRA este archivo .scr dentro de la ventana de dibujo.",
                        "; 3. Las imágenes se insertarán exactamente en sus coordenadas métricas reales.",
                        "; ==============================================================================",
                        "FILEDIA 0",
                        "CMDDIA 0",
                        "_TILEMODE 1",
                    ]
                    for dr in downloaded_rasters_for_scr:
                        fname = f"{dr['name']}.tif"
                        scr_lines.append(f"; --- Inserción de {fname} ---")
                        scr_lines.append(f"_-IMAGE _A \"{fname}\" {dr['minx']:.4f},{dr['miny']:.4f} {dr['scale']:.8f} 0")
                    scr_lines.extend([
                        "_ZOOM _E",
                        "FILEDIA 1",
                        "CMDDIA 1",
                        "; Fin del script",
                        ""
                    ])
                    zf.writestr("insercion_autocad.scr", "\r\n".join(scr_lines).encode("latin1", errors="replace"))

            progress_bar.progress(1.0, text="✅ Descarga 100% completada")
            status_text.empty()

            if success_count > 0:
                zip_buffer.seek(0)
                st.session_state["processed_zip_data"] = zip_buffer.getvalue()
                st.session_state["processed_zip_name"] = f"cartografia_{wms_tag}_{base_dxf_stem}.zip"
                st.session_state["processed_summary"] = summary_log
                st.session_state["is_vector_exportable"] = is_vector_exportable

                has_multi = any(p["is_multi_tile"] and len(p["tiles_data"]) > 1 for p in cached_mosaic_polygons)
                st.session_state["cached_mosaic_data"] = {
                    "polygons": cached_mosaic_polygons,
                    "has_multi_tiles": has_multi,
                    "base_stem": base_dxf_stem,
                    "service_badge": service_info["badge"],
                    "wms_tag": wms_tag,
                    "polys_for_dxf": polys_for_dxf
                }
            else:
                st.error("No se pudo descargar ninguna imagen cartográfica. Verifica la conectividad con el servicio WMS y las coordenadas.")

    # ----------------------------------------------------------------------------------
    # ENTREGA DE RESULTADOS: BOTÓN DE DESCARGA FINAL Y RESUMEN ESTRUCTURADO
    # ----------------------------------------------------------------------------------
    if st.session_state.get("processed_zip_data") is not None:
        st.markdown("---")
        st.markdown("### 📦 Descarga de Resultados y Entrega Georreferenciada")

        zip_bytes = len(st.session_state["processed_zip_data"])
        processed_items = st.session_state.get("processed_summary", [])
        success_count = sum(1 for item in processed_items if item.get("Estado") != "Error")

        # Tarjetas de resumen ejecutivo de entrega (KPIs)
        k1, k2, k3, k4 = st.columns(4)
        k1.metric("📦 Tamaño Paquete ZIP", format_file_size(zip_bytes))
        k2.metric("🖼️ Archivos Ráster", f"{success_count} par(es) .tif + .tfw")
        k3.metric("🌐 Sistema CRS", crs_str)
        k4.metric("🗺️ Servicio Cartográfico", service_info["badge"])

        if zip_bytes < 5000:
            st.warning("⚠️ **Tamaño muy reducido (< 5 KB):** Comprueba que el CRS y las coordenadas del plano DXF coincidan con la cobertura geográfica del servidor WMS.")

        st.success(f"🎉 **¡Paquete de georreferenciación ({service_info['badge']}) generado exitosamente!**")

        st.download_button(
            label=f"📥 Descargar Paquete ZIP para AutoCAD ({service_info['badge']} - {format_file_size(zip_bytes)})",
            data=st.session_state["processed_zip_data"],
            file_name=st.session_state["processed_zip_name"],
            mime="application/zip",
            width="stretch"
        )

        if st.session_state.get("is_vector_exportable"):
            st.info(
                "📐 **Incluye archivo CAD vectorial complementario:** "
                "El archivo `.zip` incluye `vector_*.dxf` con los contornos de las parcelas proyectados en las coordenadas oficiales de tu plano."
            )

        # Instrucciones organizadas en pestañas para AutoCAD
        with st.expander("📖 Guía de inserción en AutoCAD / Civil 3D y recorte por contorno", expanded=False):
            r_tab0, r_tab1, r_tab2, r_tab3 = st.tabs([
                "⚡ En 1 Clic con Script (.scr)",
                "🖥️ AutoCAD Map 3D / Civil 3D",
                "📐 AutoCAD Estándar / LT",
                "✂️ Recorte de Minutas (DELIMIMG)"
            ])
            with r_tab0:
                st.markdown("""
                **Inserción automática en 1 clic (Válida para todas las versiones de AutoCAD, AutoCAD LT, Civil 3D, BricsCAD y ZWCAD):**
                1. Descomprime todo el contenido del archivo `.zip` en la **misma carpeta** donde tienes guardado tu plano de AutoCAD (`.dwg`).
                2. Simplemente **arrastra el archivo `insercion_autocad.scr`** dentro de la ventana de dibujo de AutoCAD (o escribe el comando <span class="cad-kbd">SCRIPT</span> y selecciónalo).
                3. AutoCAD insertará automáticamente todas las ortofotos en sus coordenadas métricas reales exactas con su escala correspondiente y ejecutará un Zoom Extensión.
                """)
            with r_tab1:
                st.markdown("""
                **Inserción automática en coordenadas reales con `_MAPIINSERT`:**
                1. Descomprime el archivo `.zip` en la carpeta de tu proyecto.
                2. En AutoCAD Map 3D, Civil 3D o BricsCAD, ejecuta el comando <span class="cad-kbd">_MAPIINSERT</span> (o menú *Insertar* → *Imagen ráster*).
                3. Selecciona todos los archivos `.tif`.
                4. AutoCAD detectará automáticamente los archivos de calibración `.tfw` asociados e insertará las ortofotos en su **posición métrica exacta al milímetro**.
                """)
            with r_tab2:
                st.markdown("""
                **Inserción en AutoCAD Clásico / LT:**
                1. Ejecuta el comando <span class="cad-kbd">_IMAGEATTACH</span> (`ENLAZARIMG`).
                2. Selecciona el archivo `.tif`.
                3. Introduce el punto de inserción y escala indicados en el archivo `.tfw` o en la tabla resumen.
                """)
            with r_tab3:
                st.markdown("""
                **Recorte exacto por polilínea con `_IMAGECLIP` (`DELIMIMG`):**
                1. Ejecuta el comando <span class="cad-kbd">_IMAGECLIP</span> (o <span class="cad-kbd">DELIMIMG</span> en español).
                2. Selecciona el borde de la imagen ráster.
                3. Elige la opción **Nuevo contorno** (<span class="cad-kbd">N</span>).
                4. Elige **Seleccionar polilínea** (<span class="cad-kbd">S</span>) y haz clic sobre tu polilínea.
                5. AutoCAD ocultará las esquinas sobrantes al instante, manteniendo intacta la georreferenciación.
                """)

        if processed_items:
            st.write("")
            st.markdown("#### 📑 Resumen Detallado de Archivos Generados")
            summary_df = pd.DataFrame(processed_items)
            col_cfg = {
                "Archivo": st.column_config.TextColumn("Archivo Ráster", help="Nombre del archivo TIFF y calibración TFW"),
                "Servicio": st.column_config.TextColumn("Servicio"),
                "Dimensiones (px)": st.column_config.TextColumn("Dimensiones (px)"),
                "Extensión (m)": st.column_config.TextColumn("Extensión Terreno (m)"),
                "Resolución Real": st.column_config.TextColumn("Tamaño de Celda"),
                "Estado": st.column_config.TextColumn("Estado"),
                "Detalle": st.column_config.TextColumn("Tamaño / Teselas")
            }
            st.dataframe(summary_df, column_config=col_cfg, width="stretch", hide_index=True)

        # ------------------------------------------------------------------------------
        # SECCIÓN DINÁMICA: UNIR TESELAS APENAS SE GENERAN DIVIDIDAS
        # ------------------------------------------------------------------------------
        mosaic_cache = st.session_state.get("cached_mosaic_data")
        if mosaic_cache and mosaic_cache.get("has_multi_tiles"):
            stitch_res_val = 0.50
            if mosaic_cache.get("polygons"):
                stitch_res_val = mosaic_cache["polygons"][0].get("pixel_size", 0.50)
            stitch_res_str = f"{stitch_res_val:.2f} m/px"

            st.markdown("---")
            st.markdown("### 🧩 Unir Teselas en una Sola Imagen Continua")
            st.markdown(
                f"💡 **¿Prefieres tenerlas unidas en lugar de separadas?** "
                f"Las teselas ya se han generado y están listas en memoria a resolución exacta de **{stitch_res_str}**. "
                "Puedes mantenerlas separadas (descargando el ZIP de arriba) o pulsar el siguiente botón para "
                "**ensamblarlas al instante en una sola imagen continua** (usando los datos en memoria, sin esperar descargas de internet):"
            )

            col_btn, col_note = st.columns([1.6, 1.4])
            with col_btn:
                btn_stitch_now = st.button(
                    "🪄 Ensamblar teselas ahora en 1 sola imagen (.tif + .tfw)",
                    type="secondary",
                    width="stretch",
                    help=f"Cose todas las teselas contiguas en un único ráster continuo preservando el tamaño de celda exacto de {stitch_res_str}."
                )
            with col_note:
                st.caption("⚡ Ensamblado ultrarrápido en memoria RAM. No requiere volver a descargar nada del servidor IGN.")

            if btn_stitch_now:
                with st.spinner(f"Ensamblando teselas en memoria a resolución exacta ({stitch_res_str})..."):
                    stitch_error_msg = None
                    try:
                        stitched_zip_buf = io.BytesIO()
                        stitched_rasters_for_scr = []
                        with zipfile.ZipFile(stitched_zip_buf, "w", zipfile.ZIP_DEFLATED) as szf:
                            if st.session_state.get("is_vector_exportable") and mosaic_cache.get("polys_for_dxf"):
                                try:
                                    szf.writestr(f"vector_{mosaic_cache['base_stem']}.dxf", export_polygons_to_dxf(mosaic_cache["polys_for_dxf"]))
                                except Exception:
                                    pass

                            for poly_info in mosaic_cache["polygons"]:
                                if not poly_info["is_multi_tile"] or len(poly_info["tiles_data"]) <= 1:
                                    for td in poly_info["tiles_data"]:
                                        j = td["job"]
                                        szf.writestr(f"{poly_info['clean_base']}.tif", td["img_bytes"])
                                        szf.writestr(f"{poly_info['clean_base']}.tfw", j["tfw_content"].encode("utf-8"))
                                        stitched_rasters_for_scr.append({'name': poly_info['clean_base'], 'minx': j['bbox_buf'][0], 'miny': j['bbox_buf'][1], 'scale': abs(j['pixel_x'])})
                                    continue

                                first_job = poly_info["tile_jobs"][0]
                                tot_w = first_job["total_grid_w"]
                                tot_h = first_job["total_grid_h"]
                                full_bbox = first_job["full_bbox_buf"]
                                full_w_m = first_job["full_width_m"]
                                full_h_m = first_job["full_height_m"]

                                if tot_w * tot_h > 64_000_000:
                                    stitch_error_msg = f"La imagen unida tendría {tot_w} × {tot_h} px ({int(tot_w*tot_h/1e6)} MP) y supera la capacidad de memoria del servidor. Utiliza las teselas separadas en AutoCAD con _MAPIINSERT."
                                    break

                                m_canvas = Image.new("RGB", (tot_w, tot_h), (255, 255, 255))
                                for td in poly_info["tiles_data"]:
                                    j = td["job"]
                                    s_img = Image.open(io.BytesIO(td["img_bytes"])).convert("RGB")
                                    m_canvas.paste(s_img, (j["offset_x_px"], j["offset_y_px"]))

                                out_tif_bytes = io.BytesIO()
                                m_canvas.save(out_tif_bytes, format="TIFF", compression="tiff_deflate")
                                s_bytes = out_tif_bytes.getvalue()

                                pix_x = full_w_m / tot_w
                                pix_y = - (full_h_m / tot_h)
                                x_c = full_bbox[0] + (pix_x / 2.0)
                                y_c = full_bbox[3] + (pix_y / 2.0)
                                m_tfw = (
                                    f"{pix_x:.10f}\n"
                                    f"0.0000000000\n"
                                    f"0.0000000000\n"
                                    f"{pix_y:.10f}\n"
                                    f"{x_c:.10f}\n"
                                    f"{y_c:.10f}\n"
                                )

                                stitched_name = f"{poly_info['clean_base']}_unida"
                                szf.writestr(f"{stitched_name}.tif", s_bytes)
                                szf.writestr(f"{stitched_name}.tfw", m_tfw.encode("utf-8"))
                                stitched_rasters_for_scr.append({'name': stitched_name, 'minx': full_bbox[0], 'miny': full_bbox[1], 'scale': abs(pix_x)})

                            if stitched_rasters_for_scr:
                                scr_lines_s = [
                                    "; ==============================================================================",
                                    "; SCRIPT DE INSERCIÓN AUTOMÁTICA EN AUTOCAD (IMAGEN UNIDA)",
                                    "; Generado automáticamente por PNOA-AutoCAD",
                                    ";",
                                    "; INSTRUCCIONES DE USO:",
                                    "; 1. Descomprime este archivo en la misma carpeta del archivo DWG.",
                                    "; 2. Arrastra este archivo .scr dentro de la ventana de AutoCAD o ejecuta SCRIPT.",
                                    "; ==============================================================================",
                                    "FILEDIA 0",
                                    "CMDDIA 0",
                                    "_TILEMODE 1",
                                ]
                                for dr in stitched_rasters_for_scr:
                                    fname = f"{dr['name']}.tif"
                                    scr_lines_s.append(f"; --- Inserción de {fname} ---")
                                    scr_lines_s.append(f"_-IMAGE _A \"{fname}\" {dr['minx']:.4f},{dr['miny']:.4f} {dr['scale']:.8f} 0")
                                scr_lines_s.extend([
                                    "_ZOOM _E",
                                    "FILEDIA 1",
                                    "CMDDIA 1",
                                    "; Fin del script",
                                    ""
                                ])
                                szf.writestr("insercion_autocad.scr", "\r\n".join(scr_lines_s).encode("latin1", errors="replace"))

                        if not stitch_error_msg:
                            stitched_zip_buf.seek(0)
                            st.session_state["stitched_zip_data"] = stitched_zip_buf.getvalue()
                            st.session_state["stitched_zip_name"] = f"cartografia_{mosaic_cache['wms_tag']}_{mosaic_cache['base_stem']}_UNIDA.zip"
                    except Exception as e_st:
                        stitch_error_msg = str(e_st)

                    if stitch_error_msg:
                        st.error(f"❌ {stitch_error_msg}")

        if st.session_state.get("stitched_zip_data") is not None:
            st.markdown("---")
            stitched_bytes = len(st.session_state["stitched_zip_data"])
            stitch_res_val = 0.50
            if mosaic_cache and mosaic_cache.get("polygons"):
                stitch_res_val = mosaic_cache["polygons"][0].get("pixel_size", 0.50)
            stitch_res_str = f"{stitch_res_val:.2f} m/px"
            st.success(f"🎉 **¡Imagen unida generada con éxito a resolución nativa ({stitch_res_str})!** Paquete listo ({format_file_size(stitched_bytes)}):")
            st.download_button(
                label=f"📥 Descargar Paquete con Imagen UNIDA (.tif + .tfw - {format_file_size(stitched_bytes)})",
                data=st.session_state["stitched_zip_data"],
                file_name=st.session_state["stitched_zip_name"],
                mime="application/zip",
                width="stretch",
                type="primary"
            )

    # Pie de página
    st.markdown("---")
    st.markdown("""
    <div style="text-align: center; color: #94a3b8; font-size: 0.85rem; padding: 1.5rem 0; border-top: 1px solid #334155; margin-top: 2rem;">
        <strong style="color: #38bdf8;">AutoCAD PNOA OrthoExtractor</strong> | Integración WMS INSPIRE del Instituto Geográfico Nacional (IGN España)<br>
        Herramienta de automatización SIG para topografía, ingeniería civil y arquitectura.
    </div>
    """, unsafe_allow_html=True)


# --------------------------------------------------------------------------------------
# PUNTO DE ENTRADA PRINCIPAL
# --------------------------------------------------------------------------------------
render_ui()
