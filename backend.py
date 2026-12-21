import os
import ssl
import time
import datetime
from pathlib import Path
from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
import pandas as pd
import requests
import math
from requests.adapters import HTTPAdapter

BASE_DIR = Path(__file__).resolve().parent

app = FastAPI(title="FusionSolar + Fronius FullStack API")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)


class HuaweiTLSAdapter(HTTPAdapter):

    def init_poolmanager(self, *args, **kwargs):
        ctx = ssl.create_default_context()
        ctx.set_ciphers("DEFAULT@SECLEVEL=1")
        kwargs["ssl_context"] = ctx
        return super().init_poolmanager(*args, **kwargs)


# Credenciales Huawei
BASE_URL = "https://eu5.fusionsolar.huawei.com"
USERNAME = os.getenv("HUAWEI_USER")
SYSTEM_CODE = os.getenv("HUAWEI_PASS")

# Credenciales Fronius Solar.web Query API
FRONIUS_BASE_URL = "https://api.solarweb.com/swqapi"
FRONIUS_KEY_ID = os.getenv("FRONIUS_KEY_ID", "FKIAF502EF62C55942448397C370F2763DF1")
FRONIUS_KEY_VALUE = os.getenv("FRONIUS_KEY_VALUE", "7a9c1936-8452-4621-a0ce-c6dbaded246a")

# Caché en memoria (5 minutos)
CACHE = {"timestamp": 0, "payload": None}
TIEMPO_CACHE = 300


def df_a_lista_limpia(df: pd.DataFrame):
    if df.empty:
        return []
    registros = df.to_dict(orient="records")
    limpios = []
    for fila in registros:
        fila_limpia = {}
        for k, v in fila.items():
            if pd.isna(v) or (isinstance(v, float) and (math.isnan(v) or math.isinf(v))):
                fila_limpia[k] = None
            else:
                fila_limpia[k] = v
        limpios.append(fila_limpia)
    return limpios


def ejecutar_extraccion_huawei():
    print(">>> Iniciando extracción de datos de FusionSolar...", flush=True)
    if not USERNAME or not SYSTEM_CODE:
        print(">>> Aviso: Faltan credenciales de Huawei. Se omitirá Huawei.", flush=True)
        return {"plantas": [], "equipos": [], "telemetria": {}, "alarmas": []}

    session = requests.Session()
    session.mount("https://", HuaweiTLSAdapter())
    session.headers.update({
        "Content-Type": "application/json",
        "Accept": "application/json",
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"
            " (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
        ),
    })

    # PASO 1: LOGIN Y REDIRECCIÓN
    nodo_actual = BASE_URL
    login_res = session.post(
        f"{nodo_actual}/thirdData/login",
        json={"userName": USERNAME, "systemCode": SYSTEM_CODE},
        allow_redirects=False,
    )

    if login_res.status_code in (301, 302, 307, 308):
        nueva_url = login_res.headers.get("Location", "")
        if "fusionsolar.huawei.com" in nueva_url:
            nodo_actual = nueva_url.split("/thirdData")[0]
            time.sleep(2)
            login_res = session.post(
                f"{nodo_actual}/thirdData/login",
                json={"userName": USERNAME, "systemCode": SYSTEM_CODE},
                allow_redirects=False,
            )
        else:
            raise HTTPException(status_code=403, detail="Bloqueo WAF de Huawei.")

    token = login_res.headers.get("xsrf-token")
    if not token:
        raise HTTPException(
            status_code=401,
            detail=f"Error login Huawei (Status {login_res.status_code})",
        )

    session.headers.update({"xsrf-token": token})
    time.sleep(2)

    # PASO 2: PLANTAS + KPIS
    res_plantas = session.post(
        f"{nodo_actual}/thirdData/stations", json={"pageNo": 1, "pageSize": 100}
    ).json()
    plantas = res_plantas.get("data", {}).get("list", [])
    df_plantas = pd.DataFrame(plantas)

    if df_plantas.empty:
        return {"plantas": [], "equipos": [], "telemetria": {}, "alarmas": []}

    df_plantas["fabricante"] = "Huawei"
    all_codes = ",".join(df_plantas["plantCode"])
    time.sleep(2)

    res_kpi = session.post(
        f"{nodo_actual}/thirdData/getStationRealKpi",
        json={"stationCodes": all_codes},
    ).json()
    filas_kpi = []
    for item in res_kpi.get("data") or []:
        datos = item.get("dataItemMap", {})
        datos["plantCode"] = item.get("stationCode")
        filas_kpi.append(datos)
    df_kpi = pd.DataFrame(filas_kpi)

    if not df_kpi.empty and "plantCode" in df_kpi.columns:
        df_resumen_plantas = pd.merge(
            df_plantas, df_kpi, on="plantCode", how="left"
        )
    else:
        df_resumen_plantas = df_plantas
    time.sleep(2)

    # PASO 3: EQUIPOS
    res_equipos = session.post(
        f"{nodo_actual}/thirdData/getDevList", json={"stationCodes": all_codes}
    ).json()
    df_equipos = pd.DataFrame(res_equipos.get("data") or [])
    if not df_equipos.empty:
        df_equipos["fabricante"] = "Huawei"
    time.sleep(2)

    # PASO 4: TELEMETRÍA
    telemetria_por_tipo = {}
    if not df_equipos.empty and "devTypeId" in df_equipos.columns:
        for tipo_id in (1, 17, 39, 47):
            subset = df_equipos[df_equipos["devTypeId"] == tipo_id]
            if not subset.empty:
                ids_str = ",".join(subset["id"].astype(str))
                res_dev_kpi = session.post(
                    f"{nodo_actual}/thirdData/getDevRealKpi",
                    json={"devIds": ids_str, "devTypeId": tipo_id},
                ).json()
                filas_dev = []
                for d in res_dev_kpi.get("data") or []:
                    m = d.get("dataItemMap", {})
                    m["devId"] = d.get("devId")
                    filas_dev.append(m)
                if filas_dev:
                    telemetria_por_tipo[str(tipo_id)] = df_a_lista_limpia(
                        pd.DataFrame(filas_dev)
                    )
                time.sleep(2)

    # PASO 5: ALARMAS
    ahora_ms = int(time.time() * 1000)
    hace_7_dias_ms = ahora_ms - (7 * 24 * 60 * 60 * 1000)
    res_alarmas = session.post(
        f"{nodo_actual}/thirdData/getAlarmList",
        json={
            "stationCodes": all_codes,
            "beginTime": hace_7_dias_ms,
            "endTime": ahora_ms,
            "language": "es_ES",
        },
    ).json()
    df_alarmas = pd.DataFrame(res_alarmas.get("data") or [])

    return {
        "plantas": df_a_lista_limpia(df_resumen_plantas),
        "equipos": df_a_lista_limpia(df_equipos),
        "telemetria": telemetria_por_tipo,
        "alarmas": df_a_lista_limpia(df_alarmas),
    }


