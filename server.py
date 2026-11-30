# coding: utf-8
"""Dashboard móvil de Huawei Cloud — ECS, RDS y VPN con AK/SK.

Servidor Flask (correr con py -3.11, único intérprete con los SDK de Huawei).
El usuario se conecta desde la página con su AK/SK; las credenciales viven
en memoria del server (o en config.json si elige "recordar en este equipo")
y jamás se devuelven al navegador.
"""

from __future__ import annotations

import json
import logging
import secrets
import socket
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone, timedelta
from pathlib import Path

from flask import Flask, jsonify, request, send_from_directory

from huaweicloudsdkcore.auth.credentials import BasicCredentials
from huaweicloudsdkcore.exceptions.exceptions import SdkException
from huaweicloudsdkcore.http.http_config import HttpConfig
from huaweicloudsdkcore.region.region import Region

from huaweicloudsdkecs.v2.ecs_client import EcsClient
from huaweicloudsdkecs.v2.model.list_servers_details_request import (
    ListServersDetailsRequest,
)
from huaweicloudsdkecs.v2.region.ecs_region import EcsRegion

from huaweicloudsdkrds.v3.model.list_instances_request import ListInstancesRequest
from huaweicloudsdkrds.v3.rds_client import RdsClient
from huaweicloudsdkrds.v3.region.rds_region import RdsRegion

from huaweicloudsdkvpn.v5.model.list_vgws_request import ListVgwsRequest
from huaweicloudsdkvpn.v5.model.list_vpn_connections_request import (
    ListVpnConnectionsRequest,
)
from huaweicloudsdkvpn.v5.vpn_client import VpnClient
from huaweicloudsdkvpn.v5.region.vpn_region import VpnRegion

from huaweicloudsdkces.v2.ces_client import CesClient
from huaweicloudsdkces.v2.model.batch_list_specified_metric_data_request import (
    BatchListSpecifiedMetricDataRequest,
)
from huaweicloudsdkces.v2.model.batch_list_specified_metric_data_request_body import (
    BatchListSpecifiedMetricDataRequestBody,
)
from huaweicloudsdkces.v2.region.ces_region import CesRegion

# CES v1 (API clásica metric_data): fallback para regiones donde la v2 batch
# no está implementada (ces.0094 / 501 Not Implemented, p. ej. la-south-2).
from huaweicloudsdkces.v1.ces_client import CesClient as CesV1Client
from huaweicloudsdkces.v1.model.show_metric_data_request import ShowMetricDataRequest
from huaweicloudsdkces.v1.region.ces_region import CesRegion as CesV1Region

logging.basicConfig(level=logging.WARNING)
for noisy in ("huaweicloudsdkcore", "urllib3", "requests"):
    logging.getLogger(noisy).setLevel(logging.ERROR)

BASE = Path(__file__).resolve().parent
CONFIG_FILE = BASE / "config.json"
PORT = int(__import__("os").environ.get("DASH_PORT", "8361"))
HOST = "0.0.0.0"  # accesible desde el celular en la misma red
TZ = timezone(timedelta(hours=-3))  # Argentina

_ENDPOINTS = {
    "ecs": "ecs.{region}.myhuaweicloud.com",
    "rds": "rds.{region}.myhuaweicloud.com",
    "ces": "ces.{region}.myhuaweicloud.com",
    "vpn": "vpn.{region}.myhuaweicloud.com",
}

# Métricas CES de ECS (namespace SYS.ECS). mem_inusePercent requiere el
# agente (uniagent/telescope) instalado en la VM; si no hay datos se informa.
ECS_METRICS = {"cpu": "cpu_util", "mem": "mem_inusePercent"}
CES_WINDOW_MS = 5 * 60 * 1000  # la API batch admite ventanas de hasta 5 min
PAGE_SIZE = 100
SNAPSHOT_TTL = 25  # s: cache por sesión para no saturar la consola


def _http_config() -> HttpConfig:
    cfg = HttpConfig()
    cfg.timeout = 15
    return cfg


def _region(region_cls, region_id: str, service_key: str) -> Region:
    try:
        return region_cls.value_of(region_id)
    except Exception:
        return Region(id=region_id, endpoint=f"https://{_ENDPOINTS[service_key].format(region=region_id)}")


