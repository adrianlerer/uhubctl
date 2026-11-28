# Monitor térmico para M5 y M2

Piloto local añadido al fork, sin cambios al código C ni al comportamiento de uhubctl.
No requiere nube ni inferencia. Python 3.9+ y macOS para tomar la lectura; el visor
y las pruebas no necesitan macOS. La señal es el estado térmico de macOS, no grados.
El emisor y el diagnóstico verifican el chip real: M5 Max o M2 Pro, según
corresponda. El nombre de red y el rótulo de Work no se usan como identidad.

## Piloto en las dos Macs

Use una carpeta específica, privada y ya compartida de la M5, con escritura
sólo para las cuentas autorizadas. En los ejemplos se usan rutas ilustrativas;
sustitúyalas por la carpeta interna real y su equivalente SMB en la M2. No
publique la carpeta en Internet ni use una carpeta pública o un SSD del dock.
Cada Mac ejecuta su propia copia local del script, nunca desde el SMB.

    # M5: terminal 1
    python3 thermal/fans.py sample --machine M5 --directory "$HOME/ThermalPrivado"

    # M2: verificar que ThermalPrivado esté montado en esa ruta
    python3 thermal/fans.py sample --machine M2 --directory /Volumes/ThermalPrivado --mount /Volumes/ThermalPrivado

    # M5: terminal 2
    python3 thermal/fans.py view --directory "$HOME/ThermalPrivado" --follow --notify

El visor usa sólo dos archivos pequeños. Una muestra ausente, inválida o
de más de 90 segundos figura como «sin datos». Sincronice los relojes. Los avisos
se emiten al recibir el primer estado serio/crítico, o tras 3 minutos de
estado elevado con muestras continuas; no se repiten hasta que vuelve a
normal, salvo un empeoramiento. El visor consulta cada 10 s y cada Mac muestrea
aproximadamente cada 30 s. Las notificaciones dependen de macOS y de la sesión del
usuario. Piloto en primer plano: Ctrl+C detiene cada proceso. No altera la
suspensión. Para una sola lectura añada --once al emisor.

## Comprobar el hub en la M2

Identifique en Información del Sistema → USB el hub que está debajo del
MiYoshi; el hub del dock no es el objetivo. Compile uhubctl desde una revisión
verificada del fork según el README original. Para macOS 26 o posterior el
proyecto indica libusb 1.0.30 o posterior. Con un binario confiable:

    python3 thermal/fans.py probe --binary /ruta/absoluta/al/uhubctl

El comando sólo lista, sin argumentos de cambio. Que un hub aparezca no demuestra
que corte los 5 V. Un ventilador USB que no transmite datos puede no aparecer
como dispositivo: identifique los conectores físicamente. Si se valida corte
real, hacerlo como prueba separada en un hub dedicado exclusivamente a los dos
ventiladores, con verificación física de que uno se apaga y el otro sigue. Nunca
cortar el MiYoshi, el UGREEN, el puerto ascendente ni un puerto con datos.
No hay comando de encendido/apagado, instalación automática, ni uso de sudo
en este piloto. Si el hub viejo no corta 5 V por separado, mantener los avisos
y usar alimentación independiente para el control de los ventiladores.

    python3 -m unittest discover -s thermal -v

## Control de ventiladores (MVP en simulación)

`fanctl.py` agrega la decisión de encendido y apagado sobre estas lecturas.
En esta versión sólo simula: no acciona puertos y rechaza el modo real. `fans.py` no cambia: sigue sin
comandos de encendido o apagado. Arquitectura, uso y lista de aceptación
física en `CONTROL.md`.
