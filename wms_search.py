"""
========================================================================================
Módulo: wms_search.py
Buscador de servicios WMS "estilo Google" SIN inteligencia artificial.

Consulta en paralelo catálogos oficiales abiertos (sin claves), verifica cada servidor en
vivo con GetCapabilities y devuelve solo WMS que responden, con la capa exacta, si admiten
el EPSG del proyecto y si cubren la zona.

Ámbito prioritario: España, Portugal, Suecia, Colombia, Australia y Offshore.

Fuentes:
  - Catálogo curado local de la app (wms_bot.WMS_DATABASE + comunidad).
  - Índice de imágenes de OpenStreetMap (editor-layer-index): ~870 WMS con su polígono.
  - GeoNetwork 4 (API Elasticsearch): SNIG (PT), Geodataportalen (SE), Geoscience Australia,
    EMODnet (offshore europeo).
  - CSW 2.0.2: IDEE INSPIRE (ES), AODN (offshore Australia).
  - data.europa.eu (ES/PT/SE), data.gov.au (CKAN), datos.gov.co (Socrata).
  - Directorios ArcGIS REST: IGAC, SGC, ANH, IDECA (CO); DGRM (PT, espacio marítimo).
  - Servidores semilla con búsqueda a nivel de capa: EMODnet, GEBCO, Marine Regions,
    SGU (SE), Geoscience Australia (batimetría), DGT (PT).
========================================================================================
"""

import ipaddress
import json
import math
import re
import socket
import tempfile
import threading
import time
import unicodedata
import concurrent.futures as cf
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Set, Tuple
from urllib.parse import urljoin, urlparse, parse_qs

import requests
import urllib3

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

USER_AGENT = "GeoRasterCAD-WMS-Search/1.0"
CACHE_DIR = Path(tempfile.gettempdir()) / "georaster_wms_cache"
CACHE_DIR.mkdir(parents=True, exist_ok=True)

SOURCE_TIMEOUT = 7.0      # segundos máximos por fuente de búsqueda
VERIFY_TIMEOUT = 8.0      # segundos máximos para verificar servidores (GetCapabilities)
MAX_VERIFY = 16           # servidores candidatos que se verifican en vivo por búsqueda

BBox = Tuple[float, float, float, float]  # (lon_min, lat_min, lon_max, lat_max)


# ======================================================================================
# 1. CACHÉ (memoria + disco)
# ======================================================================================
_MEM: Dict[str, Tuple[float, Any]] = {}
_MEM_LOCK = threading.Lock()


def _cache_get(key: str) -> Any:
    with _MEM_LOCK:
        hit = _MEM.get(key)
        if hit and hit[0] > time.time():
            return hit[1]
    return None


def _cache_set(key: str, value: Any, ttl: float) -> None:
    with _MEM_LOCK:
        _MEM[key] = (time.time() + ttl, value)
        if len(_MEM) > 3000:  # poda sencilla
            now = time.time()
            for k in [k for k, v in _MEM.items() if v[0] < now][:1500]:
                _MEM.pop(k, None)


def _disk_load(name: str, max_age: float) -> Any:
    p = CACHE_DIR / name
    try:
        if p.exists() and (time.time() - p.stat().st_mtime) < max_age:
            return json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        pass
    return None