def _g(obj, attr, default=None):
    """getattr tolerante: los modelos del SDK varían entre versiones."""
    try:
        v = getattr(obj, attr, None)
        return default if v is None else v
    except Exception:
        return default


def _err_payload(prefix: str, exc: Exception) -> str:
    """Mensaje de error amigable en español para la UI."""
    status = _g(exc, "status_code") or _g(exc, "http_status_code")
    code = str(_g(exc, "error_code") or _g(exc, "code") or "")
    raw = str(_g(exc, "error_msg") or _g(exc, "error_message") or exc)
    raw = raw[:300]
    if status in (401, 403) or "401" in code or "403" in code:
        return f"{prefix}: AK/SK inválidos o sin permiso ({code or status}). {raw}"
    if "TOKEN" in code.upper() or "AUTH" in code.upper():
        return f"{prefix}: falló la autenticación ({code}). {raw}"
    low = raw.lower()
    if "unauthorized" in low or "authentication" in low or "apigw.0301" in low:
        return f"{prefix}: AK/SK inválidos o sin permiso. Verificá las claves en IAM → My Credentials."
    if "timed out" in low or "timeout" in low:
        return f"{prefix}: timeout contra Huawei Cloud. {raw}"
    if any(k in low for k in ("connection", "resolve", "nodename", "ssl", "proxy")):
        return f"{prefix}: sin conexión con Huawei Cloud (¿red/VPN/proxy?). {raw}"
    return f"{prefix}: {code + ' — ' if code else ''}{raw}"


class Session:
    def __init__(self, ak: str, sk: str, region_id: str):
        self.ak = ak
        self.sk = sk
        self.region = region_id
        self.creds = BasicCredentials(ak, sk)
        self.created = time.time()
        self.lock = threading.Lock()          # un refresh por vez
        self.snapshot = None
        self.snapshot_ts = 0.0
        self.clients: dict[str, object] = {}
        self.pool = ThreadPoolExecutor(max_workers=6, thread_name_prefix="ces")
        self.ces_v1_only = False  # se activa si la región no implementa la API batch v2

    def client(self, key: str):
        if key not in self.clients:
            builders = {
                "ecs": lambda: EcsClient.new_builder()
                .with_http_config(_http_config())
                .with_credentials(self.creds)
                .with_region(_region(EcsRegion, self.region, "ecs"))
                .build(),
                "rds": lambda: RdsClient.new_builder()
                .with_http_config(_http_config())
                .with_credentials(self.creds)
                .with_region(_region(RdsRegion, self.region, "rds"))
                .build(),
                "vpn": lambda: VpnClient.new_builder()
                .with_http_config(_http_config())
                .with_credentials(self.creds)
                .with_region(_region(VpnRegion, self.region, "vpn"))
                .build(),
                "ces": lambda: CesClient.new_builder()
                .with_http_config(_http_config())
                .with_credentials(self.creds)
                .with_region(_region(CesRegion, self.region, "ces"))
                .build(),
                "cesv1": lambda: CesV1Client.new_builder()
                .with_http_config(_http_config())
                .with_credentials(self.creds)
                .with_region(_region(CesV1Region, self.region, "ces"))
                .build(),
            }
            self.clients[key] = builders[key]()
        return self.clients[key]

    def masked_ak(self) -> str:
        if len(self.ak) <= 8:
            return self.ak[:2] + "***"
        return f"{self.ak[:5]}***{self.ak[-4:]}"


SESSIONS: dict[str, Session] = {}
SESSIONS_LOCK = threading.Lock()


# ---------------------------------------------------------------- helpers --

def _load_config() -> dict:
    try:
        return json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
    except Exception:
        return {}


def _save_config(cfg: dict) -> None:
    CONFIG_FILE.write_text(json.dumps(cfg, indent=2), encoding="utf-8")


def _get_session():
    sid = (request.args.get("sid") or (request.get_json(silent=True) or {}).get("sid") or "")
    with SESSIONS_LOCK:
        sess = SESSIONS.get(sid)
    return sid, sess