def extraer_valor_canal_fronius(data_list, canal_objetivo="EnergyProduction"):
    """Suma los valores de un canal en la respuesta aggrdata de Fronius y los pasa de Wh a kWh."""
    total_wh = 0.0
    encontrado = False
    for entry in data_list or []:
        for ch in entry.get("channels") or []:
            if ch.get("channelName") == canal_objetivo and ch.get("value") is not None:
                total_wh += float(ch["value"])
                encontrado = True
    return round(total_wh / 1000.0, 2) if encontrado else 0.0


def ejecutar_extraccion_fronius():
    print(">>> Iniciando extracción de datos de Fronius Solar.web...", flush=True)
    if not FRONIUS_KEY_ID or not FRONIUS_KEY_VALUE:
        return {"plantas": [], "equipos": [], "alarmas": []}

    headers = {
        "Accept": "application/json",
        "AccessKeyId": FRONIUS_KEY_ID,
        "AccessKeyValue": FRONIUS_KEY_VALUE,
    }

    plantas_unificadas = []
    equipos_unificados = []
    alarmas_unificadas = []

    try:
        res_sys = requests.get(
            f"{FRONIUS_BASE_URL}/pvsystems",
            headers=headers,
            params={"offset": 0, "limit": 100},
            timeout=15,
        )
        if res_sys.status_code != 200:
            print(f">>> Error Fronius /pvsystems: {res_sys.status_code} - {res_sys.text}", flush=True)
            return {"plantas": [], "equipos": [], "alarmas": []}

        sistemas = res_sys.json().get("pvSystems") or []
        print(f">>> Plantas Fronius encontradas: {len(sistemas)}", flush=True)

        hoy = datetime.date.today()
        str_hoy = hoy.strftime("%Y-%m-%d")
        str_mes = hoy.strftime("%Y-%m")
        hace_7_dias_iso = (
            datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(days=7)
        ).strftime("%Y-%m-%dT%H:%M:%SZ")

        for sys in sistemas:
            sys_id = sys.get("pvSystemId")
            sys_name = sys.get("name", "Planta Fronius")
            capacidad_kw = round(float(sys.get("peakPower") or 0) / 1000.0, 2)

            energia_hoy = 0.0
            energia_mes = 0.0
            energia_total = 0.0

            r_hoy = requests.get(
                f"{FRONIUS_BASE_URL}/pvsystems/{sys_id}/aggrdata",
                headers=headers,
                params={"from": str_hoy, "to": str_hoy, "channel": "EnergyProduction"},
                timeout=10,
            )
            if r_hoy.status_code == 200:
                energia_hoy = extraer_valor_canal_fronius(r_hoy.json().get("data"))

            r_mes = requests.get(
                f"{FRONIUS_BASE_URL}/pvsystems/{sys_id}/aggrdata",
                headers=headers,
                params={"from": str_mes, "to": str_mes, "channel": "EnergyProduction"},
                timeout=10,
            )
            if r_mes.status_code == 200:
                energia_mes = extraer_valor_canal_fronius(r_mes.json().get("data"))

            r_tot = requests.get(
                f"{FRONIUS_BASE_URL}/pvsystems/{sys_id}/aggrdata",
                headers=headers,
                params={"period": "total", "channel": "EnergyProduction"},
                timeout=10,
            )
            if r_tot.status_code == 200:
                energia_total = extraer_valor_canal_fronius(r_tot.json().get("data"))

            plantas_unificadas.append({
                "plantCode": sys_id,
                "plantName": f"[Fronius] {sys_name}",
                "capacity": capacidad_kw,
                "day_power": energia_hoy,
                "month_power": energia_mes,
                "total_power": energia_total,
                "fabricante": "Fronius",
            })

            r_dev = requests.get(
                f"{FRONIUS_BASE_URL}/pvsystems/{sys_id}/devices",
                headers=headers,
                timeout=10,
            )
            if r_dev.status_code == 200:
                dispositivos = r_dev.json().get("devices") or []
                for dev in dispositivos:
                    equipos_unificados.append({
                        "id": dev.get("deviceId"),
                        "devName": dev.get("deviceName", dev.get("deviceTypeDetails", "Equipo Fronius")),
                        "model": dev.get("deviceTypeDetails", dev.get("deviceType", "-")),
                        "esnCode": dev.get("serialNumber", "-"),
                        "devTypeId": dev.get("nodeType", "Fronius"),
                        "stationCode": sys_id,
                        "fabricante": "Fronius",
                    })

            r_msg = requests.get(
                f"{FRONIUS_BASE_URL}/pvsystems/{sys_id}/messages",
                headers=headers,
                params={"from": hace_7_dias_iso},
                timeout=10,
            )
            if r_msg.status_code == 200:
                mensajes = r_msg.json().get("messages") or []
                for msg in mensajes:
                    sev = msg.get("stateSeverity", "Info")
                    if sev in ("Error", "Warning"):
                        alarmas_unificadas.append({
                            "stationName": f"[Fronius] {sys_name}",
                            "devName": msg.get("deviceId", "Sistema"),
                            "alarmName": f"[{msg.get('stateCode', '')}] {msg.get('text', 'Aviso Fronius')}",
                            "lev": 1 if sev == "Error" else 2,
                            "severity": sev,
                        })

    except Exception as e:
        print(f">>> Excepción conectando con Fronius: {e}", flush=True)

    return {
        "plantas": plantas_unificadas,
        "equipos": equipos_unificados,
        "alarmas": alarmas_unificadas,
    }


