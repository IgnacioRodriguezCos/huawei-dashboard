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

## Notas

- La métrica de **memoria** requiere el agente de CES (uniagent/telescope) instalado en la VM; si no está, la tarjeta muestra "s/ agente".
- El server escucha en `0.0.0.0` para que el celular llegue por Wi-Fi. Si el firewall de Windows bloquea el puerto, correr (como admin):
  `netsh advfirewall firewall add rule name="huawei-dashboard" dir=in action=allow protocol=TCP localport=8361`