def _fetch_ecs(sess: Session) -> list[dict]:
    out: list[dict] = []
    offset = 0
    while True:
        resp = sess.client("ecs").list_servers_details(
            ListServersDetailsRequest(limit=PAGE_SIZE, offset=offset)
        )
        servers = list(_g(resp, "servers") or [])
        for s in servers:
            flavor = _g(s, "flavor")
            vcpus = _g(flavor, "vcpus")
            ram_mb = _g(flavor, "ram")
            private_ip = floating_ip = None
            for _net, addrs in (_g(s, "addresses") or {}).items():
                for a in addrs or []:
                    if _g(a, "os_ext_ip_stype") == "floating" and not floating_ip:
                        floating_ip = _g(a, "addr")
                    elif private_ip is None:
                        private_ip = _g(a, "addr")
            out.append(
                {
                    "id": _g(s, "id"),
                    "name": _g(s, "name"),
                    "status": _g(s, "status"),
                    "az": _g(s, "os_ext_a_zavailability_zone"),
                    "vcpus": int(vcpus) if str(vcpus or "").isdigit() else vcpus,
                    "ram_gb": round(int(ram_mb) / 1024, 1) if str(ram_mb or "").isdigit() else ram_mb,
                    "private_ip": private_ip,
                    "floating_ip": floating_ip,
                    "cpu_pct": None,
                    "mem_pct": None,
                    "metric_ts": None,
                }
            )
        offset += len(servers)
        total = _g(resp, "count")
        if not servers or (total is not None and offset >= int(total)) or len(servers) < PAGE_SIZE:
            break
    return out


def _fetch_rds(sess: Session) -> list[dict]:
    out: list[dict] = []
    offset = 0
    while True:
        resp = sess.client("rds").list_instances(
            ListInstancesRequest(limit=PAGE_SIZE, offset=offset)
        )
        instances = list(_g(resp, "instances") or [])
        for i in instances:
            ds = _g(i, "datastore")
            vol = _g(i, "volume")
            ha = _g(i, "ha")
            priv = (_g(i, "private_ips") or [None])[0]
            out.append(
                {
                    "id": _g(i, "id"),
                    "name": _g(i, "name"),
                    "status": _g(i, "status"),
                    "engine": _g(ds, "type"),
                    "engine_version": _g(ds, "version"),
                    "cpu": _g(i, "cpu"),
                    "mem_gb": _g(i, "mem"),
                    "volume_gb": _g(vol, "size"),
                    "volume_type": _g(vol, "type"),
                    "ip": priv,
                    "port": _g(i, "port"),
                    "ha_mode": _g(ha, "replication_mode"),
                    "ssl": _g(i, "enable_ssl"),
                    "storage_used_gb": _g(i, "storage_used_space"),
                    "created": _g(i, "created"),
                }
            )
        offset += len(instances)
        total = _g(resp, "total_count")
        if not instances or (total is not None and offset >= int(total)) or len(instances) < PAGE_SIZE:
            break
    return out


def _fetch_vpn(sess: Session) -> tuple[list[dict], list[dict]]:
    conns: list[dict] = []
    marker = None
    while True:
        req = ListVpnConnectionsRequest(limit=PAGE_SIZE, marker=marker)
        resp = sess.client("vpn").list_vpn_connections(req)
        for c in _g(resp, "vpn_connections") or []:
            conns.append(
                {
                    "id": _g(c, "id"),
                    "name": _g(c, "name"),
                    "status": _g(c, "status"),
                    "vgw_id": _g(c, "vgw_id"),
                    "vgw_ip": _g(c, "vgw_ip"),
                    "style": _g(c, "style"),
                    "peer_subnets": list(_g(c, "peer_subnets") or []),
                    "tunnel_local": _g(c, "tunnel_local_address"),
                    "tunnel_peer": _g(c, "tunnel_peer_address"),
                    "ha_role": _g(c, "ha_role"),
                    "created_at": _g(c, "created_at"),
                }
            )
        page = _g(resp, "page_info")
        marker = _g(page, "next_marker") if page else None
        if not marker:
            break

    gateways: list[dict] = []
    try:
        resp = sess.client("vpn").list_vgws(ListVgwsRequest())
        for g in _g(resp, "vpn_gateways") or []:
            gateways.append(
                {
                    "id": _g(g, "id"),
                    "name": _g(g, "name"),
                    "status": _g(g, "status"),
                    "flavor": _g(g, "flavor"),
                    "network_type": _g(g, "network_type"),
                    "local_subnets": list(_g(g, "local_subnets") or []),
                    "connect_subnet": _g(g, "connect_subnet"),
                }
            )
    except Exception as exc:  # los gateways son un extra: no rompen la sección
        logging.warning("list_vgws falló: %s", exc)
    return conns, gateways