@app.api_route("/", methods=["GET", "HEAD"])
def mostrar_mapa_principal():
    ruta_mapa = BASE_DIR / "mapa.html"
    if not ruta_mapa.exists():
        raise HTTPException(status_code=404, detail="Falta subir mapa.html a la raíz del proyecto.")
    return FileResponse(ruta_mapa)


@app.api_route("/tabla", methods=["GET", "HEAD"])
def mostrar_tabla():
    ruta_tabla = BASE_DIR / "index.html"
    if not ruta_tabla.exists():
        raise HTTPException(status_code=404, detail="Falta subir index.html a la raíz del proyecto.")
    return FileResponse(ruta_tabla)


@app.api_route("/mapa", methods=["GET", "HEAD"])
def alias_mapa():
    return mostrar_mapa_principal()


@app.get("/mapa-imagen")
def obtener_imagen_mapa():
    extensiones_excluidas = {".html", ".htm", ".py", ".txt", ".md", ".json", ".css", ".js"}
    for ruta in BASE_DIR.rglob("*"):
        if (
            ruta.is_file()
            and "mapa" in ruta.name.lower()
            and ruta.suffix.lower() not in extensiones_excluidas
        ):
            return FileResponse(ruta)
    raise HTTPException(status_code=404, detail="Imagen del mapa no encontrada.")


@app.get("/api/datos")
def obtener_datos(forzar: bool = False):
    print(f">>> Petición recibida en /api/datos (forzar={forzar})", flush=True)
    ahora = time.time()
    if (
        not forzar
        and CACHE["payload"]
        and (ahora - CACHE["timestamp"] < TIEMPO_CACHE)
    ):
        print(">>> Devolviendo datos desde caché.", flush=True)
        return {**CACHE["payload"], "fuente": "caché"}

    datos_huawei = ejecutar_extraccion_huawei()
    datos_fronius = ejecutar_extraccion_fronius()

    resultado = {
        "ultima_actualizacion": time.strftime("%d/%m/%Y %H:%M:%S"),
        "plantas": datos_huawei["plantas"] + datos_fronius["plantas"],
        "equipos": datos_huawei["equipos"] + datos_fronius["equipos"],
        "telemetria": datos_huawei["telemetria"],
        "alarmas": datos_huawei["alarmas"] + datos_fronius["alarmas"],
    }

    CACHE["payload"] = resultado
    CACHE["timestamp"] = ahora
    return {**resultado, "fuente": "en vivo"}