def _disk_save(name: str, data: Any) -> None:
    try:
        tmp = CACHE_DIR / (name + ".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        tmp.replace(CACHE_DIR / name)
    except Exception:
        pass


# ======================================================================================
# 2. SEGURIDAD: solo URLs públicas (anti-SSRF)
# ======================================================================================
def is_public_http_url(url: str) -> bool:
    """
    True solo si la URL es http(s) y su host resuelve exclusivamente a IPs públicas.
    Evita que el servidor de la app consulte direcciones internas (127.0.0.1, 10.x, 192.168.x,
    169.254.169.254 de metadatos cloud, etc.) a partir de URLs que vienen de catálogos externos.
    """
    try:
        p = urlparse(url)
        if p.scheme not in ("http", "https") or not p.hostname:
            return False
        host = p.hostname
        cached = _cache_get("pub:" + host)
        if cached is not None:
            return cached
        port = p.port or (443 if p.scheme == "https" else 80)
        infos = socket.getaddrinfo(host, port, proto=socket.IPPROTO_TCP)
        ok = bool(infos)
        for info in infos:
            ip = ipaddress.ip_address(info[4][0])
            if (ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_multicast
                    or ip.is_reserved or ip.is_unspecified):
                ok = False
                break
        _cache_set("pub:" + host, ok, 600)
        return ok
    except Exception:
        return False


def _http(method: str, url: str, timeout: float = SOURCE_TIMEOUT, **kw) -> requests.Response:
    """
    Petición HTTP segura: comprueba que cada URL (incluidas las redirecciones) sea pública.
    Si el certificado SSL del servidor es inválido (frecuente en geoportales públicos) se
    reintenta sin verificar: solo se leen metadatos públicos, nunca se envían credenciales.
    """
    headers = {"User-Agent": USER_AGENT, **kw.pop("headers", {})}
    current = url
    for _ in range(4):
        if not is_public_http_url(current):
            raise ValueError(f"URL no pública bloqueada: {current}")
        try:
            resp = requests.request(method, current, headers=headers, timeout=timeout,
                                    allow_redirects=False, **kw)
        except requests.exceptions.SSLError:
            resp = requests.request(method, current, headers=headers, timeout=timeout,
                                    allow_redirects=False, verify=False, **kw)
        if resp.is_redirect or resp.status_code in (301, 302, 303, 307, 308):
            loc = resp.headers.get("Location")
            if not loc:
                return resp
            current = urljoin(current, loc)
            if resp.status_code == 303:
                method = "GET"
                kw = {k: v for k, v in kw.items() if k == "params"}
            if "?" in current:
                kw.pop("params", None)  # la redirección ya trae su propia query
            continue
        return resp
    raise ValueError("Demasiadas redirecciones")


# ======================================================================================
# 3. TEXTO, TEMAS (multilingüe ES/EN/PT/SV) Y PAÍSES
# ======================================================================================
def norm(text: Any) -> str:
    """minúsculas, sin acentos, solo [a-z0-9 ] (å/ä/ö -> a/a/o)."""
    if not text:
        return ""
    t = unicodedata.normalize("NFKD", str(text)).encode("ascii", "ignore").decode("ascii").lower()
    return re.sub(r"\s+", " ", re.sub(r"[^a-z0-9]+", " ", t)).strip()


def _split_identifier(s: str) -> str:
    """'Amenaza_Sismica/MapaRiesgo' -> 'amenaza sismica mapa riesgo'."""
    s = re.sub(r"([a-z])([A-Z])", r"\1 \2", str(s))
    return norm(s.replace("_", " ").replace("/", " ").replace("-", " "))


STOPWORDS = {
    "de", "del", "la", "las", "el", "los", "en", "y", "e", "o", "u", "a", "al", "con", "para", "por",
    "un", "una", "unos", "unas", "que", "se", "su", "sus", "mi", "mis", "lo", "the", "of", "and", "in",
    "for", "da", "do", "das", "dos", "och", "i", "pa", "av", "wms", "wmts", "capa", "capas", "servicio",
    "servicios", "servidor", "mapa", "mapas", "quiero", "busco", "buscar", "necesito", "dame", "hay",
    "zona", "mi", "plano", "proyecto", "layer", "layers", "map", "service", "sobre", "como", "donde",
    "oficial", "oficiales", "datos", "data", "informacion", "geografica", "web", "online", "gratis",
    "cerca", "alrededor", "area", "aqui", "este", "esta", "esto",
}

# Cada tema: alias de entrada (lo que puede escribir el usuario) y términos de búsqueda por idioma.
THEMES: Dict[str, Dict[str, List[str]]] = {
    "ortofoto": {
        "alias": ["ortofoto", "ortofotos", "ortoimagen", "ortoimagenes", "ortofotografia", "orto", "fotografia aerea",
                  "foto aerea", "imagen aerea", "aerea", "satelite", "satelital", "orthophoto", "orthophotos",
                  "orthoimagery", "orthoimage", "ortho", "imagery", "aerial", "ortofotomapa", "ortoimagens",
                  "flygbild", "flygbilder", "ortofoton", "pnoa", "vuelo"],
        "es": ["ortofoto", "ortoimagen", "ortofotografia", "imagen aerea"],
        "en": ["orthophoto", "orthoimagery", "aerial imagery", "imagery"],
        "pt": ["ortofoto", "ortofotos", "ortoimagens", "ortofotomapa"],
        "sv": ["ortofoto", "flygbild", "ortofoton"],
    },
    "catastro": {
        "alias": ["catastro", "catastral", "parcela", "parcelas", "parcelario", "predios", "predial", "cadastre",
                  "cadastral", "cadastro", "parcel", "parcels", "fastighet", "fastigheter", "fastighetskarta",
                  "lotes", "manzanas"],
        "es": ["catastro", "parcela catastral", "predios"],
        "en": ["cadastre", "cadastral parcels"],
        "pt": ["cadastro", "cadastral", "predial"],
        "sv": ["fastighet", "fastighetsindelning"],
    },
    "topografico": {
        "alias": ["topografico", "topografica", "topografia", "mapa base", "base topografica", "topographic", "topo",
                  "basemap", "topografisk", "terrangkarta", "mtn", "cartografia base", "cartografia basica"],
        "es": ["mapa topografico", "cartografia base", "topografico"],
        "en": ["topographic map", "basemap"],
        "pt": ["carta topografica", "cartografia"],
        "sv": ["topografisk", "terrangkarta"],
    },
    "elevacion": {
        "alias": ["curvas de nivel", "curvas", "isolineas", "mdt", "mde", "mds", "relieve", "elevacion", "elevaciones",
                  "altimetria", "altitud", "dem", "dtm", "dsm", "elevation", "contour", "contours", "hillshade",
                  "sombreado", "lidar", "hojd", "hojdmodell", "hojdkurvor", "terreno", "modelo digital"],
        "es": ["curvas de nivel", "modelo digital del terreno", "elevaciones", "relieve"],
        "en": ["elevation", "contours", "digital elevation model", "hillshade"],
        "pt": ["altimetria", "curvas de nivel", "modelo digital do terreno"],
        "sv": ["hojdmodell", "hojdkurvor", "hojddata"],
    },
    "pendiente": {
        "alias": ["pendiente", "pendientes", "slope", "slopes", "declive", "lutning"],
        "es": ["pendientes"], "en": ["slope"], "pt": ["declive"], "sv": ["lutning"],
    },
    "hidrografia": {
        "alias": ["hidrografia", "hidrologia", "rios", "rio", "cauces", "cuencas", "cuenca", "acuiferos", "hydrography",
                  "hydrology", "rivers", "river", "watercourses", "agua", "aguas", "vattendrag", "hydrografi",
                  "embalses", "lagos", "lagunas"],
        "es": ["hidrografia", "red hidrografica", "rios"],
        "en": ["hydrography", "rivers", "watercourses"],
        "pt": ["hidrografia", "rede hidrografica"],
        "sv": ["vattendrag", "hydrografi"],
    },
    "geologia": {
        "alias": ["geologia", "geologico", "geologica", "litologia", "geology", "geological", "lithology", "geologi",
                  "berggrund", "fallas", "estratigrafia", "geomorfologia", "geomorphology"],
        "es": ["geologia", "mapa geologico", "litologia"],
        "en": ["geology", "geological map"],
        "pt": ["geologia", "carta geologica"],
        "sv": ["geologi", "berggrund", "jordarter"],
    },
    "suelos": {
        "alias": ["suelos", "suelo", "edafologia", "agrologia", "soil", "soils", "solos", "jordart", "jordarter"],
        "es": ["suelos", "edafologia", "agrologia"],
        "en": ["soil", "soils"],
        "pt": ["solos"],
        "sv": ["jordarter"],
    },
    "usos_suelo": {
        "alias": ["usos del suelo", "uso del suelo", "ocupacion del suelo", "ocupacion", "coberturas", "cobertura",
                  "corine", "siose", "land cover", "landcover", "land use", "ocupacao", "uso do solo", "cos",
                  "marktacke", "markanvandning"],
        "es": ["ocupacion del suelo", "usos del suelo", "coberturas de la tierra", "corine"],
        "en": ["land cover", "land use"],
        "pt": ["ocupacao do solo", "uso do solo"],
        "sv": ["marktacke", "markanvandning"],
    },
    "transporte": {
        "alias": ["carreteras", "carretera", "vias", "viario", "ferrocarril", "ferrocarriles", "transporte", "roads",
                  "road", "transport", "railways", "railway", "estradas", "rede viaria", "vagar", "jarnvag", "calles",
                  "callejero"],
        "es": ["red de transporte", "carreteras", "ferrocarril"],
        "en": ["transport network", "roads", "railways"],
        "pt": ["rede viaria", "estradas", "transportes"],
        "sv": ["vagar", "transportnat", "jarnvag"],
    },
    "limites": {
        "alias": ["limites", "limite", "municipios", "municipal", "administrativos", "administrativas",
                  "unidades administrativas", "boundaries", "administrative", "municipalities", "concelhos",
                  "freguesias", "distritos", "kommuner", "lan", "departamentos", "veredas", "provincias", "comarcas"],
        "es": ["unidades administrativas", "limites municipales", "limites administrativos"],
        "en": ["administrative units", "administrative boundaries"],
        "pt": ["limites administrativos", "concelhos", "freguesias"],
        "sv": ["administrativa granser", "kommuner"],
    },
    "proteccion": {
        "alias": ["espacios protegidos", "protegidos", "protegidas", "natura 2000", "natura", "parques naturales",
                  "parques nacionales", "reservas", "protected areas", "protected", "marine parks", "areas protegidas",
                  "naturreservat", "skyddade", "lic", "zepa", "humedales", "wetlands"],
        "es": ["espacios protegidos", "red natura 2000", "areas protegidas"],
        "en": ["protected areas", "natura 2000", "marine parks"],
        "pt": ["areas protegidas", "rede natura 2000"],
        "sv": ["skyddade omraden", "naturreservat", "natura 2000"],
    },
    "inundacion": {
        "alias": ["inundacion", "inundaciones", "inundable", "inundables", "flood", "floods", "flooding", "cheias",
                  "inundacao", "oversvamning", "snczi"],
        "es": ["zonas inundables", "inundacion"],
        "en": ["flood", "flood hazard"],
        "pt": ["cheias", "zonas inundaveis"],
        "sv": ["oversvamning"],
    },
    "riesgos": {
        "alias": ["amenaza", "amenazas", "riesgo", "riesgos", "sismica", "sismico", "sismos", "terremotos",
                  "volcanica", "volcanes", "deslizamientos", "remocion", "hazard", "hazards", "seismic", "earthquake",
                  "landslide", "perigosidade", "sismicidade", "skred"],
        "es": ["amenaza", "riesgo", "sismica"],
        "en": ["hazard", "seismic", "landslide"],
        "pt": ["perigosidade", "risco", "sismicidade"],
        "sv": ["skred", "risk"],
    },
    "historico": {
        "alias": ["historico", "historica", "historicos", "historicas", "antiguo", "antigua", "fototeca",
                  "vuelo americano", "historical", "historic", "historiska", "historicos", "minutas"],
        "es": ["historico", "vuelo historico", "fototeca"],
        "en": ["historical", "historic"],
        "pt": ["historico", "historica"],
        "sv": ["historiska"],
    },
    "urbanismo": {
        "alias": ["urbanismo", "urbanistico", "planeamiento", "ordenamiento", "ordenamento", "zoning", "zonificacion",
                  "pot", "pgou", "detaljplan", "planning"],
        "es": ["urbanismo", "planeamiento", "ordenamiento territorial"],
        "en": ["zoning", "planning"],
        "pt": ["ordenamento do territorio", "pdm"],
        "sv": ["detaljplan", "planering"],
    },
    "geodesia": {
        "alias": ["vertices", "geodesia", "geodesicos", "geodetic", "geodesy", "redes geodesicas", "nivelacion",
                  "benchmarks", "gnss"],
        "es": ["vertices geodesicos", "redes geodesicas"],
        "en": ["geodetic", "geodetic network"],
        "pt": ["vertices geodesicos", "rede geodesica"],
        "sv": ["geodetiska", "stompunkter"],
    },
    # ------------------------------- OFFSHORE / MARINO -------------------------------
    "batimetria": {
        "alias": ["batimetria", "batimetrica", "batimetricas", "profundidad", "profundidades", "fondo marino",
                  "fondos marinos", "lecho marino", "bathymetry", "bathymetric", "mean depth", "depth contours",
                  "water depth", "depth model",
                  "djup", "djupdata", "sjokort", "carta nautica", "cartas nauticas", "nautica",
                  "nautical", "isobatas", "isobaths", "gebco", "batimetrico", "batymetri"],
        "es": ["batimetria", "fondo marino", "profundidad"],
        "en": ["bathymetry", "bathymetric", "depth contours"],
        "pt": ["batimetria", "fundo marinho"],
        "sv": ["djup", "batymetri", "havsbotten"],
    },
    "eolica_marina": {
        "alias": ["eolica marina", "eolico marino", "eolicos marinos", "parques eolicos", "eolica", "eolico",
                  "offshore wind", "wind farm", "wind farms", "windfarms", "wind", "aerogeneradores", "vindkraft",
                  "vindkraftverk", "eolicas offshore", "renovables marinas", "energia marina", "marine energy",
                  "energias renovaveis", "paer", "renewable energy"],
        "es": ["eolica marina", "parques eolicos", "energia eolica"],
        "en": ["wind farms", "offshore wind", "wind energy"],
        "pt": ["eolica offshore", "parques eolicos", "energia eolica"],
        "sv": ["vindkraft", "havsbaserad vindkraft"],
    },
    "cables_tuberias": {
        "alias": ["cables", "cable", "cable submarino", "cables submarinos", "tuberias", "tuberia", "gasoducto",
                  "gasoductos", "oleoducto", "oleoductos", "pipeline", "pipelines", "submarine cables", "cabos",
                  "cabos submarinos", "oleodutos", "gasodutos", "kablar", "ledningar", "emisarios"],
        "es": ["cables submarinos", "tuberias", "gasoductos"],
        "en": ["cables", "pipelines", "submarine cables"],
        "pt": ["cabos submarinos", "oleodutos", "gasodutos"],
        "sv": ["kablar", "rorledningar"],
    },
    "hidrocarburos": {
        "alias": ["petroleo", "hidrocarburos", "gas", "bloques", "pozos", "sismica marina", "oil", "oil and gas",
                  "hydrocarbons", "petroleum", "wells", "licences", "licenses", "petroleum titles", "acreage",
                  "tierras", "mapa de tierras", "yacimientos", "cuencas sedimentarias", "anh", "plataformas",
                  "platforms", "offshore installations", "petroleo e gas", "hidrocarbonetos", "olja"],
        "es": ["hidrocarburos", "petroleo", "bloques", "pozos"],
        "en": ["petroleum", "oil and gas", "wells", "titles"],
        "pt": ["hidrocarbonetos", "petroleo"],
        "sv": ["olja", "gas"],
    },
    "zonas_maritimas": {
        "alias": ["zona economica exclusiva", "zee", "aguas territoriales", "mar territorial", "eez", "maritime boundaries",
                  "maritime zones", "limites maritimos", "espacio maritimo", "ordenacion del espacio maritimo", "poem",
                  "psoem", "msp", "maritime spatial planning", "plataforma continental", "continental shelf",
                  "ordenamento do espaco maritimo", "havsplan", "havsplanering", "territorialhav"],
        "es": ["zona economica exclusiva", "espacio maritimo", "limites maritimos"],
        "en": ["exclusive economic zone", "maritime boundaries", "maritime spatial planning"],
        "pt": ["espaco maritimo", "zona economica exclusiva", "ordenamento do espaco maritimo"],
        "sv": ["havsplan", "territorialhav", "ekonomisk zon"],
    },
    "habitats_marinos": {
        "alias": ["habitats marinos", "habitats", "habitat", "praderas", "posidonia", "coral", "corales", "arrecifes",
                  "seabed habitats", "marine habitats", "reefs", "seagrass", "habitats bentonicos", "biotopos"],
        "es": ["habitats marinos", "praderas marinas"],
        "en": ["seabed habitats", "marine habitats", "seagrass"],
        "pt": ["habitats marinhos"],
        "sv": ["marina habitat", "naturtyper"],
    },
    "sedimentos": {
        "alias": ["sedimentos", "sedimento", "sediments", "sediment", "substrato", "substrate", "sedimenter"],
        "es": ["sedimentos"], "en": ["sediments", "seabed substrate"], "pt": ["sedimentos"], "sv": ["sediment"],
    },
}

OFFSHORE_THEMES = {"batimetria", "eolica_marina", "cables_tuberias", "hidrocarburos", "zonas_maritimas",
                   "habitats_marinos", "sedimentos"}
OFFSHORE_WORDS = {"offshore", "marino", "marina", "marinos", "marinas", "mar", "oceano", "oceanico", "costa",
                  "costero", "costera", "costeras", "litoral", "submarino", "maritimo", "maritima", "marine", "sea",
                  "ocean", "coastal", "hav", "kust", "maritime", "marinho", "costeira"}

COUNTRIES: Dict[str, Dict[str, Any]] = {
    "ES": {"name": "España", "flag": "🇪🇸", "lang": ["es", "en"], "bbox": (-18.5, 27.4, 4.6, 44.2),
           "alias": ["espana", "spain", "espanha", "spanien", "peninsula iberica"]},
    "PT": {"name": "Portugal", "flag": "🇵🇹", "lang": ["pt", "en"], "bbox": (-31.5, 29.8, -6.0, 42.3),
           "alias": ["portugal", "portuguesa", "portugues", "azores", "acores", "madeira"]},
    "SE": {"name": "Suecia", "flag": "🇸🇪", "lang": ["sv", "en"], "bbox": (10.0, 55.0, 24.5, 69.2),
           "alias": ["suecia", "sweden", "sverige", "suecia", "svensk", "svenska"]},
    "CO": {"name": "Colombia", "flag": "🇨🇴", "lang": ["es", "en"], "bbox": (-82.0, -4.3, -66.8, 13.6),
           "alias": ["colombia", "colombiano", "colombiana"]},
    "AU": {"name": "Australia", "flag": "🇦🇺", "lang": ["en"], "bbox": (112.0, -44.5, 154.5, -9.0),
           "alias": ["australia", "australian", "australiano", "australiana"]},
}

EPSG_COUNTRY_HINTS: List[Tuple[Callable[[int], bool], List[str]]] = [
    (lambda c: c in (25828, 25830, 25831, 23028, 23030, 23031, 4258, 4230, 4083, 32628), ["ES"]),
    (lambda c: c in (25829, 23029), ["ES", "PT"]),
    (lambda c: c in (3763, 5018, 20790, 20791, 27493, 5014, 5015, 5016, 3061), ["PT"]),
    (lambda c: c == 3006 or 3007 <= c <= 3018 or c in (5845, 3152), ["SE"]),
    (lambda c: c in (3116, 9377, 4686, 3114, 3115, 3117, 3118, 4170, 6244, 6245, 6246, 6247, 6248, 6249), ["CO"]),
    (lambda c: 7844 <= c <= 7859 or 28348 <= c <= 28358 or c in (3577, 3112, 4283), ["AU"]),
]


def countries_for_epsg(code: Any) -> List[str]:
    try:
        c = int(re.sub(r"\D", "", str(code)))
    except Exception:
        return []
    for test, cc in EPSG_COUNTRY_HINTS:
        if test(c):
            return list(cc)
    return []


def countries_for_bbox(bb: Optional[BBox]) -> List[str]:
    if not bb:
        return []
    cx, cy = (bb[0] + bb[2]) / 2, (bb[1] + bb[3]) / 2
    return [k for k, v in COUNTRIES.items() if v["bbox"][0] <= cx <= v["bbox"][2] and v["bbox"][1] <= cy <= v["bbox"][3]]


def _bbox_intersects(a: Optional[BBox], b: Optional[BBox]) -> bool:
    if not a or not b:
        return False
    return not (a[2] < b[0] or a[0] > b[2] or a[3] < b[1] or a[1] > b[3])


def _bbox_contains_point(a: Optional[BBox], x: float, y: float) -> bool:
    return bool(a) and a[0] <= x <= a[2] and a[1] <= y <= a[3]


def _valid_bbox(bb: Any) -> Optional[BBox]:
    try:
        x0, y0, x1, y1 = [float(v) for v in bb]
        if x0 > x1:
            x0, x1 = x1, x0
        if y0 > y1:
            y0, y1 = y1, y0
        if -181 <= x0 <= 181 and -181 <= x1 <= 181 and -91 <= y0 <= 91 and -91 <= y1 <= 91:
            return (x0, y0, x1, y1)
    except Exception:
        pass
    return None


def _contains_phrase(text_norm: str, phrase_norm: str) -> bool:
    return bool(phrase_norm) and re.search(rf"(?<![a-z0-9]){re.escape(phrase_norm)}(?![a-z0-9])", text_norm) is not None


# ======================================================================================
# 4. INTERPRETACIÓN DE LA CONSULTA (sin IA)
# ======================================================================================
class ParsedQuery:
    def __init__(self, raw: str):
        self.raw = raw
        self.themes: List[str] = []
        self.free_terms: List[str] = []
        self.year: Optional[int] = None
        self.countries: List[str] = []
        self.place_label: Optional[str] = None
        self.place_bbox: Optional[BBox] = None
        self.offshore: bool = False

    def terms(self, langs: List[str], max_per_theme: int = 3) -> List[List[str]]:
        """Grupos de términos: uno por tema (OR dentro del grupo) + términos libres."""
        groups = []
        for th in self.themes:
            g: List[str] = []
            for lg in langs:
                for t in THEMES[th].get(lg, [])[:max_per_theme]:
                    if t not in g:
                        g.append(t)
            groups.append(g)
        for ft in self.free_terms:
            groups.append([ft])
        return groups

    def all_theme_terms(self, theme: str) -> List[str]:
        d = THEMES[theme]
        out = set(d["alias"])
        for lg in ("es", "en", "pt", "sv"):
            out.update(d.get(lg, []))
        return sorted((norm(t) for t in out), key=len, reverse=True)

    def describe(self) -> str:
        parts = []
        if self.themes:
            parts.append("tema: " + ", ".join(self.themes))
        if self.place_label:
            parts.append("lugar: " + self.place_label)
        elif self.countries:
            parts.append("país: " + ", ".join(COUNTRIES[c]["name"] for c in self.countries))
        if self.year:
            parts.append(f"año: {self.year}")
        if self.offshore:
            parts.append("offshore")
        if self.free_terms:
            parts.append("palabras: " + " ".join(self.free_terms))
        return " · ".join(parts)


def geocode_place(text: str) -> Optional[Tuple[str, BBox, str]]:
    """Nominatim (OSM): 'golfo de cadiz' -> (etiqueta, bbox lon/lat, código país). Cacheado 30 días."""
    key = norm(text)
    if len(key) < 3:
        return None
    disk = _disk_load("geocode.json", 30 * 86400) or {}
    if key in disk:
        v = disk[key]
        return (v[0], tuple(v[1]), v[2]) if v else None
    result = None
    try:
        r = _http("GET", "https://nominatim.openstreetmap.org/search",
                  params={"q": text, "format": "jsonv2", "limit": 1, "addressdetails": 1,
                          "accept-language": "es"}, timeout=5)
        js = r.json() if r.status_code == 200 else []
        if js:
            h = js[0]
            imp = float(h.get("importance") or 0)
            if imp >= 0.3 or h.get("addresstype") in {"country", "state", "region", "province", "county", "city",
                                                       "town", "municipality", "village", "bay", "sea", "island",
                                                       "archipelago", "strait"}:
                s, n, w, e = [float(v) for v in h["boundingbox"]]
                cc = (h.get("address", {}).get("country_code") or "").upper()
                label = h.get("name") or h.get("display_name", text).split(",")[0]
                result = (label, (w, s, e, n), cc)
    except Exception:
        return None
    disk[key] = [result[0], list(result[1]), result[2]] if result else None
    _disk_save("geocode.json", disk)
    return result


def parse_query(query: str, geocode: bool = True) -> ParsedQuery:
    pq = ParsedQuery(query)
    text = " " + norm(query) + " "

    m = re.search(r"\b(19[2-9]\d|20[0-4]\d)\b", text)
    if m:
        pq.year = int(m.group(1))
        text = text.replace(m.group(1), " ")

    # Temas (frases largas primero)
    alias_index = sorted(((norm(a), th) for th, d in THEMES.items() for a in d["alias"]), key=lambda x: -len(x[0]))
    for a, th in alias_index:
        if _contains_phrase(text, a):
            if th not in pq.themes:
                pq.themes.append(th)
            text = re.sub(rf"(?<![a-z0-9]){re.escape(a)}(?![a-z0-9])", " ", text)

    # Países por nombre
    for cc, info in COUNTRIES.items():
        for a in sorted(info["alias"], key=len, reverse=True):
            if _contains_phrase(text, norm(a)):
                if cc not in pq.countries:
                    pq.countries.append(cc)
                text = re.sub(rf"(?<![a-z0-9]){re.escape(norm(a))}(?![a-z0-9])", " ", text)

    words = [w for w in text.split() if w not in STOPWORDS and len(w) >= 2]
    if any(w in OFFSHORE_WORDS for w in words) or any(t in OFFSHORE_THEMES for t in pq.themes):
        pq.offshore = True
    words = [w for w in words if w not in OFFSHORE_WORDS]

    # Lo que queda probablemente es un lugar ("soria", "golfo de cadiz", "bogota")
    if words and geocode:
        place_text = " ".join(words)
        geo = geocode_place(place_text)
        if geo:
            pq.place_label, pq.place_bbox, cc = geo
            if cc in COUNTRIES and cc not in pq.countries:
                pq.countries.append(cc)
            words = []
    pq.free_terms = words
    return pq


# ======================================================================================
# 5. CAPABILITIES (verificación en vivo + índice de capas)
# ======================================================================================
def base_url(url: str) -> str:
    u = (url or "").strip().split("?")[0].split("#")[0].strip()
    u = re.sub(r"^(https://[^/:]+):443(?=/|$)", r"\1", u)
    u = re.sub(r"^(http://[^/:]+):80(?=/|$)", r"\1", u)
    return u.rstrip("/")


def _lname(el: ET.Element) -> str:
    return el.tag.rsplit("}", 1)[-1]


def _kids(el: ET.Element, name: str) -> List[ET.Element]:
    return [c for c in el if _lname(c) == name]


def _kid_text(el: ET.Element, name: str) -> str:
    for c in el:
        if _lname(c) == name and c.text:
            return c.text.strip()
    return ""


def _parse_capabilities(content: bytes) -> Dict[str, Any]:
    root = ET.fromstring(content)
    if _lname(root) not in ("WMS_Capabilities", "WMT_MS_Capabilities"):
        raise ValueError("No es un documento WMS GetCapabilities")
    svc = next(iter(_kids(root, "Service")), None)
    info: Dict[str, Any] = {
        "title": _kid_text(svc, "Title") if svc is not None else "",
        "abstract": _kid_text(svc, "Abstract") if svc is not None else "",
        "version": root.get("version", ""),
        "layers": [],
    }
    cap = next(iter(_kids(root, "Capability")), None)
    if cap is None:
        return info

    def walk(el: ET.Element, inh_crs: Set[str], inh_bbox: Optional[BBox], depth: int) -> None:
        if len(info["layers"]) >= 4000 or depth > 12:
            return
        crs = set(inh_crs)
        for tag in ("CRS", "SRS"):
            for c in _kids(el, tag):
                if c.text:
                    crs.update(t.upper() for t in c.text.split())
        bbox = inh_bbox
        for g in _kids(el, "EX_GeographicBoundingBox"):
            bbox = _valid_bbox([_kid_text(g, "westBoundLongitude"), _kid_text(g, "southBoundLatitude"),
                                _kid_text(g, "eastBoundLongitude"), _kid_text(g, "northBoundLatitude")]) or bbox
        for g in _kids(el, "LatLonBoundingBox"):
            bbox = _valid_bbox([g.get("minx"), g.get("miny"), g.get("maxx"), g.get("maxy")]) or bbox
        name = _kid_text(el, "Name")
        children = _kids(el, "Layer")
        if name:
            kws = []
            for kl in _kids(el, "KeywordList"):
                kws += [k.text.strip() for k in _kids(kl, "Keyword") if k.text]
            info["layers"].append({
                "name": name, "title": _kid_text(el, "Title") or name, "abstract": _kid_text(el, "Abstract")[:600],
                "keywords": kws[:25], "bbox": bbox, "crs": sorted(crs)[:400], "leaf": not children,
            })
        for child in children:
            walk(child, crs, bbox, depth + 1)

    for top in _kids(cap, "Layer"):
        walk(top, set(), None, 0)
    return info


def get_capabilities(url: str, timeout: float = VERIFY_TIMEOUT) -> Dict[str, Any]:
    """GetCapabilities verificado. Éxito cacheado 24 h; fallo cacheado 15 min. Nunca lanza."""
    b = base_url(url)
    key = "caps:" + b.lower()
    hit = _cache_get(key)
    if hit is not None:
        return hit
    disk_name = "caps_" + re.sub(r"[^a-z0-9]+", "_", b.lower())[-150:] + ".json"
    disk = _disk_load(disk_name, 86400)
    if disk:
        _cache_set(key, disk, 86400)
        return disk
    result: Dict[str, Any] = {"ok": False, "url": b, "error": ""}
    try:
        last_err = ""
        for ver in ("1.3.0", "1.1.1"):
            r = _http("GET", b, timeout=timeout, params={"SERVICE": "WMS", "REQUEST": "GetCapabilities", "VERSION": ver})
            if r.status_code != 200:
                last_err = f"HTTP {r.status_code}"
                continue
            try:
                parsed = _parse_capabilities(r.content)
            except Exception as e:
                last_err = str(e)[:120]
                continue
            if parsed["layers"]:
                # URL final tras redirecciones (ej. dados.gov.pt/... -> geo.dgterritorio.gov.pt/wms/...)
                result = {"ok": True, "url": base_url(r.url) or b, **parsed}
                break
            last_err = "Sin capas"
        if not result["ok"]:
            result["error"] = last_err
    except Exception as e:
        result["error"] = str(e)[:160]
    _cache_set(key, result, 86400 if result["ok"] else 900)
    if result["ok"]:
        _disk_save(disk_name, result)
    return result


# ======================================================================================
# 6. FUENTES DE BÚSQUEDA (cada una devuelve candidatos)
# ======================================================================================
# Candidato: {title, url, layer, abstract, source, countries, bbox, year, kind}

def _year_in(text: str) -> Optional[int]:
    ys = [int(y) for y in re.findall(r"(?<!\d)(19[2-9]\d|20[0-4]\d)(?!\d)", text or "")]
    return max(ys) if ys else None


def _cand(title: str, url: str, source: str, layer: str = "", abstract: str = "", countries: Optional[List[str]] = None,
          bbox: Optional[BBox] = None, extra_text: str = "") -> Dict[str, Any]:
    # Año: del título/capa. Del resumen solo si menciona un único año (suelen citar fechas de actualización).
    year = _year_in(f"{title} {layer}")
    if not year:
        abs_years = set(re.findall(r"(?<!\d)(19[2-9]\d|20[0-4]\d)(?!\d)", abstract or ""))
        year = int(abs_years.pop()) if len(abs_years) == 1 else None
    return {"title": (title or "").strip()[:200], "url": base_url(url), "layer": (layer or "").strip(),
            "abstract": re.sub(r"<[^>]+>", " ", abstract or "")[:700], "source": source,
            "countries": countries or [], "bbox": bbox, "year": year, "extra": extra_text}


def _looks_wms(url: str, protocol: str = "", fmt: str = "") -> bool:
    s = f"{url} {protocol} {fmt}".lower()
    return bool(re.search(r"wms(?!t)", s))  # 'wms', 'wmsserver', 'ogc:wms'… pero no 'wmts'


# --- 6.1 Catálogo local (inyectado desde wms_bot para evitar import circular) ---
def src_local(pq: ParsedQuery, local_search: Optional[Callable[[str], List[Dict[str, Any]]]]) -> List[Dict[str, Any]]:
    if not local_search:
        return []
    out = []
    for item in local_search(pq.raw) or []:
        c = _cand(item.get("name", ""), item.get("url", ""), "Catálogo de la app", item.get("default_layer", ""),
                  item.get("description", ""), extra_text=" ".join(item.get("tags", [])) + " " + item.get("region", ""))
        reg = norm(item.get("region", ""))
        c["countries"] = [cc for cc, inf in COUNTRIES.items() if any(_contains_phrase(reg, norm(a)) for a in inf["alias"])]
        c["curated"] = True
        out.append(c)
    return out


# --- 6.2 Índice de imágenes de OpenStreetMap (editor-layer-index) ---
_ELI_LOCK = threading.Lock()


def _load_eli() -> List[Dict[str, Any]]:
    hit = _cache_get("eli")
    if hit is not None:
        return hit
    with _ELI_LOCK:
        hit = _cache_get("eli") or _disk_load("eli_wms.json", 7 * 86400)
        if hit is None:
            r = _http("GET", "https://osmlab.github.io/editor-layer-index/imagery.geojson", timeout=30)
            feats = r.json().get("features", [])
            hit = []
            for f in feats:
                p = f.get("properties", {})
                if p.get("type") != "wms" or not p.get("url"):
                    continue
                url = p["url"]
                qs = {k.lower(): v for k, v in parse_qs(urlparse(url).query).items()}
                layer = (qs.get("layers") or qs.get("layer") or [""])[0]
                bb = None
                g = f.get("geometry")
                if g and g.get("coordinates"):
                    xs, ys = [], []

                    def collect(c):
                        if isinstance(c, (list, tuple)) and c and isinstance(c[0], (int, float)):
                            xs.append(c[0]); ys.append(c[1])
                        elif isinstance(c, (list, tuple)):
                            for cc in c:
                                collect(cc)
                    collect(g["coordinates"])
                    if xs:
                        bb = (min(xs), min(ys), max(xs), max(ys))
                cat = p.get("category", "")
                hit.append({"name": p.get("name", ""), "url": base_url(url), "layer": layer, "bbox": bb,
                            "cc": (p.get("country_code") or "").upper(), "category": cat,
                            "desc": (p.get("description") or "")[:300],
                            "start": p.get("start_date", ""), "end": p.get("end_date", "")})
            _disk_save("eli_wms.json", hit)
        _cache_set("eli", hit, 86400)
    return hit


ELI_CATEGORY_TEXT = {"photo": "ortofoto orthophoto imagery aerial", "historicphoto": "ortofoto historico historical aerial",
                     "elevation": "elevacion elevation relieve hillshade", "map": "mapa topografico map",
                     "historicmap": "mapa historico historical map", "other": ""}


def src_eli(pq: ParsedQuery, loc: Optional[BBox]) -> List[Dict[str, Any]]:
    out = []
    for e in _load_eli():
        if pq.countries and e["cc"] and e["cc"] not in pq.countries:
            continue
        if loc and e["bbox"] and not _bbox_intersects(loc, e["bbox"]):
            continue
        c = _cand(e["name"], e["url"], "Índice OSM (editor-layer-index)", e["layer"], e["desc"],
                  [e["cc"]] if e["cc"] else [], e["bbox"],
                  extra_text=ELI_CATEGORY_TEXT.get(e["category"], "") + f" {e['start']} {e['end']}")
        if e["end"] and not c["year"]:
            c["year"] = _year_in(e["end"])
        out.append(c)
    return out


# --- 6.3 GeoNetwork 4 (API Elasticsearch) ---
def _gn_text(obj: Any, langs: List[str]) -> str:
    if isinstance(obj, dict):
        for k in ["default"] + [f"lang{l}" for l in ("spa", "por", "swe", "eng")]:
            if obj.get(k):
                return str(obj[k])
        for v in obj.values():
            if isinstance(v, str) and v:
                return v
    return str(obj or "")


def src_gn4(base: str, label: str, countries: List[str], langs: List[str]) -> Callable[..., List[Dict[str, Any]]]:
    def run(pq: ParsedQuery, loc: Optional[BBox]) -> List[Dict[str, Any]]:
        groups = pq.terms(langs)
        if not groups:
            return []
        qs = " AND ".join("(" + " OR ".join(f'"{t}"' if " " in t else t for t in g) + ")" for g in groups)
        body: Dict[str, Any] = {"query": {"bool": {"must": [{"query_string": {"query": qs, "default_operator": "AND"}}]}},
                                "size": 40, "_source": ["resourceTitleObject", "resourceAbstractObject", "link", "geom"]}
        if loc:
            body["query"]["bool"]["filter"] = [{"geo_shape": {"geom": {"shape": {
                "type": "envelope", "coordinates": [[loc[0], loc[3]], [loc[2], loc[1]]]}, "relation": "intersects"}}}]
        r = _http("POST", base + "/srv/api/search/records/_search", json=body,
                  headers={"Accept": "application/json"})
        hits = r.json().get("hits", {}).get("hits", [])
        out = []
        for h in hits:
            s = h.get("_source", {})
            title = _gn_text(s.get("resourceTitleObject"), langs)
            abstract = _gn_text(s.get("resourceAbstractObject"), langs)
            bb = None
            geoms = s.get("geom")
            geoms = geoms if isinstance(geoms, list) else ([geoms] if geoms else [])
            xs, ys = [], []
            for g in geoms:
                try:
                    for ring in g.get("coordinates", []):
                        for x, y in ring:
                            xs.append(x); ys.append(y)
                except Exception:
                    pass
            if xs:
                bb = (min(xs), min(ys), max(xs), max(ys))
            links = s.get("link", [])
            links = links if isinstance(links, list) else [links]
            for ln in links:
                if not isinstance(ln, dict):
                    continue
                url = ""
                uo = ln.get("urlObject")
                if isinstance(uo, dict):
                    url = uo.get("default") or next((v for v in uo.values() if isinstance(v, str)), "")
                url = url or ln.get("url", "")
                if not url.startswith("http") or not _looks_wms(url, ln.get("protocol", "")):
                    continue
                lname = _gn_text(ln.get("nameObject"), langs) if ln.get("nameObject") else ln.get("name", "")
                layer = lname if lname and re.fullmatch(r"[\w:.\-]+", lname or "") else ""
                out.append(_cand(title, url, label, layer, abstract, countries, bb))
                break
        return out
    return run


# --- 6.4 CSW 2.0.2 (GeoNetwork 3 y otros) ---
def src_csw(url: str, label: str, countries: List[str], langs: List[str]) -> Callable[..., List[Dict[str, Any]]]:
    def run(pq: ParsedQuery, loc: Optional[BBox]) -> List[Dict[str, Any]]:
        groups = pq.terms(langs, max_per_theme=2)
        if not groups:
            return []

        def like(t: str) -> str:
            t = t.replace("&", " ").replace("<", " ").replace(">", " ")
            return (f'<ogc:PropertyIsLike wildCard="%" singleChar="_" escapeChar="!"><ogc:PropertyName>AnyText'
                    f'</ogc:PropertyName><ogc:Literal>%{t}%</ogc:Literal></ogc:PropertyIsLike>')
        parts = []
        for g in groups:
            parts.append(like(g[0]) if len(g) == 1 else "<ogc:Or>" + "".join(like(t) for t in g) + "</ogc:Or>")
        flt = parts[0] if len(parts) == 1 else "<ogc:And>" + "".join(parts) + "</ogc:And>"
        body = ('<csw:GetRecords xmlns:csw="http://www.opengis.net/cat/csw/2.0.2" xmlns:ogc="http://www.opengis.net/ogc" '
                'service="CSW" version="2.0.2" resultType="results" maxRecords="50">'
                '<csw:Query typeNames="csw:Record"><csw:ElementSetName>full</csw:ElementSetName>'
                f'<csw:Constraint version="1.1.0"><ogc:Filter>{flt}</ogc:Filter></csw:Constraint></csw:Query></csw:GetRecords>')
        r = _http("POST", url, data=body.encode("utf-8"), headers={"Content-Type": "application/xml"})
        root = ET.fromstring(r.content)
        out = []
        for rec in root.iter():
            if _lname(rec) not in ("Record", "SummaryRecord"):
                continue
            title = _kid_text(rec, "title")
            abstract = _kid_text(rec, "abstract") or _kid_text(rec, "description")
            bb = None
            for bbe in rec.iter():
                if _lname(bbe) in ("BoundingBox", "WGS84BoundingBox"):
                    lc = next((c.text for c in bbe if _lname(c) == "LowerCorner" and c.text), "")
                    uc = next((c.text for c in bbe if _lname(c) == "UpperCorner" and c.text), "")
                    try:
                        x0, y0 = [float(v) for v in lc.split()]
                        x1, y1 = [float(v) for v in uc.split()]
                        bb = _valid_bbox((x0, y0, x1, y1))
                    except Exception:
                        pass
                    break
            if loc and bb and not _bbox_intersects(loc, bb):
                continue
            for uri in rec:
                if _lname(uri) not in ("URI", "references") or not (uri.text or "").startswith("http"):
                    continue
                if _looks_wms(uri.text, uri.get("protocol", "") + " " + uri.get("scheme", "")):
                    layer = uri.get("name", "")
                    layer = layer if re.fullmatch(r"[\w:.\-]+", layer or "") else ""
                    out.append(_cand(title, uri.text, label, layer, abstract, countries, bb))
                    break
        return out
    return run


# --- 6.5 data.europa.eu (ES / PT / SE) ---
def src_europa(pq: ParsedQuery, loc: Optional[BBox]) -> List[Dict[str, Any]]:
    eu = [c for c in pq.countries if c in ("ES", "PT", "SE")]
    langs = sorted({lg for c in eu for lg in COUNTRIES[c]["lang"]}) or ["es", "en"]
    groups = pq.terms(langs, max_per_theme=2)
    if not groups:
        return []
    q = " ".join("(" + " OR ".join(g) + ")" if len(g) > 1 else g[0] for g in groups) + " WMS"
    params: Dict[str, Any] = {"q": q, "filter": "dataset", "limit": 40}
    if eu:
        params["facets"] = json.dumps({"country": [c.lower() for c in eu]})
    r = _http("GET", "https://data.europa.eu/api/hub/search/search", params=params, headers={"Accept": "application/json"})
    res = r.json().get("result", {}).get("results", [])
    out = []
    for d in res:
        tdict = d.get("title") or {}
        title = next((tdict[l] for l in langs + ["en"] if tdict.get(l)), next(iter(tdict.values()), "")) if isinstance(tdict, dict) else str(tdict)
        ddict = d.get("description") or {}
        desc = next((ddict[l] for l in langs + ["en"] if ddict.get(l)), "") if isinstance(ddict, dict) else str(ddict)
        cc = ((d.get("country") or {}).get("id") or "").upper()
        for dist in d.get("distributions", []) or []:
            fmt = json.dumps(dist.get("format") or "")
            urls = (dist.get("access_url") or []) + (dist.get("download_url") or [])
            for u in urls:
                if isinstance(u, str) and u.startswith("http") and _looks_wms(u, "", fmt):
                    out.append(_cand(title, u, "data.europa.eu", "", desc, [cc] if cc in COUNTRIES else eu))
                    break
            else:
                continue
            break
    return out


# --- 6.6 data.gov.au (CKAN) ---
def src_ckan_au(pq: ParsedQuery, loc: Optional[BBox]) -> List[Dict[str, Any]]:
    groups = pq.terms(["en"], max_per_theme=2)
    if not groups:
        return []
    q = " AND ".join("(" + " OR ".join(f'"{t}"' for t in g) + ")" for g in groups)
    r = _http("GET", "https://data.gov.au/data/api/3/action/package_search",
              params={"q": q, "fq": "res_format:WMS", "rows": 30})
    out = []
    for p in r.json().get("result", {}).get("results", []):
        bb = None
        try:
            sp = p.get("spatial")
            g = json.loads(sp) if isinstance(sp, str) else sp
            if g and g.get("coordinates"):
                pts = [pt for ring in g["coordinates"] for pt in ring]
                bb = _valid_bbox((min(x for x, _ in pts), min(y for _, y in pts), max(x for x, _ in pts), max(y for _, y in pts)))
        except Exception:
            pass
        if loc and bb and not _bbox_intersects(loc, bb):
            continue
        for rs in p.get("resources", []):
            if "wms" in (rs.get("format") or "").lower() and (rs.get("url") or "").startswith("http"):
                qsd = {k.lower(): v for k, v in parse_qs(urlparse(rs["url"]).query).items()}
                layer = (qsd.get("layers") or [rs.get("wms_layer") or ""])[0]
                out.append(_cand(p.get("title", ""), rs["url"], "data.gov.au", layer, p.get("notes", ""), ["AU"], bb))
                break
    return out


# --- 6.7 datos.gov.co (Socrata) ---
_URL_RX = re.compile(r"https?://[^\s\"'<>]+", re.I)


def src_socrata_co(pq: ParsedQuery, loc: Optional[BBox]) -> List[Dict[str, Any]]:
    groups = pq.terms(["es"], max_per_theme=1)
    if not groups:
        return []
    q = " ".join(g[0] for g in groups)
    r = _http("GET", "https://api.us.socrata.com/api/catalog/v1",
              params={"domains": "www.datos.gov.co", "q": q, "limit": 40})
    out = []
    for x in r.json().get("results", []):
        res = x.get("resource", {})
        blob = json.dumps(x, ensure_ascii=False)
        urls = [u.rstrip(".,);") for u in _URL_RX.findall(blob)
                if re.search(r"wms|mapserver|wmsserver", u, re.I) and "datos.gov.co" not in u]
        if not urls:
            continue
        u = urls[0]
        if "/rest/services/" in u and "wmsserver" not in u.lower():
            u = u.split("/rest/services/")[0] + "/services/" + u.split("/rest/services/")[1].split("?")[0]
            if "/MapServer" in u:
                u = u.split("/MapServer")[0] + "/MapServer/WMSServer"
        out.append(_cand(res.get("name", ""), u, "datos.gov.co", "", res.get("description", ""), ["CO"]))
    return out


# --- 6.8 Directorios ArcGIS REST (se rastrean una vez por semana) ---
ARCGIS_DIRECTORIES = [
    ("https://mapas.igac.gov.co/server/rest/services", "IGAC (Colombia)", ["CO"]),
    ("https://srvags.sgc.gov.co/arcgis/rest/services", "Servicio Geológico Colombiano", ["CO"]),
    ("https://geovisor.anh.gov.co/server/rest/services", "ANH Colombia (hidrocarburos / offshore)", ["CO"]),
    ("https://serviciosgis.catastrobogota.gov.co/arcgis/rest/services", "IDECA Bogotá", ["CO"]),
    ("https://webgis.dgrm.mm.gov.pt/arcgis/rest/services", "DGRM Portugal (espacio marítimo)", ["PT"]),
]
_ARC_LOCK = threading.Lock()


def _crawl_arcgis(root: str) -> List[Dict[str, str]]:
    services: List[Dict[str, str]] = []
    r = _http("GET", root, params={"f": "json"}, timeout=12)
    js = r.json()
    for s in js.get("services", []):
        services.append({"name": s.get("name", ""), "type": s.get("type", "")})
    folders = js.get("folders", [])[:80]

    def fetch(folder: str) -> List[Dict[str, str]]:
        try:
            rr = _http("GET", f"{root}/{folder}", params={"f": "json"}, timeout=12)
            return [{"name": s.get("name", ""), "type": s.get("type", "")} for s in rr.json().get("services", [])]
        except Exception:
            return []
    with cf.ThreadPoolExecutor(12) as ex:
        for lst in ex.map(fetch, folders):
            services += lst
    return [s for s in services if s["type"] == "MapServer"]


def load_arcgis_index(root: str) -> List[Dict[str, str]]:
    key = "arc:" + root
    hit = _cache_get(key)
    if hit is not None:
        return hit
    name = "arcgis_" + re.sub(r"[^a-z0-9]+", "_", root.lower())[-80:] + ".json"
    hit = _disk_load(name, 7 * 86400)
    if hit is None:
        with _ARC_LOCK:
            hit = _disk_load(name, 7 * 86400)
            if hit is None:
                hit = _crawl_arcgis(root)
                if hit:
                    _disk_save(name, hit)
    _cache_set(key, hit, 86400)
    return hit


def src_arcgis(root: str, label: str, countries: List[str]) -> Callable[..., List[Dict[str, Any]]]:
    def run(pq: ParsedQuery, loc: Optional[BBox]) -> List[Dict[str, Any]]:
        svc_base = root.replace("/rest/services", "/services")
        out = []
        for s in load_arcgis_index(root):
            text = _split_identifier(s["name"])
            out.append(_cand(text.title(), f"{svc_base}/{s['name']}/MapServer/WMSServer", label, "", "", countries,
                             extra_text=text))
        return out
    return run


# --- 6.9 Servidores semilla: búsqueda a nivel de capa dentro del servidor ---
SEED_SERVERS: List[Dict[str, Any]] = [
    {"url": "https://ows.emodnet-bathymetry.eu/wms", "label": "EMODnet Bathymetry", "countries": ["ES", "PT", "SE"], "offshore": True},
    {"url": "https://ows.emodnet-humanactivities.eu/wms", "label": "EMODnet Human Activities", "countries": ["ES", "PT", "SE"], "offshore": True},
    {"url": "https://drive.emodnet-geology.eu/geoserver/wms", "label": "EMODnet Geology", "countries": ["ES", "PT", "SE"], "offshore": True},
    {"url": "https://ows.emodnet-seabedhabitats.eu/geoserver/emodnet_view/wms", "label": "EMODnet Seabed Habitats", "countries": ["ES", "PT", "SE"], "offshore": True},
    {"url": "https://wms.gebco.net/mapserv", "label": "GEBCO (batimetría mundial)", "countries": [], "offshore": True},
    {"url": "https://geo.vliz.be/geoserver/MarineRegions/wms", "label": "Marine Regions (zonas marítimas mundiales)", "countries": [], "offshore": True},
    {"url": "https://services.ga.gov.au/gis/services/Bathymetry_Topography/MapServer/WMSServer", "label": "Geoscience Australia", "countries": ["AU"], "offshore": True},
    {"url": "https://maps3.sgu.se/geoserver/wms", "label": "SGU – Servicio Geológico de Suecia", "countries": ["SE"], "offshore": False},
    {"url": "https://ortos.dgterritorio.gov.pt/wms/ortosat2023", "label": "DGT Portugal", "countries": ["PT"], "offshore": False},
]


def src_seed(seed: Dict[str, Any]) -> Callable[..., List[Dict[str, Any]]]:
    def run(pq: ParsedQuery, loc: Optional[BBox]) -> List[Dict[str, Any]]:
        caps = get_capabilities(seed["url"], timeout=SOURCE_TIMEOUT)
        if not caps.get("ok"):
            return []
        out = []
        for ly in caps["layers"]:
            if loc and ly.get("bbox") and not _bbox_intersects(loc, tuple(ly["bbox"])):
                continue
            # Solo el título de la CAPA cuenta como título: el del servidor ("EMODnet Bathymetry") haría
            # que todas sus capas (líneas de costa, referencias…) parecieran relevantes.
            c = _cand(ly["title"], seed["url"], seed["label"], ly["name"],
                      ly.get("abstract", ""), seed["countries"], tuple(ly["bbox"]) if ly.get("bbox") else None,
                      extra_text=" ".join(ly.get("keywords", [])) + " " + _split_identifier(ly["name"]))
            c["layer_level"] = True
            c["display_title"] = f"{ly['title']} — {caps.get('title') or seed['label']}"
            out.append(c)
        return out
    return run


# ======================================================================================
# 7. SELECCIÓN DE FUENTES Y RANKING
# ======================================================================================
def _sources_for(pq: ParsedQuery, local_search) -> List[Tuple[str, Callable[..., List[Dict[str, Any]]]]]:
    cs = set(pq.countries)
    srcs: List[Tuple[str, Callable]] = [("local", lambda q, l: src_local(q, local_search)), ("eli", src_eli)]
    if not cs or cs & {"ES", "PT", "SE"}:
        srcs.append(("europa", src_europa))
    if not cs or "ES" in cs:
        srcs.append(("idee", src_csw("https://www.idee.es/csw-inspire-idee/srv/spa/csw", "IDEE (España)", ["ES"], ["es", "en"])))
    if not cs or "PT" in cs:
        srcs.append(("snig", src_gn4("https://snig.dgterritorio.gov.pt/rndg", "SNIG (Portugal)", ["PT"], ["pt", "en"])))
    if not cs or "SE" in cs:
        srcs.append(("geodata_se", src_gn4("https://www.geodata.se/geodataportalen", "Geodataportalen (Suecia)", ["SE"], ["sv", "en"])))
    if not cs or "AU" in cs:
        srcs.append(("ga", src_gn4("https://ecat.ga.gov.au/geonetwork", "Geoscience Australia", ["AU"], ["en"])))
        srcs.append(("ckan_au", src_ckan_au))
    if not cs or "CO" in cs:
        srcs.append(("socrata_co", src_socrata_co))
    for root, label, ccs in ARCGIS_DIRECTORIES:
        if (not cs and ccs[0] == "CO") or (cs & set(ccs)):
            if ccs == ["PT"] and not pq.offshore and cs != {"PT"}:
                continue
            srcs.append(("arcgis:" + label, src_arcgis(root, label, ccs)))
    if pq.offshore:
        if not cs or cs & {"ES", "PT", "SE"}:
            srcs.append(("emodnet_cat", src_gn4("https://emodnet.ec.europa.eu/geonetwork", "EMODnet (catálogo)",
                                                ["ES", "PT", "SE"], ["en"])))
        if not cs or "AU" in cs:
            srcs.append(("aodn", src_csw("https://catalogue-imos.aodn.org.au/geonetwork/srv/eng/csw", "AODN (Australia marino)", ["AU"], ["en"])))
    for seed in SEED_SERVERS:
        rel_country = not seed["countries"] or not cs or (cs & set(seed["countries"]))
        if (seed["offshore"] and pq.offshore and rel_country) or (not seed["offshore"] and cs & set(seed["countries"])):
            srcs.append(("seed:" + seed["label"], src_seed(seed)))
    return srcs


METADATA_PHRASES = ["source references", "quality index", "product tiles", "download tiles", "footprint",
                    "footprints", "coverage database", "survey coverage", "metadata", "metadatos", "indice de calidad",
                    "cuadricula de descarga", "grid tiles"]


def _text_of(c: Dict[str, Any]) -> Tuple[str, str]:
    title = norm(f"{c['title']} {c.get('layer_title', '')}")
    body = norm(f"{c['abstract']} {c['extra']} {_split_identifier(c['layer'])} {c.get('layer_abstract', '')}")
    return title, body


def _score(c: Dict[str, Any], pq: ParsedQuery, loc: Optional[BBox], loc_center: Optional[Tuple[float, float]]) -> Optional[float]:
    """Puntuación de relevancia; None = descartar."""
    title, body = _text_of(c)
    score = 0.0
    for th in pq.themes:
        terms = pq.all_theme_terms(th)
        if any(_contains_phrase(title, t) for t in terms):
            score += 50
        elif any(_contains_phrase(body, t) for t in terms):
            score += 25
        else:
            return None  # tema pedido y no presente: fuera (como un buscador estricto)
    for ft in pq.free_terms:
        if _contains_phrase(title, ft):
            score += 25
        elif _contains_phrase(body, ft):
            score += 10
        elif not pq.themes:
            return None
    if not pq.themes and not pq.free_terms:
        score += 10  # búsqueda solo por lugar ("¿qué hay en mi zona?")

    if pq.year:
        if c.get("year") == pq.year or _contains_phrase(title + " " + body, str(pq.year)):
            score += 45
        elif c.get("year"):
            score -= min(30, abs(c["year"] - pq.year) * 3)

    bb = c.get("bbox")
    if loc:
        if bb:
            if not _bbox_intersects(loc, bb):
                return None
            score += 30
            if loc_center and _bbox_contains_point(bb, *loc_center):
                score += 15
            area = max(1e-6, (bb[2] - bb[0]) * (bb[3] - bb[1]))
            score += max(0.0, 12 - math.log10(area + 1) * 4)  # premia coberturas locales sobre las mundiales
        elif pq.countries and c.get("countries"):
            if not set(c["countries"]) & set(pq.countries):
                return None
            score += 15
    elif pq.countries and c.get("countries"):
        if not set(c["countries"]) & set(pq.countries):
            return None
        score += 20

    if any(_contains_phrase(title, m) for m in METADATA_PHRASES):
        score -= 20  # capas de metadatos (índices de calidad, huellas, referencias), no son el mapa en sí
    if pq.offshore and (OFFSHORE_WORDS | {"emodnet", "gebco", "eez", "maritime", "seabed", "subsea"}) & set((title + " " + body).split()):
        score += 15  # consulta offshore: prioriza lo marino sobre lo terrestre
    if c.get("curated"):
        score += 8
    if c.get("layer_level"):
        score += 5
    return score


def _locality_bonus(bb: Optional[BBox], loc_center: Optional[Tuple[float, float]]) -> float:
    """Premia coberturas locales (ej. IDECA Bogotá) sobre nacionales/mundiales cuando cubren el punto."""
    if not bb or not loc_center or not _bbox_contains_point(bb, *loc_center):
        return 0.0
    area = max(1e-6, (bb[2] - bb[0]) * (bb[3] - bb[1]))
    return max(0.0, 20 - math.log10(area + 1) * 7)


def _best_layer(caps: Dict[str, Any], c: Dict[str, Any], pq: ParsedQuery, loc: Optional[BBox],
                loc_center) -> Optional[Dict[str, Any]]:
    """Elige dentro del servidor la capa que mejor responde a la consulta."""
    layers = caps.get("layers", [])
    if not layers:
        return None
    if c.get("layer"):
        wanted = [l.strip() for l in c["layer"].split(",")]
        found = [l for l in layers if l["name"] in wanted]
        if found:
            return found[0] if len(found) == 1 else _combine_layers(found)

    cand_tokens = {w for w in norm(c["title"]).split() if len(w) > 3 and w not in STOPWORDS}

    def layer_score(ly: Dict[str, Any]) -> Optional[float]:
        t = norm(f"{ly['title']} {_split_identifier(ly['name'])}")
        b = norm(f"{ly.get('abstract', '')} {' '.join(ly.get('keywords', []))}")
        s = 0.0
        for th in pq.themes:
            terms = pq.all_theme_terms(th)
            if any(_contains_phrase(t, x) for x in terms):
                s += 20
            elif any(_contains_phrase(b, x) for x in terms):
                s += 8
        for ft in pq.free_terms:
            if _contains_phrase(t, ft):
                s += 10
        s += 4 * len(cand_tokens & set(t.split()))  # coincide con el título del registro del catálogo
        y = _year_in(f"{ly['title']} {ly['name']}")
        if y and pq.year and y == pq.year:
            s += 15
        elif y and c.get("year") and y == c["year"]:
            s += 6
        lbb = tuple(ly["bbox"]) if ly.get("bbox") else None
        if loc and lbb:
            if not _bbox_intersects(loc, lbb):
                return None
            if loc_center and _bbox_contains_point(lbb, *loc_center):
                s += 3
        return s

    best, best_sc = None, 0.0
    for ly in layers[:4000]:
        sc = layer_score(ly)
        if sc is not None and sc > best_sc:
            best, best_sc = ly, sc
    if best is not None:
        return best
    # Ninguna capa concreta destaca: el servicio entero es lo pedido (típico en ArcGIS: capas 0,1,2…)
    leaves = [l for l in layers if l.get("leaf", True)]
    if 1 < len(leaves) <= 30:
        return _combine_layers(leaves)
    return leaves[0] if leaves else layers[0]


def _combine_layers(lys: List[Dict[str, Any]]) -> Dict[str, Any]:
    """Une varias capas en una petición LAYERS=a,b,c (estándar WMS)."""
    bbs = [tuple(l["bbox"]) for l in lys if l.get("bbox")]
    crs_sets = [set(l.get("crs", [])) for l in lys if l.get("crs")]
    return {
        "name": ",".join(l["name"] for l in lys),
        "title": f"Todas las capas del servicio ({len(lys)})",
        "abstract": lys[0].get("abstract", ""),
        "keywords": [],
        "bbox": (min(b[0] for b in bbs), min(b[1] for b in bbs), max(b[2] for b in bbs), max(b[3] for b in bbs)) if bbs else None,
        "crs": sorted(set.intersection(*crs_sets)) if crs_sets else [],
        "leaf": True,
    }


def search_wms(
    query: str,
    project_bbox: Optional[BBox] = None,
    project_epsg: Any = None,
    project_countries: Optional[List[str]] = None,
    local_search: Optional[Callable[[str], List[Dict[str, Any]]]] = None,
    max_results: int = 10,
) -> Dict[str, Any]:
    """
    Busca servicios WMS en catálogos oficiales sin IA y los verifica en vivo.

    project_bbox: (lon_min, lat_min, lon_max, lat_max) del plano cargado, si existe.
    Devuelve {"results": [...], "parsed": str, "stats": {...}}.
    Cada resultado: title, url, layer, abstract, source, badges, epsg_ok, covers, year, score.
    """
    t0 = time.time()
    pq = parse_query(query)
    near_me = bool(re.search(r"\b(mi zona|mi plano|mi proyecto|en mi|aqui|esta zona|mi parcela)\b", norm(query)))

    # Zona de búsqueda: lugar escrito > plano (si se pide "mi zona" o no se nombra país).
    # En consultas offshore con un plano en tierra se usa el país del plano, no su recuadro exacto.
    use_project = bool(project_bbox) and (near_me or (not pq.countries and not pq.offshore))
    loc = pq.place_bbox or (project_bbox if use_project else None)
    if not pq.countries:
        pq.countries = (countries_for_bbox(loc or project_bbox) if (loc or project_bbox) else []) \
            or list(project_countries or []) or countries_for_epsg(project_epsg)
    loc_center = ((loc[0] + loc[2]) / 2, (loc[1] + loc[3]) / 2) if loc else None
    epsg_code = None
    if project_epsg:
        d = re.sub(r"\D", "", str(project_epsg))
        epsg_code = f"EPSG:{d}" if d else None

    # 1) Fuentes en paralelo con tiempo máximo
    stats: Dict[str, Any] = {"sources": {}, "candidates": 0}
    srcs = _sources_for(pq, local_search)
    ex = cf.ThreadPoolExecutor(max_workers=min(16, len(srcs)))
    futs = {ex.submit(fn, pq, loc): name for name, fn in srcs}
    done, not_done = cf.wait(futs, timeout=SOURCE_TIMEOUT + 1)
    cands: List[Dict[str, Any]] = []
    for f in done:
        name = futs[f]
        try:
            res = f.result()
            stats["sources"][name] = len(res)
            cands += res
        except Exception as e:
            stats["sources"][name] = f"error: {str(e)[:60]}"
    for f in not_done:
        stats["sources"][futs[f]] = "sin respuesta a tiempo"
    ex.shutdown(wait=False, cancel_futures=True)
    stats["candidates"] = len(cands)

    # 2) Puntuar y agrupar por servidor
    by_server: Dict[str, Dict[str, Any]] = {}
    for c in cands:
        if not c["url"].startswith("http"):
            continue
        sc = _score(c, pq, loc, loc_center)
        if sc is None:
            continue
        c["score"] = sc
        key = c["url"].lower() + "|" + c["layer"].lower()
        prev = by_server.get(key)
        if prev is None or sc > prev["score"]:
            if prev:
                c["also"] = sorted(set(prev.get("also", []) + [prev["source"]]))
            by_server[key] = c
        else:
            prev.setdefault("also", [])
            if c["source"] not in prev["also"] and c["source"] != prev["source"]:
                prev["also"].append(c["source"])
    ranked = sorted(by_server.values(), key=lambda c: -(c["score"] + 6 * len(c.get("also", []))))

    # Variedad: como mucho 3 capas por servidor antes de verificar
    per_server: Dict[str, int] = {}
    shortlist = []
    for c in ranked:
        n = per_server.get(c["url"].lower(), 0)
        if n >= 3:
            continue
        per_server[c["url"].lower()] = n + 1
        shortlist.append(c)
        if len(shortlist) >= MAX_VERIFY:
            break

    # 3) Verificación en vivo (GetCapabilities) en paralelo
    urls = sorted({c["url"] for c in shortlist})
    ex2 = cf.ThreadPoolExecutor(max_workers=min(12, max(1, len(urls))))
    cfuts = {ex2.submit(get_capabilities, u): u for u in urls}
    cdone, _ = cf.wait(cfuts, timeout=VERIFY_TIMEOUT + 1)
    caps_by_url = {cfuts[f]: f.result() for f in cdone}
    ex2.shutdown(wait=False, cancel_futures=True)

    results = []
    seen_layers: Set[str] = set()
    dead = 0
    for c in shortlist:
        caps = caps_by_url.get(c["url"])
        if not caps or not caps.get("ok"):
            dead += 1
            continue
        ly = _best_layer(caps, c, pq, loc, loc_center)
        if not ly:
            continue
        real_url = caps.get("url") or c["url"]
        k = re.sub(r"^https?://", "", real_url.lower()) + "|" + ly["name"].lower()
        if k in seen_layers:
            continue
        seen_layers.add(k)
        lbb = tuple(ly["bbox"]) if ly.get("bbox") else c.get("bbox")
        if loc and lbb and not _bbox_intersects(loc, lbb):
            continue
        covers = bool(loc and lbb and (_bbox_contains_point(lbb, *loc_center) if loc_center else True))
        epsg_ok = (epsg_code in set(ly.get("crs", []))) if epsg_code else None
        title = c.get("display_title") or c["title"]
        if not c.get("layer_level") and ly.get("title") and norm(ly["title"]) not in norm(title):
            title = f"{title} — {ly['title']}"
        year = _year_in(f"{ly.get('title', '')} {ly['name']}") or c.get("year")
        final = {
            "title": title, "url": real_url, "layer": ly["name"], "layer_title": ly.get("title", ""),
            "abstract": (c["abstract"] or ly.get("abstract") or caps.get("abstract") or "").strip(),
            "source": c["source"], "also": c.get("also", []), "year": year,
            "countries": c.get("countries", []), "covers": covers, "epsg_ok": epsg_ok, "epsg": epsg_code,
            "bbox": lbb, "server_title": caps.get("title", ""),
            "score": c["score"] + (10 if epsg_ok else 0) + (10 if covers else 0)
                     + (0 if c.get("bbox") else _locality_bonus(lbb, loc_center)),
        }
        badges = ["✅ Responde"]
        if epsg_code:
            badges.append(f"✅ {epsg_code}" if epsg_ok else f"⚠️ sin {epsg_code} (se reproyecta)")
        if covers:
            badges.append("📍 Cubre tu zona" if not pq.place_label else f"📍 Cubre {pq.place_label}")
        if final["year"]:
            badges.append(f"📅 {final['year']}")
        final["badges"] = badges
        results.append(final)

    results.sort(key=lambda r: -r["score"])
    stats.update({"verified": len(caps_by_url), "dead": dead, "seconds": round(time.time() - t0, 1)})
    return {"results": results[:max_results], "parsed": pq.describe(), "query": pq, "stats": stats,
            "location": pq.place_label or ("tu plano" if loc else None)}


def warm_up() -> None:
    """Precarga en segundo plano los índices pesados (OSM y directorios ArcGIS)."""
    def _run():
        for fn in [_load_eli] + [lambda r=r: load_arcgis_index(r) for r, _, _ in ARCGIS_DIRECTORIES]:
            try:
                fn()
            except Exception:
                pass
    if not _cache_get("warm"):
        _cache_set("warm", True, 3600)
        threading.Thread(target=_run, daemon=True).start()
