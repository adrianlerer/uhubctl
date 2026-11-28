# Ventiladores Mac: controlador en simulación

La M2 Pro calcula por separado qué debería hacer cada ventilador. Lee su
propio estado térmico y el de la M5 Max desde la carpeta SMB privada del
piloto. Se verifica el chip físico, no el nombre del equipo. No requiere
nube, permisos elevados ni inferencia. Python 3.9 o posterior.

**Esta versión no acciona puertos.** `run` no invoca uhubctl; incluso
una ficha completa no habilita `--live`. El diagnóstico sólo lista con
el binario de uhubctl configurado expresamente. Si no hay un binario
verificado, no se configura. No hay instalación ni arranque automático.

## Qué calcula

Cada Mac tiene su propia configuración en `fanctl.example.json`: umbral
de encendido, umbral inferior para apagar, tiempo mínimo en cada estado y
límite de apagados por hora. La señal disponible es el estado térmico de
macOS (normal, elevado, serio o crítico), no grados. Un estado alto puede
pedir ON sin esperar; si faltan datos, el reloj retrocede o el controlador
reanuda tras una pausa larga, vuelve a pedir ON y exige enfriamiento
sostenido otra vez. `override --keep-on` anula el apagado simulado hasta
`--clear`. La pantalla diferencia lo que la política pide de lo que el
hub informa y de la potencia física, que en simulación es desconocida.

## Uso

Desde una copia local del repositorio, nunca desde el volumen SMB:

    # Reproducción en cualquier sistema, sin USB ni macOS.
    python3 thermal/fanctl.py replay --config thermal/fanctl.example.json --scenario thermal/fanctl.scenario.json

    # M5: usar la carpeta privada que realmente se compartirá.
    python3 thermal/fans.py sample --machine M5 --directory "$HOME/ThermalPrivado"

    # M2: copiar el ejemplo a un archivo local y ajustar share_mount
    # y share_directory al volumen SMB realmente montado.
    python3 thermal/fanctl.py run --config /ruta/local/fanctl.json --once
    python3 thermal/fanctl.py status

Quite `--once` para observar en forma continua. En la M2, no hace falta
otro emisor: el controlador lee allí mismo el estado térmico. Si la M5 no
publica o el volumen no está montado, figura «sin datos» y pide ON.
`diagnose --config /ruta/local/fanctl.json` sólo lista si se configuró
un binario local verificado. Ni el piloto ni esta app montan SMB, alteran
la configuración de macOS o escriben la autorización en SMB.

    python3 -m unittest discover -s thermal -v

## Qué falta para controlar el hub real

1. Identificar el hub antiguo debajo del dock MiYoshi en la M2 y reservarlo
   exclusivamente para los dos ventiladores. El MiYoshi, los SSD, la red
   y otros periféricos quedan fuera. Un ventilador sin datos puede no
   enumerar, por lo que hay que identificar los dos cables físicamente.
2. Comprobar el macOS de la M2, la versión de uhubctl y el libusb enlazado
   (upstream requiere libusb 1.0.30 o posterior para macOS 26 o más).
   Verificar si el hub expone dos representaciones lógicas, USB 2 y USB 3:
   upstream advierte que ambas pueden intervenir en el corte de un mismo
   puerto físico. La ruta de laboratorio no acepta este caso como validado.
3. En una sesión supervisada y separada, medir corte y retorno de 5 V del
   primer puerto físico con el otro ventilador y todos los demás
   periféricos intactos; repetir al revés. Un bit lógico no prueba VBUS y
   VBUS por sí solo tampoco prueba que el motor esté girando.
4. Distinguir pérdida de telemetría con la M2 activa de la pérdida de la
   propia M2 mientras un canal está apagado. Verificar el estado físico
   durante suspensión, caída y corte de alimentación del controlador, y
   después de restablecer alimentación y de reconectar el hub. Si no
   vuelve a ON por sí solo, la ruta del hub no sirve para apagados
   desatendidos: ambos ventiladores quedan alimentados.
5. Si el hub no cumple, la alternativa es un controlador externo con
   alimentación de 5 V independiente y apagado temporal por canal que
   vence y retorna a ON sin la M2. Se probó el protocolo con un doble de
   prueba; no hay hardware, firmware ni transporte real seleccionado.

La ficha de autorización es un ejemplo para registrar evidencia, no un
permiso ni una forma de activar esta versión. No se realizó ninguna de
las pruebas físicas. Véase [uhubctl](https://github.com/mvp/uhubctl#usb-30-duality-note).

## Panel web: Mac, Mac e iPhone

El panel se ejecuta en la M2 y muestra ambos equipos. Usa el mismo estado
y las mismas preferencias que `fanctl.py`; no agrega otro controlador.
Primero iniciar el muestreo M5 y el controlador M2 descritos arriba, con
la carpeta SMB privada ya disponible. En la M2, desde una copia local:

    python3 thermal/panel_server.py init-key
    python3 thermal/panel_server.py serve

Abrir `http://127.0.0.1:8765` en la M2. Usuario: `panel`. La clave nueva
queda en `~/.cache/uhubctl-thermal/panel.key`; no copiar a SMB, a Vercel
ni a un chat. `init-key` no reemplaza una clave existente. El panel
muestra el estado, la decisión, el último ciclo y la distinción con el
ventilador real. Si el dato vence, aparece «Sin datos». «Priorizar
encendido» y «Volver a automático» guardan la preferencia en la M2; se
aplica a la simulación en el siguiente ciclo.

Para M5 e iPhone, usar **Tailscale Serve, no Funnel**, en una red privada
que incluya los tres dispositivos, con el acceso limitado al usuario
autorizado. Antes de configurar nada, revisar `tailscale serve status`
en la M2 y confirmar que no se sobreescribe otro servicio. El servidor
local permanece enlazado a `127.0.0.1`. Cuando ya esté confirmada la URL
privada exacta, reiniciar sólo el panel con
`--remote-origin https://equipo.red.ts.net` y apuntar Tailscale Serve a
`http://127.0.0.1:8765`. Verificar con credenciales desde M2, M5 e iPhone,
y sin ellas (debe rechazar). No habilitar túnel público ni abrir el
router. Documentación: https://tailscale.com/docs/features/tailscale-serve.

`thermal/portal` es la entrada opcional de Vercel, protegida con
autenticación de Vercel. El enlace privado se escribe en el navegador;
no se envía, guarda ni configura en Vercel. El portal abre el panel
privado en el dispositivo cliente; no actúa como puente ni contiene
telemetría. Si la M2 está apagada, Vercel no puede reemplazarla.

### Sólo M2, sin depender de la M5

    python3 thermal/fanctl.py run --config thermal/fanctl.example.json --m2-only

Para ver también el promedio de sensores de CPU en °C, agregar
`--macmon /ruta/absoluta/a/macmon` si [macmon](https://github.com/vladkens/macmon)
ya está instalado y verificado localmente. No usa sudo. Si el sensor no devuelve
una lectura, se muestra «Sin datos», no 0. No es una temperatura global de
la Mac. No se usa este número para accionar hardware; USB sigue deshabilitado.