def _ces_window(sess: Session, instance_id: str, metric_name: str, t_from: int, t_to: int) -> list[tuple[int, float]]:
    """Datapoints (ts, valor) de una métrica CES dentro de una ventana ≤ 5 min."""
    body = BatchListSpecifiedMetricDataRequestBody(
        namespace="SYS.ECS",
        metric_name=metric_name,
        metric_dimension=f"instance_id,{instance_id}",
        _from=t_from,
        to=t_to,
        limit=100,
    )
    resp = sess.client("ces").batch_list_specified_metric_data(
        BatchListSpecifiedMetricDataRequest(body=body)
    )
    points = [(_g(p, "timestamp"), _g(p, "value")) for p in (_g(resp, "data_points") or [])]
    return [(int(ts), float(v)) for ts, v in points if ts is not None and v is not None]


def _is_not_implemented(exc: Exception) -> bool:
    """ces.0094 / 501: la región no implementa la API batch v2 de CES."""
    code = str(_g(exc, "error_code") or "")
    status = str(_g(exc, "status_code") or _g(exc, "http_status_code") or "")
    msg = str(exc).lower()
    return "0094" in code or status == "501" or "not implemented" in msg


def _query_metric_v1(sess: Session, instance_id: str, metric_name: str) -> tuple[float | None, int | None]:
    """API clásica v1 (GET /V1.0/{project_id}/metric_data): datos crudos
    (period=1) en una ventana de 10 min — cubre tanto el dato por minuto del
    agente como el quinceminal de las VMs sin agente, sin límite de ventana."""
    now = int(time.time() * 1000)
    resp = sess.client("cesv1").show_metric_data(
        ShowMetricDataRequest(
            namespace="SYS.ECS",
            metric_name=metric_name,
            dim_0=f"instance_id,{instance_id}",
            _from=now - 10 * 60 * 1000,
            to=now,
            period=1,
            filter="average",
        )
    )
    points = [(_g(p, "timestamp"), _g(p, "average")) for p in (_g(resp, "datapoints") or [])]
    points = [(int(ts), float(v)) for ts, v in points if ts is not None and v is not None]
    if not points:
        return None, None
    ts, val = max(points, key=lambda x: x[0])
    return round(val, 1), ts


def _query_metric(sess: Session, instance_id: str, metric_name: str, fallback: bool = False) -> tuple[float | None, int | None]:
    """Último datapoint (valor %, timestamp ms) de una métrica CES de una ECS.

    Usa la API batch v2; si la región no la implementa (ces.0094 / 501,
    p. ej. la-south-2), conmuta la sesión entera a la API v1 clásica.
    Con fallback: si la ventana principal (~5 min) viene vacía, se consulta la
    ventana anterior. Las VMs SIN agente reportan cpu_util cada 5 min, y ese
    datapoint puede caer apenas fuera de la ventana — sin esto la tarjeta
    mostraría "s/ datos" aunque CES tenga el dato.
    """
    if not sess.ces_v1_only:
        try:
            now = int(time.time() * 1000)
            points = _ces_window(sess, instance_id, metric_name, now - CES_WINDOW_MS + 1000, now)
            if not points and fallback:
                points = _ces_window(
                    sess, instance_id, metric_name,
                    now - 2 * CES_WINDOW_MS + 2000,
                    now - CES_WINDOW_MS + 1000,
                )
            if not points:
                return None, None
            ts, val = max(points, key=lambda x: x[0])
            return round(val, 1), int(ts)
        except Exception as exc:
            if _is_not_implemented(exc):
                sess.ces_v1_only = True
            else:
                raise
    return _query_metric_v1(sess, instance_id, metric_name)


