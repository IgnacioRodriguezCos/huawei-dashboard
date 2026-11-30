# huawei-dashboard

Consola móvil de Huawei Cloud: estado de **ECS** (CPU/memoria vía Cloud Eye), **RDS** y **VPN**, con datos reales. El usuario se conecta con su **AK/SK** desde la propia página.

## Correr

```powershell
py -3.11 server.py
```

- Local: http://127.0.0.1:8361
- Desde el celular (misma red): http://192.168.8.243:8361 (la IP la imprime el server al arrancar; la página de login muestra un QR)

## Cómo funciona

- `server.py` (Flask, `py -3.11` — único intérprete con los SDK de Huawei): sesiones en memoria, credenciales AK/SK que **nunca** vuelven al navegador.
  - `POST /api/connect` — valida AK/SK con un listado real de ECS (firma + derivación automática de project_id).
  - `GET /api/data` — ECS (`ListServersDetails`), métricas CES batch (`cpu_util`, `mem_inusePercent`), RDS (`ListInstances`), VPN v5 (`ListVpnConnections` + `ListVgws`). Cada sección captura su error sin romper las demás.
- `static/index.html` — dashboard mobile-first (slate + rojo, Inter), auto-refresh 30 s, cambio de región desde el header.
- `config.json` — se crea solo si marcas "Recordar en este equipo" (AK/SK **sin cifrar**; está en `.gitignore`).

## Deploy (Render)

Es un **Web Service** (Flask + SDKs de Huawei), no un static site. El repo trae `render.yaml` listo:

- Build: `pip install -r requirements.txt`
- Start: `gunicorn --workers 1 server:app` — 1 worker sí o sí: las sesiones AK/SK viven en memoria del proceso
- Python 3.11 fijado vía `PYTHON_VERSION` (mismo intérprete probado localmente)

Caveats en la nube: el plan free se apaga con inactividad y el filesystem es efímero (sesiones y `config.json` se pierden al reiniciar el pod), y el formulario de AK/SK queda expuesto a internet — para uso personal, considerá protegerlo (p. ej. `X-Forwarded-For` no basta; Render permite "Require authentication" en el plan pago o un reverse proxy con auth).

## Notas

- La métrica de **memoria** requiere el agente de CES (uniagent/telescope) instalado en la VM; si no está, la tarjeta muestra "s/ agente".
- El server escucha en `0.0.0.0` para que el celular llegue por Wi-Fi. Si el firewall de Windows bloquea el puerto, correr (como admin):
  `netsh advfirewall firewall add rule name="huawei-dashboard" dir=in action=allow protocol=TCP localport=8361`