def _fetch_metrics(sess: Session, ecs_list: list[dict]) -> None:
    """Completa cpu_pct/mem_pct/metric_ts de cada ECS activa (en paralelo)."""
    active = [e for e in ecs_list if e["status"] == "ACTIVE"]

    def work(item):
        cpu, ts = _query_metric(sess, item["id"], ECS_METRICS["cpu"], fallback=True)
        item["cpu_pct"], item["metric_ts"] = cpu, ts
        if cpu is None:  # sin cpu_util no hay monitoreo base: evitamos otra llamada
            item["mem_pct"] = None
            return
        mem, _ = _query_metric(sess, item["id"], ECS_METRICS["mem"])
        item["mem_pct"] = mem

    if active:
        list(sess.pool.map(work, active))


def _refresh(sess: Session, force: bool) -> dict:
    """Snapshot completo con cache por sesión. Devuelve el payload de /api/data."""
    with sess.lock:
        fresh = force or (time.time() - sess.snapshot_ts) > SNAPSHOT_TTL
        if fresh:
            t0 = time.time()
            ecs, rds, vpn_conns, vpn_gw, errors = [], [], [], [], {}
            try:
                ecs = _fetch_ecs(sess)
            except Exception as exc:
                errors["ecs"] = _err_payload("ECS", exc)
            try:
                rds = _fetch_rds(sess)
            except Exception as exc:
                errors["rds"] = _err_payload("RDS", exc)
            try:
                vpn_conns, vpn_gw = _fetch_vpn(sess)
            except Exception as exc:
                errors["vpn"] = _err_payload("VPN", exc)
            if ecs and "ecs" not in errors:
                try:
                    _fetch_metrics(sess, ecs)
                except Exception as exc:
                    errors["metrics"] = _err_payload("Métricas CES", exc)
            sess.snapshot = {
                "ok": True,
                "region": sess.region,
                "project_id": _g(sess.creds, "project_id"),
                "fetched_at": datetime.now(TZ).isoformat(timespec="seconds"),
                "duration_ms": int((time.time() - t0) * 1000),
                "ecs": {"items": ecs, "error": errors.get("ecs")},
                "rds": {"items": rds, "error": errors.get("rds")},
                "vpn": {"items": vpn_conns, "gateways": vpn_gw, "error": errors.get("vpn")},
                "metrics_error": errors.get("metrics"),
            }
            sess.snapshot_ts = time.time()
        return sess.snapshot


# ------------------------------------------------------------------- Flask --

app = Flask(__name__, static_folder=None)


@app.get("/")
def index():
    return send_from_directory(BASE / "static", "index.html")


@app.get("/api/regions")
def api_regions():
    regs = sorted(
        {r.id for r in vars(EcsRegion).values() if isinstance(r, Region)}
    )
    latam = ["la-south-2", "la-north-2", "sa-brazil-1", "na-mexico-1"]
    ordered = [r for r in latam if r in regs] + [r for r in regs if r not in latam]
    return jsonify({"regions": ordered, "default": "la-south-2"})


@app.get("/api/status")
def api_status():
    cfg = _load_config()
    sid, sess = _get_session()
    return jsonify(
        {
            "connected": sess is not None,
            "sid": sid if sess else None,
            "region": sess.region if sess else None,
            "masked_ak": sess.masked_ak() if sess else None,
            "has_saved": bool(cfg.get("ak") and cfg.get("sk")),
            "saved_region": cfg.get("region"),
        }
    )


@app.post("/api/connect")
def api_connect():
    body = request.get_json(silent=True) or {}
    cfg = _load_config()
    use_saved = bool(body.get("use_saved"))
    if use_saved:
        ak, sk = cfg.get("ak"), cfg.get("sk")
        if not ak or not sk:
            return jsonify({"error": "No hay credenciales guardadas en este equipo."}), 400
    else:
        ak = (body.get("ak") or "").strip()
        sk = (body.get("sk") or "").strip()
    region = (body.get("region") or cfg.get("region") or "la-south-2").strip()
    if not ak or not sk:
        return jsonify({"error": "Ingresá tu Access Key y Secret Key."}), 400
    if not region:
        return jsonify({"error": "Elegí una región."}), 400

    sess = Session(ak, sk, region)
    # Validación real: lista 1 ECS → firma AK/SK + derivación de project_id.
    try:
        sess.client("ecs").list_servers_details(ListServersDetailsRequest(limit=1))
    except Exception as exc:
        return jsonify({"error": _err_payload("No se pudo conectar", exc)}), 401

    sid = secrets.token_urlsafe(24)
    with SESSIONS_LOCK:
        SESSIONS[sid] = sess

    if body.get("remember") and not use_saved:
        _save_config({"ak": ak, "sk": sk, "region": region, "saved_at": datetime.now(TZ).isoformat(timespec="seconds")})

    return jsonify(
        {
            "sid": sid,
            "region": region,
            "project_id": _g(sess.creds, "project_id"),
            "masked_ak": sess.masked_ak(),
        }
    )


@app.post("/api/disconnect")
def api_disconnect():
    sid, sess = _get_session()
    if sess:
        with SESSIONS_LOCK:
            SESSIONS.pop(sid, None)
        sess.pool.shutdown(wait=False)
    return jsonify({"ok": True})


@app.get("/api/data")
def api_data():
    sid, sess = _get_session()
    if not sess:
        return jsonify({"error": "Sesión no válida. Conectate de nuevo."}), 401
    force = request.args.get("refresh") == "1"
    try:
        return jsonify(_refresh(sess, force))
    except Exception as exc:
        return jsonify({"error": _err_payload("Consultando datos", exc)}), 500


def _lan_urls() -> list[str]:
    """URLs para abrir en el celular: IPs de adaptadores físicos (Wi-Fi/Ethernet).

    Se recalcula en cada request: la IP puede cambiar al saltar de red.
    OJO: las redes corporativas usan rangos tipo 11.x/100.x que no son
    RFC1918 — no filtrar por is_global, solo excluir adaptadores virtuales.
    """
    virtual = ("vethernet", "loopback", "wsl", "vmware", "virtual", "hyper", "bluetooth", "tap-")
    ips: list[str] = []
    try:
        out = subprocess.run(
            ["powershell", "-NoProfile", "-Command",
             "Get-NetIPAddress -AddressFamily IPv4 | Where-Object { $_.IPAddress -ne '127.0.0.1' "
             "-and $_.IPAddress -notlike '169.254*' } | Select-Object IPAddress,InterfaceAlias "
             "| ConvertTo-Json -Compress"],
            capture_output=True, text=True, timeout=10,
        )
        data = json.loads(out.stdout) if out.stdout.strip() else []
        for row in (data if isinstance(data, list) else [data]):
            ip = str(row.get("IPAddress", "")).strip()
            alias = str(row.get("InterfaceAlias", "")).strip()
            if not ip or ip in ips:
                continue
            if any(h in alias.lower() for h in virtual):
                continue
            ips.append(ip)
    except Exception:
        try:
            for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
                ip = info[4][0]
                if ip != "127.0.0.1" and ip not in ips:
                    ips.append(ip)
        except Exception:
            pass
    return [f"http://{ip}:{PORT}" for ip in ips]


def _qr_svg(data: str) -> str | None:
    try:
        import qrcode

        qr = qrcode.QRCode(border=2, error_correction=qrcode.constants.ERROR_CORRECT_M)
        qr.add_data(data)
        qr.make(fit=True)
        matrix = qr.get_matrix()
        n = len(matrix)
        path = []
        for y, row in enumerate(matrix):
            for x, dark in enumerate(row):
                if dark:
                    path.append(f"M{x} {y}h1v1h-1z")
        return (
            f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {n} {n}" '
            f'shape-rendering="crispEdges"><path fill="#cbd5e1" d="{"".join(path)}"/></svg>'
        )
    except Exception:
        return None


@app.get("/api/lan-info")
def api_lan_info():
    # El QR "abrir en el celular" solo sirve con acceso local por IP/localhost.
    # Detrás de un dominio (p. ej. Render) mostraría la IP interna del pod.
    host = (request.host or "").split(":")[0]
    local_access = host == "localhost" or host.replace(".", "").isdigit()
    urls = _lan_urls() if local_access else []
    return jsonify(
        {
            "port": PORT,
            "urls": urls,
            "qr_svg": _qr_svg(urls[0]) if urls else None,
        }
    )


if __name__ == "__main__":
    print(f"Dashboard Huawei Cloud → http://127.0.0.1:{PORT} (también en {_lan_urls()})")
    app.run(host=HOST, port=PORT, threaded=True, debug=False, use_reloader=False)
